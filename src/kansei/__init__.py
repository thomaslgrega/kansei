import asyncio
import hashlib
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched, zip_longest
from typing import Literal, NamedTuple

import httpx
from openai import AsyncOpenAI
from openai.types.responses import ParsedResponse
from pydantic import BaseModel, HttpUrl, ValidationError
from sqlalchemy import (
    ARRAY,
    ColumnElement,
    Text,
    cast,
    delete,
    exists,
    func,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import InstrumentedAttribute, Session

from kansei.config import settings
from kansei.db import (
    OPEN_FOR,
    Board,
    BoardSource,
    Extraction,
    Follow,
    HrmosPage,
    Posting,
    engine,
)
from kansei.llm import PostingFacts, cost_usd, extract, openai_client, prompt_snapshot
from kansei.sources import (
    ASHBY_PAGES,
    GREENHOUSE,
    HRMOS_JOB,
    SOURCES,
    HrmosListing,
    NameAndLogo,
    fetch_hrmos_job,
    fetch_hrmos_listing,
    fetch_name_and_logo,
    fetch_posting,
    fetch_url,
    is_engineering,
)


class JobPosting(BaseModel):
    source: BoardSource | Literal["url"]
    token: str
    id: str
    title: str
    url: HttpUrl
    posted_at: datetime | None
    location: str
    company_name: str | None = None
    description: str | None = None
    headline: str | None = None


def is_candidate(posting: JobPosting | Posting) -> bool:
    in_japan = re.compile(
        r"japan|tokyo|osaka|kyoto|fukuoka|nagoya|yokohama|sapporo|kobe"
        r"|日本|東京|大阪|京都|福岡|名古屋|横浜|札幌|神戸|北海道|県",
        re.IGNORECASE,
    )
    open_remote = re.compile(r"anywhere|worldwide|global|apac|asia", re.IGNORECASE)
    location = posting.location.strip()
    reachable = (
        in_japan.search(location)
        or open_remote.search(location)
        or (posting.source == "hrmos" and not location)
    )
    engineering = is_engineering(posting.title) or is_engineering(posting.headline or "")
    return bool(engineering and reachable)


GONE_AFTER = timedelta(days=7)


def not_since_a_day(column: InstrumentedAttribute[datetime | None], now: datetime) -> ColumnElement[bool]:
    return or_(column.is_(None), column <= now - timedelta(hours=24))


def boards_to_fetch(session: Session, now: datetime) -> list[str]:
    if settings.boards is not None:
        return settings.boards
    has_listed = exists().where(
        Posting.source == Board.source, Posting.token == Board.token, Posting.last_seen_at > now - OPEN_FOR
    )
    has_follower = exists().where(Follow.board_id == Board.id)
    due = not_since_a_day(Board.last_read_at, now)
    boards = session.scalars(
        select(Board).where(Board.status == "active", or_(has_listed, has_follower, due)).order_by(Board.id)
    )
    return [f"{board.source}:{board.token}" for board in boards]


def board_in(boards: Iterable[str]) -> ColumnElement[bool]:
    # Two arrays, because Postgres runs out of stack on a list of thousands of pairs.
    pairs = [board.split(":", 1) for board in boards]
    sources, tokens = (cast([pair[n] for pair in pairs], ARRAY(Text)) for n in (0, 1))
    return tuple_(Board.source, Board.token).in_(select(func.unnest(sources), func.unnest(tokens)))


def record_reads(
    session: Session, results: dict[str, object], now: datetime, unfinished: Iterable[str] = ()
) -> list[str]:
    """Stamp the boards read and track their failed reads; return the boards that went gone.

    An unfinished board isn't stamped, so the next run reads it again.
    """
    failed = [board for board, result in results.items() if isinstance(result, Exception)]
    succeeded = [board for board, result in results.items() if not isinstance(result, Exception)]
    session.execute(update(Board).where(board_in(results.keys() - set(unfinished))).values(last_read_at=now))
    session.execute(update(Board).where(board_in(succeeded)).values(failing_since=None))
    session.execute(
        update(Board).where(board_in(failed)).values(failing_since=func.coalesce(Board.failing_since, now))
    )
    gone = session.execute(
        update(Board)
        .where(board_in(failed), Board.status == "active", Board.failing_since <= now - GONE_AFTER)
        .values(status="gone")
        .returning(Board.id, Board.source, Board.token)
    )
    return [f"{source}:{token}" for _, source, token in sorted(gone)]


def boards_to_backfill(session: Session, now: datetime, cap: int) -> list[Board]:
    """Boards missing a name or logo, never-tried ones first, then the ones tried longest ago, up to the cap."""
    return list(session.scalars(
        select(Board)
        .where(
            or_(Board.name.is_(None), Board.logo_url.is_(None)),
            Board.status == "active",
            not_since_a_day(Board.name_and_logo_tried_at, now),
        )
        .order_by(Board.name_and_logo_tried_at.asc().nulls_first(), Board.id)
        .limit(cap)
    ))


def remove_board(session: Session, board: str) -> None:
    source, _, token = board.partition(":")
    board_id = session.scalar(
        update(Board)
        .where(Board.source == source, Board.token == token)
        .values(status="removed")
        .returning(Board.id)
    )
    if board_id is None:
        raise LookupError(f"no board {board} on kansei")
    session.execute(delete(Follow).where(Follow.board_id == board_id))


async def fetch_names_and_logos(client: httpx.AsyncClient, boards: list[Board]) -> dict[Board, NameAndLogo]:
    async def fetch(board: Board) -> NameAndLogo:
        missing = {"name": board.name is None, "logo": board.logo_url is None}
        return await fetch_name_and_logo(
            client, board.source, board.token, [detail for detail in missing if missing[detail]]
        )

    return dict(zip(boards, await asyncio.gather(*(fetch(board) for board in boards))))


def save_names_and_logos(session: Session, found: dict[Board, NameAndLogo], now: datetime) -> None:
    ids = [board.id for board in found]
    session.execute(update(Board).where(Board.id.in_(ids)).values(name_and_logo_tried_at=now))
    for board, (name, logo, _) in found.items():
        if name is not None:
            session.execute(
                update(Board).where(Board.id == board.id, Board.name.is_(None)).values(name=name)
            )
        if logo is not None:
            session.execute(
                update(Board).where(Board.id == board.id, Board.logo_url.is_(None)).values(logo_url=logo)
            )


def failure_summary(failures: Counter[str]) -> str:
    reasons = ", ".join(f"{reason}: {count}" for reason, count in failures.most_common())
    return f"{failures.total()} failed{f' ({reasons})' if reasons else ''}"


def names_and_logos_report(found: dict[Board, NameAndLogo]) -> list[str]:
    lines = []
    for source in SOURCES:
        answers = [answer for board, answer in found.items() if board.source == source]
        for detail in ("name", "logo"):
            got = sum(getattr(answer, detail) is not None for answer in answers)
            failures = Counter(answer.failures[detail] for answer in answers if detail in answer.failures)
            if got or failures:
                lines.append(f"{source} {detail}s: {got} found, {failure_summary(failures)}")
    return lines


def board_client() -> httpx.AsyncClient:
    # Requests past the cap wait for a connection, with no pool timeout, so a long queue doesn't fail them.
    return httpx.AsyncClient(
        timeout=httpx.Timeout(settings.request_timeout, pool=None),
        limits=httpx.Limits(max_connections=settings.board_concurrency),
        # Its own connections, so a paced request whose turn has come doesn't queue behind other sources.
        mounts={
            "https://*.greenhouse.io": httpx.AsyncHTTPTransport(
                limits=httpx.Limits(max_connections=GREENHOUSE.concurrency)
            ),
            "https://jobs.ashbyhq.com": httpx.AsyncHTTPTransport(
                limits=httpx.Limits(max_connections=ASHBY_PAGES.concurrency)
            ),
        },
    )


async def fetch_boards[T](
    client: httpx.AsyncClient,
    boards: list[str],
    sources: dict[str, Callable[[httpx.AsyncClient, str], Awaitable[T]]],
) -> dict[str, T | Exception]:
    async def read(board: str) -> T | Exception:
        source, token = board.split(":", 1)
        [result] = await asyncio.gather(sources[source](client, token), return_exceptions=True)
        # A failed read's traceback would keep the board's whole response in memory.
        return result.with_traceback(None) if isinstance(result, Exception) else result

    return dict(zip(boards, await asyncio.gather(*(read(board) for board in boards))))


async def fetch_all(boards: list[str]) -> dict[str, list[dict] | Exception]:
    async with board_client() as client:
        return await fetch_boards(client, boards, SOURCES)


def validate(jobs: list[dict]) -> tuple[list[JobPosting], list[tuple[int, str]]]:
    passed, failed = [], []
    for job in jobs:
        try:
            passed.append(JobPosting.model_validate(job))
        except ValidationError as exc:
            failed.append((job.get("id", "unknown"), exc.errors()[0]["msg"]))
    return passed, failed


class BoardRead(NamedTuple):
    """One board's candidates, and how many of all its postings passed validation and failed it."""

    candidates: list[JobPosting]
    passed: int
    failed: int


def keep_candidates(passed: list[JobPosting], failed: int) -> BoardRead:
    return BoardRead([job for job in passed if is_candidate(job)], len(passed), failed)


def keeping_candidates(
    fetch: Callable[[httpx.AsyncClient, str], Awaitable[list[dict]]],
) -> Callable[[httpx.AsyncClient, str], Awaitable[BoardRead]]:
    async def read(client: httpx.AsyncClient, token: str) -> BoardRead:
        passed, failed = validate(await fetch(client, token))
        return keep_candidates(passed, len(failed))

    return read


BOARD_ERRORS = (httpx.HTTPError, ValueError, KeyError, TypeError)


async def read_board(client: httpx.AsyncClient, source: str, token: str) -> list[JobPosting]:
    return validate(await SOURCES[source](client, token))[0]


async def board_jobs(client: httpx.AsyncClient, source: str, token: str) -> list[JobPosting] | None:
    try:
        return await read_board(client, source, token)
    except BOARD_ERRORS:
        return None


class HrmosPosting(NamedTuple):
    token: str
    id: str
    headline: str

    @property
    def url(self) -> str:
        return HRMOS_JOB.format(token=self.token, job_id=self.id)


def pages_to_open(on_boards: list[HrmosPosting], pages: dict[str, HrmosPage], cap: int) -> list[HrmosPosting]:
    """New and changed postings in turn across boards, then the ones read longest ago, up to the cap."""
    new_or_changed: defaultdict[str, list[HrmosPosting]] = defaultdict(list)
    unchanged = []
    for posting in on_boards:
        page = pages.get(posting.url)
        if page is None or page.headline != posting.headline:
            new_or_changed[posting.token].append(posting)
        else:
            unchanged.append(posting)
    first = [
        posting for turn in zip_longest(*new_or_changed.values()) for posting in turn if posting is not None
    ]
    return (first + sorted(unchanged, key=lambda posting: pages[posting.url].read_at))[:cap]


def hrmos_pages(session: Session, on_boards: list[HrmosPosting]) -> dict[str, HrmosPage]:
    urls = [posting.url for posting in on_boards]
    return {page.url: page for page in session.scalars(select(HrmosPage).where(HrmosPage.url.in_(urls)))}


def stored_hrmos_jobs(session: Session, on_boards: list[HrmosPosting]) -> dict[str, JobPosting]:
    """Rebuild each posting from its row, without its text."""
    rows = session.execute(
        select(Posting.url, Posting.title, Posting.location, Posting.posted_at, Posting.headline)
        .outerjoin(HrmosPage, HrmosPage.url == Posting.url)
        .where(
            Posting.source == "hrmos",
            Posting.token.in_({posting.token for posting in on_boards}),
            # A row older than its page's last read stopped being a candidate at that read.
            or_(HrmosPage.url.is_(None), Posting.last_seen_at >= HrmosPage.read_at),
        )
    )
    stored = {row.url: row for row in rows}
    return {
        posting.url: JobPosting(
            source="hrmos",
            token=posting.token,
            id=posting.id,
            title=row.title,
            url=row.url,
            posted_at=row.posted_at,
            location=row.location,
            headline=row.headline,
        )
        for posting in on_boards
        if (row := stored.get(posting.url)) is not None
    }


@dataclass
class HrmosRead:
    """One run's read of the HRMOS boards. Postings, pages and jobs are keyed by URL."""

    listing_pages: int
    by_board: dict[str, list[HrmosPosting]]
    pages: dict[str, HrmosPage]
    opened: list[HrmosPosting]
    fetched: dict[str, JobPosting]
    stored: dict[str, JobPosting]

    def jobs(self, board: str) -> list[JobPosting]:
        urls = [posting.url for posting in self.by_board[board]]
        return [job for url in urls if (job := self.fetched.get(url) or self.stored.get(url))]

    def unfinished(self) -> list[str]:
        """The boards with a new posting whose page is still unread."""
        return [
            board
            for board, postings in self.by_board.items()
            if any(posting.url not in self.pages and posting.url not in self.fetched for posting in postings)
        ]

    def report(self) -> str:
        new = sum(posting.url not in self.pages for postings in self.by_board.values() for posting in postings)
        opened_new = sum(posting.url not in self.pages for posting in self.opened)
        return (
            f"hrmos: {len(self.by_board)} boards, {self.listing_pages} listing pages, "
            f"{len(self.opened)} job pages opened ({opened_new} new, {len(self.opened) - opened_new} refreshed), "
            f"{new - opened_new} new postings left waiting"
        )


async def read_hrmos(client: httpx.AsyncClient, listings: dict[str, HrmosListing], cap: int) -> HrmosRead:
    by_board = {
        board: [
            HrmosPosting(board.removeprefix("hrmos:"), job_id, headline)
            for job_id, headline in listing.engineering_headlines.items()
        ]
        for board, listing in listings.items()
    }
    on_boards = [posting for postings in by_board.values() for posting in postings]
    with Session(engine) as session:
        pages = hrmos_pages(session, on_boards)
        stored = stored_hrmos_jobs(session, on_boards)
    opened = pages_to_open(on_boards, pages, cap)
    jobs = await asyncio.gather(
        *(fetch_hrmos_job(client, posting.token, posting.id, posting.headline) for posting in opened)
    )
    fetched = {posting.url: job for posting, raw in zip(opened, jobs) for job in validate([raw])[0]}
    return HrmosRead(sum(listing.pages for listing in listings.values()), by_board, pages, opened, fetched, stored)


def save_hrmos_pages(session: Session, hrmos: HrmosRead, read_at: datetime) -> None:
    # A failed page keeps its old headline, so a changed posting is still changed next run.
    rows = [
        {
            "url": posting.url,
            "headline": posting.headline if posting.url in hrmos.fetched else hrmos.pages[posting.url].headline,
            "read_at": read_at,
        }
        for posting in hrmos.opened
        if posting.url in hrmos.fetched or posting.url in hrmos.pages
    ]
    for batch in batched(rows, 1000):
        statement = insert(HrmosPage).values(batch)
        session.execute(statement.on_conflict_do_update(
            index_elements=[HrmosPage.url],
            set_={"headline": statement.excluded.headline, "read_at": statement.excluded.read_at},
        ))


def save_postings(session: Session, jobs: list[JobPosting], seen_at: datetime) -> dict[str, int]:
    rows = [
        {
            "url": str(job.url),
            "source": job.source,
            "token": job.token,
            "title": job.title,
            "location": job.location,
            "posted_at": job.posted_at,
            "company_name": job.company_name,
            "headline": job.headline,
            "first_seen_at": seen_at,
            "last_seen_at": seen_at,
        }
        for job in jobs
    ]
    ids = {}
    # Postgres takes at most 65,535 parameters in one statement.
    for batch in batched(rows, 1000):
        statement = insert(Posting).values(batch)
        statement = statement.on_conflict_do_update(
            index_elements=[Posting.url],
            set_={
                "title": statement.excluded.title,
                "location": statement.excluded.location,
                "posted_at": statement.excluded.posted_at,
                "company_name": statement.excluded.company_name,
                "headline": statement.excluded.headline,
                "last_seen_at": statement.excluded.last_seen_at,
            },
        ).returning(Posting.url, Posting.id)
        ids |= {url: posting_id for url, posting_id in session.execute(statement)}
    return ids


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def extracted(session: Session, model: str, prompt_sha: str) -> set[tuple[int, str]]:
    statement = select(Extraction.posting_id, Extraction.text_sha256).where(
        Extraction.model == model,
        Extraction.prompt_sha == prompt_sha,
    )
    return {(posting_id, text_sha256) for posting_id, text_sha256 in session.execute(statement)}


def extraction_cap(session: Session, now: datetime, max_postings: int, daily_limit: int) -> tuple[int, int]:
    """Return how many extractions this run may send, and how many the daily limit has left."""
    used = session.scalar(
        select(func.count()).select_from(Extraction).where(Extraction.created_at >= now - timedelta(hours=24))
    )
    left = max(0, daily_limit - used)
    return min(max_postings, left), left


def pending_extractions(
    texts: dict[str, str | Exception],
    ids: dict[str, int],
    cached: set[tuple[int, str]],
    cap: int,
) -> tuple[dict[str, str], int]:
    pending = [
        (url, text)
        for url, text in texts.items()
        if not isinstance(text, Exception) and (ids[url], sha256(text)) not in cached
    ]
    return dict(pending[:cap]), len(pending)


def show(facts: PostingFacts) -> None:
    print(f"  japanese: {facts.japanese_required}, level {facts.japanese_level}, jlpt {facts.jlpt}")
    print(f"            {facts.japanese_as_written or '(says nothing)'}")
    print(f"  remote:   {facts.remote_policy}")
    print(f"  specialties: {', '.join(facts.specialties) or '(none)'}")
    print(f"  skills:   {', '.join(facts.must_have_skills) or '(none)'}")
    print(f"  summary:  {facts.role_summary}")


async def model_input(http: httpx.AsyncClient, job: JobPosting) -> str:
    posting = job.description if job.description is not None else await fetch_posting(http, job.token, job.id)
    return f"{job.title}\n\n{posting}"


async def fetch_texts(client: httpx.AsyncClient, jobs: list[JobPosting]) -> list[str | Exception]:
    return await asyncio.gather(
        *(model_input(client, job) for job in jobs),
        return_exceptions=True,
    )


async def extract_one(
    llm: AsyncOpenAI,
    limit: asyncio.Semaphore,
    text: str,
) -> tuple[ParsedResponse[PostingFacts], float]:
    async with limit:
        started = time.perf_counter()
        response = await extract(llm, text)
        return response, time.perf_counter() - started


async def extract_batch(
    todo: dict[str, str],
) -> dict[str, tuple[ParsedResponse[PostingFacts], float] | Exception]:
    if not todo:
        return {}
    limit = asyncio.Semaphore(settings.llm_concurrency)
    llm = openai_client()
    results = await asyncio.gather(
        *(extract_one(llm, limit, text) for text in todo.values()),
        return_exceptions=True,
    )
    return dict(zip(todo, results))


async def amain() -> None:
    # The lock lasts as long as this transaction, so Postgres drops it if the run dies.
    with Session(engine) as session, session.begin():
        if not session.scalar(select(func.pg_try_advisory_xact_lock(func.hashtextextended("ingest", 0)))):
            print("another ingest run is still going, so this one stops without fetching anything")
            return
        async with board_client() as client:
            await ingest(client)


async def ingest(client: httpx.AsyncClient) -> None:
    now = datetime.now(UTC)
    with Session(engine) as session:
        to_backfill = boards_to_backfill(session, now, settings.name_and_logo_boards_per_run)
    found = await fetch_names_and_logos(client, to_backfill)
    with Session(engine) as session, session.begin():
        save_names_and_logos(session, found, now)
    for line in names_and_logos_report(found):
        print(line)
    for board, answer in found.items():
        if "name" in answer.failures:
            print(f"  no company name for {board.source}:{board.token}")

    with Session(engine) as session:
        to_fetch = boards_to_fetch(session, now)
    started = time.perf_counter()
    readers = {source: keeping_candidates(fetch) for source, fetch in SOURCES.items()}
    results = await fetch_boards(client, to_fetch, readers | {"hrmos": fetch_hrmos_listing})

    boards = {t: r for t, r in results.items() if not isinstance(r, Exception)}
    failed = {t: r for t, r in results.items() if isinstance(r, Exception)}

    hrmos = await read_hrmos(
        client,
        {board: result for board, result in boards.items() if isinstance(result, HrmosListing)},
        settings.hrmos_pages_per_run,
    )
    elapsed = time.perf_counter() - started

    total_passed = 0
    total_failed = len(hrmos.opened) - len(hrmos.fetched)
    candidates: list[JobPosting] = []

    for board, result in boards.items():
        read = keep_candidates(hrmos.jobs(board), failed=0) if board in hrmos.by_board else result
        total_passed += read.passed
        total_failed += read.failed
        candidates += read.candidates

    with Session(engine) as session, session.begin():
        gone = record_reads(session, results, now, hrmos.unfinished())
        seen_at = datetime.now(UTC)
        ids = save_postings(session, candidates, seen_at)
        save_hrmos_pages(session, hrmos, seen_at)

    total = total_passed + total_failed
    print(f"{total} jobs from {len(boards)}/{len(results)} boards in {elapsed:.2f}s")
    for token, exc in failed.items():
        print(f"  skipped {token}: {type(exc).__name__}")
    for board in gone:
        print(f"  gone {board}: every read failed for {GONE_AFTER.days} days")
    print(f"{total_passed} validated, {total_failed} invalid")
    print(hrmos.report())

    # An HRMOS posting rebuilt from its row has no text to extract.
    with_text = [job for job in candidates if job.source != "hrmos" or job.description is not None]
    texts = dict(zip((str(job.url) for job in with_text), await fetch_texts(client, with_text)))
    for url, text in texts.items():
        if isinstance(text, Exception):
            print(f"    could not fetch {url}: {type(text).__name__}")
    fetched = sum(not isinstance(text, Exception) for text in texts.values())

    prompt_sha, _ = prompt_snapshot()
    with Session(engine) as session:
        before = extracted(session, settings.openai_model, prompt_sha)
        cap, left = extraction_cap(
            session, datetime.now(UTC), settings.llm_max_postings, settings.llm_daily_limit
        )
    todo, pending_count = pending_extractions(texts, ids, before, cap)
    print(
        f"{len(candidates)} candidates, {len(candidates) - len(with_text)} kept from their rows, "
        f"{fetched - pending_count} already extracted with "
        f"{settings.openai_model} and prompt {prompt_sha}, {pending_count} need the model, "
        f"sending {len(todo)} (LLM_MAX_POSTINGS={settings.llm_max_postings}, "
        f"{left} of LLM_DAILY_LIMIT={settings.llm_daily_limit} unused in the last 24 hours)"
    )

    started = time.perf_counter()
    summaries = await extract_batch(todo)
    wall = time.perf_counter() - started

    done = {url: r for url, r in summaries.items() if not isinstance(r, Exception)}
    errors = {url: r for url, r in summaries.items() if isinstance(r, Exception)}

    with Session(engine) as session, session.begin():
        session.add_all(
            Extraction(
                posting_id=ids[url],
                text=todo[url],
                text_sha256=sha256(todo[url]),
                model=settings.openai_model,
                prompt_sha=prompt_sha,
                facts=response.output_parsed.model_dump(mode="json"),
            )
            for url, (response, _) in done.items()
        )

    print(f"{len(done)}/{len(summaries)} summarized in {wall:.1f}s")
    for url, exc in errors.items():
        code = getattr(exc, "code", None) or ""
        print(f"    failed {url}: {type(exc).__name__} {code}")

    if len(done) < 2:
        return

    costs = [cost_usd(response.usage, response.model) for response, _ in done.values()]
    usages = [response.usage for response, _ in done.values()]
    print(
        f"tokens: {sum(u.input_tokens for u in usages)} in "
        f"({sum(u.input_tokens_details.cached_tokens for u in usages)} cached), "
        f"{sum(u.output_tokens for u in usages)} out "
        f"({sum(u.output_tokens_details.reasoning_tokens for u in usages)} reasoning)"
    )
    latencies = [seconds for _, seconds in done.values()]
    p95 = statistics.quantiles(latencies, n=20)[-1]

    mean_cost = statistics.mean(costs)
    print(
        f"cost: ${sum(costs):.6f} total, ${mean_cost:.6f} mean, "
        f"${mean_cost * len(candidates):.6f} projected for {len(candidates)} candidates"
    )
    print(
        f"latency: p50 {statistics.median(latencies):.2f}s, p95 {p95:.2f}s, "
        f"sum {sum(latencies):.1f}s, wall {wall:.1f}s"
    )

    facts = [response.output_parsed for response, _ in done.values()]
    print(f"japanese: {dict(Counter(f.japanese_required for f in facts))}")
    print(f"remote:   {dict(Counter(f.remote_policy for f in facts))}")


async def ingest_url(url: str) -> None:
    async with httpx.AsyncClient(timeout=settings.request_timeout) as http:
        job = JobPosting.model_validate(await fetch_url(http, url))
        print(f"{job.title} [{job.source}:{job.token}]")
        print(f"{len(job.description)} chars of posting text")

        llm = openai_client()
        text = await model_input(http, job)
        response, seconds = await extract_one(llm, asyncio.Semaphore(1), text)

    show(response.output_parsed)
    print(f"{response.usage.input_tokens} input tokens, ${cost_usd(response.usage, response.model):.6f}, {seconds:.1f}s")


def remove_board_main() -> None:
    match sys.argv[1:]:
        case [board]:
            try:
                with Session(engine) as session, session.begin():
                    remove_board(session, board)
            except LookupError as exc:
                sys.exit(str(exc))
            print(f"removed {board}")
        case _:
            sys.exit("usage: kansei-remove-board source:token")


def main() -> None:
    if len(sys.argv) > 1:
        asyncio.run(ingest_url(sys.argv[1]))
    else:
        asyncio.run(amain())

