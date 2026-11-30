"""Bookmaker-line bots (added 30 Nov, weekly review): price Kalshi game markets from the betting lines ESPN
publishes on its free scoreboard (point spread, over/under and moneyline from ESPN's bookmaker partner).

Why: the bots that price Kalshi from a bookmaker's odds are the ones that work - sharp_spread (Pinnacle win
odds -> 'wins by over N points') is the best bot per $1 (+16p, 133 bets) - while models built from Kalshi's own
prices lost. But the Pinnacle feed is a 500-call/month free key and only covers 4 sports, and it has no totals.
ESPN's scoreboard is free, already reachable from GitHub (result_sniper reads it every scan) and carries lines
for college football, college basketball and the NHL too. And because it is fetched fresh every scan, it also
tells us whether a game has started ('pre' state) - no stale-odds risk.

  espn_total     - 'Over N points/goals scored' (full game: NBA, NFL, college football, college basketball, NHL)
                   vs the bookmaker's over/under line. Points ~ bell curve centred on the line (hockey: Poisson).
  espn_spread    - college football / college basketball 'X wins by over N points' vs the bookmaker's point
                   spread (sharp_spread already covers NFL/NBA from Pinnacle). Margin ~ bell curve on the spread.
  espn_moneyline - college football / college basketball / NHL 'who wins' vs the bookmaker's moneyline with its
                   margin taken out (the 'sharp' bot covers NFL/NBA from Pinnacle).

Safety (lessons so far): pre-match only (ESPN says 'pre', start 30+ min away AND Kalshi result 3.5h+ away);
the disagreement with Kalshi is capped (a big gap means the market knows something); max 2 bets per game
(a totals ladder is one bet really); empty books (bid 0 / ask $1) never count; exactly one ESPN game must match
both team names or the market is skipped.
"""
import math
import re
from datetime import datetime, timedelta
from statistics import NormalDist

from . import config
from .extra3 import get, same_team, team_of, ticker_date, by_event
from .fees import fee_per_contract
from .models import Signal

DIAG = {}

# Kalshi league -> ESPN scoreboard path (+ query that lists every game, not just the featured ones)
LEAGUES = {
    "NBA": "basketball/nba", "NFL": "football/nfl", "NHL": "hockey/nhl",
    "NCAAF": "football/college-football?groups=80&limit=300",
    "NCAAMB": "basketball/mens-college-basketball?groups=50&limit=400",
}
OVER_RE = re.compile(r"\bover ([\d.]+) (?:points|goals)", re.I)
WINS_BY_RE = re.compile(r"^(.*?) wins by over ([\d.]+) points", re.I)


def _f(x):
    try:
        v = float(str(x).lstrip("ou").replace("+", ""))
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def american_to_prob(ml):
    ml = _f(ml)
    if ml is None or -100 < ml < 100:
        return None
    return -ml / (-ml + 100) if ml < 0 else 100 / (ml + 100)


