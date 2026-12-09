"""Hot / cold form detection.

For every skater, goalie and team, compare the most recent games with what
we'd *expect* from them, and flag only gaps too big to be ordinary noise.

Expected rate = games earlier this season, blended with last season's rate
(or the league average for the position) so a 6-game sample doesn't swing
wildly. "Too big to be noise" = a z-score: how many standard deviations the
recent total sits from expectation (Poisson for counts such as points and
shots, binomial for save %).

Status from the combined score:
    >= +1.8  hot        >= +0.9  warming        between  steady
    <= -0.9  cooling    <= -1.8  cold
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date as dt_date
from statistics import NormalDist

import pandas as pd

HOT, WARM, COOL, COLD = 1.8, 0.9, -0.9, -1.8
K_GAMES = 15          # prior weight, in games, for skater/team baselines
K_PREV = 20           # weight, in games, of the league position average blended into last season's rate
HOT_FLOOR = 0.75      # hot/warming needs recent points/GP >= 75% of the position average
K_SHOTS = 400         # prior weight, in shots faced, for goalie save %


def status_of(score: float) -> str:
    if score >= HOT:
        return "hot"
    if score >= WARM:
        return "warming"
    if score <= COLD:
        return "cold"
    if score <= COOL:
        return "cooling"
    return "steady"


_N = NormalDist()


def _pois_cdf(k: int, lam: float) -> float:
    if k < 0:
        return 0.0
    term = total = math.exp(-lam)
    for i in range(1, int(k) + 1):
        term *= lam / i
        total += term
    return min(1.0, total)


def _z_pois(obs: float, exp: float) -> float:
    """Exact Poisson surprise, expressed as a normal z-score (mid-p), so hot and
    cold are judged on equal footing even for low scorers."""
    lam = max(exp, 0.05)
    k = int(round(obs))
    below = _pois_cdf(k - 1, lam)
    at = _pois_cdf(k, lam) - below
    p = min(max(below + 0.5 * at, 1e-6), 1 - 1e-6)   # P(X < obs) + half of P(X = obs)
    return _N.inv_cdf(p)


def _streak(flags) -> int:
    """Length of the run of True values at the end of a sequence."""
    n = 0
    for f in reversed(list(flags)):
        if not f:
            break
        n += 1
    return n


def _toi(sec: float) -> str:
    sec = abs(int(round(sec)))
    return f"{sec // 60}:{sec % 60:02d}"


def _r(x, d=3):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else round(float(x), d)


def _prev_season(season: int) -> int:
    y = season // 10000
    return (y - 1) * 10000 + y


# ---------------------------------------------------------------- skaters
def skater_form(con, season: int) -> dict:
    g = con.execute("""
        SELECT player_id, game_id, game_date, position, goals, assists, points, sog, toi_sec, ppp
        FROM v_skater_games WHERE season = ? ORDER BY player_id, game_date, game_id""", [season]).df()
    if g.empty:
        return {}
    as_of = g["game_date"].max()
    prev = con.execute("""
        SELECT player_id, count(*) gp, sum(points) p, sum(sog) sog, sum(goals) g, avg(toi_sec) toi
        FROM skater_games WHERE season = ? AND game_type = 'R' GROUP BY 1""",
                       [_prev_season(season)]).df().set_index("player_id")
    career = con.execute("SELECT player_id, sum(goals) g, sum(sog) sog FROM skater_games GROUP BY 1") \
        .df().set_index("player_id")
    g["grp"] = g["position"].map(lambda p: "D" if p == "D" else "F")
    lg = g.groupby("grp").agg(p=("points", "mean"), sog=("sog", "mean"), toi=("toi_sec", "mean"))
    lg_sh = g["goals"].sum() / max(1, g["sog"].sum())

    out = {}
    for pid, d in g.groupby("player_id", sort=False):
        n = len(d)
        if n < 8:
            continue
        grp = d["grp"].iloc[-1]
        w = min(10, n)
        recent, prior, last5 = d.iloc[-w:], d.iloc[:-w], d.iloc[-5:]

        def prior_rate(prev_col, lg_val):
            """Last season's per-game rate, blended with the league average for his
            position (weighted by games played), so one small or unusual season
            can't pin the expectation near zero."""
            if pid not in prev.index:
                return lg_val
            gp = prev.at[pid, "gp"]
            total = prev.at[pid, prev_col] * (1 if prev_col != "toi" else gp)
            return (total + K_PREV * lg_val) / (gp + K_PREV)

        def base(col, prev_col, lg_val):
            return (prior[col].sum() + K_GAMES * prior_rate(prev_col, lg_val)) / (len(prior) + K_GAMES)

        bp = base("points", "p", lg.at[grp, "p"])
        bs = base("sog", "sog", lg.at[grp, "sog"])
        bt = base("toi_sec", "toi", lg.at[grp, "toi"])

        p10, p5 = recent["points"].sum(), last5["points"].sum()
        z10, z5 = _z_pois(p10, bp * w), _z_pois(p5, bp * len(last5))
        score = 0.6 * z10 + 0.4 * z5
        if bp * w < 2.5 and score < 0:   # a low scorer can't be "cold" on points
            score = max(score, -0.85)

        s10, g10 = recent["sog"].sum(), recent["goals"].sum()
        zs = _z_pois(s10, bs * w)
        toi10 = recent["toi_sec"].mean()
        dtoi = toi10 - bt
        cg, cs = (career.at[pid, "g"], career.at[pid, "sog"]) if pid in career.index else (0, 0)
        car_sh = (cg + 100 * lg_sh) / (cs + 100)     # shrink career shooting % toward league
        sh10 = g10 / s10 if s10 >= 10 else None

        pts = d["points"].tolist()
        pt_streak = _streak([x > 0 for x in pts])
        g_streak = _streak([x > 0 for x in d["goals"]])
        dry = _streak([x == 0 for x in pts])

        st = status_of(score)
        reasons, flags = [], []
        reasons.append(f"{int(p10)} pts in last {w} ({p10 / w:.2f}/GP) vs {bp:.2f}/GP expected")
        floor = HOT_FLOOR * lg.at[grp, "p"]
        if st in ("hot", "warming") and p10 / w < floor:
            # Up on his own usual, but not producing enough to call it hot.
            reasons.append(f"Up from his usual, but {p10 / w:.2f} pts/GP is below the "
                           f"{'defenseman' if grp == 'D' else 'forward'} average ({lg.at[grp, 'p']:.2f})")
            st, score = "steady", min(score, WARM - 0.01)
        if pt_streak >= 3:
            reasons.append(f"{pt_streak}-game point streak")
        if g_streak >= 3:
            reasons.append(f"{g_streak}-game goal streak")
        if dry >= 5:
            reasons.append(f"{dry} straight games without a point")
        if abs(zs) >= 1.5:
            reasons.append(f"Shots {'up' if zs > 0 else 'down'}: {s10 / w:.1f}/GP last {w} vs {bs:.1f}/GP expected")
        if dtoi >= 90:
            reasons.append(f"Ice time up {_toi(dtoi)}/game ({_toi(toi10)} last {w}) — bigger role")
            flags.append("role_up")
        elif dtoi <= -90:
            reasons.append(f"Ice time down {_toi(dtoi)}/game ({_toi(toi10)} last {w}) — smaller role")
            flags.append("role_down")
        if sh10 is not None and g10 >= 4 and sh10 - car_sh >= 0.10:
            reasons.append(f"Shooting {sh10:.0%} last {w} vs {car_sh:.0%} career — likely to cool off")
            flags.append("regression_risk")
        if st in ("cold", "cooling") and zs > -0.5 and sh10 is not None and sh10 < car_sh - 0.04:
            reasons.append(f"Shots are still coming; finishing {sh10:.0%} vs {car_sh:.0%} career — due to heat up")
            flags.append("buy_low")

        out[int(pid)] = {
            "status": st, "score": _r(score, 2), "window": w, "reasons": reasons, "flags": flags,
            "p_recent": int(p10), "p_exp": _r(bp * w, 1), "sog_z": _r(zs, 2),
            "toi_delta": _r(dtoi, 0), "pt_streak": pt_streak, "g_streak": g_streak, "dry": dry,
            "last_game": str(d["game_date"].iloc[-1])[:10],
        }
    return {"as_of": str(as_of)[:10], "players": out}


