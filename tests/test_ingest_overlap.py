import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

import kansei
from kansei.db import engine


@pytest.fixture
def run(monkeypatch):
    """Runs the ingest on the real engine, where it saves nothing, and returns the paths it requested."""
    monkeypatch.setattr(kansei.settings, "boards", ["greenhouse:overlap1"])
    monkeypatch.setattr(kansei.settings, "name_and_logo_boards_per_run", 0)
    monkeypatch.setattr(kansei.settings, "llm_max_postings", 0)

    async def run(during=None) -> list[str]:
        requested = []

        async def handle(request: httpx.Request) -> httpx.Response:
            requested.append(request.url.path)
            if during:
                await during()
            return httpx.Response(200, json={"jobs": []})

        with monkeypatch.context() as patch:
            patch.setattr(kansei, "board_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
            await kansei.amain()
        return requested

    return run


async def test_a_run_started_during_another_says_so_and_requests_nothing(run, capsys):
    second = []

    async def start_another() -> None:
        capsys.readouterr()
        second.append((await run(), capsys.readouterr().out))

    first = await run(during=start_another)

    assert first == ["/v1/boards/overlap1/jobs"]
    assert second == [([], "another ingest run is still going, so this one stops without fetching anything\n")]


async def test_a_run_killed_partway_does_not_block_the_next(run):
    async def kill() -> None:
        with engine.connect() as other:
            killed = other.scalars(text(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_locks JOIN pg_database ON oid = database "
                "WHERE locktype = 'advisory' AND datname = current_database()"
            )).all()
        assert killed == [True]

    with pytest.raises(OperationalError):
        await run(during=kill)

    assert await run() == ["/v1/boards/overlap1/jobs"]
