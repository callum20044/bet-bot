"""Broken-maths hunter: groups of Kalshi markets whose prices can't all be right.

1. Complete sets - every outcome of an event is listed exactly once (a football match's
   home / away / tie, or a full ladder of temperature brackets). Exactly one pays $1, so:
     * if the YES prices add up to less than $1, buying every YES locks in a profit;
     * if the YES bids add up to more than $1, buying every NO locks one in.
2. Ladders - "above 54.5" can never be less likely than "above 59.5". If the higher line's
   YES is bid above the lower line's YES ask, buy YES low + NO high: at least $1 back, always.

Every leg pays Kalshi's fee, so the gap has to beat the fees before we take it.
"""
import math
import re

from . import config
from .fees import kalshi_taker_fee


class Basket:
    def __init__(self, legs, payout, kind, note):
        self.legs = legs            # [(market, side, price)]
        self.payout = payout        # guaranteed $ per 1 contract of each leg
        self.kind = kind
        self.note = note

    def cost_per_set(self):
        return sum(p for _, _, p in self.legs)

    def profit(self, n):
        fees = sum(kalshi_taker_fee(n, p) for _, _, p in self.legs)
        return n * self.payout - n * self.cost_per_set() - fees


def _game_event(ms):
    """Head-to-head game with every outcome listed (2 teams, or 2 teams + tie)."""
    if not ms or "GAME" not in ms[0].event_ticker.split("-")[0]:
        return False
    ties = [m for m in ms if m.ticker.endswith("-TIE")]
    return (len(ms) == 2 and not ties) or (len(ms) == 3 and len(ties) == 1)


def _bracket_set(ms):
    """Ranges that tile the whole number line: one 'less', contiguous 'between's, one 'greater'."""
    raw = [(m, m.raw or {}) for m in ms]
    less = [x for x in raw if x[1].get("strike_type") == "less"]
    great = [x for x in raw if x[1].get("strike_type") == "greater"]
    btw = sorted([x for x in raw if x[1].get("strike_type") == "between"], key=lambda x: x[1]["floor_strike"])
    if len(less) != 1 or len(great) != 1 or not btw or len(less) + len(great) + len(btw) != len(ms):
        return False
    edges = [less[0][1].get("cap_strike")]
    for _, r in btw:
        if r.get("floor_strike") is None or r.get("cap_strike") is None:
            return False
        edges += [r["floor_strike"], r["cap_strike"]]
    edges.append(great[0][1].get("floor_strike"))
    if None in edges:
        return False
    # between brackets are whole-number inclusive ranges: [lo, hi], next starts at hi+1
    step = 1.0
    if not math.isclose(edges[1], edges[0], abs_tol=1e-6):          # 'less than X' then first bracket starts at X
        return False
    for i in range(2, len(edges) - 2, 2):
        if not math.isclose(edges[i + 1], edges[i] + step, abs_tol=1e-6):   # next floor = previous cap + 1
            return False
    return math.isclose(edges[-1], edges[-2], abs_tol=1e-6)        # 'greater than X' where X = last cap


def same_question(a, b):
    """True if two markets ask the same thing apart from the number."""
    strip = lambda m: re.sub(r"[\d.,$%]+", "#", m.title)
    return strip(a) == strip(b)