# ---------------------------------------------------------------- goalies
def goalie_form(con, season: int) -> dict:
    g = con.execute("""
        SELECT player_id, game_date, shots_against sa, saves sv, goals_against ga, started
        FROM goalie_games WHERE season = ? AND shots_against > 0
        ORDER BY player_id, game_date, game_id""", [season]).df()
    if g.empty:
        return {}
    lg_sv = g["sv"].sum() / max(1, g["sa"].sum())
    prev = con.execute("SELECT player_id, sum(saves) sv, sum(shots_against) sa FROM goalie_games "
                       "WHERE season = ? GROUP BY 1", [_prev_season(season)]).df().set_index("player_id")
    out = {}
    for pid, d in g.groupby("player_id", sort=False):
        if len(d) < 5:
            continue
        pv = lg_sv
        if pid in prev.index and prev.at[pid, "sa"] >= 500:
            pv = prev.at[pid, "sv"] / prev.at[pid, "sa"]

        def z_for(k):
            rec, pri = d.iloc[-k:], d.iloc[:-k]
            b = (pri["sv"].sum() + K_SHOTS * pv) / (pri["sa"].sum() + K_SHOTS)
            sa, sv = rec["sa"].sum(), rec["sv"].sum()
            return (sv - sa * b) / math.sqrt(max(1.0, sa * b * (1 - b))), b, sv / sa, rec

        z5, b5, sv5, rec5 = z_for(min(5, len(d)))
        z10, _, sv10, _ = z_for(min(10, len(d)))
        score = 0.6 * z5 + 0.4 * z10
        qs = [(r.sv / r.sa) >= 0.9 for r in d.itertuples()]
        qs_streak, bad = _streak(qs), _streak([r.ga >= 4 for r in d.itertuples()])
        reasons = [f"{sv5:.3f} save % last {len(rec5)} games vs {b5:.3f} expected".replace("0.", ".")]
        if qs_streak >= 3:
            reasons.append(f"{qs_streak} straight quality starts (.900+)")
        if bad >= 2:
            reasons.append(f"Allowed 4+ goals in {bad} straight")
        reasons.append(f"{rec5['ga'].sum()} goals on {rec5['sa'].sum()} shots last {len(rec5)}")
        out[int(pid)] = {"status": status_of(score), "score": _r(score, 2), "reasons": reasons, "flags": [],
                         "sv_recent": _r(sv5), "sv_exp": _r(b5), "qs_streak": qs_streak,
                         "last_game": str(d["game_date"].iloc[-1])[:10]}
    return {"as_of": str(g["game_date"].max())[:10], "players": out}


