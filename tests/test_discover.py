from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import delete, select

from kansei import discover
from kansei.db import Board, Crawl, Posting
from kansei.discover import Report, SourceReport
from kansei.sources import ASHBY_BOARD, GREENHOUSE_BOARD, HRMOS_BOARD, LEVER_BOARD

INDEX = "index.commoncrawl.org"


def lines(*urls: str) -> httpx.Response:
    return httpx.Response(200, text="".join(f'{{"url": "{url}"}}\n' for url in urls))


def pages(count: int) -> httpx.Response:
    return httpx.Response(200, json={"pages": count, "pageSize": 1, "blocks": count})


def greenhouse_jobs(*jobs: tuple[str, str]) -> httpx.Response:
    return httpx.Response(200, json={"jobs": [
        {
            "id": number,
            "title": title,
            "absolute_url": f"https://job-boards.greenhouse.io/x/jobs/{number}",
            "updated_at": "2026-11-01T00:00:00Z",
            "location": {"name": location},
        }
        for number, (title, location) in enumerate(jobs)
    ]})


def lever_jobs(*jobs: tuple[str, str]) -> httpx.Response:
    return httpx.Response(200, json=[
        {
            "id": str(number),
            "text": title,
            "hostedUrl": f"https://jobs.lever.co/x/{number}",
            "createdAt": 1793491200000,
            "categories": {"location": location},
            "descriptionPlain": "Build things.",
        }
        for number, (title, location) in enumerate(jobs)
    ])


def index_request(request: httpx.URL) -> tuple[str, str | None, str | None]:
    if request.path == "/collinfo.json":
        return ("collinfo.json", None, None)
    page = "count" if request.params.get("showNumPages") == "true" else request.params["page"]
    return (request.path.removeprefix("/").removesuffix("-index"), request.params["url"].removesuffix("/*"), page)


class FakeWeb:
    def __init__(self, ats) -> None:
        # Each key serves its responses in turn, repeating the last.
        self.index: dict[tuple[str, str, str], list[httpx.Response]] = {}
        self.ats = ats
        self.requested: list[tuple[str, str | None, str | None]] = []

    def serve_crawl(self, crawl: str, prefix: str, *page_responses: httpx.Response | list[httpx.Response]) -> None:
        self.index[(crawl, prefix, "count")] = [pages(len(page_responses))]
        for number, response in enumerate(page_responses):
            self.index[(crawl, prefix, str(number))] = response if isinstance(response, list) else [response]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != INDEX:
            return self.ats.handle(request)
        key = index_request(request.url)
        self.requested.append(key)
        if request.url.path == "/collinfo.json":
            return httpx.Response(200, json=[
                {"id": crawl, "cdx-api": f"https://{INDEX}/{crawl}-index"}
                for crawl in ["CC-MAIN-2026-47", "CC-MAIN-2026-43", "CC-MAIN-2026-39"]
            ])
        responses = self.index.get(key, [pages(0)] if key[2] == "count" else [httpx.Response(404)])
        return responses.pop(0) if len(responses) > 1 else responses[0]


