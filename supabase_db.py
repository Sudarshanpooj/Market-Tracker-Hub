"""
Supabase PostgreSQL Connectivity Module
========================================

Reusable database connection layer for Supabase PostgreSQL.

Connection string format:
    Configure SUPABASE_DATABASE_URL in Streamlit Secrets or the environment.
"""

import os
from contextlib import contextmanager
from datetime import datetime

import psycopg2
from psycopg2.extras import RealDictCursor

# ---------------------------------------------------------------------------
# CONFIGURATION — single source of truth for the connection string
# ---------------------------------------------------------------------------
def _get_supabase_dsn():
    """Load the database URL without embedding credentials in source."""
    dsn = os.environ.get("SUPABASE_DATABASE_URL")
    if dsn:
        return dsn

    try:
        import streamlit as st

        return st.secrets.get("SUPABASE_DATABASE_URL")
    except Exception:
        # This module can also be imported by scripts outside Streamlit.
        return None


SUPABASE_DSN = _get_supabase_dsn()

# ---------------------------------------------------------------------------
# CONNECTION
# ---------------------------------------------------------------------------
def get_connection():
    """Return a fresh psycopg2 connection."""
    if not SUPABASE_DSN:
        raise RuntimeError(
            "SUPABASE_DATABASE_URL is not configured. Set it in Streamlit "
            "Secrets or as an environment variable."
        )
    return psycopg2.connect(SUPABASE_DSN, connect_timeout=10)


@contextmanager
def get_cursor(dict_cursor=False):
    """Context manager that yields a cursor and auto-commits / rolls back."""
    conn = get_connection()
    try:
        if dict_cursor:
            cur = conn.cursor(cursor_factory=RealDictCursor)
        else:
            cur = conn.cursor()
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


# ---------------------------------------------------------------------------
# GENERIC HELPERS
# ---------------------------------------------------------------------------
def execute_query(sql, params=None, fetch=False, dict_cursor=False):
    """Run any SQL statement safely with parameterised values."""
    with get_cursor(dict_cursor=dict_cursor) as cur:
        cur.execute(sql, params if params is not None else ())
        if fetch:
            return cur.fetchall()
    return None


# ---------------------------------------------------------------------------
# TABLE SETUP
# ---------------------------------------------------------------------------
def init_tables():
    """Create the tables this project expects (idempotent)."""
    tables = [
        """
        CREATE TABLE IF NOT EXISTS watchlist (
            symbol TEXT PRIMARY KEY,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS stockhistory (
            symbol TEXT PRIMARY KEY,
            latest_signal TEXT,
            price NUMERIC,
            pe NUMERIC,
            market_cap NUMERIC,
            date_checked TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_date_checked
            ON stockhistory(date_checked DESC);
        """,
        """
        CREATE TABLE IF NOT EXISTS gpt_notes (
            id SERIAL PRIMARY KEY,
            stock_symbol TEXT NOT NULL,
            note TEXT NOT NULL,
            watchlist BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_gpt_symbol
            ON gpt_notes USING btree (upper(stock_symbol));
        """,
        """
        CREATE TABLE IF NOT EXISTS snapimages (
            id SERIAL PRIMARY KEY,
            symbol TEXT NOT NULL,
            image_data BYTEA NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_snap_created
            ON snapimages(created_at DESC);
        """,
    ]
    for sql in tables:
        execute_query(sql)


# ---------------------------------------------------------------------------
# WATCHLIST
# ---------------------------------------------------------------------------
def save_watchlist(symbol):
    """Add a symbol to the watchlist (upsert - ignores duplicates)."""
    execute_query(
        "INSERT INTO watchlist (symbol) VALUES (%s) ON CONFLICT (symbol) DO NOTHING;",
        (symbol.upper(),),
    )


def get_watchlist():
    """Return all watchlist symbols as a list."""
    rows = execute_query(
        "SELECT symbol FROM watchlist ORDER BY symbol ASC;",
        fetch=True,
    )
    return [row[0] for row in (rows or [])]


def delete_watchlist(symbol):
    """Remove a symbol from the watchlist."""
    execute_query(
        "DELETE FROM watchlist WHERE symbol = %s;",
        (symbol.upper(),),
    )


