import asyncio
import itertools
import json
import re
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import wraps
from inspect import iscoroutinefunction
from typing import Any
from zoneinfo import ZoneInfo

from endgame.async_tools import apply_in_parallel
from endgame.date import get_end_year
from endgame.espn_games import get_games
from endgame.espn_odds import PRICED_REACH, PartlyUnpriced, within_priced_reach
from endgame.espn_odds import Odds as EspnOdds
from endgame.football_plays import FootballLeague, get_game_plays
from endgame.ncaabb import NcaabbGender, get_plays_for_day
from endgame.ncaabb.box_score.all import (
    BoxScore,
    get_season_summaries,
    parse_box_score,
)
from endgame.ncaabb.matchup import get_possessions, logger
from endgame.ncaabb.ncaabb import (
    REGULAR_SEASON_START,
    NcaabbGroup,
    Season,
    get_ncaabb_games,
    get_ncaabb_season,
    get_ncaabb_spreads,
)
from endgame.ncaabb.ncaabb import SEASON_END as NCAABB_SEASON_END
from endgame.ncaabb.plays import get_plays
from endgame.ncaabb.possession_side import PossessionSide
from endgame.ncaafb import FIRST_WEEK_ZERO_SEASON, get_ncaafb_odds
from endgame.ncaafb import SEASON_END as NCAAFB_SEASON_END
from endgame.ncaafb import SEASON_START as NCAAFB_SEASON_START
from endgame.ncaafb import get_season as get_ncaafb_season
from endgame.ncaawvb import get_ncaawvb_season
from endgame.nfl.games import SEASON_END as NFL_SEASON_END
from endgame.nfl.games import get_nfl_odds
from endgame.nfl.games import get_season as get_nfl_season
from endgame.nhl import NHL, get_nhl_odds, get_nhl_season
from endgame.types import (
    Game,
    NcaaFbGroup,
    Week,
    group_games_into_weeks,
    iter_weeks,
    merge_weekly_seasons,
    supersedes,
)
from endgame.wnba import WNBA, get_wnba_odds, get_wnba_season
from fire import Fire

from . import (
    Config,
    FlattenedBoxScore,
    FootballPlaysStore,
    FootballPlaysWeek,
    get_football_plays_store,
    get_game_summary_store,
    get_pbp_store,
    get_processed_plays_store,
    list_all_keys,
    read_box_scores,
    read_bytes,
    read_possessions,
    save_csv_to_s3,
    save_data_to_s3,
    save_to_s3,
)
from .basketball_parquet import get_processed_basketball_plays_store, season_of
from .basketball_transform import transform_day_to_table
from .io import S3NotFoundException, read_seasons
from .pbp_transform import transform_week_to_table

_CONFIG = Config.init_from_file()


def _build_season_key(year: int, gender: NcaabbGender) -> str:
    return f"seasons/{year}/{gender.name}.pkl"


def _build_possession_key(year: int, gender: NcaabbGender) -> str:
    return f"seasons/{year}/{gender.name}.csv"


def _build_box_score_key(year: int, gender: NcaabbGender) -> str:
    return f"seasons/{year}/{gender.name}_box.csv"


async def _load_season(bucket: str, key: str) -> Season | None:
    try:
        seasons = await read_seasons(bucket, key)
        return seasons[0]
    except S3NotFoundException:
        return None


async def _load_possessions(
    bucket: str, year: int, gender: NcaabbGender
) -> list[PossessionSide]:
    try:
        return await read_possessions(bucket, _build_possession_key(year, gender))
    except S3NotFoundException:
        return []


async def _load_box_scores(
    bucket: str, year: int, gender: NcaabbGender
) -> list[FlattenedBoxScore]:
    try:
        return await read_box_scores(bucket, _build_box_score_key(year, gender))
    except S3NotFoundException:
        return []


async def box_scores(gender_name: str, year: int, recent: bool = False):
    """
    The season's games, possessions and box scores for `gender_name`'s
    `year`. Possessions and box scores already stored are kept, and only
    new games pulled (see `_pull_box_scores`).

    `recent` is the evening runs' call, an hour or less after games end,
    and runs after that hour's `plays --recent` and its processing. Every
    game is stored once and never asked for again, so a game is only taken
    once ESPN is done with it and its play-by-play is already in: the
    stored play-by-play has landed in full (`_feed_finished`) and the
    summary calls the game final at the scoreboard's score
    (`_summary_settled`). Its possessions wait for both too. So a summary
    is the last thing the evening stores of a game, and anything that
    reads one -- cassandra's player ratings, which would otherwise fit a
    game without its plays from the box score and keep its luck as first
    found -- finds the processed plays beside it. A game that isn't ready
    is left for the next run, and the 4:30am run takes whatever is there
    by then, as it always has.
    """
    gender = NcaabbGender[gender_name]
    season_so_far = await _load_season(_CONFIG.bucket, _build_season_key(year, gender))
    season = await get_ncaabb_season(year, gender, season_so_far, include_unplayed=True)
    season = await _recheck_unfinished(season, gender, datetime.now(tz=UTC))
    await save_to_s3([season], _CONFIG.bucket, _build_season_key(year, gender))

    # Results, not games. Now that the season carries its fixtures, a
    # schedule with nothing played yet -- the first weeks of November, or a
    # season pulled before it starts -- passes "any games at all" and then
    # falls through to `save_csv_to_s3`, which reads `data[0]` off an empty
    # list of possessions.
    has_results = any(game.completed for week in season.weeks for game in week.games)
    if not has_results:
        logger.warning("No completed games (yet) for %s %d", gender.name, year)
        return

    if recent:
        landed = await _plays_landed(gender, _finals(season), datetime.now(tz=UTC))
        kept = await _pull_box_scores(
            season, gender, year, refresh=False, settled_only=True, only=landed
        )
        await _pull_possessions(season, gender, year, only=kept & landed)
    else:
        await _pull_possessions(season, gender, year)
        await _pull_box_scores(season, gender, year, refresh=False)


#: How far back `box_scores` looks for games that tipped but that the season
#: doesn't have as final (`_recheck_unfinished`).
RECHECK_DAYS = 7

_EASTERN = ZoneInfo("America/New_York")


def _days_to_recheck(
    season: Season, now: datetime, days: int = RECHECK_DAYS
) -> list[date]:
    """
    The ESPN days of the season's games that have tipped in the last `days`
    but aren't final in it, oldest first. ESPN files a game under the
    Eastern date it tips on: a 7pm Pacific tip is the next day in UTC.
    """
    return sorted(
        {
            game.date.astimezone(_EASTERN).date()
            for week in season.weeks
            for game in week.games
            if not game.completed and now - timedelta(days=days) <= game.date <= now
        }
    )


def _with_fresher(season: Season, fresh: Iterable[Game]) -> Season:
    """
    `season` with each of its games that's in `fresh` replaced by the fresh
    copy where `supersedes` says so -- so a final replaces a live scoreline,
    and never the other way. Games the season doesn't have aren't added.
    """
    by_id = {game.game_id: game for game in fresh}

    def kept(game: Game) -> Game:
        new = by_id.get(game.game_id)
        return new if new is not None and supersedes(new, game) else game

    return season._replace(
        weeks=[
            week._replace(games=[kept(game) for game in week.games])
            for week in season.weeks
        ]
    )


async def _recheck_unfinished(
    season: Season, gender: NcaabbGender, now: datetime
) -> Season:
    """
    Read again the days of games that have tipped but aren't final in the
    season (`_days_to_recheck`), and keep what they say now.

    `get_ncaabb_season` resumes from the day of the last game the season has
    as final, by its kickoff in UTC. Once the evening runs (`recent`) store
    a game that tipped after 6pm Central -- the next day in UTC -- the next
    run resumes from that next day and never asks for the rest of the
    evening's scoreboard again, so a game still in progress at the last read
    stayed in progress for good: four men's games and a women's of
    2026-12-14 did, with no summary or possessions to follow. A day ESPN
    won't serve right now is left for the next run.
    """
    days = _days_to_recheck(season, now)
    if not days:
        return season
    fresh: list[Game] = []
    for day in days:
        for group in NcaabbGroup:
            try:
                fresh += await get_ncaabb_games(
                    day, gender, group, include_unplayed=True
                )
            except Exception as error:
                logger.warning("Couldn't re-read %s %s: %r", day, group.name, error)
    rechecked = _with_fresher(season, fresh)
    before = {g.game_id for w in season.weeks for g in w.games if g.completed}
    now_final = [
        g.game_id
        for w in rechecked.weeks
        for g in w.games
        if g.completed and g.game_id not in before
    ]
    logger.info(
        "Re-read %s for unfinished games: %d final now %s",
        ", ".join(str(day) for day in days),
        len(now_final),
        now_final,
    )
    return rechecked


