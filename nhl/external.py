"""Outside sources, scraped once or twice a day for personal, non-commercial use.

  Daily Faceoff  - projected line combinations, power-play / penalty-kill units,
                   goalies and injuries for each team; tonight's starting goalies.
                   Both pages are Next.js apps that embed their data as JSON in a
                   <script id="__NEXT_DATA__"> tag, which is read here (no HTML scraping).
  Hockey Forecast - tonight's betting lines (money line, over/under, puck line),
                   matchup stat rows with league ranks, and injury notes, from the
                   game tables on its home page.

Every function here is best-effort: if a site changes its layout or blocks the
request, it logs a warning and returns nothing, and the rest of the nightly run
carries on. The site then shows the last data that did load, with its date.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
import unicodedata
from zoneinfo import ZoneInfo

import requests

from . import db

log = logging.getLogger("nhl.external")
ET = ZoneInfo("America/New_York")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
DFO = "https://www.dailyfaceoff.com"
HF = "https://www.hockeyforecast.com/"

DFO_SLUGS = {
    "ANA": "anaheim-ducks", "BOS": "boston-bruins", "BUF": "buffalo-sabres", "CGY": "calgary-flames",
    "CAR": "carolina-hurricanes", "CHI": "chicago-blackhawks", "COL": "colorado-avalanche",
    "CBJ": "columbus-blue-jackets", "DAL": "dallas-stars", "DET": "detroit-red-wings",
    "EDM": "edmonton-oilers", "FLA": "florida-panthers", "LAK": "los-angeles-kings",
    "MIN": "minnesota-wild", "MTL": "montreal-canadiens", "NSH": "nashville-predators",
    "NJD": "new-jersey-devils", "NYI": "new-york-islanders", "NYR": "new-york-rangers",
    "OTT": "ottawa-senators", "PHI": "philadelphia-flyers", "PIT": "pittsburgh-penguins",
    "SJS": "san-jose-sharks", "SEA": "seattle-kraken", "STL": "st-louis-blues",
    "TBL": "tampa-bay-lightning", "TOR": "toronto-maple-leafs", "UTA": "utah-mammoth",
    "VAN": "vancouver-canucks", "VGK": "vegas-golden-knights", "WSH": "washington-capitals",
    "WPG": "winnipeg-jets",
}
SLUG_TO_ABBR = {v: k for k, v in DFO_SLUGS.items()}


class Fetcher:
    def __init__(self, delay: float = 1.0, timeout: int = 30, retries: int = 2):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                               "Accept-Language": "en-US,en;q=0.9"})
        self.delay, self.timeout, self.retries, self._last = delay, timeout, retries, 0.0

    def html(self, url: str) -> str | None:
        for attempt in range(self.retries + 1):
            wait = self._last + self.delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                r = self.s.get(url, timeout=self.timeout)
                if r.status_code == 200:
                    return r.text
                log.warning("GET %s -> %s", url, r.status_code)
                if r.status_code in (401, 403, 404):
                    return None
            except requests.RequestException as e:
                log.warning("GET %s failed: %s", url, e)
            time.sleep(5 * (attempt + 1))
        return None


# ------------------------------------------------------------------ helpers
def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def next_data(html: str) -> dict | None:
    m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', html or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None


def american_to_prob(ml) -> float | None:
    try:
        ml = float(str(ml).replace("EVEN", "100").replace("+", ""))
    except ValueError:
        return None
    if ml == 0:
        return None
    return 100 / (ml + 100) if ml > 0 else -ml / (-ml + 100)


# ------------------------------------------------------------------ Daily Faceoff: lines
UNIT_LABEL = {"f": "Line", "d": "Pair", "pp": "PP", "pk": "PK"}


def parse_lines(nd: dict) -> dict | None:
    """Turn a line-combinations page's __NEXT_DATA__ into units of players."""
    combo = (((nd or {}).get("props") or {}).get("pageProps") or {}).get("combinations")
    if not isinstance(combo, dict) or not isinstance(combo.get("players"), list):
        return None
    meta = {k: v for k, v in combo.items() if k != "players" and isinstance(v, (str, int, float, bool))}
    units: dict = {}
    order = []
    for p in combo["players"]:
        if not isinstance(p, dict) or not p.get("name"):
            continue
        cat = str(p.get("categoryIdentifier") or "").lower()
        grp = str(p.get("groupIdentifier") or "").lower()
        key = f"{cat}:{grp}"
        if key not in units:
            m = re.match(r"([a-z]+)(\d+)$", grp)
            if grp == "g":
                label = "Goalies"
            elif m and m.group(1) in UNIT_LABEL:
                label = f"{UNIT_LABEL[m.group(1)]}{'' if m.group(1) in ('pp', 'pk') else ' '}{m.group(2)}"
            else:
                label = p.get("groupName") or grp.upper() or cat.upper()
            units[key] = {"cat": cat, "group": grp, "label": label, "players": []}
            order.append(key)
        inj = next((p[k] for k in p if "injur" in k.lower() and isinstance(p[k], str) and p[k]), None)
        units[key]["players"].append({"name": p["name"], "pos": str(p.get("positionIdentifier") or "").lower(),
                                      "injury": inj})
    if not units:
        return None
    updated = meta.get("updatedAt") or meta.get("updated_at") or meta.get("lastUpdated")
    source = next((meta[k] for k in ("sourceName", "source", "sourceType") if meta.get(k)), None)
    return {"updated_at": updated, "source": source, "source_url": meta.get("sourceUrl"),
            "units": [units[k] for k in order]}


