#!/usr/bin/env python3
"""
AI Market Watch — background monitor.

Each run:
  1. Pulls daily prices for the watchlist + market gauges.
  2. Computes 20/50-day moving averages, RSI and swing-based support/resistance.
  3. Flags buy setups (golden cross, pullback to a rising MA, breakout over
     resistance on volume, bounce at support) and warnings (death cross,
     breakdown below support, running into resistance).
  4. Pulls AI / market news, scores how likely each headline is to move the
     watchlist, and tags the tickers it mentions.
  5. Pushes anything new to your phone via ntfy and rebuilds the dashboard
     in docs/ (served by GitHub Pages).

Signals are mechanical technical rules, not financial advice.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote_plus

import feedparser
import numpy as np
import pandas as pd
import requests
import yaml
import yfinance as yf

import review

# Learned multipliers per signal type (from review.learn). 1.0 = untouched.
WEIGHTS: dict[str, float] = {}


def W(kind: str) -> float:
    return WEIGHTS.get(kind, 1.0)

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "state.json"
DOCS = ROOT / "docs"
TEMPLATE = ROOT / "dashboard_template.html"

UA = {"User-Agent": "Mozilla/5.0 (ai-market-watch)"}


# ───────────────────────── helpers ─────────────────────────

def load_config() -> dict:
    with open(ROOT / "config.yaml") as f:
        return yaml.safe_load(f)


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            pass
    return {"seen_news": [], "sent_signals": [], "first_run": True}


def save_state(state: dict) -> None:
    state["seen_news"] = state["seen_news"][-3000:]
    state["sent_signals"] = state["sent_signals"][-1000:]
    state["first_run"] = False
    STATE_FILE.write_text(json.dumps(state, indent=1))


def h(s: str) -> str:
    return hashlib.sha1(s.encode()).hexdigest()[:16]


def pct(a: float, b: float) -> float:
    return (a / b - 1.0) * 100.0 if b else 0.0


def r2(x):
    return None if x is None or (isinstance(x, float) and np.isnan(x)) else round(float(x), 2)


# ───────────────────────── prices & technicals ─────────────────────────

def fetch_prices(tickers: list[str]) -> dict[str, pd.DataFrame]:
    raw = yf.download(tickers, period="2y", interval="1d", group_by="ticker",
                      auto_adjust=True, progress=False, threads=True)
    out = {}
    for t in tickers:
        try:
            df = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
            df = df.dropna(subset=["Close"])
            if len(df) >= 60:
                out[t] = df
        except KeyError:
            print(f"[warn] no price data for {t}", file=sys.stderr)
    return out


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def find_levels(df: pd.DataFrame, window: int, lookback: int, merge_pct: float = 1.5):
    """Swing highs/lows clustered into price levels, strongest first."""
    d = df.tail(lookback)
    highs, lows = d["High"].values, d["Low"].values
    pivots = []
    for i in range(window, len(d) - window):
        if highs[i] == highs[i - window:i + window + 1].max():
            pivots.append(highs[i])
        if lows[i] == lows[i - window:i + window + 1].min():
            pivots.append(lows[i])
    pivots.sort()
    clusters: list[list[float]] = []
    for p in pivots:
        if clusters and pct(p, np.mean(clusters[-1])) <= merge_pct:
            clusters[-1].append(p)
        else:
            clusters.append([p])
    return [{"price": float(np.mean(c)), "touches": len(c)} for c in clusters]


def market_context(prices: dict[str, pd.DataFrame]) -> dict:
    """Broad-market facts the signal rules depend on (all from completed daily bars)."""
    out = {}
    for t in ("SPY", "QQQ", "SMH"):
        d = prices.get(t)
        if d is None or len(d) < 55:
            continue
        c = d["Close"]
        out[f"{t.lower()}_a20"] = bool(c.iloc[-1] > c.rolling(20).mean().iloc[-1])
        out[f"{t.lower()}_a50"] = bool(c.iloc[-1] > c.rolling(50).mean().iloc[-1])
        out[f"{t.lower()}_r5"] = float(pct(c.iloc[-1], c.iloc[-6]))
    return out


def to_rating(score: float) -> str:
    return ("Buy zone" if score >= 8 else "Watch" if score >= 6
            else "Wait" if score >= 4 else "Avoid")


def analyze(ticker: str, df: pd.DataFrame, cfg: dict, mkt: dict | None = None) -> dict:
    s = cfg["signals"]
    c, v = df["Close"], df["Volume"]
    sma20, sma50 = c.rolling(20).mean(), c.rolling(50).mean()
    r = rsi(c)
    r2s = rsi(c, 2)                                       # 2-day RSI: short-term oversold/overbought
    vol20 = v.rolling(20).mean()
    mkt = mkt or {}

    close, prev = float(c.iloc[-1]), float(c.iloc[-2])
    low = float(df["Low"].iloc[-1])
    m20, m50 = float(sma20.iloc[-1]), float(sma50.iloc[-1])
    p20, p50 = float(sma20.iloc[-2]), float(sma50.iloc[-2])
    slope50 = pct(m50, float(sma50.iloc[-11]))           # 10-day change in the 50MA
    rsi_now = float(r.iloc[-1])
    rsi2 = float(r2s.iloc[-1])
    chg5 = pct(close, float(c.iloc[-6]))
    vs20 = pct(close, m20)
    spy_weak = mkt.get("spy_a20") is False                 # S&P below its 20-day MA
    spy_down_week = mkt.get("spy_r5", 0) < 0
    mkt_bull = mkt.get("spy_a50") and mkt.get("qqq_a50")
    chips_weak = mkt.get("smh_a50") is False
    vol_ratio = float(v.iloc[-1] / vol20.iloc[-1]) if vol20.iloc[-1] else 0.0
    bar_date = df.index[-1].strftime("%Y-%m-%d")

    # Levels are computed without the last 2 bars so a breakout can't define its own level.
    levels = find_levels(df.iloc[:-2], s["pivot_window"], s["lookback_days"])
    strong = [l for l in levels if l["touches"] >= 2]
    levels = strong or levels  # prefer levels price has respected more than once
    above = [l for l in levels if l["price"] > close]
    below = [l for l in levels if l["price"] < close]
    res = min(above, key=lambda l: l["price"]) if above else None
    sup = max(below, key=lambda l: l["price"]) if below else None
    # Level just crossed today (for breakout / breakdown checks)
    crossed_up = [l for l in levels if prev <= l["price"] < close]
    crossed_dn = [l for l in levels if close < l["price"] <= prev]

    uptrend = m20 > m50 and close > m50 and slope50 > 0
    downtrend = m20 < m50 and close < m50 and slope50 < 0
    trend = "Uptrend" if uptrend else "Downtrend" if downtrend else "Sideways"

    sig = []

    def add(kind, side, strength, text):
        sig.append({"type": kind, "side": side, "strength": strength, "text": text,
                    "id": f"{ticker}:{kind}:{bar_date}"})

    # Rules below were kept only if they were right >50% of the time over 5 trading days
    # on BOTH the older 60% and the most recent 40% of 5 years of data for this watchlist.
    # "buy"/"sell" signals are graded calls; "warn"/"info" are context only.

    # ── BUY: dip inside an uptrend while the whole market had a down week (64% / 64%)
    if uptrend and rsi2 < 20 and spy_down_week:
        add("DIP_BUY", "buy", 3, f"Uptrend stock oversold short-term (2-day RSI {rsi2:.0f}) after a down week for the "
                                 f"S&P. Historically one of the better add-on spots (right ~64% over 5 days).")
    # ── BUY: pullback to the rising 20-day MA, only when the broad market is healthy (58% / 59%)
    if uptrend and abs(pct(low, m20)) <= s["ma_touch_pct"] and close >= m20 * 0.99:
        if mkt_bull:
            add("PULLBACK_20MA", "buy", 2, f"Pulled back to the rising 20-day MA (${m20:.2f}) with the market above its "
                                           f"50-day. Add-on zone (right ~58% over 5 days).")
        else:
            add("PULLBACK_20MA_WEAKMKT", "info", 0, f"At the rising 20-day MA (${m20:.2f}), but the market is below its "
                                                    f"50-day, so this setup has been unreliable. Wait.")

    # ── SELL: relief bounce in a weak market (61% / 74%), or overbought in a weak market (57% / 61%)
    if spy_weak and chg5 > 5 and (vs20 < 0 or rsi2 > 90):
        why = (f"still below its 20-day MA (${m20:.2f})" if vs20 < 0 else f"2-day RSI {rsi2:.0f}, overbought")
        add("SELL_WEAK_MKT_RALLY", "sell", 3, f"Up {chg5:.0f}% in 5 days, {why}, while the S&P is below its 20-day MA. "
                                              f"These bounces have usually faded: consider trimming into strength.")
    # ── SELL: support breakdown while chip stocks are weak, before it's already crashed (55% / 59%)
    if crossed_dn:
        lvl = min(crossed_dn, key=lambda l: l["price"])
        if chips_weak and vs20 > -3:
            add("SELL_BREAKDOWN", "sell", 3, f"Closed below support ${lvl['price']:.2f} with semiconductors below their "
                                             f"50-day MA. Short-term sell signal (right ~55-59% over 5 days).")
        else:
            add("BREAKDOWN", "warn", 2, f"Closed below support ${lvl['price']:.2f}. On its own this has been a coin "
                                        f"flip, so treat it as a caution, not a sell.")

    # ── Context only (each tested at or below 50% as a stand-alone call)
    if p20 <= p50 and m20 > m50:
        add("GOLDEN_CROSS", "info", 0, f"20-day MA crossed above the 50-day. Unreliable alone; wait for a dip.")
    if p20 >= p50 and m20 < m50:
        add("DEATH_CROSS", "warn", 2, f"20-day MA crossed below the 50-day (${m20:.2f} < ${m50:.2f}). Trend weakening.")
    if crossed_up:
        lvl = max(crossed_up, key=lambda l: l["price"])
        add("BREAKOUT", "info", 0, f"Crossed resistance ${lvl['price']:.2f} ({vol_ratio:.1f}× volume). Breakouts have been "
                                   f"a coin flip here; better entries come on the next dip.")
    if res and abs(pct(res["price"], close)) <= s["near_level_pct"] * 0.75 and res["touches"] >= 2:
        add("NEAR_RESISTANCE", "info", 1, f"Running into resistance ${res['price']:.2f} ({res['touches']} touches). Usually a poor spot to add.")
    if rsi_now >= 75:
        add("OVERBOUGHT", "info", 1, f"RSI {rsi_now:.0f}: stretched. Better adds usually come on a pullback.")

    # Overall buy rating (0-10)
    score = 5.0
    score += 2 if uptrend else -2 if downtrend else 0
    score += sum(x["strength"] * W(x["type"]) for x in sig if x["side"] == "buy")
    score -= sum(x["strength"] * W(x["type"]) for x in sig if x["side"] in ("warn", "sell"))
    score -= 1.5 if rsi_now >= 75 else 0
    score -= 1 if (res and pct(res["price"], close) < 2) else 0
    score += 1 if (sup and pct(close, sup["price"]) < 3 and not downtrend) else 0
    score = max(0, min(10, score))
    if not any(x["side"] == "buy" for x in sig):
        score = min(score, 7.9)          # "Buy zone" only when a tested buy signal is active
    rating = to_rating(score)

    spark = [r2(x) for x in c.tail(60).tolist()]
    return {
        "ticker": ticker, "close": r2(close), "chg_pct": r2(pct(close, prev)),
        "sma20": r2(m20), "sma50": r2(m50), "vs20": r2(pct(close, m20)), "vs50": r2(pct(close, m50)),
        "rsi": r2(rsi_now), "vol_ratio": r2(vol_ratio), "trend": trend,
        "chg5": r2(chg5), "rsi2": r2(rsi2),
        "support": r2(sup["price"]) if sup else None, "support_touches": sup["touches"] if sup else 0,
        "resistance": r2(res["price"]) if res else None, "resistance_touches": res["touches"] if res else 0,
        "signals": sig, "score": round(score, 1), "rating": rating, "date": bar_date, "spark": spark,
        "sma20_spark": [r2(x) for x in sma20.tail(60).tolist()],
        "sma50_spark": [r2(x) for x in sma50.tail(60).tolist()],
    }


def market_pulse(data: dict[str, pd.DataFrame], gauges: dict) -> dict:
    rows, pts = [], 0
    for t, name in gauges.items():
        if t not in data:
            continue
        c = data[t]["Close"]
        close, m20, m50 = c.iloc[-1], c.rolling(20).mean().iloc[-1], c.rolling(50).mean().iloc[-1]
        p = (close > m20) + (close > m50) + (m20 > m50)
        pts += p
        rows.append({"ticker": t, "name": name, "close": r2(close), "chg_pct": r2(pct(close, c.iloc[-2])),
                     "vs20": r2(pct(close, m20)), "vs50": r2(pct(close, m50)),
                     "state": ["Bearish", "Weak", "Mixed", "Bullish"][int(p)]})
    mx = 3 * max(len(rows), 1)
    overall = "Bullish" if pts >= mx * 0.75 else "Bearish" if pts <= mx * 0.25 else "Mixed"
    return {"overall": overall, "gauges": rows}


# ───────────────────────── extended hours & overnight ─────────────────────────

def et_now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="America/New_York")


def session_now() -> str:
    n = et_now()
    if n.weekday() >= 5:
        return "Weekend"
    m = n.hour * 60 + n.minute
    return ("Pre-market" if 240 <= m < 570 else "Regular" if 570 <= m < 960
            else "After-hours" if 960 <= m < 1200 else "Overnight")


def fetch_extended(tickers: list[str], daily: dict[str, pd.DataFrame]) -> dict[str, dict]:
    """Latest pre-market / after-hours price vs the last regular-session close.

    Yahoo carries 4:00-9:30 ET pre-market and 16:00-20:00 ET after-hours trades.
    Outside those hours this returns the last extended-hours print, which is still
    the best read on where a stock will open.
    """
    if session_now() == "Regular":
        return {}
    try:
        raw = yf.download(tickers, period="5d", interval="5m", prepost=True, group_by="ticker",
                          progress=False, threads=True)
    except Exception as e:
        print(f"[warn] extended-hours download failed: {e}", file=sys.stderr)
        return {}
    out = {}
    for t in tickers:
        try:
            df = (raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw).dropna(subset=["Close"])
            reg = df.between_time("09:30", "15:55")
            if df.empty or reg.empty:
                continue
            last_reg = reg.index[-1]
            ext = df[df.index > last_reg]
            if ext.empty:
                continue
            base = float(reg["Close"].iloc[-1])
            d = daily.get(t)
            if d is not None and d.index[-1].date() == last_reg.date():
                base = float(d["Close"].iloc[-1])          # official close when we have it
            ts = ext.index[-1]
            label = "Pre-market" if ts.date() > last_reg.date() and ts.time() < pd.Timestamp("09:30").time() else "After-hours"
            price = float(ext["Close"].iloc[-1])
            out[t] = {"label": label, "price": r2(price), "base": r2(base), "move_pct": r2(pct(price, base)),
                      "high": r2(ext["High"].max()), "low": r2(ext["Low"].min()),
                      "volume": int(ext["Volume"].sum()), "time": ts.strftime("%a %H:%M ET"),
                      "date": ts.strftime("%Y-%m-%d")}
        except Exception as e:
            print(f"[warn] extended-hours {t}: {e}", file=sys.stderr)
    return out


def apply_extended(stock: dict, ext: dict | None, cfg: dict) -> None:
    """Factor the pre-market / after-hours move into the rating and levels."""
    stock["chart_score"] = stock["score"]
    stock["ext"], stock["ext_adj"] = ext, 0.0
    if not ext:
        return
    ec = cfg.get("extended_hours", {})
    m, px = ext["move_pct"], ext["price"]
    # Gap-downs hurt more than gap-ups help: a gap-up is good news but a worse entry price.
    adj = max(-ec.get("max_penalty", 2.5), m / 2) if m < 0 else min(ec.get("max_boost", 1.0), m / 4)
    stock["ext_adj"] = round(adj, 1)
    stock["score"] = round(max(0.0, min(10.0, stock["score"] + adj)), 1)
    stock["rating"] = to_rating(stock["score"])
    stock["ext_vs20"], stock["ext_vs50"] = r2(pct(px, stock["sma20"])), r2(pct(px, stock["sma50"]))

    def add(kind, side, strength, text):
        stock["signals"].append({"type": kind, "side": side, "strength": strength, "text": text,
                                 "id": f"{stock['ticker']}:{kind}:{ext['date']}"})
    lbl, close = ext["label"].lower(), stock["close"]
    sup, res = stock["support"], stock["resistance"]
    # Yesterday's breakout is void if extended trading has already fallen back under the level.
    if sup and px < sup:
        failed = [g for g in stock["signals"] if g["type"].startswith("BREAKOUT")]
        for g in failed:
            stock["signals"].remove(g)
            if g["side"] == "buy":
                stock["score"] = round(max(0.0, stock["score"] - g["strength"]), 1)
        stock["rating"] = to_rating(stock["score"])
    if sup and px < sup <= close:
        add("EXT_BELOW_SUPPORT", "warn", 3, f"Trading ${px:.2f} {lbl} ({m:+.1f}%), below support ${sup:.2f}. Likely to open weak.")
    if res and px > res >= close:
        add("EXT_ABOVE_RESISTANCE", "info", 1, f"Indicated ${px:.2f} {lbl}, above resistance ${res:.2f}. Wait for the open to confirm with volume before adding.")
    m50 = stock["sma50"]
    if stock["trend"] == "Uptrend" and m < 0 and abs(pct(px, m50)) <= cfg["signals"]["ma_touch_pct"] and close > m50:
        add("EXT_DIP_TO_50MA", "info", 0, f"{ext['label']} dip ({m:+.1f}%) has brought it to the rising 50-day MA (${m50:.2f}). Possible add zone if it holds after the open.")


def futures_read(prices: dict[str, pd.DataFrame], futures: dict) -> dict:
    """Index futures trade ~23h a day, so they show the overnight move when stocks don't."""
    rows = []
    for t, name in futures.items():
        d = prices.get(t)
        if d is None or len(d) < 2:
            continue
        c = d["Close"]
        rows.append({"ticker": t, "name": name, "price": r2(c.iloc[-1]), "chg_pct": r2(pct(c.iloc[-1], c.iloc[-2]))})
    avg = float(np.mean([r["chg_pct"] for r in rows])) if rows else 0.0
    return {"rows": rows, "avg": round(avg, 2),
            "label": "Pointing higher" if avg >= 0.4 else "Pointing lower" if avg <= -0.4 else "Flat"}


