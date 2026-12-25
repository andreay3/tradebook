import unittest
from datetime import datetime
from prices import latest, without_glitches
from ledger import LedgerError, build_positions, day_pnl, mark
from trade_parser import ParseError, parse_line

NOW = datetime(2026, 12, 24, 15, 0)


def T(*rows, tk="X"):
    return [dict(id=i, ts=i, ticker=tk, side=s, qty=q, price=p, fee=f[0] if f else 0.0)
            for i, (s, q, p, *f) in enumerate(rows, 1)]


class Parse(unittest.TestCase):
    def p(self, s): return parse_line(s, NOW)

    def test_forms(self):
        for s in ("buy 100 AAPL @ 185.50", "bought 100 shares of aapl at $185.50", "b aapl 100 185.5",
                  "AAPL buy 100@185.50", "added 100 more to AAPL for 185.50", "buy 100 AAPL 185.50 at 9:45"):
            r = self.p(s)
            self.assertEqual((r["side"], r["ticker"], r["qty"], r["price"]), ("buy", "AAPL", 100, 185.5), s)

    def test_awkward_tickers(self):
        self.assertEqual(self.p("buy 100 ON at 70")["ticker"], "ON")
        r = self.p("sell all ALL 190")
        self.assertEqual((r["ticker"], r["fraction"]), ("ALL", 1))
        self.assertEqual(self.p("buy 10 S 15")["ticker"], "S")
        self.assertEqual(self.p("buy 1 brk.b 500")["ticker"], "BRK-B")
        self.assertEqual(self.p("buy 0.5 BTC-USD 90,000")["price"], 90000)

    def test_extras(self):
        r = self.p("sold half TSLA @ 240 yesterday 2:30 fee 1.25 # too early?")
        self.assertEqual((r["fraction"], r["fee"], r["note"]), (0.5, 1.25, "too early?"))
        self.assertEqual(datetime.fromtimestamp(r["ts"]), datetime(2026, 12, 23, 14, 30))
        self.assertFalse(self.p("buy 1 A 5 12/22")["has_time"])
        self.assertEqual(datetime.fromtimestamp(self.p("buy 1 A 5 12/30")["ts"]).year, 2025)

    def test_errors(self):
        for s in ("AAPL 100 185", "buy AAPL", "buy 100 AAPL", "buy 100 AAPL MSFT 5", "buy 0 AAPL 5",
                  "buy half AAPL 5", "buy 1 2 3 AAPL", "buy 1 AAPL 5 13/45", "buy 1 AAPL 5 4:30pm",
                  "buy -5 AAPL 5", "sell 150% AAPL 5", "buy 1 AAPL mkt yesterday"):
            with self.assertRaises(ParseError, msg=s):
                self.p(s)


class Glitches(unittest.TestCase):
    def bars(self, hour, *ps): return [(datetime(2026, 12, 23, hour, i), p) for i, p in enumerate(ps)]

    def test_filter(self):
        self.assertEqual([p for _, p in without_glitches(self.bars(17, 585, 547, 586))], [585, 586])
        self.assertEqual(len(without_glitches(self.bars(17, 585, 547, 548))), 3)  # a real move stays
        self.assertEqual(len(without_glitches(self.bars(11, 585, 547, 586))), 3)  # market hours untouched
        self.assertEqual(latest(self.bars(17, 585, 547))[1], 585)
        self.assertEqual(latest(self.bars(17, 585, 547, 548))[1], 548)


