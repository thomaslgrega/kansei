import argparse
import asyncio
import gzip
import json
import zlib
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit
from weakref import WeakKeyDictionary

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import Row, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from kansei import BOARD_ERRORS, JobPosting, board_client, is_candidate, read_board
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
INDEXES = "https://data.commoncrawl.org/cc-index/collections/{crawl}/indexes/{file}"
# Each host's SURT prefix, the form the index files sort by.
PREFIXES = {
    "boards.greenhouse.io": "io,greenhouse,boards)/",
    "job-boards.greenhouse.io": "io,greenhouse,job-boards)/",
    "jobs.lever.co": "co,lever,jobs)/",
    "jobs.ashbyhq.com": "com,ashbyhq,jobs)/",
    "hrmos.co/pages": "co,hrmos)/pages",
}
RETRY_DELAYS = (5, 20, 60, 120)
COMMON_CRAWL_TIMEOUT = httpx.Timeout(120, pool=None)
READ_ERRORS = (httpx.HTTPError, OSError, EOFError, zlib.error, ValueError, KeyError, TypeError)


@dataclass
class SourceReport:
    found: int = 0
    probed: int = 0
    answered: int = 0
    failures: Counter[str] = field(default_factory=Counter)
    with_candidates: int = 0
    candidates: int = 0
    discovered: int = 0
    brought_back: int = 0


@dataclass
class Report:
    crawls_read_before: list[str] = field(default_factory=list)
    crawls_read: list[str] = field(default_factory=list)
    # Each crawl not read in full, with the hosts, or its cluster.idx, that failed.
    crawls_incomplete: dict[str, list[str]] = field(default_factory=dict)
    sources: dict[str, SourceReport] = field(default_factory=lambda: {source: SourceReport() for source in SOURCES})


@asynccontextmanager
async def common_crawl_get(
    client: httpx.AsyncClient, url: str, headers: dict[str, str] | None = None
) -> AsyncIterator[httpx.Response]:
    for delay in (*RETRY_DELAYS, None):
        async with client.stream("GET", url, headers=headers, timeout=COMMON_CRAWL_TIMEOUT) as response:
            if response.status_code not in {503, 504} or delay is None:
                yield response.raise_for_status()
                return
        await asyncio.sleep(delay)


class Block(NamedTuple):
    """A byte range of one cdx file: one gzip member, or a run of them."""

    file: str
    offset: int
    length: int


async def prefix_blocks(client: httpx.AsyncClient, crawl: str) -> dict[str, list[Block]]:
    """The blocks of the crawl's index that can hold each host's lines, read from its cluster.idx."""
    blocks: dict[str, list[Block]] = {host: [] for host in PREFIXES}
    async with common_crawl_get(client, INDEXES.format(crawl=crawl, file="cluster.idx")) as response:
        async for line in response.aiter_lines():
            if not line:
                continue
            key_and_time, file, offset, length, _ = line.split("\t")
            key = key_and_time.split(" ", 1)[0]
            block = Block(file, int(offset), int(length))
            for host, prefix in PREFIXES.items():
                # A host's lines can start in the last block whose first key sorts before its prefix.
                if key < prefix:
                    blocks[host] = [block]
                elif key.startswith(prefix):
                    blocks[host].append(block)
    return blocks


def ranges(blocks: list[Block]) -> list[Block]:
    joined: list[Block] = []
    for block in blocks:
        if joined and joined[-1].file == block.file and joined[-1].offset + joined[-1].length == block.offset:
            joined[-1] = joined[-1]._replace(length=joined[-1].length + block.length)
        else:
            joined.append(block)
    return joined


async def block_urls(client: httpx.AsyncClient, crawl: str, block: Block, prefix: str) -> list[str]:
    byte_range = {"Range": f"bytes={block.offset}-{block.offset + block.length - 1}"}
    async with common_crawl_get(client, INDEXES.format(crawl=crawl, file=block.file), byte_range) as response:
        lines = gzip.decompress(await response.aread()).decode().splitlines()
    urls = []
    for line in lines:
        key, _, capture = line.split(" ", 2)
        if key.startswith(prefix):
            urls.append(json.loads(capture)["url"])
    return urls


async def crawl_urls(client: httpx.AsyncClient, crawl: str) -> tuple[list[str], list[str]]:
    try:
        blocks = await prefix_blocks(client, crawl)
    except READ_ERRORS:
        return [], ["cluster.idx"]
    urls: list[str] = []
    failed = []
    for host, prefix in PREFIXES.items():
        try:
            for block in ranges(blocks[host]):
                urls += await block_urls(client, crawl, block, prefix)
        except READ_ERRORS:
            # Skips the rest of this host only, keeping the blocks it read.
            failed.append(host)
    return urls, failed


