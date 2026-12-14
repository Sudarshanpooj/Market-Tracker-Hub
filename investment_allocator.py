"""
investment_allocator.py
-----------------------
Streak-weighted + momentum-boosted share allocator for NSE/BSE stocks.

Weight pipeline
  raw_weight     = 1 + log2(streak − 4 + 1)                   [log2 scale, base fixed at 4]
  momentum_boost = 1 + clamp(avg_change − 1, 0, 9) / 18       [1.0 – 1.5×]
  uc_multiplier  = uc_penalty(uc_days)                         [0.25 – 1.0×]
  effective_wt   = raw_weight × momentum_boost × uc_multiplier

Price fetch
  yfinance single OHLCV batch call — prices AND upper-circuit
  detection in ONE network round-trip (.NS suffix auto-appended)

Caching
  render_allocation_ui stores the AllocationSummary in st.session_state
  keyed by a hash of (stocks, amount, settings).  Tab navigation never
  wipes the result — it re-renders from the cache automatically.
"""

import hashlib
import json
import math
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Dict, List, Optional, Tuple


# ── Weight formula ──────────────────────────────────────────────────────────────
_STREAK_BASE = 4  # fixed baseline — screener minimum streak

@lru_cache(maxsize=512)
def streak_weight(days: int) -> float:
    """
    Log2 weighting: strong early reward, flattens as streak grows.
    Formula: w = 1 + log2(days - 4 + 1)   (base hardcoded at 4)

    Examples:  4d→1.00  5d→2.00  6d→2.58  7d→3.00  9d→3.58  14d→4.46
    """
    extra = days - _STREAK_BASE
    return 1.0 if extra <= 0 else 1.0 + math.log2(extra + 1)


# ── Momentum boost ──────────────────────────────────────────────────────────────
def momentum_boost_factor(avg_change: float) -> float:
    """
    Gentle multiplicative boost based on avg scan-day % change.
    Rewards stocks with consistently strong momentum without swamping streak.

    avg_change ≤ 1%  → 1.00× (no boost)
    avg_change = 4%  → 1.17×
    avg_change = 7%  → 1.33×
    avg_change ≥ 10% → 1.50× (hard cap)
    """
    boosted = min(max(avg_change - 1.0, 0.0), 9.0)
    return 1.0 + boosted / 18.0


# ── Priority label ──────────────────────────────────────────────────────────────
def priority_label(weight: float) -> str:
    if weight >= 4.0:   return "🔴 Extreme"
    elif weight >= 3.0: return "🟠 High"
    elif weight >= 2.0: return "🟡 Medium"
    else:               return "🟢 Base"


# ── Upper-circuit helpers ───────────────────────────────────────────────────────
_UC_MULTIPLIERS: Dict[int, float] = {0: 1.00, 1: 0.90, 2: 0.75}


def uc_penalty(uc_days: int) -> float:
    """Weight multiplier for consecutive upper-circuit days (3+ → 0.25×)."""
    return _UC_MULTIPLIERS.get(uc_days, 0.25)


def _compute_uc_streak(
    closes,
    highs,
    circuit_pct: float = 5.0,
    tolerance: float = 0.5,
) -> int:
    """
    Count consecutive upper-circuit days working backwards from the most recent.

    A day is UC when BOTH conditions hold:
      1. Close is within 0.1 % of the day's High (relative — works at any price)
      2. Daily gain falls inside [circuit_pct − tolerance, circuit_pct + tolerance]
         (±0.5 % band handles NSE tick-size rounding at all circuit levels)
    """
    streak = 0
    n = len(closes)
    for i in range(n - 1, 0, -1):
        close = float(closes[i])
        prev  = float(closes[i - 1])
        high  = float(highs[i])

        if prev <= 0 or high <= 0:
            break

        pct    = (close - prev) / prev * 100
        at_top = abs(close - high) / high <= 0.001

        if at_top and (circuit_pct - tolerance) <= pct <= (circuit_pct + tolerance):
            streak += 1
        else:
            break

    return streak


