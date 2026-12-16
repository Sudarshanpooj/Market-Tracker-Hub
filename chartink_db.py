"""
chartink_db.py
==============
Supabase helpers for chartink_dailydata table.
Import alongside supabase_db.py — does not modify it.

Table schema (auto-created / migrated on first call to init_chartink_table):

    chartink_dailydata
    ├── id            SERIAL PK
    ├── symbol        TEXT          NSE code, uppercased
    ├── scan_date     DATE          IST calendar date of scan
    ├── change_pct    NUMERIC(8,2)  per_chg from Chartink
    ├── close         NUMERIC(10,2) closing price
    ├── pe_ratio      NUMERIC(10,2) trailing P/E from yfinance (nullable)
    ├── market_cap    BIGINT        market cap in INR from yfinance (nullable)
    ├── first_seen_at TIMESTAMPTZ   when this symbol first appeared on scan_date
    └── last_updated  TIMESTAMPTZ   last time change_pct / close were refreshed

Unique constraint: (symbol, scan_date) — prevents any duplicate.
ON CONFLICT DO UPDATE refreshes price data and last_updated.
"""

from supabase_db import execute_query, get_cursor
from datetime import date, datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
import pandas as pd
import time
import psycopg2

# ---------------------------------------------------------------------------
# IST timezone
# ---------------------------------------------------------------------------
_IST = timezone(timedelta(hours=5, minutes=30))

# NSE market opens at 09:15 IST — data before this time is still from
# the previous trading session.
_MARKET_OPEN = (9, 15)   # (hour, minute)

# ---------------------------------------------------------------------------
# NSE 2026 trading holidays  (source: NSE circular, as provided)
# ---------------------------------------------------------------------------
_NSE_HOLIDAYS = {
    date(2026,  3,  3),   # Holi
    date(2026,  3, 26),   # Shri Ram Navami
    date(2026,  3, 31),   # Shri Mahavir Jayanti
    date(2026,  4,  3),   # Good Friday
    date(2026,  4, 14),   # Dr. Baba Saheb Ambedkar Jayanti
    date(2026,  5,  1),   # Maharashtra Day
    date(2026,  5, 28),   # Bakri Id
    date(2026,  6, 26),   # Muharram
    date(2026,  9, 14),   # Ganesh Chaturthi
    date(2026, 10,  2),   # Mahatma Gandhi Jayanti
    date(2026, 10, 20),   # Dussehra
    date(2026, 11,  8),   # Diwali – Laxmi Pujan
    date(2026, 11, 10),   # Diwali – Balipratipada
    date(2026, 11, 24),   # Prakash Gurpurb Sri Guru Nanak Dev
    date(2026, 12, 25),   # Christmas
}


def _is_non_session_date(d: date) -> bool:
    """True when 'd' is a weekend or an NSE holiday (no trading that day)."""
    return d.weekday() >= 5 or d in _NSE_HOLIDAYS


def last_trading_session_date() -> date:
    """
    Return the date whose data Chartink is currently serving.

    Rules applied in order:
    1. Pre-market window (00:00–09:14 IST on a weekday) → Chartink still
       shows the *previous* session; roll ref-date back by one day first.
    2. Keep rolling back one day at a time until we land on a real trading
       day (not a weekend, not an NSE holiday).
    """
    now = datetime.now(_IST)
    ref = now.date()

    if (now.hour, now.minute) < _MARKET_OPEN:
        ref -= timedelta(days=1)

    while _is_non_session_date(ref):
        ref -= timedelta(days=1)

    return ref


def trading_day_status() -> dict:
    """
    Describe the current market timing situation.

    Returns a dict with:
        session_date  – date whose data Chartink is serving right now
        is_live       – True if market is currently open / in post-close
        label         – short human-readable reason string for the UI banner
    """
    now    = datetime.now(_IST)
    today  = now.date()
    session = last_trading_session_date()
    pre_market = (now.hour, now.minute) < _MARKET_OPEN

    if _is_non_session_date(today):
        if today.weekday() == 5:
            label = f"Today is Saturday — market closed. Data shown is from {session.strftime('%d %b %Y')} (last trading day)."
        elif today.weekday() == 6:
            label = f"Today is Sunday — market closed. Data shown is from {session.strftime('%d %b %Y')} (last trading day)."
        else:
            label = f"Today is an NSE holiday. Data shown is from {session.strftime('%d %b %Y')} (last trading day)."
        return {"session_date": session, "is_live": False, "label": label}

    if pre_market:
        label = (
            f"Pre-market hours (before 09:15 IST). "
            f"Chartink is still showing {session.strftime('%d %b %Y')} data. "
            f"Today's data will appear after market opens at 09:15."
        )
        return {"session_date": session, "is_live": False, "label": label}

    return {"session_date": session, "is_live": True, "label": ""}


