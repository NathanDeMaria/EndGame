import gzip
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

from . import cli, scoreboards
from .scoreboards import (
    ScoreboardStore,
    events_in,
    fetch_postseason_scoreboard,
    game_notes,
)


class _FakeS3:
    """Just enough of an aiobotocore client for the scoreboard store."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put_object(self, Bucket: str, Key: str, Body: bytes) -> None:
        self.objects[Key] = Body

    async def get_object(self, Bucket: str, Key: str) -> dict:
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        body = self.objects[Key]

        class _Stream:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def read(self) -> bytes:
                return body

        return {"Body": _Stream()}


def _event(game_id: str, *headlines: str) -> dict:
    return {
        "id": game_id,
        "competitions": [{"notes": [{"headline": h} for h in headlines]}],
    }


def _body(*events: dict) -> bytes:
    # `leagues` stands in for everything else ESPN sends: it has to survive.
    return json.dumps({"leagues": [{"id": "23"}], "events": list(events)}).encode()


async def test_a_scoreboard_is_stored_whole_under_its_season_and_division() -> None:
    s3 = _FakeS3()
    store = ScoreboardStore(s3, "bucket")
    body = _body(_event("401677183", "Rose Bowl"))

    assert await store.save(body, "ncaafb", 2024, "fbs")

    assert list(s3.objects) == ["scoreboards/ncaafb/2024/post-fbs.json.gz"]
    assert gzip.decompress(s3.objects["scoreboards/ncaafb/2024/post-fbs.json.gz"]) == (
        body
    )
    assert await store.load("ncaafb", 2024, "fbs") == json.loads(body)


async def test_an_empty_response_does_not_replace_a_stored_postseason() -> None:
    s3 = _FakeS3()
    store = ScoreboardStore(s3, "bucket")
    await store.save(_body(_event("1", "Rose Bowl")), "ncaafb", 2024, "fbs")

    assert not await store.save(_body(), "ncaafb", 2024, "fbs")

    assert game_notes(await store.load("ncaafb", 2024, "fbs")) == {"1": "Rose Bowl"}


async def test_an_empty_response_is_stored_when_nothing_is() -> None:
    # August: ESPN hasn't listed the bowls yet, and that is what it said.
    s3 = _FakeS3()
    store = ScoreboardStore(s3, "bucket")

    assert await store.save(_body(), "ncaafb", 2026, "fbs")

    assert await store.load("ncaafb", 2026, "fbs") == json.loads(_body())


async def test_a_later_pull_replaces_the_stored_copy() -> None:
    s3 = _FakeS3()
    store = ScoreboardStore(s3, "bucket")
    await store.save(_body(_event("1", "Rose Bowl")), "ncaafb", 2026, "fbs")

    later = _body(_event("1", "Rose Bowl"), _event("2", "Sugar Bowl"))
    assert await store.save(later, "ncaafb", 2026, "fbs")

    assert len((await store.load("ncaafb", 2026, "fbs"))["events"]) == 2


def test_a_games_note_is_espns_headline_as_written() -> None:
    scoreboard = {
        "events": [
            _event("1", "College Football Playoff Semifinal at the Orange Bowl"),
            _event("2", "Sugar Bowl", "Rescheduled from Jan 1"),
            _event("3"),
            {"id": "4", "competitions": [{}]},
        ]
    }
    assert game_notes(scoreboard) == {
        "1": "College Football Playoff Semifinal at the Orange Bowl",
        "2": "Sugar Bowl | Rescheduled from Jan 1",
    }


@pytest.mark.parametrize("body", [b"<html>503</html>", b"{}", b'{"events": null}'])
def test_a_body_without_events_is_not_a_scoreboard(body: bytes) -> None:
    with pytest.raises(ValueError, match="Not a scoreboard"):
        events_in(body)


class _Content:
    def __init__(self, data: bytes) -> None:
        self.data = data


async def test_the_request_is_the_season_pulls_postseason_one() -> None:
    asked: list[tuple[str, dict]] = []

    async def fake_get(url: str, parameters: dict) -> _Content:
        asked.append((url, parameters))
        return _Content(_body())

    with patch.object(scoreboards, "get", fake_get):
        assert await fetch_postseason_scoreboard("ncaafb", 2024, "fcs") == _body()

    [(url, parameters)] = asked
    assert url.endswith("/football/college-football/scoreboard")
    # Season type 3, "week 1": the whole postseason in one response.
    assert parameters == dict(
        lang="en",
        region="us",
        calendartype="blacklist",
        limit=300,
        seasontype=3,
        dates=2024,
        week=1,
        groups=81,
    )


async def test_a_response_that_isnt_a_scoreboard_is_not_returned() -> None:
    async def fake_get(url: str, parameters: dict) -> _Content:
        return _Content(b"<html>Access Denied</html>")

    with patch.object(scoreboards, "get", fake_get):
        with pytest.raises(ValueError, match="Not a scoreboard"):
            await fetch_postseason_scoreboard("ncaafb", 2024, "fbs")


async def test_the_command_stores_every_division_of_every_season_asked_for() -> None:
    s3 = _FakeS3()

    @asynccontextmanager
    async def fake_store() -> AsyncGenerator[ScoreboardStore]:
        yield ScoreboardStore(s3, "bucket")

    async def fake_fetch(league: str, year: int, group: str) -> bytes:
        return _body(_event(f"{year}-{group}", "A Bowl"))

    with (
        patch.object(cli, "get_scoreboard_store", fake_store),
        patch.object(cli, "fetch_postseason_scoreboard", fake_fetch),
    ):
        await cli.postseason_scoreboards("ncaafb", 2023, last_year=2024)

    assert sorted(s3.objects) == [
        f"scoreboards/ncaafb/{year}/post-{group}.json.gz"
        for year in (2023, 2024)
        for group in ("d23", "fbs", "fcs")
    ]


async def test_the_command_refuses_a_league_it_has_no_request_for() -> None:
    with pytest.raises(ValueError, match="No postseason scoreboard for 'nhl'"):
        await cli.postseason_scoreboards("nhl", 2024)
