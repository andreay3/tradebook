"""Tradebook: a local trade log. Run `python app.py`, then open http://127.0.0.1:8765"""
import json
import math
import os
import sqlite3
import sys
import threading
import time
import traceback
import webbrowser
from contextlib import contextmanager
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import prices
from ledger import EPS, LedgerError, build_positions, day_pnl, mark
from trade_parser import TICKER, ParseError, normalize_ticker, parse_line

HERE = Path(__file__).parent
DB = Path(os.environ.get("TRADEBOOK_DB", HERE / "data" / "trades.db"))
PORT = int(os.environ.get("TRADEBOOK_PORT", 8765))
MAX_COLORS = 8
write_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, has_time INTEGER NOT NULL DEFAULT 1,
  ticker TEXT NOT NULL, side TEXT NOT NULL CHECK (side IN ('buy','sell','short','cover')),
  qty REAL NOT NULL CHECK (qty > 0), price REAL NOT NULL CHECK (price > 0),
  fee REAL NOT NULL DEFAULT 0 CHECK (fee >= 0), note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS groups (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE, color INTEGER);
CREATE TABLE IF NOT EXISTS members (
  ticker TEXT PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS theses (  -- one row per saved version; edits add rows, never overwrite
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT NOT NULL, ts REAL NOT NULL, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dividends (  -- from Yahoo, kept so the log still works offline
  ticker TEXT NOT NULL, ex_date TEXT NOT NULL, amount REAL NOT NULL, PRIMARY KEY (ticker, ex_date));
"""


class UserError(ValueError):
    """Something the person can fix; shown as is."""


@contextmanager
def db():
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        with con:  # commits, or rolls back on error
            yield con
    finally:
        con.close()


def trades_by_ticker(con, ticker=None):
    sql, args = "SELECT * FROM trades", ()
    if ticker:
        sql, args = sql + " WHERE ticker = ?", (ticker,)
    out = {}
    for r in con.execute(sql + " ORDER BY ts, id", args):
        out.setdefault(r["ticker"], []).append(dict(r))
    return out


def check(con, ticker):
    build_positions(trades_by_ticker(con, ticker).get(ticker, []))


def backup():
    """Copies the log to data/trades-backup-<date>_<time>.db."""
    if not DB.exists():
        return
    name = DB.with_name(f"{DB.stem}-backup-{datetime.now():%Y-%m-%d_%H-%M-%S}.db")
    try:
        src, dst = sqlite3.connect(DB), sqlite3.connect(name)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()
        print(f"Backed up your log to {name.name}")
    except (sqlite3.Error, OSError) as e:
        print(f"WARNING: couldn't back up your log ({e})")


# ---------- reading ----------

def midnight(day):
    return datetime(day.year, day.month, day.day, tzinfo=prices.ET).timestamp()


def update_dividends(by_ticker):
    first = {t: datetime.fromtimestamp(ts[0]["ts"], prices.ET).date() for t, ts in by_ticker.items()}
    fresh = prices.dividends(first)
    if fresh:
        with write_lock, db() as con:
            for t, rows in fresh.items():
                con.execute("DELETE FROM dividends WHERE ticker=? AND ex_date>=?", (t, first[t].isoformat()))
                con.executemany("INSERT OR REPLACE INTO dividends VALUES (?,?,?)",
                                [(t, d.isoformat(), v) for d, v in rows])


def load_dividends():
    out = {}
    with db() as con:
        for r in con.execute("SELECT * FROM dividends"):
            ts = midnight(date.fromisoformat(r["ex_date"]))
            if ts <= time.time():
                out.setdefault(r["ticker"], []).append((ts, r["amount"]))
    return out


def state(refresh=False):
    with db() as con:
        by_ticker = trades_by_ticker(con)
        groups = [dict(r) for r in con.execute("SELECT * FROM groups ORDER BY id")]
        theses = [dict(r) for r in con.execute("SELECT * FROM theses ORDER BY ts, id")]
        members = {r["ticker"]: r["group_id"] for r in con.execute("SELECT * FROM members")}
    if refresh:
        update_dividends(by_ticker)
    divs = load_dividends()
    built = {t: build_positions(ts, divs.get(t, ())) for t, ts in by_ticker.items()}
    open_ = {t for t, ps in built.items() if ps and not ps[-1]["closed"]}
    recent = {t for t, ts in by_ticker.items() if ts[-1]["ts"] > time.time() - 5 * 86400}
    warning = prices.refresh(open_ | recent) if refresh else None

    positions = []
    for t, ps in built.items():
        q = prices.quote(t)
        for p in ps:
            m = mark(p, q["price"] if q else None)
            m["id"] = p["legs"][0]["id"]
            positions.append(m)
    positions.sort(key=lambda p: (p["closed"] is not None, -(p["closed"] or p["legs"][-1]["ts"])))

    session = prices.session_date(open_ | recent)
    day, day_missing = 0.0, []
    if session:
        start = midnight(session)
        for t in open_ | recent:
            q = prices.quote(t)
            v = day_pnl(by_ticker[t], q["price"] if q else None, prices.prev_close(t, session), start,
                        sum(v for ts, v in divs.get(t, ()) if ts == start))
            if v is None:
                day_missing.append(t)
            else:
                day += v
    unpriced = sorted(p["ticker"] for p in positions if p["unrealized"] is None)
    unreal = sum(p["unrealized"] or 0 for p in positions)
    real = sum(p["realized"] for p in positions)
    paid = sum(p["dividends"] for p in positions)
    asof = [prices.quote(t)["ts"] for t in open_ if prices.quote(t)]
    return dict(positions=positions, groups=groups, members=members, theses=theses, warning=warning,
                totals=dict(total=real + unreal + paid, realized=real, unrealized=unreal, dividends=paid,
                            day=day if session else None,
                            session=session.isoformat() if session else None),
                unpriced=unpriced, day_missing=sorted(day_missing), prices_asof=max(asof) if asof else None)


def auto_range(first_ts):
    days = (time.time() - first_ts) / 86400
    return next((r for r, d in (("1d", .7), ("5d", 6), ("1mo", 29), ("6mo", 180), ("1y", 364)) if days <= d), "5y")


def chart(ticker, rng):
    with db() as con:
        trades = trades_by_ticker(con, ticker).get(ticker, [])
    if not trades:
        raise UserError(f"No trades for {ticker}")
    pos = build_positions(trades)[-1]
    if rng == "auto":
        rng = auto_range(pos["opened"])
    if rng not in prices.RANGES:
        raise UserError("Unknown chart range")
    points = prices.chart(ticker, rng)
    return dict(ticker=ticker, range=rng, points=points)


# ---------- writing ----------

def add_trades(text):
    lines = [(i, l.strip()) for i, l in enumerate(str(text).splitlines(), 1) if l.strip()]
    if not lines:
        raise UserError("Type a trade first, for example: buy 100 AAPL @ 185.50")
    added, notes = [], []
    parsed = []
    for i, line in lines:
        try:
            parsed.append((i, line, parse_line(line)))
        except ParseError as e:
            raise UserError((f"Line {i}: " if len(lines) > 1 else "") + str(e))
    with db() as con:
        known = {r[0] for r in con.execute("SELECT DISTINCT ticker FROM trades")}
    fresh = {p["ticker"] for _, _, p in parsed if p["ticker"] not in known or p["price"] is None}
    prices.refresh(fresh)
    with write_lock, db() as con:
        for i, line, p in parsed:
            t = p["ticker"]
            try:
                if p["price"] is None:
                    q = prices.quote(t)
                    if not q:
                        raise UserError(f"no current price for {t}, so enter one with “@ price”")
                    p["price"] = round(q["price"], 4)
                if p["qty"] is None:
                    before = [x for x in trades_by_ticker(con, t).get(t, []) if x["ts"] <= p["ts"]]
                    ps = build_positions(before)
                    held = ps[-1]["qty"] if ps else 0
                    if held <= EPS:
                        raise UserError(f"you don't hold any {t} at that point")
                    q = held * p["fraction"]
                    if p["fraction"] < 1 and abs(held - round(held)) < EPS and q >= 1:
                        q = math.floor(q + 0.5)  # whole-share holdings stay whole
                    p["qty"] = min(q, held)
                cur = con.execute("INSERT INTO trades (ts,has_time,ticker,side,qty,price,fee,note) VALUES (?,?,?,?,?,?,?,?)",
                                  (p["ts"], p["has_time"], t, p["side"], p["qty"], p["price"], p["fee"], p["note"]))
                check(con, t)
            except (UserError, LedgerError) as e:
                raise UserError((f"Line {i}: " if len(lines) > 1 else "") + str(e)
                                + (". Nothing was saved." if len(lines) > 1 else ""))
            added.append(dict(p, id=cur.lastrowid))
    for t in sorted(fresh):
        if not prices.quote(t):
            notes.append(f"Yahoo has no price for {t}. Is the ticker right?")
    return dict(added=added, notes=notes)


def edit_trade(tid, b):
    try:
        ts, qty, price, fee = (float(b[k]) for k in ("ts", "qty", "price", "fee"))
    except (KeyError, TypeError, ValueError):
        raise UserError("Shares, price, fee and time must all be filled in")
    if not all(map(math.isfinite, (ts, qty, price, fee))) or qty <= 0 or price <= 0 or fee < 0:
        raise UserError("Shares and price must be more than zero, and the fee can't be negative")
    if ts > time.time() + 60:
        raise UserError("That time is in the future")
    ticker = normalize_ticker(str(b.get("ticker", "")))
    if not ticker or b.get("side") not in ("buy", "sell", "short", "cover"):
        raise UserError("Ticker and side are required")
    with write_lock, db() as con:
        old = con.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone()
        if not old:
            raise UserError("That trade no longer exists")
        same_time = abs(old["ts"] - ts) < 60  # the form only has minutes
        con.execute("UPDATE trades SET ts=?,has_time=?,ticker=?,side=?,qty=?,price=?,fee=?,note=? WHERE id=?",
                    (old["ts"] if same_time else ts, old["has_time"] if same_time else 1, ticker,
                     b["side"], qty, price, fee, str(b.get("note", "")).strip(), tid))
        try:
            for t in {old["ticker"], ticker}:
                check(con, t)
        except LedgerError as e:
            raise UserError(f"Can't make that change: {e}")
    prices.refresh({ticker})


def delete_trade(tid):
    with write_lock, db() as con:
        row = con.execute("SELECT ticker FROM trades WHERE id=?", (tid,)).fetchone()
        if not row:
            return
        con.execute("DELETE FROM trades WHERE id=?", (tid,))
        try:
            check(con, row["ticker"])
        except LedgerError as e:
            raise UserError(f"Can't delete this one, because later trades depend on it: {e}")


def save_thesis(b):
    ticker, text = normalize_ticker(str(b.get("ticker", ""))), str(b.get("text", "")).strip()
    if not TICKER.match(ticker):
        raise UserError("Enter a stock ticker, like AAPL")
    if not text:
        raise UserError("Write your thesis first")
    with write_lock, db() as con:
        last = con.execute("SELECT text FROM theses WHERE ticker=? ORDER BY ts DESC, id DESC", (ticker,)).fetchone()
        if last and last["text"] == text:
            return dict(saved=None)
        con.execute("INSERT INTO theses (ticker,ts,text) VALUES (?,?,?)", (ticker, time.time(), text))
    return dict(saved=ticker)


def delete_thesis(tid):
    with write_lock, db() as con:
        con.execute("DELETE FROM theses WHERE id=?", (tid,))


def save_group(b, gid=None):
    name = str(b.get("name", "")).strip()
    if not name or name.lower() == "ungrouped":
        raise UserError("Give the group a name")
    with write_lock, db() as con:
        try:
            if gid is None:
                used = {r[0] for r in con.execute("SELECT color FROM groups")}
                color = next((i for i in range(MAX_COLORS) if i not in used), None)
                gid = con.execute("INSERT INTO groups (name,color) VALUES (?,?)", (name, color)).lastrowid
            else:
                con.execute("UPDATE groups SET name=? WHERE id=?", (name, gid))
        except sqlite3.IntegrityError:
            raise UserError(f"There's already a group called {name}")
        if b.get("ticker"):
            put_member(con, b["ticker"], gid)


def put_member(con, ticker, gid):
    con.execute("DELETE FROM members WHERE ticker=?", (ticker,))
    if gid is not None:
        if not con.execute("SELECT 1 FROM groups WHERE id=?", (gid,)).fetchone():
            raise UserError("That group no longer exists")
        con.execute("INSERT INTO members VALUES (?,?)", (ticker, gid))


def assign(b):
    with write_lock, db() as con:
        put_member(con, str(b["ticker"]), b.get("group_id"))


def delete_group(gid):
    with write_lock, db() as con:
        con.execute("DELETE FROM groups WHERE id=?", (gid,))


# ---------- web server ----------

STATIC = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}
# Read once at startup, so the page always matches the running server even if files are updated.
PAGES = {path: ((HERE / "static" / name).read_bytes(), ctype) for path, (name, ctype) in STATIC.items()}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self):
        try:
            # Only this app's own page may talk to the server, not other websites you have open.
            if self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
                return self.reply(403, {"error": "Forbidden"})
            url = urlparse(self.path)
            if self.command == "GET":
                return self.get(url.path, {k: v[0] for k, v in parse_qs(url.query).items()})
            if self.headers.get("Content-Type") != "application/json":
                return self.reply(415, {"error": "Expected JSON"})
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
            self.write(url.path, body)
        except UserError as e:
            self.reply(400, {"error": str(e)})
        except ConnectionError:
            pass
        except Exception:
            traceback.print_exc()
            self.reply(500, {"error": "Something went wrong. Details are in the Tradebook window."})

    do_GET = do_POST = do_PUT = do_DELETE = handle_any

    def get(self, path, q):
        if path in PAGES:
            return self.reply(200, *PAGES[path])
        if path == "/api/state":
            return self.reply(200, state(refresh=q.get("refresh") == "1"))
        if path == "/api/chart":
            return self.reply(200, chart(q.get("ticker", ""), q.get("range", "auto")))
        self.reply(404, {"error": "Not found"})

    def write(self, path, body):
        _, _, kind, *rest = path.split("/") + [""]
        rid = int(rest[0]) if rest and rest[0].isdigit() else None
        extra = {}
        match (self.command, kind, rid is not None):
            case ("POST", "trades", False): extra = add_trades(body.get("text", ""))
            case ("PUT", "trades", True): edit_trade(rid, body)
            case ("DELETE", "trades", True): delete_trade(rid)
            case ("POST", "theses", False): extra = save_thesis(body)
            case ("DELETE", "theses", True): delete_thesis(rid)
            case ("POST", "groups", False): save_group(body)
            case ("PUT", "groups", True): save_group(body, rid)
            case ("DELETE", "groups", True): delete_group(rid)
            case ("PUT", "members", False): assign(body)
            case _: return self.reply(404, {"error": "Not found"})
        self.reply(200, dict(state(), **extra))


class Server(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows, reuse would let two copies share the port
    daemon_threads = True


def main():
    address = f"http://127.0.0.1:{PORT}"
    show = "--no-browser" not in sys.argv
    DB.parent.mkdir(parents=True, exist_ok=True)
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"Tradebook already seems to be running at {address}")
        if show:
            webbrowser.open(address)
        return
    backup()
    with db() as con:
        con.executescript(SCHEMA)
    print(f"Tradebook is running at {address}\nClose this window to stop it.")
    if show:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
