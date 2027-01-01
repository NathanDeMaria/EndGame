import pyarrow as pa
import pytest

from .pbp_transform import (
    PLAY_SCHEMA,
    fixed_axis_team,
    normalize_yardline,
    parse_clock,
    parse_wallclock,
    transform_game_to_table,
    transform_week_to_table,
)


def _drive(*plays: dict) -> dict:
    return {
        "id": "d1",
        "team": {"id": "22"},
        "result": "PUNT",
        "yards": 18,
        "offensivePlays": len(plays),
        "isScore": False,
        "plays": list(plays),
    }


def _play(**overrides) -> dict:
    play = {
        "id": "p1",
        "sequenceNumber": "4000",
        "type": {"id": "24", "text": "Pass Reception"},
        "text": "a pass",
        "awayScore": 0,
        "homeScore": 7,
        "period": {"number": 1},
        "clock": {"displayValue": "12:17"},
        "scoringPlay": False,
        "isPenalty": False,
        "isTurnover": False,
        "statYardage": 8,
        "wallclock": "2025-09-26T00:15:34Z",
        "teamParticipants": [
            {"id": "22", "type": "offense"},
            {"id": "26", "type": "defense"},
        ],
        "start": {
            "down": 1,
            "distance": 10,
            "yardLine": 26,
            "yardsToEndzone": 74,
            "team": {"id": "22"},
        },
        "end": {
            "down": 2,
            "distance": 2,
            "yardLine": 34,
            "yardsToEndzone": 66,
            "team": {"id": "22"},
        },
    }
    play.update(overrides)
    return play


def test_one_play_lands_in_every_column() -> None:
    table = transform_game_to_table([_drive(_play())], "g1", "nfl", 2025, 4)
    (row,) = table.to_pylist()

    assert row["league"] == "nfl"
    assert row["season"] == 2025
    assert row["week"] == 4
    assert row["game_id"] == "g1"
    assert row["play_id"] == "p1"
    assert row["drive_number"] == 1
    assert row["play_number"] == 1
    assert row["sequence_number"] == 4000
    assert row["clock_seconds"] == 737
    assert row["offense_team_id"] == "22"
    assert row["defense_team_id"] == "26"
    assert row["down"] == 1
    assert row["distance"] == 10
    assert row["yardline"] == 26
    assert row["end_yardline"] == 34
    assert row["yards_gained"] == 8
    assert row["drive_result"] == "PUNT"
    assert row["drive_plays"] == 1


def test_types_are_the_declared_ones() -> None:
    table = transform_game_to_table([_drive(_play())], "g1", "nfl", 2025, 4)
    assert table.schema.equals(PLAY_SCHEMA)
    # Not float64, which is where a nullable int column lands by default and
    # where a down starts reading as 3.0.
    assert table.schema.field("down").type == pa.int8()
    assert table.schema.field("wallclock").type == pa.timestamp("ms", tz="UTC")


def test_yardline_is_possession_relative_in_both_leagues() -> None:
    """
    The same field position, spelled the way each league spells it, has to
    normalize to the same number. ESPN's `yardLine` is on a fixed field axis
    for the NFL and already possession-relative for college; only
    `yardsToEndzone` means one thing in both.
    """
    nfl = {"yardLine": 44, "yardsToEndzone": 56, "team": {"id": "18"}}
    college = {"yardLine": 56, "yardsToEndzone": 56, "team": {"id": "2635"}}
    assert normalize_yardline(nfl) == normalize_yardline(college) == 44


def test_yardline_is_null_without_a_possession_team() -> None:
    """
    END QUARTER / END GAME carry `yardsToEndzone: 0` and no team, which would
    otherwise normalize to 100 -- "snapped in the opponent's end zone".
    """
    assert normalize_yardline({"down": 0, "distance": 0, "yardsToEndzone": 0}) is None


def test_yardline_past_the_goal_line_clamps_to_it() -> None:
    """
    `yardsToEndzone` is noisy enough to leave the field occasionally --
    five plays in the 12,762 of NCAAFB 2026 week 2, from -30 to 130. The
    field stops at the goal line either way.

    The -30 is the one that failed in production: it normalized to 130,
    overflowed the int8 the column is stored in, and took the whole week
    with it. The other four fit in an int8 and would have been stored as
    silently wrong field positions.
    """
    past_the_line = {"yardsToEndzone": -30, "team": {"id": "22"}}
    assert normalize_yardline(past_the_line) == 100

    behind_it = {"yardsToEndzone": 130, "team": {"id": "22"}}
    assert normalize_yardline(behind_it) == 0


