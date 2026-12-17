#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
台股盤前多空推演儀表板生成腳本 (build_tw_outlook.py)

功能：
1. 自動檢查必要套件 (yfinance, pandas)。
2. 使用 yfinance 抓取昨夜美股、匯率與台股基準標的資料，並計算近 3 個月日線 MA5 / MA20 / MA60 與 14 日 RSI。
3. 使用 Python 內建 urllib.request 與 xml.etree.ElementTree 解析中英文 Google News RSS 各最新 10 則，
   透過中英文多空關鍵字字典自動標記 [利多]、[利空] 或 [中性] 並計算消息面分數。
4. 結合美股先行指標 (60%) 與國際新聞情緒 (40%) 計算 0-100 分的盤前多空指數，判定燈號並生成白話盤前推演摘要。
5. 輸出深色專業金融風格互動式網頁 tw_premarket_dashboard.html。
"""

import argparse
import email.utils
import html
import json
import math
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone


def ensure_packages() -> None:
    """自動檢查並安裝 yfinance 與 pandas。"""
    required = ["pandas", "yfinance"]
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
import yfinance as yf  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_HTML = os.path.join(BASE_DIR, "tw_premarket_dashboard.html")
TW_TZ = timezone(timedelta(hours=8))

# RSS 來源網址
RSS_FEEDS = {
    "zh": {
        "name": "中文財經焦點",
        "url": "https://news.google.com/rss/search?q=美股+費半+台積電+台股&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
    },
    "en": {
        "name": "英文國際焦點",
        "url": "https://news.google.com/rss/search?q=US+stock+market+semiconductor+Fed&hl=en-US&gl=US&ceid=US:en",
    },
}

# 美股與宏觀先行指標設定
US_MACRO_SPECS = [
    {"symbol": "TSM", "name": "台積電 ADR", "unit": "USD", "decimals": 2, "desc": "權值王領先指標"},
    {"symbol": "^SOX", "name": "費城半導體指數", "unit": "點", "decimals": 2, "desc": "全球半導體風向球"},
    {"symbol": "^IXIC", "name": "那斯達克指數", "unit": "點", "decimals": 2, "desc": "美國科技股指標"},
    {"symbol": "^GSPC", "name": "標普 500 指數", "unit": "點", "decimals": 2, "desc": "美股大盤基準"},
    {"symbol": "^VIX", "name": "VIX 恐慌指數", "unit": "點", "decimals": 2, "desc": "市場波動避險情緒"},
    {"symbol": "TWD=X", "name": "美元兌台幣匯率", "unit": "TWD", "decimals": 3, "desc": "升值利外資匯入"},
]

# 台股基準標的設定
TW_BENCHMARK_SPECS = [
    {"symbol": "^TWII", "name": "台灣加權指數", "unit": "點", "decimals": 2},
    {"symbol": "2330.TW", "name": "台積電", "unit": "元", "decimals": 2},
    {"symbol": "0050.TW", "name": "元大台灣50", "unit": "元", "decimals": 2},
]

# 中英文多空關鍵字字典 (關鍵字: 權重)
ZH_BULL_KEYWORDS = {
    "狂飆": 2.0, "飆漲": 2.0, "暴漲": 2.0, "大漲": 1.8, "強彈": 1.8, "大反彈": 1.8,
    "齊噴": 1.8, "創高": 1.8, "歷史新高": 2.0, "新高": 1.5, "反攻": 1.5, "反彈": 1.5,
    "勁揚": 1.5, "飆": 1.5, "漲逾": 1.5, "漲超": 1.5, "攻破": 1.5, "突破": 1.3,
    "收紅": 1.2, "走揚": 1.2, "走強": 1.2, "利多": 1.5, "降息": 1.5, "回神": 1.3,
    "領漲": 1.3, "買超": 1.3, "上調": 1.3, "調升": 1.3, "樂觀": 1.2, "受惠": 1.2,
    "優於預期": 1.5, "超預期": 1.5, "喜迎": 1.3, "看多": 1.5, "做多": 1.3, "加碼": 1.2,
    "止跌": 1.2, "擴大": 1.0, "成長": 1.0, "噴": 1.2, "翻紅": 1.2, "紅盤": 1.2,
}

ZH_BEAR_KEYWORDS = {
    "崩跌": 2.0, "暴跌": 2.0, "重挫": 2.0, "大跌": 1.8, "跳水": 1.8, "下殺": 1.8,
    "殺盤": 1.8, "血洗": 2.0, "跌停": 2.0, "股災": 2.0, "恐慌": 1.8, "跌逾": 1.5,
    "失守": 1.5, "跌破": 1.5, "收黑": 1.2, "走弱": 1.2, "走低": 1.2, "利空": 1.5,
    "升息": 1.5, "賣超": 1.3, "賣壓": 1.3, "下調": 1.3, "調降": 1.3, "悲觀": 1.2,
    "衝擊": 1.3, "衰退": 1.6, "通膨": 1.2, "關稅": 1.3, "制裁": 1.5, "禁令": 1.5,
    "警戒": 1.2, "避險": 1.0, "低於預期": 1.5, "不如預期": 1.5, "虧損": 1.4,
    "承壓": 1.2, "拉回": 1.0, "修正": 1.0, "看空": 1.5, "隱憂": 1.2, "翻黑": 1.2,
    "挫": 1.2, "摔": 1.3, "考驗": 0.8,
}

EN_BULL_KEYWORDS = {
    "record high": 2.0, "all-time high": 2.0, "rate cut": 1.6, "rate cuts": 1.6,
    "rally": 1.8, "rallies": 1.8, "surge": 1.8, "surges": 1.8, "soar": 1.8, "soars": 1.8,
    "jump": 1.5, "jumps": 1.5, "rebound": 1.5, "rebounds": 1.5, "climb": 1.4, "climbs": 1.4,
    "gain": 1.3, "gains": 1.3, "higher": 1.2, "bullish": 1.5, "bull": 1.2, "dovish": 1.5,
    "beat": 1.4, "beats": 1.4, "optimism": 1.3, "optimistic": 1.3, "boost": 1.3, "boosts": 1.3,
    "outperform": 1.4, "upgrade": 1.4, "upgrades": 1.4, "strong": 1.1, "growth": 1.0,
    "advance": 1.2, "advances": 1.2, "rise": 1.2, "rises": 1.2, "rising": 1.2,
    "upbeat": 1.3, "leads": 1.0, "easing": 1.2, "relief": 1.2, "boom": 1.4,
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
    "shadow": 0.9, "risk": 0.9, "risks": 0.9,
}


def clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def compute_rsi_14(close_series: pd.Series) -> pd.Series:
    """計算 14 日 Wilder's RSI。"""
    delta = close_series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, float("nan"))
    rsi = 100.0 - (100.0 / (1.0 + rs))
    # 若 avg_loss 為 0 且 avg_gain > 0 則 RSI 為 100
    rsi = rsi.where(~((avg_loss == 0) & (avg_gain > 0)), 100.0)
    return rsi