async def _pull_possessions(
    season: Season,
    gender: NcaabbGender,
    year: int,
    only: Collection[str] | None = None,
) -> None:
    """
    Add the possessions of every finished game not in the season's file yet
    -- of those in `only`, if it's given.
    """
    rows_so_far = await _load_possessions(_CONFIG.bucket, year, gender)
    rows: list[dict] = [r.to_dict() for r in rows_so_far]
    pulled_game_ids = {side.game_id for side in rows_so_far}
    # A week at a time, so the work is batched (and logged) in chunks
    # rather than firing off a whole season's games at once.
    for week in iter_weeks(season):
        # Only finished games have possessions to count. A season that
        # carries games which haven't been played would otherwise spend a
        # request on each of them, every run, until they're played.
        finished = [
            game
            for game in week.games
            if game.completed and (only is None or game.game_id in only)
        ]
        args = [
            (gender, game.game_id)
            for game in finished
            if game.game_id not in pulled_game_ids
        ]
        if not args:
            logger.info(
                "No new matchups for %d %d (%d of %d games finished)",
                season.year,
                week.number,
                len(finished),
                len(week.games),
            )
            continue
        logger.info("Getting matchups for %d %d", season.year, week.number)
        games = apply_in_parallel(get_possessions, args)
        async for sides in games:
            if sides is None:
                continue
            rows.extend(side.to_dict() for side in sides)
    # Only when something was added: an evening run with nothing settled yet
    # has nothing to write, and early in a season nothing to write it over
    # (`save_csv_to_s3` reads its columns off the first row).
    if len(rows) > len(rows_so_far):
        await save_csv_to_s3(rows, _CONFIG.bucket, _build_possession_key(year, gender))


async def refresh_box_scores(gender_name: str, year: int):
    """
    Rewrite the box score of every game in a stored season from its
    summary, pulling the summaries not stored yet. That's for the stored
    seasons whose box scores predate a field -- `starter` and `position`,
    read since the box score moved to ESPN's summary.

    A season that stops partway (ESPN turning requests away, a job dying)
    is finished by running it again: what's stored is read back, not
    fetched again.

    Only the summaries and the box score file are written. The season is
    read as stored rather than pulled again, and possessions aren't asked
    for: `box_scores` would also rewrite the season (the file the ratings
    read) and retry every game without possessions, and neither is what a
    box score backfill is for.
    """
    gender = NcaabbGender[gender_name]
    season = await _load_season(_CONFIG.bucket, _build_season_key(year, gender))
    if season is None:
        logger.warning("No stored season for %s %d", gender.name, year)
        return
    await _pull_box_scores(season, gender, year, refresh=True)


def _finals(season: Season) -> dict[str, Game]:
    """The season's finished games, by id."""
    return {
        game.game_id: game
        for week in season.weeks
        for game in week.games
        if game.completed
    }


def _landed(
    days: Iterable[Sequence[Mapping[str, Any]]], finals: Mapping[str, Game]
) -> set[str]:
    """The finished games among stored days of play-by-play whose feeds have
    landed in full (`_feed_finished`)."""
    return {
        game["game_id"]
        for day in days
        for game in day
        if (final := finals.get(game["game_id"])) is not None
        and _feed_finished(game["plays"], final)
    }


async def _plays_landed(
    gender: NcaabbGender, finals: Mapping[str, Game], now: datetime
) -> set[str]:
    """The finished games whose stored play-by-play has landed in full, on
    the days an evening run reads (`_recent_play_days`). Older days are the
    morning runs', which store every game whole or not."""
    async with get_pbp_store() as store:
        stored_dates = await store.stored_dates(gender)
        days = [
            await store.load(day, gender)
            for day in _recent_play_days(now)
            if day in stored_dates
        ]
    return _landed(days, finals)


async def _pull_box_scores(
    season: Season,
    gender: NcaabbGender,
    year: int,
    *,
    refresh: bool,
    settled_only: bool = False,
    only: Collection[str] | None = None,
) -> set[str]:
    """
    Store the summary of every finished game not stored yet, and add the
    box scores read out of them to the season's file -- with, if `refresh`,
    the box score of every game whose summary was stored already. Returns
    the games whose summaries are stored now.

    Each summary is stored whole (`GameSummaryStore`) before its box score
    is read, and a game whose summary is stored isn't pulled again: the
    summary, not the box score file, is the record of what's been fetched.
    The file is only ever added to or corrected (`_merge_box_scores`).

    With `settled_only`, a summary is stored only once ESPN has settled the
    game (`_summary_settled`); one that isn't is fetched again next run.
    With `only`, no other game's summary is asked for.
    """
    finals = _finals(season) if settled_only or only is not None else {}
    async with get_game_summary_store() as summaries:
        stored = await summaries.stored_game_ids(gender.name, year)
        so_far = await _load_box_scores(_CONFIG.bucket, year, gender)
        # Box scores from the summaries already stored: all of them on a
        # refresh, so running one again picks up where the last stopped.
        # Otherwise just those missing from the file, which a run that dies
        # between storing summaries and writing the file leaves, and which
        # would be skipped for good. (A summary with no box score in it is
        # read back every run too; outside 2010-15 there are few.)
        in_file = {row.game_id for row in so_far}
        read_back = stored if refresh else stored - in_file
        pulled: list[FlattenedBoxScore] = []
        for game_id in sorted(read_back):
            summary = await summaries.load(gender.name, year, game_id)
            box_score = parse_box_score(game_id, summary)
            if box_score is not None:
                pulled.extend(_flatten(box_score))
        stored_now: set[str] = set()
        unsettled = 0
        skip = stored if only is None else stored | (finals.keys() - set(only))
        async for game_id, summary in get_season_summaries(season, gender, skip):
            final = finals.get(game_id)
            if settled_only and (final is None or not _summary_settled(summary, final)):
                unsettled += 1
                continue
            await summaries.save(summary, gender.name, year, game_id)
            stored_now.add(game_id)
            box_score = parse_box_score(game_id, summary)
            if box_score is not None:
                pulled.extend(_flatten(box_score))
        logger.info(
            "Stored %d game summaries for %s %d%s",
            len(stored_now),
            gender.name,
            year,
            f"; {unsettled} not settled yet" if settled_only else "",
        )
    kept = stored | stored_now
    box_score_rows = [row.to_dict() for row in _merge_box_scores(so_far, pulled)]
    if not box_score_rows:
        # Early seasons (ex: NCAAWBB 2011) don't have box scores
        return kept
    await save_csv_to_s3(
        box_score_rows, _CONFIG.bucket, _build_box_score_key(year, gender)
    )
    return kept


#: ESPN's play type that closes a game's play-by-play, in the summary's
#: plays (`type.text`) and on the play-by-play page (`type.txt`).
END_GAME = "End Game"


def _summary_settled(summary: Mapping[str, Any], game: Game) -> bool:
    """
    Whether a game's summary is ESPN's final word on it: the header calls
    the game final at the scoreboard's score, and the summary's own
    play-by-play, if it has any, has reached its End Game play at that
    score.

    The scoreboard flips a game to final about a minute after the last play,
    and what's behind it -- the summary, the box score, the plays -- can
    trail. A summary read in that gap would be stored for good, since a
    stored summary is never fetched again. A game ESPN has no play-by-play
    for at all is settled on the header alone: there's nothing else coming
    to wait for.
    """
    try:
        competition = summary["header"]["competitions"][0]
        completed = bool(competition["status"]["type"]["completed"])
        scores = {
            side["homeAway"]: int(side["score"]) for side in competition["competitors"]
        }
    except KeyError, IndexError, TypeError, ValueError:
        return False
    final = {"home": game.home_score, "away": game.away_score}
    if not completed or scores != final:
        return False
    plays = summary.get("plays") or []
    return not plays or any(
        (play.get("type") or {}).get("text") == END_GAME
        and play.get("homeScore") == game.home_score
        and play.get("awayScore") == game.away_score
        for play in plays
    )