def find(markets, all_markets=None):
    """`markets` are the liquid ones we may trade; `all_markets` is everything scanned, used to
    check an event really has no other outcomes (a quiet 'Tie' market still counts)."""
    c = config.ARB
    by_event, full = {}, {}
    for m in markets:
        by_event.setdefault(m.event_ticker, []).append(m)
    for m in (all_markets if all_markets is not None else markets):
        full.setdefault(m.event_ticker, set()).add(m.ticker)
    out = []
    for ev, ms in by_event.items():
        if any(m.yes_ask is None or m.yes_bid is None for m in ms):
            continue
        whole = {m.ticker for m in ms} == full.get(ev, set())
        complete = whole and (_game_event(ms) or _bracket_set(ms))
        if complete and len(ms) >= 2:
            asks = sum(m.yes_ask for m in ms)
            if asks < 1:
                out.append(Basket([(m, "yes", m.yes_ask) for m in ms], 1.0, "set",
                                  f"all {len(ms)} outcomes' YES cost {asks*100:.0f}c, one pays $1"))
            bids = sum(m.yes_bid for m in ms)
            if bids > 1 and all(m.no_ask is not None for m in ms):
                out.append(Basket([(m, "no", m.no_ask) for m in ms], float(len(ms) - 1), "set",
                                  f"YES bids add to {bids*100:.0f}c > $1: all NOs pay ${len(ms)-1}"))
        # ladders: "above X" markets in the same event
        ladder = sorted([m for m in ms if (m.raw or {}).get("strike_type") == "greater"
                         and (m.raw or {}).get("floor_strike") is not None],
                        key=lambda m: m.raw["floor_strike"])
        for i, lo in enumerate(ladder):
            for hi in ladder[i + 1:]:
                # only true ladders: same question, higher line (e.g. 'above 54.5' vs 'above 59.5'),
                # never different cities/teams that happen to share an event and a strike of 0
                if not (hi.raw["floor_strike"] > lo.raw["floor_strike"] and same_question(lo, hi)):
                    continue
                if hi.yes_bid is not None and lo.yes_ask is not None and hi.no_ask is not None \
                        and hi.yes_bid > lo.yes_ask:
                    out.append(Basket([(lo, "yes", lo.yes_ask), (hi, "no", hi.no_ask)], 1.0, "ladder",
                                      f"above {lo.raw['floor_strike']} @ {lo.yes_ask*100:.0f}c is cheaper than "
                                      f"above {hi.raw['floor_strike']} @ {hi.yes_bid*100:.0f}c"))
    good = []
    for b in out:
        n = max(1, math.floor(c["stake"] / max(b.cost_per_set(), 0.01)))
        n = min(n, config.MAX_CONTRACTS)
        if b.profit(n) / n >= c["min_profit_per_set"]:
            b.n = n
            good.append(b)
    good.sort(key=lambda b: -b.profit(b.n))
    return good


# ---------- (23 Nov) cross-event: 'wins by over N' vs 'wins' ----------

def find_cross(markets, all_markets=None):
    """'Chicago wins by over 9.5 points' can never be more likely than 'Chicago wins': the spread market
    is in a different Kalshi event (KXNFLSPREAD-... vs KXNFLGAME-...), so the ladder check above never
    compares them. If the spread's YES is bid above the win market's YES ask, buy YES 'wins' + NO 'wins by
    over N': if the team wins big the first pays, if it loses (or draws) the second pays, and if it wins by a
    little both pay - at least $1 back whatever happens. Same for football ('wins by more than 1.5 goals').
    Legs must both be liquid (in `markets`) with real two-sided prices - an empty book shows ask $1."""
    c = config.CROSS_ARB
    if not c["enabled"]:
        return []
    by_ticker = {m.ticker: m for m in markets}
    out = []
    for sp in markets:
        series = sp.event_ticker.split("-")[0]
        if not series.endswith("SPREAD"):
            continue
        suffix = sp.ticker.rsplit("-", 1)[-1]
        code = re.sub(r"\d+$", "", suffix)
        if code == suffix or not code:
            continue                       # not a 'team + line' market
        game = by_ticker.get(f"{series[:-6]}GAME-{sp.event_ticker.split('-', 1)[1]}-{code}")
        if game is None:
            continue
        prices = (game.yes_ask, game.yes_bid, sp.yes_bid, sp.no_ask)
        if any(p is None for p in prices) or not (0.01 < game.yes_ask < 0.99 and 0.01 < sp.no_ask < 0.99) \
                or game.yes_bid <= 0 or sp.yes_bid <= 0:
            continue
        if sp.yes_bid > game.yes_ask:
            b = Basket([(game, "yes", game.yes_ask), (sp, "no", sp.no_ask)], 1.0, "cross",
                       f"'{sp.title.split(' - ')[-1][:40]}' bid {sp.yes_bid*100:.0f}c > '{code} wins' ask "
                       f"{game.yes_ask*100:.0f}c")
            b.strategy = "cross_arb"
            out.append(b)
    good = []
    for b in out:
        n = min(config.MAX_CONTRACTS, max(1, math.floor(c["stake"] / max(b.cost_per_set(), 0.01))))
        if b.profit(n) / n >= c["min_profit_per_set"]:
            b.n = n
            good.append(b)
    good.sort(key=lambda b: -b.profit(b.n))
    return good


