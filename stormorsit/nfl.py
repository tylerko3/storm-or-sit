"""NFL schedule from ESPN's public scoreboard, joined with weather."""
import datetime as dt
import math
import re
import time
import urllib.parse

from . import impact, weather
from .http import UpstreamError, cache, get_json
from .stadiums import AIRPORTS, CANOPY, DOME, OPEN, RETRACTABLE, STADIUMS, STATES

SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
PRESEASON, REGULAR, POSTSEASON = 1, 2, 3


class BadRequest(Exception):
    pass


def _scoreboard(**params):
    query = urllib.parse.urlencode(params)
    return cache.get(("scoreboard", query), 60, lambda: get_json(f"{SCOREBOARD}?{query}", "ESPN"))


def _now(board):
    """(season, {type, week}) at the moment. ESPN leaves some of this out when
    no games are near."""
    listed = board["leagues"][0].get("season", {})
    now = board.get("season") or {"year": listed["year"], "type": 0}
    return now["year"], {"type": now["type"], "week": board.get("week", {}).get("number", 0)}


def season():
    return _now(_scoreboard())[0]


def _weeks(board):
    weeks = []
    for part in board["leagues"][0].get("calendar", []):
        if not isinstance(part, dict) or int(part["value"]) not in (REGULAR, POSTSEASON):
            continue
        for entry in part.get("entries", []):
            if "pro bowl" not in entry["label"].lower():
                weeks.append({"type": int(part["value"]), "week": int(entry["value"]),
                              "label": entry["label"], "detail": entry.get("detail", ""),
                              "start": int(dt.datetime.fromisoformat(entry["startDate"]).timestamp())})
    return weeks


def _miles(a, b):
    """Close enough for short distances."""
    north = (a[0] - b[0]) * 69
    east = (a[1] - b[1]) * 69 * math.cos(math.radians(a[0]))
    return math.hypot(north, east)


def _airport(venue_id, lat, lon):
    """The stadium's weather station. A new stadium uses the one of the
    stadium it's near, which is usually the one it replaced."""
    if venue_id in STADIUMS or lat is None:
        return AIRPORTS.get(venue_id)
    away, station = min((_miles((lat, lon), STADIUMS[v]), station) for v, station in AIRPORTS.items())
    return station if away <= 15 else None


def _geocode(city, state, country):
    """Coordinates for a venue missing from the stadium table."""
    query = urllib.parse.urlencode({"name": city, "count": 10})
    found = cache.get(
        ("geocode", city), 7 * 86400,
        lambda: get_json(f"https://geocoding-api.open-meteo.com/v1/search?{query}", "Open-Meteo"),
    ).get("results", [])
    names = {"USA": "United States", "England": "United Kingdom"}
    wanted = names.get(country, country)
    region = STATES.get(state) if country == "USA" else None
    match = next((r for r in found if r.get("country") == wanted
                  and (region is None or r.get("admin1") == region)), None)
    return (match["latitude"], match["longitude"]) if match else None


def _place(venue):
    """(lat, lon, roof), with lat None if the location can't be worked out."""
    known = STADIUMS.get(str(venue.get("id")))
    if known:
        return known
    roof = DOME if venue.get("indoor") else OPEN
    address = venue.get("address", {})
    if roof == OPEN and address.get("city"):
        try:
            spot = _geocode(address["city"], address.get("state"), address.get("country", "USA"))
        except UpstreamError:
            spot = None
        if spot:
            return (*spot, roof)
    return (None, None, roof)


def _team(competitor, state):
    team = competitor["team"]
    return {
        "id": int(team["id"]), "abbr": team.get("abbreviation", "TBD"),
        "name": team.get("displayName", "TBD"), "color": team.get("color"),
        "score": competitor.get("score") if state != "pre" else None,
    }


def _eastern_day(event):
    """The date of an event listed at midnight Eastern, ESPN's stand-in for a
    time that isn't set. In UTC that's 4 or 5 AM."""
    return (dt.datetime.fromisoformat(event["date"]) - dt.timedelta(hours=4)).date()


def _flex_days(event):
    """Days a game could move to, from a note like "Flex Game: 1/9 or 1/10"."""
    listed = _eastern_day(event)
    days = set()
    for note in event["competitions"][0].get("notes", []):
        if "flex" in note.get("headline", "").lower():
            for month, day in re.findall(r"\b(\d{1,2})/(\d{1,2})\b", note["headline"]):
                try:
                    options = [dt.date(listed.year + n, int(month), int(day)) for n in (-1, 0, 1)]
                except ValueError:
                    continue
                days.add(min(options, key=lambda d: abs(d - listed)))
    return days


def _set_days(games, events, season_type):
    """For games without a set time, adds `day` if the date is certain, and the
    possible `days` otherwise.

    The league fixes how many playoff games each day has before the teams are
    known, so an empty playoff spot's date is real. Once it has a team, the
    date is only certain if the whole round is on one day. Three or more games
    all on one day means the round's days haven't been filled in. In the
    regular season the listed date is a placeholder."""
    playoffs = season_type == POSTSEASON
    round_days = {_eastern_day(e) for e in events}
    if len(round_days) == 1 and len(events) > 2:
        round_days = set()
    for game, event in zip(games, events):
        if not game["timeTbd"]:
            continue
        empty = game["home"]["id"] < 0 and game["away"]["id"] < 0
        if playoffs and round_days and (empty or len(round_days) == 1):
            game["day"] = _eastern_day(event).isoformat()
        else:
            game["days"] = [d.isoformat() for d in sorted(round_days if playoffs else _flex_days(event))]


