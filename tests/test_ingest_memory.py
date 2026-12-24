import asyncio
import gc
import json
import tracemalloc
from collections.abc import AsyncIterator

import httpx
import pytest

import kansei

TEXT = "x" * 2_000_000


def ashby_job(job_id: str, title: str, **overrides) -> dict:
    return {
        "id": job_id,
        "title": title,
        "jobUrl": f"https://jobs.ashbyhq.com/memory1/{job_id}",
        "publishedAt": "2026-12-01T00:00:00Z",
        "location": "Tokyo, Japan",
        "secondaryLocations": [],
        "descriptionPlain": TEXT,
        **overrides,
    }


CANDIDATE = ashby_job("1", "Software Engineer")
NOT_ENGINEERING = ashby_job("2", "Account Executive")
ABROAD = ashby_job("3", "Software Engineer", location="Dublin, Ireland")
INVALID = ashby_job("4", "Software Engineer", jobUrl="not-a-url")


@pytest.fixture
def run(session, monkeypatch):
    """Runs the ingest and returns how many texts it still holds once the board is read."""
    monkeypatch.setattr(kansei, "engine", session.connection())
    monkeypatch.setattr(kansei.settings, "name_and_logo_boards_per_run", 0)
    monkeypatch.setattr(kansei.settings, "llm_max_postings", 0)

    async def run(jobs: list[dict], source: str = "ashby") -> int:
        monkeypatch.setattr(kansei.settings, "boards", [f"{source}:memory1", "greenhouse:memory2"])
        held = []

        async def board() -> AsyncIterator[bytes]:
            yield json.dumps({"jobs": jobs}).encode()

        async def handle(request: httpx.Request) -> httpx.Response:
            if "memory1" in request.url.path:
                return httpx.Response(200, content=board())
            for _ in range(100):
                await asyncio.sleep(0)
            held.append(round((tracemalloc.get_traced_memory()[0] - before) / len(TEXT)))
            return httpx.Response(200, json={"jobs": []})

        monkeypatch.setattr(kansei, "board_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
        gc.collect()
        # With the collector off, a text left in a reference cycle counts as held.
        gc.disable()
        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            await kansei.amain()
        finally:
            tracemalloc.stop()
            gc.enable()
        [texts] = held
        return texts

    return run


async def test_a_run_holds_only_a_boards_candidates_once_it_is_read_and_still_counts_the_rest(run, capsys):
    assert await run([CANDIDATE, NOT_ENGINEERING, ABROAD, INVALID]) == 1

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("4 jobs from 2/2 boards in ")
    assert lines[1] == "3 validated, 1 invalid"
    assert lines[3].startswith("1 candidates, ")


async def test_a_run_holds_nothing_of_a_greenhouse_board_without_candidates(run):
    job = {
        "id": 1,
        "title": "Account Executive",
        "absolute_url": "https://job-boards.greenhouse.io/memory1/jobs/1",
        "updated_at": "2026-12-01T00:00:00Z",
        "location": {"name": "Tokyo, Japan"},
        "metadata": TEXT,
    }

    assert await run([job], source="greenhouse") == 0


async def test_a_run_holds_nothing_of_a_board_whose_read_fails(run, capsys):
    malformed = {"id": "5", "title": "Software Engineer"}

    assert await run([CANDIDATE, NOT_ENGINEERING, malformed]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("0 jobs from 1/2 boards in ")
    assert lines[1:3] == ["  skipped ashby:memory1: KeyError", "0 validated, 0 invalid"]
