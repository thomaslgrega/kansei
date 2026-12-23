import asyncio
import gzip
import json
from collections import Counter
from datetime import UTC, datetime
from typing import NamedTuple
from urllib.parse import urlsplit

import httpx
import pytest
from sqlalchemy import delete, select

from kansei import discover, sources
from kansei.db import Board, Crawl, Posting
from kansei.discover import Report, SourceReport
from kansei.sources import ASHBY_BOARD, GREENHOUSE_BOARD, HRMOS_BOARD, LEVER_BOARD

INDEX = "index.commoncrawl.org"
DATA = "data.commoncrawl.org"
CLUSTER = "cluster.idx"


def surt(url: str) -> str:
    parts = urlsplit(url)
    query = f"?{parts.query}" if parts.query else ""
    return f"{','.join(reversed(parts.hostname.split('.')))}){parts.path or '/'}{query}".lower()


def cdx_line(url: str) -> str:
    return f"{surt(url)} 20261101000000 {json.dumps({'url': url, 'status': '200', 'mime': 'text/html'})}\n"


class Span(NamedTuple):
    file: str
    start: int
    end: int


class FakeCrawl:
    """A crawl's index files, built from the URLs in each block of each cdx file."""

    def __init__(self, *files: list[list[str]]) -> None:
        self.files: dict[str, bytes] = {}
        self.blocks: list[Span] = []
        cluster = []
        for number, blocks in enumerate(files):
            name = f"cdx-{number:05}.gz"
            content = b""
            for urls in blocks:
                member = gzip.compress("".join(map(cdx_line, urls)).encode())
                cluster.append(f"{surt(urls[0])} 20261101000000\t{name}\t{len(content)}\t{len(member)}\t{len(cluster) + 1}\n")
                self.blocks.append(Span(name, len(content), len(content) + len(member) - 1))
                content += member
            self.files[name] = content
        keys = [surt(url) for blocks in files for urls in blocks for url in urls]
        assert keys == sorted(keys)
        self.cluster = "".join(cluster)

    def block_numbers(self, file: str, byte_range: str) -> list[int]:
        start, end = map(int, byte_range.removeprefix("bytes=").split("-"))
        numbers = [n for n, block in enumerate(self.blocks) if block.file == file and start <= block.start <= end]
        assert numbers and self.blocks[numbers[0]].start == start and self.blocks[numbers[-1]].end == end
        return numbers


class FakeWeb:
    def __init__(self, ats) -> None:
        self.crawls: dict[str, FakeCrawl] = {}
        # Each (crawl, block number or cluster.idx) answers these statuses in turn, repeating the last.
        self.failures: dict[tuple[str, int | str], list[int]] = {}
        self.ats = ats
        self.requested: list[tuple] = []

    def answer(self, key: tuple[str, int | str]) -> int:
        statuses = self.failures.get(key, [206])
        return statuses.pop(0) if len(statuses) > 1 else statuses[0]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == INDEX:
            self.requested.append((request.url.path,))
            if request.url.path != "/collinfo.json":
                return httpx.Response(404)
            return httpx.Response(200, json=[{"id": crawl} for crawl in ["CC-MAIN-2026-47", "CC-MAIN-2026-43", "CC-MAIN-2026-39"]])
        if request.url.host != DATA:
            return self.ats.handle(request)
        *_, crawl, _, file = request.url.path.split("/")
        fake = self.crawls[crawl]
        if file == CLUSTER:
            self.requested.append((crawl, CLUSTER))
            status = self.answer((crawl, CLUSTER))
            return httpx.Response(200, text=fake.cluster) if status == 206 else httpx.Response(status)
        numbers = fake.block_numbers(file, request.headers["range"])
        self.requested.append((crawl, file, numbers))
        statuses = [self.answer((crawl, number)) for number in numbers]
        failed = [status for status in statuses if status != 206]
        if failed:
            return httpx.Response(failed[0])
        first, last = fake.blocks[numbers[0]], fake.blocks[numbers[-1]]
        return httpx.Response(206, content=fake.files[file][first.start : last.end + 1])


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