# ---------------------------------------------------------------- teams
def team_form(con, season: int) -> dict:
    g = con.execute("""
        SELECT team_abbrev, game_date, result, gf, ga, sog_for sf, sog_against sa, pp_goals, pp_opps
        FROM team_games WHERE season = ? ORDER BY team_abbrev, game_date, game_id""", [season]).df()
    if g.empty:
        return {}
    prev = con.execute("""SELECT team_abbrev, avg(CASE result WHEN 'W' THEN 1 WHEN 'OTL' THEN .5 ELSE 0 END) p,
                          avg(gf - ga) gd FROM team_games WHERE season = ? AND game_type = 'R' GROUP BY 1""",
                       [_prev_season(season)]).df().set_index("team_abbrev")
    g["pf"] = g["result"].map({"W": 1.0, "OTL": 0.5, "L": 0.0})
    out = {}
    for team, d in g.groupby("team_abbrev", sort=False):
        n = len(d)
        if n < 8:
            continue
        w = min(10, n)
        rec, pri = d.iloc[-w:], d.iloc[:-w]
        pp_prev = prev.at[team, "p"] if team in prev.index else 0.5
        gd_prev = prev.at[team, "gd"] if team in prev.index else 0.0
        bp = (pri["pf"].sum() + K_GAMES * pp_prev) / (len(pri) + K_GAMES)
        bgd = ((pri["gf"] - pri["ga"]).sum() + K_GAMES * gd_prev) / (len(pri) + K_GAMES)
        p10 = rec["pf"].mean()
        z_p = (p10 - bp) / math.sqrt(max(0.05, bp * (1 - bp)) / w)
        gd10 = (rec["gf"] - rec["ga"]).sum()
        z_gd = (gd10 - bgd * w) / (2.4 * math.sqrt(w))
        score = 0.5 * z_p + 0.5 * z_gd
        wins = d["result"].tolist()
        win_streak = _streak([r == "W" for r in wins])
        skid = _streak([r != "W" for r in wins])
        w_, l_, o_ = (rec["result"] == "W").sum(), (rec["result"] == "L").sum(), (rec["result"] == "OTL").sum()
        reasons = [f"{w_}-{l_}-{o_} last {w} ({p10:.3f} points %) vs {bp:.3f} expected".replace("0.", ".")]
        if win_streak >= 3:
            reasons.append(f"{win_streak}-game win streak")
        if skid >= 3:
            reasons.append(f"{skid} straight without a win")
        reasons.append(f"Goal diff {gd10:+d} last {w} ({rec['gf'].mean():.1f} for, {rec['ga'].mean():.1f} against per game)")
        flags = []
        sf, sa = rec["sf"].sum(), rec["sa"].sum()
        if sf and sa:
            pdo = rec["gf"].sum() / sf + 1 - rec["ga"].sum() / sa
            share = sf / (sf + sa)
            if pdo >= 1.03 and share < 0.5:
                reasons.append(f"Winning on finishing/goaltending (PDO {pdo * 1000:.0f}) while outshot ({share:.0%} of shots) — may not last")
                flags.append("regression_risk")
            elif pdo <= 0.97 and share > 0.5:
                reasons.append(f"Outshooting opponents ({share:.0%} of shots) but bounces aren't going their way (PDO {pdo * 1000:.0f}) — due to turn")
                flags.append("buy_low")
        ppo = rec["pp_opps"].sum()
        if ppo and ppo >= 15:
            pp10 = rec["pp_goals"].sum() / ppo
            pp_all = d["pp_goals"].sum() / max(1, d["pp_opps"].sum())
            if abs(pp10 - pp_all) >= 0.08:
                reasons.append(f"Power play {pp10:.0%} last {w} vs {pp_all:.0%} season")
        out[team] = {"status": status_of(score), "score": _r(score, 2), "window": w, "reasons": reasons,
                     "flags": flags, "win_streak": win_streak, "skid": skid,
                     "last_game": str(d["game_date"].iloc[-1])[:10]}
    return {"as_of": str(g["game_date"].max())[:10], "teams": out}