def parse_odds(comp, home, away):
    """{'total', 'home_spread', 'p_home'} from one ESPN competition (any may be None).
    home_spread is the bookmaker's handicap for the home team (-3.5 = home favoured by 3.5)."""
    odds = (comp.get("odds") or [{}])[0] or {}
    total = _f(odds.get("overUnder"))
    tot = odds.get("total") or {}
    if total is None:
        total = _f(((tot.get("over") or {}).get("close") or {}).get("line"))
    # (30 Nov) the prices on the over and under matter: a 5.5-goal hockey line with the over at -140 means
    # 'probably 6+', not 'a coin flip at 5.5'. Chance the total goes over the line, margin removed.
    po = american_to_prob(odds.get("overOdds") if odds.get("overOdds") is not None
                          else ((tot.get("over") or {}).get("close") or {}).get("odds"))
    pu = american_to_prob(odds.get("underOdds") if odds.get("underOdds") is not None
                          else ((tot.get("under") or {}).get("close") or {}).get("odds"))
    p_over_line = po / (po + pu) if po and pu and 1.0 < po + pu < 1.12 else None
    # spread: read it off the text ('BOS -5.5') so we know which team it belongs to, and cross-check the number
    home_spread = None
    det = (odds.get("details") or "").strip()
    mt = re.match(r"^([A-Za-z0-9&.'-]+)\s+(-?[\d.]+)$", det)
    if mt:
        abbr, pts = mt.group(1).upper(), _f(mt.group(2))
        if pts is not None and pts <= 0:
            if abbr == (home.get("abbreviation") or "").upper():
                home_spread = pts
            elif abbr == (away.get("abbreviation") or "").upper():
                home_spread = -pts
    elif det.upper() in ("EVEN", "PK", "PICK"):
        home_spread = 0.0
    num = _f(odds.get("spread"))
    if home_spread is not None and num is not None and abs(abs(num) - abs(home_spread)) > 0.01:
        home_spread = None                     # the two disagree - don't trust either
    # moneyline, margin removed
    hm = (odds.get("homeTeamOdds") or {}).get("moneyLine")
    am = (odds.get("awayTeamOdds") or {}).get("moneyLine")
    if hm is None or am is None:
        ml = odds.get("moneyline") or {}
        hm = ((ml.get("home") or {}).get("close") or {}).get("odds")
        am = ((ml.get("away") or {}).get("close") or {}).get("odds")
    ph, pa = american_to_prob(hm), american_to_prob(am)
    p_home = ph / (ph + pa) if ph and pa and 1.0 < ph + pa < 1.12 else None
    return {"total": total, "p_over_line": p_over_line, "home_spread": home_spread, "p_home": p_home}


