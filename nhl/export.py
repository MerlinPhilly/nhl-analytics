"""Export DuckDB → compact JSON files the static site reads.

  python -m nhl.export --out _site/data

Tables are written column-oriented ({"cols": [...], "rows": [[...], ...]})
to keep files small.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import math
import os
from collections import defaultdict

from . import db, trends

log = logging.getLogger("nhl.export")


def _clean(v):
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return None
        return round(v, 4)
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    if hasattr(v, "item"):  # numpy scalar
        return _clean(v.item())
    return v


def table(con, sql: str, params=None) -> dict:
    cur = con.execute(sql, params or [])
    cols = [d[0] for d in cur.description]
    rows = [[_clean(v) for v in r] for r in cur.fetchall()]
    return {"cols": cols, "rows": rows}


def write(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, separators=(",", ":"), default=_clean)


SKATER_COLS = """game_id, game_date, season, game_type, team_abbrev, opp_abbrev, is_home,
    position, goals, assists, points, plus_minus, pim, sog, hits, blocks, giveaways,
    takeaways, shifts, faceoff_pct, toi_sec, ppg, ppp, shg, shp, gwg, otg, evg, evp,
    team_result, rest_days, team_gf, team_ga, b2b, trip_game, trip_len"""

GOALIE_COLS = """game_id, game_date, season, game_type, team_abbrev, opp_abbrev, is_home,
    started, decision, shots_against, saves, goals_against, ev_saves, ev_shots,
    pp_saves, pp_shots, sh_saves, sh_shots, toi_sec, team_result, rest_days, b2b, trip_game, trip_len"""

TEAM_COLS = """game_id, game_date, season, game_type, opp_abbrev, is_home, gf, ga,
    sog_for, sog_against, result, decided_in, pp_goals, pp_opps, pk_goals_against,
    pk_opps, faceoff_pct, hits, blocks, pim, giveaways, takeaways, rest_days, game_num,
    b2b, trip_game, trip_len"""

SKATER_AGG = """
WITH g AS (
  SELECT *, row_number() OVER (PARTITION BY player_id, season, game_type
                               ORDER BY game_date DESC, game_id DESC) AS rn
  FROM v_skater_games)
SELECT g.player_id, coalesce(any_value(p.full_name), any_value(g.name)) AS name,
       coalesce(any_value(p.position), mode(g.position)) AS pos,
       arg_max(g.team_abbrev, g.game_date) AS team,
       g.season, g.game_type,
       count(*) AS gp, sum(goals) AS g, sum(assists) AS a, sum(points) AS p,
       sum(sog) AS sog, sum(ppp) AS ppp, sum(shp) AS shp, sum(gwg) AS gwg,
       sum(plus_minus) AS pm, sum(pim) AS pim, sum(hits) AS hits, sum(blocks) AS blk,
       sum(toi_sec) AS toi,
       count(*) FILTER (rn <= 5) AS gp5, sum(points) FILTER (rn <= 5) AS p5,
       sum(goals) FILTER (rn <= 5) AS g5, sum(sog) FILTER (rn <= 5) AS sog5,
       count(*) FILTER (rn <= 10) AS gp10, sum(points) FILTER (rn <= 10) AS p10,
       sum(goals) FILTER (rn <= 10) AS g10, sum(sog) FILTER (rn <= 10) AS sog10,
       sum(toi_sec) FILTER (rn <= 10) AS toi10,
       count(*) FILTER (points > 0) AS pt_games, count(*) FILTER (points >= 2) AS multi,
       sum(giveaways) AS gv, sum(takeaways) AS tk,
       max(game_date) AS last_game
FROM g LEFT JOIN players p USING (player_id)
WHERE g.season = ?
GROUP BY g.player_id, g.season, g.game_type
ORDER BY p DESC
"""

GOALIE_AGG = """
WITH g AS (
  SELECT *, row_number() OVER (PARTITION BY player_id, season, game_type
                               ORDER BY game_date DESC, game_id DESC) AS rn
  FROM v_goalie_games)