def season_form(con, season: int) -> dict:
    sk, gk, tm = skater_form(con, season), goalie_form(con, season), team_form(con, season)
    return {"as_of": sk.get("as_of") or tm.get("as_of"),
            "skaters": {str(k): v for k, v in sk.get("players", {}).items()},
            "goalies": {str(k): v for k, v in gk.get("players", {}).items()},
            "teams": tm.get("teams", {})}


# ================================================================ situational edges
# Who is meaningfully better or worse in a given situation (road games, the 2nd night
# of a back-to-back, late in long road trips, a day of the week, vs this week's
# opponent), plus who is "streaky". Every row carries its sample size and a z-score
# so noise can be told apart from a real pattern.
DOW = ["Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays"]
STRONG = 2.5   # |z| at or above this = "strong"


def _adjust(z: float, tries: int) -> float:
    """Correct a z-score for picking the best of `tries` looks (Bonferroni)."""
    p = min(1.0, 2 * (1 - _N.cdf(abs(z))) * tries)
    if p >= 1.0:
        return 0.0
    return math.copysign(_N.inv_cdf(1 - p / 2), z)


def _signal(rows: list) -> dict:
    """How many strong patterns we found vs how many pure chance would produce."""
    n = len(rows)
    strong = sum(1 for r in rows if abs(r["z"]) >= STRONG)
    return {"n": n, "strong": strong, "expected": round(n * 2 * (1 - _N.cdf(STRONG)), 1)}


def _z_rate(a1, n1, a2, n2) -> float:
    """Difference of two per-game Poisson rates, as a z-score."""
    if n1 <= 0 or n2 <= 0:
        return 0.0
    pooled = (a1 + a2) / (n1 + n2)
    se = math.sqrt(max(pooled, 1e-9) * (1 / n1 + 1 / n2))
    return (a1 / n1 - a2 / n2) / se


def _z_prop(k1, n1, k2, n2) -> float:
    """Difference of two proportions, as a z-score."""
    if n1 <= 0 or n2 <= 0:
        return 0.0
    p = (k1 + k2) / (n1 + n2)
    if p <= 0 or p >= 1:
        return 0.0
    return (k1 / n1 - k2 / n2) / math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2))


