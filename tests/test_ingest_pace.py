import asyncio
import json

import httpx
import pytest
from sqlalchemy import delete

import kansei
from kansei.db import Board

JOB = {
    "id": 1,
    "title": "Software Engineer",
    "absolute_url": "https://job-boards.greenhouse.io/pace1/jobs/1",
    "updated_at": "2026-12-01T00:00:00Z",
    "location": {"name": "Tokyo, Japan"},
}
REAL_SLEEP = asyncio.sleep
PAGES = {
    "https://boards-api.greenhouse.io/v1/boards/pace1/jobs": {"jobs": [JOB]},
    "https://boards-api.greenhouse.io/v1/boards/pace1/jobs/1": {"content": "Build things."},
    "https://boards-api.greenhouse.io/v1/boards/pace2/jobs": {"jobs": []},
}


@pytest.fixture
def events(session, monkeypatch):
    """The URLs a run requests and the waits before them, for two Greenhouse boards around a Lever one."""
    events = []

    async def sleep(delay: float) -> None:
        events.append(delay)

    def handle(request: httpx.Request) -> httpx.Response:
        events.append(str(request.url))
        page = PAGES.get(str(request.url))
        return httpx.Response(404) if page is None else httpx.Response(200, json=page)

    session.execute(delete(Board))
    for source, token in [("greenhouse", "pace1"), ("lever", "pace3"), ("greenhouse", "pace2")]:
        session.add(Board(source=source, token=token))
        session.flush()
    session.commit()
    monkeypatch.setattr(kansei, "engine", session.connection())
    monkeypatch.setattr(kansei.settings, "boards", None)
    monkeypatch.setattr(kansei.settings, "llm_max_postings", 0)
    monkeypatch.setattr(kansei, "board_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return events


async def test_a_run_sends_all_its_greenhouse_requests_at_one_pace_of_480_a_minute(events, monkeypatch):
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: 1000.0)

    await kansei.amain()

    assert events == [
        0, "https://boards-api.greenhouse.io/v1/boards/pace1",
        0.125, "https://job-boards.greenhouse.io/pace1",
        "https://jobs.lever.co/pace3",
        "https://jobs.lever.co/pace3",
        0.25, "https://boards-api.greenhouse.io/v1/boards/pace2",
        0.375, "https://job-boards.greenhouse.io/pace2",
        0.5, "https://boards-api.greenhouse.io/v1/boards/pace1/jobs",
        "https://api.lever.co/v0/postings/pace3?mode=json",
        0.625, "https://boards-api.greenhouse.io/v1/boards/pace2/jobs",
        0.75, "https://boards-api.greenhouse.io/v1/boards/pace1/jobs/1",
    ]


async def test_a_run_asks_ashby_once_a_board_for_its_name_and_logo_at_90_a_minute(session, events, monkeypatch):
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: 0.0)
    session.execute(delete(Board))
    session.add_all(Board(source="ashby", token=f"pace{n}") for n in range(1, 4))
    session.commit()

    await kansei.amain()

    graphql = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiOrganizationFromHostedJobsPageName"
    assert events == [
        0, graphql,
        pytest.approx(2 / 3), graphql,
        pytest.approx(4 / 3), graphql,
        "https://api.ashbyhq.com/posting-api/job-board/pace1",
        "https://api.ashbyhq.com/posting-api/job-board/pace2",
        "https://api.ashbyhq.com/posting-api/job-board/pace3",
    ]


async def test_ashby_timing_out_on_every_lookup_still_leaves_most_of_the_hour(monkeypatch):
    clock, waiting = 0.0, []

    async def sleep(delay: float) -> None:
        done = asyncio.Event()
        waiting.append((clock + delay, len(waiting), done))
        await done.wait()

    async def times_out(request: httpx.Request) -> httpx.Response:
        await sleep(kansei.settings.request_timeout)
        raise httpx.ReadTimeout("timed out", request=request)

    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: clock)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    boards = [Board(source="ashby", token=f"slow{n}") for n in range(1000)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(times_out)) as client:
        run = asyncio.create_task(kansei.fetch_names_and_logos(client, boards))
        while not run.done():
            for _ in range(20):
                await REAL_SLEEP(0)
            if waiting:
                waiting.sort()
                clock, _, done = waiting.pop(0)
                done.set()

    # The last of 1,000 requests leaves after 999 turns and times out 10 seconds later.
    assert clock == pytest.approx(999 * 60 / 90 + 10)