def load_lines(con, f: Fetcher | None = None) -> int:
    f = f or Fetcher()
    rows = []
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    for abbr, slug in DFO_SLUGS.items():
        html = f.html(f"{DFO}/teams/{slug}/line-combinations")
        parsed = parse_lines(next_data(html)) if html else None
        if not parsed:
            log.warning("lines: nothing parsed for %s", abbr)
            continue
        rows.append({"team": abbr, "fetched_at": now, "data": json.dumps(parsed, separators=(",", ":"))})
    if rows:
        db.upsert(con, "lineups", rows)
    log.info("lines: %d of %d teams", len(rows), len(DFO_SLUGS))
    return len(rows)


# ------------------------------------------------------------------ Daily Faceoff: starting goalies
def parse_goalies(nd: dict) -> list[dict]:
    games = (((nd or {}).get("props") or {}).get("pageProps") or {}).get("data")
    out = []
    for g in games if isinstance(games, list) else []:
        if not isinstance(g, dict):
            continue
        date = str(g.get("date") or "")[:10] or None
        for side, other in (("away", "home"), ("home", "away")):
            team = SLUG_TO_ABBR.get(g.get(f"{side}TeamSlug") or "")
            if not team or not g.get(f"{side}GoalieName"):
                continue
            out.append({"game_date": date, "team": team, "opp": SLUG_TO_ABBR.get(g.get(f"{other}TeamSlug") or ""),
                        "is_home": side == "home", "goalie": g.get(f"{side}GoalieName"),
                        "status": g.get(f"{side}NewsStrengthName") or "Unconfirmed",
                        "note": (g.get(f"{side}NewsDetails") or g.get(f"{side}NewsContent") or None)})
    return out


def load_goalies(con, f: Fetcher | None = None) -> int:
    f = f or Fetcher()
    html = f.html(f"{DFO}/starting-goalies")
    rows = parse_goalies(next_data(html)) if html else []
    today = dt.datetime.now(ET).date()
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    for r in rows:
        r["game_date"] = r["game_date"] or today.isoformat()
        r["fetched_at"] = now
    if rows:
        db.upsert(con, "starting_goalies", rows)
    log.info("starting goalies: %d", len(rows))
    return len(rows)


# ------------------------------------------------------------------ Hockey Forecast: tonight's games
ODDS = {"ml": r"Money\s*Line:?\s*([+-]?\d+|EVEN)",
        "ou": r"Over\s*/\s*Under:?\s*([ou])\s*(\d+(?:\.\d)?)\s*\(([+-]?\d+|EVEN)\)",
        "pl": r"Puck\s*Line:?\s*([+-]\d+(?:\.\d)?)\s*\(([+-]?\d+|EVEN)\)"}
RANKED = re.compile(r"^\s*([+-]?[\d:.]+)\s*\((T-)?(\d+)(?:st|nd|rd|th)\)\s*$")


def _team_in(text: str, names: dict) -> str | None:
    t = norm(text)
    hits = [(len(k), a) for k, a in names.items() if k and re.search(rf"\b{re.escape(k)}\b", t)]
    return max(hits)[1] if hits else None


