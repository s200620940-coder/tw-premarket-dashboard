#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
台股盤前 × 美股科技多空模型 V3.0 核心計算與驗證引擎 (model_v3.py)

嚴格遵循「台股盤前 × 美股科技多空模型 V3.0 規格」：
- Decimal ROUND_HALF_UP（四捨五入、.5 遠離零，嚴禁使用 Python round()）
- 雙市場統一門檻：>=56 偏多、45–55 觀望、<=44 偏空（訊號衝突只降信心度，不覆蓋結論）
- 缺漏資料依第 3 節等比例重分配，維度可用權重 <50% 視為缺漏；任一價格或籌碼維度缺漏時不出結論並標記「資料不足」
- 支援 twse / taifex / us_market 獨立日曆、美國夏令時間切換與 05:37 / 07:15 快照品質把關
"""

import calendar
import json
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, List, Optional, Tuple

MODEL_VERSION = "V3.0"
PARAM_VERSION = "V3.0-20270104"
OFFICIAL_FORWARD_START_DATE = "2027-01-04"
TW_TZ = timezone(timedelta(hours=8))

CONFIDENCE_LEVELS = ("低", "中", "高")
CONF_KEY_MAP = {"高": "high", "中": "med", "低": "low"}

# 台股隔夜先行權重與縮放值（規格 1.1）
TW_OVERNIGHT_SPECS = [
    ("TSM", 0.30, 3.5),
    ("^SOX", 0.22, 3.5),
    ("NQ=F", 0.16, 2.2),
    ("^IXIC", 0.12, 2.2),
    ("ES=F", 0.12, 1.5),
    ("^GSPC", 0.08, 1.5),
]

# 美股科技盤勢權重與縮放值（規格 2.1，移除 TSLA）
US_TECH_BASKET_SYMBOLS = ("AVGO", "TSM", "AAPL", "MSFT", "GOOGL", "AMZN", "META")
US_TECH_MARKET_SPECS = [
    ("QQQ", 0.30, 3.0),
    ("^SOX", 0.25, 3.8),
    ("NVDA", 0.10, 4.5),
    ("BASKET", 0.35, 3.0),
]

# 維度基礎權重（規格 1 / 2）
TW_DIM_WEIGHTS_NORMAL = {"overnight": 0.40, "chips": 0.25, "technical": 0.20, "news": 0.15}
TW_DIM_WEIGHTS_NO_NEWS = {"overnight": 0.471, "chips": 0.294, "technical": 0.235, "news": 0.0}

US_DIM_WEIGHTS_NORMAL = {"market": 0.55, "technical": 0.30, "news": 0.15}
US_DIM_WEIGHTS_NO_NEWS = {"market": 0.647, "technical": 0.353, "news": 0.0}


def round_half_up(value: float) -> int:
    """四捨五入、.5 遠離零（1.5->2, -1.5->-2），以 Decimal 實作。"""
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def round_decimal(value: float, digits: int = 2) -> float:
    """以 Decimal ROUND_HALF_UP 四捨五入至指定小數位。"""
    q = Decimal("1") if digits == 0 else Decimal("1." + "0" * digits)
    return float(Decimal(str(value)).quantize(q, rounding=ROUND_HALF_UP))


def clamp(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def lower_confidence(conf: str, steps: int = 1) -> str:
    """信心度順序：高 > 中 > 低，最低為低。"""
    idx = CONFIDENCE_LEVELS.index(conf) if conf in CONFIDENCE_LEVELS else 0
    return CONFIDENCE_LEVELS[max(0, idx - max(0, steps))]


def score_to_conclusion(raw_score: float) -> Tuple[int, str, str]:
    """總分取整後判定（台股、美股相同）：>=56 偏多、45–55 觀望、<=44 偏空。"""
    sc = round_half_up(clamp(raw_score, 0.0, 100.0))
    if sc >= 56:
        return sc, "偏多", "bull"
    if sc <= 44:
        return sc, "偏空", "bear"
    return sc, "觀望", "neutral"


def score_to_legacy_conclusion(raw_score: float) -> str:
    """舊門檻 60/39 對照（先套用相同 Decimal ROUND_HALF_UP 取整）。"""
    sc = round_half_up(clamp(raw_score, 0.0, 100.0))
    if sc >= 60:
        return "偏多"
    if sc <= 39:
        return "偏空"
    return "觀望"


def renormalize_weighted_items(items: List[Tuple[str, float, Optional[float]]]) -> Tuple[Optional[float], float, List[str]]:
    """
    第 3 節缺漏重分配通用函式：
    - items: [(name, weight, score_or_None), ...]
    - 缺漏子項排除，同維度其餘項目等比例重分配。
    - 回傳 (加權分數或 None, 可用權重比例, 缺漏項目名稱清單)。
    - 若可用權重 < 0.50（50% 邊界：>= 0.50 有效，< 0.50 視為維度缺漏），回傳分數 None。
    """
    total_w = sum(w for _, w, _ in items)
    if total_w <= 0:
        return None, 0.0, [n for n, _, _ in items]
    valid = [(n, w, v) for n, w, v in items if v is not None]
    missing = [n for n, _, v in items if v is None]
    usable_w = sum(w for _, w, _ in valid) / total_w
    if usable_w < 0.5 - 1e-12:
        return None, usable_w, missing
    w_sum = sum(w for _, w, _ in valid)
    score = sum(v * (w / w_sum) for _, w, v in valid)
    return score, usable_w, missing


# ==================== 台股模型（規格第 1 節） ====================
def tw_rsi_points(rsi14: float) -> int:
    """規格 1.3：台股 RSI14（先取整）：<=30:+5; 31-49:-5; 50-69:+8; 70-74:+4; >=75:-10。"""
    r = round_half_up(rsi14)
    if r <= 30:
        return 5
    if r <= 49:
        return -5
    if r <= 69:
        return 8
    if r <= 74:
        return 4
    return -10


def tw_vix_adjustment(vix_pct: Optional[float], vix_close: Optional[float]) -> Tuple[float, List[str]]:
    """規格 1.1 台股 VIX 加減分。"""
    missing = []
    adj = 0.0
    if vix_pct is None:
        missing.append("^VIX漲跌幅")
    else:
        if vix_pct >= 5.0:
            adj -= min(15.0, (vix_pct - 4.0) * 1.1)
        elif vix_pct <= -5.0:
            adj += min(4.0, (abs(vix_pct) - 4.0) * 0.35)
    if vix_close is None:
        missing.append("^VIX收盤價")
    elif vix_close >= 25.0:
        adj -= 3.0
    return adj, missing


def validate_txf_night(
    txf_night: Optional[dict],
    expected_trade_date: Optional[str] = None,
    twii_close: Optional[float] = None,
    twii_pct: Optional[float] = None,
) -> Tuple[bool, Optional[str]]:
    """
    規格 1.5：夜盤有效 = 交易日正確、有成交、已收盤、時間戳合格、無異常。
    無效時回傳 (False, 原因)。絕不代 0 或代入現貨。
    """
    if not txf_night or not txf_night.get("available"):
        return False, (txf_night or {}).get("error_reason") or "夜盤資料缺失"

    close_v = txf_night.get("close")
    pct_v = txf_night.get("pct_change")
    if close_v is None or pct_v is None or float(close_v) <= 0:
        return False, "夜盤無有效成交價"

    if txf_night.get("has_volume") is False:
        return False, "夜盤無成交量"

    if txf_night.get("is_closed") is False:
        return False, "夜盤尚未收盤"

    # 時間戳檢核（需落於 15:00~23:59 或 00:00~05:05）
    mt = str(txf_night.get("market_time") or "").replace(":", "").strip()
    if len(mt) < 4 or not mt[:4].isdigit():
        return False, "夜盤時間戳格式不合格"
    hhmm = int(mt[:4])
    if not (hhmm >= 1500 or hhmm <= 505):
        return False, f"夜盤時間戳非盤後時段 ({txf_night.get('market_time')})"

    # 交易日／新鮮度檢核
    if expected_trade_date:
        mdate = str(txf_night.get("market_date") or "").replace("-", "").strip()
        exp_clean = expected_trade_date.replace("-", "").strip()
        if mdate and mdate != exp_clean:
            # 容許盤後 CDate 為前一交易日（由呼叫端傳入 expected_trade_date 為對應夜盤營業日）
            return False, f"夜盤交易日過期或不符（取得 {mdate}，預期 {exp_clean}）"

    # 防呆：嚴禁與加權現貨價完全一致
    if twii_close is not None and twii_pct is not None:
        if abs(float(close_v) - float(twii_close)) < 0.5 and abs(float(pct_v) - float(twii_pct)) < 0.02:
            return False, "防呆拒收：夜盤數值與加權現貨完全一致"

    return True, None


def compute_tw_gap(
    tsm_pct: Optional[float],
    sox_pct: Optional[float],
    nq_pct: Optional[float],
    txf_night: Optional[dict] = None,
    expected_night_date: Optional[str] = None,
    twii_close: Optional[float] = None,
    twii_pct: Optional[float] = None,
) -> dict:
    """
    規格 1.5 & 0.1 #2：
    G0 = 0.5 * (TSM% * 0.45) + 0.3 * (SOX% * 0.30) + 0.2 * NQ%
    若 G0 任一輸入缺漏，不輸出跳空（g0=None, g=None）。
    若夜盤有效：G = 0.8 * 夜盤% + 0.2 * G0；否則 G = G0（絕不代 0）。
    """
    night_valid, night_reason = validate_txf_night(txf_night, expected_night_date, twii_close, twii_pct)
    if tsm_pct is None or sox_pct is None or nq_pct is None:
        missing_inputs = [
            name for name, v in (("TSM", tsm_pct), ("^SOX", sox_pct), ("NQ=F", nq_pct)) if v is None
        ]
        return {
            "g0": None,
            "g": None,
            "used_night": False,
            "night_valid": night_valid,
            "night_invalid_reason": night_reason,
            "missing_gap_inputs": missing_inputs,
        }

    g0 = 0.5 * (tsm_pct * 0.45) + 0.3 * (sox_pct * 0.30) + 0.2 * nq_pct
    if night_valid:
        g = 0.8 * float(txf_night["pct_change"]) + 0.2 * g0
        used_night = True
    else:
        g = g0
        used_night = False

    return {
        "g0": round_decimal(g0, 4),
        "g": round_decimal(g, 4),
        "used_night": used_night,
        "night_valid": night_valid,
        "night_invalid_reason": night_reason,
        "missing_gap_inputs": [],
    }


def compute_tw_overnight(
    pct_map: Dict[str, Optional[float]],
    vix_pct: Optional[float],
    vix_close: Optional[float],
    txf_night: Optional[dict] = None,
    expected_night_date: Optional[str] = None,
    twii_close: Optional[float] = None,
    twii_pct: Optional[float] = None,
) -> dict:
    """規格 1.1 台股隔夜先行維度。"""
    eff_pct = dict(pct_map)
    rollover_events = []

    if eff_pct.get("ES=F") is not None and eff_pct.get("^GSPC") is not None:
        diff = eff_pct["ES=F"] - eff_pct["^GSPC"]
        if abs(diff) > 0.5:
            rollover_events.append({
                "symbol": "ES=F",
                "spot_symbol": "^GSPC",
                "futures_pct": eff_pct["ES=F"],
                "spot_pct": eff_pct["^GSPC"],
                "diff_pct": round_decimal(diff, 4),
            })
            eff_pct["ES=F"] = eff_pct["^GSPC"]

    if eff_pct.get("NQ=F") is not None and eff_pct.get("^IXIC") is not None:
        diff = eff_pct["NQ=F"] - eff_pct["^IXIC"]
        if abs(diff) > 0.5:
            rollover_events.append({
                "symbol": "NQ=F",
                "spot_symbol": "^IXIC",
                "futures_pct": eff_pct["NQ=F"],
                "spot_pct": eff_pct["^IXIC"],
                "diff_pct": round_decimal(diff, 4),
            })
            eff_pct["NQ=F"] = eff_pct["^IXIC"]

    weighted_items = []
    sub_scores = {}
    for sym, w, sc in TW_OVERNIGHT_SPECS:
        p = eff_pct.get(sym)
        if p is None:
            sub_scores[sym] = None
            weighted_items.append((sym, w, None))
        else:
            s_val = 50.0 + clamp(p / sc, -1.0, 1.0) * 50.0
            sub_scores[sym] = round_decimal(s_val, 2)
            weighted_items.append((sym, w, s_val))

    base_score, usable_w, missing_subs = renormalize_weighted_items(weighted_items)
    vix_adj, vix_missing = tw_vix_adjustment(vix_pct, vix_close)
    night_valid, night_reason = validate_txf_night(txf_night, expected_night_date, twii_close, twii_pct)
    txf_adj = clamp(float(txf_night["pct_change"]) * 2.5, -8.0, 8.0) if night_valid else 0.0

    final_score = None if base_score is None else round_decimal(clamp(base_score + vix_adj + txf_adj, 0.0, 100.0), 1)
    return {
        "score": final_score,
        "usable_weight": round_decimal(usable_w, 4),
        "missing_sub_items": missing_subs,
        "vix_adj": round_decimal(vix_adj, 4),
        "vix_missing": vix_missing,
        "txf_adj": round_decimal(txf_adj, 4),
        "night_valid": night_valid,
        "night_invalid_reason": night_reason,
        "rollover_events": rollover_events,
        "eff_pct": eff_pct,
        "sub_scores": sub_scores,
    }


def is_near_settlement_date(target_date: date) -> bool:
    """台指期月結算日為每月第三個星期三，判斷是否為結算日前後 ±1 個交易日。"""
    days = [w[calendar.WEDNESDAY] for w in calendar.monthcalendar(target_date.year, target_date.month) if w[calendar.WEDNESDAY] != 0]
    settle_day = date(target_date.year, target_date.month, days[2])
    return abs((target_date - settle_day).days) <= 1


def compute_tw_chips(
    foreign_spot_bn: Optional[float],
    trust_spot_bn: Optional[float],
    foreign_oi_net: Optional[int],
    delta_fnp: Optional[int],
    oi_history_60d: Optional[List[int]] = None,
    target_date: Optional[date] = None,
) -> dict:
    """
    規格 1.2：籌碼 = 現貨 55% + 期貨 45%
    - 現貨 = 50 + clamp(外資億/250)*35 + clamp(投信億/50)*15（缺資料依第 3 節處理，不補 50）
    - ΔFNP = 今日外資期貨淨部位 - 前一交易日淨部位
    - D = 50 + clamp(ΔFNP/5000)*50
    - L = 近 60 個有效交易日中 <= 今日值的天數 / 60 * 100（歷史不足 60 日：L 標「資料不足」、F = D、信心度降一級並記錄）
    - 期現背離：|外資現貨億| >= 50 且 |ΔFNP| >= 1000 才判斷
    """
    spot_score = None
    if foreign_spot_bn is not None and trust_spot_bn is not None:
        spot_score = clamp(
            50.0 + clamp(foreign_spot_bn / 250.0, -1.0, 1.0) * 35.0 + clamp(trust_spot_bn / 50.0, -1.0, 1.0) * 15.0,
            0.0,
            100.0,
        )

    d_score = None
    l_score = None
    l_status = "資料不足"
    f_score = None
    history_insufficient = False

    if delta_fnp is not None:
        d_score = clamp(50.0 + clamp(delta_fnp / 5000.0, -1.0, 1.0) * 50.0, 0.0, 100.0)
        hist = [int(x) for x in (oi_history_60d or []) if x is not None]
        if foreign_oi_net is not None and len(hist) >= 60:
            recent_60 = hist[-60:]
            cnt_le = sum(1 for x in recent_60 if x <= foreign_oi_net)
            l_score = round_decimal((cnt_le / 60.0) * 100.0, 2)
            l_status = "OK"
            f_score = clamp(0.7 * d_score + 0.3 * l_score, 0.0, 100.0)
        else:
            l_score = None
            l_status = "資料不足"
            f_score = d_score
            history_insufficient = True

    chips_raw, usable_w, missing_subs = renormalize_weighted_items([
        ("spot", 0.55, spot_score),
        ("futures", 0.45, f_score),
    ])

    # 期現背離判斷
    divergence = "中性"
    if foreign_spot_bn is not None and delta_fnp is not None:
        if abs(foreign_spot_bn) >= 50.0 and abs(delta_fnp) >= 1000:
            if (foreign_spot_bn > 0 and delta_fnp < 0) or (foreign_spot_bn < 0 and delta_fnp > 0):
                divergence = "背離"
            else:
                divergence = "同向"

    near_settlement = is_near_settlement_date(target_date) if target_date else False
    return {
        "score": None if chips_raw is None else round_decimal(clamp(chips_raw, 0.0, 100.0), 1),
        "usable_weight": round_decimal(usable_w, 4),
        "missing_sub_items": missing_subs,
        "spot_score": None if spot_score is None else round_decimal(spot_score, 2),
        "d_score": None if d_score is None else round_decimal(d_score, 2),
        "l_score": l_score,
        "l_status": l_status,
        "f_score": None if f_score is None else round_decimal(f_score, 2),
        "history_insufficient": history_insufficient,
        "oi_history_days": len([x for x in (oi_history_60d or []) if x is not None]),
        "divergence": divergence,
        "near_settlement": near_settlement,
    }


def compute_tw_technical(
    close: Optional[float],
    ma5: Optional[float],
    ma20: Optional[float],
    ma60: Optional[float],
    rsi14: Optional[float],
    gap_high_pct: Optional[float] = None,
) -> dict:
    """規格 1.3 台股技術位階（^TWII 已收盤日線）。"""
    if close is None:
        return {
            "score": None,
            "usable_weight": 0.0,
            "missing_sub_items": ["close", "ma5", "ma20", "ma60", "rsi14"],
            "pressure_hits": [],
            "pressure_warning": "",
            "rsi_points": None,
        }

    # 以權重檢核技術子項可用比例：MA5(8), MA20(12), MA60(12), RSI(10) 共 42
    avail_w = 0.0
    total_w = 42.0
    missing = []
    pts = 50.0

    for name, mv, bonus in (("ma5", ma5, 8.0), ("ma20", ma20, 12.0), ("ma60", ma60, 12.0)):
        if mv is not None:
            pts += bonus if close > mv else -bonus
            avail_w += bonus
        else:
            missing.append(name)

    rsi_pts = None
    if rsi14 is not None:
        rsi_pts = tw_rsi_points(rsi14)
        pts += rsi_pts
        avail_w += 10.0
    else:
        missing.append("rsi14")

    usable_w = avail_w / total_w
    if usable_w < 0.5 - 1e-12:
        return {
            "score": None,
            "usable_weight": round_decimal(usable_w, 4),
            "missing_sub_items": missing,
            "pressure_hits": [],
            "pressure_warning": "",
            "rsi_points": rsi_pts,
        }

    pressure_hits = []
    if gap_high_pct is not None:
        est_open_high = close * (1.0 + gap_high_pct / 100.0)
        if ma20 is not None and ma20 > close and est_open_high >= ma20 * 0.992:
            pressure_hits.append(f"月線（{ma20:,.0f} 點）")
        if ma60 is not None and ma60 > close and est_open_high >= ma60 * 0.992:
            pressure_hits.append(f"季線（{ma60:,.0f} 點）")

    pressure_warning = f"預期開盤位置逼近{'與'.join(pressure_hits)}反壓，慎防開高遇壓。" if pressure_hits else ""
    if pressure_warning:
        pts -= 10.0

    return {
        "score": round_decimal(clamp(pts, 0.0, 100.0), 1),
        "usable_weight": round_decimal(usable_w, 4),
        "missing_sub_items": missing,
        "pressure_hits": pressure_hits,
        "pressure_warning": pressure_warning,
        "rsi_points": rsi_pts,
    }


def compute_tw_v3_total(
    overnight_res: dict,
    chips_res: dict,
    tech_res: dict,
    news_score: Optional[float],
    news_count: int,
    gap_res: dict,
    gap_half_width: Optional[float],
    geo_level_key: str = "low",
    major_events: Optional[list] = None,
    extra_missing_sources: Optional[List[str]] = None,
    allow_missing_chips: bool = False,
) -> dict:
    """
    彙整台股 V3.0 總分、結論、信心度與衝突。
    - allow_missing_chips=False（正式盤前預設）：任一價格（隔夜/技術）或籌碼維度缺漏即不出結論，標「資料不足」。
    - allow_missing_chips=True（歷史 60 日 yfinance 回補無法取得歷史籌碼時使用）：依剩餘維度重分配。
    """
    news_insufficient = news_count < 4 or news_score is None
    base_w = dict(TW_DIM_WEIGHTS_NO_NEWS if news_insufficient else TW_DIM_WEIGHTS_NORMAL)

    required_dims = [("overnight", overnight_res.get("score")), ("technical", tech_res.get("score"))]
    if not allow_missing_chips:
        required_dims.append(("chips", chips_res.get("score")))

    missing_required = [name for name, val in required_dims if val is None]
    if missing_required:
        return {
            "insufficient_data": True,
            "missing_required_dims": missing_required,
            "raw_total_score": None,
            "total_score": None,
            "conclusion": "資料不足",
            "legacy_conclusion": "資料不足",
            "signal_key": "neutral",
            "confidence": "低",
            "conf_key": "low",
            "eff_weights": base_w,
            "news_sample_insufficient": news_insufficient,
            "conflicts": [f"必要維度缺漏：{', '.join(missing_required)}"],
            "missing_sources": missing_required,
        }

    dim_items = [
        ("overnight", base_w["overnight"], overnight_res.get("score")),
        ("chips", base_w["chips"], chips_res.get("score")),
        ("technical", base_w["technical"], tech_res.get("score")),
    ]
    if not news_insufficient:
        dim_items.append(("news", base_w["news"], news_score))

    raw_total, _, _ = renormalize_weighted_items(dim_items)
    # 計算實際套用權重（供顯示與紀錄）
    valid_w_sum = sum(w for _, w, v in dim_items if v is not None)
    eff_w = {
        k: (round_decimal(w / valid_w_sum, 4) if v is not None else 0.0)
        for k, w, v in dim_items
    }
    eff_w.setdefault("news", 0.0)

    total_int, conclusion, sig_key = score_to_conclusion(raw_total)
    legacy_conc = score_to_legacy_conclusion(raw_total)

    # 訊號衝突（沿用現有程式第 1.7 節定義 + 期現背離提示；絕不覆蓋結論）
    conflicts = []
    if overnight_res.get("rollover_events"):
        conflicts.append("美股期貨偵測到換約價差，已自動改採現貨校準")
    ov_s = overnight_res["score"]
    ch_s = chips_res.get("score")
    if ch_s is not None and ((ov_s >= 60 and ch_s <= 45) or (ov_s <= 40 and ch_s >= 55)):
        conflicts.append("隔夜美股與昨日台股法人籌碼背離")
    if chips_res.get("divergence") == "背離":
        note = "（結算日前後）" if chips_res.get("near_settlement") else ""
        conflicts.append(f"外資現貨與期貨淨部位變化出現期現背離{note}")
    if tech_res.get("pressure_warning"):
        conflicts.append("預期開盤逼近上方均線反壓")

    missing_sources = list(extra_missing_sources or [])
    if not overnight_res.get("night_valid"):
        missing_sources.append("台指期夜盤")
        conflicts.append(f"⚠️ 夜盤資料缺失（{overnight_res.get('night_invalid_reason') or 'N/A'}）")
    for ms in overnight_res.get("missing_sub_items", []):
        missing_sources.append(f"隔夜:{ms}")
    for ms in overnight_res.get("vix_missing", []):
        missing_sources.append(ms)
    for ms in chips_res.get("missing_sub_items", []):
        missing_sources.append(f"籌碼:{ms}")

    # 規格 1.6 信心度：沿用現行扣點，再疊加三項額外降級
    conf_deduct = len(conflicts) + len(missing_sources) + (2 if geo_level_key == "high" else 0)
    confidence = "低" if conf_deduct >= 3 else ("中" if conf_deduct >= 1 else "高")

    if major_events:
        confidence = lower_confidence(confidence, 1)

    gap_crosses_zero = False
    if gap_res.get("g") is not None and gap_half_width is not None:
        g_lo = gap_res["g"] - gap_half_width
        g_hi = gap_res["g"] + gap_half_width
        if sig_key in ("bull", "bear") and g_lo < 0 < g_hi:
            gap_crosses_zero = True
            conflicts.append("預期跳空區間跨過 0%，方向信心度自動下調一級")
            confidence = lower_confidence(confidence, 1)

    if chips_res.get("history_insufficient") and not allow_missing_chips:
        conflicts.append(f"外資期貨未平倉歷史不足 60 日（目前 {chips_res.get('oi_history_days', 0)} 日），L 標記資料不足並降信心度")
        confidence = lower_confidence(confidence, 1)

    return {
        "insufficient_data": False,
        "missing_required_dims": [],
        "raw_total_score": round_decimal(raw_total, 2),
        "total_score": total_int,
        "conclusion": conclusion,
        "legacy_conclusion": legacy_conc,
        "signal_key": sig_key,
        "confidence": confidence,
        "conf_key": CONF_KEY_MAP[confidence],
        "eff_weights": eff_w,
        "news_sample_insufficient": news_insufficient,
        "conflicts": conflicts,
        "missing_sources": missing_sources,
        "gap_crosses_zero": gap_crosses_zero,
    }


# ==================== 美股科技模型（規格第 2 節） ====================
def us_rsi_score(rsi14: float) -> int:
    """規格 2.2：QQQ RSI14（先取整）：<=30=75; 31-49=25; 50-69=90; 70-74=70; >=75=0。"""
    r = round_half_up(rsi14)
    if r <= 30:
        return 75
    if r <= 49:
        return 25
    if r <= 69:
        return 90
    if r <= 74:
        return 70
    return 0


def classify_tnx_bps(today_close: Optional[float], prev_close: Optional[float], close_5d_ago: Optional[float] = None) -> dict:
    """規格 2.4：TNX bps = (今收 - 前收) * 100，取整；五日變化僅記錄。"""
    if today_close is None or prev_close is None:
        return {"bps": None, "level": "資料不足", "is_alert": False, "bps_5d": None}
    bps = round_half_up((Decimal(str(today_close)) - Decimal(str(prev_close))) * Decimal("100"))
    bps_5d = (
        round_half_up((Decimal(str(today_close)) - Decimal(str(close_5d_ago))) * Decimal("100"))
        if close_5d_ago is not None else None
    )
    if bps >= 5:
        lvl = "警示"
    elif bps >= 2:
        lvl = "輕度壓力"
    elif bps >= -1:
        lvl = "中性"
    elif bps >= -4:
        lvl = "輕度正向"
    else:
        lvl = "正向"
    return {"bps": bps, "level": lvl, "is_alert": bps >= 5, "bps_5d": bps_5d}


def classify_us_vix(vix_close: Optional[float]) -> dict:
    """規格 2.4：VIX <20 一般；20<=v<25 注意；25<=v<30 高風險；>=30 極高風險。不影響方向分數。"""
    if vix_close is None:
        return {"close": None, "level": "資料不足", "is_high_risk": False}
    if vix_close < 20.0:
        lvl = "一般"
    elif vix_close < 25.0:
        lvl = "注意"
    elif vix_close < 30.0:
        lvl = "高風險"
    else:
        lvl = "極高風險"
    return {"close": vix_close, "level": lvl, "is_high_risk": vix_close >= 25.0}


def compute_us_tech_v3_model(
    pct_map: Dict[str, Optional[float]],
    qqq_close: Optional[float],
    qqq_ma5: Optional[float],
    qqq_ma20: Optional[float],
    qqq_ma60: Optional[float],
    qqq_rsi14: Optional[float],
    sox_close: Optional[float],
    sox_ma20: Optional[float],
    news_score: Optional[float],
    news_count: int,
    tnx_close: Optional[float],
    tnx_prev_close: Optional[float],
    tnx_5d_ago_close: Optional[float],
    vix_close: Optional[float],
) -> dict:
    """規格第 2 節：美股科技三維度模型（盤勢 55% + 技術 30% + 新聞 15%）。"""
    # 2.1 盤勢（七檔等權籃子，移除 TSLA）
    basket_vals = [pct_map.get(s) for s in US_TECH_BASKET_SYMBOLS if pct_map.get(s) is not None]
    basket_missing = [s for s in US_TECH_BASKET_SYMBOLS if pct_map.get(s) is None]
    basket_pct = (sum(basket_vals) / len(basket_vals)) if (len(basket_vals) / len(US_TECH_BASKET_SYMBOLS)) >= 0.5 else None

    m_items = []
    m_sub_scores = {}
    for sym, w, sc in US_TECH_MARKET_SPECS:
        p = basket_pct if sym == "BASKET" else pct_map.get(sym)
        if p is None:
            m_sub_scores[sym] = None
            m_items.append((sym, w, None))
        else:
            s_val = 50.0 + clamp(p / sc, -1.0, 1.0) * 50.0
            m_sub_scores[sym] = round_decimal(s_val, 2)
            m_items.append((sym, w, s_val))

    market_score_raw, m_usable_w, m_missing = renormalize_weighted_items(m_items)
    market_score = None if market_score_raw is None else round_decimal(clamp(market_score_raw, 0.0, 100.0), 1)

    # 2.2 技術 = QQQ 均線 50% + SOX MA20 25% + QQQ RSI14 25%
    qqq_ma_score = None
    if qqq_close is not None:
        ma_avail = [(qqq_ma5, 10.0), (qqq_ma20, 20.0), (qqq_ma60, 20.0)]
        valid_ma_w = sum(b for mv, b in ma_avail if mv is not None)
        if valid_ma_w >= 25.0:  # >= 50%
            pts = 50.0
            for mv, b in ma_avail:
                if mv is not None:
                    pts += b if qqq_close > mv else -b
            qqq_ma_score = clamp(pts, 0.0, 100.0)

    sox_ma20_score = None if (sox_close is None or sox_ma20 is None) else (75.0 if sox_close > sox_ma20 else 25.0)
    qqq_rsi_sc = None if qqq_rsi14 is None else float(us_rsi_score(qqq_rsi14))

    tech_score_raw, t_usable_w, t_missing = renormalize_weighted_items([
        ("qqq_ma", 0.50, qqq_ma_score),
        ("sox_ma20", 0.25, sox_ma20_score),
        ("qqq_rsi14", 0.25, qqq_rsi_sc),
    ])
    tech_score = None if tech_score_raw is None else round_decimal(clamp(tech_score_raw, 0.0, 100.0), 1)

    # 2.3 新聞
    news_insufficient = news_count < 4 or news_score is None
    eff_w = dict(US_DIM_WEIGHTS_NO_NEWS if news_insufficient else US_DIM_WEIGHTS_NORMAL)

    # 2.4 風險指標（不影響方向分數）
    tnx_info = classify_tnx_bps(tnx_close, tnx_prev_close, tnx_5d_ago_close)
    vix_info = classify_us_vix(vix_close)

    missing_required = [name for name, v in (("market", market_score), ("technical", tech_score)) if v is None]
    if missing_required:
        return {
            "insufficient_data": True,
            "missing_required_dims": missing_required,
            "raw_total_score": None,
            "total_score": None,
            "conclusion": "資料不足",
            "legacy_conclusion": "資料不足",
            "signal_key": "neutral",
            "confidence": "低",
            "conf_key": "low",
            "market_score": market_score,
            "technical_score": tech_score,
            "news_score": None if news_insufficient else news_score,
            "eff_weights": eff_w,
            "news_sample_insufficient": news_insufficient,
            "tnx": tnx_info,
            "vix": vix_info,
            "conflicts": [f"必要維度缺漏：{', '.join(missing_required)}"],
            "invalidation": "資料不足，暫不出具失效條件。",
            "basket_missing": basket_missing,
        }

    dim_items = [
        ("market", eff_w["market"], market_score),
        ("technical", eff_w["technical"], tech_score),
    ]
    if not news_insufficient:
        dim_items.append(("news", eff_w["news"], news_score))

    raw_total, _, _ = renormalize_weighted_items(dim_items)
    total_int, conclusion, sig_key = score_to_conclusion(raw_total)
    legacy_conc = score_to_legacy_conclusion(raw_total)

    # 0.1 #3 訊號衝突：任一有效維度 >=56 且另一有效維度 <=44
    active_dim_scores = [v for _, _, v in dim_items if v is not None]
    has_conflict = bool(active_dim_scores and max(active_dim_scores) >= 56.0 and min(active_dim_scores) <= 44.0)

    conflicts = []
    if has_conflict:
        conflicts.append("美股科技各維度出現多空分歧（存在 ≥56 與 ≤44 維度）")

    has_missing = bool(m_missing or t_missing or basket_missing or tnx_info["bps"] is None or vix_info["close"] is None)
    if has_missing:
        conflicts.append("部分美股科技子指標或風險指標缺漏")
    if vix_info["is_high_risk"]:
        conflicts.append(f"VIX 達 {vix_info['close']:.2f}（{vix_info['level']}）")
    if tnx_info["is_alert"]:
        conflicts.append(f"美 10 年債殖利率單日急升 {tnx_info['bps']:+d} bps（警示）")

    # 規格 2.4 信心度：由高起算，四類各降一級
    conf_drops = int(has_conflict) + int(vix_info["is_high_risk"]) + int(tnx_info["is_alert"]) + int(has_missing)
    confidence = lower_confidence("高", conf_drops)

    # 0.1 #4 美股失效條件
    ma20_txt = f"MA20 ({qqq_ma20:,.2f})" if qqq_ma20 is not None else "MA20"
    if sig_key == "bull":
        invalidation = f"偏多失效：QQQ 收盤跌破 {ma20_txt} → 偏多假設失效，轉觀望防禦。"
    elif sig_key == "bear":
        invalidation = f"偏空失效：QQQ 收盤站回 {ma20_txt} → 偏空假設失效，轉中性觀望。"
    else:
        invalidation = f"觀望轉向：QQQ 收盤站穩 {ma20_txt} 轉偏多觀察；跌破 {ma20_txt} 轉偏空防禦。"

    return {
        "insufficient_data": False,
        "missing_required_dims": [],
        "raw_total_score": round_decimal(raw_total, 2),
        "total_score": total_int,
        "conclusion": conclusion,
        "legacy_conclusion": legacy_conc,
        "signal_key": sig_key,
        "confidence": confidence,
        "conf_key": CONF_KEY_MAP[confidence],
        "market_score": market_score,
        "technical_score": tech_score,
        "news_score": None if news_insufficient else round_decimal(news_score, 1),
        "sub_scores": {"market": market_score, "technical": tech_score, "news": None if news_insufficient else round_decimal(news_score, 1)},
        "market_sub_scores": m_sub_scores,
        "tech_sub_scores": {"qqq_ma": qqq_ma_score, "sox_ma20": sox_ma20_score, "qqq_rsi14": qqq_rsi_sc},
        "eff_weights": eff_w,
        "news_sample_insufficient": news_insufficient,
        "tnx": tnx_info,
        "vix": vix_info,
        "conflicts": conflicts,
        "has_conflict": has_conflict,
        "has_missing": has_missing,
        "invalidation": invalidation,
        "basket_missing": basket_missing,
    }


# ==================== 日曆、夏令時間與 05:37 / 07:15 快照把關（規格第 4 節） ====================
def load_calendars(path: Optional[str] = None) -> dict:
    p = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "calendars_2027.json")
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"twse": {"holidays": []}, "taifex": {"holidays": []}, "us_market": {"holidays": []}}


def is_market_open(market: str, d: date, calendars: dict) -> bool:
    """獨立檢查 twse / taifex / us_market 該日是否開市。"""
    if d.weekday() >= 5:
        return False
    holidays = set(calendars.get(market, {}).get("holidays", []))
    return d.isoformat() not in holidays


def is_us_dst(d: date) -> bool:
    """美國夏令時間規則：3 月第二個週日至 11 月第一個週日（不含結束日 02:00 後）。"""
    mar_sundays = [w[calendar.SUNDAY] for w in calendar.monthcalendar(d.year, 3) if w[calendar.SUNDAY] != 0]
    nov_sundays = [w[calendar.SUNDAY] for w in calendar.monthcalendar(d.year, 11) if w[calendar.SUNDAY] != 0]
    dst_start = date(d.year, 3, mar_sundays[1])
    dst_end = date(d.year, 11, nov_sundays[0])
    return dst_start <= d < dst_end


def us_close_time_in_taipei(us_trade_date: date) -> datetime:
    """美股 16:00 美東收盤對應之台北時間（夏令 UTC-4 -> 次日 04:00；冬令 UTC-5 -> 次日 05:00）。"""
    offset_h = 12 if is_us_dst(us_trade_date) else 13
    us_close_naive = datetime(us_trade_date.year, us_trade_date.month, us_trade_date.day, 16, 0, 0)
    return (us_close_naive + timedelta(hours=offset_h)).replace(tzinfo=TW_TZ)


def get_news_lookback_hours(now_tw: datetime, default_hours: int = 48) -> int:
    """平日 48 小時、週一 96 小時。"""
    return 96 if now_tw.weekday() == 0 else default_hours


def evaluate_market_calendar_state(target_date_tw: date, calendars: dict) -> dict:
    """
    綜合判定當日 twse / taifex / us_market 狀態，區分正常休市與資料源異常。
    - twse_open: 今日台股現貨是否開市（休市則不寫 history/）
    - taifex_open: 今日期交所是否開市（支援與 twse 不同步）
    - us_prev_open: 前一美股營業日（昨日若為週一~五）是否開市
    """
    twse_open = is_market_open("twse", target_date_tw, calendars)
    taifex_open = is_market_open("taifex", target_date_tw, calendars)
    prev_cal = target_date_tw - timedelta(days=1)
    if prev_cal.weekday() == 6:  # 週一早盤看上週五美股
        prev_cal = target_date_tw - timedelta(days=3)
    elif prev_cal.weekday() == 5:
        prev_cal = target_date_tw - timedelta(days=2)
    us_prev_open = is_market_open("us_market", prev_cal, calendars)
    taifex_desync = (twse_open != taifex_open)

    return {
        "date": target_date_tw.isoformat(),
        "twse_open": twse_open,
        "taifex_open": taifex_open,
        "taifex_desync": taifex_desync,
        "us_prev_date": prev_cal.isoformat(),
        "us_prev_open": us_prev_open,
        "should_write_history": twse_open,
        "us_dst": is_us_dst(prev_cal),
    }


def can_supersede_snapshot(snap_0537: dict, snap_0715: dict) -> Tuple[bool, str]:
    """
    規格第 4 節：
    07:15 僅在驗證通過，且每個欄位完整度與時效都不低於 05:37 版時，才可取代有效快照。
    比較欄位完整度（field_completeness: dict[str, bool]）與時效（field_timestamps: dict[str, str]）。
    """
    if not snap_0715.get("validation_passed", False):
        return False, "07:15 快照未通過驗證"

    c_old = snap_0537.get("field_completeness", {})
    c_new = snap_0715.get("field_completeness", {})
    for field, was_present in c_old.items():
        if was_present and not c_new.get(field, False):
            return False, f"07:15 欄位 {field} 完整度低於 05:37"

    t_old = snap_0537.get("field_timestamps", {})
    t_new = snap_0715.get("field_timestamps", {})
    for field, old_ts in t_old.items():
        new_ts = t_new.get(field)
        if old_ts and (not new_ts or str(new_ts) < str(old_ts)):
            return False, f"07:15 欄位 {field} 時效 ({new_ts}) 低於 05:37 ({old_ts})"

    return True, "07:15 驗證通過且所有欄位完整度與時效均不低於 05:37"


def save_append_only_snapshot(
    history_dir: str,
    date_str: str,
    slot_label: str,
    snapshot: dict,
    twse_open: bool = True,
) -> dict:
    """
    規格第 4 節：
    - 台股休市不寫 history/。
    - 原始快照只新增不覆寫（存於 history/raw/{date}_{slot}.json，若已存在則附加序號或拒寫）。
    - 有效快照 history/{date}.json：
      * 若不存在，寫入首筆有效快照。
      * 若已存在且新槽位為 0715、舊槽位為 0537，須通過 can_supersede_snapshot 才可更新有效指標（且原 0537 檔案仍完整保留）。
      * 其他情況一律不可覆寫既有歷史紀錄。
    """
    if not twse_open:
        return {"written": False, "reason": "台股休市不寫入 history/"}

    os.makedirs(history_dir, exist_ok=True)
    raw_dir = os.path.join(history_dir, "raw")
    os.makedirs(raw_dir, exist_ok=True)

    # 1. 原始紀錄只新增不覆寫
    raw_base = os.path.join(raw_dir, f"{date_str}_{slot_label}.json")
    raw_path = raw_base
    seq = 2
    while os.path.exists(raw_path):
        raw_path = os.path.join(raw_dir, f"{date_str}_{slot_label}_r{seq}.json")
        seq += 1
    with open(raw_path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)

    # 2. 有效快照把關
    eff_path = os.path.join(history_dir, f"{date_str}.json")
    if not os.path.exists(eff_path):
        eff_copy = dict(snapshot)
        eff_copy["effective_slot"] = slot_label
        eff_copy["raw_files"] = [os.path.basename(raw_path)]
        with open(eff_path, "w", encoding="utf-8") as f:
            json.dump(eff_copy, f, ensure_ascii=False, indent=2)
        return {"written": True, "superseded": False, "raw_path": raw_path, "effective_path": eff_path, "reason": "新增當日首筆有效快照"}

    with open(eff_path, "r", encoding="utf-8") as f:
        existing = json.load(f)

    old_slot = existing.get("effective_slot", "")
    if old_slot == "0537" and slot_label == "0715":
        ok, reason = can_supersede_snapshot(existing, snapshot)
        if ok:
            eff_copy = dict(snapshot)
            eff_copy["effective_slot"] = "0715"
            eff_copy["superseded_from"] = "0537"
            eff_copy["raw_files"] = list(dict.fromkeys(existing.get("raw_files", []) + [os.path.basename(raw_path)]))
            with open(eff_path, "w", encoding="utf-8") as f:
                json.dump(eff_copy, f, ensure_ascii=False, indent=2)
            return {"written": True, "superseded": True, "raw_path": raw_path, "effective_path": eff_path, "reason": reason}
        return {"written": False, "superseded": False, "raw_path": raw_path, "effective_path": eff_path, "reason": reason}

    return {"written": False, "superseded": False, "raw_path": raw_path, "effective_path": eff_path, "reason": "歷史紀錄不可覆寫（僅保留原始檔）"}