def test_a_clamped_yardline_still_fits_its_column() -> None:
    play = _play()
    play["end"] = {
        "down": 1,
        "distance": 10,
        "yardsToEndzone": -30,
        "team": {"id": "22"},
    }
    (row,) = transform_game_to_table(
        [_drive(play)], "g1", "ncaafb", 2026, 2
    ).to_pylist()
    assert row["end_yardline"] == 100


def test_a_zero_start_yardline_is_missing_not_the_goal_line() -> None:
    """
    Nothing is snapped from the goal line, so a start `yardsToEndzone` of 0
    means ESPN didn't populate the field -- true of every play in its
    2002-2004 seasons, and of the non-snap rows (official timeouts, the
    two-minute warning) in every season since.
    """
    assert (
        normalize_yardline({"yardsToEndzone": 0, "team": {"id": "22"}}, is_start=True)
        is None
    )


def test_a_zero_end_yardline_is_the_goal_line() -> None:
    """
    The other side of the same zero. A play ending with nothing left to the
    end zone is a touchdown -- 444 of them in one college week -- so this
    one is a real 100, not a gap.
    """
    assert normalize_yardline({"yardsToEndzone": 0, "team": {"id": "22"}}) == 100


def test_a_timeout_gets_no_yardline_but_keeps_its_row() -> None:
    play = _play(type={"id": "21", "text": "Official Timeout"})
    play["start"] = {
        "down": 1,
        "distance": 10,
        "yardsToEndzone": 0,
        "team": {"id": "22"},
    }
    (row,) = transform_game_to_table([_drive(play)], "g1", "nfl", 2025, 4).to_pylist()
    assert row["yardline"] is None
    assert row["play_type"] == "Official Timeout"
    assert row["down"] == 1


def test_a_missing_field_leaves_a_null_not_a_shifted_row() -> None:
    play = _play()
    del play["statYardage"]
    del play["wallclock"]
    play["start"] = {"down": 0, "distance": 0}
    (row,) = transform_game_to_table([_drive(play)], "g1", "nfl", 2025, 4).to_pylist()

    assert row["yards_gained"] is None
    assert row["wallclock"] is None
    assert row["yardline"] is None
    # down 0 is ESPN for "no down" -- a kickoff or an extra point -- not a
    # down anyone would filter for.
    assert row["down"] is None
    # ...and the columns after the gaps still hold their own values.
    assert row["play_type"] == "Pass Reception"
    assert row["drive_result"] == "PUNT"


def test_a_game_with_no_plays_keeps_the_schema() -> None:
    """
    Most of an NCAAFB week is D2/D3 games ESPN has no play-by-play for. They
    have to concatenate with the rest of the week rather than break it.
    """
    empty = transform_game_to_table([], "g1", "ncaafb", 2025, 4)
    assert empty.num_rows == 0
    assert empty.schema.equals(PLAY_SCHEMA)

    real = transform_game_to_table([_drive(_play())], "g2", "ncaafb", 2025, 4)
    assert pa.concat_tables([empty, real]).num_rows == 1


def test_play_number_counts_across_drives() -> None:
    game = [_drive(_play(), _play()), _drive(_play())]
    table = transform_game_to_table(game, "g1", "nfl", 2025, 4)
    assert table.column("play_number").to_pylist() == [1, 2, 3]
    assert table.column("drive_number").to_pylist() == [1, 1, 2]


def test_a_week_comes_out_sorted_by_game() -> None:
    """
    What the single-game read depends on: rows sorted by game mean parquet's
    per-row-group min/max can skip the games nobody asked for.
    """
    week = [
        {"game_id": "g3", "drives": [_drive(_play())]},
        {"game_id": "g1", "drives": [_drive(_play(), _play())]},
        {"game_id": "g2", "drives": []},
    ]
    table = transform_week_to_table(week, "nfl", 2025, 4)
    assert table.column("game_id").to_pylist() == ["g1", "g1", "g3"]


def test_unparseable_clock_and_wallclock_are_null() -> None:
    assert parse_clock("15:00") == 900
    assert parse_clock("") is None
    assert parse_clock(None) is None
    assert parse_clock("halftime") is None
    wallclock = parse_wallclock("2025-09-26T00:15:34Z")
    assert wallclock is not None
    assert wallclock.isoformat() == "2025-09-26T00:15:34+00:00"
    assert parse_wallclock("") is None
    assert parse_wallclock("not a time") is None


