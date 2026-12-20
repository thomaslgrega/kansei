import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, NamedTuple

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import (
    ColumnElement,
    Row,
    Select,
    and_,
    delete,
    func,
    or_,
    select,
    true,
    tuple_,
)
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Scope

from kansei import JobPosting, auth, board_jobs, is_candidate
from kansei.auth import CurrentUser, SessionCookie, current_user
from kansei.config import settings
from kansei.db import (
    Board,
    BoardSource,
    BoardStatus,
    Extraction,
    Follow,
    Posting,
    SessionDep,
    Stage,
    Tracked,
)
from kansei.japanese import JapaneseRequirement, japanese_requirement, passes_japanese
from kansei.llm import PostingFacts, prompt_snapshot
from kansei.ratelimit import PROBE_PER_USER, Now, rate_limit
from kansei.search import (
    board_match,
    matches_search,
    may_name_exactly,
    may_name_partly,
    words,
)
from kansei.sources import (
    SLUG,
    SOURCES,
    NotABoard,
    fetch_board_logo,
    fetch_board_name,
    looks_like_url,
    name_slugs,
    parse_board_url,
)
from kansei.specialties import passes_specialty

api = APIRouter(prefix="/api")
api.include_router(auth.router)


async def get_http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(timeout=settings.request_timeout) as client:
        yield client


HttpDep = Annotated[httpx.AsyncClient, Depends(get_http)]


class PostingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    url: str
    source: str
    token: str
    company: str
    logo_url: str | None
    has_board: bool
    title: str
    location: str
    posted_at: datetime | None
    first_seen_at: datetime
    last_seen_at: datetime
    listed: bool


class ExtractionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    model: str
    prompt_sha: str
    created_at: datetime
    facts: PostingFacts


class PostingDetail(BaseModel):
    posting: PostingOut
    extraction: ExtractionOut | None


class PostingWithFacts(BaseModel):
    posting: PostingOut
    facts: PostingFacts
    japanese_requirement: JapaneseRequirement


WhyEmpty = Literal["just_added", "nothing_to_show", "filtered_out", "removed"]


class AskedBoard(BaseModel):
    source: BoardSource
    token: str
    company: str
    removed: bool
    why_empty: WhyEmpty | None


class MatchedBoard(BaseModel):
    source: BoardSource
    token: str
    company: str
    exact: bool
    removed: bool


class PostingsPage(BaseModel):
    postings: list[PostingWithFacts]
    total: int
    page: int
    checked_at: datetime | None
    # The board `source` and `token` asked for, or none when kansei doesn't have it.
    board: AskedBoard | None
    matched_boards: list[MatchedBoard]
    # No postings, though some would show without the Japanese and specialty filters.
    filtered_out: bool


PAGE_SIZE = 50
MATCHED_BOARDS = 10
CANDIDATE_COLUMNS = (Posting.id, Posting.source, Posting.token, Posting.title, Posting.headline, Posting.location)


def filtered_postings(japanese: str, specialty: str | None, q: str = "") -> Select[tuple[Posting, dict, str]]:
    # Not yet candidates: is_candidate runs in Python on the rows.
    prompt_sha, _ = prompt_snapshot()
    newest = (
        select(Extraction.posting_id, Extraction.facts)
        .where(Extraction.model == settings.openai_model, Extraction.prompt_sha == prompt_sha)
        .ext(distinct_on(Extraction.posting_id))
        .order_by(Extraction.posting_id, Extraction.created_at.desc(), Extraction.id.desc())
        .subquery()
    )
    requirement = japanese_requirement(newest.c.facts)
    return (
        select(Posting, newest.c.facts, requirement)
        .join(newest, newest.c.posting_id == Posting.id)
        .where(
            Posting.listed,
            passes_japanese(requirement, japanese),
            passes_specialty(newest.c.facts, specialty),
            matches_search(newest.c.facts, q),
        )
    )


def on_followed_boards(user_id: int) -> ColumnElement[bool]:
    followed = select(Board.source, Board.token).join(Follow, Follow.board_id == Board.id).where(Follow.user_id == user_id)
    return tuple_(Posting.source, Posting.token).in_(followed)