# ── Batch OHLCV fetch ───────────────────────────────────────────────────────────
def fetch_prices_batch(
    symbols: List[str],
    circuit_pct: float = 5.0,
) -> Dict[str, Tuple[Optional[float], int]]:
    """
    Single yfinance OHLCV download for all symbols.
    Returns {base_symbol: (close_price, uc_streak_days)}.

    price = None  when the ticker couldn't be resolved.
    uc    = 0     unless the stock has been at upper circuit recently.
    """
    try:
        import yfinance as yf
    except ImportError:
        raise ImportError("pip install yfinance")

    ns_map: Dict[str, str] = {}
    tickers: List[str] = []
    for sym in symbols:
        ticker = sym if "." in sym else f"{sym}.NS"
        ns_map[ticker] = sym.split(".")[0]
        tickers.append(ticker)

    result: Dict[str, Tuple[Optional[float], int]] = {s: (None, 0) for s in symbols}

    try:
        raw = yf.download(
            tickers,
            period="7d",
            auto_adjust=True,
            progress=False,
            threads=True,
        )

        if raw.empty:
            return result

        closes = raw["Close"]
        highs  = raw["High"]
        if closes.ndim == 1:
            closes = closes.to_frame(name=tickers[0])
            highs  = highs.to_frame(name=tickers[0])

        closes = closes.dropna(how="all")
        highs  = highs.reindex(closes.index)

        if closes.empty:
            return result

        last_close = closes.iloc[-1]

        for ticker, base_sym in ns_map.items():
            if ticker not in last_close.index:
                continue
            price_val = last_close[ticker]
            if price_val is None or (isinstance(price_val, float) and math.isnan(price_val)):
                continue

            price = round(float(price_val), 2)

            try:
                c_arr = closes[ticker].dropna().values
                h_arr = highs[ticker].reindex(closes[ticker].dropna().index).values
                uc = _compute_uc_streak(c_arr, h_arr, circuit_pct)
            except Exception:
                uc = 0

            result[base_sym] = (price, uc)

    except Exception as e:
        print(f"[fetch_prices_batch] warning: {e}")

    return result


# ── Data models ─────────────────────────────────────────────────────────────────
@dataclass
class StockInput:
    symbol: str
    streak_days: int
    avg_change: float = 0.0          # avg scan-day % change — drives momentum_boost
    current_price: Optional[float] = None   # None → fetched
    uc_days: int = 0                        # auto-filled by fetch if not provided


@dataclass
class AllocationResult:
    symbol: str
    streak_days: int
    current_price: float
    weight: float               # raw streak weight
    momentum_boost: float       # 1.0 – 1.5× based on avg_change
    uc_days: int
    uc_multiplier: float        # 1.0 = no penalty
    effective_weight: float     # weight × momentum_boost × uc_multiplier
    allocated_capital: float    # ideal ₹ share (after cap, before floor)
    shares: int                 # whole shares (grows after redistribution)
    invested: float             # shares × price
    leftover: float             # allocated_capital − invested (pre-redistribution)
    price_source: str = "yfinance"


@dataclass
class AllocationSummary:
    total_amount: float
    min_streak: int
    results: List[AllocationResult]
    skipped: List[str] = field(default_factory=list)
    total_invested: float = field(init=False)
    total_leftover: float = field(init=False)

    def __post_init__(self):
        self.total_invested = round(sum(r.invested for r in self.results), 2)
        self.total_leftover = max(0.0, round(self.total_amount - self.total_invested, 2))


# ── Leftover redistribution ─────────────────────────────────────────────────────
def redistribute_leftover(
    results: List[AllocationResult],
    leftover: float,
    weights: Dict[str, float],
) -> Tuple[List[AllocationResult], float]:
    """
    Recycles floor-rounding leftover cash one share at a time.

    Each iteration picks the stock with the best opportunity score:
        score = eff_weight × max(0, shortfall) / ideal_capital

    Once a stock overshoots its ideal, score drops to 0 — preserves
    portfolio ratios tightly while still deploying idle cash.
    """
    if leftover <= 0 or not results:
        return results, leftover

    remaining = leftover
    rmap      = {r.symbol: r for r in results}
    cheapest  = min(r.current_price for r in results)

    while remaining >= cheapest:
        best_sym   = None
        best_score = -1.0

        for sym, r in rmap.items():
            if remaining < r.current_price:
                continue
            shortfall = r.allocated_capital - r.invested
            score     = weights[sym] * max(0.0, shortfall) / r.allocated_capital
            if score > best_score:
                best_score = score
                best_sym   = sym

        if best_sym is None:
            break

        r          = rmap[best_sym]
        r.shares  += 1
        r.invested = round(r.invested + r.current_price, 2)
        remaining  = round(remaining  - r.current_price, 2)

    return results, max(0.0, remaining)


