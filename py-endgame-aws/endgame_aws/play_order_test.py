"""Drives as ESPN has sent them, and the order they were played in."""

import random

import pytest

from .pbp_transform import transform_game_to_table
from .play_order import hold_scores, in_played_order, with_ends_met


def _play(
    name: str,
    start: tuple[int, int, int],
    end: tuple[int, int, int],
    *,
    score: int = 0,
    kind: str = "Rush",
    gained: int | None = None,
) -> dict:
    """Spots are (down, distance, yards to the end zone), all for one team."""

    def side(spot: tuple[int, int, int]) -> dict:
        down, distance, to_endzone = spot
        return {
            "down": down,
            "distance": distance,
            "yardsToEndzone": to_endzone,
            "team": {"id": "9"},
        }

    return {
        "id": name,
        "text": name,
        "type": {"text": kind},
        "period": {"number": 1},
        "homeScore": score,
        "awayScore": 0,
        "start": side(start),
        "end": side(end),
        "statYardage": start[2] - end[2] if gained is None else gained,
    }


DRIVE = [
    _play("first", (1, 10, 75), (2, 7, 72)),
    _play("second", (2, 7, 72), (3, 7, 72)),
    _play("third", (3, 7, 72), (1, 10, 40)),
    _play("fourth", (1, 10, 40), (2, 4, 34)),
    _play("fifth", (2, 4, 34), (1, 10, 20)),
    _play("touchdown", (1, 10, 20), (-1, 10, 0), score=7),
]
ORDER = [play["id"] for play in DRIVE]


def _names(plays) -> list[str]:
    return [play["id"] for play in plays]


def test_a_drive_in_order_is_left_alone() -> None:
    assert in_played_order(DRIVE) == DRIVE


def test_a_touchdown_filed_ahead_of_its_drive_goes_last() -> None:
    assert _names(in_played_order([DRIVE[-1], *DRIVE[:-1]])) == ORDER


def test_two_downs_the_wrong_way_round_are_swapped() -> None:
    swapped = [DRIVE[0], DRIVE[2], DRIVE[1], *DRIVE[3:]]
    assert _names(in_played_order(swapped)) == ORDER


@pytest.mark.parametrize("seed", range(20))
def test_any_one_play_out_of_place_is_put_back(seed: int) -> None:
    rng = random.Random(seed)
    plays = list(DRIVE)
    plays.insert(rng.randrange(len(plays)), plays.pop(rng.randrange(len(plays))))
    assert _names(in_played_order(plays)) == ORDER


def test_a_run_of_plays_sent_twice_is_kept_once() -> None:
    copies = [{**play, "id": f"{play['id']} again"} for play in DRIVE[:3]]
    assert [p["text"] for p in in_played_order([*copies, *DRIVE])] == ORDER


def test_the_same_call_from_a_new_spot_is_not_a_repeat() -> None:
    plays = [
        _play("incomplete", (1, 10, 75), (2, 10, 75)),
        _play("incomplete", (2, 10, 75), (3, 10, 75)),
    ]
    assert in_played_order(plays) == plays


def test_one_wrong_spot_moves_nothing() -> None:
    wrong = [DRIVE[0], DRIVE[1], {**DRIVE[2], "end": DRIVE[0]["end"]}, *DRIVE[3:]]
    assert in_played_order(wrong) == wrong


def test_a_timeout_stays_beside_its_snap() -> None:
    timeout = _play("timeout", (1, 10, 40), (1, 10, 40), kind="Timeout")
    plays = [*DRIVE[:3], timeout, *DRIVE[3:]]
    assert in_played_order(plays) == plays


def test_a_mirrored_end_takes_the_next_snaps_spot() -> None:
    no_gain = _play("no gain", (2, 10, 79), (3, 10, 21), gained=0)
    after = _play("after", (3, 10, 79), (4, 5, 74))
    met = with_ends_met([no_gain, after])
    assert met[0]["end"]["yardsToEndzone"] == 79
    assert met[1] == after


def test_an_end_its_own_yards_lead_to_is_kept() -> None:
    """The next start is what's wrong, or a flag moved the ball in between."""
    play = _play("gain", (1, 10, 75), (2, 5, 70))
    after = _play("after", (2, 5, 30), (3, 5, 30))
    assert with_ends_met([play, after]) == [play, after]


def test_only_college_is_reordered() -> None:
    drive = {"id": "d", "plays": [DRIVE[-1], *DRIVE[:-1]]}

    def stored(league: str) -> list[tuple[int, str]]:
        rows = transform_game_to_table([drive], "g", league, 2025, 1).to_pylist()
        return [(row["play_number"], row["play_id"]) for row in rows]

    assert stored("ncaafb") == list(enumerate(ORDER, start=1))
    assert stored("nfl") == list(enumerate([ORDER[-1], *ORDER[:-1]], start=1))


def _scores(*rows: tuple[int, int, bool]) -> list[tuple[int, int]]:
    out = [
        {"home_score": home, "away_score": away, "scoring_play": scored}
        for home, away, scored in rows
    ]
    hold_scores(out)
    return [(row["home_score"], row["away_score"]) for row in out]


def test_a_score_holds_through_rows_that_forgot_it() -> None:
    held = _scores(
        (0, 3, True), (7, 3, True), (0, 3, False), (0, 3, False), (7, 3, False)
    )
    assert held == [(0, 3), (7, 3), (7, 3), (7, 3), (7, 3)]


def test_a_touchdown_called_back_comes_off() -> None:
    rows = [(0, 3, True), (6, 3, True), (0, 3, False), (0, 3, False), (0, 10, True)]
    assert _scores(*rows) == [(home, away) for home, away, _ in rows]


def test_a_score_no_play_made_is_left_alone() -> None:
    rows = [(0, 3, True), (7, 3, False), (0, 3, False), (7, 3, False)]
    assert _scores(*rows) == [(home, away) for home, away, _ in rows]