SELECT g.player_id, coalesce(any_value(p.full_name), any_value(g.name)) AS name,
       arg_max(g.team_abbrev, g.game_date) AS team, g.season, g.game_type,
       count(*) AS gp, count(*) FILTER (started) AS gs,
       count(*) FILTER (decision = 'W') AS w, count(*) FILTER (decision = 'L') AS l,
       count(*) FILTER (decision IN ('O', 'OT', 'OTL')) AS otl,
       sum(shots_against) AS sa, sum(saves) AS sv, sum(goals_against) AS ga,
       sum(toi_sec) AS toi,
       count(*) FILTER (shots_against > 0 AND goals_against = 0 AND started) AS so,
       sum(shots_against) FILTER (rn <= 5) AS sa5, sum(saves) FILTER (rn <= 5) AS sv5,
       sum(shots_against) FILTER (rn <= 10) AS sa10, sum(saves) FILTER (rn <= 10) AS sv10,
       count(*) FILTER (rn <= 10) AS gp10,
       sum(ev_saves) AS ev_sv, sum(ev_shots) AS ev_sa, sum(pp_saves) AS pp_sv, sum(pp_shots) AS pp_sa,
       count(*) FILTER (started AND shots_against > 0 AND saves::DOUBLE / shots_against >= 0.9) AS qs,
       max(game_date) AS last_game
FROM g LEFT JOIN players p USING (player_id)
WHERE g.season = ?
GROUP BY g.player_id, g.season, g.game_type
ORDER BY gp DESC
"""

TEAM_AGG = """
WITH g AS (
  SELECT *, row_number() OVER (PARTITION BY team_abbrev, season, game_type
                               ORDER BY game_date DESC, game_id DESC) AS rn
  FROM v_team_games)
SELECT team_abbrev AS team, season, game_type, count(*) AS gp,
       count(*) FILTER (result = 'W') AS w, count(*) FILTER (result = 'L') AS l,
       count(*) FILTER (result = 'OTL') AS otl,
       2 * count(*) FILTER (result = 'W') + count(*) FILTER (result = 'OTL') AS pts,
       sum(gf) AS gf, sum(ga) AS ga, sum(sog_for) AS sf, sum(sog_against) AS sa,
       sum(pp_goals) AS ppg, sum(pp_opps) AS ppo,
       sum(pk_goals_against) AS pkga, sum(pk_opps) AS pko,
       avg(faceoff_pct) AS fo,
       count(*) FILTER (rn <= 10 AND result = 'W') AS w10,
       count(*) FILTER (rn <= 10 AND result = 'L') AS l10,
       count(*) FILTER (rn <= 10 AND result = 'OTL') AS otl10,
       sum(gf) FILTER (rn <= 10) AS gf10, sum(ga) FILTER (rn <= 10) AS ga10,
       count(*) FILTER (is_home AND result = 'W') AS hw, count(*) FILTER (is_home) AS hgp,
       count(*) FILTER (NOT is_home AND result = 'W') AS aw, count(*) FILTER (NOT is_home) AS agp,
       arg_max(result, game_date) AS last_result