def _flatten(box_score: BoxScore) -> list[FlattenedBoxScore]:
    return [
        FlattenedBoxScore.from_player(
            player, team_id=team.team_id, game_id=box_score.game_id
        )
        for team in (box_score.home, box_score.away)
        for player in team.players
    ]


def _merge_box_scores(
    so_far: Sequence[FlattenedBoxScore], pulled: Sequence[FlattenedBoxScore]
) -> list[FlattenedBoxScore]:
    """
    The season's box scores: what was stored, with each game that has a box
    score just pulled updated from it.

    A box score pulled again replaces the stored row of each player in it,
    and nothing else. ESPN now serves some games it once had a box score for
    -- most of 2010-12's games without a play-by-play -- with the rosters
    and every player marked didNotPlay, and some single players with their
    record stripped (no id, stats gone): the box score scraped from its page
    back then is the only copy of those stats. A game no longer in the
    season at all isn't pulled again either. All of them keep the rows they
    have.

    The one stored row that does go is a player missing from the new box
    score whose name is in it on the same team under another id: that's
    ESPN giving him a new one, and keeping both would count him twice.

    A player's row in a game is kept once: the scraped files hold a
    postseason game twice, once for each place the season listed it.
    """
    pulled_players = {(row.game_id, row.team_id, row.player_id) for row in pulled}
    pulled_names = {(row.game_id, row.team_id, row.short_name) for row in pulled}

    def _superseded(row: FlattenedBoxScore) -> bool:
        return (row.game_id, row.team_id, row.player_id) in pulled_players or (
            row.game_id,
            row.team_id,
            row.short_name,
        ) in pulled_names

    merged: list[FlattenedBoxScore] = []
    seen: set[tuple[str, str, str]] = set()
    for row in itertools.chain((row for row in so_far if not _superseded(row)), pulled):
        key = (row.game_id, row.team_id, row.player_id)
        if key not in seen:
            seen.add(key)
            merged.append(row)
    return merged


@dataclass
class _GamesLeague:
    # `season_so_far` is only useful for leagues pulled a day at a time
    # (nhl, wnba, ncaawvb): the job starts with an empty web cache, so
    # handing it what's already in S3 means a run picks up from the last day
    # it has instead of walking the whole season again. nfl/ncaafb are
    # pulled a week at a time and don't take one.
    get_season: Callable[[int, Season | None], Awaitable[Season]]
    incremental: bool = False


# Leagues whose games are a single "get the season, save it" pull.
# ncaabb isn't here: its `box_scores` command also pulls possessions/box
# scores, so it stays a separate, bigger pipeline.
#
# Every league carries its fixtures as well as its results, so downstream
# can see what's coming. Readers split the two on `game.completed`, and tell
# scheduled from cancelled on `game.status`.
#
# What that costs differs by how a league is fetched. nfl and ncaafb are
# pulled a week at a time and get their schedule for nothing -- the request
# for a week comes back with its fixtures either way. nhl, wnba and ncaawvb
# are walked a day at a time, so they pay one request per future day,
# bounded by `DailyLeague.lookahead_days`.
_GAMES_LEAGUES: dict[str, _GamesLeague] = {
    "nfl": _GamesLeague(
        get_season=lambda year, _so_far: get_nfl_season(year, include_unplayed=True)
    ),
    "ncaafb": _GamesLeague(
        get_season=lambda year, _so_far: get_ncaafb_season(year, include_unplayed=True)
    ),
    "nhl": _GamesLeague(
        get_season=lambda year, so_far: get_nhl_season(
            year, so_far, include_unplayed=True
        ),
        incremental=True,
    ),
    "wnba": _GamesLeague(
        get_season=lambda year, so_far: get_wnba_season(
            year, so_far, include_unplayed=True
        ),
        incremental=True,
    ),
    "ncaawvb": _GamesLeague(
        get_season=lambda year, so_far: get_ncaawvb_season(
            year, so_far, include_unplayed=True
        ),
        incremental=True,
    ),
}


# The leagues pulled a week at a time, which `games --recent_hours` can pull
# a few weeks of.
_WEEKLY = ("nfl", "ncaafb")


def _count_games(season: Season | None) -> int:
    """
    How many results a season holds.

    Completed games only, which is what the shrink guard is protecting: a
    season that carries its fixtures too has a game count that moves for
    reasons that aren't losses -- a cancellation, a fixture ESPN drops --
    and guarding that number would fire on a schedule doing what schedules
    do. Results are the thing a pull must never lose.
    """
    if season is None:
        return 0
    return sum(1 for week in season.weeks for game in week.games if game.completed)


async def _save_merged(key: str, existing: Season | None, season: Season) -> int:
    """
    Write `season` folded over what is already in the bucket, never under it.

    A pull is a full re-fetch for the leagues fetched by week, so a bad one
    -- an ESPN 5xx, a rate limit, a week that lands in `trouble_params` --
    used to write a smaller season straight over a complete one and say
    nothing about it. Merging means a run can add games and correct them,
    and cannot drop them.

    The leagues fetched by day have already folded in `season_so_far` by the
    time they get here, so this is a no-op union for them. Uniform is easier
    to reason about than conditional, and the cost is one dict pass.
    """
    if existing is not None:
        season = merge_weekly_seasons([existing, season])

    before, after = _count_games(existing), _count_games(season)
    # Unreachable after the merge above, which is exactly why it raises
    # rather than warns: fewer games than the bucket already had means the
    # merge is broken, and the write on the next line would make that
    # permanent.
    if after < before:
        raise RuntimeError(
            f"refusing to shrink {key}: {before} games in the bucket, "
            f"{after} after merging this pull"
        )

    await save_to_s3([season], _CONFIG.bucket, key)
    return after


#: Kickoffs are filed under their Eastern calendar day on ESPN's date
#: scoreboard: Saturday's 11pm ET kickoff in Honolulu is on Saturday's.
_EASTERN = ZoneInfo("America/New_York")

#: The scoreboard `groups` a recent ncaafb pull reads, one request a day each:
#: every division, so a re-read misses nothing the whole pull has.
_NCAAFB_GROUPS = tuple(group.value for group in NcaaFbGroup)


def recent_days(since: datetime, now: datetime) -> list[str]:
    """ESPN's `dates=` values, Eastern days, that hold every kickoff in [since, now]."""
    first = since.astimezone(_EASTERN).date()
    last = now.astimezone(_EASTERN).date()
    return [
        (first + timedelta(days=i)).strftime("%Y%m%d")
        for i in range((last - first).days + 1)
    ]


def file_into_weeks(stored: Season, fetched: Iterable[Game]) -> tuple[list[Week], int]:
    """
    `fetched` filed under the week the stored season has each game in, and
    how many it doesn't have at all.

    A day's scoreboard has no week numbers, and a week number is how a
    game traces back to the whole pull's request -- so a recent pull never
    makes one up. A game the store doesn't know (a fixture ESPN added since
    the 8am pull) is left for the next whole pull. Of two copies of a game,
    `supersedes` keeps one, as every dedupe here does.
    """
    week_of = {
        game.game_id: week.number for week in stored.weeks for game in week.games
    }
    kept: dict[str, Game] = {}
    unknown = set()
    for game in fetched:
        if game.game_id not in week_of:
            unknown.add(game.game_id)
        elif supersedes(game, kept.get(game.game_id)):
            kept[game.game_id] = game
    by_number: dict[int, list[Game]] = {}
    for game in kept.values():
        by_number.setdefault(week_of[game.game_id], []).append(game)
    weeks = [
        Week(sorted(games, key=lambda g: g.date), number)
        for number, games in sorted(by_number.items())
    ]
    return weeks, len(unknown)


