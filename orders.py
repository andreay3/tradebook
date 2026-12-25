"""Decides whether a limit order would have filled, from Yahoo's regular-hours price bars.

It's an estimate: the order counts as filled as soon as the price touches the limit, at the
limit or at the bar's opening price if that was better (as when a stock gaps past it).
Good-til-cancelled orders stay open until cancelled. Day orders last for the first trading
session after they're placed.
"""
from datetime import datetime, time
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
TINY = 5e-5  # Yahoo's prices carry rounding noise


def close_of(session):
    return datetime.combine(datetime.fromisoformat(session).date(), time(16, 0), ET).timestamp()


def match(order, bars, now):
    """bars: (New York datetime, open, high, low), oldest first. now: timestamp.
    Returns the order's changes: status, and price and ts if it filled; session and checked_to otherwise."""
    limit, buying = order["price"], order["side"] in ("buy", "cover")
    session, checked_to = order["session"], order["checked_to"]
    for start, first, high, low in bars:
        ts = start.timestamp()
        if ts < order["placed"] or ts < (checked_to or 0):
            continue  # a bar already under way when the order was placed might have dipped before it
        day = start.date().isoformat()
        if order["tif"] == "day":
            session = session or day
            if day > session:
                break
        if (low <= limit + TINY) if buying else (high >= limit - TINY):
            price = min(limit, first) if buying else max(limit, first)
            return dict(status="filled", price=round(price, 4), ts=ts, session=session)
        checked_to = ts  # the newest bar is still moving, so it's looked at again next time
    expired = order["tif"] == "day" and session and now > close_of(session) + 20 * 60
    return dict(status="expired" if expired else "open", session=session, checked_to=checked_to)
