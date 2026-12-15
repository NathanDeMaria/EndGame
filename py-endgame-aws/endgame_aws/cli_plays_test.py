from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from endgame.ncaabb import NcaabbGender
from endgame.types import Game

from . import cli
from .cli import (
    _basketball_days_to_process,
    _feed_finished,
    _merge_day,
    _play_days_to_pull,
    _pull_recent_day,
    _recent_play_days,
)

TODAY = date(2026, 11, 20)


def test_a_morning_run_pulls_yesterday_not_today() -> None:
    stored = {date(2026, 11, d) for d in range(13, 19)}
    assert _play_days_to_pull(TODAY, stored, 7) == [date(2026, 11, 19)]


def test_a_morning_run_reads_yesterday_again_when_the_evening_stored_it() -> None:
    stored = {date(2026, 11, d) for d in range(13, 20)}
    assert _play_days_to_pull(TODAY, stored, 7) == [date(2026, 11, 19)]


def test_days_a_failed_run_left_missing_are_pulled_again_oldest_first() -> None:
    stored = {date(2026, 11, 13), date(2026, 11, 14), date(2026, 11, 16)}
    assert _play_days_to_pull(TODAY, stored, 7) == [
        date(2026, 11, 15),
        date(2026, 11, 17),
        date(2026, 11, 18),
        date(2026, 11, 19),
    ]


def test_a_day_past_the_look_back_is_left_alone() -> None:
    assert _play_days_to_pull(TODAY, set(), 2) == [
        date(2026, 11, 18),
        date(2026, 11, 19),
    ]


def test_a_season_processes_the_days_its_parquet_is_missing_or_behind() -> None:
    written = datetime(2026, 3, 2, 13, tzinfo=UTC)
    raw = {
        date(2026, 2, 28): written,  # processed after the raw write
        date(2026, 3, 1): written,  # raw re-written since
        date(2026, 3, 2): written,  # never processed
        date(2025, 3, 1): written,  # last season
    }
    processed = {
        date(2026, 2, 28): written + timedelta(minutes=5),
        date(2026, 3, 1): written - timedelta(days=1),
    }
    assert _basketball_days_to_process(raw, processed, 2025) == [
        date(2026, 3, 1),
        date(2026, 3, 2),
    ]


def _final(game_id: str = "1", home: int = 70, away: int = 67) -> Game:
    return Game(
        home="Home",
        home_score=home,
        away="Away",
        away_score=away,
        neutral_site=False,
        completed=True,
        date=datetime(2026, 12, 13, 1, tzinfo=UTC),
        game_id=game_id,
    )


def _play(txt: str, home: int, away: int) -> dict:
    return {"type": {"txt": txt}, "hmScr": home, "awScr": away}


def test_a_feed_has_landed_once_its_end_game_play_carries_the_final_score() -> None:
    plays = [_play("Jump Ball", 0, 0), _play("End Game", 70, 67)]
    assert _feed_finished(plays, _final())


def test_an_end_game_play_need_not_come_last() -> None:
    # Georgia Tech at Pitt, 2026-12-13: an overturned challenge after End
    # Game, carrying a stale score.
    plays = [
        _play("End Period", 70, 67),
        _play("End Game", 70, 67),
        _play("Coach's Challenge (Overturned)", 69, 67),
    ]
    assert _feed_finished(plays, _final())


def test_a_feed_short_of_its_end_game_play_hasnt_landed() -> None:
    plays = [_play("Steal", 70, 65), _play("Lost Ball Turnover", 70, 65)]
    assert not _feed_finished(plays, _final())
    assert not _feed_finished([], _final())


def test_an_end_game_play_at_another_score_is_a_feed_still_catching_up() -> None:
    assert not _feed_finished([_play("End Game", 68, 67)], _final())


def test_a_merged_day_replaces_re_pulled_games_and_adds_new_ones() -> None:
    stored = [{"game_id": "a", "plays": [1]}, {"game_id": "b", "plays": [2]}]
    assert _merge_day(stored, {"b": [3], "c": [4]}) == [
        {"game_id": "a", "plays": [1]},
        {"game_id": "b", "plays": [3]},
        {"game_id": "c", "plays": [4]},
    ]