@pytest.fixture
def web(monkeypatch, ats):
    monkeypatch.setattr(discover, "RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(sources, "GREENHOUSE_INTERVAL", 0)
    web = FakeWeb(ats)
    web.crawls["CC-MAIN-2026-47"] = FakeCrawl(
        [
            ["https://hrmos.co/about", "https://hrmos.co/pages/hrco/jobs/1"],
            ["https://jobs.eu.lever.co/euleverco", "https://jobs.lever.co/deadco", "https://jobs.lever.co/leverco/b"],
            ["https://jobs.lever.co/removedco/a", "https://jobs.lever.co/robots.txt", "https://lexmentor.co/", "https://ashbyhq.com/"],
        ],
        [
            ["https://boards.greenhouse.io/", "https://boards.greenhouse.io/acme/jobs/1"],
            ["https://boards.greenhouse.io/embed/job_app?token=123", "https://boards.greenhouse.io/embed/job_board?for=embedco"],
            ["https://boards.greenhouse.io/Stripe/jobs/9", "https://job-boards.eu.greenhouse.io/euco/jobs/1"],
            ["https://job-boards.greenhouse.io/Acme/jobs/2"],
        ],
    )
    web.failures[("CC-MAIN-2026-47", 5)] = [504, 206]
    web.crawls["CC-MAIN-2026-43"] = FakeCrawl([
        ["https://hrmos.co/pages/hrco2/jobs/5", "https://jobs.lever.co/LeverCo/c"],
        ["https://jobs.lever.co/olderco", "https://jobs.ashbyhq.com/ashco/d"],
        ["https://jobs.ashbyhq.com/GoneCo"],
        ["https://boards.greenhouse.io/failco/jobs/1"],
        ["https://job-boards.eu.greenhouse.io/euco/jobs/1"],
    ])
    web.failures[("CC-MAIN-2026-43", 3)] = [503]
    web.crawls["CC-MAIN-2026-39"] = FakeCrawl([["https://jobs.lever.co/tooold"]])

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


async def test_a_crawl_is_read_from_the_blocks_around_each_prefix(web):
    async with httpx.AsyncClient(transport=httpx.MockTransport(web.handle)) as client:
        read = await discover.crawl_urls(client, "CC-MAIN-2026-47")

    assert read == (
        [
            "https://boards.greenhouse.io/",
            "https://boards.greenhouse.io/acme/jobs/1",
            "https://boards.greenhouse.io/embed/job_app?token=123",
            "https://boards.greenhouse.io/embed/job_board?for=embedco",
            "https://boards.greenhouse.io/Stripe/jobs/9",
            "https://job-boards.greenhouse.io/Acme/jobs/2",
            "https://jobs.lever.co/deadco",
            "https://jobs.lever.co/leverco/b",
            "https://jobs.lever.co/removedco/a",
            "https://jobs.lever.co/robots.txt",
            "https://hrmos.co/pages/hrco/jobs/1",
        ],
        [],
    )
    assert web.requested == [
        ("CC-MAIN-2026-47", "cluster.idx"),
        ("CC-MAIN-2026-47", "cdx-00000.gz", [2]),
        ("CC-MAIN-2026-47", "cdx-00001.gz", [3, 4, 5]),
        ("CC-MAIN-2026-47", "cdx-00001.gz", [3, 4, 5]),
        ("CC-MAIN-2026-47", "cdx-00001.gz", [5, 6]),
        ("CC-MAIN-2026-47", "cdx-00000.gz", [1, 2]),
        ("CC-MAIN-2026-47", "cdx-00000.gz", [2]),
        ("CC-MAIN-2026-47", "cdx-00000.gz", [0]),
    ]


async def test_a_crawl_whose_cluster_index_fails_names_it(web):
    web.failures[("CC-MAIN-2026-47", "cluster.idx")] = [503]

    async with httpx.AsyncClient(transport=httpx.MockTransport(web.handle)) as client:
        read = await discover.crawl_urls(client, "CC-MAIN-2026-47")

    assert read == ([], ["cluster.idx"])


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
        crawls_incomplete={"CC-MAIN-2026-43": ["boards.greenhouse.io"]},
        sources={
            "greenhouse": SourceReport(found=3, probed=2, answered=2, with_candidates=1, candidates=2),
            "lever": SourceReport(
                found=4, probed=3, answered=2, failures=Counter({"HTTP 404": 1}), with_candidates=2, candidates=2
            ),
            "ashby": SourceReport(found=2, probed=2, answered=2, with_candidates=0, candidates=0),
            "hrmos": SourceReport(found=2, probed=2, answered=2, with_candidates=1, candidates=1),
        },
    )