async def _recent_days(league: str, stored: Season, days: list[str]) -> Season:
    """
    Every game on `days`, read off ESPN's date scoreboard -- the one the
    finals watcher reads -- and filed under the stored season's weeks.

    Not the week scoreboard the whole pull reads. On 2026-10-21 the watcher
    saw Sam Houston-New Mexico State final at 03:41Z on the date scoreboard,
    and the week-8 scoreboard read at 03:43Z, cache buster and all, still
    had it in progress at a score from before the last touchdown. So the
    chain that final started saved the game unfinished, its plays weren't
    pulled, and the picks run behind it held both teams' next games back.

    Each game goes through the same renames the whole pull applies, from
    endgame's private per-league helpers, pinned with the rest of endgame.
    """
    if league == "ncaafb":
        from endgame.ncaafb import BASE_URL, _rename_teams

        url, groups, fix = BASE_URL, _NCAAFB_GROUPS, _rename_teams

        def keep(game: Game) -> bool:
            return True

    else:
        from endgame.nfl.games import BASE_URL as NFL_URL
        from endgame.nfl.games import _get_team, move_teams

        url, groups, fix = NFL_URL, (None,), move_teams

        def keep(game: Game) -> bool:
            # As the whole pull does: drop what isn't two franchises (the Pro Bowl).
            return _get_team(game.home) is not None and _get_team(game.away) is not None

    fetched: list[Game] = []
    for day in days:
        for group in groups:
            parameters: dict[str, Any] = dict(
                lang="en", region="us", calendartype="blacklist", limit=300, dates=day
            )
            if group is not None:
                parameters["groups"] = group
            found = await get_games(url, parameters, include_unplayed=True)
            fetched += [fix(game) for game in found if keep(game)]
    weeks, unknown = file_into_weeks(stored, fetched)
    if unknown:
        logger.info(
            "%d games on %s aren't in the stored season; the next whole pull adds them",
            unknown,
            ", ".join(days),
        )
    if league == "ncaafb":
        return Season(weeks, stored.year, [], NCAAFB_SEASON_START)
    return Season(weeks, stored.year)


async def games(league: str, year: int, recent_hours: float | None = None) -> None:
    """
    Pull a league's season and fold it into the bucket's copy.

    --recent_hours=N, for nfl and ncaafb, re-reads only the Eastern days
    the last N hours span, off ESPN's date scoreboard (`_recent_days`), and
    files each game under the week the bucket's copy has it in, rather than
    pulling the whole season. It's for the run the finals watcher starts:
    what it needs is the final that started it, and the whole ncaafb season
    is 54 scoreboard requests where a day or two is three to six. The 8am
    chain still pulls whole seasons, which is what picks up a rescheduled
    game or a fixture ESPN added. With no bucket copy this falls back to
    the whole pull.
    """
    games_league = _GAMES_LEAGUES[league]
    key = f"seasons/{year}/{league}.pkl"
    existing = await _load_season(_CONFIG.bucket, key)
    if recent_hours is not None and existing is not None and league in _WEEKLY:
        now = datetime.now(UTC)
        days = recent_days(now - timedelta(hours=recent_hours), now)
        logger.info("Pulling %s %d days %s only", league, year, days)
        season = await _recent_days(league, existing, days)
    else:
        season = await games_league.get_season(
            year, existing if games_league.incremental else None
        )
    saved = await _save_merged(key, existing, season)
    logger.info(
        "Saved %d games for %s %d (%d before this run)",
        saved,
        league,
        year,
        _count_games(existing),
    )


async def backfill_week_zero(
    first_year: int = FIRST_WEEK_ZERO_SEASON,
    last_year: int | None = None,
    dry_run: bool = True,
) -> None:
    """
    Re-pull ncaafb seasons so they pick up week 0.

    The daily job fixes the current season on its own -- it re-fetches the
    whole thing every run -- so this is for the seasons already sitting in
    the bucket, written before week 0 was asked for.

    Defaults to a dry run; pass --dry_run=False to write. Run one year
    first and read the numbers before turning it loose on the range: every
    line should show a season gaining games or standing still, and the
    write refuses if one would shrink.

    `first_year` defaults to the first season ESPN has a week 0 for. Lower
    it to find out whether an earlier one does -- a dry run costs a
    re-fetch and writes nothing, which is the cheap way to check that
    constant rather than trusting it.

    Every season is fetched from ESPN rather than from the local season
    cache, so a run is slow on purpose: it is dozens of requests per
    season. A run that finishes instantly, with no "Getting NCAAFB ..."
    lines per week, is not doing what it says.
    """
    last = last_year if last_year is not None else get_end_year(NCAAFB_SEASON_END)
    for year in range(first_year, last + 1):
        key = f"seasons/{year}/ncaafb.pkl"
        existing = await _load_season(_CONFIG.bucket, key)
        if existing is None:
            logger.warning("%s is not in the bucket; skipping", key)
            continue

        # `use_cache=False` is load-bearing, not tidiness. The season cache
        # is written for every season that has ended, so any machine that
        # has pulled these years already has one -- and a cache hit hands
        # back the very pre-week-0 season this command exists to replace,
        # without a single request. The first real run of this reported
        # that every season gained exactly nothing.
        season = merge_weekly_seasons(
            [existing, await get_ncaafb_season(year, use_cache=False)]
        )
        before, after = _count_games(existing), _count_games(season)
        logger.info(
            "%s: %d -> %d games (+%d)%s",
            key,
            before,
            after,
            after - before,
            " (dry run)" if dry_run else "",
        )

        if after == before:
            # Nothing to add, so nothing is written -- an object rewritten
            # to the same contents still costs a version and moves its
            # last-modified, which is the signal the job dashboard reads.
            continue
        if not dry_run:
            await _save_merged(key, existing, season)


_NCAABB_SEASON_KEY_RE = re.compile(r"^seasons/(\d+)/(mens|womens)\.pkl$")


async def regroup_ncaabb_weeks(dry_run: bool = True) -> None:
    """
    Rebuild the week grouping on already-saved ncaabb seasons.

    Weeks used to be numbered by position among whatever games a run
    happened to fetch, so an incremental pull restarted at 1 and merged its
    games into the season's opening weeks. Regrouping from game dates fixes
    the numbering and puts the games back in the right weeks.

    Only touches ncaabb: nfl/ncaafb week numbers come from ESPN.

    Defaults to a dry run -- pass --dry_run=False to actually write.
    """
    async for key in list_all_keys(_CONFIG.bucket, "seasons/"):
        match = _NCAABB_SEASON_KEY_RE.match(key)
        if match is None:
            continue
        year = int(match.group(1))

        seasons = await read_seasons(_CONFIG.bucket, key)
        regrouped = [
            Season(
                group_games_into_weeks(
                    (game for week in season.weeks for game in week.games),
                    year,
                    REGULAR_SEASON_START,
                ),
                season.year,
                season.trouble_params,
                REGULAR_SEASON_START,
            )
            for season in seasons
        ]

        before = [len(s.weeks) for s in seasons]
        after = [len(s.weeks) for s in regrouped]
        if before == after and all(
            [w.number for w in old.weeks] == [w.number for w in new.weeks]
            for old, new in zip(seasons, regrouped)
        ):
            logger.info("%s already grouped correctly", key)
            continue

        logger.info(
            "%s: %s weeks -> %s weeks%s",
            key,
            before,
            after,
            " (dry run)" if dry_run else "",
        )
        if not dry_run:
            await save_to_s3(regrouped, _CONFIG.bucket, key)


def _parse_date(date_str: str | None) -> date:
    if date_str is None:
        return datetime.now(tz=ZoneInfo("America/Chicago")).date()
    return datetime.fromisoformat(date_str).date()


@dataclass
class _OddsLeague:
    # Every league now takes the same (start, end), inclusive. ESPN's
    # scoreboard reads a range of days as readily as a single one, so how
    # far ahead a pull looks is a choice rather than a property of how the
    # league is scheduled -- which is what makes the horizons below
    # affordable.
    get_odds: Callable[[date, date], AsyncIterator[EspnOdds]]
    # The (month, day) the season is over by, for the `season` horizon.
    season_end: tuple[int, int]


