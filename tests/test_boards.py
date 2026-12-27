from datetime import UTC, datetime, timedelta
from typing import get_args

import httpx
import pytest
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError

import kansei
from kansei import (
    boards_to_backfill,
    boards_to_fetch,
    fetch_names_and_logos,
    record_reads,
    remove_board,
    save_names_and_logos,
    save_postings,
)
from kansei.db import Board, BoardSource, BoardStatus, Follow, Posting, Tracked, User
from kansei.sources import NameAndLogo

NOW = datetime(2026, 11, 10, 9, 0, 5, tzinfo=UTC)


def test_boards_to_fetch_reads_the_table_in_id_order(session, monkeypatch):
    monkeypatch.setattr(kansei.settings, "boards", None)
    session.execute(delete(Board))
    session.add(Board(source="lever", token="b"))
    session.flush()
    session.add(Board(source="greenhouse", token="a"))
    session.flush()

    assert boards_to_fetch(session, NOW) == ["lever:b", "greenhouse:a"]


def test_boards_to_fetch_reads_busy_boards_hourly_and_quiet_ones_daily(session, monkeypatch, make_posting):
    monkeypatch.setattr(kansei.settings, "boards", None)
    session.execute(delete(Board))
    an_hour_ago = NOW - timedelta(hours=1)
    followed = Board(source="greenhouse", token="followed", last_read_at=an_hour_ago)
    ada = User(email="ada@example.com", password_hash="not a real hash")
    session.add_all([
        Board(source="lever", token="listed", last_read_at=an_hour_ago),
        followed,
        Board(source="ashby", token="read-23h", last_read_at=NOW - timedelta(hours=23)),
        Board(source="greenhouse", token="read-25h", last_read_at=NOW - timedelta(hours=25)),
        Board(source="hrmos", token="never-read"),
        Board(source="lever", token="delisted", last_read_at=an_hour_ago),
        Board(source="lever", token="other-source", last_read_at=an_hour_ago),
        Board(source="greenhouse", token="removed", status="removed"),
        ada,
    ])
    session.flush()
    session.add(Follow(user_id=ada.id, board_id=followed.id))
    save_postings(session, [
        make_posting(source="lever", token="listed", url="https://example.com/listed"),
        make_posting(source="greenhouse", token="removed", url="https://example.com/removed"),
        make_posting(source="greenhouse", token="other-source", url="https://example.com/other-source"),
    ], NOW - timedelta(days=1))
    save_postings(session, [
        make_posting(source="lever", token="delisted", url="https://example.com/delisted"),
    ], NOW - timedelta(days=3))

    assert boards_to_fetch(session, NOW) == [
        "lever:listed",
        "greenhouse:followed",
        "greenhouse:read-25h",
        "hrmos:never-read",
    ]


def test_record_reads_stamps_only_the_boards_read(session):
    session.execute(delete(Board))
    earlier = NOW - timedelta(hours=5)
    session.add_all([
        Board(source="lever", token="a", last_read_at=earlier),
        Board(source="greenhouse", token="a", last_read_at=earlier),
        Board(source="ashby", token="c"),
    ])
    session.flush()

    record_reads(session, {"lever:a": [], "ashby:c": httpx.ConnectError("down"), "greenhouse:not-on-kansei": []}, NOW)

    assert session.execute(select(Board.source, Board.token, Board.last_read_at).order_by(Board.id)).all() == [
        ("lever", "a", NOW),
        ("greenhouse", "a", earlier),
        ("ashby", "c", NOW),
    ]


def test_record_reads_stamps_as_many_boards_as_discovery_brings(session):
    session.execute(delete(Board))
    tokens = [f"board-{n}" for n in range(15_000)]
    session.execute(insert(Board), [{"source": "greenhouse", "token": token} for token in tokens])

    record_reads(session, {f"greenhouse:{token}": [] for token in tokens}, NOW)

    assert session.execute(select(Board.last_read_at, func.count()).group_by(Board.last_read_at)).all() == [(NOW, 15_000)]