# ───────────────────────── news ─────────────────────────

BULL = {
    "beats": 2, "beat estimates": 3, "tops estimates": 3, "raises guidance": 4, "raised guidance": 4,
    "record revenue": 3, "record": 1, "surge": 2, "soars": 2, "jumps": 2, "rallies": 1, "upgrade": 2,
    "upgraded": 2, "price target raised": 2, "buyback": 2, "partnership": 1, "deal": 1, "contract": 1,
    "wins": 1, "approval": 2, "approved": 2, "expands": 1, "demand": 1, "strong": 1, "rate cut": 2,
    "eases export": 3, "lifts ban": 3, "all-time high": 2, "gains": 1, "climbs": 1, "climb": 1, "rises": 1, "higher": 1, "boost": 1, "boosts": 1, "outperform": 2, "accelerating": 1, "accelerates": 1,
}
BEAR = {
    "misses": 3, "missed estimates": 3, "cuts guidance": 4, "lowers guidance": 4, "weak guidance": 4,
    "downgrade": 2, "downgraded": 2, "price target cut": 2, "plunge": 3, "plunges": 3, "tumbles": 2,
    "sinks": 2, "falls": 1, "slides": 1, "sell-off": 2, "selloff": 2, "export controls": 3,
    "export restrictions": 3, "ban": 2, "banned": 2, "tariff": 2, "tariffs": 2, "antitrust": 3,
    "probe": 2, "investigation": 2, "lawsuit": 2, "sued": 2, "sec ": 2, "doj": 2, "fine": 1,
    "delay": 2, "delayed": 2, "shortage": 1, "layoffs": 1, "bubble": 2, "rate hike": 2,
    "short seller": 3, "accounting": 2, "resigns": 2, "recall": 2, "underperform": 2, "warns": 2,
    "subpoena": 3, "fraud": 4, "restatement": 4, "going concern": 4, "delisting": 3, "halted": 2,
    "steps down": 2, "slashes": 3, "cuts forecast": 4, "cancels": 2, "short report": 3,
}