# ncaawvb isn't here: ESPN carries no odds for college volleyball as of Sept 2026
# not one of the ~12,700 matches it has served since 2011 comes back with an
# odds block. That costs more than it looks like from this table: `jobs`
# fans every league in here out into one job per horizon, and the `today`
# one is hourly, so a league with no odds is ~15 empty objects a day rather
# than one.
_ODDS_LEAGUES: dict[str, _OddsLeague] = {
    "ncaabb": _OddsLeague(get_ncaabb_spreads, NCAABB_SEASON_END),
    "nfl": _OddsLeague(get_nfl_odds, NFL_SEASON_END),
    "ncaafb": _OddsLeague(get_ncaafb_odds, NCAAFB_SEASON_END),
    "nhl": _OddsLeague(get_nhl_odds, NHL.season_end),
    "wnba": _OddsLeague(get_wnba_odds, WNBA.season_end),
}

# How far the `near` horizon reaches. Two weeks is where the lines that
# exist are: most of a fortnight out is priced in every league here, and
# past it only the marquee games are, which the `season` horizon picks up
# once a week anyway.
_NEAR_HORIZON_DAYS = 14


# The horizons, and what each is for.
#
# They deliberately overlap -- `today` is inside `near` is inside
# `season` -- because they're answering different questions. `today` runs
# hourly and is the only one that sees a line move in the hours before a
# game. `near` runs once a day, cheaply, so a game gets a price the day it
# opens rather than the day it's played. `season` runs weekly and is what
# catches a line posted months out, which is most of the NFL's season by
# September and the games that sell out early in college football.
#
# Each is one request per chunk, not one per day, so `season` costs single
# figures a week rather than a request per day per run.
def _next_occurrence(month_day: tuple[int, int], today: date) -> date:
    """
    The next time a (month, day) comes round, today included.
    """
    this_year = date(today.year, *month_day)
    return this_year if this_year >= today else date(today.year + 1, *month_day)


# Each horizon is the last day it reaches. They all start from the day the
# pull runs, so that's the only thing that differs between them.
_ODDS_HORIZONS: dict[str, Callable[[_OddsLeague, date], date]] = {
    "today": lambda _league, day: day,
    "near": lambda _league, day: day + timedelta(days=_NEAR_HORIZON_DAYS),
    "season": lambda league, day: _next_occurrence(league.season_end, day),
}


def _odds_window(league: _OddsLeague, horizon: str, day: date) -> tuple[date, date]:
    """
    The days a pull covers, both inclusive.
    """
    if horizon not in _ODDS_HORIZONS:
        raise ValueError(
            f"Unknown odds horizon {horizon!r}, "
            f"expected one of {sorted(_ODDS_HORIZONS)}"
        )
    return day, _ODDS_HORIZONS[horizon](league, day)


# How far a horizon's coverage of a game date may fall before a pull is
# treated as broken rather than quiet. Not zero -- a book pulls a line now
# and then, and failing a scheduled job over one game would be noise. Losing
# a third of a date's priced games is not that.
_ODDS_COVERAGE_FLOOR = 0.67

# Below this a date's count is too small to say anything: 2 -> 1 is a book
# changing its mind, not a pipeline breaking.
_ODDS_COVERAGE_MIN_GAMES = 5


class OddsCoverageDropped(Exception):
    """A pull found materially fewer games than the pull before it did.

    The catch-all for the failures the request itself cannot see. A truncated
    response, an auth change, a renamed field, a league quietly dropping off
    ESPN's scoreboard -- none of them announce themselves, and all of them
    look like "today was quiet" in a snapshot. What they cannot look like is
    a game date *losing* games it already had.

    Compared per game date and only over games that haven't kicked off yet,
    which is what makes it usable on a real schedule: a league that plays
    Saturdays has an empty Tuesday every week, and any check on the size of
    a pull alone would have to know that. A date that already had 40 priced
    games and now has 9 needs no calendar to be alarming.
    """


async def _check_odds_coverage(
    bucket: str,
    league: str,
    horizon: str,
    new_key: str,
    league_odds: list,
    as_of: datetime,
) -> None:
    """
    Compare a pull against the last one of the same horizon, before it lands.

    `as_of` is when this pull was read, timezone-aware. Games that had
    already kicked off by then are left out of both sides: ESPN drops a
    game's price at kickoff, so an evening slate thins out hour by hour
    while the pull is working fine. Filtering by *game* rather than by
    calendar date is what handles that -- a Saturday's 7pm, 8pm and 9pm
    kickoffs share a UTC date with each other and not with the Chicago
    afternoon, so any date-level cutoff is looking at the wrong clock for
    someone.

    Checked before the write rather than after, so a pull that looks broken
    leaves the previous snapshot as the newest one instead of burying it
    under a worse one. `OddsDatabase` takes the most recently read snapshot
    for a game, so writing first would mean the bad numbers win even if this
    raises immediately afterwards.

    Same horizon only. The three cover different spans -- `today` reaches one
    day and `season` reaches months -- so comparing across them would find
    almost no dates in common and quietly check nothing.

    And only games inside `PRICED_REACH` of `as_of`. Past it, a line coming
    and going is ESPN's business rather than evidence about the pull: on
    2026-10-05 it stopped pricing anything past the next game week, and the
    NFL and ncaafb `season` pulls each found a date the week before had
    priced (Oct 18's eleven NFL games, Oct 17's nine ncaafb ones) empty, and
    refused. Leaving a far-off game out of a snapshot costs nothing
    downstream either: cassandra's `OddsDatabase` takes each game's last
    read *with* a spread, so an earlier price survives a later snapshot
    that doesn't mention the game.
    """
    suffix = f"-{horizon}.json"
    previous = [
        key
        async for key in list_all_keys(bucket, f"odds/{league}/")
        if key.endswith(suffix) and key != new_key
    ]
    if not previous:
        return
    # Lexicographic order is chronological: the key is
    # odds/<league>/<YYYY-MM-DD>/<HH-MM>-<horizon>.json.
    last = max(previous)
    try:
        before = json.loads((await read_bytes(bucket, last)).decode())
    except Exception:
        # A snapshot that can't be read is not evidence the new one is bad.
        logger.warning("Couldn't read %s to compare coverage against", last)
        return

    def by_date(records: list) -> Counter:
        # ESPN's event date is an ISO instant (`2026-09-20T00:00Z`); bucket
        # on its UTC calendar day, the same on both sides.
        #
        # Games, not rows: the 2026-12-14 ncaafb pulls saved every bowl game
        # a dozen times or more, so each good pull after them looked like a
        # 26 -> 2 drop, was refused, and never got to replace them.
        games = {
            (str(r["date"])[:10], r["competition_id"])
            for r in records
            if datetime.fromisoformat(r["date"]) > as_of
            and within_priced_reach(r["date"], as_of)
        }
        return Counter(day for day, _ in games)

    was, now = by_date(before), by_date(league_odds)
    for day, had in sorted(was.items()):
        if had < _ODDS_COVERAGE_MIN_GAMES:
            continue
        has = now.get(day, 0)
        if has < had * _ODDS_COVERAGE_FLOOR:
            raise OddsCoverageDropped(
                f"{league} {horizon}: {day} had {had} priced games "
                f"(within {PRICED_REACH.days} days) in {last} "
                f"and has {has} now -- refusing to overwrite a good snapshot "
                f"with a worse one"
            )


async def odds(
    league: str,
    horizon: str = "today",
    day: str | None = None,
    time: str | None = None,
) -> None:
    """
    Snapshot a league's odds, from `day` out to whatever `horizon` reaches.
    """
    if league not in _ODDS_LEAGUES:
        raise ValueError(
            f"Unknown odds league {league!r}, expected one of {sorted(_ODDS_LEAGUES)}"
        )
    now = datetime.now(tz=ZoneInfo("America/Chicago"))
    parsed_date = _parse_date(day)
    parsed_time = time if time is not None else now.strftime("%H-%M")
    odds_league = _ODDS_LEAGUES[league]
    start, end = _odds_window(odds_league, horizon, parsed_date)
    league_odds = []
    # A league pulled as independent ranges (ncaabb, a range per gender)
    # raises this after the last of them, so what came back is every price
    # the pull found: save it, then fail. See `PartlyUnpriced`.
    unpriced: PartlyUnpriced | None = None
    try:
        async for odd in odds_league.get_odds(start, end):
            league_odds.append(odd)
    except PartlyUnpriced as problem:
        unpriced = problem
    key = f"odds/{league}/{parsed_date}/{parsed_time}-{horizon}.json"
    # The read time the key records, not the wall clock, so a backfilled
    # `--day --time` pull is judged as of the moment it claims to be.
    as_of = datetime.combine(
        parsed_date,
        datetime.strptime(parsed_time, "%H-%M").time(),
        tzinfo=ZoneInfo("America/Chicago"),
    )
    await _check_odds_coverage(_CONFIG.bucket, league, horizon, key, league_odds, as_of)
    # The horizon is in the key because the three of them run on their own
    # schedules and would otherwise collide: the daily `near` pull and an
    # hourly `today` one that land in the same minute would write the same
    # object, and one snapshot would quietly replace the other.
    #
    # The date is when the odds were *read*, not when the games are played.
    # It always was, but it used to amount to the same thing -- a snapshot
    # only ever held that day's games. Now that one can reach months ahead,
    # which game a price belongs to is on the record itself.
    await save_data_to_s3(_CONFIG.bucket, key, json.dumps(league_odds).encode())
    logger.info(
        "Saved %d odds for %s (%s horizon, %s..%s) read on %s at %s",
        len(league_odds),
        league,
        horizon,
        start,
        end,
        parsed_date,
        parsed_time,
    )
    if unpriced is not None:
        raise unpriced