def test_record_reads_marks_a_board_gone_once_its_reads_have_failed_for_seven_days(session):
    session.execute(delete(Board))
    down = httpx.ConnectError("down")
    session.add_all([
        Board(source="lever", token="back", failing_since=NOW - timedelta(days=8)),
        Board(source="lever", token="first-failure"),
        Board(source="lever", token="failing-6d", failing_since=NOW - timedelta(days=6)),
        Board(source="lever", token="failing-7d", failing_since=NOW - timedelta(days=7)),
        Board(source="greenhouse", token="failing-8d", failing_since=NOW - timedelta(days=8)),
        Board(source="lever", token="not-read", failing_since=NOW - timedelta(days=8)),
        Board(source="lever", token="removed", status="removed", failing_since=NOW - timedelta(days=8)),
    ])
    session.flush()

    gone = record_reads(session, {
        "lever:back": [{"id": "1"}],
        "lever:first-failure": down,
        "lever:failing-6d": down,
        "lever:failing-7d": down,
        "greenhouse:failing-8d": httpx.HTTPStatusError("404", request=None, response=None),
        "lever:removed": down,
    }, NOW)

    assert gone == ["lever:failing-7d", "greenhouse:failing-8d"]
    assert session.execute(select(Board.token, Board.status, Board.failing_since).order_by(Board.id)).all() == [
        ("back", "active", None),
        ("first-failure", "active", NOW),
        ("failing-6d", "active", NOW - timedelta(days=6)),
        ("failing-7d", "gone", NOW - timedelta(days=7)),
        ("failing-8d", "gone", NOW - timedelta(days=8)),
        ("not-read", "active", NOW - timedelta(days=8)),
        ("removed", "removed", NOW - timedelta(days=8)),
    ]


def test_boards_to_fetch_skips_removed_and_gone_boards_even_with_followers(session, monkeypatch):
    monkeypatch.setattr(kansei.settings, "boards", None)
    session.execute(delete(Board))
    gone = Board(source="hrmos", token="d", status="gone")
    ada = User(email="ada@example.com", password_hash="not a real hash")
    session.add_all([
        Board(source="lever", token="a"),
        Board(source="greenhouse", token="b", status="removed"),
        Board(source="ashby", token="c"),
        gone,
        ada,
    ])
    session.flush()
    session.add(Follow(user_id=ada.id, board_id=gone.id))
    session.flush()

    assert boards_to_fetch(session, NOW) == ["lever:a", "ashby:c"]


def test_the_name_and_logo_backfill_skips_removed_and_gone_boards(session):
    session.execute(delete(Board))
    session.add_all([
        Board(source="lever", token="a"),
        Board(source="greenhouse", token="b", status="removed"),
        Board(source="ashby", token="c", status="gone"),
    ])
    session.flush()

    assert [(board.source, board.token) for board in boards_to_backfill(session, NOW, cap=10)] == [("lever", "a")]


def test_a_new_board_is_active(session):
    session.execute(delete(Board))
    session.add(Board(source="lever", token="a"))
    session.flush()

    assert session.scalars(select(Board.status)).all() == ["active"]


def test_the_database_rejects_an_unknown_board_status(session):
    session.add(Board(source="lever", token="a", status="deleted"))

    with pytest.raises(IntegrityError, match="ck_boards_status"):
        session.flush()


def test_the_database_accepts_every_board_status(session):
    session.execute(delete(Board))
    session.add_all(Board(source="lever", token=status, status=status) for status in get_args(BoardStatus))
    session.flush()

    assert session.scalars(select(Board.status).order_by(Board.id)).all() == ["active", "removed", "gone"]


def test_boards_to_fetch_returns_the_override_whatever_the_table_holds(session, monkeypatch):
    monkeypatch.setattr(kansei.settings, "boards", ["lever:mujininc"])
    session.add(Board(source="greenhouse", token="a"))
    session.flush()

    assert boards_to_fetch(session, NOW) == ["lever:mujininc"]


@pytest.mark.parametrize("source", get_args(BoardSource))
def test_the_database_accepts_every_board_source(session, source):
    session.execute(delete(Board))
    session.add(Board(source=source, token="a"))
    session.flush()

    assert session.execute(select(Board.source, Board.token)).all() == [(source, "a")]


async def test_the_ingest_asks_only_for_what_each_board_is_missing_and_keeps_failures_null(session):
    session.execute(delete(Board))
    session.add_all([
        Board(source="greenhouse", token="anthropic", name="Anthropic"),
        Board(source="lever", token="mujininc", logo_url="https://example.com/mujin.png"),
        Board(source="greenhouse", token="gone", logo_url="https://example.com/gone.png"),
    ])
    session.flush()
    requested = []

    def handler(request):
        requested.append(str(request.url))
        if request.url.host == "jobs.lever.co":
            return httpx.Response(200, text="<html><head><title>Mujin</title></head></html>")
        return httpx.Response(404, json={"name": "Gone"})

    to_backfill = boards_to_backfill(session, NOW, cap=10)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await fetch_names_and_logos(client, to_backfill)
    save_names_and_logos(session, found, NOW)

    assert sorted(requested) == [
        "https://boards-api.greenhouse.io/v1/boards/gone",
        "https://job-boards.greenhouse.io/anthropic",
        "https://jobs.lever.co/mujininc",
    ]
    assert {f"{board.source}:{board.token}": tuple(answer) for board, answer in found.items()} == {
        "greenhouse:anthropic": (None, None, {"logo": "HTTP 404"}),
        "lever:mujininc": ("Mujin", None, {}),
        "greenhouse:gone": (None, None, {"name": "HTTP 404"}),
    }
    assert session.execute(select(Board.source, Board.token, Board.name).order_by(Board.id)).all() == [
        ("greenhouse", "anthropic", "Anthropic"),
        ("lever", "mujininc", "Mujin"),
        ("greenhouse", "gone", None),
    ]