def _game(event):
    contest = event["competitions"][0]
    status = event["status"]["type"]
    sides = {c["homeAway"]: _team(c, status["state"]) for c in contest["competitors"]}
    venue = contest.get("venue", {})
    lat, lon, roof = _place(venue)
    address = venue.get("address", {})
    abroad = address.get("country") not in (None, "USA")
    region = address.get("country") if abroad else address.get("state")
    kickoff = int(dt.datetime.fromisoformat(event["date"]).timestamp())
    return {
        "id": event["id"], "kickoff": kickoff,
        "timeTbd": status["state"] == "pre" and contest.get("timeValid") is False,
        "state": status["state"], "status": status.get("shortDetail", ""),
        "called": status.get("name") in ("STATUS_POSTPONED", "STATUS_CANCELED"),
        "home": sides["home"], "away": sides["away"], "neutral": bool(contest.get("neutralSite")),
        "venue": venue.get("fullName", "Venue to be announced"),
        "city": ", ".join(p for p in (address.get("city"), region) if p), "roof": roof,
        "airport": _airport(str(venue.get("id")), lat, lon),
    }, lat, lon


def _pick_week(season_type, week):
    """(scoreboard for the chosen week, season, all weeks, chosen week, current week)"""
    current = _scoreboard()
    year, now = _now(current)
    weeks = _weeks(current)
    if season_type is None or week is None:
        chosen = now
    else:
        chosen = {"type": season_type, "week": week}
    known = {(w["type"], w["week"]) for w in weeks}
    if (chosen["type"], chosen["week"]) not in known:
        if chosen is not now:
            raise BadRequest("That week isn't on the schedule.")
        # Before the season that's Week 1. In Pro Bowl week, and after the
        # season until ESPN moves on to the next, it's the Super Bowl.
        begun = weeks and now["type"] != PRESEASON and weeks[0]["start"] <= time.time()
        week = weeks[-1 if begun else 0] if weeks else {"type": REGULAR, "week": 1}
        chosen = {"type": week["type"], "week": week["week"]}
    board = current if chosen == now else _scoreboard(
        seasontype=chosen["type"], week=chosen["week"], dates=year)

    return board, year, weeks, chosen, now


def trends(season_type=None, week=None):
    """{game id: how its forecast has moved} for upcoming outdoor games.
    Separate from week_view because the feed behind it can be slow."""
    board, *_ = _pick_week(season_type, week)
    places = []
    for event in board.get("events", []):
        game, lat, lon = _game(event)
        if game["roof"] == OPEN and game["state"] == "pre" and lat is not None and not game["timeTbd"]:
            places.append((game["id"], lat, lon, game["kickoff"], None))
    kickoffs = {p[0]: p[3] for p in places}
    now = int(time.time())
    return {game_id: impact.trend([(n, weather.summarize(b)) for n, b in runs], kickoffs[game_id], now)
            for game_id, runs in weather.history(places).items()}


def week_view(season_type=None, week=None):
    board, year, weeks, chosen, now = _pick_week(season_type, week)
    games, need_weather = [], []
    for event in board.get("events", []):
        game, lat, lon = _game(event)
        games.append(game)
        if game["roof"] == DOME:
            game["weather"] = {"status": "indoor"}
        elif game["timeTbd"]:
            game["weather"] = {"status": "tbd"}  # there's no hour to forecast yet
        elif lat is None:
            game["weather"] = {"status": "error"}
        else:
            need_weather.append((game["id"], lat, lon, game["kickoff"], game["airport"]))

    _set_days(games, board.get("events", []), chosen["type"])
    reports = weather.for_games(need_weather)
    for game in games:
        game["impact"] = {"level": 0, "levelIfOpen": 0, "outlook": "", "positions": impact.neutral()}
        if game["id"] not in reports:
            continue
        status, blocks = reports[game["id"]]
        game["weather"] = {"status": status}
        if blocks:
            summary = weather.summarize(blocks)
            game["weather"].update(hours=blocks, summary=summary)
            lead = None if game["state"] == "post" else max(0, game["kickoff"] - time.time()) / 86400
            game["impact"] = impact.assess(summary, game["roof"] in (RETRACTABLE, CANOPY), lead)

        # Finished or well under way, but no airport report came through.
        if game["airport"] and not game["called"] and blocks and not summary["measured"] and (
                game["state"] == "post" or time.time() - game["kickoff"] > 2 * 3600):
            game["weather"]["unmeasured"] = True

    games.sort(key=lambda g: (g["timeTbd"] and "day" not in g, g["kickoff"], g["id"]))
    return {
        "season": year, "selected": chosen, "current": now, "weeks": weeks, "games": games,
        "updated": int(dt.datetime.now(dt.timezone.utc).timestamp()),
    }
