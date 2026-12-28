"""Main loop: scan markets -> settle finished bets -> look for signals -> apply risk limits -> paper-buy."""
import argparse
import contextlib
import io
import sys
import threading
import time

from . import config, risk, strategies
from .broker import PaperBroker, connect
from .models import Signal


class Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st in self.streams:
            st.write(s)

    def flush(self):
        for st in self.streams:
            st.flush()


def make_source(name):
    if name == "kalshi":
        from .exchanges.kalshi import KalshiData
        return KalshiData()
    if name == "sim":
        from .exchanges.simulated import SimulatedData
        return SimulatedData()
    if name == "betfair":
        from .exchanges.betfair import BetfairData
        return BetfairData()
    raise SystemExit(f"unknown source {name}")


def step(source, broker, verbose=True):
    now = source.now()
    from . import manager
    manager.apply_overrides(broker.db)
    manager.review(broker.db, now)
    markets = source.list_open_markets()
    weather_markets = []
    if config.WEATHER["enabled"] and hasattr(source, "list_series_markets"):
        from . import weather
        try:
            weather_markets = weather.fetch_markets(source)
        except Exception as e:
            print(f"  ! weather markets: {e}")
    by_ticker = {m.ticker: m for m in markets}
    for m in weather_markets:
        by_ticker[m.ticker] = m

    for t, status, payout in broker.settle(set(by_ticker)):
        pnl = payout - t["cost"] - t["fee"]
        print(f"  {'WIN ' if status == 'won' else status.upper():5} {pnl:+8.2f}  {t['strategy']:14} {t['side'].upper()} {t['title'][:60]}")

    weather_tickers = {m.ticker for m in weather_markets}
    tradable = [m for m in markets if risk.market_ok(m) and m.ticker not in weather_tickers]
    broker.record_snapshots(tradable, now)
    broker.update_marks(by_ticker)

    from . import extra, extra2, extra4
    signals = []
    for m in tradable:
        for strat in strategies.ALL + extra.PER_MARKET + extra2.PER_MARKET + extra4.PER_MARKET:
            s = strat(m, now, broker)
            if s:
                signals.append(s)
    if weather_markets:
        from . import weather
        signals += weather.signals([m for m in weather_markets if risk.market_ok(m)], now, broker)
    if config.CRYPTO["enabled"]:
        from . import crypto
        signals += crypto.signals(tradable, now, broker)
    if config.NOWCAST["enabled"]:
        from . import nowcast
        signals += nowcast.signals(source, now, broker, ok=risk.market_ok)
    if config.SHARP["enabled"]:
        from . import sharp
        signals += sharp.signals(tradable, now, broker)
        signals += sharp.extra_signals(tradable, markets, now, broker)
    if config.OVERROUND["enabled"]:
        from . import overround
        signals += overround.signals(source, markets, now, broker, ok=risk.market_ok)
    signals += extra.group_signals(tradable, markets, now, source, broker, risk.market_ok)
    signals += extra2.group_signals(tradable, markets, now)
    signals += extra4.group_signals(tradable, now)
    from . import extra3
    signals += extra3.group_signals(tradable, markets, now, source, broker, risk.market_ok)
    from . import extra5          # (30 Nov) bookmaker lines from ESPN: totals, college spreads, moneylines; (7 Dec) football goals
    signals += extra5.group_signals(tradable, markets, now)
    if config.WHALE["enabled"]:
        from . import whales
        signals += whales.signals(source, by_ticker, now, broker, ok=risk.market_ok)
    from . import shadow
    try:
        shadow.run(broker.db, source, tradable, now, set(by_ticker))
        signals += shadow.live_signals(broker.db, tradable, now)
    except Exception as e:
        print(f"  ! shadow variants: {e}")
    signals.sort(key=lambda s: s.edge, reverse=True)

    open_rows = broker.open_trades()
    open_tickers = {r["ticker"] for r in open_rows}
    open_events, by_strat, by_game = {}, {}, {}
    for r in open_rows:
        ek = (r["strategy"], r["event_ticker"])
        open_events[ek] = open_events.get(ek, 0) + 1
        by_strat[r["strategy"]] = by_strat.get(r["strategy"], 0) + 1
        gk = (r["strategy"], _game(r["event_ticker"]))
        by_game[gk] = by_game.get(gk, 0) + 1

    placed = 0
    from . import arb
    baskets = (arb.find(tradable, markets) if config.ARB["enabled"] else []) + arb.find_cross(tradable, markets)
    try:      # (21 Dec) exclusive_arb: NO baskets on Kalshi-flagged one-winner events whose YES bids add to > $1
        baskets += arb.find_exclusive(tradable, source, broker)
    except Exception as e:
        print(f"  ! exclusive_arb: {e}")
    try:      # (28 Dec) total_cross_arb: first half / one team 'over N' vs the full-game 'over N'
        baskets += arb.find_partial(tradable, markets)
    except Exception as e:
        print(f"  ! total_cross_arb: {e}")
    if baskets:
        for b in baskets:
            strat = getattr(b, "strategy", "arb")      # (23 Nov) cross_arb baskets: spread vs win markets
            if any(m.ticker in open_tickers for m, _, _ in b.legs):
                continue
            cap = getattr(config, config.STRATEGY_CONFIG[strat]).get("max_open")
            if cap and by_strat.get(strat, 0) + len(b.legs) > cap:
                continue
            if len(open_tickers) + len(b.legs) > config.MAX_OPEN_POSITIONS:
                break
            n, ok_all = b.n, True
            if sum(n * p + source.fee(n, p) for _, _, p in b.legs) > broker.cash():
                continue
            per_leg_edge = b.profit(n) / n / len(b.legs)
            for m, side, p in b.legs:
                sig = Signal(m, side, p, p + per_leg_edge, per_leg_edge, strat, b.note)
                if broker.buy(sig, n):
                    open_tickers.add(m.ticker)
                    open_events[(strat, m.event_ticker)] = open_events.get((strat, m.event_ticker), 0) + 1
                    by_strat[strat] = by_strat.get(strat, 0) + 1
            placed += len(b.legs)
            print(f"  ARB  {n:4d} sets, locked profit ~${b.profit(n):.2f}  [{b.kind}] {b.legs[0][0].title[:50]}  ({b.note})")
    for s in signals:
        cap = _game_cap(s.strategy)      # (2 Nov) optional per-game cap: props/spreads/totals of one match are one bet
        gk = (s.strategy, _game(s.market.event_ticker))
        if cap and by_game.get(gk, 0) >= cap:
            continue
        n, why = risk.size_and_check(s, broker, now, open_tickers, open_events, len(open_tickers), by_strat)
        if not n:
            if why in ("max open positions", "daily loss limit hit"):
                break
            continue
        if broker.buy(s, n):
            placed += 1
            open_tickers.add(s.market.ticker)
            ek = (s.strategy, s.market.event_ticker)
            open_events[ek] = open_events.get(ek, 0) + 1
            by_strat[s.strategy] = by_strat.get(s.strategy, 0) + 1
            by_game[gk] = by_game.get(gk, 0) + 1
            print(f"  BUY  {n:4d} x {s.side.upper():3} @ {s.price*100:4.1f}c  edge {s.edge*100:4.1f}c  "
                  f"[{s.strategy}] {s.market.title[:50]}  ({s.reason})")

    broker.record_equity(now)
    if source.name == "kalshi":
        try:
            from . import cryptobots
            cryptobots.run(broker.db, now)
        except Exception as e:
            print(f"  ! crypto bots: {e}")
    if verbose:
        print(f"[{now:%Y-%m-%d %H:%M}] markets {len(markets)}, tradable {len(tradable)}, signals {len(signals)}, "
              f"new bets {placed}, open {len(open_tickers)} | cash ${broker.cash():,.2f}  equity ${broker.equity():,.2f}")