@api.get("/postings")
def list_postings(
    session: SessionDep,
    source: BoardSource | None = None,
    token: str | None = None,
    following: bool = False,
    japanese: str = "any",
    specialty: str | None = None,
    q: str = "",
    page: str = "1",
    cookie: SessionCookie = None,
) -> PostingsPage:
    user_id = current_user(session, cookie).id if following else None

    def postings_under(japanese: str, specialty: str | None) -> Select[tuple[Posting, dict, str]]:
        statement = filtered_postings(japanese, specialty, q).order_by(Posting.first_seen_at.desc(), Posting.id.desc())
        if source is not None:
            statement = statement.where(Posting.source == source)
        if token is not None:
            statement = statement.where(Posting.token == token)
        if user_id is not None:
            statement = statement.where(on_followed_boards(user_id))
        return statement

    statement = postings_under(japanese, specialty)
    candidates = candidate_rows(session, statement)
    served = page_to_serve(page, len(candidates))
    filters_set = japanese != "any" or specialty is not None
    shown = [row.id for row in candidates[(served - 1) * PAGE_SIZE:served * PAGE_SIZE]]
    checked_at = session.scalar(select(func.max(Posting.last_seen_at)).where(Posting.source != "url"))
    return PostingsPage(
        postings=[
            PostingWithFacts(
                posting=PostingOut.model_validate(posting),
                facts=facts,
                japanese_requirement=requirement,
            )
            for posting, facts, requirement in session.execute(statement.where(Posting.id.in_(shown)))
        ],
        total=len(candidates),
        page=served,
        checked_at=checked_at,
        board=asked_board(session, source, token, checked_at, len(candidates)),
        matched_boards=matched_boards(session, q),
        filtered_out=not candidates and filters_set and bool(candidate_rows(session, postings_under("any", None))),
    )


def candidate_rows(session: Session, statement: Select[tuple[Posting, dict, str]]) -> list[Row]:
    # is_candidate runs in Python, so the few columns it needs come first for every posting, and facts for the page after.
    return [row for row in session.execute(statement.with_only_columns(*CANDIDATE_COLUMNS)) if is_candidate(row)]


def matched_boards(session: Session, q: str) -> list[MatchedBoard]:
    if not words(q):
        return []
    prompt_sha, _ = prompt_snapshot()
    extracted = (
        select(Posting.id)
        .join(Extraction, Extraction.posting_id == Posting.id)
        .where(
            Posting.source == Board.source,
            Posting.token == Board.token,
            Posting.listed,
            Extraction.model == settings.openai_model,
            Extraction.prompt_sha == prompt_sha,
        )
        .exists()
    )
    names = (func.coalesce(Board.name, Board.token), Board.token)
    boards = session.scalars(select(Board).where(or_(
        *(may_name_exactly(q, name) for name in names),
        and_(or_(*(may_name_partly(q, name) for name in names)), extracted),
    )))
    matched = sorted(
        ((match, board) for board in boards if (match := board_match(q, board.company, board.token))),
        key=lambda pair: (pair[0] != "exact", pair[1].company.lower(), pair[1].source, pair[1].token),
    )
    partial = [(board.source, board.token) for match, board in matched if match == "partial"]
    of_partial = filtered_postings("any", None).where(tuple_(Posting.source, Posting.token).in_(partial))
    hiring = {(row.source, row.token) for row in candidate_rows(session, of_partial)}
    return [
        MatchedBoard(
            source=board.source,
            token=board.token,
            company=board.company,
            exact=match == "exact",
            removed=board.status == "removed",
        )
        for match, board in matched
        if match == "exact" or (board.source, board.token) in hiring
    ][:MATCHED_BOARDS]


def asked_board(
    session: Session, source: BoardSource | None, token: str | None, checked_at: datetime | None, matching: int
) -> AskedBoard | None:
    if source is None or token is None:
        return None
    board = session.scalar(select(Board).where(Board.source == source, Board.token == token))
    if board is None:
        return None
    # The filters and search can only hide candidates, so with some matching there's no need to count them all.
    unfiltered = filtered_postings("any", None).where(Posting.source == source, Posting.token == token)
    listed = matching or len(candidate_rows(session, unfiltered))
    return AskedBoard(
        source=board.source,
        token=board.token,
        company=board.company,
        removed=board.status == "removed",
        why_empty=why_empty(board.status, board.created_at, checked_at, listed, matching),
    )