# ---------------------------------------------------------------------------
# STOCK HISTORY
# ---------------------------------------------------------------------------
def save_stock_history(symbol, signal, price=None, pe=None, market_cap=None):
    """Upsert a stock-analysis result into stockhistory with price, PE and market cap."""
    clean_symbol = symbol.upper()
    for suffix in [".NS", ".BO"]:
        if clean_symbol.endswith(suffix):
            clean_symbol = clean_symbol[: -len(suffix)]

    execute_query(
        """
        INSERT INTO stockhistory (symbol, latest_signal, price, pe, market_cap, date_checked)
        VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (symbol)
        DO UPDATE SET
            latest_signal = EXCLUDED.latest_signal,
            price = EXCLUDED.price,
            pe = EXCLUDED.pe,
            market_cap = EXCLUDED.market_cap,
            date_checked = CURRENT_TIMESTAMP;
        """,
        (
            clean_symbol,
            signal.upper(),
            float(price) if price is not None else None,
            float(pe) if pe is not None else None,
            float(market_cap) if market_cap is not None else None,
        ),
    )

    # Keep only latest 400 records
    execute_query(
        """
        DELETE FROM stockhistory
        WHERE symbol NOT IN (
            SELECT symbol FROM stockhistory
            ORDER BY date_checked DESC
            LIMIT 400
        );
        """
    )


def get_stock_history(limit=100):
    """Return recent stock history rows."""
    return execute_query(
        """
        SELECT symbol, latest_signal, price, date_checked
        FROM stockhistory
        ORDER BY date_checked DESC
        LIMIT %s;
        """,
        (limit,),
        fetch=True,
    )


# ---------------------------------------------------------------------------
# GPT NOTES
# ---------------------------------------------------------------------------
def add_gpt_note(symbol, note):
    """Insert a new GPT analysis note."""
    execute_query(
        "INSERT INTO gpt_notes (stock_symbol, note) VALUES (%s, %s);",
        (symbol, note),
    )


def get_gpt_notes(symbol=None, search=None, dict_cursor=True):
    """Fetch GPT notes. Optionally filter by symbol or text search."""
    if symbol:
        sql = "SELECT * FROM gpt_notes WHERE stock_symbol = %s ORDER BY updated_at DESC;"
        return execute_query(sql, (symbol,), fetch=True, dict_cursor=dict_cursor)
    elif search:
        sql = """
            SELECT * FROM gpt_notes
            WHERE stock_symbol ILIKE %s OR note ILIKE %s
            ORDER BY updated_at DESC;
        """
        pattern = f"%{search}%"
        return execute_query(sql, (pattern, pattern), fetch=True, dict_cursor=dict_cursor)
    else:
        sql = "SELECT * FROM gpt_notes ORDER BY updated_at DESC;"
        return execute_query(sql, fetch=True, dict_cursor=dict_cursor)


def update_gpt_note(note_id, note):
    """Update an existing note by id."""
    execute_query(
        "UPDATE gpt_notes SET note=%s, updated_at=%s WHERE id=%s;",
        (note, datetime.now(), note_id),
    )


def delete_gpt_note(note_id):
    """Delete a note by id."""
    execute_query("DELETE FROM gpt_notes WHERE id=%s;", (note_id,))


def toggle_gpt_note_watchlist(note_id, cur_val):
    """Toggle the watchlist flag for a note."""
    execute_query(
        "UPDATE gpt_notes SET watchlist=%s WHERE id=%s",
        (not cur_val, note_id),
    )


# ---------------------------------------------------------------------------
# SNAP IMAGES
# ---------------------------------------------------------------------------
def save_snap_image(symbol, img_bytes):
    """Save a chart PNG to the snapimages table; keep only the latest 30."""
    clean_symbol = symbol.upper().replace(".NS", "").replace(".BO", "").strip()
    execute_query(
        "INSERT INTO snapimages (symbol, image_data) VALUES (%s, %s);",
        (clean_symbol, psycopg2.Binary(img_bytes)),
    )
    execute_query(
        """
        DELETE FROM snapimages
        WHERE id NOT IN (
            SELECT id FROM snapimages ORDER BY created_at DESC LIMIT 30
        );
        """
    )


def get_snap_images(limit=10):
    """Return the latest *limit* (symbol, image_data) rows, newest first."""
    rows = execute_query(
        "SELECT symbol, image_data FROM snapimages ORDER BY created_at DESC LIMIT %s;",
        (limit,),
        fetch=True,
    )
    return rows or []


# ---------------------------------------------------------------------------
# Stand-alone test
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print("Testing Supabase connection ...")
    init_tables()
    print("Tables ensured.")

    rows = execute_query("SELECT version();", fetch=True)
    print("PostgreSQL version:", rows[0][0])
    print("Connection OK.")
