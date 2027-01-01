"""
College plays, back in the order they were played, and what goes wrong with
them on the way.

ESPN sorts a college game by clock, and since 2021 that clock is often
entered wrong or not at all. So a touchdown is filed ahead of the drive that
scored it, a third down ahead of its second, and some plays are there twice,
once with a real clock and once at a placeholder. Between 2021 and 2025 a
tenth to a third of a season's games had a play out of place; before that and
in the NFL it is a handful of drives. Everything that prices a play against
the one after it reads the wrong one.

The clock is what's wrong, so it can't put them right. What can is that a play
says what it left behind: in a drive that's in order, each snap starts with
the team, down and spot the one before it ended on. `in_played_order` drops
repeats and moves a play within its drive when that mends at least two such
links, which is what a play truly out of place breaks. A drive whose links
hold is returned as it came.

Checked on yards to go, which none of this reads: over the 4,079 drives of
2014-2026 a prototype of this reordered, the yards to go followed from the
play before better in 2,894 and worse in 14. The clock runs backwards more
often afterwards, since a play keeps the wrong clock it was given.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

type RawPlay = Mapping[str, Any]

# Rows that carry a down but aren't one, so no link runs through them.
_NOT_A_SNAP = re.compile(
    r"timeout|two-minute|two minute|kickoff|coin|extra point|2pt|conversion|^end ",
    re.IGNORECASE,
)

# A drive this long is several run together, and trying every move in it is
# slow.
_LONGEST_DRIVE = 60
_MOST_MOVES = 12

# How many rows a stale score is looked for over, after the play that scored.
_STALE_REACH = 10


class _Spot(NamedTuple):
    """One side of a play: who has the ball, on what down, how far to go."""

    team: str | None
    down: int | None
    to_endzone: int | None


class _Row(NamedTuple):
    play: RawPlay
    is_snap: bool
    start: _Spot
    end: _Spot
    score: tuple[int, int] | None


def in_played_order(plays: Sequence[RawPlay]) -> list[RawPlay]:
    """One drive's plays, without repeats, each where its situation puts it."""
    rows = _without_repeats([_row(play) for play in plays])
    cost = _cost(rows)
    for _ in range(_MOST_MOVES):
        if cost < 2 or len(rows) > _LONGEST_DRIVE:
            break
        # One link at a time isn't evidence: a wrong spot breaks one where it
        # stands, and can look mended by a move that means nothing.
        better = min(_moves(rows), key=lambda moved: moved[0], default=None)
        if better is None or better[0] > cost - 2:
            break
        cost, rows = better
    return [row.play for row in rows]


def with_ends_met(plays: Sequence[RawPlay]) -> list[RawPlay]:
    """
    The same plays, with an end that lost its spot given the next snap's.

    ESPN's `end` is the next play's start, and where the two name the same
    team, down and distance they should name the same spot. College's don't on
    7% of 2016's plays (all of week 2) and 2% of 2026's, where an end is
    mostly the mirror image of the spot. The start is taken over the end only
    when something else says so: the yards the play gained lead there, or the
    end is its exact mirror and the yards don't lead to the end.
    """
    out = list(plays)
    snaps = [i for i, play in enumerate(plays) if _row(play).is_snap]
    for i, j in zip(snaps, snaps[1:]):
        play, after = plays[i], plays[j]
        end, start = _row(play).end, _row(after).start
        if (end.team, end.down) != (start.team, start.down) or end.team is None:
            continue
        if _side(play, "end").get("distance") != _side(after, "start").get("distance"):
            continue
        if None in (end.to_endzone, start.to_endzone) or end == start:
            continue
        began, gained = _row(play).start.to_endzone, play.get("statYardage")
        reached = (
            began - gained if began is not None and isinstance(gained, int) else None
        )
        mirrored = (end.to_endzone or 0) + (start.to_endzone or 0) == 100
        if reached == start.to_endzone or (mirrored and reached != end.to_endzone):
            met = {**_side(play, "end"), "yardsToEndzone": start.to_endzone}
            out[i] = {**play, "end": met}
    return out


