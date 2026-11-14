"""
ESPN's postseason scoreboard, kept whole.

A `Game` says who played, where the home side was and what the score was, and
that is all a season pickle carries. What ESPN's scoreboard says *about* a
postseason game -- that it is the Rose Bowl, or a playoff semifinal, or the
Myrtle Beach Bowl; where it was played and in front of how many -- is dropped
when the response is parsed. Nothing reading the bucket can tell a playoff
game from a December bowl a team took to break in next year's defense, and
those are not the same game to predict.

So the response the season pull parses its postseason out of is stored here as
it came, one object per league, season and division:

    scoreboards/{league}/{year}/post-{group}.json.gz

Whole rather than the one field wanted today. An FBS postseason is one
request and 67 kB gzipped (2024), and the same events carry each game's venue
and city, attendance, both teams' rankings and records going in, and the
broadcast -- none of which is anywhere else in the bucket either.

The current season's copy is rewritten on every pull: ESPN lists the bowl
slots months ahead with the teams to be decided and fills them in as they
are, so a copy read in December names the bowl a fixture is before it kicks
off. A past season's copy never changes once its last game is final.
"""

import gzip
import json
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from logging import getLogger
from typing import Any

from aiobotocore.session import get_session
from endgame.ncaafb import BASE_URL as NCAAFB_URL
from endgame.types import NcaaFbGroup, SeasonType
from endgame.web import get

from .config import Config
from .io import S3NotFoundException, read_from_s3

logger = getLogger(__name__)

# The leagues this knows the postseason request of, and the divisions each is
# asked for by. NCAAFB's whole postseason is ESPN's "week 1" of season type 3
# -- the early December bowls through the title game in one response, which
# is also how `endgame.ncaafb` asks for it.
_GROUPS: Mapping[str, tuple[NcaaFbGroup, ...]] = {"ncaafb": tuple(NcaaFbGroup)}
_URLS: Mapping[str, str] = {"ncaafb": NCAAFB_URL}


def scoreboard_leagues() -> tuple[str, ...]:
    """The leagues `fetch_postseason_scoreboard` can be asked for."""
    return tuple(_GROUPS)


def scoreboard_groups(league: str) -> tuple[str, ...]:
    """The divisions `league`'s postseason is stored under, by name."""
    return tuple(group.name for group in _GROUPS[league])


async def fetch_postseason_scoreboard(league: str, year: int, group: str) -> bytes:
    """
    ESPN's response for one division's postseason, as it was sent.

    The same request `endgame.ncaafb._get_week` makes for the postseason, so
    what is stored is what the season's games were parsed from. Raises
    `ValueError` for a body that isn't a scoreboard: storing whatever came
    back is how an error page ends up filed as a season.
    """
    parameters: dict[str, str | int] = dict(
        lang="en",
        region="us",
        calendartype="blacklist",
        limit=300,
        seasontype=SeasonType.post.value,
        dates=year,
        week=1,
        groups=NcaaFbGroup[group].value,
    )
    content = await get(_URLS[league], parameters)
    events_in(content.data)
    return content.data


def events_in(body: bytes) -> list[dict[str, Any]]:
    """The events of a scoreboard response, or `ValueError` if it isn't one."""
    try:
        events = json.loads(body)["events"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise ValueError("Not a scoreboard response: no list of events") from error
    if not isinstance(events, list):
        raise ValueError("Not a scoreboard response: no list of events")
    return events


def game_notes(scoreboard: Mapping[str, Any]) -> dict[str, str]:
    """
    What ESPN calls each game of a stored scoreboard, by game id.

    The headline of the competition's note, verbatim: "Rose Bowl Game
    Presented by Prudential", "College Football Playoff Semifinal at the
    Capital One Orange Bowl", "FCS Championship - Quarterfinal". Sponsors and
    spellings change by the year and what a caller makes of the name is its
    own business, so nothing is read into it here. A game ESPN filed no note
    for is left out; more than one are joined with " | ".
    """
    notes: dict[str, str] = {}
    for event in scoreboard.get("events", []):
        competitions = event.get("competitions") or [{}]
        headlines = [
            note["headline"]
            for note in competitions[0].get("notes", [])
            if note.get("headline")
        ]
        if headlines:
            notes[str(event["id"])] = " | ".join(headlines)
    return notes


class ScoreboardStore:
    """
    The stored postseason scoreboards; see the module docstring for the key
    and for why the whole response is kept.
    """

    def __init__(self, client, bucket: str, prefix: str = "scoreboards") -> None:
        self._client = client
        self._bucket = bucket
        self._prefix = prefix

    def key(self, league: str, year: int, group: str) -> str:
        return f"{self._prefix}/{league}/{year}/post-{group}.json.gz"

    async def save(self, body: bytes, league: str, year: int, group: str) -> bool:
        """
        Store a response, and say whether it was stored.

        Not stored when it has no events and the copy in the bucket has some.
        A season's postseason only ever gains games, so an empty response
        over a full one is ESPN having a bad minute, and this object is
        rewritten daily: without the check one such minute replaces the
        season's bowls with nothing until the next pull, and for a past
        season -- which nothing pulls again -- for good.
        """
        if not events_in(body):
            stored = await self._stored_events(league, year, group)
            if stored:
                logger.warning(
                    "ESPN returned no %s %d %s postseason; keeping the %d stored",
                    league,
                    year,
                    group,
                    stored,
                )
                return False
        await self._client.put_object(
            Bucket=self._bucket,
            Key=self.key(league, year, group),
            Body=gzip.compress(body),
        )
        return True

    async def load(self, league: str, year: int, group: str) -> dict[str, Any]:
        data = await read_from_s3(
            self._bucket, self.key(league, year, group), self._client
        )
        return json.loads(gzip.decompress(data).decode())

    async def _stored_events(self, league: str, year: int, group: str) -> int:
        try:
            return len((await self.load(league, year, group)).get("events", []))
        except S3NotFoundException:
            return 0


@asynccontextmanager
async def get_scoreboard_store() -> AsyncGenerator[ScoreboardStore]:
    session = get_session()
    async with session.create_client("s3") as client:
        yield ScoreboardStore(client, Config.init_from_file().bucket)
