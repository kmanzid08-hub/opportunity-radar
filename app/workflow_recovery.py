"""Lightweight Actions recovery scheduler; no database or AI credentials.

Used only from the repository's existing Actions environment. An automatic
dispatch still passes the destination workflow's independent duplicate gate.
"""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
import json
import os
from urllib.request import Request, urlopen

SCAN = "daily-tender-scan.yml"
DISCOVERY = "website-discovery.yml"
STEPS = {
    SCAN: ("scan", "Scan and qualify newly discovered opportunities with AI"),
    DISCOVERY: ("discover", "Discover and AI-evaluate Rwanda publisher websites"),
}
ACTIVE = {"queued", "in_progress", "waiting", "pending", "requested"}


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def cutoff_for(workflow, now):
    if workflow == SCAN:
        return min(now.replace(minute=0, second=0, microsecond=0), now-timedelta(minutes=30))
    if workflow == DISCOVERY:
        return min(now.replace(hour=now.hour-now.hour%2, minute=0, second=0, microsecond=0),
                   now-timedelta(minutes=45))
    raise ValueError("Unrecognized scheduled workflow")


def workflow_state(workflow, now, fetch):
    job_name, step_name = STEPS[workflow]
    cutoff = cutoff_for(workflow, now)
    runs = fetch(f"/workflows/{workflow}/runs?branch=main&per_page=30")["workflow_runs"]
    for run in runs:
        if run["status"] in ACTIVE:
            return "active"
    for run in runs:
        updated = parse_time(run.get("updated_at"))
        if updated is not None and updated < cutoff:
            continue
        jobs = fetch(f"/runs/{run['id']}/jobs?per_page=100")["jobs"]
        for job in jobs:
            if job.get("name") != job_name:
                continue
            for step in job.get("steps", []):
                if step.get("name") != step_name or step.get("conclusion") == "skipped":
                    continue
                started = parse_time(step.get("started_at"))
                if started is not None and started >= cutoff:
                    return "recent"
    return "due"


def decide(now, fetch):
    scan = workflow_state(SCAN, now, fetch)
    if scan == "due":
        return SCAN, scan, "wait_for_scan"
    if scan == "active":
        return None, scan, "wait_for_scan"
    discovery = workflow_state(DISCOVERY, now, fetch)
    return (DISCOVERY if discovery == "due" else None), scan, discovery


def main():
    base = os.environ["GITHUB_API_URL"] + "/repos/" + os.environ["GITHUB_REPOSITORY"] + "/actions"
    headers = {"Authorization": "Bearer " + os.environ["GH_TOKEN"],
               "Accept": "application/vnd.github+json", "Content-Type": "application/json"}

    def fetch(path):
        with urlopen(Request(base+path,headers=headers), timeout=15) as response:
            return json.load(response)

    # On API failure, fail closed; the separate hourly external watchdog
    # remains an additional recovery route.
    workflow, scan, discovery = decide(datetime.now(timezone.utc),fetch)
    print(f"Recovery watchdog: scan={scan} discovery={discovery} selected={workflow}")
    if workflow is not None:
        body = json.dumps({"ref":"main","inputs":{"watchdog":"true"}}).encode()
        with urlopen(Request(base+f"/workflows/{workflow}/dispatches",data=body,
                             headers=headers,method="POST"),timeout=15) as response:
            print(f"Recovery dispatch accepted workflow={workflow} HTTP={response.status}")


if __name__ == "__main__":
    main()