# ── Core allocation ─────────────────────────────────────────────────────────────
def calculate_allocation(
    total_amount: float,
    stocks: List[StockInput],
    min_streak: int,
    auto_fetch_prices: bool = True,
    redistribute: bool = True,
) -> AllocationSummary:
    """
    Parameters
    ----------
    total_amount        : Capital to deploy (₹).
    stocks              : StockInput list; current_price=None → fetched via yfinance.
    min_streak          : Slider value — weight baseline.
    auto_fetch_prices   : Batch-fetch missing prices (and UC streaks) if True.
    redistribute        : Recycle leftover cash by conviction weight.
    """
    if not stocks:
        raise ValueError("Stock list is empty.")
    if total_amount <= 0:
        raise ValueError("total_amount must be positive.")
    if min_streak < 1:
        raise ValueError("min_streak must be >= 1.")

    # 1. Batch-fetch missing prices + UC streaks
    missing = [s.symbol for s in stocks if s.current_price is None]
    fetched: Dict[str, Tuple[Optional[float], int]] = {}
    if missing and auto_fetch_prices:
        fetched = fetch_prices_batch(missing)

    # 2. Resolve prices; separate unresolvable symbols
    valid:   List[Tuple[StockInput, str]] = []
    skipped: List[str] = []
    for s in stocks:
        if s.current_price is not None and s.current_price > 0:
            valid.append((s, "provided"))
        elif s.symbol in fetched and fetched[s.symbol][0] is not None:
            price, uc = fetched[s.symbol]
            s.current_price = price
            if s.uc_days == 0:
                s.uc_days = uc
            valid.append((s, "yfinance"))
        else:
            skipped.append(s.symbol)

    if not valid:
        raise ValueError("No stocks with valid prices.")

    # 3. Weight computation: raw × momentum_boost × uc_penalty
    eff_weights: Dict[str, float] = {}
    for s, _ in valid:
        raw_w = streak_weight(s.streak_days)
        mom_b = momentum_boost_factor(s.avg_change)
        uc_m  = uc_penalty(s.uc_days)
        eff_w = raw_w * mom_b * uc_m
        eff_weights[s.symbol] = eff_w
    total_weight = sum(eff_weights.values())

    # 4. Initial allocation — floor to whole shares
    results: List[AllocationResult] = []
    for stock, src in valid:
        raw_w = streak_weight(stock.streak_days)
        mom_b = momentum_boost_factor(stock.avg_change)
        uc_m  = uc_penalty(stock.uc_days)
        eff_w = eff_weights[stock.symbol]
        allocated = (eff_w / total_weight) * total_amount
        shares    = math.floor(allocated / stock.current_price)
        invested  = round(shares * stock.current_price, 2)

        results.append(AllocationResult(
            symbol           = stock.symbol,
            streak_days      = stock.streak_days,
            current_price    = stock.current_price,
            weight           = raw_w,
            momentum_boost   = mom_b,
            uc_days          = stock.uc_days,
            uc_multiplier    = uc_m,
            effective_weight = eff_w,
            allocated_capital= round(allocated, 2),
            shares           = shares,
            invested         = invested,
            leftover         = round(allocated - invested, 2),
            price_source     = src,
        ))

    # 5. Redistribute leftover
    if redistribute:
        leftover = max(0.0, total_amount - sum(r.invested for r in results))
        results, _ = redistribute_leftover(results, leftover, eff_weights)

    results.sort(key=lambda r: (-r.streak_days, r.symbol))

    return AllocationSummary(
        total_amount = total_amount,
        min_streak   = min_streak,
        results      = results,
        skipped      = skipped,
    )


# ── Cache key ───────────────────────────────────────────────────────────────────
def _alloc_cache_key(
    stocks: List[StockInput],
    amount: float,
    redistribute: bool,
    min_streak: int,
) -> str:
    """Stable hash of all allocation inputs — used as st.session_state key."""
    data = sorted(
        [(s.symbol, s.streak_days, round(s.avg_change, 2)) for s in stocks],
        key=lambda x: x[0],
    )
    raw = json.dumps({
        "s": data,
        "a": round(amount),
        "r": redistribute,
        "m": min_streak,
    }, sort_keys=True)
    return "alloc_" + hashlib.md5(raw.encode()).hexdigest()[:16]


