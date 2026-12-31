"""Bounded direct discovery; search only public service vocabulary, never profile prose."""
from __future__ import annotations

from datetime import timedelta
from io import BytesIO
import logging
import re
import time
from urllib.parse import urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup
from app import candidate_queue as q
from app.controlled_network import BoundedWeb
from app.scanners.company_websites import CompanyWebsiteScanner
from app.schemas import RawOpportunity
from app.source_discovery import SourceDiscovery

log = logging.getLogger(__name__)
PUBLIC_TOPICS = (
    ("external audit", r"\baudit|assurance"),
    ("accounting and financial management", r"account|financ"),
    ("tax advisory", r"\btax|fiscal"),
    ("risk management and due diligence", r"risk|due diligence|governance"),
    ("feasibility study", r"feasibility|business plan|investment"),
    ("monitoring and evaluation", r"evaluation|monitoring|impact"),
    ("market research", r"research|market|survey"),
    ("strategic planning", r"strateg|institutional|business development"),
    ("capacity building", r"training|capacity|organizational"),
    ("procurement and supply chain advisory", r"procurement|supply chain"),
)


def queries_for_profiles(profiles):
    # Local mapping to an allowlisted public vocabulary; do not serialize
    # company names, clients, past projects, CVs or proprietary text to search.
    selected = set()
    for profile in profiles:
        fields = profile.profile
        text = " ".join(str(item) for key in ("services", "capabilities", "areas_of_expertise")
                        for item in (fields.get(key) or []) if isinstance(item, str)).casefold()
        for topic, pattern in PUBLIC_TOPICS:
            if re.search(pattern, text):
                selected.add(topic)
    topics = [topic for topic, _ in PUBLIC_TOPICS if topic in selected]
    return [f'Rwanda "{topic}" (tender OR "request for proposals" OR "terms of reference")'
            for topic in topics] or ['Rwanda professional services consultancy tender']


def due(key, hours=24):
    with q.SessionLocal() as db:
        record = db.get(q.ScanCheckpoint, key)
        if not record:
            return True
        last = record.completed_at
    from datetime import timezone
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return q.now() - last >= timedelta(hours=hours)


def complete(key):
    with q.SessionLocal() as db:
        row = db.get(q.ScanCheckpoint, key)
        if row:
            row.completed_at = q.now()
        else:
            db.add(q.ScanCheckpoint(name=key, completed_at=q.now()))
        db.commit()


class DirectFetcher:
    """Public-only bounded retrieval. No redirects, no login, honor robots."""
    def __init__(self, limit=12):
        self.web = BoundedWeb(limit, limit)
        self.parser = CompanyWebsiteScanner()
        self.robots = {}
        self.pdf_attempts = 0

    def permitted(self, url):
        self.web.validate_url(url)
        parsed = urlsplit(url)
        robots_url = urlunsplit((parsed.scheme, parsed.netloc, "/robots.txt", "", ""))
        if robots_url not in self.robots:
            parser = RobotFileParser()
            try:
                parser.parse(self.web.fetch(robots_url, "ROBOTS").splitlines())
            except Exception:
                parser.parse(["User-agent: *", "Disallow: /"])
            self.robots[robots_url] = parser
        return self.robots[robots_url].can_fetch(self.parser.USER_AGENT, url)

    def pdf(self, url):
        if self.pdf_attempts >= 5 or not self.permitted(url):
            return ""
        self.pdf_attempts += 1
        started = time.monotonic()
        with self.web.session.get(url, timeout=(5, 15), allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                return ""
            data = bytearray()
            for chunk in response.iter_content(16384):
                data.extend(chunk)
                if len(data) > 5_000_000 or time.monotonic() - started > 25:
                    return ""
        if not data.startswith(b"%PDF"):
            return ""
        from pypdf import PdfReader
        reader = PdfReader(BytesIO(data))
        # Preserve opening and closing pages, and scan the middle for terms.
        pages = len(reader.pages)
        indices = sorted(set(range(min(18, pages))) | set(range(max(0, pages-12), pages)))
        return "\n".join(reader.pages[i].extract_text() or "" for i in indices)[:80000]

    def fetch(self, result):
        url = result.url
        domain = urlsplit(url).hostname or ""
        if not self.permitted(url):
            return None
        if urlsplit(url).path.casefold().endswith(".pdf"):
            body = self.pdf(url)
            if not body.strip():
                return None
            return RawOpportunity(None, result.title[:500], domain[:100], url, body,
                                  self.parser._extract_deadline(body), "Rwanda")
        soup = BeautifulSoup(self.web.fetch(url, "PAGE"), "html.parser")
        raw = self.parser._build_page_opportunity(soup, url, None, domain)
        if raw is None:
            return None
        raw.country_context = "Rwanda"
        # Enrich with a bounded, same-publisher ToR/RFP PDF. Do not trust snippets.
        for link in raw.outgoing_links:
            path = urlsplit(link).path.casefold()
            if urlsplit(link).hostname != domain or not path.endswith(".pdf"):
                continue
            if not re.search(r"tor|rfp|tender|terms|proposal|consultanc|audit|bid", path):
                continue
            try:
                text = self.pdf(link)
                if text.strip():
                    raw.description = (raw.description or "") + "\n\nPUBLIC ATTACHMENT: " + link + "\n" + text
                    break
            except Exception:
                continue
        return raw


def ranked_results(results, seen):
    """Choose four distinct links across the response within the fetch budget."""
    def priority(item):
        title = (getattr(item, "title", "") or "").casefold()
        label = title + " " + item.url.casefold()
        notice = bool(re.search(r"tender|consultanc|proposal|rfp|expression.of.interest|terms.of.reference|invitation.to.bid", label))
        service = any(re.search(pattern, label) for _, pattern in PUBLIC_TOPICS)
        outdated = bool(re.search(r"\b(?:19|20)\d{2}\b", title)) and all(
            int(year) < q.now().year - 1 for year in re.findall(r"\b(?:19|20)\d{2}\b", title))
        return 2 * notice + service - 4 * outdated

    unique = {}
    for item in results:
        if item.url not in seen:
            unique.setdefault(item.url, item)
    return sorted(unique.values(), key=priority, reverse=True)[:4]


def discover(profiles, *, search=None, fetcher=None, limit=3):
    from app.search_budget import SearchPaused
    if search is None:
        provider = SourceDiscovery(country="Rwanda")
        provider.search_channel = "direct"
        search = provider._search
    fetcher = fetcher or DirectFetcher()
    found = added = failed = executed = 0
    seen = set()
    for query in queries_for_profiles(profiles):
        import hashlib
        checkpoint = "direct:" + hashlib.sha256(query.encode()).hexdigest()[:32]
        if not due(checkpoint):
            continue
        if executed >= limit:
            break
        executed += 1
        try:
            results = search(query)
        except SearchPaused as exc:
            executed -= 1
            log.warning("Direct search paused (%s). Saved publishers and job board remain active.", exc)
            break
        except Exception as exc:
            failed += 1
            log.warning("Direct search failed type=%s", type(exc).__name__)
            continue
        for result in ranked_results(results, seen):
            seen.add(result.url)
            try:
                raw = fetcher.fetch(result)
                if raw is not None:
                    found += 1
                    added += q.enqueue(raw, profiles)
            except Exception as exc:
                log.info("Direct result unavailable type=%s", type(exc).__name__)
        complete(checkpoint)
    log.info("Direct tender discovery queries=%s found=%s enqueued=%s search_failures=%s", executed, found, added, failed)
    return found, added, failed