# ---------- (21 Dec) one-winner events: NO on every overpriced candidate ----------

def find_exclusive(markets, source, broker):
    """exclusive_arb: events Kalshi itself flags 'mutually_exclusive' (at most one outcome can come true - an
    election, an award, 'who will win', a final-score grid) where the YES bids of the liquid candidates add up to
    MORE than $1. Buying NO on k of them pays at least $(k-1) whatever happens (at most one of them can win), so
    the basket's profit is locked in: sum of (1 - NO ask) - $1 - fees. The arb bot only does this for complete
    sets it can verify itself (a game's home/away/tie, or a full temperature ladder); this one trusts Kalshi's
    one-winner flag, so it also works when the event has quiet candidates we can't trade (they don't need to be
    in the basket). Picks the k candidates that add most (cheapest NOs first) and keeps the k with the biggest
    locked profit. 'Over X' ladders (several can all come true) are never used, even if flagged.
    Structural, like arb / cross_arb / overround - the only bots with clean records - not a model."""
    c = config.EXCLUSIVE_ARB
    if not c["enabled"] or not hasattr(source, "get_event"):
        return []
    from .overround import is_exclusive
    by_event = {}
    for m in markets:
        by_event.setdefault(m.event_ticker, []).append(m)
    budget, out, checked = [c["max_lookups"]], [], []
    for ev, ms in by_event.items():
        if len(ms) < 2 or all((m.raw or {}).get("strike_type") in ("greater", "less") for m in ms):
            continue
        # real two-sided NO prices only: an empty book shows YES bid 0 / ask $1 (NO ask $1) - worth nothing here
        legs = sorted([m for m in ms if m.no_ask is not None and 0.01 < m.no_ask < 0.99 and (m.yes_bid or 0) > 0
                       and (m.raw or {}).get("strike_type") not in ("greater", "less")], key=lambda m: m.no_ask)
        if len(legs) < 2 or sum(1 - m.no_ask for m in legs[:c["max_legs"]]) <= 1.0:
            continue
        flag = is_exclusive(source, broker, ev, budget)
        checked.append((ev, flag))
        if not flag:
            continue
        best = None
        for k in range(2, min(len(legs), c["max_legs"]) + 1):
            chosen = legs[:k]
            b = Basket([(m, "no", m.no_ask) for m in chosen], float(k - 1), "exclusive",
                       f"{k} of {len(ms)} one-winner outcomes have YES bids adding to "
                       f"{sum(1 - m.no_ask for m in chosen)*100:.0f}c > $1: NO on all {k} pays at least ${k-1}")
            n = min(config.MAX_CONTRACTS, max(1, math.floor(c["stake"] / max(b.cost_per_set(), 0.01))))
            if b.profit(n) / n >= c["min_profit_per_set"] and (best is None or b.profit(n) > best.profit(best.n)):
                b.n, b.strategy = n, "exclusive_arb"
                best = b
        if best:
            out.append(best)
    out.sort(key=lambda b: -b.profit(b.n))
    print(f"  exclusive_arb: {len(checked)} events with YES bids over $1 "
          f"({sum(1 for _, f in checked if f)} flagged one-winner) -> {len(out)} baskets")
    return out


# ---------- (28 Dec) part-of-a-game totals vs the full-game total ----------