def situational(con, current: dict, upcoming: list, next_ctx: dict | None = None, n_seasons: int = 3) -> dict:
    seasons = [r[0] for r in con.execute(
        "SELECT DISTINCT season FROM games WHERE game_type = 'R' ORDER BY season").fetchall()][-n_seasons:]
    if not seasons:
        return {}
    ph = ",".join(str(s) for s in seasons)
    sk = con.execute(f"""
        SELECT player_id, season, game_date, game_id, opp_abbrev, is_home, points, goals, b2b, trip_game
        FROM v_skater_games WHERE game_type = 'R' AND season IN ({ph})
        ORDER BY player_id, game_date, game_id""").df()
    sk["dow"] = pd.to_datetime(sk["game_date"]).dt.dayofweek
    skaters, streaks = [], []

    def row(pid, cat, label, a1, n1, a2, n2, unit="pgp", stat="points"):
        info = current[pid]
        r1, r2 = a1 / n1, a2 / n2
        z = _z_rate(a1, n1, a2, n2) if unit == "pgp" else _z_prop(a1, n1, a2, n2)
        return {"id": int(pid), "name": info["name"], "team": info["team"], "pos": info["pos"], "cat": cat,
                "label": label, "stat": stat, "unit": unit, "r1": _r(r1), "r2": _r(r2), "n1": int(n1), "n2": int(n2),
                "diff": _r(r1 - r2), "z": _r(z, 2)}

    for pid, d in sk.groupby("player_id", sort=False):
        if pid not in current or current[pid]["pos"] == "G" or len(d) < 40:
            continue
        pts, home = d["points"], d["is_home"].astype(bool)
        # road vs home
        if (~home).sum() >= 15 and home.sum() >= 15:
            skaters.append(row(pid, "road", "Road games", pts[~home].sum(), (~home).sum(), pts[home].sum(), home.sum()))
        # 2nd night of a back-to-back vs everything else
        b2 = d["b2b"] == "2nd"
        if b2.sum() >= 8:
            skaters.append(row(pid, "b2b", "2nd night of back-to-back", pts[b2].sum(), b2.sum(), pts[~b2].sum(), (~b2).sum()))
        # late in road trips (3rd game or later) vs early road games
        road = d[~home]
        late = road["trip_game"] >= 3
        if late.sum() >= 8 and (~late).sum() >= 15:
            skaters.append(row(pid, "trip", "Road trip game 3+", road["points"][late].sum(), late.sum(),
                               road["points"][~late].sum(), (~late).sum()))
        # strongest day-of-week effect (needs a bigger z to count: 7 days = 7 chances for noise)
        best, looks = None, 0
        for k in range(7):
            m = d["dow"] == k
            if m.sum() >= 10:
                looks += 1
                r = row(pid, "dow", DOW[k], pts[m].sum(), m.sum(), pts[~m].sum(), (~m).sum())
                if best is None or abs(r["z"]) > abs(best["z"]):
                    best = r
        if best:
            best["z_raw"], best["z"] = best["z"], _r(_adjust(best["z"], looks), 2)
            skaters.append(best)
        # streakiness: chance of a point right after a point game vs after a pointless game
        for stat, col in (("points", "points"), ("goals", "goals")):
            hit = d[col] > 0
            prev = d.groupby("season")[col].shift(1)
            after_hit, after_miss = hit[prev > 0], hit[prev == 0]
            if len(after_hit) >= 15 and len(after_miss) >= 15:
                r = row(pid, "streak", f"{'Point' if stat == 'points' else 'Goal'} after a {'point' if stat == 'points' else 'goal'} game",
                        after_hit.sum(), len(after_hit), after_miss.sum(), len(after_miss), unit="pct", stat=stat)
                streaks.append(r)

    # matchups this week: history vs the upcoming opponent (all loaded seasons)
    allg = con.execute("""SELECT player_id, opp_abbrev, count(*) n, sum(points) p FROM v_skater_games
                          WHERE game_type = 'R' GROUP BY 1, 2""").df()
    tot = allg.groupby("player_id")[["n", "p"]].sum()
    vs = {(r.player_id, r.opp_abbrev): (r.n, r.p) for r in allg.itertuples()}
    matchups = []
    for g in upcoming:
        for team, opp in ((g["away"], g["home"]), (g["home"], g["away"])):
            for pid, info in current.items():
                if info["team"] != team or info["pos"] == "G" or pid not in tot.index:
                    continue
                n1, p1 = vs.get((pid, opp), (0, 0))
                n_all, p_all = tot.at[pid, "n"], tot.at[pid, "p"]
                if n1 >= 5 and n_all - n1 >= 30:
                    r = row(pid, "matchup", f"vs {opp} ({g['date'][5:]})", p1, n1, p_all - p1, n_all - n1)
                    r.update(opp=opp, date=g["date"], game_id=g["game_id"])
                    matchups.append(r)

    # goalies: save % on the road and on the 2nd night of back-to-backs (starts only)
    gk = con.execute(f"""SELECT player_id, is_home, b2b, saves, shots_against FROM v_goalie_games
                         WHERE game_type = 'R' AND season IN ({ph}) AND started AND shots_against > 0""").df()
    goalies = []
    for pid, d in gk.groupby("player_id"):
        if pid not in current or len(d) < 25:
            continue
        for cat, label, m in (("road", "Road starts", ~d["is_home"].astype(bool)),
                              ("b2b", "2nd night of back-to-back", d["b2b"] == "2nd")):
            if m.sum() >= (10 if cat == "road" else 5) and (~m).sum() >= 10:
                r = row(pid, cat, label, d["saves"][m].sum(), d["shots_against"][m].sum(),
                        d["saves"][~m].sum(), d["shots_against"][~m].sum(), unit="pct", stat="svpct")
                r["n1"], r["n2"] = int(m.sum()), int((~m).sum())   # report starts, not shots
                goalies.append(r)

    # teams, current season: points % overall / home / road / B2B 2nd night / long trips
    tg = con.execute("""SELECT team_abbrev team, is_home, b2b, trip_game, result FROM v_team_games
                        WHERE game_type = 'R' AND season = (SELECT max(season) FROM games)""").df()
    tg["pts"] = tg["result"].map({"W": 2, "OTL": 1, "L": 0})
    teams = []
    for team, d in tg.groupby("team"):
        def pct(m):
            n = int(m.sum())
            return {"pct": _r(d["pts"][m].sum() / (2 * n)) if n else None, "n": n}
        home = d["is_home"].astype(bool)
        teams.append({"team": team, "all": pct(d["pts"] >= 0), "home": pct(home), "road": pct(~home),
                      "b2b2": pct(d["b2b"] == "2nd"), "trip3": pct(~home & (d["trip_game"] >= 3))})

    stacked = stack_edges(con, current, skaters, streaks, matchups, next_ctx or {})
    signal = {cat: _signal([r for r in skaters if r["cat"] == cat]) for cat in ("road", "b2b", "trip", "dow")}
    signal["streak"] = _signal(streaks)
    signal["matchup"] = _signal(matchups)
    signal["goalie"] = _signal(goalies)
    return {"seasons": seasons, "skaters": skaters, "streaks": streaks, "matchups": matchups,
            "goalies": goalies, "teams": teams, "signal": signal, "strong_z": STRONG, "stacked": stacked}


EDGE_Z = 1.5        # "Weak" evidence or better counts as an edge
STACK_MIN = 2       # exported floor; the site filters (default 3+)


