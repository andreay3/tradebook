"""P&L maths. Shares are matched first in, first out (FIFO).

A "position" runs from flat to flat. Every trade in it is graded:
  open / add : good if those particular shares made money (sold ones at their sale
               price, the ones still held at the current price)
  trim       : good if it got a better price than the rest of the position: the current
               price while the position is open, the final exit price once it's closed
  close      : good if it locked in a profit
Dividends count in all of these. They go to the shares held before the ex-dividend date
(shorts pay them), and show up on that date rather than when the cash arrives.
"""
from datetime import date, timedelta

EPS = 1e-9


class LedgerError(ValueError):
    pass


def num(q):
    return f"{q:,.4f}".rstrip("0").rstrip(".")


def usd(v):
    return f"${v:,.2f}" if v >= 1 else f"${v:.4f}".rstrip("0").ljust(5, "0")


def _pay(pos, dividend):
    ts, per_share = dividend
    for lot in pos["lots"]:
        lot["leg"]["dividends"] += pos["dir"] * lot["left"] * per_share
        lot["div"] += pos["dir"] * per_share
    amount = pos["dir"] * pos["qty"] * per_share
    pos["div_per_share"] += per_share
    pos["dividends"] += amount
    pos["payouts"].append(dict(ts=ts, amount=amount))


def cash(v):
    return f"${v:,.2f}"


def build_positions(trades, dividends=()):
    """trades: one ticker's trades. dividends: (start of ex-date, $ per share) pairs up to today.
    Returns positions, oldest first; raises if the trades don't add up."""
    positions, pos = [], None
    due = sorted(dividends)
    for t in sorted(trades, key=lambda t: (t["ts"], t["id"])):
        while due and due[0][0] <= t["ts"]:
            d = due.pop(0)
            if pos:
                _pay(pos, d)
        side, qty, tk = t["side"], t["qty"], t["ticker"]
        if pos is None:
            if side == "sell":
                raise LedgerError(f"you don't hold any {tk} at that point (use “short” to open a short)")
            if side == "cover":
                raise LedgerError(f"there is no {tk} short to cover at that point")
            pos = dict(ticker=tk, dir=1 if side == "buy" else -1, lots=[], legs=[], qty=0.0,
                       realized=0.0, invested=0.0, dividends=0.0, div_per_share=0.0, payouts=[], opened=t["ts"], closed=None)
            positions.append(pos)
        enter, leave = ("buy", "sell") if pos["dir"] == 1 else ("short", "cover")
        if side not in (enter, leave):
            held = "long" if pos["dir"] == 1 else "short"
            raise LedgerError(f"you are {held} {num(pos['qty'])} {tk} at that point, so use "
                              f"“{enter}” to add or “{leave}” to reduce")
        leg = dict(t, avg_before=avg_cost(pos), realized=None, dividends=0.0, div_mark=pos["div_per_share"])
        if side == enter:
            leg["kind"] = "add" if pos["legs"] else "open"
            pos["lots"].append(dict(leg=leg, left=qty, price=t["price"], fee=t["fee"] / qty, div=0.0))
            leg["banked"] = 0.0
            pos["qty"] += qty
            pos["invested"] += qty * t["price"]
        else:
            if qty > pos["qty"] + EPS:
                raise LedgerError(f"you only have {num(pos['qty'])} {tk} at that point, "
                                  f"not {num(qty)}")
            need, gain = qty, 0.0
            for lot in pos["lots"]:
                used = min(lot["left"], need)
                if used <= 0:
                    continue
                g = used * (pos["dir"] * (t["price"] - lot["price"]) - lot["fee"] - t["fee"] / qty)
                lot["leg"]["banked"] += g
                leg["dividends"] += used * lot["div"]  # what these shares paid while held
                lot["left"] -= used
                need -= used
                gain += g
            pos["lots"] = [l for l in pos["lots"] if l["left"] > EPS]
            pos["qty"] -= qty
            pos["realized"] += gain
            leg["realized"] = gain
            leg["kind"] = "trim"
            if pos["qty"] <= EPS:
                pos["qty"], pos["closed"], leg["kind"] = 0.0, t["ts"], "close"
        leg["avg_after"], leg["qty_after"] = avg_cost(pos), pos["qty"]
        pos["legs"].append(leg)
        if pos["closed"]:
            pos = None
    for d in due:
        if pos:
            _pay(pos, d)
    return positions


