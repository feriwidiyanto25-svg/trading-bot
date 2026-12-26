"""
Modul Whale & Smart Money Scanner (/whale)
Mendeteksi jejak transaksi besar (Paus) pada koin Mid/Low-Cap:
1. Binance Futures API (saat berjalan di GitHub Actions / non-blocked IP):
   - Lonjakan Open Interest (OI Change %)
   - Top Trader Long/Short Position Ratio (20% akun margin terbesar)
   - Taker Buy/Sell Volume Ratio
2. Hyperliquid Perp DEX + Binance Vision Spot aggTrades (selalu aktif & fallback lokal):
   - Open Interest & Funding Rate Perp DEX
   - Arus Taker Buy vs Taker Sell & Transaksi Jumbo (>=$15.000)
"""
import time
import requests
import pandas as pd
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, Any, List, Optional

from config import (
    BINANCE_BASE_URL,
    MIN_RISK_PCT_ALTCOIN,
    MIN_RISK_PCT_MAJORS,
    RRR_TP1,
    RRR_TP2,
)
from indicators import calculate_rsi, calculate_atr, detect_volume_status
from funding_rates import get_binance_futures_symbols, get_all_funding_rates
from token_intel import get_token_fundamental_intel
from screener import (
    MEGA_CAPS,
    get_klines_data,
    get_btc_macro_regime,
)

STABLECOINS = {"USDT", "USDC", "FDUSD", "TUSD", "BUSD", "USDP", "DAI", "USD1", "EURI", "EUR", "USDE"}


def format_price(val: float) -> str:
    """Format harga agar presisi sesuai skala koin."""
    if val >= 1000:
        return f"{val:.2f}"
    if val >= 1:
        return f"{val:.4f}".rstrip("0").rstrip(".")
    if val >= 0.01:
        return f"{val:.5f}".rstrip("0").rstrip(".")
    return f"{val:.6f}".rstrip("0").rstrip(".")

FAPI_BASE_URL = "https://fapi.binance.com"
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
JUMBO_TRADE_MIN_USD = 15_000.0


def _is_fapi_reachable() -> bool:
    """Cek cepat apakah fapi.binance.com bisa diakses (lolos blokir ISP)."""
    try:
        r = requests.get(f"{FAPI_BASE_URL}/fapi/v1/ping", timeout=2.5)
        return r.status_code == 200
    except Exception:
        return False


def _get_hyperliquid_perp_map() -> Dict[str, Dict[str, Any]]:
    """Ambil data Open Interest, Funding, & 24h Volume dari Hyperliquid Perp DEX."""
    perp_map: Dict[str, Dict[str, Any]] = {}
    try:
        r = requests.post(
            HYPERLIQUID_INFO_URL,
            json={"type": "metaAndAssetCtxs"},
            timeout=6,
        )
        if r.status_code != 200:
            return perp_map
        payload = r.json()
        if not isinstance(payload, list) or len(payload) < 2:
            return perp_map

        universe = payload[0].get("universe", [])
        ctxs = payload[1]
        for meta, ctx in zip(universe, ctxs):
            coin = meta.get("name", "").upper()
            if not coin:
                continue
            try:
                mark_px = float(ctx.get("markPx") or ctx.get("oraclePx") or 0)
                oi_coins = float(ctx.get("openInterest") or 0)
                oi_usd = oi_coins * mark_px
                day_vol = float(ctx.get("dayNtlVlm") or 0)
                funding = float(ctx.get("funding") or 0) * 100.0
                perp_map[coin] = {
                    "oi_usd": oi_usd,
                    "day_vol_usd": day_vol,
                    "funding_pct": funding,
                    "mark_px": mark_px,
                }
            except (TypeError, ValueError):
                continue
    except Exception:
        pass
    return perp_map


