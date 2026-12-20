#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
台股盤前 × 美股科技 雙分頁多空推演儀表板生成腳本 (build_tw_outlook.py)

核心功能：
1. 自動檢查必要套件 (yfinance, pandas, requests)。
2. 平行抓取跨市場報價與近 3 個月技術指標 (MA5 / MA20 / MA60 / 14日 RSI)：
   - 美股、匯率、原油／黃金避險商品、美債殖利率、美元指數
   - 台股基準 (^TWII, 2330.TW, 0050.TW)
   - 美股科技領袖 (QQQ, NVDA, AVGO, TSM, AAPL, MSFT, GOOGL, AMZN, META, TSLA)
3. 台美傳導橋樑指標：
   - TSM ADR 換算台積電理論價、折溢價率 (%) 及單日溢價擴大／收斂變化
   - 台灣期交所 (TAIFEX) 台指期夜盤近月報價與期現貨價差
   - 美元兌台幣 (TWD=X) 與 20 日月線升貶位階
4. 新聞情緒與地緣政治雷達（6 組 Google News RSS，免 API Key）。
5. 盲區校正：
   - 趨勢偏多與「短線過熱溫度計 (RSI > 70 / > 75 與 MA20 乖離)」分離標示
   - 未來 14 天重大事件倒數雷達（台指期結算、美股四巫日、非農就業、龍頭財報、自訂 FOMC/CPI）
6. 歷史建冊：每次執行自動依日期寫入 outlook_history.json 與 outlook_history.csv，
   並在儀表板呈現「歷史分數 vs. 大盤走勢驗證圖」與明細表。