def stack_edges(con, current, skaters, streaks, matchups, next_ctx) -> list:
    """Skaters with 3+ positive situational edges (of: road, back-to-back, long trip,
    day of week, streakiness, matchup), flagging which edges apply to the next game and
    combining those into one evidence score (Stouffer: sum of z / sqrt(n))."""
    # did each player get a point / goal in his last game? (for the streak edge)
    last = {pid: (p, g) for pid, p, g in con.execute("""
        SELECT player_id, arg_max(points, game_date), arg_max(goals, game_date) FROM skater_games
        WHERE season = (SELECT max(season) FROM games) GROUP BY 1""").fetchall()}
    ppg = {pid: p / n for pid, n, p in con.execute("""
        SELECT player_id, count(*), sum(points) FROM skater_games
        WHERE season = (SELECT max(season) FROM games) AND game_type = 'R' GROUP BY 1""").fetchall() if n}
    by_player: dict = defaultdict(dict)
    for r in skaters:
        by_player[r["id"]][r["cat"]] = r
    for r in streaks:                     # keep the stronger of points / goals streakiness
        cur = by_player[r["id"]].get("streak")
        if cur is None or r["z"] > cur["z"]:
            by_player[r["id"]]["streak"] = r
    for r in matchups:                    # matchup = vs his NEXT opponent only
        ctx = next_ctx.get(r["team"])
        if ctx and r.get("opp") == ctx["opp"]:
            by_player[r["id"]]["matchup"] = r
    out = []
    for pid, cats in by_player.items():
        pos_edges = {c: r for c, r in cats.items() if r["z"] >= EDGE_Z}
        if len(pos_edges) < STACK_MIN:
            continue
        info = current.get(pid)
        if not info:
            continue
        ctx = next_ctx.get(info["team"])
        lp, lg = last.get(pid, (0, 0))

        def applies(cat, r):
            if not ctx:
                return False
            if cat == "road":
                return not ctx["is_home"]
            if cat == "b2b":
                return ctx["b2b2"]
            if cat == "trip":
                return ctx["trip_game"] >= 3
            if cat == "dow":
                return r["label"] == DOW[ctx["dow"]]
            if cat == "streak":
                return (lg or 0) > 0 if r["stat"] == "goals" else (lp or 0) > 0
            if cat == "matchup":
                return True                # only kept when vs the next opponent
            return False

        edges, active_z, flags = [], [], []
        for c, r in cats.items():
            a = applies(c, r)
            if r["z"] >= EDGE_Z or r["z"] <= -EDGE_Z:
                edges.append({"cat": c, "label": r["label"], "z": r["z"], "r1": r["r1"], "r2": r["r2"],
                              "n1": r["n1"], "unit": r["unit"], "active": a})
            if a and abs(r["z"]) >= EDGE_Z:
                active_z.append(r["z"])     # negatives that apply count against him
            if r["z"] <= -EDGE_Z:
                flags.append(r["label"])
        combined = sum(active_z) / math.sqrt(len(active_z)) if active_z else 0.0
        rate = ppg.get(pid)
        out.append({"id": int(pid), "name": info["name"], "team": info["team"], "pos": info["pos"],
                    "n_edges": len(pos_edges), "n_active": sum(1 for e in edges if e["active"] and e["z"] > 0),
                    "edges": sorted(edges, key=lambda e: -e["z"]), "red_flags": flags,
                    "combined_z": _r(combined, 2),
                    "next": ({"date": ctx["date"], "opp": ctx["opp"], "is_home": ctx["is_home"],
                              "b2b2": ctx["b2b2"], "trip_game": ctx["trip_game"]} if ctx else None),
                    "ppg": _r(rate), "p_point": _r(1 - math.exp(-rate)) if rate else None})
    out.sort(key=lambda r: (-r["combined_z"], -r["n_edges"]))
    return out



# ================================================================ schedule breaks
# A "break" = 3+ days without a game. For every break we record what the team was
# coming off (road trip or home stand, and how it went), how it was playing heading
# in, and how it came out of it. Current / upcoming breaks come from the schedule.
BREAK_MIN = 3          # days off that count as a break
PTS = {"W": 2, "OTL": 1, "L": 0}


def _rec(results) -> str:
    rs = list(results)
    return f"{rs.count('W')}-{rs.count('L')}-{rs.count('OTL')}"


def _ppct(results):
    rs = list(results)
    return _r(sum(PTS[r] for r in rs) / (2 * len(rs))) if rs else None


def _heading_in(d: pd.DataFrame) -> dict:
    """How a team was playing in the games `d` (all of its games before the break)."""
    res = d["result"].tolist()
    l10, l5 = d.iloc[-10:], d.iloc[-5:]
    p10, before = _ppct(l10["result"]), _ppct(res[:-10]) if len(res) > 10 else None
    win_streak, skid = _streak([r == "W" for r in res]), _streak([r != "W" for r in res])
    # simple label so history can be grouped: last-10 points % vs .500-ish norm
    label = "rolling" if p10 is not None and p10 >= 0.65 else "struggling" if p10 is not None and p10 <= 0.4 else "middling"
    return {"l5": _rec(l5["result"]), "l10": _rec(l10["result"]), "l10_pct": p10,
            "l10_gf": int(l10["gf"].sum()), "l10_ga": int(l10["ga"].sum()),
            "season": _rec(res), "season_pct": _ppct(res), "before_l10_pct": before,
            "win_streak": win_streak, "skid": skid, "label": label, "gp": len(res)}