# --- a blank start, filled from the last end -------------------------------
#
# The interception ESPN writes as a review stub: `yardsToEndzone: 0` on the
# start, while the previous play's end still says where the ball was.


def _review_stub_interception() -> dict:
    return _play(
        id="p2",
        type={"id": "63", "text": "Interception"},
        text=(
            "(14:26) #10 A.Colandrea pass intercepted by #2 J.Johnson at BG 46, "
            "End Of Play. The previous play is under automatic review - "
            '"Interception". CALL UPHELD'
        ),
        start={"down": 1, "distance": 10, "yardsToEndzone": 0, "team": {"id": "22"}},
        end={"down": 0, "distance": 10, "yardsToEndzone": 0, "team": {"id": "26"}},
    )


def test_a_blank_start_is_filled_from_the_previous_end() -> None:
    first = _play()  # ends 2nd & 2 at yardsToEndzone 66, team 22
    stub = _review_stub_interception()
    stub["start"]["down"], stub["start"]["distance"] = 2, 2

    rows = transform_game_to_table(
        [_drive(first, stub)], "g1", "ncaafb", 2026, 4
    ).to_pylist()

    assert rows[0]["end_yardline"] == 34
    assert rows[1]["yardline"] == 34
    # The stub's own end is read as ESPN sent it: an end at 0 is the goal line.
    assert rows[1]["end_yardline"] == 100


def test_the_fill_carries_across_a_drive_boundary() -> None:
    """The previous play is the previous play, whichever drive it was in."""
    first = _play()
    stub = _review_stub_interception()
    stub["start"]["down"], stub["start"]["distance"] = 2, 2

    rows = transform_game_to_table(
        [_drive(first), _drive(stub)], "g1", "ncaafb", 2026, 4
    ).to_pylist()

    assert rows[1]["yardline"] == 34


@pytest.mark.parametrize(
    ("start", "why"),
    [
        (
            {"down": 1, "distance": 10, "yardsToEndzone": 0, "team": {"id": "22"}},
            "down differs",
        ),
        (
            {"down": 2, "distance": 7, "yardsToEndzone": 0, "team": {"id": "22"}},
            "distance differs",
        ),
        (
            {"down": 2, "distance": 2, "yardsToEndzone": 0, "team": {"id": "26"}},
            "other team",
        ),
        ({"down": 2, "distance": 2, "yardsToEndzone": 0}, "no team"),
    ],
)
def test_a_start_that_is_not_the_previous_end_stays_blank(
    start: dict, why: str
) -> None:
    """A guess at a re-spotted ball would be a confident wrong number."""
    first = _play()
    stub = _review_stub_interception()
    stub["start"] = start

    rows = transform_game_to_table(
        [_drive(first, stub)], "g1", "ncaafb", 2026, 4
    ).to_pylist()

    assert rows[1]["yardline"] is None, why


def test_the_goal_line_a_score_reached_is_not_a_spot_to_snap_from() -> None:
    touchdown = _play(
        end={"down": 1, "distance": 10, "yardsToEndzone": 0, "team": {"id": "22"}}
    )
    after = _play(
        id="p2",
        start={"down": 1, "distance": 10, "yardsToEndzone": 0, "team": {"id": "22"}},
    )

    rows = transform_game_to_table(
        [_drive(touchdown, after)], "g1", "ncaafb", 2026, 4
    ).to_pylist()

    assert rows[0]["end_yardline"] == 100
    assert rows[1]["yardline"] is None


def test_a_populated_start_is_never_overwritten() -> None:
    first = _play()
    second = _play(
        id="p2",
        start={"down": 2, "distance": 2, "yardsToEndzone": 60, "team": {"id": "22"}},
    )

    rows = transform_game_to_table(
        [_drive(first, second)], "g1", "ncaafb", 2026, 4
    ).to_pylist()

    assert rows[1]["yardline"] == 40


def test_the_first_play_of_a_game_has_nothing_to_carry() -> None:
    stub = _review_stub_interception()
    (row,) = transform_game_to_table(
        [_drive(stub)], "g1", "ncaafb", 2026, 4
    ).to_pylist()
    assert row["yardline"] is None


def _spot(team: str, line: int, to_endzone: int, down: int = 1) -> dict:
    return {
        "down": down,
        "distance": 10,
        "yardLine": line,
        "yardsToEndzone": to_endzone,
        "team": {"id": team},
    }