def _play_days_to_pull(
    today: date, stored: set[date], catch_up_days: int
) -> list[date]:
    """
    The days a scheduled `plays` run should pull, oldest first: yesterday,
    and every day before it back `catch_up_days` that isn't stored yet.

    Yesterday rather than today, because the run is in the morning and
    today's games haven't been played. Yesterday whether or not it's
    stored, because the evening runs (`recent`) store a day as its games
    end and leave out any whose play-by-play hadn't landed: the morning's
    read is what makes the day whole. The look-back is what keeps one
    failed run from being a day lost for good: a day is only stored once
    every one of its games was read (one failed page fails the day), so a
    missing day is exactly the one to try again.
    """
    yesterday = today - timedelta(days=1)
    window = [today - timedelta(days=back) for back in range(catch_up_days, 0, -1)]
    return [day for day in window if day not in stored or day == yesterday]


def _recent_play_days(now: datetime) -> list[date]:
    """
    The days an evening run reads: today and yesterday, Central. After
    midnight the night's last games, out west, are yesterday's.
    """
    today = now.astimezone(ZoneInfo("America/Chicago")).date()
    return [today - timedelta(days=1), today]


def _feed_finished(plays: Sequence[Mapping[str, Any]], game: Game) -> bool:
    """
    Whether a finished game's play-by-play has landed in full: it has ESPN's
    End Game play, at the scoreboard's final score.

    The scoreboard calls a game final before its play-by-play is done, so a
    read right after can be short; football's feed was, on 2026-10-31. The
    End Game play isn't always the last one -- a coach's challenge or an End
    Period can follow it, and a challenge row can carry a stale score -- so
    the test is that the play is there with the right score, not that it
    comes last. A feed ESPN never finishes (one stopped at 0:05 of the
    second half on 2026-12-13) never passes, and is left to the morning run.
    """
    return any(
        (play.get("type") or {}).get("txt") == END_GAME
        and play.get("hmScr") == game.home_score
        and play.get("awScr") == game.away_score
        for play in plays
    )


def _merge_day(
    stored: Sequence[Mapping[str, Any]], pulled: Mapping[str, Sequence]
) -> list[Mapping[str, Any]]:
    """
    A day's stored games with what was just pulled folded in, the way
    football's `_merge_pulled` does it: a re-pulled game replaces its stored
    copy unless the re-pull came back empty and the stored copy wasn't --
    ESPN failing to serve the page, not the game losing its plays -- and new
    games go on the end.
    """
    merged: list[Mapping[str, Any]] = []
    for game in stored:
        fresh = pulled.get(game["game_id"])
        if fresh is None or (not fresh and game["plays"]):
            merged.append(game)
        else:
            merged.append({"game_id": game["game_id"], "plays": fresh})
    stored_ids = {game["game_id"] for game in stored}
    merged += [
        {"game_id": game_id, "plays": plays}
        for game_id, plays in pulled.items()
        if game_id not in stored_ids
    ]
    return merged


async def _finished_games(day: date, gender: NcaabbGender) -> list[Game]:
    """
    The day's finished games, every group's, each once: a postseason game
    is listed under D1 and under its tournament (as in `get_plays_for_day`).
    """
    seen: set[str] = set()
    games: list[Game] = []
    for group in NcaabbGroup:
        for game in await get_ncaabb_games(day, gender, group):
            if game.game_id not in seen:
                seen.add(game.game_id)
                games.append(game)
    return games


async def _plays_or_none(game_id: str, gender: NcaabbGender) -> list[dict] | None:
    """A game's play-by-play, or None if ESPN won't serve it right now."""
    # Anything at all: the page 404ing for a game that just ended, a page
    # without its data script yet (which `get_plays` meets as a
    # StopIteration, raised inside a coroutine as a RuntimeError), a timeout.
    # One game ESPN won't serve shouldn't cost the evening run every other
    # game: it waits for the next run, and the morning run, which takes a
    # failure as a failed day, reads it again either way.
    try:
        return await get_plays(game_id, gender)
    except Exception as error:
        logger.warning("No play-by-play for %s yet: %r", game_id, error)
        return None


async def _pull_recent_day(
    store: Any, day: date, gender: NcaabbGender, stored_dates: set[date]
) -> None:
    """
    Add to `day`'s stored play-by-play every finished game whose feed has
    landed (`_feed_finished`) and isn't stored whole already. Nothing stored
    is dropped, and the day is written only if a game was added.
    """
    stored = list(await store.load(day, gender)) if day in stored_dates else []
    by_id = {game["game_id"]: game["plays"] for game in stored}
    finished = await _finished_games(day, gender)
    missing = [g for g in finished if not _feed_finished(by_id.get(g.game_id, []), g)]
    landed: dict[str, list[dict]] = {}
    async for game, plays in apply_in_parallel(
        _with_plays, [(game, gender) for game in missing]
    ):
        if plays is not None and _feed_finished(plays, game):
            landed[game.game_id] = plays
    logger.info(
        "%s %s: %d finished, %d stored whole already, %d landed, %d still waiting",
        gender.name,
        day,
        len(finished),
        len(finished) - len(missing),
        len(landed),
        len(missing) - len(landed),
    )
    if landed:
        await store.save(_merge_day(stored, landed), day, gender)


async def _with_plays(
    game: Game, gender: NcaabbGender
) -> tuple[Game, list[dict] | None]:
    return game, await _plays_or_none(game.game_id, gender)


async def plays(
    league: str,
    day: str | None = None,
    catch_up_days: int = 7,
    recent: bool = False,
) -> None:
    """
    NCAABB play-by-play, one object per league per day, at
    `plays/ncaabb/{league}/{day}.json`.

    With `day`, pulls that day and overwrites whatever is stored for it --
    the backfill launcher's call. With `recent`, it's the evening runs'
    call: today's and yesterday's finished games whose play-by-play has
    landed, added to what's stored (`_pull_recent_day`). Otherwise it's the
    morning schedule's: yesterday, and every day in the last
    `catch_up_days` not stored yet (see `_play_days_to_pull`), each merged
    over what's stored (`_merge_day`).
    """
    gender = NcaabbGender[league]
    async with get_pbp_store() as store:
        # A day given by hand overwrites, so it's merged over nothing.
        stored_dates = set() if day is not None else await store.stored_dates(gender)
        if recent:
            for recent_day in _recent_play_days(datetime.now(tz=UTC)):
                await _pull_recent_day(store, recent_day, gender, stored_dates)
            return
        if day is not None:
            days = [_parse_date(day)]
        else:
            today = datetime.now(tz=ZoneInfo("America/Chicago")).date()
            days = _play_days_to_pull(today, stored_dates, catch_up_days)
            if not days:
                logger.info("Every day of the last %d is stored", catch_up_days)
        for parsed_date in days:
            all_plays = [
                plays async for plays in get_plays_for_day(parsed_date, gender)
            ]
            if parsed_date in stored_dates:
                stored = await store.load(parsed_date, gender)
                pulled = {game["game_id"]: game["plays"] for game in all_plays}
                all_plays = _merge_day(stored, pulled)
            await store.save(all_plays, parsed_date, gender)
            logger.info(
                "Saved pbp for %d games for %s on %s.",
                len(all_plays),
                league,
                parsed_date,
            )


