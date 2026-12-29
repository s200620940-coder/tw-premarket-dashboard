#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
台股盤前 × 美股科技 雙分頁多空推演儀表板 (build_tw_outlook.py) — V2.2 數據與邏輯校準版

V2.2 校準重點：
1. 期貨換約污染偵測：ES=F / NQ=F 單日漲跌與現貨 ^GSPC / ^IXIC 差距 > 0.5% 時，標記「⚠️ 疑似換約價差」並改以現貨替代計分。
2. 拆解「開盤預期」與「開高後走勢傾向」，失效條件改以關鍵均線（MA20/MA60）或開盤價為基準，禁用昨收價。
3. 新聞層：去重後 < 4 則動態歸零並重分配權重；週一自動放寬至 96 小時；過濾農場文；高影響力事件加權；油價大漲強制判利空。
4. 地緣警戒改為相對近 30 天均值／標準差基準，避免常駐高風險。
5. TSM ADR 改採「當日溢價 − 近 20 日均溢價」；外資台指期未平倉改採歷史百分位＋單日變化評估。
6. 移除 NFP 簡易推算，改採校正後 events_calendar.json。
7. 歷史訊號追蹤表上方新增 MAE、非觀望方向準確率、出手率 3 大統計指標卡。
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
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone


def ensure_packages() -> None:
    import importlib.util
    required = ["pandas", "yfinance", "requests"]
    missing = [p for p in required if importlib.util.find_spec(p) is None]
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
MODEL_VERSION = "V2.4.1"
PARAM_VERSION = "V2.4-20261221"
FORWARD_START_DATE = "2026-12-22"

with open(CONFIG_PATH, "r", encoding="utf-8") as _f:
    CFG = json.load(_f)

RSS_FEEDS = {
    "zh": {"name": "中文財經焦點", "url": "https://news.google.com/rss/search?q=美股+費半+台積電+台股&hl=zh-TW&gl=TW&ceid=TW:zh-Hant", "limit": 10, "lang": "zh"},
    "en": {"name": "英文國際焦點", "url": "https://news.google.com/rss/search?q=US+stock+market+semiconductor+Fed&hl=en-US&gl=US&ceid=US:en", "limit": 10, "lang": "en"},
    "tech_zh": {"name": "中文美股科技與 AI 焦點", "url": "https://news.google.com/rss/search?q=輝達+OR+蘋果+OR+微軟+OR+AI晶片+OR+那斯達克+OR+美債殖利率&hl=zh-TW&gl=TW&ceid=TW:zh-Hant", "limit": 10, "lang": "zh"},
    "tech_en": {"name": "英文美股科技與 AI 焦點", "url": 'https://news.google.com/rss/search?q=(Nvidia+OR+Apple+OR+Microsoft+OR+"AI+chips"+OR+"Big+Tech"+OR+Broadcom)+(stock+OR+Nasdaq+OR+earnings+OR+semiconductor+OR+market)&hl=en-US&gl=US&ceid=US:en', "limit": 10, "lang": "en"},
    "geo_zh": {"name": "中文地緣政治與總經風險", "url": "https://news.google.com/rss/search?q=台海+OR+中東+OR+戰爭+OR+關稅+OR+制裁+OR+油價+OR+地緣政治&hl=zh-TW&gl=TW&ceid=TW:zh-Hant", "limit": 8, "lang": "zh"},
    "geo_en": {"name": "英文地緣政治與總經風險", "url": 'https://news.google.com/rss/search?q=geopolitics+OR+war+OR+sanctions+OR+tariffs+OR+"Taiwan+Strait"+OR+"Middle+East"+OR+"oil+prices"&hl=en-US&gl=US&ceid=US:en', "limit": 8, "lang": "en"},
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
    "創高": 1.8, "歷史新高": 2.0, "新高": 1.5, "反攻": 1.5, "反彈": 1.5, "勁揚": 1.5,
    "漲逾": 1.5, "突破": 1.3, "收紅": 1.2, "走揚": 1.2, "走強": 1.2, "利多": 1.5,
    "降息": 1.5, "買超": 1.3, "上調": 1.3, "樂觀": 1.2, "優於預期": 1.5, "超預期": 1.5,
    "停火": 2.0, "和談": 1.8, "緩解": 1.4, "鬆綁": 1.5, "豁免": 1.5, "達成協議": 1.8,
}

ZH_BEAR_KEYWORDS = {
    "崩跌": 2.0, "暴跌": 2.0, "重挫": 2.0, "大跌": 1.8, "跳水": 1.8, "下殺": 1.8,
    "恐慌": 1.8, "跌逾": 1.5, "失守": 1.5, "跌破": 1.5, "收黑": 1.2, "走弱": 1.2,
    "利空": 1.5, "升息": 1.5, "賣超": 1.3, "下調": 1.3, "衝擊": 1.3, "衰退": 1.6,
    "通膨": 1.2, "關稅": 1.3, "制裁": 1.5, "禁令": 1.5, "低於預期": 1.5, "承壓": 1.2,
    "砍單": 1.8, "戰爭": 2.0, "開戰": 2.2, "空襲": 2.0, "飛彈": 2.0, "軍演": 1.8,
    "台海危機": 2.2, "封鎖": 2.0, "衝突": 1.5, "貿易戰": 1.8, "晶片管制": 2.0, "出口管制": 1.8,
}

EN_BULL_KEYWORDS = {
    "record high": 2.0, "all-time high": 2.0, "rate cut": 1.6, "rally": 1.8, "rallies": 1.8,
    "surge": 1.8, "soar": 1.8, "jump": 1.5, "rebound": 1.5, "climb": 1.4, "gain": 1.3,
    "higher": 1.2, "bullish": 1.5, "dovish": 1.5, "beat": 1.4, "beats": 1.4, "optimism": 1.3,
    "boost": 1.3, "outperform": 1.4, "upgrade": 1.4, "strong": 1.1, "rise": 1.2, "ceasefire": 2.0,
}

EN_BEAR_KEYWORDS = {
    "rate hike": 1.6, "sell-off": 1.8, "selloff": 1.8, "plunge": 2.0, "crash": 2.0,
    "tumble": 1.8, "slump": 1.8, "drop": 1.5, "fall": 1.4, "falls": 1.4, "sink": 1.5,
    "slide": 1.4, "decline": 1.3, "bearish": 1.5, "hawkish": 1.5, "miss": 1.4, "tariff": 1.4,
    "tariffs": 1.4, "inflation": 1.2, "downgrade": 1.5, "fear": 1.4, "recession": 1.8,
    "warning": 1.3, "pressure": 1.2, "ban": 1.4, "crackdown": 1.5, "war": 2.0, "airstrike": 2.0,
    "missile": 2.0, "invasion": 2.2, "escalation": 1.8, "sanction": 1.6, "sanctions": 1.6,
    "blockade": 2.0, "export control": 1.8, "trade war": 1.8, "conflict": 1.5, "crisis": 1.6,
}

HIGH_RISK_GEO_ZH = ("開戰", "空襲", "飛彈", "導彈", "軍演", "圍台", "台海危機", "封鎖", "開火", "交火", "荷莫茲海峽", "荷姆茲", "晶片管制", "半導體出口管制", "對台關稅", "美中貿易戰", "核威脅", "中東衝突", "俄烏戰爭")
HIGH_RISK_GEO_EN = ("airstrike", "airstrikes", "missile", "missiles", "invasion", "blockade", "military drill", "chip export ban", "semiconductor restriction", "tariff on china", "tariff on taiwan", "middle east conflict", "ukraine war", "hormuz", "taiwan strait")
EN_CAUTION_TURNS = ("problem", "risk", "weighs on", "falls", "warns", "despite", "but", "selloff", "tumbles", "warning", "slump", "pressure")

# V2.2 垃圾農場文過濾清單與高影響力事件加權詞
SPAM_PATTERNS = ("prediction", "top 5 to buy", "top 3 to buy", "should you buy", "here's which one", "best stocks to buy", "stocks to buy now", "millionaire-maker")
HIGH_IMPACT_ZH = ("管制", "制裁", "關稅", "財報", "聯準會", "升息", "降息", "通膨", "CPI")
HIGH_IMPACT_EN = ("export ban", "restriction", "tariff", "tariffs", "earnings", "fed", "cpi", "sanctions")

# P1-3：7 條台股傳導路徑字典與明確排除詞（如純加密貨幣制裁、航空機隊等）
GEO_EXCLUDE_TERMS = ("庫幣", "kucoin", "binance", "hyperliquid", "crypto", "cryptocurrency", "bitcoin", "boeing", "airline", "panda", "熊貓", "加密貨幣", "虛擬貨幣")
POLITICAL_OPINION_TERMS = ("interview", "calls for peace", "opinion", "prediction", "think tank", "editorial", "commentary", "訪談", "呼籲", "智庫", "評論", "專欄")
OFFICIAL_POLICY_TERMS = ("senate", "congress", "white house", "commerce department", "bis", "treasury", "fomc", "federal reserve", "executive order", "legislation", "bill passed", "tariff takes effect", "參議院", "國會", "白宮", "商務部", "正式生效", "通過法案", "聯準會決議", "官方公告")
GEO_TRANSMISSION_PATHS = {
    "台灣半導體供應鏈": ("台積電", "tsmc", "台灣半導體", "半導體供應鏈", "taiwan chip", "taiwan semiconductor", "先進製程"),
    "美國科技與出口管制": ("晶片管制", "出口管制", "晶片禁令", "chip export", "export ban", "export control", "semiconductor restriction", "nvidia", "輝達", "對中關稅", "美中貿易戰", "tariff on china", "tariff on taiwan"),
    "能源及油價": ("油價", "原油", "opec", "oil", "crude", "荷莫茲", "荷姆茲", "hormuz", "中東衝突", "middle east conflict"),
    "航運及物流": ("紅海", "蘇伊士", "運價", "航運", "red sea", "shipping", "freight", "blockade", "封鎖"),
    "原物料供應": ("稀土", "銅價", "黃金", "金屬", "rare earth", "copper", "commodity", "grain"),
    "全球金融風險偏好": ("聯準會", "fed", "升息", "降息", "通膨", "cpi", "美債", "treasury", "trade war", "貿易戰", "recession", "衰退"),
    "台灣周邊安全": ("台海", "軍演", "圍台", "taiwan strait", "military drill", "兩岸衝突"),
}

# P1-2：重大事件旗標偵測規則 (類別名稱: (關鍵字清單, 市場影響理由))
MAJOR_EVENT_RULES = [
    ("美國半導體出口管制", ("晶片管制", "出口管制", "晶片禁令", "chip export", "export ban", "semiconductor restriction", "export control"), "直接衝擊 AI 晶片與台灣半導體供應鏈估值與訂單能見度"),
    ("美國關稅政策", ("對台關稅", "對中關稅", "美中貿易戰", "tariff on china", "tariff on taiwan", "new tariffs", "tariff hike"), "影響跨國科技硬體供應鏈成本與終端需求"),
    ("台灣半導體供應鏈政策", ("台積電", "tsmc", "台灣半導體", "taiwan semiconductor"), "直接牽動台股最大權值股與電子族群開盤定價"),
    ("重要科技財報／財測", ("nvidia earnings", "tsmc earnings", "micron earnings", "輝達財報", "台積電法說", "美光財報", "財測"), "牽動費城半導體與台股 AI 供應鏈短線方向"),
    ("Fed 重大政策", ("fomc", "fed cuts", "fed hikes", "powell", "聯準會利率", "鮑爾"), "左右美債殖利率與全球科技股估值倍數"),
    ("重大地緣衝突", ("台海危機", "圍台", "軍演", "空襲", "飛彈", "taiwan strait", "airstrike", "missile", "invasion", "blockade"), "引發全球資金避險與台股外資短線波動"),
    ("能源／航運供應衝擊", ("荷莫茲", "荷姆茲", "紅海危機", "油價暴漲", "hormuz", "red sea", "oil surge"), "推升通膨預期並衝擊能源進口國企業毛利"),
]