# ── Streamlit UI ────────────────────────────────────────────────────────────────
def render_allocation_ui(
    stocks: List[StockInput],
    min_streak: int,
    show_header: bool = True,
) -> None:
    """
    Drop-in Streamlit widget with persistent session-state caching.

    The last calculated result is stored in st.session_state so tab
    navigation never wipes it.  A stale notice appears when the recurring
    signals filter has changed since the last calculation.
    """
    import streamlit as st
    import pandas as pd

    if show_header:
        st.markdown("---")
        st.subheader("💰 Investment Allocator")

    if stocks:
        unique_streaks = sorted({s.streak_days for s in stocks}, reverse=True)
        weight_preview = "  |  ".join(
            f"{d}d→{streak_weight(d):.2f}×" for d in unique_streaks
        )
        st.caption(
            f"w = 1 + log₂(streak − 4 + 1)  ×  momentum_boost  ×  uc_penalty"
            f"   →   {weight_preview}"
        )

    # ── Controls ────────────────────────────────────────────────────────────
    ctrl1, ctrl2 = st.columns([3, 2])
    with ctrl1:
        amount = st.number_input(
            "Amount to Invest (₹)",
            min_value=1_000.0,
            max_value=10_000_000.0,
            value=50_000.0,
            step=1_000.0,
            format="%.0f",
        )
    with ctrl2:
        st.write("")
        redistribute = st.toggle(
            "♻️ Redistribute leftover",
            value=True,
            help=(
                "After floor-rounding, idle cash is recycled one share at a time "
                "following conviction weight — higher-streak stocks get first pick."
            ),
        )

    # ── Cache key from current inputs ───────────────────────────────────────
    cache_key = _alloc_cache_key(stocks, amount, redistribute, min_streak)
    cached_summary: Optional[AllocationSummary] = st.session_state.get("alloc_result")
    cached_key: Optional[str] = st.session_state.get("alloc_result_key")
    is_stale   = cached_summary is not None and cached_key != cache_key
    has_result = cached_summary is not None

    # ── Action buttons ───────────────────────────────────────────────────────
    btn_col, clr_col = st.columns([4, 1])
    with btn_col:
        calc_label = "📊 Recalculate" if has_result else "📊 Calculate Allocation"
        calc_clicked = st.button(calc_label, width="stretch")
    with clr_col:
        if has_result:
            if st.button("✕ Clear", width="stretch", key="alloc_clear"):
                del st.session_state["alloc_result"]
                del st.session_state["alloc_result_key"]
                st.rerun()

    if calc_clicked:
        if not stocks:
            st.warning("No stocks available for the selected streak filter.")
            return
        needs_fetch = any(s.current_price is None for s in stocks)
        try:
            spinner_msg = (
                "Fetching live prices + upper-circuit check (NSE batch)..."
                if needs_fetch else "Calculating allocation..."
            )
            with st.spinner(spinner_msg):
                summary = calculate_allocation(
                    float(amount), stocks, min_streak,
                    auto_fetch_prices=needs_fetch,
                    redistribute=redistribute,
                )
        except ValueError as e:
            st.error(f"Allocation failed: {e}")
            return

        st.session_state["alloc_result"]     = summary
        st.session_state["alloc_result_key"] = cache_key
        cached_summary = summary
        is_stale       = False
        has_result     = True

    # ── Display result ───────────────────────────────────────────────────────
    if not has_result:
        return

    summary = cached_summary

    if is_stale:
        st.info(
            "ℹ️ Showing result from previous settings.  "
            "Hit **Recalculate** to refresh with the current filter."
        )

    if summary.skipped:
        st.warning(f"⚠ Skipped (price unavailable): {', '.join(summary.skipped)}")

    invested = [r for r in summary.results if r.shares > 0]
    zero     = [r for r in summary.results if r.shares == 0]
    total_inv = summary.total_invested

    # ── Summary cards ────────────────────────────────────────────────────────
    top = max(invested, key=lambda r: r.invested, default=None)
    top_label = (
        f"{top.symbol} ({top.invested / total_inv * 100:.0f}%)"
        if top and total_inv > 0 else "—"
    )

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Invested",  f"₹{total_inv:,.0f}")
    m2.metric("Stocks",    len(invested))
    m3.metric("Top",       top_label)
    m4.metric("Cash Left", f"₹{summary.total_leftover:,.0f}")

    st.write("")

    # ── Build table ──────────────────────────────────────────────────────────
    has_uc  = any(r.uc_days > 0 for r in invested)
    has_mom = any(r.momentum_boost > 1.005 for r in invested)

    streak_vals = [r.streak_days for r in invested] or [min_streak]
    s_min, s_max = min(streak_vals), max(streak_vals)
    inv_vals     = [r.invested    for r in invested] or [0.0]
    i_min, i_max = min(inv_vals),    max(inv_vals)

    def _streak_color(val: float) -> str:
        ratio = (val - s_min) / (s_max - s_min) if s_max > s_min else 0.5
        if ratio <= 0.5:
            t  = ratio * 2
            rv = int(63  + (227 - 63)  * t)
            gv = int(185 + (179 - 185) * t)
            bv = int(80  + (65  - 80)  * t)
        else:
            t  = (ratio - 0.5) * 2
            rv = int(227 + (248 - 227) * t)
            gv = int(179 + (81  - 179) * t)
            bv = int(65  + (73  - 65)  * t)
        return f"color: rgb({rv},{gv},{bv}); font-weight: 700"

    def _invested_color(val: float) -> str:
        ratio = (val - i_min) / (i_max - i_min) if i_max > i_min else 0.5
        if ratio >= 0.75:  return "color: #58a6ff; font-weight: 700"
        if ratio >= 0.50:  return "color: #56d364; font-weight: 600"
        if ratio >= 0.25:  return "color: #e3b341; font-weight: 600"
        return "color: #8b949e"

    def _diff_color(val: float) -> str:
        if abs(val) <= 2.0:  return "color: #3fb950"
        if abs(val) <= 5.0:  return "color: #e3b341"
        return "color: #f85149"

    def _mom_color(val: float) -> str:
        if val >= 1.40:  return "color: #58a6ff; font-weight: 600"
        if val >= 1.20:  return "color: #56d364; font-weight: 600"
        if val >= 1.05:  return "color: #e3b341"
        return "color: #8b949e"

    rows = []
    for r in invested:
        sym_label  = f"{r.symbol} ⚠️" if r.shares == 1 else r.symbol
        row: dict = {
            "Symbol":       sym_label,
            "Streak":       r.streak_days,
            "Eff Wt":       r.effective_weight,
            "Price (₹)":    r.current_price,
            "Shares":       r.shares,
            "Invested (₹)": r.invested,
        }
        if has_uc:
            row["UC Days"] = str(r.uc_days) if r.uc_days > 0 else "-"
            row["UC Mult"] = f"{r.uc_multiplier:.2f}×" if r.uc_days > 0 else "-"
        rows.append(row)

    df_alloc = pd.DataFrame(rows)

    # Rank-based share coloring: gold → amber → muted by actual rank position
    share_vals_sorted = sorted(set(r.shares for r in invested), reverse=True)
    _top1  = share_vals_sorted[0] if len(share_vals_sorted) > 0 else None
    _top2  = share_vals_sorted[1] if len(share_vals_sorted) > 1 else None
    _top3  = share_vals_sorted[2] if len(share_vals_sorted) > 2 else None

    def _shares_color(val: float) -> str:
        iv = int(val)
        if iv == _top1:  return "color: #3fb950; font-weight: 700"
        if iv == _top2:  return "color: #e3b341; font-weight: 700"
        if iv == _top3:  return "color: #56d364; font-weight: 600"
        return "color: #8b949e"

    fmt = {
        "Streak":       lambda v: f"{int(v)}d",
        "Eff Wt":       lambda v: f"{v:.2f}×",
        "Price (₹)":    lambda v: f"₹{v:,.2f}",
        "Shares":       lambda v: f"{int(v)}",
        "Invested (₹)": lambda v: f"₹{v:,.2f}",
    }

    style = (
        df_alloc.style
        .map(_streak_color,   subset=["Streak"])
        .map(_shares_color,   subset=["Shares"])
        .map(_invested_color, subset=["Invested (₹)"])
        .format(fmt)
    )

    st.dataframe(style, width="stretch", hide_index=True)

    # ── Zero-share notices ────────────────────────────────────────────────────
    if zero:
        st.write("")
        for r in zero:
            st.markdown(
                f"🚫 **{r.symbol}** — allocation insufficient "
                f"(price ₹{r.current_price:,.0f} > per-stock budget ₹{r.allocated_capital:,.0f})"
            )

    st.caption(
        "Shares floor-rounded. ⚠️ = 1 share only (concentrated).  "
        "🚫 = budget too low for even 1 share.  "
        "Redistribution follows conviction weight, one share at a time."
    )

    fc1, fc2 = st.columns([1, 4])
    with fc1:
        with st.popover("ℹ️ Formula"):
            st.markdown(
                "**Streak weight:** `w = 1 + log₂(streak − 4 + 1)`  "
                "→ 4d=1.00× 5d=2.00× 6d=2.58× 7d=3.00× 10d=3.81×\n\n"
                "**Momentum boost:** `1 + clamp(avg_change − 1, 0, 9) / 18`  "
                "→ 1.0× (≤1% avg) to 1.5× (≥10% avg)\n\n"
                "**UC penalty:** 1 UC day → 0.9×, 2 → 0.75×, 3+ → 0.25×  "
                "(illiquid, can't buy at market).\n\n"
                "**Leftover:** floor-rounded idle cash recycled one share at a time "
                "to the stock with the best conviction-vs-shortfall score."
            )
    with fc2:
        st.caption("⚠️ Before investing, check the sentiment on **SignalEdge Application**.")