def test_an_empty_re_pull_never_replaces_stored_plays() -> None:
    stored = [{"game_id": "a", "plays": [1]}, {"game_id": "b", "plays": []}]
    assert _merge_day(stored, {"a": [], "b": [5]}) == [
        {"game_id": "a", "plays": [1]},
        {"game_id": "b", "plays": [5]},
    ]


def test_an_evening_run_after_midnight_reads_yesterday_and_today_central() -> None:
    # 1:30am Central on Dec 14 is 7:30 UTC.
    now = datetime(2026, 12, 14, 7, 30, tzinfo=UTC)
    assert _recent_play_days(now) == [date(2026, 12, 13), date(2026, 12, 14)]


def test_an_evening_run_before_midnight_goes_by_the_central_date() -> None:
    # 10pm Central on Dec 13 is already Dec 14 in UTC.
    now = datetime(2026, 12, 14, 4, 0, tzinfo=UTC)
    assert _recent_play_days(now) == [date(2026, 12, 12), date(2026, 12, 13)]


class _Store:
    """Just enough of the play-by-play store for an evening run."""

    def __init__(self, days: Mapping[date, Sequence[Mapping[str, Any]]]) -> None:
        self.days = dict(days)
        self.saved: list[date] = []

    async def load(self, day: date, league: NcaabbGender) -> Sequence:
        return self.days[day]

    async def save(self, value: Sequence, day: date, league: NcaabbGender) -> None:
        self.days[day] = value
        self.saved.append(day)


DAY = date(2026, 12, 13)


def _finished_on(monkeypatch: pytest.MonkeyPatch, *games: Game) -> None:
    async def finished(day: date, gender: NcaabbGender) -> list[Game]:
        return list(games)

    monkeypatch.setattr(cli, "_finished_games", finished)


async def test_an_evening_run_adds_the_games_that_landed_and_leaves_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _finished_on(
        monkeypatch, _final("stored"), _final("done"), _final("short"), _final("gone")
    )
    fetched: list[str] = []

    async def plays(game_id: str, gender: NcaabbGender) -> list[dict]:
        fetched.append(game_id)
        if game_id == "gone":
            # What `get_plays` raises for a page without its data script.
            raise RuntimeError("coroutine raised StopIteration")
        if game_id == "short":
            return [_play("Steal", 70, 65)]
        return [_play("End Game", 70, 67)]

    monkeypatch.setattr(cli, "get_plays", plays)
    whole = [_play("End Game", 70, 67)]
    store = _Store({DAY: [{"game_id": "stored", "plays": whole}]})

    await _pull_recent_day(store, DAY, NcaabbGender.womens, {DAY})

    assert sorted(fetched) == ["done", "gone", "short"]
    assert store.days[DAY] == [
        {"game_id": "stored", "plays": whole},
        {"game_id": "done", "plays": whole},
    ]


async def test_an_evening_run_with_nothing_landed_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _finished_on(monkeypatch, _final("short"))

    async def plays(game_id: str, gender: NcaabbGender) -> list[dict]:
        return [_play("Steal", 70, 65)]

    monkeypatch.setattr(cli, "get_plays", plays)
    store = _Store({})

    await _pull_recent_day(store, DAY, NcaabbGender.womens, set())

    assert store.saved == []


async def test_an_evening_run_keeps_a_short_game_the_morning_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _finished_on(monkeypatch, _final("short"))

    async def plays(game_id: str, gender: NcaabbGender) -> list[dict]:
        return [_play("Steal", 70, 65)]

    monkeypatch.setattr(cli, "get_plays", plays)
    short = [{"game_id": "short", "plays": [_play("Steal", 70, 60)]}]
    store = _Store({DAY: short})

    await _pull_recent_day(store, DAY, NcaabbGender.womens, {DAY})

    assert store.saved == []
    assert store.days[DAY] == short
