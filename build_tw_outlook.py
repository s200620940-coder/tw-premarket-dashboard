#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
台股盤前 × 美股科技 雙分頁多空推演儀表板 (build_tw_outlook.py)

v2.0 量化架構規格：
1. 盤前時間鎖與模式切換：台灣時間 08:30 前為「盤前模式」並鎖定 history/YYYY-MM-DD.json；
   08:30 後為「盤中／盤後參考模式」，絕不覆蓋當日已鎖定盤前訊號；隔日自動回補台股實際開盤跳空與收盤漲跌。
2. 四維度評分權重（抽離至 config.json）：
   - 隔夜先行 (40%)：TSM, ^SOX, ^IXIC, ^GSPC, ^VIX, TWD=X, NQ=F, ES=F, TSM ADR 隱含價與溢價率, 台指期夜盤
   - 台股籌碼面 (25%)：TWSE 三大法人現貨買賣超 + TAIFEX 外資台指期未平倉淨口數與單日變化
   - 技術位階與壓力 (20%)：MA5 / MA20 / MA60 / 14日 RSI 與開高撞下彎月/季線「開高遇壓」警示
   - 財經事件與新聞 (15%)：近 48 小時新聞過濾 + 標題相似度事件去重聚類 + 地緣政治白名單與獨立風險燈號（調降信心度，不直接扣分）