PART_TAGS = ("1H", "2H", "1Q", "1P", "TEAM")        # first half, second half, first quarter/period, one team


def _line(m):
    """The 'over N' number of a totals market: Kalshi's floor_strike, else read off the title ('Over 43.5')."""
    r = m.raw or {}
    if r.get("strike_type") not in (None, "greater"):
        return None
    if r.get("floor_strike") is not None:
        return float(r["floor_strike"])
    hit = re.findall(r"[Oo]ver ([\d]+(?:\.\d+)?)", m.title or "")
    return float(hit[-1]) if hit else None


def _parent_series(series):
    """KXNFL1HTOTAL / KXNFLTEAMTOTAL / KXNFL1HTEAMTOTAL -> KXNFLTOTAL (the full-game total of the same league)."""
    if not series.endswith("TOTAL") or series.count("TOTAL") != 1:
        return None
    head = series[:-5]
    stripped = head
    for tag in PART_TAGS:
        stripped = stripped.replace(tag, "")
    if stripped == head or not stripped:
        return None
    return stripped + "TOTAL"


def find_partial(markets, all_markets=None):
    """total_cross_arb: points/goals scored in PART of a game (first half, second half, one team) can never be more
    than in the whole game, so 'first half over 21.5' can never be more likely than 'full game over 21.5' - nor than
    'full game over 20.5'. The two sit in different Kalshi events (KXNFL1HTOTAL-... vs KXNFLTOTAL-...), so neither
    the ladder check nor cross_arb compares them. If the part market's YES is BID above the full-game YES ASK (with
    the part's line at or above the full-game line), buy YES full game + NO part: if the part goes over, the full
    game must too (YES pays); if the part stays under, NO pays - at least $1 back whatever the score, both paying if
    only the full game goes over. Structural (like arb / cross_arb), not a model. Both legs must be liquid with real
    two-sided prices - an empty book shows bid 0 / ask $1 and is never used."""
    c = config.TOTAL_CROSS_ARB
    if not c["enabled"]:
        return []
    full = {}
    for m in markets:
        series, _, game = m.event_ticker.partition("-")
        if series.endswith("TOTAL") and _parent_series(series) is None:
            ln = _line(m)
            if ln is not None:
                full.setdefault((series, game), []).append((ln, m))
    out, paired = [], 0
    for sub in markets:
        series, _, game = sub.event_ticker.partition("-")
        parent = _parent_series(series)
        if parent is None or (parent, game) not in full:
            continue
        paired += 1
        a = _line(sub)
        if a is None or sub.yes_bid is None or sub.no_ask is None or not (0 < sub.yes_bid and 0.01 < sub.no_ask < 0.99):
            continue
        best = None
        for b_line, g in full[(parent, game)]:
            if b_line > a + 1e-9 or g.yes_ask is None or g.yes_bid is None or not (0.01 < g.yes_ask < 0.99) \
                    or g.yes_bid <= 0:
                continue
            if sub.yes_bid > g.yes_ask and (best is None or g.yes_ask < best.yes_ask):
                best = g
        if best is None:
            continue
        b = Basket([(best, "yes", best.yes_ask), (sub, "no", sub.no_ask)], 1.0, "partial",
                   f"'{sub.title[:40]}' bid {sub.yes_bid*100:.0f}c > full game over {_line(best)} ask "
                   f"{best.yes_ask*100:.0f}c")
        b.strategy = "total_cross_arb"
        out.append(b)
    good = []
    for b in out:
        n = min(config.MAX_CONTRACTS, max(1, math.floor(c["stake"] / max(b.cost_per_set(), 0.01))))
        if b.profit(n) / n >= c["min_profit_per_set"]:
            b.n = n
            good.append(b)
    good.sort(key=lambda b: -b.profit(b.n))
    print(f"  total_cross_arb: {sum(len(v) for v in full.values())} full-game total lines, {paired} part-of-game "
          f"lines matched to them, {len(good)} baskets")
    return good