@pytest.fixture
def web(monkeypatch, ats):
    monkeypatch.setattr(discover, "RETRY_DELAYS", (0, 0))
    web = FakeWeb(ats)
    web.serve_crawl(
        "CC-MAIN-2026-47",
        "boards.greenhouse.io",
        lines(
            "https://boards.greenhouse.io/acme/jobs/1",
            "https://boards.greenhouse.io/embed/job_board?for=embedco",
            "https://boards.greenhouse.io/embed/job_app?token=123",
            "https://boards.greenhouse.io/",
        ),
        [httpx.Response(504), lines("https://boards.greenhouse.io/Stripe/jobs/9")],
    )
    web.serve_crawl("CC-MAIN-2026-47", "job-boards.greenhouse.io", lines("https://job-boards.greenhouse.io/Acme/jobs/2"))
    web.serve_crawl(
        "CC-MAIN-2026-47",
        "jobs.lever.co",
        lines("https://jobs.lever.co/removedco/a", "https://jobs.lever.co/deadco", "https://jobs.lever.co/leverco/b"),
    )
    web.serve_crawl("CC-MAIN-2026-47", "jobs.ashbyhq.com", httpx.Response(404))
    web.serve_crawl("CC-MAIN-2026-47", "hrmos.co/pages", lines("https://hrmos.co/pages/hrco/jobs/1"))
    web.serve_crawl("CC-MAIN-2026-43", "jobs.lever.co", lines("https://jobs.lever.co/LeverCo/c", "https://jobs.lever.co/olderco"))
    web.serve_crawl("CC-MAIN-2026-43", "jobs.ashbyhq.com", lines("https://jobs.ashbyhq.com/ashco/d", "https://jobs.ashbyhq.com/GoneCo"))
    web.serve_crawl("CC-MAIN-2026-43", "boards.greenhouse.io", [httpx.Response(503)])
    web.serve_crawl("CC-MAIN-2026-43", "hrmos.co/pages", lines("https://hrmos.co/pages/hrco2/jobs/5"))
    web.serve_crawl("CC-MAIN-2026-39", "jobs.lever.co", lines("https://jobs.lever.co/tooold"))

    web.ats.pages[GREENHOUSE_BOARD.format(token="acme")] = greenhouse_jobs(
        ("Backend Engineer", "Tokyo, Japan"), ("SRE Engineer", "Remote - Worldwide"), ("Recruiter", "Tokyo")
    )
    web.ats.pages[GREENHOUSE_BOARD.format(token="embedco")] = greenhouse_jobs(("Frontend Engineer", "Berlin"))
    web.ats.pages[GREENHOUSE_BOARD.format(token="Stripe")] = greenhouse_jobs(("Backend Engineer", "Tokyo"))
    web.ats.pages[LEVER_BOARD.format(token="removedco")] = lever_jobs(("Backend Engineer", "Tokyo"))
    web.ats.pages[LEVER_BOARD.format(token="leverco")] = lever_jobs(("Mobile Engineer", "Tokyo"), ("Data Engineer", "Remote"))
    web.ats.pages[LEVER_BOARD.format(token="olderco")] = lever_jobs(("Platform Engineer", "Osaka"))
    web.ats.pages[LEVER_BOARD.format(token="tooold")] = lever_jobs(("Platform Engineer", "Osaka"))
    web.ats.pages[ASHBY_BOARD.format(token="ashco")] = httpx.Response(200, json={"jobs": []})
    web.ats.pages[ASHBY_BOARD.format(token="GoneCo")] = httpx.Response(200, json={"jobs": []})
    web.ats.pages[HRMOS_BOARD.format(token="hrco")] = httpx.Response(200, text=(
        '<a href="/pages/hrco/jobs/1"><h2>バックエンドエンジニア</h2></a>'
        '<a href="/pages/hrco/jobs/2"><h2>営業</h2></a>'
    ))
    web.ats.pages[HRMOS_BOARD.format(token="hrco2")] = httpx.Response(200, text='<a href="/pages/hrco2/jobs/5"><h2>営業</h2></a>')
    return web


@pytest.fixture
def boards_kansei_has(session):
    session.execute(delete(Crawl))
    session.execute(delete(Board))
    session.add_all([
        Board(source="greenhouse", token="stripe", name="Stripe"),
        Board(source="lever", token="removedco", status="removed"),
        Board(source="ashby", token="goneco", status="gone", failing_since=datetime(2026, 12, 1, tzinfo=UTC)),
    ])
    session.commit()


async def test_a_dry_run_reports_what_discovery_would_bring_in(session, web, boards_kansei_has):
    async with httpx.AsyncClient(transport=httpx.MockTransport(web.handle)) as client:
        report = await discover.discover(session, client, crawls=2, dry_run=True)

    assert report == Report(
        crawls_read=["CC-MAIN-2026-47"],
        crawls_incomplete=["CC-MAIN-2026-43"],
        sources={
            "greenhouse": SourceReport(found=3, probed=2, answered=2, with_candidates=1, candidates=2),
            "lever": SourceReport(found=4, probed=3, answered=2, with_candidates=2, candidates=2),
            "ashby": SourceReport(found=2, probed=2, answered=2, with_candidates=0, candidates=0),
            "hrmos": SourceReport(found=2, probed=2, answered=2, with_candidates=1, candidates=1),
        },
    )


