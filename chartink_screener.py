import streamlit as st
import pandas as pd
import requests
import base64
from bs4 import BeautifulSoup as bs

from investment_allocator import render_allocation_ui, StockInput
from chartink_db import (
    init_chartink_table,
    upsert_scan_results,
    get_scan_by_date,
    get_available_dates,
    get_all_symbols,
    get_symbol_history,
    get_repeat_appearances,
    get_repeat_appearances_in_range,
    get_symbols_by_appearance_count,
    nth_last_trading_session,
    trading_day_status,
    last_trading_session_date,
    init_watchlist_table,
    add_to_watchlist,
    remove_from_watchlist,
    get_watchlist_with_data,
    get_watchlist_sparklines,
    get_sentiment_data,
)

st.set_page_config(
    page_title="Chartink Screener",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600&display=swap');

* { font-family: 'JetBrains Mono', monospace; }
[data-testid="stAppViewContainer"] { background: #080c14; }
[data-testid="stSidebar"] { background: #0d1117; border-right: 1px solid #1e2530; }
section.main > div { padding-top: 2.5rem; }

h1, h2, h3, label, p, div { color: #c9d1d9 !important; }

[data-testid="metric-container"] {
    background: #0d1117;
    border: 1px solid #1e2530;
    border-radius: 8px;
    padding: 18px 22px;
}
[data-testid="metric-container"] label {
    font-size: 0.68rem !important;
    color: #8b949e !important;
    text-transform: uppercase;
    letter-spacing: 0.09em;
}
[data-testid="metric-container"] [data-testid="stMetricValue"] {
    font-size: 1.4rem !important;
    color: #e6edf3 !important;
    font-weight: 600;
}

.stDataFrame { border: 1px solid #1e2530 !important; border-radius: 8px !important; }
.stDownloadButton button {
    background: transparent;
    border: 1px solid #30363d;
    color: #8b949e;
    border-radius: 6px;
    font-size: 0.82rem;
}
.stDownloadButton button:hover { border-color: #58a6ff; color: #58a6ff; }
hr { border-color: #1e2530 !important; }
[data-baseweb="tab"] { color: #8b949e !important; }
[aria-selected="true"] { color: #e6edf3 !important; border-bottom: 2px solid #58a6ff !important; }
</style>
""", unsafe_allow_html=True)

SCAN_CLAUSE = (
    "( {cash} ( monthly macd line( 26,12,9 ) > 0 "
    "and monthly rsi( 14 ) > 69 "
    "and latest close > 20 and latest volume > 50000 and market cap > 250 "
    "and( {cash} ( monthly macd line( 5,8,3 ) > 1 month ago max( 35 , monthly macd line( 5,8,3 ) ) "
    "or monthly macd line( 13,21,8 ) > 1 month ago max( 35 , monthly macd line( 13,21,8 ) ) "
    "or monthly macd line( 26,12,9 ) > 1 month ago max( 35 , monthly macd line( 26,12,9 ) ) ) ) ) )"
)


_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


@st.cache_data(ttl=300, show_spinner=False)
def fetch_stock_data() -> pd.DataFrame:
    """Fetch the live Chartink scan.

    Failures raise instead of returning an empty frame: st.cache_data does not
    cache exceptions, so one transient network/Cloudflare hiccup is retried on
    the next rerun instead of being stuck for 5 minutes.
    """
    base_url    = "https://chartink.com/screener"
    process_url = "https://chartink.com/screener/process"
    with requests.Session() as s:
        s.headers.update({"user-agent": _BROWSER_UA})
        r = s.get(base_url, timeout=10)
        r.raise_for_status()
        meta = bs(r.text, "html.parser").find("meta", {"name": "csrf-token"})
        if meta is None:
            raise RuntimeError("Chartink page had no CSRF token (request may be blocked)")
        resp = s.post(
            process_url,
            headers={"x-csrf-token": meta["content"], "referer": base_url},
            data={"scan_clause": SCAN_CLAUSE},
            timeout=15,
        )
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        return pd.DataFrame(rows)


def build_display_df(raw: pd.DataFrame, min_change: float, show_count: int) -> pd.DataFrame:
    REQUIRED = ["nsecode", "per_chg", "close"]
    if not all(c in raw.columns for c in REQUIRED):
        return pd.DataFrame()
    df = (
        raw[raw["per_chg"] >= min_change][REQUIRED]
        .copy()
        .sort_values("per_chg", ascending=False)
        .head(show_count)
    )
    df.columns = ["Symbol", "Change (%)", "Close (₹)"]
    return df


def color_change(val):
    return f"color: {'#3fb950' if val > 3 else '#8b949e'}; font-weight: 600"


def color_avg_change(val):
    """
    Gradient colour scale for Avg Change (%):
      < 1%   → muted grey   (neutral / low momentum)
      1–2%   → yellow       (warming up)
      2–4%   → light green  (solid momentum)
      4–6%   → green        (strong momentum)
      6%+    → blue         (exceptional momentum)
    """
    try:
        v = float(val)
    except (TypeError, ValueError):
        return ""
    if v >= 6.0:
        color = "#58a6ff"   # blue
    elif v >= 4.0:
        color = "#3fb950"   # green
    elif v >= 2.0:
        color = "#56d364"   # light green
    elif v >= 1.0:
        color = "#e3b341"   # yellow
    else:
        color = "#8b949e"   # grey
    return f"color: {color}; font-weight: 600"


def _fmt(val, pattern, fallback="—"):
    try:
        return pattern.format(val) if pd.notna(val) and val is not None else fallback
    except Exception:
        return fallback


def _fmt_date(val):
    try:
        return val.strftime("%d %b %Y") if pd.notna(val) else "—"
    except Exception:
        return str(val)


# ---------------------------------------------------------------------------
# Cached DB wrappers  (TTLs tuned: static history = long, live data = short)
# ---------------------------------------------------------------------------
@st.cache_data(ttl=120)
def _get_dates():
    return get_available_dates()


@st.cache_data(ttl=300)        # the symbol universe changes only when a scan is saved
def _get_all_symbols():
    return get_all_symbols()


@st.cache_data(ttl=120)        # scan rows don't change after save
def _get_scan(d):
    return get_scan_by_date(d)


@st.cache_data(ttl=300)        # symbol history is static once written
def _get_sym_hist(symbol):
    return get_symbol_history(symbol)


@st.cache_data(ttl=120)
def _get_recurring(min_days):
    return get_repeat_appearances(min_days)


@st.cache_data(ttl=120)
def _get_recurring_range(min_days, start_date, end_date):
    return get_repeat_appearances_in_range(min_days, start_date, end_date)


@st.cache_data(ttl=300)
def _get_sentiment():
    return get_sentiment_data()


@st.cache_data(ttl=300)        # appearance counts are static historical data
def _get_appearance_exact(days):
    return get_symbols_by_appearance_count(days)


@st.cache_data(ttl=60)
def _get_watchlist():
    return get_watchlist_with_data()


@st.cache_data(ttl=300)
def _get_watchlist_sparklines():
    return get_watchlist_sparklines()


# ---------------------------------------------------------------------------
# Session-state bootstrap — initialise keys once so widgets never start blank
# ---------------------------------------------------------------------------
_SS_DEFAULTS = {
    "hist_date":        None,   # selected date in Daily History tab
    "hist_symbol":      None,   # selected symbol in Symbol History
    "rec_mode":         "Last N days",
    "rec_n":            6,
    "rec_min_days":     4,
    "rec_max_price":    7000,
    "alloc_result":     None,
    "alloc_result_key": None,
}
for _k, _v in _SS_DEFAULTS.items():
    if _k not in st.session_state:
        st.session_state[_k] = _v

# Migrate only the old untouched default; preserve a user's chosen cap.
if st.session_state.get("_rec_max_price_default_version") != 2:
    if st.session_state.get("rec_max_price") == 5500:
        st.session_state["rec_max_price"] = 7000
    st.session_state["_rec_max_price_default_version"] = 2


# ---------------------------------------------------------------------------
# DB init — once per session
# ---------------------------------------------------------------------------
if "db_init_done" not in st.session_state:
    try:
        init_chartink_table()
        init_watchlist_table()
        st.session_state["db_init_done"] = True
        st.session_state["db_init_error"] = None
    except Exception as e:
        st.session_state["db_init_done"] = False
        st.session_state["db_init_error"] = str(e)

# trading status — stable within session
if "trading_status" not in st.session_state:
    st.session_state["trading_status"] = trading_day_status()
_status       = st.session_state["trading_status"]
_trading_date = _status["session_date"]
_db_ok        = st.session_state.get("db_init_done", False)

# ---------------------------------------------------------------------------
# SIDEBAR
# ---------------------------------------------------------------------------
min_change = st.sidebar.slider("Min Change (%)", min_value=-0.5, max_value=10.0, value=0.5, step=0.1)
show_count = st.sidebar.number_input("Top N Stocks", min_value=5, max_value=100, value=30, step=5)
st.sidebar.divider()
auto_save = st.sidebar.toggle("Auto-save on scan", value=True)
if not _db_ok:
    st.sidebar.caption(f"⚠️ DB error: {st.session_state.get('db_init_error', '')[:60]}")

# ---------------------------------------------------------------------------
# HEADER
# ---------------------------------------------------------------------------
st.markdown("## Chartink Screener")
st.caption(f"Data for **{_trading_date.strftime('%d %b %Y')}**  ·  MACD + RSI monthly momentum")
if not _status["is_live"]:
    st.info(f"📅  {_status['label']}")

st.write("")

# ---------------------------------------------------------------------------
# TABS
# ---------------------------------------------------------------------------
tab_scan, tab_history, tab_recurring, tab_watchlist = st.tabs(
    ["Live Scan", "Daily History", "Recurring Signals", "⭐ Watchlist"]
)

# ============================================================
# TAB 1 — LIVE SCAN
# ============================================================
with tab_scan:
    _fetch_error = None
    try:
        with st.spinner("Fetching from Chartink..."):
            raw_df = fetch_stock_data()
    except Exception as e:
        raw_df = pd.DataFrame()
        _fetch_error = f"{type(e).__name__}: {e}"

    if _fetch_error:
        st.error(f"Could not fetch data from Chartink — try again shortly.  \n`{_fetch_error[:200]}`")
    elif raw_df.empty:
        st.info("Chartink returned no stocks matching the scan right now.")
    else:
        filtered = build_display_df(raw_df, min_change, show_count)

        if filtered.empty:
            st.warning(f"No stocks with change ≥ {min_change}%. Try lowering the filter.")
        else:
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Stocks",     len(filtered))
            c2.metric("Avg Change", f"{filtered['Change (%)'].mean():.2f}%")
            c3.metric("Top Gainer", f"{filtered['Change (%)'].max():.2f}%")
            c4.metric("Price Range",
                      f"₹{filtered['Close (₹)'].min():.0f} – ₹{filtered['Close (₹)'].max():.0f}")

            st.write("")

            display = filtered.copy()
            display.insert(0, "#", range(1, len(display) + 1))
            st.dataframe(
                display.style
                    .map(color_change, subset=["Change (%)"])
                    .format({"Change (%)": "{:.2f}%", "Close (₹)": "₹{:.2f}"}),
                width="stretch", hide_index=True, height=420,
            )

            st.write("")
            col_save, col_dl, col_status = st.columns([1, 1, 4])

            with col_save:
                save_clicked = st.button("Save to DB", width="stretch")
            with col_dl:
                st.download_button(
                    "Download CSV",
                    data=filtered.to_csv(index=False),
                    file_name=f"chartink_{_trading_date}.csv",
                    mime="text/csv",
                    width="stretch",
                )

            if _db_ok:
                save_key = f"saved_{_trading_date}_{len(filtered)}"
                if save_clicked:
                    with st.spinner("Saving data"):
                        result = upsert_scan_results(filtered)
                    st.session_state[save_key] = result
                    _get_scan.clear(); _get_dates.clear(); _get_all_symbols.clear()
                elif auto_save and save_key not in st.session_state:
                    with st.spinner("Auto-saving"):
                        result = upsert_scan_results(filtered)
                    st.session_state[save_key] = result
                    _get_scan.clear(); _get_dates.clear()

                if r := st.session_state.get(save_key):
                    n, d = r["upserted"], r["date"]
                    e    = r.get("enriched", 0)
                    with col_status:
                        st.caption(f"✓  Saved {n} rows · {d}" + (f" · PE/MCap for {e}" if e else ""))
            elif auto_save or save_clicked:
                with col_status:
                    st.caption("✗  DB not connected — save skipped")

# ============================================================
# TAB 2 — DAILY HISTORY
# ============================================================
with tab_history:
    if not _db_ok:
        st.error("Database not connected.")
    else:
        try:
            available_dates = _get_dates()
        except Exception as e:
            st.error(f"Could not load dates: {e}")
            available_dates = []

        if not available_dates:
            st.info("No historical data yet — run a scan with Auto-save enabled.")
        else:
            selected_date = st.selectbox(
                "Scan date",
                options=available_dates,
                format_func=lambda d: d.strftime("%d %b %Y"),
                label_visibility="collapsed",
            )

            hist_df = _get_scan(selected_date)

            if hist_df.empty:
                st.warning("No data for this date.")
            else:
                h1, h2, h3, h4 = st.columns(4)
                h1.metric("Stocks",     len(hist_df))
                h2.metric("Avg Change", f"{hist_df['Change (%)'].mean():.2f}%")
                h3.metric("Top Gainer", f"{hist_df['Change (%)'].max():.2f}%")
                h4.metric("Dates",      len(available_dates))

                st.write("")

                hist_display = hist_df[["Scan Date", "Symbol", "Change (%)", "Close (₹)", "PE", "Mkt Cap (Cr)"]].copy()
                hist_display.insert(0, "#", range(1, len(hist_display) + 1))
                st.dataframe(
                    hist_display.style
                        .map(color_change, subset=["Change (%)"])
                        .format({
                            "Scan Date":    _fmt_date,
                            "Change (%)":   "{:.2f}%",
                            "Close (₹)":    "₹{:.2f}",
                            "PE":           lambda v: _fmt(v, "{:.1f}x"),
                            "Mkt Cap (Cr)": lambda v: _fmt(v, "₹{:,.0f} Cr"),
                        }),
                    width="stretch", hide_index=True, height=400,
                )

                st.divider()

                # ── Symbol picker + one-click watchlist ──────────────────────
                try:
                    hist_symbols = _get_all_symbols()
                except Exception:
                    # Keep the history tab usable if the distinct-symbol query
                    # is temporarily unavailable.
                    hist_symbols = hist_df["Symbol"].tolist()
                sc1, sc2 = st.columns([6, 1])
                with sc1:
                    picked = st.selectbox(
                        "Pick a symbol to view its full scan history",
                        options=["— select —"] + hist_symbols,
                        key="sym_hist_select",
                        label_visibility="collapsed",
                    )
                with sc2:
                    add_btn = st.button(
                        "⭐ Watchlist",
                        key="wl_quick_add",
                        disabled=(picked == "— select —"),
                        width="stretch",
                        help="Add selected symbol to your Watchlist",
                    )

                if add_btn and picked != "— select —":
                    add_to_watchlist([picked])
                    _get_watchlist.clear()
                    _get_watchlist_sparklines.clear()
                    st.toast(f"⭐ {picked} added to Watchlist!", icon="⭐")

                if picked != "— select —":
                    # persist selected symbol in session state
                    st.session_state["hist_symbol"] = picked
                    sym_hist = _get_sym_hist(picked)
                    if sym_hist.empty:
                        st.warning(f"No history found for {picked}.")
                    else:
                        st.caption(
                            f"**{picked}** — appeared on **{len(sym_hist)}** scan date(s)  ·  "
                            f"avg change **{sym_hist['Change (%)'].mean():.2f}%**"
                        )
                        st.dataframe(
                            sym_hist.style
                                .map(color_change, subset=["Change (%)"])
                                .format({
                                    "Change (%)":   "{:.2f}%",
                                    "Close (₹)":    "₹{:.2f}",
                                    "PE":           lambda v: _fmt(v, "{:.1f}x"),
                                    "Mkt Cap (Cr)": lambda v: _fmt(v, "₹{:,.0f} Cr"),
                                }),
                            width="stretch", hide_index=True,
                        )

                # ── Stocks by Appearance Count ────────────────────────────────
                with st.expander("📅 Stocks by Appearance Count", expanded=False):
                    c1, c2 = st.columns([2, 4])
                    with c1:
                        appear_days = st.number_input(
                            "Days", min_value=1, max_value=30, value=1,
                            key="appear_days",
                        )
                    with c2:
                        with st.spinner("Querying..."):
                            exact_df = _get_appearance_exact(appear_days)
                        if exact_df.empty:
                            st.caption(f"No symbols for exactly {appear_days} day(s).")
                        else:
                            st.caption(f"📊 {len(exact_df)} symbols found")
                    if not exact_df.empty:
                        exact_display = exact_df.copy()
                        exact_display.insert(0, "#", range(1, len(exact_display) + 1))
                        st.dataframe(
                            exact_display.style
                                .map(color_avg_change, subset=["Avg Change (%)"])
                                .format({
                                    "Last Seen":    _fmt_date,
                                    "Avg Change (%)": "{:.2f}%",
                                }),
                            width="stretch", hide_index=True,
                        )

# ============================================================
# TAB 3 — RECURRING SIGNALS
# ============================================================
with tab_recurring:
    if not _db_ok:
        st.error("Database not connected.")
    else:
        _today            = last_trading_session_date()
        _oldest_available = nth_last_trading_session(60)

        # ── Compact filter toolbar ────────────────────────────────────────
        fc1, fc2, fc3, fc4 = st.columns([2, 5, 2, 2])
        with fc1:
            filter_mode = st.radio(
                "Mode",
                ["Last N days", "Date range"],
                horizontal=True,
                label_visibility="collapsed",
                key="rec_mode",
            )
        with fc2:
            if filter_mode == "Last N days":
                last_n = st.slider(
                    "Window", min_value=2, max_value=60,
                    key="rec_n", label_visibility="collapsed",
                )
                range_start = nth_last_trading_session(last_n)
                range_end   = _today
            else:
                range_start, range_end = st.slider(
                    "Range",
                    min_value=_oldest_available,
                    max_value=_today,
                    value=(_oldest_available, _today),
                    format="DD MMM YY",
                    label_visibility="collapsed",
                )
        with fc3:
            min_days = st.number_input(
                "Min streak ≥", min_value=2, max_value=30,
                key="rec_min_days",
            )
        with fc4:
            max_price = st.number_input(
                "Max Price (₹)",
                min_value=100,
                max_value=100000,
                step=100,
                key="rec_max_price",
                help="Hide stocks with close price above this value",
            )

        st.caption(
            f"📅 {range_start.strftime('%d %b')} → {range_end.strftime('%d %b %Y')} "
            f"· recurring ≥ {min_days}d · max price ₹{max_price:,}"
        )

        try:
            repeat_df = _get_recurring_range(min_days, range_start, range_end)
        except Exception as e:
            st.error(f"Query failed: {e}")
            repeat_df = pd.DataFrame()

        # Apply price cap filter
        if not repeat_df.empty and "Close (₹)" in repeat_df.columns:
            excluded = repeat_df[repeat_df["Close (₹)"] > max_price]
            repeat_df = repeat_df[repeat_df["Close (₹)"] <= max_price].copy()
            if not excluded.empty:
                st.caption(
                    f"🚫 Excluded {len(excluded)} stock(s) priced above ₹{max_price:,}: "
                    + ", ".join(excluded["Symbol"].tolist())
                )

        if repeat_df.empty:
            st.info(f"No symbols appeared on {min_days}+ dates in that window.")
        else:
            # ── KPI strip ─────────────────────────────────────────────────
            n_sig      = len(repeat_df)
            max_streak = int(repeat_df["Days Seen"].max())
            avg_chg    = repeat_df["Avg Change (%)"].mean()
            st.caption(
                f"📈 **{n_sig}** signals · "
                f"🔥 **{max_streak}d** max streak · "
                f"⚡ **+{avg_chg:.2f}%** avg change"
            )

            # ── Add Conviction score ──────────────────────────────────────
            _max_d = repeat_df["Days Seen"].max()
            def _conviction(row):
                streak_part = (int(row["Days Seen"]) / _max_d) * 60 if _max_d > 0 else 0
                mom_part    = min(max(float(row["Avg Change (%)"]), 0.0) / 10.0, 1.0) * 40
                return min(100, int(streak_part + mom_part))

            def _bar(score):
                filled = round(score / 20)
                return "■" * filled + "□" * (5 - filled) + f" {score}"

            repeat_display = repeat_df.copy()
            repeat_display["Conviction"] = repeat_display.apply(_conviction, axis=1)
            repeat_display["Conviction"] = repeat_display["Conviction"].apply(_bar)
            repeat_display = repeat_display[
                ["Symbol", "Conviction", "Days Seen", "Avg Change (%)", "Last Seen"]
            ].copy()

            # ── Merge sentiment_cache data ────────────────────────────────
            try:
                sent_df = _get_sentiment()
                if not sent_df.empty:
                    repeat_display = repeat_display.merge(
                        sent_df[["Symbol", "Signal", "Confidence"]],
                        on="Symbol", how="left",
                    )
                    repeat_display["Confidence"] = pd.to_numeric(
                        repeat_display["Confidence"], errors="coerce"
                    )
            except Exception:
                pass

            repeat_display.insert(0, "#", range(1, len(repeat_display) + 1))

            _signal_colors = {
                "STRONG BUY":    "color: #26a641; font-weight: 700",
                "BUY":           "color: #56d364; font-weight: 600",
                "HOLD / NEUTRAL":"color: #8b949e",
                "HOLD":          "color: #8b949e",
                "NEUTRAL":       "color: #8b949e",
                "CAUTION":       "color: #e3b341; font-weight: 600",
                "SELL":          "color: #e05252",
                "STRONG SELL":   "color: #b91c1c; font-weight: 700",
            }

            def _color_signal(val):
                if pd.isna(val) or val == "":
                    return ""
                return _signal_colors.get(str(val).strip().upper(), "color: #8b949e")

            def _color_confidence(val):
                if pd.isna(val):
                    return ""
                v = float(val)
                if v >= 0.6:
                    return "color: #26a641; font-weight: 700"
                if v >= 0.4:
                    return "color: #e3b341"
                return "color: #e05252"

            style = (
                repeat_display.style
                    .map(color_avg_change, subset=["Avg Change (%)"])
                    .format({
                        "Avg Change (%)": "{:.2f}%",
                        "Last Seen":      _fmt_date,
                    })
            )
            if "Signal" in repeat_display.columns:
                style = style.map(_color_signal, subset=["Signal"])
            if "Confidence" in repeat_display.columns:
                style = (
                    style
                    .map(_color_confidence, subset=["Confidence"])
                    .format({"Confidence": lambda v: f"{v:.2f}" if pd.notna(v) else "—"})
                )

            st.dataframe(style, width="stretch", hide_index=True)

            # ── Investment Allocator (lazy — only renders when opened) ────
            with st.expander("💰 Investment Allocator", expanded=False):
                # The allocator is intentionally stricter than the table:
                # only actionable BUY signals participate in calculations.
                # Missing sentiment is excluded as well, so an unavailable or
                # stale signal can never be treated as an implicit BUY.
                _buy_signals = {"BUY", "STRONG BUY"}
                _signal_by_symbol = {}
                if "Signal" in repeat_display.columns:
                    _signal_by_symbol = (
                        repeat_display[["Symbol", "Signal"]]
                        .drop_duplicates("Symbol")
                        .set_index("Symbol")["Signal"]
                        .fillna("")
                        .astype(str)
                        .str.strip()
                        .str.upper()
                        .to_dict()
                    )

                eligible_rows = []
                excluded_signal_rows = []
                for _, row in repeat_df.iterrows():
                    symbol = str(row["Symbol"]).upper()
                    signal = _signal_by_symbol.get(symbol, "")
                    if signal in _buy_signals:
                        eligible_rows.append(row)
                    else:
                        excluded_signal_rows.append((symbol, signal or "NO SIGNAL"))

                if excluded_signal_rows:
                    excluded_labels = ", ".join(
                        f"{symbol} ({signal})"
                        for symbol, signal in excluded_signal_rows
                    )
                    st.caption(
                        "🚫 Allocator excludes HOLD/CAUTION or unavailable signals: "
                        + excluded_labels
                    )

                allocator_stocks = [
                    StockInput(
                        symbol      = str(row["Symbol"]).upper(),
                        streak_days = int(row["Days Seen"]),
                        avg_change  = float(row.get("Avg Change (%)", 0.0) or 0.0),
                    )
                    for row in eligible_rows
                ]
                if allocator_stocks:
                    render_allocation_ui(
                        allocator_stocks,
                        min_streak=min_days,
                        show_header=False,
                    )
                else:
                    st.info("No BUY or STRONG BUY symbols are available for allocation.")

# ============================================================
# TAB 4 — WATCHLIST
# ============================================================

def _spark_svg(prices: list, w: int = 140, h: int = 44) -> str:
    if not prices or len(prices) < 2:
        return ""
    mn, mx = min(prices), max(prices)
    rng = mx - mn or 1
    is_up = prices[-1] >= prices[0]
    stroke = "#26a641" if is_up else "#e05252"
    fill   = "#1c3d26" if is_up else "#3d1c1c"
    n   = len(prices)
    pad = 2
    xs  = [pad + i * (w - 2 * pad) / (n - 1) for i in range(n)]
    ys  = [pad + (1 - (p - mn) / rng) * (h - 2 * pad) for p in prices]
    pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
    area = f"{pts} {xs[-1]:.1f},{h} {xs[0]:.1f},{h}"
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
        f'<polygon points="{area}" fill="{fill}"/>'
        f'<polyline points="{pts}" fill="none" stroke="{stroke}" '
        f'stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>'
        f'</svg>'
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


@st.fragment
def _watchlist_tab():
    if not _db_ok:
        st.error("Database not connected.")
        return

    try:
        wl_df = _get_watchlist()
    except Exception as e:
        st.error(f"Could not load watchlist: {e}")
        return

    if wl_df.empty:
        st.info("No symbols starred yet.  Add them from the **Daily History** tab.")
    else:
        w1, w2, w3, w4 = st.columns([1, 1, 1, 1])
        w1.metric("Starred", len(wl_df))
        seen = wl_df[wl_df["Last Seen"] == _trading_date] if "Last Seen" in wl_df.columns else pd.DataFrame()
        w2.metric("Seen in Last Session", len(seen))
        valid = wl_df["Change (%)"].dropna()
        w3.metric("Avg Change", f"{valid.mean():.2f}%" if not valid.empty else "—")
        if w4.button("🔄 Refresh", key="wl_refresh", width="stretch"):
            _get_watchlist.clear()
            _get_watchlist_sparklines.clear()
            st.rerun(scope="fragment")

        st.write("")

        sparklines = _get_watchlist_sparklines()

        wl_display = wl_df.copy()
        wl_display["Price Trend"] = wl_display["Symbol"].map(
            lambda s: _spark_svg(sparklines.get(s) or [])
        )
        wl_display = wl_display[[
            "Symbol", "Close (₹)", "Change (%)", "PE", "Last Seen", "Price Trend"
        ]]

        st.dataframe(
            wl_display,
            column_config={
                "Symbol":       st.column_config.TextColumn("Symbol"),
                "Close (₹)":    st.column_config.NumberColumn("Close (₹)", format="₹%.2f"),
                "Change (%)":   st.column_config.NumberColumn("Change (%)", format="%.2f%%"),
                "PE":           st.column_config.NumberColumn("PE", format="%.1fx"),
                "Last Seen":    st.column_config.DateColumn("Last Seen", format="DD MMM YYYY"),
                "Price Trend":  st.column_config.ImageColumn(
                                    "Price Trend",
                                    width="medium",
                                    help="Price journey: entry-day close → scan closes → CMP. Green = above entry, Red = below entry.",
                                ),
            },
            width="stretch", hide_index=True,
        )

    st.write("")

    with st.expander("Manage Watchlist"):
        all_syms = wl_df["Symbol"].tolist() if not wl_df.empty else []
        rm_sel = st.multiselect(
            "Remove symbols",
            options=all_syms,
            placeholder="Select to remove...",
            key="wl_remove",
            label_visibility="collapsed",
        )
        if st.button("Remove Selected", disabled=not rm_sel, key="wl_rm_btn"):
            remove_from_watchlist(rm_sel)
            _get_watchlist.clear()
            st.toast(f"Removed {len(rm_sel)} symbol(s).", icon="🗑️")
            st.rerun(scope="fragment")

        st.write("")
        c_inp, c_btn = st.columns([3, 1])
        manual = c_inp.text_input("Add symbol", placeholder="e.g. RELIANCE", key="wl_manual",
                                  label_visibility="collapsed")
        if c_btn.button("Add", key="wl_manual_btn") and manual.strip():
            add_to_watchlist([manual.strip().upper()])
            _get_watchlist.clear()
            st.toast(f"Added {manual.strip().upper()} to watchlist.", icon="⭐")
            st.rerun(scope="fragment")


with tab_watchlist:
    _watchlist_tab()