def _odds(text: str) -> dict:
    o = {}
    m = re.search(ODDS["ml"], text, re.I)
    if m:
        o["ml"] = m.group(1).upper()
    m = re.search(ODDS["ou"], text, re.I)
    if m:
        o["ou_side"], o["total"], o["ou_price"] = m.group(1).lower(), float(m.group(2)), m.group(3).upper()
    m = re.search(ODDS["pl"], text, re.I)
    if m:
        o["pl"], o["pl_price"] = m.group(1), m.group(2).upper()
    return o


def _ranked(raw: str) -> dict:
    m = RANKED.match(raw or "")
    if not m:
        return {"raw": raw}
    return {"raw": raw, "value": m.group(1), "rank": int(m.group(3)), "tied": bool(m.group(2))}


def parse_hockeyforecast(html: str, names: dict, today: dt.date) -> list[dict]:
    """names: normalized team name variants -> abbrev."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    page_date = today
    m = re.search(r"\b(\d{1,2})-(\d{1,2})-(\d{4})\b", soup.get_text(" ", strip=True))
    if m:
        try:
            page_date = dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except ValueError:
            pass
    games = []
    for table in soup.find_all("table"):
        rows = []
        for tr in table.find_all("tr"):
            cells = [c.get_text("\n", strip=True) for c in tr.find_all(["th", "td"])]
            if cells:
                rows.append(cells)
        head = next((r for r in rows if len(r) >= 3 and _team_in(r[-2], names) and _team_in(r[-1], names)), None)
        if not head:
            continue
        away, home = _team_in(head[-2], names), _team_in(head[-1], names)
        if not away or not home or away == home:
            continue
        g = {"game_date": page_date.isoformat(), "away": away, "home": home,
             "time": head[0] if len(head) >= 3 and not _team_in(head[0], names) else None,
             "odds": {"away": _odds(head[-2]), "home": _odds(head[-1])}, "stats": {}, "goalies": None, "injuries": None}
        for r in rows:
            if r is head or len(r) < 3:
                continue
            label = r[0].split("\n")[0].strip()
            if not label:
                continue
            a, h = r[-2], r[-1]
            key = norm(label)
            if key.startswith("injur"):
                g["injuries"] = [_injuries(a), _injuries(h)]
            elif key.startswith("starting goalie"):
                g["goalies"] = [a or None, h or None]
            elif key.startswith(("money line", "over under", "puck line")):
                continue
            else:
                g["stats"][label] = [_ranked(a), _ranked(h)]
        # implied win chance from the money lines, with the bookmaker's margin removed
        pa, ph = american_to_prob(g["odds"]["away"].get("ml")), american_to_prob(g["odds"]["home"].get("ml"))
        if pa and ph:
            g["win_prob"] = [round(pa / (pa + ph), 3), round(ph / (pa + ph), 3)]
        games.append(g)
    return games


DATE_RE = re.compile(r"^\(?\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\)?$|^[A-Z][a-z]{2}\.? \d{1,2}(, \d{4})?$")


def _injuries(cell: str) -> list[dict]:
    """A cell is name / date / note lines, repeated. Group them by player."""
    lines = [x.strip() for x in (cell or "").split("\n") if x.strip()]
    out, cur = [], None
    for ln in lines:
        if DATE_RE.match(ln) and cur is not None and "date" not in cur:
            cur["date"] = ln.strip("()")
        elif cur is not None and "date" in cur and "note" not in cur:
            cur["note"] = ln
        else:
            cur = {"name": ln}
            out.append(cur)
    return out


def team_names(con) -> dict:
    names = {}
    for abbr, name, common, place in con.execute("SELECT abbrev, name, common_name, place FROM teams").fetchall():
        for v in (name, common, f"{place or ''} {common or ''}"):
            if v and norm(v):
                names[norm(v)] = abbr
    return names


def load_pregame(con, f: Fetcher | None = None) -> int:
    f = f or Fetcher()
    html = f.html(HF)
    if not html:
        return 0
    try:
        games = parse_hockeyforecast(html, team_names(con), dt.datetime.now(ET).date())
    except Exception as e:
        log.warning("hockeyforecast parse failed: %s", e)
        return 0
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    rows = [{"game_date": g["game_date"], "away": g["away"], "home": g["home"], "fetched_at": now,
             "data": json.dumps(g, separators=(",", ":"))} for g in games]
    if rows:
        db.upsert(con, "pregame", rows)
    log.info("hockeyforecast: %d games", len(rows))
    return len(rows)