def long_term_from(bought):
    """First day a sale counts as long-term in the US: the holding period starts the day after
    buying and must run for more than a year."""
    start = bought + timedelta(days=1)
    try:
        return start.replace(year=start.year + 1)
    except ValueError:  # Feb 29
        return date(start.year + 1, 3, 1)


def avg_cost(pos):
    q = sum(l["left"] for l in pos["lots"])
    return sum(l["left"] * l["price"] for l in pos["lots"]) / q if q > EPS else None


def _grade(v):
    return "even" if abs(v) < 0.005 else "good" if v > 0 else "poor"


def _with(dividends):
    if abs(dividends) < 0.005:
        return ""
    return f", {'including' if dividends > 0 else 'after paying'} {cash(abs(dividends))} in dividends"


def mark(pos, price):
    """Values a position at `price` (None if unknown) and grades each of its trades."""
    d, is_open = pos["dir"], pos["closed"] is None
    final = price if is_open else pos["legs"][-1]["price"]
    still = {l["leg"]["id"]: l for l in pos["lots"]}
    legs, unrealized = [], 0.0 if not is_open or price is not None else None
    for leg in pos["legs"]:
        out = {k: v for k, v in leg.items() if k not in ("banked", "div_mark")}
        kind, p, q = leg["kind"], leg["price"], leg["qty"]
        value = None  # dollars this one decision made or cost
        why = "Waiting for a price"
        if kind in ("open", "add"):
            lot = still.get(leg["id"])
            if not lot or price is not None:
                value = leg["banked"] + leg["dividends"]
                if lot:
                    u = lot["left"] * (d * (price - lot["price"]) - lot["fee"])
                    value += u
                    unrealized += u
                verb = "are up" if value > 0 else "are down"
                if not lot:
                    verb = "made" if value > 0 else "lost"
                why = f"These {num(q)} shares {verb} {cash(abs(value))}{_with(leg['dividends'])}"
            if kind == "add":
                b, a = leg["avg_before"], leg["avg_after"]
                if usd(a) != usd(b):
                    why += f"; average {'raised' if a > b else 'lowered'} from {usd(b)} to {usd(a)}"
        elif kind == "trim":
            if final is not None:
                missed = pos["div_per_share"] - leg["div_mark"]  # paid after these shares were gone
                value = d * (p - final - missed) * q
                rest = f"price is now {usd(final)}" if is_open else f"final exit was {usd(final)}"
                why = (f"{rest[0].upper()}{rest[1:]}, so trimming here "
                       + (f"saved {cash(value)}" if value > 0 else f"gave up {cash(-value)}")
                       + (", counting later dividends" if missed else ""))
        else:
            value = leg["realized"] + leg["dividends"]
            why = f"Closed out with a {'gain' if value > 0 else 'loss'} of {cash(abs(value))} on these shares{_with(leg['dividends'])}"
        out["left"] = still[leg["id"]]["left"] if leg["id"] in still else 0.0  # shares still held
        out.update(value=value, verdict=_grade(value) if value is not None else "pending", why=why)
        if out["verdict"] == "even":
            out["why"] = "Broke even" if kind != "trim" else "Same price as the rest of the position"
        legs.append(out)
    gains = None if unrealized is None else pos["realized"] + unrealized
    total = None if gains is None else gains + pos["dividends"]
    return dict(ticker=pos["ticker"], dir=d, qty=pos["qty"], avg=avg_cost(pos), last=price if is_open else None,
                value=pos["qty"] * price if is_open and price is not None else None,
                realized=pos["realized"], unrealized=unrealized, gains=gains,
                dividends=pos["dividends"], payouts=pos["payouts"], total=total,
                pct=total / pos["invested"] * 100 if total is not None else None,
                opened=pos["opened"], closed=pos["closed"], legs=legs)


def day_pnl(trades, last, prev_close, session_start, dividend=0.0):
    """P&L since the previous close for one ticker. dividend: $ per share going ex that day. None if a needed price is missing."""
    sign = {"buy": 1, "cover": 1, "sell": -1, "short": -1}
    start = end = spent = 0.0
    for t in trades:
        q = sign[t["side"]] * t["qty"]
        end += q
        if t["ts"] < session_start:
            start += q
        else:
            spent += q * t["price"] + t["fee"]
    if (abs(end) > EPS and last is None) or (abs(start) > EPS and prev_close is None):
        return None
    return (end * last if abs(end) > EPS else 0) - (start * prev_close if abs(start) > EPS else 0) - spent + start * dividend
