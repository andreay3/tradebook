# Tradebook

Double-click **Start Tradebook.bat**. It opens http://127.0.0.1:8765 in your browser. Close its window to stop it.

- Your trades, groups and theses live in `data/trades.db`. Each start saves a dated copy next to it
  (`trades-backup-<date>_<time>.db`). Old copies are never deleted, so clear them out when you like.
- To restore one: close Tradebook, move `trades.db` aside, and copy the backup to `data/trades.db`.
- Dividends come from Yahoo, using the shares in this log on each ex-dividend date. They count from that date,
  usually days or weeks before the cash arrives. Reinvested dividends aren't added as new shares.
- P&L matches shares first in, first out (FIFO), so locked-in P&L and average cost can differ from a broker
  that uses average cost. Total P&L is the same either way.
- How each trade is graded is described at the top of `ledger.py`.
- Not handled: options, currencies other than USD, and stock splits (after a split, edit the
  older trades to the new share count and price).
- Tests: `python -m unittest`