def _game(event_ticker):
    """The match/day part of an event ticker: KXNFLTD-26NOV02CHISEA and KXNFLSPREAD-26NOV02CHISEA -> 26NOV02CHISEA."""
    parts = event_ticker.split("-", 1)
    return parts[1] if len(parts) > 1 else event_ticker


def _game_cap(strategy):
    block = getattr(config, config.STRATEGY_CONFIG.get(strategy, ""), None)
    return block.get("max_per_game") if isinstance(block, dict) else None


def main():
    ap = argparse.ArgumentParser(description="Paper-trading prediction-market bot")
    ap.add_argument("--source", default="kalshi", choices=["kalshi", "sim", "betfair"],
                    help="kalshi = live public Kalshi prices (default); sim = offline simulator for testing")
    ap.add_argument("--loops", type=int, default=0, help="stop after N scans (0 = run forever)")
    ap.add_argument("--db", default=None, help="database file (default from config)")
    ap.add_argument("--snapshots", default=None, help="separate file for price history (cloud setup)")
    ap.add_argument("--dashboard", action="store_true", help="also serve the dashboard on http://localhost:8050")
    args = ap.parse_args()

    db_path = args.db or (config.DB_PATH if args.source != "sim" else "predbot_sim.db")
    source = make_source(args.source)
    db = connect(db_path, args.snapshots)
    broker = PaperBroker(db, source)
    # one-off clean-up (13 Oct): the first maths-hunter run mistook unrelated rain markets for
    # price ladders. Those weren't real arbitrage, so remove them from the record.
    if not db.execute("SELECT 1 FROM meta WHERE k='fix_arb_sets'").fetchone():
        # second clean-up: 'complete sets' that were missing a quiet Tie market
        n = db.execute("DELETE FROM trades WHERE strategy='arb' AND reason LIKE 'all %'").rowcount
        db.execute("INSERT INTO meta VALUES ('fix_arb_sets', ?)", (str(n),))
        db.commit()
        if n:
            print(f"  (removed {n} bogus 'complete set' bets)")
    if not db.execute("SELECT 1 FROM meta WHERE k='fix_rain_arb'").fetchone():
        n = db.execute("DELETE FROM trades WHERE strategy='arb' AND ticker LIKE 'KXRAIN-%'").rowcount
        db.execute("INSERT INTO meta VALUES ('fix_rain_arb', ?)", (str(n),))
        db.commit()
        if n:
            print(f"  (removed {n} bogus rain 'arbitrage' bets)")
    if not db.execute("SELECT 1 FROM meta WHERE k='fix_sharp_match'").fetchone():
        n = db.execute("DELETE FROM trades WHERE strategy='sharp' AND opened_at < '2026-10-15T10:40'").rowcount
        db.execute("INSERT INTO meta VALUES ('fix_sharp_match', ?)", (str(n),))
        db.commit()
        if n:
            print(f"  (removed {n} mis-matched Pinnacle bets)")
    if not db.execute("SELECT 1 FROM meta WHERE k='fix_new6'").fetchone():
        n = db.execute("DELETE FROM trades WHERE strategy IN ('draw_model','ladder_smooth','field_power') "
                       "AND opened_at < '2026-10-15T17:45'").rowcount
        db.execute("INSERT INTO meta VALUES ('fix_new6', ?)", (str(n),))
        db.commit()
        if n:
            print(f"  (removed {n} bets from the first, faulty run of three new bots)")
    if not db.execute("SELECT 1 FROM meta WHERE k='fix_inplay'").fetchone():
        n = db.execute("DELETE FROM trades WHERE strategy='goals_poisson' AND opened_at < '2026-10-15T18:10'").rowcount
        db.execute("INSERT INTO meta VALUES ('fix_inplay', ?)", (str(n),))
        db.commit()
        if n:
            print(f"  (removed {n} goals bets placed on games already in play)")
    if not db.execute("SELECT 1 FROM meta WHERE k='fix_sharp_inplay'").fetchone():
        # 19 Oct: the Pinnacle bots compared hours-old pre-match odds with live in-play prices. Those bets stay
        # in the pot (the money was really 'lost'), but move to their own label so the fixed bots start clean.
        n = db.execute("UPDATE trades SET strategy = strategy || '_inplay_bug' WHERE strategy IN "
                       "('sharp','sharp_spread','sharp_draw') AND opened_at < '2026-10-19T12:00' AND "
                       "(julianday(close_time) - julianday(opened_at)) * 24 < 4.5").rowcount
        db.execute("INSERT INTO meta VALUES ('fix_sharp_inplay', ?)", (str(n),))
        db.commit()
        if n:
            print(f"  (relabelled {n} Pinnacle bets placed on games already in play)")
    if not db.execute("SELECT 1 FROM meta WHERE k='fix_espn_total_juice'").fetchone():
        # 30 Nov: espn_total's first hour treated the bookmaker's line as a 50/50 point and ignored the over/under
        # prices (which matter a lot in hockey). Those bets stay in the pot, under their own label.
        n = db.execute("UPDATE trades SET strategy = 'espn_total_v0' WHERE strategy = 'espn_total' "
                       "AND opened_at < '2026-11-30T06:24'").rowcount
        db.execute("INSERT INTO meta VALUES ('fix_espn_total_juice', ?)", (str(n),))
        db.commit()
        if n:
            print(f"  (relabelled {n} early espn_total bets placed before the over/under-price fix)")
    if not db.execute("SELECT 1 FROM meta WHERE k='fix_overround_inplay'").fetchone():
        # 14 Dec: overround had no kick-off check and bet on 10 football/F1 markets already under way (e.g. a
        # 'final score 0-3' market at 21:00 with Schalke 3-0 up). They stay in the pot under their own label.
        tickers = ("KXUCLSCORE-26DEC08ROMSPO-ROM2SPO1", "KXUCLSCORE-26DEC09RBBCOM-RBB1COM1",
                   "KXUCL1HSCORE-26DEC09RBBCOM-RBB0COM0", "KXUCLSCORE-26DEC09VFBLIL-VFB1LIL1",
                   "KXUCL1HSCORE-26DEC09PSVATM-PSV0ATM0", "KXUCL1HSCORE-26DEC09ASKFEN-ASK0FEN0",
                   "KXUCL1HSCORE-26DEC09RCLBOG-RCL0BOG0", "KXUCL1HSCORE-26DEC09BVBINT-BVB0INT0",
                   "KXBUNDESLIGASCORE-26DEC11HSVSCH-HSV0SCH3", "KXF1POLE-LUSA26-ANT")
        n = db.execute(f"UPDATE trades SET strategy = 'overround_inplay_bug' WHERE strategy = 'overround' AND "
                       f"ticker IN ({','.join('?' * len(tickers))})", tickers).rowcount
        db.execute("INSERT INTO meta VALUES ('fix_overround_inplay', ?)", (str(n),))
        db.commit()
        if n:
            print(f"  (relabelled {n} overround bets placed on games already under way)")
    print(f"Paper trading on {source.name} | db {db_path} | start ${broker.start:,.2f} | Ctrl+C to stop")

    if args.dashboard:
        from .dashboard import serve
        threading.Thread(target=serve, args=(db_path,), daemon=True).start()

    i = 0
    try:
        while True:
            i += 1
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(Tee(sys.stdout, buf)):
                    step(source, broker)
            except Exception as e:      # keep running through network errors etc.
                print(f"  ! scan failed: {e}")
                buf.write(f"  ! scan failed: {e}\n")
            try:   # keep the last scan's log in the database so it can be read without GitHub access
                db.execute("INSERT OR REPLACE INTO meta VALUES ('last_scan_log', ?)", (buf.getvalue()[-20000:],))
                db.commit()
            except Exception:
                pass
            if args.loops and i >= args.loops:
                break
            if args.source != "sim":
                time.sleep(config.LOOP_SECONDS)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