def classify_geo_path(title: str) -> str:
    """P1-3：回傳命中的台股傳導路徑名稱；無明確路徑或屬排除項目則回傳空字串。"""
    lt = title.lower()
    if any(ex in lt for ex in GEO_EXCLUDE_TERMS):
        return ""
    for path_name, kws in GEO_TRANSMISSION_PATHS.items():
        if any(kw in lt or kw in title for kw in kws):
            return path_name
    return ""


def detect_major_events(news_data: dict, audit_log: dict) -> list:
    """
    V2.4 P1 重大事件嚴格三分類：
    - 實際事件 / 政策預告（僅限官方行動與正式文件）：允許觸發 🚨 重大事件風險並強制降信心度
    - 政治評論（含 interview, calls for peace, opinion, Prediction, 訪談, 呼籲, 智庫）：不觸發警戒並寫入審計日誌
    """
    all_items = []
    for k in ("zh", "en", "tech_zh", "tech_en", "geo_zh", "geo_en"):
        all_items.extend(news_data.get(k, []))

    all_items.sort(key=lambda x: x.get("pub_ts", 0), reverse=True)
    deduped = deduplicate_news(all_items, 0.45)

    flags = []
    for it in deduped:
        t = it["title"]
        lt = t.lower()
        if any(ex in lt or ex in t for ex in GEO_EXCLUDE_TERMS):
            audit_log["counts"]["crypto_or_excluded"] += 1
            audit_log["excluded"].append({"title": t, "reason": "加密貨幣或排除清單"})
            continue

        # 政治評論過濾
        if any(op in lt or op in t for op in POLITICAL_OPINION_TERMS):
            audit_log["counts"]["political_opinion"] += 1
            audit_log["excluded"].append({"title": t, "reason": "政治評論／訪談／智庫"})
            continue

        for cat, kws, impact_reason in MAJOR_EVENT_RULES:
            if any((kw in lt or kw in t) for kw in kws):
                # 區分「實際事件」vs「政策預告（須含官方行動／正式文件詞）」
                is_actual = bool(it.get("high_geo_hits")) or any(w in lt or w in t for w in ("passed", "enacted", "takes effect", "imposed", "通過", "生效", "開戰", "空襲", "軍演", "財報公布"))
                is_official_policy = any(w in lt or w in t for w in OFFICIAL_POLICY_TERMS)
                if is_actual:
                    ev_class = "實際事件"
                elif is_official_policy:
                    ev_class = "政策預告"
                else:
                    audit_log["counts"]["non_official_policy"] += 1
                    audit_log["excluded"].append({"title": t, "reason": "非官方政策預告（僅媒體報導）"})
                    break

                flag_obj = {
                    "event_class": ev_class,
                    "category": cat,
                    "title": t,
                    "source": it["source"],
                    "pub_time": it["pub_time"],
                    "link": it["link"],
                    "impact": impact_reason,
                }
                flags.append(flag_obj)
                audit_log["flagged"].append(flag_obj)
                break
        if len(flags) >= 3:
            break
    return flags


def clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def format_pct(val: float) -> str:
    return f"{'+' if val > 0 else ''}{val:.2f}%"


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
    last_err = None
    for attempt in range(3):
        try:
            tk = yf.Ticker(symbol)
            period = "6mo" if calc_indicators else "2mo"
            df = tk.history(period=period, interval="1d", auto_adjust=False)
            if df is None or df.empty:
                raise RuntimeError(f"無法從 yfinance 取得 {symbol} 日線資料")
            break
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(0.6 * (attempt + 1))
            else:
                raise last_err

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

    close_s = df["Close"]
    latest_date = df.index[-1]
    latest_close = float(close_s.iloc[-1])
    prev_close = float(close_s.iloc[-2])
    change = latest_close - prev_close
    pct_change = (change / prev_close) * 100.0 if prev_close != 0 else 0.0

    result = {
        "symbol": symbol,
        "date": latest_date,
        "close": latest_close,
        "prev_close": prev_close,
        "change": change,
        "pct_change": pct_change,
        "close_map": {dt: round(float(v), 4) for dt, v in close_s.tail(45).items()},
        "ohlc_map": {dt: {"open": None if pd.isna(r["Open"]) else round(float(r["Open"]), 2), "close": round(float(r["Close"]), 2)} for dt, r in df.tail(90).iterrows()},
    }

    if calc_indicators:
        ind_df = pd.DataFrame({"Close": close_s})
        ind_df["MA5"] = close_s.rolling(5).mean()
        ind_df["MA20"] = close_s.rolling(20).mean()
        ind_df["MA60"] = close_s.rolling(60).mean()
        ind_df["RSI14"] = compute_rsi_14(close_s)
        cutoff_dt = (datetime.strptime(latest_date, "%Y-%m-%d") - timedelta(days=92)).strftime("%Y-%m-%d")
        recent_df = ind_df[ind_df.index >= cutoff_dt].copy()
        sv = lambda v: None if pd.isna(v) else round(float(v), 2)
        last_r = ind_df.iloc[-1]
        result["ma5"] = sv(last_r["MA5"])
        result["ma20"] = sv(last_r["MA20"])
        result["ma60"] = sv(last_r["MA60"])
        result["rsi14"] = sv(last_r["RSI14"])
        result["history"] = [
            {"date": dt, "close": round(float(r["Close"]), 2), "ma5": sv(r["MA5"]), "ma20": sv(r["MA20"]), "ma60": sv(r["MA60"]), "rsi14": sv(r["RSI14"])}
            for dt, r in recent_df.iterrows()
        ]
    return result


def fetch_twse_institutional() -> dict:
    try:
        r = requests.get("https://www.twse.com.tw/rwd/zh/fund/BFI82U?response=json", headers={"User-Agent": "Mozilla/5.0"}, timeout=12)
        r.raise_for_status()
        j = r.json()
        if j.get("stat") != "OK" or not j.get("data"):
            return {"available": False}
        dt_raw = str(j.get("date", ""))
        dt_fmt = f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}" if len(dt_raw) == 8 else dt_raw
        f_buy, f_sell, f_net, t_buy, t_sell, t_net, d_net = 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
        for row in j["data"]:
            name = str(row[0])
            b_v = float(str(row[1]).replace(",", "")) / 1e8
            s_v = float(str(row[2]).replace(",", "")) / 1e8
            n_v = float(str(row[3]).replace(",", "")) / 1e8
            if "外資及陸資" in name:
                f_buy += b_v
                f_sell += s_v
                f_net += n_v
            elif "投信" in name:
                t_buy += b_v
                t_sell += s_v
                t_net += n_v
            elif "自營商" in name:
                d_net += n_v
        return {
            "available": True, "date": dt_fmt,
            "foreign_buy_bn": round(f_buy, 1), "foreign_sell_bn": round(f_sell, 1), "foreign_bn": round(f_net, 2),
            "trust_buy_bn": round(t_buy, 1), "trust_sell_bn": round(t_sell, 1), "trust_bn": round(t_net, 2),
            "dealer_bn": round(d_net, 2), "total_bn": round(f_net + t_net + d_net, 2),
        }
    except Exception:
        return {"available": False}


def fetch_taifex_foreign_oi() -> dict:
    try:
        r = requests.get("https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate", headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=12)
        r.raise_for_status()
        for row in r.json():
            if row.get("ContractCode") == "臺股期貨" and "外資" in str(row.get("Item", "")):
                dt_raw = str(row.get("Date", ""))
                dt_fmt = f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}" if len(dt_raw) == 8 else dt_raw
                return {
                    "available": True,
                    "date": dt_fmt,
                    "foreign_oi_net": int(str(row.get("OpenInterest(Net)", "0")).replace(",", "")),
                    "foreign_day_chg": int(str(row.get("TradingVolume(Net)", "0")).replace(",", "")),
                }
        return {"available": False}
    except Exception:
        return {"available": False}