def fetch_symbol_history(symbol: str, calc_indicators: bool = False) -> dict:
    """
    透過 yfinance 抓取標的日線歷史資料，並以盤中 5 分鐘線／官方 metadata 補齊可能延遲的最新交易日收盤價。
    """
    tk = yf.Ticker(symbol)
    period = "6mo" if calc_indicators else "1mo"
    df = tk.history(period=period, interval="1d", auto_adjust=False)

    if df is None or df.empty:
        raise RuntimeError(f"無法從 yfinance 取得 {symbol} 的日線歷史資料")

    df = df[["Close"]].dropna(subset=["Close"]).copy()
    # 標準化日期索引為 YYYY-MM-DD（保留該交易所當地日期）
    df["DateStr"] = [str(idx)[:10] for idx in df.index]
    df = df.groupby("DateStr", as_index=True)["Close"].last().sort_index()

    # 嘗試使用 5m（或 1h）盤中資料與 metadata 補齊最新交易日（解決 Yahoo 日線延遲或 NaN）
    try:
        intraday = tk.history(period="5d", interval="5m", auto_adjust=False)
        if intraday is None or intraday.empty:
            intraday = tk.history(period="5d", interval="1h", auto_adjust=False)
        if intraday is not None and not intraday.empty:
            intraday = intraday.dropna(subset=["Close"])
            if not intraday.empty:
                latest_intra_date = str(intraday.index[-1])[:10]
                latest_intra_close = float(intraday["Close"].iloc[-1])

                # 檢查 metadata 是否有更精準的官方收盤價 (regularMarketPrice)
                md = getattr(tk, "history_metadata", None) or {}
                rmp = md.get("regularMarketPrice")
                if rmp is not None and not math.isnan(float(rmp)):
                    # 若與盤中最後一筆差距在合理範圍內 (3%)，採用官方收盤價
                    if abs(float(rmp) - latest_intra_close) / max(latest_intra_close, 1e-6) < 0.03:
                        latest_intra_close = float(rmp)

                last_daily_date = df.index[-1]
                if latest_intra_date > last_daily_date:
                    df.loc[latest_intra_date] = latest_intra_close
                    df = df.sort_index()
    except Exception:
        # 補齊失敗時仍以有效日線資料為主
        pass

    if len(df) < 2:
        raise RuntimeError(f"{symbol} 有效交易日資料不足 2 筆")

    latest_date = df.index[-1]
    latest_close = float(df.iloc[-1])
    prev_close = float(df.iloc[-2])
    change = latest_close - prev_close
    pct_change = (change / prev_close) * 100.0 if prev_close != 0 else 0.0

    result = {
        "symbol": symbol,
        "date": latest_date,
        "close": latest_close,
        "prev_close": prev_close,
        "change": change,
        "pct_change": pct_change,
    }

    if calc_indicators:
        ind_df = pd.DataFrame({"Close": df})
        ind_df["MA5"] = ind_df["Close"].rolling(window=5).mean()
        ind_df["MA20"] = ind_df["Close"].rolling(window=20).mean()
        ind_df["MA60"] = ind_df["Close"].rolling(window=60).mean()
        ind_df["RSI14"] = compute_rsi_14(ind_df["Close"])

        # 截取近 3 個月（約 92 個日曆日 / 最近約 65 個交易日）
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


def score_news_title(title: str, lang: str) -> dict:
    """根據中英文多空關鍵字字典判讀新聞標題情緒。"""
    bull_hits = []
    bear_hits = []
    bull_score = 0.0
    bear_score = 0.0

    if lang == "zh":
        for kw, weight in ZH_BULL_KEYWORDS.items():
            if kw in title:
                bull_hits.append(kw)
                bull_score += weight
        for kw, weight in ZH_BEAR_KEYWORDS.items():
            if kw in title:
                bear_hits.append(kw)
                bear_score += weight
    else:
        lower_title = title.lower()
        for kw, weight in EN_BULL_KEYWORDS.items():
            pattern = r"\b" + re.escape(kw) + r"\b"
            if re.search(pattern, lower_title):
                bull_hits.append(kw)
                bull_score += weight
        for kw, weight in EN_BEAR_KEYWORDS.items():
            pattern = r"\b" + re.escape(kw) + r"\b"
            if re.search(pattern, lower_title):
                bear_hits.append(kw)
                bear_score += weight

    net = round(bull_score - bear_score, 2)
    if net > 0.2:
        label = "利多"
    elif net < -0.2:
        label = "利空"
    else:
        label = "中性"

    return {
        "label": label,
        "net_score": net,
        "bull_hits": bull_hits,
        "bear_hits": bear_hits,
    }


def fetch_google_news_rss(url: str, lang: str, limit: int = 10) -> list:
    """使用內建 urllib.request 與 xml.etree.ElementTree 抓取並解析 Google News RSS。"""
    parsed = urllib.parse.urlsplit(url)
    encoded_query = urllib.parse.quote(parsed.query, safe="=&+")
    safe_url = urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, encoded_query, parsed.fragment)
    )

    req = urllib.request.Request(
        safe_url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            )
        },
    )

    with urllib.request.urlopen(req, timeout=20) as resp:
        xml_bytes = resp.read()

    root = ET.fromstring(xml_bytes)
    items = []
    seen_titles = set()

    for elem in root.findall("./channel/item"):
        raw_title = (elem.findtext("title") or "").strip()
        link = (elem.findtext("link") or "").strip()
        pub_raw = (elem.findtext("pubDate") or "").strip()
        source_elem = elem.find("source")
        source = (source_elem.text or "").strip() if source_elem is not None else ""

        if not raw_title or not link:
            continue

        # 分離末尾的 " - 媒體名稱" 以便版面更整潔（若 source 存在）
        clean_title = raw_title
        if source and clean_title.endswith(f" - {source}"):
            clean_title = clean_title[: -(len(source) + 3)].strip()

        norm_key = clean_title.lower()
        if norm_key in seen_titles:
            continue
        seen_titles.add(norm_key)

        pub_ts = 0.0
        pub_tw_str = "未知時間"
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
        items.append(
            {
                "title": clean_title,
                "source": source or ("財經媒體" if lang == "zh" else "Global Media"),
                "link": link,
                "pub_time": pub_tw_str,
                "pub_ts": pub_ts,
                "lang": lang,
                "label": sentiment["label"],
                "net_score": sentiment["net_score"],
                "bull_hits": sentiment["bull_hits"],
                "bear_hits": sentiment["bear_hits"],
            }
        )

    # 依發布時間由新到舊排序，取最新 limit 則
    items.sort(key=lambda x: x["pub_ts"], reverse=True)
    return items[:limit]


def compute_premarket_model(us_data: dict, zh_news: list, en_news: list) -> dict:
    """
    計算台股盤前多空指數 (0-100)：
    - 美股先行指標漲跌幅佔 60%（TSM 35%、^SOX 30%、^IXIC 20%、^GSPC 15%，VIX 單日大漲扣分、匯率微調）
    - 國際與台股新聞情緒佔 40%
    """
    # 1. 美股先行指標分數 (0-100)
    weights = {
        "TSM": 0.35,
        "^SOX": 0.30,
        "^IXIC": 0.20,
        "^GSPC": 0.15,
    }
    weighted_sub_score = 0.0
    for sym, w in weights.items():
        pct = us_data[sym]["pct_change"]
        # 以 ±3.5% 為滿分線性區間，中性為 50 分
        sub = 50.0 + clamp(pct / 3.5, -1.0, 1.0) * 50.0
        weighted_sub_score += sub * w

    # VIX 恐慌指數調整：單日大漲 (>= 5%) 顯著扣分，大跌 (<= -5%) 溫和加分
    vix_pct = us_data["^VIX"]["pct_change"]
    vix_close = us_data["^VIX"]["close"]
    vix_adj = 0.0
    if vix_pct >= 5.0:
        vix_adj -= min(20.0, (vix_pct - 4.0) * 1.2)
    elif vix_pct <= -5.0:
        vix_adj += min(5.0, (abs(vix_pct) - 4.0) * 0.4)
    if vix_close >= 25.0:
        vix_adj -= 3.0

    # 美元兌台幣匯率微調（升值加分、急貶扣分）
    twd_pct = us_data["TWD=X"]["pct_change"]
    fx_adj = 0.0
    if twd_pct >= 0.4:
        fx_adj -= 2.0
    elif twd_pct <= -0.4:
        fx_adj += 2.0

    us_score = round(clamp(weighted_sub_score + vix_adj + fx_adj, 0.0, 100.0), 1)

    # 2. 新聞情緒分數 (0-100)
    all_news = zh_news + en_news
    bull_count = sum(1 for n in all_news if n["label"] == "利多")
    bear_count = sum(1 for n in all_news if n["label"] == "利空")
    neutral_count = sum(1 for n in all_news if n["label"] == "中性")

    if all_news:
        capped_sum = sum(clamp(n["net_score"], -3.0, 3.0) for n in all_news)
        norm_sentiment = clamp(capped_sum / (len(all_news) * 1.4), -1.0, 1.0)
        news_score = round(50.0 + norm_sentiment * 50.0, 1)
    else:
        news_score = 50.0

    # 3. 綜合多空分數 (60% 美股 + 40% 新聞)
    composite_exact = us_score * 0.60 + news_score * 0.40
    composite_score = int(round(clamp(composite_exact, 0.0, 100.0)))

    # 燈號判定（依規格：60 以上綠燈偏多、40-59 黃燈中性震盪、39 以下紅燈偏空警戒）
    if composite_score >= 60:
        signal_key = "bull"
        signal_label = "【偏多看待】"
        signal_color_name = "綠色燈號"
    elif composite_score >= 40:
        signal_key = "neutral"
        signal_label = "【中性震盪】"
        signal_color_name = "黃色燈號"
    else:
        signal_key = "bear"
        signal_label = "【偏空警戒】"
        signal_color_name = "紅色燈號"

    return {
        "composite_score": composite_score,
        "us_score": us_score,
        "news_score": news_score,
        "vix_adj": round(vix_adj, 1),
        "fx_adj": round(fx_adj, 1),
        "signal_key": signal_key,
        "signal_label": signal_label,
        "signal_color_name": signal_color_name,
        "news_stats": {
            "total": len(all_news),
            "bull": bull_count,
            "bear": bear_count,
            "neutral": neutral_count,
        },
    }