# Bad-news types that justify a short-term sell/trim alert, with how serious each is (1-3).
CRITICAL = {
    "guidance cut": (3, ["cuts guidance", "lowers guidance", "weak guidance", "lowered guidance",
                         "cut guidance", "slashes", "cuts forecast", "warns"]),
    "earnings miss": (3, ["misses", "missed estimates", "misses estimates", "falls short"]),
    "accounting / short-seller": (3, ["accounting", "restatement", "short seller", "short report",
                                      "going concern", "delisting", "fraud", "auditor"]),
    "regulator / legal probe": (2, ["subpoena", "probe", "investigation", "sec", "doj", "antitrust",
                                    "lawsuit", "sued"]),
    "export / trade restriction": (2, ["export controls", "export restrictions", "export ban", "banned",
                                       "tariff", "tariffs"]),
    "leadership exit": (2, ["resigns", "steps down", "ousted"]),
    "analyst downgrade": (2, ["downgrade", "downgraded", "price target cut", "underperform"]),
    "lost customer / orders": (2, ["cancels", "loses contract", "order cuts", "loses customer"]),
}


def classify_risk(text: str) -> list[str]:
    t = text.lower()
    return [name for name, (_, words) in CRITICAL.items()
            if any(re.search(rf"\b{re.escape(w)}\b", t) for w in words)]