def fetch_taifex_txf_night(now_tw: datetime, twii_close: float = None, twii_pct: float = None, simulate_fail: bool = False) -> dict:
    """
    P0-1 夜盤資料來源防呆：
    - 嚴格只查詢 TAIFEX 盤後交易時段 (MarketType='1')，絕不靜默 fallback 至日盤或現貨。
    - 合約代碼須符合 ^TXF[A-Z]\\d-M$ 且時間戳落於盤後時段 (15:00~05:05)。
    - 保留最後抓取時間、來源與錯誤原因至 history/txf_night_log.json。
    """
    fetched_at = now_tw.strftime("%Y-%m-%d %H:%M:%S")
    source_name = "TAIFEX mis.taifex.com.tw getQuoteList (MarketType=1)"
    log_path = os.path.join(HISTORY_DIR, "txf_night_log.json")

    def save_log(payload: dict) -> dict:
        os.makedirs(HISTORY_DIR, exist_ok=True)
        try:
            with open(log_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return payload

    if simulate_fail:
        return save_log({
            "available": False, "symbol": "N/A", "session": "台指期夜盤", "close": None,
            "change": 0.0, "pct_change": 0.0, "market_date": None, "market_time": None,
            "source": source_name, "fetched_at": fetched_at, "error_reason": "模擬測試：夜盤 API 抓取失敗",
        })

    url = "https://mis.taifex.com.tw/futures/api/getQuoteList"
    headers = {"User-Agent": "Mozilla/5.0", "Content-Type": "application/json;charset=UTF-8"}
    try:
        r = requests.post(
            url,
            json={"MarketType": "1", "SymbolType": "F", "KindID": "1", "CID": "TXF", "ExpireMonth": "", "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"},
            headers=headers,
            timeout=10,
        )
        r.raise_for_status()
        quotes = r.json().get("RtData", {}).get("QuoteList", [])
        for q in quotes:
            sym_id = str(q.get("SymbolID", "")).strip()
            disp = str(q.get("DispCName", "")).strip()
            last_s = str(q.get("CLastPrice", "")).strip()
            cdate = str(q.get("CDate", "")).strip()
            ctime = str(q.get("CTime", "")).strip()

            # 嚴格驗證：標準盤後近月單式合約 (如 TXFA7-M)，排除現貨 (-P/-S) 與跨月價差 (/)
            if not re.match(r"^TXF[A-Z]\d-M$", sym_id) or "臺指期" not in disp or not last_s:
                continue
            cv = float(last_s)
            if cv <= 0:
                continue

            # 驗證時間戳為盤後時段 (150000~235959 或 000000~050500)
            if len(ctime) == 6 and ctime.isdigit():
                hhmm = int(ctime[:4])
                if not (hhmm >= 1500 or hhmm <= 505):
                    continue
            else:
                continue

            pct_v = float(str(q.get("CDiffRate", "0")).strip() or "0")
            ref_s = str(q.get("CRefPrice", "")).strip()
            ref_price = float(ref_s) if ref_s else round(cv - float(str(q.get("CDiff", "0")).strip() or "0"), 2)
            # 防呆：嚴禁與加權指數現貨價完全重疊
            if twii_close is not None and abs(cv - twii_close) < 0.5 and twii_pct is not None and abs(pct_v - twii_pct) < 0.02:
                return save_log({
                    "available": False, "symbol": "N/A", "session": "台指期夜盤", "close": None, "ref_price": None,
                    "change": 0.0, "pct_change": 0.0, "market_date": cdate, "market_time": ctime, "full_timestamp": "N/A",
                    "source": source_name, "fetched_at": fetched_at, "error_reason": "防呆拒收：回傳報價與加權現貨完全一致",
                })

            # 完整 Asia/Taipei 時間戳（若時間為凌晨 00:00~05:05，實際日曆日為 CDate + 1 天）
            if len(cdate) == 8 and cdate.isdigit():
                base_d = datetime.strptime(cdate, "%Y%m%d").date()
                actual_d = base_d + timedelta(days=1) if int(ctime[:2]) < 6 else base_d
                full_ts = f"{actual_d.isoformat()} {ctime[:2]}:{ctime[2:4]}:{ctime[4:6]}"
            else:
                full_ts = f"{cdate} {ctime}"

            return save_log({
                "available": True, "symbol": sym_id, "session": f"台指期夜盤（{disp}）",
                "close": cv, "ref_price": ref_price,
                "change": float(str(q.get("CDiff", "0")).strip() or "0"), "pct_change": pct_v,
                "market_date": cdate, "market_time": f"{ctime[:2]}:{ctime[2:4]}:{ctime[4:6]}",
                "full_timestamp": full_ts,
                "source": source_name, "fetched_at": fetched_at, "error_reason": None,
            })

        return save_log({
            "available": False, "symbol": "N/A", "session": "台指期夜盤", "close": None,
            "change": 0.0, "pct_change": 0.0, "market_date": None, "market_time": None,
            "source": source_name, "fetched_at": fetched_at, "error_reason": "查無有效盤後近月合約成交資料",
        })
    except Exception as exc:
        return save_log({
            "available": False, "symbol": "N/A", "session": "台指期夜盤", "close": None,
            "change": 0.0, "pct_change": 0.0, "market_date": None, "market_time": None,
            "source": source_name, "fetched_at": fetched_at, "error_reason": f"連線或解析錯誤：{exc}",
        })


# ==================== 新聞抓取（週一 96h、農場文過濾、油價反向、高影響力加權、去重） ====================
def title_tokens(title: str, lang: str) -> set:
    if lang == "zh":
        c = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", title.lower())
        return {c[i : i + 2] for i in range(max(0, len(c) - 1))} or {c}
    stop = {"the", "and", "for", "with", "that", "from", "are", "this", "after", "over", "into", "amid"}
    return set(re.findall(r"[a-z0-9]{3,}", title.lower())) - stop


def deduplicate_news(items: list, sim_threshold: float) -> list:
    clusters = []
    for item in items:
        toks = title_tokens(item["title"], item["lang"])
        merged = False
        for cl in clusters:
            u = toks | cl["tokens"]
            if u and (len(toks & cl["tokens"]) / len(u)) >= sim_threshold:
                cl["merged_count"] += 1
                merged = True
                break
        if not merged:
            ic = dict(item)
            ic["merged_count"] = 1
            clusters.append({"item": ic, "tokens": toks})
    return [c["item"] for c in clusters]


def passes_geo_whitelist(title: str, lang: str) -> bool:
    if lang == "zh":
        return any(kw in title for kw in CFG["geo_whitelist_zh"])
    lt = title.lower()
    return any(kw in lt for kw in CFG["geo_whitelist_en"])


def is_spam_article(title: str) -> bool:
    lt = title.lower()
    return any(p in lt for p in SPAM_PATTERNS)


def score_news_title(title: str, lang: str) -> dict:
    bull_s, bear_s, high_geo = 0.0, 0.0, []
    lt = title.lower()

    # V2.2 能源／油價反向邏輯：能源進口國遇到油價大漲應判利空
    is_oil = any(k in title for k in ("油價", "原油")) or any(re.search(r"\b" + k + r"\b", lt) for k in ("oil", "crude"))
    is_oil_surge = any(k in title for k in ("大漲", "飆", "暴漲", "狂飆")) or any(re.search(r"\b" + k + r"\b", lt) for k in ("surge", "surges", "jump", "jumps", "spike", "spikes", "soar", "rally"))
    if is_oil and is_oil_surge:
        hg = [kw for kw in (HIGH_RISK_GEO_ZH if lang == "zh" else HIGH_RISK_GEO_EN) if (kw in title if lang == "zh" else kw in lt)]
        return {"label": "利空", "net_score": -2.0, "high_geo_hits": hg, "high_impact": True}

    if lang == "zh":
        for kw, w in ZH_BULL_KEYWORDS.items():
            if kw in title:
                bull_s += w
        for kw, w in ZH_BEAR_KEYWORDS.items():
            if kw in title:
                bear_s += w
        high_geo = [kw for kw in HIGH_RISK_GEO_ZH if kw in title]
        high_impact = any(k in title for k in HIGH_IMPACT_ZH)
    else:
        for kw, w in EN_BULL_KEYWORDS.items():
            if re.search(r"\b" + re.escape(kw) + r"\b", lt):
                bull_s += w
        for kw, w in EN_BEAR_KEYWORDS.items():
            if re.search(r"\b" + re.escape(kw) + r"\b", lt):
                bear_s += w
        high_geo = [kw for kw in HIGH_RISK_GEO_EN if re.search(r"\b" + re.escape(kw) + r"\b", lt)]
        high_impact = any(re.search(r"\b" + re.escape(k) + r"\b", lt) for k in HIGH_IMPACT_EN)

        caution_hits = [cw for cw in EN_CAUTION_TURNS if re.search(r"\b" + re.escape(cw) + r"\b", lt)]
        if bull_s > 0 and caution_hits:
            if len(caution_hits) == 1 and bull_s >= bear_s:
                return {"label": "中性", "net_score": 0.0, "high_geo_hits": high_geo, "high_impact": high_impact}
            bear_s += len(caution_hits) * 1.2
            if bull_s - bear_s > 0:
                return {"label": "中性", "net_score": 0.0, "high_geo_hits": high_geo, "high_impact": high_impact}

    mult = 1.5 if high_impact else 1.0
    net = round((bull_s - bear_s) * mult, 2)
    label = "利多" if net > 0.2 else ("利空" if net < -0.2 else "中性")
    return {"label": label, "net_score": net, "high_geo_hits": high_geo, "high_impact": high_impact}


def fetch_google_news_rss(url: str, lang: str, limit: int, now_tw: datetime, lookback_hours: int, is_geo: bool = False, audit_counts: dict = None) -> list:
    parsed = urllib.parse.urlsplit(url)
    safe_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.quote(parsed.query, safe="=&+"), parsed.fragment))
    req = urllib.request.Request(safe_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        root = ET.fromstring(resp.read())

    lookback_sec = lookback_hours * 3600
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
            if audit_counts is not None:
                audit_counts["duplicate_exact"] += 1
            continue
        if is_spam_article(clean_title):
            if audit_counts is not None:
                audit_counts["spam_filtered"] += 1
            continue
        seen.add(clean_title.lower())

        pub_ts, pub_tw_str = 0.0, "未知時間"
        if pub_raw:
            try:
                dt = email.utils.parsedate_to_datetime(pub_raw)
                dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
                dt_tw = dt.astimezone(TW_TZ)
                pub_ts = dt_tw.timestamp()
                pub_tw_str = dt_tw.strftime("%Y-%m-%d %H:%M")
            except Exception:
                continue
        if pub_ts == 0.0 or (now_ts - pub_ts) > lookback_sec or pub_ts > now_ts + 3600:
            if audit_counts is not None:
                audit_counts["expired_time_window"] += 1
            continue

        if is_geo and not passes_geo_whitelist(clean_title, lang):
            if audit_counts is not None:
                audit_counts["geo_whitelist_filtered"] += 1
            continue

        sent = score_news_title(clean_title, lang)
        raw_items.append({"title": clean_title, "source": source or ("財經媒體" if lang == "zh" else "Global Media"), "link": link, "pub_time": pub_tw_str, "pub_ts": pub_ts, "lang": lang, **sent})

    raw_items.sort(key=lambda x: x["pub_ts"], reverse=True)
    deduped = deduplicate_news(raw_items, CFG.get("news_dedup_similarity", 0.45))
    if audit_counts is not None:
        audit_counts["dedup_merged"] += max(0, len(raw_items) - len(deduped))
    return deduped[:limit]


def calc_news_score(items: list) -> float:
    if not items:
        return 50.0
    capped = sum(clamp(n["net_score"], -3.0, 3.0) for n in items)
    return round(50.0 + clamp(capped / (max(len(items), 4) * 1.6), -1.0, 1.0) * 50.0, 1)


def load_recent_history_records(days: int = 90) -> list:
    if not os.path.exists(HISTORY_DIR):
        return []
    recs = []
    for fp in sorted(glob.glob(os.path.join(HISTORY_DIR, "*.json")))[-days:]:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                recs.append(json.load(f))
        except Exception:
            continue
    return recs


# ==================== V2.2 四維度評分模型 ====================
def compute_tw_v22_model(
    market_data: dict,
    twse_inst: dict,
    taifex_oi: dict,
    txf_night: dict,
    zh_news: list,
    en_news: list,
    geo_news: list,
    past_history: list,
) -> dict:
    # 1. 期貨換約污染偵測 (項目 1)
    rollover_flags = {}
    eff_pct = {s: market_data[s]["pct_change"] for s in ("TSM", "^SOX", "^IXIC", "^GSPC", "NQ=F", "ES=F")}
    if abs(market_data["ES=F"]["pct_change"] - market_data["^GSPC"]["pct_change"]) > 0.5:
        rollover_flags["ES=F"] = f"⚠️ 疑似換約價差（期貨 {format_pct(market_data['ES=F']['pct_change'])} vs 現貨 {format_pct(market_data['^GSPC']['pct_change'])}，改採現貨計分）"
        eff_pct["ES=F"] = market_data["^GSPC"]["pct_change"]
    if abs(market_data["NQ=F"]["pct_change"] - market_data["^IXIC"]["pct_change"]) > 0.5:
        rollover_flags["NQ=F"] = f"⚠️ 疑似換約價差（期貨 {format_pct(market_data['NQ=F']['pct_change'])} vs 現貨 {format_pct(market_data['^IXIC']['pct_change'])}，改採現貨計分）"
        eff_pct["NQ=F"] = market_data["^IXIC"]["pct_change"]

    ow = CFG["overnight_sub_weights"]
    overnight_raw = sum((50.0 + clamp(eff_pct[s] / 3.5, -1.0, 1.0) * 50.0) * wt for s, wt in ow.items())
    vix_pct, vix_c = market_data["^VIX"]["pct_change"], market_data["^VIX"]["close"]
    vix_adj = (-min(15.0, (vix_pct - 4.0) * 1.1) if vix_pct >= 5.0 else (min(4.0, (abs(vix_pct) - 4.0) * 0.35) if vix_pct <= -5.0 else 0.0))
    if vix_c >= 25.0:
        vix_adj -= 3.0

    # 項目 5：TSM ADR 溢價率 vs 近 20 日均溢價率
    tsm, twd, tsmc_tw, twii = market_data["TSM"], market_data["TWD=X"], market_data["2330.TW"], market_data["^TWII"]
    adr_implied = round((tsm["close"] * twd["close"]) / 5.0, 2)
    adr_prem_pct = round(((adr_implied / tsmc_tw["close"]) - 1.0) * 100.0, 2)

    common_dates = sorted(set(tsm["close_map"]) & set(twd["close_map"]) & set(tsmc_tw["close_map"]))[-20:]
    prem_series = [((tsm["close_map"][d] * twd["close_map"][d] / 5.0) / tsmc_tw["close_map"][d] - 1.0) * 100.0 for d in common_dates if tsmc_tw["close_map"][d] > 0]
    adr_prem_20d = round(sum(prem_series) / len(prem_series), 2) if prem_series else adr_prem_pct
    adr_prem_diff = round(adr_prem_pct - adr_prem_20d, 2)

    txf_adj = clamp(txf_night["pct_change"] * 2.5, -8.0, 8.0) if txf_night["available"] else 0.0
    overnight_score = round(clamp(overnight_raw + vix_adj + txf_adj, 0.0, 100.0), 1)

    # 預期開盤跳空區間（改採已排除換約污染的 eff_pct）
    est_gap_mid = (
        0.45 * txf_night["pct_change"] + 0.35 * (eff_pct["TSM"] * 0.45) + 0.20 * eff_pct["NQ=F"]
        if txf_night["available"]
        else 0.50 * (eff_pct["TSM"] * 0.45) + 0.30 * (eff_pct["^SOX"] * 0.30) + 0.20 * eff_pct["NQ=F"]
    )
    # P1-1：滾動樣本外 P70 動態區間半寬（嚴格只使用 today_str 之前的歷史誤差）
    today_str = datetime.now(TW_TZ).date().isoformat()
    past_errs = [
        abs(r["expected_gap_mid"] - r["actual_gap_pct"])
        for r in past_history
        if r.get("date", "") < today_str and r.get("expected_gap_mid") is not None and r.get("actual_gap_pct") is not None
    ]
    if len(past_errs) >= 5:
        se = sorted(past_errs)
        gap_half_w = round(max(0.30, se[min(len(se) - 1, int(len(se) * 0.70))]), 2)
    else:
        gap_half_w = 0.50
    gap_calibrated = len(past_errs) >= 15

    gap_low, gap_high = round(est_gap_mid - gap_half_w, 2), round(est_gap_mid + gap_half_w, 2)
    open_dir_lbl = "跳空開高" if est_gap_mid > 0.25 else ("跳空開低" if est_gap_mid < -0.25 else "平盤附近開出")
    expected_gap_str = f"{gap_low:+.2f}% ~ {gap_high:+.2f}%"

    # 2. 台股籌碼面 (25%) — 項目 5：外資未平倉改以歷史百分位 + 單日變化評估
    missing_sources = []
    if twse_inst["available"]:
        spot_chip = 50.0 + clamp(twse_inst["foreign_bn"] / 250.0, -1.0, 1.0) * 35.0 + clamp(twse_inst["trust_bn"] / 50.0, -1.0, 1.0) * 15.0
    else:
        spot_chip = 50.0
        missing_sources.append("TWSE 三大法人現貨")

    oi_pct_rank = None
    if taifex_oi["available"]:
        hist_ois = [r["foreign_oi_net"] for r in past_history if r.get("foreign_oi_net") is not None]
        cur_oi = taifex_oi["foreign_oi_net"]
        if len(hist_ois) >= 5:
            oi_pct_rank = round(sum(1 for x in hist_ois if x <= cur_oi) / len(hist_ois) * 100.0, 1)
            fut_level_s = oi_pct_rank
        else:
            fut_level_s = 50.0 + clamp(cur_oi / 60000.0, -1.0, 1.0) * 25.0
        fut_chg_s = 50.0 + clamp(taifex_oi["foreign_day_chg"] / 5000.0, -1.0, 1.0) * 50.0
        fut_chip = fut_level_s * 0.45 + fut_chg_s * 0.55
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
    tech_pts += (-10.0 if rsi_v >= 75 else (8.0 if 50 <= rsi_v < 70 else (5.0 if rsi_v <= 30 else -5.0)))

    est_open_high = tw_c * (1.0 + gap_high / 100.0)
    pressure_hits = []
    key_ma_name, key_ma_val = "月線 MA20", twii.get("ma20")
    if twii.get("ma20") and twii["ma20"] > tw_c and est_open_high >= twii["ma20"] * 0.992:
        pressure_hits.append(f"月線（{twii['ma20']:,.0f} 點）")
    if twii.get("ma60") and twii["ma60"] > tw_c and est_open_high >= twii["ma60"] * 0.992:
        pressure_hits.append(f"季線（{twii['ma60']:,.0f} 點）")
        if not twii.get("ma20") or twii["ma20"] <= tw_c:
            key_ma_name, key_ma_val = "季線 MA60", twii["ma60"]

    pressure_warning = f"預期開盤位置逼近{'與'.join(pressure_hits)}反壓，慎防開高遇壓。" if pressure_hits else ""
    if pressure_warning:
        tech_pts -= 10.0
    technical_score = round(clamp(tech_pts, 0.0, 100.0), 1)

    # 4. 財經新聞 (15%) — 項目 3：去重後 < 4 則動態歸零並重分配權重
    fin_news = zh_news + en_news
    news_sample_insufficient = len(fin_news) < 4
    w_base = CFG["tw_weights"]
    if news_sample_insufficient:
        non_news_sum = w_base["overnight"] + w_base["chips"] + w_base["technical"]
        eff_w = {
            "overnight": w_base["overnight"] / non_news_sum,
            "chips": w_base["chips"] / non_news_sum,
            "technical": w_base["technical"] / non_news_sum,
            "news": 0.0,
        }
        news_score = 50.0
    else:
        eff_w = dict(w_base)
        news_score = calc_news_score(fin_news)

    # P1-3：地緣政治改採 7 條台股傳導路徑分類；無路徑者移至國際新聞觀察區，不計入台股地緣風險統計
    geo_relevant, geo_other = [], []
    for n in geo_news:
        p = classify_geo_path(n["title"])
        nc = dict(n)
        nc["geo_path"] = p
        if p:
            geo_relevant.append(nc)
        else:
            geo_other.append(nc)

    geo_bear_cnt = sum(1 for n in geo_relevant if n["label"] == "利空")
    geo_high_cnt = sum(1 for n in geo_relevant if n["high_geo_hits"])
    hist_geo = [r["geo_bear_count"] for r in past_history[-30:] if r.get("geo_bear_count") is not None]
    if len(hist_geo) >= 5:
        g_mean = statistics.mean(hist_geo)
        g_std = statistics.pstdev(hist_geo) or 1.0
    else:
        g_mean, g_std = 4.0, 2.5

    if geo_high_cnt >= 2 and geo_bear_cnt > max(g_mean + g_std, g_mean * 1.5):
        geo_level_key, geo_level_label = "high", f"高風險（異常升溫：{geo_bear_cnt} 則 vs 30日均 {g_mean:.1f}）"
    elif geo_bear_cnt >= 1:
        geo_level_key, geo_level_label = "medium", f"常態警戒（背景風險：{geo_bear_cnt} 則 vs 30日均 {g_mean:.1f}）"
    else:
        geo_level_key, geo_level_label = "low", "低風險（無台股傳導地緣利空）"

    total_score = int(round(clamp(
        overnight_score * eff_w["overnight"] + chips_score * eff_w["chips"] + technical_score * eff_w["technical"] + news_score * eff_w["news"],
        0.0, 100.0,
    )))

    # 盤中走勢傾向（籌碼 + 技術位階決定）
    intraday_score = chips_score * 0.55 + technical_score * 0.45
    if intraday_score >= 60 and not pressure_warning:
        intraday_bias = "偏多（量價與籌碼支持續攻）"
    elif intraday_score <= 40:
        intraday_bias = "偏空／震盪防壓（籌碼與均線反壓較重）"
    else:
        intraday_bias = "觀望（開高震盪防壓）" if pressure_warning else "觀望（區間整理）"

    conflicts = []
    if rollover_flags:
        conflicts.append("美股期貨偵測到換約價差，已自動改採現貨校準")
    if (overnight_score >= 60 and chips_score <= 45) or (overnight_score <= 40 and chips_score >= 55):
        conflicts.append("隔夜美股與昨日台股法人籌碼背離")
    if pressure_warning:
        conflicts.append("預期開盤逼近上方均線反壓")

    if not txf_night["available"]:
        missing_sources.append("台指期夜盤")
        conflicts.append(f"⚠️ 夜盤資料缺失（{txf_night.get('error_reason') or 'N/A'}）")

    conf_deduct = len(conflicts) + len(missing_sources) + (2 if geo_level_key == "high" else 0)
    confidence, conf_key = ("低", "low") if conf_deduct >= 3 else (("中", "med") if conf_deduct >= 1 else ("高", "high"))

    if len(conflicts) >= 2 or (CFG["signal_thresholds"]["bear_max"] < total_score < CFG["signal_thresholds"]["bull_min"]):
        conclusion, sig_key = "觀望／訊號分歧", "neutral"
    elif total_score >= CFG["signal_thresholds"]["bull_min"]:
        conclusion, sig_key = "偏多", "bull"
    else:
        conclusion, sig_key = "偏空", "bear"

    # V2.4：區間跨零降信心（方向為偏多或偏空但區間跨過 0% 時自動下調信心度一級）
    if sig_key in ("bull", "bear") and gap_low < 0 < gap_high:
        conflicts.append("預期跳空區間跨過 0%，方向信心度自動下調一級")
        confidence, conf_key = ("中", "med") if confidence == "高" else ("低", "low")

    # V2.4 P1：失效條件可驗證化（具體量能門檻、移除換約 NQ=F 引用、簡化重複條件）
    ma_ref = f"{key_ma_name} ({key_ma_val:,.0f})" if key_ma_val else "當日開盤價"
    vol_cond = "開盤後 30 分鐘累計成交值 > 近 5 日同時段均值 1.2 倍"
    ext_ref = "台積電現貨站穩紅盤" if "NQ=F" in rollover_flags else "NQ=F 維持翻紅"
    if sig_key == "bull":
        invalidation = f"偏多失效：開盤後 30 分鐘內無法站穩 {ma_ref}，或盤中較當日開盤價回落逾 0.5%（無需量能確認）→ 偏多假設失效，降信心度並轉觀望防禦。"
    elif sig_key == "bear":
        invalidation = f"偏空失效：盤中站穩 {ma_ref} 逾 30 分鐘且 {vol_cond}，較開盤反彈逾 0.5% → 偏空假設失效，轉中性觀望。"
    else:
        invalidation = f"觀望轉多：開盤後站穩 {ma_ref} 逾 30 分鐘（{vol_cond}）且 {ext_ref} → 觀望假設失效，轉偏多觀察；轉空條件：盤中較當日開盤價回落逾 0.5%（無需量能確認）→ 支撐假設失效，轉偏空防禦。"

    oi_desc = (
        f"外資台指期未平倉 {taifex_oi['foreign_oi_net']:,} 口（單日 {taifex_oi['foreign_day_chg']:+,} 口"
        + (f"，歷史百分位 {oi_pct_rank:.0f}%" if oi_pct_rank is not None else "")
        + "）"
        if taifex_oi["available"]
        else "TAIFEX 籌碼暫缺"
    )
    bull_reason = f"隔夜 TSM ADR {format_pct(eff_pct['TSM'])}（溢價 {adr_prem_pct:+.2f}%，較 20 日均 {adr_prem_20d:+.2f}% {'擴大' if adr_prem_diff>=0 else '收斂'} {abs(adr_prem_diff):.2f}%pt）、費半 {format_pct(eff_pct['^SOX'])}。"
    bear_reason = f"{oi_desc}。" + (f" {pressure_warning}" if pressure_warning else "")

    return {
        "total_score": total_score,
        "conclusion": conclusion,
        "signal_key": sig_key,
        "confidence": confidence,
        "conf_key": conf_key,
        "conflicts": conflicts,
        "rollover_flags": rollover_flags,
        "open_expectation": f"{open_dir_lbl} {expected_gap_str}",
        "expected_gap": expected_gap_str,
        "expected_gap_mid": round(est_gap_mid, 2),
        "gap_half_width": gap_half_w,
        "gap_calibrated": gap_calibrated,
        "gap_calib_samples": len(past_errs),
        "geo_relevant": geo_relevant,
        "geo_other": geo_other,
        "intraday_bias": intraday_bias,
        "invalidation": invalidation,
        "bull_reason": bull_reason,
        "bear_reason": bear_reason,
        "sub_scores": {"overnight": overnight_score, "chips": chips_score, "technical": technical_score, "news": news_score},
        "eff_weights": eff_w,
        "news_sample_insufficient": news_sample_insufficient,
        "adr_implied": adr_implied,
        "adr_prem_pct": adr_prem_pct,
        "adr_prem_20d": adr_prem_20d,
        "adr_prem_diff": adr_prem_diff,
        "oi_pct_rank": oi_pct_rank,
        "geo_bear_count": geo_bear_cnt,
        "geo_level_key": geo_level_key,
        "geo_level_label": geo_level_label,
    }


def compute_us_tech_model(market_data: dict, tech_zh: list, tech_en: list) -> dict:
    other_syms = ["AVGO", "TSM", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA"]
    other_avg = sum(market_data[s]["pct_change"] for s in other_syms) / len(other_syms)
    sub = lambda p, sc=3.5: 50.0 + clamp(p / sc, -1.0, 1.0) * 50.0
    raw = sub(market_data["QQQ"]["pct_change"], 3.0) * 0.25 + sub(market_data["^SOX"]["pct_change"], 3.8) * 0.25 + sub(market_data["NVDA"]["pct_change"], 4.5) * 0.20 + sub(other_avg, 3.0) * 0.30
    m_score = round(clamp(raw + (-3.0 if market_data["^TNX"]["close"] >= 4.5 else 0.0), 0.0, 100.0), 1)
    t_news = tech_zh + tech_en
    n_score = calc_news_score(t_news) if len(t_news) >= 4 else 50.0
    total = int(round(clamp(m_score if len(t_news) < 4 else (m_score * 0.70 + n_score * 0.30), 0.0, 100.0)))
    conc, key = ("偏多", "bull") if total >= 60 else (("偏空", "bear") if total <= 39 else ("觀望／訊號分歧", "neutral"))
    return {"total_score": total, "market_score": m_score, "news_score": n_score, "conclusion": conc, "signal_key": key}


def wilson_ci_95(hits: int, n: int) -> str:
    if n == 0:
        return "N/A"
    p = hits / n
    z = 1.96
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = (z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)) / denom
    lo, hi = max(0.0, center - half) * 100, min(1.0, center + half) * 100
    return f"95% CI [{lo:.1f}%, {hi:.1f}%]"


def calc_segment_stats(recs: list) -> dict:
    """V2.4 P2：雙命中率（含 ±0.10% 平盤帶、95% 信賴區間、命中/失準平均報酬、基準模型對照）。"""
    settled = [r for r in recs if r.get("actual_close_pct") is not None]
    gap_errs = [abs(r["expected_gap_mid"] - r["actual_gap_pct"]) for r in settled if r.get("expected_gap_mid") is not None and r.get("actual_gap_pct") is not None]
    mae = round(sum(gap_errs) / len(gap_errs), 2) if gap_errs else None

    bulls = [r for r in settled if r.get("direction") == "偏多"]
    bears = [r for r in settled if r.get("direction") == "偏空"]
    waits = [r for r in settled if r.get("direction") not in ("偏多", "偏空")]
    act = bulls + bears

    def rate_str(items: list, key: str, with_ci: bool = False) -> str:
        valid = [r for r in items if r.get(key) in ("✅ 命中", "❌ 失準")]
        if not valid:
            return "N/A (0)"
        hits = sum(1 for r in valid if r.get(key) == "✅ 命中")
        base = f"{hits / len(valid) * 100:.1f}% ({hits}/{len(valid)})"
        return f"{base} {wilson_ci_95(hits, len(valid))}" if with_ci else base

    # 命中 vs 失準平均收盤報酬幅度
    hit_rets = [abs(r["actual_close_pct"]) for r in act if r.get("close_hit") == "✅ 命中"]
    miss_rets = [abs(r["actual_close_pct"]) for r in act if r.get("close_hit") == "❌ 失準"]
    avg_hit_ret = f"{sum(hit_rets)/len(hit_rets):.2f}%" if hit_rets else "N/A"
    avg_miss_ret = f"{sum(miss_rets)/len(miss_rets):.2f}%" if miss_rets else "N/A"

    in_range = [r for r in settled if r.get("in_gap_range") is not None]
    cov_hits = sum(1 for r in in_range if r.get("in_gap_range"))
    cov_str = (
        f"{cov_hits / len(in_range) * 100:.1f}% ({cov_hits}/{len(in_range)})"
        + ("（尚未充分校準）" if len(in_range) < 15 else "")
        if in_range else "待累積（尚未充分校準）"
    )
    last_hw = next((r["gap_half_width"] for r in reversed(recs) if r.get("gap_half_width") is not None), None)

    return {
        "total": len(recs),
        "settled": len(settled),
        "waits": len(waits),
        "mae": f"{mae:.2f}%" if mae is not None else "待累積",
        "half_w": f"±{last_hw:.2f}%" if last_hw is not None else "±0.50%",
        "coverage": cov_str,
        "action_rate": f"{len(act)/len(settled)*100:.1f}% ({len(act)}/{len(settled)})" if settled else "待累積",
        "open_all": rate_str(act, "open_hit", with_ci=True),
        "open_bull": rate_str(bulls, "open_hit"),
        "open_bear": rate_str(bears, "open_hit"),
        "close_all": rate_str(act, "close_hit", with_ci=True),
        "close_bull": rate_str(bulls, "close_hit"),
        "close_bear": rate_str(bears, "close_hit"),
        "baseline_open": rate_str(settled, "baseline_open_hit"),
        "avg_hit_ret": avg_hit_ret,
        "avg_miss_ret": avg_miss_ret,
    }


def manage_history_lock_and_backfill(now_tw: datetime, tw_model: dict, tech_model: dict, market_data: dict, taifex_oi: dict, txf_night: dict, twse_inst: dict, news_data: dict, audit_log: dict, is_test_run: bool = False) -> tuple:
    os.makedirs(HISTORY_DIR, exist_ok=True)
    today_str = now_tw.date().isoformat()
    lh, lm = map(int, CFG.get("premarket_lock_time", "08:30").split(":"))
    is_premarket = (now_tw.hour, now_tw.minute) < (lh, lm)
    mode_label = f"盤前模式（{lh:02d}:{lm:02d} 前鎖定快照）" if is_premarket else f"盤中／盤後參考模式（已過 {lh:02d}:{lm:02d}，不覆蓋盤前鎖定）"

    # V2.4：2026-12-21 標記為 [開發測試]，自 2026-12-22 起算正式前向驗證
    src_kind = "dev_test" if (today_str < FORWARD_START_DATE or is_test_run) else "live"
    today_file = os.path.join(HISTORY_DIR, f"{'test_' if is_test_run else ''}{today_str}.json")
    existing = json.load(open(today_file, encoding="utf-8")) if os.path.exists(today_file) else None

    # 原始輸入完整歸檔（供未來完整重建）
    raw_inputs = {
        "market_quotes": {k: {"date": v["date"], "close": v["close"], "pct_change": round(v["pct_change"], 4)} for k, v in market_data.items()},
        "twse_institutional": twse_inst,
        "taifex_foreign_oi": taifex_oi,
        "taifex_txf_night": txf_night,
        "major_events": tw_model.get("major_events", []),
        "news_audit_counts": audit_log["counts"],
        "rollover_flags": tw_model["rollover_flags"],
    }

    # 基準模型（Baseline）：僅看台指期夜盤漲跌方向
    baseline_dir = ("偏多" if txf_night["pct_change"] > 0.10 else ("偏空" if txf_night["pct_change"] < -0.10 else "觀望")) if txf_night["available"] else "N/A"

    snapshot = {
        "date": today_str,
        "source": src_kind,
        "model_version": MODEL_VERSION,
        "param_version": PARAM_VERSION,
        "generated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "data_cutoff": f"{today_str} {now_tw.strftime('%H:%M')} (Asia/Taipei)",
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "locked_premarket": is_premarket and (not is_test_run),
        "direction": tw_model["conclusion"],
        "score": tw_model["total_score"],
        "confidence": tw_model["confidence"],
        "expected_gap": tw_model["expected_gap"],
        "expected_gap_mid": tw_model["expected_gap_mid"],
        "gap_half_width": tw_model["gap_half_width"],
        "in_gap_range": None,
        "sub_scores": tw_model["sub_scores"],
        "baseline_dir": baseline_dir,
        "baseline_open_hit": "⏳ 待結算",
        "txf_night_status": "OK" if txf_night["available"] else f"MISSING: {txf_night.get('error_reason')}",
        "geo_bear_count": tw_model["geo_bear_count"],
        "foreign_bn": twse_inst["foreign_bn"] if twse_inst["available"] else None,
        "trust_bn": twse_inst["trust_bn"] if twse_inst["available"] else None,
        "foreign_oi_net": taifex_oi["foreign_oi_net"] if taifex_oi["available"] else None,
        "actual_gap_pct": None,
        "actual_close_pct": None,
        "open_hit": "⏳ 待結算",
        "close_hit": "⏳ 待結算",
        "hit": "⏳ 待結算",
        "tech_direction": tech_model["conclusion"],
        "tech_score": tech_model["total_score"],
        "qqq_actual_close_pct": None,
        "tech_close_hit": "⏳ 待結算",
        "raw_inputs": raw_inputs,
    }

    # 儲存每日新聞濾除審計日誌
    audit_path = os.path.join(HISTORY_DIR, f"news_audit_{today_str}.json")
    with open(audit_path, "w", encoding="utf-8") as af:
        json.dump(audit_log, af, ensure_ascii=False, indent=2)

    # V2.4.2：週六、週日（休市日）不寫入 history/ 交易快照，僅照常更新網頁新聞與雷達
    is_weekend = now_tw.weekday() >= 5
    if is_weekend and not is_test_run:
        locked_today = snapshot
    elif is_test_run or existing is None or (is_premarket and not existing.get("locked_premarket")):
        with open(today_file, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, indent=2)
        locked_today = snapshot
    else:
        locked_today = existing

    twii_ohlc = market_data["^TWII"]["ohlc_map"]
    sorted_dates = sorted(twii_ohlc.keys())
    qqq_ohlc = market_data["QQQ"]["ohlc_map"]
    qqq_dates = sorted(qqq_ohlc.keys())
    records = []
    for fp in sorted(glob.glob(os.path.join(HISTORY_DIR, "20*.json")))[-90:]:
        try:
            rec = json.load(open(fp, encoding="utf-8"))
        except Exception:
            continue
        if "source" not in rec:
            rec["source"] = "backfill" if rec.get("backfilled") else "live"
        d = rec.get("date")
        modified = False
        if d in twii_ohlc and rec.get("actual_close_pct") is None:
            idx = sorted_dates.index(d)
            if idx > 0:
                prev_c = twii_ohlc[sorted_dates[idx - 1]]["close"]
                day_o, day_c = twii_ohlc[d]["open"], twii_ohlc[d]["close"]
                if prev_c and day_c:
                    ag = round(((day_o / prev_c) - 1.0) * 100.0, 2) if day_o else None
                    ac = round(((day_c / prev_c) - 1.0) * 100.0, 2)
                    rec["actual_gap_pct"], rec["actual_close_pct"] = ag, ac
                    if ag is not None and rec.get("expected_gap_mid") is not None and rec.get("gap_half_width") is not None:
                        rec["in_gap_range"] = (rec["expected_gap_mid"] - rec["gap_half_width"] <= ag <= rec["expected_gap_mid"] + rec["gap_half_width"])
                    if ag is not None and abs(ag) <= 0.10:
                        rec["open_hit"] = "➖ 平盤帶"
                    else:
                        rec["open_hit"] = ("✅ 命中" if ag > 0 else "❌ 失準") if (rec["direction"] == "偏多" and ag is not None) else (("✅ 命中" if ag < 0 else "❌ 失準") if (rec["direction"] == "偏空" and ag is not None) else "➖ 觀望")
                    rec["close_hit"] = ("✅ 命中" if ac > 0 else "❌ 失準") if rec["direction"] == "偏多" else (("✅ 命中" if ac < 0 else "❌ 失準") if rec["direction"] == "偏空" else "➖ 觀望")
                    rec["hit"] = rec["close_hit"]
                    modified = True

        # V2.4.1：自動回補美股科技當日（對應美股交易日 d）QQQ 實際收盤漲跌 % 與命中標記
        if rec.get("tech_direction") and rec.get("qqq_actual_close_pct") is None and d in qqq_ohlc:
            qidx = qqq_dates.index(d)
            if qidx > 0:
                q_prev = qqq_ohlc[qqq_dates[qidx - 1]]["close"]
                q_cur = qqq_ohlc[d]["close"]
                if q_prev and q_cur:
                    q_chg = round(((q_cur / q_prev) - 1.0) * 100.0, 2)
                    rec["qqq_actual_close_pct"] = q_chg
                    td = rec["tech_direction"]
                    rec["tech_close_hit"] = ("✅ 命中" if q_chg > 0 else "❌ 失準") if td == "偏多" else (("✅ 命中" if q_chg < 0 else "❌ 失準") if td == "偏空" else "➖ 觀望")
                    modified = True

        if modified:
            json.dump(rec, open(fp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

        # V2.4.2：若該紀錄日期早於 ^TWII 最新有效交易日，且無實際開收盤資料，代表當天為台股休市日（國定假日或週末），不納入歷史表與統計
        latest_mkt_date = sorted_dates[-1] if sorted_dates else ""
        if d and latest_mkt_date and d <= latest_mkt_date and rec.get("actual_close_pct") is None and d not in twii_ohlc:
            continue

        records.append(rec)

    bf_recs = [r for r in records if r.get("source") == "backfill"]
    live_recs = [r for r in records if r.get("source") == "live"]
    tech_live = [r for r in live_recs if r.get("tech_direction")]
    t_valid = [r for r in tech_live if r.get("tech_close_hit") in ("✅ 命中", "❌ 失準")]
    t_hits = sum(1 for r in t_valid if r.get("tech_close_hit") == "✅ 命中")
    tech_stats = {
        "total": len(tech_live),
        "settled": sum(1 for r in tech_live if r.get("qqq_actual_close_pct") is not None),
        "rate": f"{t_hits/len(t_valid)*100:.1f}% ({t_hits}/{len(t_valid)})" if t_valid else "待累積 (0)",
    }
    stats = {"backfill": calc_segment_stats(bf_recs), "live": calc_segment_stats(live_recs), "tech_live": tech_stats}
    return is_premarket, mode_label, locked_today, records, stats


def nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    days = [w[weekday] for w in calendar.monthcalendar(year, month) if w[weekday] != 0]
    return date(year, month, days[n - 1])


def collect_upcoming_events(today_tw: date) -> list:
    """項目 6：移除 NFP 簡易推算，改採校正後 events_calendar.json + 規則結算日 + yfinance 財報日。"""
    events = []
    for off in range(0, 3):
        y = today_tw.year + (today_tw.month - 1 + off) // 12
        m = (today_tw.month - 1 + off) % 12 + 1
        events.append({"date": nth_weekday_of_month(y, m, calendar.WEDNESDAY, 3), "title": "台指期／選擇權月結算日", "category": "期權"})
        if m in (3, 6, 9, 12):
            events.append({"date": nth_weekday_of_month(y, m, calendar.FRIDAY, 3), "title": "美股四巫日結算", "category": "美股"})
    if os.path.exists(EVENTS_JSON):
        try:
            raw_ev = json.load(open(EVENTS_JSON, encoding="utf-8"))
            ev_list = raw_ev["events"] if isinstance(raw_ev, dict) else raw_ev
            for it in ev_list:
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
    updated_at: str, lookback_hours: int, is_premarket: bool, mode_label: str,
    locked_today: dict, history_records: list, hist_stats: dict, market_data: dict,
    twse_inst: dict, taifex_oi: dict, txf_night: dict, news_data: dict,
    tw_model: dict, tech_model: dict, events: list,
) -> str:
    chg_cls = lambda v: "tw-up" if v > 0 else ("tw-down" if v < 0 else "tw-flat")
    fmt_s = lambda v, d=2: f"{'+' if v > 0 else ''}{v:,.{d}f}"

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
            sym = s["symbol"]
            d = market_data[sym]
            dec = s["decimals"]
            arr = "▲" if d["pct_change"] > 0 else ("▼" if d["pct_change"] < 0 else "▬")
            roll_tag = '<div class="roll-tag">⚠️ 疑似換約價差（已改採現貨計分）</div>' if sym in tw_model["rollover_flags"] else ""
            out.append(
                f'<div class="metric-card"><div class="metric-header"><div><div class="metric-name">{html.escape(s["name"])}</div>'
                f'<div class="metric-symbol">{sym} · {html.escape(s["desc"])}</div></div>'
                f'<span class="date-chip">{d["date"]}</span></div>'
                f'<div class="metric-price mono">{d["close"]:,.{dec}f} <span class="unit">{s["unit"]}</span></div>'
                f'<div class="metric-change mono {chg_cls(d["pct_change"])}">{arr} {format_pct(d["pct_change"])} ({fmt_s(d["change"], dec)})</div>{roll_tag}</div>'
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
            return f'<div class="news-empty">近 {lookback_hours} 小時內無符合條件的新聞。</div>'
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

    spot_txt = (
        f"外資 買{twse_inst.get('foreign_buy_bn',0):,.0f}/賣{twse_inst.get('foreign_sell_bn',0):,.0f}（{twse_inst['foreign_bn']:+.1f}億）<br>"
        f"投信 買{twse_inst.get('trust_buy_bn',0):,.0f}/賣{twse_inst.get('trust_sell_bn',0):,.0f}（{twse_inst['trust_bn']:+.1f}億）｜合計 {twse_inst['total_bn']:+.1f}億"
        if twse_inst["available"] else "N/A"
    )
    oi_pct_s = f"（百分位 {tw_model['oi_pct_rank']:.0f}%）" if tw_model["oi_pct_rank"] is not None else ""
    oi_txt = f"外資淨口數 {taifex_oi['foreign_oi_net']:,} 口（單日 {taifex_oi['foreign_day_chg']:+,} 口）{oi_pct_s}" if taifex_oi["available"] else "N/A"
    if txf_night["available"]:
        basis = round(txf_night["close"] - market_data["^TWII"]["close"], 1)
        txf_detail_html = (
            f"夜盤收盤 <strong>{txf_night['close']:,.0f}</strong>（{format_pct(txf_night['pct_change'])}）｜"
            f"同合約前結算 {txf_night.get('ref_price', 0):,.0f}｜"
            f"加權現貨 {market_data['^TWII']['close']:,.0f}｜"
            f"基差 {basis:+,.1f} 點<br>"
            f"<span class='metric-symbol'>報價時間：{txf_night.get('full_timestamp','N/A')}（Asia/Taipei，{txf_night['symbol']}）</span>"
        )
    else:
        txf_detail_html = f"<strong style='color:#fca5a5'>夜盤：缺資料 (N/A)</strong><br><span class='metric-symbol'>原因：{html.escape(str(txf_night.get('error_reason','N/A')))}</span>"

    hist_rows = []
    for r in reversed(history_records[-30:]):
        ag = f"{r['actual_gap_pct']:+.2f}%" if r.get("actual_gap_pct") is not None else "⏳"
        ac = f"{r['actual_close_pct']:+.2f}%" if r.get("actual_close_pct") is not None else "⏳"
        s_kind = r.get("source", "backfill")
        src_tag = '<span class="merge-pill">[即時]</span>' if s_kind == "live" else ('<span class="pill c-med" style="padding:1px 5px;font-size:.68rem">[開發測試]</span>' if s_kind == "dev_test" else '<span class="date-chip">[回補]</span>')
        oh = r.get("open_hit", "⏳ 待結算")
        ch = r.get("close_hit", r.get("hit", "⏳ 待結算"))
        inst_raw = (r.get("raw_inputs") or {}).get("twse_institutional") or {}
        f_bn = r.get("foreign_bn") if r.get("foreign_bn") is not None else inst_raw.get("foreign_bn")
        t_bn = r.get("trust_bn") if r.get("trust_bn") is not None else inst_raw.get("trust_bn")
        f_s = f"{f_bn:+.1f}" if f_bn is not None else "-"
        t_s = f"{t_bn:+.1f}" if t_bn is not None else "-"
        hist_rows.append(
            f"<tr><td class='mono'>{r['date']} {src_tag}</td><td><strong>{html.escape(r['direction'])}</strong></td>"
            f"<td class='mono'>{r['score']}</td><td>{html.escape(r['confidence'])}</td>"
            f"<td class='mono'>{f_s}</td><td class='mono'>{t_s}</td>"
            f"<td class='mono'>{html.escape(r['expected_gap'])}</td><td class='mono'>{ag}</td>"
            f"<td class='mono'>{ac}</td><td>{html.escape(oh)}</td><td>{html.escape(ch)}</td></tr>"
        )

    bf, lv, tl = hist_stats["backfill"], hist_stats["live"], hist_stats.get("tech_live", {"total": 0, "settled": 0, "rate": "待累積 (0)"})
    tech_hist_rows = []
    for r in reversed([x for x in history_records if x.get("tech_direction")][-30:]):
        qc = f"{r['qqq_actual_close_pct']:+.2f}%" if r.get("qqq_actual_close_pct") is not None else "⏳"
        tech_hist_rows.append(
            f"<tr><td class='mono'>{r['date']}</td><td><strong>{html.escape(r['tech_direction'])}</strong></td>"
            f"<td class='mono'>{r.get('tech_score','-')}</td><td class='mono'>{qc}</td><td>{html.escape(r.get('tech_close_hit','⏳ 待結算'))}</td></tr>"
        )
    tech_hist_html = "".join(tech_hist_rows) if tech_hist_rows else "<tr><td colspan='5' style='color:#94a3b8'>自 V2.4.1 起開始逐日累積美股科技前向紀錄</td></tr>"
    health_warns = []
    if not txf_night["available"]:
        health_warns.append(f"台指期夜盤缺資料（{txf_night.get('error_reason')}）")
    if not twse_inst["available"]:
        health_warns.append("TWSE 三大法人現貨資料中斷")
    if not taifex_oi["available"]:
        health_warns.append("TAIFEX 外資期貨未平倉資料中斷")
    health_banner = (
        f'<div class="warn-box" style="border-color:#ef4444;background:rgba(239,68,68,.15);color:#fecaca">⚠️ 資料品質健康檢查警告：{"；".join(health_warns)}</div>'
        if health_warns else ""
    )

    twii_h, qqq_h = market_data["^TWII"]["history"], market_data["QQQ"]["history"]
    chart_json = json.dumps({
        "twii_dates": [r["date"] for r in twii_h], "twii_close": [r["close"] for r in twii_h], "twii_ma5": [r["ma5"] for r in twii_h], "twii_ma20": [r["ma20"] for r in twii_h], "twii_ma60": [r["ma60"] for r in twii_h],
        "qqq_dates": [r["date"] for r in qqq_h], "qqq_close": [r["close"] for r in qqq_h], "qqq_ma5": [r["ma5"] for r in qqq_h], "qqq_ma20": [r["ma20"] for r in qqq_h], "qqq_ma60": [r["ma60"] for r in qqq_h],
    }, ensure_ascii=False).replace("</", "<\\/")

    sub, ew = tw_model["sub_scores"], tw_model["eff_weights"]
    news_w_lbl = "新聞樣本不足（權重已歸零）" if tw_model["news_sample_insufficient"] else f"財經新聞 ({ew['news']*100:.0f}%)"
    conflicts_html = f'<div class="warn-box">⚠️ 校準與分歧提示：{"；".join(tw_model["conflicts"])}</div>' if tw_model["conflicts"] else ""
    major_events = tw_model.get("major_events", [])
    major_badge = '<span class="pill c-low">🚨 重大事件風險</span>' if major_events else ""
    major_box_html = (
        '<div class="warn-box" style="border-color:#ef4444;background:rgba(239,68,68,.15);color:#fecaca">'
        '🚨 <strong>重大事件旗標（獨立於新聞權重，已強制降信心度）</strong>：'
        + "".join(
            f'<div style="margin-top:6px;font-weight:400">• <strong>[{html.escape(m["category"])}]</strong> '
            f'<a class="news-link" style="color:#fff;text-decoration:underline" href="{html.escape(m["link"])}" target="_blank" rel="noopener noreferrer">{html.escape(m["title"])}</a> '
            f'（{html.escape(m["source"])} · {m["pub_time"]}）— {html.escape(m["impact"])}</div>'
            for m in major_events
        )
        + '</div>'
        if major_events else ""
    )
    calib_note = f"滾動 P70 動態半寬 ±{tw_model['gap_half_width']:.2f}%（有效樣本 {tw_model['gap_calib_samples']} 天" + ("，已校準）" if tw_model["gap_calibrated"] else "，尚未充分校準）")

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" /><meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>台股盤前 × 美股科技 多空推演儀表板 V2.4</title>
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
    .main-tab-btn {{ flex:1;border:1px solid transparent;background:transparent;color:var(--mu);font-family:inherit;font-size:1rem;font-weight:700;padding:12px;border-radius:10px;cursor:pointer; }}
    .main-tab-btn.active {{ background:linear-gradient(135deg,#1b3158,#142544);border-color:var(--blue);color:#fff; }}
    .tab-pane {{ display:none;flex-direction:column;gap:20px; }} .tab-pane.active {{ display:flex; }}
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
    .dim-item {{ background:rgba(19,30,51,.85);border-radius:8px;padding:8px 10px;font-size:.76rem; }}
    .dim-item b {{ display:block;font-size:1.05rem;color:#fff; }}
    .aux-grid {{ display:flex;flex-direction:column;gap:10px; }}
    .aux-box {{ background:rgba(15,23,42,.7);border:1px solid rgba(34,50,79,.85);border-left:3px solid var(--blue);border-radius:10px;padding:10px 14px;font-size:.9rem; }}
    .aux-box.etf {{ border-left-color:#22c55e;background:rgba(34,197,94,.08);color:#dcfce7;font-size:.85rem; }}
    .warn-box {{ background:rgba(245,158,11,.15);border:1px solid rgba(245,158,11,.45);color:#fde68a;border-radius:10px;padding:10px 14px;font-size:.86rem;font-weight:700; }}
    .roll-tag {{ font-size:.72rem;color:#fde68a;background:rgba(245,158,11,.16);padding:3px 7px;border-radius:6px;margin-top:2px; }}
    .section-heading {{ font-size:1.06rem;font-weight:700;border-left:4px solid var(--blue);padding-left:10px; }}
    .bridge-grid,.tw-grid,.stats-grid {{ display:grid;grid-template-columns:repeat(3,1fr);gap:14px; }}
    .metrics-grid-4 {{ display:grid;grid-template-columns:repeat(4,1fr);gap:14px; }}
    .metrics-grid-3 {{ display:grid;grid-template-columns:repeat(3,1fr);gap:14px; }}
    .metric-card,.tw-card,.bridge-card,.stat-card {{ background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:16px;display:flex;flex-direction:column;gap:8px; }}
    .stat-card {{ background:rgba(7,13,25,.6); }} .stat-val {{ font-size:1.35rem;font-weight:700;color:var(--blue); }}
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
    @media(max-width:1100px){{ .decision-card,.metrics-grid-4,.metrics-grid-3,.bridge-grid,.tw-grid,.news-grid,.stats-grid{{ grid-template-columns:1fr; }} }}
  </style>
</head>
<body>
<div class="container">
  <header class="top-bar">
    <div class="brand">
      <h1>台股盤前 × 美股科技 多空推演儀表板 V2.4</h1>
      <span class="mode-pill">{html.escape(mode_label)}</span>
    </div>
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
      <a class="radar-btn" href="holdings_radar.html">🎯 持股低檔買點雷達 ➜</a>
      <div class="update-badge">產生時間：<strong class="mono">{updated_at}</strong>（Asia/Taipei｜新聞視窗 {lookback_hours}h）</div>
    </div>
  </header>
  {health_banner}

  <section class="events-bar">
    <div style="font-size:.82rem;font-weight:700;color:var(--blue)">📅 未來重大事件倒數雷達（BLS 官方校正日曆）</div>
    <div class="events-list">{ev_html}</div>
  </section>

  <nav class="main-tabs">
    <button class="main-tab-btn active" id="tabBtnTw" onclick="switchTab('tw')">🇹🇼 台股盤前決策（{tw_model['total_score']} 分 · {tw_model['conclusion']}）</button>
    <button class="main-tab-btn" id="tabBtnTech" onclick="switchTab('tech')">🇺🇸 美股科技多空（{tech_model['total_score']} 分 · {tech_model['conclusion']}）</button>
  </nav>

  <main class="tab-pane active" id="pane-tw">
    <section class="decision-card">
      <div class="sig-box sig-{tw_model['signal_key']}">
        <div><div style="font-size:.78rem;color:var(--mu)">台股盤前正式結論</div><div class="sig-title">{html.escape(tw_model['conclusion'])}</div></div>
        <div style="display:flex;align-items:baseline;gap:8px"><span class="sc-num mono">{tw_model['total_score']}</span><span style="color:#64748b">/ 100 分</span></div>
        <div class="conf-row">
          <span class="pill c-{tw_model['conf_key']}">信心度：{tw_model['confidence']}</span>
          {major_badge}
          <span class="pill g-{tw_model['geo_level_key']}">🌍 {html.escape(tw_model['geo_level_label'])}</span>
        </div>
        <div class="dim-grid mono">
          <div class="dim-item">隔夜先行 ({ew['overnight']*100:.0f}%)<b>{sub['overnight']:.1f} 分</b></div>
          <div class="dim-item">台股籌碼 ({ew['chips']*100:.0f}%)<b>{sub['chips']:.1f} 分</b></div>
          <div class="dim-item">技術位階 ({ew['technical']*100:.0f}%)<b>{sub['technical']:.1f} 分</b></div>
          <div class="dim-item">{html.escape(news_w_lbl)}<b>{"N/A" if tw_model["news_sample_insufficient"] else f"{sub['news']:.1f} 分"}</b></div>
        </div>
      </div>

      <div class="aux-grid">
        {major_box_html}
        {conflicts_html}
        <div class="aux-box">
          <strong>1. 開盤預期（隔夜先行決定）：</strong><span class="mono" style="font-weight:700;color:#38bdf8">{html.escape(tw_model['open_expectation'])}</span> <span class="metric-symbol">（{html.escape(calib_note)}）</span><br>
          <strong>　 開高後走勢傾向（籌碼＋技術）：</strong><span style="font-weight:700;color:#fde047">{html.escape(tw_model['intraday_bias'])}</span>
        </div>
        <div class="aux-box"><strong>2. 偏多理由：</strong>{html.escape(tw_model['bull_reason'])}<br><strong>　 偏空／風險理由：</strong>{html.escape(tw_model['bear_reason'])}</div>
        <div class="aux-box"><strong>3. 訊號失效／轉換條件：</strong>{html.escape(tw_model['invalidation'])}</div>
        <div class="aux-box etf"><strong>4. 持倉區隔提示：</strong>{html.escape(CFG['etf_disclaimer'])}</div>
      </div>
    </section>

    <section class="section-block">
      <h2 class="section-heading">台股籌碼面與台美橋樑指標（TWSE ＋ TAIFEX ＋ TSM ADR 20 日均溢價）</h2>
      <div class="bridge-grid">
        <div class="bridge-card">
          <div class="metric-name">TWSE 三大法人現貨買賣超</div><div class="metric-symbol">資料日：{twse_inst.get('date', 'N/A')}</div>
          <div style="font-weight:700;color:#e0f2fe;font-size:.86rem" class="mono">{spot_txt}</div>
        </div>
        <div class="bridge-card">
          <div class="metric-name">TAIFEX 外資台指期未平倉</div><div class="metric-symbol">資料日：{taifex_oi.get('date', 'N/A')}</div>
          <div style="font-weight:700;color:#e0f2fe" class="mono">{html.escape(oi_txt)}</div>
        </div>
        <div class="bridge-card">
          <div class="metric-name">TSM ADR 隱含價 & 台指期夜盤（同合約）</div><div class="metric-symbol">20 日均溢價：{tw_model['adr_prem_20d']:+.2f}%（偏離 {tw_model['adr_prem_diff']:+.2f}%pt）｜換算 {tw_model['adr_implied']:,.1f} 元（溢價 {tw_model['adr_prem_pct']:+.2f}%）</div>
          <div class="mono" style="font-size:.86rem">{txf_detail_html}</div>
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

    <section class="chart-card"><div class="metric-name">^TWII 台灣加權指數近 3 個月與均線走勢</div><div class="chart-wrap"><canvas id="twiiChart"></canvas></div></section>

    <section class="section-block">
      <h2 class="section-heading">財經焦點新聞（近 {lookback_hours} 小時內、已去重與過濾農場文）</h2>
      <div class="news-grid">
        <div class="news-column"><div class="metric-name">中文財經焦點（{len(news_data['zh'])} 則）</div>{news_html(news_data['zh'], 'fin')}</div>
        <div class="news-column"><div class="metric-name">英文國際焦點（{len(news_data['en'])} 則）</div>{news_html(news_data['en'], 'fin')}</div>
      </div>
    </section>

    <section class="section-block">
      <h2 class="section-heading">地緣政治與總經風險雷達（7 條台股傳導路徑，共 {len(tw_model['geo_relevant'])} 則納入統計）</h2>
      <div class="news-grid">
        <div class="news-column"><div class="metric-name">具明確台股傳導路徑（{len(tw_model['geo_relevant'])} 則）</div>{news_html(tw_model['geo_relevant'], 'geo')}</div>
        <div class="news-column"><div class="metric-name">🌐 國際新聞觀察區（無明確台股傳導路徑，不計入風險，共 {len(tw_model['geo_other'])} 則）</div>{news_html(tw_model['geo_other'], 'geo_other')}</div>
      </div>
    </section>
  </main>

  <main class="tab-pane" id="pane-tech">
    <section class="bridge-card"><div class="metric-name">🇺🇸 美股科技綜合判定：{tech_model['conclusion']}（{tech_model['total_score']} / 100 分）</div></section>
    <div class="metrics-grid-3">{macro_cards(TECH_MACRO_SPECS)}</div>
    <div class="tw-grid">{tech_cards(TECH_LEADER_SPECS)}</div>
    <section class="chart-card"><div class="metric-name">QQQ 納斯達克 100 ETF 近 3 個月與均線走勢</div><div class="chart-wrap"><canvas id="qqqChart"></canvas></div></section>
    <div class="news-grid">
      <div class="news-column"><div class="metric-name">中文美股科技焦點（{len(news_data['tech_zh'])} 則）</div>{news_html(news_data['tech_zh'], 'tech')}</div>
      <div class="news-column"><div class="metric-name">英文美股科技焦點（{len(news_data['tech_en'])} 則）</div>{news_html(news_data['tech_en'], 'tech')}</div>
    </div>
    <details class="history-panel" open>
      <summary>🇺🇸 美股科技前向驗證紀錄表（累積 {tl['total']} 天｜已結算 {tl['settled']} 天｜QQQ 方向命中率：{tl['rate']}）</summary>
      <div class="table-wrap">
        <table>
          <thead><tr><th>日期</th><th>美股科技結論</th><th>分數</th><th>當日 QQQ 實際收盤</th><th>命中標記</th></tr></thead>
          <tbody>{tech_hist_html}</tbody>
        </table>
      </div>
    </details>
  </main>

  <details class="history-panel" open>
    <summary>📚 歷史訊號追蹤表與雙軌回測統計（回補 {bf['total']} 天 ｜ 正式前向自 {FORWARD_START_DATE} 起算，已累積 {lv['total']} 天）</summary>
    <div style="margin-top:14px;font-size:.86rem;font-weight:700;color:var(--blue)">📊 歷史回補統計（樣本內回補，僅供參考｜Walk-Forward P70｜有效樣本 {bf['settled']} 天｜平盤帶 ±0.10%｜觀望 {bf['waits']} 天｜MAE {bf['mae']}｜寬度 {bf['half_w']}｜涵蓋率 {bf['coverage']}｜出手率 {bf['action_rate']}）</div>
    <div class="stats-grid" style="margin-top:8px">
      <div class="stat-card"><span class="metric-symbol">A. 開盤方向命中率（剔除 ±0.10% 平盤帶）</span><span class="stat-val mono" style="font-size:1.05rem">{bf['open_all']}</span><span class="metric-symbol mono">多 {bf['open_bull']} ｜ 空 {bf['open_bear']}</span><span class="metric-symbol mono" style="color:#fde047">基準模型 (Baseline) 開盤命中：{bf['baseline_open']}</span></div>
      <div class="stat-card"><span class="metric-symbol">B. 收盤方向命中率</span><span class="stat-val mono" style="font-size:1.05rem">{bf['close_all']}</span><span class="metric-symbol mono">多 {bf['close_bull']} ｜ 空 {bf['close_bear']}</span><span class="metric-symbol mono">命中均幅 {bf['avg_hit_ret']} vs 失準均幅 {bf['avg_miss_ret']}</span></div>
      <div class="stat-card"><span class="metric-symbol">🚀 正式前向驗證（自 {FORWARD_START_DATE} 起算）</span><span class="stat-val mono" style="font-size:1.05rem">累積 {lv['total']} 天（已結算 {lv['settled']}）</span><span class="metric-symbol mono">開盤 {lv['open_all']} ｜ 收盤 {lv['close_all']} ｜ 基準 {lv['baseline_open']}</span><span class="metric-symbol">註：2026-12-21 為 [開發測試]；2026-12-18 因回補切片未涵蓋，依封版原則不偽造。</span></div>
    </div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>日期 / 來源</th><th>盤前方向</th><th>分數</th><th>信心度</th><th>前日外資(億)</th><th>前日投信(億)</th><th>預期跳空</th><th>實際開盤</th><th>實際收盤</th><th>開盤命中</th><th>收盤命中</th></tr></thead>
        <tbody>{''.join(hist_rows)}</tbody>
      </table>
    </div>
  </details>

  <footer>資料來源：Yahoo Finance、TWSE 證交所、TAIFEX 期交所與 Google News RSS｜僅供量化與情緒研究參考，非投資建議。</footer>
</div>
<script>
  const CD = {chart_json};
  Chart.defaults.color = '#94a3b8'; Chart.defaults.borderColor = 'rgba(34,50,79,.7)';
  function mkMa(id, dates, c, m5, m20, m60, pfx) {{
    return new Chart(document.getElementById(id), {{
      type:'line', data:{{ labels:dates, datasets:[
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
    parser = argparse.ArgumentParser(description="台股盤前 × 美股科技 多空推演儀表板 V2.4 封版")
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--simulate-night-fail", action="store_true", help="模擬夜盤抓取失敗以驗收 P0 防呆")
    parser.add_argument("--test-run", action="store_true", help="人工測試重算，另存 test_YYYY-MM-DD.json 不覆蓋正式紀錄")
    args = parser.parse_args()

    now_tw = datetime.now(TW_TZ)
    updated_at = now_tw.strftime("%Y-%m-%d %H:%M:%S")
    lookback_hours = 96 if now_tw.weekday() == 0 else CFG.get("news_lookback_hours", 48)
    print(f"=== 建置台股盤前多空推演儀表板 {MODEL_VERSION} ({updated_at}，新聞視窗 {lookback_hours}h) ===")

    audit_log = {
        "date": now_tw.date().isoformat(),
        "generated_at": updated_at,
        "counts": {"expired_time_window": 0, "spam_filtered": 0, "duplicate_exact": 0, "dedup_merged": 0, "geo_whitelist_filtered": 0, "crypto_or_excluded": 0, "political_opinion": 0, "non_official_policy": 0},
        "flagged": [],
        "excluded": [],
    }

    indicator_symbols = {"^TWII", "2330.TW", "0050.TW", "QQQ", "^SOX", "TSM", "NVDA", "AVGO", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA"}
    all_symbols = sorted(indicator_symbols | {s["symbol"] for s in US_MACRO_SPECS} | {s["symbol"] for s in TECH_MACRO_SPECS})

    # 預先於主執行緒初始化 yfinance SQLite 快取，避免多執行緒同時建檔觸發 database is locked
    try:
        yf.Ticker("^TWII").history(period="5d", interval="1d", auto_adjust=False)
    except Exception:
        pass

    market_data = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        f_mkt = {ex.submit(fetch_symbol_history, s, s in indicator_symbols): s for s in all_symbols}
        f_twse = ex.submit(fetch_twse_institutional)
        f_oi = ex.submit(fetch_taifex_foreign_oi)
        f_ev = ex.submit(collect_upcoming_events, now_tw.date())
        f_news = {ex.submit(fetch_google_news_rss, c["url"], c["lang"], c["limit"], now_tw, lookback_hours, k.startswith("geo_"), audit_log["counts"]): k for k, c in RSS_FEEDS.items()}
        for fut, sym in f_mkt.items():
            market_data[sym] = fut.result()
        twse_inst, taifex_oi, events = f_twse.result(), f_oi.result(), f_ev.result()
        news_data = {}
        for fut, k in f_news.items():
            try:
                news_data[k] = fut.result()
            except Exception:
                news_data[k] = []

    txf_night = fetch_taifex_txf_night(now_tw, market_data["^TWII"]["close"], market_data["^TWII"]["pct_change"], simulate_fail=args.simulate_night_fail)
    past_history = load_recent_history_records(90)
    tw_model = compute_tw_v22_model(market_data, twse_inst, taifex_oi, txf_night, news_data["zh"], news_data["en"], news_data["geo_zh"] + news_data["geo_en"], past_history)
    major_events = detect_major_events(news_data, audit_log)
    tw_model["major_events"] = major_events
    if major_events:
        if tw_model["confidence"] == "高":
            tw_model["confidence"], tw_model["conf_key"] = "中", "med"
        elif tw_model["confidence"] == "中":
            tw_model["confidence"], tw_model["conf_key"] = "低", "low"
    tech_model = compute_us_tech_model(market_data, news_data["tech_zh"], news_data["tech_en"])
    is_premarket, mode_label, locked_today, history_records, hist_stats = manage_history_lock_and_backfill(
        now_tw, tw_model, tech_model, market_data, taifex_oi, txf_night, twse_inst, news_data, audit_log, is_test_run=args.test_run
    )

    html_content = render_html(
        updated_at, lookback_hours, is_premarket, mode_label, locked_today, history_records, hist_stats,
        market_data, twse_inst, taifex_oi, txf_night, news_data, tw_model, tech_model, events,
    )
    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(html_content)

    bf, lv = hist_stats["backfill"], hist_stats["live"]
    print(f"夜盤狀態：{'OK ' + txf_night['symbol'] + ' ' + str(txf_night['close']) + ' (前結算 ' + str(txf_night.get('ref_price')) + ', ' + str(txf_night.get('full_timestamp')) + ')' if txf_night['available'] else '缺資料 (N/A) - ' + str(txf_night.get('error_reason'))}")
    print(f"正式結論：{tw_model['conclusion']}（{tw_model['total_score']} 分，信心度：{tw_model['confidence']}）｜開盤預期：{tw_model['open_expectation']}")
    print(f"重大事件旗標：{len(major_events)} 則｜新聞濾除計數：{audit_log['counts']}")
    print(f"回補對照 (60天)：本系統開盤命中 {bf['open_all']} vs 基準模型 {bf['baseline_open']}｜收盤命中 {bf['close_all']}（命中均幅 {bf['avg_hit_ret']} vs 失準均幅 {bf['avg_miss_ret']}）")
    print(f"正式前向驗證 (自 {FORWARD_START_DATE} 起)：累積 {lv['total']} 天（2026-12-21 已標記為 dev_test）")

    if args.open:
        webbrowser.open(pathlib.Path(OUTPUT_HTML).as_uri())


if __name__ == "__main__":
    main()
