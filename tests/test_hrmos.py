import asyncio
import gc
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from bs4 import BeautifulSoup
from sqlalchemy import delete, select

import kansei
from kansei import HrmosPosting, is_candidate, model_input, pages_to_open, validate
from kansei.db import Board, HrmosPage, Posting
from kansei.sources import (
    HrmosListing,
    fetch_hrmos,
    fetch_hrmos_listing,
    fetch_name_and_logo,
)

BOARD = "https://hrmos.co/pages/acme/jobs"
TOKYO = [{"@type": "Place", "address": {
    "@type": "PostalAddress", "streetAddress": "芝1-1", "addressLocality": "港区",
    "addressRegion": "東京都", "postalCode": "105-0014",
}}]


def board_page(headlines: dict[str, str], pages: tuple[int, ...] = ()) -> str:
    items = "".join(
        f'<li class="pg-list-cassette"><a href="{BOARD}/{job_id}">'
        f"<h2>{headline}</h2><p>募集背景</p></a></li>"
        for job_id, headline in headlines.items()
    )
    pager = "".join(f'<li><a class="sg-button" href="{BOARD}?page={n}">{n}</a></li>' for n in pages)
    return (
        '<html><body><h1 class="sg-corporate-name"> アクメ株式会社 すべての求人一覧 </h1>'
        f'<ul>{items}</ul><nav class="pg-pagenation"><ol>{pager}</ol></nav></body></html>'
    )


def job_page(title: str, job_location=TOKYO, description: str = "<h3>業務内容</h3><p>APIの開発</p>") -> str:
    ld = json.dumps({
        "@context": "http://schema.org/",
        "@type": "JobPosting",
        "title": title,
        "datePosted": "2026-10-30T05:00:35.000Z",
        "description": description,
        "hiringOrganization": {"@type": "Organization", "name": "アクメ株式会社"},
        "jobLocation": job_location,
    }, ensure_ascii=False)
    return (
        f'<html><head><script type="application/ld+json">{ld}</script></head>'
        f"<body><h1>{title}</h1><p>応募する</p></body></html>"
    )


class FakeHrmos:
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.requested: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requested.append(str(request.url))
        page = self.pages.get(str(request.url))
        if page is None:
            return httpx.Response(404, text="<h1>Not Found</h1>")
        return httpx.Response(200, headers={"content-type": "text/html"}, text=page)


async def fetch(hrmos: FakeHrmos, token: str = "acme") -> list[dict]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(hrmos.handle)) as client:
        return await fetch_hrmos(client, token)


async def test_fetch_hrmos_reads_each_posting_from_its_job_page():
    hrmos = FakeHrmos({
        BOARD: board_page({"101": "【東京】バックエンドエンジニア（Go）"}),
        f"{BOARD}/101": job_page("バックエンドエンジニア"),
    })

    assert await fetch(hrmos) == [{
        "source": "hrmos",
        "token": "acme",
        "id": "101",
        "title": "バックエンドエンジニア",
        "url": "https://hrmos.co/pages/acme/jobs/101",
        "posted_at": "2026-10-30T05:00:35.000Z",
        "location": "東京都 港区",
        "company_name": None,
        "description": "業務内容\nAPIの開発",
        "headline": "【東京】バックエンドエンジニア（Go）",
    }]


def address(region, locality) -> dict:
    return {"@type": "Place", "address": {
        "@type": "PostalAddress", "streetAddress": None, "addressLocality": locality,
        "addressRegion": region, "postalCode": None,
    }}


@pytest.mark.parametrize(
    ("job_location", "location"),
    [
        pytest.param([address(None, None)], "", id="every field null"),
        pytest.param([], "", id="no places"),
        pytest.param(address("大阪府", "大阪市"), "大阪府 大阪市", id="a single place"),
        pytest.param([address("東京都", None)], "東京都", id="a region alone"),
        pytest.param(
            [address("東京都", "港区"), address("東京都", "港区"), address(None, None), address("福岡県", "福岡市")],
            "東京都 港区 / 福岡県 福岡市",
            id="several places, each named once",
        ),
    ],
)
async def test_fetch_hrmos_joins_the_region_and_locality_of_each_place(job_location, location):
    hrmos = FakeHrmos({
        BOARD: board_page({"101": "SREエンジニア"}),
        f"{BOARD}/101": job_page("SRE", job_location=job_location),
    })

    assert [job["location"] for job in await fetch(hrmos)] == [location]