def _get_fapi_whale_metrics(symbol: str, period: str = "15m") -> Dict[str, Any]:
    """Ambil metrik paus Binance Futures (OI Change, Top Trader L/S, Taker Ratio)."""
    valid_period = period if period in ("5m", "15m", "30m", "1h", "4h") else "15m"
    metrics: Dict[str, Any] = {}

    # 1. Open Interest History (bandingkan terbaru vs 4 candle lalu)
    try:
        r = requests.get(
            f"{FAPI_BASE_URL}/futures/data/openInterestHist",
            params={"symbol": symbol, "period": valid_period, "limit": 5},
            timeout=4,
        )
        if r.status_code == 200:
            rows = r.json()
            if isinstance(rows, list) and len(rows) >= 2:
                oi_start = float(rows[0]["sumOpenInterestValue"])
                oi_end = float(rows[-1]["sumOpenInterestValue"])
                if oi_start > 0:
                    metrics["oi_usd"] = oi_end
                    metrics["oi_chg_pct"] = ((oi_end - oi_start) / oi_start) * 100.0
    except Exception:
        pass

    # 2. Top Trader Long/Short Position Ratio (20% akun margin terbesar)
    try:
        r = requests.get(
            f"{FAPI_BASE_URL}/futures/data/topLongShortPositionRatio",
            params={"symbol": symbol, "period": valid_period, "limit": 2},
            timeout=4,
        )
        if r.status_code == 200:
            rows = r.json()
            if isinstance(rows, list) and rows:
                latest = rows[-1]
                metrics["top_ls_ratio"] = float(latest.get("longShortRatio", 1.0))
                metrics["top_long_pct"] = float(latest.get("longAccount", 0.5)) * 100.0
                metrics["top_short_pct"] = float(latest.get("shortAccount", 0.5)) * 100.0
    except Exception:
        pass

    # 3. Taker Buy/Sell Volume Ratio Futures
    try:
        r = requests.get(
            f"{FAPI_BASE_URL}/futures/data/takerlongshortRatio",
            params={"symbol": symbol, "period": valid_period, "limit": 4},
            timeout=4,
        )
        if r.status_code == 200:
            rows = r.json()
            if isinstance(rows, list) and rows:
                ratios = [float(x.get("buySellRatio", 1.0)) for x in rows[-2:]]
                metrics["fapi_taker_ratio"] = sum(ratios) / len(ratios)
    except Exception:
        pass

    return metrics


def _get_spot_aggtrades_flow(symbol: str, limit: int = 500) -> Dict[str, Any]:
    """
    Hitung arus Taker Buy vs Taker Sell & transaksi jumbo (>=$15k)
    dari Binance Vision aggTrades terbaru.
    """
    flow = {
        "buy_usd": 0.0,
        "sell_usd": 0.0,
        "net_delta_usd": 0.0,
        "buy_pct": 50.0,
        "jumbo_buy_cnt": 0,
        "jumbo_sell_cnt": 0,
        "jumbo_buy_usd": 0.0,
        "jumbo_sell_usd": 0.0,
        "window_mins": 0.0,
    }
    try:
        r = requests.get(
            f"{BINANCE_BASE_URL}/aggTrades",
            params={"symbol": symbol, "limit": limit},
            timeout=6,
        )
        if r.status_code != 200:
            return flow
        trades = r.json()
        if not isinstance(trades, list) or not trades:
            return flow

        buy_usd = 0.0
        sell_usd = 0.0
        jumbo_buy_cnt = 0
        jumbo_sell_cnt = 0
        jumbo_buy_usd = 0.0
        jumbo_sell_usd = 0.0

        for t in trades:
            px = float(t["p"])
            qty = float(t["q"])
            usd = px * qty
            is_maker_buyer = bool(t["m"])  # True = seller agresif (Taker Sell), False = buyer agresif (Taker Buy)
            if is_maker_buyer:
                sell_usd += usd
                if usd >= JUMBO_TRADE_MIN_USD:
                    jumbo_sell_cnt += 1
                    jumbo_sell_usd += usd
            else:
                buy_usd += usd
                if usd >= JUMBO_TRADE_MIN_USD:
                    jumbo_buy_cnt += 1
                    jumbo_buy_usd += usd

        total = buy_usd + sell_usd
        t_start = int(trades[0]["T"])
        t_end = int(trades[-1]["T"])
        window_mins = max(0.1, (t_end - t_start) / 60000.0)

        flow.update({
            "buy_usd": buy_usd,
            "sell_usd": sell_usd,
            "net_delta_usd": buy_usd - sell_usd,
            "buy_pct": (buy_usd / total * 100.0) if total > 0 else 50.0,
            "jumbo_buy_cnt": jumbo_buy_cnt,
            "jumbo_sell_cnt": jumbo_sell_cnt,
            "jumbo_buy_usd": jumbo_buy_usd,
            "jumbo_sell_usd": jumbo_sell_usd,
            "window_mins": round(window_mins, 1),
        })
    except Exception:
        pass
    return flow