def why_empty(
    status: BoardStatus, added_at: datetime, checked_at: datetime | None, listed: int, matching: int
) -> WhyEmpty | None:
    """`listed` counts the board's listed candidates past extraction; `matching`, those the filters and search keep."""
    if matching:
        return None
    if listed:
        return "filtered_out"
    if status == "removed":
        return "removed"
    if checked_at is None or added_at > checked_at:
        return "just_added"
    return "nothing_to_show"


def page_to_serve(page: str, total: int) -> int:
    last = max(1, -(-total // PAGE_SIZE))
    try:
        return min(max(1, int(page)), last)
    except ValueError:
        return 1


@api.get("/postings/{posting_id}")
def get_posting(posting_id: int, session: SessionDep) -> PostingDetail:
    posting = session.get(Posting, posting_id)
    if posting is None:
        raise HTTPException(status_code=404, detail="Posting not found")

    prompt_sha, _ = prompt_snapshot()
    extraction = session.scalars(
        select(Extraction)
        .where(
            Extraction.posting_id == posting_id,
            Extraction.model == settings.openai_model,
            Extraction.prompt_sha == prompt_sha,
        )
        .order_by(Extraction.created_at.desc(), Extraction.id.desc())
        .limit(1)
    ).first()

    return PostingDetail(
        posting=PostingOut.model_validate(posting),
        extraction=ExtractionOut.model_validate(extraction) if extraction else None
    )


class TrackIn(BaseModel):
    posting_id: int
    stage: Stage = "saved"
    note: str = Field("", max_length=2000)


class TrackUpdate(BaseModel):
    stage: Stage | None = None
    archived: bool | None = None
    note: str | None = Field(None, max_length=2000)


class TrackedOut(BaseModel):
    id: int
    stage: Stage
    archived: bool
    note: str
    tracked_at: datetime
    moved_at: datetime
    posting: PostingOut
    facts: PostingFacts | None
    japanese_requirement: JapaneseRequirement | None


def select_tracked(user_id: int) -> Select[tuple[Tracked, dict | None, str | None]]:
    # Any model or prompt: a tracked posting that stopped being listed is never extracted again.
    newest = (
        select(Extraction.facts)
        .where(Extraction.posting_id == Tracked.posting_id)
        .order_by(Extraction.created_at.desc(), Extraction.id.desc())
        .limit(1)
        .lateral()
    )
    return (
        select(Tracked, newest.c.facts, japanese_requirement(newest.c.facts))
        .outerjoin(newest, true())
        .where(Tracked.user_id == user_id)
    )


def facts_or_none(facts: dict | None) -> PostingFacts | None:
    # An extraction under an older prompt may not fit the current schema.
    try:
        return None if facts is None else PostingFacts.model_validate(facts)
    except ValidationError:
        return None


def tracked_out(tracked: Tracked, facts: dict | None, requirement: str | None) -> TrackedOut:
    posting_facts = facts_or_none(facts)
    return TrackedOut(
        id=tracked.id,
        stage=tracked.stage,
        archived=tracked.archived_at is not None,
        note=tracked.note,
        tracked_at=tracked.created_at,
        moved_at=tracked.moved_at,
        posting=PostingOut.model_validate(tracked.posting),
        facts=posting_facts,
        japanese_requirement=requirement if posting_facts else None,
    )


def get_tracked(session: Session, user_id: int, tracked_id: int) -> TrackedOut:
    return tracked_out(*session.execute(select_tracked(user_id).where(Tracked.id == tracked_id)).one())


@api.get("/me/tracked")
def list_tracked(user: CurrentUser, session: SessionDep) -> list[TrackedOut]:
    rows = session.execute(select_tracked(user.id).order_by(Tracked.moved_at.desc(), Tracked.id.desc()))
    return [tracked_out(*row) for row in rows]


@api.post("/me/tracked", status_code=201)
def track(body: TrackIn, user: CurrentUser, session: SessionDep, now: Now) -> TrackedOut:
    if session.get(Posting, body.posting_id) is None:
        raise HTTPException(status_code=404, detail="Posting not found")
    tracked = Tracked(user_id=user.id, **body.model_dump(), created_at=now, moved_at=now)
    session.add(tracked)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=409, detail="Posting already tracked")
    return get_tracked(session, user.id, tracked.id)


@api.patch("/me/tracked/{tracked_id}")
def update_tracked(
    tracked_id: int, body: TrackUpdate, user: CurrentUser, session: SessionDep, now: Now
) -> TrackedOut:
    tracked = session.scalar(
        select(Tracked)
        .where(
            Tracked.id == tracked_id,
            Tracked.user_id == user.id
        )
    )
    if tracked is None:
        raise HTTPException(status_code=404, detail="Tracked posting not found")
    archived = body.archived
    if archived is None and body.stage is not None:
        # Picking a stage unarchives unless the same request says otherwise.
        archived = False
    moved = False
    if body.stage is not None and body.stage != tracked.stage:
        tracked.stage = body.stage
        moved = True
    if archived is not None and archived != (tracked.archived_at is not None):
        tracked.archived_at = now if archived else None
        moved = True
    if moved:
        tracked.moved_at = now
    if body.note is not None:
        tracked.note = body.note
    session.commit()
    return get_tracked(session, user.id, tracked.id)


@api.delete("/me/tracked/{tracked_id}", status_code=204)
def untrack(tracked_id: int, user: CurrentUser, session: SessionDep) -> None:
    result = session.execute(
        delete(Tracked)
        .where(Tracked.id == tracked_id, Tracked.user_id == user.id)
    )
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Tracked posting not found")
    session.commit()


class BoardIn(BaseModel):
    source: BoardSource
    token: str = Field(pattern=rf"^{SLUG.pattern}$")


class BoardOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    source: BoardSource
    token: str
    company: str
    logo_url: str | None


class ProbeHit(BaseModel):
    source: BoardSource
    token: str
    company: str | None
    titles: list[str]
    candidates: int
    state: Literal["not_on_kansei", "on_kansei", "removed"]
    following: bool
    logo_url: str | None


class ProbeOut(BaseModel):
    hits: list[ProbeHit]
    message: str | None = None


def board_named(source: str, token: str) -> Select[tuple[Board]]:
    # Ignores case, so pasting `Acme` can't add a second copy of a removed `acme`.
    return select(Board).where(Board.source == source, func.lower(Board.token) == token.lower())


NO_BOARD_AT_URL = "No board found at that URL."
TRY_THE_URL = "No board found for that name. Try pasting its Greenhouse, Lever, Ashby or HRMOS board URL."


class FetchedBoard(NamedTuple):
    jobs: list[JobPosting]
    name: str | None
    logo: str | None


async def fetch_board(http: httpx.AsyncClient, source: str, token: str) -> FetchedBoard | None:
    jobs = await board_jobs(http, source, token)
    if jobs is None:
        return None
    name, logo = await asyncio.gather(fetch_board_name(http, source, token), fetch_board_logo(http, source, token))
    return FetchedBoard(jobs, name, logo)


def add_board(session: Session, user_id: int, source: str, token: str, fetched: FetchedBoard) -> Board:
    # Until commit, waits out a concurrent add of the board in any case, which the unique (source, token) misses.
    session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"{source}:{token.lower()}", 0))))
    if session.scalar(board_named(source, token)) is None:
        session.execute(
            insert(Board)
            .values(source=source, token=token, name=fetched.name, logo_url=fetched.logo, added_by=user_id)
            .on_conflict_do_nothing()
        )
    return locked_board(session, source, token)


