"""Yahoo Finance prices, with small in-memory caches. Failures keep the last known value."""
import logging
import threading
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

logging.getLogger("yfinance").setLevel(logging.CRITICAL)
ET = ZoneInfo("America/New_York")
MIN_REFRESH = 5        # seconds between live requests
DAILY_TTL = 600
CHART_TTL = 60
DIVIDEND_TTL = 6 * 3600

_lock = threading.Lock()  # yf.download isn't safe to run in parallel
_quotes = {}   # ticker -> {"price", "ts"}
_daily = {}    # ticker -> [(date, close)]
_daily_at = {}
_live_at = {}
_div_at = {}   # ticker -> (fetched_at, first day covered)
_charts = {}   # (ticker, range) -> (fetched_at, points)

# range -> (period, interval, include pre/post market)
RANGES = {"1d": ("1d", "2m", True), "5d": ("5d", "15m", True), "1mo": ("1mo", "60m", False),
          "6mo": ("6mo", "1d", False), "1y": ("1y", "1d", False), "5y": ("5y", "1wk", False)}


def _closes(tickers, **kw):
    """{ticker: Series of closes in New York time}"""
    df = yf.download(list(tickers), progress=False, auto_adjust=False, group_by="column",
                     multi_level_index=True, **kw)
    if df is None or df.empty or "Close" not in df:
        return {}
    out = {}
    for t in tickers:
        if t in df["Close"]:
            s = df["Close"][t].dropna()
            if len(s):
                s.index = s.index.tz_localize(ET) if s.index.tz is None else s.index.tz_convert(ET)
                out[t] = s
    return out


def _after_hours(ts):
    m = ts.hour * 60 + ts.minute
    return not 570 <= m < 960


def without_glitches(points, jump=0.03, settle=0.01):
    """Drops single bars that leap away and come straight back; Yahoo's after-hours data has these."""
    ok = [True] * len(points)
    for i in range(1, len(points) - 1):
        a, b, c = points[i - 1][1], points[i][1], points[i + 1][1]
        if _after_hours(points[i][0]) and abs(b / a - 1) > jump and abs(c / a - 1) < settle:
            ok[i] = False
    return [p for p, k in zip(points, ok) if k]


def latest(points, jump=0.05):
    """The newest bar, unless it's an after-hours leap that no second bar has confirmed yet."""
    if len(points) > 1 and _after_hours(points[-1][0]) and abs(points[-1][1] / points[-2][1] - 1) > jump:
        return points[-2]
    return points[-1]


def refresh(tickers):
    """Fetches latest prices. Returns an error message, or None."""
    tickers = sorted(tickers)
    if not tickers:
        return None
    with _lock:
        now = time.time()
        try:
            stale = [t for t in tickers if now - _daily_at.get(t, 0) > DAILY_TTL]
            if stale:
                for t, s in _closes(stale, period="1mo", interval="1d").items():
                    _daily[t] = [(i.date(), float(v)) for i, v in s.items()]
                    _daily_at[t] = now
            due = [t for t in tickers if now - _live_at.get(t, 0) > MIN_REFRESH]
            got = _closes(due, period="1d", interval="1m", prepost=True) if due else {}
            for t, s in got.items():
                ts, p = latest(without_glitches(list(s.items())))
                _quotes[t] = {"price": float(p), "ts": ts.timestamp()}
                _live_at[t] = now
            for t in due:  # no intraday data: fall back to the last daily close
                if t not in _quotes and _daily.get(t):
                    d, c = _daily[t][-1]
                    _quotes[t] = {"price": c, "ts": datetime(d.year, d.month, d.day, 16, tzinfo=ET).timestamp()}
        except Exception as e:
            return f"Couldn't reach Yahoo Finance ({type(e).__name__})"
    if due and not got:
        return "Yahoo Finance returned no new prices"
    return None


def dividends(first_days):
    """first_days: {ticker: first day needed}. Returns {ticker: [(ex-date, $ per share)]} for the
    tickers that were due a check and that Yahoo answered for."""
    now = time.time()
    with _lock:
        due = {t: d for t, d in first_days.items()
               if t not in _div_at or now - _div_at[t][0] > DIVIDEND_TTL or d < _div_at[t][1]}
        if not due:
            return {}
        try:
            df = yf.download(sorted(due), start=min(due.values()).isoformat(), interval="1d", actions=True,
                             auto_adjust=False, progress=False, group_by="column", multi_level_index=True)
        except Exception:
            return {}
        out = {}
        for t in due:
            if df is None or "Dividends" not in df or t not in df["Close"] or df["Close"][t].dropna().empty:
                continue
            s = df["Dividends"][t].dropna()
            out[t] = [(i.date(), float(v)) for i, v in s.items() if v > 0]
            _div_at[t] = (now, due[t])
        return out


def market_hours():
    now = datetime.now(ET)
    return now.weekday() < 5 and 565 <= now.hour * 60 + now.minute <= 990  # 9:25 to 16:30


def bars_since(since):
    """since: {ticker: timestamp}. Regular-hours [(time, open, high, low)] covering each ticker from then on,
    in the finest detail Yahoo keeps for that long. Leaves out tickers it couldn't get."""
    now, plans, out = time.time(), {}, {}
    today = datetime.now(ET).date()
    for t, ts in since.items():
        days = (now - ts) / 86400
        if datetime.fromtimestamp(ts, ET).date() == today:
            plan = ("1d", "1m")
        else:
            plan = next((p for limit, p in ((6, ("5d", "1m")), (28, ("1mo", "5m")), (700, ("2y", "1h"))) if days <= limit),
                        ("max", "1d"))
        plans.setdefault(plan, []).append(t)
    with _lock:
        for (period, interval), tickers in plans.items():
            try:
                df = yf.download(sorted(tickers), period=period, interval=interval, prepost=False, auto_adjust=False,
                                 progress=False, group_by="column", multi_level_index=True)
            except Exception:
                continue
            for t in tickers:
                if df is None or "Low" not in df or t not in df["Low"]:
                    continue
                d = pd.DataFrame({k: df[k][t] for k in ("Open", "High", "Low")}).dropna()
                if len(d):
                    d.index = d.index.tz_localize(ET) if d.index.tz is None else d.index.tz_convert(ET)
                    out[t] = [(r[0].to_pydatetime(), float(r[1]), float(r[2]), float(r[3])) for r in d.itertuples()]
    return out


def quote(ticker):
    return _quotes.get(ticker)


def session_date(tickers):
    """The latest trading day we have prices for."""
    ds = [datetime.fromtimestamp(_quotes[t]["ts"], ET).date() for t in tickers if t in _quotes]
    return max(ds) if ds else None


def prev_close(ticker, session: date):
    before = [c for d, c in _daily.get(ticker, []) if d < session]
    return before[-1] if before else None


def chart(ticker, rng):
    key = (ticker, rng)
    hit = _charts.get(key)
    if hit and time.time() - hit[0] < CHART_TTL:
        return hit[1]
    period, interval, prepost = RANGES[rng]
    with _lock:
        s = _closes([ticker], period=period, interval=interval, prepost=prepost).get(ticker)
    bars = [] if s is None else list(s.items())
    if prepost:
        bars = without_glitches(bars)
    points = [[i.timestamp(), round(float(v), 4)] for i, v in bars]
    if not points and hit:
        return hit[1]
    _charts[key] = (time.time(), points)
    return points