def _get_orderbook_walls(symbol: str, curr_price: float, limit: int = 500) -> Dict[str, Any]:
    """
    Deteksi antrean besar (Buy Wall & Sell Wall) di orderbook Binance Vision.
    Fokus pada rentang realistis (-20% s/d +35% dari harga saat ini) agar tidak
    terjebak antrean iseng yang terlalu jauh.
    """
    ob = {
        "bid_total_usd": 0.0,
        "ask_total_usd": 0.0,
        "near_bid_usd": 0.0,
        "near_ask_usd": 0.0,
        "top_bid_price": 0.0,
        "top_bid_usd": 0.0,
        "top_ask_price": 0.0,
        "top_ask_usd": 0.0,
    }
    if curr_price <= 0:
        return ob
    try:
        r = requests.get(
            f"{BINANCE_BASE_URL}/depth",
            params={"symbol": symbol, "limit": limit},
            timeout=5,
        )
        if r.status_code != 200:
            return ob
        data = r.json()
        bids = data.get("bids", [])
        asks = data.get("asks", [])

        min_bid_px = curr_price * 0.80
        max_ask_px = curr_price * 1.35
        near_low_px = curr_price * 0.95
        near_high_px = curr_price * 1.05

        bid_total = 0.0
        ask_total = 0.0
        near_bid = 0.0
        near_ask = 0.0
        top_bid_px, top_bid_usd = 0.0, 0.0
        top_ask_px, top_ask_usd = 0.0, 0.0

        for p_str, q_str in bids:
            px, qty = float(p_str), float(q_str)
            usd = px * qty
            bid_total += usd
            if px >= near_low_px:
                near_bid += usd
            if px >= min_bid_px and usd > top_bid_usd:
                top_bid_px, top_bid_usd = px, usd

        for p_str, q_str in asks:
            px, qty = float(p_str), float(q_str)
            usd = px * qty
            ask_total += usd
            if px <= near_high_px:
                near_ask += usd
            if px <= max_ask_px and usd > top_ask_usd:
                top_ask_px, top_ask_usd = px, usd

        ob.update({
            "bid_total_usd": bid_total,
            "ask_total_usd": ask_total,
            "near_bid_usd": near_bid,
            "near_ask_usd": near_ask,
            "top_bid_price": top_bid_px,
            "top_bid_usd": top_bid_usd,
            "top_ask_price": top_ask_px,
            "top_ask_usd": top_ask_usd,
        })
    except Exception:
        pass
    return ob