async def test_an_hrmos_posting_is_a_candidate_by_its_headline_or_title_and_with_no_location():
    hrmos = FakeHrmos({
        BOARD: board_page({
            "101": "【エンジニア】オープンポジション",
            "102": "インフラエンジニア（リモート可）",
            "103": "【US拠点】Software Engineer",
            "104": "【開発】Web Developer",
        }),
        f"{BOARD}/101": job_page("オープンポジション"),
        f"{BOARD}/102": job_page("インフラエンジニア", job_location=[address(None, None)]),
        f"{BOARD}/103": job_page("Software Engineer", job_location=[address("California", "San Francisco")]),
        f"{BOARD}/104": job_page("Web Developer", job_location=[address("Remote - US", None)]),
    })
    jobs, invalid = validate(await fetch(hrmos))

    assert invalid == []
    assert [(job.id, is_candidate(job)) for job in jobs] == [
        ("101", True), ("102", True), ("103", False), ("104", False),
    ]


@pytest.mark.parametrize(
    ("description", "text"),
    [
        pytest.param(
            "<h3>業務内容</h3><p>APIの開発</p><ul><li>Go</li><li>AWS</li></ul>",
            "バックエンドエンジニア\n\n業務内容\nAPIの開発\nGo\nAWS",
            id="html",
        ),
        pytest.param(None, "バックエンドエンジニア\n\n", id="none"),
    ],
)
async def test_the_model_reads_the_title_and_the_plain_job_description(description, text):
    hrmos = FakeHrmos({
        BOARD: board_page({"101": "【東京】バックエンドエンジニア（Go）"}),
        f"{BOARD}/101": job_page("バックエンドエンジニア", description=description),
    })
    [job], _ = validate(await fetch(hrmos))

    def explode(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"should not have fetched {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(explode)) as http:
        assert await model_input(http, job) == text


@pytest.mark.parametrize(
    ("page", "name"),
    [
        pytest.param(board_page({}), "アクメ株式会社", id="the heading"),
        pytest.param(
            '<html><body><h1 class="sg-corporate-name"> アクメ株式会社 求人一覧 </h1></body></html>',
            "アクメ株式会社",
            id="the heading without すべての",
        ),
        pytest.param(
            '<html><body><h1 class="sg-corporate-name"> アクメ株式会社 </h1></body></html>',
            "アクメ株式会社",
            id="a heading without the suffix",
        ),
        pytest.param(
            '<html><body><h1 class="sg-corporate-name"> すべての求人一覧 </h1></body></html>',
            None,
            id="only the suffix",
        ),
        pytest.param("<html><body><p>メンテナンス中</p></body></html>", None, id="no heading"),
        pytest.param(None, None, id="not found"),
    ],
)
async def test_the_name_is_read_from_the_hrmos_board_heading(page, name):
    hrmos = FakeHrmos({} if page is None else {BOARD: page})

    async with httpx.AsyncClient(transport=httpx.MockTransport(hrmos.handle)) as client:
        assert (await fetch_name_and_logo(client, "hrmos", "acme", ["name"])).name == name
    assert hrmos.requested == [BOARD]


async def test_a_job_page_that_fails_counts_as_invalid_and_keeps_the_rest_of_the_board():
    hrmos = FakeHrmos({
        BOARD: board_page({"101": "SREエンジニア", "102": "QAエンジニア", "103": "iOSエンジニア"}),
        f"{BOARD}/101": job_page("SRE"),
        f"{BOARD}/103": job_page("iOS"),
    })

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/103"):
            raise httpx.ReadTimeout("timed out", request=request)
        return hrmos.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        jobs, invalid = validate(await fetch_hrmos(client, "acme"))

    assert [job.id for job in jobs] == ["101"]
    assert [job_id for job_id, _ in invalid] == ["102", "103"]


async def test_fetch_hrmos_fails_for_a_token_hrmos_does_not_know():
    with pytest.raises(httpx.HTTPStatusError):
        await fetch(FakeHrmos({}), token="kansei-missing")


async def test_fetch_hrmos_reads_every_board_page():
    hrmos = FakeHrmos({
        BOARD: board_page({"101": "SREエンジニア"}, pages=(2, 3)),
        f"{BOARD}?page=2": board_page({"102": "QAエンジニア"}, pages=(1, 3)),
        f"{BOARD}?page=3": board_page({"103": "iOSエンジニア"}, pages=(1, 2)),
        f"{BOARD}/101": job_page("SRE"),
        f"{BOARD}/102": job_page("QA"),
        f"{BOARD}/103": job_page("iOS"),
    })

    assert [job["title"] for job in await fetch(hrmos)] == ["SRE", "QA", "iOS"]
    assert hrmos.requested == [
        BOARD, f"{BOARD}?page=2", f"{BOARD}?page=3", f"{BOARD}/101", f"{BOARD}/102", f"{BOARD}/103",
    ]


async def test_a_board_waiting_for_its_next_listing_page_holds_no_parsed_page():
    hrmos = FakeHrmos({
        BOARD: board_page({"101": "SREエンジニア"}, pages=(2, 3)),
        f"{BOARD}?page=2": board_page({"102": "QAエンジニア"}, pages=(1, 3)),
        f"{BOARD}?page=3": board_page({"103": "iOSエンジニア"}, pages=(1, 2)),
    })
    held = []

    def handle(request: httpx.Request) -> httpx.Response:
        gc.collect()
        held.append(sum(type(thing) is BeautifulSoup for thing in gc.get_objects()))
        return hrmos.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        listing = await fetch_hrmos_listing(client, "acme")

    assert listing == HrmosListing({"101": "SREエンジニア", "102": "QAエンジニア", "103": "iOSエンジニア"}, 3)
    assert held == [0, 0, 0]


async def test_fetch_hrmos_opens_job_pages_only_for_engineering_headlines():
    hrmos = FakeHrmos({
        BOARD: board_page({
            "101": "【プライム上場】経理（月次決算）",
            "102": "【東京】Webアプリケーション開発",
            "103": "Customer Success Manager",
            "104": "Senior Software Engineer (Payments)",
        }),
        f"{BOARD}/102": job_page("Webアプリケーション開発"),
        f"{BOARD}/104": job_page("Software Engineer"),
    })

    assert [job["id"] for job in await fetch(hrmos)] == ["102", "104"]
    assert hrmos.requested == [BOARD, f"{BOARD}/102", f"{BOARD}/104"]


async def test_fetch_hrmos_keeps_at_most_four_requests_open_across_boards():
    pages = {}
    for token in ("acme", "globex"):
        board = f"https://hrmos.co/pages/{token}/jobs"
        pages[board] = board_page({str(n): "エンジニア" for n in range(6)}).replace(BOARD, board)
        pages |= {f"{board}/{n}": job_page("SRE") for n in range(6)}
    hrmos = FakeHrmos(pages)
    open_now, most_open = 0, 0

    async def slow(request: httpx.Request) -> httpx.Response:
        nonlocal open_now, most_open
        open_now += 1
        most_open = max(most_open, open_now)
        await asyncio.sleep(0.01)
        open_now -= 1
        return hrmos.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        jobs_per_board = await asyncio.gather(fetch_hrmos(client, "acme"), fetch_hrmos(client, "globex"))

    assert [len(jobs) for jobs in jobs_per_board] == [6, 6]
    assert most_open == 4


NOW = datetime(2026, 12, 23, 9, 0, 5, tzinfo=UTC)

LISTED = [
    HrmosPosting("acme", "1", "SREエンジニア"),
    HrmosPosting("acme", "2", "QAエンジニア"),
    HrmosPosting("acme", "3", "iOSエンジニア"),
    HrmosPosting("acme", "4", "MLエンジニア"),
    HrmosPosting("globex", "5", "Webエンジニア"),
    HrmosPosting("globex", "6", "【急募】データエンジニア"),
    HrmosPosting("initech", "7", "組込エンジニア"),
]


def page(token: str, job_id: str, headline: str, hours_ago: int) -> HrmosPage:
    url = f"https://hrmos.co/pages/{token}/jobs/{job_id}"
    return HrmosPage(url=url, headline=headline, read_at=NOW - timedelta(hours=hours_ago))


@pytest.mark.parametrize(
    ("cap", "opened"),
    [
        pytest.param(0, [], id="none"),
        pytest.param(3, ["2", "6", "3"], id="cut among the new and changed"),
        pytest.param(5, ["2", "6", "3", "4", "7"], id="cut among the oldest"),
        pytest.param(100, ["2", "6", "3", "4", "7", "1", "5"], id="everything"),
    ],
)
def test_pages_to_open_takes_new_and_changed_in_turn_across_boards_then_the_oldest(cap, opened):
    pages = [
        page("acme", "1", "SREエンジニア", hours_ago=2),
        page("globex", "5", "Webエンジニア", hours_ago=1),
        page("globex", "6", "データエンジニア", hours_ago=1),
        page("initech", "7", "組込エンジニア", hours_ago=9),
    ]

    assert [posting.id for posting in pages_to_open(LISTED, {page.url: page for page in pages}, cap)] == opened


class Ingest:
    """Runs the whole ingest on the test's connection, against a fake HRMOS."""

    def __init__(self, session, monkeypatch) -> None:
        self.session = session
        self.monkeypatch = monkeypatch
        self.hrmos = FakeHrmos({})
        session.execute(delete(Board))
        session.commit()
        monkeypatch.setattr(kansei, "engine", session.connection())
        monkeypatch.setattr(kansei.settings, "llm_max_postings", 0)
        monkeypatch.setattr(
            kansei, "board_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(self.hrmos.handle))
        )

    async def run(
        self, pages: dict[str, str], cap: int = 1000, boards: tuple[str, ...] | None = ("hrmos:acme",)
    ) -> None:
        self.hrmos = FakeHrmos(pages)
        self.monkeypatch.setattr(kansei.settings, "boards", boards and list(boards))
        self.monkeypatch.setattr(kansei.settings, "hrmos_pages_per_run", cap)
        self.started = datetime.now(UTC)
        await kansei.amain()
        self.session.expire_all()

    def postings(self) -> list[tuple[str, str, str, bool]]:
        """Each saved posting's title, location and headline, and whether the last run saw it."""
        rows = self.session.scalars(select(Posting).where(Posting.source == "hrmos").order_by(Posting.url))
        return [(row.title, row.location, row.headline, row.last_seen_at >= self.started) for row in rows]

    def pages(self) -> list[tuple[str, str, bool]]:
        """Each recorded page's job ID and headline, and whether the last run stamped it."""
        rows = self.session.scalars(select(HrmosPage).order_by(HrmosPage.url))
        return [(row.url.removeprefix(f"{BOARD}/"), row.headline, row.read_at >= self.started) for row in rows]


@pytest.fixture
def ingest(session, monkeypatch):
    return Ingest(session, monkeypatch)


SRE = {BOARD: board_page({"101": "SREエンジニア"}), f"{BOARD}/101": job_page("SRE")}


async def test_the_ingest_records_every_page_it_opens_and_saves_the_candidates(ingest):
    await ingest.run({
        BOARD: board_page({"101": "SREエンジニア", "102": "【US】エンジニア", "103": "経理"}),
        f"{BOARD}/101": job_page("SRE"),
        f"{BOARD}/102": job_page("Engineer", job_location=[address("California", "San Francisco")]),
    })

    assert ingest.postings() == [("SRE", "東京都 港区", "SREエンジニア", True)]
    assert ingest.pages() == [("101", "SREエンジニア", True), ("102", "【US】エンジニア", True)]


async def test_a_posting_the_ingest_does_not_open_stays_listed_from_its_row_and_skips_extraction(ingest, capsys):
    await ingest.run(SRE)
    posted_at = ingest.session.scalar(select(Posting.posted_at).where(Posting.source == "hrmos"))
    capsys.readouterr()

    await ingest.run(SRE, cap=0)

    assert ingest.hrmos.requested == [BOARD]
    assert ingest.postings() == [("SRE", "東京都 港区", "SREエンジニア", True)]
    assert ingest.session.scalar(select(Posting.posted_at).where(Posting.source == "hrmos")) == posted_at
    assert ingest.pages() == [("101", "SREエンジニア", False)]
    prompt_sha, _ = kansei.prompt_snapshot()
    [line] = [line for line in capsys.readouterr().out.splitlines() if " candidates, " in line]
    assert line == (
        "1 candidates, 1 kept from their rows, 0 already extracted with "
        f"{kansei.settings.openai_model} and prompt {prompt_sha}, 0 need the model, sending 0 "
        f"(LLM_MAX_POSTINGS=0, {kansei.settings.llm_daily_limit} of "
        f"LLM_DAILY_LIMIT={kansei.settings.llm_daily_limit} unused in the last 24 hours)"
    )


async def test_a_new_posting_past_the_cap_is_saved_once_a_later_run_opens_it(ingest):
    pages = {
        BOARD: board_page({"101": "SREエンジニア", "102": "QAエンジニア"}),
        f"{BOARD}/101": job_page("SRE"),
        f"{BOARD}/102": job_page("QA"),
    }
    await ingest.run(pages, cap=1)

    assert ingest.postings() == [("SRE", "東京都 港区", "SREエンジニア", True)]
    assert ingest.pages() == [("101", "SREエンジニア", True)]

    await ingest.run(pages, cap=1)

    assert ingest.hrmos.requested == [BOARD, f"{BOARD}/102"]
    assert ingest.postings() == [
        ("SRE", "東京都 港区", "SREエンジニア", True),
        ("QA", "東京都 港区", "QAエンジニア", True),
    ]


async def test_a_failed_refresh_is_stamped_and_keeps_the_stored_posting(ingest):
    await ingest.run(SRE)

    await ingest.run({BOARD: SRE[BOARD]})

    assert ingest.hrmos.requested == [BOARD, f"{BOARD}/101"]
    assert ingest.postings() == [("SRE", "東京都 港区", "SREエンジニア", True)]
    assert ingest.pages() == [("101", "SREエンジニア", True)]


async def test_a_changed_posting_whose_page_fails_still_counts_as_changed(ingest):
    await ingest.run(SRE)

    await ingest.run({BOARD: board_page({"101": "【急募】SREエンジニア"})})

    assert ingest.postings() == [("SRE", "東京都 港区", "SREエンジニア", True)]
    assert ingest.pages() == [("101", "SREエンジニア", True)]


async def test_a_new_page_that_fails_is_not_recorded_and_comes_first_next_run(ingest):
    listing = {BOARD: board_page({"101": "SREエンジニア", "102": "QAエンジニア"})}
    await ingest.run(listing | {f"{BOARD}/101": job_page("SRE")})

    assert ingest.postings() == [("SRE", "東京都 港区", "SREエンジニア", True)]
    assert ingest.pages() == [("101", "SREエンジニア", True)]

    await ingest.run(listing | {f"{BOARD}/102": job_page("QA")}, cap=1)

    assert ingest.hrmos.requested == [BOARD, f"{BOARD}/102"]
    assert ingest.pages() == [("101", "SREエンジニア", False), ("102", "QAエンジニア", True)]


async def test_a_posting_that_stopped_being_a_candidate_is_not_seen_again_until_its_page_says_so(ingest):
    abroad = {
        BOARD: SRE[BOARD],
        f"{BOARD}/101": job_page("SRE", job_location=[address("California", "San Francisco")]),
    }
    await ingest.run(SRE)
    await ingest.run(abroad)
    assert ingest.postings() == [("SRE", "東京都 港区", "SREエンジニア", False)]

    await ingest.run(abroad, cap=0)
    assert ingest.postings() == [("SRE", "東京都 港区", "SREエンジニア", False)]

    await ingest.run({BOARD: SRE[BOARD]})
    assert ingest.postings() == [("SRE", "東京都 港区", "SREエンジニア", False)]

    await ingest.run(SRE)
    assert ingest.postings() == [("SRE", "東京都 港区", "SREエンジニア", True)]


async def test_each_run_reports_its_hrmos_reads_in_one_line(ingest, capsys):
    await ingest.run(SRE)
    capsys.readouterr()

    await ingest.run({
        BOARD: board_page({"101": "【急募】SREエンジニア", "102": "QAエンジニア"}, pages=(2,)),
        f"{BOARD}?page=2": board_page({"103": "iOSエンジニア", "104": "MLエンジニア"}, pages=(1,)),
        f"{BOARD}/101": job_page("SRE"),
        f"{BOARD}/102": job_page("QA"),
    }, cap=2, boards=("hrmos:acme", "hrmos:closed"))

    assert [line for line in capsys.readouterr().out.splitlines() if line.startswith("hrmos:")] == [
        "hrmos: 1 boards, 2 listing pages, 2 job pages opened (1 new, 1 refreshed), 2 new postings left waiting"
    ]


@pytest.mark.parametrize(
    ("globex_pages", "cap"),
    [
        pytest.param({"https://hrmos.co/pages/globex/jobs/201": job_page("QA")}, 1, id="left waiting"),
        pytest.param({}, 2, id="failed"),
    ],
)
async def test_a_board_with_a_new_posting_not_read_yet_is_read_again_next_run(ingest, globex_pages, cap):
    globex = "https://hrmos.co/pages/globex/jobs"
    initech = "https://hrmos.co/pages/initech/jobs"
    for token in ("acme", "globex", "initech"):
        ingest.session.add(Board(source="hrmos", token=token, name=token, logo_url="https://example.com/logo.png"))
        ingest.session.flush()
    ingest.session.commit()

    await ingest.run(SRE | globex_pages | {
        globex: board_page({"201": "QAエンジニア"}).replace(BOARD, globex),
        initech: board_page({"301": "経理"}).replace(BOARD, initech),
    }, cap=cap, boards=None)

    assert kansei.boards_to_fetch(ingest.session, datetime.now(UTC)) == ["hrmos:acme", "hrmos:globex"]