async def test_a_run_prints_how_many_names_and_logos_failed_per_source_and_why(session, events, monkeypatch, capsys):
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jobs.ashbyhq.com":
            match json.loads(request.content)["variables"]["organizationHostedJobsPageName"]:
                case "named":
                    return httpx.Response(200, json={"data": {"organization": {"name": "Named"}}})
                case "limited1" | "limited2":
                    return httpx.Response(429, json={"error": "Rate limit exceeded"})
        if request.url.host == "jobs.lever.co":
            return httpx.Response(200, text="<title>Acme</title>")
        return httpx.Response(404)

    session.execute(delete(Board))
    session.add_all(Board(source="ashby", token=token) for token in ("named", "limited1", "limited2"))
    session.add(Board(source="lever", token="acme", logo_url="https://example.com/acme.png"))
    session.commit()
    monkeypatch.setattr(kansei, "board_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))

    await kansei.amain()

    lines = capsys.readouterr().out.splitlines()
    assert lines[:5] == [
        "lever names: 1 found, 0 failed",
        "ashby names: 1 found, 2 failed (HTTP 429: 2)",
        "ashby logos: 0 found, 3 failed (HTTP 429: 2, no logo: 1)",
        "  no company name for ashby:limited1",
        "  no company name for ashby:limited2",
    ]


async def test_a_run_past_its_name_and_logo_cap_still_reads_every_board(events, monkeypatch):
    monkeypatch.setattr(kansei.settings, "name_and_logo_boards_per_run", 1)

    await kansei.amain()

    assert [event for event in events if isinstance(event, str)] == [
        "https://boards-api.greenhouse.io/v1/boards/pace1",
        "https://job-boards.greenhouse.io/pace1",
        "https://boards-api.greenhouse.io/v1/boards/pace1/jobs",
        "https://api.lever.co/v0/postings/pace3?mode=json",
        "https://boards-api.greenhouse.io/v1/boards/pace2/jobs",
        "https://boards-api.greenhouse.io/v1/boards/pace1/jobs/1",
    ]


async def test_a_request_takes_its_turn_only_once_one_of_the_20_before_it_is_done(events, monkeypatch):
    answer = asyncio.Event()
    requested, turns_at_the_20th = [], []

    async def handle(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if len(requested) == 20:
            for _ in range(100):
                await REAL_SLEEP(0)
            turns_at_the_20th.append(len(events))
            answer.set()
        await answer.wait()
        return httpx.Response(200, json={"jobs": []})

    tokens = [f"slow{n}" for n in range(25)]
    monkeypatch.setattr(kansei.settings, "name_and_logo_boards_per_run", 0)
    monkeypatch.setattr(kansei.settings, "boards", [f"greenhouse:{token}" for token in tokens])
    monkeypatch.setattr(kansei, "board_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))

    await kansei.amain()

    assert turns_at_the_20th == [20]
    assert requested == [f"/v1/boards/{token}/jobs" for token in tokens]


async def test_paced_hosts_queue_for_their_own_connections(monkeypatch):
    pools = {}

    async def handle(pool: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        pools[request.url.host] = pool
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    greenhouse = ["boards-api.greenhouse.io", "job-boards.greenhouse.io"]
    others = ["api.lever.co", "jobs.lever.co", "api.ashbyhq.com", "hrmos.co"]
    async with kansei.board_client() as client:
        for host in [*greenhouse, "jobs.ashbyhq.com", *others]:
            await client.get(f"https://{host}/")

    shared = pools["hrmos.co"]
    assert [host for host in pools if pools[host] is shared] == others
    assert pools["boards-api.greenhouse.io"] is pools["job-boards.greenhouse.io"]
    assert pools["jobs.ashbyhq.com"] is not pools["boards-api.greenhouse.io"]
