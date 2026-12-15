from datetime import UTC, datetime
from typing import Any

from endgame.types import Game

from .cli import _landed, _summary_settled

GAME = Game(
    home="Pitt",
    home_score=67,
    away="Georgia Tech",
    away_score=70,
    neutral_site=False,
    completed=True,
    date=datetime(2026, 12, 13, 17, tzinfo=UTC),
    game_id="401918262",
)


def _summary(
    completed: bool = True,
    home: str = "67",
    away: str = "70",
    plays: list[dict] | None = None,
) -> dict[str, Any]:
    return {
        "header": {
            "competitions": [
                {
                    "status": {"type": {"completed": completed}},
                    "competitors": [
                        {"homeAway": "home", "score": home},
                        {"homeAway": "away", "score": away},
                    ],
                }
            ]
        },
        "plays": [] if plays is None else plays,
    }


def _end_game(home: int = 67, away: int = 70) -> dict:
    return {
        "type": {"id": "402", "text": "End Game"},
        "homeScore": home,
        "awayScore": away,
    }


def test_a_final_summary_at_the_scoreboard_score_is_settled() -> None:
    assert _summary_settled(_summary(plays=[_end_game()]), GAME)


def test_a_summary_with_no_play_by_play_settles_on_its_header() -> None:
    assert _summary_settled(_summary(), GAME)


def test_a_summary_not_yet_final_isnt_settled() -> None:
    assert not _summary_settled(_summary(completed=False, plays=[_end_game()]), GAME)


def test_a_summary_behind_the_scoreboard_isnt_settled() -> None:
    assert not _summary_settled(_summary(home="65", plays=[_end_game(65, 70)]), GAME)


def test_a_summary_whose_plays_stop_short_isnt_settled() -> None:
    steal = {"type": {"text": "Steal"}, "homeScore": 67, "awayScore": 70}
    assert not _summary_settled(_summary(plays=[steal]), GAME)


def test_a_summary_missing_its_header_isnt_settled() -> None:
    assert not _summary_settled({"plays": []}, GAME)


def _game(game_id: str) -> Game:
    return GAME._replace(game_id=game_id)


def _plays(*rows: tuple[str, int, int]) -> list[dict]:
    return [
        {"type": {"txt": txt}, "hmScr": home, "awScr": away} for txt, home, away in rows
    ]


def test_only_games_whose_stored_play_by_play_has_landed_are_ready() -> None:
    finals = {g: _game(g) for g in ("whole", "short", "elsewhere")}
    days = [
        [
            {"game_id": "whole", "plays": _plays(("End Game", 67, 70))},
            {"game_id": "short", "plays": _plays(("Steal", 65, 70))},
        ],
        [
            # A stored game the season doesn't call finished.
            {"game_id": "unknown", "plays": _plays(("End Game", 67, 70))},
        ],
    ]
    assert _landed(days, finals) == {"whole"}


def test_a_game_whose_play_by_play_isnt_stored_isnt_ready() -> None:
    assert _landed([], {"g": _game("g")}) == set()
