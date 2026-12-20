import argparse
import asyncio
import json
from dataclasses import dataclass, field
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import Row, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from kansei import JobPosting, board_client, board_jobs, is_candidate
from kansei.config import settings
from kansei.db import Board, Crawl, engine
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
    discovered: int = 0
    brought_back: int = 0


@dataclass
class Report:
    crawls_read_before: list[str] = field(default_factory=list)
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


class FoundBoard(NamedTuple):
    source: str
    token: str
    crawl: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.token.lower())


def distinct_boards(crawl: str, urls: list[str]) -> list[FoundBoard]:
    boards: dict[tuple[str, str], FoundBoard] = {}
    for url in urls:
        board = board_of(url)
        if board is not None:
            found = FoundBoard(*board, crawl)
            boards.setdefault(found.key, found)
    return list(boards.values())


def known_boards(session: Session) -> dict[tuple[str, str], Row]:
    """Every board kansei has, removed and gone ones too, by source and lowercased token."""
    boards = session.execute(select(Board.id, Board.source, Board.token, Board.status))
    return {(board.source, board.token.lower()): board for board in boards}


def put_on_kansei(session: Session, answered: list[FoundBoard], report: Report) -> None:
    """Discover the new boards that answered and bring back the gone ones."""
    # Read again, since users may have added boards while the probes ran.
    known = known_boards(session)
    new = [found for found in answered if found.key not in known]
    if new:
        discovered = session.scalars(
            insert(Board).on_conflict_do_nothing().returning(Board.source),
            [{"source": found.source, "token": found.token, "discovered_in": found.crawl} for found in new],
        )
        for source in discovered:
            report.sources[source].discovered += 1
    known_ids = [known[found.key].id for found in answered if found.key in known]
    if known_ids:
        brought_back = session.scalars(
            update(Board)
            .where(Board.id.in_(known_ids), Board.status == "gone")
            .values(status="active", failing_since=None)
            .returning(Board.source)
        )
        for source in brought_back:
            report.sources[source].brought_back += 1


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


async def probe_new(
    session: Session, client: httpx.AsyncClient, found: list[FoundBoard], report: Report
) -> list[FoundBoard]:
    """Probe the boards kansei doesn't have, and gone ones, and return those that answered."""
    known = known_boards(session)
    # Ends the read, so the long probe holds no lock on boards.
    session.rollback()
    # A gone board is probed again, so that it can come back.
    to_probe = [board for board in found if board.key not in known or known[board.key].status == "gone"]
    limit = asyncio.Semaphore(settings.board_concurrency)
    results = await asyncio.gather(*(probe(client, limit, board.source, board.token) for board in to_probe))

    for board in found:
        report.sources[board.source].found += 1
    answered = []
    for board, jobs in zip(to_probe, results, strict=True):
        counts = report.sources[board.source]
        counts.probed += 1
        if jobs is None:
            continue
        answered.append(board)
        candidates = sum(is_candidate(job) for job in jobs)
        counts.answered += 1
        counts.with_candidates += candidates > 0
        counts.candidates += candidates
    return answered


async def discover(session: Session, client: httpx.AsyncClient, crawls: int, dry_run: bool) -> Report:
    report = Report()
    collections = (await index_get(client, COLLECTIONS)).raise_for_status().json()[:crawls]
    read_before = set(session.scalars(select(Crawl.id)))
    session.rollback()
    report.crawls_read_before = [collection["id"] for collection in collections if collection["id"] in read_before]

    seen: set[tuple[str, str]] = set()
    # Newest first, each crawl saved as it's done, so a run cut short keeps the crawls it finished.
    for collection in (collection for collection in collections if collection["id"] not in read_before):
        crawl = collection["id"]
        urls, complete = await crawl_urls(client, collection["cdx-api"])
        (report.crawls_read if complete else report.crawls_incomplete).append(crawl)
        found = [board for board in distinct_boards(crawl, urls) if board.key not in seen]
        seen.update(board.key for board in found)
        answered = await probe_new(session, client, found, report)
        if not dry_run:
            put_on_kansei(session, answered, report)
            if complete:
                session.add(Crawl(id=crawl))
            session.commit()
    return report


def show(report: Report, dry_run: bool) -> None:
    if report.crawls_read_before:
        print(f"skipped {len(report.crawls_read_before)} crawls read before: {', '.join(report.crawls_read_before)}")
    print(f"read {len(report.crawls_read)} crawls in full: {', '.join(report.crawls_read) or '(none)'}")
    for crawl in report.crawls_incomplete:
        print(f"  incomplete {crawl}: an index page kept failing, so the rest of its host was skipped")
    for source, counts in report.sources.items():
        print(
            f"{source}: {counts.found} tokens found, {counts.probed} probed, {counts.answered} answered, "
            f"{counts.with_candidates} boards with candidates, {counts.candidates} candidates"
            + ("" if dry_run else f", {counts.discovered} discovered, {counts.brought_back} brought back")
        )


async def amain(crawls: int, dry_run: bool) -> None:
    with Session(engine) as session:
        async with board_client() as client:
            show(await discover(session, client, crawls, dry_run), dry_run)


def main() -> None:
    parser = argparse.ArgumentParser(prog="kansei-discover", description="Find boards in Common Crawl's URL index.")
    parser.add_argument("--dry-run", action="store_true", help="probe and report, writing nothing")
    parser.add_argument("--crawls", type=int, default=12, help="how many of the newest crawls to consider, reading those not read before (default 12)")
    args = parser.parse_args()
    asyncio.run(amain(args.crawls, args.dry_run))