def snapshot(session) -> list[tuple]:
    boards = session.execute(
        select(Board.source, Board.token, Board.status, Board.name, Board.failing_since).order_by(Board.id)
    )
    postings = session.execute(select(Posting.url, Posting.last_seen_at).order_by(Posting.id))
    crawls = session.execute(select(Crawl.id, Crawl.read_at).order_by(Crawl.id))
    return [*map(tuple, boards), *map(tuple, postings), *map(tuple, crawls)]


async def test_a_dry_run_leaves_the_database_unchanged(session, web, boards_kansei_has):
    before = snapshot(session)

    async with httpx.AsyncClient(transport=httpx.MockTransport(web.handle)) as client:
        await discover.discover(session, client, crawls=2, dry_run=True)

    assert snapshot(session) == before


def all_boards(session) -> list[tuple]:
    rows = session.execute(
        select(Board.source, Board.token, Board.status, Board.name, Board.discovered_in).order_by(Board.source, Board.token)
    )
    return list(map(tuple, rows))


async def test_discovery_puts_every_board_that_answers_on_kansei_with_its_crawl(session, web, boards_kansei_has):
    async with httpx.AsyncClient(transport=httpx.MockTransport(web.handle)) as client:
        await discover.discover(session, client, crawls=2, dry_run=False)

    assert all_boards(session) == [
        ("ashby", "ashco", "active", None, "CC-MAIN-2026-43"),
        ("ashby", "goneco", "active", None, None),
        ("greenhouse", "acme", "active", None, "CC-MAIN-2026-47"),
        ("greenhouse", "embedco", "active", None, "CC-MAIN-2026-47"),
        ("greenhouse", "stripe", "active", "Stripe", None),
        ("hrmos", "hrco", "active", None, "CC-MAIN-2026-47"),
        ("hrmos", "hrco2", "active", None, "CC-MAIN-2026-43"),
        ("lever", "leverco", "active", None, "CC-MAIN-2026-47"),
        ("lever", "olderco", "active", None, "CC-MAIN-2026-43"),
        ("lever", "removedco", "removed", None, None),
    ]
    assert session.scalars(select(Crawl.id)).all() == ["CC-MAIN-2026-47"]


async def test_a_later_run_reads_only_the_crawls_not_read_in_full(session, web, boards_kansei_has):
    async with httpx.AsyncClient(transport=httpx.MockTransport(web.handle)) as client:
        await discover.discover(session, client, crawls=2, dry_run=False)
        web.requested.clear()
        report = await discover.discover(session, client, crawls=2, dry_run=False)

    assert web.requested == [
        ("collinfo.json", None, None),
        *[("CC-MAIN-2026-43", "boards.greenhouse.io", page) for page in ["count", "0", "0", "0"]],
        ("CC-MAIN-2026-43", "job-boards.greenhouse.io", "count"),
        *[("CC-MAIN-2026-43", prefix, page) for prefix in ["jobs.lever.co", "jobs.ashbyhq.com", "hrmos.co/pages"] for page in ["count", "0"]],
    ]
    assert (report.crawls_read_before, report.crawls_read, report.crawls_incomplete) == (
        ["CC-MAIN-2026-47"], [], ["CC-MAIN-2026-43"]
    )


async def test_a_run_with_no_unread_crawl_makes_one_request(session, web, boards_kansei_has):
    session.add_all([Crawl(id="CC-MAIN-2026-47"), Crawl(id="CC-MAIN-2026-43")])
    session.commit()

    async with httpx.AsyncClient(transport=httpx.MockTransport(web.handle)) as client:
        await discover.discover(session, client, crawls=2, dry_run=False)

    assert (web.requested, web.ats.requested) == ([("collinfo.json", None, None)], [])


async def test_a_gone_board_that_answers_comes_back(session, web, boards_kansei_has):
    async with httpx.AsyncClient(transport=httpx.MockTransport(web.handle)) as client:
        report = await discover.discover(session, client, crawls=2, dry_run=False)

    gone_co = session.execute(
        select(Board.status, Board.failing_since, Board.discovered_in).where(Board.token == "goneco")
    ).one()
    assert tuple(gone_co) == ("active", None, None)
    assert report.sources["ashby"] == SourceReport(found=2, probed=2, answered=2, discovered=1, brought_back=1)