def _analyze_whale_candidate(
    symbol: str,
    ticker_info: Dict[str, Any],
    timeframe: str,
    fapi_ok: bool,
    hl_map: Dict[str, Dict[str, Any]],
    funding_map: Dict[str, float],
    is_specific: bool = False,
) -> Optional[Dict[str, Any]]:
    """Analisa satu koin untuk sinyal jejak Paus + konfirmasi teknikal."""
    base_coin = symbol[:-4] if symbol.endswith("USDT") else symbol

    # 1. Data teknikal TF pilihan & 1D (untuk filter overextended mingguan/bulanan)
    df_tf = get_klines_data(symbol, interval=timeframe, limit=120)
    df_1d = get_klines_data(symbol, interval="1d", limit=35)
    if df_tf.empty or len(df_tf) < 30 or df_1d.empty or len(df_1d) < 8:
        return None

    rsi_series = calculate_rsi(df_tf["close"], period=14)
    atr_series = calculate_atr(df_tf["high"], df_tf["low"], df_tf["close"], period=14)
    vol_sma_20 = df_tf["volume"].rolling(20).mean()

    latest = df_tf.iloc[-1]
    curr_price = float(latest["close"])
    atr = float(atr_series.iloc[-1]) if pd.notna(atr_series.iloc[-1]) else curr_price * 0.02
    rsi_tf = float(rsi_series.iloc[-1]) if pd.notna(rsi_series.iloc[-1]) else 50.0
    avg_vol = float(vol_sma_20.iloc[-2]) if len(vol_sma_20) >= 2 and pd.notna(vol_sma_20.iloc[-2]) else 0.0
    vol_ratio = (float(latest["volume"]) / avg_vol) if avg_vol > 0 else 1.0

    # Hitung perubahan harga 7 hari & 30 hari dari candle harian
    chg_7d = ((curr_price - float(df_1d["close"].iloc[-8])) / float(df_1d["close"].iloc[-8])) * 100.0
    idx_30 = -31 if len(df_1d) >= 31 else 0
    chg_30d = ((curr_price - float(df_1d["close"].iloc[idx_30])) / float(df_1d["close"].iloc[idx_30])) * 100.0

    recent_df = df_tf.tail(60)
    support = float(recent_df["low"].min())
    resist = float(recent_df["high"].max())
    if support <= 0:
        support = curr_price * 0.95
    if resist <= curr_price:
        resist = curr_price * 1.05

    # 2. Data Paus: FAPI (jika bisa) + Spot aggTrades + Hyperliquid Perp + Orderbook Walls
    fapi = _get_fapi_whale_metrics(symbol, period=timeframe) if fapi_ok else {}
    flow = _get_spot_aggtrades_flow(symbol, limit=500)
    ob = _get_orderbook_walls(symbol, curr_price, limit=500)
    hl = hl_map.get(base_coin, {})

    # 3. Hitung Skor Arah Paus (Long vs Short)
    long_pts = 0
    short_pts = 0
    reasons: List[str] = []

    buy_pct = flow["buy_pct"]
    net_delta = flow["net_delta_usd"]
    jumbo_buy_cnt = flow["jumbo_buy_cnt"]
    jumbo_sell_cnt = flow["jumbo_sell_cnt"]

    # A. Arus Taker aggTrades Spot
    if buy_pct >= 58.0 and net_delta > 20_000:
        long_pts += 30
        reasons.append(f"Taker Buy {buy_pct:.0f}% (+${net_delta/1000:.0f}K)")
    elif buy_pct <= 42.0 and net_delta < -20_000:
        short_pts += 30
        reasons.append(f"Taker Sell {100-buy_pct:.0f}% (-${abs(net_delta)/1000:.0f}K)")

    # B. Order Jumbo tunggal (>=$15K)
    if jumbo_buy_cnt > jumbo_sell_cnt and jumbo_buy_cnt >= 1:
        long_pts += min(25, jumbo_buy_cnt * 10)
        reasons.append(f"{jumbo_buy_cnt}x Beli Jumbo (${flow['jumbo_buy_usd']/1000:.0f}K)")
    elif jumbo_sell_cnt > jumbo_buy_cnt and jumbo_sell_cnt >= 1:
        short_pts += min(25, jumbo_sell_cnt * 10)
        reasons.append(f"{jumbo_sell_cnt}x Jual Jumbo (${flow['jumbo_sell_usd']/1000:.0f}K)")

    # C. Binance Futures OI & Top Trader (jika FAPI aktif)
    oi_chg = fapi.get("oi_chg_pct")
    top_ls = fapi.get("top_ls_ratio")
    fapi_taker = fapi.get("fapi_taker_ratio")
    price_chg_tf = ((curr_price - float(df_tf["close"].iloc[-5])) / float(df_tf["close"].iloc[-5])) * 100.0

    if oi_chg is not None and oi_chg >= 2.0:
        if price_chg_tf >= 0:
            long_pts += 25
            reasons.append(f"OI +{oi_chg:.1f}% (Long Baru)")
        else:
            short_pts += 25
            reasons.append(f"OI +{oi_chg:.1f}% (Short Baru)")

    if top_ls is not None:
        if top_ls >= 1.25:
            long_pts += 20
            reasons.append(f"Top Trader L/S {top_ls:.2f}")
        elif top_ls <= 0.80:
            short_pts += 20
            reasons.append(f"Top Trader L/S {top_ls:.2f}")

    if fapi_taker is not None:
        if fapi_taker >= 1.15:
            long_pts += 15
        elif fapi_taker <= 0.85:
            short_pts += 15

    # D. Konfirmasi Volume & Hyperliquid Perp OI
    if vol_ratio >= 1.5:
        if float(latest["close"]) >= float(latest["open"]):
            long_pts += 15
        else:
            short_pts += 15
        reasons.append(f"Vol {vol_ratio:.1f}x")

    if hl.get("oi_usd", 0) >= 1_000_000:
        reasons.append(f"HL OI ${hl['oi_usd']/1e6:.1f}M")

    # E. Antrean Besar Orderbook (Buy Wall vs Sell Wall)
    top_bid_usd = ob.get("top_bid_usd", 0.0)
    top_ask_usd = ob.get("top_ask_usd", 0.0)
    near_bid = ob.get("near_bid_usd", 0.0)
    near_ask = ob.get("near_ask_usd", 0.0)
    if top_bid_usd >= 8_000 and near_bid >= max(10_000, near_ask * 1.8):
        long_pts += 10
        reasons.append(f"Buy Wall ${top_bid_usd/1000:.1f}K@${format_price(ob['top_bid_price'])}")
    elif top_ask_usd >= 8_000 and near_ask >= max(10_000, near_bid * 1.8):
        short_pts += 10
        reasons.append(f"Sell Wall ${top_ask_usd/1000:.1f}K@${format_price(ob['top_ask_price'])}")

    # Tentukan arah dominan
    if long_pts >= short_pts:
        direction = "LONG"
        whale_score = min(98, long_pts)
    else:
        direction = "SHORT"
        whale_score = min(98, short_pts)

    # Filter ketat jika scan pasar (bukan cek koin tunggal)
    if not is_specific:
        if whale_score < 35:
            return None
        # Jangan kejar LONG untuk koin yang sudah terlalu tinggi di mingguan/bulanan
        if direction == "LONG" and (chg_7d > 15.0 or chg_30d > 25.0):
            return None

    # 4. Hitung Entry, SL, TP1, TP2 yang aman
    is_major = base_coin in MEGA_CAPS
    min_risk_ratio = (MIN_RISK_PCT_MAJORS if is_major else MIN_RISK_PCT_ALTCOIN) / 100.0

    if direction == "LONG":
        entry_low = max(support, curr_price - 0.5 * atr)
        entry_high = curr_price * 1.002
        mid_entry = (entry_low + entry_high) / 2.0
        raw_sl = min(support * 0.992, mid_entry - 1.5 * atr)
        risk = max(mid_entry - raw_sl, mid_entry * min_risk_ratio)
        sl = mid_entry - risk
        tp1 = mid_entry + risk * RRR_TP1
        tp2 = min(resist * 1.02, mid_entry + risk * RRR_TP2) if resist > mid_entry + risk * RRR_TP1 else mid_entry + risk * RRR_TP2
        sl_pct = -((mid_entry - sl) / mid_entry) * 100.0
        tp1_pct = ((tp1 - mid_entry) / mid_entry) * 100.0
        tp2_pct = ((tp2 - mid_entry) / mid_entry) * 100.0
    else:
        entry_low = curr_price * 0.998
        entry_high = min(resist, curr_price + 0.5 * atr)
        if entry_high < entry_low:
            entry_high = curr_price * 1.005
        mid_entry = (entry_low + entry_high) / 2.0
        raw_sl = max(resist * 1.008, mid_entry + 1.5 * atr)
        risk = max(raw_sl - mid_entry, mid_entry * min_risk_ratio)
        sl = mid_entry + risk
        tp1 = mid_entry - risk * RRR_TP1
        tp2 = max(support * 0.98, mid_entry - risk * RRR_TP2) if support < mid_entry - risk * RRR_TP1 else mid_entry - risk * RRR_TP2
        sl_pct = ((sl - mid_entry) / mid_entry) * 100.0
        tp1_pct = -((mid_entry - tp1) / mid_entry) * 100.0
        tp2_pct = -((mid_entry - tp2) / mid_entry) * 100.0

    funding = funding_map.get(symbol, hl.get("funding_pct", 0.0))
    intel = get_token_fundamental_intel(symbol)

    return {
        "symbol": symbol,
        "base_coin": base_coin,
        "curr_price": curr_price,
        "curr_price_str": format_price(curr_price),
        "direction": direction,
        "whale_score": whale_score,
        "chg_24h": float(ticker_info.get("priceChangePercent", 0.0)),
        "chg_7d": round(chg_7d, 1),
        "chg_30d": round(chg_30d, 1),
        "vol_24h_m": float(ticker_info.get("quoteVolume", 0.0)) / 1e6,
        "rsi_tf": round(rsi_tf, 1),
        "funding_pct": round(funding, 4),
        "flow": flow,
        "orderbook": ob,
        "fapi": fapi,
        "hl": hl,
        "reasons": reasons[:4] if reasons else ["Aktivitas Normal"],
        "entry_range": f"${format_price(entry_low)} - ${format_price(entry_high)}",
        "sl": f"${format_price(sl)} ({sl_pct:+.2f}%)",
        "tp1": f"${format_price(tp1)} ({tp1_pct:+.2f}%)",
        "tp2": f"${format_price(tp2)} ({tp2_pct:+.2f}%)",
        "support": format_price(support),
        "resist": format_price(resist),
        "token_intel": intel,
    }


