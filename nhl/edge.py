"""NHL Edge (puck- and player-tracking) stats.

One request per player, goalie and team for the current season:
    /v1/edge/skater-detail/{id}/{season}/2
    /v1/edge/goalie-detail/{id}/{season}/2
    /v1/edge/team-detail/{teamId}/{season}/2

The raw JSON is kept in `edge_raw`; `flatten_*` turn it into flat rows for the site.
Every percentile from the NHL is already "higher = better" (e.g. less time in the
defensive zone and a lower GAA both score high), so the site colors them directly.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import db
from .api import NHLClient, NotFound

log = logging.getLogger("nhl.edge")


def _g(d, *path, default=None):
    for p in path:
        if not isinstance(d, dict):
            return default
        d = d.get(p)
    return default if d is None else d


def _game(ov) -> dict | None:
    """Short description of the game an Edge 'best' came from."""
    if not isinstance(ov, dict) or not ov.get("gameDate"):
        return None
    return {"date": ov["gameDate"], "away": _g(ov, "awayTeam", "abbrev"), "home": _g(ov, "homeTeam", "abbrev"),
            "period": _g(ov, "periodDescriptor", "number"), "time": ov.get("timeInPeriod")}


def _loc(rows, code):
    return next((r for r in rows or [] if r.get("locationCode") == code), {})


def flatten_skater(d: dict) -> dict:
    ss, sp, z = d.get("skatingSpeed") or {}, d.get("topShotSpeed") or {}, d.get("zoneTimeDetails") or {}
    dist, dmax = d.get("totalDistanceSkated") or {}, d.get("distanceMaxGame") or {}
    p = d.get("player") or {}
    gp = p.get("gamesPlayed") or 0
    row = {
        "gp": gp,
        "speed": _g(ss, "speedMax", "imperial"), "speed_pct": _g(ss, "speedMax", "percentile"),
        "speed_avg": _g(ss, "speedMax", "leagueAvg", "imperial"), "speed_game": _game(_g(ss, "speedMax", "overlay")),
        "bursts20": _g(ss, "burstsOver20", "value"), "bursts20_pct": _g(ss, "burstsOver20", "percentile"),
        "bursts20_avg": _g(ss, "burstsOver20", "leagueAvg", "value"),
        "shot": sp.get("imperial"), "shot_pct": sp.get("percentile"), "shot_avg": _g(sp, "leagueAvg", "imperial"),
        "shot_game": _game(sp.get("overlay")),
        "dist": dist.get("imperial"), "dist_pct": dist.get("percentile"), "dist_avg": _g(dist, "leagueAvg", "imperial"),
        "dist_gp": round(dist["imperial"] / gp, 3) if dist.get("imperial") is not None and gp else None,
        "dist_max": dmax.get("imperial"), "dist_max_pct": dmax.get("percentile"), "dist_max_game": _game(dmax.get("overlay")),
        "oz": z.get("offensiveZonePctg"), "oz_pct": z.get("offensiveZonePercentile"), "oz_avg": z.get("offensiveZoneLeagueAvg"),
        "oz_ev": z.get("offensiveZoneEvPctg"), "oz_ev_pct": z.get("offensiveZoneEvPercentile"),
        "nz": z.get("neutralZonePctg"), "dz": z.get("defensiveZonePctg"), "dz_pct": z.get("defensiveZonePercentile"),
        "dz_avg": z.get("defensiveZoneLeagueAvg"),
    }
    for code in ("all", "high", "mid", "long"):
        s = _loc(d.get("sogSummary"), code)
        row[f"sog_{code}"] = s.get("shots")
        row[f"sog_{code}_pct"] = s.get("shotsPercentile")
        row[f"g_{code}"] = s.get("goals")
        row[f"g_{code}_pct"] = s.get("goalsPercentile")
        row[f"shpct_{code}"] = s.get("shootingPctg")
        row[f"shpct_{code}_pct"] = s.get("shootingPctgPercentile")
    row["areas"] = [[a.get("area"), a.get("shots"), a.get("shotsPercentile")] for a in d.get("sogDetails") or []]
    return row


def flatten_goalie(d: dict) -> dict:
    st, p = d.get("stats") or {}, d.get("player") or {}
    row = {"gp": p.get("gamesPlayed"), "w": p.get("wins"), "l": p.get("losses"), "otl": p.get("overtimeLosses")}
    for k, name in (("goalsAgainstAvg", "gaa"), ("gamesAbove900", "g900"), ("goalDifferentialPer60", "gd60"),
                    ("goalSupportAvg", "support"), ("pointPctg", "ptspct")):
        row[name] = _g(st, k, "value")
        row[f"{name}_pct"] = _g(st, k, "percentile")
        row[f"{name}_avg"] = _g(st, k, "leagueAvg")
    for code in ("all", "high", "mid", "long"):
        s = _loc(d.get("shotLocationSummary"), code)
        row[f"sv_{code}"] = s.get("savePctg")
        row[f"sv_{code}_pct"] = s.get("savePctgPercentile")
        row[f"sv_{code}_avg"] = s.get("savePctgLeagueAvg")
        row[f"ga_{code}"] = s.get("goalsAgainst")
        row[f"saves_{code}"] = s.get("saves")
    row["areas"] = [[a.get("area"), a.get("saves"), a.get("savePctg"), a.get("savePctgPercentile")]
                    for a in d.get("shotLocationDetails") or []]
    return row


def flatten_team(d: dict) -> dict:
    t, ss, sp, z = d.get("team") or {}, d.get("skatingSpeed") or {}, d.get("shotSpeed") or {}, d.get("zoneTimeDetails") or {}
    row = {"team": t.get("abbrev"), "gp": t.get("gamesPlayed"),
           "speed": _g(ss, "speedMax", "imperial"), "speed_rank": _g(ss, "speedMax", "rank"),
           "speed_game": _game(_g(ss, "speedMax", "overlay")),
           "bursts20": _g(ss, "burstsOver20", "value"), "bursts20_rank": _g(ss, "burstsOver20", "rank"),
           "bursts22": _g(ss, "burstsOver22", "value"), "bursts22_rank": _g(ss, "burstsOver22", "rank"),
           "shot": _g(sp, "topShotSpeed", "imperial"), "shot_rank": _g(sp, "topShotSpeed", "rank"),
           "shot_game": _game(_g(sp, "topShotSpeed", "overlay")),
           "shots90": _g(sp, "shotAttemptsOver90", "value"), "shots90_rank": _g(sp, "shotAttemptsOver90", "rank"),
           "dist": _g(d, "distanceSkated", "total", "imperial"), "dist_rank": _g(d, "distanceSkated", "total", "rank"),
           "oz": z.get("offensiveZonePctg"), "oz_rank": z.get("offensiveZoneRank"),
           "oz_ev": z.get("offensiveZoneEvPctg"), "oz_ev_rank": z.get("offensiveZoneEvRank"),
           "nz": z.get("neutralZonePctg"), "dz": z.get("defensiveZonePctg"), "dz_rank": z.get("defensiveZoneRank")}
    for code in ("all", "high", "mid", "long"):
        s = _loc(d.get("sogSummary"), code)
        for k, name in (("shots", "sog"), ("goals", "g"), ("shootingPctg", "shpct")):
            row[f"{name}_{code}"] = s.get(k)
            row[f"{name}_{code}_rank"] = s.get(k + "Rank")
    return row


FLAT = {"skater": flatten_skater, "goalie": flatten_goalie, "team": flatten_team}


def load_edge(con, client: NHLClient, season: int | None = None, workers: int = 6) -> dict:
    """Pull Edge detail for everyone who played this season. Raw JSON goes to edge_raw."""
    season = season or con.execute("SELECT max(season) FROM games WHERE game_type = 'R'").fetchone()[0]
    if not season:
        return {}
    since = con.execute("SELECT max(game_date) FROM games WHERE season = ?", [season]).fetchone()[0]
    skaters = [r[0] for r in con.execute(
        "SELECT DISTINCT player_id FROM skater_games WHERE season = ? AND game_type = 'R'", [season]).fetchall()]
    goalies = [r[0] for r in con.execute(
        "SELECT DISTINCT player_id FROM goalie_games WHERE season = ? AND game_type = 'R'", [season]).fetchall()]
    current = {r[0] for r in con.execute("SELECT abbrev FROM teams").fetchall()}
    team_ids = _team_ids(client, current)
    jobs = [("skater", pid, f"edge/skater-detail/{pid}/{season}/2") for pid in skaters] + \
           [("goalie", pid, f"edge/goalie-detail/{pid}/{season}/2") for pid in goalies] + \
           [("team", tid, f"edge/team-detail/{tid}/{season}/2") for tid in team_ids]
    rows, fails = [], 0
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    with ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(client.web, path): (kind, key) for kind, key, path in jobs}
        for f in as_completed(futs):
            kind, key = futs[f]
            try:
                d = f.result()
            except NotFound:
                continue
            except Exception as e:  # one bad player shouldn't stop the run
                fails += 1
                log.warning("edge %s %s failed: %s", kind, key, e)
                continue
            if kind == "team":
                key = _g(d, "team", "abbrev")
                if not key:
                    continue
            rows.append({"kind": kind, "key": str(key), "season": int(season),
                         "data": json.dumps(d, separators=(",", ":")), "fetched_at": now})
    if rows:
        con.execute("DELETE FROM edge_raw WHERE season = ?", [season])
        db.upsert(con, "edge_raw", rows)
    counts = {k: sum(1 for r in rows if r["kind"] == k) for k in FLAT}
    log.info("edge %s (games through %s): %s, %d failures", season, since, counts, fails)
    return counts


def _team_ids(client: NHLClient, current: set) -> list[int]:
    """The Edge team endpoint wants the numeric team id, which the standings feed doesn't carry.
    The stats list includes defunct franchises, so keep only today's 32 teams."""
    try:
        data = client.stats("team")
        return [t["id"] for t in data.get("data", []) if t.get("id") and t.get("triCode") in current]
    except Exception as e:
        log.warning("team id list failed: %s", e)
        return []


def export_rows(con, season: int | None = None) -> dict:
    season = season or con.execute("SELECT max(season) FROM edge_raw").fetchone()[0]
    out = {"season": season, "fetched_at": None, "skaters": {}, "goalies": {}, "teams": {}}
    if not season:
        return out
    for kind, key, data, at in con.execute(
            "SELECT kind, key, data, fetched_at FROM edge_raw WHERE season = ?", [season]).fetchall():
        try:
            row = FLAT[kind](json.loads(data))
        except Exception as e:
            log.warning("edge flatten %s %s: %s", kind, key, e)
            continue
        out[{"skater": "skaters", "goalie": "goalies", "team": "teams"}[kind]][key] = row
        out["fetched_at"] = max(out["fetched_at"] or "", str(at)[:19])
    return out
