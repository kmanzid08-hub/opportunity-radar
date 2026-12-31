from __future__ import annotations

import os
import re
import time
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from urllib import robotparser
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup, Tag
from sqlalchemy import case, select

from app.database import SessionLocal
from app.models import Source
from app.schemas import RawOpportunity
from app.intelligence.provenance import observed_links
from app.scanners.base import BaseScanner
from app.scanners.pdf_text import extract_pdf_text


@dataclass(frozen=True, slots=True)
class SourceScanBatch:
    """One finished crawl whose listings are not yet acknowledged."""

    source_id: int
    source_name: str
    listings: tuple[RawOpportunity, ...]
    duration_seconds: float
    started_at: datetime
    crawl_succeeded: bool


class CompanyWebsiteScanner(BaseScanner):
    """
    Crawl approved organization websites and return possible opportunities.

    Scheduling behavior:

    - Each active approved source is scanned according to its
      configured scan_interval_hours.
    - Sources never scanned before are scanned immediately.
    - Higher-priority sources are scanned first.
    - Source health is recorded after every scan.
    - Repeatedly failing sources are automatically disabled.
    """

    source_name = "Company Websites"

    REQUEST_TIMEOUT = 12
    REQUEST_DELAY_SECONDS = 0.5

    MAX_SOURCES_PER_SCAN = 500
    MAX_PAGES_PER_SOURCE = 30
    MAX_CRAWL_DEPTH = 2

    FAILURE_DISABLE_THRESHOLD = 10

    # Adaptive source scheduling. Productive and healthy sources are
    # revisited more often; weak or failing sources consume less crawl time.
    VERY_HIGH_PRIORITY_SCAN_INTERVAL_HOURS = 6
    HIGH_PRIORITY_SCAN_INTERVAL_HOURS = 12
    DEFAULT_SCAN_INTERVAL_HOURS = 24
    LOW_PRIORITY_SCAN_INTERVAL_HOURS = 48
    VERY_LOW_PRIORITY_SCAN_INTERVAL_HOURS = 72

    RECENT_OPPORTUNITY_WINDOW_DAYS = 14
    STALE_OPPORTUNITY_WINDOW_DAYS = 60

    MIN_PAGE_TEXT_LENGTH = 80
    MAX_DESCRIPTION_LENGTH = 20_000

    USER_AGENT = (
        "OpportunityRadar/1.0 "
        "(public opportunity monitoring)"
    )

    DOCUMENT_EXTENSIONS = (
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
    )

    PAGE_LINK_TERMS = (
        # General opportunity navigation
        "opportunity",
        "opportunities",
        "business opportunity",
        "business opportunities",
        "contract",
        "contracts",

        # Procurement
        "tender",
        "tenders",
        "procurement",
        "bid",
        "bids",
        "bidding",
        "solicitation",

        # Formal procurement documents
        "request for proposal",
        "request for proposals",
        "request for quotation",
        "request for quotations",
        "expression of interest",
        "expressions of interest",
        "invitation to bid",
        "invitation for bids",
        "invitation to tender",

        # Abbreviations
        "rfp",
        "rfq",
        "eoi",
        "itb",
        "itt",
        "tor",

        # Proposal terminology
        "proposal",
        "proposals",
        "quotation",
        "quotations",

        # Consulting
        "consultancy",
        "consultancies",
        "consultant",
        "consulting",

        # Grants and funding
        "grant",
        "grants",
        "funding",
        "call for applications",
        "call for proposals",

        # Suppliers/vendors
        "supplier",
        "suppliers",
        "vendor",
        "vendors",
        "prequalification",
        "registration",
        "framework agreement",

        # Partnerships
        "partner",
        "partners",
        "partnership",
        "partnerships",
        "collaboration",

        # Careers can contain consulting assignments
        "career",
        "careers",
        "vacancy",
        "vacancies",
        "job",
        "jobs",

        # Generic notice areas
        "announcement",
        "announcements",
        "notice",
        "notices",
        "download",
        "downloads",
    )

    OPPORTUNITY_TERMS = (
        "request for proposal",
        "request for proposals",

        "request for quotation",
        "request for quotations",

        "request for expressions of interest",
        "request for expression of interest",

        "expression of interest",
        "expressions of interest",

        "invitation to bid",
        "invitation for bids",

        "invitation to tender",
        "invitation for tender",

        "tender notice",
        "procurement notice",
        "specific procurement notice",
        "general procurement notice",

        "terms of reference",

        "call for proposals",
        "call for applications",

        "call for consultants",
        "call for consultant",

        "framework agreement",

        "supplier registration",
        "vendor registration",
        "supplier prequalification",
        "vendor prequalification",
        "prequalification",

        "submission deadline",
        "application deadline",
        "proposal deadline",
        "bid deadline",
        "closing date",
        "deadline for submission",

        "applications are invited",
        "bids are invited",
        "proposals are invited",
        "quotations are invited",

        "eligible bidders",
        "qualified bidders",
        "interested bidders",

        "interested consultants",
        "interested firms",
        "qualified firms",
        "eligible firms",
        "interested companies",

        "service providers",
        "qualified service providers",

        "funding opportunity",
        "grant opportunity",

        "partnership opportunity",
        "partnership opportunities",
    )

    EXCLUDED_LINK_TERMS = (
        "login",
        "sign in",
        "sign-in",

        "privacy",
        "cookie",
        "terms and conditions",

        "facebook",
        "twitter",
        "linkedin",
        "instagram",
        "youtube",
        "whatsapp",

        "mailto:",
        "tel:",
        "javascript:",

        "logout",
        "my account",
        "shopping cart",
        "basket",
    )

    DEADLINE_PATTERNS = (
        # Common language in official procurement PDFs and scanned notices.
        # E.g. "shall be submitted ... no later than 12 November 2026".
        re.compile(
            r"\b(?:no later than|not later than|on or before|"
            r"submitted by|received by|submit by)\s+"
            r"(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:no later than|not later than|on or before|"
            r"submitted by|received by|submit by)\s+"
            r"(\d{1,2}[-/.]\d{1,2}[-/.]\d{4})",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:submission|application|bid|proposal|quotation)?"
            r"\s*deadline\s*:?\s*"
            r"(\d{1,2}[-/.]\d{1,2}[-/.]\d{4})",
            re.IGNORECASE,
        ),

        re.compile(
            r"\b(?:submission|application|bid|proposal|quotation)?"
            r"\s*deadline\s*:?\s*"
            r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})",
            re.IGNORECASE,
        ),

        re.compile(
            r"\b(?:submission|application|bid|proposal|quotation)?"
            r"\s*deadline\s*:?\s*"
            r"(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})",
            re.IGNORECASE,
        ),

        re.compile(
            r"\bclosing date\s*:?\s*"
            r"(\d{1,2}[-/.]\d{1,2}[-/.]\d{4})",
            re.IGNORECASE,
        ),

        re.compile(
            r"\bclosing date\s*:?\s*"
            r"(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})",
            re.IGNORECASE,
        ),

        re.compile(
            r"\bapplications? close(?:s|d)?\s*:?\s*"
            r"(\d{1,2}[-/.]\d{1,2}[-/.]\d{4})",
            re.IGNORECASE,
        ),

        re.compile(
            r"\bapplications? close(?:s|d)?\s*:?\s*"
            r"(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})",
            re.IGNORECASE,
        ),

        re.compile(
            r"\b(?:bids?|proposals?|quotations?)\s+"
            r"(?:close|closing|due)\s*:?\s*"
            r"(\d{1,2}[-/.]\d{1,2}[-/.]\d{4})",
            re.IGNORECASE,
        ),

        re.compile(
            r"\b(?:bids?|proposals?|quotations?)\s+"
            r"(?:close|closing|due)\s*:?\s*"
            r"(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})",
            re.IGNORECASE,
        ),
    )

    DATE_FORMATS = (
        "%d-%m-%Y",
        "%d/%m/%Y",
        "%d.%m.%Y",

        "%Y-%m-%d",
        "%Y/%m/%d",
        "%Y.%m.%d",

        "%d %B %Y",
        "%d %b %Y",

        "%B %d %Y",
        "%b %d %Y",
    )

    def __init__(self) -> None:
        self.session = requests.Session()

        self.session.headers.update(
            {
                "User-Agent": self.USER_AGENT,

                "Accept": (
                    "text/html,"
                    "application/xhtml+xml,"
                    "application/xml;q=0.9,"
                    "*/*;q=0.8"
                ),

                "Accept-Language": (
                    "en-GB,en;q=0.9"
                ),

                "Connection": (
                    "keep-alive"
                ),
            }
        )

        self.robot_parsers: dict[
            str,
            robotparser.RobotFileParser,
        ] = {}

    def scan(self) -> list[RawOpportunity]:
        """Backward-compatible collector for direct/manual scanner calls."""
        opportunities: dict[str, RawOpportunity] = {}
        for item in self.iter_opportunities():
            opportunities[item.source_url] = item
        print(
            "\nCompany website scan completed: "
            f"{len(opportunities)} unique possible listings",
            flush=True,
        )
        return list(opportunities.values())

    def iter_opportunities(self) -> Iterator[RawOpportunity]:
        """Legacy collector. Production uses acknowledged site batches."""
        seen_urls: set[str] = set()
        for batch in self.iter_source_batches():
            if not batch.crawl_succeeded:
                continue
            self.acknowledge_source(batch)
            for item in batch.listings:
                if item.source_url not in seen_urls:
                    seen_urls.add(item.source_url)
                    yield item

    def iter_source_batches(self, *, max_sources: int | None = None) -> Iterator[SourceScanBatch]:
        """Yield completed sites; the caller acknowledges them after AI work.

        An interrupted run leaves last_scanned_at unchanged so the site is due
        again next time. Already-processed notices use existing AI/URL caches.
        """
        from app.search_budget import blocked_keys
        self._cooldowns = blocked_keys()
        sources = self._get_sources()
        if max_sources is not None:
            sources = sources[:max(0, max_sources)]
        print(f"Selected {len(sources)} due organisation websites for scanning", flush=True)
        try:
            configured = int(os.getenv("WEBSITE_SCAN_WORKERS", "1"))
        except ValueError:
            configured = 1
        workers = max(1, min(configured, 8, len(sources) or 1))
        yield from self._iter_source_batches(sources, workers)

    def _iter_source_batches(
        self, sources: list[Source], workers: int
    ) -> Iterator[SourceScanBatch]:
        total = len(sources)
        if workers == 1:
            for number, source in enumerate(sources, start=1):
                yield self._crawl_source(source, number, total)
            return

        print(f"Scanning {total} sources with {workers} independent site crawlers", flush=True)

        def scan_in_worker(source: Source, number: int) -> SourceScanBatch:
            # Requests sessions must never be shared by worker threads.
            worker = type(self)()
            worker._cooldowns = getattr(self, "_cooldowns", set())
            return worker._crawl_source(source, number, total)

        remaining = iter(enumerate(sources, start=1))
        # Submit no more than twice the worker count: AI can be much slower
        # than crawling, and hundreds of buffered notices waste memory.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            in_flight: dict[Future[SourceScanBatch], Source] = {}

            def submit_next() -> None:
                item = next(remaining, None)
                if item is not None:
                    number, source = item
                    in_flight[pool.submit(scan_in_worker, source, number)] = source

            for _ in range(min(total, workers * 2)):
                submit_next()
            while in_flight:
                done, _ = wait(tuple(in_flight), return_when=FIRST_COMPLETED)
                for future in done:
                    source = in_flight.pop(future)
                    try:
                        batch = future.result()
                    except Exception as exc:
                        print(
                            f"  Source worker failed for {source.domain}: "
                            f"{type(exc).__name__}: {exc}", flush=True
                        )
                        batch = SourceScanBatch(
                            source_id=source.id,
                            source_name=source.organisation_name or source.domain,
                            listings=(),
                            duration_seconds=0.0,
                            started_at=datetime.now(timezone.utc),
                            crawl_succeeded=False,
                        )
                    # Keep workers busy during slow AI processing, while
                    # retaining a hard bound of twice the worker count.
                    submit_next()
                    yield batch

    def _crawl_source(
        self, source: Source, source_number: int, source_total: int
    ) -> SourceScanBatch:
        name = source.organisation_name or source.domain
        print(
            f"\nScanning organisation website {source_number}/{source_total}: {name}",
            flush=True,
        )
        started = time.perf_counter()
        started_at = self._record_scan_started(source.id)
        try:
            listings = self._scan_source(source)
        except Exception as exc:
            elapsed = time.perf_counter() - started
            response = getattr(exc, "response", None)
            self._record_scan_failure(
                source_id=source.id, duration_seconds=elapsed,
                http_status=getattr(response, "status_code", None),
                error_message=f"{type(exc).__name__}: {str(exc)[:350]}",
            )
            print(
                f"  Website scan failed for {source.domain}: {type(exc).__name__}",
                flush=True,
            )
            return SourceScanBatch(source.id, name, (), elapsed, started_at, False)

        elapsed = time.perf_counter() - started
        print(
            f"  Possible listings collected: {len(listings)} ({elapsed:.1f}s)",
            flush=True,
        )
        return SourceScanBatch(
            source.id, name, tuple(listings), elapsed, started_at, True
        )

    def acknowledge_source(self, batch: SourceScanBatch) -> None:
        """Mark the site scanned once all its listings were fully processed."""
        if batch.crawl_succeeded:
            self._record_scan_success(
                source_id=batch.source_id,
                duration_seconds=batch.duration_seconds,
                opportunities_found=len(batch.listings),
                expected_started_at=batch.started_at,
            )

    def _scan_one_source(
        self, source: Source, source_number: int, source_total: int
    ) -> list[RawOpportunity]:
        """Compatibility helper for direct callers."""
        batch = self._crawl_source(source, source_number, source_total)
        if batch.crawl_succeeded:
            self.acknowledge_source(batch)
        return list(batch.listings)

    def _get_sources(
        self,
    ) -> list[Source]:

        now = datetime.now(
            timezone.utc
        )

        with SessionLocal() as db:
            active_sources = db.scalars(
                select(
                    Source
                )
                .where(
                    Source.is_active.is_(
                        True
                    ),

                    Source.is_auto_disabled.is_(
                        False
                    ),
                )
            ).all()

            changed = False
            due_source_ids: list[int] = []

            recovery_only = os.getenv("SOURCE_SCAN_RECOVERY_ONLY", "").strip().lower() in {
                "true", "1", "yes", "on"
            }
            # A source whose last crawl started after its last recorded
            # completion was interrupted or had failed downstream AI work.
            # Retry these sites alone, even if the normal scan interval has
            # not elapsed. Never reset their checkpoint simply to force a run.
            for source in active_sources:
                # Job in Rwanda is handled by its dedicated listing parser.
                # Keep the source registered, but never submit its index pages
                # to generic publisher extraction.
                if self._normalise_domain(source.domain or urlparse(source.monitor_url or "").netloc) == "jobinrwanda.com":
                    continue
                # If a crawl completed but its downstream AI/matching failed,
                # its completion checkpoint remains older than the start.
                # Apply a short retry cooldown instead of repeatedly spending
                # the same provider quota on every hourly invocation.
                started = source.last_scan_started_at
                finished = source.last_scanned_at
                if started is not None:
                    if started.tzinfo is None:
                        started = started.replace(tzinfo=timezone.utc)
                    if finished is not None and finished.tzinfo is None:
                        finished = finished.replace(tzinfo=timezone.utc)
                    unfinished = finished is None or started > finished
                    if unfinished and now - started < timedelta(minutes=55):
                        continue
                if recovery_only:
                    started_at = source.last_scan_started_at
                    finished_at = source.last_scanned_at
                    if started_at is None:
                        continue
                    if started_at.tzinfo is None:
                        started_at = started_at.replace(tzinfo=timezone.utc)
                    if finished_at is not None and finished_at.tzinfo is None:
                        finished_at = finished_at.replace(tzinfo=timezone.utc)
                    if finished_at is not None and started_at <= finished_at:
                        continue
                    # Avoid reprocessing years-old interrupted scans.
                    if now - started_at > timedelta(hours=72):
                        continue

                if not source.is_approved:
                    source.is_approved = (
                        True
                    )

                    changed = True

                if (
                    not source.scan_interval_hours
                    or source.scan_interval_hours < 1
                ):
                    source.scan_interval_hours = (
                        self.DEFAULT_SCAN_INTERVAL_HOURS
                    )

                    changed = True

                recalculated_priority = (
                    self._calculate_priority(
                        source
                    )
                )

                if (
                    source.priority_score is None
                    or abs(
                        float(source.priority_score)
                        - recalculated_priority
                    ) >= 0.01
                ):
                    source.priority_score = (
                        recalculated_priority
                    )
                    changed = True

                recalculated_interval = (
                    self._calculate_scan_interval(
                        source
                    )
                )

                if (
                    source.scan_interval_hours
                    != recalculated_interval
                ):
                    source.scan_interval_hours = (
                        recalculated_interval
                    )
                    changed = True

                if recovery_only or self._source_is_due(
                    source,
                    now,
                ):
                    due_source_ids.append(
                        source.id
                    )

            if changed:
                db.commit()

            if not due_source_ids:
                return []

            limit = (
                min(self.MAX_SOURCES_PER_SCAN, 50)
                if recovery_only else (
                    max(1, min(50, int(os.getenv("WEBSITE_SCAN_BATCH_SIZE", "16"))))
                    if os.getenv("HOURLY_SCAN_MODE", "").lower() in {"true", "1", "yes"}
                    else self.MAX_SOURCES_PER_SCAN
                )
            )
            statement = (
                select(
                    Source
                )
                .where(
                    Source.id.in_(
                        due_source_ids
                    ),

                    Source.is_active.is_(
                        True
                    ),

                    Source.is_approved.is_(
                        True
                    ),

                    Source.is_auto_disabled.is_(
                        False
                    ),
                )
                .order_by(
                    # First-time crawls must not be delayed by a low
                    # initial website discovery confidence score.
                    case((Source.last_scanned_at.is_(None), 0), else_=1).asc(),
                    # Round-robin across runs: least recently completed sites
                    # move to the front, preventing starvation in small batches.
                    Source.last_scanned_at.asc(),
                    case((Source.last_scan_started_at.is_(None), 0), else_=1).asc(),
                    Source.last_scan_started_at.asc(),
                    Source.priority_score.desc(),
                    Source.confidence_score.desc(),
                    Source.organisation_name.asc(),
                )
            )
            if not recovery_only and os.getenv("BUSINESS_PRESCREEN", "").strip().lower() in {"1", "true", "yes", "on"}:
                from app.candidate_prescreen import business_source_order
                candidates = list(db.scalars(statement).all())
                if os.getenv("SOURCE_YIELD_RANKING", "").lower() in {"true", "1"}:
                    from app.source_yield import recent_yield, rank_sources
                    try:
                        return rank_sources(candidates, limit, recent_yield())
                    except Exception as exc:
                        print("Source quality ranking unavailable:", type(exc).__name__)
                return business_source_order(candidates, limit)
            return list(db.scalars(statement.limit(limit)).all())

    def _source_is_due(
        self,
        source: Source,
        now: datetime,
    ) -> bool:
        if source.last_scanned_at is None:
            return True

        last_scanned_at = source.last_scanned_at
        if last_scanned_at.tzinfo is None:
            last_scanned_at = last_scanned_at.replace(tzinfo=timezone.utc)

        # A daily GitHub cron may run earlier than yesterday's completion
        # time; exact 24-hour windows caused healthy sites to be skipped.
        # In scheduled daily mode, scan each healthy website once per Kigali
        # calendar day, regardless of its old priority-based hour interval.
        daily_mode = os.getenv("DAILY_SOURCE_SCAN", "").strip().lower() in {
            "true", "1", "yes", "on"
        }
        if daily_mode and int(source.consecutive_failures or 0) < 4:
            kigali = ZoneInfo("Africa/Kigali")
            return (
                last_scanned_at.astimezone(kigali).date()
                < now.astimezone(kigali).date()
            )

        # Retain adaptive backoff for repeatedly failing websites and for
        # non-scheduled manual scanner usage.
        interval_hours = int(
            source.scan_interval_hours or self.DEFAULT_SCAN_INTERVAL_HOURS
        )
        return now >= last_scanned_at + timedelta(hours=interval_hours)


    def _scan_source(
        self,
        source: Source,
    ) -> list[RawOpportunity]:

        start_url = self._normalise_url(
            source.monitor_url
        )

        if not start_url:
            return []

        base_domain = self._normalise_domain(
            source.domain
            or urlparse(
                start_url
            ).netloc
        )

        if not base_domain:
            return []
        if base_domain == "jobinrwanda.com":
            return []  # dedicated scanner owns this domain


        queue: list[
            tuple[
                str,
                int,
            ]
        ] = [
            (
                start_url,
                0,
            )
        ]

        # A search engine may discover a publisher through a direct tender
        # PDF, before its announcements section is indexed. Seed the scan
        # with that same-domain notice rather than discarding the evidence.
        search_document = self._normalise_url(source.discovered_from)
        if (
            search_document
            and self._is_document_url(search_document)
            and self._is_same_domain(search_document, base_domain)
            and search_document != start_url
        ):
            queue.append((search_document, 0))

        base_url = self._normalise_url(
            source.base_url
        )

        if (
            base_url
            and base_url != start_url
        ):
            queue.append(
                (
                    base_url,
                    0,
                )
            )

        visited: set[str] = set()

        possible_opportunities: dict[
            str,
            RawOpportunity,
        ] = {}

        try:
            max_pages = int(os.getenv("WEBSITE_MAX_PAGES_PER_SOURCE", str(self.MAX_PAGES_PER_SOURCE)))
            time_budget = float(os.getenv("WEBSITE_CRAWL_BUDGET_SECONDS", "0"))
        except ValueError:
            max_pages, time_budget = self.MAX_PAGES_PER_SOURCE, 0
        max_pages = max(2, min(40, max_pages))
        time_budget = max(0.0, min(240.0, time_budget))
        site_started = time.perf_counter()

        while queue and len(visited) < max_pages:
            if time_budget and time.perf_counter() - site_started >= time_budget:
                print(
                    f"  Crawl budget reached at {len(visited)} pages "
                    f"({time_budget:.0f}s)",
                    flush=True,
                )
                break
            current_url, depth = (
                queue.pop(0)
            )

            current_url = (
                self._normalise_url(
                    current_url
                )
            )

            if (
                not current_url
                or current_url in visited
            ):
                continue

            if not self._is_same_domain(
                current_url,
                base_domain,
            ):
                continue

            from app.search_budget import key_for, block, cooldown, now
            blocked = getattr(self, "_cooldowns", set())
            host_key = "host:" + (urlparse(current_url).hostname or "")
            if key_for(current_url) in blocked or key_for(host_key) in blocked:
                continue

            if not self._can_fetch(
                current_url
            ):
                print(
                    "  Skipped by robots.txt: "
                    f"{current_url}"
                )

                continue

            visited.add(
                current_url
            )

            if self._is_document_url(
                current_url
            ):
                document_opportunity = (
                    self._build_document_opportunity(
                        url=current_url,

                        organisation_name=(
                            source.organisation_name
                        ),

                        source_name=(
                            source.organisation_name
                            or source.domain
                        ),
                    )
                )

                if (
                    document_opportunity
                    is not None
                ):
                    possible_opportunities[
                        current_url
                    ] = document_opportunity

                continue

            try:
                soup = self._get_soup(
                    current_url
                )

            except requests.RequestException as exc:
                response = getattr(exc, "response", None)
                status = getattr(response, "status_code", 0)
                if status in (403, 404, 410, 429):
                    target = host_key if status == 429 else current_url
                    blocked.add(key_for(target))
                    block(target, cooldown(status, response.headers.get("Retry-After"), now()))
                    if status == 429:
                        print("  Publisher rate limited. Deferring remaining pages.")
                        break
                    if current_url == start_url and status in (404, 410):
                        root = self._normalise_url(urlparse(start_url)._replace(
                            path="/", params="", query="", fragment="").geturl())
                        if root and root not in visited:
                            queue.insert(0, (root, 0))
                print(
                    "  Could not load page: "
                    f"{current_url}"
                )

                print(
                    "    "
                    f"{type(exc).__name__}: "
                    f"{exc}"
                )

                continue

            page_opportunity = (
                self._build_page_opportunity(
                    soup=soup,

                    page_url=current_url,

                    organisation_name=(
                        source.organisation_name
                    ),

                    source_name=(
                        source.organisation_name
                        or source.domain
                    ),
                )
            )

            if page_opportunity is not None:
                possible_opportunities[
                    current_url
                ] = page_opportunity

            if depth < self.MAX_CRAWL_DEPTH:
                for discovered_url in (
                    self._extract_relevant_links(
                        soup=soup,
                        page_url=current_url,
                        base_domain=base_domain,
                    )
                ):
                    if (
                        discovered_url
                        not in visited
                    ):
                        queue.append(
                            (
                                discovered_url,
                                depth + 1,
                            )
                        )

            self._wait_between_requests()

        print(
            "  Pages visited: "
            f"{len(visited)}"
        )

        return list(
            possible_opportunities.values()
        )

    def _build_page_opportunity(
        self,
        soup: BeautifulSoup,
        page_url: str,
        organisation_name: str | None,
        source_name: str,
    ) -> RawOpportunity | None:

        from app.intelligence.notice_evidence import table_submission_dates
        lot_dates = table_submission_dates(soup)
        if lot_dates and max(lot_dates) < date.today():
            return None  # Every explicitly listed lot is past its submission date.

        title = self._extract_title(
            soup
        )

        description = (
            self._extract_description(
                soup
            )
        )

        combined_text = (
            self._clean_text(
                f"{title} {description}"
            )
        )

        # An index page is useful for discovery, not a single notice.
        if not title or self._is_navigation_title(title):
            return None
        # A short repost may explicitly point to one original notice.
        # Keep that provenance without fetching the linked page here.
        linked_repost = self._is_short_linked_repost(title, description, soup)
        if not linked_repost and (
            not self._looks_like_opportunity(combined_text)
            or not self._has_listing_evidence(title, description, soup)
        ):
            return None

        return RawOpportunity(
            organisation_name=(
                organisation_name
                or source_name
            ),

            title=(
                title[:500]
            ),

            source_name=(
                source_name[:100]
            ),

            source_url=(
                page_url
            ),
            outgoing_links=observed_links(soup, page_url),

            description=(
                description[
                    :self.MAX_DESCRIPTION_LENGTH
                ]
                if description
                else title
            ),

            deadline=(
                self._extract_deadline(
                    combined_text
                )
            ),
        )

    def _build_document_opportunity(
        self,
        url: str,
        organisation_name: str | None,
        source_name: str,
    ) -> RawOpportunity | None:
        title = self._title_from_url(url)
        if not title:
            return None

        # Extract the actual notice text. Filename-only records previously
        # lost deadlines, scope and eligibility, especially for audit ToRs.
        document_text = ""
        if urlparse(url).path.lower().endswith(".pdf"):
            try:
                document_text = extract_pdf_text(self.session, url)
            except requests.RequestException as exc:
                print(
                    f"  PDF download unavailable: {type(exc).__name__} "
                    f"for {url[:250]}"
                )
            except Exception as exc:
                print(f"  PDF text unavailable: {type(exc).__name__}")

        combined_text = self._clean_text(
            f"{title} {url} {document_text}"
        )
        if not self._looks_like_opportunity(combined_text):
            return None

        description = (
            document_text
            if document_text
            else f"Potential opportunity document on {source_name}: {title}. "
                 "The document text was not extractable; verify the original PDF."
        )
        return RawOpportunity(
            organisation_name=organisation_name or source_name,
            title=title[:500],
            source_name=source_name[:100],
            source_url=url,
            description=description[: self.MAX_DESCRIPTION_LENGTH],
            deadline=self._extract_deadline(combined_text),
        )

    def _extract_relevant_links(
        self,
        soup: BeautifulSoup,
        page_url: str,
        base_domain: str,
    ) -> list[str]:

        scored_links: dict[
            str,
            int,
        ] = {}

        for anchor in soup.find_all(
            "a",
            href=True,
        ):
            if not isinstance(
                anchor,
                Tag,
            ):
                continue

            raw_href = self._clean_text(
                anchor.get(
                    "href"
                )
            )

            link_text = self._clean_text(
                anchor.get_text(
                    " ",
                    strip=True,
                )
            )

            if not raw_href:
                continue

            absolute_url = (
                self._normalise_url(
                    urljoin(
                        page_url,
                        raw_href,
                    )
                )
            )

            if (
                not absolute_url
                or not self._is_same_domain(
                    absolute_url,
                    base_domain,
                )
            ):
                continue

            link_information = (
                self._clean_text(
                    f"{link_text} "
                    f"{urlparse(absolute_url).path}"
                )
                .lower()
            )

            if any(
                term in link_information
                for term
                in self.EXCLUDED_LINK_TERMS
            ):
                continue

            score = (
                self._link_relevance_score(
                    link_information
                )
            )

            if self._is_document_url(
                absolute_url
            ):
                if score < 1:
                    continue

                score += 5

            elif score < 1:
                continue

            previous_score = (
                scored_links.get(
                    absolute_url
                )
            )

            if (
                previous_score is None
                or score > previous_score
            ):
                scored_links[
                    absolute_url
                ] = score

        ordered_links = sorted(
            scored_links.items(),
            key=lambda item: item[1],
            reverse=True,
        )

        return [
            url
            for url, _score
            in ordered_links
        ]

    def _link_relevance_score(
        self,
        link_information: str,
    ) -> int:

        score = sum(
            1
            for term
            in self.PAGE_LINK_TERMS
            if term
            in link_information
        )

        strong_terms = (
            "request for proposal",
            "request for quotation",
            "expression of interest",
            "invitation to bid",
            "invitation to tender",
            "terms of reference",
            "procurement",
            "tender",
            "supplier registration",
            "vendor registration",
            "prequalification",
            "call for proposals",
            "call for applications",
        )

        for term in strong_terms:
            if term in link_information:
                score += 3

        return score

    def _looks_like_opportunity(
        self,
        text: str,
    ) -> bool:

        lowered_text = (
            text.lower()
        )

        if (
            len(
                lowered_text
            )
            < self.MIN_PAGE_TEXT_LENGTH
        ):
            return False

        return any(
            term in lowered_text
            for term
            in self.OPPORTUNITY_TERMS
        )

    @staticmethod
    def _is_navigation_title(title: str) -> bool:
        normalized = " ".join(title.casefold().split()).strip(" :-|")
        return normalized in {
            "main navigation", "navigation", "menu", "home", "jobs", "tenders",
            "procurement", "opportunities", "careers", "latest jobs", "latest tenders",
            "vacancies", "consultancy", "consultancies", "announcements", "notices",
            "downloads", "search", "search results", "skip to main content",
        }

    def _is_short_linked_repost(self, title: str, description: str, soup: BeautifulSoup) -> bool:
        if len(description) >= self.MIN_PAGE_TEXT_LENGTH:
            return False
        heading = title.casefold()
        if not (
            re.match(r"^(rfp|rfq|eoi)\s+\S", heading)
            or any(term in heading for term in self.OPPORTUNITY_TERMS)
        ):
            return False
        links = [
            anchor for anchor in soup.select("main a[href], article a[href]")
            if not anchor.find_parent(["nav", "header", "footer", "aside"])
        ]
        if len(links) != 1:
            return False
        anchor = links[0]
        label = self._clean_text(anchor.get_text(" ", strip=True)).casefold()
        if label not in {"original notice", "official notice", "original tender notice"}:
            return False
        try:
            target = urlparse(str(anchor.get("href", "")))
            return target.scheme in {"http", "https"} and bool(target.hostname)
        except ValueError:
            return False

    def _has_listing_evidence(self, title: str, description: str, soup: BeautifulSoup) -> bool:
        # A specific notice heading or a genuine detail body is required;
        # generic index headings alone must never become opportunities.
        if self._is_navigation_title(title):
            return False
        if not description or len(description) < self.MIN_PAGE_TEXT_LENGTH:
            return False
        # Pages linking to several different notices are discovery indexes,
        # unless their own heading identifies a specific procurement.
        heading = title.casefold()
        specific = any(term in heading for term in self.OPPORTUNITY_TERMS)
        if not specific:
            notice_links = {
                anchor.get("href")
                for anchor in soup.select("main a[href], article a[href]")
                if anchor.get("href") and any(
                    term in self._clean_text(anchor.get_text(" ", strip=True)).casefold()
                    for term in self.OPPORTUNITY_TERMS
                )
            }
            if len(notice_links) >= 3:
                return False
        return True

    def _extract_title(
        self,
        soup: BeautifulSoup,
    ) -> str:

        for selector in (
            "main h1", "article h1", ".page-title", ".entry-title",
            ".post-title", ".tender-title", ".opportunity-title",
            ".procurement-title", "h1", "main h2", "article h2", "h2",
        ):
            for element in soup.select(selector):
                if element.find_parent(["nav", "header", "footer", "aside"]) or element.find_parent(attrs={"role": "navigation"}):
                    continue
                title = self._clean_text(element.get_text(" ", strip=True))
                if title and not self._is_navigation_title(title):
                    return title

        og_title = soup.select_one(
            'meta[property="og:title"]'
        )

        if og_title is not None:
            title = self._clean_text(
                og_title.get(
                    "content"
                )
            )

            if title and not self._is_navigation_title(title):
                return title

        if soup.title is not None:
            title = self._clean_text(soup.title.get_text(" ", strip=True))
            if not self._is_navigation_title(title):
                return title

        return ""

    def _extract_description(
        self,
        soup: BeautifulSoup,
    ) -> str:

        for selector in (
            "article",
            "main",
            ".entry-content",
            ".post-content",
            ".page-content",
            ".tender-description",
            ".opportunity-description",
            ".procurement-description",
            ".content",
            "body",
        ):
            element = (
                soup.select_one(
                    selector
                )
            )

            if element is None:
                continue

            copied = BeautifulSoup(
                str(
                    element
                ),
                "html.parser",
            )

            for unwanted in copied.select(
                "script, "
                "style, "
                "nav, "
                "form, "
                "footer, "
                "header, "
                "aside, "
                "noscript, "
                "iframe, "
                ".menu, "
                ".navigation, "
                "[role=navigation], "
                "[aria-hidden=true], "
                ".breadcrumb, "
                ".social-share, "
                ".share, "
                ".sidebar"
            ):
                unwanted.decompose()

            description = (
                self._clean_text(
                    copied.get_text(
                        " ",
                        strip=True,
                    )
                )
            )

            if (
                len(
                    description
                )
                >= self.MIN_PAGE_TEXT_LENGTH
            ):
                return description

        meta_description = (
            soup.select_one(
                'meta[name="description"]'
            )
        )

        if meta_description is not None:
            return self._clean_text(
                meta_description.get(
                    "content"
                )
            )

        return ""

    def _extract_deadline(
        self,
        text: str,
    ) -> date | None:

        cleaned_text = (
            self._clean_text(
                text
            )
        )

        for pattern in self.DEADLINE_PATTERNS:
            match = pattern.search(
                cleaned_text
            )

            if match:
                parsed_date = (
                    self._parse_date(
                        match.group(1)
                    )
                )

                if parsed_date is not None:
                    return parsed_date

        return None

    def _parse_date(
        self,
        value: str,
    ) -> date | None:

        cleaned_value = (
            self._clean_text(
                value
            )
        )

        cleaned_value = re.sub(
            r"(\d)(st|nd|rd|th)\b",
            r"\1",
            cleaned_value,
            flags=re.IGNORECASE,
        ).replace(
            ",",
            "",
        )

        for date_format in self.DATE_FORMATS:
            try:
                return datetime.strptime(
                    cleaned_value,
                    date_format,
                ).date()

            except ValueError:
                continue

        return None

    def _get_soup(
        self,
        url: str,
    ) -> BeautifulSoup:

        response = (
            self.session.get(
                url,
                timeout=(
                    self.REQUEST_TIMEOUT
                ),
            )
        )

        response.raise_for_status()

        content_type = (
            response.headers.get(
                "Content-Type",
                "",
            )
            .lower()
        )

        if (
            "text/html"
            not in content_type
            and "application/xhtml+xml"
            not in content_type
        ):
            raise requests.RequestException(
                "URL did not return HTML"
            )

        return BeautifulSoup(
            response.text,
            "html.parser",
        )

    def _can_fetch(self, url: str) -> bool:
        """Honor robots.txt without unbounded urllib network waits.

        RobotFileParser.read() uses urllib's implicit global timeout and
        could hold the entire daily scan indefinitely on a stalled website.
        A bounded requests fetch makes site crawling predictable.
        """
        parsed = urlparse(url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        parser = self.robot_parsers.get(robots_url)
        if parser is None:
            parser = robotparser.RobotFileParser()
            parser.set_url(robots_url)
            try:
                with self.session.get(
                    robots_url,
                    timeout=(3, 5),
                    allow_redirects=True,
                    stream=True,
                ) as response:
                    if response.status_code == 200:
                        # robots files are normally small. Avoid arbitrary
                        # downloads from untrusted or misconfigured sites.
                        content = response.raw.read(100_001, decode_content=True)
                        if len(content) > 100_000:
                            parser.parse(["User-agent: *", "Disallow: /"])
                        else:
                            parser.parse(content.decode("utf-8", errors="replace").splitlines())
                    elif response.status_code in {404, 410}:
                        parser.parse([])
                    else:
                        # If robots cannot be checked, avoid a speculative
                        # crawl; retry the source on a later scheduled run.
                        parser.parse(["User-agent: *", "Disallow: /"])
            except requests.RequestException:
                parser.parse(["User-agent: *", "Disallow: /"])
            self.robot_parsers[robots_url] = parser
        try:
            return parser.can_fetch(self.USER_AGENT, url)
        except Exception:
            return False

    def _record_scan_started(
        self,
        source_id: int,
    ) -> datetime:

        now = datetime.now(
            timezone.utc
        )

        with SessionLocal() as db:
            source = db.get(
                Source,
                source_id,
            )

            if source is None:
                return now

            # Starting a crawl is not a completed AI-processed scan.
            source.last_scan_started_at = now
            db.commit()
        return now

    def _record_scan_success(
        self,
        *,
        source_id: int,
        duration_seconds: float,
        opportunities_found: int,
        expected_started_at: datetime | None = None,
    ) -> None:

        now = datetime.now(
            timezone.utc
        )

        with SessionLocal() as db:
            source = db.get(
                Source,
                source_id,
            )

            if source is None:
                return

            if expected_started_at is not None:
                # Prevent duplicate or out-of-order scan acknowledgements.
                started = source.last_scan_started_at
                if started is None:
                    return
                if started.tzinfo is None:
                    started = started.replace(tzinfo=timezone.utc)
                expected = expected_started_at
                if expected.tzinfo is None:
                    expected = expected.replace(tzinfo=timezone.utc)
                if started != expected:
                    return
                last_success = source.last_successful_scan_at
                if last_success is not None:
                    if last_success.tzinfo is None:
                        last_success = last_success.replace(tzinfo=timezone.utc)
                    if last_success >= started:
                        return

            source.last_scanned_at = (
                now
            )

            source.last_successful_scan_at = (
                now
            )

            source.last_scan_duration_seconds = (
                round(
                    duration_seconds,
                    3,
                )
            )

            source.last_http_status = (
                200
            )

            source.consecutive_failures = (
                0
            )

            source.is_auto_disabled = (
                False
            )

            source.disabled_reason = (
                None
            )

            if opportunities_found > 0:
                source.total_opportunities_found = (
                    int(
                        source.total_opportunities_found
                        or 0
                    )
                    + opportunities_found
                )

                source.last_opportunity_found_at = (
                    now
                )

            source.priority_score = (
                self._calculate_priority(
                    source
                )
            )

            source.scan_interval_hours = (
                self._calculate_scan_interval(
                    source
                )
            )

            db.commit()

    def _record_scan_failure(
        self,
        *,
        source_id: int,
        duration_seconds: float,
        http_status: int | None,
        error_message: str,
    ) -> None:

        now = datetime.now(
            timezone.utc
        )

        with SessionLocal() as db:
            source = db.get(
                Source,
                source_id,
            )

            if source is None:
                return

            source.last_scanned_at = (
                now
            )

            source.last_scan_duration_seconds = (
                round(
                    duration_seconds,
                    3,
                )
            )

            source.last_http_status = (
                http_status
            )

            source.consecutive_failures = (
                int(
                    source.consecutive_failures
                    or 0
                )
                + 1
            )

            if (
                source.consecutive_failures
                >= self.FAILURE_DISABLE_THRESHOLD
            ):
                source.is_active = (
                    False
                )

                source.is_auto_disabled = (
                    True
                )

                source.disabled_reason = (
                    "Automatically disabled after "
                    f"{source.consecutive_failures} "
                    "consecutive scan failures. "
                    "Latest error: "
                    f"{error_message[:300]}"
                )

            source.priority_score = (
                self._calculate_priority(
                    source
                )
            )

            source.scan_interval_hours = (
                self._calculate_scan_interval(
                    source
                )
            )

            db.commit()

    def _calculate_priority(
        self,
        source: Source,
    ) -> float:
        """
        Calculate a source-health priority score.

        Discovery confidence and URL relevance provide the stable base.
        Recent opportunity production raises priority, while stale production
        and repeated failures reduce it. This prevents a source from remaining
        permanently high priority because of old historical results.
        """

        score = (
            float(
                source.confidence_score
                or 0
            )
            * 0.50
        )

        score += (
            float(
                source.url_relevance_score
                or 0
            )
            * 0.20
        )

        total_found = int(
            source.total_opportunities_found
            or 0
        )

        # Lifetime productivity matters, but is deliberately capped so old
        # historical results cannot dominate source health forever.
        score += min(
            total_found * 1.25,
            15.0,
        )

        now = datetime.now(
            timezone.utc
        )

        last_opportunity_found_at = (
            source.last_opportunity_found_at
        )

        if last_opportunity_found_at is not None:
            if last_opportunity_found_at.tzinfo is None:
                last_opportunity_found_at = (
                    last_opportunity_found_at.replace(
                        tzinfo=timezone.utc
                    )
                )

            opportunity_age = (
                now
                - last_opportunity_found_at
            )

            if opportunity_age <= timedelta(
                days=self.RECENT_OPPORTUNITY_WINDOW_DAYS
            ):
                score += 15.0

            elif opportunity_age <= timedelta(
                days=self.STALE_OPPORTUNITY_WINDOW_DAYS
            ):
                score += 7.5

            else:
                score -= 7.5

        elif source.last_successful_scan_at:
            # A healthy source that has never produced anything should slowly
            # give way to more productive sources.
            score -= 5.0

        failures = int(
            source.consecutive_failures
            or 0
        )

        score -= min(
            failures * 7.5,
            45.0,
        )

        if (
            source.last_successful_scan_at
            and failures == 0
        ):
            score += 5.0

        if source.is_auto_disabled:
            score = 0.0

        return max(
            0.0,
            min(
                round(
                    score,
                    2,
                ),
                100.0,
            ),
        )

    def _calculate_scan_interval(
        self,
        source: Source,
    ) -> int:
        """
        Choose how frequently a source should be scanned.

        The interval is intentionally derived from existing Source fields so
        no schema migration is required.
        """

        if source.is_auto_disabled or not source.is_active:
            return self.VERY_LOW_PRIORITY_SCAN_INTERVAL_HOURS

        failures = int(
            source.consecutive_failures
            or 0
        )

        if failures >= 7:
            return self.VERY_LOW_PRIORITY_SCAN_INTERVAL_HOURS

        if failures >= 4:
            return self.LOW_PRIORITY_SCAN_INTERVAL_HOURS

        priority = float(
            source.priority_score
            if source.priority_score is not None
            else self._calculate_priority(source)
        )

        now = datetime.now(
            timezone.utc
        )

        recently_productive = False

        if source.last_opportunity_found_at is not None:
            last_found = (
                source.last_opportunity_found_at
            )

            if last_found.tzinfo is None:
                last_found = last_found.replace(
                    tzinfo=timezone.utc
                )

            recently_productive = (
                now - last_found
                <= timedelta(
                    days=self.RECENT_OPPORTUNITY_WINDOW_DAYS
                )
            )

        if (
            priority >= 85
            and recently_productive
            and failures == 0
        ):
            return (
                self
                .VERY_HIGH_PRIORITY_SCAN_INTERVAL_HOURS
            )

        if (
            priority >= 70
            and failures == 0
        ):
            return (
                self
                .HIGH_PRIORITY_SCAN_INTERVAL_HOURS
            )

        if priority >= 45:
            return self.DEFAULT_SCAN_INTERVAL_HOURS

        if priority >= 25:
            return self.LOW_PRIORITY_SCAN_INTERVAL_HOURS

        return (
            self
            .VERY_LOW_PRIORITY_SCAN_INTERVAL_HOURS
        )

    def _is_document_url(
        self,
        url: str,
    ) -> bool:

        return (
            urlparse(
                url
            )
            .path
            .lower()
            .endswith(
                self.DOCUMENT_EXTENSIONS
            )
        )

    def _is_same_domain(
        self,
        url: str,
        expected_domain: str,
    ) -> bool:

        actual_domain = (
            self._normalise_domain(
                urlparse(
                    url
                ).netloc
            )
        )

        expected_domain = (
            self._normalise_domain(
                expected_domain
            )
        )

        if (
            not actual_domain
            or not expected_domain
        ):
            return False

        return (
            actual_domain
            == expected_domain
            or actual_domain.endswith(
                f".{expected_domain}"
            )
            or expected_domain.endswith(
                f".{actual_domain}"
            )
        )

    def _normalise_url(
        self,
        url: str | None,
    ) -> str:

        cleaned_url = (
            self._clean_text(
                url
            )
        )

        if not cleaned_url:
            return ""

        if cleaned_url.startswith(
            "//"
        ):
            cleaned_url = (
                f"https:{cleaned_url}"
            )

        if not cleaned_url.startswith(
            (
                "http://",
                "https://",
            )
        ):
            cleaned_url = (
                f"https://{cleaned_url}"
            )

        parsed = urlparse(
            cleaned_url
        )

        if not parsed.netloc:
            return ""

        normalised_path = (
            parsed.path.rstrip("/")
            or "/"
        )

        return urlunparse(
            (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                normalised_path,
                "",
                parsed.query,
                "",
            )
        )

    def _normalise_domain(
        self,
        domain: str | None,
    ) -> str:

        cleaned_domain = (
            self._clean_text(
                domain
            )
            .lower()
        )

        if not cleaned_domain:
            return ""

        if "://" in cleaned_domain:
            cleaned_domain = (
                urlparse(
                    cleaned_domain
                ).netloc
            )

        cleaned_domain = (
            cleaned_domain
            .split(":")[0]
        )

        if cleaned_domain.startswith(
            "www."
        ):
            cleaned_domain = (
                cleaned_domain[4:]
            )

        return cleaned_domain.rstrip(
            "."
        )

    def _title_from_url(
        self,
        url: str,
    ) -> str:

        filename = (
            urlparse(
                url
            )
            .path
            .rstrip("/")
            .split("/")[-1]
        )

        if not filename:
            return ""

        for extension in (
            self.DOCUMENT_EXTENSIONS
        ):
            if filename.lower().endswith(
                extension
            ):
                filename = filename[
                    :-len(
                        extension
                    )
                ]

                break

        filename = re.sub(
            r"[_\-]+",
            " ",
            filename,
        )

        filename = re.sub(
            r"\s+",
            " ",
            filename,
        )

        return (
            filename
            .strip()
            .title()
        )

    def _wait_between_requests(
        self,
    ) -> None:

        if (
            self.REQUEST_DELAY_SECONDS
            > 0
        ):
            time.sleep(
                self.REQUEST_DELAY_SECONDS
            )

    @staticmethod
    def _clean_text(
        value: object,
    ) -> str:

        if value is None:
            return ""

        text = (
            str(
                value
            )
            .replace(
                "\xa0",
                " ",
            )
        )

        return re.sub(
            r"\s+",
            " ",
            text,
        ).strip()
