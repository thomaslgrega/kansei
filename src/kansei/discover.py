import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from kansei import JobPosting, board_client, board_jobs, is_candidate
from kansei.config import settings
from kansei.db import Board, engine
from kansei.sources import (
    BOARD_HOSTS,
    HRMOS_BOARD,
    HRMOS_JOB,
    SLUG,
    SOURCES,
    NotABoard,
    hrmos_get,
    hrmos_headlines,
    parse_board_url,
)

COLLECTIONS = "https://index.commoncrawl.org/collinfo.json"
PREFIXES = ["boards.greenhouse.io", "job-boards.greenhouse.io", "jobs.lever.co", "jobs.ashbyhq.com", "hrmos.co/pages"]
RETRY_DELAYS = (5, 20, 60, 120)
INDEX_TIMEOUT = httpx.Timeout(120, pool=None)


@dataclass
class SourceReport:
    found: int = 0
    probed: int = 0
    answered: int = 0
    with_candidates: int = 0
    candidates: int = 0


@dataclass
class Report:
    crawls_read: list[str] = field(default_factory=list)
    crawls_incomplete: list[str] = field(default_factory=list)
    sources: dict[str, SourceReport] = field(default_factory=lambda: {source: SourceReport() for source in SOURCES})


async def index_get(client: httpx.AsyncClient, url: str, params: dict[str, str] | None = None) -> httpx.Response:
    for delay in RETRY_DELAYS:
        response = await client.get(url, params=params, timeout=INDEX_TIMEOUT)
        if response.status_code not in {503, 504}:
            return response
        await asyncio.sleep(delay)
    return await client.get(url, params=params, timeout=INDEX_TIMEOUT)


async def index_lines(client: httpx.AsyncClient, api: str, params: dict[str, str]) -> list[str]:
    response = await index_get(client, api, params)
    # The index answers 404 when a host has no captures.
    if response.status_code == 404:
        return []
    response.raise_for_status()
    return response.text.splitlines()


async def prefix_urls(client: httpx.AsyncClient, api: str, prefix: str, urls: list[str]) -> None:
    query = {"url": f"{prefix}/*", "output": "json", "fl": "url"}
    count = await index_lines(client, api, {**query, "showNumPages": "true"})
    pages = json.loads(count[0])["pages"] if count else 0
    for page in range(pages):
        lines = await index_lines(client, api, {**query, "page": str(page)})
        urls += [json.loads(line)["url"] for line in lines if line.strip()]


async def crawl_urls(client: httpx.AsyncClient, api: str) -> tuple[list[str], bool]:
    urls: list[str] = []
    complete = True
    for prefix in PREFIXES:
        try:
            await prefix_urls(client, api, prefix, urls)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            # Skips the rest of this host only, keeping the pages it read.
            complete = False
    return urls, complete


def board_of(url: str) -> tuple[str, str] | None:
    parts = urlsplit(url)
    if BOARD_HOSTS.get(parts.hostname or "") == "greenhouse" and parts.path.startswith("/embed/"):
        token = parse_qs(parts.query).get("for", [""])[0]
        return ("greenhouse", token) if SLUG.fullmatch(token) else None
    try:
        return parse_board_url(url)
    except NotABoard:
        return None


def distinct_boards(urls: list[str]) -> list[tuple[str, str]]:
    boards: dict[tuple[str, str], tuple[str, str]] = {}
    for url in urls:
        board = board_of(url)
        if board is not None:
            boards.setdefault((board[0], board[1].lower()), board)
    return list(boards.values())


async def hrmos_listing(client: httpx.AsyncClient, token: str) -> list[JobPosting] | None:
    try:
        page = await hrmos_get(client, HRMOS_BOARD.format(token=token))
    except httpx.HTTPError:
        return None
    headlines = hrmos_headlines(BeautifulSoup(page, "html.parser"), token)
    return [
        JobPosting(
            source="hrmos",
            token=token,
            id=job_id,
            title=headline,
            url=HRMOS_JOB.format(token=token, job_id=job_id),
            posted_at=None,
            location="",
            headline=headline,
        )
        for job_id, headline in headlines.items()
    ]


async def probe(client: httpx.AsyncClient, limit: asyncio.Semaphore, source: str, token: str) -> list[JobPosting] | None:
    async with limit:
        if source == "hrmos":
            return await hrmos_listing(client, token)
        return await board_jobs(client, source, token)


async def discover(session: Session, client: httpx.AsyncClient, crawls: int, dry_run: bool) -> Report:
    if not dry_run:
        raise NotImplementedError("discovery only does dry runs so far")
    report = Report()
    collections = (await index_get(client, COLLECTIONS)).raise_for_status().json()
    urls: list[str] = []
    for collection in collections[:crawls]:
        crawl_found, complete = await crawl_urls(client, collection["cdx-api"])
        urls += crawl_found
        (report.crawls_read if complete else report.crawls_incomplete).append(collection["id"])

    found = distinct_boards(urls)
    # A gone board is probed again, so that it can come back.
    known = {
        tuple(row)
        for row in session.execute(select(Board.source, func.lower(Board.token)).where(Board.status != "gone"))
    }
    # Ends the read, so the long probe holds no lock on boards.
    session.rollback()
    to_probe = [(source, token) for source, token in found if (source, token.lower()) not in known]
    limit = asyncio.Semaphore(settings.board_concurrency)
    results = await asyncio.gather(*(probe(client, limit, source, token) for source, token in to_probe))

    for source, _ in found:
        report.sources[source].found += 1
    for (source, _), jobs in zip(to_probe, results, strict=True):
        counts = report.sources[source]
        counts.probed += 1
        if jobs is None:
            continue
        candidates = sum(is_candidate(job) for job in jobs)
        counts.answered += 1
        counts.with_candidates += candidates > 0
        counts.candidates += candidates
    return report


def show(report: Report) -> None:
    print(f"read {len(report.crawls_read)} crawls in full: {', '.join(report.crawls_read) or '(none)'}")
    for crawl in report.crawls_incomplete:
        print(f"  incomplete {crawl}: an index page kept failing, so the rest of its host was skipped")
    for source, counts in report.sources.items():
        print(
            f"{source}: {counts.found} tokens found, {counts.probed} probed, {counts.answered} answered, "
            f"{counts.with_candidates} boards with candidates, {counts.candidates} candidates"
        )


async def amain(crawls: int, dry_run: bool) -> None:
    with Session(engine) as session:
        async with board_client() as client:
            show(await discover(session, client, crawls, dry_run))


def main() -> None:
    parser = argparse.ArgumentParser(prog="kansei-discover", description="Find boards in Common Crawl's URL index.")
    parser.add_argument("--dry-run", action="store_true", help="probe and report, writing nothing")
    parser.add_argument("--crawls", type=int, default=12, help="how many of the newest crawls to read (default 12)")
    args = parser.parse_args()
    if not args.dry_run:
        sys.exit("kansei-discover writes nothing yet: run it with --dry-run")
    asyncio.run(amain(args.crawls, args.dry_run))