def espn_lines(path, day):
    base, _, query = path.partition("?")
    url = f"https://site.api.espn.com/apis/site/v2/sports/{base}/scoreboard?dates={day:%Y%m%d}" + (f"&{query}" if query else "")
    data = get(url, as_json=True)
    out = []
    for ev in (data or {}).get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        state = comp.get("status", {}).get("type", {}).get("state") or ev.get("status", {}).get("type", {}).get("state")
        try:
            start = datetime.fromisoformat((comp.get("date") or ev.get("date") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        sides = {}
        for c in comp.get("competitors", []):
            t = c.get("team", {})
            names = [t.get(k) for k in ("displayName", "shortDisplayName", "location", "name", "abbreviation") if t.get(k)]
            sides[c.get("homeAway")] = (names, t)
        if set(sides) != {"home", "away"}:
            continue
        g = {"state": state, "start": start, "home": sides["home"][0], "away": sides["away"][0]}
        g.update(parse_odds(comp, sides["home"][1], sides["away"][1]))
        out.append(g)
    return out


def _league(series, suffix):
    if series.startswith("KX") and series.endswith(suffix):
        lg = series[2:-len(suffix)]
        return lg if lg in LEAGUES else None
    return None


def _fits(name, names):
    return any(same_team(name, x) for x in names)


def find_game(league, event_ticker, kalshi_names, now, c):
    """(game, {kalshi name: 'home'/'away'}) for the one ESPN game matching both names, pre-match only."""
    day = ticker_date(event_ticker)
    if not day or len(kalshi_names) != 2:
        return None
    games = []
    for d in (day - timedelta(days=1), day, day + timedelta(days=1)):
        games += espn_lines(LEAGUES[league], d)
    hits = []
    for g in games:
        a, b = kalshi_names
        if _fits(a, g["home"]) and _fits(b, g["away"]) and not _fits(a, g["away"]) and not _fits(b, g["home"]):
            hits.append((g, {a: "home", b: "away"}))
        elif _fits(a, g["away"]) and _fits(b, g["home"]) and not _fits(a, g["home"]) and not _fits(b, g["away"]):
            hits.append((g, {a: "away", b: "home"}))
    if len(hits) != 1:
        return None
    g = hits[0][0]
    if g["state"] != "pre" or (g["start"] - now).total_seconds() / 60 < c["min_minutes_to_start"]:
        DIAG["espn_started"] = DIAG.get("espn_started", 0) + 1
        return None
    return hits[0]


def game_names(all_markets):
    """{(league, game part of the ticker): [team name, team name]} from Kalshi's 'who wins' events."""
    out = {}
    for ev, ms in by_event(all_markets).items():
        series, _, game = ev.partition("-")
        lg = _league(series, "GAME")
        if not lg:
            continue
        names = [team_of(m) for m in ms if not m.ticker.endswith("-TIE")]
        if len(names) == 2:
            out[(lg, game)] = names
    return out


def _book_ok(m):
    return m.yes_bid and m.yes_ask is not None and m.yes_ask < 0.99 and m.no_ask is not None


def best_side(p, m, c):
    best = None
    for side, pr, price in (("yes", p, m.yes_ask), ("no", 1 - p, m.no_ask)):
        if price is None or not (c["price_min"] <= price <= c["price_max"]) or abs(pr - price) > c["max_disagree"]:
            continue
        edge = pr - price - fee_per_contract(price)
        if edge >= c["min_edge"] and (best is None or edge > best[3]):
            best = (side, pr, price, edge)
    return best


def _pois_over(lam, x):
    """P(Poisson(lam) > x)."""
    k_max = int(math.floor(x))
    p, cdf = math.exp(-lam), 0.0
    for k in range(k_max + 1):
        cdf += p
        p *= lam / (k + 1)
    return 1 - cdf


def p_over(total_line, x, league, c, p_line=None):
    """Chance the final total is above x, given the bookmaker's line and (if known) the chance of going over it.
    Without the over/under prices the line is treated as the middle (50/50) - hockey then is skipped,
    because one goal either way is a big deal there."""
    if p_line is None:
        if league == "NHL":
            return None
        p_line = 0.5
    p_line = min(max(p_line, 0.2), 0.8)
    if league == "NHL":
        lo, hi = 0.5, 15.0                     # Poisson rate that gives the bookmaker's over chance at the line
        for _ in range(40):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if _pois_over(mid, total_line) < p_line else (lo, mid)
        return _pois_over((lo + hi) / 2, x)
    sd = c["sd"][league]
    mu = total_line + sd * NormalDist().inv_cdf(p_line)
    return 1 - NormalDist(mu, sd).cdf(x)


def _prematch(m, now, c):
    h = m.hours_to_close(now)
    return h is not None and c["min_hours_to_close"] <= h <= c["max_hours_to_close"]


def espn_total(tradable, all_markets, now):
    c = config.ESPN_TOTAL
    if not c["enabled"]:
        return []
    names, out = game_names(all_markets), []
    for m in tradable:
        series, _, game = m.event_ticker.partition("-")
        lg = _league(series, "TOTAL")
        if not lg or lg not in c["sd"] or not _prematch(m, now, c) or not _book_ok(m):
            continue
        raw = m.raw or {}
        x = _f(raw.get("floor_strike")) if raw.get("strike_type") == "greater" else None
        if x is None:
            hit = OVER_RE.search(m.title)
            x = _f(hit.group(1)) if hit else None
        if x is None or (lg, game) not in names:
            continue
        DIAG["total_checked"] = DIAG.get("total_checked", 0) + 1
        found = find_game(lg, m.event_ticker, names[(lg, game)], now, c)
        if not found or found[0]["total"] is None:
            continue
        DIAG["total_priced"] = DIAG.get("total_priced", 0) + 1
        g = found[0]
        p = p_over(g["total"], x, lg, c, g.get("p_over_line"))
        if p is None:
            DIAG["total_no_juice"] = DIAG.get("total_no_juice", 0) + 1
            continue
        p = min(max(p, 0.02), 0.98)
        best = best_side(p, m, c)
        if best:
            side, pr, price, e = best
            out.append(Signal(m, side, price, pr, e, "espn_total",
                              f"book total {g['total']} (over {(g.get('p_over_line') or 0.5)*100:.0f}%): over {x} {p*100:.0f}% vs Kalshi {m.yes_ask*100:.0f}c"))
    return out


def espn_spread(tradable, all_markets, now):
    c = config.ESPN_SPREAD
    if not c["enabled"]:
        return []
    names, out = game_names(all_markets), []
    for m in tradable:
        series, _, game = m.event_ticker.partition("-")
        lg = _league(series, "SPREAD")
        if not lg or lg not in c["sd"] or not _prematch(m, now, c) or not _book_ok(m):
            continue
        hit = WINS_BY_RE.match(team_of(m))
        if not hit or (lg, game) not in names:
            continue
        team, line = hit.group(1).strip(), float(hit.group(2))
        pair = names[(lg, game)]
        mine = [n for n in pair if same_team(team, n) or same_team(n, team)]
        if len(mine) != 1:
            continue
        DIAG["spread_checked"] = DIAG.get("spread_checked", 0) + 1
        found = find_game(lg, m.event_ticker, pair, now, c)
        if not found or found[0]["home_spread"] is None:
            continue
        g, where = found
        DIAG["spread_priced"] = DIAG.get("spread_priced", 0) + 1
        exp_margin = -g["home_spread"] if where[mine[0]] == "home" else g["home_spread"]
        p = min(max(1 - NormalDist(exp_margin, c["sd"][lg]).cdf(line), 0.02), 0.98)
        best = best_side(p, m, c)
        if best:
            side, pr, price, e = best
            out.append(Signal(m, side, price, pr, e, "espn_spread",
                              f"book: {mine[0]} by {exp_margin:+.1f}; by over {line} {p*100:.0f}% vs Kalshi {m.yes_ask*100:.0f}c"))
    return out


def espn_moneyline(tradable, all_markets, now):
    c = config.ESPN_ML
    if not c["enabled"]:
        return []
    names, out = game_names(all_markets), []
    for m in tradable:
        series, _, game = m.event_ticker.partition("-")
        lg = _league(series, "GAME")
        if not lg or lg not in c["leagues"] or m.ticker.endswith("-TIE") or not _prematch(m, now, c) or not _book_ok(m):
            continue
        pair = names.get((lg, game))
        me = team_of(m)
        if not pair or me not in pair:
            continue
        DIAG["ml_checked"] = DIAG.get("ml_checked", 0) + 1
        found = find_game(lg, m.event_ticker, pair, now, c)
        if not found or found[0]["p_home"] is None:
            continue
        g, where = found
        DIAG["ml_priced"] = DIAG.get("ml_priced", 0) + 1
        p = g["p_home"] if where[me] == "home" else 1 - g["p_home"]
        best = best_side(p, m, c)
        if best:
            side, pr, price, e = best
            out.append(Signal(m, side, price, pr, e, "espn_moneyline",
                              f"book moneyline {me} {p*100:.0f}% vs Kalshi {m.yes_ask*100:.0f}c"))
    return out


def group_signals(tradable, all_markets, now):
    out = []
    for name, fn in (("espn_total", espn_total), ("espn_spread", espn_spread), ("espn_moneyline", espn_moneyline)):
        try:
            out += fn(tradable, all_markets, now)
        except Exception as e:
            print(f"  ! {name} bot crashed: {e}")
    counts = {}
    for s in out:
        counts[s.strategy] = counts.get(s.strategy, 0) + 1
    print("  bookmaker-line signals: " + (", ".join(f"{k} {v}" for k, v in counts.items()) or "none")
          + " | " + (", ".join(f"{k}={v}" for k, v in DIAG.items()) or "nothing matched"))
    DIAG.clear()
    return out