def format_pct(val: float) -> str:
    sign = "+" if val > 0 else ""
    return f"{sign}{val:.2f}%"


def generate_summary_bullets(
    us_data: dict, tw_data: dict, zh_news: list, en_news: list, model: dict
) -> list:
    """自動生成白話「今日盤前推演摘要」條列重點。"""
    bullets = []

    # 1. 昨夜美股關鍵表現
    tsm = us_data["TSM"]
    sox = us_data["^SOX"]
    ixic = us_data["^IXIC"]
    gspc = us_data["^GSPC"]
    vix = us_data["^VIX"]
    twd = us_data["TWD=X"]

    if tsm["pct_change"] >= 1.5 and sox["pct_change"] >= 1.5:
        us_tone = "科技與半導體族群全面走強，對今日台股電子權值股開盤形成顯著正向拉抬"
    elif tsm["pct_change"] <= -1.5 and sox["pct_change"] <= -1.5:
        us_tone = "半導體與科技股承壓走弱，須留意今日台股早盤電子權值股面臨補跌或賣壓測試"
    elif (tsm["pct_change"] > 0 and sox["pct_change"] > 0):
        us_tone = "半導體雙指標溫和收紅，有利今日台股開盤氣氛偏穩"
    elif (tsm["pct_change"] < 0 and sox["pct_change"] < 0):
        us_tone = "半導體雙指標偏弱整理，預期台股早盤追價意願較為保守"
    else:
        us_tone = "美股主要指數與台積電 ADR 走勢分歧，今日台股早盤易呈現個股輪動整理格局"

    vix_note = (
        f"恐慌指數 ^VIX 收在 {vix['close']:.2f}（{format_pct(vix['pct_change'])}）"
    )
    if vix["pct_change"] >= 5.0:
        vix_note += "，單日大漲觸發避險扣分機制，盤中須防範波動放大"
    elif vix["close"] >= 25.0:
        vix_note += "，仍處 25 以上高波動警戒區，操作宜留意震盪幅度"
    elif vix["pct_change"] <= -5.0:
        vix_note += "，恐慌情緒顯著降溫"
    else:
        vix_note += "，波動情緒相對平穩"

    fx_dir = "台幣偏貶" if twd["pct_change"] > 0.1 else ("台幣偏升" if twd["pct_change"] < -0.1 else "匯率持穩")
    bullets.append(
        {
            "title": "昨夜美股與宏觀表現",
            "text": (
                f"台積電 ADR（TSM）收 {tsm['close']:.2f} 美元（{format_pct(tsm['pct_change'])}），"
                f"費城半導體（^SOX）{format_pct(sox['pct_change'])}、那斯達克 {format_pct(ixic['pct_change'])}、"
                f"標普 500 {format_pct(gspc['pct_change'])}；{us_tone}。{vix_note}；"
                f"美元兌台幣（TWD=X）報 {twd['close']:.3f}（{format_pct(twd['pct_change'])}，{fx_dir}）。"
            ),
        }
    )

    # 2. 國際新聞主要多空因子
    stats = model["news_stats"]
    all_news = zh_news + en_news
    top_bull = sorted([n for n in all_news if n["label"] == "利多"], key=lambda x: x["net_score"], reverse=True)
    top_bear = sorted([n for n in all_news if n["label"] == "利空"], key=lambda x: x["net_score"])

    news_parts = [
        f"近 {stats['total']} 則中英文財經新聞中，系統判讀 [利多] {stats['bull']} 則、[利空] {stats['bear']} 則、[中性] {stats['neutral']} 則，消息面情緒得分 {model['news_score']:.1f} 分。"
    ]
    if top_bull:
        news_parts.append(f"主要正向催化焦點如：「{top_bull[0]['title']}」。")
    if top_bear:
        news_parts.append(f"主要負面風險因子如：「{top_bear[0]['title']}」。")
    if not top_bull and not top_bear:
        news_parts.append("目前市場消息面多空訊號均不明顯，觀望氣氛濃厚。")

    bullets.append(
        {
            "title": "國際與台股新聞多空因子",
            "text": "".join(news_parts),
        }
    )

    # 3. 加權指數 ^TWII 均線支撐與壓力參考
    twii = tw_data["^TWII"]
    c = twii["close"]
    ma_pairs = [
        ("5 日線 (MA5)", twii["ma5"]),
        ("20 日月線 (MA20)", twii["ma20"]),
        ("60 日季線 (MA60)", twii["ma60"]),
    ]
    supports = sorted([(name, val) for name, val in ma_pairs if val is not None and val <= c], key=lambda x: x[1], reverse=True)
    resistances = sorted([(name, val) for name, val in ma_pairs if val is not None and val > c], key=lambda x: x[1])

    sup_str = "、".join([f"{n} {v:,.2f}" for n, v in supports]) if supports else "目前位於主要均線下方，短線先觀察前波低點與整數關卡支撐"
    res_str = "、".join([f"{n} {v:,.2f}" for n, v in resistances]) if resistances else "已站上全數短中長期均線，上方無均線反壓，留意前高獲利了結賣壓"

    rsi_val = twii["rsi14"]
    if rsi_val is None:
        rsi_desc = "RSI 資料計算中"
    elif rsi_val >= 70:
        rsi_desc = f"14 日 RSI 為 {rsi_val:.1f}（偏熱警戒區，慎防追高震盪）"
    elif rsi_val <= 30:
        rsi_desc = f"14 日 RSI 為 {rsi_val:.1f}（超賣區，具備技術面反彈契機）"
    elif rsi_val >= 50:
        rsi_desc = f"14 日 RSI 為 {rsi_val:.1f}（多方動能區間）"
    else:
        rsi_desc = f"14 日 RSI 為 {rsi_val:.1f}（空方整理區間）"

    tsmc_tw = tw_data["2330.TW"]
    etf50 = tw_data["0050.TW"]
    bullets.append(
        {
            "title": "加權指數均線支撐與壓力參考",
            "text": (
                f"台灣加權指數（^TWII）最新收盤 {c:,.2f} 點（{format_pct(twii['pct_change'])}，{twii['date']}），"
                f"下方均線支撐參考：{sup_str}；上方均線壓力參考：{res_str}；{rsi_desc}。"
                f"權值指標台積電（2330.TW）收 {tsmc_tw['close']:,.2f} 元（RSI {tsmc_tw['rsi14'] or '-'}）、"
                f"元大台灣50（0050.TW）收 {etf50['close']:,.2f} 元（RSI {etf50['rsi14'] or '-'}）。"
            ),
        }
    )

    # 4. 免責聲明
    bullets.append(
        {
            "title": "風險提示與免責聲明",
            "text": (
                f"今日綜合盤前多空指數為 {model['composite_score']} 分，對應 {model['signal_color_name']} {model['signal_label']}"
                f"（美股先行指標 {model['us_score']:.1f} 分 × 60% ＋ 新聞情緒 {model['news_score']:.1f} 分 × 40%）。"
                "以上內容僅供量化指標與市場情緒參考，非投資建議或獲利保證，盤中仍須留意現貨量能與期指變化。"
            ),
        }
    )

    return bullets