def probe_hit(session: Session, user_id: int, source: str, token: str, fetched: FetchedBoard) -> ProbeHit:
    board = locked_board(session, source, token)
    candidates = [job for job in fetched.jobs if is_candidate(job)]
    hit = ProbeHit(
        source=source,
        token=board.token if board else token,
        company=(board.name if board else None) or fetched.name,
        logo_url=(board.logo_url if board else None) or fetched.logo,
        titles=[job.title for job in candidates[:3]],
        candidates=len(candidates),
        state="not_on_kansei" if board is None else "removed" if board.status == "removed" else "on_kansei",
        following=board is not None and session.get(Follow, (user_id, board.id)) is not None,
    )
    if board is None:
        add_board(session, user_id, source, token, fetched)
    elif board.status == "gone":
        board.status, board.failing_since = "active", None
    # Holds one board's lock at a time, so a lookup can't deadlock with the ingest or another lookup.
    session.commit()
    return hit


@api.get("/probe")
async def probe(q: str, user: CurrentUser, session: SessionDep, http: HttpDep, now: Now) -> ProbeOut:
    user_id = user.id
    rate_limit(session, PROBE_PER_USER, str(user_id), now)
    if looks_like_url(q):
        try:
            guesses = [parse_board_url(q)]
        except NotABoard as error:
            return ProbeOut(hits=[], message=str(error))
        miss = NO_BOARD_AT_URL
    else:
        # Probing an HRMOS board fetches its job pages, too many requests for a guess.
        guesses = [(source, slug) for source in SOURCES if source != "hrmos" for slug in name_slugs(q)]
        miss = TRY_THE_URL
    session.rollback()
    found = await asyncio.gather(*(fetch_board(http, source, token) for source, token in guesses))
    hits = [
        probe_hit(session, user_id, source, token, fetched)
        for (source, token), fetched in zip(guesses, found, strict=True)
        if fetched is not None
    ]
    return ProbeOut(hits=hits, message=None if hits else miss)