def test_the_name_and_logo_backfill_tries_a_board_at_most_once_a_day(session):
    session.execute(delete(Board))
    session.add_all([
        Board(source="lever", token="never-tried"),
        Board(source="lever", token="tried-23h", name_and_logo_tried_at=NOW - timedelta(hours=23)),
        Board(source="lever", token="tried-25h", name_and_logo_tried_at=NOW - timedelta(hours=25)),
    ])
    session.flush()

    to_backfill = boards_to_backfill(session, NOW, cap=10)
    assert [board.token for board in to_backfill] == ["never-tried", "tried-25h"]

    save_names_and_logos(session, dict.fromkeys(to_backfill, NameAndLogo(None, None, {})), NOW)

    assert [board.token for board in boards_to_backfill(session, NOW + timedelta(hours=23), cap=10)] == ["tried-23h"]


@pytest.mark.parametrize(
    ("cap", "tokens"),
    [(10, ["new-1", "new-2", "tried-50h", "nameless-30h", "logoless-25h"]), (3, ["new-1", "new-2", "tried-50h"]), (0, [])],
)
def test_the_name_and_logo_backfill_takes_never_tried_boards_then_the_oldest_tries_up_to_the_cap(session, cap, tokens):
    session.execute(delete(Board))
    logo = "https://example.com/logo.png"
    for board in [
        Board(source="lever", token="logoless-25h", name="Acme", name_and_logo_tried_at=NOW - timedelta(hours=25)),
        Board(source="lever", token="new-1"),
        Board(source="lever", token="complete", name="Globex", logo_url=logo),
        Board(source="lever", token="nameless-30h", logo_url=logo, name_and_logo_tried_at=NOW - timedelta(hours=30)),
        Board(source="lever", token="tried-50h", name_and_logo_tried_at=NOW - timedelta(hours=50)),
        Board(source="lever", token="new-2"),
    ]:
        session.add(board)
        session.flush()

    assert [board.token for board in boards_to_backfill(session, NOW, cap)] == tokens


def test_saving_never_overwrites_a_name_set_after_the_read(session):
    session.execute(delete(Board))
    renamed = Board(source="lever", token="mujininc")
    failed = Board(source="greenhouse", token="gone")
    fetched = Board(source="greenhouse", token="anthropic")
    session.add_all([renamed, failed, fetched])
    session.flush()
    session.execute(update(Board).where(Board.id == renamed.id).values(name="Mujin Inc."))

    names = {renamed: "Mujin", failed: None, fetched: "Anthropic"}
    save_names_and_logos(session, {board: NameAndLogo(name, None, {}) for board, name in names.items()}, NOW)

    assert session.execute(select(Board.source, Board.token, Board.name).order_by(Board.id)).all() == [
        ("lever", "mujininc", "Mujin Inc."),
        ("greenhouse", "gone", None),
        ("greenhouse", "anthropic", "Anthropic"),
    ]


def test_the_database_rejects_a_board_named_the_empty_string(session):
    session.add(Board(source="greenhouse", token="a", name=""))

    with pytest.raises(IntegrityError, match="ck_boards_name"):
        session.flush()


def test_the_database_rejects_a_board_logo_url_of_the_empty_string(session):
    session.add(Board(source="greenhouse", token="a", logo_url=""))

    with pytest.raises(IntegrityError, match="ck_boards_logo_url"):
        session.flush()