3. 升級前端「盤前決策卡」UI 與可摺疊「歷史訊號追蹤表（近 30 天）」。
"""

import argparse
import calendar
import concurrent.futures
import email.utils
import glob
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
    required = ["pandas", "yfinance", "requests"]
    missing = []
    for pkg in required:
        try:
            __import__(pkg)
        except ImportError:
            missing.append(pkg)
    if missing:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--user", *missing])


ensure_packages()

import pandas as pd  # noqa: E402
import requests  # noqa: E402
import yfinance as yf  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
HISTORY_DIR = os.path.join(BASE_DIR, "history")
OUTPUT_HTML = os.path.join(BASE_DIR, "tw_premarket_dashboard.html")
EVENTS_JSON = os.path.join(BASE_DIR, "events_calendar.json")
TW_TZ = timezone(timedelta(hours=8))


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


CFG = load_config()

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
        "name": "中文地緣政治與總經風險",
        "url": "https://news.google.com/rss/search?q=台海+OR+中東+OR+戰爭+OR+關稅+OR+制裁+OR+油價+OR+地緣政治&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
        "limit": 8,
        "lang": "zh",
    },
    "geo_en": {
        "name": "英文地緣政治與總經風險",
        "url": 'https://news.google.com/rss/search?q=geopolitics+OR+war+OR+sanctions+OR+tariffs+OR+"Taiwan+Strait"+OR+"Middle+East"+OR+"oil+prices"&hl=en-US&gl=US&ceid=US:en',
        "limit": 8,
        "lang": "en",
    },
}

US_MACRO_SPECS = [
    {"symbol": "TSM", "name": "台積電 ADR", "unit": "USD", "decimals": 2, "desc": "權值王領先指標"},
    {"symbol": "^SOX", "name": "費城半導體指數", "unit": "點", "decimals": 2, "desc": "全球半導體風向球"},
    {"symbol": "NQ=F", "name": "小那斯達克期貨", "unit": "點", "decimals": 2, "desc": "美股盤後與亞盤電子盤"},
    {"symbol": "ES=F", "name": "小標普 500 期貨", "unit": "點", "decimals": 2, "desc": "美股大盤電子盤期貨"},
    {"symbol": "^IXIC", "name": "那斯達克指數", "unit": "點", "decimals": 2, "desc": "美國科技股現貨"},
    {"symbol": "^GSPC", "name": "標普 500 指數", "unit": "點", "decimals": 2, "desc": "美股大盤現貨基準"},
    {"symbol": "^VIX", "name": "VIX 恐慌指數", "unit": "點", "decimals": 2, "desc": "市場波動避險情緒"},
    {"symbol": "TWD=X", "name": "美元兌台幣匯率", "unit": "TWD", "decimals": 3, "desc": "升值利外資匯入"},
]

TW_BENCHMARK_SPECS = [
    {"symbol": "^TWII", "name": "台灣加權指數", "unit": "點", "decimals": 2},
    {"symbol": "2330.TW", "name": "台積電", "unit": "元", "decimals": 2},
    {"symbol": "0050.TW", "name": "元大台灣50", "unit": "元", "decimals": 2},
]

TECH_MACRO_SPECS = [
    {"symbol": "QQQ", "name": "納斯達克 100 ETF", "unit": "USD", "decimals": 2, "desc": "美股科技股核心指標"},
    {"symbol": "^SOX", "name": "費城半導體指數", "unit": "點", "decimals": 2, "desc": "AI 與晶片產業晴雨表"},
    {"symbol": "NQ=F", "name": "小那斯達克期貨", "unit": "點", "decimals": 2, "desc": "電子盤即時情緒"},
    {"symbol": "^TNX", "name": "美 10 年債殖利率", "unit": "%", "decimals": 2, "desc": "走高壓抑科技股估值"},
    {"symbol": "DX-Y.NYB", "name": "美元指數 (DXY)", "unit": "點", "decimals": 2, "desc": "強美元壓抑跨國科技獲利"},
    {"symbol": "^VIX", "name": "VIX 恐慌指數", "unit": "點", "decimals": 2, "desc": "高於 25 屬波動警戒"},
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
    "優於預期": 1.5, "超預期": 1.5, "看多": 1.5, "加碼": 1.2, "止跌": 1.2, "成長": 1.0,
    "翻紅": 1.2, "結盟": 1.2, "大單": 1.5, "追單": 1.5, "停火": 2.0, "和談": 1.8,
    "緩解": 1.4, "降溫": 1.3, "鬆綁": 1.5, "豁免": 1.5, "達成協議": 1.8,
}

ZH_BEAR_KEYWORDS = {
    "崩跌": 2.0, "暴跌": 2.0, "重挫": 2.0, "大跌": 1.8, "跳水": 1.8, "下殺": 1.8,
    "殺盤": 1.8, "血洗": 2.0, "跌停": 2.0, "股災": 2.0, "恐慌": 1.8, "跌逾": 1.5,
    "失守": 1.5, "跌破": 1.5, "收黑": 1.2, "走弱": 1.2, "走低": 1.2, "利空": 1.5,
    "升息": 1.5, "賣超": 1.3, "賣壓": 1.3, "下調": 1.3, "調降": 1.3, "悲觀": 1.2,
    "衝擊": 1.3, "衰退": 1.6, "通膨": 1.2, "關稅": 1.3, "制裁": 1.5, "禁令": 1.5,
    "警戒": 1.2, "避險": 1.0, "低於預期": 1.5, "不如預期": 1.5, "虧損": 1.4,
    "承壓": 1.2, "拉回": 1.0, "修正": 1.0, "看空": 1.5, "隱憂": 1.2, "翻黑": 1.2,
    "砍單": 1.8, "裁員": 1.3, "泡沫": 1.5, "戰爭": 2.0, "開戰": 2.2, "戰火": 1.8,
    "空襲": 2.0, "飛彈": 2.0, "軍演": 1.8, "台海危機": 2.2, "封鎖": 2.0, "衝突": 1.5,
    "貿易戰": 1.8, "晶片禁令": 2.0, "出口管制": 1.8, "油價暴漲": 1.8, "油價飆": 1.6,
}

EN_BULL_KEYWORDS = {
    "record high": 2.0, "all-time high": 2.0, "rate cut": 1.6, "rally": 1.8, "rallies": 1.8,
    "surge": 1.8, "surges": 1.8, "soar": 1.8, "jump": 1.5, "rebound": 1.5, "climb": 1.4,
    "gain": 1.3, "gains": 1.3, "higher": 1.2, "bullish": 1.5, "dovish": 1.5, "beat": 1.4,
    "beats": 1.4, "optimism": 1.3, "boost": 1.3, "outperform": 1.4, "upgrade": 1.4,
    "strong": 1.1, "growth": 1.0, "rise": 1.2, "upbeat": 1.3, "easing": 1.2, "breakout": 1.5,
    "ceasefire": 2.0, "truce": 2.0, "peace talks": 1.8, "de-escalation": 1.8, "tariff relief": 1.8,
}

EN_BEAR_KEYWORDS = {
    "rate hike": 1.6, "sell-off": 1.8, "selloff": 1.8, "plunge": 2.0, "crash": 2.0,
    "tumble": 1.8, "slump": 1.8, "drop": 1.5, "fall": 1.4, "falls": 1.4, "sink": 1.5,
    "slide": 1.4, "decline": 1.3, "lower": 1.2, "bearish": 1.5, "hawkish": 1.5, "miss": 1.4,
    "tariff": 1.4, "tariffs": 1.4, "inflation": 1.2, "downgrade": 1.5, "fear": 1.4,
    "recession": 1.8, "warning": 1.3, "loss": 1.3, "pressure": 1.2, "retreat": 1.2,
    "concern": 1.1, "ban": 1.4, "crackdown": 1.5, "bubble": 1.4, "antitrust": 1.4,
    "war": 2.0, "airstrike": 2.0, "missile": 2.0, "invasion": 2.2, "escalation": 1.8,
    "sanction": 1.6, "sanctions": 1.6, "blockade": 2.0, "export control": 1.8, "trade war": 1.8,
    "conflict": 1.5, "tensions": 1.4, "crisis": 1.6, "oil surge": 1.8,
}

HIGH_RISK_GEO_ZH = ("開戰", "空襲", "飛彈", "導彈", "軍演", "圍台", "台海危機", "封鎖", "開火", "交火", "荷莫茲海峽", "荷姆茲", "晶片管制", "半導體出口管制", "對台關稅", "美中貿易戰", "核威脅", "中東衝突", "俄烏戰爭")
HIGH_RISK_GEO_EN = ("airstrike", "airstrikes", "missile", "missiles", "invasion", "blockade", "military drill", "chip export ban", "semiconductor restriction", "tariff on china", "tariff on taiwan", "middle east conflict", "ukraine war", "hormuz", "taiwan strait")
EN_CAUTION_TURNS = ("problem", "risk", "weighs on", "falls", "warns", "despite", "but", "selloff", "tumbles", "warning", "slump", "pressure")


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
        raise RuntimeError(f"無法從 yfinance 取得 {symbol} 日線資料")

    df = df[["Open", "Close"]].dropna(subset=["Close"]).copy()
    df["DateStr"] = [str(idx)[:10] for idx in df.index]
    df = df.groupby("DateStr", as_index=True).agg({"Open": "first", "Close": "last"}).sort_index()

    try:
        intraday = tk.history(period="5d", interval="5m", auto_adjust=False)
        if intraday is None or intraday.empty:
            intraday = tk.history(period="5d", interval="1h", auto_adjust=False)
        if intraday is not None and not intraday.empty:
            intraday = intraday.dropna(subset=["Close"])
            if not intraday.empty:
                latest_intra_date = str(intraday.index[-1])[:10]
                latest_intra_close = float(intraday["Close"].iloc[-1])
                latest_intra_open = float(intraday["Open"].iloc[0]) if "Open" in intraday.columns else latest_intra_close
                md = getattr(tk, "history_metadata", None) or {}
                rmp = md.get("regularMarketPrice")
                if rmp is not None and not math.isnan(float(rmp)):
                    if abs(float(rmp) - latest_intra_close) / max(latest_intra_close, 1e-6) < 0.03:
                        latest_intra_close = float(rmp)
                if latest_intra_date > df.index[-1]:
                    df.loc[latest_intra_date] = {"Open": latest_intra_open, "Close": latest_intra_close}
                    df = df.sort_index()
    except Exception:
        pass

    if len(df) < 2:
        raise RuntimeError(f"{symbol} 有效交易日不足 2 筆")

    close_s = df["Close"]
    latest_date = df.index[-1]
    latest_close = float(close_s.iloc[-1])
    prev_close = float(close_s.iloc[-2])
    change = latest_close - prev_close
    pct_change = (change / prev_close) * 100.0 if prev_close != 0 else 0.0

    ma20_s = close_s.rolling(20).mean()
    ma20_latest = None if pd.isna(ma20_s.iloc[-1]) else round(float(ma20_s.iloc[-1]), 3)

    result = {
        "symbol": symbol,
        "date": latest_date,
        "close": latest_close,
        "prev_close": prev_close,
        "change": change,
        "pct_change": pct_change,
        "ma20": ma20_latest,
        "ohlc_map": {
            dt: {
                "open": None if pd.isna(row["Open"]) else round(float(row["Open"]), 2),
                "close": round(float(row["Close"]), 2),
            }
            for dt, row in df.tail(40).iterrows()
        },
    }

    if calc_indicators:
        ind_df = pd.DataFrame({"Close": close_s})
        ind_df["MA5"] = close_s.rolling(5).mean()
        ind_df["MA20"] = close_s.rolling(20).mean()
        ind_df["MA60"] = close_s.rolling(60).mean()
        ind_df["RSI14"] = compute_rsi_14(close_s)

        cutoff_dt = (datetime.strptime(latest_date, "%Y-%m-%d") - timedelta(days=92)).strftime("%Y-%m-%d")
        recent_df = ind_df[ind_df.index >= cutoff_dt].copy()
        if len(recent_df) < 20:
            recent_df = ind_df.tail(65).copy()

        def sv(v):
            return None if pd.isna(v) else round(float(v), 2)

        last_row = ind_df.iloc[-1]
        prev_row = ind_df.iloc[-2]
        result["ma5"] = sv(last_row["MA5"])
        result["ma20"] = sv(last_row["MA20"])
        result["ma60"] = sv(last_row["MA60"])
        result["ma20_slope"] = round(float(last_row["MA20"] - prev_row["MA20"]), 2) if (not pd.isna(last_row["MA20"]) and not pd.isna(prev_row["MA20"])) else 0.0
        result["ma60_slope"] = round(float(last_row["MA60"] - prev_row["MA60"]), 2) if (not pd.isna(last_row["MA60"]) and not pd.isna(prev_row["MA60"])) else 0.0
        result["rsi14"] = sv(last_row["RSI14"])
        result["bias20"] = round(((latest_close / float(last_row["MA20"])) - 1.0) * 100.0, 2) if (not pd.isna(last_row["MA20"]) and float(last_row["MA20"]) > 0) else None
        result["history"] = [
            {"date": dt, "close": round(float(r["Close"]), 2), "ma5": sv(r["MA5"]), "ma20": sv(r["MA20"]), "ma60": sv(r["MA60"]), "rsi14": sv(r["RSI14"])}
            for dt, r in recent_df.iterrows()
        ]
    return result


# ==================== 籌碼面爬蟲 (TWSE + TAIFEX 官方 JSON) ====================
def fetch_twse_institutional() -> dict:
    """抓取 TWSE 三大法人現貨買賣超 (BFI82U)，回傳億元數值。"""
    try:
        r = requests.get("https://www.twse.com.tw/rwd/zh/fund/BFI82U?response=json", headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
        r.raise_for_status()
        j = r.json()
        if j.get("stat") != "OK" or not j.get("data"):
            return {"available": False}
        dt_raw = str(j.get("date", ""))
        dt_fmt = f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}" if len(dt_raw) == 8 else dt_raw

        foreign_net, trust_net, dealer_net = 0.0, 0.0, 0.0
        for row in j["data"]:
            name = str(row[0])
            net_val = float(str(row[3]).replace(",", "")) / 1e8  # 換算億元
            if "外資及陸資" in name:
                foreign_net += net_val
            elif "投信" in name:
                trust_net += net_val
            elif "自營商" in name:
                dealer_net += net_val

        return {
            "available": True,
            "date": dt_fmt,
            "foreign_bn": round(foreign_net, 2),
            "trust_bn": round(trust_net, 2),
            "dealer_bn": round(dealer_net, 2),
            "total_bn": round(foreign_net + trust_net + dealer_net, 2),
        }
    except Exception:
        return {"available": False}


def fetch_taifex_foreign_oi() -> dict:
    """抓取 TAIFEX 官方 OpenAPI 外資台指期未平倉淨口數與單日交易淨口數變化。"""
    try:
        url = "https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=12)
        r.raise_for_status()
        arr = r.json()
        for row in arr:
            if row.get("ContractCode") == "臺股期貨" and "外資" in str(row.get("Item", "")):
                dt_raw = str(row.get("Date", ""))
                dt_fmt = f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}" if len(dt_raw) == 8 else dt_raw
                oi_net = int(str(row.get("OpenInterest(Net)", "0")).replace(",", ""))
                day_chg = int(str(row.get("TradingVolume(Net)", "0")).replace(",", ""))
                return {
                    "available": True,
                    "date": dt_fmt,
                    "foreign_oi_net": oi_net,
                    "foreign_day_chg": day_chg,
                }
        return {"available": False}
    except Exception:
        return {"available": False}


def fetch_taifex_txf_night() -> dict:
    """抓取台灣期交所台指期夜盤近月報價。"""
    url = "https://mis.taifex.com.tw/futures/api/getQuoteList"
    headers = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json;charset=UTF-8"}
    for m_type, label in (("1", "台指期夜盤（盤後）"), ("0", "台指期近月（日盤）")):
        try:
            r = requests.post(
                url,
                json={"MarketType": m_type, "SymbolType": "F", "KindID": "1", "CID": "TXF", "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"},
                headers=headers,
                timeout=8,
            )
            r.raise_for_status()
            for q in r.json().get("RtData", {}).get("QuoteList", []):
                sym_id = q.get("SymbolID", "")
                last_s = str(q.get("CLastPrice", "")).strip()
                if sym_id.startswith("TXF") and not sym_id.endswith("-P") and "/" not in sym_id and last_s:
                    close_v = float(last_s)
                    if close_v > 0:
                        return {
                            "available": True,
                            "symbol": sym_id,
                            "session": label,
                            "close": close_v,
                            "change": float(str(q.get("CDiff", "0")).strip() or "0"),
                            "pct_change": float(str(q.get("CDiffRate", "0")).strip() or "0"),
                        }
        except Exception:
            continue
    return {"available": False, "symbol": "N/A", "session": "台指期夜盤", "close": None, "change": 0.0, "pct_change": 0.0}


# ==================== 新聞抓取、48 小時過濾、事件去重與地緣白名單 ====================
def title_tokens(title: str, lang: str) -> set:
    if lang == "zh":
        cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", title.lower())
        bigrams = {cleaned[i : i + 2] for i in range(max(0, len(cleaned) - 1))}
        return bigrams or {cleaned}
    words = set(re.findall(r"[a-z0-9]{3,}", title.lower()))
    stop = {"the", "and", "for", "with", "that", "from", "are", "this", "after", "over", "into", "amid"}
    return words - stop


def deduplicate_news(items: list, sim_threshold: float) -> list:
    """利用標題關鍵字 Jaccard 相似度將同一事件的多篇報導聚類去重。"""
    clusters = []
    for item in items:
        toks = title_tokens(item["title"], item["lang"])
        merged = False
        for cl in clusters:
            union = toks | cl["tokens"]
            sim = len(toks & cl["tokens"]) / len(union) if union else 0.0
            if sim >= sim_threshold:
                cl["merged_count"] += 1
                merged = True
                break
        if not merged:
            item_copy = dict(item)
            item_copy["merged_count"] = 1
            clusters.append({"item": item_copy, "tokens": toks})
    return [c["item"] for c in clusters]


def passes_geo_whitelist(title: str, lang: str) -> bool:
    if lang == "zh":
        return any(kw in title for kw in CFG["geo_whitelist_zh"])
    lower_t = title.lower()
    return any(kw in lower_t for kw in CFG["geo_whitelist_en"])


def score_news_title(title: str, lang: str) -> dict:
    bull_s, bear_s, high_geo = 0.0, 0.0, []
    if lang == "zh":
        for kw, w in ZH_BULL_KEYWORDS.items():
            if kw in title:
                bull_s += w
        for kw, w in ZH_BEAR_KEYWORDS.items():
            if kw in title:
                bear_s += w
        high_geo = [kw for kw in HIGH_RISK_GEO_ZH if kw in title]
    else:
        lt = title.lower()
        for kw, w in EN_BULL_KEYWORDS.items():
            if re.search(r"\b" + re.escape(kw) + r"\b", lt):
                bull_s += w
        for kw, w in EN_BEAR_KEYWORDS.items():
            if re.search(r"\b" + re.escape(kw) + r"\b", lt):
                bear_s += w
        high_geo = [kw for kw in HIGH_RISK_GEO_EN if re.search(r"\b" + re.escape(kw) + r"\b", lt)]

        # V2.1 修正：英文標題同時出現正面詞與風險／轉折詞時，降級為 [中性] 或依風險詞數量扣分
        caution_hits = [cw for cw in EN_CAUTION_TURNS if re.search(r"\b" + re.escape(cw) + r"\b", lt)]
        if bull_s > 0 and caution_hits:
            if len(caution_hits) == 1 and bull_s >= bear_s:
                return {"label": "中性", "net_score": 0.0, "high_geo_hits": high_geo}
            bear_s += len(caution_hits) * 1.2
            if bull_s - bear_s > 0:
                return {"label": "中性", "net_score": 0.0, "high_geo_hits": high_geo}

    net = round(bull_s - bear_s, 2)
    label = "利多" if net > 0.2 else ("利空" if net < -0.2 else "中性")
    return {"label": label, "net_score": net, "high_geo_hits": high_geo}


def fetch_google_news_rss(url: str, lang: str, limit: int, now_tw: datetime, is_geo: bool = False) -> list:
    parsed = urllib.parse.urlsplit(url)
    safe_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.quote(parsed.query, safe="=&+"), parsed.fragment))
    req = urllib.request.Request(safe_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        root = ET.fromstring(resp.read())

    lookback_sec = CFG.get("news_lookback_hours", 48) * 3600
    now_ts = now_tw.timestamp()
    raw_items, seen = [], set()

    for elem in root.findall("./channel/item"):
        raw_title = (elem.findtext("title") or "").strip()
        link = (elem.findtext("link") or "").strip()
        pub_raw = (elem.findtext("pubDate") or "").strip()
        src_el = elem.find("source")
        source = (src_el.text or "").strip() if src_el is not None else ""
        if not raw_title or not link:
            continue

        clean_title = raw_title[: -(len(source) + 3)].strip() if (source and raw_title.endswith(f" - {source}")) else raw_title
        if clean_title.lower() in seen:
            continue
        seen.add(clean_title.lower())

        # 時間視窗過濾（預設僅保留近 48 小時內新聞，避免混雜過期舊聞）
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
                continue
        if pub_ts == 0.0 or (now_ts - pub_ts) > lookback_sec or pub_ts > now_ts + 3600:
            continue

        # 地緣政治白名單過濾
        if is_geo and not passes_geo_whitelist(clean_title, lang):
            continue

        sent = score_news_title(clean_title, lang)
        raw_items.append({
            "title": clean_title,
            "source": source or ("財經媒體" if lang == "zh" else "Global Media"),
            "link": link,
            "pub_time": pub_tw_str,
            "pub_ts": pub_ts,
            "lang": lang,
            **sent,
        })

    raw_items.sort(key=lambda x: x["pub_ts"], reverse=True)
    deduped = deduplicate_news(raw_items, CFG.get("news_dedup_similarity", 0.45))
    return deduped[:limit]


def calc_news_score(items: list) -> float:
    if not items:
        return 50.0
    # 去重後單一事件計分，並適度平滑避免輕易灌水到 100 分
    capped = sum(clamp(n["net_score"], -2.5, 2.5) for n in items)
    norm = clamp(capped / (max(len(items), 4) * 1.6), -1.0, 1.0)
    return round(50.0 + norm * 50.0, 1)


def stats_of_news(lst: list) -> dict:
    return {
        "total": len(lst),
        "bull": sum(1 for n in lst if n["label"] == "利多"),
        "bear": sum(1 for n in lst if n["label"] == "利空"),
        "neutral": sum(1 for n in lst if n["label"] == "中性"),
    }


# ==================== 四維度評分模型 (40% / 25% / 20% / 15%) ====================
def compute_tw_four_dim_model(
    market_data: dict,
    twse_inst: dict,
    taifex_oi: dict,
    txf_night: dict,
    zh_news: list,
    en_news: list,
    geo_news: list,
) -> dict:
    w = CFG["tw_weights"]
    ow = CFG["overnight_sub_weights"]

    # 1. 隔夜先行 (40%)
    overnight_raw = sum(
        (50.0 + clamp(market_data[s]["pct_change"] / 3.5, -1.0, 1.0) * 50.0) * wt
        for s, wt in ow.items()
    )
    vix_pct, vix_c = market_data["^VIX"]["pct_change"], market_data["^VIX"]["close"]
    vix_adj = (-min(15.0, (vix_pct - 4.0) * 1.1) if vix_pct >= 5.0 else (min(4.0, (abs(vix_pct) - 4.0) * 0.35) if vix_pct <= -5.0 else 0.0))
    if vix_c >= 25.0:
        vix_adj -= 3.0

    # TSM ADR 隱含換算價與溢價率
    tsm, twd, tsmc_tw, twii = market_data["TSM"], market_data["TWD=X"], market_data["2330.TW"], market_data["^TWII"]
    adr_implied = round((tsm["close"] * twd["close"]) / 5.0, 2)
    adr_prem_pct = round(((adr_implied / tsmc_tw["close"]) - 1.0) * 100.0, 2)
    prev_implied = (tsm["prev_close"] * twd["prev_close"]) / 5.0
    prev_prem_pct = ((prev_implied / tsmc_tw["prev_close"]) - 1.0) * 100.0
    prem_delta = round(adr_prem_pct - prev_prem_pct, 2)

    txf_adj = clamp(txf_night["pct_change"] * 2.5, -8.0, 8.0) if txf_night["available"] else 0.0
    overnight_score = round(clamp(overnight_raw + vix_adj + txf_adj, 0.0, 100.0), 1)

    # 預期開盤跳空區間估算
    est_gap_mid = (
        0.45 * txf_night["pct_change"] + 0.35 * (tsm["pct_change"] * 0.45) + 0.20 * market_data["NQ=F"]["pct_change"]
        if txf_night["available"]
        else 0.50 * (tsm["pct_change"] * 0.45) + 0.30 * (market_data["^SOX"]["pct_change"] * 0.30) + 0.20 * market_data["NQ=F"]["pct_change"]
    )
    gap_low = round(est_gap_mid - 0.30, 2)
    gap_high = round(est_gap_mid + 0.30, 2)
    expected_gap_str = f"{gap_low:+.2f}% ~ {gap_high:+.2f}%"

    # 2. 台股籌碼面 (25%)
    missing_sources = []
    if twse_inst["available"]:
        # 外資買賣超 (億元，±250億為滿分) + 投信 (±50億)
        spot_chip = 50.0 + clamp(twse_inst["foreign_bn"] / 250.0, -1.0, 1.0) * 35.0 + clamp(twse_inst["trust_bn"] / 50.0, -1.0, 1.0) * 15.0
    else:
        spot_chip = 50.0
        missing_sources.append("TWSE 三大法人現貨")

    if taifex_oi["available"]:
        # 外資台指期未平倉淨口數 (以 ±40000 口為基準) + 單日變化 (±5000 口)
        fut_chip = 50.0 + clamp(taifex_oi["foreign_oi_net"] / 50000.0, -1.0, 1.0) * 25.0 + clamp(taifex_oi["foreign_day_chg"] / 5000.0, -1.0, 1.0) * 25.0
    else:
        fut_chip = 50.0
        missing_sources.append("TAIFEX 外資期貨未平倉")

    chips_score = round(clamp(spot_chip * 0.55 + fut_chip * 0.45, 0.0, 100.0), 1)

    # 3. 技術位階與壓力 (20%)
    tw_c = twii["close"]
    tech_pts = 50.0
    for ma_k, bonus in (("ma5", 8.0), ("ma20", 12.0), ("ma60", 12.0)):
        if twii.get(ma_k) is not None:
            tech_pts += bonus if tw_c > twii[ma_k] else -bonus

    rsi_v = twii.get("rsi14") or 50.0
    if rsi_v >= 75:
        tech_pts -= 10.0  # 高檔過熱減分
    elif 50 <= rsi_v < 70:
        tech_pts += 8.0
    elif rsi_v <= 30:
        tech_pts += 5.0   # 超賣反彈契機
    else:
        tech_pts -= 5.0

    # V2.1：用預期開盤區間上緣檢查是否涵蓋或逼近上方 0.8% 以內的 MA20（月線）或 MA60（季線）
    dist_ma20 = round(((twii["ma20"] / tw_c) - 1.0) * 100.0, 2) if twii.get("ma20") else None
    dist_ma60 = round(((twii["ma60"] / tw_c) - 1.0) * 100.0, 2) if twii.get("ma60") else None
    est_open_high = tw_c * (1.0 + gap_high / 100.0)
    pressure_hits = []
    if twii.get("ma20") and twii["ma20"] > tw_c and est_open_high >= twii["ma20"] * 0.992:
        pressure_hits.append(f"月線（{twii['ma20']:,.0f} 點）")
    if twii.get("ma60") and twii["ma60"] > tw_c and est_open_high >= twii["ma60"] * 0.992:
        pressure_hits.append(f"季線（{twii['ma60']:,.0f} 點）")

    pressure_warning = ""
    if pressure_hits:
        pressure_warning = f"預期開盤位置逼近{'與'.join(pressure_hits)}反壓，慎防開高遇壓。"
        tech_pts -= 10.0

    technical_score = round(clamp(tech_pts, 0.0, 100.0), 1)

    # 4. 財經事件與新聞 (15%) — 已去重，地緣政治不扣分改為獨立風險燈號
    fin_news = zh_news + en_news
    news_score = calc_news_score(fin_news)

    # V2.1：只有出現實質軍事衝突、出口管制或重大對台/對中貿易制裁時才亮高風險；一般總經/貿易摩擦最多中度警戒
    geo_bear = sum(1 for n in geo_news if n["label"] == "利空")
    geo_high = [n for n in geo_news if n["high_geo_hits"]]
    if len(geo_high) >= 2:
        geo_level_key, geo_level_label = "high", "高風險（地緣衝突警戒）"
    elif len(geo_high) >= 1 or geo_bear >= 2:
        geo_level_key, geo_level_label = "medium", "中度警戒（留意波動）"
    else:
        geo_level_key, geo_level_label = "low", "低風險（相對平穩）"

    # 總分計算
    total_score = int(round(clamp(
        overnight_score * w["overnight"]
        + chips_score * w["chips"]
        + technical_score * w["technical"]
        + news_score * w["news"],
        0.0, 100.0,
    )))

    # 訊號分歧與信心度判定
    conflicts = []
    spot_us_avg = (market_data["^IXIC"]["pct_change"] + market_data["^GSPC"]["pct_change"]) / 2.0
    fut_us_avg = (market_data["NQ=F"]["pct_change"] + market_data["ES=F"]["pct_change"]) / 2.0
    if (spot_us_avg > 0.5 and fut_us_avg < -0.3) or (spot_us_avg < -0.5 and fut_us_avg > 0.3):
        conflicts.append("美股現貨與電子盤期貨方向矛盾")
    if (overnight_score >= 60 and chips_score <= 42) or (overnight_score <= 40 and chips_score >= 58):
        conflicts.append("隔夜美股與昨日台股法人籌碼背離")
    if (news_score >= 62 and chips_score <= 40) or (news_score <= 38 and chips_score >= 60):
        conflicts.append("新聞情緒與法人籌碼方向背離")
    if pressure_warning:
        conflicts.append("預期開高遇下彎均線反壓")

    # 信心度（高 / 中 / 低）
    conf_deduct = len(conflicts) + len(missing_sources) + (2 if geo_level_key == "high" else (1 if geo_level_key == "medium" else 0))
    if conf_deduct >= 3:
        confidence, conf_key = "低", "low"
    elif conf_deduct >= 1:
        confidence, conf_key = "中", "med"
    else:
        confidence, conf_key = "高", "high"

    # 三種正式結論：偏多 / 偏空 / 觀望／訊號分歧
    if len(conflicts) >= 2 or (CFG["signal_thresholds"]["bear_max"] < total_score < CFG["signal_thresholds"]["bull_min"]):
        conclusion, sig_key = "觀望／訊號分歧", "neutral"
    elif total_score >= CFG["signal_thresholds"]["bull_min"]:
        conclusion, sig_key = "偏多", "bull"
    else:
        conclusion, sig_key = "偏空", "bear"

    # 多空主要理由（各 1 句）與訊號失效條件
    bull_reason = (
        f"隔夜 TSM ADR {format_pct(tsm['pct_change'])}（溢價 {adr_prem_pct:+.2f}%）、費半 {format_pct(market_data['^SOX']['pct_change'])}，"
        + (f"外資現貨買超 {twse_inst['foreign_bn']:+.1f} 億。" if twse_inst["available"] and twse_inst["foreign_bn"] > 0 else f"小那期貨 {format_pct(market_data['NQ=F']['pct_change'])} 支撐多方氣氛。")
    )
    bear_reason = (
        (f"外資台指期未平倉淨空單 {taifex_oi['foreign_oi_net']:,} 口（單日 {taifex_oi['foreign_day_chg']:+,} 口）" if taifex_oi["available"] and taifex_oi["foreign_oi_net"] < 0 else f"VIX 報 {vix_c:.2f}")
        + (f"，且{pressure_warning}。" if pressure_warning else f"，地緣風險為「{geo_level_label}」。")
    )
    invalidation = (
        f"若開盤後跌破昨日加權收盤 {tw_c:,.0f} 點、或盤中電子盤 NQ=F 翻黑逾 0.5% 且外資期貨空單續增，則偏多訊號失效。"
        if sig_key == "bull"
        else f"若開盤強勢站穩 {tw_c:,.0f} 點並帶量突破上方均線，則觀望／偏空假設失效。"
    )

    return {
        "total_score": total_score,
        "conclusion": conclusion,
        "signal_key": sig_key,
        "confidence": confidence,
        "conf_key": conf_key,
        "conflicts": conflicts,
        "missing_sources": missing_sources,
        "expected_gap": expected_gap_str,
        "expected_gap_mid": round(est_gap_mid, 2),
        "pressure_warning": pressure_warning,
        "bull_reason": bull_reason,
        "bear_reason": bear_reason,
        "invalidation": invalidation,
        "sub_scores": {
            "overnight": overnight_score,
            "chips": chips_score,
            "technical": technical_score,
            "news": news_score,
        },
        "adr_implied": adr_implied,
        "adr_prem_pct": adr_prem_pct,
        "prem_delta": prem_delta,
        "dist_ma20": dist_ma20,
        "dist_ma60": dist_ma60,
        "geo_level_key": geo_level_key,
        "geo_level_label": geo_level_label,
        "fin_stats": stats_of_news(fin_news),
        "geo_stats": stats_of_news(geo_news),
    }


def compute_us_tech_model(market_data: dict, tech_zh: list, tech_en: list) -> dict:
    other_syms = ["AVGO", "TSM", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA"]
    other_avg = sum(market_data[s]["pct_change"] for s in other_syms) / len(other_syms)
    sub = lambda p, sc=3.5: 50.0 + clamp(p / sc, -1.0, 1.0) * 50.0
    raw = sub(market_data["QQQ"]["pct_change"], 3.0) * 0.25 + sub(market_data["^SOX"]["pct_change"], 3.8) * 0.25 + sub(market_data["NVDA"]["pct_change"], 4.5) * 0.20 + sub(other_avg, 3.0) * 0.30
    tnx_adj = -3.0 if market_data["^TNX"]["close"] >= 4.5 else 0.0
    m_score = round(clamp(raw + tnx_adj, 0.0, 100.0), 1)
    t_news = tech_zh + tech_en
    n_score = calc_news_score(t_news)
    total = int(round(clamp(m_score * 0.70 + n_score * 0.30, 0.0, 100.0)))
    conc, key = ("偏多", "bull") if total >= 60 else (("偏空", "bear") if total <= 39 else ("觀望／訊號分歧", "neutral"))
    return {"total_score": total, "market_score": m_score, "news_score": n_score, "conclusion": conc, "signal_key": key, "tech_stats": stats_of_news(t_news)}


# ==================== 盤前時間鎖與 history/YYYY-MM-DD.json 隔日回測回補 ====================
def manage_history_lock_and_backfill(now_tw: datetime, tw_model: dict, market_data: dict) -> tuple:
    os.makedirs(HISTORY_DIR, exist_ok=True)
    today_str = now_tw.date().isoformat()
    lock_hm = CFG.get("premarket_lock_time", "08:30")
    lock_h, lock_m = map(int, lock_hm.split(":"))
    is_premarket = (now_tw.hour, now_tw.minute) < (lock_h, lock_m)
    mode_label = f"盤前模式（{lock_hm} 前鎖定快照）" if is_premarket else f"盤中／盤後參考模式（已過 {lock_hm}，不覆蓋盤前鎖定）"

    today_file = os.path.join(HISTORY_DIR, f"{today_str}.json")
    existing_today = None
    if os.path.exists(today_file):
        try:
            with open(today_file, "r", encoding="utf-8") as f:
                existing_today = json.load(f)
        except Exception:
            existing_today = None

    snapshot = {
        "date": today_str,
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "locked_premarket": is_premarket,
        "direction": tw_model["conclusion"],
        "score": tw_model["total_score"],
        "confidence": tw_model["confidence"],
        "expected_gap": tw_model["expected_gap"],
        "sub_scores": tw_model["sub_scores"],
        "actual_gap_pct": None,
        "actual_close_pct": None,
        "hit": "⏳ 待結算",
    }

    # 規則：08:30 前寫入並鎖定；08:30 後若已有 locked_premarket 檔案，絕不覆蓋！
    if is_premarket or existing_today is None or not existing_today.get("locked_premarket"):
        with open(today_file, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, indent=2)
        locked_today = snapshot
    else:
        locked_today = existing_today

    # 隔日自動回補過去 30 天台股實際開盤跳空 % 與收盤漲跌 %
    twii_ohlc = market_data["^TWII"]["ohlc_map"]
    sorted_mkt_dates = sorted(twii_ohlc.keys())
    records = []

    for fp in sorted(glob.glob(os.path.join(HISTORY_DIR, "*.json")))[-30:]:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                rec = json.load(f)
        except Exception:
            continue

        d = rec.get("date")
        if d in twii_ohlc and rec.get("actual_close_pct") is None:
            idx = sorted_mkt_dates.index(d)
            if idx > 0:
                prev_c = twii_ohlc[sorted_mkt_dates[idx - 1]]["close"]
                day_o = twii_ohlc[d]["open"]
                day_c = twii_ohlc[d]["close"]
                if prev_c and day_c:
                    gap_p = round(((day_o / prev_c) - 1.0) * 100.0, 2) if day_o else None
                    chg_p = round(((day_c / prev_c) - 1.0) * 100.0, 2)
                    rec["actual_gap_pct"] = gap_p
                    rec["actual_close_pct"] = chg_p
                    if rec["direction"] == "偏多":
                        rec["hit"] = "✅ 命中" if chg_p > 0 else "❌ 失準"
                    elif rec["direction"] == "偏空":
                        rec["hit"] = "✅ 命中" if chg_p < 0 else "❌ 失準"
                    else:
                        rec["hit"] = "➖ 觀望"
                    with open(fp, "w", encoding="utf-8") as f:
                        json.dump(rec, f, ensure_ascii=False, indent=2)
        records.append(rec)

    return is_premarket, mode_label, locked_today, records


def nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    days = [w[weekday] for w in calendar.monthcalendar(year, month) if w[weekday] != 0]
    return date(year, month, days[n - 1])


def collect_upcoming_events(today_tw: date) -> list:
    events = []
    for off in range(0, 3):
        y = today_tw.year + (today_tw.month - 1 + off) // 12
        m = (today_tw.month - 1 + off) % 12 + 1
        events.append({"date": nth_weekday_of_month(y, m, calendar.WEDNESDAY, 3), "title": "台指期／選擇權月結算日", "category": "期權"})
        events.append({"date": nth_weekday_of_month(y, m, calendar.FRIDAY, 1), "title": "美國非農就業 (NFP)", "category": "總經"})
        if m in (3, 6, 9, 12):
            events.append({"date": nth_weekday_of_month(y, m, calendar.FRIDAY, 3), "title": "美股四巫日結算", "category": "美股"})
    if os.path.exists(EVENTS_JSON):
        try:
            for it in json.load(open(EVENTS_JSON, encoding="utf-8")):
                events.append({"date": datetime.strptime(it["date"], "%Y-%m-%d").date(), "title": it["title"], "category": it.get("category", "總經")})
        except Exception:
            pass
    for sym, lbl in (("TSM", "台積電財報法說"), ("NVDA", "輝達財報"), ("AAPL", "蘋果財報")):
        try:
            cal = yf.Ticker(sym).calendar
            if isinstance(cal, dict) and cal.get("Earnings Date"):
                ed = cal["Earnings Date"][0]
                ed = ed.date() if isinstance(ed, datetime) else ed
                if isinstance(ed, date):
                    events.append({"date": ed, "title": lbl, "category": "財報"})
        except Exception:
            pass
    uniq = {}
    for ev in events:
        dl = (ev["date"] - today_tw).days
        if 0 <= dl <= 45:
            uniq[(ev["date"].isoformat(), ev["title"])] = {"date": ev["date"].isoformat(), "days_left": dl, "title": ev["title"], "category": ev["category"]}
    arr = sorted(uniq.values(), key=lambda x: (x["days_left"], x["title"]))
    w14 = [e for e in arr if e["days_left"] <= 14]
    return w14 if len(w14) >= 3 else arr[:5]


def render_html(
    updated_at: str,
    is_premarket: bool,
    mode_label: str,
    locked_today: dict,
    history_records: list,
    market_data: dict,
    twse_inst: dict,
    taifex_oi: dict,
    txf_night: dict,
    news_data: dict,
    tw_model: dict,
    tech_model: dict,
    events: list,
) -> str:
    chg_cls = lambda v: "tw-up" if v > 0 else ("tw-down" if v < 0 else "tw-flat")
    fmt_s = lambda v, d=2: f"{'+' if v > 0 else ''}{v:,.{d}f}"

    # 事件倒數列
    ev_html = "".join(
        f'<div class="event-chip {"ev-urgent" if e["days_left"]<=3 else ("ev-soon" if e["days_left"]<=7 else "ev-normal")}">'
        f'<span class="ev-days mono">{"今天" if e["days_left"]==0 else "D-"+str(e["days_left"])}</span>'
        f'<span class="ev-cat">[{html.escape(e["category"])}]</span><span>{html.escape(e["title"])}</span>'
        f'<span class="ev-date mono">{e["date"]}</span></div>'
        for e in events[:5]
    )

    def macro_cards(specs):
        out = []
        for s in specs:
            d = market_data[s["symbol"]]
            dec = s["decimals"]
            arr = "▲" if d["pct_change"] > 0 else ("▼" if d["pct_change"] < 0 else "▬")
            out.append(
                f'<div class="metric-card"><div class="metric-header"><div><div class="metric-name">{html.escape(s["name"])}</div>'
                f'<div class="metric-symbol">{html.escape(s["symbol"])} · {html.escape(s["desc"])}</div></div>'
                f'<span class="date-chip">{d["date"]}</span></div>'
                f'<div class="metric-price mono">{d["close"]:,.{dec}f} <span class="unit">{s["unit"]}</span></div>'
                f'<div class="metric-change mono {chg_cls(d["pct_change"])}">{arr} {format_pct(d["pct_change"])} ({fmt_s(d["change"], dec)})</div></div>'
            )
        return "".join(out)

    def tech_cards(specs):
        out = []
        for s in specs:
            d = market_data[s["symbol"]]
            dec = s["decimals"]
            arr = "▲" if d["pct_change"] > 0 else ("▼" if d["pct_change"] < 0 else "▬")
            rsi = d.get("rsi14")
            rsi_h = f'<span class="rsi-tag {"rsi-hot" if rsi>=70 else ("rsi-cold" if rsi<=30 else "rsi-mid")}">{rsi:.1f}</span>' if rsi is not None else "N/A"
            out.append(
                f'<div class="tw-card"><div class="tw-card-top"><div><div class="metric-name">{html.escape(s["name"])} <span class="sym-inline">{s["symbol"]}</span></div>'
                f'<div class="metric-symbol">最新交易日：{d["date"]}</div></div></div>'
                f'<div class="tw-price-row"><div class="tw-price mono">{d["close"]:,.{dec}f} <span class="unit">{s["unit"]}</span></div>'
                f'<div class="metric-change mono {chg_cls(d["pct_change"])}">{arr} {format_pct(d["pct_change"])}</div></div>'
                f'<div class="ma-grid mono">'
                f'<div class="ma-item"><span class="ma-label">MA5</span><span>{d["ma5"]:,.{dec}f}</span></div>'
                f'<div class="ma-item"><span class="ma-label">MA20</span><span>{d["ma20"]:,.{dec}f}</span></div>'
                f'<div class="ma-item"><span class="ma-label">MA60</span><span>{d["ma60"]:,.{dec}f}</span></div>'
                f'<div class="ma-item"><span class="ma-label">14日 RSI</span><span>{rsi_h}</span></div></div></div>'
            )
        return "".join(out)

    def news_html(items, grp):
        if not items:
            return f'<div class="news-empty">近 {CFG["news_lookback_hours"]} 小時內無符合條件的新聞。</div>'
        rows = []
        for it in items:
            bcls, sattr = ("tag-bull", "bull") if it["label"] == "利多" else (("tag-bear", "bear") if it["label"] == "利空" else ("tag-neutral", "neutral"))
            m_pill = f'<span class="merge-pill">合併 {it["merged_count"]} 篇</span>' if it.get("merged_count", 1) > 1 else ""
            rows.append(
                f'<article class="news-item" data-group="{grp}" data-sentiment="{sattr}">'
                f'<div class="news-top"><div class="news-badges"><span class="news-badge {bcls}">[{it["label"]}]</span>{m_pill}</div>'
                f'<span class="news-meta">{html.escape(it["source"])} · <span class="mono">{it["pub_time"]}</span></span></div>'
                f'<a class="news-link" href="{html.escape(it["link"])}" target="_blank" rel="noopener noreferrer">{html.escape(it["title"])}</a></article>'
            )
        return "".join(rows)

    # 籌碼與橋樑卡片
    spot_txt = f"外資 {twse_inst['foreign_bn']:+.1f} 億｜投信 {twse_inst['trust_bn']:+.1f} 億｜合計 {twse_inst['total_bn']:+.1f} 億" if twse_inst["available"] else "N/A（TWSE 暫無資料）"
    oi_txt = f"外資淨口數 {taifex_oi['foreign_oi_net']:,} 口（單日 {taifex_oi['foreign_day_chg']:+,} 口）" if taifex_oi["available"] else "N/A（TAIFEX 暫無資料）"
    txf_txt = f"{txf_night['close']:,.0f} 點（{format_pct(txf_night['pct_change'])}）" if txf_night["available"] else "N/A"

    # 歷史訊號追蹤表
    hist_rows = []
    for r in reversed(history_records):
        ag = f"{r['actual_gap_pct']:+.2f}%" if r.get("actual_gap_pct") is not None else "⏳"
        ac = f"{r['actual_close_pct']:+.2f}%" if r.get("actual_close_pct") is not None else "⏳"
        hist_rows.append(
            f"<tr><td class='mono'>{r['date']}</td><td><strong>{html.escape(r['direction'])}</strong></td>"
            f"<td class='mono'>{r['score']}</td><td>{html.escape(r['confidence'])}</td>"
            f"<td class='mono'>{html.escape(r['expected_gap'])}</td><td class='mono'>{ag}</td>"
            f"<td class='mono'>{ac}</td><td>{html.escape(r.get('hit', '⏳ 待結算'))}</td></tr>"
        )

    # 圖表 JSON
    twii_h = market_data["^TWII"]["history"]
    qqq_h = market_data["QQQ"]["history"]
    chart_json = json.dumps({
        "twii_dates": [r["date"] for r in twii_h],
        "twii_close": [r["close"] for r in twii_h],
        "twii_ma5": [r["ma5"] for r in twii_h],
        "twii_ma20": [r["ma20"] for r in twii_h],
        "twii_ma60": [r["ma60"] for r in twii_h],
        "qqq_dates": [r["date"] for r in qqq_h],
        "qqq_close": [r["close"] for r in qqq_h],
        "qqq_ma5": [r["ma5"] for r in qqq_h],
        "qqq_ma20": [r["ma20"] for r in qqq_h],
        "qqq_ma60": [r["ma60"] for r in qqq_h],
    }, ensure_ascii=False).replace("</", "<\\/")

    sub = tw_model["sub_scores"]
    conflicts_html = (
        f'<div class="warn-box">⚠️ 訊號分歧提示：{"；".join(tw_model["conflicts"])}</div>' if tw_model["conflicts"] else ""
    )
    lock_note = (
        f'<div class="lock-banner">🔒 今日盤前鎖定快照：{locked_today["direction"]}（{locked_today["score"]} 分，信心度 {locked_today["confidence"]}）｜目前為盤中／盤後參考檢視，未覆蓋盤前紀錄。</div>'
        if (not is_premarket and locked_today.get("locked_premarket"))
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>台股盤前 × 美股科技 多空推演儀表板</title>
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@500;700&family=Noto+Sans+TC:wght@400;500;700;900&display=swap" rel="stylesheet" />
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
  <style>
    :root {{ --bg:#070d19;--card:#131e33;--bd:#22324f;--tx:#f1f5f9;--mu:#94a3b8;--up:#ff4d5a;--dn:#00d084;--bull:#22c55e;--neu:#facc15;--bear:#ef4444;--blue:#38bdf8; }}
    * {{ box-sizing:border-box;margin:0;padding:0; }}
    body {{ font-family:"Noto Sans TC","Microsoft JhengHei",sans-serif;background:radial-gradient(circle at 15% 0%,#101f3d,var(--bg) 55%);color:var(--tx);line-height:1.6;padding:20px 20px 48px; }}
    .mono {{ font-family:"JetBrains Mono",Consolas,monospace; }}
    .container {{ max-width:1400px;margin:0 auto;display:flex;flex-direction:column;gap:20px; }}
    .top-bar {{ display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;border-bottom:1px solid var(--bd);padding-bottom:14px; }}
    .brand h1 {{ font-size:1.5rem;font-weight:900; }}
    .mode-pill {{ display:inline-block;margin-top:4px;font-size:.78rem;font-weight:700;padding:3px 10px;border-radius:999px;background:{"rgba(34,197,94,.18)" if is_premarket else "rgba(56,189,248,.18)"};color:{"#86efac" if is_premarket else "#7dd3fc"};border:1px solid {"rgba(34,197,94,.4)" if is_premarket else "rgba(56,189,248,.4)"}; }}
    .update-badge {{ background:var(--card);border:1px solid var(--bd);padding:8px 14px;border-radius:10px;font-size:.84rem;color:var(--mu); }}
    .radar-btn {{ color:#22c55e;text-decoration:none;font-weight:700;border:1px solid #22c55e;padding:7px 14px;border-radius:10px; }}
    .events-bar {{ background:rgba(15,23,42,.85);border:1px solid rgba(56,189,248,.3);border-radius:12px;padding:12px 16px;display:flex;flex-direction:column;gap:8px; }}
    .events-list {{ display:flex;flex-wrap:wrap;gap:8px; }}
    .event-chip {{ display:inline-flex;align-items:center;gap:6px;padding:5px 10px;border-radius:8px;font-size:.8rem;border:1px solid var(--bd);background:rgba(19,30,51,.9); }}
    .ev-urgent {{ border-color:#ef4444;color:#fecaca; }} .ev-soon {{ border-color:#f59e0b;color:#fde68a; }}
    .ev-days {{ font-weight:700;padding:1px 6px;border-radius:5px;background:rgba(0,0,0,.35); }} .ev-cat {{ color:var(--blue);font-weight:700; }} .ev-date {{ color:#64748b;font-size:.74rem; }}
    .main-tabs {{ display:flex;gap:12px;background:rgba(13,22,40,.85);border:1px solid var(--bd);padding:8px;border-radius:14px; }}
    .main-tab-btn {{ flex:1;border:1px solid transparent;background:transparent;color:var(--mu);font-family:inherit;font-size:1rem;font-weight:700;padding:12px;border-radius:10px;cursor:pointer;display:flex;justify-content:center;align-items:center;gap:10px; }}
    .main-tab-btn.active {{ background:linear-gradient(135deg,#1b3158,#142544);border-color:var(--blue);color:#fff; }}
    .tab-pane {{ display:none;flex-direction:column;gap:20px; }} .tab-pane.active {{ display:flex; }}
    .lock-banner {{ background:rgba(56,189,248,.14);border:1px solid rgba(56,189,248,.4);color:#bae6fd;padding:10px 14px;border-radius:10px;font-size:.86rem; }}
    .decision-card {{ background:linear-gradient(145deg,#132038,#0d1628);border:1px solid var(--bd);border-radius:16px;padding:24px;display:grid;grid-template-columns:360px 1fr;gap:24px; }}
    .sig-box {{ background:rgba(7,13,25,.6);border:1px solid var(--bd);border-radius:14px;padding:20px;display:flex;flex-direction:column;gap:14px; }}
    .sig-bull .sig-title,.sig-bull .sc-num {{ color:var(--bull); }} .sig-neutral .sig-title,.sig-neutral .sc-num {{ color:var(--neu); }} .sig-bear .sig-title,.sig-bear .sc-num {{ color:var(--bear); }}
    .sig-title {{ font-size:1.6rem;font-weight:900; }} .sc-num {{ font-size:3rem;font-weight:700;line-height:1; }}
    .conf-row {{ display:flex;gap:8px;flex-wrap:wrap; }}
    .pill {{ font-size:.78rem;font-weight:700;padding:4px 10px;border-radius:8px;border:1px solid var(--bd); }}
    .c-high,.g-low {{ background:rgba(34,197,94,.16);color:#86efac;border-color:rgba(34,197,94,.4); }}
    .c-med,.g-medium {{ background:rgba(250,204,21,.16);color:#fde047;border-color:rgba(250,204,21,.4); }}
    .c-low,.g-high {{ background:rgba(239,68,68,.18);color:#fca5a5;border-color:rgba(239,68,68,.45); }}
    .dim-grid {{ display:grid;grid-template-columns:1fr 1fr;gap:8px; }}
    .dim-item {{ background:rgba(19,30,51,.85);border-radius:8px;padding:8px 10px;font-size:.78rem; }}
    .dim-item b {{ display:block;font-size:1.05rem;color:#fff; }}
    .aux-grid {{ display:flex;flex-direction:column;gap:10px; }}
    .aux-box {{ background:rgba(15,23,42,.7);border:1px solid rgba(34,50,79,.85);border-left:3px solid var(--blue);border-radius:10px;padding:10px 14px;font-size:.9rem; }}
    .aux-box.etf {{ border-left-color:#22c55e;background:rgba(34,197,94,.08);color:#dcfce7;font-size:.85rem; }}
    .warn-box {{ background:rgba(245,158,11,.15);border:1px solid rgba(245,158,11,.45);color:#fde68a;border-radius:10px;padding:10px 14px;font-size:.86rem;font-weight:700; }}
    .section-heading {{ font-size:1.06rem;font-weight:700;border-left:4px solid var(--blue);padding-left:10px; }}
    .bridge-grid,.tw-grid {{ display:grid;grid-template-columns:repeat(3,1fr);gap:14px; }}
    .metrics-grid-4 {{ display:grid;grid-template-columns:repeat(4,1fr);gap:14px; }}
    .metrics-grid-3 {{ display:grid;grid-template-columns:repeat(3,1fr);gap:14px; }}
    .metric-card,.tw-card,.bridge-card {{ background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:16px;display:flex;flex-direction:column;gap:8px; }}
    .bridge-card {{ border-color:rgba(56,189,248,.35); }}
    .metric-header,.tw-card-top,.tw-price-row {{ display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap; }}
    .metric-name {{ font-weight:700;font-size:.95rem; }} .metric-symbol {{ font-size:.74rem;color:#64748b; }}
    .date-chip {{ font-size:.68rem;color:var(--mu);background:rgba(15,23,42,.8);border:1px solid var(--bd);padding:2px 6px;border-radius:6px; }}
    .metric-price,.tw-price {{ font-size:1.38rem;font-weight:700; }} .unit {{ font-size:.74rem;color:#64748b; }}
    .metric-change {{ font-size:.85rem;font-weight:700;padding:3px 8px;border-radius:8px;width:fit-content; }}
    .tw-up {{ color:var(--up);background:rgba(255,77,90,.14); }} .tw-down {{ color:var(--dn);background:rgba(0,208,132,.14); }} .tw-flat {{ color:var(--mu); }}
    .ma-grid {{ display:grid;grid-template-columns:1fr 1fr;gap:8px;border-top:1px solid var(--bd);padding-top:10px;font-size:.8rem; }}
    .ma-item {{ background:rgba(7,13,25,.5);border-radius:8px;padding:6px 10px;display:flex;justify-content:space-between; }}
    .rsi-tag {{ padding:1px 6px;border-radius:6px;font-size:.74rem; }} .rsi-hot {{ background:rgba(255,77,90,.2);color:#ff7a84; }} .rsi-cold {{ background:rgba(0,208,132,.2);color:#4ade80; }} .rsi-mid {{ background:rgba(56,189,248,.18);color:#7dd3fc; }}
    .chart-card {{ background:var(--card);border:1px solid var(--bd);border-radius:16px;padding:18px; }}
    .chart-wrap {{ height:300px;position:relative;margin-top:10px; }}
    .news-grid {{ display:grid;grid-template-columns:1fr 1fr;gap:16px; }}
    .news-column {{ background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:16px;display:flex;flex-direction:column;gap:10px; }}
    .news-item {{ background:rgba(7,13,25,.5);border:1px solid rgba(34,50,79,.75);border-radius:10px;padding:10px 12px;display:flex;flex-direction:column;gap:5px; }}
    .news-top {{ display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap; }}
    .news-badges {{ display:inline-flex;gap:6px;align-items:center; }}
    .news-badge {{ font-size:.74rem;font-weight:700;padding:2px 7px;border-radius:6px; }}
    .tag-bull {{ background:rgba(255,77,90,.18);color:#ff6b76; }} .tag-bear {{ background:rgba(0,208,132,.18);color:#34d399; }} .tag-neutral {{ background:rgba(148,163,184,.16);color:#cbd5e1; }}
    .merge-pill {{ font-size:.7rem;padding:2px 6px;border-radius:6px;background:rgba(56,189,248,.16);color:#7dd3fc; }}
    .news-meta {{ font-size:.73rem;color:#64748b; }} .news-link {{ color:var(--tx);text-decoration:none;font-size:.9rem; }} .news-link:hover {{ color:var(--blue);text-decoration:underline; }}
    details.history-panel {{ background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:16px; }}
    details.history-panel summary {{ cursor:pointer;font-weight:700;font-size:1.04rem; }}
    .table-wrap {{ overflow-x:auto;margin-top:12px; }}
    table {{ width:100%;border-collapse:collapse;font-size:.84rem; }}
    th,td {{ padding:10px 12px;text-align:left;border-bottom:1px solid rgba(34,50,79,.7);white-space:nowrap; }}
    th {{ background:rgba(7,13,25,.65);color:var(--mu); }}
    footer {{ text-align:center;font-size:.78rem;color:#64748b;border-top:1px solid var(--bd);padding-top:16px; }}
    @media(max-width:1100px){{ .decision-card,.metrics-grid-4,.metrics-grid-3,.bridge-grid,.tw-grid,.news-grid{{ grid-template-columns:1fr; }} }}
  </style>
</head>
<body>
<div class="container">
  <header class="top-bar">
    <div class="brand">
      <h1>台股盤前 × 美股科技 多空推演儀表板</h1>
      <span class="mode-pill">{html.escape(mode_label)}</span>
    </div>
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
      <a class="radar-btn" href="holdings_radar.html">🎯 持股低檔買點雷達 ➜</a>
      <div class="update-badge">更新：<strong class="mono">{updated_at}</strong>（僅採近 {CFG['news_lookback_hours']} 小時新聞）</div>
    </div>
  </header>

  <section class="events-bar">
    <div style="font-size:.82rem;font-weight:700;color:var(--blue)">📅 未來重大事件倒數雷達</div>
    <div class="events-list">{ev_html}</div>
  </section>

  <nav class="main-tabs">
    <button class="main-tab-btn active" id="tabBtnTw" onclick="switchTab('tw')">🇹🇼 台股盤前決策（{tw_model['total_score']} 分 · {tw_model['conclusion']}）</button>
    <button class="main-tab-btn" id="tabBtnTech" onclick="switchTab('tech')">🇺🇸 美股科技多空（{tech_model['total_score']} 分 · {tech_model['conclusion']}）</button>
  </nav>

  <!-- ==================== 台股盤前分頁 ==================== -->
  <main class="tab-pane active" id="pane-tw">
    {lock_note}
    <section class="decision-card">
      <div class="sig-box sig-{tw_model['signal_key']}">
        <div>
          <div style="font-size:.78rem;color:var(--mu)">台股盤前正式結論</div>
          <div class="sig-title">{html.escape(tw_model['conclusion'])}</div>
        </div>
        <div style="display:flex;align-items:baseline;gap:8px">
          <span class="sc-num mono">{tw_model['total_score']}</span><span style="color:#64748b">/ 100 分</span>
        </div>
        <div class="conf-row">
          <span class="pill c-{tw_model['conf_key']}">信心度：{tw_model['confidence']}</span>
          <span class="pill g-{tw_model['geo_level_key']}">🌍 {html.escape(tw_model['geo_level_label'])}</span>
        </div>
        <div class="dim-grid mono">
          <div class="dim-item">隔夜先行 (40%)<b>{sub['overnight']:.1f} 分</b></div>
          <div class="dim-item">台股籌碼 (25%)<b>{sub['chips']:.1f} 分</b></div>
          <div class="dim-item">技術位階 (20%)<b>{sub['technical']:.1f} 分</b></div>
          <div class="dim-item">財經新聞 (15%)<b>{sub['news']:.1f} 分</b></div>
        </div>
      </div>

      <div class="aux-grid">
        {conflicts_html}
        <div class="aux-box"><strong>1. 預期開盤跳空區間：</strong><span class="mono" style="font-weight:700;color:#38bdf8">{html.escape(tw_model['expected_gap'])}</span></div>
        <div class="aux-box"><strong>2. 偏多理由：</strong>{html.escape(tw_model['bull_reason'])}<br><strong>　 偏空／風險理由：</strong>{html.escape(tw_model['bear_reason'])}</div>
        <div class="aux-box"><strong>3. 訊號失效條件：</strong>{html.escape(tw_model['invalidation'])}</div>
        <div class="aux-box etf"><strong>4. 持倉區隔提示：</strong>{html.escape(CFG['etf_disclaimer'])}</div>
      </div>
    </section>

    <section class="section-block">
      <h2 class="section-heading">台股籌碼面與台美橋樑指標（TWSE ＋ TAIFEX ＋ TSM ADR）</h2>
      <div class="bridge-grid">
        <div class="bridge-card">
          <div class="metric-name">TWSE 三大法人現貨買賣超</div>
          <div class="metric-symbol">資料日：{twse_inst.get('date', 'N/A')}</div>
          <div style="font-weight:700;color:#e0f2fe" class="mono">{html.escape(spot_txt)}</div>
        </div>
        <div class="bridge-card">
          <div class="metric-name">TAIFEX 外資台指期未平倉</div>
          <div class="metric-symbol">資料日：{taifex_oi.get('date', 'N/A')}</div>
          <div style="font-weight:700;color:#e0f2fe" class="mono">{html.escape(oi_txt)}</div>
        </div>
        <div class="bridge-card">
          <div class="metric-name">TSM ADR 隱含價 & 台指期夜盤</div>
          <div class="metric-symbol">1 ADR = 5 股台積電</div>
          <div class="mono" style="font-weight:700">換算 {tw_model['adr_implied']:,.1f} 元（溢價 {tw_model['adr_prem_pct']:+.2f}%）｜夜盤 {html.escape(txf_txt)}</div>
        </div>
      </div>
    </section>

    <section class="section-block">
      <h2 class="section-heading">隔夜美股現貨、電子盤期貨與匯率</h2>
      <div class="metrics-grid-4">{macro_cards(US_MACRO_SPECS)}</div>
    </section>

    <section class="section-block">
      <h2 class="section-heading">台股基準標的技術位階（MA5 / MA20 / MA60 / 14 日 RSI）</h2>
      <div class="tw-grid">{tech_cards(TW_BENCHMARK_SPECS)}</div>
    </section>

    <section class="chart-card">
      <div class="metric-name">^TWII 台灣加權指數近 3 個月與均線走勢</div>
      <div class="chart-wrap"><canvas id="twiiChart"></canvas></div>
    </section>

    <section class="section-block">
      <h2 class="section-heading">財經焦點新聞（近 {CFG['news_lookback_hours']} 小時內、已事件去重）</h2>
      <div class="news-grid">
        <div class="news-column"><div class="metric-name">中文財經焦點（{len(news_data['zh'])} 則）</div>{news_html(news_data['zh'], 'fin')}</div>
        <div class="news-column"><div class="metric-name">英文國際焦點（{len(news_data['en'])} 則）</div>{news_html(news_data['en'], 'fin')}</div>
      </div>
    </section>

    <section class="section-block">
      <h2 class="section-heading">地緣政治與總經風險雷達（僅保留經濟關聯白名單、獨立影響信心度）</h2>
      <div class="news-grid">
        <div class="news-column"><div class="metric-name">中文地緣與總經焦點（{len(news_data['geo_zh'])} 則）</div>{news_html(news_data['geo_zh'], 'geo')}</div>
        <div class="news-column"><div class="metric-name">英文地緣與總經焦點（{len(news_data['geo_en'])} 則）</div>{news_html(news_data['geo_en'], 'geo')}</div>
      </div>
    </section>
  </main>

  <!-- ==================== 美股科技分頁 ==================== -->
  <main class="tab-pane" id="pane-tech">
    <section class="bridge-card">
      <div class="metric-name">🇺🇸 美股科技綜合判定：{tech_model['conclusion']}（{tech_model['total_score']} / 100 分）</div>
      <div class="metric-symbol">科技盤勢與估值 {tech_model['market_score']} 分 × 70% ＋ AI 科技新聞 {tech_model['news_score']} 分 × 30%</div>
    </section>
    <div class="metrics-grid-3">{macro_cards(TECH_MACRO_SPECS)}</div>
    <div class="tw-grid">{tech_cards(TECH_LEADER_SPECS)}</div>
    <section class="chart-card">
      <div class="metric-name">QQQ 納斯達克 100 ETF 近 3 個月與均線走勢</div>
      <div class="chart-wrap"><canvas id="qqqChart"></canvas></div>
    </section>
    <div class="news-grid">
      <div class="news-column"><div class="metric-name">中文美股科技與 AI 焦點（{len(news_data['tech_zh'])} 則）</div>{news_html(news_data['tech_zh'], 'tech')}</div>
      <div class="news-column"><div class="metric-name">英文美股科技與 AI 焦點（{len(news_data['tech_en'])} 則）</div>{news_html(news_data['tech_en'], 'tech')}</div>
    </div>
  </main>

  <!-- ==================== 可摺疊歷史訊號追蹤表（回測地基） ==================== -->
  <details class="history-panel" open>
    <summary>📚 歷史訊號追蹤表（近 30 天盤前鎖定紀錄與隔日實際驗證，共 {len(history_records)} 筆）</summary>
    <div class="table-wrap">
      <table>
        <thead>
          <tr><th>日期</th><th>盤前方向</th><th>分數</th><th>信心度</th><th>預期跳空</th><th>實際開盤跳空</th><th>實際收盤漲跌</th><th>命中標記</th></tr>
        </thead>
        <tbody>{''.join(hist_rows)}</tbody>
      </table>
    </div>
  </details>

  <footer>資料來源：Yahoo Finance、TWSE 證交所、TAIFEX 期交所與 Google News RSS｜僅供量化與情緒研究參考，非投資建議。</footer>
</div>
<script>
  const CD = {chart_json};
  Chart.defaults.color = '#94a3b8';
  Chart.defaults.borderColor = 'rgba(34,50,79,.7)';
  function mkMa(id, dates, c, m5, m20, m60, pfx) {{
    return new Chart(document.getElementById(id), {{
      type:'line',
      data:{{ labels:dates, datasets:[
        {{ label:pfx+' 收盤', data:c, borderColor:'#38bdf8', backgroundColor:'rgba(56,189,248,.1)', fill:true, borderWidth:2.2, pointRadius:0, tension:.15, spanGaps:true }},
        {{ label:'MA5', data:m5, borderColor:'#facc15', borderWidth:1.4, pointRadius:0, tension:.15, spanGaps:true }},
        {{ label:'MA20', data:m20, borderColor:'#fb7185', borderWidth:1.5, pointRadius:0, tension:.15, spanGaps:true }},
        {{ label:'MA60', data:m60, borderColor:'#a78bfa', borderWidth:1.6, borderDash:[5,4], pointRadius:0, tension:.15, spanGaps:true }}
      ]}},
      options:{{ responsive:true, maintainAspectRatio:false, interaction:{{mode:'index',intersect:false}}, scales:{{ x:{{ticks:{{maxTicksLimit:8}},grid:{{display:false}}}}, y:{{position:'right'}} }} }}
    }});
  }}
  const chTw = mkMa('twiiChart', CD.twii_dates, CD.twii_close, CD.twii_ma5, CD.twii_ma20, CD.twii_ma60, '^TWII');
  let chQqq = null;
  function switchTab(t) {{
    document.getElementById('tabBtnTw').classList.toggle('active', t==='tw');
    document.getElementById('tabBtnTech').classList.toggle('active', t==='tech');
    document.getElementById('pane-tw').classList.toggle('active', t==='tw');
    document.getElementById('pane-tech').classList.toggle('active', t==='tech');
    if (t==='tech' && !chQqq) chQqq = mkMa('qqqChart', CD.qqq_dates, CD.qqq_close, CD.qqq_ma5, CD.qqq_ma20, CD.qqq_ma60, 'QQQ');
    if (chTw) chTw.resize(); if (chQqq) chQqq.resize();
  }}
</script>
</body>
</html>"""