def build_chart_payload(twii_data: dict, tsm_data: dict) -> dict:
    """整理近 3 個月 ^TWII 均線走勢與 ^TWII vs TSM 雙軸／標準化對照圖資料。"""
    twii_hist = twii_data["history"]
    tsm_hist = tsm_data["history"]

    # 建立聯合日期軸，讓 ^TWII 與 TSM 在同一時間軸上精準對照（跨市休市日以 null 搭配 spanGaps 處理）
    twii_map = {row["date"]: row for row in twii_hist}
    tsm_map = {row["date"]: row for row in tsm_hist}
    all_dates = sorted(set(twii_map.keys()) | set(tsm_map.keys()))

    # 以聯集起始日各自第一個有效收盤價作為 0% 基準，計算累積漲跌幅 (%)
    first_twii = next((twii_map[d]["close"] for d in all_dates if d in twii_map), None)
    first_tsm = next((tsm_map[d]["close"] for d in all_dates if d in tsm_map), None)

    twii_aligned_close = []
    tsm_aligned_close = []
    twii_norm_pct = []
    tsm_norm_pct = []

    for d in all_dates:
        if d in twii_map:
            c = twii_map[d]["close"]
            twii_aligned_close.append(c)
            twii_norm_pct.append(round(((c / first_twii) - 1.0) * 100.0, 2) if first_twii else None)
        else:
            twii_aligned_close.append(None)
            twii_norm_pct.append(None)

        if d in tsm_map:
            c = tsm_map[d]["close"]
            tsm_aligned_close.append(c)
            tsm_norm_pct.append(round(((c / first_tsm) - 1.0) * 100.0, 2) if first_tsm else None)
        else:
            tsm_aligned_close.append(None)
            tsm_norm_pct.append(None)

    return {
        "twii_dates": [r["date"] for r in twii_hist],
        "twii_close": [r["close"] for r in twii_hist],
        "twii_ma5": [r["ma5"] for r in twii_hist],
        "twii_ma20": [r["ma20"] for r in twii_hist],
        "twii_ma60": [r["ma60"] for r in twii_hist],
        "compare_dates": all_dates,
        "compare_twii_close": twii_aligned_close,
        "compare_tsm_close": tsm_aligned_close,
        "compare_twii_pct": twii_norm_pct,
        "compare_tsm_pct": tsm_norm_pct,
    }


