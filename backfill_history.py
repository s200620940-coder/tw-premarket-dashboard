#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V3.0 歷史量化因子回補與 P70 樣本外校準腳本 (backfill_history.py)

功能：
1. 以 V3.0 新公式（新 scale、新 RSI、Decimal ROUND_HALF_UP、新 G0 跳空公式、美股七檔籃子移除 TSLA）
   重跑過去 60 個台股交易日的 Walk-Forward 樣本外回補。
2. 嚴格樣本外滾動重算 P70 跳空誤差半寬（絕不沿用舊版 ±0.83%）。
3. 分開計算「開盤跳空」、「昨收→今收」、「今開→今收」三組報酬，並同步記錄新門檻（56/44）與舊門檻（60/39）對照。
4. 所有 2026 紀錄標註 trial_2026=True（[2026試跑]），絕不覆寫任何 2027 正式前向紀錄。
"""

import json
import os
from datetime import datetime

import pandas as pd
import yfinance as yf

import model_v3 as m

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_DIR = os.path.join(BASE_DIR, "history")


def compute_rsi_14(s: pd.Series) -> pd.Series:
    d = s.diff()
    g = d.clip(lower=0.0).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    l = (-d.clip(upper=0.0)).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rs = g / l.replace(0, float("nan"))
    return (100.0 - 100.0 / (1.0 + rs)).where(~((l == 0) & (g > 0)), 100.0)


def fetch_df(sym: str) -> pd.DataFrame:
    df = yf.Ticker(sym).history(period="9mo", interval="1d", auto_adjust=False)[["Open", "Close"]].dropna(subset=["Close"]).copy()
    df["DateStr"] = [str(i)[:10] for i in df.index]
    df = df.groupby("DateStr", as_index=True).agg({"Open": "first", "Close": "last"}).sort_index()
    df["Pct"] = df["Close"].pct_change() * 100.0
    return df


def eval_dir_hit(direction: str, ret_pct: float, flat_band: float = 0.0) -> str:
    if direction not in ("偏多", "偏空"):
        return "➖ 觀望"
    if flat_band > 0 and abs(ret_pct) <= flat_band:
        return "➖ 平盤帶"
    if direction == "偏多":
        return "✅ 命中" if ret_pct > 0 else "❌ 失準"
    return "✅ 命中" if ret_pct < 0 else "❌ 失準"


def main() -> None:
    os.makedirs(HISTORY_DIR, exist_ok=True)
    print("=== 開始執行 V3.0 歷史回補（60 交易日 Walk-Forward ＋ 新 P70 校準 ＋ 美股七檔籃子重算） ===")

    tw_syms = ["^TWII", "TSM", "^SOX", "^IXIC", "^GSPC", "^VIX", "NQ=F", "ES=F"]
    us_syms = ["QQQ", "NVDA", "^TNX", *m.US_TECH_BASKET_SYMBOLS]
    all_syms = sorted(set(tw_syms) | set(us_syms))
    dfs = {s: fetch_df(s) for s in all_syms}

    tw = dfs["^TWII"].copy()
    tw["MA5"] = tw["Close"].rolling(5).mean()
    tw["MA20"] = tw["Close"].rolling(20).mean()
    tw["MA60"] = tw["Close"].rolling(60).mean()
    tw["RSI14"] = compute_rsi_14(tw["Close"])

    qqq = dfs["QQQ"].copy()
    qqq["MA5"] = qqq["Close"].rolling(5).mean()
    qqq["MA20"] = qqq["Close"].rolling(20).mean()
    qqq["MA60"] = qqq["Close"].rolling(60).mean()
    qqq["RSI14"] = compute_rsi_14(qqq["Close"])

    sox = dfs["^SOX"].copy()
    sox["MA20"] = sox["Close"].rolling(20).mean()

    tw_dates = list(tw.index)
    target_dates = tw_dates[-61:-1] if len(tw_dates) > 61 else tw_dates[1:]

    written = 0
    past_abs_errors = []
    us_scores_dist = []

    for d in target_dates:
        fp = os.path.join(HISTORY_DIR, f"{d}.json")
        # 絕不覆寫任何 2027 正式紀錄
        if d >= m.OFFICIAL_FORWARD_START_DATE and os.path.exists(fp):
            continue

        idx = tw_dates.index(d)
        if idx < 60:
            continue
        prev_d = tw_dates[idx - 1]
        prev_c = float(tw.loc[prev_d, "Close"])
        day_o = float(tw.loc[d, "Open"]) if pd.notna(tw.loc[d, "Open"]) else prev_c
        day_c = float(tw.loc[d, "Close"])

        pct_map = {}
        for s in ("TSM", "^SOX", "^IXIC", "^GSPC", "NQ=F", "ES=F"):
            sub_df = dfs[s][dfs[s].index < d]
            pct_map[s] = None if (len(sub_df) < 2 or pd.isna(sub_df["Pct"].iloc[-1])) else float(sub_df["Pct"].iloc[-1])

        vix_sub = dfs["^VIX"][dfs["^VIX"].index < d]
        vix_pct = None if (len(vix_sub) < 2 or pd.isna(vix_sub["Pct"].iloc[-1])) else float(vix_sub["Pct"].iloc[-1])
        vix_c = None if vix_sub.empty else float(vix_sub["Close"].iloc[-1])

        ov_res = m.compute_tw_overnight(pct_map, vix_pct, vix_c, txf_night=None)
        eff_p = ov_res["eff_pct"]
        gap_res = m.compute_tw_gap(eff_p.get("TSM"), eff_p.get("^SOX"), eff_p.get("NQ=F"), txf_night=None)
        est_gap_mid = gap_res["g"]

        # 嚴格樣本外滾動 P70（只使用當日之前的誤差）
        if len(past_abs_errors) >= 5:
            se = sorted(past_abs_errors)
            half_w = m.round_decimal(max(0.30, se[min(len(se) - 1, int(len(se) * 0.70))]), 2)
        else:
            half_w = 0.50

        gap_lo = None if est_gap_mid is None else m.round_decimal(est_gap_mid - half_w, 2)
        gap_hi = None if est_gap_mid is None else m.round_decimal(est_gap_mid + half_w, 2)

        ma5_v = None if pd.isna(tw.loc[prev_d, "MA5"]) else float(tw.loc[prev_d, "MA5"])
        ma20_v = None if pd.isna(tw.loc[prev_d, "MA20"]) else float(tw.loc[prev_d, "MA20"])
        ma60_v = None if pd.isna(tw.loc[prev_d, "MA60"]) else float(tw.loc[prev_d, "MA60"])
        rsi_v = None if pd.isna(tw.loc[prev_d, "RSI14"]) else float(tw.loc[prev_d, "RSI14"])

        tech_res = m.compute_tw_technical(prev_c, ma5_v, ma20_v, ma60_v, rsi_v, gap_high_pct=gap_hi)
        chips_empty = {"score": None, "divergence": "中性", "history_insufficient": False, "missing_sub_items": []}
        tot_res = m.compute_tw_v3_total(
            ov_res, chips_empty, tech_res,
            news_score=None, news_count=0, gap_res=gap_res, gap_half_width=half_w,
            allow_missing_chips=True,
        )

        actual_gap = m.round_decimal(((day_o / prev_c) - 1.0) * 100.0, 2)
        actual_close = m.round_decimal(((day_c / prev_c) - 1.0) * 100.0, 2)
        actual_intraday = m.round_decimal(((day_c / day_o) - 1.0) * 100.0, 2) if day_o else 0.0

        in_gap_range = (gap_lo <= actual_gap <= gap_hi) if (gap_lo is not None and gap_hi is not None) else None
        if est_gap_mid is not None:
            past_abs_errors.append(abs(est_gap_mid - actual_gap))

        direction = tot_res["conclusion"]
        legacy_dir = tot_res["legacy_conclusion"]

        open_hit = eval_dir_hit(direction, actual_gap, flat_band=0.10)
        close_hit = eval_dir_hit(direction, actual_close)
        intraday_hit = eval_dir_hit(direction, actual_intraday)

        legacy_open_hit = eval_dir_hit(legacy_dir, actual_gap, flat_band=0.10)
        legacy_close_hit = eval_dir_hit(legacy_dir, actual_close)
        legacy_intraday_hit = eval_dir_hit(legacy_dir, actual_intraday)

        # 美股科技 V3.0 回補（七檔籃子移除 TSLA）
        us_pcts = {}
        for s in ("QQQ", "^SOX", "NVDA", *m.US_TECH_BASKET_SYMBOLS):
            sub_df = dfs[s][dfs[s].index < d]
            us_pcts[s] = None if (len(sub_df) < 2 or pd.isna(sub_df["Pct"].iloc[-1])) else float(sub_df["Pct"].iloc[-1])

        qqq_sub = qqq[qqq.index < d]
        sox_sub = sox[sox.index < d]
        tnx_sub = dfs["^TNX"][dfs["^TNX"].index < d]
        us_model = None
        if not qqq_sub.empty and not sox_sub.empty and len(tnx_sub) >= 2:
            ql = qqq_sub.iloc[-1]
            sl = sox_sub.iloc[-1]
            t_cur = float(tnx_sub["Close"].iloc[-1])
            t_prev = float(tnx_sub["Close"].iloc[-2])
            t_5d = float(tnx_sub["Close"].iloc[-6]) if len(tnx_sub) >= 6 else None
            us_model = m.compute_us_tech_v3_model(
                us_pcts,
                float(ql["Close"]),
                None if pd.isna(ql["MA5"]) else float(ql["MA5"]),
                None if pd.isna(ql["MA20"]) else float(ql["MA20"]),
                None if pd.isna(ql["MA60"]) else float(ql["MA60"]),
                None if pd.isna(ql["RSI14"]) else float(ql["RSI14"]),
                float(sl["Close"]),
                None if pd.isna(sl["MA20"]) else float(sl["MA20"]),
                news_score=None, news_count=0,
                tnx_close=t_cur, tnx_prev_close=t_prev, tnx_5d_ago_close=t_5d,
                vix_close=vix_c,
            )
            if us_model["total_score"] is not None:
                us_scores_dist.append(us_model["total_score"])

        qqq_actual_close = None
        qqq_actual_intraday = None
        tech_close_hit = "⏳ 待結算"
        tech_intraday_hit = "⏳ 待結算"
        if d in qqq.index:
            q_idx = list(qqq.index).index(d)
            if q_idx > 0:
                q_prev = float(qqq.iloc[q_idx - 1]["Close"])
                q_o = float(qqq.loc[d, "Open"])
                q_c = float(qqq.loc[d, "Close"])
                qqq_actual_close = m.round_decimal(((q_c / q_prev) - 1.0) * 100.0, 2)
                qqq_actual_intraday = m.round_decimal(((q_c / q_o) - 1.0) * 100.0, 2) if q_o else 0.0
                if us_model and us_model["conclusion"] in ("偏多", "偏空", "觀望"):
                    tech_close_hit = eval_dir_hit(us_model["conclusion"], qqq_actual_close)
                    tech_intraday_hit = eval_dir_hit(us_model["conclusion"], qqq_actual_intraday)

        # 保留既有檔案的籌碼欄位（若為先前真實紀錄）
        prev_existing = {}
        if os.path.exists(fp):
            try:
                prev_existing = json.load(open(fp, encoding="utf-8"))
            except Exception:
                prev_existing = {}

        rec = {
            "date": d,
            "source": "backfill",
            "trial_2026": d.startswith("2026-"),
            "model_version": m.MODEL_VERSION,
            "param_version": m.PARAM_VERSION,
            "generated_at": datetime.now(m.TW_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "data_cutoff": f"{prev_d} 23:59 (美股收盤)",
            "updated_at": f"{d} 08:00:00 (V3.0 backfill)",
            "locked_premarket": False,
            "backfilled": True,
            "direction": direction,
            "legacy_direction": legacy_dir,
            "raw_score": tot_res["raw_total_score"],
            "score": tot_res["total_score"],
            "confidence": tot_res["confidence"],
            "expected_gap": f"{gap_lo:+.2f}% ~ {gap_hi:+.2f}%" if gap_lo is not None else "N/A",
            "expected_gap_mid": est_gap_mid,
            "gap_half_width": half_w,
            "in_gap_range": in_gap_range,
            "sub_scores": {"overnight": ov_res["score"], "chips": None, "technical": tech_res["score"], "news": None},
            "foreign_bn": prev_existing.get("foreign_bn"),
            "trust_bn": prev_existing.get("trust_bn"),
            "foreign_oi_net": prev_existing.get("foreign_oi_net"),
            "actual_gap_pct": actual_gap,
            "actual_close_pct": actual_close,
            "actual_intraday_pct": actual_intraday,
            "open_hit": open_hit,
            "close_hit": close_hit,
            "intraday_hit": intraday_hit,
            "legacy_open_hit": legacy_open_hit,
            "legacy_close_hit": legacy_close_hit,
            "legacy_intraday_hit": legacy_intraday_hit,
            "baseline_dir": "偏多" if (est_gap_mid is not None and est_gap_mid > 0.10) else ("偏空" if (est_gap_mid is not None and est_gap_mid < -0.10) else "觀望"),
            "baseline_open_hit": eval_dir_hit("偏多" if (est_gap_mid is not None and est_gap_mid > 0.10) else ("偏空" if (est_gap_mid is not None and est_gap_mid < -0.10) else "觀望"), actual_gap, flat_band=0.10),
            "hit": close_hit,
            "tech_direction": us_model["conclusion"] if us_model else None,
            "tech_legacy_direction": us_model["legacy_conclusion"] if us_model else None,
            "tech_raw_score": us_model["raw_total_score"] if us_model else None,
            "tech_score": us_model["total_score"] if us_model else None,
            "qqq_actual_close_pct": qqq_actual_close,
            "qqq_actual_intraday_pct": qqq_actual_intraday,
            "tech_close_hit": tech_close_hit,
            "tech_intraday_hit": tech_intraday_hit,
        }
        with open(fp, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=2)
        written += 1

    final_p70 = m.round_decimal(max(0.30, sorted(past_abs_errors)[min(len(past_abs_errors) - 1, int(len(past_abs_errors) * 0.70))]), 2) if past_abs_errors else 0.50
    final_mae = m.round_decimal(sum(past_abs_errors) / len(past_abs_errors), 2) if past_abs_errors else None
    print(f"已完成 V3.0 回補 {written} 個交易日至 {HISTORY_DIR}")
    print(f"新公式樣本外誤差 MAE = {final_mae}%｜重算 P70 動態半寬 = ±{final_p70}%（樣本數 {len(past_abs_errors)}）")
    if us_scores_dist:
        us_bull = sum(1 for s in us_scores_dist if s >= 56)
        us_bear = sum(1 for s in us_scores_dist if s <= 44)
        us_wait = len(us_scores_dist) - us_bull - us_bear
        print(f"美股科技七檔籃子（移除 TSLA）歷史分布（{len(us_scores_dist)} 天）：偏多 {us_bull} / 觀望 {us_wait} / 偏空 {us_bear}，均分 {sum(us_scores_dist)/len(us_scores_dist):.1f}")


if __name__ == "__main__":
    main()
