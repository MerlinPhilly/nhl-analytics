"""Parsers for outside sources, run against small sample pages shaped like the real ones."""
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from nhl import edge, external  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def _page(obj):
    return f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(obj)}</script></body></html>'


def test_dfo_lines():
    players = []
    for grp, names, cat in (("f1", ["A One", "B Two", "C Three"], "ev"), ("f2", ["D Four", "E Five", "F Six"], "ev"),
                            ("d1", ["G Seven", "H Eight"], "ev"), ("g", ["I Nine", "J Ten"], "ev"),
                            ("pp1", ["A One", "B Two", "C Three", "G Seven", "D Four"], "pp"),
                            ("pk1", ["E Five", "F Six", "H Eight", "G Seven"], "pk"), ("ir", ["K Hurt"], "oi")):
        pos = {"f": ["lw", "c", "rw"], "d": ["ld", "rd"], "g": ["g1", "g2"]}.get(grp[0], [""] * 5)
        for i, n in enumerate(names):
            players.append({"name": n, "categoryIdentifier": cat, "groupIdentifier": grp,
                            "positionIdentifier": pos[i] if i < len(pos) else "", "groupName": "Injuries" if grp == "ir" else None,
                            "injuryStatus": "ir" if grp == "ir" else None})
    nd = {"props": {"pageProps": {"combinations": {"updatedAt": "2026-12-08T15:33:32.234Z", "sourceName": "X",
                                                   "players": players}}}}
    d = external.parse_lines(external.next_data(_page(nd)))
    labels = [u["label"] for u in d["units"]]
    assert labels[:4] == ["Line 1", "Line 2", "Pair 1", "Goalies"]
    assert "PP1" in labels and "PK1" in labels and "Injuries" in labels
    assert d["units"][0]["players"][1] == {"name": "B Two", "pos": "c", "injury": None}
    assert d["updated_at"].startswith("2026-12-08")
    assert external.parse_lines({"props": {}}) is None


def test_dfo_goalies():
    nd = {"props": {"pageProps": {"data": [{"date": "2026-12-09T00:00:00", "awayTeamSlug": "detroit-red-wings",
                                            "homeTeamSlug": "new-jersey-devils", "awayGoalieName": "Cam Talbot",
                                            "homeGoalieName": "Jacob Markstrom", "awayNewsStrengthName": "Likely",
                                            "homeNewsStrengthName": "Confirmed"}]}}}
    rows = external.parse_goalies(external.next_data(_page(nd)))
    assert [(r["team"], r["opp"], r["is_home"], r["status"]) for r in rows] == [
        ("DET", "NJD", False, "Likely"), ("NJD", "DET", True, "Confirmed")]


HF_HTML = """<html><body><h1>NHL Schedule</h1><h2>12-9-2026</h2>
<table>
 <tr><th>7:00 PM ET</th>
     <th><img src="x.png"><b>Detroit Red Wings</b><br>Money Line: +180<br>Over/Under: o5.5 (-135)<br>Puck Line: +1.5 (-142)</th>
     <th><img src="y.png"><b>New Jersey Devils</b><br>Money Line: -218<br>Over/Under: u5.5 (+114)<br>Puck Line: -1.5 (+120)</th></tr>
 <tr><td>Record</td><td>10-16-3</td><td>23-8-0</td></tr>
 <tr><td>Last 10</td><td>3-7-0</td><td>8-2-0</td></tr>
 <tr><td>GF/game</td><td>2.45 (31st)</td><td>4.03 (2nd)</td></tr>
 <tr><td>GA/game</td><td>2.97 (14th)</td><td>2.90 (T-10th)</td></tr>
 <tr><td></td><td></td><td></td></tr>
 <tr><td>Starting Goalie</td><td></td><td></td></tr>
 <tr><td>Injuries</td><td>Mason Appleton<br>Dec 1<br>Out (upper body)<br>Michael Rasmussen<br>Nov 28<br>Day-to-day</td>
     <td>Jesper Bratt<br>Dec 3<br>Out until January</td></tr>
</table></body></html>"""


def test_hockeyforecast():
    names = {external.norm(n): a for n, a in (("Detroit Red Wings", "DET"), ("Red Wings", "DET"),
                                               ("New Jersey Devils", "NJD"), ("Devils", "NJD"))}
    games = external.parse_hockeyforecast(HF_HTML, names, dt.date(2026, 12, 1))
    assert len(games) == 1
    g = games[0]
    assert (g["game_date"], g["away"], g["home"], g["time"]) == ("2026-12-09", "DET", "NJD", "7:00 PM ET")
    assert g["odds"]["away"] == {"ml": "+180", "ou_side": "o", "total": 5.5, "ou_price": "-135", "pl": "+1.5", "pl_price": "-142"}
    assert g["odds"]["home"]["ml"] == "-218"
    assert g["stats"]["GF/game"][0] == {"raw": "2.45 (31st)", "value": "2.45", "rank": 31, "tied": False}
    assert g["stats"]["GA/game"][1]["tied"] is True
    assert g["injuries"][0][1] == {"name": "Michael Rasmussen", "date": "Nov 28", "note": "Day-to-day"}
    assert abs(sum(g["win_prob"]) - 1) < 1e-6 and g["win_prob"][1] > 0.6


def test_edge_flatten():
    sk = edge.flatten_skater(json.load(open(os.path.join(FIX, "edge_skater.json"))))
    assert sk["speed"] > 20 and 0 <= sk["speed_pct"] <= 1 and sk["sog_high"] >= sk["g_high"]
    assert sk["dist_gp"] == round(sk["dist"] / sk["gp"], 3)
    gk = edge.flatten_goalie(json.load(open(os.path.join(FIX, "edge_goalie.json"))))
    assert 0.8 < gk["sv_all"] < 1 and gk["sv_high"] < gk["sv_long"]
    tm = edge.flatten_team(json.load(open(os.path.join(FIX, "edge_team.json"))))
    assert tm["team"] == "FLA" and 1 <= tm["speed_rank"] <= 32
