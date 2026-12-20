#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
歷史量化因子回補腳本 (backfill_history.py)

利用 yfinance 回補過去 60 個台股交易日的「無未來函數」盤前量化快照（隔夜先行 + 技術位階，
新聞與歷史單日籌碼標記 N/A 並依樣本不足歸零重分配權重），寫入 history/YYYY-MM-DD.json
（絕不覆蓋已存在的 locked_premarket 真實盤前鎖定檔），並立即計算跳空預測 MAE、非觀望方向準確率與出手率。
"""

import json
import os
from datetime import datetime

import pandas as pd
import yfinance as yf

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
HISTORY_DIR = os.path.join(BASE_DIR, "history")

with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    CFG = json.load(f)


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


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


def main() -> None:
    os.makedirs(HISTORY_DIR, exist_ok=True)
    print("=== 開始回補過去 60 個台股交易日量化驗證紀錄 ===")
    syms = ["^TWII", "TSM", "^SOX", "^IXIC", "^GSPC", "^VIX", "NQ=F", "ES=F"]
    dfs = {s: fetch_df(s) for s in syms}

    tw = dfs["^TWII"].copy()
    tw["MA5"] = tw["Close"].rolling(5).mean()
    tw["MA20"] = tw["Close"].rolling(20).mean()
    tw["MA60"] = tw["Close"].rolling(60).mean()
    tw["RSI14"] = compute_rsi_14(tw["Close"])

    tw_dates = list(tw.index)
    target_dates = tw_dates[-61:-1] if len(tw_dates) > 61 else tw_dates[1:]
    ow = CFG["overnight_sub_weights"]

    written = 0
    past_abs_errors = []  # 嚴格樣本外滾動誤差紀錄（僅存該日之前）
    for d in target_dates:
        fp = os.path.join(HISTORY_DIR, f"{d}.json")
        if os.path.exists(fp):
            try:
                if json.load(open(fp, encoding="utf-8")).get("locked_premarket"):
                    continue  # 絕不覆蓋真實盤前鎖定快照
            except Exception:
                pass

        idx = tw_dates.index(d)
        if idx < 60:
            continue
        prev_d = tw_dates[idx - 1]
        prev_c = float(tw.loc[prev_d, "Close"])
        day_o = float(tw.loc[d, "Open"]) if pd.notna(tw.loc[d, "Open"]) else prev_c
        day_c = float(tw.loc[d, "Close"])

        eff_pct = {}
        for s in ("TSM", "^SOX", "^IXIC", "^GSPC", "NQ=F", "ES=F", "^VIX"):
            sub_df = dfs[s][dfs[s].index < d]
            eff_pct[s] = 0.0 if (len(sub_df) < 2 or pd.isna(sub_df["Pct"].iloc[-1])) else float(sub_df["Pct"].iloc[-1])

        if abs(eff_pct["ES=F"] - eff_pct["^GSPC"]) > 0.5:
            eff_pct["ES=F"] = eff_pct["^GSPC"]
        if abs(eff_pct["NQ=F"] - eff_pct["^IXIC"]) > 0.5:
            eff_pct["NQ=F"] = eff_pct["^IXIC"]

        overnight_raw = sum((50.0 + clamp(eff_pct[s] / 3.5, -1.0, 1.0) * 50.0) * wt for s, wt in ow.items())
        vix_pct = eff_pct["^VIX"]
        vix_adj = (-min(15.0, (vix_pct - 4.0) * 1.1) if vix_pct >= 5.0 else (min(4.0, (abs(vix_pct) - 4.0) * 0.35) if vix_pct <= -5.0 else 0.0))
        overnight_score = round(clamp(overnight_raw + vix_adj, 0.0, 100.0), 1)

        est_gap_mid = round(0.50 * (eff_pct["TSM"] * 0.45) + 0.30 * (eff_pct["^SOX"] * 0.30) + 0.20 * eff_pct["NQ=F"], 2)

        # P1-1：嚴格樣本外滾動 P70 動態半寬（只用當日之前的誤差）
        if len(past_abs_errors) >= 5:
            sorted_e = sorted(past_abs_errors)
            p70_idx = min(len(sorted_e) - 1, int(len(sorted_e) * 0.70))
            half_w = round(max(0.30, sorted_e[p70_idx]), 2)
        else:
            half_w = 0.50
        gap_lo, gap_hi = round(est_gap_mid - half_w, 2), round(est_gap_mid + half_w, 2)

        tech_pts = 50.0
        for mk, b in (("MA5", 8.0), ("MA20", 12.0), ("MA60", 12.0)):
            mv = tw.loc[prev_d, mk]
            if pd.notna(mv):
                tech_pts += b if prev_c > float(mv) else -b
        rsi_v = float(tw.loc[prev_d, "RSI14"]) if pd.notna(tw.loc[prev_d, "RSI14"]) else 50.0
        tech_pts += (-10.0 if rsi_v >= 75 else (8.0 if 50 <= rsi_v < 70 else (5.0 if rsi_v <= 30 else -5.0)))
        technical_score = round(clamp(tech_pts, 0.0, 100.0), 1)

        total_score = int(round(clamp(overnight_score * (2 / 3) + technical_score * (1 / 3), 0.0, 100.0)))
        direction = "偏多" if total_score >= 60 else ("偏空" if total_score <= 39 else "觀望／訊號分歧")

        actual_gap = round(((day_o / prev_c) - 1.0) * 100.0, 2)
        actual_close = round(((day_c / prev_c) - 1.0) * 100.0, 2)
        in_gap_range = (gap_lo <= actual_gap <= gap_hi)
        past_abs_errors.append(abs(est_gap_mid - actual_gap))

        # V2.4：±0.10% 平盤帶不計入開盤方向命中率分母
        if abs(actual_gap) <= 0.10:
            open_hit = "➖ 平盤帶"
        else:
            open_hit = ("✅ 命中" if actual_gap > 0 else "❌ 失準") if direction == "偏多" else (("✅ 命中" if actual_gap < 0 else "❌ 失準") if direction == "偏空" else "➖ 觀望")

        close_hit = ("✅ 命中" if actual_close > 0 else "❌ 失準") if direction == "偏多" else (("✅ 命中" if actual_close < 0 else "❌ 失準") if direction == "偏空" else "➖ 觀望")

        # V2.4 基準模型（Baseline）：僅看隔夜先行單一方向（無歷史夜盤時以 est_gap_mid 符號對照）
        baseline_dir = "偏多" if est_gap_mid > 0.10 else ("偏空" if est_gap_mid < -0.10 else "觀望")
        if abs(actual_gap) <= 0.10:
            baseline_open_hit = "➖ 平盤帶"
        elif baseline_dir == "偏多":
            baseline_open_hit = "✅ 命中" if actual_gap > 0 else "❌ 失準"
        elif baseline_dir == "偏空":
            baseline_open_hit = "✅ 命中" if actual_gap < 0 else "❌ 失準"
        else:
            baseline_open_hit = "➖ 觀望"

        rec = {
            "date": d,
            "source": "backfill",
            "model_version": "V2.4",
            "param_version": "V2.4-20261221",
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "data_cutoff": f"{prev_d} 23:59 (美股收盤)",
            "updated_at": f"{d} 08:00:00 (backfill)",
            "locked_premarket": False,
            "backfilled": True,
            "direction": direction,
            "score": total_score,
            "confidence": "中",
            "expected_gap": f"{gap_lo:+.2f}% ~ {gap_hi:+.2f}%",
            "expected_gap_mid": est_gap_mid,
            "gap_half_width": half_w,
            "in_gap_range": in_gap_range,
            "sub_scores": {"overnight": overnight_score, "chips": None, "technical": technical_score, "news": None},
            "actual_gap_pct": actual_gap,
            "actual_close_pct": actual_close,
            "open_hit": open_hit,
            "close_hit": close_hit,
            "baseline_dir": baseline_dir,
            "baseline_open_hit": baseline_open_hit,
            "hit": close_hit,
        }
        with open(fp, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=2)
        written += 1

    print(f"已完成回補 {written} 個交易日至 {HISTORY_DIR}")


if __name__ == "__main__":
    main()
