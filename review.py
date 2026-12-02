"""
Track record + self-tuning for AI Market Watch.

  log_calls()  – records every buy / sell / trim / warning call with its price.
  evaluate()   – grades each call 1, 3, 5 and 10 trading days later, against the
                 stock's real move and against the S&P 500 (SPY).
  learn()      – once a day, re-weights each signal type by how often it has been
                 right. Signals that keep failing get less say in the rating and
                 have their alerts muted; ones that work get more say.
  feedback()   – plain-English notes on what's working and what should change.
  backfill()   – on the first run, replays the chart rules over the past year so
                 the track record isn't empty. (News can't be replayed, so news-
                 driven calls are only graded from the day they're made.)
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
HIST_FILE = ROOT / "history.json"
LEARN_FILE = ROOT / "learned.json"
HORIZONS = (1, 3, 5, 10)
H = "5"                     # main grading horizon (trading days)
COOLDOWN_DAYS = 7           # same ticker + same call isn't re-logged within this window

SELL_TYPES = {"SELL_WEAK_MKT_RALLY", "SELL_BREAKDOWN"}
LABELS = {
    "DIP_BUY": "Dip buy in an uptrend", "SELL_WEAK_MKT_RALLY": "Sell the bounce in a weak market",
    "SELL_BREAKDOWN": "Sell on breakdown (chips weak)",
    "GOLDEN_CROSS": "Golden cross (20 over 50)", "PULLBACK_20MA": "Pullback to 20-day MA",
    "PULLBACK_50MA": "Pullback to 50-day MA", "BREAKOUT": "Breakout on volume",
    "SUPPORT_BOUNCE": "Support bounce", "BUY_ZONE": "Rated 'Buy zone'",
    "EXT_DIP_TO_50MA": "Pre-market dip to 50-day MA", "DEATH_CROSS": "Death cross warning",
    "BREAKDOWN": "Support breakdown warning", "EXT_BELOW_SUPPORT": "Pre-market below support",
    "NEWS": "News sentiment",
}


def label(kind: str) -> str:
    if kind.startswith(("SELL:", "TRIM:")):
        a, cat = kind.split(":", 1)
        return f"{'Sell' if a == 'SELL' else 'Trim'} on {cat} news"
    return LABELS.get(kind, kind.replace("_", " ").title())


def side_of(kind: str) -> str:
    return "sell" if kind in SELL_TYPES or kind.startswith(("SELL:", "TRIM:")) else "buy"


# ───────────────────────── storage ─────────────────────────

def load_history() -> dict:
    if HIST_FILE.exists():
        return json.loads(HIST_FILE.read_text())
    return {"calls": [], "changelog": [], "last_learn": None, "last_weekly": None, "backfilled": False}


def save_history(h: dict) -> None:
    h["calls"] = h["calls"][-6000:]
    h["changelog"] = h["changelog"][-200:]
    HIST_FILE.write_text(json.dumps(h, separators=(",", ":")))


def load_learned() -> dict:
    if LEARN_FILE.exists():
        return json.loads(LEARN_FILE.read_text())
    return {"weights": {}, "muted": []}


def save_learned(l: dict) -> None:
    LEARN_FILE.write_text(json.dumps(l, indent=1, sort_keys=True))


# ───────────────────────── logging ─────────────────────────

def _candidates(s: dict) -> list[tuple[str, str]]:
    out = [(g["type"], g["text"]) for g in s["signals"] if g["side"] in ("buy", "sell")]
    if s["rating"] == "Buy zone":
        out.append(("BUY_ZONE", f"Rated Buy zone ({s['score']}/10)"))
    sl = s.get("sell") or {}
    if sl.get("level") in ("Sell / reduce", "Consider trimming"):
        kind = ("SELL:" if sl["level"].startswith("Sell") else "TRIM:") + sl.get("category", "news")
        out.append((kind, "; ".join(sl["reasons"])))
    return out


def log_calls(hist: dict, stocks: list[dict], market: str, source: str = "live") -> int:
    last = {}
    for c in hist["calls"]:
        last[(c["ticker"], c["type"])] = max(last.get((c["ticker"], c["type"]), ""), c["date"])
    added = 0
    for s in stocks:
        e = s.get("ext")
        price = e["price"] if e else s["close"]
        for kind, why in _candidates(s):
            prev = last.get((s["ticker"], kind))
            if prev and (pd.Timestamp(s["date"]) - pd.Timestamp(prev)).days < COOLDOWN_DAYS:
                continue
            last[(s["ticker"], kind)] = s["date"]
            hist["calls"].append({
                "ticker": s["ticker"], "type": kind, "side": side_of(kind), "date": s["date"],
                "price": price, "score": s["score"], "market": market,
                "news_adj": (s.get("news") or {}).get("adj", 0), "ext_move": e["move_pct"] if e else None,
                "why": why[:220], "source": source, "results": {},
            })
            added += 1
    return added


# ───────────────────────── grading ─────────────────────────

def evaluate(hist: dict, prices: dict[str, pd.DataFrame], last_bar_final: bool, bench: str = "SPY") -> None:
    b = prices.get(bench)
    for c in hist["calls"]:
        if len(c["results"]) == len(HORIZONS):
            continue
        df = prices.get(c["ticker"])
        if df is None:
            continue
        closes = df["Close"]
        n_ok = len(closes) if last_bar_final else len(closes) - 1   # ignore today's unfinished bar
        i0 = closes.index.searchsorted(pd.Timestamp(c["date"]).tz_localize(closes.index.tz), side="right")
        for k in HORIZONS:
            j = i0 + k - 1
            if str(k) in c["results"] or j >= n_ok:
                continue
            ret = (float(closes.iloc[j]) / c["price"] - 1) * 100
            ex = ret
            if b is not None:
                bc = b["Close"]
                bi = bc.index.searchsorted(pd.Timestamp(c["date"]).tz_localize(bc.index.tz), side="right")
                base = bc.iloc[max(bi - 1, 0)]
                if bi + k - 1 < len(bc):
                    ex = ret - (float(bc.iloc[bi + k - 1]) / float(base) - 1) * 100
            c["results"][str(k)] = {"ret": round(ret, 2), "ex": round(ex, 2),
                                    "on": closes.index[j].strftime("%Y-%m-%d")}


def right(c: dict, k: str = H) -> bool | None:
    r = c["results"].get(k)
    if r is None:
        return None
    return r["ret"] > 0 if c["side"] == "buy" else r["ret"] < 0


def stats(calls: list[dict], k: str = H) -> dict:
    g = [c for c in calls if k in c["results"]]
    if not g:
        return {"n": 0, "hits": 0, "hit": None, "avg": None, "ex": None}
    hits = sum(bool(right(c, k)) for c in g)
    return {"n": len(g), "hits": hits, "hit": hits / len(g),
            "avg": float(np.mean([c["results"][k]["ret"] for c in g])),
            "ex": float(np.mean([c["results"][k]["ex"] for c in g]))}


# ───────────────────────── self-tuning ─────────────────────────

def learn(hist: dict, learned: dict, cfg: dict, today: str) -> list[dict]:
    """Re-weight each signal type from its record. Runs at most once a day."""
    if hist.get("last_learn") == today:
        return []
    hist["last_learn"] = today
    lc = cfg.get("learning", {})
    min_n, mute_below, unmute_at = lc.get("min_samples", 8), lc.get("mute_below", 0.5), lc.get("unmute_at", 0.65)
    lo, hi, speed = lc.get("min_weight", 0.25), lc.get("max_weight", 1.75), lc.get("speed", 0.3)
    w, muted, changes = learned["weights"], set(learned["muted"]), []

    by_type = defaultdict(list)
    for c in hist["calls"]:
        by_type[c["type"]].append(c)
    # News sentiment is graded on whether its direction matched the 5-day move vs the market
    news_calls = [dict(c, side="buy" if c["news_adj"] > 0 else "sell",
                       results={H: {"ret": c["results"][H]["ex"], "ex": c["results"][H]["ex"]}})
                  for c in hist["calls"] if c.get("news_adj") and H in c["results"]]
    by_type["NEWS"] = news_calls

    for kind, calls in by_type.items():
        st = stats(calls)
        if st["n"] < min_n:
            continue
        old = w.get(kind, 1.0)
        target = float(np.clip(1 + 4 * (st["hit"] - 0.5), lo, hi))
        new = round(old + speed * (target - old), 2)
        why = f"right {st['hits']}/{st['n']} times ({st['hit']:.0%}) over {H} days, avg move {st['avg']:+.1f}%"
        if abs(new - old) >= 0.05:
            w[kind] = new
            changes.append({"date": today, "key": kind, "old": old, "new": new,
                            "text": f"{label(kind)}: weight {old:.2f} → {new:.2f} ({why})"})
        if kind != "NEWS" and new < mute_below and kind not in muted:
            muted.add(kind)
            changes.append({"date": today, "key": kind, "old": old, "new": new,
                            "text": f"Muted alerts for {label(kind)}: {why}. Still tracked; unmutes if it recovers."})
        elif kind in muted and new >= unmute_at:
            muted.discard(kind)
            changes.append({"date": today, "key": kind, "old": old, "new": new,
                            "text": f"Unmuted {label(kind)}: it's recovered ({why})."})
    learned["muted"] = sorted(muted)
    hist["changelog"].extend(changes)
    return changes


def feedback(hist: dict, learned: dict, cfg: dict) -> list[dict]:
    """Plain-English notes on what's working and what to change."""
    min_n = cfg.get("learning", {}).get("min_samples", 8)
    calls = hist["calls"]
    buys = [c for c in calls if c["side"] == "buy"]
    sells = [c for c in calls if c["side"] == "sell"]
    out = []

    def add(kind, text):
        out.append({"kind": kind, "text": text})

    sb, ss = stats(buys), stats(sells)
    if sb["n"]:
        add("good" if sb["hit"] >= 0.55 else "bad" if sb["hit"] < 0.45 else "info",
            f"Buy calls were right {sb['hit']:.0%} of the time ({sb['n']} graded), averaging {sb['avg']:+.1f}% "
            f"over {H} days ({sb['ex']:+.1f}% vs the S&P 500).")
    if ss["n"]:
        add("good" if ss["hit"] >= 0.55 else "bad" if ss["hit"] < 0.45 else "info",
            f"Sell/warning calls were right {ss['hit']:.0%} of the time ({ss['n']} graded): the stock moved "
            f"{ss['avg']:+.1f}% on average in the {H} days after.")

    by_type = defaultdict(list)
    for c in calls:
        by_type[c["type"]].append(c)
    ranked = sorted(((k, stats(v)) for k, v in by_type.items()), key=lambda x: -(x[1]["hit"] or 0))
    for kind, st in ranked:
        if st["n"] < min_n:
            continue
        wt = learned["weights"].get(kind, 1.0)
        if st["hit"] >= 0.6:
            add("good", f"{label(kind)} is working: right {st['hit']:.0%} of {st['n']} calls. Its weight is now {wt:.2f}.")
        elif st["hit"] < 0.45:
            muted = " Alerts for it are muted." if kind in learned["muted"] else ""
            add("bad", f"{label(kind)} is unreliable: right only {st['hit']:.0%} of {st['n']} calls. "
                       f"Weight cut to {wt:.2f}.{muted}")

    # Market regime
    bear = stats([c for c in buys if c["market"] == "Bearish"])
    bull = stats([c for c in buys if c["market"] == "Bullish"])
    if bear["n"] >= 5 and bear["avg"] < 0 and (not bull["n"] or bull["avg"] > bear["avg"]):
        add("change", f"Buys made while the market was Bearish averaged {bear['avg']:+.1f}% "
                      f"(vs {bull['avg'] if bull['n'] else 0:+.1f}% when Bullish). Suggest skipping buy signals in a Bearish market.")

    # Holding period
    hz = {k: stats(buys, str(k)) for k in HORIZONS}
    hz = {k: v for k, v in hz.items() if v["n"] >= min_n}
    if len(hz) >= 2:
        best = max(hz, key=lambda k: hz[k]["ex"])
        if hz[best]["ex"] > 0:
            add("info", f"Buy signals have worked best over a {best}-day hold ({hz[best]['ex']:+.1f}% vs the market).")
        else:
            add("change", f"Buy signals have trailed the S&P 500 at every holding period tested ({', '.join(f'{k}d' for k in hz)}). "
                          "Until that turns, treat buy alerts as 'worth a look', not 'buy now', and favour the signals marked as working.")

    # Gap-downs
    gaps = [c for c in buys if c.get("ext_move") is not None and c["ext_move"] <= -3]
    gs = stats(gaps)
    if gs["n"] >= 5 and gs["avg"] > 1:
        add("change", f"Stocks bought after a 3%+ pre-market drop recovered {gs['avg']:+.1f}% on average. "
                      "Gap-down penalty (extended_hours.max_penalty) may be too harsh; consider lowering it.")

    # News
    nw = learned["weights"].get("NEWS")
    if nw is not None and nw < 0.8:
        add("change", "News sentiment has pointed the wrong way more often than not. Its influence is reduced; "
                      "a smarter AI news reader would help here.")
    sell_news = stats([c for c in sells if c["type"].startswith(("SELL:", "TRIM:"))])
    if sell_news["n"] >= 5 and sell_news["hit"] < 0.45:
        add("change", f"News-driven sell calls were wrong {1 - sell_news['hit']:.0%} of the time (stocks recovered). "
                      "Suggest raising sell_signals.sell_points from 6 to 7.")

    pending = [label(k) for k, v in by_type.items() if stats(v)["n"] < min_n]
    if pending:
        add("info", f"Still gathering data on: {', '.join(sorted(pending)[:6])}"
                    f"{'…' if len(pending) > 6 else ''} (needs {min_n} graded calls each).")
    return out