class Ledger(unittest.TestCase):
    def test_add_and_trim(self):
        pos, = build_positions(T(("buy", 100, 10), ("buy", 100, 12), ("sell", 50, 15)))
        m = mark(pos, 11)
        self.assertEqual([l["kind"] for l in m["legs"]], ["open", "add", "trim"])
        self.assertEqual([l["verdict"] for l in m["legs"]], ["good", "poor", "good"])
        self.assertAlmostEqual(m["realized"], 250)
        self.assertEqual([l["left"] for l in m["legs"]], [50, 100, 0])
        self.assertAlmostEqual(m["unrealized"], 50 - 100)
        self.assertAlmostEqual(sum(l["value"] for l in m["legs"][:2]), m["total"])
        self.assertAlmostEqual(m["legs"][2]["value"], 200)

    def test_closed_uses_final_exit(self):
        pos, = build_positions(T(("buy", 100, 10), ("sell", 50, 12), ("sell", 50, 14)))
        m = mark(pos, None)
        self.assertEqual([l["verdict"] for l in m["legs"]], ["good", "poor", "good"])
        self.assertAlmostEqual(m["total"], 300)

    def test_short(self):
        pos, = build_positions(T(("short", 10, 50), ("cover", 5, 40)))
        m = mark(pos, 45)
        self.assertAlmostEqual(m["total"], 75)
        self.assertEqual(m["legs"][1]["verdict"], "good")

    def test_fees_count_once(self):
        pos, = build_positions(T(("buy", 10, 10, 1), ("sell", 10, 11, 2)))
        self.assertAlmostEqual(mark(pos, None)["total"], 7)

    def test_new_position_after_flat(self):
        self.assertEqual(len(build_positions(T(("buy", 1, 1), ("sell", 1, 2), ("short", 1, 3)))), 2)

    def test_rejects(self):
        for rows in ([("sell", 1, 1)], [("buy", 1, 1), ("sell", 2, 1)], [("buy", 1, 1), ("short", 1, 1)],
                     [("cover", 1, 1)]):
            with self.assertRaises(LedgerError):
                build_positions(T(*rows))

    def test_no_price(self):
        m = mark(build_positions(T(("buy", 1, 1)))[0], None)
        self.assertIsNone(m["total"])
        self.assertEqual(m["legs"][0]["verdict"], "pending")

    def test_dividends(self):
        # $1 at ts 1.5 goes to the first 10 shares only; $2 at ts 3.5 to the 15 left after the sale
        tr = T(("buy", 10, 10), ("buy", 10, 10), ("sell", 5, 10))
        pos, = build_positions(tr, [(3.5, 2.0), (1.5, 1.0)])
        m = mark(pos, 9)
        self.assertAlmostEqual(m["dividends"], 10 + 30)
        self.assertAlmostEqual(m["gains"], -15)
        self.assertAlmostEqual(m["total"], 25)
        self.assertAlmostEqual(sum(l["value"] for l in m["legs"][:2]), m["total"])
        self.assertAlmostEqual(m["legs"][2]["value"], (10 - 9 - 2) * 5)  # sold before the $2

    def test_dividend_edges(self):
        self.assertEqual(build_positions(T(("buy", 1, 1)), [(1, 5.0)])[0]["dividends"], 0)  # bought on ex-date
        short = mark(build_positions(T(("short", 10, 50)), [(2, 1.0)])[0], 50)
        self.assertAlmostEqual(short["total"], -10)
        closed = mark(build_positions(T(("buy", 1, 10), ("sell", 1, 9.5)), [(1.5, 1.0), (9, 1.0)])[0], None)
        self.assertAlmostEqual(closed["total"], 0.5)
        self.assertEqual(closed["legs"][1]["verdict"], "good")
        self.assertAlmostEqual(day_pnl(T(("buy", 10, 5)), 9, 10, 2, 1.0), 0)

    def test_day(self):
        tr = T(("buy", 10, 5), ("buy", 10, 11), ("sell", 5, 13))
        # 10 held overnight 10->12 = 20; 10 bought at 11 = 10; 5 sold at 13 rather than 12 = 5
        self.assertAlmostEqual(day_pnl(tr, 12, 10, 2), 35)
        self.assertIsNone(day_pnl(tr, None, 10, 2))


if __name__ == "__main__":
    unittest.main()