def _basketball_days_to_process(
    raw: Mapping[date, datetime], processed: Mapping[date, datetime], year: int
) -> list[date]:
    """
    The raw days of season `year` whose parquet is missing or older than the
    raw object, oldest first.

    Comparing the two objects' write times is what makes a daily run cheap:
    a season is ~180 raw days, but a run only re-reads the one the morning
    pull just wrote, plus any day a backfill re-wrote.
    """
    return sorted(
        day
        for day, raw_written in raw.items()
        if season_of(day) == year
        and (day not in processed or processed[day] < raw_written)
    )


async def process_basketball_plays(
    league: str, year: int, day: str | None = None
) -> None:
    """
    Turn stored raw NCAABB play-by-play into the daily parquet readers use.

    `league` is mens or womens, `year` the season (named for the year it
    starts in). Pass `day` to redo one day whatever its parquet says;
    otherwise every day of the season whose raw object is newer than its
    parquet is processed (see `_basketball_days_to_process`).

    Reads only the bucket, never ESPN, like `process_football_plays`: the
    parquet is a pure function of what `plays` stored, so a change to the
    transform is a re-run of this.
    """
    gender = NcaabbGender[league]
    processed = get_processed_basketball_plays_store()
    async with get_pbp_store() as raw_store:
        if day is not None:
            days = [_parse_date(day)]
        else:
            days = _basketball_days_to_process(
                await raw_store.modified_dates(gender),
                await processed.processed_days(league, year),
                year,
            )
        written = 0
        for parsed_date in days:
            games = await raw_store.load(parsed_date, gender)
            table = transform_day_to_table(games, league, year, parsed_date)
            if table.num_rows == 0:
                # Most of these are days nobody played: the raw layer keeps
                # every day of the season, games or not, and an empty day
                # gets no parquet.
                continue
            await processed.save_day(table, league, parsed_date)
            written += 1
    # Said even when it's zero, for the reason `process_football_plays` gives.
    logger.info(
        "Wrote %d of %d day(s) of %s %d play-by-play",
        written,
        len(days),
        league,
        year,
    )


async def _load_football_season(league: str, year: int) -> Season:
    """
    The season whose games the play-by-play pull walks.

    Read from the bucket rather than fetched, so a pull is one request per
    game and not a re-fetch of the whole schedule on top. `games` is what
    puts it there, and the daily job runs that first; a season that isn't
    there yet is fetched (and not saved) so a one-off backfill still works
    without having to run `games` by hand first.
    """
    key = f"seasons/{year}/{league}.pkl"
    season = await _load_season(_CONFIG.bucket, key)
    if season is None:
        logger.warning("%s isn't in the bucket -- fetching the season instead", key)
        season = await _GAMES_LEAGUES[league].get_season(year, None)
    return season


def _kickoff_utc(game: Game) -> datetime:
    return game.date.replace(tzinfo=UTC) if game.date.tzinfo is None else game.date


def _plays_to_pull(
    games: Iterable[Game], stored_ids: set[str], refresh_after: datetime | None
) -> list[str]:
    """
    The finished games in a week whose plays should be fetched now.

    Every finished game that isn't stored yet, and -- with `refresh_after` --
    every finished game that kicked off after it, stored or not. The second
    half is for the pulls that run within the hour of a final: ESPN's feed
    for a game that just ended can still be revised, and a game stored once
    is otherwise never asked for again.
    """
    return [
        game.game_id
        for game in games
        if game.completed
        and (
            game.game_id not in stored_ids
            or (refresh_after is not None and _kickoff_utc(game) > refresh_after)
        )
    ]


def _merge_pulled(
    stored: FootballPlaysWeek, pulled: Mapping[str, Sequence]
) -> FootballPlaysWeek:
    """
    A week's stored games with what was just pulled folded in.

    A re-pulled game replaces its stored copy, except when the re-pull came
    back with no drives and the stored copy had some: that's ESPN failing to
    serve the game, not the game losing its plays, and keeping the old copy
    is what a refresh that can't make things worse looks like. New games go
    on the end, as they always have.
    """
    merged: list[Mapping[str, Any]] = []
    for game in stored:
        fresh = pulled.get(game["game_id"])
        if fresh is None or (not fresh and game["drives"]):
            merged.append(game)
        else:
            merged.append({"game_id": game["game_id"], "drives": fresh})
    stored_ids = {game["game_id"] for game in stored}
    merged += [
        {"game_id": game_id, "drives": drives}
        for game_id, drives in pulled.items()
        if game_id not in stored_ids
    ]
    return merged


async def football_plays(
    league: str,
    year: int,
    week: int | None = None,
    refresh: bool = False,
    refresh_hours: float | None = None,
) -> None:
    """
    Pull play-by-play for a football season, a week per object.

    `league` is nfl or ncaafb. Pass `week` to do a single week, which is the
    way to try this out -- a whole NCAAFB season is ~800 games, and every one
    of them is its own request.

    Incremental by default: a week already in the bucket is topped up with
    whatever games it's missing, and a week with nothing missing costs one
    read and no writes. That's what makes this cheap to run daily during the
    season and what keeps a re-run from re-fetching a finished September.
    Games ESPN has no play-by-play for -- most of the D2/D3 half of an NCAAFB
    week -- are stored with an empty `drives` list, so they're "done" rather
    than retried forever. Pass --refresh=True to re-fetch a week from
    scratch, for when the plays themselves were revised upstream.

    --refresh_hours=N is the lighter version of that, for a pull that runs
    soon after games end: it re-fetches the finished games that kicked off in
    the last N hours even when they're stored, and keeps everything else. The
    finals chain passes 12, so each run re-reads the evening's finals, whose
    feeds ESPN is often still finishing when a game goes final; the daily
    chain passes 36, a morning re-read of everything (see `_plays_to_pull`).

    Only finished games are asked for. An unfinished one has partial
    play-by-play at best, and storing that would mark it done at whatever
    score the pull caught it at.

    The week numbers in the keys are the ones `iter_weeks` walks: ESPN's own
    for the NFL, and calendar weeks counted from the start of the season for
    NCAAFB, whose source numbering isn't chronological. They line up with the
    weeks the box score/possession pulls log, not with what a bowl game's
    ESPN url says.
    """
    try:
        football_league = FootballLeague[league]
    except KeyError:
        raise ValueError(
            f"{league!r} isn't a football league; expected one of "
            f"{[member.name for member in FootballLeague]}"
        ) from None

    season = await _load_football_season(league, year)
    refresh_after = (
        None
        if refresh_hours is None
        else datetime.now(UTC) - timedelta(hours=refresh_hours)
    )
    async with get_football_plays_store() as store:
        for season_week in iter_weeks(season):
            if week is not None and season_week.number != week:
                continue

            stored = (
                []
                if refresh
                else await _load_football_plays(store, league, year, season_week.number)
            )
            already_pulled = {game["game_id"] for game in stored}
            to_pull = _plays_to_pull(
                season_week.games_in_order, already_pulled, refresh_after
            )
            if not to_pull:
                logger.info(
                    "No new games for %s %d week %d (%d already stored)",
                    league,
                    year,
                    season_week.number,
                    len(stored),
                )
                continue

            logger.info(
                "Getting plays for %d games in %s %d week %d (%d of them again)",
                len(to_pull),
                league,
                year,
                season_week.number,
                len(already_pulled.intersection(to_pull)),
            )
            args = [(game_id, football_league) for game_id in to_pull]
            pulled = [
                drives async for drives in apply_in_parallel(get_game_plays, args)
            ]
            games_plays = _merge_pulled(stored, dict(zip(to_pull, pulled, strict=True)))

            await store.save(games_plays, league, year, season_week.number)
            logger.info(
                "Saved %d games (%d plays) for %s %d week %d",
                len(games_plays),
                _count_plays(games_plays),
                league,
                year,
                season_week.number,
            )


def _count_plays(games_plays: FootballPlaysWeek) -> int:
    return sum(len(drive["plays"]) for game in games_plays for drive in game["drives"])