# ───────────────────────── backfill ─────────────────────────

def backfill(hist: dict, prices: dict, cfg: dict, analyze, market_pulse, market_context, days: int = 230) -> int:
    """Replay the chart rules over past trading days so the record starts populated."""
    gauges = cfg["market"]
    ref = prices.get("SPY")
    if ref is None:
        return 0
    dates = ref.index[-days:-1]
    added = 0
    for d in dates:
        sub = {t: df.loc[:d] for t, df in prices.items()}
        mkt = market_pulse({g: sub[g] for g in gauges if g in sub}, gauges)["overall"]
        ctx = market_context(sub)
        stocks = []
        for t in cfg["watchlist"]:
            df = sub.get(t)
            if df is None or len(df) < 70 or df.index[-1] != d:
                continue
            stocks.append(analyze(t, df, cfg, ctx))
        added += log_calls(hist, stocks, mkt, source="backtest")
    hist["backfilled"] = True
    return added


# ───────────────────────── dashboard payload ─────────────────────────

def summary(hist: dict, learned: dict, cfg: dict) -> dict:
    calls = hist["calls"]
    graded = [c for c in calls if H in c["results"]]
    weeks = defaultdict(lambda: {"right": 0, "wrong": 0})
    for c in graded:
        wk = (pd.Timestamp(c["date"]) - pd.Timedelta(days=pd.Timestamp(c["date"]).weekday())).strftime("%Y-%m-%d")
        weeks[wk]["right" if right(c) else "wrong"] += 1
    week_rows = [{"week": k, **v} for k, v in sorted(weeks.items())][-26:]

    types = []
    by_type = defaultdict(list)
    for c in calls:
        by_type[c["type"]].append(c)
    for k, v in by_type.items():
        st = stats(v)
        types.append({"type": k, "label": label(k), "side": side_of(k), "n": st["n"],
                      "hit": round(st["hit"] * 100) if st["hit"] is not None else None,
                      "avg": round(st["avg"], 2) if st["avg"] is not None else None,
                      "weight": learned["weights"].get(k, 1.0), "muted": k in learned["muted"]})
    types.sort(key=lambda t: (-(t["n"] >= 1), -(t["hit"] or 0)))

    recent = sorted(calls, key=lambda c: c["date"], reverse=True)[:40]
    sb, ss = stats([c for c in calls if c["side"] == "buy"]), stats([c for c in calls if c["side"] == "sell"])
    live = [c for c in calls if c["source"] == "live"]
    return {
        "buy": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in sb.items()},
        "sell": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in ss.items()},
        "total": len(calls), "graded": len(graded), "live": len(live),
        "live_graded": sum(1 for c in live if H in c["results"]),
        "weeks": week_rows, "types": types,
        "recent": [{"date": c["date"], "ticker": c["ticker"], "label": label(c["type"]), "side": c["side"],
                    "price": c["price"], "source": c["source"], "why": c["why"],
                    "r": {k: v["ret"] for k, v in c["results"].items()},
                    "ok": right(c)} for c in recent],
        "feedback": feedback(hist, learned, cfg),
        "changelog": list(reversed(hist["changelog"][-25:])),
        "news_weight": learned["weights"].get("NEWS", 1.0),
    }


def weekly_message(summ: dict) -> str:
    b, s = summ["buy"], summ["sell"]
    lines = []
    if b["n"]:
        lines.append(f"Buys: {b['hit']:.0%} right ({b['n']}), avg {b['avg']:+.1f}% over 5d")
    if s["n"]:
        lines.append(f"Sells/warnings: {s['hit']:.0%} right ({s['n']})")
    week = [c for c in summ["changelog"] if c["date"] >= (pd.Timestamp.now() - pd.Timedelta(days=7)).strftime("%Y-%m-%d")]
    if week:
        lines.append("Auto-adjusted: " + "; ".join(c["text"].split(":")[0] for c in week[:4]))
    todo = [f["text"] for f in summ["feedback"] if f["kind"] in ("change", "bad")][:3]
    lines += ["→ " + t for t in todo]
    return "\n".join(lines) or "Not enough graded calls yet."


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