def main() -> None:
    parser = argparse.ArgumentParser(description="生成台股盤前 × 美股科技 多空推演儀表板 v2.0")
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()

    now_tw = datetime.now(TW_TZ)
    updated_at = now_tw.strftime("%Y-%m-%d %H:%M:%S")
    print(f"=== 開始建置台股盤前多空推演儀表板 v2.0 ({updated_at}) ===")

    indicator_symbols = {"^TWII", "2330.TW", "0050.TW", "QQQ", "^SOX", "TSM", "NVDA", "AVGO", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA"}
    all_symbols = sorted(indicator_symbols | {s["symbol"] for s in US_MACRO_SPECS} | {s["symbol"] for s in TECH_MACRO_SPECS})

    market_data = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        f_mkt = {ex.submit(fetch_symbol_history, s, s in indicator_symbols): s for s in all_symbols}
        f_twse = ex.submit(fetch_twse_institutional)
        f_oi = ex.submit(fetch_taifex_foreign_oi)
        f_txf = ex.submit(fetch_taifex_txf_night)
        f_ev = ex.submit(collect_upcoming_events, now_tw.date())
        f_news = {ex.submit(fetch_google_news_rss, c["url"], c["lang"], c["limit"], now_tw, k.startswith("geo_")): k for k, c in RSS_FEEDS.items()}

        for fut, sym in f_mkt.items():
            market_data[sym] = fut.result()
        twse_inst = f_twse.result()
        taifex_oi = f_oi.result()
        txf_night = f_txf.result()
        events = f_ev.result()
        news_data = {}
        for fut, k in f_news.items():
            try:
                news_data[k] = fut.result()
            except Exception:
                news_data[k] = []

    tw_model = compute_tw_four_dim_model(market_data, twse_inst, taifex_oi, txf_night, news_data["zh"], news_data["en"], news_data["geo_zh"] + news_data["geo_en"])
    tech_model = compute_us_tech_model(market_data, news_data["tech_zh"], news_data["tech_en"])
    is_premarket, mode_label, locked_today, history_records = manage_history_lock_and_backfill(now_tw, tw_model, market_data)

    html_content = render_html(
        updated_at, is_premarket, mode_label, locked_today, history_records,
        market_data, twse_inst, taifex_oi, txf_night, news_data, tw_model, tech_model, events,
    )
    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(html_content)

    print(f"模式：{mode_label}")
    print(f"台股盤前：{tw_model['conclusion']}（{tw_model['total_score']} 分，信心度：{tw_model['confidence']}，預期跳空：{tw_model['expected_gap']}）")
    print(f"四維度：隔夜 {tw_model['sub_scores']['overnight']} / 籌碼 {tw_model['sub_scores']['chips']} / 技術 {tw_model['sub_scores']['technical']} / 新聞 {tw_model['sub_scores']['news']}")
    print(f"新聞則數（近 {CFG['news_lookback_hours']} 小時去重後）：中文財經 {len(news_data['zh'])}、英文財經 {len(news_data['en'])}、地緣 {len(news_data['geo_zh'])+len(news_data['geo_en'])}")
    print(f"已輸出：{OUTPUT_HTML} 與 history/{now_tw.date().isoformat()}.json")

    if args.open:
        webbrowser.open(pathlib.Path(OUTPUT_HTML).as_uri())


if __name__ == "__main__":
    main()
