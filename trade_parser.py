"""Turns lines like "bought 100 AAPL @ 185.50 yesterday 9:45am # breakout" into trades."""
import re
from datetime import datetime, timedelta

ACTIONS = {
    "buy": "buy", "bought": "buy", "b": "buy", "add": "buy", "added": "buy", "long": "buy",
    "sell": "sell", "sold": "sell", "s": "sell", "trim": "sell", "trimmed": "sell",
    "short": "short", "shorted": "short", "ss": "short",
    "cover": "cover", "covered": "cover", "bc": "cover",
}
FILLER = {"shares", "share", "sh", "shs", "of", "x", "my", "more", "to", "on", "position",
          "the", "i", "in", "from", "and", "a", "an", "another", "stock", "price"}
PRICE_WORDS = {"@", "at", "for"}
MARKET = {"mkt", "market"}
LIMIT = {"limit", "lmt"}
NUMBER = re.compile(r"\$?(\d+(?:\.\d*)?|\.\d+)$")
TICKER = re.compile(r"\$?\^?[A-Za-z][A-Za-z0-9.\-=]{0,14}$")


class ParseError(ValueError):
    pass


def normalize_ticker(raw):
    t = raw.strip().lstrip("$").upper()
    return re.sub(r"^([A-Z]+)\.([AB])$", r"\1-\2", t)  # BRK.B -> BRK-B, as Yahoo spells it


def _take(pattern, text):
    m = re.search(pattern, text, re.I)
    return (m, text[:m.start()] + " " + text[m.end():]) if m else (None, text)


def _parse_when(text, now):
    """Returns (datetime, has_time, remaining text)."""
    day = None
    try:
        m, text = _take(r"(?<!\S)(\d{4})-(\d{1,2})-(\d{1,2})(?!\S)", text)
        if m:
            day = datetime(*map(int, m.groups())).date()
        else:
            m, text = _take(r"(?<!\S)(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?(?!\S)", text)
            if m:
                mo, d, y = int(m[1]), int(m[2]), m[3]
                if y:
                    day = datetime(int(y) + (2000 if len(y) == 2 else 0), mo, d).date()
                else:
                    day = datetime(now.year, mo, d).date()
                    if day > now.date():
                        day = datetime(now.year - 1, mo, d).date()
            else:
                m, text = _take(r"\b(today|yesterday)\b", text)
                if m:
                    day = now.date() - timedelta(days=m[1].lower() == "yesterday")
        m, text = _take(r"(?<!\S)(\d{1,2}):(\d{2})\s*([ap]m)?(?!\S)", text)
        if m:
            h, mi, ap = int(m[1]), int(m[2]), (m[3] or "").lower()
            if ap:
                if not 1 <= h <= 12:
                    raise ValueError
                h = h % 12 + (12 if ap == "pm" else 0)
            elif not m[1].startswith("0") and (1 <= h <= 3 or (h, mi) == (4, 0)):
                h += 12  # a bare "2:30" means the afternoon
            when = datetime.combine(day or now.date(), datetime.min.time()).replace(hour=h, minute=mi)
            has_time = True
        elif day is None or day == now.date():
            when, has_time = now, True
        else:
            when, has_time = datetime.combine(day, datetime.min.time()).replace(hour=12), False
    except ValueError:
        raise ParseError("that date or time isn't valid")
    if when > now + timedelta(minutes=1):
        raise ParseError(f"{when:%b %d %Y %H:%M} is in the future")
    return when, has_time, text


def parse_line(line, now=None):
    """qty is a number, or None with `fraction` set (sell all / half / 25%). price None = market.
    order is None for a trade, or "day" / "gtc" for a limit order."""
    now = now or datetime.now()
    text, _, note = line.partition("#")
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    m, text = _take(r"\b(?:fees?|commission)\s*\$?(\d+(?:\.\d+)?)", text)
    fee = float(m[1]) if m else 0.0
    gtc, text = _take(r"\b(?:gtc|good[ -](?:un)?till?[ -]cancell?ed)\b", text)
    day, text = _take(r"\bday (?:order|only)\b", text)
    limit = bool(gtc or day)
    when, has_time, text = _parse_when(text, now)

    side = qty = price = fraction = None
    market = want_price = False
    numbers, words = [], []
    for tok in text.replace("@", " @ ").replace(",", " ").split():
        low = tok.lower()
        num = NUMBER.match(tok)
        if num:
            value = float(num[1])
            if want_price or tok.startswith("$"):
                if price is not None:
                    raise ParseError("found two prices")
                price = value
            else:
                numbers.append(value)
            want_price = False
        elif re.fullmatch(r"\d+(\.\d+)?%", tok) and fraction is None:
            fraction = float(tok[:-1]) / 100
        elif low in LIMIT:
            limit = True
            want_price = bool(numbers or fraction)  # "buy 100 AAPL limit 180", not "limit buy 100 AAPL"
        elif low in PRICE_WORDS:
            want_price = True
        elif side is None and low in ACTIONS:
            side = ACTIONS[low]
        elif fraction is None and low in ("all", "half", "rest") and side in ("sell", "cover"):
            fraction = 0.5 if low == "half" else 1.0
        elif low in MARKET:
            market = True
        else:
            words.append(tok)

    tickers = [w for w in words if w.lower() not in FILLER]
    if not tickers:  # real tickers such as ON or A look like filler; accept them in capitals
        tickers = [w for w in words if w.isupper()]
    if limit and len(tickers) > 1:  # "limit 180 day"; on its own, DAY is a ticker
        tickers = [w for w in tickers if w.lower() != "day"] or tickers
    if side is None:
        raise ParseError("start with buy, sell, short or cover")
    if not tickers:
        raise ParseError("no ticker found")
    if len(tickers) > 1:
        raise ParseError(f"not sure what to do with “{' '.join(tickers[1:])}” (put notes after a #)")
    if not TICKER.match(tickers[0]):
        raise ParseError(f"“{tickers[0]}” doesn't look like a ticker")

    if fraction is None:
        if not numbers:
            raise ParseError("no share count found")
        qty = numbers.pop(0)
        if qty <= 0:
            raise ParseError("share count must be more than zero")
    else:
        if side not in ("sell", "cover"):
            raise ParseError("percentages only work when selling or covering")
        if not 0 < fraction <= 1:
            raise ParseError("percentage must be between 0 and 100")
    if price is None and numbers:
        price = numbers.pop(0)
    if numbers:
        raise ParseError("too many numbers: use “buy 100 AAPL @ 185.50”")
    if limit and (market or price is None):
        raise ParseError("a limit order needs a price: “buy 100 AAPL limit 180 gtc”")
    if price is None and not market:
        raise ParseError("no price found: add “@ 185.50”, or “@ mkt” for the current price")
    if price is not None and price <= 0:
        raise ParseError("price must be more than zero")
    if price is None and (now - when) > timedelta(minutes=5):
        raise ParseError("“mkt” only works for trades made just now")
    return dict(side=side, ticker=normalize_ticker(tickers[0]), qty=qty, fraction=fraction,
                price=price, fee=fee, note=note.strip(), ts=when.timestamp(), has_time=has_time,
                order=("gtc" if gtc else "day") if limit else None)
