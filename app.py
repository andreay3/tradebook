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

import orders
import prices
from ledger import EPS, LedgerError, build_positions, day_pnl, long_term_from, mark, num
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
CREATE TABLE IF NOT EXISTS accounts (  -- nicknames typed by the user, never read from broker files
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE, color INTEGER,
  taxable INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS account_members (
  ticker TEXT PRIMARY KEY, account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS orders (  -- limit orders; status: open, filled, cancelled, expired or problem
  id INTEGER PRIMARY KEY AUTOINCREMENT, placed REAL NOT NULL, ticker TEXT NOT NULL, side TEXT NOT NULL,
  qty REAL NOT NULL CHECK (qty > 0), price REAL NOT NULL CHECK (price > 0), fee REAL NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '', tif TEXT NOT NULL CHECK (tif IN ('day','gtc')), status TEXT NOT NULL DEFAULT 'open',
  session TEXT, checked_to REAL, ended REAL, fill_price REAL, trade_id INTEGER, reason TEXT);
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
    order_warning = check_orders() if refresh else None
    with db() as con:
        order_rows = [dict(r) for r in con.execute("SELECT * FROM orders ORDER BY placed DESC, id DESC")]
        by_ticker = trades_by_ticker(con)
        groups = [dict(r) for r in con.execute("SELECT * FROM groups ORDER BY id")]
        theses = [dict(r) for r in con.execute("SELECT * FROM theses ORDER BY ts, id")]
        members = {r["ticker"]: r["group_id"] for r in con.execute("SELECT * FROM members")}
        accounts = [dict(r) for r in con.execute("SELECT * FROM accounts ORDER BY id")]
        account_members = {r["ticker"]: r["account_id"] for r in con.execute("SELECT * FROM account_members")}
    if refresh:
        update_dividends(by_ticker)
    divs = load_dividends()
    built = {t: build_positions(ts, divs.get(t, ())) for t, ts in by_ticker.items()}
    open_ = {t for t, ps in built.items() if ps and not ps[-1]["closed"]}
    recent = {t for t, ts in by_ticker.items() if ts[-1]["ts"] > time.time() - 5 * 86400}
    waiting = {o["ticker"] for o in order_rows if o["status"] == "open"}
    warning = (prices.refresh(open_ | recent | waiting) or order_warning) if refresh else None
    for o in order_rows:
        q = prices.quote(o["ticker"])
        o["last"] = q["price"] if q else None

    positions = []
    for t, ps in built.items():
        q = prices.quote(t)
        for p in ps:
            m = mark(p, q["price"] if q else None)
            m["id"] = p["legs"][0]["id"]
            for leg in m["legs"]:
                if leg["left"] > EPS:
                    first = long_term_from(date.fromtimestamp(leg["ts"]))
                    leg["long_term_from"], leg["long_term"] = midnight(first), date.today() >= first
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
    return dict(positions=positions, groups=groups, members=members, accounts=accounts, account_members=account_members, theses=theses, orders=order_rows, warning=warning,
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


# ---------- limit orders ----------

ORDER_IDLE = 600  # outside market hours, nothing can fill, so check less often
_orders_checked = {}


def check_orders():
    """Fills or expires open orders from the prices since they were last checked. Returns a warning or None."""
    with db() as con:
        waiting = [dict(r) for r in con.execute("SELECT * FROM orders WHERE status='open'")]
    now = time.time()
    due = [o for o in waiting if prices.market_hours() or "-" in o["ticker"]
           or now - _orders_checked.get(o["id"], 0) > ORDER_IDLE]
    if not due:
        return None
    since = {}
    for o in due:
        since[o["ticker"]] = min(since.get(o["ticker"], now), o["checked_to"] or o["placed"])
    bars = prices.bars_since(since)
    found = []
    for o in due:
        if o["ticker"] in bars:
            found.append((o, orders.match(o, bars[o["ticker"]], now)))
            _orders_checked[o["id"]] = now
    found.sort(key=lambda f: (f[1].get("ts", 0), f[0]["id"]))  # log fills in the order they happened
    for o, r in found:
        with write_lock:
            finish_order(o, r, now)
    missing = sorted({o["ticker"] for o in due} - set(bars))
    return f"Couldn't check limit orders for {', '.join(missing)}" if missing else None


def finish_order(o, r, now):
    trade_id = reason = None
    status = r["status"]
    if status == "filled":
        note = "Limit order, estimated fill" + (f". {o['note']}" if o["note"] else "")
        try:
            with db() as con:
                if not still_open(con, o):
                    return
                trade_id = con.execute("INSERT INTO trades (ts,has_time,ticker,side,qty,price,fee,note) VALUES (?,1,?,?,?,?,?,?)",
                                       (r["ts"], o["ticker"], o["side"], o["qty"], r["price"], o["fee"], note)).lastrowid
                check(con, o["ticker"])
                con.execute("UPDATE orders SET status='filled', ended=?, fill_price=?, session=?, trade_id=? WHERE id=?",
                            (r["ts"], r["price"], r["session"], trade_id, o["id"]))
            return
        except LedgerError as e:  # the trade was rolled back
            status, reason = "problem", str(e)
    with db() as con:
        if still_open(con, o):
            con.execute("UPDATE orders SET status=?, session=?, checked_to=?, ended=?, fill_price=?, reason=? WHERE id=?",
                        (status, r.get("session"), r.get("checked_to", o["checked_to"]),
                         None if status == "open" else r.get("ts") or orders.close_of(r["session"]),
                         r.get("price"), reason, o["id"]))


def still_open(con, o):  # another tab may have filled it, or it was just cancelled
    return con.execute("SELECT 1 FROM orders WHERE id=? AND status='open'", (o["id"],)).fetchone()


def place_order(con, p):
    """Saves a limit order after checking it against the current position, as a broker would."""
    t, side = p["ticker"], p["side"]
    ps = build_positions(trades_by_ticker(con, t).get(t, []))
    pos = ps[-1] if ps and not ps[-1]["closed"] else None
    if pos and side not in (("buy", "sell") if pos["dir"] == 1 else ("short", "cover")):
        raise UserError(f"you are {'long' if pos['dir'] == 1 else 'short'} {t}, so that order doesn't fit")
    if side in ("sell", "cover"):
        held = pos["qty"] if pos else 0
        if held <= EPS:
            raise UserError(f"you don't have any {t} to {side}")
        tied = con.execute("SELECT COALESCE(SUM(qty),0) FROM orders WHERE status='open' AND ticker=? AND side=?",
                           (t, side)).fetchone()[0]
        if p["qty"] is None:
            p["qty"] = part_of(held, p["fraction"])
        if p["qty"] > held - tied + EPS:
            raise UserError(f"you have {num(held)} {t}" + (f", with {num(tied)} already in other open orders" if tied else "")
                            + f", so you can't {side} {num(p['qty'])}")
    placed = p["ts"] if p["has_time"] else midnight(date.fromtimestamp(p["ts"]))
    con.execute("INSERT INTO orders (placed,ticker,side,qty,price,fee,note,tif) VALUES (?,?,?,?,?,?,?,?)",
                (placed, t, side, p["qty"], p["price"], p["fee"], p["note"], p["order"]))


def part_of(held, fraction):
    q = held * fraction
    if fraction < 1 and abs(held - round(held)) < EPS and q >= 1:
        q = math.floor(q + 0.5)  # whole-share holdings stay whole
    return min(q, held)


def cancel_order(oid):
    with write_lock, db() as con:
        if not con.execute("UPDATE orders SET status='cancelled', ended=? WHERE id=? AND status='open'",
                           (time.time(), oid)).rowcount:
            raise UserError("That order is no longer open")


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
    fresh = {p["ticker"] for _, _, p in parsed if p["ticker"] not in known or p["price"] is None or p["order"]}
    prices.refresh(fresh)
    with write_lock, db() as con:
        for i, line, p in parsed:
            t = p["ticker"]
            try:
                if p["order"]:
                    place_order(con, p)
                    added.append(p)
                    q = prices.quote(t)
                    if q and (q["price"] <= p["price"] if p["side"] in ("buy", "cover") else q["price"] >= p["price"]):
                        notes.append(f"{t} is at ${q['price']:,.2f}, so this should fill as soon as the market is open.")
                    continue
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
                    p["qty"] = part_of(held, p["fraction"])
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


# Stocks can be sorted two ways that work alike: the user's own groups, and accounts.
SORTS = {"groups": ("groups", "members", "group_id"), "accounts": ("accounts", "account_members", "account_id")}


def save_group(sort, b, gid=None):
    table, _, _ = SORTS[sort]
    what = "account" if sort == "accounts" else "group"
    name = str(b.get("name", "")).strip()
    if "name" in b or gid is None:
        if not name or name.lower() in ("ungrouped", "no account set"):
            raise UserError(f"Give the {what} a name")
    with write_lock, db() as con:
        try:
            if gid is None:
                used = {r[0] for r in con.execute(f"SELECT color FROM {table}")}
                color = next((i for i in range(MAX_COLORS) if i not in used), None)
                gid = con.execute(f"INSERT INTO {table} (name,color) VALUES (?,?)", (name, color)).lastrowid
            elif name:
                con.execute(f"UPDATE {table} SET name=? WHERE id=?", (name, gid))
        except sqlite3.IntegrityError:
            raise UserError(f"There's already {'an' if what == 'account' else 'a'} {what} called {name}")
        if sort == "accounts" and "taxable" in b:
            con.execute("UPDATE accounts SET taxable=? WHERE id=?", (1 if b["taxable"] else 0, gid))
        if b.get("ticker"):
            put_member(con, sort, b["ticker"], gid)


def put_member(con, sort, ticker, gid):
    table, members, column = SORTS[sort]
    con.execute(f"DELETE FROM {members} WHERE ticker=?", (ticker,))
    if gid is not None:
        if not con.execute(f"SELECT 1 FROM {table} WHERE id=?", (gid,)).fetchone():
            raise UserError("That group no longer exists")
        con.execute(f"INSERT INTO {members} (ticker, {column}) VALUES (?,?)", (ticker, gid))


def assign(sort, b):
    with write_lock, db() as con:
        put_member(con, sort, str(b["ticker"]), b.get("group_id"))


def delete_group(sort, gid):
    with write_lock, db() as con:
        con.execute(f"DELETE FROM {SORTS[sort][0]} WHERE id=?", (gid,))


def prepare_db():
    with db() as con:
        first = not con.execute("SELECT 1 FROM sqlite_master WHERE name='accounts'").fetchone()
        con.executescript(SCHEMA)
        if first:
            con.executemany("INSERT INTO accounts (name,color,taxable) VALUES (?,?,?)",
                            [("Taxable", 0, 1), ("Retirement", 1, 0)])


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
            case ("DELETE", "orders", True): cancel_order(rid)
            case ("POST", "theses", False): extra = save_thesis(body)
            case ("DELETE", "theses", True): delete_thesis(rid)
            case ("POST", "groups" | "accounts", False): save_group(kind, body)
            case ("PUT", "groups" | "accounts", True): save_group(kind, body, rid)
            case ("DELETE", "groups" | "accounts", True): delete_group(kind, rid)
            case ("PUT", "members", False): assign("groups", body)
            case ("PUT", "account-members", False): assign("accounts", body)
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
    prepare_db()
    print(f"Tradebook is running at {address}\nClose this window to stop it.")
    if show:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