# ---------------------------------------------------------------------------
# TABLE INIT + MIGRATION
# ---------------------------------------------------------------------------

def init_chartink_table():
    """Create chartink_dailydata if it doesn't exist and run safe migrations (idempotent).

    All statements share ONE connection (each execute_query call would open a
    new connection, which is slow when the database is in another region).
    """
    with get_cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS chartink_dailydata (
                id            SERIAL PRIMARY KEY,
                symbol        TEXT          NOT NULL,
                scan_date     DATE          NOT NULL,
                change_pct    NUMERIC(8,2)  NOT NULL,
                close         NUMERIC(10,2) NOT NULL,
                first_seen_at TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
                last_updated  TIMESTAMPTZ   NOT NULL DEFAULT NOW(),
                CONSTRAINT uq_symbol_date UNIQUE (symbol, scan_date)
            );
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_cdd_scan_date ON chartink_dailydata(scan_date DESC);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_cdd_symbol ON chartink_dailydata(symbol);")
        # Safe column migrations — no-op if already present
        cur.execute("ALTER TABLE chartink_dailydata ADD COLUMN IF NOT EXISTS pe_ratio   NUMERIC(10,2);")
        cur.execute("ALTER TABLE chartink_dailydata ADD COLUMN IF NOT EXISTS market_cap BIGINT;")


# ---------------------------------------------------------------------------
# FUNDAMENTALS FETCH (yfinance, parallel)
# ---------------------------------------------------------------------------

def _fetch_one_fundamental(symbol: str) -> tuple:
    """
    Fetch PE and Market Cap using Yahoo Finance.
    NSE is primary; BSE is fallback.
    """

    import yfinance as yf

    symbol = str(symbol).strip().upper()

    pe = None
    mc = None

    for suffix in [".NS", ".BO"]:
        try:
            ticker = yf.Ticker(f"{symbol}{suffix}")
            info = ticker.get_info()

            if not isinstance(info, dict):
                continue

            # Fetch PE
            if pe is None:
                value = info.get("trailingPE")
                if value is not None:
                    value = float(value)
                    if pd.notna(value) and value > 0:
                        pe = value

            # Fetch Market Cap
            if mc is None:
                value = info.get("marketCap")
                if value is not None:
                    value = float(value)
                    if pd.notna(value) and value > 0:
                        mc = int(value)

            if pe is not None and mc is not None:
                break

        except Exception as e:
            print(f"[YFINANCE] {symbol}{suffix}: {e}")

    return symbol, pe, mc


def _fetch_fundamentals_parallel(symbols: list, timeout: float = 45.0) -> dict:

    from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError

    results = {}

    if not symbols:
        return results

    with ThreadPoolExecutor(max_workers=min(len(symbols), 5)) as executor:

        futures = {
            executor.submit(_fetch_one_fundamental, sym): sym
            for sym in symbols
        }

        try:
            for future in as_completed(futures, timeout=timeout):
                sym = futures[future]

                try:
                    _, pe, mc = future.result()
                    results[sym] = (pe, mc)

                    print(
                        f"[FUNDAMENTALS] {sym} | "
                        f"PE: {pe} | Market Cap: {mc}"
                    )

                except Exception as e:
                    print(f"[FUNDAMENTALS] {sym} failed: {e}")
                    results[sym] = (None, None)

        except TimeoutError:
            print("[FUNDAMENTALS] Fetch timeout reached.")

    for sym in symbols:
        results.setdefault(sym, (None, None))

    return results


# ---------------------------------------------------------------------------
# UPSERT  (core write function)
# ---------------------------------------------------------------------------