async def _load_football_plays(
    store: FootballPlaysStore, league: str, year: int, week: int
) -> FootballPlaysWeek:
    try:
        return await store.load(league, year, week)
    except S3NotFoundException:
        return []


async def process_football_plays(
    league: str,
    year: int,
    week: int | None = None,
) -> None:
    """
    Turn stored raw play-by-play into the weekly parquet files readers use.

    `league` is nfl or ncaafb. Pass `week` for a single week; otherwise every
    week of the season that has raw plays in the bucket is processed.

    Reads only the bucket -- never ESPN -- so it's safe to re-run, and a
    change to the transform is a re-run of this rather than another season of
    requests. That separation is the point of keeping the raw layer
    untouched: `football_plays` decides what to fetch, this decides what the
    columns mean.

    Each week is rewritten from its raw object rather than appended to, so
    the parquet is always a pure function of what `football_plays` stored.
    The append path (`ProcessedPlaysStore.append_games`) is there for a
    caller that has a batch of games in hand and doesn't want to re-read the
    week's raw object; it isn't what this uses.
    """
    _check_football_league(league)
    processed = get_processed_plays_store()
    written = 0
    async with get_football_plays_store() as raw_store:
        for week_number in _weeks_to_process(week):
            try:
                games = await raw_store.load(league, year, week_number)
            except S3NotFoundException:
                if week is not None:
                    logger.warning(
                        "No raw plays stored for %s %d week %d -- "
                        "run football_plays first",
                        league,
                        year,
                        week_number,
                    )
                continue

            table = transform_week_to_table(games, league, year, week_number)
            if table.num_rows == 0:
                logger.info(
                    "None of the %d stored games for %s %d week %d have plays",
                    len(games),
                    league,
                    year,
                    week_number,
                )
                continue
            await processed.save_week(table, league, year, week_number)
            written += 1

    # Said even when it's zero. A season with no play-by-play yet skips every
    # week quietly, and a scheduled job that logs nothing at all is
    # indistinguishable from one that died before its first line.
    logger.info("Wrote %d week(s) of %s %d play-by-play", written, league, year)


def _weeks_to_process(week: int | None) -> range:
    """
    The weeks to walk. A season's raw objects are keyed by the numbers
    `iter_weeks` walks, which for both football leagues stay inside 1..25
    (NCAAFB counts calendar weeks from the season start and runs into
    January).
    """
    return range(week, week + 1) if week is not None else range(1, 26)


def _check_football_league(league: str) -> None:
    if league not in {member.name for member in FootballLeague}:
        raise ValueError(
            f"{league!r} isn't a football league; expected one of "
            f"{[member.name for member in FootballLeague]}"
        )


async def preview_unplayed(league: str = "ncaafb", year: int | None = None) -> None:
    """
    Report what a fixture-carrying pull does to a league's key, against
    what's in the bucket now.

    Writes nothing. It was the look before the flip in `_GAMES_LEAGUES`,
    which is on for every league now; what it's still good for is checking a
    league after the fact, or after a change to a merge.

    The numbers to read:

    - "completed lost/downgraded" and "duplicate ids" must all be zero.
      Those are the properties a merge is supposed to guarantee, and the
      only ones whose failure is silent.
    - the two shrink-guard lines. `_count_games` counts completed games, so
      the completed-only line is the one the guard actually enforces; the
      every-game line moves for reasons that aren't losses.
    - the status breakdown, which is what invisible-string gets.

    `league` is any key of `_GAMES_LEAGUES` -- nfl, ncaafb, nhl, wnba. A run
    is a full re-fetch, so it's slow on purpose: dozens of requests for the
    week-fetched leagues, a season's worth of days for the daily ones (this
    passes no `season_so_far`, so there's nothing to resume from).

    `year` defaults to the current NCAAFB season, which is the right answer
    for the two football leagues and not for the others -- pass it for nhl
    and wnba rather than trusting the default.
    """
    season_year = year if year is not None else get_end_year(NCAAFB_SEASON_END)
    key = f"seasons/{season_year}/{league}.pkl"

    existing = await _load_season(_CONFIG.bucket, key)
    pulled = await _GAMES_LEAGUES[league].get_season(season_year, None)

    def by_id(season: Season | None) -> dict[str, Game]:
        if season is None:
            return {}
        return {g.game_id: g for w in season.weeks for g in w.games}

    def raw_games(season: Season | None) -> list[Game]:
        if season is None:
            return []
        return [g for w in season.weeks for g in w.games]

    old_games = by_id(existing)
    # What the same pull would have returned with the flag off. Deriving it
    # rather than fetching twice: the flag only ever adds, so the completed
    # half of one pull is the whole of the other.
    off = {gid: g for gid, g in by_id(pulled).items() if g.completed}
    merged_season = merge_weekly_seasons([s for s in (existing, pulled) if s])
    merged = by_id(merged_season)

    logger.info("%s", key)
    logger.info(
        "  in the bucket now: %d games, %d completed",
        len(old_games),
        sum(g.completed for g in old_games.values()),
    )
    logger.info("  this pull, flag off: %d games", len(off))
    logger.info("  this pull, flag on:  %d games", len(by_id(pulled)))

    logger.info("  after merging, by status:")
    counts: dict[str, int] = {}
    for game in merged.values():
        counts[game.status or "(saved before status existed)"] = (
            counts.get(game.status or "(saved before status existed)", 0) + 1
        )
    for status, count in sorted(counts.items(), key=lambda kv: -kv[1]):
        logger.info("    %-34s %5d", status, count)

    completed_before = sum(g.completed for g in old_games.values())
    completed_after = sum(g.completed for g in merged.values())
    logger.info(
        "  shrink guard, counting every game: %d -> %d",
        len(old_games),
        len(merged),
    )
    logger.info(
        "  shrink guard, completed only:      %d -> %d",
        completed_before,
        completed_after,
    )

    lost = [gid for gid in old_games if gid not in merged]
    downgraded = [
        gid
        for gid, game in old_games.items()
        if game.completed and not merged[gid].completed
    ]
    logger.info("  completed lost:       %s", lost or "none")
    logger.info("  completed downgraded: %s", downgraded or "none")

    # A game fetched under two divisions used to survive as two rows the
    # moment its copies disagreed, which they only do while it's being
    # played -- so this is checked here rather than trusted.
    seen = Counter(g.game_id for g in raw_games(merged_season))
    duplicated = sorted(gid for gid, n in seen.items() if n > 1)
    logger.info("  duplicate ids:        %s", duplicated or "none")

    added = sorted(
        (g for gid, g in merged.items() if gid not in old_games and not g.completed),
        key=lambda g: g.date,
    )
    logger.info("  %d games with no result yet would be added, earliest:", len(added))
    for game in added[:5]:
        logger.info(
            "    %s  %-34s %s at %s",
            game.date.strftime("%Y-%m-%d %H:%MZ"),
            game.status,
            game.away,
            game.home,
        )


def _run_with_asyncio(command):
    """
    Let Fire dispatch a coroutine command on Python 3.14.

    Fire runs one by reaching for `asyncio.get_event_loop()`
    (fire 0.7.1, core.py:681). That used to build a loop when there wasn't
    one; on 3.14 it raises `RuntimeError: There is no current event loop`.
    Every command here is async, so without this the CLI can't run any of
    them -- `games` and `odds` included, which is the whole scheduled job.

    `wraps` is what keeps `--help` working: Fire reads the docstring and
    signature off the wrapper, and follows `__wrapped__` to the real
    parameters.
    """

    @wraps(command)
    def run(*args, **kwargs):
        return asyncio.run(command(*args, **kwargs))

    return run


def main():
    commands = {
        "backfill_week_zero": backfill_week_zero,
        "box_scores": box_scores,
        "refresh_box_scores": refresh_box_scores,
        "football_plays": football_plays,
        "games": games,
        "odds": odds,
        "plays": plays,
        "process_basketball_plays": process_basketball_plays,
        "process_football_plays": process_football_plays,
        "preview_unplayed": preview_unplayed,
        "regroup_ncaabb_weeks": regroup_ncaabb_weeks,
    }
    Fire(
        {
            name: _run_with_asyncio(command)
            if iscoroutinefunction(command)
            else command
            for name, command in commands.items()
        }
    )


if __name__ == "__main__":
    main()