def run_whale_screener(timeframe: str = "15m") -> Dict[str, Any]:
    """Memindai koin Mid/Low-Cap dengan jejak transaksi Paus paling menonjol."""
    futures_symbols = get_binance_futures_symbols()
    funding_map = get_all_funding_rates()
    btc_status = get_btc_macro_regime()
    fapi_ok = _is_fapi_reachable()
    hl_map = _get_hyperliquid_perp_map()

    tickers_by_sym: Dict[str, Dict[str, Any]] = {}
    candidates: List[Dict[str, Any]] = []
    try:
        r = requests.get(f"{BINANCE_BASE_URL}/ticker/24hr", timeout=10)
        if r.status_code == 200:
            for item in r.json():
                sym = item.get("symbol", "")
                if not sym.endswith("USDT"):
                    continue
                base = sym[:-4]
                if base in STABLECOINS or base in MEGA_CAPS:
                    continue
                if futures_symbols and sym not in futures_symbols:
                    continue
                q_vol = float(item.get("quoteVolume", 0.0))
                if 2_000_000 <= q_vol <= 180_000_000:
                    tickers_by_sym[sym] = item
                    candidates.append(item)
    except Exception as e:
        print(f"[Error] Gagal mengambil ticker Binance Vision: {e}")

    # Prioritaskan koin yang paling aktif / punya OI di Hyperliquid atau volume solid
    candidates.sort(key=lambda x: float(x.get("quoteVolume", 0.0)), reverse=True)
    candidates = candidates[:35]

    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {
            executor.submit(
                _analyze_whale_candidate,
                c["symbol"],
                c,
                timeframe,
                fapi_ok,
                hl_map,
                funding_map,
                False,
            ): c["symbol"]
            for c in candidates
        }
        for fut in as_completed(futures):
            try:
                res = fut.result()
                if res:
                    results.append(res)
            except Exception:
                continue

    results.sort(key=lambda x: (x["whale_score"], abs(x["flow"]["net_delta_usd"])), reverse=True)

    return {
        "is_whale_scan": True,
        "timeframe": timeframe,
        "fapi_active": fapi_ok,
        "btc_status": btc_status,
        "coins_analyzed": results[:5],
    }


def analyze_whale_coin(symbol: str, timeframe: str = "15m") -> Dict[str, Any]:
    """Analisa jejak paus untuk 1 koin spesifik (/whale <koin>)."""
    sym = symbol.upper().strip()
    if not sym.endswith("USDT"):
        sym += "USDT"

    ticker_info: Dict[str, Any] = {"symbol": sym, "priceChangePercent": 0.0, "quoteVolume": 0.0}
    try:
        r = requests.get(f"{BINANCE_BASE_URL}/ticker/24hr", params={"symbol": sym}, timeout=6)
        if r.status_code == 200:
            ticker_info = r.json()
    except Exception:
        pass

    fapi_ok = _is_fapi_reachable()
    hl_map = _get_hyperliquid_perp_map()
    funding_map = get_all_funding_rates()

    res = _analyze_whale_candidate(
        sym,
        ticker_info,
        timeframe,
        fapi_ok,
        hl_map,
        funding_map,
        is_specific=True,
    )
    if not res:
        return {}
    res["is_whale_coin"] = True
    res["timeframe"] = timeframe
    res["fapi_active"] = fapi_ok
    return res