# Spots as ESPN sends them for an NFL game where 9 is home. The first two are
# right; the third is a 2022 incompletion (401435640) whose start says 65 yards
# to go from the offense's 73, and the last a 2025 home punt (401772633) from
# the 47, mirrored.
HOME_SNAP = _play(start=_spot("9", 26, 74), end=_spot("9", 61, 39))
AWAY_SNAP = _play(start=_spot("22", 70, 70), end=_spot("22", 64, 64))
INCOMPLETION = _play(start=_spot("9", 73, 65), end=_spot("9", 73, 27, down=2))
HOME_PUNT = _play(start=_spot("9", 47, 47, down=4), end=_spot("22", 92, 92))
NFL_GAME = [_drive(HOME_SNAP, INCOMPLETION, HOME_PUNT), _drive(AWAY_SNAP, AWAY_SNAP)]


def _yardlines(drives: list[dict], league: str) -> list[tuple[int, int]]:
    rows = transform_game_to_table(drives, "g1", league, 2025, 4).to_pylist()
    return [(row["yardline"], row["end_yardline"]) for row in rows]


def test_the_fixed_axis_is_found_from_the_plays() -> None:
    assert fixed_axis_team(NFL_GAME) == "9"
    # Only the away team has had the ball: nobody to count up for yet.
    assert fixed_axis_team([_drive(AWAY_SNAP)]) is None
    # 2002-2004 zero `yardsToEndzone` on every play.
    assert fixed_axis_team([_drive(_play(start=_spot("9", 26, 0), end={}))]) is None


def test_an_nfl_spot_is_read_off_yard_line() -> None:
    """
    The 73, not the 35 its `yardsToEndzone` claims, and the punt from the
    home team's 47 rather than the other one.
    """
    assert _yardlines(NFL_GAME, "nfl") == [
        (26, 61),
        (73, 73),
        (47, 8),
        (30, 36),
        (30, 36),
    ]


def test_a_college_spot_is_still_read_off_yards_to_endzone() -> None:
    """College's `yardLine` is on no fixed axis, and its `yardsToEndzone` is right."""
    snap = _play(start=_spot("9", 30, 70), end=_spot("9", 35, 65))
    other = _play(start=_spot("22", 40, 60), end=_spot("22", 45, 55))
    assert _yardlines([_drive(snap, other)], "ncaafb") == [(30, 35), (40, 45)]


def test_an_nfl_row_that_is_no_snap_still_has_no_yardline() -> None:
    """A timeout's start is blank in `yardsToEndzone` though `yardLine` has the spot."""
    timeout = _play(start=_spot("9", 34, 0, down=4), end=_spot("9", 34, 66, down=4))
    assert _yardlines([*NFL_GAME, _drive(timeout)], "nfl")[-1] == (None, 34)


def test_a_kickoff_with_a_blank_yard_line_keeps_its_spot() -> None:
    kickoff = _play(start=_spot("9", 0, 65, down=0), end=_spot("22", 76, 76))
    assert _yardlines([*NFL_GAME, _drive(kickoff)], "nfl")[-1] == (35, 24)


def test_a_touchdown_still_ends_at_the_goal_line() -> None:
    home = _play(start=_spot("9", 96, 4), end=_spot("9", 100, 15))
    away = _play(start=_spot("22", 3, 3), end=_spot("22", 0, 0))
    assert _yardlines([*NFL_GAME, _drive(home, away)], "nfl")[-2:] == [
        (96, 100),
        (97, 100),
    ]


def _ends(play: dict) -> tuple[str, int]:
    table = transform_game_to_table([*NFL_GAME, _drive(play)], "g1", "nfl", 2021, 4)
    row = table.to_pylist()[-1]
    return row["end_offense_team_id"], row["end_yardline"]


def test_an_end_naming_the_wrong_team_is_put_right() -> None:
    """Home goes from its own 30 to its 34, and ESPN gives the away team the ball."""
    second_down = _play(start=_spot("9", 30, 70), end=_spot("22", 34, 66, down=2))
    assert _ends(second_down) == ("9", 34)
    # `yardsToEndzone` wrong as well: the down alone says nobody lost the ball.
    assert _ends({**second_down, "end": _spot("22", 34, 20, down=2)}) == ("9", 34)
    first_down = _play(start=_spot("9", 30, 70), end=_spot("22", 45, 55, down=1))
    assert _ends(first_down) == ("9", 45)


def test_a_real_change_of_possession_keeps_its_team() -> None:
    interception = _play(start=_spot("9", 30, 70), end=_spot("22", 40, 40, down=1))
    assert _ends(interception) == ("22", 60)
    punt = _play(start=_spot("22", 70, 70, down=4), end=_spot("9", 25, 75, down=1))
    assert _ends(punt) == ("9", 25)