HIGH_IMPACT = ["earnings", "guidance", "export", "china", "fed ", "federal reserve", "tariff",
               "antitrust", "sec ", "doj", "capex", "acquire", "acquisition", "merger", "split",
               "ceo", "openai", "inflation", "cpi", "jobs report"]


def score_headline(text: str) -> tuple[int, int]:
    """Returns (sentiment -10..10, impact 0..10)."""
    t = text.lower()
    has = lambda k: re.search(rf"\b{re.escape(k.strip())}\b", t) is not None
    bull = sum(w for k, w in BULL.items() if has(k))
    bear = sum(w for k, w in BEAR.items() if has(k))
    sentiment = max(-10, min(10, bull - bear))
    impact = min(10, abs(bull - bear) + max(bull, bear) // 2 + 2 * sum(has(k) for k in HIGH_IMPACT))
    return sentiment, impact


def primary_ticker(title: str, aliases: dict) -> str | None:
    """The company a headline is mainly about: whichever watched name appears first."""
    t, best = title.lower(), None
    for tk, names in aliases.items():
        for n in [tk.lower(), *names]:
            m = re.search(rf"\b{re.escape(n)}\b", t)
            if m and (best is None or m.start() < best[0]):
                best = (m.start(), tk)
    return best[1] if best else None


def tag_tickers(text: str, aliases: dict) -> list[str]:
    t = text.lower()
    hits = []
    for tk, names in aliases.items():
        if re.search(rf"\b{re.escape(tk.lower())}\b", t) or any(n in t for n in names):
            hits.append(tk)
    return hits


def _ts(s) -> float:
    if not s:
        return time.time()
    if isinstance(s, (int, float)):
        return float(s)
    try:
        return parsedate_to_datetime(s).timestamp()
    except Exception:
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except Exception:
            return time.time()


def fetch_news(cfg: dict) -> list[dict]:
    items = []
    # Per-ticker news from Yahoo Finance
    for t in cfg["watchlist"]:
        try:
            for n in (yf.Ticker(t).news or [])[:10]:
                c = n.get("content", n)
                url = (c.get("canonicalUrl") or {}).get("url") or c.get("link") or ""
                items.append({"title": c.get("title", ""), "url": url,
                              "source": (c.get("provider") or {}).get("displayName") or c.get("publisher", "Yahoo"),
                              "ts": _ts(c.get("pubDate") or c.get("providerPublishTime")),
                              "summary": c.get("summary", "") or ""})
        except Exception as e:
            print(f"[warn] yahoo news {t}: {e}", file=sys.stderr)
    # Topic searches from Google News
    for q in cfg.get("news_queries", []):
        url = f"https://news.google.com/rss/search?q={quote_plus(q + ' when:1d')}&hl=en-US&gl=US&ceid=US:en"
        try:
            feed = feedparser.parse(requests.get(url, headers=UA, timeout=15).content)
            for e in feed.entries[:15]:
                title = e.get("title", "")
                src = e.get("source", {}).get("title", "Google News")
                if title.endswith(" - " + src):
                    title = title[: -len(src) - 3]
                items.append({"title": title, "url": e.get("link", ""), "source": src,
                              "ts": _ts(e.get("published")), "summary": ""})
        except Exception as e:
            print(f"[warn] google news '{q}': {e}", file=sys.stderr)

    # Dedupe by normalized title, score, tag
    seen, out = set(), []
    cutoff = time.time() - 3 * 86400
    for it in sorted(items, key=lambda x: -x["ts"]):
        key = re.sub(r"[^a-z0-9]", "", it["title"].lower())[:80]
        if not it["title"] or key in seen or it["ts"] < cutoff:
            continue
        seen.add(key)
        blob = f"{it['title']} {it['summary']}"
        it["sentiment"], it["impact"] = score_headline(blob)
        it["risk_tags"] = classify_risk(blob) if it["sentiment"] < 0 else []
        it["tickers"] = tag_tickers(blob, cfg.get("aliases", {}))
        it["primary"] = primary_ticker(it["title"], cfg.get("aliases", {}))
        if it["tickers"]:
            it["impact"] = min(10, it["impact"] + 1)
        it["id"] = h(key)
        out.append(it)
    return out


def apply_news(stock: dict, news: list[dict], cfg: dict) -> None:
    """Blend the stock's recent headlines into its buy score.

    Each tagged headline from the last 48h counts as sentiment direction × impact,
    fading by half every 12h. The total moves the score by up to ±3. A fresh
    high-impact bearish headline caps the rating at "Watch" so a chart setup
    can't say "Buy zone" straight into bad news.
    """
    nc = cfg.get("news_weighting", {})
    max_adj = nc.get("max_score_change", 3.0)
    half_life_h = nc.get("half_life_hours", 12)
    now = time.time()
    mine = [n for n in news if stock["ticker"] in n["tickers"] and now - n["ts"] < 48 * 3600]
    raw, bull, bear = 0.0, 0, 0
    for n in mine:
        if n["sentiment"] == 0:
            continue
        decay = 0.5 ** ((now - n["ts"]) / 3600 / half_life_h)
        raw += (1 if n["sentiment"] > 0 else -1) * n["impact"] * decay
        bull += n["sentiment"] > 0
        bear += n["sentiment"] < 0
    adj = max(-max_adj, min(max_adj, raw / 8 * W("NEWS")))       # ~one impact-8 headline today ≈ ±1 point
    risk = [n for n in mine if n["sentiment"] < 0 and n["impact"] >= 7 and now - n["ts"] < 24 * 3600]
    tail = [n for n in mine if n["sentiment"] > 0 and n["impact"] >= 7 and now - n["ts"] < 24 * 3600]

    tech = stock["score"]
    score = max(0.0, min(10.0, tech + adj))
    if risk:
        score = min(score, 7.9)                       # never "Buy zone" into fresh bad news
    mood = ("Bullish" if adj >= 0.75 else "Bearish" if adj <= -0.75 else
            "Mixed" if bull and bear else "Quiet" if not (bull or bear) else "Neutral")
    top = max(mine, key=lambda n: (n["impact"], n["ts"]), default=None)
    stock.update({
        "tech_score": tech, "score": round(score, 1), "rating": to_rating(score),
        "news": {"mood": mood, "adj": round(adj, 1), "bull": bull, "bear": bear, "count": len(mine),
                 "risk": bool(risk), "tailwind": bool(tail),
                 "top": {"title": top["title"], "url": top["url"], "sentiment": top["sentiment"],
                         "impact": top["impact"]} if top else None},
    })


def apply_sell(stock: dict, news: list[dict], cfg: dict, futures_avg: float) -> None:
    """Short-term sell / trim read driven by news.

    A sell or trim call needs a NEWS trigger (a serious bad-news type, a high-impact
    bearish headline, or "sell the news" after a big run). Price action then decides
    how strong the call is. Pure chart breakdowns stay as ordinary warnings.
    """
    sc = cfg.get("sell_signals", {})
    now = time.time()
    window = sc.get("news_window_hours", 24) * 3600
    mine = [n for n in news if stock["ticker"] in n["tickers"] and now - n["ts"] < window]
    about = lambda n: n.get("primary") == stock["ticker"] or n["tickers"] == [stock["ticker"]]
    bad = [n for n in mine if n["sentiment"] < 0 and about(n)]
    reasons, pts, trigger, head, cat = [], 0, False, None, None

    crit = [n for n in bad if n.get("risk_tags") and n["impact"] >= sc.get("min_impact", 6)]
    if crit:
        sev = lambda n: max(CRITICAL[r][0] for r in n["risk_tags"])
        worst = max(crit, key=lambda n: (sev(n), n["impact"], n["ts"]))
        cat = max(worst["risk_tags"], key=lambda r: CRITICAL[r][0])
        cw = (W(f"SELL:{cat}") + W(f"TRIM:{cat}")) / 2
        pts += sev(worst) * cw + (1 if len(crit) >= 3 else 0)
        trigger, head = True, worst
        reasons.append(f"{' + '.join(worst['risk_tags']).capitalize()} news ({len(crit)} serious headline{'s' if len(crit) > 1 else ''} in {sc.get('news_window_hours', 24)}h)")
    elif [n for n in bad if n["impact"] >= 9]:
        worst = max((n for n in bad if n["impact"] >= 9), key=lambda n: (n["impact"], n["ts"]))
        cat = "high-impact bearish"
        pts += 2 * (W(f"SELL:{cat}") + W(f"TRIM:{cat}")) / 2
        trigger, head = True, worst
        reasons.append("High-impact bearish news")

    # Sell-the-news: big run-up, overbought, and the good news is already out
    good = [n for n in mine if n["sentiment"] > 0 and n["impact"] >= 7 and about(n)]
    if good and (stock["chg5"] or 0) >= sc.get("run_up_pct", 10) and stock["rsi"] >= 70:
        cat = cat or "sell-the-news"
        pts += 3 * (W("SELL:sell-the-news") + W("TRIM:sell-the-news")) / 2
        trigger = True
        head = head or max(good, key=lambda n: n["impact"])
        reasons.append(f"Sell-the-news risk: up {stock['chg5']:.0f}% in 5 days, RSI {stock['rsi']:.0f}, good news already priced in")

    if not trigger:
        stock["sell"] = {"level": "Hold", "points": 0, "reasons": [], "headline": None}
        return

    # How hard is the price confirming it?
    e = stock.get("ext")
    move, where = (e["move_pct"], e["label"].lower()) if e else (stock["chg_pct"], "today")
    if move <= -sc.get("confirm_drop_pct", 3.0):
        pts += 2; reasons.append(f"Price confirming: {move:+.1f}% {where}")
    elif move <= -1.5:
        pts += 1; reasons.append(f"Price slipping: {move:+.1f}% {where}")
    types = {g["type"] for g in stock["signals"]}
    if types & {"BREAKDOWN", "SELL_BREAKDOWN", "EXT_BELOW_SUPPORT"}:
        pts += 2; reasons.append("Broke below support")
    if types & {"DEATH_CROSS"}:
        pts += 1; reasons.append("20-day MA just crossed below the 50-day")
    px = e["price"] if e else stock["close"]
    if px < stock["sma20"]:
        pts += 1; reasons.append(f"Below the 20-day MA (${stock['sma20']:.2f})")
    if stock["rsi"] >= 75 and stock["resistance"] and pct(stock["resistance"], px) < 2:
        pts += 1; reasons.append(f"Overbought into resistance ${stock['resistance']:.2f}")
    if futures_avg <= -1.5:
        pts += 1; reasons.append(f"Futures {futures_avg:+.1f}%: whole market under pressure")
    if stock.get("news", {}).get("mood") == "Bearish":
        pts += 1

    level = ("Sell / reduce" if pts >= sc.get("sell_points", 6) else
             "Consider trimming" if pts >= sc.get("trim_points", 4) else "Watch closely")
    pts = round(pts, 1)
    stock["sell"] = {"level": level, "points": pts, "reasons": reasons, "category": cat,
                     "headline": {"title": head["title"], "url": head["url"]} if head else None}
    # Don't call it a buy while the news says get out
    cap = {"Sell / reduce": 3.9, "Consider trimming": 5.9}.get(level)
    if cap is not None and stock["score"] > cap:
        stock["score"] = cap
        stock["rating"] = to_rating(cap)


def news_line(stock: dict) -> str:
    n = stock.get("news") or {}
    if not n.get("count"):
        return "📰 News: quiet in the last 48h — this is a chart-only signal."
    head = (n.get("top") or {}).get("title", "")
    if n["risk"]:
        return f"🔴 News caution: fresh high-impact bearish news ({n['bear']} bearish / {n['bull']} bullish in 48h). Top: {head}"
    if n["mood"] == "Bullish":
        return f"🟢 News supports it ({n['bull']} bullish / {n['bear']} bearish in 48h). Top: {head}"
    if n["mood"] == "Bearish":
        return f"🟠 News leans negative ({n['bear']} bearish / {n['bull']} bullish in 48h). Top: {head}"
    return f"⚪ News is mixed/neutral ({n['bull']} bullish / {n['bear']} bearish in 48h)."


# ───────────────────────── notifications ─────────────────────────

def push(topic: str, title: str, message: str, priority: int = 3, tags=None, click: str | None = None):
    if not topic:
        print(f"[push skipped — no NTFY_TOPIC] {title}: {message}")
        return
    body = {"topic": topic, "title": title[:250], "message": message[:3500],
            "priority": priority, "tags": tags or []}
    if click:
        body["click"] = click
    try:
        requests.post(os.environ.get("NTFY_SERVER", "https://ntfy.sh"), json=body, timeout=15).raise_for_status()
    except Exception as e:
        print(f"[warn] push failed: {e}", file=sys.stderr)


# ───────────────────────── main ─────────────────────────

def main():
    cfg = load_config()
    state = load_state()
    topic = os.environ.get("NTFY_TOPIC", cfg.get("ntfy_topic", "")).strip()
    dash_url = os.environ.get("DASHBOARD_URL", "")
    ncfg = cfg["notifications"]

    watch = cfg["watchlist"]
    gauges = cfg["market"]
    futures = cfg.get("futures", {})
    prices = fetch_prices(list(dict.fromkeys(watch + list(gauges) + list(futures))))
    session = session_now()
    today = f"{et_now():%Y-%m-%d}"

    # ── Track record: grade past calls, learn from them, then use the new weights
    hist, learned = review.load_history(), review.load_learned()
    if not hist.get("backfilled"):
        n = review.backfill(hist, prices, cfg, analyze, market_pulse, market_context)
        print(f"backfilled {n} historical chart calls")
    review.evaluate(hist, prices, last_bar_final=(session != "Regular"))
    changes = review.learn(hist, learned, cfg, today)
    WEIGHTS.clear()
    WEIGHTS.update(learned["weights"])
    for ch in changes:
        print("[learn]", ch["text"])

    pulse = market_pulse(prices, gauges)
    pulse["futures"] = futures_read(prices, futures)
    ext = fetch_extended(list(dict.fromkeys(watch + list(gauges))), prices)
    for g in pulse["gauges"]:
        g["ext"] = ext.get(g["ticker"])
    mctx = market_context(prices)
    stocks = [analyze(t, prices[t], cfg, mctx) for t in watch if t in prices]
    news = fetch_news(cfg)
    for st in stocks:
        apply_extended(st, ext.get(st["ticker"]), cfg)
        apply_news(st, news, cfg)
        apply_sell(st, news, cfg, pulse["futures"]["avg"])
    stocks.sort(key=lambda s: -s["score"])

    # ── Decide what's new and worth pushing
    alerts = []
    sent = set(state["sent_signals"])
    quiet = set(ncfg.get("quiet_signal_types", [])) | set(learned["muted"])
    for s in stocks:
        for sg in s["signals"]:
            if sg["id"] in sent or sg["type"] in quiet:
                continue
            state["sent_signals"].append(sg["id"])
            if sg["side"] == "info" and sg["type"] != "NEAR_RESISTANCE":
                continue
            emoji = {"buy": "chart_with_upwards_trend", "sell": "small_red_triangle_down",
                     "warn": "warning", "info": "eyes"}[sg["side"]]
            note = ""
            if sg["side"] == "buy" and pulse["overall"] == "Bearish":
                note = "\n⚠️ Broad market is bearish — size carefully."
            if sg["side"] == "buy" and pulse["futures"]["avg"] <= -1:
                note += f"\n⚠️ Futures {pulse['futures']['avg']:+.1f}% — market likely to open lower."
            if s.get("ext"):
                e = s["ext"]
                note += f"\n🌙 {e['label']}: ${e['price']} ({e['move_pct']:+.1f}%)"
            label = {"buy": "BUY SETUP", "sell": "🔻 SELL SIGNAL", "warn": "WARNING", "info": "HEADS UP"}[sg["side"]]
            prio = 4 if sg["side"] in ("buy", "sell", "warn") and sg["strength"] >= 3 else 3
            nw = s.get("news", {})
            if sg["side"] == "buy":
                if nw.get("risk") or nw.get("mood") == "Bearish":
                    label, prio, emoji = "BUY SETUP — NEWS CAUTION", 3, "warning"
                elif nw.get("mood") == "Bullish":
                    label, prio = "BUY SETUP + NEWS TAILWIND", max(prio, 4)
            alerts.append({"prio": prio,
                           "title": f"{label} · {s['ticker']} ${s['close']}",
                           "msg": f"{sg['text']}\n{news_line(s)}\nTrend: {s['trend']} · RSI {s['rsi']:.0f} · "
                                  f"Rating: {s['rating']} ({s['score']}/10){note}",
                           "tags": [emoji], "click": dash_url or None})

    # Short-term sell / trim calls driven by news
    for s in stocks:
        sl = s.get("sell") or {}
        if sl.get("level") not in ("Sell / reduce", "Consider trimming"):
            continue
        sid = f"{s['ticker']}:SELL:{et_now():%Y-%m-%d}:{sl['level']}"
        if sid in sent:
            continue
        state["sent_signals"].append(sid)
        hard = sl["level"] == "Sell / reduce"
        px = s["ext"]["price"] if s.get("ext") else s["close"]
        alerts.append({"prio": 5 if hard else 4,
                       "title": f"{'🔻 SELL SIGNAL' if hard else '✂️ TRIM SIGNAL'} · {s['ticker']} ${px}",
                       "msg": ("Short-term exit rule triggered:\n" + "\n".join("• " + r for r in sl["reasons"]) +
                               (f"\n📰 {sl['headline']['title']}" if sl.get("headline") else "") +
                               f"\nSupport ${s['support']} · 20-day MA ${s['sma20']}"),
                       "tags": ["rotating_light" if hard else "scissors"],
                       "click": (sl.get("headline") or {}).get("url") or dash_url or None})

    # Big pre-market / after-hours moves (re-alerts each time the move grows by another step)
    ec = cfg.get("extended_hours", {})
    step = ec.get("move_alert_pct", 3.0)
    for s in stocks:
        e = s.get("ext")
        if not e or abs(e["move_pct"]) < step:
            continue
        lvl = int(abs(e["move_pct"]) // step) * (1 if e["move_pct"] > 0 else -1)
        sid = f"{s['ticker']}:EXTMOVE:{e['label']}:{e['date']}:{lvl}"
        if sid in sent:
            continue
        state["sent_signals"].append(sid)
        up = e["move_pct"] > 0
        alerts.append({"prio": 4 if abs(e["move_pct"]) >= 2 * step else 3,
                       "title": f"{e['label'].upper()} {'▲' if up else '▼'} {s['ticker']} {e['move_pct']:+.1f}%",
                       "msg": f"${e['price']} vs ${e['base']} close (range ${e['low']}–${e['high']}, as of {e['time']}).\n"
                              f"{news_line(s)}\nRating now: {s['rating']} ({s['score']}/10)",
                       "tags": ["chart_with_upwards_trend" if up else "chart_with_downwards_trend"],
                       "click": dash_url or None})
    fut = pulse["futures"]
    fstep = ec.get("futures_alert_pct", 1.0)
    if session != "Regular" and abs(fut["avg"]) >= fstep:
        lvl = int(abs(fut["avg"]) // fstep) * (1 if fut["avg"] > 0 else -1)
        sid = f"FUTURES:{et_now():%Y-%m-%d}:{lvl}"
        if sid not in sent:
            state["sent_signals"].append(sid)
            alerts.append({"prio": 4, "title": f"OVERNIGHT · Futures {fut['avg']:+.1f}%",
                           "msg": "\n".join(f"{r['name']}: {r['chg_pct']:+.1f}%" for r in fut["rows"]) +
                                  f"\nMarket {fut['label'].lower()} into the open.",
                           "tags": ["crescent_moon"], "click": dash_url or None})

    seen = set(state["seen_news"])
    for n in news:
        if n["id"] in seen:
            continue
        state["seen_news"].append(n["id"])
        if n["impact"] < ncfg["news_min_impact"]:
            continue
        if not n["tickers"] and n["impact"] < ncfg["news_min_impact"] + 2:
            continue  # untagged macro news must clear a higher bar
        mood = "🟢 Bullish" if n["sentiment"] > 0 else "🔴 Bearish" if n["sentiment"] < 0 else "⚪ Neutral"
        tick = ", ".join(n["tickers"]) or "AI / market"
        alerts.append({"prio": 4 if n["impact"] >= 7 else 3,
                       "title": f"NEWS · {tick} · impact {n['impact']}/10",
                       "msg": f"{n['title']}\n{mood} · {n['source']}",
                       "tags": ["newspaper"], "click": n["url"] or None})

    for ch in changes:
        alerts.append({"prio": 2, "title": "🧠 App adjusted itself", "msg": ch["text"],
                       "tags": ["brain"], "click": (dash_url + "#review") if dash_url else None})

    review.log_calls(hist, stocks, pulse["overall"], source="live")
    summ = review.summary(hist, learned, cfg)
    week_key = f"{et_now() - pd.Timedelta(days=et_now().weekday()):%Y-%m-%d}"
    if et_now().weekday() == 5 and hist.get("last_weekly") != week_key and not state.get("first_run"):
        hist["last_weekly"] = week_key
        alerts.append({"prio": 3, "title": "📊 Weekly review of the app's calls", "msg": review.weekly_message(summ),
                       "tags": ["bar_chart"], "click": (dash_url + "#review") if dash_url else None})

    # ── Send (first run just announces itself so you aren't flooded)
    if state.get("first_run"):
        buys = [s["ticker"] for s in stocks if s["rating"] == "Buy zone"]
        push(topic, "AI Market Watch is live ✅",
             f"Watching {len(stocks)} stocks. Market: {pulse['overall']}.\n"
             f"In a buy zone now: {', '.join(buys) or 'none'}.\nYou'll get alerts for new setups and market-moving AI news.",
             3, ["white_check_mark"], dash_url or None)
    else:
        alerts.sort(key=lambda a: -a["prio"])
        for a in alerts[: ncfg["max_per_run"]]:
            push(topic, a["title"], a["msg"], a["prio"], a["tags"], a["click"])
        rest = alerts[ncfg["max_per_run"]:]
        if rest:
            push(topic, f"+{len(rest)} more alerts", "\n".join("• " + a["title"] for a in rest), 2,
                 ["bell"], dash_url or None)

    # ── Dashboard
    payload = {"updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "session": session, "pulse": pulse, "stocks": stocks, "review": summ,
               "news": sorted(news, key=lambda n: (-n["impact"], -n["ts"]))[:60]}
    DOCS.mkdir(exist_ok=True)
    (DOCS / "data.json").write_text(json.dumps(payload))
    page = TEMPLATE.read_text().replace("/*__DATA__*/null", json.dumps(payload).replace("</", "<\\/"))
    (DOCS / "index.html").write_text(page)
    save_state(state)
    review.save_history(hist)
    review.save_learned(learned)
    print(f"ok · track record {summ['graded']}/{summ['total']} graded · {session} · futures {pulse['futures']['avg']:+.2f}% · {len(ext)} ext quotes · market {pulse['overall']} · {len(stocks)} stocks · {len(news)} headlines · {len(alerts)} new alerts")


if __name__ == "__main__":
    main()