"""

import argparse
import calendar
import concurrent.futures
import csv
import email.utils
import html
import json
import math
import os
import pathlib
import re
import subprocess
import sys
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone


def ensure_packages() -> None:
    """自動檢查並安裝必要套件。"""
    required = ["pandas", "yfinance", "requests"]
    missing = []
    for pkg in required:
        try:
            __import__(pkg)
        except ImportError:
            missing.append(pkg)
    if missing:
        print(f"[環境檢查] 偵測到缺少套件：{', '.join(missing)}，正在嘗試自動安裝...")
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "--user", *missing]
        )
        print("[環境檢查] 套件安裝完成。")


ensure_packages()

import pandas as pd  # noqa: E402
import requests  # noqa: E402
import yfinance as yf  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_HTML = os.path.join(BASE_DIR, "tw_premarket_dashboard.html")
HISTORY_JSON = os.path.join(BASE_DIR, "outlook_history.json")
HISTORY_CSV = os.path.join(BASE_DIR, "outlook_history.csv")
EVENTS_JSON = os.path.join(BASE_DIR, "events_calendar.json")
TW_TZ = timezone(timedelta(hours=8))

# RSS 來源網址
RSS_FEEDS = {
    "zh": {
        "name": "中文財經焦點",
        "url": "https://news.google.com/rss/search?q=美股+費半+台積電+台股&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
        "limit": 10,
        "lang": "zh",
    },
    "en": {
        "name": "英文國際焦點",
        "url": "https://news.google.com/rss/search?q=US+stock+market+semiconductor+Fed&hl=en-US&gl=US&ceid=US:en",
        "limit": 10,
        "lang": "en",
    },
    "tech_zh": {
        "name": "中文美股科技與 AI 焦點",
        "url": "https://news.google.com/rss/search?q=輝達+OR+蘋果+OR+微軟+OR+AI晶片+OR+那斯達克+OR+美債殖利率&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
        "limit": 10,
        "lang": "zh",
    },
    "tech_en": {
        "name": "英文美股科技與 AI 焦點",
        "url": 'https://news.google.com/rss/search?q=(Nvidia+OR+Apple+OR+Microsoft+OR+"AI+chips"+OR+"Big+Tech"+OR+Broadcom)+(stock+OR+Nasdaq+OR+earnings+OR+semiconductor+OR+market)&hl=en-US&gl=US&ceid=US:en',
        "limit": 10,
        "lang": "en",
    },
    "geo_zh": {
        "name": "中文地緣政治與黑天鵝焦點",
        "url": "https://news.google.com/rss/search?q=台海+OR+中東+OR+戰爭+OR+關稅+OR+制裁+OR+油價+OR+地緣政治&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
        "limit": 8,
        "lang": "zh",
    },
    "geo_en": {
        "name": "英文地緣政治與黑天鵝焦點",
        "url": 'https://news.google.com/rss/search?q=geopolitics+OR+war+OR+sanctions+OR+tariffs+OR+"Taiwan+Strait"+OR+"Middle+East"+OR+"oil+prices"&hl=en-US&gl=US&ceid=US:en',
        "limit": 8,
        "lang": "en",
    },
}

US_MACRO_SPECS = [
    {"symbol": "TSM", "name": "台積電 ADR", "unit": "USD", "decimals": 2, "desc": "權值王領先指標"},
    {"symbol": "^SOX", "name": "費城半導體指數", "unit": "點", "decimals": 2, "desc": "全球半導體風向球"},
    {"symbol": "^IXIC", "name": "那斯達克指數", "unit": "點", "decimals": 2, "desc": "美國科技股指標"},
    {"symbol": "^GSPC", "name": "標普 500 指數", "unit": "點", "decimals": 2, "desc": "美股大盤基準"},
    {"symbol": "^VIX", "name": "VIX 恐慌指數", "unit": "點", "decimals": 2, "desc": "市場波動避險情緒"},
    {"symbol": "TWD=X", "name": "美元兌台幣匯率", "unit": "TWD", "decimals": 3, "desc": "升值利外資匯入"},
    {"symbol": "CL=F", "name": "WTI 原油期貨", "unit": "USD", "decimals": 2, "desc": "地緣衝突與通膨溫度計"},
    {"symbol": "GC=F", "name": "黃金期貨", "unit": "USD", "decimals": 2, "desc": "國際資金避險指標"},
]

TW_BENCHMARK_SPECS = [
    {"symbol": "^TWII", "name": "台灣加權指數", "unit": "點", "decimals": 2},
    {"symbol": "2330.TW", "name": "台積電", "unit": "元", "decimals": 2},
    {"symbol": "0050.TW", "name": "元大台灣50", "unit": "元", "decimals": 2},
]

TECH_MACRO_SPECS = [
    {"symbol": "QQQ", "name": "納斯達克 100 ETF", "unit": "USD", "decimals": 2, "desc": "美股科技股核心指標"},
    {"symbol": "^SOX", "name": "費城半導體指數", "unit": "點", "decimals": 2, "desc": "AI 與晶片產業晴雨表"},
    {"symbol": "^TNX", "name": "美 10 年債殖利率", "unit": "%", "decimals": 2, "desc": "走高壓抑科技股估值"},
    {"symbol": "DX-Y.NYB", "name": "美元指數 (DXY)", "unit": "點", "decimals": 2, "desc": "強美元壓抑跨國科技獲利"},
    {"symbol": "^VIX", "name": "VIX 恐慌指數", "unit": "點", "decimals": 2, "desc": "高於 25 屬波動警戒"},
    {"symbol": "CL=F", "name": "WTI 原油期貨", "unit": "USD", "decimals": 2, "desc": "通膨與地緣衝突風險"},
]

TECH_LEADER_SPECS = [
    {"symbol": "NVDA", "name": "輝達 Nvidia", "unit": "USD", "decimals": 2},
    {"symbol": "AVGO", "name": "博通 Broadcom", "unit": "USD", "decimals": 2},
    {"symbol": "TSM", "name": "台積電 ADR", "unit": "USD", "decimals": 2},
    {"symbol": "AAPL", "name": "蘋果 Apple", "unit": "USD", "decimals": 2},
    {"symbol": "MSFT", "name": "微軟 Microsoft", "unit": "USD", "decimals": 2},
    {"symbol": "GOOGL", "name": "Google Alphabet", "unit": "USD", "decimals": 2},
    {"symbol": "AMZN", "name": "亞馬遜 Amazon", "unit": "USD", "decimals": 2},
    {"symbol": "META", "name": "Meta Platforms", "unit": "USD", "decimals": 2},
    {"symbol": "TSLA", "name": "特斯拉 Tesla", "unit": "USD", "decimals": 2},
]

ZH_BULL_KEYWORDS = {
    "狂飆": 2.0, "飆漲": 2.0, "暴漲": 2.0, "大漲": 1.8, "強彈": 1.8, "大反彈": 1.8,
    "齊噴": 1.8, "創高": 1.8, "歷史新高": 2.0, "新高": 1.5, "反攻": 1.5, "反彈": 1.5,
    "勁揚": 1.5, "飆": 1.5, "漲逾": 1.5, "漲超": 1.5, "攻破": 1.5, "突破": 1.3,
    "收紅": 1.2, "走揚": 1.2, "走強": 1.2, "利多": 1.5, "降息": 1.5, "回神": 1.3,
    "領漲": 1.3, "買超": 1.3, "上調": 1.3, "調升": 1.3, "樂觀": 1.2, "受惠": 1.2,
    "優於預期": 1.5, "超預期": 1.5, "喜迎": 1.3, "看多": 1.5, "做多": 1.3, "加碼": 1.2,
    "止跌": 1.2, "擴大": 1.0, "成長": 1.0, "噴": 1.2, "翻紅": 1.2, "紅盤": 1.2,
    "結盟": 1.2, "大單": 1.5, "追單": 1.5, "量產": 1.2, "滿載": 1.3,
    "停火": 2.0, "停戰": 2.0, "和談": 1.8, "休戰": 1.8, "撤軍": 1.6,
    "緩解": 1.4, "降溫": 1.3, "鬆綁": 1.5, "豁免": 1.5, "達成協議": 1.8, "談判進展": 1.5,
}

ZH_BEAR_KEYWORDS = {
    "崩跌": 2.0, "暴跌": 2.0, "重挫": 2.0, "大跌": 1.8, "跳水": 1.8, "下殺": 1.8,
    "殺盤": 1.8, "血洗": 2.0, "跌停": 2.0, "股災": 2.0, "恐慌": 1.8, "跌逾": 1.5,
    "失守": 1.5, "跌破": 1.5, "收黑": 1.2, "走弱": 1.2, "走低": 1.2, "利空": 1.5,
    "升息": 1.5, "賣超": 1.3, "賣壓": 1.3, "下調": 1.3, "調降": 1.3, "悲觀": 1.2,
    "衝擊": 1.3, "衰退": 1.6, "通膨": 1.2, "關稅": 1.3, "制裁": 1.5, "禁令": 1.5,
    "警戒": 1.2, "避險": 1.0, "低於預期": 1.5, "不如預期": 1.5, "虧損": 1.4,
    "承壓": 1.2, "拉回": 1.0, "修正": 1.0, "看空": 1.5, "隱憂": 1.2, "翻黑": 1.2,
    "挫": 1.2, "摔": 1.3, "考驗": 0.8, "砍單": 1.8, "裁員": 1.3, "泡沫": 1.5,
    "戰爭": 2.0, "開戰": 2.2, "戰火": 1.8, "空襲": 2.0, "飛彈": 2.0, "導彈": 2.0,
    "軍演": 1.8, "圍台": 2.2, "台海危機": 2.2, "台海緊張": 1.8, "封鎖": 2.0,
    "開火": 2.0, "交火": 2.0, "衝突": 1.5, "報復": 1.6, "升級": 1.2,
    "貿易戰": 1.8, "晶片禁令": 2.0, "出口管制": 1.8, "紅海危機": 1.6, "荷姆茲": 1.8,
    "油價暴漲": 1.8, "油價飆": 1.6, "地緣政治": 1.0,
}

EN_BULL_KEYWORDS = {
    "record high": 2.0, "all-time high": 2.0, "rate cut": 1.6, "rate cuts": 1.6,
    "rally": 1.8, "rallies": 1.8, "surge": 1.8, "surges": 1.8, "soar": 1.8, "soars": 1.8,
    "jump": 1.5, "jumps": 1.5, "rebound": 1.5, "rebounds": 1.5, "climb": 1.4, "climbs": 1.4,
    "gain": 1.3, "gains": 1.3, "higher": 1.2, "bullish": 1.5, "bull": 1.2, "dovish": 1.5,
    "beat": 1.4, "beats": 1.4, "optimism": 1.3, "optimistic": 1.3, "boost": 1.3, "boosts": 1.3,
    "outperform": 1.4, "upgrade": 1.4, "upgrades": 1.4, "strong": 1.1, "growth": 1.0,
    "advance": 1.2, "advances": 1.2, "rise": 1.2, "rises": 1.2, "rising": 1.2,
    "upbeat": 1.3, "leads": 1.0, "easing": 1.2, "relief": 1.2, "boom": 1.4, "breakout": 1.5,
    "ceasefire": 2.0, "truce": 2.0, "peace talks": 1.8, "de-escalation": 1.8,
    "de-escalate": 1.8, "tariff relief": 1.8, "exemption": 1.5, "exempt": 1.4,
    "deal reached": 1.8, "agreement": 1.2,
}

EN_BEAR_KEYWORDS = {
    "rate hike": 1.6, "rate hikes": 1.6, "sell-off": 1.8, "selloff": 1.8,
    "plunge": 2.0, "plunges": 2.0, "crash": 2.0, "tumble": 1.8, "tumbles": 1.8,
    "slump": 1.8, "slumps": 1.8, "drop": 1.5, "drops": 1.5, "fall": 1.4, "falls": 1.4,
    "falling": 1.4, "sink": 1.5, "sinks": 1.5, "slide": 1.4, "slides": 1.4,
    "decline": 1.3, "declines": 1.3, "lower": 1.2, "bearish": 1.5, "bear": 1.2,
    "hawkish": 1.5, "miss": 1.4, "misses": 1.4, "tariff": 1.4, "tariffs": 1.4,
    "inflation": 1.2, "downgrade": 1.5, "downgrades": 1.5, "fear": 1.4, "fears": 1.4,
    "recession": 1.8, "warning": 1.3, "warn": 1.2, "loss": 1.3, "losses": 1.3,
    "pressure": 1.2, "retreat": 1.2, "retreats": 1.2, "volatility": 1.0,
    "concern": 1.1, "concerns": 1.1, "ban": 1.4, "crackdown": 1.5, "sluggish": 1.3,
    "shadow": 0.9, "risk": 0.9, "risks": 0.9, "bubble": 1.4, "antitrust": 1.4, "layoffs": 1.3,
    "war": 2.0, "airstrike": 2.0, "airstrikes": 2.0, "missile": 2.0, "missiles": 2.0,
    "invasion": 2.2, "escalation": 1.8, "escalates": 1.8, "sanction": 1.6, "sanctions": 1.6,
    "blockade": 2.0, "retaliation": 1.8, "retaliate": 1.8, "military drill": 1.8,
    "military drills": 1.8, "export control": 1.8, "export controls": 1.8,
    "trade war": 1.8, "conflict": 1.5, "tensions": 1.4, "tension": 1.4,
    "attack": 1.6, "attacks": 1.6, "crisis": 1.6, "oil surge": 1.8, "oil spikes": 1.8,
}

HIGH_RISK_GEO_ZH = ("開戰", "空襲", "飛彈", "導彈", "軍演", "圍台", "台海危機", "封鎖", "開火", "交火", "荷姆茲", "晶片禁令")
HIGH_RISK_GEO_EN = ("airstrike", "airstrikes", "missile", "missiles", "invasion", "blockade", "military drill", "military drills", "export controls", "retaliation")


def clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def format_pct(val: float) -> str:
    sign = "+" if val > 0 else ""
    return f"{sign}{val:.2f}%"


def compute_rsi_14(close_series: pd.Series) -> pd.Series:
    delta = close_series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, float("nan"))
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.where(~((avg_loss == 0) & (avg_gain > 0)), 100.0)


def fetch_symbol_history(symbol: str, calc_indicators: bool = False) -> dict:
    tk = yf.Ticker(symbol)
    period = "6mo" if calc_indicators else "2mo"
    df = tk.history(period=period, interval="1d", auto_adjust=False)

    if df is None or df.empty:
        raise RuntimeError(f"無法從 yfinance 取得 {symbol} 的日線歷史資料")

    df = df[["Close"]].dropna(subset=["Close"]).copy()
    df["DateStr"] = [str(idx)[:10] for idx in df.index]
    df = df.groupby("DateStr", as_index=True)["Close"].last().sort_index()

    try:
        intraday = tk.history(period="5d", interval="5m", auto_adjust=False)
        if intraday is None or intraday.empty:
            intraday = tk.history(period="5d", interval="1h", auto_adjust=False)
        if intraday is not None and not intraday.empty:
            intraday = intraday.dropna(subset=["Close"])
            if not intraday.empty:
                latest_intra_date = str(intraday.index[-1])[:10]
                latest_intra_close = float(intraday["Close"].iloc[-1])

                md = getattr(tk, "history_metadata", None) or {}
                rmp = md.get("regularMarketPrice")
                if rmp is not None and not math.isnan(float(rmp)):
                    if abs(float(rmp) - latest_intra_close) / max(latest_intra_close, 1e-6) < 0.03:
                        latest_intra_close = float(rmp)

                last_daily_date = df.index[-1]
                if latest_intra_date > last_daily_date:
                    df.loc[latest_intra_date] = latest_intra_close
                    df = df.sort_index()
    except Exception:
        pass

    if len(df) < 2:
        raise RuntimeError(f"{symbol} 有效交易日資料不足 2 筆")

    latest_date = df.index[-1]
    latest_close = float(df.iloc[-1])
    prev_close = float(df.iloc[-2])
    change = latest_close - prev_close
    pct_change = (change / prev_close) * 100.0 if prev_close != 0 else 0.0

    # 所有標的都順便計算 MA20 供月線位階判斷
    ma20_series = df.rolling(window=20).mean()
    ma20_latest = None if pd.isna(ma20_series.iloc[-1]) else round(float(ma20_series.iloc[-1]), 3)

    result = {
        "symbol": symbol,
        "date": latest_date,
        "close": latest_close,
        "prev_close": prev_close,
        "change": change,
        "pct_change": pct_change,
        "ma20": ma20_latest,
    }

    if calc_indicators:
        ind_df = pd.DataFrame({"Close": df})
        ind_df["MA5"] = ind_df["Close"].rolling(window=5).mean()
        ind_df["MA20"] = ind_df["Close"].rolling(window=20).mean()
        ind_df["MA60"] = ind_df["Close"].rolling(window=60).mean()
        ind_df["RSI14"] = compute_rsi_14(ind_df["Close"])

        cutoff_dt = (datetime.strptime(latest_date, "%Y-%m-%d") - timedelta(days=92)).strftime("%Y-%m-%d")
        recent_df = ind_df[ind_df.index >= cutoff_dt].copy()
        if len(recent_df) < 20:
            recent_df = ind_df.tail(65).copy()

        def safe_val(v):
            return None if pd.isna(v) else round(float(v), 2)

        latest_row = ind_df.iloc[-1]
        result["ma5"] = safe_val(latest_row["MA5"])
        result["ma20"] = safe_val(latest_row["MA20"])
        result["ma60"] = safe_val(latest_row["MA60"])
        result["rsi14"] = safe_val(latest_row["RSI14"])
        result["bias20"] = (
            round(((latest_close / float(latest_row["MA20"])) - 1.0) * 100.0, 2)
            if not pd.isna(latest_row["MA20"]) and float(latest_row["MA20"]) > 0
            else None
        )
        result["history"] = [
            {
                "date": dt,
                "close": round(float(row["Close"]), 2),
                "ma5": safe_val(row["MA5"]),
                "ma20": safe_val(row["MA20"]),
                "ma60": safe_val(row["MA60"]),
                "rsi14": safe_val(row["RSI14"]),
            }
            for dt, row in recent_df.iterrows()
        ]

    return result


def fetch_taifex_txf_night() -> dict:
    """抓取台灣期交所 (TAIFEX) 台指期夜盤（近月合約）最新成交點位與漲跌幅，失敗時優雅降級。"""
    url = "https://mis.taifex.com.tw/futures/api/getQuoteList"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Content-Type": "application/json;charset=UTF-8",
    }
    # 先查夜盤 (MarketType='1')，若無成交價則查日盤 (MarketType='0')
    for market_type, session_label in (("1", "台指期夜盤（盤後）"), ("0", "台指期近月（日盤）")):
        try:
            resp = requests.post(
                url,
                json={
                    "MarketType": market_type,
                    "SymbolType": "F",
                    "KindID": "1",
                    "CID": "TXF",
                    "ExpireMonth": "",
                    "RowSize": "全部",
                    "PageNo": "",
                    "SortColumn": "",
                    "AscDesc": "A",
                },
                headers=headers,
                timeout=8,
            )
            resp.raise_for_status()
            quotes = resp.json().get("RtData", {}).get("QuoteList", [])
            for q in quotes:
                sym_id = q.get("SymbolID", "")
                last_str = str(q.get("CLastPrice", "")).strip()
                # 排除現貨指數 (TXF-P) 與跨月價差 (含 '/')
                if sym_id.startswith("TXF") and not sym_id.endswith("-P") and "/" not in sym_id and last_str:
                    close_val = float(last_str)
                    diff_val = float(str(q.get("CDiff", "0")).strip() or "0")
                    pct_val = float(str(q.get("CDiffRate", "0")).strip() or "0")
                    if close_val > 0:
                        return {
                            "available": True,
                            "symbol": sym_id,
                            "session": session_label,
                            "close": close_val,
                            "change": diff_val,
                            "pct_change": pct_val,
                            "time": q.get("CTime", ""),
                        }
        except Exception:
            continue

    return {
        "available": False,
        "symbol": "TXF",
        "session": "台指期夜盤",
        "close": None,
        "change": 0.0,
        "pct_change": 0.0,
        "time": "",
    }


def compute_bridge_metrics(market_data: dict, txf_data: dict) -> dict:
    """計算台美傳導橋樑指標：TSM ADR 折溢價率、台指期夜盤價差、台幣月線位階。"""
    tsm = market_data["TSM"]
    twd = market_data["TWD=X"]
    tsmc_tw = market_data["2330.TW"]
    twii = market_data["^TWII"]

    # 1 股 TSM ADR = 5 股台積電普通股
    adr_implied_twd = (tsm["close"] * twd["close"]) / 5.0
    adr_premium_pct = ((adr_implied_twd / tsmc_tw["close"]) - 1.0) * 100.0

    prev_adr_implied = (tsm["prev_close"] * twd["prev_close"]) / 5.0
    prev_adr_premium_pct = ((prev_adr_implied / tsmc_tw["prev_close"]) - 1.0) * 100.0
    premium_delta = adr_premium_pct - prev_adr_premium_pct

    # 台指期夜盤期現貨價差
    txf_spread = None
    txf_spread_pct = None
    if txf_data["available"] and txf_data["close"] is not None:
        txf_spread = txf_data["close"] - twii["close"]
        txf_spread_pct = (txf_spread / twii["close"]) * 100.0

    # 台幣對 MA20 月線位階
    twd_ma20 = twd.get("ma20")
    if twd_ma20 is not None:
        twd_vs_ma20 = twd["close"] - twd_ma20
        twd_regime = "高於月線（台幣偏貶，留意匯出）" if twd_vs_ma20 > 0 else "低於月線（台幣偏升，利外資匯入）"
    else:
        twd_vs_ma20 = None
        twd_regime = "匯率資料累積中"

    return {
        "adr_implied_twd": round(adr_implied_twd, 2),
        "adr_premium_pct": round(adr_premium_pct, 2),
        "premium_delta": round(premium_delta, 2),
        "txf": txf_data,
        "txf_spread": round(txf_spread, 2) if txf_spread is not None else None,
        "txf_spread_pct": round(txf_spread_pct, 2) if txf_spread_pct is not None else None,
        "twd_ma20": twd_ma20,
        "twd_regime": twd_regime,
    }


def evaluate_overheat(market_data: dict, symbols: list) -> dict:
    """獨立評估短線過熱溫度（RSI > 70 / > 75 與 MA20 正乖離過大），與多空趨勢分離標示。"""
    rsi75_list = []
    rsi70_list = []
    bias_high_list = []

    for sym in symbols:
        d = market_data[sym]
        rsi = d.get("rsi14")
        bias20 = d.get("bias20")
        if rsi is not None:
            if rsi >= 75:
                rsi75_list.append(f"{sym}({rsi:.0f})")
            elif rsi >= 70:
                rsi70_list.append(f"{sym}({rsi:.0f})")
        if bias20 is not None and bias20 >= 8.0:
            bias_high_list.append(f"{sym}(+{bias20:.1f}%)")

    hot_count = len(rsi75_list) + len(rsi70_list)
    if len(rsi75_list) >= 2 or (len(rsi75_list) >= 1 and len(bias_high_list) >= 2):
        level_key = "hot"
        level_label = f"高檔過熱警戒（RSI≥75：{len(rsi75_list)} 檔）"
    elif hot_count >= 2 or len(rsi75_list) >= 1 or len(bias_high_list) >= 2:
        level_key = "warm"
        reasons = []
        if hot_count > 0:
            reasons.append(f"RSI≥70：{hot_count} 檔")
        if bias_high_list:
            reasons.append(f"MA20 乖離≥8%：{len(bias_high_list)} 檔")
        level_label = f"短線偏熱留意乖離（{'、'.join(reasons)}）"
    else:
        level_key = "calm"
        level_label = "溫度健康（無明顯追高過熱）"

    return {
        "level_key": level_key,
        "level_label": level_label,
        "rsi75_count": len(rsi75_list),
        "rsi70_count": hot_count,
        "rsi75_list": rsi75_list,
        "rsi70_list": rsi70_list,
        "bias_high_list": bias_high_list,
    }


def nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """回傳指定年月第 n 個星期幾（Monday=0 ... Sunday=6）。"""
    cal = calendar.monthcalendar(year, month)
    days = [week[weekday] for week in cal if week[weekday] != 0]
    return date(year, month, days[n - 1])


def collect_upcoming_events(today_tw: date) -> list:
    """彙整未來重大財經與市場事件（規則自動計算 + yfinance 龍頭財報日 + events_calendar.json）。"""
    events = []

    # 1. 規則自動計算：未來 2 個月內的台指期月結算、美股四巫日、美國非農就業
    for offset_m in range(0, 3):
        y = today_tw.year + (today_tw.month - 1 + offset_m) // 12
        m = (today_tw.month - 1 + offset_m) % 12 + 1

        tw_settle = nth_weekday_of_month(y, m, calendar.WEDNESDAY, 3)
        events.append({"date": tw_settle, "title": "台指期貨／選擇權月結算日", "category": "期權", "impact": "high"})

        us_nfp = nth_weekday_of_month(y, m, calendar.FRIDAY, 1)
        events.append({"date": us_nfp, "title": "美國非農就業報告 (NFP) 公布", "category": "總經", "impact": "high"})

        if m in (3, 6, 9, 12):
            quad = nth_weekday_of_month(y, m, calendar.FRIDAY, 3)
            events.append({"date": quad, "title": "美股四巫日（期貨與選擇權季度結算）", "category": "美股", "impact": "high"})

    # 2. 讀取自訂 events_calendar.json (FOMC / CPI 等)
    if os.path.exists(EVENTS_JSON):
        try:
            with open(EVENTS_JSON, "r", encoding="utf-8") as f:
                custom = json.load(f)
            for item in custom:
                dt = datetime.strptime(item["date"], "%Y-%m-%d").date()
                events.append(
                    {
                        "date": dt,
                        "title": item["title"],
                        "category": item.get("category", "總經"),
                        "impact": item.get("impact", "high"),
                    }
                )
        except Exception:
            pass

    # 3. 透過 yfinance 自動抓取核心權值龍頭下次財報日
    earnings_targets = [("TSM", "台積電 (TSM) 財報法說"), ("NVDA", "輝達 (NVDA) 財報"), ("AAPL", "蘋果 (AAPL) 財報"), ("MSFT", "微軟 (MSFT) 財報")]
    for sym, label in earnings_targets:
        try:
            cal = yf.Ticker(sym).calendar
            if isinstance(cal, dict) and cal.get("Earnings Date"):
                ed = cal["Earnings Date"][0]
                if isinstance(ed, datetime):
                    ed = ed.date()
                if isinstance(ed, date):
                    events.append({"date": ed, "title": label, "category": "財報", "impact": "high"})
        except Exception:
            pass

    # 過濾只保留今天（含）起未來 45 天內的事件並依日期排序去重
    unique = {}
    for ev in events:
        days_left = (ev["date"] - today_tw).days
        if 0 <= days_left <= 45:
            key = (ev["date"].isoformat(), ev["title"])
            unique[key] = {
                "date": ev["date"].isoformat(),
                "days_left": days_left,
                "title": ev["title"],
                "category": ev["category"],
                "impact": ev["impact"],
            }

    sorted_events = sorted(unique.values(), key=lambda x: (x["days_left"], x["title"]))
    # 優先回傳未來 14 天內事件；若 14 天內不足 3 筆，補齊至最多 5 筆近期預告
    within_14 = [e for e in sorted_events if e["days_left"] <= 14]
    return within_14 if len(within_14) >= 3 else sorted_events[:5]


def update_history_log(
    today_str: str,
    updated_at: str,
    tw_model: dict,
    tech_model: dict,
    market_data: dict,
    bridge: dict,
    tw_overheat: dict,
    tech_overheat: dict,
) -> list:
    """將當日推演快照附加／更新至 outlook_history.json 與 outlook_history.csv。"""
    records = []
    if os.path.exists(HISTORY_JSON):
        try:
            with open(HISTORY_JSON, "r", encoding="utf-8") as f:
                records = json.load(f)
        except Exception:
            records = []

    new_row = {
        "date": today_str,
        "updated_at": updated_at,
        "tw_score": tw_model["composite_score"],
        "tw_signal": tw_model["signal_label"],
        "tech_score": tech_model["composite_score"],
        "tech_signal": tech_model["signal_label"],
        "twii_close": round(market_data["^TWII"]["close"], 2),
        "qqq_close": round(market_data["QQQ"]["close"], 2),
        "tsm_adr_premium_pct": bridge["adr_premium_pct"],
        "txf_night_close": bridge["txf"]["close"] if bridge["txf"]["available"] else None,
        "tnx_close": round(market_data["^TNX"]["close"], 2),
        "vix_close": round(market_data["^VIX"]["close"], 2),
        "geo_penalty": tw_model["geo_penalty"],
        "tw_overheat_cnt": tw_overheat["rsi70_count"],
        "tech_overheat_cnt": tech_overheat["rsi70_count"],
    }

    by_date = {r["date"]: r for r in records if isinstance(r, dict) and r.get("date")}
    by_date[today_str] = new_row
    sorted_records = [by_date[d] for d in sorted(by_date.keys())]

    with open(HISTORY_JSON, "w", encoding="utf-8") as f:
        json.dump(sorted_records, f, ensure_ascii=False, indent=2)

    fieldnames = list(new_row.keys())
    with open(HISTORY_CSV, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(sorted_records)

    return sorted_records


def score_news_title(title: str, lang: str) -> dict:
    bull_hits, bear_hits, high_geo_hits = [], [], []
    bull_score, bear_score = 0.0, 0.0

    if lang == "zh":
        for kw, weight in ZH_BULL_KEYWORDS.items():
            if kw in title:
                bull_hits.append(kw)
                bull_score += weight
        for kw, weight in ZH_BEAR_KEYWORDS.items():
            if kw in title:
                bear_hits.append(kw)
                bear_score += weight
        for kw in HIGH_RISK_GEO_ZH:
            if kw in title:
                high_geo_hits.append(kw)
    else:
        lower_title = title.lower()
        for kw, weight in EN_BULL_KEYWORDS.items():
            if re.search(r"\b" + re.escape(kw) + r"\b", lower_title):
                bull_hits.append(kw)
                bull_score += weight
        for kw, weight in EN_BEAR_KEYWORDS.items():
            if re.search(r"\b" + re.escape(kw) + r"\b", lower_title):
                bear_hits.append(kw)
                bear_score += weight
        for kw in HIGH_RISK_GEO_EN:
            if re.search(r"\b" + re.escape(kw) + r"\b", lower_title):
                high_geo_hits.append(kw)

    net = round(bull_score - bear_score, 2)
    label = "利多" if net > 0.2 else ("利空" if net < -0.2 else "中性")
    return {"label": label, "net_score": net, "bull_hits": bull_hits, "bear_hits": bear_hits, "high_geo_hits": high_geo_hits}


def fetch_google_news_rss(url: str, lang: str, limit: int = 10) -> list:
    parsed = urllib.parse.urlsplit(url)
    safe_url = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.quote(parsed.query, safe="=&+"), parsed.fragment)
    )
    req = urllib.request.Request(
        safe_url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        xml_bytes = resp.read()

    root = ET.fromstring(xml_bytes)
    items, seen_titles = [], set()

    for elem in root.findall("./channel/item"):
        raw_title = (elem.findtext("title") or "").strip()
        link = (elem.findtext("link") or "").strip()
        pub_raw = (elem.findtext("pubDate") or "").strip()
        source_elem = elem.find("source")
        source = (source_elem.text or "").strip() if source_elem is not None else ""
        if not raw_title or not link:
            continue

        clean_title = raw_title[: -(len(source) + 3)].strip() if (source and raw_title.endswith(f" - {source}")) else raw_title
        norm_key = clean_title.lower()
        if norm_key in seen_titles:
            continue
        seen_titles.add(norm_key)

        pub_ts, pub_tw_str = 0.0, "未知時間"
        if pub_raw:
            try:
                dt = email.utils.parsedate_to_datetime(pub_raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                dt_tw = dt.astimezone(TW_TZ)
                pub_ts = dt_tw.timestamp()
                pub_tw_str = dt_tw.strftime("%Y-%m-%d %H:%M")
            except Exception:
                pub_tw_str = pub_raw

        sentiment = score_news_title(clean_title, lang)
        items.append({
            "title": clean_title,
            "source": source or ("財經媒體" if lang == "zh" else "Global Media"),
            "link": link,
            "pub_time": pub_tw_str,
            "pub_ts": pub_ts,
            "lang": lang,
            **sentiment,
        })

    items.sort(key=lambda x: x["pub_ts"], reverse=True)
    return items[:limit]


def calc_news_sentiment_score(news_list: list) -> float:
    if not news_list:
        return 50.0
    capped_sum = sum(clamp(n["net_score"], -3.0, 3.0) for n in news_list)
    return round(50.0 + clamp(capped_sum / (len(news_list) * 1.4), -1.0, 1.0) * 50.0, 1)


def stats_of_news(lst: list) -> dict:
    return {
        "total": len(lst),
        "bull": sum(1 for n in lst if n["label"] == "利多"),
        "bear": sum(1 for n in lst if n["label"] == "利空"),
        "neutral": sum(1 for n in lst if n["label"] == "中性"),
    }


def classify_signal(score: int) -> tuple:
    if score >= 60:
        return ("bull", "【偏多看待】", "綠色燈號")
    if score >= 40:
        return ("neutral", "【中性震盪】", "黃色燈號")
    return ("bear", "【偏空警戒】", "紅色燈號")


def evaluate_geo_risk(market_data: dict, geo_news: list) -> dict:
    oil_pct = market_data["CL=F"]["pct_change"]
    gold_pct = market_data["GC=F"]["pct_change"]
    geo_bear_count = sum(1 for n in geo_news if n["label"] == "利空")
    geo_high_alerts = [n for n in geo_news if n["high_geo_hits"]]

    if len(geo_high_alerts) >= 3 or (len(geo_high_alerts) >= 2 and (oil_pct >= 3.0 or gold_pct >= 1.5)):
        level_key, level_label, penalty = "high", "高度警戒（黑天鵝預警）", -6.0
    elif len(geo_high_alerts) >= 1 or geo_bear_count >= 6 or oil_pct >= 4.0 or gold_pct >= 2.0:
        level_key, level_label, penalty = "medium", "中度警戒（留意地緣波動）", -2.5
    else:
        level_key, level_label, penalty = "low", "低風險（相對平穩）", 0.0

    return {
        "geo_level_key": level_key,
        "geo_level_label": level_label,
        "geo_penalty": penalty,
        "geo_high_alert_count": len(geo_high_alerts),
        "geo_top_alert": geo_high_alerts[0]["title"] if geo_high_alerts else "",
        "geo_news_score": calc_news_sentiment_score(geo_news),
        "geo_stats": stats_of_news(geo_news),
    }


def compute_tw_model(market_data: dict, zh_news: list, en_news: list, geo_info: dict) -> dict:
    weights = {"TSM": 0.35, "^SOX": 0.30, "^IXIC": 0.20, "^GSPC": 0.15}
    weighted_sub = sum((50.0 + clamp(market_data[s]["pct_change"] / 3.5, -1.0, 1.0) * 50.0) * w for s, w in weights.items())

    vix_pct, vix_close = market_data["^VIX"]["pct_change"], market_data["^VIX"]["close"]
    vix_adj = (-min(20.0, (vix_pct - 4.0) * 1.2) if vix_pct >= 5.0 else (min(5.0, (abs(vix_pct) - 4.0) * 0.4) if vix_pct <= -5.0 else 0.0))
    if vix_close >= 25.0:
        vix_adj -= 3.0

    twd_pct = market_data["TWD=X"]["pct_change"]
    fx_adj = -2.0 if twd_pct >= 0.4 else (2.0 if twd_pct <= -0.4 else 0.0)

    oil_pct, gold_pct = market_data["CL=F"]["pct_change"], market_data["GC=F"]["pct_change"]
    commodity_adj = (-min(5.0, (oil_pct - 3.0) * 0.8) if oil_pct >= 4.0 else 0.0) + (-min(3.0, (gold_pct - 1.5) * 0.8) if gold_pct >= 2.0 else 0.0)

    us_score = round(clamp(weighted_sub + vix_adj + fx_adj + commodity_adj, 0.0, 100.0), 1)
    fin_news = zh_news + en_news
    fin_score = calc_news_sentiment_score(fin_news)
    news_score = round(fin_score * 0.75 + geo_info["geo_news_score"] * 0.25, 1)

    composite = int(round(clamp(us_score * 0.60 + news_score * 0.40 + geo_info["geo_penalty"], 0.0, 100.0)))
    sig_key, sig_label, sig_color = classify_signal(composite)

    return {
        "composite_score": composite,
        "market_score": us_score,
        "news_score": news_score,
        "fin_news_score": fin_score,
        "signal_key": sig_key,
        "signal_label": sig_label,
        "signal_color_name": sig_color,
        "fin_stats": stats_of_news(fin_news),
        **geo_info,
    }


def compute_us_tech_model(market_data: dict, tech_zh: list, tech_en: list, geo_info: dict) -> dict:
    other_syms = ["AVGO", "TSM", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA"]
    other_avg_pct = sum(market_data[s]["pct_change"] for s in other_syms) / len(other_syms)

    def pct_to_sub(pct: float, scale: float = 3.5) -> float:
        return 50.0 + clamp(pct / scale, -1.0, 1.0) * 50.0

    tech_raw = (
        pct_to_sub(market_data["QQQ"]["pct_change"], 3.0) * 0.25
        + pct_to_sub(market_data["^SOX"]["pct_change"], 3.8) * 0.25
        + pct_to_sub(market_data["NVDA"]["pct_change"], 4.5) * 0.20
        + pct_to_sub(other_avg_pct, 3.0) * 0.30
    )

    tnx_close, tnx_pct = market_data["^TNX"]["close"], market_data["^TNX"]["pct_change"]
    tnx_adj = (-min(8.0, (tnx_pct - 1.5) * 2.0) if tnx_pct >= 2.0 else (min(4.0, (abs(tnx_pct) - 1.5) * 1.2) if tnx_pct <= -2.0 else 0.0))
    if tnx_close >= 4.5:
        tnx_adj -= 3.0

    vix_pct, vix_close = market_data["^VIX"]["pct_change"], market_data["^VIX"]["close"]
    vix_adj = (-min(15.0, (vix_pct - 4.0) * 1.0) if vix_pct >= 5.0 else (min(4.0, (abs(vix_pct) - 4.0) * 0.35) if vix_pct <= -5.0 else 0.0))
    if vix_close >= 25.0:
        vix_adj -= 2.5

    dxy_pct = market_data["DX-Y.NYB"]["pct_change"]
    dxy_adj = -2.5 if dxy_pct >= 0.7 else (2.0 if dxy_pct <= -0.7 else 0.0)

    tech_market_score = round(clamp(tech_raw + tnx_adj + vix_adj + dxy_adj, 0.0, 100.0), 1)
    tech_news = tech_zh + tech_en
    tech_news_only = calc_news_sentiment_score(tech_news)
    news_score = round(tech_news_only * 0.75 + geo_info["geo_news_score"] * 0.25, 1)

    composite = int(round(clamp(tech_market_score * 0.60 + news_score * 0.40 + geo_info["geo_penalty"], 0.0, 100.0)))
    sig_key, sig_label, sig_color = classify_signal(composite)

    return {
        "composite_score": composite,
        "market_score": tech_market_score,
        "news_score": news_score,
        "tech_news_score": tech_news_only,
        "signal_key": sig_key,
        "signal_label": sig_label,
        "signal_color_name": sig_color,
        "tech_stats": stats_of_news(tech_news),
        **geo_info,
    }


def build_ma_support_resistance_text(item: dict, name: str, unit: str) -> str:
    c = item["close"]
    ma_pairs = [("5 日線 (MA5)", item["ma5"]), ("20 日月線 (MA20)", item["ma20"]), ("60 日季線 (MA60)", item["ma60"])]
    supports = sorted([(n, v) for n, v in ma_pairs if v is not None and v <= c], key=lambda x: x[1], reverse=True)
    resistances = sorted([(n, v) for n, v in ma_pairs if v is not None and v > c], key=lambda x: x[1])
    sup_str = "、".join([f"{n} {v:,.2f}" for n, v in supports]) if supports else "位於主要均線下方，先看前波低點支撐"
    res_str = "、".join([f"{n} {v:,.2f}" for n, v in resistances]) if resistances else "已站上全均線，留意前高獲利了結賣壓"
    rsi_v = item["rsi14"]
    rsi_desc = f"14 日 RSI 為 {rsi_v:.1f}" if rsi_v is not None else "RSI 計算中"
    return f"{name}收 {c:,.2f} {unit}（{format_pct(item['pct_change'])}），支撐：{sup_str}；壓力：{res_str}；{rsi_desc}。"


def generate_tw_bullets(market_data: dict, zh_news: list, en_news: list, geo_news: list, model: dict, bridge: dict, overheat: dict) -> list:
    tsm, sox, ixic, gspc = market_data["TSM"], market_data["^SOX"], market_data["^IXIC"], market_data["^GSPC"]
    vix, twd = market_data["^VIX"], market_data["TWD=X"]

    txf_str = (
        f"台指期夜盤（{bridge['txf']['symbol']}）報 {bridge['txf']['close']:,.0f} 點（{format_pct(bridge['txf']['pct_change'])}，較加權現貨價差 {bridge['txf_spread']:+,.0f} 點）。"
        if bridge["txf"]["available"]
        else "台指期夜盤暫無即時成交回傳，開盤跳空幅度以 TSM ADR 與美股走勢為主。"
    )
    prem_dir = "擴大" if bridge["premium_delta"] > 0 else ("收斂" if bridge["premium_delta"] < 0 else "持平")
    bullets = [
        {
            "title": "昨夜美股與台美橋樑傳導",
            "text": (
                f"TSM ADR 收 {tsm['close']:.2f} 美元（{format_pct(tsm['pct_change'])}），換算台積電理論價 {bridge['adr_implied_twd']:,.1f} 元，"
                f"溢價率 {bridge['adr_premium_pct']:+.2f}%（較前日{prem_dir} {abs(bridge['premium_delta']):.2f} 個百分點）；"
                f"費半 {format_pct(sox['pct_change'])}、那指 {format_pct(ixic['pct_change'])}、標普 {format_pct(gspc['pct_change'])}。{txf_str}"
                f"美元兌台幣報 {twd['close']:.3f}（{bridge['twd_regime']}），^VIX 收 {vix['close']:.2f}（{format_pct(vix['pct_change'])}）。"
            ),
        },
        {
            "title": "財經新聞與地緣政治雷達",
            "text": (
                f"財經新聞 20 則中 [利多] {model['fin_stats']['bull']} 則、[利空] {model['fin_stats']['bear']} 則（{model['fin_news_score']:.1f} 分）；"
                f"地緣政治評級【{model['geo_level_label']}】（原油 {format_pct(market_data['CL=F']['pct_change'])}、黃金 {format_pct(market_data['GC=F']['pct_change'])}）。"
            ),
        },
        {
            "title": "加權指數均線位階與短線過熱溫度",
            "text": (
                f"{build_ma_support_resistance_text(market_data['^TWII'], '台灣加權指數（^TWII）', '點')} "
                f"短線過熱檢測：【{overheat['level_label']}】。"
            ),
        },
        {
            "title": "風險提示與免責聲明",
            "text": (
                f"今日台股盤前指數 {model['composite_score']} 分 {model['signal_label']}（美股先行 {model['market_score']:.1f} × 60% ＋ 綜合新聞 {model['news_score']:.1f} × 40%）。"
                "以上僅供量化指標與市場情緒參考，非投資建議或獲利保證。"
            ),
        },
    ]
    return bullets


def generate_us_tech_bullets(market_data: dict, tech_zh: list, tech_en: list, model: dict, overheat: dict) -> list:
    qqq, sox, tnx, dxy, vix = market_data["QQQ"], market_data["^SOX"], market_data["^TNX"], market_data["DX-Y.NYB"], market_data["^VIX"]
    ranked = sorted([(s["symbol"], s["name"], market_data[s["symbol"]]["pct_change"]) for s in TECH_LEADER_SPECS], key=lambda x: x[2], reverse=True)
    top2 = "、".join([f"{n}({s}) {format_pct(p)}" for s, n, p in ranked[:2]])
    bot2 = "、".join([f"{n}({s}) {format_pct(p)}" for s, n, p in ranked[-2:]])

    return [
        {
            "title": "美股科技大盤與利率估值",
            "text": (
                f"QQQ 收 {qqq['close']:.2f} 美元（{format_pct(qqq['pct_change'])}）、^SOX {format_pct(sox['pct_change'])}；"
                f"美 10 年債殖利率 ^TNX 報 {tnx['close']:.2f}%（{format_pct(tnx['pct_change'])}）、美元指數 {dxy['close']:.2f}、^VIX {vix['close']:.2f}。"
            ),
        },
        {
            "title": "科技七巨頭與 AI 晶片強弱排行",
            "text": f"9 檔核心權值股中領漲代表：{top2}；相對偏弱代表：{bot2}。短線過熱檢測：【{overheat['level_label']}】。",
        },
        {
            "title": "QQQ 技術位階與 AI 科技新聞",
            "text": (
                f"{build_ma_support_resistance_text(qqq, 'QQQ', '美元')} "
                f"AI 科技新聞 [利多] {model['tech_stats']['bull']} 則、[利空] {model['tech_stats']['bear']} 則（{model['tech_news_score']:.1f} 分），地緣雷達【{model['geo_level_label']}】。"
            ),
        },
        {
            "title": "風險提示與免責聲明",
            "text": (
                f"今日美股科技指數 {model['composite_score']} 分 {model['signal_label']}（科技盤勢 {model['market_score']:.1f} × 60% ＋ 科技與地緣新聞 {model['news_score']:.1f} × 40%）。"
                "高分偏多時請搭配過熱溫度計與重大事件倒數，避免短線追高。"
            ),
        },
    ]


def build_chart_payload(market_data: dict, history_records: list) -> dict:
    twii_hist = market_data["^TWII"]["history"]
    tsm_hist = market_data["TSM"]["history"]
    twii_map = {r["date"]: r for r in twii_hist}
    tsm_map = {r["date"]: r for r in tsm_hist}
    all_tw_dates = sorted(set(twii_map.keys()) | set(tsm_map.keys()))

    first_twii = next((twii_map[d]["close"] for d in all_tw_dates if d in twii_map), None)
    first_tsm = next((tsm_map[d]["close"] for d in all_tw_dates if d in tsm_map), None)

    qqq_hist = market_data["QQQ"]["history"]
    tech_compare_syms = ["QQQ", "^SOX", "NVDA", "AVGO", "TSM"]
    tech_maps = {s: {r["date"]: r["close"] for r in market_data[s]["history"]} for s in tech_compare_syms}
    tech_dates = sorted(set().union(*(m.keys() for m in tech_maps.values())))

    tech_norm = {}
    for s in tech_compare_syms:
        m = tech_maps[s]
        first_v = next((m[d] for d in tech_dates if d in m), None)
        tech_norm[s] = [round(((m[d] / first_v) - 1.0) * 100.0, 2) if (d in m and first_v) else None for d in tech_dates]

    return {
        "twii_dates": [r["date"] for r in twii_hist],
        "twii_close": [r["close"] for r in twii_hist],
        "twii_ma5": [r["ma5"] for r in twii_hist],
        "twii_ma20": [r["ma20"] for r in twii_hist],
        "twii_ma60": [r["ma60"] for r in twii_hist],
        "compare_dates": all_tw_dates,
        "compare_twii_close": [twii_map[d]["close"] if d in twii_map else None for d in all_tw_dates],
        "compare_tsm_close": [tsm_map[d]["close"] if d in tsm_map else None for d in all_tw_dates],
        "compare_twii_pct": [round(((twii_map[d]["close"] / first_twii) - 1.0) * 100.0, 2) if (d in twii_map and first_twii) else None for d in all_tw_dates],
        "compare_tsm_pct": [round(((tsm_map[d]["close"] / first_tsm) - 1.0) * 100.0, 2) if (d in tsm_map and first_tsm) else None for d in all_tw_dates],
        "qqq_dates": [r["date"] for r in qqq_hist],
        "qqq_close": [r["close"] for r in qqq_hist],
        "qqq_ma5": [r["ma5"] for r in qqq_hist],
        "qqq_ma20": [r["ma20"] for r in qqq_hist],
        "qqq_ma60": [r["ma60"] for r in qqq_hist],
        "tech_compare_dates": tech_dates,
        "tech_compare_pct": tech_norm,
        "hist_dates": [r["date"] for r in history_records],
        "hist_tw_score": [r["tw_score"] for r in history_records],
        "hist_tech_score": [r["tech_score"] for r in history_records],
        "hist_twii": [r["twii_close"] for r in history_records],
        "hist_qqq": [r["qqq_close"] for r in history_records],
    }


def render_html(
    updated_at: str,
    market_data: dict,
    news_data: dict,
    tw_model: dict,
    tech_model: dict,
    tw_bullets: list,
    tech_bullets: list,
    bridge: dict,
    tw_overheat: dict,
    tech_overheat: dict,
    events: list,
    history_records: list,
    chart_payload: dict,
) -> str:
    def change_class(val: float) -> str:
        return "tw-up" if val > 0 else ("tw-down" if val < 0 else "tw-flat")

    def fmt_signed(val: float, decimals: int = 2) -> str:
        sign = "+" if val > 0 else ""
        return f"{sign}{val:,.{decimals}f}"

    # 重大事件倒數列 HTML
    if events:
        event_chips = []
        for ev in events[:5]:
            d_left = ev["days_left"]
            d_badge = "今天" if d_left == 0 else f"D-{d_left}"
            urgent_cls = "ev-urgent" if d_left <= 3 else ("ev-soon" if d_left <= 7 else "ev-normal")
            event_chips.append(
                f'<div class="event-chip {urgent_cls}"><span class="ev-days mono">{d_badge}</span>'
                f'<span class="ev-cat">[{html.escape(ev["category"])}]</span>'
                f'<span class="ev-title">{html.escape(ev["title"])}</span>'
                f'<span class="ev-date mono">{html.escape(ev["date"])}</span></div>'
            )
        events_bar_html = "".join(event_chips)
    else:
        events_bar_html = '<div class="event-chip ev-normal">未來 14 天內暫無已排定重大總經或結算事件</div>'

    # 台美傳導橋樑專區 HTML（3 張高價值橋樑卡片）
    prem_cls = change_class(bridge["adr_premium_pct"])
    prem_delta_str = f"較前日 {'擴大' if bridge['premium_delta'] >= 0 else '收斂'} {abs(bridge['premium_delta']):.2f}%pt"

    if bridge["txf"]["available"]:
        txf_cls = change_class(bridge["txf"]["pct_change"])
        txf_arrow = "▲" if bridge["txf"]["pct_change"] > 0 else ("▼" if bridge["txf"]["pct_change"] < 0 else "▬")
        txf_price_html = f'<div class="bridge-val mono">{bridge["txf"]["close"]:,.0f} <span class="unit">點</span></div>'
        txf_sub_html = (
            f'<div class="metric-change mono {txf_cls}">{txf_arrow} {format_pct(bridge["txf"]["pct_change"])} ({fmt_signed(bridge["txf"]["change"], 0)})</div>'
            f'<div class="bridge-note">與加權現貨價差：<strong class="mono">{bridge["txf_spread"]:+,.0f} 點 ({bridge["txf_spread_pct"]:+.2f}%)</strong></div>'
        )
    else:
        txf_price_html = '<div class="bridge-val mono">暫無即時成交</div>'
        txf_sub_html = '<div class="bridge-note">盤前尚未取得期交所即時報價，可點選 <a class="inline-link" href="https://mis.taifex.com.tw/futures/" target="_blank" rel="noopener noreferrer">期交所即時行情 ↗</a></div>'

    twd = market_data["TWD=X"]
    twd_cls = change_class(twd["pct_change"])
    twd_ma20_str = f"{bridge['twd_ma20']:.3f}" if bridge["twd_ma20"] is not None else "N/A"

    bridge_html = f"""
    <section class="section-block">
      <div class="section-top">
        <h2 class="section-heading">台美傳導橋樑指標（決定開盤跳空與外資動向）</h2>
        <span class="legend-hint">TSM ADR 折溢價率 × 台指期夜盤價差 × 台幣月線位階</span>
      </div>
      <div class="bridge-grid">
        <div class="bridge-card">
          <div class="bridge-top">
            <span class="bridge-title">TSM ADR 換算台股理論價 & 折溢價</span>
            <span class="date-chip">1 ADR = 5 股</span>
          </div>
          <div class="bridge-val mono">{bridge['adr_implied_twd']:,.1f} <span class="unit">元（2330 收 {market_data['2330.TW']['close']:,.0f}）</span></div>
          <div class="metric-change mono {prem_cls}">溢價率 {bridge['adr_premium_pct']:+.2f}%</div>
          <div class="bridge-note">{html.escape(prem_delta_str)}</div>
        </div>

        <div class="bridge-card">
          <div class="bridge-top">
            <span class="bridge-title">{html.escape(bridge['txf']['session'])}</span>
            <span class="date-chip mono">{html.escape(bridge['txf']['symbol'])}</span>
          </div>
          {txf_price_html}
          {txf_sub_html}
        </div>

        <div class="bridge-card">
          <div class="bridge-top">
            <span class="bridge-title">美元兌台幣（TWD=X）月線位階</span>
            <span class="date-chip mono">MA20: {twd_ma20_str}</span>
          </div>
          <div class="bridge-val mono">{twd['close']:.3f} <span class="unit">TWD</span></div>
          <div class="metric-change mono {twd_cls}">{format_pct(twd['pct_change'])} ({fmt_signed(twd['change'], 3)})</div>
          <div class="bridge-note">{html.escape(bridge['twd_regime'])}</div>
        </div>
      </div>
    </section>
    """

    def build_macro_cards(specs: list) -> str:
        out = []
        for spec in specs:
            sym = spec["symbol"]
            d = market_data[sym]
            dec = spec["decimals"]
            cls = change_class(d["pct_change"])
            arrow = "▲" if d["pct_change"] > 0 else ("▼" if d["pct_change"] < 0 else "▬")
            out.append(
                f"""
                <div class="metric-card">
                    <div class="metric-header">
                        <div>
                            <div class="metric-name">{html.escape(spec['name'])}</div>
                            <div class="metric-symbol">{html.escape(sym)} · {html.escape(spec['desc'])}</div>
                        </div>
                        <span class="date-chip">{html.escape(d['date'])}</span>
                    </div>
                    <div class="metric-price mono">{d['close']:,.{dec}f} <span class="unit">{html.escape(spec['unit'])}</span></div>
                    <div class="metric-change mono {cls}">
                        <span>{arrow} {format_pct(d['pct_change'])}</span>
                        <span class="diff-pts">({fmt_signed(d['change'], dec)})</span>
                    </div>
                </div>
                """
            )
        return "".join(out)

    def build_tech_cards(specs: list) -> str:
        out = []
        for spec in specs:
            sym = spec["symbol"]
            d = market_data[sym]
            dec = spec["decimals"]
            cls = change_class(d["pct_change"])
            arrow = "▲" if d["pct_change"] > 0 else ("▼" if d["pct_change"] < 0 else "▬")
            ma5_s = f"{d['ma5']:,.{dec}f}" if d.get("ma5") is not None else "N/A"
            ma20_s = f"{d['ma20']:,.{dec}f}" if d.get("ma20") is not None else "N/A"
            ma60_s = f"{d['ma60']:,.{dec}f}" if d.get("ma60") is not None else "N/A"
            rsi_v = d.get("rsi14")
            if rsi_v is None:
                rsi_badge = '<span class="rsi-tag rsi-mid">N/A</span>'
            elif rsi_v >= 75:
                rsi_badge = f'<span class="rsi-tag rsi-hot">{rsi_v:.1f} 過熱</span>'
            elif rsi_v >= 70:
                rsi_badge = f'<span class="rsi-tag rsi-hot">{rsi_v:.1f} 偏熱</span>'
            elif rsi_v <= 30:
                rsi_badge = f'<span class="rsi-tag rsi-cold">{rsi_v:.1f} 超賣</span>'
            else:
                rsi_badge = f'<span class="rsi-tag rsi-mid">{rsi_v:.1f} 中性</span>'

            c = d["close"]
            if d.get("ma5") and d.get("ma20") and d.get("ma60"):
                trend_tag = (
                    '<span class="trend-tag trend-up">站上全均線</span>'
                    if (c > d["ma5"] and c > d["ma20"] and c > d["ma60"])
                    else ('<span class="trend-tag trend-down">全均線下方</span>' if (c < d["ma5"] and c < d["ma20"] and c < d["ma60"]) else '<span class="trend-tag trend-mix">均線糾結整理</span>')
                )
            else:
                trend_tag = '<span class="trend-tag trend-mix">資料累積中</span>'

            out.append(
                f"""
                <div class="tw-card">
                    <div class="tw-card-top">
                        <div>
                            <div class="metric-name">{html.escape(spec['name'])} <span class="sym-inline">{html.escape(sym)}</span></div>
                            <div class="metric-symbol">最新交易日：{html.escape(d['date'])}</div>
                        </div>
                        {trend_tag}
                    </div>
                    <div class="tw-price-row">
                        <div class="tw-price mono">{d['close']:,.{dec}f} <span class="unit">{html.escape(spec['unit'])}</span></div>
                        <div class="metric-change mono {cls}">{arrow} {format_pct(d['pct_change'])} ({fmt_signed(d['change'], dec)})</div>
                    </div>
                    <div class="ma-grid mono">
                        <div class="ma-item"><span class="ma-label">MA5 週線</span><span class="ma-val">{ma5_s}</span></div>
                        <div class="ma-item"><span class="ma-label">MA20 月線</span><span class="ma-val">{ma20_s}</span></div>
                        <div class="ma-item"><span class="ma-label">MA60 季線</span><span class="ma-val">{ma60_s}</span></div>
                        <div class="ma-item"><span class="ma-label">14 日 RSI</span><span class="ma-val">{rsi_badge}</span></div>
                    </div>
                </div>
                """
            )
        return "".join(out)

    def build_bullets_html(bullets: list) -> str:
        return "\n".join(
            f'<li><span class="bullet-title">{html.escape(b["title"])}：</span><span class="bullet-text">{html.escape(b["text"])}</span></li>'
            for b in bullets
        )

    def build_news_html(news_list: list, group_name: str) -> str:
        if not news_list:
            return '<div class="news-empty">目前無法取得新聞資料，請稍後重試。</div>'
        rows = []
        for item in news_list:
            lbl = item["label"]
            badge_cls, sent_attr = (("tag-bull", "bull") if lbl == "利多" else (("tag-bear", "bear") if lbl == "利空" else ("tag-neutral", "neutral")))
            alert_pill = '<span class="geo-alert-pill">⚡ 突發警戒</span>' if item.get("high_geo_hits") else ""
            rows.append(
                f"""
                <article class="news-item" data-group="{group_name}" data-sentiment="{sent_attr}">
                    <div class="news-top">
                        <div class="news-badges"><span class="news-badge {badge_cls}">[{html.escape(lbl)}]</span>{alert_pill}</div>
                        <span class="news-meta">{html.escape(item['source'])} · <span class="mono">{html.escape(item['pub_time'])}</span></span>
                    </div>
                    <a class="news-link" href="{html.escape(item['link'])}" target="_blank" rel="noopener noreferrer">{html.escape(item['title'])}</a>
                </article>
                """
            )
        return "\n".join(rows)

    def build_hero_html(model: dict, bullets: list, factor1_label: str, summary_title: str, overheat: dict) -> str:
        sig_key = model["signal_key"]
        sc = model["composite_score"]
        geo_key = model["geo_level_key"]
        oh_key = overheat["level_key"]
        return f"""
        <section class="hero-panel">
          <div class="signal-box signal-{sig_key}">
            <div class="signal-header">
              <div class="traffic-light" title="{html.escape(model['signal_color_name'])}"></div>
              <div>
                <div class="signal-caption">今日盤勢趨勢判定（{html.escape(model['signal_color_name'])}）</div>
                <div class="signal-title">{html.escape(model['signal_label'])}</div>
              </div>
            </div>
            <div class="score-display">
              <span class="score-num mono">{sc}</span>
              <span class="score-max mono">/ 100 分</span>
            </div>
            <div class="gauge-wrap">
              <div class="gauge-bar"></div>
              <div class="gauge-marker" style="left: {sc}%;"></div>
              <div class="gauge-labels mono"><span>0 偏空警戒</span><span>40 震盪</span><span>60 偏多</span><span>100</span></div>
            </div>
            <div class="factor-breakdown">
              <div class="factor-item"><div class="factor-name">{html.escape(factor1_label)} (60%)</div><div class="factor-val mono">{model['market_score']:.1f} <span class="unit">分</span></div></div>
              <div class="factor-item"><div class="factor-name">綜合新聞情緒 (40%)</div><div class="factor-val mono">{model['news_score']:.1f} <span class="unit">分</span></div></div>
            </div>
            <div class="status-pills">
              <div class="geo-status-bar geo-{geo_key}"><span>🌍 地緣雷達</span><strong>{html.escape(model['geo_level_label'])}</strong></div>
              <div class="geo-status-bar oh-{oh_key}"><span>🔥 短線溫度計</span><strong>{html.escape(overheat['level_label'])}</strong></div>
            </div>
          </div>
          <div class="summary-box">
            <h2 class="section-heading">{html.escape(summary_title)}</h2>
            <ul class="summary-list">{build_bullets_html(bullets)}</ul>
          </div>
        </section>
        """

    # 歷史建冊表格 HTML（最新 15 筆，由新到舊）
    hist_rows = []
    for r in reversed(history_records[-15:]):
        txf_s = f"{r['txf_night_close']:,.0f}" if r.get("txf_night_close") is not None else "-"
        hist_rows.append(
            f"""
            <tr>
              <td class="mono">{html.escape(r['date'])}</td>
              <td class="mono"><strong>{r['tw_score']}</strong> {html.escape(r['tw_signal'])}</td>
              <td class="mono"><strong>{r['tech_score']}</strong> {html.escape(r['tech_signal'])}</td>
              <td class="mono">{r['twii_close']:,.2f}</td>
              <td class="mono">{r['qqq_close']:,.2f}</td>
              <td class="mono">{r['tsm_adr_premium_pct']:+.2f}%</td>
              <td class="mono">{txf_s}</td>
              <td class="mono">{r['tnx_close']:.2f}%</td>
              <td class="mono">{r['vix_close']:.2f}</td>
              <td class="mono">{r['geo_penalty']:+.1f}</td>
            </tr>
            """
        )
    hist_table_html = "\n".join(hist_rows)

    chart_json = json.dumps(chart_payload, ensure_ascii=False).replace("</", "<\\/")
    f_stats = tw_model["fin_stats"]
    t_stats = tech_model["tech_stats"]
    g_stats = tw_model["geo_stats"]

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>台股盤前 × 美股科技 多空推演儀表板</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@500;700&family=Noto+Sans+TC:wght@400;500;700;900&display=swap" rel="stylesheet" />
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
  <style>
    :root {{
      --bg-base: #070d19;
      --bg-card: #131e33;
      --bg-card-hover: #182742;
      --border: #22324f;
      --text-primary: #f1f5f9;
      --text-secondary: #94a3b8;
      --text-muted: #64748b;
      --tw-up: #ff4d5a;
      --tw-up-bg: rgba(255, 77, 90, 0.14);
      --tw-down: #00d084;
      --tw-down-bg: rgba(0, 208, 132, 0.14);
      --sig-bull: #22c55e;
      --sig-bull-glow: rgba(34, 197, 94, 0.35);
      --sig-neutral: #facc15;
      --sig-neutral-glow: rgba(250, 204, 21, 0.35);
      --sig-bear: #ef4444;
      --sig-bear-glow: rgba(239, 68, 68, 0.35);
      --accent-blue: #38bdf8;
      --accent-amber: #f59e0b;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: "Noto Sans TC", "Microsoft JhengHei", -apple-system, BlinkMacSystemFont, sans-serif;
      background: radial-gradient(circle at 15% 0%, #101f3d 0%, var(--bg-base) 55%);
      color: var(--text-primary);
      line-height: 1.6;
      min-height: 100vh;
      padding: 20px 20px 48px;
    }}
    .mono {{ font-family: "JetBrains Mono", "Consolas", monospace; }}
    .container {{ max-width: 1400px; margin: 0 auto; display: flex; flex-direction: column; gap: 20px; }}

    .top-bar {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 14px; border-bottom: 1px solid var(--border); padding-bottom: 14px; }}
    .brand-title {{ display: flex; align-items: center; gap: 12px; }}
    .brand-dot {{ width: 12px; height: 12px; border-radius: 50%; background: var(--accent-blue); box-shadow: 0 0 12px var(--accent-blue); }}
    .brand-title h1 {{ font-size: 1.5rem; font-weight: 900; letter-spacing: 0.03em; }}
    .brand-sub {{ font-size: 0.84rem; color: var(--text-secondary); margin-top: 2px; }}
    .update-badge {{ background: var(--bg-card); border: 1px solid var(--border); padding: 8px 14px; border-radius: 10px; font-size: 0.84rem; color: var(--text-secondary); }}
    .update-badge strong {{ color: var(--text-primary); }}

    /* 重大事件倒數列 */
    .events-bar {{
      background: rgba(15, 23, 42, 0.85); border: 1px solid rgba(56, 189, 248, 0.3);
      border-radius: 12px; padding: 12px 16px; display: flex; flex-direction: column; gap: 8px;
    }}
    .events-label {{ font-size: 0.82rem; font-weight: 700; color: var(--accent-blue); letter-spacing: 0.04em; }}
    .events-list {{ display: flex; flex-wrap: wrap; gap: 8px; }}
    .event-chip {{
      display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px;
      border-radius: 8px; font-size: 0.8rem; border: 1px solid var(--border);
    }}
    .ev-urgent {{ background: rgba(239, 68, 68, 0.16); border-color: rgba(239, 68, 68, 0.45); color: #fecaca; }}
    .ev-soon {{ background: rgba(245, 158, 11, 0.16); border-color: rgba(245, 158, 11, 0.45); color: #fde68a; }}
    .ev-normal {{ background: rgba(19, 30, 51, 0.9); color: #cbd5e1; }}
    .ev-days {{ font-weight: 700; padding: 1px 6px; border-radius: 5px; background: rgba(0, 0, 0, 0.35); }}
    .ev-cat {{ color: var(--accent-blue); font-weight: 700; font-size: 0.75rem; }}
    .ev-date {{ color: var(--text-muted); font-size: 0.74rem; }}

    /* 主分頁切換列 */
    .main-tabs {{ display: flex; flex-wrap: wrap; gap: 12px; background: rgba(13, 22, 40, 0.85); border: 1px solid var(--border); padding: 8px; border-radius: 14px; }}
    .main-tab-btn {{
      flex: 1; min-width: 220px; border: 1px solid transparent; background: transparent; color: var(--text-secondary);
      font-family: inherit; font-size: 1rem; font-weight: 700; padding: 12px 18px; border-radius: 10px;
      cursor: pointer; display: flex; justify-content: center; align-items: center; gap: 10px; transition: all 0.18s ease;
    }}
    .main-tab-btn:hover {{ background: rgba(24, 39, 66, 0.7); color: var(--text-primary); }}
    .main-tab-btn.active {{ background: linear-gradient(135deg, #1b3158 0%, #142544 100%); border-color: var(--accent-blue); color: #ffffff; box-shadow: 0 4px 16px rgba(56, 189, 248, 0.2); }}
    .tab-pill {{ font-size: 0.78rem; font-weight: 700; padding: 2px 9px; border-radius: 999px; }}
    .pill-bull {{ background: rgba(34, 197, 94, 0.2); color: #86efac; border: 1px solid rgba(34, 197, 94, 0.45); }}
    .pill-neutral {{ background: rgba(250, 204, 21, 0.2); color: #fde047; border: 1px solid rgba(250, 204, 21, 0.45); }}
    .pill-bear {{ background: rgba(239, 68, 68, 0.2); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.45); }}

    .tab-pane {{ display: none; flex-direction: column; gap: 22px; }}
    .tab-pane.active {{ display: flex; }}

    .hero-panel {{
      background: linear-gradient(145deg, #132038 0%, #0d1628 100%); border: 1px solid var(--border);
      border-radius: 16px; padding: 24px; display: grid; grid-template-columns: 365px 1fr; gap: 28px;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.35);
    }}
    .signal-box {{ background: rgba(7, 13, 25, 0.55); border: 1px solid var(--border); border-radius: 14px; padding: 20px; display: flex; flex-direction: column; justify-content: space-between; gap: 14px; }}
    .signal-header {{ display: flex; align-items: center; gap: 14px; }}
    .traffic-light {{ width: 44px; height: 44px; border-radius: 50%; flex-shrink: 0; }}
    .signal-bull .traffic-light {{ background: radial-gradient(circle at 35% 35%, #86efac, var(--sig-bull)); box-shadow: 0 0 24px var(--sig-bull-glow), 0 0 8px var(--sig-bull); }}
    .signal-neutral .traffic-light {{ background: radial-gradient(circle at 35% 35%, #fef08a, var(--sig-neutral)); box-shadow: 0 0 24px var(--sig-neutral-glow), 0 0 8px var(--sig-neutral); }}
    .signal-bear .traffic-light {{ background: radial-gradient(circle at 35% 35%, #fca5a5, var(--sig-bear)); box-shadow: 0 0 24px var(--sig-bear-glow), 0 0 8px var(--sig-bear); }}
    .signal-caption {{ font-size: 0.78rem; color: var(--text-secondary); }}
    .signal-title {{ font-size: 1.48rem; font-weight: 900; }}
    .signal-bull .signal-title, .signal-bull .score-num {{ color: var(--sig-bull); }}
    .signal-neutral .signal-title, .signal-neutral .score-num {{ color: var(--sig-neutral); }}
    .signal-bear .signal-title, .signal-bear .score-num {{ color: var(--sig-bear); }}
    .score-display {{ display: flex; align-items: baseline; gap: 8px; }}
    .score-num {{ font-size: 3rem; font-weight: 700; line-height: 1; }}
    .score-max {{ font-size: 1rem; color: var(--text-muted); }}

    .gauge-wrap {{ position: relative; padding-top: 6px; }}
    .gauge-bar {{ height: 10px; border-radius: 999px; background: linear-gradient(90deg, #ef4444 0%, #ef4444 39%, #facc15 40%, #facc15 59%, #22c55e 60%, #22c55e 100%); }}
    .gauge-marker {{ position: absolute; top: 2px; width: 4px; height: 18px; background: #ffffff; border-radius: 2px; box-shadow: 0 0 8px rgba(255, 255, 255, 0.9); transform: translateX(-50%); }}
    .gauge-labels {{ display: flex; justify-content: space-between; font-size: 0.72rem; color: var(--text-muted); margin-top: 6px; }}

    .factor-breakdown {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; border-top: 1px solid var(--border); padding-top: 12px; }}
    .factor-item {{ background: rgba(19, 30, 51, 0.8); border-radius: 10px; padding: 9px 11px; }}
    .factor-name {{ font-size: 0.74rem; color: var(--text-secondary); }}
    .factor-val {{ font-size: 1.1rem; font-weight: 700; color: var(--text-primary); margin-top: 2px; }}

    .status-pills {{ display: flex; flex-direction: column; gap: 8px; }}
    .geo-status-bar {{ border-radius: 10px; padding: 8px 12px; display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 0.78rem; border: 1px solid var(--border); }}
    .geo-low, .oh-calm {{ background: rgba(34, 197, 94, 0.12); border-color: rgba(34, 197, 94, 0.35); color: #86efac; }}
    .geo-medium, .oh-warm {{ background: rgba(250, 204, 21, 0.14); border-color: rgba(250, 204, 21, 0.4); color: #fde047; }}
    .geo-high, .oh-hot {{ background: rgba(239, 68, 68, 0.18); border-color: rgba(239, 68, 68, 0.5); color: #fca5a5; }}

    .summary-box {{ display: flex; flex-direction: column; gap: 12px; }}
    .section-heading {{ font-size: 1.08rem; font-weight: 700; color: var(--text-primary); display: flex; align-items: center; gap: 8px; }}
    .section-heading::before {{ content: ""; width: 4px; height: 18px; border-radius: 2px; background: var(--accent-blue); display: inline-block; }}
    .summary-list {{ list-style: none; display: flex; flex-direction: column; gap: 10px; }}
    .summary-list li {{ background: rgba(15, 23, 42, 0.65); border: 1px solid rgba(34, 50, 79, 0.85); border-left: 3px solid var(--accent-blue); border-radius: 10px; padding: 11px 14px; font-size: 0.9rem; }}
    .summary-list li:last-child {{ border-left-color: var(--text-muted); color: var(--text-secondary); font-size: 0.84rem; }}
    .bullet-title {{ font-weight: 700; color: #e2e8f0; }}
    .bullet-text {{ color: #cbd5e1; }}

    /* 台美橋樑專區 */
    .bridge-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; }}
    .bridge-card {{
      background: linear-gradient(155deg, #16243d 0%, #101b30 100%);
      border: 1px solid rgba(56, 189, 248, 0.35); border-radius: 14px; padding: 18px;
      display: flex; flex-direction: column; gap: 8px;
    }}
    .bridge-top {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; }}
    .bridge-title {{ font-size: 0.92rem; font-weight: 700; color: #e0f2fe; }}
    .bridge-val {{ font-size: 1.48rem; font-weight: 700; color: #ffffff; }}
    .bridge-note {{ font-size: 0.8rem; color: var(--text-secondary); }}
    .inline-link {{ color: var(--accent-blue); text-decoration: none; }}
    .inline-link:hover {{ text-decoration: underline; }}

    .section-block {{ display: flex; flex-direction: column; gap: 14px; }}
    .section-top {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; }}
    .legend-hint {{ font-size: 0.8rem; color: var(--text-muted); }}

    .metrics-grid-4 {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 14px; }}
    .metrics-grid-3 {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; }}
    .metric-card {{ background: var(--bg-card); border: 1px solid var(--border); border-radius: 14px; padding: 16px; display: flex; flex-direction: column; gap: 8px; transition: transform 0.15s ease, background 0.15s ease; }}
    .metric-card:hover {{ transform: translateY(-2px); background: var(--bg-card-hover); border-color: #334e7c; }}
    .metric-header {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 6px; }}
    .metric-name {{ font-size: 0.95rem; font-weight: 700; color: var(--text-primary); }}
    .metric-symbol {{ font-size: 0.74rem; color: var(--text-muted); margin-top: 2px; }}
    .date-chip {{ font-size: 0.68rem; color: var(--text-secondary); background: rgba(15, 23, 42, 0.8); border: 1px solid var(--border); padding: 2px 6px; border-radius: 6px; white-space: nowrap; }}
    .metric-price {{ font-size: 1.42rem; font-weight: 700; color: var(--text-primary); margin-top: 2px; }}
    .unit {{ font-size: 0.75rem; font-weight: 400; color: var(--text-muted); }}
    .metric-change {{ font-size: 0.88rem; font-weight: 700; display: inline-flex; align-items: center; flex-wrap: wrap; gap: 6px; padding: 4px 8px; border-radius: 8px; width: fit-content; }}
    .diff-pts {{ font-size: 0.78rem; font-weight: 500; opacity: 0.9; }}
    .tw-up {{ color: var(--tw-up); background: var(--tw-up-bg); }}
    .tw-down {{ color: var(--tw-down); background: var(--tw-down-bg); }}
    .tw-flat {{ color: var(--text-secondary); background: rgba(148, 163, 184, 0.14); }}

    .tw-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; }}
    .tw-card {{ background: var(--bg-card); border: 1px solid var(--border); border-radius: 14px; padding: 18px; display: flex; flex-direction: column; gap: 14px; }}
    .tw-card-top {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }}
    .sym-inline {{ font-size: 0.8rem; font-weight: 500; color: var(--accent-blue); margin-left: 4px; }}
    .trend-tag {{ font-size: 0.74rem; font-weight: 700; padding: 3px 9px; border-radius: 999px; white-space: nowrap; }}
    .trend-up {{ background: rgba(255, 77, 90, 0.16); color: #ff7a84; border: 1px solid rgba(255, 77, 90, 0.35); }}
    .trend-down {{ background: rgba(0, 208, 132, 0.16); color: #4ade80; border: 1px solid rgba(0, 208, 132, 0.35); }}
    .trend-mix {{ background: rgba(250, 204, 21, 0.15); color: #fde047; border: 1px solid rgba(250, 204, 21, 0.3); }}
    .tw-price-row {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; }}
    .tw-price {{ font-size: 1.5rem; font-weight: 700; }}
    .ma-grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; border-top: 1px solid var(--border); padding-top: 12px; }}
    .ma-item {{ background: rgba(7, 13, 25, 0.5); border-radius: 8px; padding: 8px 10px; display: flex; justify-content: space-between; align-items: center; font-size: 0.82rem; }}
    .ma-label {{ color: var(--text-secondary); font-family: "Noto Sans TC", sans-serif; }}
    .ma-val {{ font-weight: 700; color: var(--text-primary); }}
    .rsi-tag {{ font-size: 0.76rem; padding: 2px 6px; border-radius: 6px; }}
    .rsi-hot {{ background: rgba(255, 77, 90, 0.2); color: #ff7a84; }}
    .rsi-cold {{ background: rgba(0, 208, 132, 0.2); color: #4ade80; }}
    .rsi-mid {{ background: rgba(56, 189, 248, 0.18); color: #7dd3fc; }}

    .charts-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }}
    .chart-card {{ background: var(--bg-card); border: 1px solid var(--border); border-radius: 16px; padding: 20px; display: flex; flex-direction: column; gap: 14px; }}
    .chart-header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; }}
    .chart-title {{ font-size: 1rem; font-weight: 700; }}
    .chart-sub {{ font-size: 0.78rem; color: var(--text-muted); }}
    .chart-canvas-wrap {{ position: relative; height: 320px; width: 100%; }}

    .toggle-group {{ display: inline-flex; background: rgba(7, 13, 25, 0.75); border: 1px solid var(--border); border-radius: 8px; padding: 3px; gap: 4px; }}
    .toggle-btn {{ border: none; background: transparent; color: var(--text-secondary); font-family: inherit; font-size: 0.78rem; font-weight: 600; padding: 5px 10px; border-radius: 6px; cursor: pointer; }}
    .toggle-btn.active {{ background: var(--accent-blue); color: #071120; }}

    /* 歷史建冊表格 */
    .table-wrap {{ overflow-x: auto; background: var(--bg-card); border: 1px solid var(--border); border-radius: 14px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.84rem; }}
    th, td {{ padding: 11px 12px; text-align: left; border-bottom: 1px solid rgba(34, 50, 79, 0.7); white-space: nowrap; }}
    th {{ background: rgba(7, 13, 25, 0.65); color: var(--text-secondary); font-weight: 700; }}
    tr:last-child td {{ border-bottom: none; }}

    .news-controls {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
    .filter-btn {{ border: 1px solid var(--border); background: var(--bg-card); color: var(--text-secondary); font-family: inherit; font-size: 0.8rem; font-weight: 600; padding: 6px 12px; border-radius: 999px; cursor: pointer; }}
    .filter-btn.active {{ background: var(--accent-blue); border-color: var(--accent-blue); color: #071120; }}

    .news-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }}
    .news-column {{ background: var(--bg-card); border: 1px solid var(--border); border-radius: 16px; padding: 18px; display: flex; flex-direction: column; gap: 12px; }}
    .geo-column {{ border-color: rgba(245, 158, 11, 0.35); }}
    .news-col-header {{ display: flex; justify-content: space-between; align-items: center; padding-bottom: 10px; border-bottom: 1px solid var(--border); }}
    .news-col-title {{ font-size: 1rem; font-weight: 700; }}
    .news-list {{ display: flex; flex-direction: column; gap: 10px; }}
    .news-item {{ background: rgba(7, 13, 25, 0.5); border: 1px solid rgba(34, 50, 79, 0.75); border-radius: 10px; padding: 12px 14px; display: flex; flex-direction: column; gap: 6px; }}
    .news-item:hover {{ border-color: #38bdf8; background: rgba(15, 29, 54, 0.8); }}
    .news-item.hidden {{ display: none; }}
    .news-top {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px; }}
    .news-badges {{ display: inline-flex; align-items: center; gap: 6px; }}
    .news-badge {{ font-size: 0.75rem; font-weight: 700; padding: 2px 8px; border-radius: 6px; }}
    .tag-bull {{ background: rgba(255, 77, 90, 0.18); color: #ff6b76; border: 1px solid rgba(255, 77, 90, 0.35); }}
    .tag-bear {{ background: rgba(0, 208, 132, 0.18); color: #34d399; border: 1px solid rgba(0, 208, 132, 0.35); }}
    .tag-neutral {{ background: rgba(148, 163, 184, 0.16); color: #cbd5e1; border: 1px solid rgba(148, 163, 184, 0.3); }}
    .geo-alert-pill {{ font-size: 0.72rem; font-weight: 700; padding: 2px 7px; border-radius: 6px; background: rgba(245, 158, 11, 0.2); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.45); }}
    .news-meta {{ font-size: 0.75rem; color: var(--text-muted); }}
    .news-link {{ color: var(--text-primary); text-decoration: none; font-size: 0.92rem; font-weight: 500; line-height: 1.45; }}
    .news-link:hover {{ color: var(--accent-blue); text-decoration: underline; }}

    footer {{ text-align: center; font-size: 0.78rem; color: var(--text-muted); border-top: 1px solid var(--border); padding-top: 18px; margin-top: 8px; }}

    @media (max-width: 1200px) {{
      .metrics-grid-4, .metrics-grid-3 {{ grid-template-columns: repeat(2, 1fr); }}
      .charts-grid {{ grid-template-columns: 1fr; }}
    }}
    @media (max-width: 960px) {{
      .hero-panel, .bridge-grid, .tw-grid, .news-grid {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <header class="top-bar">
      <div class="brand-title">
        <div class="brand-dot"></div>
        <div>
          <h1>台股盤前 × 美股科技 多空推演儀表板</h1>
          <div class="brand-sub">台美橋樑指標 × 過熱溫度計 × 重大事件倒數 × 歷史建冊回測</div>
        </div>
      </div>
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <a href="holdings_radar.html" style="color:#22c55e;text-decoration:none;font-weight:700;border:1px solid #22c55e;padding:7px 14px;border-radius:10px">🎯 持股低檔買點雷達 ➜</a>
        <div class="update-badge">
          資料更新時間：<strong class="mono">{html.escape(updated_at)}</strong>（台灣時間）
        </div>
      </div>
    </header>

    <!-- 重大事件倒數雷達 -->
    <section class="events-bar">
      <div class="events-label">📅 未來重大事件倒數雷達（結算日 · 非農 · 龍頭財報 · 總經）</div>
      <div class="events-list">{events_bar_html}</div>
    </section>

    <!-- 頂部雙分頁導覽列 -->
    <nav class="main-tabs" aria-label="市場分頁切換">
      <button class="main-tab-btn active" id="tabBtnTw" onclick="switchMainTab('tw')">
        <span>🇹🇼 台股盤前多空</span>
        <span class="tab-pill pill-{tw_model['signal_key']} mono">{tw_model['composite_score']} 分 {html.escape(tw_model['signal_label'])}</span>
      </button>
      <button class="main-tab-btn" id="tabBtnTech" onclick="switchMainTab('tech')">
        <span>🇺🇸 美股科技多空</span>
        <span class="tab-pill pill-{tech_model['signal_key']} mono">{tech_model['composite_score']} 分 {html.escape(tech_model['signal_label'])}</span>
      </button>
    </nav>

    <!-- ==================== 分頁一：台股盤前多空 ==================== -->
    <main class="tab-pane active" id="pane-tw">
      {build_hero_html(tw_model, tw_bullets, "美股先行指標", "今日台股盤前推演摘要", tw_overheat)}

      {bridge_html}

      <section class="section-block">
        <div class="section-top">
          <h2 class="section-heading">昨夜美股、匯率與避險商品先行指標</h2>
          <span class="legend-hint">報價配色採台股習慣：<span style="color: var(--tw-up); font-weight: 700;">紅漲</span> ／ <span style="color: var(--tw-down); font-weight: 700;">綠跌</span></span>
        </div>
        <div class="metrics-grid-4">{build_macro_cards(US_MACRO_SPECS)}</div>
      </section>

      <section class="section-block">
        <div class="section-top">
          <h2 class="section-heading">台股基準標的與近 3 個月技術位階（MA5 / MA20 / MA60 / 14 日 RSI）</h2>
          <span class="legend-hint">均線與 RSI 採近 6 個月完整日線計算，確保近 3 個月數值無斷層</span>
        </div>
        <div class="tw-grid">{build_tech_cards(TW_BENCHMARK_SPECS)}</div>
      </section>

      <section class="section-block">
        <div class="section-top">
          <h2 class="section-heading">台股與台積電 ADR 近 3 個月互動走勢對照圖</h2>
          <span class="legend-hint">點擊圖例可顯示／隱藏均線，滑鼠移至曲線上方可檢視精確數值</span>
        </div>
        <div class="charts-grid">
          <div class="chart-card">
            <div class="chart-header"><div><div class="chart-title">^TWII 台灣加權指數與均線走勢</div><div class="chart-sub">收盤價搭配 MA5、MA20、MA60</div></div></div>
            <div class="chart-canvas-wrap"><canvas id="twiiMaChart"></canvas></div>
          </div>
          <div class="chart-card">
            <div class="chart-header">
              <div><div class="chart-title">^TWII 加權指數 vs TSM 台積電 ADR 對照</div><div class="chart-sub" id="compareSubText">雙軸價格對照：左軸 ^TWII（點）、右軸 TSM（美元）</div></div>
              <div class="toggle-group">
                <button class="toggle-btn active" id="btnDualAxis" onclick="switchCompareMode('dual')">雙軸價格</button>
                <button class="toggle-btn" id="btnNormPct" onclick="switchCompareMode('pct')">累積漲跌幅 %</button>
              </div>
            </div>
            <div class="chart-canvas-wrap"><canvas id="compareChart"></canvas></div>
          </div>
        </div>
      </section>

      <section class="section-block">
        <div class="section-top">
          <h2 class="section-heading">國際與台股財經新聞情緒掃描（中英文各最新 10 則）</h2>
          <div class="news-controls" data-control-group="fin">
            <button class="filter-btn active" onclick="filterNews('fin', 'all', this)">全部（{f_stats['total']}）</button>
            <button class="filter-btn" onclick="filterNews('fin', 'bull', this)">[利多]（{f_stats['bull']}）</button>
            <button class="filter-btn" onclick="filterNews('fin', 'bear', this)">[利空]（{f_stats['bear']}）</button>
            <button class="filter-btn" onclick="filterNews('fin', 'neutral', this)">[中性]（{f_stats['neutral']}）</button>
          </div>
        </div>
        <div class="news-grid">
          <div class="news-column">
            <div class="news-col-header"><div class="news-col-title">中文財經焦點（Google News 台灣）</div><span class="date-chip">最新 {len(news_data['zh'])} 則</span></div>
            <div class="news-list">{build_news_html(news_data['zh'], 'fin')}</div>
          </div>
          <div class="news-column">
            <div class="news-col-header"><div class="news-col-title">英文國際焦點（Google News 美國）</div><span class="date-chip">最新 {len(news_data['en'])} 則</span></div>
            <div class="news-list">{build_news_html(news_data['en'], 'fin')}</div>
          </div>
        </div>
      </section>
    </main>

    <!-- ==================== 分頁二：美股科技多空 ==================== -->
    <main class="tab-pane" id="pane-tech">
      {build_hero_html(tech_model, tech_bullets, "科技盤勢與估值", "今日美股科技盤勢推演摘要", tech_overheat)}

      <section class="section-block">
        <div class="section-top">
          <h2 class="section-heading">美股科技基準與總經估值指標</h2>
          <span class="legend-hint">注意：美債殖利率（^TNX）、美元（DXY）與 VIX 走高對科技股估值偏利空</span>
        </div>
        <div class="metrics-grid-3">{build_macro_cards(TECH_MACRO_SPECS)}</div>
      </section>

      <section class="section-block">
        <div class="section-top">
          <h2 class="section-heading">AI 晶片三雄 ＋ 科技七巨頭（Mag 7）技術位階（MA5 / MA20 / MA60 / 14 日 RSI）</h2>
          <span class="legend-hint">報價皆採美元（USD），紅漲綠跌</span>
        </div>
        <div class="tw-grid">{build_tech_cards(TECH_LEADER_SPECS)}</div>
      </section>

      <section class="section-block">
        <div class="section-top">
          <h2 class="section-heading">美股科技近 3 個月互動走勢對照圖</h2>
          <span class="legend-hint">點擊圖例可自由顯示／隱藏任意個股或均線</span>
        </div>
        <div class="charts-grid">
          <div class="chart-card">
            <div class="chart-header"><div><div class="chart-title">QQQ 納斯達克 100 ETF 與均線走勢</div><div class="chart-sub">收盤價搭配 MA5、MA20、MA60</div></div></div>
            <div class="chart-canvas-wrap"><canvas id="qqqMaChart"></canvas></div>
          </div>
          <div class="chart-card">
            <div class="chart-header"><div><div class="chart-title">AI 與科技領袖近 3 個月強弱對照（累積漲跌幅 %）</div><div class="chart-sub">QQQ vs ^SOX vs NVDA vs AVGO vs TSM</div></div></div>
            <div class="chart-canvas-wrap"><canvas id="techCompareChart"></canvas></div>
          </div>
        </div>
      </section>

      <section class="section-block">
        <div class="section-top">
          <h2 class="section-heading">美股科技與 AI 產業新聞情緒掃描（中英文各最新 10 則）</h2>
          <div class="news-controls" data-control-group="tech">
            <button class="filter-btn active" onclick="filterNews('tech', 'all', this)">全部（{t_stats['total']}）</button>
            <button class="filter-btn" onclick="filterNews('tech', 'bull', this)">[利多]（{t_stats['bull']}）</button>
            <button class="filter-btn" onclick="filterNews('tech', 'bear', this)">[利空]（{t_stats['bear']}）</button>
            <button class="filter-btn" onclick="filterNews('tech', 'neutral', this)">[中性]（{t_stats['neutral']}）</button>
          </div>
        </div>
        <div class="news-grid">
          <div class="news-column">
            <div class="news-col-header"><div class="news-col-title">中文美股科技與 AI 焦點</div><span class="date-chip">最新 {len(news_data['tech_zh'])} 則</span></div>
            <div class="news-list">{build_news_html(news_data['tech_zh'], 'tech')}</div>
          </div>
          <div class="news-column">
            <div class="news-col-header"><div class="news-col-title">英文美股科技與 AI 焦點</div><span class="date-chip">最新 {len(news_data['tech_en'])} 則</span></div>
            <div class="news-list">{build_news_html(news_data['tech_en'], 'tech')}</div>
          </div>
        </div>
      </section>
    </main>

    <!-- ==================== 跨市場共用：歷史建冊與回測驗證 ==================== -->
    <section class="section-block">
      <div class="section-top">
        <h2 class="section-heading">📚 歷史多空分數建冊與回測驗證（已累積 {len(history_records)} 個交易日）</h2>
        <span class="legend-hint">每日盤前自動寫入 outlook_history.csv / json，累積趨勢後可檢驗高分起漲或過熱反轉</span>
      </div>
      <div class="chart-card">
        <div class="chart-header">
          <div>
            <div class="chart-title">歷史多空分數 vs. 台灣加權指數（^TWII）走勢驗證圖</div>
            <div class="chart-sub">左軸：多空指數（0–100 分）；右軸：^TWII 收盤點位（每日自動累積）</div>
          </div>
        </div>
        <div class="chart-canvas-wrap" style="height: 260px;"><canvas id="historyChart"></canvas></div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>日期</th><th>台股分數</th><th>美股科技分數</th><th>^TWII</th><th>QQQ</th><th>TSM 溢價</th><th>台指期夜盤</th><th>^TNX</th><th>^VIX</th><th>地緣調整</th>
            </tr>
          </thead>
          <tbody>
            {hist_table_html}
          </tbody>
        </table>
      </div>
    </section>

    <!-- ==================== 跨市場共用：地緣政治與突發事件雷達 ==================== -->
    <section class="section-block">
      <div class="section-top">
        <h2 class="section-heading">跨市場共用：地緣政治與突發事件雷達（中英文各最新 8 則）</h2>
        <div class="news-controls" data-control-group="geo">
          <button class="filter-btn active" onclick="filterNews('geo', 'all', this)">全部（{g_stats['total']}）</button>
          <button class="filter-btn" onclick="filterNews('geo', 'bear', this)">[利空]（{g_stats['bear']}）</button>
          <button class="filter-btn" onclick="filterNews('geo', 'bull', this)">[利多]（{g_stats['bull']}）</button>
          <button class="filter-btn" onclick="filterNews('geo', 'neutral', this)">[中性]（{g_stats['neutral']}）</button>
        </div>
      </div>
      <div class="news-grid">
        <div class="news-column geo-column">
          <div class="news-col-header"><div class="news-col-title">中文地緣政治與黑天鵝焦點</div><span class="date-chip">最新 {len(news_data['geo_zh'])} 則</span></div>
          <div class="news-list">{build_news_html(news_data['geo_zh'], 'geo')}</div>
        </div>
        <div class="news-column geo-column">
          <div class="news-col-header"><div class="news-col-title">英文地緣政治與國際突發焦點</div><span class="date-chip">最新 {len(news_data['geo_en'])} 則</span></div>
          <div class="news-list">{build_news_html(news_data['geo_en'], 'geo')}</div>
        </div>
      </div>
    </section>

    <footer>
      資料來源：Yahoo Finance（yfinance）、台灣期交所（TAIFEX）與 Google News RSS｜本儀表板僅供盤前量化與情緒研究參考，不構成任何投資建議。
    </footer>
  </div>

  <script>
    const CHART_DATA = {chart_json};
    Chart.defaults.color = '#94a3b8';
    Chart.defaults.borderColor = 'rgba(34, 50, 79, 0.7)';
    Chart.defaults.font.family = '"Noto Sans TC", "JetBrains Mono", sans-serif';

    const chartInstances = {{}};

    function createMaChart(canvasId, dates, close, ma5, ma20, ma60, labelPrefix) {{
      return new Chart(document.getElementById(canvasId).getContext('2d'), {{
        type: 'line',
        data: {{
          labels: dates,
          datasets: [
            {{ label: labelPrefix + ' 收盤價', data: close, borderColor: '#38bdf8', backgroundColor: 'rgba(56, 189, 248, 0.12)', borderWidth: 2.4, pointRadius: 0, pointHoverRadius: 5, fill: true, tension: 0.15, spanGaps: true }},
            {{ label: 'MA5 週線', data: ma5, borderColor: '#facc15', borderWidth: 1.5, pointRadius: 0, pointHoverRadius: 4, tension: 0.15, spanGaps: true }},
            {{ label: 'MA20 月線', data: ma20, borderColor: '#fb7185', borderWidth: 1.6, pointRadius: 0, pointHoverRadius: 4, tension: 0.15, spanGaps: true }},
            {{ label: 'MA60 季線', data: ma60, borderColor: '#a78bfa', borderWidth: 1.8, borderDash: [5, 4], pointRadius: 0, pointHoverRadius: 4, tension: 0.15, spanGaps: true }}
          ]
        }},
        options: {{
          responsive: true, maintainAspectRatio: false,
          interaction: {{ mode: 'index', intersect: false }},
          plugins: {{ legend: {{ position: 'top', labels: {{ boxWidth: 14, usePointStyle: true, padding: 14 }} }} }},
          scales: {{ x: {{ ticks: {{ maxTicksLimit: 8 }}, grid: {{ display: false }} }}, y: {{ position: 'right' }} }}
        }}
      }});
    }}

    chartInstances.twiiMa = createMaChart('twiiMaChart', CHART_DATA.twii_dates, CHART_DATA.twii_close, CHART_DATA.twii_ma5, CHART_DATA.twii_ma20, CHART_DATA.twii_ma60, '^TWII');

    function renderCompareChart(mode) {{
      if (chartInstances.twCompare) chartInstances.twCompare.destroy();
      const isDual = mode === 'dual';
      document.getElementById('compareSubText').textContent = isDual
        ? '雙軸價格對照：左軸 ^TWII（點）、右軸 TSM（美元）'
        : '標準化對照：以近 3 個月起始日為 0% 基準之累積漲跌幅（%）';

      chartInstances.twCompare = new Chart(document.getElementById('compareChart').getContext('2d'), {{
        type: 'line',
        data: {{
          labels: CHART_DATA.compare_dates,
          datasets: [
            {{ label: isDual ? '^TWII 台灣加權指數 (左軸)' : '^TWII 累積漲跌幅 (%)', data: isDual ? CHART_DATA.compare_twii_close : CHART_DATA.compare_twii_pct, borderColor: '#38bdf8', borderWidth: 2.2, pointRadius: 0, pointHoverRadius: 5, tension: 0.15, spanGaps: true, yAxisID: 'y' }},
            {{ label: isDual ? 'TSM 台積電 ADR (右軸 USD)' : 'TSM 台積電 ADR 累積漲跌幅 (%)', data: isDual ? CHART_DATA.compare_tsm_close : CHART_DATA.compare_tsm_pct, borderColor: '#f59e0b', borderWidth: 2.2, pointRadius: 0, pointHoverRadius: 5, tension: 0.15, spanGaps: true, yAxisID: isDual ? 'y1' : 'y' }}
          ]
        }},
        options: {{
          responsive: true, maintainAspectRatio: false,
          interaction: {{ mode: 'index', intersect: false }},
          plugins: {{ legend: {{ position: 'top', labels: {{ boxWidth: 14, usePointStyle: true, padding: 14 }} }} }},
          scales: {{
            x: {{ ticks: {{ maxTicksLimit: 8 }}, grid: {{ display: false }} }},
            y: {{ type: 'linear', position: 'left', ticks: {{ callback: (v) => isDual ? v.toLocaleString('en-US') : `${{v > 0 ? '+' : ''}}${{v}}%` }} }},
            y1: isDual ? {{ type: 'linear', position: 'right', grid: {{ drawOnChartArea: false }}, ticks: {{ color: '#f59e0b', callback: (v) => '$' + v.toFixed(0) }} }} : {{ display: false }}
          }}
        }}
      }});
    }}
    renderCompareChart('dual');

    function switchCompareMode(mode) {{
      document.getElementById('btnDualAxis').classList.toggle('active', mode === 'dual');
      document.getElementById('btnNormPct').classList.toggle('active', mode === 'pct');
      renderCompareChart(mode);
    }}

    // 歷史分數 vs. 大盤驗證圖
    chartInstances.history = new Chart(document.getElementById('historyChart').getContext('2d'), {{
      type: 'line',
      data: {{
        labels: CHART_DATA.hist_dates,
        datasets: [
          {{ label: '台股盤前分數', data: CHART_DATA.hist_tw_score, borderColor: '#22c55e', backgroundColor: 'rgba(34, 197, 94, 0.15)', borderWidth: 2.4, pointRadius: 4, tension: 0.2, yAxisID: 'y' }},
          {{ label: '美股科技分數', data: CHART_DATA.hist_tech_score, borderColor: '#38bdf8', borderWidth: 2.0, pointRadius: 4, tension: 0.2, yAxisID: 'y' }},
          {{ label: '^TWII 加權指數 (右軸)', data: CHART_DATA.hist_twii, borderColor: '#f59e0b', borderDash: [5, 4], borderWidth: 2.0, pointRadius: 4, tension: 0.2, yAxisID: 'y1' }}
        ]
      }},
      options: {{
        responsive: true, maintainAspectRatio: false,
        interaction: {{ mode: 'index', intersect: false }},
        plugins: {{ legend: {{ position: 'top', labels: {{ boxWidth: 14, usePointStyle: true, padding: 14 }} }} }},
        scales: {{
          x: {{ grid: {{ display: false }} }},
          y: {{ type: 'linear', position: 'left', min: 0, max: 100, ticks: {{ callback: (v) => v + ' 分' }} }},
          y1: {{ type: 'linear', position: 'right', grid: {{ drawOnChartArea: false }}, ticks: {{ color: '#f59e0b', callback: (v) => v.toLocaleString('en-US') }} }}
        }}
      }}
    }});

    let techChartsInitialized = false;
    function initTechCharts() {{
      if (techChartsInitialized) return;
      techChartsInitialized = true;
      chartInstances.qqqMa = createMaChart('qqqMaChart', CHART_DATA.qqq_dates, CHART_DATA.qqq_close, CHART_DATA.qqq_ma5, CHART_DATA.qqq_ma20, CHART_DATA.qqq_ma60, 'QQQ');

      const palette = {{ 'QQQ': '#38bdf8', '^SOX': '#a78bfa', 'NVDA': '#22c55e', 'AVGO': '#fb7185', 'TSM': '#f59e0b' }};
      const names = {{ 'QQQ': 'QQQ 納指100', '^SOX': '^SOX 費半', 'NVDA': 'NVDA 輝達', 'AVGO': 'AVGO 博通', 'TSM': 'TSM 台積電ADR' }};
      const datasets = Object.keys(palette).map(sym => ({{
        label: names[sym], data: CHART_DATA.tech_compare_pct[sym], borderColor: palette[sym],
        borderWidth: sym === 'QQQ' ? 2.4 : 1.9, pointRadius: 0, pointHoverRadius: 4, tension: 0.15, spanGaps: true
      }}));

      chartInstances.techCompare = new Chart(document.getElementById('techCompareChart').getContext('2d'), {{
        type: 'line',
        data: {{ labels: CHART_DATA.tech_compare_dates, datasets }},
        options: {{
          responsive: true, maintainAspectRatio: false,
          interaction: {{ mode: 'index', intersect: false }},
          plugins: {{ legend: {{ position: 'top', labels: {{ boxWidth: 14, usePointStyle: true, padding: 12 }} }} }},
          scales: {{ x: {{ ticks: {{ maxTicksLimit: 8 }}, grid: {{ display: false }} }}, y: {{ position: 'right', ticks: {{ callback: (v) => `${{v > 0 ? '+' : ''}}${{v}}%` }} }} }}
        }}
      }});
    }}

    function switchMainTab(tab) {{
      document.getElementById('tabBtnTw').classList.toggle('active', tab === 'tw');
      document.getElementById('tabBtnTech').classList.toggle('active', tab === 'tech');
      document.getElementById('pane-tw').classList.toggle('active', tab === 'tw');
      document.getElementById('pane-tech').classList.toggle('active', tab === 'tech');
      if (tab === 'tech') initTechCharts();
      Object.values(chartInstances).forEach(ch => {{ if (ch && ch.resize) ch.resize(); }});
    }}

    function filterNews(group, sentiment, btnEl) {{
      document.querySelectorAll(`[data-control-group="${{group}}"] .filter-btn`).forEach(b => b.classList.remove('active'));
      if (btnEl) btnEl.classList.add('active');
      document.querySelectorAll(`.news-item[data-group="${{group}}"]`).forEach(item => {{
        item.classList.toggle('hidden', !(sentiment === 'all' || item.dataset.sentiment === sentiment));
      }});
    }}
  </script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="生成台股盤前 × 美股科技 雙分頁多空推演儀表板")
    parser.add_argument("--open", action="store_true", help="生成完成後自動以預設瀏覽器開啟")
    args = parser.parse_args()

    now_tw = datetime.now(TW_TZ)
    today_tw = now_tw.date()
    today_str = today_tw.isoformat()
    updated_at = now_tw.strftime("%Y-%m-%d %H:%M:%S")
    print(f"=== 開始建置進階版「台股盤前 × 美股科技」儀表板 ({updated_at}) ===")

    indicator_symbols = {
        "^TWII", "2330.TW", "0050.TW",
        "QQQ", "^SOX", "TSM", "NVDA", "AVGO", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA",
    }
    all_symbols = sorted(
        indicator_symbols | {s["symbol"] for s in US_MACRO_SPECS} | {s["symbol"] for s in TECH_MACRO_SPECS}
    )

    print(f"[1/4] 平行抓取 {len(all_symbols)} 檔跨市場報價與技術指標 + 台指期夜盤...")
    market_data = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        fut_map = {ex.submit(fetch_symbol_history, sym, sym in indicator_symbols): sym for sym in all_symbols}
        txf_future = ex.submit(fetch_taifex_txf_night)
        for fut in concurrent.futures.as_completed(fut_map):
            sym = fut_map[fut]
            market_data[sym] = fut.result()
        txf_data = txf_future.result()

    print("[2/4] 平行抓取 6 組雙語財經、AI 科技與地緣政治 RSS + 未來重大事件日曆...")
    news_data = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        fut_map = {ex.submit(fetch_google_news_rss, cfg["url"], cfg["lang"], cfg["limit"]): key for key, cfg in RSS_FEEDS.items()}
        events_future = ex.submit(collect_upcoming_events, today_tw)
        for fut in concurrent.futures.as_completed(fut_map):
            key = fut_map[fut]
            try:
                news_data[key] = fut.result()
            except Exception as exc:
                print(f"  [警告] {RSS_FEEDS[key]['name']} 抓取失敗：{exc}")
                news_data[key] = []
        upcoming_events = events_future.result()

    print("[3/4] 計算雙市場多空模型、台美橋樑指標與短線過熱溫度...")
    geo_news = news_data["geo_zh"] + news_data["geo_en"]
    geo_info = evaluate_geo_risk(market_data, geo_news)
    bridge = compute_bridge_metrics(market_data, txf_data)
    tw_overheat = evaluate_overheat(market_data, ["^TWII", "2330.TW", "0050.TW"])
    tech_overheat = evaluate_overheat(market_data, ["QQQ"] + [s["symbol"] for s in TECH_LEADER_SPECS])

    tw_model = compute_tw_model(market_data, news_data["zh"], news_data["en"], geo_info)
    tech_model = compute_us_tech_model(market_data, news_data["tech_zh"], news_data["tech_en"], geo_info)

    tw_bullets = generate_tw_bullets(market_data, news_data["zh"], news_data["en"], geo_news, tw_model, bridge, tw_overheat)
    tech_bullets = generate_us_tech_bullets(market_data, news_data["tech_zh"], news_data["tech_en"], tech_model, tech_overheat)

    print("[4/4] 寫入歷史建冊 (outlook_history.json / .csv) 並生成互動式網頁...")
    history_records = update_history_log(
        today_str, updated_at, tw_model, tech_model, market_data, bridge, tw_overheat, tech_overheat
    )
    chart_payload = build_chart_payload(market_data, history_records)

    html_content = render_html(
        updated_at=updated_at,
        market_data=market_data,
        news_data=news_data,
        tw_model=tw_model,
        tech_model=tech_model,
        tw_bullets=tw_bullets,
        tech_bullets=tech_bullets,
        bridge=bridge,
        tw_overheat=tw_overheat,
        tech_overheat=tech_overheat,
        events=upcoming_events,
        history_records=history_records,
        chart_payload=chart_payload,
    )

    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(html_content)

    print("\n=== 進階版雙市場盤前推演摘要 ===")
    print(f"🇹🇼 台股盤前：{tw_model['composite_score']} / 100 分 {tw_model['signal_label']}｜過熱：{tw_overheat['level_label']}")
    print(f"🇺🇸 美股科技：{tech_model['composite_score']} / 100 分 {tech_model['signal_label']}｜過熱：{tech_overheat['level_label']}")
    print(f"🌉 台美橋樑：TSM ADR 換算 {bridge['adr_implied_twd']:,.1f} 元（溢價 {bridge['adr_premium_pct']:+.2f}%）｜夜盤 {bridge['txf']['close'] if bridge['txf']['available'] else 'N/A'}")
    print(f"📅 近期事件：{len(upcoming_events)} 筆｜📚 歷史建冊：已累積 {len(history_records)} 天")
    print(f"已成功輸出：{OUTPUT_HTML}")

    if args.open:
        webbrowser.open(pathlib.Path(OUTPUT_HTML).as_uri())


if __name__ == "__main__":
    main()
