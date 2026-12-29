#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
台股盤前 × 美股科技多空模型 V3.0 — 14 項必要 pytest 驗收測試 (test_v3_model.py)
對應規格第 7 節全部 14 項測試案例。
"""

import json
import os
from datetime import date, datetime
import pytest

import model_v3 as m


# 測試 1：55.4→觀望、55.5→偏多、44.5→觀望、44.4→偏空
def test_01_score_rounding_and_thresholds():
    assert m.score_to_conclusion(55.4) == (55, "觀望", "neutral")
    assert m.score_to_conclusion(55.5) == (56, "偏多", "bull")
    assert m.score_to_conclusion(44.5) == (45, "觀望", "neutral")
    assert m.score_to_conclusion(44.4) == (44, "偏空", "bear")
    # 舊門檻對照（套用相同 Decimal ROUND_HALF_UP）
    assert m.score_to_legacy_conclusion(59.5) == "偏多"
    assert m.score_to_legacy_conclusion(59.4) == "觀望"
    assert m.score_to_legacy_conclusion(39.5) == "觀望"
    assert m.score_to_legacy_conclusion(39.4) == "偏空"


# 測試 2：台股 RSI 29, 30, 31, 49, 50, 69, 70, 74, 75 → +5, +5, −5, −5, +8, +8, +4, +4, −10；74.5 → −10
@pytest.mark.parametrize("rsi_val,expected", [
    (29, 5), (30, 5), (31, -5), (49, -5), (50, 8),
    (69, 8), (70, 4), (74, 4), (75, -10), (74.5, -10),
])
def test_02_tw_rsi_points(rsi_val, expected):
    assert m.tw_rsi_points(rsi_val) == expected


# 測試 3：美股 RSI 30, 31, 49, 50, 69, 70, 74, 75 → 75, 25, 25, 90, 90, 70, 70, 0
@pytest.mark.parametrize("rsi_val,expected", [
    (30, 75), (31, 25), (49, 25), (50, 90),
    (69, 90), (70, 70), (74, 70), (75, 0),
])
def test_03_us_rsi_score(rsi_val, expected):
    assert m.us_rsi_score(rsi_val) == expected


# 測試 4：TNX 1.5→2、4.5→5、−1.5→−2、−4.5→−5
@pytest.mark.parametrize("today_c,prev_c,expected_bps,expected_lvl", [
    (4.015, 4.000, 2, "輕度壓力"),
    (4.045, 4.000, 5, "警示"),
    (3.985, 4.000, -2, "輕度正向"),
    (3.955, 4.000, -5, "正向"),
])
def test_04_tnx_bps_rounding(today_c, prev_c, expected_bps, expected_lvl):
    res = m.classify_tnx_bps(today_c, prev_c)
    assert res["bps"] == expected_bps
    assert res["level"] == expected_lvl


# 測試 5：ΔFNP −5000, 0, 2500, 5000 → D = 0, 50, 75, 100
@pytest.mark.parametrize("delta_fnp,expected_d", [
    (-5000, 0.0), (0, 50.0), (2500, 75.0), (5000, 100.0),
])
def test_05_delta_fnp_d_score(delta_fnp, expected_d):
    res = m.compute_tw_chips(foreign_spot_bn=0.0, trust_spot_bn=0.0, foreign_oi_net=0, delta_fnp=delta_fnp, oi_history_60d=None)
    assert res["d_score"] == expected_d


# 測試 6：現貨 49.9 億不判背離；50 億且 1000 口要判
def test_06_spot_futures_divergence_threshold():
    r_no = m.compute_tw_chips(foreign_spot_bn=49.9, trust_spot_bn=0.0, foreign_oi_net=-10000, delta_fnp=-1500)
    assert r_no["divergence"] == "中性"

    r_div = m.compute_tw_chips(foreign_spot_bn=50.0, trust_spot_bn=0.0, foreign_oi_net=-10000, delta_fnp=-1000)
    assert r_div["divergence"] == "背離"

    r_same = m.compute_tw_chips(foreign_spot_bn=50.0, trust_spot_bn=0.0, foreign_oi_net=-10000, delta_fnp=1000)
    assert r_same["divergence"] == "同向"


# 測試 7：夜盤=1, TSM=2, SOX=2, NQ=1 → G0=0.83、G=0.966
def test_07_gap_formula_exact():
    valid_night = {
        "available": True, "close": 23500.0, "pct_change": 1.0,
        "market_date": "20270104", "market_time": "04:59:59",
        "has_volume": True, "is_closed": True,
    }
    res = m.compute_tw_gap(tsm_pct=2.0, sox_pct=2.0, nq_pct=1.0, txf_night=valid_night, expected_night_date="20270104")
    assert res["g0"] == pytest.approx(0.83, abs=1e-4)
    assert res["g"] == pytest.approx(0.966, abs=1e-4)
    assert res["used_night"] is True


# 測試 8：夜盤缺失、過期、時間戳不合格 → 用 G0，不可代 0
def test_08_night_invalid_fallback_to_g0():
    # 缺失
    r_miss = m.compute_tw_gap(2.0, 2.0, 1.0, txf_night={"available": False, "error_reason": "API錯誤"})
    assert r_miss["used_night"] is False
    assert r_miss["g"] == pytest.approx(0.83, abs=1e-4)

    # 過期
    stale_night = {"available": True, "close": 23500.0, "pct_change": 5.0, "market_date": "20270101", "market_time": "04:59:59"}
    r_stale = m.compute_tw_gap(2.0, 2.0, 1.0, txf_night=stale_night, expected_night_date="20270104")
    assert r_stale["used_night"] is False
    assert r_stale["g"] == pytest.approx(0.83, abs=1e-4)
    assert "過期" in r_stale["night_invalid_reason"]

    # 時間戳不合格（落在日盤 10:30）
    bad_ts_night = {"available": True, "close": 23500.0, "pct_change": 5.0, "market_date": "20270104", "market_time": "10:30:00"}
    r_bad_ts = m.compute_tw_gap(2.0, 2.0, 1.0, txf_night=bad_ts_night, expected_night_date="20270104")
    assert r_bad_ts["used_night"] is False
    assert r_bad_ts["g"] == pytest.approx(0.83, abs=1e-4)
    assert "非盤後時段" in r_bad_ts["night_invalid_reason"]

    # 0.1 #2：G0 任一輸入缺漏時不輸出跳空
    r_no_g0 = m.compute_tw_gap(2.0, None, 1.0, txf_night=None)
    assert r_no_g0["g0"] is None
    assert r_no_g0["g"] is None


# 測試 9：L 歷史 59 日與 60 日
def test_09_oi_percentile_59_vs_60_days():
    hist_59 = list(range(-59000, 0, 1000))
    assert len(hist_59) == 59
    r59 = m.compute_tw_chips(100.0, 10.0, foreign_oi_net=-30000, delta_fnp=2500, oi_history_60d=hist_59)
    assert r59["l_status"] == "資料不足"
    assert r59["l_score"] is None
    assert r59["f_score"] == r59["d_score"] == 75.0
    assert r59["history_insufficient"] is True

    # 60 日：-60000, -59000, ..., -1000（共 60 筆），其中 <= -31000 共 30 筆 -> L = 50.0
    hist_60 = list(range(-60000, 0, 1000))
    assert len(hist_60) == 60
    r60 = m.compute_tw_chips(100.0, 10.0, foreign_oi_net=-31000, delta_fnp=2500, oi_history_60d=hist_60)
    assert r60["l_status"] == "OK"
    assert r60["l_score"] == 50.0
    assert r60["f_score"] == pytest.approx(0.7 * 75.0 + 0.3 * 50.0, abs=1e-2)
    assert r60["history_insufficient"] is False


# 測試 10：缺漏重分配、50% 邊界、整個維度缺漏
def test_10_missing_data_renorm_and_50pct_boundary():
    # 剛好 50% 可用（有效）
    sc_50, u_50, miss_50 = m.renormalize_weighted_items([("A", 0.50, 80.0), ("B", 0.50, None)])
    assert u_50 == pytest.approx(0.50)
    assert sc_50 == pytest.approx(80.0)
    assert miss_50 == ["B"]

    # 49% 可用（<50% 視為維度缺漏）
    sc_49, u_49, _ = m.renormalize_weighted_items([("A", 0.49, 80.0), ("B", 0.51, None)])
    assert u_49 == pytest.approx(0.49)
    assert sc_49 is None

    # 台股整個籌碼維度缺漏（現貨 55% 缺漏 -> 僅剩期貨 45% < 50%）-> 不出結論，標「資料不足」
    ov = m.compute_tw_overnight({"TSM": 1.0, "^SOX": 1.0, "NQ=F": 1.0, "^IXIC": 1.0, "ES=F": 1.0, "^GSPC": 1.0}, 0.0, 15.0)
    ch_missing = m.compute_tw_chips(None, None, -50000, 1000, oi_history_60d=list(range(60)))
    assert ch_missing["score"] is None
    tech = m.compute_tw_technical(23000.0, 22800.0, 22500.0, 22000.0, 55.0)
    gap = m.compute_tw_gap(1.0, 1.0, 1.0)
    tot = m.compute_tw_v3_total(ov, ch_missing, tech, 60.0, 5, gap, 0.5)
    assert tot["insufficient_data"] is True
    assert tot["conclusion"] == "資料不足"
    assert tot["total_score"] is None


# 測試 11：台股休市、美股休市、TAIFEX 不同步、週一、美國夏令時間切換
def test_11_calendars_monday_and_us_dst():
    cals = m.load_calendars()
    # 台股休市（2027-01-01 元旦）
    st_tw_hol = m.evaluate_market_calendar_state(date(2027, 1, 1), cals)
    assert st_tw_hol["twse_open"] is False
    assert st_tw_hol["should_write_history"] is False

    # 美股休市（2027-01-18 MLK Day -> 台灣 2027-01-19 早盤檢視前一日美股）
    st_us_hol = m.evaluate_market_calendar_state(date(2027, 1, 19), cals)
    assert st_us_hol["twse_open"] is True
    assert st_us_hol["us_prev_open"] is False

    # TAIFEX 與 TWSE 不同步
    desync_cals = {
        "twse": {"holidays": []},
        "taifex": {"holidays": ["2027-03-10"]},
        "us_market": {"holidays": []},
    }
    st_desync = m.evaluate_market_calendar_state(date(2027, 3, 10), desync_cals)
    assert st_desync["twse_open"] is True
    assert st_desync["taifex_open"] is False
    assert st_desync["taifex_desync"] is True

    # 週一新聞時間窗 96h vs 週二 48h
    assert m.get_news_lookback_hours(datetime(2027, 1, 4, 6, 0, tzinfo=m.TW_TZ)) == 96
    assert m.get_news_lookback_hours(datetime(2027, 1, 5, 6, 0, tzinfo=m.TW_TZ)) == 48

    # 美國夏令時間切換（2027-03-14 開始夏令、2027-11-07 結束）
    assert m.is_us_dst(date(2027, 3, 12)) is False
    assert m.us_close_time_in_taipei(date(2027, 3, 12)).hour == 5  # 冬令 05:00
    assert m.is_us_dst(date(2027, 3, 15)) is True
    assert m.us_close_time_in_taipei(date(2027, 3, 15)).hour == 4  # 夏令 04:00


# 測試 12：07:15 資料較差不得取代；歷史紀錄不可覆寫
def test_12_snapshot_0715_gate_and_no_overwrite(tmp_path):
    hdir = str(tmp_path / "history")
    snap_0537 = {
        "date": "2027-01-04", "score": 65, "validation_passed": True,
        "field_completeness": {"overnight": True, "chips": True, "night": True},
        "field_timestamps": {"overnight": "2027-01-04 05:30", "night": "2027-01-04 05:00"},
    }
    r1 = m.save_append_only_snapshot(hdir, "2027-01-04", "0537", snap_0537, twse_open=True)
    assert r1["written"] is True

    # 07:15 夜盤缺漏（完整度較差）-> 不得取代有效快照，但兩份原始檔均保留
    snap_0715_worse = {
        "date": "2027-01-04", "score": 50, "validation_passed": True,
        "field_completeness": {"overnight": True, "chips": True, "night": False},
        "field_timestamps": {"overnight": "2027-01-04 07:10", "night": None},
    }
    r2 = m.save_append_only_snapshot(hdir, "2027-01-04", "0715", snap_0715_worse, twse_open=True)
    assert r2["written"] is False
    assert r2["superseded"] is False
    eff_after_worse = json.load(open(os.path.join(hdir, "2027-01-04.json"), encoding="utf-8"))
    assert eff_after_worse["score"] == 65
    assert eff_after_worse["effective_slot"] == "0537"

    # 07:15 驗證通過且所有欄位完整度與時效 >= 05:37 -> 可取代有效快照
    snap_0715_better = {
        "date": "2027-01-04", "score": 68, "validation_passed": True,
        "field_completeness": {"overnight": True, "chips": True, "night": True},
        "field_timestamps": {"overnight": "2027-01-04 07:12", "night": "2027-01-04 05:00"},
    }
    r3 = m.save_append_only_snapshot(hdir, "2027-01-04", "0715", snap_0715_better, twse_open=True)
    assert r3["written"] is True
    assert r3["superseded"] is True
    eff_after_better = json.load(open(os.path.join(hdir, "2027-01-04.json"), encoding="utf-8"))
    assert eff_after_better["score"] == 68
    assert eff_after_better["effective_slot"] == "0715"
    # 05:37 原始檔仍完整保留，未被覆寫
    assert os.path.exists(os.path.join(hdir, "raw", "2027-01-04_0537.json"))

    # 事後再次執行（例如盤中 manual）不可覆寫既有有效快照
    r4 = m.save_append_only_snapshot(hdir, "2027-01-04", "manual", {"date": "2027-01-04", "score": 10}, twse_open=True)
    assert r4["written"] is False
    assert json.load(open(os.path.join(hdir, "2027-01-04.json"), encoding="utf-8"))["score"] == 68


# 測試 13：兩市場新聞 3 則與 4 則的權重切換
def test_13_news_3_vs_4_weight_switch():
    # 台股
    ov = {"score": 70.0, "night_valid": True, "rollover_events": [], "missing_sub_items": [], "vix_missing": []}
    ch = {"score": 60.0, "divergence": "中性", "history_insufficient": False, "missing_sub_items": []}
    tc = {"score": 50.0, "pressure_warning": ""}
    gp = {"g": 0.5}

    tw3 = m.compute_tw_v3_total(ov, ch, tc, news_score=100.0, news_count=3, gap_res=gp, gap_half_width=0.4)
    assert tw3["news_sample_insufficient"] is True
    assert tw3["eff_weights"] == {"overnight": 0.471, "chips": 0.294, "technical": 0.235, "news": 0.0}

    tw4 = m.compute_tw_v3_total(ov, ch, tc, news_score=100.0, news_count=4, gap_res=gp, gap_half_width=0.4)
    assert tw4["news_sample_insufficient"] is False
    assert tw4["eff_weights"] == {"overnight": 0.40, "chips": 0.25, "technical": 0.20, "news": 0.15}

    # 美股科技
    pcts = {s: 1.0 for s in ("QQQ", "^SOX", "NVDA", *m.US_TECH_BASKET_SYMBOLS)}
    us3 = m.compute_us_tech_v3_model(pcts, 500, 490, 480, 470, 60, 5000, 4900, news_score=100.0, news_count=3, tnx_close=4.2, tnx_prev_close=4.2, tnx_5d_ago_close=4.2, vix_close=15.0)
    assert us3["news_sample_insufficient"] is True
    assert us3["eff_weights"] == {"market": 0.647, "technical": 0.353, "news": 0.0}

    us4 = m.compute_us_tech_v3_model(pcts, 500, 490, 480, 470, 60, 5000, 4900, news_score=100.0, news_count=4, tnx_close=4.2, tnx_prev_close=4.2, tnx_5d_ago_close=4.2, vix_close=15.0)
    assert us4["news_sample_insufficient"] is False
    assert us4["eff_weights"] == {"market": 0.55, "technical": 0.30, "news": 0.15}


# 測試 14：台股 VIX +5%、−5%、25 的加減分；美股 VIX 不影響方向分數
def test_14_vix_rules_tw_vs_us():
    # 台股 VIX +5% -> -min(15, (5-4)*1.1) = -1.1
    adj_p5, _ = m.tw_vix_adjustment(5.0, 18.0)
    assert adj_p5 == pytest.approx(-1.1, abs=1e-4)

    # 台股 VIX -5% -> +min(4, (5-4)*0.35) = +0.35
    adj_m5, _ = m.tw_vix_adjustment(-5.0, 18.0)
    assert adj_m5 == pytest.approx(0.35, abs=1e-4)

    # 台股 VIX 絕對值 25 -> 額外 -3.0
    adj_25, _ = m.tw_vix_adjustment(0.0, 25.0)
    assert adj_25 == pytest.approx(-3.0, abs=1e-4)

    # 美股 VIX：15 vs 35 方向總分必須完全一致，但信心度因 VIX >= 25 降一級
    pcts = {s: 1.5 for s in ("QQQ", "^SOX", "NVDA", *m.US_TECH_BASKET_SYMBOLS)}
    us_low_vix = m.compute_us_tech_v3_model(pcts, 500, 490, 480, 470, 60, 5000, 4900, 60.0, 5, 4.2, 4.2, 4.2, vix_close=15.0)
    us_high_vix = m.compute_us_tech_v3_model(pcts, 500, 490, 480, 470, 60, 5000, 4900, 60.0, 5, 4.2, 4.2, 4.2, vix_close=35.0)
    assert us_low_vix["raw_total_score"] == us_high_vix["raw_total_score"]
    assert us_low_vix["total_score"] == us_high_vix["total_score"]
    assert us_low_vix["confidence"] == "高"
    assert us_high_vix["confidence"] == "中"
    assert us_high_vix["vix"]["level"] == "極高風險"
