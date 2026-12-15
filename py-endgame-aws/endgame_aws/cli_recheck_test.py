from datetime import UTC, date, datetime, timedelta

import pytest
from endgame.ncaabb import NcaabbGender
from endgame.types import Game, Season, Week

from . import cli
from .cli import _days_to_recheck, _recheck_unfinished, _with_fresher

# 11pm Central, 2026-12-14.
NOW = datetime(2026, 12, 15, 5, 0, tzinfo=UTC)


def _game(
    game_id: str, tip: datetime, completed: bool, home: int = 71, away: int = 57
) -> Game:
    return Game(
        home="UC San Diego",
        home_score=home,
        away="Pacific",
        away_score=away,
        neutral_site=False,
        completed=completed,
        date=tip,
        game_id=game_id,
        status="STATUS_FINAL" if completed else "STATUS_IN_PROGRESS",
    )


def _season(*games: Game) -> Season:
    return Season(weeks=[Week(games=list(games), number=1)], year=2026)


# 8pm Central on the 14th: the 15th in UTC, the 14th on ESPN's scoreboard.
LATE_TIP = datetime(2026, 12, 15, 2, 0, tzinfo=UTC)


def test_a_game_that_tipped_but_isnt_final_has_its_espn_day_read_again() -> None:
    season = _season(
        _game("stuck", LATE_TIP, completed=False),
        _game("done", LATE_TIP - timedelta(hours=1), completed=True),
        _game("tomorrow", NOW + timedelta(hours=20), completed=False),
        _game("last-month", NOW - timedelta(days=30), completed=False),
    )
    assert _days_to_recheck(season, NOW) == [date(2026, 12, 14)]


def test_a_final_replaces_a_live_copy_and_never_the_other_way() -> None:
    season = _season(
        _game("stuck", LATE_TIP, completed=False),
        _game("final", LATE_TIP, completed=True, home=80, away=70),
    )
    fresh = [
        _game("stuck", LATE_TIP, completed=True, home=83, away=67),
        _game("final", LATE_TIP, completed=False, home=60, away=50),
        _game("elsewhere", LATE_TIP, completed=True),
    ]
    games = {g.game_id: g for g in _with_fresher(season, fresh).weeks[0].games}
    assert set(games) == {"stuck", "final"}
    assert games["stuck"].completed and games["stuck"].home_score == 83
    assert games["final"].completed and games["final"].home_score == 80


async def test_a_run_reads_the_stuck_day_again_and_keeps_the_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[date] = []

    async def games(day, gender, group, *, include_unplayed=False) -> list[Game]:
        asked.append(day)
        if group.name != "d1":
            raise RuntimeError("503")  # one group failing doesn't fail the run
        return [_game("stuck", LATE_TIP, completed=True, home=83, away=67)]

    monkeypatch.setattr(cli, "get_ncaabb_games", games)
    season = _season(_game("stuck", LATE_TIP, completed=False))
    rechecked = await _recheck_unfinished(season, NcaabbGender.womens, NOW)
    assert set(asked) == {date(2026, 12, 14)}
    (game,) = rechecked.weeks[0].games
    assert game.completed and (game.home_score, game.away_score) == (83, 67)


async def test_a_season_with_nothing_stuck_asks_for_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def games(*_args, **_kwargs) -> list[Game]:
        raise AssertionError("nothing to re-read")

    monkeypatch.setattr(cli, "get_ncaabb_games", games)
    season = _season(_game("done", LATE_TIP, completed=True))
    assert await _recheck_unfinished(season, NcaabbGender.womens, NOW) == season