def hold_scores(rows: list[dict[str, Any]]) -> None:
    """
    Keep a score on the board once the play that made it has been filed.

    `rows` are a game's finished rows, changed in place. Since 2021 the rows
    after a college touchdown -- a timeout, a flag, the kickoff -- often carry
    the score from before it, and then it comes back. Only that is corrected:
    the play is flagged as scoring, the stale rows show exactly the score it
    found, and the new one returns within a few rows. A touchdown called back
    never returns, and a score no play accounts for is left as ESPN sent it.
    """

    def score(row: Mapping[str, Any]) -> tuple[int, int] | None:
        home, away = row["home_score"], row["away_score"]
        return None if home is None or away is None else (home, away)

    before = (0, 0)
    for i, row in enumerate(rows):
        made = score(row)
        if row["scoring_play"] and made and made != before:
            if made[0] >= before[0] and made[1] >= before[1]:
                stale: list[dict[str, Any]] = []
                for later in rows[i + 1 : i + 2 + _STALE_REACH]:
                    shown = score(later)
                    if shown == before:
                        stale.append(later)
                    elif shown is not None and (
                        shown[0] >= made[0] and shown[1] >= made[1]
                    ):
                        for behind in stale:
                            behind["home_score"], behind["away_score"] = made
                        stale = []
                    else:
                        break
        before = made or before


def _side(play: RawPlay, name: str) -> Mapping[str, Any]:
    return play.get(name) or {}


def _row(play: RawPlay) -> _Row:
    start, end = _spot(_side(play, "start")), _spot(_side(play, "end"))
    if start.to_endzone is not None and start.to_endzone <= 0:
        # Nothing is snapped from the goal line: the spot was left blank.
        start = start._replace(to_endzone=None)
    kind = (play.get("type") or {}).get("text") or ""
    home, away = play.get("homeScore"), play.get("awayScore")
    return _Row(
        play=play,
        is_snap=start.down in (1, 2, 3, 4)
        and start.team is not None
        and not _NOT_A_SNAP.search(kind),
        start=start,
        end=end,
        score=(home, away) if home is not None and away is not None else None,
    )


def _spot(side: Mapping[str, Any]) -> _Spot:
    team = (side.get("team") or {}).get("id")
    return _Spot(team, side.get("down"), side.get("yardsToEndzone"))


def _follows(before: _Row, after: _Row) -> bool:
    """Whether `after` starts where `before` ended. A blank spot can't object."""
    end, start = before.end, after.start
    if (end.team, end.down) != (start.team, start.down):
        return False
    return start.to_endzone is None or end.to_endzone == start.to_endzone


def _fell(before: _Row, after: _Row) -> bool:
    """Whether a score went down, as it does after a touchdown filed early."""
    if before.score is None or after.score is None:
        return False
    return after.score[0] < before.score[0] or after.score[1] < before.score[1]


def _cost(rows: Sequence[_Row]) -> int:
    snaps = [row for row in rows if row.is_snap]
    links = sum(not _follows(a, b) for a, b in zip(snaps, snaps[1:]))
    return links + sum(_fell(a, b) for a, b in zip(rows, rows[1:]))


def _moves(rows: list[_Row]):
    """Every way to move one misplaced play, with the cost of the result."""
    for i in sorted(_suspects(rows)):
        rest = rows[:i] + rows[i + 1 :]
        for j in range(len(rows)):
            if j != i:
                moved = [*rest[:j], rows[i], *rest[j:]]
                yield _cost(moved), moved


def _suspects(rows: Sequence[_Row]) -> set[int]:
    """Plays on either side of something broken. Moving any other can't mend two."""
    snaps = [i for i, row in enumerate(rows) if row.is_snap]
    out: set[int] = set()
    for i, j in zip(snaps, snaps[1:]):
        if not _follows(rows[i], rows[j]):
            out |= {i, j}
    for i in range(len(rows) - 1):
        if _fell(rows[i], rows[i + 1]):
            out |= {i, i + 1}
    return out


def _without_repeats(rows: list[_Row]) -> list[_Row]:
    """
    Each snap once. Two are the same play when their text, period and whole
    starting situation match: a real second try from the same spot is a later
    down. The copy kept is the one that fits best where it is, and the later of
    two that fit alike, since the placeholder clocks sort first.
    """
    copies: dict[tuple, list[_Row]] = {}
    for row in rows:
        text = row.play.get("text")
        if row.is_snap and text:
            period = (row.play.get("period") or {}).get("number")
            distance = _side(row.play, "start").get("distance")
            copies.setdefault((text, period, distance, row.start), []).append(row)
    for group in copies.values():
        while len(group) > 1:
            without = [[r for r in rows if r is not copy] for copy in group]
            costs = [_cost(left) for left in without]
            drop = costs.index(min(costs))
            rows = without[drop]
            group.pop(drop)
    return rows