def board_of(url: str) -> tuple[str, str] | None:
    parts = urlsplit(url)
    if parts.path == "/robots.txt":
        return None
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


async def hrmos_listing(client: httpx.AsyncClient, token: str) -> list[JobPosting]:
    page = await hrmos_get(client, HRMOS_BOARD.format(token=token))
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


def failure_reason(error: Exception) -> str:
    match error:
        case httpx.HTTPStatusError():
            return f"HTTP {error.response.status_code}"
        case httpx.TimeoutException():
            return "timeout"
        case _:
            return type(error).__name__


# Greenhouse answers 429 past 500 requests a minute from one address, so discovery sends 480.
GREENHOUSE_INTERVAL = 60 / 480
# Keyed by client so the pace holds from one crawl to the next.
GREENHOUSE_NEXT_TURN: WeakKeyDictionary[httpx.AsyncClient, float] = WeakKeyDictionary()


async def greenhouse_turn(client: httpx.AsyncClient) -> None:
    now = asyncio.get_running_loop().time()
    turn = max(now, GREENHOUSE_NEXT_TURN.get(client, now))
    GREENHOUSE_NEXT_TURN[client] = turn + GREENHOUSE_INTERVAL
    await asyncio.sleep(turn - now)


async def probe(
    client: httpx.AsyncClient, limit: asyncio.Semaphore, source: str, token: str
) -> list[JobPosting] | Exception:
    async with limit:
        try:
            if source == "hrmos":
                return await hrmos_listing(client, token)
            if source == "greenhouse":
                await greenhouse_turn(client)
            return await read_board(client, source, token)
        except BOARD_ERRORS as error:
            return error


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
    for board, result in zip(to_probe, results, strict=True):
        counts = report.sources[board.source]
        counts.probed += 1
        if isinstance(result, Exception):
            counts.failures[failure_reason(result)] += 1
            continue
        answered.append(board)
        candidates = sum(is_candidate(job) for job in result)
        counts.answered += 1
        counts.with_candidates += candidates > 0
        counts.candidates += candidates
    return answered


async def discover(session: Session, client: httpx.AsyncClient, crawls: int, dry_run: bool) -> Report:
    report = Report()
    async with common_crawl_get(client, COLLECTIONS) as response:
        collections = json.loads(await response.aread())[:crawls]
    read_before = set(session.scalars(select(Crawl.id)))
    session.rollback()
    report.crawls_read_before = [collection["id"] for collection in collections if collection["id"] in read_before]

    seen: set[tuple[str, str]] = set()
    # Newest first, each crawl saved as it's done, so a run cut short keeps the crawls it finished.
    for collection in (collection for collection in collections if collection["id"] not in read_before):
        crawl = collection["id"]
        urls, failed = await crawl_urls(client, crawl)
        if failed:
            report.crawls_incomplete[crawl] = failed
        else:
            report.crawls_read.append(crawl)
        found = [board for board in distinct_boards(crawl, urls) if board.key not in seen]
        seen.update(board.key for board in found)
        answered = await probe_new(session, client, found, report)
        if not dry_run:
            put_on_kansei(session, answered, report)
            if not failed:
                session.add(Crawl(id=crawl))
            session.commit()
    return report


def show(report: Report, dry_run: bool) -> None:
    if report.crawls_read_before:
        print(f"skipped {len(report.crawls_read_before)} crawls read before: {', '.join(report.crawls_read_before)}")
    print(f"read {len(report.crawls_read)} crawls in full: {', '.join(report.crawls_read) or '(none)'}")
    for crawl, hosts in report.crawls_incomplete.items():
        print(f"  incomplete {crawl}: reading {', '.join(hosts)} kept failing")
    for source, counts in report.sources.items():
        reasons = ", ".join(f"{reason}: {count}" for reason, count in counts.failures.most_common())
        print(
            f"{source}: {counts.found} tokens found, {counts.probed} probed, {counts.answered} answered, "
            f"{counts.failures.total()} failed{f' ({reasons})' if reasons else ''}, "
            f"{counts.with_candidates} boards with candidates, {counts.candidates} candidates"
            + ("" if dry_run else f", {counts.discovered} discovered, {counts.brought_back} brought back")
        )


async def amain(crawls: int, dry_run: bool) -> None:
    with Session(engine) as session:
        async with board_client() as client:
            show(await discover(session, client, crawls, dry_run), dry_run)


def main() -> None:
    parser = argparse.ArgumentParser(prog="kansei-discover", description="Find boards in Common Crawl's URL index files.")
    parser.add_argument("--dry-run", action="store_true", help="probe and report, writing nothing")
    parser.add_argument("--crawls", type=int, default=12, help="how many of the newest crawls to consider, reading those not read before (default 12)")
    args = parser.parse_args()
    asyncio.run(amain(args.crawls, args.dry_run))