@api.get("/me/follows")
def list_follows(user: CurrentUser, session: SessionDep) -> list[BoardOut]:
    boards = session.scalars(select(Board).join(Follow, Follow.board_id == Board.id).where(Follow.user_id == user.id))
    return [BoardOut.model_validate(board) for board in sorted(boards, key=lambda board: (board.company.lower(), board.id))]


def locked_board(session: Session, source: str, token: str) -> Board | None:
    # Waits out a concurrent removal or ingest, so no follow lands on a board removed or gone meanwhile.
    return session.scalar(board_named(source, token).with_for_update().execution_options(populate_existing=True))


@api.get("/me/follows/new")
def new_counts(user: CurrentUser, session: SessionDep, japanese: str = "any", specialty: str | None = None) -> dict[str, int]:
    rows = session.execute(
        filtered_postings(japanese, specialty)
        .with_only_columns(*CANDIDATE_COLUMNS)
        .where(Posting.new, on_followed_boards(user.id))
    )
    return Counter(f"{row.source}:{row.token}" for row in rows if is_candidate(row))


@api.post("/me/follows", status_code=201)
async def follow(body: BoardIn, user: CurrentUser, session: SessionDep, http: HttpDep, response: Response) -> BoardOut:
    user_id = user.id
    board = locked_board(session, body.source, body.token)
    if board is None:
        session.rollback()
        fetched = await fetch_board(http, body.source, body.token)
        if fetched is None:
            raise HTTPException(status_code=404, detail=f"No board {body.token} on {body.source}.")
        board = add_board(session, user_id, body.source, body.token, fetched)
    if board.status == "removed":
        raise HTTPException(status_code=409, detail="This company was removed from kansei and can't be added.")
    if board.status == "gone":
        board.status, board.failing_since = "active", None
    created = session.scalar(
        insert(Follow)
        .values(user_id=user_id, board_id=board.id)
        .on_conflict_do_nothing()
        .returning(Follow.board_id)
    )
    session.commit()
    if created is None:
        response.status_code = 200
    return BoardOut.model_validate(board)


# Not `{token}`: current_user already takes a parameter by that name, for the session cookie.
@api.delete("/me/follows/{source}/{board_token}", status_code=204)
def unfollow(source: BoardSource, board_token: str, user: CurrentUser, session: SessionDep) -> None:
    board_id = select(Board.id).where(Board.source == source, Board.token == board_token).scalar_subquery()
    result = session.execute(delete(Follow).where(Follow.user_id == user.id, Follow.board_id == board_id))
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Board not followed")
    session.commit()


class SinglePageApp(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as error:
            if error.status_code != 404 or path == "api" or path.startswith("api/"):
                raise
            return await super().get_response("index.html", scope)


def create_app(web_dist: Path) -> FastAPI:
    app = FastAPI(title="kansei")
    app.include_router(api)
    if web_dist.is_dir():
        app.mount("/", SinglePageApp(directory=web_dist, html=True), name="web")
    return app


app = create_app(Path(__file__).parents[2] / "web" / "dist")