async def test_a_report_counts_failed_probes_by_reason(session, web, boards_kansei_has):
    def handle(request: httpx.Request) -> httpx.Response:
        match str(request.url):
            case "https://boards-api.greenhouse.io/v1/boards/acme/jobs":
                return httpx.Response(429)
            case "https://boards-api.greenhouse.io/v1/boards/embedco/jobs":
                raise httpx.ReadTimeout("slow", request=request)
            case "https://api.lever.co/v0/postings/leverco?mode=json":
                return httpx.Response(200, text="<html>")
            case "https://hrmos.co/pages/hrco/jobs":
                raise httpx.ConnectError("refused", request=request)
            case _:
                return web.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        report = await discover.discover(session, client, crawls=1, dry_run=True)

    assert {source: (counts.probed, counts.answered, counts.failures) for source, counts in report.sources.items()} == {
        "greenhouse": (2, 0, {"HTTP 429": 1, "timeout": 1}),
        "lever": (2, 0, {"HTTP 404": 1, "JSONDecodeError": 1}),
        "ashby": (0, 0, {}),
        "hrmos": (1, 0, {"ConnectError": 1}),
    }


async def test_greenhouse_probes_go_out_480_a_minute_across_crawls(session, monkeypatch):
    events = []

    async def sleep(delay: float) -> None:
        events.append(delay)

    def handle(request: httpx.Request) -> httpx.Response:
        events.append(request.url.path)
        return httpx.Response(200, json={"jobs": []})

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: 1000.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        for crawl, tokens in {"CC-MAIN-2026-47": ["pace1", "pace2", "pace3"], "CC-MAIN-2026-43": ["pace4"]}.items():
            found = [discover.FoundBoard("greenhouse", token, crawl) for token in tokens]
            await discover.probe_new(session, client, found, Report())

    assert events == [
        0, "/v1/boards/pace1/jobs",
        0.125, "/v1/boards/pace2/jobs",
        0.25, "/v1/boards/pace3/jobs",
        0.375, "/v1/boards/pace4/jobs",
    ]


def test_the_printed_report_says_why_probes_failed(capsys):
    report = Report(crawls_read=["CC-MAIN-2026-51"])
    report.sources["greenhouse"] = SourceReport(
        found=9, probed=8, answered=2, failures=Counter({"timeout": 1, "HTTP 404": 2, "HTTP 429": 3}), with_candidates=1, candidates=4
    )

    discover.show(report, dry_run=True)

    assert capsys.readouterr().out.splitlines() == [
        "read 1 crawls in full: CC-MAIN-2026-51",
        "greenhouse: 9 tokens found, 8 probed, 2 answered, 6 failed (HTTP 429: 3, HTTP 404: 2, timeout: 1), 1 boards with candidates, 4 candidates",
        "lever: 0 tokens found, 0 probed, 0 answered, 0 failed, 0 boards with candidates, 0 candidates",
        "ashby: 0 tokens found, 0 probed, 0 answered, 0 failed, 0 boards with candidates, 0 candidates",
        "hrmos: 0 tokens found, 0 probed, 0 answered, 0 failed, 0 boards with candidates, 0 candidates",
    ]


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
        ("/collinfo.json",),
        ("CC-MAIN-2026-43", "cluster.idx"),
        *[("CC-MAIN-2026-43", "cdx-00000.gz", [2, 3])] * 3,
        ("CC-MAIN-2026-43", "cdx-00000.gz", [4]),
        ("CC-MAIN-2026-43", "cdx-00000.gz", [0, 1]),
        ("CC-MAIN-2026-43", "cdx-00000.gz", [1, 2]),
        ("CC-MAIN-2026-43", "cdx-00000.gz", [0]),
    ]
    assert (report.crawls_read_before, report.crawls_read, report.crawls_incomplete) == (
        ["CC-MAIN-2026-47"], [], {"CC-MAIN-2026-43": ["boards.greenhouse.io"]}
    )


async def test_a_run_with_no_unread_crawl_makes_one_request(session, web, boards_kansei_has):
    session.add_all([Crawl(id="CC-MAIN-2026-47"), Crawl(id="CC-MAIN-2026-43")])
    session.commit()

    async with httpx.AsyncClient(transport=httpx.MockTransport(web.handle)) as client:
        await discover.discover(session, client, crawls=2, dry_run=False)

    assert (web.requested, web.ats.requested) == ([("/collinfo.json",)], [])


async def test_a_gone_board_that_answers_comes_back(session, web, boards_kansei_has):
    async with httpx.AsyncClient(transport=httpx.MockTransport(web.handle)) as client:
        report = await discover.discover(session, client, crawls=2, dry_run=False)

    gone_co = session.execute(
        select(Board.status, Board.failing_since, Board.discovered_in).where(Board.token == "goneco")
    ).one()
    assert tuple(gone_co) == ("active", None, None)
    assert report.sources["ashby"] == SourceReport(found=2, probed=2, answered=2, discovered=1, brought_back=1)