def test_removing_a_board_deletes_only_its_follows_and_keeps_its_postings_and_tracked_rows(session, make_posting):
    session.execute(delete(Board))
    junk = Board(source="greenhouse", token="kansei-junk")
    kept = Board(source="lever", token="kansei-kept")
    ada = User(email="ada@example.com", password_hash="not a real hash")
    bob = User(email="bob@example.com", password_hash="not a real hash")
    session.add_all([junk, kept, ada, bob])
    session.flush()
    session.add_all([
        Follow(user_id=ada.id, board_id=junk.id),
        Follow(user_id=bob.id, board_id=junk.id),
        Follow(user_id=ada.id, board_id=kept.id),
    ])
    ids = save_postings(
        session,
        [make_posting(token="kansei-junk", url="https://example.com/junk")],
        datetime(2026, 11, 1, tzinfo=UTC),
    )
    session.add(Tracked(
        user_id=ada.id,
        posting_id=ids["https://example.com/junk"],
        stage="applied",
        note="Called back",
        moved_at=datetime(2026, 11, 2, tzinfo=UTC),
    ))
    session.flush()

    remove_board(session, "greenhouse:kansei-junk")

    assert session.execute(select(Board.source, Board.token, Board.status).order_by(Board.id)).all() == [
        ("greenhouse", "kansei-junk", "removed"),
        ("lever", "kansei-kept", "active"),
    ]
    user_ids = [ada.id, bob.id]
    assert session.execute(select(Follow.user_id, Follow.board_id).where(Follow.user_id.in_(user_ids))).all() == [
        (ada.id, kept.id),
    ]
    assert session.execute(select(Posting.url, Posting.token).where(Posting.token == "kansei-junk")).all() == [
        ("https://example.com/junk", "kansei-junk"),
    ]
    assert session.execute(
        select(Tracked.user_id, Tracked.posting_id, Tracked.stage, Tracked.note).where(Tracked.user_id.in_(user_ids))
    ).all() == [
        (ada.id, ids["https://example.com/junk"], "applied", "Called back"),
    ]


def test_removing_a_gone_board_makes_it_removed(session):
    session.execute(delete(Board))
    session.add(Board(source="greenhouse", token="kansei-gone", status="gone"))
    session.flush()

    remove_board(session, "greenhouse:kansei-gone")

    assert session.execute(select(Board.source, Board.token, Board.status)).all() == [
        ("greenhouse", "kansei-gone", "removed"),
    ]


@pytest.mark.parametrize("board", ["greenhouse:kansei-missing", "lever:kansei-junk", "kansei-junk"])
def test_removing_a_board_that_isnt_on_kansei_fails_and_changes_nothing(session, board):
    session.execute(delete(Board))
    session.add(Board(source="greenhouse", token="kansei-junk"))
    session.flush()

    with pytest.raises(LookupError, match=f"^no board {board} on kansei$"):
        remove_board(session, board)
    assert session.execute(select(Board.source, Board.token, Board.status)).all() == [
        ("greenhouse", "kansei-junk", "active"),
    ]


async def test_the_ingest_fills_a_missing_logo_and_leaves_an_existing_one_alone(session):
    session.execute(delete(Board))
    session.add_all([
        Board(source="lever", token="mujininc", logo_url="https://example.com/mujin.png"),
        Board(source="greenhouse", token="anthropic", name="Anthropic"),
        Board(source="greenhouse", token="gone", name="Gone"),
        Board(source="lever", token="removed", status="removed"),
    ])
    session.flush()
    requested = []

    def handler(request):
        requested.append(str(request.url))
        if request.url.path == "/anthropic":
            return httpx.Response(200, text='<html><img src="https://example.com/anthropic.png" alt="Anthropic Logo"></html>')
        return httpx.Response(404)

    to_backfill = boards_to_backfill(session, NOW, cap=10)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        found = await fetch_names_and_logos(client, to_backfill)
    save_names_and_logos(session, found, NOW)

    assert sorted(requested) == [
        "https://job-boards.greenhouse.io/anthropic",
        "https://job-boards.greenhouse.io/gone",
        "https://jobs.lever.co/mujininc",
    ]
    assert session.execute(select(Board.token, Board.logo_url).order_by(Board.id)).all() == [
        ("mujininc", "https://example.com/mujin.png"),
        ("anthropic", "https://example.com/anthropic.png"),
        ("gone", None),
        ("removed", None),
    ]


def test_saving_never_overwrites_a_logo_set_after_the_read(session):
    session.execute(delete(Board))
    replaced = Board(source="lever", token="mujininc")
    fetched = Board(source="greenhouse", token="anthropic")
    session.add_all([replaced, fetched])
    session.flush()
    session.execute(update(Board).where(Board.id == replaced.id).values(logo_url="https://example.com/new.png"))

    logos = {replaced: "https://example.com/old.png", fetched: "https://example.com/anthropic.png"}
    save_names_and_logos(session, {board: NameAndLogo(None, logo, {}) for board, logo in logos.items()}, NOW)

    assert session.execute(select(Board.token, Board.logo_url).order_by(Board.id)).all() == [
        ("mujininc", "https://example.com/new.png"),
        ("anthropic", "https://example.com/anthropic.png"),
    ]