def upsert_scan_results(df: pd.DataFrame, scan_date: date = None) -> dict:
    """
    Upsert a DataFrame of scan results into chartink_dailydata.

    Expected columns: Symbol, Change (%), Close (₹)

    Step 1 — single-round-trip batch INSERT via execute_values (fast).
    Step 2 — parallel yfinance fetch for PE & market cap.
    Step 3 — batch UPDATE with fundamentals (only when data was retrieved).

    Returns a dict: {upserted, enriched, date}
    """
    if df.empty:
        return {"upserted": 0, "enriched": 0, "date": str(scan_date or last_trading_session_date())}

    today   = scan_date or last_trading_session_date()
    symbols = [str(row["Symbol"]).upper() for _, row in df.iterrows()]

    # Step 1 — batch upsert core price data
    # Rows are sorted by (symbol, scan_date) so concurrent upserts always
    # acquire row-locks in the same order — this eliminates deadlocks.
    core_rows = sorted(
        [
            (sym, today, float(row["Change (%)"]), float(row["Close (₹)"]))
            for sym, (_, row) in zip(symbols, df.iterrows())
        ],
        key=lambda r: (r[0], r[1]),
    )
    from psycopg2.extras import execute_values as _ev
    for attempt in range(4):
        try:
            with get_cursor() as cur:
                _ev(cur, """
                    INSERT INTO chartink_dailydata (symbol, scan_date, change_pct, close)
                    VALUES %s
                    ON CONFLICT (symbol, scan_date) DO UPDATE SET
                        change_pct   = EXCLUDED.change_pct,
                        close        = EXCLUDED.close,
                        last_updated = NOW()
                """, core_rows)
            break  # success
        except psycopg2.errors.DeadlockDetected:
            if attempt == 3:
                raise
            time.sleep(0.2 * (attempt + 1))

    # Step 2 — only fetch fundamentals for symbols missing pe_ratio / market_cap today
    missing_rows = execute_query(
        """
        SELECT symbol FROM chartink_dailydata
        WHERE scan_date = %s
          AND (pe_ratio IS NULL OR market_cap IS NULL)
        """,
        (today,),
        fetch=True,
    )
    symbols_needing_fundamentals = [r[0] for r in (missing_rows or [])]

    if symbols_needing_fundamentals:
        fundamentals = _fetch_fundamentals_parallel(symbols_needing_fundamentals)
    else:
        fundamentals = {}

    # Step 3 — batch update PE + market cap (only where fetched; skip already-populated rows)
    update_rows = [
        (pe, mc, sym, today)
        for sym, (pe, mc) in fundamentals.items()
        if pe is not None or mc is not None
    ]
    if update_rows:
        with get_cursor() as cur:
            cur.executemany("""
                UPDATE chartink_dailydata
                   SET pe_ratio   = COALESCE(pe_ratio,   %s),
                       market_cap = COALESCE(market_cap, %s)
                 WHERE symbol = %s AND scan_date = %s
            """, update_rows)

    enriched = sum(1 for pe, mc in fundamentals.values() if pe is not None or mc is not None)

    # Silent auto-purge — keep only last 60 trading sessions; runs in background
    # with no blocking UI impact
    try:
        purge_old_data()
    except Exception:
        pass

    return {"upserted": len(core_rows), "enriched": enriched, "date": today.strftime("%d-%m-%Y")}


# ---------------------------------------------------------------------------
# READ HELPERS
# ---------------------------------------------------------------------------

def get_scan_by_date(scan_date: date = None) -> pd.DataFrame:
    """Return all rows for a given scan_date, including the date itself."""
    d = scan_date or last_trading_session_date()
    rows = execute_query(
        """
        SELECT scan_date,
               symbol,
               change_pct,
               close,
               pe_ratio,
               CASE WHEN market_cap IS NOT NULL
                    THEN ROUND(market_cap / 10000000.0)
                    ELSE NULL
               END AS market_cap_cr
        FROM chartink_dailydata
        WHERE scan_date = %s
        ORDER BY change_pct DESC;
        """,
        (d,),
        fetch=True,
    )
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=[
        "Scan Date", "Symbol", "Change (%)", "Close (₹)", "PE", "Mkt Cap (Cr)"
    ])


def get_available_dates() -> list:
    """Return all distinct scan_dates present in the table, newest first."""
    rows = execute_query(
        "SELECT DISTINCT scan_date FROM chartink_dailydata ORDER BY scan_date DESC;",
        fetch=True,
    )
    return [r[0] for r in (rows or [])]


def get_all_symbols() -> list:
    """Return every distinct saved symbol, alphabetically sorted."""
    rows = execute_query(
        "SELECT DISTINCT symbol FROM chartink_dailydata ORDER BY symbol;",
        fetch=True,
    )
    return [str(r[0]).upper() for r in (rows or [])]