def render_html(
    updated_at: str,
    us_data: dict,
    tw_data: dict,
    zh_news: list,
    en_news: list,
    model: dict,
    bullets: list,
    chart_payload: dict,
) -> str:
    """生成深色專業金融風格互動式 HTML 儀表板。"""

    def change_class(val: float) -> str:
        # 台股習慣：紅漲綠跌
        if val > 0:
            return "tw-up"
        if val < 0:
            return "tw-down"
        return "tw-flat"

    def fmt_signed(val: float, decimals: int = 2) -> str:
        sign = "+" if val > 0 else ""
        return f"{sign}{val:,.{decimals}f}"

    # 1. 美股與宏觀數據卡片 HTML
    us_cards_html = []
    for spec in US_MACRO_SPECS:
        sym = spec["symbol"]
        d = us_data[sym]
        dec = spec["decimals"]
        cls = change_class(d["pct_change"])
        arrow = "▲" if d["pct_change"] > 0 else ("▼" if d["pct_change"] < 0 else "▬")
        us_cards_html.append(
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

    # 2. 台股基準標的技術指標卡片 HTML
    tw_cards_html = []
    for spec in TW_BENCHMARK_SPECS:
        sym = spec["symbol"]
        d = tw_data[sym]
        dec = spec["decimals"]
        cls = change_class(d["pct_change"])
        arrow = "▲" if d["pct_change"] > 0 else ("▼" if d["pct_change"] < 0 else "▬")

        ma5_s = f"{d['ma5']:,.{dec}f}" if d["ma5"] is not None else "N/A"
        ma20_s = f"{d['ma20']:,.{dec}f}" if d["ma20"] is not None else "N/A"
        ma60_s = f"{d['ma60']:,.{dec}f}" if d["ma60"] is not None else "N/A"
        rsi_v = d["rsi14"]
        if rsi_v is None:
            rsi_badge = '<span class="rsi-tag rsi-mid">N/A</span>'
        elif rsi_v >= 70:
            rsi_badge = f'<span class="rsi-tag rsi-hot">{rsi_v:.1f} 偏熱</span>'
        elif rsi_v <= 30:
            rsi_badge = f'<span class="rsi-tag rsi-cold">{rsi_v:.1f} 超賣</span>'
        else:
            rsi_badge = f'<span class="rsi-tag rsi-mid">{rsi_v:.1f} 中性</span>'

        # 均線排列狀態
        c = d["close"]
        if d["ma5"] and d["ma20"] and d["ma60"]:
            if c > d["ma5"] and c > d["ma20"] and c > d["ma60"]:
                trend_tag = '<span class="trend-tag trend-up">站上全均線</span>'
            elif c < d["ma5"] and c < d["ma20"] and c < d["ma60"]:
                trend_tag = '<span class="trend-tag trend-down">全均線下方</span>'
            else:
                trend_tag = '<span class="trend-tag trend-mix">均線糾結整理</span>'
        else:
            trend_tag = '<span class="trend-tag trend-mix">資料累積中</span>'

        tw_cards_html.append(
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
                    <div class="ma-item">
                        <span class="ma-label">MA5 週線</span>
                        <span class="ma-val">{ma5_s}</span>
                    </div>
                    <div class="ma-item">
                        <span class="ma-label">MA20 月線</span>
                        <span class="ma-val">{ma20_s}</span>
                    </div>
                    <div class="ma-item">
                        <span class="ma-label">MA60 季線</span>
                        <span class="ma-val">{ma60_s}</span>
                    </div>
                    <div class="ma-item">
                        <span class="ma-label">14 日 RSI</span>
                        <span class="ma-val">{rsi_badge}</span>
                    </div>
                </div>
            </div>
            """
        )

    # 3. 摘要條列 HTML
    summary_html = "\n".join(
        f"""
        <li>
            <span class="bullet-title">{html.escape(b['title'])}：</span>
            <span class="bullet-text">{html.escape(b['text'])}</span>
        </li>
        """
        for b in bullets
    )

    # 4. 新聞列表 HTML
    def render_news_items(news_list: list) -> str:
        if not news_list:
            return '<div class="news-empty">目前無法取得新聞資料，請稍後重試。</div>'
        rows = []
        for item in news_list:
            lbl = item["label"]
            if lbl == "利多":
                badge_cls = "tag-bull"
                sent_attr = "bull"
            elif lbl == "利空":
                badge_cls = "tag-bear"
                sent_attr = "bear"
            else:
                badge_cls = "tag-neutral"
                sent_attr = "neutral"

            rows.append(
                f"""
                <article class="news-item" data-sentiment="{sent_attr}">
                    <div class="news-top">
                        <span class="news-badge {badge_cls}">[{html.escape(lbl)}]</span>
                        <span class="news-meta">{html.escape(item['source'])} · <span class="mono">{html.escape(item['pub_time'])}</span></span>
                    </div>
                    <a class="news-link" href="{html.escape(item['link'])}" target="_blank" rel="noopener noreferrer">
                        {html.escape(item['title'])}
                    </a>
                </article>
                """
            )
        return "\n".join(rows)

    zh_news_html = render_news_items(zh_news)
    en_news_html = render_news_items(en_news)

    # 確保 JSON 內嵌至 <script> 安全
    chart_json = json.dumps(chart_payload, ensure_ascii=False).replace("</", "<\\/")

    signal_key = model["signal_key"]
    score = model["composite_score"]
    stats = model["news_stats"]

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>台股盤前多空推演儀表板</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@500;700&family=Noto+Sans+TC:wght@400;500;700;900&display=swap" rel="stylesheet" />
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
  <style>
    :root {{
      --bg-base: #070d19;
      --bg-surface: #0f172a;
      --bg-card: #131e33;
      --bg-card-hover: #182742;
      --border: #22324f;
      --text-primary: #f1f5f9;
      --text-secondary: #94a3b8;
      --text-muted: #64748b;

      /* 台股漲跌習慣：紅漲綠跌 */
      --tw-up: #ff4d5a;
      --tw-up-bg: rgba(255, 77, 90, 0.14);
      --tw-down: #00d084;
      --tw-down-bg: rgba(0, 208, 132, 0.14);

      /* 決策燈號語意：綠燈偏多 / 黃燈震盪 / 紅燈警戒 */
      --sig-bull: #22c55e;
      --sig-bull-glow: rgba(34, 197, 94, 0.35);
      --sig-neutral: #facc15;
      --sig-neutral-glow: rgba(250, 204, 21, 0.35);
      --sig-bear: #ef4444;
      --sig-bear-glow: rgba(239, 68, 68, 0.35);

      --accent-blue: #38bdf8;
      --accent-amber: #f59e0b;
      --accent-purple: #a78bfa;
    }}

    * {{
      box-sizing: border-box;
      margin: 0;
      padding: 0;
    }}

    body {{
      font-family: "Noto Sans TC", "Microsoft JhengHei", -apple-system, BlinkMacSystemFont, sans-serif;
      background: radial-gradient(circle at 15% 0%, #101f3d 0%, var(--bg-base) 55%);
      color: var(--text-primary);
      line-height: 1.6;
      min-height: 100vh;
      padding: 24px 20px 48px;
    }}

    .mono {{
      font-family: "JetBrains Mono", "Consolas", monospace;
    }}

    .container {{
      max-width: 1400px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 24px;
    }}

    /* 頁首標題 */
    .top-bar {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 16px;
    }}

    .brand-title {{
      display: flex;
      align-items: center;
      gap: 12px;
    }}

    .brand-dot {{
      width: 12px;
      height: 12px;
      border-radius: 50%;
      background: var(--accent-blue);
      box-shadow: 0 0 12px var(--accent-blue);
    }}

    .brand-title h1 {{
      font-size: 1.55rem;
      font-weight: 900;
      letter-spacing: 0.03em;
    }}

    .brand-sub {{
      font-size: 0.85rem;
      color: var(--text-secondary);
      margin-top: 2px;
    }}

    .update-badge {{
      background: var(--bg-card);
      border: 1px solid var(--border);
      padding: 8px 14px;
      border-radius: 10px;
      font-size: 0.85rem;
      color: var(--text-secondary);
    }}

    .update-badge strong {{
      color: var(--text-primary);
    }}

    /* 頂部決策看板 */
    .hero-panel {{
      background: linear-gradient(145deg, #132038 0%, #0d1628 100%);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 24px;
      display: grid;
      grid-template-columns: 340px 1fr;
      gap: 28px;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.35);
    }}

    .signal-box {{
      background: rgba(7, 13, 25, 0.55);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 22px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      gap: 16px;
    }}

    .signal-header {{
      display: flex;
      align-items: center;
      gap: 14px;
    }}

    .traffic-light {{
      width: 44px;
      height: 44px;
      border-radius: 50%;
      flex-shrink: 0;
      position: relative;
    }}

    .signal-bull .traffic-light {{
      background: radial-gradient(circle at 35% 35%, #86efac, var(--sig-bull));
      box-shadow: 0 0 24px var(--sig-bull-glow), 0 0 8px var(--sig-bull);
    }}
    .signal-neutral .traffic-light {{
      background: radial-gradient(circle at 35% 35%, #fef08a, var(--sig-neutral));
      box-shadow: 0 0 24px var(--sig-neutral-glow), 0 0 8px var(--sig-neutral);
    }}
    .signal-bear .traffic-light {{
      background: radial-gradient(circle at 35% 35%, #fca5a5, var(--sig-bear));
      box-shadow: 0 0 24px var(--sig-bear-glow), 0 0 8px var(--sig-bear);
    }}

    .signal-caption {{
      font-size: 0.8rem;
      color: var(--text-secondary);
      letter-spacing: 0.05em;
    }}

    .signal-title {{
      font-size: 1.5rem;
      font-weight: 900;
      letter-spacing: 0.04em;
    }}

    .signal-bull .signal-title {{ color: var(--sig-bull); }}
    .signal-neutral .signal-title {{ color: var(--sig-neutral); }}
    .signal-bear .signal-title {{ color: var(--sig-bear); }}

    .score-display {{
      display: flex;
      align-items: baseline;
      gap: 8px;
    }}

    .score-num {{
      font-size: 3.1rem;
      font-weight: 700;
      line-height: 1;
    }}

    .signal-bull .score-num {{ color: var(--sig-bull); }}
    .signal-neutral .score-num {{ color: var(--sig-neutral); }}
    .signal-bear .score-num {{ color: var(--sig-bear); }}

    .score-max {{
      font-size: 1rem;
      color: var(--text-muted);
    }}

    .gauge-wrap {{
      position: relative;
      padding-top: 6px;
    }}

    .gauge-bar {{
      height: 10px;
      border-radius: 999px;
      background: linear-gradient(90deg, #ef4444 0%, #ef4444 39%, #facc15 40%, #facc15 59%, #22c55e 60%, #22c55e 100%);
      position: relative;
    }}

    .gauge-marker {{
      position: absolute;
      top: 2px;
      width: 4px;
      height: 18px;
      background: #ffffff;
      border-radius: 2px;
      box-shadow: 0 0 8px rgba(255, 255, 255, 0.9);
      transform: translateX(-50%);
    }}

    .gauge-labels {{
      display: flex;
      justify-content: space-between;
      font-size: 0.72rem;
      color: var(--text-muted);
      margin-top: 6px;
    }}

    .factor-breakdown {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      border-top: 1px solid var(--border);
      padding-top: 14px;
    }}

    .factor-item {{
      background: rgba(19, 30, 51, 0.8);
      border-radius: 10px;
      padding: 10px 12px;
    }}

    .factor-name {{
      font-size: 0.75rem;
      color: var(--text-secondary);
    }}

    .factor-val {{
      font-size: 1.15rem;
      font-weight: 700;
      color: var(--text-primary);
      margin-top: 2px;
    }}

    /* 盤前推演摘要 */
    .summary-box {{
      display: flex;
      flex-direction: column;
      gap: 12px;
    }}

    .section-heading {{
      font-size: 1.08rem;
      font-weight: 700;
      color: var(--text-primary);
      display: flex;
      align-items: center;
      gap: 8px;
    }}

    .section-heading::before {{
      content: "";
      width: 4px;
      height: 18px;
      border-radius: 2px;
      background: var(--accent-blue);
      display: inline-block;
    }}

    .summary-list {{
      list-style: none;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }}

    .summary-list li {{
      background: rgba(15, 23, 42, 0.65);
      border: 1px solid rgba(34, 50, 79, 0.85);
      border-left: 3px solid var(--accent-blue);
      border-radius: 10px;
      padding: 11px 14px;
      font-size: 0.92rem;
    }}

    .summary-list li:last-child {{
      border-left-color: var(--text-muted);
      color: var(--text-secondary);
      font-size: 0.85rem;
    }}

    .bullet-title {{
      font-weight: 700;
      color: #e2e8f0;
    }}

    .bullet-text {{
      color: #cbd5e1;
    }}

    /* 通用區塊標題列 */
    .section-block {{
      display: flex;
      flex-direction: column;
      gap: 14px;
    }}

    .section-top {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }}

    .legend-hint {{
      font-size: 0.8rem;
      color: var(--text-muted);
    }}

    /* 美股與宏觀卡片網格 */
    .metrics-grid {{
      display: grid;
      grid-template-columns: repeat(6, 1fr);
      gap: 14px;
    }}

    .metric-card {{
      background: var(--bg-card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 16px;
      display: flex;
      flex-direction: column;
      gap: 8px;
      transition: transform 0.15s ease, background 0.15s ease, border-color 0.15s ease;
    }}

    .metric-card:hover {{
      transform: translateY(-2px);
      background: var(--bg-card-hover);
      border-color: #334e7c;
    }}

    .metric-header {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 6px;
    }}

    .metric-name {{
      font-size: 0.95rem;
      font-weight: 700;
      color: var(--text-primary);
    }}

    .metric-symbol {{
      font-size: 0.74rem;
      color: var(--text-muted);
      margin-top: 2px;
    }}

    .date-chip {{
      font-size: 0.68rem;
      color: var(--text-secondary);
      background: rgba(15, 23, 42, 0.8);
      border: 1px solid var(--border);
      padding: 2px 6px;
      border-radius: 6px;
      white-space: nowrap;
    }}

    .metric-price {{
      font-size: 1.4rem;
      font-weight: 700;
      color: var(--text-primary);
      margin-top: 2px;
    }}

    .unit {{
      font-size: 0.75rem;
      font-weight: 400;
      color: var(--text-muted);
    }}

    .metric-change {{
      font-size: 0.9rem;
      font-weight: 700;
      display: inline-flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      padding: 4px 8px;
      border-radius: 8px;
      width: fit-content;
    }}

    .diff-pts {{
      font-size: 0.78rem;
      font-weight: 500;
      opacity: 0.9;
    }}

    .tw-up {{
      color: var(--tw-up);
      background: var(--tw-up-bg);
    }}

    .tw-down {{
      color: var(--tw-down);
      background: var(--tw-down-bg);
    }}

    .tw-flat {{
      color: var(--text-secondary);
      background: rgba(148, 163, 184, 0.14);
    }}

    /* 台股基準技術面卡片 */
    .tw-grid {{
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 16px;
    }}

    .tw-card {{
      background: var(--bg-card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 18px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }}

    .tw-card-top {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 8px;
    }}

    .sym-inline {{
      font-size: 0.8rem;
      font-weight: 500;
      color: var(--accent-blue);
      margin-left: 4px;
    }}

    .trend-tag {{
      font-size: 0.74rem;
      font-weight: 700;
      padding: 3px 9px;
      border-radius: 999px;
      white-space: nowrap;
    }}

    .trend-up {{ background: rgba(255, 77, 90, 0.16); color: #ff7a84; border: 1px solid rgba(255, 77, 90, 0.35); }}
    .trend-down {{ background: rgba(0, 208, 132, 0.16); color: #4ade80; border: 1px solid rgba(0, 208, 132, 0.35); }}
    .trend-mix {{ background: rgba(250, 204, 21, 0.15); color: #fde047; border: 1px solid rgba(250, 204, 21, 0.3); }}

    .tw-price-row {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
    }}

    .tw-price {{
      font-size: 1.55rem;
      font-weight: 700;
    }}

    .ma-grid {{
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 10px;
      border-top: 1px solid var(--border);
      padding-top: 12px;
    }}

    .ma-item {{
      background: rgba(7, 13, 25, 0.5);
      border-radius: 8px;
      padding: 8px 10px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 0.82rem;
    }}

    .ma-label {{
      color: var(--text-secondary);
      font-family: "Noto Sans TC", sans-serif;
    }}

    .ma-val {{
      font-weight: 700;
      color: var(--text-primary);
    }}

    .rsi-tag {{
      font-size: 0.76rem;
      padding: 2px 6px;
      border-radius: 6px;
    }}
    .rsi-hot {{ background: rgba(255, 77, 90, 0.2); color: #ff7a84; }}
    .rsi-cold {{ background: rgba(0, 208, 132, 0.2); color: #4ade80; }}
    .rsi-mid {{ background: rgba(56, 189, 248, 0.18); color: #7dd3fc; }}

    /* 圖表區 */
    .charts-grid {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 18px;
    }}

    .chart-card {{
      background: var(--bg-card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 20px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }}

    .chart-header {{
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }}

    .chart-title {{
      font-size: 1rem;
      font-weight: 700;
    }}

    .chart-sub {{
      font-size: 0.78rem;
      color: var(--text-muted);
    }}

    .chart-canvas-wrap {{
      position: relative;
      height: 340px;
      width: 100%;
    }}

    .toggle-group {{
      display: inline-flex;
      background: rgba(7, 13, 25, 0.75);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 3px;
      gap: 4px;
    }}

    .toggle-btn {{
      border: none;
      background: transparent;
      color: var(--text-secondary);
      font-family: inherit;
      font-size: 0.78rem;
      font-weight: 600;
      padding: 5px 10px;
      border-radius: 6px;
      cursor: pointer;
      transition: all 0.15s ease;
    }}

    .toggle-btn.active {{
      background: var(--accent-blue);
      color: #071120;
    }}

    /* 新聞專區 */
    .news-controls {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
    }}

    .filter-btn {{
      border: 1px solid var(--border);
      background: var(--bg-card);
      color: var(--text-secondary);
      font-family: inherit;
      font-size: 0.8rem;
      font-weight: 600;
      padding: 6px 12px;
      border-radius: 999px;
      cursor: pointer;
      transition: all 0.15s ease;
    }}

    .filter-btn.active {{
      background: var(--accent-blue);
      border-color: var(--accent-blue);
      color: #071120;
    }}

    .news-grid {{
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 18px;
    }}

    .news-column {{
      background: var(--bg-card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 18px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }}

    .news-col-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding-bottom: 10px;
      border-bottom: 1px solid var(--border);
    }}

    .news-col-title {{
      font-size: 1rem;
      font-weight: 700;
    }}

    .news-list {{
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}

    .news-item {{
      background: rgba(7, 13, 25, 0.5);
      border: 1px solid rgba(34, 50, 79, 0.75);
      border-radius: 10px;
      padding: 12px 14px;
      display: flex;
      flex-direction: column;
      gap: 6px;
      transition: border-color 0.15s ease, background 0.15s ease;
    }}

    .news-item:hover {{
      border-color: #38bdf8;
      background: rgba(15, 29, 54, 0.8);
    }}

    .news-item.hidden {{
      display: none;
    }}

    .news-top {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
    }}

    .news-badge {{
      font-size: 0.75rem;
      font-weight: 700;
      padding: 2px 8px;
      border-radius: 6px;
    }}

    .tag-bull {{
      background: rgba(255, 77, 90, 0.18);
      color: #ff6b76;
      border: 1px solid rgba(255, 77, 90, 0.35);
    }}

    .tag-bear {{
      background: rgba(0, 208, 132, 0.18);
      color: #34d399;
      border: 1px solid rgba(0, 208, 132, 0.35);
    }}

    .tag-neutral {{
      background: rgba(148, 163, 184, 0.16);
      color: #cbd5e1;
      border: 1px solid rgba(148, 163, 184, 0.3);
    }}

    .news-meta {{
      font-size: 0.75rem;
      color: var(--text-muted);
    }}

    .news-link {{
      color: var(--text-primary);
      text-decoration: none;
      font-size: 0.92rem;
      font-weight: 500;
      line-height: 1.45;
    }}

    .news-link:hover {{
      color: var(--accent-blue);
      text-decoration: underline;
    }}

    .news-empty {{
      color: var(--text-muted);
      font-size: 0.9rem;
      padding: 16px 0;
      text-align: center;
    }}

    footer {{
      text-align: center;
      font-size: 0.78rem;
      color: var(--text-muted);
      border-top: 1px solid var(--border);
      padding-top: 18px;
      margin-top: 8px;
    }}

    /* 響應式版面 */
    @media (max-width: 1200px) {{
      .metrics-grid {{ grid-template-columns: repeat(3, 1fr); }}
      .charts-grid {{ grid-template-columns: 1fr; }}
    }}

    @media (max-width: 960px) {{
      .hero-panel {{ grid-template-columns: 1fr; }}
      .tw-grid {{ grid-template-columns: 1fr; }}
      .news-grid {{ grid-template-columns: 1fr; }}
    }}

    @media (max-width: 640px) {{
      .metrics-grid {{ grid-template-columns: repeat(2, 1fr); }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <!-- 頁首 -->
    <header class="top-bar">
      <div class="brand-title">
        <div class="brand-dot"></div>
        <div>
          <h1>台股盤前多空推演儀表板</h1>
          <div class="brand-sub">跨市場先行指標 × 均線技術位階 × 國際財經消息情緒量化模型</div>
        </div>
      </div>
      <div class="update-badge">
        資料更新時間：<strong class="mono">{html.escape(updated_at)}</strong>（台灣時間）
      </div>
    </header>

    <!-- 頂部決策看板 -->
    <section class="hero-panel">
      <div class="signal-box signal-{signal_key}">
        <div class="signal-header">
          <div class="traffic-light" title="{html.escape(model['signal_color_name'])}"></div>
          <div>
            <div class="signal-caption">今日盤前綜合判定（{html.escape(model['signal_color_name'])}）</div>
            <div class="signal-title">{html.escape(model['signal_label'])}</div>
          </div>
        </div>

        <div class="score-display">
          <span class="score-num mono">{score}</span>
          <span class="score-max mono">/ 100 分</span>
        </div>

        <div class="gauge-wrap">
          <div class="gauge-bar"></div>
          <div class="gauge-marker" style="left: {score}%;"></div>
          <div class="gauge-labels mono">
            <span>0 偏空警戒</span>
            <span>40 震盪</span>
            <span>60 偏多</span>
            <span>100</span>
          </div>
        </div>

        <div class="factor-breakdown">
          <div class="factor-item">
            <div class="factor-name">美股先行指標 (60%)</div>
            <div class="factor-val mono">{model['us_score']:.1f} <span class="unit">分</span></div>
          </div>
          <div class="factor-item">
            <div class="factor-name">新聞情緒分數 (40%)</div>
            <div class="factor-val mono">{model['news_score']:.1f} <span class="unit">分</span></div>
          </div>
        </div>
      </div>

      <div class="summary-box">
        <h2 class="section-heading">今日盤前推演摘要</h2>
        <ul class="summary-list">
          {summary_html}
        </ul>
      </div>
    </section>

    <!-- 美股與宏觀先行指標卡片 -->
    <section class="section-block">
      <div class="section-top">
        <h2 class="section-heading">昨夜美股與宏觀先行指標</h2>
        <span class="legend-hint">報價配色採台股習慣：<span style="color: var(--tw-up); font-weight: 700;">紅漲</span> ／ <span style="color: var(--tw-down); font-weight: 700;">綠跌</span></span>
      </div>
      <div class="metrics-grid">
        {''.join(us_cards_html)}
      </div>
    </section>

    <!-- 台股基準標的與技術指標 -->
    <section class="section-block">
      <div class="section-top">
        <h2 class="section-heading">台股基準標的與近 3 個月技術位階（MA5 / MA20 / MA60 / 14 日 RSI）</h2>
        <span class="legend-hint">均線與 RSI 採近 6 個月完整日線計算，確保近 3 個月數值無斷層</span>
      </div>
      <div class="tw-grid">
        {''.join(tw_cards_html)}
      </div>
    </section>

    <!-- 互動走勢圖 -->
    <section class="section-block">
      <div class="section-top">
        <h2 class="section-heading">近 3 個月互動走勢對照圖</h2>
        <span class="legend-hint">點擊圖例可顯示／隱藏均線，滑鼠移至曲線上方可檢視精確數值</span>
      </div>
      <div class="charts-grid">
        <div class="chart-card">
          <div class="chart-header">
            <div>
              <div class="chart-title">^TWII 台灣加權指數與均線走勢</div>
              <div class="chart-sub">收盤價搭配 MA5（週線）、MA20（月線）、MA60（季線）</div>
            </div>
          </div>
          <div class="chart-canvas-wrap">
            <canvas id="twiiMaChart"></canvas>
          </div>
        </div>

        <div class="chart-card">
          <div class="chart-header">
            <div>
              <div class="chart-title">^TWII 加權指數 vs TSM 台積電 ADR 對照</div>
              <div class="chart-sub" id="compareSubText">雙軸價格對照：左軸 ^TWII（點）、右軸 TSM（美元）</div>
            </div>
            <div class="toggle-group">
              <button class="toggle-btn active" id="btnDualAxis" onclick="switchCompareMode('dual')">雙軸價格</button>
              <button class="toggle-btn" id="btnNormPct" onclick="switchCompareMode('pct')">累積漲跌幅 %</button>
            </div>
          </div>
          <div class="chart-canvas-wrap">
            <canvas id="compareChart"></canvas>
          </div>
        </div>
      </div>
    </section>

    <!-- 國際與台股新聞列表 -->
    <section class="section-block">
      <div class="section-top">
        <h2 class="section-heading">國際與台股財經新聞情緒掃描（中英文各最新 10 則）</h2>
        <div class="news-controls">
          <button class="filter-btn active" data-filter="all" onclick="filterNews('all', this)">全部（{stats['total']}）</button>
          <button class="filter-btn" data-filter="bull" onclick="filterNews('bull', this)">[利多]（{stats['bull']}）</button>
          <button class="filter-btn" data-filter="bear" onclick="filterNews('bear', this)">[利空]（{stats['bear']}）</button>
          <button class="filter-btn" data-filter="neutral" onclick="filterNews('neutral', this)">[中性]（{stats['neutral']}）</button>
        </div>
      </div>

      <div class="news-grid">
        <div class="news-column">
          <div class="news-col-header">
            <div class="news-col-title">中文財經焦點（Google News 台灣）</div>
            <span class="date-chip">最新 {len(zh_news)} 則</span>
          </div>
          <div class="news-list">
            {zh_news_html}
          </div>
        </div>

        <div class="news-column">
          <div class="news-col-header">
            <div class="news-col-title">英文國際焦點（Google News 美國）</div>
            <span class="date-chip">最新 {len(en_news)} 則</span>
          </div>
          <div class="news-list">
            {en_news_html}
          </div>
        </div>
      </div>
    </section>

    <footer>
      資料來源：Yahoo Finance（yfinance）與 Google News RSS｜本儀表板僅供盤前量化與情緒研究參考，不構成任何投資建議。
    </footer>
  </div>

  <script>
    const CHART_DATA = {chart_json};

    Chart.defaults.color = '#94a3b8';
    Chart.defaults.borderColor = 'rgba(34, 50, 79, 0.7)';
    Chart.defaults.font.family = '"Noto Sans TC", "JetBrains Mono", sans-serif';

    // 圖表 1：^TWII 加權指數 + MA5 / MA20 / MA60
    const twiiCtx = document.getElementById('twiiMaChart').getContext('2d');
    new Chart(twiiCtx, {{
      type: 'line',
      data: {{
        labels: CHART_DATA.twii_dates,
        datasets: [
          {{
            label: '^TWII 收盤價',
            data: CHART_DATA.twii_close,
            borderColor: '#38bdf8',
            backgroundColor: 'rgba(56, 189, 248, 0.12)',
            borderWidth: 2.4,
            pointRadius: 0,
            pointHoverRadius: 5,
            fill: true,
            tension: 0.15,
            spanGaps: true
          }},
          {{
            label: 'MA5 週線',
            data: CHART_DATA.twii_ma5,
            borderColor: '#facc15',
            borderWidth: 1.5,
            pointRadius: 0,
            pointHoverRadius: 4,
            tension: 0.15,
            spanGaps: true
          }},
          {{
            label: 'MA20 月線',
            data: CHART_DATA.twii_ma20,
            borderColor: '#fb7185',
            borderWidth: 1.6,
            pointRadius: 0,
            pointHoverRadius: 4,
            tension: 0.15,
            spanGaps: true
          }},
          {{
            label: 'MA60 季線',
            data: CHART_DATA.twii_ma60,
            borderColor: '#a78bfa',
            borderWidth: 1.8,
            borderDash: [5, 4],
            pointRadius: 0,
            pointHoverRadius: 4,
            tension: 0.15,
            spanGaps: true
          }}
        ]
      }},
      options: {{
        responsive: true,
        maintainAspectRatio: false,
        interaction: {{ mode: 'index', intersect: false }},
        plugins: {{
          legend: {{
            position: 'top',
            labels: {{ boxWidth: 14, usePointStyle: true, padding: 14 }}
          }},
          tooltip: {{
            backgroundColor: 'rgba(7, 13, 25, 0.95)',
            borderColor: '#334e7c',
            borderWidth: 1,
            padding: 10,
            callbacks: {{
              label: (ctx) => {{
                const v = ctx.parsed.y;
                return v == null ? ctx.dataset.label + ': N/A' : `${{ctx.dataset.label}}: ${{v.toLocaleString('en-US', {{minimumFractionDigits: 2, maximumFractionDigits: 2}})}}`;
              }}
            }}
          }}
        }},
        scales: {{
          x: {{
            ticks: {{ maxTicksLimit: 8 }},
            grid: {{ display: false }}
          }},
          y: {{
            position: 'right',
            ticks: {{
              callback: (v) => v.toLocaleString('en-US')
            }}
          }}
        }}
      }}
    }});

    // 圖表 2：^TWII vs TSM 對照圖（支援雙軸價格 / 累積漲跌幅切換）
    const cmpCtx = document.getElementById('compareChart').getContext('2d');
    let compareChart = null;

    function renderCompareChart(mode) {{
      if (compareChart) {{
        compareChart.destroy();
      }}
      const isDual = mode === 'dual';
      document.getElementById('compareSubText').textContent = isDual
        ? '雙軸價格對照：左軸 ^TWII（點）、右軸 TSM（美元）'
        : '標準化對照：以近 3 個月起始日為 0% 基準之累積漲跌幅（%）';

      compareChart = new Chart(cmpCtx, {{
        type: 'line',
        data: {{
          labels: CHART_DATA.compare_dates,
          datasets: [
            {{
              label: isDual ? '^TWII 台灣加權指數 (左軸)' : '^TWII 累積漲跌幅 (%)',
              data: isDual ? CHART_DATA.compare_twii_close : CHART_DATA.compare_twii_pct,
              borderColor: '#38bdf8',
              backgroundColor: 'rgba(56, 189, 248, 0.08)',
              borderWidth: 2.2,
              pointRadius: 0,
              pointHoverRadius: 5,
              tension: 0.15,
              spanGaps: true,
              yAxisID: 'y'
            }},
            {{
              label: isDual ? 'TSM 台積電 ADR (右軸 USD)' : 'TSM 台積電 ADR 累積漲跌幅 (%)',
              data: isDual ? CHART_DATA.compare_tsm_close : CHART_DATA.compare_tsm_pct,
              borderColor: '#f59e0b',
              backgroundColor: 'rgba(245, 158, 11, 0.08)',
              borderWidth: 2.2,
              pointRadius: 0,
              pointHoverRadius: 5,
              tension: 0.15,
              spanGaps: true,
              yAxisID: isDual ? 'y1' : 'y'
            }}
          ]
        }},
        options: {{
          responsive: true,
          maintainAspectRatio: false,
          interaction: {{ mode: 'index', intersect: false }},
          plugins: {{
            legend: {{
              position: 'top',
              labels: {{ boxWidth: 14, usePointStyle: true, padding: 14 }}
            }},
            tooltip: {{
              backgroundColor: 'rgba(7, 13, 25, 0.95)',
              borderColor: '#334e7c',
              borderWidth: 1,
              padding: 10,
              callbacks: {{
                label: (ctx) => {{
                  const v = ctx.parsed.y;
                  if (v == null) return `${{ctx.dataset.label}}: 休市`;
                  if (!isDual) {{
                    const sign = v > 0 ? '+' : '';
                    return `${{ctx.dataset.label}}: ${{sign}}${{v.toFixed(2)}}%`;
                  }}
                  return `${{ctx.dataset.label}}: ${{v.toLocaleString('en-US', {{minimumFractionDigits: 2, maximumFractionDigits: 2}})}}`;
                }}
              }}
            }}
          }},
          scales: {{
            x: {{
              ticks: {{ maxTicksLimit: 8 }},
              grid: {{ display: false }}
            }},
            y: {{
              type: 'linear',
              position: 'left',
              ticks: {{
                callback: (v) => isDual ? v.toLocaleString('en-US') : `${{v > 0 ? '+' : ''}}${{v}}%`
              }}
            }},
            y1: isDual ? {{
              type: 'linear',
              position: 'right',
              grid: {{ drawOnChartArea: false }},
              ticks: {{
                color: '#f59e0b',
                callback: (v) => '$' + v.toFixed(0)
              }}
            }} : {{ display: false }}
          }}
        }}
      }});
    }}

    function switchCompareMode(mode) {{
      document.getElementById('btnDualAxis').classList.toggle('active', mode === 'dual');
      document.getElementById('btnNormPct').classList.toggle('active', mode === 'pct');
      renderCompareChart(mode);
    }}

    renderCompareChart('dual');

    // 新聞多空篩選互動
    function filterNews(sentiment, btnEl) {{
      document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
      if (btnEl) btnEl.classList.add('active');
      document.querySelectorAll('.news-item').forEach(item => {{
        const match = sentiment === 'all' || item.dataset.sentiment === sentiment;
        item.classList.toggle('hidden', !match);
      }});
    }}
  </script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="生成台股盤前多空推演儀表板網頁")
    parser.add_argument("--open", action="store_true", help="生成完成後自動以預設瀏覽器開啟")
    args = parser.parse_args()

    now_tw = datetime.now(TW_TZ)
    updated_at = now_tw.strftime("%Y-%m-%d %H:%M:%S")
    print(f"=== 開始建置台股盤前多空推演儀表板 ({updated_at}) ===")

    # 1. 抓取美股與宏觀先行指標
    us_data = {}
    for spec in US_MACRO_SPECS:
        sym = spec["symbol"]
        need_hist = sym == "TSM"
        print(f"[1/4] 抓取先行指標 {sym} ({spec['name']})...")
        us_data[sym] = fetch_symbol_history(sym, calc_indicators=need_hist)

    # 2. 抓取台股基準標的並計算 MA5 / MA20 / MA60 / 14日 RSI
    tw_data = {}
    for spec in TW_BENCHMARK_SPECS:
        sym = spec["symbol"]
        print(f"[2/4] 抓取台股基準 {sym} ({spec['name']}) 與近 3 個月技術指標...")
        tw_data[sym] = fetch_symbol_history(sym, calc_indicators=True)

    # 3. 抓取中英文 Google News RSS
    print("[3/4] 抓取中英文 Google News RSS 財經焦點...")
    try:
        zh_news = fetch_google_news_rss(RSS_FEEDS["zh"]["url"], "zh", limit=10)
    except Exception as exc:
        print(f"  [警告] 中文 RSS 抓取失敗：{exc}")
        zh_news = []

    try:
        en_news = fetch_google_news_rss(RSS_FEEDS["en"]["url"], "en", limit=10)
    except Exception as exc:
        print(f"  [警告] 英文 RSS 抓取失敗：{exc}")
        en_news = []

    # 4. 多空綜合推演與 HTML 輸出
    print("[4/4] 計算盤前多空指數與生成互動式網頁...")
    model = compute_premarket_model(us_data, zh_news, en_news)
    bullets = generate_summary_bullets(us_data, tw_data, zh_news, en_news, model)
    chart_payload = build_chart_payload(tw_data["^TWII"], us_data["TSM"])

    html_content = render_html(
        updated_at=updated_at,
        us_data=us_data,
        tw_data=tw_data,
        zh_news=zh_news,
        en_news=en_news,
        model=model,
        bullets=bullets,
        chart_payload=chart_payload,
    )

    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(html_content)

    print("\n=== 盤前推演結果摘要 ===")
    print(f"綜合多空指數：{model['composite_score']} / 100 分 → {model['signal_color_name']} {model['signal_label']}")
    print(f"  - 美股先行指標 (60%)：{model['us_score']:.1f} 分（VIX 調整 {model['vix_adj']:+.1f}、匯率調整 {model['fx_adj']:+.1f}）")
    print(f"  - 國際新聞情緒 (40%)：{model['news_score']:.1f} 分（利多 {model['news_stats']['bull']} / 利空 {model['news_stats']['bear']} / 中性 {model['news_stats']['neutral']}）")
    print(f"已成功輸出儀表板：{OUTPUT_HTML}")

    if args.open:
        webbrowser.open(f"file:///{OUTPUT_HTML.replace(os.sep, '/')}")


if __name__ == "__main__":
    main()
