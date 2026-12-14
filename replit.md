# Chartink Screener

## Purpose

Streamlit application for Indian-stock screening and monitoring.

**Flow:** Chartink live scan → filtered results → Supabase history → recurring-signal analysis → optional allocation → watchlist tracking.

Tabs:

1. **Live Scan**
2. **Daily History**
3. **Recurring Signals**
4. **⭐ Watchlist**

---

## User-facing features

### Sidebar

- **Min Change (%)**: −0.5 to 10%, default 0.5%.
- **Top N Stocks**: 5–100, default 30.
- **Auto-save on scan**: saves one result per trading session when enabled.

### Live Scan

Fetches Chartink results using:

- Monthly MACD (26,12,9) > 0.
- Monthly RSI (14) > 69.
- Latest close > ₹20.
- Latest volume > 50,000.
- Market cap > ₹250 Cr.
- At least one MACD breakout: (5,8,3), (13,21,8), or (26,12,9) above its 35-period one-month-ago maximum.

Displays stock count, average change, top gainer, price range, and a table with:
`#`, `Symbol`, `Change (%)`, `Close (₹)`.

Actions:

- Save/upsert to database by `(symbol, scan_date)`.
- Download CSV.
- Auto-save.

### Daily History

- Browse all saved scan dates, newest first.
- View stocks, change, close, trailing PE, and market cap.
- Select **any symbol in the database**, not only symbols from the selected date.
- View full symbol history across saved dates.
- Add the selected symbol to Watchlist.
- Query stocks appearing on exactly N dates.

### Recurring Signals

Filters:

- Last N trading days or custom date range.
- Minimum streak: 2–30 days.
- Maximum price: ₹100–₹1,00,000; default **₹7,000**.

The table shows:
`#`, `Symbol`, `Conviction`, `Days Seen`, `Avg Change (%)`, `Last Seen`, `Signal`, `Confidence`.

The price cap is applied before display and allocation. Stocks above the cap are listed as excluded.

Sentiment is read from `sentiment_cache`.

### Investment Allocator

Located inside Recurring Signals.

- Uses only `BUY` and `STRONG BUY` symbols.
- Excludes `HOLD`, `CAUTION`, `NEUTRAL`, missing, or unavailable signals.
- Fetches prices and upper-circuit history in one batch through yfinance when Calculate/Recalculate is clicked.
- Supports leftover redistribution.
- Persists the latest result in session state and marks it stale when inputs change.

Allocation weight:

```text
streak_weight = 1 + log2(max(streak - 4 + 1, 1))
momentum_boost = 1 + clamp(avg_change - 1, 0, 9) / 18
effective_weight = streak_weight × momentum_boost × uc_penalty
```

Examples:

```text
4d=1.00×, 5d=2.00×, 6d=2.58×, 7d=3.00×, 10d=3.81×
```

Upper-circuit penalty:

```text
0 days=1.00×, 1 day=0.90×, 2 days=0.75×, 3+ days=0.25×
```

Shares are floor-rounded. Optional redistribution spends leftover cash one share at a time using conviction and shortfall.

This is a transparent heuristic, not a prediction model. Review concentration, liquidity, execution, and personal risk limits before investing.

### Watchlist

- Shows starred symbols, latest close/change, PE, last seen, and price-trend sparkline.
- Sparkline includes pre-entry close, stored scan closes, and current market price.
- Supports isolated refresh, remove selected symbols, and manual symbol addition.

---

## Code structure

| File | Responsibility |
|---|---|
| `chartink_screener.py` | Streamlit entry point, tabs, widgets, filters, display, caching |
| `chartink_db.py` | Supabase queries, scan persistence, history, recurring data, sentiment, watchlist |
| `investment_allocator.py` | Allocation formulas, batch price/UC fetch, redistribution, allocator UI |
| `supabase_db.py` | Low-level PostgreSQL connection and query helpers |

Run command:

```bash
.pythonlibs/bin/python -m streamlit run chartink_screener.py --server.port 5000
```

---

## Database

### `chartink_dailydata`

One row per symbol and scan date:

`symbol`, `scan_date`, `change_pct`, `close`, `pe_ratio`, `market_cap`, timestamps.

Unique key: `(symbol, scan_date)`.

### `chartink_watchlist`

Starred symbols, added timestamp, and cached pre-entry close.

### `sentiment_cache`

External sentiment by symbol:

`symbol`, `signal`, `overall_score`.

The UI labels `overall_score` as Confidence.

Historical scan data is purged after 60 trading sessions.

---

## Caching and session state

| Data | TTL |
|---|---:|
| Chartink live scan | 5 min |
| Available dates / scans | 2 min |
| Symbol universe / history | 5 min |
| Appearance counts | 5 min |
| Recurring range | 2 min |
| Sentiment | 5 min |
| Watchlist data | 60 sec |
| Watchlist sparklines | 5 min |

Important invalidation:

- Saving a scan clears date, scan, and symbol-universe caches.
- Adding/removing watchlist items clears watchlist caches.

Session keys include:

`hist_date`, `hist_symbol`, `rec_mode`, `rec_n`, `rec_min_days`, `rec_max_price`, `alloc_result`, `alloc_result_key`.

Keep expensive network/database work inside cached functions or explicit user actions.

---

## External sources

- **Chartink.com**: live screener results.
- **Supabase PostgreSQL**: saved scans, watchlist, sentiment cache.
- **yfinance**: PE/market-cap enrichment, allocator prices/upper-circuit detection, watchlist price history.
- **SignalEdge cache**: sentiment signal and confidence overlay.

---

## Market calendar

- NSE holidays for 2026 are defined in `chartink_db.py`.
- Weekends and holidays are excluded.
- Before 09:15 IST, the app uses the previous trading session and explains this in the UI.
- Use the existing trading-date helpers for new date-based features.

## Extension guidelines

- Preserve the four-tab flow unless a feature clearly needs a new surface.
- Prefer cached database wrappers over direct queries in UI code.
- Invalidate related caches immediately after writes.
- Keep allocator eligibility restricted to actionable signals.
- Use batch network calls instead of per-symbol calls.
- Add new session-state defaults centrally.
- Keep `replit.md` updated when user-visible behavior, data tables, or allocation rules change.