def get_symbol_history(symbol: str) -> pd.DataFrame:
    """Return every date a symbol appeared, with its change_pct, close, and fundamentals."""
    rows = execute_query(
        """
        SELECT scan_date,
               change_pct,
               close,
               pe_ratio,
               CASE WHEN market_cap IS NOT NULL
                    THEN ROUND(market_cap / 10000000.0)
                    ELSE NULL
               END AS market_cap_cr
        FROM chartink_dailydata
        WHERE symbol = %s
        ORDER BY scan_date DESC;
        """,
        (symbol.upper(),),
        fetch=True,
    )
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=["Date", "Change (%)", "Close (₹)", "PE", "Mkt Cap (Cr)"])


def get_repeat_appearances(min_days: int = 2) -> pd.DataFrame:
    """
    Return symbols that appeared on more than min_days distinct dates.
    Useful for spotting persistent breakout candidates.
    """
    rows = execute_query(
        """
        SELECT symbol,
               COUNT(DISTINCT scan_date)      AS days_seen,
               ROUND(AVG(change_pct), 2)      AS avg_change,
               MAX(scan_date)                 AS last_seen
        FROM chartink_dailydata
        GROUP BY symbol
        HAVING COUNT(DISTINCT scan_date) >= %s
        ORDER BY days_seen DESC, avg_change DESC;
        """,
        (min_days,),
        fetch=True,
    )
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=["Symbol", "Days Seen", "Avg Change (%)", "Last Seen"])


def nth_last_trading_session(n: int) -> date:
    """
    Return the date that was N trading sessions ago (1 = last session, 2 = two sessions back …).
    Skips weekends and NSE holidays.
    """
    ref = last_trading_session_date()
    count = 1
    while count < n:
        ref -= timedelta(days=1)
        if not _is_non_session_date(ref):
            count += 1
    return ref


def get_repeat_appearances_in_range(min_days: int, start_date: date, end_date: date) -> pd.DataFrame:
    """
    Return symbols that appeared on min_days+ distinct dates WITHIN the given date range.
    Also returns the closing price from the most recent scan date for each symbol.
    """
    rows = execute_query(
        """
        SELECT d.symbol,
               d.days_seen,
               d.avg_change,
               d.last_seen,
               c.close AS latest_close
        FROM (
            SELECT symbol,
                   COUNT(DISTINCT scan_date)      AS days_seen,
                   ROUND(AVG(change_pct), 2)      AS avg_change,
                   MAX(scan_date)                 AS last_seen
            FROM chartink_dailydata
            WHERE scan_date BETWEEN %s AND %s
            GROUP BY symbol
            HAVING COUNT(DISTINCT scan_date) >= %s
        ) d
        JOIN chartink_dailydata c ON c.symbol = d.symbol AND c.scan_date = d.last_seen
        ORDER BY d.days_seen DESC, d.avg_change DESC;
        """,
        (start_date, end_date, min_days),
        fetch=True,
    )
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=["Symbol", "Days Seen", "Avg Change (%)", "Last Seen", "Close (₹)"])


def get_symbols_by_appearance_count(days: int) -> pd.DataFrame:
    """
    Return symbols that appeared on EXACTLY 'days' distinct dates.
    Each row shows the exact dates the symbol appeared on.
    """
    rows = execute_query(
        """
        SELECT symbol,
               COUNT(DISTINCT scan_date)       AS days_seen,
               STRING_AGG(
                   TO_CHAR(scan_date, 'DD Mon'), ', ' ORDER BY scan_date
               )                              AS dates,
               ROUND(AVG(change_pct), 2)      AS avg_change,
               MAX(scan_date)                 AS last_seen
        FROM chartink_dailydata
        GROUP BY symbol
        HAVING COUNT(DISTINCT scan_date) = %s
        ORDER BY avg_change DESC;
        """,
        (days,),
        fetch=True,
    )
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=["Symbol", "Days Seen", "Dates", "Avg Change (%)", "Last Seen"])


def _get_60th_trading_session_date() -> date:
    """
    Walk backwards from today counting trading days until we hit 60.
    Returns the date of the 60th most recent trading session.
    """
    ref = last_trading_session_date()
    count = 1
    while count < 60:
        ref -= timedelta(days=1)
        if not _is_non_session_date(ref):
            count += 1
    return ref


def purge_old_data() -> int:
    """
    Delete records older than 60 trading sessions.
    Returns number of rows deleted.
    """
    cutoff = _get_60th_trading_session_date()
    execute_query(
        "DELETE FROM chartink_dailydata WHERE scan_date < %s;",
        (cutoff,),
    )
    # Return affected rows via a quick count query
    count = execute_query(
        "SELECT COUNT(*) FROM chartink_dailydata;",
        fetch=True,
    )
    return count[0][0] if count else 0


