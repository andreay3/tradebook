# Tradebook

A simple trading log that runs on your own computer.

![Tradebook with made-up trades](docs/screenshot.png)

- Type trades in plain English: `buy 100 AAPL @ 185.50`
- See live P&L, including dividends
- Find out which adds and trims were good
- View your trades on price charts
- Group stocks your way
- Record your thesis

## Start

You need Python 3.10+.

On Windows, double-click `Start Tradebook.bat`. Otherwise:

```
pip install -r requirements.txt
python app.py
```

Your data stays in `data/`, which Git ignores. Prices come from Yahoo Finance.

Not supported: options, stock splits, non-USD stocks.
