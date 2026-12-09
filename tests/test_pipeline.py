"""End-to-end test against the mock NHL API.  Run:  python -m pytest tests -q"""
import json
import os
import socket
import sys
import threading
from http.server import ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import mock_nhl  # noqa: E402


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    league = mock_nhl.League()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = ThreadingHTTPServer(("127.0.0.1", port), mock_nhl.make_handler(league))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tmp = tmp_path_factory.mktemp("nhl")
    os.environ.update(NHL_WEB_BASE=f"http://127.0.0.1:{port}/v1",
                      NHL_STATS_BASE=f"http://127.0.0.1:{port}/stats/rest/en", NHL_MAX_RPS="0")
    import importlib
    import nhl.api
    importlib.reload(nhl.api)
    import nhl.ingest
    importlib.reload(nhl.ingest)
    yield league, tmp
    srv.shutdown()


def test_backfill_daily_export(env):
    league, tmp = env
    from nhl import db, export, ingest
    dbp = str(tmp / "t.duckdb")
    ingest.main(["--db", dbp, "backfill", "--seasons", "20252026,20262027"])
    ingest.main(["--db", dbp, "daily"])
    con = db.connect(dbp)
    n_games = con.execute("SELECT count(*) FROM games").fetchone()[0]
    assert n_games == len(league.games)
    # every team row's goals = its skaters' goals (+1 for a shootout winner)
    bad = con.execute("""
        SELECT count(*) FROM team_games t
        JOIN (SELECT game_id, team_abbrev, sum(goals) g FROM skater_games GROUP BY ALL) s USING (game_id, team_abbrev)
        JOIN games USING (game_id)
        WHERE t.gf - s.g NOT IN (0, CASE WHEN last_period_type = 'SO' THEN 1 ELSE 0 END)""").fetchone()[0]
    assert bad == 0
    # each game has exactly one W
    assert con.execute("SELECT count(*) FROM (SELECT game_id FROM team_games GROUP BY 1 "
                       "HAVING count(*) FILTER (result = 'W') <> 1)").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM skater_extra").fetchone()[0] > 0
    out = tmp / "site"
    meta = export.export(con, str(out))
    assert meta["counts"]["games"] == n_games
    pl = json.load(open(out / "players.json"))
    assert len(pl["rows"]) == con.execute("SELECT count(*) FROM players").fetchone()[0]
    lg = json.load(open(out / "league" / "20262027.json"))
    form = lg["form"]
    assert form["skaters"] and form["teams"] and form["goalies"]
    statuses = [v["status"] for v in form["skaters"].values()]
    assert set(statuses) <= {"hot", "warming", "steady", "cooling", "cold"}
    # random mock league: most players should read as steady, extremes should be rare
    assert statuses.count("steady") / len(statuses) > 0.5
    assert (statuses.count("hot") + statuses.count("cold")) / len(statuses) < 0.15
    up = json.load(open(out / "upcoming.json"))
    assert up["games"]["rows"], "upcoming schedule should be loaded"
    assert up["revenge"], "mock has traded players and pre-2021 history, so revenge games must exist"
    assert all(r["team"] != r["opp"] and r["gp_with"] >= up["min_gp"] for r in up["revenge"])
    # career history from before the loaded seasons is counted (NHL.com profile path)
    assert any(r["last_season_with"] < 20212022 for r in up["revenge"])
    # recent game logs per team for game previews: last <= 10 games, newest last, current season only
    for g in up["games"]["rows"][:3]:
        for team in g[4:6]:
            gl = json.load(open(out / "gamelogs" / f"{team}.json"))
            assert gl["skaters"] and gl["goalies"]
            di = gl["sk_cols"].index("game_date")
            for p in gl["skaters"]:
                dates = [r[di] for r in p["log"]]
                assert 0 < len(dates) <= gl["n"] and dates == sorted(dates)
                assert p["season"]["gp"] >= 0 and all(len(v) == 4 for v in p["vs"].values())
    sit = json.load(open(out / "situational.json"))
    assert sit["skaters"] and sit["streaks"] and sit["teams"] and sit["signal"]
    # the mock league is pure chance, so "strong" patterns should be near the chance rate
    for cat, sig in sit["signal"].items():
        assert sig["strong"] <= max(4, 3 * sig["expected"]), (cat, sig)
    tg = con.execute("SELECT count(*) FILTER (b2b = '1st'), count(*) FILTER (b2b = '2nd') FROM v_team_games").fetchone()
    # every back-to-back has a 1st night; the mock (unlike the NHL) also schedules 3-in-3s,
    # whose middle game counts as a 2nd night
    assert tg[1] >= tg[0] > 0
    some = pl["rows"][0][0]
    assert (out / "players" / f"{some}.json").exists()