# ---------------------------------------------------------------------------
# WATCHLIST
# ---------------------------------------------------------------------------

def init_watchlist_table() -> None:
    """Create chartink_watchlist table if it does not exist (idempotent)."""
    with get_cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS chartink_watchlist (
                id              SERIAL PRIMARY KEY,
                symbol          TEXT UNIQUE NOT NULL,
                pre_entry_close NUMERIC(10,2),
                added_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        # Safe migration for existing tables (no-op if column already present)
        cur.execute("ALTER TABLE chartink_watchlist ADD COLUMN IF NOT EXISTS pre_entry_close NUMERIC(10,2);")


def add_to_watchlist(symbols: list) -> int:
    """
    Add symbols to the watchlist, silently ignoring duplicates.
    Returns the number of symbols submitted.
    """
    if not symbols:
        return 0
    from psycopg2.extras import execute_values as _ev
    with get_cursor() as cur:
        _ev(
            cur,
            "INSERT INTO chartink_watchlist(symbol) VALUES %s ON CONFLICT(symbol) DO NOTHING",
            [(s.upper(),) for s in symbols],
        )
    return len(symbols)


def remove_from_watchlist(symbols: list) -> None:
    """Remove symbols from the watchlist."""
    if not symbols:
        return
    with get_cursor() as cur:
        cur.executemany(
            "DELETE FROM chartink_watchlist WHERE symbol = %s",
            [(s.upper(),) for s in symbols],
        )


def _fetch_pre_entry_closes_parallel(sym_date_map: dict) -> dict:
    """
    Fetch the closing price of the last trading day BEFORE first_scan_date
    for each symbol.  Uses yfinance history; runs in parallel.
    Returns {symbol: float} — only for symbols where a price was found.
    """
    try:
        import yfinance as yf
    except ImportError:
        return {}

    def _one(sym, first_date):
        try:
            start = first_date - timedelta(days=10)
            hist = yf.Ticker(f"{sym}.NS").history(
                start=str(start), end=str(first_date)
            )
            if hist.empty:
                return sym, None
            return sym, float(hist["Close"].iloc[-1])
        except Exception:
            return sym, None

    results: dict = {}
    n = max(1, len(sym_date_map))
    with ThreadPoolExecutor(max_workers=min(n, 10)) as ex:
        futs = {ex.submit(_one, sym, dt): sym for sym, dt in sym_date_map.items()}
        try:
            for fut in as_completed(futs, timeout=15):
                try:
                    sym, val = fut.result()
                    if val is not None:
                        results[sym] = val
                except Exception:
                    pass
        except FuturesTimeout:
            pass
    return results


def _fetch_cmps_parallel(symbols: list) -> dict:
    """
    Fetch current market price for each symbol via yfinance fast_info.
    Returns {symbol: float} — only populated where a price was returned.
    """
    try:
        import yfinance as yf
    except ImportError:
        return {}

    def _one(sym):
        try:
            price = yf.Ticker(f"{sym}.NS").fast_info.last_price
            if price:
                return sym, float(price)
        except Exception:
            pass
        return sym, None

    results: dict = {}
    n = max(1, len(symbols))
    with ThreadPoolExecutor(max_workers=min(n, 15)) as ex:
        futs = {ex.submit(_one, sym): sym for sym in symbols}
        try:
            for fut in as_completed(futs, timeout=12):
                try:
                    sym, val = fut.result()
                    if val is not None:
                        results[sym] = val
                except Exception:
                    pass
        except FuturesTimeout:
            pass
    return results


def get_sentiment_data(symbols: list = None) -> pd.DataFrame:
    """
    Fetch signal & overall_score from sentiment_cache for the given symbols.
    If symbols is None / empty, returns the full table.
    Returns DataFrame with columns: Symbol, Signal, Confidence
    """
    if symbols:
        rows = execute_query(
            """
            SELECT symbol, signal, overall_score
            FROM sentiment_cache
            WHERE symbol = ANY(%s);
            """,
            (list(symbols),),
            fetch=True,
        )
    else:
        rows = execute_query(
            "SELECT symbol, signal, overall_score FROM sentiment_cache;",
            fetch=True,
        )
    if not rows:
        return pd.DataFrame(columns=["Symbol", "Signal", "Confidence"])
    df = pd.DataFrame(rows, columns=["Symbol", "Signal", "Confidence"])
    df["Symbol"] = df["Symbol"].str.upper()
    return df


def get_watchlist_sparklines() -> dict:
    """
    Return a price series for every watchlisted symbol:
        [pre_entry_close, *scan_date_closes, cmp]

    - pre_entry_close : closing price on the trading day BEFORE the stock
                        first appeared in the screener — fetched once via
                        yfinance and cached in chartink_watchlist.pre_entry_close.
    - scan_date_closes: all stored closes from chartink_dailydata (oldest→newest).
    - cmp             : current market price from yfinance fast_info (live).

    Returns: {symbol: [float, ...]}
    """
    # ── 1. Pull watchlist symbols + cached pre_entry_close ────────────────
    wl_rows = execute_query(
        "SELECT symbol, pre_entry_close FROM chartink_watchlist ORDER BY symbol;",
        fetch=True,
    )
    if not wl_rows:
        return {}

    symbols_pre: dict = {sym: (float(pec) if pec is not None else None)
                         for sym, pec in wl_rows}

    # ── 2. For symbols missing pre_entry_close, fetch from yfinance ───────
    missing = [s for s, pec in symbols_pre.items() if pec is None]
    if missing:
        first_dates_rows = execute_query(
            """
            SELECT symbol, MIN(scan_date) AS first_date
            FROM chartink_dailydata
            WHERE symbol = ANY(%s)
            GROUP BY symbol;
            """,
            (missing,),
            fetch=True,
        )
        fd_map = {sym: fd for sym, fd in first_dates_rows} if first_dates_rows else {}
        to_fetch = {sym: fd_map[sym] for sym in missing if sym in fd_map}

        if to_fetch:
            pre_closes = _fetch_pre_entry_closes_parallel(to_fetch)
            if pre_closes:
                with get_cursor() as cur:
                    cur.executemany(
                        "UPDATE chartink_watchlist SET pre_entry_close = %s WHERE symbol = %s",
                        [(v, k) for k, v in pre_closes.items()],
                    )
                symbols_pre.update(pre_closes)

    # ── 3. Pull all historical scan-date closes (single query) ───────────
    price_rows = execute_query(
        """
        SELECT w.symbol, d.scan_date, d.close
        FROM chartink_watchlist w
        JOIN chartink_dailydata d ON d.symbol = w.symbol
        ORDER BY w.symbol, d.scan_date ASC;
        """,
        fetch=True,
    )
    hist: dict = {}
    for sym, _dt, close in (price_rows or []):
        hist.setdefault(sym, []).append(float(close))

    # ── 4. Fetch live CMP for all symbols in parallel ─────────────────────
    cmps = _fetch_cmps_parallel(list(symbols_pre.keys()))

    # ── 5. Assemble final price series ────────────────────────────────────
    result: dict = {}
    for sym in symbols_pre:
        closes = hist.get(sym, [])
        series: list = []

        pre = symbols_pre.get(sym)
        if pre is not None:
            series.append(pre)

        series.extend(closes)

        cmp = cmps.get(sym)
        if cmp is not None and (not closes or abs(cmp - closes[-1]) > 0.01):
            series.append(cmp)

        if series:
            result[sym] = series

    return result


def get_watchlist_with_data() -> pd.DataFrame:
    """
    Return all watchlisted symbols joined with their most recent scan data.
    Columns: Symbol, Last Seen, Change (%), Close (₹), PE, Mkt Cap (Cr)
    """
    rows = execute_query(
        """
        SELECT w.symbol,
               d.scan_date                                                  AS last_seen,
               d.change_pct,
               d.close,
               d.pe_ratio,
               CASE WHEN d.market_cap IS NOT NULL
                    THEN ROUND(d.market_cap / 10000000.0)
                    ELSE NULL
               END                                                          AS market_cap_cr
        FROM chartink_watchlist w
        LEFT JOIN LATERAL (
            SELECT scan_date, change_pct, close, pe_ratio, market_cap
            FROM   chartink_dailydata
            WHERE  symbol = w.symbol
            ORDER  BY scan_date DESC
            LIMIT  1
        ) d ON TRUE
        ORDER BY w.added_at DESC;
        """,
        fetch=True,
    )
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows, columns=[
        "Symbol", "Last Seen", "Change (%)", "Close (₹)", "PE", "Mkt Cap (Cr)"
    ])