FROM g WHERE season = ?
GROUP BY team_abbrev, season, game_type
ORDER BY pts DESC
"""


# Historical names that differ from today's standings names.
TEAM_ALIASES = {"Utah Hockey Club": "UTA", "Utah Mammoth": "UTA", "Arizona Coyotes": "ARI",
                "Phoenix Coyotes": "ARI", "Mighty Ducks of Anaheim": "ANA"}
REVENGE_MIN_GP = 50   # exported floor; the site filters (default 80)


def _norm(name: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower().strip()


def former_team_gp(con) -> dict:
    """{(player_id, abbrev): {"gp", "last_season"}} — the larger of the player's full
    NHL career count (from NHL.com profiles) and the games loaded here."""
    names = {_norm(n): a for a, n in con.execute(
        "SELECT abbrev, name FROM teams WHERE name IS NOT NULL").fetchall()}
    names.update({_norm(k): v for k, v in TEAM_ALIASES.items()})
    out: dict = {}
    for pid, team, gp, last in con.execute("""
            SELECT player_id, team_abbrev, count(*), max(season) FROM (
                SELECT player_id, team_abbrev, season FROM skater_games
                UNION ALL SELECT player_id, team_abbrev, season FROM goalie_games) GROUP BY 1, 2""").fetchall():
        out[(pid, team)] = {"gp": gp, "last_season": last}
    for pid, name, gp, last in con.execute(
            "SELECT player_id, team_name, gp, last_season FROM player_career_teams").fetchall():
        abbr = names.get(_norm(name or ""))
        if not abbr:
            continue
        cur = out.get((pid, abbr))
        if not cur or (gp or 0) > cur["gp"]:
            out[(pid, abbr)] = {"gp": gp or 0, "last_season": max(last or 0, cur["last_season"] if cur else 0)}
    return out


def next_game_context(con) -> dict:
    """For each team's next scheduled game: home/away, 2nd night of a back-to-back,
    road-trip game number, weekday and opponent."""
    ctx = {}
    nxt = con.execute("""
        SELECT team, game_id, game_date, opp, is_home FROM (
            SELECT home_abbrev team, game_id, game_date, away_abbrev opp, true is_home FROM upcoming_games
            UNION ALL SELECT away_abbrev, game_id, game_date, home_abbrev, false FROM upcoming_games)
        QUALIFY row_number() OVER (PARTITION BY team ORDER BY game_date, game_id) = 1""").fetchall()
    for team, gid, gdate, opp, is_home in nxt:
        hist = con.execute("""SELECT game_date, is_home FROM team_games WHERE team_abbrev = ?
                              AND season = (SELECT max(season) FROM games)
                              ORDER BY game_date DESC, game_id DESC LIMIT 15""", [team]).fetchall()
        b2b2 = bool(hist) and (gdate - hist[0][0]).days == 1
        trip = 0
        if not is_home:
            trip = 1
            for _, h in hist:
                if h:
                    break
                trip += 1
        ctx[team] = {"game_id": gid, "date": gdate.isoformat(), "opp": opp, "is_home": bool(is_home),
                     "b2b2": b2b2, "trip_game": trip, "dow": gdate.weekday()}
    return ctx


def export_upcoming(con, out: str, former: dict, current: dict) -> dict:
    """Next two weeks of games + 'revenge games' (a player facing a team he played for)."""
    games = table(con, """
        SELECT game_id, game_date, start_utc, game_type, away_abbrev, home_abbrev
        FROM upcoming_games ORDER BY start_utc, game_id""")
    # career numbers vs each opponent, from loaded games
    vs = {}
    for pid, opp, gp, g, a, p in con.execute("""
            SELECT player_id, opp_abbrev, count(*), sum(goals), sum(assists), sum(points)
            FROM skater_games GROUP BY 1, 2""").fetchall():
        vs[(pid, opp)] = {"gp": gp, "g": g, "a": a, "p": p}
    for pid, opp, gp, sv, sa in con.execute("""
            SELECT player_id, opp_abbrev, count(*), sum(saves), sum(shots_against)
            FROM goalie_games GROUP BY 1, 2""").fetchall():
        vs[(pid, opp)] = {"gp": gp, "svpct": round(sv / sa, 3) if sa else None}
    by_team: dict = defaultdict(list)
    for pid, info in current.items():
        by_team[info["team"]].append(pid)
    revenge = []
    for gid, gdate, start, gtype, away, home in games["rows"]:
        for team, opp in ((away, home), (home, away)):
            for pid in by_team.get(team, []):
                f = former.get((pid, opp))
                if not f or f["gp"] < REVENGE_MIN_GP:
                    continue
                info = current[pid]
                revenge.append({"game_id": gid, "date": gdate, "start_utc": start, "player_id": pid,
                                "name": info["name"], "pos": info["pos"], "team": team, "opp": opp,
                                "is_home": team == home, "gp_with": f["gp"],
                                "last_season_with": f["last_season"], "vs": vs.get((pid, opp))})
    revenge.sort(key=lambda r: (r["start_utc"] or "", -r["gp_with"]))
    doc = {"games": games, "revenge": revenge, "min_gp": REVENGE_MIN_GP}
    write(f"{out}/upcoming.json", doc)
    # Situational edges (road, back-to-backs, trips, day of week, streaks, matchups this week)
    week = [{"game_id": gid, "date": str(gdate)[:10], "away": away, "home": home}
            for gid, gdate, start, gtype, away, home in games["rows"]
            if str(gdate)[:10] <= (dt.date.today() + dt.timedelta(days=7)).isoformat()]
    write(f"{out}/situational.json", trends.situational(con, current, week, next_game_context(con)))
    # Schedule breaks (3+ days off): who is on one now, what's coming, and how teams come out of them
    sched = [{"game_id": gid, "date": str(gdate)[:10], "away": away, "home": home}
             for gid, gdate, start, gtype, away, home in games["rows"] if gtype == "R"]
    season = con.execute("SELECT max(season) FROM games").fetchone()[0]
    form = trends.team_form(con, season).get("teams", {}) if season else {}
    brk = trends.team_breaks(con, sched, form)
    hist = brk.pop("history", [])
    write(f"{out}/breaks.json", brk)
    by_team = defaultdict(list)
    for b in hist:
        by_team[b["team"]].append(b)
    for team, rows in by_team.items():
        write(f"{out}/breaks/{team}.json", rows)
    return doc


# ------------------------------------------------------------------ Edge, lines, goalies, betting lines
EDGE_SK = ["gp", "speed", "speed_pct", "bursts20", "bursts20_pct", "shot", "shot_pct", "dist", "dist_pct", "dist_gp",
           "dist_max", "dist_max_pct", "oz", "oz_pct", "oz_ev", "oz_ev_pct", "nz", "dz", "dz_pct",
           "sog_all", "sog_all_pct", "sog_high", "sog_high_pct", "g_high", "g_high_pct", "shpct_high", "shpct_high_pct",
           "sog_mid", "g_mid", "sog_long", "g_long", "shpct_all", "shpct_all_pct"]
EDGE_GK = ["gp", "w", "l", "otl", "gaa", "gaa_pct", "g900", "g900_pct", "gd60", "gd60_pct", "support", "support_pct",
           "sv_all", "sv_all_pct", "sv_high", "sv_high_pct", "sv_mid", "sv_mid_pct", "sv_long", "sv_long_pct",
           "saves_high", "ga_high"]


def _who(con) -> dict:
    """player_id -> name / position / team / season line for this season (for matching and labels)."""
    season = con.execute("SELECT max(season) FROM games WHERE game_type = 'R'").fetchone()[0]
    out = {}
    for pid, name, pos, team, gp, g, a, p, toi, ppp in con.execute("""
            SELECT s.player_id, coalesce(any_value(pl.full_name), arg_max(s.name, s.game_date)),
                   coalesce(any_value(pl.position), mode(s.position)), arg_max(s.team_abbrev, s.game_date),
                   count(*), sum(goals), sum(assists), sum(points), avg(toi_sec), sum(ppp)
            FROM v_skater_games s LEFT JOIN players pl USING (player_id)
            WHERE s.season = ? AND s.game_type = 'R' GROUP BY s.player_id""", [season]).fetchall():
        out[pid] = {"id": pid, "name": name, "pos": pos, "team": team, "gp": gp, "g": g, "a": a, "p": p,
                    "toi": _clean(toi), "ppp": ppp}
    for pid, name, team, gp, gs, w, l, o, sv, sa in con.execute("""
            SELECT g.player_id, coalesce(any_value(pl.full_name), arg_max(g.name, g.game_date)),
                   arg_max(g.team_abbrev, g.game_date), count(*), count(*) FILTER (started),
                   count(*) FILTER (decision = 'W'), count(*) FILTER (decision = 'L'),
                   count(*) FILTER (decision IN ('O','OT','OTL')), sum(saves), sum(shots_against)
            FROM goalie_games g LEFT JOIN players pl USING (player_id)
            WHERE g.season = ? AND g.game_type = 'R' GROUP BY g.player_id""", [season]).fetchall():
        out[pid] = {"id": pid, "name": name, "pos": "G", "team": team, "gp": gp, "gs": gs, "w": w, "l": l, "otl": o,
                    "svpct": round(sv / sa, 3) if sa else None}
    return out


def _matcher(who: dict):
    from .external import norm
    by_team_name, by_team_last = {}, defaultdict(list)
    for pid, w in who.items():
        n = norm(w["name"] or "")
        by_team_name[(w["team"], n)] = pid
        if n:
            by_team_last[(w["team"], n.split()[-1])].append(pid)
    all_name = defaultdict(list)
    for (team, n), pid in by_team_name.items():
        all_name[n].append(pid)

    def match(name: str, team: str | None):
        n = norm(name or "")
        if (team, n) in by_team_name:
            return by_team_name[(team, n)]
        if len(all_name.get(n, [])) == 1:            # traded / name on another team's file
            return all_name[n][0]
        cands = by_team_last.get((team, n.split()[-1] if n else ""), [])
        return cands[0] if len(cands) == 1 else None
    return match


def export_extras(con, out: str, form_by_player: dict | None = None) -> None:
    from . import edge as edge_mod
    form_by_player = form_by_player or {}
    # --- Edge: compact leaderboard + one file per player for detail
    e = edge_mod.export_rows(con)
    who = _who(con)
    def lb(rows, cols):
        keep = [[int(k), who.get(int(k), {}).get("name"), who.get(int(k), {}).get("team"), who.get(int(k), {}).get("pos")]
                + [_clean(r.get(c)) for c in cols] for k, r in rows.items()]
        return {"cols": ["id", "name", "team", "pos"] + cols, "rows": keep}
    write(f"{out}/edge/summary.json", {"season": e["season"], "fetched_at": e["fetched_at"],
                                       "skaters": lb(e["skaters"], EDGE_SK), "goalies": lb(e["goalies"], EDGE_GK),
                                       "teams": e["teams"]})
    for k, r in {**e["skaters"], **e["goalies"]}.items():
        write(f"{out}/edge/p/{k}.json", {"season": e["season"], "kind": "goalie" if k in e["goalies"] else "skater", **r})

    match = _matcher(who)
    # --- projected lines (Daily Faceoff) with each player's season line attached
    lines = {}
    for team, at, data in con.execute("SELECT team, fetched_at, data FROM lineups").fetchall():
        d = json.loads(data)
        for u in d["units"]:
            for p in u["players"]:
                pid = match(p["name"], team)
                if pid:
                    p["id"] = pid
                    p["s"] = who[pid]
                    if str(pid) in form_by_player:
                        p["form"] = form_by_player[str(pid)]
        d["fetched_at"] = str(at)[:19]
        lines[team] = d
    write(f"{out}/lines.json", lines)

    # --- tonight's games: betting lines + matchup sheet (Hockey Forecast), starting goalies (Daily Faceoff)
    today = con.execute("SELECT (now() AT TIME ZONE 'America/New_York')::DATE").fetchone()[0]
    up = {(str(d)[:10], a, h): gid for gid, d, a, h in con.execute(
        "SELECT game_id, game_date, away_abbrev, home_abbrev FROM upcoming_games").fetchall()}
    games = []
    for gd, a, h, at, data in con.execute("""SELECT game_date, away, home, fetched_at, data FROM pregame
                                              WHERE game_date >= ? ORDER BY game_date""", [today]).fetchall():
        d = json.loads(data)
        d["fetched_at"] = str(at)[:19]
        d["game_id"] = up.get((str(gd)[:10], a, h))
        games.append(d)
    goalies = []
    for gd, team, opp, home, g, st, note, at in con.execute("""SELECT game_date, team, opp, is_home, goalie, status, note, fetched_at
                                                               FROM starting_goalies WHERE game_date >= ? ORDER BY game_date""", [today]).fetchall():
        pid = match(g, team)
        goalies.append({"date": str(gd)[:10], "team": team, "opp": opp, "is_home": home, "goalie": g, "status": st,
                        "note": note, "id": pid, "s": who.get(pid), "fetched_at": str(at)[:19]})
    write(f"{out}/pregame.json", {"today": str(today), "games": games, "goalies": goalies})


GAMELOG_N = 10
GL_SK_COLS = ["game_id", "game_date", "opp_abbrev", "is_home", "team_result", "team_gf", "team_ga",
              "goals", "assists", "points", "sog", "plus_minus", "ppp", "hits", "blocks", "pim", "toi_sec"]
GL_G_COLS = ["game_id", "game_date", "opp_abbrev", "is_home", "started", "decision", "shots_against",
             "saves", "goals_against", "toi_sec", "team_result"]


def export_gamelogs(out: str, season: int, current: dict, sk_cols: list, by_player: dict,
                    g_cols: list, by_goalie: dict, n: int = GAMELOG_N) -> None:
    """gamelogs/{TEAM}.json: each current player's last n games this season, season line and
    career line vs every opponent. Small enough to load two per game preview."""
    si, gi = {c: i for i, c in enumerate(sk_cols)}, {c: i for i, c in enumerate(g_cols)}
    teams: dict = defaultdict(lambda: {"skaters": [], "goalies": []})
    for pid, info in current.items():
        team = info["team"]
        if pid in by_player:
            rows = by_player[pid]
            cur = [r for r in rows if r[si["season"]] == season]
            if cur:
                reg = [r for r in cur if r[si["game_type"]] == "R"]
                tot = lambda k: sum(r[si[k]] or 0 for r in reg)
                vs: dict = defaultdict(lambda: [0, 0, 0, 0])
                for r in rows:
                    v = vs[r[si["opp_abbrev"]]]
                    v[0] += 1; v[1] += r[si["goals"]] or 0; v[2] += r[si["assists"]] or 0; v[3] += r[si["points"]] or 0
                teams[team]["skaters"].append({
                    "id": pid, "name": info["name"], "pos": info["pos"],
                    "season": {"gp": len(reg), "g": tot("goals"), "a": tot("assists"), "p": tot("points"),
                               "sog": tot("sog"), "ppp": tot("ppp"), "toi": tot("toi_sec")},
                    "log": [[r[si[c]] for c in GL_SK_COLS] for r in cur[-n:]],
                    "vs": dict(vs)})
        if pid in by_goalie:
            rows = by_goalie[pid]
            cur = [r for r in rows if r[gi["season"]] == season]
            if cur:
                reg = [r for r in cur if r[gi["game_type"]] == "R"]
                tot = lambda k: sum(r[gi[k]] or 0 for r in reg)
                dec = lambda *d: sum(1 for r in reg if r[gi["decision"]] in d)
                vs = defaultdict(lambda: [0, 0, 0])
                for r in rows:
                    v = vs[r[gi["opp_abbrev"]]]
                    v[0] += 1; v[1] += r[gi["saves"]] or 0; v[2] += r[gi["shots_against"]] or 0
                teams[team]["goalies"].append({
                    "id": pid, "name": info["name"], "pos": "G",
                    "season": {"gp": len(reg), "gs": sum(1 for r in reg if r[gi["started"]]),
                               "w": dec("W"), "l": dec("L"), "otl": dec("O", "OT", "OTL"),
                               "sv": tot("saves"), "sa": tot("shots_against"),
                               "so": sum(1 for r in reg if r[gi["started"]] and r[gi["goals_against"]] == 0
                                         and r[gi["decision"]] == "W")},
                    "log": [[r[gi[c]] for c in GL_G_COLS] for r in cur[-n:]],
                    "vs": dict(vs)})
    for team, d in teams.items():
        write(f"{out}/gamelogs/{team}.json", {"team": team, "season": season, "n": n,
                                              "sk_cols": GL_SK_COLS, "g_cols": GL_G_COLS, **d})


def export(con, out: str) -> dict:
    seasons = [r[0] for r in con.execute("SELECT DISTINCT season FROM games ORDER BY season").fetchall()]
    counts = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
              for t in ("games", "skater_games", "goalie_games", "players")}
    last_game = con.execute("SELECT max(game_date) FROM games").fetchone()[0]

    # --- teams
    team_rows = con.execute("""
        SELECT a.abbrev, t.name, t.common_name, t.conference, t.division,
               a.abbrev IN (SELECT abbrev FROM teams) AS current
        FROM (SELECT DISTINCT team_abbrev AS abbrev FROM team_games) a
        LEFT JOIN teams t USING (abbrev) ORDER BY a.abbrev""").fetchall()
    write(f"{out}/teams.json", [dict(zip(
        ["abbrev", "name", "common_name", "conference", "division", "current"], r)) for r in team_rows])

    # --- player index
    idx = table(con, """
        WITH all_games AS (
            SELECT player_id, season, team_abbrev, game_date, name, position FROM skater_games
            UNION ALL
            SELECT player_id, season, team_abbrev, game_date, name, 'G' FROM goalie_games)
        SELECT a.player_id AS id, coalesce(any_value(p.full_name), arg_max(a.name, a.game_date)) AS name,
               coalesce(any_value(p.position), mode(a.position)) AS pos,
               arg_max(a.team_abbrev, a.game_date) AS team,
               list(DISTINCT a.season ORDER BY a.season) AS seasons,
               count(*) AS gp, max(a.game_date) AS last_game
        FROM all_games a LEFT JOIN players p USING (player_id)
        GROUP BY a.player_id ORDER BY name""")
    write(f"{out}/players.json", idx)

    # --- per player files
    bios = {r[0]: r for r in con.execute(
        "SELECT player_id, full_name, position, shoots, birth_date, birth_country, height_in, "
        "weight_lb, sweater, current_team, is_active FROM players").fetchall()}
    bio_cols = ["id", "name", "pos", "shoots", "birth_date", "birth_country", "height_in",
                "weight_lb", "sweater", "current_team", "is_active"]

    sk = table(con, f"SELECT player_id, {SKATER_COLS} FROM v_skater_games ORDER BY player_id, game_date, game_id")
    by_player: dict[int, list] = defaultdict(list)
    for r in sk["rows"]:
        by_player[r[0]].append(r[1:])
    gk = table(con, f"SELECT player_id, {GOALIE_COLS} FROM v_goalie_games ORDER BY player_id, game_date, game_id")
    by_goalie: dict[int, list] = defaultdict(list)
    for r in gk["rows"]:
        by_goalie[r[0]].append(r[1:])

    # Who is on which team right now (last game in the latest season, within 30 days)
    current = {}
    for pid, team, name, pos in con.execute("""
            WITH g AS (
                SELECT player_id, team_abbrev, game_date, name, position, season FROM skater_games
                UNION ALL SELECT player_id, team_abbrev, game_date, name, 'G', season FROM goalie_games)
            SELECT g.player_id, arg_max(g.team_abbrev, g.game_date),
                   coalesce(any_value(p.full_name), arg_max(g.name, g.game_date)),
                   coalesce(any_value(p.position), mode(g.position))
            FROM g LEFT JOIN players p USING (player_id)
            WHERE g.season = (SELECT max(season) FROM games)
            GROUP BY g.player_id
            HAVING max(g.game_date) >= (SELECT max(game_date) FROM games) - INTERVAL 30 DAY""").fetchall():
        current[pid] = {"team": team, "name": name, "pos": pos}
    former = former_team_gp(con)
    former_by_player = defaultdict(list)
    for (pid, abbr), f in former.items():
        if f["gp"] >= REVENGE_MIN_GP:
            former_by_player[pid].append({"team": abbr, "gp": f["gp"], "last_season": f["last_season"]})

    for pid, row in [(r[0], r) for r in idx["rows"]]:
        bio = dict(zip(bio_cols, [_clean(v) for v in bios[pid]])) if pid in bios else \
            {"id": pid, "name": row[1], "pos": row[2], "current_team": row[3]}
        doc = {"bio": bio}
        cur_team = current.get(pid, {}).get("team")
        if cur_team:
            doc["bio"]["current_team"] = cur_team
        doc["former_teams"] = sorted([f for f in former_by_player.get(pid, []) if f["team"] != cur_team],
                                     key=lambda f: -f["gp"])
        if pid in by_player:
            doc["skater"] = {"cols": sk["cols"][1:], "rows": by_player[pid]}
        if pid in by_goalie:
            doc["goalie"] = {"cols": gk["cols"][1:], "rows": by_goalie[pid]}
        write(f"{out}/players/{pid}.json", doc)

    # --- recent game logs for every current roster player, one small file per team (game previews)
    if seasons:
        export_gamelogs(out, seasons[-1], current, sk["cols"][1:], by_player, gk["cols"][1:], by_goalie)

    # --- per team files
    for (abbrev, *_rest) in team_rows:
        doc = {
            "games": table(con, f"SELECT {TEAM_COLS} FROM v_team_games WHERE team_abbrev = ? "
                                "ORDER BY game_date, game_id", [abbrev]),
            "skaters": table(con, f"""
                SELECT s.player_id AS id, coalesce(any_value(p.full_name), any_value(s.name)) AS name,
                       coalesce(any_value(p.position), mode(s.position)) AS pos, season, game_type,
                       count(*) AS gp, sum(goals) AS g, sum(assists) AS a, sum(points) AS p,
                       sum(sog) AS sog, sum(ppp) AS ppp, sum(plus_minus) AS pm, sum(hits) AS hits,
                       sum(blocks) AS blk, sum(toi_sec) AS toi
                FROM v_skater_games s LEFT JOIN players p USING (player_id)
                WHERE team_abbrev = ? GROUP BY s.player_id, season, game_type ORDER BY p DESC""", [abbrev]),
            "goalies": table(con, f"""
                SELECT g.player_id AS id, coalesce(any_value(p.full_name), any_value(g.name)) AS name,
                       season, game_type, count(*) AS gp, count(*) FILTER (started) AS gs,
                       count(*) FILTER (decision = 'W') AS w, count(*) FILTER (decision = 'L') AS l,
                       count(*) FILTER (decision IN ('O','OT','OTL')) AS otl,
                       sum(shots_against) AS sa, sum(saves) AS sv, sum(goals_against) AS ga,
                       sum(toi_sec) AS toi
                FROM v_goalie_games g LEFT JOIN players p USING (player_id)
                WHERE team_abbrev = ? GROUP BY g.player_id, season, game_type ORDER BY gp DESC""", [abbrev]),
        }
        write(f"{out}/teams/{abbrev}.json", doc)

    # --- league-wide season files (screener, percentiles, standings)
    for season in seasons:
        write(f"{out}/league/{season}.json", {
            "skaters": table(con, SKATER_AGG, [season]),
            "goalies": table(con, GOALIE_AGG, [season]),
            "teams": table(con, TEAM_AGG, [season]),
            "form": trends.season_form(con, season),
        })
        write(f"{out}/games/{season}.json", table(con, """
            SELECT game_id, game_date, game_type, away_abbrev, away_score, home_abbrev, home_score,
                   last_period_type, away_sog, home_sog, venue
            FROM games WHERE season = ? ORDER BY game_date DESC, game_id DESC""", [season]))

    # --- per-game box scores
    tg = con.execute(f"SELECT game_id, team_abbrev, {TEAM_COLS} FROM v_team_games").fetchall()
    tg_cols = ["team_abbrev"] + [c.strip() for c in TEAM_COLS.replace("\n", " ").split(",")]
    by_game_team = defaultdict(list)
    for r in tg:
        by_game_team[r[0]].append(dict(zip(tg_cols, [_clean(v) for v in r[1:]])))
    sk_box = con.execute("""
        SELECT s.game_id, s.player_id, coalesce(p.full_name, s.name), s.team_abbrev, s.position,
               s.goals, s.assists, s.points, s.plus_minus, s.pim, s.sog, s.hits, s.blocks,
               s.toi_sec, s.ppp, s.faceoff_pct
        FROM v_skater_games s LEFT JOIN players p USING (player_id)
        ORDER BY s.game_id, s.team_abbrev, s.points DESC, s.toi_sec DESC""").fetchall()
    sk_box_cols = ["id", "name", "team", "pos", "g", "a", "p", "pm", "pim", "sog", "hits", "blk",
                   "toi", "ppp", "fo"]
    gk_box = con.execute("""
        SELECT g.game_id, g.player_id, coalesce(p.full_name, g.name), g.team_abbrev, g.decision,
               g.shots_against, g.saves, g.goals_against, g.toi_sec, g.started
        FROM goalie_games g LEFT JOIN players p USING (player_id)
        ORDER BY g.game_id, g.team_abbrev, g.toi_sec DESC""").fetchall()
    gk_box_cols = ["id", "name", "team", "dec", "sa", "sv", "ga", "toi", "started"]
    box_sk, box_gk = defaultdict(list), defaultdict(list)
    for r in sk_box:
        box_sk[r[0]].append([_clean(v) for v in r[1:]])
    for r in gk_box:
        box_gk[r[0]].append([_clean(v) for v in r[1:]])
    for (gid, season, gtype, gdate, venue, home, away, hs, as_, lpt) in con.execute(
            "SELECT game_id, season, game_type, game_date, venue, home_abbrev, away_abbrev, "
            "home_score, away_score, last_period_type FROM games").fetchall():
        write(f"{out}/box/{gid}.json", {
            "game": {"id": gid, "season": season, "type": gtype, "date": _clean(gdate),
                     "venue": venue, "home": home, "away": away, "home_score": hs,
                     "away_score": as_, "ended_in": lpt},
            "teams": by_game_team.get(gid, []),
            "skaters": {"cols": sk_box_cols, "rows": box_sk.get(gid, [])},
            "goalies": {"cols": gk_box_cols, "rows": box_gk.get(gid, [])},
        })

    export_upcoming(con, out, former, current)
    try:
        form = trends.season_form(con, seasons[-1]) if seasons else {}
        fb = {**{k: v.get("status") for k, v in form.get("skaters", {}).items()},
              **{k: v.get("status") for k, v in form.get("goalies", {}).items()}}
        export_extras(con, out, fb)
    except Exception as e:  # outside sources must never break the main site
        log.warning("extras export failed: %s", e)

    meta = {"updated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "last_game": _clean(last_game), "seasons": seasons,
            "current_season": seasons[-1] if seasons else None, "counts": counts}
    write(f"{out}/meta.json", meta)
    return meta


def main(argv=None):
    ap = argparse.ArgumentParser(prog="nhl.export")
    ap.add_argument("--db", default=None)
    ap.add_argument("--out", default="_site/data")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    con = db.connect(args.db)
    meta = export(con, args.out)
    log.info("exported: %s", meta)


if __name__ == "__main__":
    main()