def _stretch(d: pd.DataFrame) -> dict:
    """The road trip / home stand the team's last game before the break belonged to."""
    last = d.iloc[-1]
    n = int(last["trip_game"])
    s = d.iloc[-n:]
    return {"kind": "home" if bool(last["is_home"]) else "road", "games": n, "record": _rec(s["result"]),
            "gf": int(s["gf"].sum()), "ga": int(s["ga"].sum()),
            "opps": [("vs " if bool(r.is_home) else "@ ") + r.opp for r in s.itertuples()]}


def team_breaks(con, upcoming: list, form: dict, today: dt_date | None = None) -> dict:
    tg = con.execute("""SELECT team_abbrev team, season, game_id, game_date, opp_abbrev opp, is_home, result,
                               decided_in, gf, ga, rest_days, trip_game
                        FROM v_team_games WHERE game_type = 'R' ORDER BY team, season, game_date, game_id""").df()
    if tg.empty:
        return {}
    tg["game_date"] = pd.to_datetime(tg["game_date"]).dt.date
    rest_of = {(r.game_id, r.team): r.rest_days for r in tg.itertuples()}
    cur_season = int(tg["season"].max())
    today = today or dt_date.today()

    # ---- every break already played through
    hist = []
    for (team, season), d in tg.groupby(["team", "season"], sort=False):
        d = d.reset_index(drop=True)
        for i in d.index[1:]:
            off = d.at[i, "rest_days"]
            if off is None or pd.isna(off) or off < BREAK_MIN or i < 3:
                continue
            pre, back, first = d.iloc[:i], d.iloc[i:i + 3], d.iloc[i]
            opp_rest = rest_of.get((first["game_id"], first["opp"]))
            hist.append({
                "team": team, "season": int(season), "last_game": str(pre.iloc[-1]["game_date"]),
                "back_date": str(first["game_date"]), "days_off": int(off),
                "off": _stretch(pre), "into": _heading_in(pre),
                "first": {"game_id": int(first["game_id"]), "opp": first["opp"], "is_home": bool(first["is_home"]),
                          "result": first["result"], "decided_in": first["decided_in"],
                          "gf": int(first["gf"]), "ga": int(first["ga"]),
                          "opp_rest": None if opp_rest is None or pd.isna(opp_rest) else int(opp_rest)},
                "next3": _rec(back["result"]), "next3_n": len(back), "next3_pct": _ppct(back["result"])})

    # ---- current and coming breaks (from the next two weeks of schedule)
    sched = defaultdict(list)
    for g in upcoming:
        for team, opp, home in ((g["home"], g["away"], True), (g["away"], g["home"], False)):
            sched[team].append({"date": g["date"], "opp": opp, "is_home": home, "game_id": g["game_id"]})
    last_played = {t: d.iloc[-1]["game_date"] for t, d in tg[tg["season"] == cur_season].groupby("team")}
    horizon = max([g["date"] for g in upcoming], default=None)

    def opp_rest_before(opp, date):
        prev = [g["date"] for g in sched.get(opp, []) if g["date"] < date]
        lp = max(prev) if prev else (str(last_played[opp]) if opp in last_played else None)
        return None if lp is None else (dt_date.fromisoformat(date) - dt_date.fromisoformat(lp)).days - 1

    now, coming = [], []
    cur = tg[tg["season"] == cur_season]
    for team, d in cur.groupby("team"):
        d = d.reset_index(drop=True)
        games = sorted(sched.get(team, []), key=lambda g: g["date"])
        lp = str(d.iloc[-1]["game_date"])
        nxt = games[0] if games else None
        off = (dt_date.fromisoformat(nxt["date"]) - dt_date.fromisoformat(lp)).days - 1 if nxt else None
        if nxt is None or off >= BREAK_MIN:
            row = {"team": team, "last_game": lp, "days_off": off, "back_date": nxt["date"] if nxt else None,
                   "off": _stretch(d), "into": _heading_in(d), "form": form.get(team),
                   "days_since": (today - dt_date.fromisoformat(lp)).days - 1}
            if nxt:
                row["first"] = {"opp": nxt["opp"], "is_home": nxt["is_home"], "game_id": nxt["game_id"],
                                "opp_rest": opp_rest_before(nxt["opp"], nxt["date"])}
                run = 0
                for g in games:
                    if g["is_home"] != nxt["is_home"]:
                        break
                    run += 1
                row["first"]["stretch"] = {"kind": "home" if nxt["is_home"] else "road", "games": run,
                                           "open_ended": run == len(games)}
            else:
                row["no_games_until"] = horizon
            now.append(row)
        # breaks further out inside the schedule window
        for a, b in zip(games, games[1:]):
            gap = (dt_date.fromisoformat(b["date"]) - dt_date.fromisoformat(a["date"])).days - 1
            if gap >= BREAK_MIN:
                prior = [g for g in games if g["date"] <= a["date"]]
                k = 0
                for g in reversed(prior):
                    if g["is_home"] != a["is_home"]:
                        break
                    k += 1
                coming.append({"team": team, "starts_after": a["date"], "back_date": b["date"], "days_off": gap,
                               "off_kind": "home" if a["is_home"] else "road", "off_games_in_window": k,
                               "first": {"opp": b["opp"], "is_home": b["is_home"], "game_id": b["game_id"],
                                         "opp_rest": opp_rest_before(b["opp"], b["date"])}})
    now.sort(key=lambda r: (r["back_date"] or "9999", r["team"]))
    coming.sort(key=lambda r: (r["starts_after"], r["team"]))

    # ---- how teams come out of breaks: league-wide and per team (last 3 full seasons + this one)
    recent = sorted(tg["season"].unique())[-4:]
    H = [b for b in hist if b["season"] in recent]
    all_res = tg[tg["season"].isin(recent) & tg["rest_days"].notna()]
    other = all_res[all_res["rest_days"] < BREAK_MIN]

    def summ(rows, key="first"):
        res = [r["first"]["result"] for r in rows]
        pts = sum(PTS[x] for x in res)
        return {"n": len(res), "rec": _rec(res), "pct": _ppct(res), "pts": pts}

    def cmp(rows, base_pts, base_n, label):
        s = summ(rows)
        z = _z_prop(s["pts"], 2 * s["n"], base_pts, 2 * base_n) if s["n"] else 0.0
        return {"label": label, **s, "base_pct": _r(base_pts / (2 * base_n)) if base_n else None, "z": _r(z, 2)}

    o_pts, o_n = int(other["result"].map(PTS).sum()), len(other)
    league = [cmp(H, o_pts, o_n, "First game after 3+ days off")]
    for lab, f in (("Back home after a road trip", lambda b: b["off"]["kind"] == "road" and b["first"]["is_home"]),
                   ("Back on the road after a home stand", lambda b: b["off"]["kind"] == "home" and not b["first"]["is_home"]),
                   ("Home → home (home stand resumes)", lambda b: b["off"]["kind"] == "home" and b["first"]["is_home"]),
                   ("Road → road (trip resumes)", lambda b: b["off"]["kind"] == "road" and not b["first"]["is_home"]),
                   ("Opponent played the night before", lambda b: b["first"]["opp_rest"] == 0),
                   ("Opponent also rested 3+ days", lambda b: (b["first"]["opp_rest"] or 0) >= BREAK_MIN),
                   ("5+ days off", lambda b: b["days_off"] >= 5)):
        rows = [b for b in H if f(b)]
        # baseline: same venue in non-break games, so home/road mix isn't mistaken for rust
        homes = {r["first"]["is_home"] for r in rows}
        base = other if len(homes) != 1 else other[other["is_home"] == homes.pop()]
        league.append(cmp(rows, int(base["result"].map(PTS).sum()), len(base), lab))
    # does form carry through? compare first 3 games back with the team's own season-to-date pts %
    # baseline: the same last-10 form label at any point in a season, followed by 3 games with no break
    base3 = defaultdict(lambda: [0, 0])
    for (team, season), d in tg[tg["season"].isin(recent)].groupby(["team", "season"], sort=False):
        pts = d["result"].map(PTS).tolist()
        rest = d["rest_days"].tolist()
        for i in range(10, len(pts) - 3):
            if any((x is not None and not pd.isna(x) and x >= BREAK_MIN) for x in rest[i:i + 3]):
                continue
            p10 = sum(pts[i - 10:i]) / 20
            lab = "rolling" if p10 >= 0.65 else "struggling" if p10 <= 0.4 else "middling"
            base3[lab][0] += sum(pts[i:i + 3])
            base3[lab][1] += 6
    carry = []
    for lab in ("rolling", "middling", "struggling"):
        rows = [b for b in H if b["into"]["label"] == lab]
        if not rows:
            continue
        g3 = sum(b["next3_n"] for b in rows)
        p3 = sum(b["next3_pct"] * 2 * b["next3_n"] for b in rows)
        carry.append({"label": lab, "n": len(rows), "l10_pct": _r(sum(b["into"]["l10_pct"] for b in rows) / len(rows)),
                      "season_pct": _r(sum(b["into"]["season_pct"] for b in rows) / len(rows)),
                      "next3_pct": _r(p3 / (2 * g3)) if g3 else None,
                      "no_break_next3_pct": _r(base3[lab][0] / base3[lab][1]) if base3[lab][1] else None})

    per_team = {}
    for team in sorted(tg["team"].unique()):
        rows = [b for b in H if b["team"] == team]
        if not rows:
            continue
        t_other = other[other["team"] == team]
        per_team[team] = {**cmp(rows, int(t_other["result"].map(PTS).sum()), len(t_other), "after breaks"),
                          "after_road": summ([b for b in rows if b["off"]["kind"] == "road"]),
                          "after_home": summ([b for b in rows if b["off"]["kind"] == "home"]),
                          "this_season": summ([b for b in rows if b["season"] == cur_season])}
    return {"min_days": BREAK_MIN, "as_of": str(today), "seasons": [int(s) for s in recent],
            "now": now, "coming": coming, "league": league, "carry": carry, "teams": per_team,
            "history": hist}   # export.py writes history to breaks/{team}.json
