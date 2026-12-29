#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
台股盤前 × 美股科技 雙分頁多空推演儀表板 (build_tw_outlook.py) — V3.0 正式架構版

V3.0 核心升級：
- 核心數學與評分全面委派至 model_v3.py（Decimal ROUND_HALF_UP、56/44 統一門檻、訊號衝突不覆蓋結論）
- 台股 4 維度（新 scale、RSI 70-74 +4、ΔFNP/L 60日百分位、期現背離門檻、新 G0/G 與樣本外重算 P70）
- 美股科技 3 維度（盤勢 55% 移除 TSLA 七檔籃子 + 技術 30% + AI 新聞 15%、TNX bps 與 VIX 風險燈號不影響方向分）
- 台股／美股共用統一決策卡 UI 元件（規格第 5 節）
- twse / taifex / us_market 獨立日曆、05:37 / 07:15 雙排程品質把關與 append-only 快照（規格第 4 節）
- 第 6 節完整驗證指標（開盤跳空 / 昨收→今收 / 今開→今收、56/44 vs 60/39、永遠猜漲基準、各結論平均報酬與觀望比例）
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

import model_v3 as m  # noqa: E402

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
HISTORY_DIR = os.path.join(BASE_DIR, "history")
OUTPUT_HTML = os.path.join(BASE_DIR, "tw_premarket_dashboard.html")
EVENTS_JSON = os.path.join(BASE_DIR, "events_calendar.json")
TW_TZ = m.TW_TZ
MODEL_VERSION = m.MODEL_VERSION
PARAM_VERSION = m.PARAM_VERSION
FORWARD_START_DATE = m.OFFICIAL_FORWARD_START_DATE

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
    {"symbol": "TSM", "name": "台積電 ADR", "unit": "USD", "decimals": 2, "desc": "權值王領先指標 (scale 3.5%)"},
    {"symbol": "^SOX", "name": "費城半導體指數", "unit": "點", "decimals": 2, "desc": "全球半導體風向球 (scale 3.5%)"},
    {"symbol": "NQ=F", "name": "小那斯達克期貨", "unit": "點", "decimals": 2, "desc": "美股盤後與亞盤電子盤 (scale 2.2%)"},
    {"symbol": "ES=F", "name": "小標普 500 期貨", "unit": "點", "decimals": 2, "desc": "美股大盤電子盤期貨 (scale 1.5%)"},
    {"symbol": "^IXIC", "name": "那斯達克指數", "unit": "點", "decimals": 2, "desc": "美國科技股現貨 (scale 2.2%)"},
    {"symbol": "^GSPC", "name": "標普 500 指數", "unit": "點", "decimals": 2, "desc": "美股大盤現貨基準 (scale 1.5%)"},
    {"symbol": "^VIX", "name": "VIX 恐慌指數", "unit": "點", "decimals": 2, "desc": "台股加減分／美股風險燈號"},
    {"symbol": "TWD=X", "name": "美元兌台幣匯率", "unit": "TWD", "decimals": 3, "desc": "升值利外資匯入"},
]

TW_BENCHMARK_SPECS = [
    {"symbol": "^TWII", "name": "台灣加權指數", "unit": "點", "decimals": 2},
    {"symbol": "2330.TW", "name": "台積電", "unit": "元", "decimals": 2},
    {"symbol": "0050.TW", "name": "元大台灣50", "unit": "元", "decimals": 2},
]

TECH_MACRO_SPECS = [
    {"symbol": "QQQ", "name": "納斯達克 100 ETF", "unit": "USD", "decimals": 2, "desc": "美股科技核心 (30%, scale 3.0%)"},
    {"symbol": "^SOX", "name": "費城半導體指數", "unit": "點", "decimals": 2, "desc": "AI 與晶片指標 (25%, scale 3.8%)"},
    {"symbol": "NQ=F", "name": "小那斯達克期貨", "unit": "點", "decimals": 2, "desc": "電子盤即時參考"},
    {"symbol": "^TNX", "name": "美 10 年債殖利率", "unit": "%", "decimals": 2, "desc": "單日 bps 風險燈號（不影響方向分）"},
    {"symbol": "DX-Y.NYB", "name": "美元指數 (DXY)", "unit": "點", "decimals": 2, "desc": "匯市宏觀參考"},
    {"symbol": "^VIX", "name": "VIX 恐慌指數", "unit": "點", "decimals": 2, "desc": "≥25 高風險／≥30 極高風險（不影響方向分）"},
]

# V3.0 規格 2.1：NVDA 獨立計分 + 七檔籃子（移除 TSLA）
TECH_LEADER_SPECS = [
    {"symbol": "NVDA", "name": "輝達 Nvidia (獨立 10%)", "unit": "USD", "decimals": 2},
    {"symbol": "AVGO", "name": "博通 Broadcom", "unit": "USD", "decimals": 2},
    {"symbol": "TSM", "name": "台積電 ADR", "unit": "USD", "decimals": 2},
    {"symbol": "AAPL", "name": "蘋果 Apple", "unit": "USD", "decimals": 2},
    {"symbol": "MSFT", "name": "微軟 Microsoft", "unit": "USD", "decimals": 2},
    {"symbol": "GOOGL", "name": "Google Alphabet", "unit": "USD", "decimals": 2},
    {"symbol": "AMZN", "name": "亞馬遜 Amazon", "unit": "USD", "decimals": 2},
    {"symbol": "META", "name": "Meta Platforms", "unit": "USD", "decimals": 2},
]

# ==================== 第 1.7 節原樣保留字典與規則 ====================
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

SPAM_PATTERNS = ("prediction", "top 5 to buy", "top 3 to buy", "should you buy", "here's which one", "best stocks to buy", "stocks to buy now", "millionaire-maker")
HIGH_IMPACT_ZH = ("管制", "制裁", "關稅", "財報", "聯準會", "升息", "降息", "通膨", "CPI")
HIGH_IMPACT_EN = ("export ban", "restriction", "tariff", "tariffs", "earnings", "fed", "cpi", "sanctions")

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

MAJOR_EVENT_RULES = [
    ("美國半導體出口管制", ("晶片管制", "出口管制", "晶片禁令", "chip export", "export ban", "semiconductor restriction", "export control"), "直接衝擊 AI 晶片與台灣半導體供應鏈估值與訂單能見度"),
    ("美國關稅政策", ("對台關稅", "對中關稅", "美中貿易戰", "tariff on china", "tariff on taiwan", "new tariffs", "tariff hike"), "影響跨國科技硬體供應鏈成本與終端需求"),
    ("台灣半導體供應鏈政策", ("台積電", "tsmc", "台灣半導體", "taiwan semiconductor"), "直接牽動台股最大權值股與電子族群開盤定價"),
    ("重要科技財報／財測", ("nvidia earnings", "tsmc earnings", "micron earnings", "輝達財報", "台積電法說", "美光財報", "財測"), "牽動費城半導體與台股 AI 供應鏈短線方向"),
    ("Fed 重大政策", ("fomc", "fed cuts", "fed hikes", "powell", "聯準會利率", "鮑爾"), "左右美債殖利率與全球科技股估值倍數"),
    ("重大地緣衝突", ("台海危機", "圍台", "軍演", "空襲", "飛彈", "taiwan strait", "airstrike", "missile", "invasion", "blockade"), "引發全球資金避險與台股外資短線波動"),
    ("能源／航運供應衝擊", ("荷莫茲", "荷姆茲", "紅海危機", "油價暴漲", "hormuz", "red sea", "oil surge"), "推升通膨預期並衝擊能源進口國企業毛利"),
]


def format_pct(val: float) -> str:
    return f"{'+' if val > 0 else ''}{val:.2f}%"


def classify_geo_path(title: str) -> str:
    lt = title.lower()
    if any(ex in lt for ex in GEO_EXCLUDE_TERMS):
        return ""
    for path_name, kws in GEO_TRANSMISSION_PATHS.items():
        if any(kw in lt or kw in title for kw in kws):
            return path_name
    return ""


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


def detect_major_events(news_data: dict, audit_log: dict) -> list:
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
        if any(op in lt or op in t for op in POLITICAL_OPINION_TERMS):
            audit_log["counts"]["political_opinion"] += 1
            audit_log["excluded"].append({"title": t, "reason": "政治評論／訪談／智庫"})
            continue

        for cat, kws, impact_reason in MAJOR_EVENT_RULES:
            if any((kw in lt or kw in t) for kw in kws):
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
    net = m.round_decimal((bull_s - bear_s) * mult, 2)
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
    capped = sum(m.clamp(n["net_score"], -3.0, 3.0) for n in items)
    return m.round_decimal(50.0 + m.clamp(capped / (max(len(items), 4) * 1.6), -1.0, 1.0) * 50.0, 1)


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
                return {"symbol": symbol, "available": False, "error": str(last_err)}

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
    prev_close = float(close_s.iloc[-2]) if len(close_s) >= 2 else latest_close
    close_5d_ago = float(close_s.iloc[-6]) if len(close_s) >= 6 else None
    change = latest_close - prev_close
    pct_change = (change / prev_close) * 100.0 if prev_close != 0 else 0.0

    result = {
        "symbol": symbol,
        "available": True,
        "date": latest_date,
        "close": latest_close,
        "prev_close": prev_close,
        "close_5d_ago": close_5d_ago,
        "change": change,
        "pct_change": pct_change,
        "close_map": {dt: m.round_decimal(float(v), 4) for dt, v in close_s.tail(45).items()},
        "ohlc_map": {dt: {"open": None if pd.isna(r["Open"]) else m.round_decimal(float(r["Open"]), 2), "close": m.round_decimal(float(r["Close"]), 2)} for dt, r in df.tail(90).iterrows()},
    }

    if calc_indicators:
        ind_df = pd.DataFrame({"Close": close_s})
        ind_df["MA5"] = close_s.rolling(5).mean()
        ind_df["MA20"] = close_s.rolling(20).mean()
        ind_df["MA60"] = close_s.rolling(60).mean()
        ind_df["RSI14"] = compute_rsi_14(close_s)
        cutoff_dt = (datetime.strptime(latest_date, "%Y-%m-%d") - timedelta(days=92)).strftime("%Y-%m-%d")
        recent_df = ind_df[ind_df.index >= cutoff_dt].copy()
        sv = lambda v: None if pd.isna(v) else m.round_decimal(float(v), 2)
        last_r = ind_df.iloc[-1]
        result["ma5"] = sv(last_r["MA5"])
        result["ma20"] = sv(last_r["MA20"])
        result["ma60"] = sv(last_r["MA60"])
        result["rsi14"] = sv(last_r["RSI14"])
        result["history"] = [
            {"date": dt, "close": m.round_decimal(float(r["Close"]), 2), "ma5": sv(r["MA5"]), "ma20": sv(r["MA20"]), "ma60": sv(r["MA60"]), "rsi14": sv(r["RSI14"])}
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
            "foreign_buy_bn": m.round_decimal(f_buy, 1), "foreign_sell_bn": m.round_decimal(f_sell, 1), "foreign_bn": m.round_decimal(f_net, 2),
            "trust_buy_bn": m.round_decimal(t_buy, 1), "trust_sell_bn": m.round_decimal(t_sell, 1), "trust_bn": m.round_decimal(t_net, 2),
            "dealer_bn": m.round_decimal(d_net, 2), "total_bn": m.round_decimal(f_net + t_net + d_net, 2),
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
            "has_volume": False, "is_closed": False,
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
            vol_s = str(q.get("CTotalVolume", "1")).strip()

            if not re.match(r"^TXF[A-Z]\d-M$", sym_id) or "臺指期" not in disp or not last_s:
                continue
            cv = float(last_s)
            if cv <= 0:
                continue
            if len(ctime) == 6 and ctime.isdigit():
                hhmm = int(ctime[:4])
                if not (hhmm >= 1500 or hhmm <= 505):
                    continue
            else:
                continue

            pct_v = float(str(q.get("CDiffRate", "0")).strip() or "0")
            ref_s = str(q.get("CRefPrice", "")).strip()
            ref_price = float(ref_s) if ref_s else m.round_decimal(cv - float(str(q.get("CDiff", "0")).strip() or "0"), 2)
            has_vol = int(vol_s) > 0 if vol_s.isdigit() else True
            is_closed = (int(ctime[:4]) >= 455 and int(ctime[:4]) <= 505) or (now_tw.hour >= 5 and now_tw.hour < 15)

            if twii_close is not None and abs(cv - twii_close) < 0.5 and twii_pct is not None and abs(pct_v - twii_pct) < 0.02:
                return save_log({
                    "available": False, "symbol": "N/A", "session": "台指期夜盤", "close": None, "ref_price": None,
                    "change": 0.0, "pct_change": 0.0, "market_date": cdate, "market_time": ctime, "full_timestamp": "N/A",
                    "has_volume": False, "is_closed": False,
                    "source": source_name, "fetched_at": fetched_at, "error_reason": "防呆拒收：回傳報價與加權現貨完全一致",
                })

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
                "full_timestamp": full_ts, "has_volume": has_vol, "is_closed": is_closed,
                "source": source_name, "fetched_at": fetched_at, "error_reason": None,
            })

        return save_log({
            "available": False, "symbol": "N/A", "session": "台指期夜盤", "close": None,
            "change": 0.0, "pct_change": 0.0, "market_date": None, "market_time": None,
            "has_volume": False, "is_closed": False,
            "source": source_name, "fetched_at": fetched_at, "error_reason": "查無有效盤後近月合約成交資料",
        })
    except Exception as exc:
        return save_log({
            "available": False, "symbol": "N/A", "session": "台指期夜盤", "close": None,
            "change": 0.0, "pct_change": 0.0, "market_date": None, "market_time": None,
            "has_volume": False, "is_closed": False,
            "source": source_name, "fetched_at": fetched_at, "error_reason": f"連線或解析錯誤：{exc}",
        })


def load_recent_history_records(days: int = 120) -> list:
    if not os.path.exists(HISTORY_DIR):
        return []
    recs = []
    for fp in sorted(glob.glob(os.path.join(HISTORY_DIR, "20*.json")))[-days:]:
        try:
            with open(fp, "r", encoding="utf-8") as f:
                recs.append(json.load(f))
        except Exception:
            continue
    return recs


# ==================== V3.0 雙市場模型組裝 ====================
def build_tw_v3_package(
    now_tw: datetime,
    market_data: dict,
    twse_inst: dict,
    taifex_oi: dict,
    txf_night: dict,
    zh_news: list,
    en_news: list,
    geo_news: list,
    major_events: list,
    past_history: list,
) -> dict:
    today_str = now_tw.date().isoformat()
    pct_map = {
        s: (market_data[s]["pct_change"] if market_data.get(s, {}).get("available") else None)
        for s in ("TSM", "^SOX", "NQ=F", "^IXIC", "ES=F", "^GSPC")
    }
    vix_d = market_data.get("^VIX", {})
    vix_pct = vix_d["pct_change"] if vix_d.get("available") else None
    vix_close = vix_d["close"] if vix_d.get("available") else None
    twii = market_data.get("^TWII", {})
    twii_close = twii["close"] if twii.get("available") else None
    twii_pct = twii["pct_change"] if twii.get("available") else None

    ov_res = m.compute_tw_overnight(pct_map, vix_pct, vix_close, txf_night=txf_night, twii_close=twii_close, twii_pct=twii_pct)
    eff_pct = ov_res["eff_pct"]

    # 1.5 跳空推估與樣本外滾動 P70
    gap_res = m.compute_tw_gap(eff_pct.get("TSM"), eff_pct.get("^SOX"), eff_pct.get("NQ=F"), txf_night=txf_night, twii_close=twii_close, twii_pct=twii_pct)
    past_errs = [
        abs(r["expected_gap_mid"] - r["actual_gap_pct"])
        for r in past_history
        if r.get("model_version") == MODEL_VERSION and r.get("date", "") < today_str and r.get("expected_gap_mid") is not None and r.get("actual_gap_pct") is not None
    ]
    if len(past_errs) >= 5:
        se = sorted(past_errs)
        gap_half_w = m.round_decimal(max(0.30, se[min(len(se) - 1, int(len(se) * 0.70))]), 2)
    else:
        gap_half_w = 0.50
    gap_calibrated = len(past_errs) >= 15

    if gap_res["g"] is not None:
        gap_low = m.round_decimal(gap_res["g"] - gap_half_w, 2)
        gap_high = m.round_decimal(gap_res["g"] + gap_half_w, 2)
        open_dir_lbl = "跳空開高" if gap_res["g"] > 0.25 else ("跳空開低" if gap_res["g"] < -0.25 else "平盤附近開出")
        expected_gap_str = f"{gap_low:+.2f}% ~ {gap_high:+.2f}%"
        open_expectation = f"{open_dir_lbl} {expected_gap_str}"
    else:
        gap_low = gap_high = None
        expected_gap_str = "N/A（輸入缺漏）"
        open_expectation = "不輸出跳空（G0 必要輸入缺漏）"

    # 1.2 台股籌碼
    oi_hist = [r["foreign_oi_net"] for r in past_history if r.get("date", "") < today_str and r.get("foreign_oi_net") is not None]
    delta_fnp = None
    if taifex_oi.get("available"):
        if oi_hist:
            delta_fnp = taifex_oi["foreign_oi_net"] - oi_hist[-1]
        else:
            delta_fnp = taifex_oi["foreign_day_chg"]
    chips_res = m.compute_tw_chips(
        foreign_spot_bn=twse_inst["foreign_bn"] if twse_inst.get("available") else None,
        trust_spot_bn=twse_inst["trust_bn"] if twse_inst.get("available") else None,
        foreign_oi_net=taifex_oi["foreign_oi_net"] if taifex_oi.get("available") else None,
        delta_fnp=delta_fnp,
        oi_history_60d=oi_hist,
        target_date=now_tw.date(),
    )

    # 1.3 台股技術
    tech_res = m.compute_tw_technical(
        close=twii_close,
        ma5=twii.get("ma5"),
        ma20=twii.get("ma20"),
        ma60=twii.get("ma60"),
        rsi14=twii.get("rsi14"),
        gap_high_pct=gap_high,
    )

    # 1.4 財經新聞與地緣 7 路徑
    fin_news = zh_news + en_news
    news_score = calc_news_score(fin_news) if len(fin_news) >= 4 else None

    geo_relevant, geo_other = [], []
    for n in geo_news:
        p = classify_geo_path(n["title"])
        nc = dict(n)
        nc["geo_path"] = p
        (geo_relevant if p else geo_other).append(nc)

    geo_bear_cnt = sum(1 for n in geo_relevant if n["label"] == "利空")
    geo_high_cnt = sum(1 for n in geo_relevant if n["high_geo_hits"])
    hist_geo = [r["geo_bear_count"] for r in past_history[-30:] if r.get("geo_bear_count") is not None]
    g_mean = statistics.mean(hist_geo) if len(hist_geo) >= 5 else 4.0
    g_std = (statistics.pstdev(hist_geo) or 1.0) if len(hist_geo) >= 5 else 2.5

    if geo_high_cnt >= 2 and geo_bear_cnt > max(g_mean + g_std, g_mean * 1.5):
        geo_level_key, geo_level_label = "high", f"高風險（異常升溫：{geo_bear_cnt} 則 vs 30日均 {g_mean:.1f}）"
    elif geo_bear_cnt >= 1:
        geo_level_key, geo_level_label = "medium", f"常態警戒（背景風險：{geo_bear_cnt} 則 vs 30日均 {g_mean:.1f}）"
    else:
        geo_level_key, geo_level_label = "low", "低風險（無台股傳導地緣利空）"

    tot_res = m.compute_tw_v3_total(
        ov_res, chips_res, tech_res, news_score, len(fin_news),
        gap_res, gap_half_w, geo_level_key=geo_level_key, major_events=major_events,
    )

    # TSM ADR 溢價率 vs 20 日均
    tsm, twd, tsmc_tw = market_data.get("TSM", {}), market_data.get("TWD=X", {}), market_data.get("2330.TW", {})
    if tsm.get("available") and twd.get("available") and tsmc_tw.get("available"):
        adr_implied = m.round_decimal((tsm["close"] * twd["close"]) / 5.0, 2)
        adr_prem_pct = m.round_decimal(((adr_implied / tsmc_tw["close"]) - 1.0) * 100.0, 2)
        common_dates = sorted(set(tsm["close_map"]) & set(twd["close_map"]) & set(tsmc_tw["close_map"]))[-20:]
        prem_series = [((tsm["close_map"][d] * twd["close_map"][d] / 5.0) / tsmc_tw["close_map"][d] - 1.0) * 100.0 for d in common_dates if tsmc_tw["close_map"][d] > 0]
        adr_prem_20d = m.round_decimal(sum(prem_series) / len(prem_series), 2) if prem_series else adr_prem_pct
        adr_prem_diff = m.round_decimal(adr_prem_pct - adr_prem_20d, 2)
    else:
        adr_implied = adr_prem_pct = adr_prem_20d = adr_prem_diff = None

    # 盤中走勢傾向與第 1.7 節台股失效條件（原樣保留）
    if chips_res["score"] is not None and tech_res["score"] is not None:
        intraday_score = chips_res["score"] * 0.55 + tech_res["score"] * 0.45
        if intraday_score >= 60 and not tech_res["pressure_warning"]:
            intraday_bias = "偏多（量價與籌碼支持續攻）"
        elif intraday_score <= 40:
            intraday_bias = "偏空／震盪防壓（籌碼與均線反壓較重）"
        else:
            intraday_bias = "觀望（開高震盪防壓）" if tech_res["pressure_warning"] else "觀望（區間整理）"
    else:
        intraday_bias = "資料不足"

    key_ma_name, key_ma_val = "月線 MA20", twii.get("ma20")
    if twii.get("ma60") and twii_close and twii["ma60"] > twii_close and (not twii.get("ma20") or twii["ma20"] <= twii_close):
        key_ma_name, key_ma_val = "季線 MA60", twii["ma60"]
    ma_ref = f"{key_ma_name} ({key_ma_val:,.0f})" if key_ma_val else "當日開盤價"
    vol_cond = "開盤後 30 分鐘累計成交值 > 近 5 日同時段均值 1.2 倍"
    rollover_syms = {ev["symbol"] for ev in ov_res["rollover_events"]}
    ext_ref = "台積電現貨站穩紅盤" if "NQ=F" in rollover_syms else "NQ=F 維持翻紅"

    if tot_res["insufficient_data"]:
        invalidation = "必要維度資料不足，暫不出具失效條件。"
    elif tot_res["signal_key"] == "bull":
        invalidation = f"偏多失效：開盤後 30 分鐘內無法站穩 {ma_ref}，或盤中較當日開盤價回落逾 0.5%（無需量能確認）→ 偏多假設失效，降信心度並轉觀望防禦。"
    elif tot_res["signal_key"] == "bear":
        invalidation = f"偏空失效：盤中站穩 {ma_ref} 逾 30 分鐘且 {vol_cond}，較開盤反彈逾 0.5% → 偏空假設失效，轉中性觀望。"
    else:
        invalidation = f"觀望轉多：開盤後站穩 {ma_ref} 逾 30 分鐘（{vol_cond}）且 {ext_ref} → 觀望假設失效，轉偏多觀察；轉空條件：盤中較當日開盤價回落逾 0.5%（無需量能確認）→ 支撐假設失效，轉偏空防禦。"

    tsm_str = format_pct(eff_pct["TSM"]) if eff_pct.get("TSM") is not None else "N/A"
    sox_str = format_pct(eff_pct["^SOX"]) if eff_pct.get("^SOX") is not None else "N/A"
    prem_str = f"（溢價 {adr_prem_pct:+.2f}%，較 20 日均 {adr_prem_20d:+.2f}% {'擴大' if adr_prem_diff>=0 else '收斂'} {abs(adr_prem_diff):.2f}%pt）" if adr_prem_pct is not None else ""
    bull_reason = f"隔夜 TSM ADR {tsm_str}{prem_str}、費半 {sox_str}。"
    oi_desc = (
        f"外資台指期未平倉 {taifex_oi['foreign_oi_net']:,} 口（ΔFNP {delta_fnp:+,} 口，期現{chips_res['divergence']}，L={chips_res['l_score'] if chips_res['l_score'] is not None else '資料不足'}）"
        if taifex_oi.get("available") else "TAIFEX 籌碼暫缺"
    )
    bear_reason = f"{oi_desc}。" + (f" {tech_res['pressure_warning']}" if tech_res["pressure_warning"] else "")

    return {
        **tot_res,
        "overnight_res": ov_res,
        "chips_res": chips_res,
        "tech_res": tech_res,
        "gap_res": gap_res,
        "rollover_flags": {ev["symbol"]: f"⚠️ 疑似換約價差（期貨 {format_pct(ev['futures_pct'])} vs 現貨 {format_pct(ev['spot_pct'])}，改採現貨計分）" for ev in ov_res["rollover_events"]},
        "open_expectation": open_expectation,
        "expected_gap": expected_gap_str,
        "expected_gap_mid": gap_res["g"],
        "gap_half_width": gap_half_w,
        "gap_calibrated": gap_calibrated,
        "gap_calib_samples": len(past_errs),
        "intraday_bias": intraday_bias,
        "invalidation": invalidation,
        "bull_reason": bull_reason,
        "bear_reason": bear_reason,
        "sub_scores": {"overnight": ov_res["score"], "chips": chips_res["score"], "technical": tech_res["score"], "news": news_score},
        "adr_implied": adr_implied,
        "adr_prem_pct": adr_prem_pct,
        "adr_prem_20d": adr_prem_20d,
        "adr_prem_diff": adr_prem_diff,
        "geo_relevant": geo_relevant,
        "geo_other": geo_other,
        "geo_bear_count": geo_bear_cnt,
        "geo_level_key": geo_level_key,
        "geo_level_label": geo_level_label,
        "major_events": major_events,
    }


def build_us_tech_v3_package(market_data: dict, tech_zh: list, tech_en: list, major_events: list) -> dict:
    syms = ("QQQ", "^SOX", "NVDA", *m.US_TECH_BASKET_SYMBOLS)
    pct_map = {s: (market_data[s]["pct_change"] if market_data.get(s, {}).get("available") else None) for s in syms}
    qqq = market_data.get("QQQ", {})
    sox = market_data.get("^SOX", {})
    tnx = market_data.get("^TNX", {})
    vix = market_data.get("^VIX", {})
    t_news = tech_zh + tech_en
    n_score = calc_news_score(t_news) if len(t_news) >= 4 else None

    res = m.compute_us_tech_v3_model(
        pct_map=pct_map,
        qqq_close=qqq.get("close") if qqq.get("available") else None,
        qqq_ma5=qqq.get("ma5"),
        qqq_ma20=qqq.get("ma20"),
        qqq_ma60=qqq.get("ma60"),
        qqq_rsi14=qqq.get("rsi14"),
        sox_close=sox.get("close") if sox.get("available") else None,
        sox_ma20=sox.get("ma20"),
        news_score=n_score,
        news_count=len(t_news),
        tnx_close=tnx.get("close") if tnx.get("available") else None,
        tnx_prev_close=tnx.get("prev_close") if tnx.get("available") else None,
        tnx_5d_ago_close=tnx.get("close_5d_ago") if tnx.get("available") else None,
        vix_close=vix.get("close") if vix.get("available") else None,
    )
    q_pct = format_pct(pct_map["QQQ"]) if pct_map.get("QQQ") is not None else "N/A"
    s_pct = format_pct(pct_map["^SOX"]) if pct_map.get("^SOX") is not None else "N/A"
    nv_pct = format_pct(pct_map["NVDA"]) if pct_map.get("NVDA") is not None else "N/A"
    tnx_i, vix_i = res["tnx"], res["vix"]
    tnx_5d_txt = f"（5 日變化 {tnx_i['bps_5d']:+d} bps）" if tnx_i.get("bps_5d") is not None else ""
    res["bull_reason"] = f"QQQ {q_pct}、費半 {s_pct}、NVDA {nv_pct}；技術面 QQQ RSI14={qqq.get('rsi14','N/A')}。"
    res["bear_reason"] = f"美 10 年債殖利率單日 {tnx_i['bps']:+d} bps（{tnx_i['level']}）{tnx_5d_txt}；VIX {vix_i['close']:.2f}（{vix_i['level']}）。" if (tnx_i["bps"] is not None and vix_i["close"] is not None) else "部分風險指標暫缺。"
    res["major_events"] = major_events
    return res


# ==================== 第 6 節驗證指標（開盤跳空 / 昨收→今收 / 今開→今收、56/44 vs 60/39、永遠猜漲基準） ====================
def wilson_ci_95(hits: int, n: int) -> str:
    if n == 0:
        return "N/A"
    p = hits / n
    z = 1.96
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = (z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)) / denom
    return f"95% CI [{max(0.0, center - half)*100:.1f}%, {min(1.0, center + half)*100:.1f}%]"


def calc_v3_segment_stats(recs: list) -> dict:
    settled = [r for r in recs if r.get("actual_close_pct") is not None]
    n_set = len(settled)
    gap_errs = [abs(r["expected_gap_mid"] - r["actual_gap_pct"]) for r in settled if r.get("expected_gap_mid") is not None and r.get("actual_gap_pct") is not None]
    mae = m.round_decimal(sum(gap_errs) / len(gap_errs), 2) if gap_errs else None

    bulls = [r for r in settled if r.get("direction") == "偏多"]
    bears = [r for r in settled if r.get("direction") == "偏空"]
    waits = [r for r in settled if r.get("direction") not in ("偏多", "偏空")]
    act = bulls + bears

    def hit_rate(items: list, key: str, with_ci: bool = False) -> str:
        valid = [r for r in items if r.get(key) in ("✅ 命中", "❌ 失準")]
        if not valid:
            return "N/A (0)"
        h = sum(1 for r in valid if r.get(key) == "✅ 命中")
        base = f"{h / len(valid) * 100:.1f}% ({h}/{len(valid)})"
        return f"{base} {wilson_ci_95(h, len(valid))}" if with_ci else base

    def avg_ret(items: list, key: str) -> str:
        vals = [r[key] for r in items if r.get(key) is not None]
        return f"{sum(vals)/len(vals):+.2f}%" if vals else "N/A"

    # 永遠猜漲基準（昨收→今收 & 今開→今收）
    always_up_close_h = sum(1 for r in settled if r["actual_close_pct"] > 0)
    always_up_intra_vals = [r for r in settled if r.get("actual_intraday_pct") is not None]
    always_up_intra_h = sum(1 for r in always_up_intra_vals if r["actual_intraday_pct"] > 0)

    # 60/39 舊門檻對照
    leg_act = [r for r in settled if r.get("legacy_direction") in ("偏多", "偏空")]

    in_range = [r for r in settled if r.get("in_gap_range") is not None]
    cov_h = sum(1 for r in in_range if r.get("in_gap_range"))
    cov_str = f"{cov_h / len(in_range) * 100:.1f}% ({cov_h}/{len(in_range)})" + ("（未滿15天）" if len(in_range) < 15 else "") if in_range else "待累積"
    last_hw = next((r["gap_half_width"] for r in reversed(recs) if r.get("gap_half_width") is not None), None)

    return {
        "total": len(recs),
        "settled": n_set,
        "wait_ratio": f"{len(waits)/n_set*100:.1f}% ({len(waits)}/{n_set})" if n_set else "待累積",
        "mae": f"{mae:.2f}%" if mae is not None else "待累積",
        "half_w": f"±{last_hw:.2f}%" if last_hw is not None else "±0.50%",
        "coverage": cov_str,
        "open_all": hit_rate(act, "open_hit", with_ci=True),
        "open_legacy": hit_rate(leg_act, "legacy_open_hit"),
        "baseline_open": hit_rate(settled, "baseline_open_hit"),
        "close_all": hit_rate(act, "close_hit", with_ci=True),
        "close_legacy": hit_rate(leg_act, "legacy_close_hit"),
        "always_up_close": f"{always_up_close_h/n_set*100:.1f}% ({always_up_close_h}/{n_set})" if n_set else "N/A (0)",
        "intraday_all": hit_rate(act, "intraday_hit", with_ci=True),
        "intraday_legacy": hit_rate(leg_act, "legacy_intraday_hit"),
        "always_up_intraday": f"{always_up_intra_h/len(always_up_intra_vals)*100:.1f}% ({always_up_intra_h}/{len(always_up_intra_vals)})" if always_up_intra_vals else "N/A (0)",
        "bull_avg_close": f"{avg_ret(bulls, 'actual_close_pct')} (n={len(bulls)})",
        "wait_avg_close": f"{avg_ret(waits, 'actual_close_pct')} (n={len(waits)})",
        "bear_avg_close": f"{avg_ret(bears, 'actual_close_pct')} (n={len(bears)})",
        "bull_avg_intra": f"{avg_ret(bulls, 'actual_intraday_pct')} (n={len(bulls)})",
        "bear_avg_intra": f"{avg_ret(bears, 'actual_intraday_pct')} (n={len(bears)})",
    }


def manage_v3_history(
    now_tw: datetime, slot_label: str, cal_state: dict,
    tw_model: dict, tech_model: dict, market_data: dict,
    taifex_oi: dict, txf_night: dict, twse_inst: dict,
    audit_log: dict, is_test_run: bool = False,
) -> tuple:
    os.makedirs(HISTORY_DIR, exist_ok=True)
    today_str = now_tw.date().isoformat()
    lh, lm = map(int, CFG.get("premarket_lock_time", "08:30").split(":"))
    is_premarket = (now_tw.hour, now_tw.minute) < (lh, lm)

    if not cal_state["twse_open"]:
        mode_label = f"台股休市日（{today_str}，不寫入 history/，僅更新行情與新聞）"
    elif is_premarket:
        mode_label = f"盤前模式（{slot_label} 槽位｜08:30 前鎖定，Append-Only 不覆寫）"
    else:
        mode_label = f"盤中／盤後參考模式（已過 {lh:02d}:{lm:02d}，不覆寫盤前鎖定）"

    is_2026_trial = today_str < FORWARD_START_DATE
    src_kind = "trial_2026" if is_2026_trial else ("test_run" if is_test_run else "live")

    field_completeness = {
        "overnight": tw_model["sub_scores"]["overnight"] is not None,
        "chips": tw_model["sub_scores"]["chips"] is not None,
        "technical": tw_model["sub_scores"]["technical"] is not None,
        "night": tw_model["overnight_res"]["night_valid"],
        "us_market": tech_model["market_score"] is not None,
        "us_technical": tech_model["technical_score"] is not None,
    }
    field_timestamps = {
        "overnight": market_data.get("TSM", {}).get("date"),
        "chips": twse_inst.get("date") if twse_inst.get("available") else None,
        "night": txf_night.get("full_timestamp") if txf_night.get("available") else None,
        "us_market": market_data.get("QQQ", {}).get("date"),
    }

    baseline_dir = (
        ("偏多" if txf_night["pct_change"] > 0.10 else ("偏空" if txf_night["pct_change"] < -0.10 else "觀望"))
        if tw_model["overnight_res"]["night_valid"] else "N/A"
    )

    snapshot = {
        "date": today_str,
        "source": src_kind,
        "trial_2026": is_2026_trial,
        "model_version": MODEL_VERSION,
        "param_version": PARAM_VERSION,
        "slot": slot_label,
        "generated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "data_cutoff": f"{today_str} {now_tw.strftime('%H:%M')} (Asia/Taipei)",
        "validation_passed": not tw_model["insufficient_data"],
        "field_completeness": field_completeness,
        "field_timestamps": field_timestamps,
        "calendar_state": cal_state,
        "locked_premarket": is_premarket and cal_state["twse_open"] and (not is_test_run),
        "raw_score": tw_model["raw_total_score"],
        "score": tw_model["total_score"],
        "direction": tw_model["conclusion"],
        "legacy_direction": tw_model["legacy_conclusion"],
        "confidence": tw_model["confidence"],
        "expected_gap": tw_model["expected_gap"],
        "expected_gap_mid": tw_model["expected_gap_mid"],
        "gap_half_width": tw_model["gap_half_width"],
        "in_gap_range": None,
        "sub_scores": tw_model["sub_scores"],
        "conflicts": tw_model["conflicts"],
        "missing_sources": tw_model["missing_sources"],
        "baseline_dir": baseline_dir,
        "baseline_open_hit": "⏳ 待結算",
        "geo_bear_count": tw_model["geo_bear_count"],
        "foreign_bn": twse_inst["foreign_bn"] if twse_inst.get("available") else None,
        "trust_bn": twse_inst["trust_bn"] if twse_inst.get("available") else None,
        "foreign_oi_net": taifex_oi["foreign_oi_net"] if taifex_oi.get("available") else None,
        "actual_gap_pct": None,
        "actual_close_pct": None,
        "actual_intraday_pct": None,
        "open_hit": "⏳ 待結算",
        "close_hit": "⏳ 待結算",
        "intraday_hit": "⏳ 待結算",
        "legacy_open_hit": "⏳ 待結算",
        "legacy_close_hit": "⏳ 待結算",
        "legacy_intraday_hit": "⏳ 待結算",
        "tech_raw_score": tech_model["raw_total_score"],
        "tech_score": tech_model["total_score"],
        "tech_direction": tech_model["conclusion"],
        "tech_legacy_direction": tech_model["legacy_conclusion"],
        "tech_confidence": tech_model["confidence"],
        "qqq_actual_close_pct": None,
        "qqq_actual_intraday_pct": None,
        "tech_close_hit": "⏳ 待結算",
        "tech_intraday_hit": "⏳ 待結算",
        "raw_inputs": {
            "market_quotes": {k: {"date": v.get("date"), "close": v.get("close"), "pct_change": m.round_decimal(v.get("pct_change", 0.0), 4)} for k, v in market_data.items() if v.get("available")},
            "twse_institutional": twse_inst,
            "taifex_foreign_oi": taifex_oi,
            "taifex_txf_night": txf_night,
            "major_events": tw_model.get("major_events", []),
            "news_audit_counts": audit_log["counts"],
            "rollover_events": tw_model["overnight_res"]["rollover_events"],
        },
    }

    with open(os.path.join(HISTORY_DIR, f"news_audit_{today_str}.json"), "w", encoding="utf-8") as af:
        json.dump(audit_log, af, ensure_ascii=False, indent=2)

    if is_test_run:
        with open(os.path.join(HISTORY_DIR, f"test_{today_str}.json"), "w", encoding="utf-8") as tf:
            json.dump(snapshot, tf, ensure_ascii=False, indent=2)
    else:
        m.save_append_only_snapshot(HISTORY_DIR, today_str, slot_label, snapshot, twse_open=cal_state["twse_open"])

    # 自動結算既有紀錄之實際開盤／收盤／盤中報酬（不覆寫預測欄位）
    twii_ohlc = market_data.get("^TWII", {}).get("ohlc_map", {})
    sorted_dates = sorted(twii_ohlc.keys())
    qqq_ohlc = market_data.get("QQQ", {}).get("ohlc_map", {})
    qqq_dates = sorted(qqq_ohlc.keys())

    def eval_hit(d_lbl: str, ret: float, flat: float = 0.0) -> str:
        if d_lbl not in ("偏多", "偏空"):
            return "➖ 觀望"
        if flat > 0 and abs(ret) <= flat:
            return "➖ 平盤帶"
        return ("✅ 命中" if ret > 0 else "❌ 失準") if d_lbl == "偏多" else ("✅ 命中" if ret < 0 else "❌ 失準")

    records = []
    for fp in sorted(glob.glob(os.path.join(HISTORY_DIR, "20*.json")))[-120:]:
        try:
            rec = json.load(open(fp, encoding="utf-8"))
        except Exception:
            continue
        d = rec.get("date", "")
        modified = False
        if d in twii_ohlc and rec.get("actual_close_pct") is None:
            idx = sorted_dates.index(d)
            if idx > 0:
                prev_c = twii_ohlc[sorted_dates[idx - 1]]["close"]
                day_o, day_c = twii_ohlc[d]["open"], twii_ohlc[d]["close"]
                if prev_c and day_c:
                    ag = m.round_decimal(((day_o / prev_c) - 1.0) * 100.0, 2) if day_o else None
                    ac = m.round_decimal(((day_c / prev_c) - 1.0) * 100.0, 2)
                    ai = m.round_decimal(((day_c / day_o) - 1.0) * 100.0, 2) if day_o else None
                    rec["actual_gap_pct"], rec["actual_close_pct"], rec["actual_intraday_pct"] = ag, ac, ai
                    if ag is not None and rec.get("expected_gap_mid") is not None and rec.get("gap_half_width") is not None:
                        rec["in_gap_range"] = (rec["expected_gap_mid"] - rec["gap_half_width"] <= ag <= rec["expected_gap_mid"] + rec["gap_half_width"])
                    if ag is not None:
                        rec["open_hit"] = eval_hit(rec.get("direction", ""), ag, flat=0.10)
                        rec["legacy_open_hit"] = eval_hit(rec.get("legacy_direction", ""), ag, flat=0.10)
                        if rec.get("baseline_dir") in ("偏多", "偏空"):
                            rec["baseline_open_hit"] = eval_hit(rec["baseline_dir"], ag, flat=0.10)
                    rec["close_hit"] = eval_hit(rec.get("direction", ""), ac)
                    rec["legacy_close_hit"] = eval_hit(rec.get("legacy_direction", ""), ac)
                    if ai is not None:
                        rec["intraday_hit"] = eval_hit(rec.get("direction", ""), ai)
                        rec["legacy_intraday_hit"] = eval_hit(rec.get("legacy_direction", ""), ai)
                    rec["hit"] = rec["close_hit"]
                    modified = True

        if rec.get("tech_direction") and rec.get("qqq_actual_close_pct") is None and d in qqq_ohlc:
            qidx = qqq_dates.index(d)
            if qidx > 0:
                q_prev = qqq_ohlc[qqq_dates[qidx - 1]]["close"]
                q_o, q_c = qqq_ohlc[d]["open"], qqq_ohlc[d]["close"]
                if q_prev and q_c:
                    qc = m.round_decimal(((q_c / q_prev) - 1.0) * 100.0, 2)
                    qi = m.round_decimal(((q_c / q_o) - 1.0) * 100.0, 2) if q_o else None
                    rec["qqq_actual_close_pct"], rec["qqq_actual_intraday_pct"] = qc, qi
                    rec["tech_close_hit"] = eval_hit(rec["tech_direction"], qc)
                    if qi is not None:
                        rec["tech_intraday_hit"] = eval_hit(rec["tech_direction"], qi)
                    modified = True

        if modified:
            with open(fp, "w", encoding="utf-8") as wf:
                json.dump(rec, wf, ensure_ascii=False, indent=2)

        records.append(rec)

    # 2026 試跑紀錄不併入 2027 正式成績（僅統計 V3.0 重算後的 2026 試跑紀錄）
    trial_2026_recs = [r for r in records if r.get("date", "") < FORWARD_START_DATE and r.get("model_version") == MODEL_VERSION]
    live_2027_recs = [r for r in records if r.get("date", "") >= FORWARD_START_DATE and r.get("source") == "live"]

    tech_2026 = [r for r in trial_2026_recs if r.get("tech_direction")]
    t_valid = [r for r in tech_2026 if r.get("tech_close_hit") in ("✅ 命中", "❌ 失準")]
    t_hits = sum(1 for r in t_valid if r.get("tech_close_hit") == "✅ 命中")
    tech_stats = {
        "trial_total": len(tech_2026),
        "trial_rate": f"{t_hits/len(t_valid)*100:.1f}% ({t_hits}/{len(t_valid)})" if t_valid else "待累積 (0)",
        "live_2027_total": sum(1 for r in live_2027_recs if r.get("tech_direction")),
    }
    stats = {
        "trial_2026": calc_v3_segment_stats(trial_2026_recs),
        "live_2027": calc_v3_segment_stats(live_2027_recs),
        "tech": tech_stats,
    }
    return is_premarket, mode_label, records, stats


def nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    days = [w[weekday] for w in calendar.monthcalendar(year, month) if w[weekday] != 0]
    return date(year, month, days[n - 1])


def collect_upcoming_events(today_tw: date) -> list:
    events = []
    for off in range(0, 3):
        y = today_tw.year + (today_tw.month - 1 + off) // 12
        m_num = (today_tw.month - 1 + off) % 12 + 1
        events.append({"date": nth_weekday_of_month(y, m_num, calendar.WEDNESDAY, 3), "title": "台指期／選擇權月結算日", "category": "期權"})
        if m_num in (3, 6, 9, 12):
            events.append({"date": nth_weekday_of_month(y, m_num, calendar.FRIDAY, 3), "title": "美股四巫日結算", "category": "美股"})
    if os.path.exists(EVENTS_JSON):
        try:
            raw_ev = json.load(open(EVENTS_JSON, encoding="utf-8"))
            for it in (raw_ev["events"] if isinstance(raw_ev, dict) else raw_ev):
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


# ==================== 第 5 節：台股與美股共用統一決策卡元件 ====================
def render_unified_decision_card(
    title_label: str,
    model: dict,
    dim_rows: list,
    risk_badges_html: str,
    extra_aux_html: str,
    hist_summary_html: str,
) -> str:
    sc_txt = str(model["total_score"]) if model.get("total_score") is not None else "—"
    raw_txt = f"原始分 {model['raw_total_score']:.2f}｜舊門檻(60/39)：{model['legacy_conclusion']}" if model.get("raw_total_score") is not None else "必要維度資料不足"
    dims_html = "".join(
        f'<div class="dim-item">{html.escape(lbl)}<b>{html.escape(val)}</b></div>'
        for lbl, val in dim_rows
    )
    major_events = model.get("major_events", [])
    major_badge = '<span class="pill c-low">🚨 重大事件風險</span>' if major_events else ""
    major_box_html = (
        '<div class="warn-box" style="border-color:#ef4444;background:rgba(239,68,68,.15);color:#fecaca">'
        '🚨 <strong>重大事件旗標（三分類前兩類）</strong>：'
        + "".join(
            f'<div style="margin-top:6px;font-weight:400">• <strong>[{html.escape(ev["event_class"])}｜{html.escape(ev["category"])}]</strong> '
            f'<a class="news-link" style="color:#fff;text-decoration:underline" href="{html.escape(ev["link"])}" target="_blank" rel="noopener noreferrer">{html.escape(ev["title"])}</a> '
            f'（{html.escape(ev["source"])} · {ev["pub_time"]}）— {html.escape(ev["impact"])}</div>'
            for ev in major_events
        ) + '</div>'
        if major_events else ""
    )
    conflicts_html = f'<div class="warn-box">⚠️ 訊號衝突與警示（僅降信心度，不覆蓋結論）：{"；".join(html.escape(c) for c in model.get("conflicts", []))}</div>' if model.get("conflicts") else ""

    return f"""
    <section class="decision-card">
      <div class="sig-box sig-{model['signal_key']}">
        <div><div style="font-size:.78rem;color:var(--mu)">{html.escape(title_label)}</div><div class="sig-title">{html.escape(model['conclusion'])}</div></div>
        <div style="display:flex;align-items:baseline;gap:8px"><span class="sc-num mono">{sc_txt}</span><span style="color:#64748b">/ 100 分</span></div>
        <div class="metric-symbol mono">{html.escape(raw_txt)}</div>
        <div class="conf-row">
          <span class="pill c-{model['conf_key']}">信心度：{html.escape(model['confidence'])}</span>
          {major_badge}
          {risk_badges_html}
        </div>
        <div class="dim-grid mono">{dims_html}</div>
      </div>

      <div class="aux-grid">
        {major_box_html}
        {conflicts_html}
        {extra_aux_html}
        <div class="aux-box"><strong>偏多理由：</strong>{html.escape(model['bull_reason'])}<br><strong>偏空／風險理由：</strong>{html.escape(model['bear_reason'])}</div>
        <div class="aux-box"><strong>訊號失效／轉換條件：</strong>{html.escape(model['invalidation'])}</div>
        <div class="aux-box"><strong>歷史驗證摘要：</strong>{hist_summary_html}</div>
        <div class="aux-box etf"><strong>持倉區隔提示：</strong>{html.escape(CFG['etf_disclaimer'])}</div>
      </div>
    </section>"""


def render_html(
    updated_at: str, lookback_hours: int, is_premarket: bool, mode_label: str, cal_state: dict,
    history_records: list, hist_stats: dict, market_data: dict,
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
            d = market_data.get(sym, {})
            if not d.get("available"):
                out.append(f'<div class="metric-card"><div class="metric-name">{html.escape(s["name"])}</div><div style="color:#fca5a5">缺資料 (N/A)</div></div>')
                continue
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
            d = market_data.get(s["symbol"], {})
            if not d.get("available"):
                out.append(f'<div class="tw-card"><div class="metric-name">{html.escape(s["name"])}</div><div style="color:#fca5a5">缺資料 (N/A)</div></div>')
                continue
            dec = s["decimals"]
            arr = "▲" if d["pct_change"] > 0 else ("▼" if d["pct_change"] < 0 else "▬")
            rsi = d.get("rsi14")
            rsi_h = f'<span class="rsi-tag {"rsi-hot" if rsi>=70 else ("rsi-cold" if rsi<=30 else "rsi-mid")}">{rsi:.1f}</span>' if rsi is not None else "N/A"
            ma_fmt = lambda k: f"{d[k]:,.{dec}f}" if d.get(k) is not None else "N/A"
            out.append(
                f'<div class="tw-card"><div class="tw-card-top"><div><div class="metric-name">{html.escape(s["name"])} <span class="sym-inline">{s["symbol"]}</span></div>'
                f'<div class="metric-symbol">最新交易日：{d["date"]}</div></div></div>'
                f'<div class="tw-price-row"><div class="tw-price mono">{d["close"]:,.{dec}f} <span class="unit">{s["unit"]}</span></div>'
                f'<div class="metric-change mono {chg_cls(d["pct_change"])}">{arr} {format_pct(d["pct_change"])}</div></div>'
                f'<div class="ma-grid mono">'
                f'<div class="ma-item"><span class="ma-label">MA5</span><span>{ma_fmt("ma5")}</span></div>'
                f'<div class="ma-item"><span class="ma-label">MA20</span><span>{ma_fmt("ma20")}</span></div>'
                f'<div class="ma-item"><span class="ma-label">MA60</span><span>{ma_fmt("ma60")}</span></div>'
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

    # 台股與美股共用統一決策卡
    t26, l27, ts = hist_stats["trial_2026"], hist_stats["live_2027"], hist_stats["tech"]
    tw_ew, tw_sub = tw_model["eff_weights"], tw_model["sub_scores"]
    tw_dims = [
        (f"隔夜先行 ({tw_ew['overnight']*100:.1f}%)", f"{tw_sub['overnight']:.1f} 分" if tw_sub["overnight"] is not None else "缺資料"),
        (f"台股籌碼 ({tw_ew['chips']*100:.1f}%)", f"{tw_sub['chips']:.1f} 分" if tw_sub["chips"] is not None else "缺資料"),
        (f"技術位階 ({tw_ew['technical']*100:.1f}%)", f"{tw_sub['technical']:.1f} 分" if tw_sub["technical"] is not None else "缺資料"),
        ("新聞樣本不足 (0%)" if tw_model["news_sample_insufficient"] else f"財經新聞 ({tw_ew['news']*100:.1f}%)", "N/A" if tw_model["news_sample_insufficient"] else f"{tw_sub['news']:.1f} 分"),
    ]
    calib_note = f"滾動 P70 動態半寬 ±{tw_model['gap_half_width']:.2f}%（有效樣本 {tw_model['gap_calib_samples']} 天" + ("，已校準）" if tw_model["gap_calibrated"] else "，未滿15天）")
    tw_extra_aux = (
        f'<div class="aux-box"><strong>開盤預期（G0/G 推估）：</strong><span class="mono" style="font-weight:700;color:#38bdf8">{html.escape(tw_model["open_expectation"])}</span> '
        f'<span class="metric-symbol">（{html.escape(calib_note)}）</span><br>'
        f'<strong>盤中走勢傾向（籌碼＋技術）：</strong><span style="font-weight:700;color:#fde047">{html.escape(tw_model["intraday_bias"])}</span></div>'
    )
    tw_hist_sum = f"[2026試跑 {t26['settled']} 天] 開盤命中 {t26['open_all']}（基準 {t26['baseline_open']}）｜昨收→今收 {t26['close_all']}（永遠猜漲 {t26['always_up_close']}）｜今開→今收 {t26['intraday_all']}｜[2027正式前向] 累積 {l27['total']} 天"
    tw_card_html = render_unified_decision_card(
        "台股盤前正式結論 (V3.0)",
        tw_model,
        tw_dims,
        f'<span class="pill g-{tw_model["geo_level_key"]}">🌍 {html.escape(tw_model["geo_level_label"])}</span>',
        tw_extra_aux,
        tw_hist_sum,
    )

    us_ew = tech_model["eff_weights"]
    us_dims = [
        (f"科技盤勢 ({us_ew['market']*100:.1f}%)", f"{tech_model['market_score']:.1f} 分" if tech_model["market_score"] is not None else "缺資料"),
        (f"技術位階 ({us_ew['technical']*100:.1f}%)", f"{tech_model['technical_score']:.1f} 分" if tech_model["technical_score"] is not None else "缺資料"),
        ("AI新聞不足 (0%)" if tech_model["news_sample_insufficient"] else f"AI 科技新聞 ({us_ew['news']*100:.1f}%)", "N/A" if tech_model["news_sample_insufficient"] else f"{tech_model['news_score']:.1f} 分"),
        ("風險狀態 (不影響方向分)", f"TNX {tech_model['tnx']['level']} / VIX {tech_model['vix']['level']}"),
    ]
    tnx_i, vix_i = tech_model["tnx"], tech_model["vix"]
    tnx_cls = "c-low" if tnx_i["is_alert"] else ("c-med" if tnx_i["level"] == "輕度壓力" else "c-high")
    vix_cls = "c-low" if vix_i["is_high_risk"] else ("c-med" if vix_i["level"] == "注意" else "c-high")
    us_risk_badges = (
        f'<span class="pill {tnx_cls}">TNX {tnx_i["bps"]:+d} bps（{tnx_i["level"]}）</span>' if tnx_i["bps"] is not None else '<span class="pill c-med">TNX 缺資料</span>'
    ) + (
        f'<span class="pill {vix_cls}">VIX {vix_i["close"]:.2f}（{vix_i["level"]}）</span>' if vix_i["close"] is not None else '<span class="pill c-med">VIX 缺資料</span>'
    )
    us_hist_sum = f"[2026試跑七檔籃子 {ts['trial_total']} 天] QQQ 方向命中率 {ts['trial_rate']}｜[2027正式前向] 累積 {ts['live_2027_total']} 天"
    us_card_html = render_unified_decision_card(
        "美股科技綜合結論 (V3.0)",
        tech_model,
        us_dims,
        us_risk_badges,
        "",
        us_hist_sum,
    )

    spot_txt = (
        f"外資 買{twse_inst.get('foreign_buy_bn',0):,.0f}/賣{twse_inst.get('foreign_sell_bn',0):,.0f}（{twse_inst['foreign_bn']:+.1f}億）<br>"
        f"投信 買{twse_inst.get('trust_buy_bn',0):,.0f}/賣{twse_inst.get('trust_sell_bn',0):,.0f}（{twse_inst['trust_bn']:+.1f}億）｜合計 {twse_inst['total_bn']:+.1f}億"
        if twse_inst.get("available") else "N/A（資料缺失）"
    )
    ch_r = tw_model["chips_res"]
    oi_txt = (
        f"外資淨口數 {taifex_oi['foreign_oi_net']:,} 口｜D={ch_r['d_score']}｜L={ch_r['l_score'] if ch_r['l_score'] is not None else '資料不足'}（{ch_r['oi_history_days']}日）｜期現{ch_r['divergence']}"
        + ("｜⚠️結算日前後" if ch_r["near_settlement"] else "")
        if taifex_oi.get("available") else "N/A（資料缺失）"
    )
    if tw_model["overnight_res"]["night_valid"]:
        basis = m.round_decimal(txf_night["close"] - market_data["^TWII"]["close"], 1)
        txf_detail_html = (
            f"夜盤收盤 <strong>{txf_night['close']:,.0f}</strong>（{format_pct(txf_night['pct_change'])}）｜"
            f"同合約前結算 {txf_night.get('ref_price', 0):,.0f}｜基差 {basis:+,.1f} 點<br>"
            f"<span class='metric-symbol'>報價時間：{txf_night.get('full_timestamp','N/A')}（{txf_night['symbol']}）</span>"
        )
    else:
        txf_detail_html = f"<strong style='color:#fca5a5'>夜盤：缺資料／無效 (改用 G0，不代 0)</strong><br><span class='metric-symbol'>原因：{html.escape(str(tw_model['overnight_res'].get('night_invalid_reason','N/A')))}</span>"

    hist_rows = []
    for r in reversed(history_records[-30:]):
        ag = f"{r['actual_gap_pct']:+.2f}%" if r.get("actual_gap_pct") is not None else "⏳"
        ac = f"{r['actual_close_pct']:+.2f}%" if r.get("actual_close_pct") is not None else "⏳"
        ai = f"{r['actual_intraday_pct']:+.2f}%" if r.get("actual_intraday_pct") is not None else "⏳"
        is_26 = r.get("trial_2026") or r.get("date", "") < FORWARD_START_DATE
        src_tag = '<span class="date-chip">[2026試跑]</span>' if is_26 else '<span class="merge-pill">[2027正式]</span>'
        hist_rows.append(
            f"<tr><td class='mono'>{r['date']} {src_tag}</td><td><strong>{html.escape(str(r.get('direction','-')))}</strong></td>"
            f"<td class='mono'>{r.get('score','-')} ({html.escape(str(r.get('legacy_direction','-')))})</td>"
            f"<td>{html.escape(str(r.get('confidence','-')))}</td>"
            f"<td class='mono'>{html.escape(str(r.get('expected_gap','N/A')))}</td>"
            f"<td class='mono'>{ag}</td><td class='mono'>{ac}</td><td class='mono'>{ai}</td>"
            f"<td>{html.escape(str(r.get('open_hit','⏳')))}</td><td>{html.escape(str(r.get('close_hit','⏳')))}</td><td>{html.escape(str(r.get('intraday_hit','⏳')))}</td></tr>"
        )

    cal_banner = (
        f'<div class="warn-box">📅 日曆狀態：TWSE {"開市" if cal_state["twse_open"] else "休市"}｜TAIFEX {"開市" if cal_state["taifex_open"] else "休市"}｜美股前一營業日 ({cal_state["us_prev_date"]}) {"開市" if cal_state["us_prev_open"] else "休市"}（美東{"夏令" if cal_state["us_dst"] else "冬令"}）</div>'
        if (not cal_state["twse_open"] or not cal_state["us_prev_open"] or cal_state["taifex_desync"]) else ""
    )

    twii_h = market_data.get("^TWII", {}).get("history", [])
    qqq_h = market_data.get("QQQ", {}).get("history", [])
    chart_json = json.dumps({
        "twii_dates": [r["date"] for r in twii_h], "twii_close": [r["close"] for r in twii_h], "twii_ma5": [r["ma5"] for r in twii_h], "twii_ma20": [r["ma20"] for r in twii_h], "twii_ma60": [r["ma60"] for r in twii_h],
        "qqq_dates": [r["date"] for r in qqq_h], "qqq_close": [r["close"] for r in qqq_h], "qqq_ma5": [r["ma5"] for r in qqq_h], "qqq_ma20": [r["ma20"] for r in qqq_h], "qqq_ma60": [r["ma60"] for r in qqq_h],
    }, ensure_ascii=False).replace("</", "<\\/")

    tw_tab_sc = str(tw_model["total_score"]) if tw_model["total_score"] is not None else "N/A"
    us_tab_sc = str(tech_model["total_score"]) if tech_model["total_score"] is not None else "N/A"

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" /><meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>台股盤前 × 美股科技 多空推演儀表板 {MODEL_VERSION}</title>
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
    .sig-box {{ background:rgba(7,13,25,.6);border:1px solid var(--bd);border-radius:14px;padding:20px;display:flex;flex-direction:column;gap:12px; }}
    .sig-bull .sig-title,.sig-bull .sc-num {{ color:var(--bull); }} .sig-neutral .sig-title,.sig-neutral .sc-num {{ color:var(--neu); }} .sig-bear .sig-title,.sig-bear .sc-num {{ color:var(--bear); }}
    .sig-title {{ font-size:1.6rem;font-weight:900; }} .sc-num {{ font-size:3rem;font-weight:700;line-height:1; }}
    .conf-row {{ display:flex;gap:8px;flex-wrap:wrap; }}
    .pill {{ font-size:.76rem;font-weight:700;padding:4px 10px;border-radius:8px;border:1px solid var(--bd); }}
    .c-high,.g-low {{ background:rgba(34,197,94,.16);color:#86efac;border-color:rgba(34,197,94,.4); }}
    .c-med,.g-medium {{ background:rgba(250,204,21,.16);color:#fde047;border-color:rgba(250,204,21,.4); }}
    .c-low,.g-high {{ background:rgba(239,68,68,.18);color:#fca5a5;border-color:rgba(239,68,68,.45); }}
    .dim-grid {{ display:grid;grid-template-columns:1fr 1fr;gap:8px; }}
    .dim-item {{ background:rgba(19,30,51,.85);border-radius:8px;padding:8px 10px;font-size:.75rem; }}
    .dim-item b {{ display:block;font-size:1rem;color:#fff; }}
    .aux-grid {{ display:flex;flex-direction:column;gap:10px; }}
    .aux-box {{ background:rgba(15,23,42,.7);border:1px solid rgba(34,50,79,.85);border-left:3px solid var(--blue);border-radius:10px;padding:10px 14px;font-size:.88rem; }}
    .aux-box.etf {{ border-left-color:#22c55e;background:rgba(34,197,94,.08);color:#dcfce7;font-size:.84rem; }}
    .warn-box {{ background:rgba(245,158,11,.15);border:1px solid rgba(245,158,11,.45);color:#fde68a;border-radius:10px;padding:10px 14px;font-size:.84rem;font-weight:700; }}
    .roll-tag {{ font-size:.72rem;color:#fde68a;background:rgba(245,158,11,.16);padding:3px 7px;border-radius:6px;margin-top:2px; }}
    .section-heading {{ font-size:1.06rem;font-weight:700;border-left:4px solid var(--blue);padding-left:10px; }}
    .bridge-grid,.tw-grid,.stats-grid {{ display:grid;grid-template-columns:repeat(3,1fr);gap:14px; }}
    .metrics-grid-4 {{ display:grid;grid-template-columns:repeat(4,1fr);gap:14px; }}
    .metrics-grid-3 {{ display:grid;grid-template-columns:repeat(3,1fr);gap:14px; }}
    .metric-card,.tw-card,.bridge-card,.stat-card {{ background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:16px;display:flex;flex-direction:column;gap:8px; }}
    .stat-card {{ background:rgba(7,13,25,.6); }} .stat-val {{ font-size:1.12rem;font-weight:700;color:var(--blue); }}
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
    table {{ width:100%;border-collapse:collapse;font-size:.82rem; }}
    th,td {{ padding:9px 10px;text-align:left;border-bottom:1px solid rgba(34,50,79,.7);white-space:nowrap; }}
    th {{ background:rgba(7,13,25,.65);color:var(--mu); }}
    footer {{ text-align:center;font-size:.78rem;color:#64748b;border-top:1px solid var(--bd);padding-top:16px; }}
    @media(max-width:1100px){{ .decision-card,.metrics-grid-4,.metrics-grid-3,.bridge-grid,.tw-grid,.news-grid,.stats-grid{{ grid-template-columns:1fr; }} }}
  </style>
</head>
<body>
<div class="container">
  <header class="top-bar">
    <div class="brand">
      <h1>台股盤前 × 美股科技 多空推演儀表板 {MODEL_VERSION}</h1>
      <span class="mode-pill">{html.escape(mode_label)}</span>
    </div>
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
      <a class="radar-btn" href="holdings_radar.html">🎯 持股低檔買點雷達 ➜</a>
      <div class="update-badge">產生時間：<strong class="mono">{updated_at}</strong>（Asia/Taipei｜新聞視窗 {lookback_hours}h）</div>
    </div>
  </header>
  {cal_banner}

  <section class="events-bar">
    <div style="font-size:.82rem;font-weight:700;color:var(--blue)">📅 未來重大事件倒數雷達（BLS 官方校正日曆）</div>
    <div class="events-list">{ev_html}</div>
  </section>

  <nav class="main-tabs">
    <button class="main-tab-btn active" id="tabBtnTw" onclick="switchTab('tw')">🇹🇼 台股盤前決策（{tw_tab_sc} 分 · {html.escape(tw_model['conclusion'])}）</button>
    <button class="main-tab-btn" id="tabBtnTech" onclick="switchTab('tech')">🇺🇸 美股科技多空（{us_tab_sc} 分 · {html.escape(tech_model['conclusion'])}）</button>
  </nav>

  <main class="tab-pane active" id="pane-tw">
    {tw_card_html}

    <section class="section-block">
      <h2 class="section-heading">台股籌碼面與台美橋樑指標（TWSE ＋ TAIFEX 60日百分位 ＋ TSM ADR 20 日均溢價）</h2>
      <div class="bridge-grid">
        <div class="bridge-card">
          <div class="metric-name">TWSE 三大法人現貨買賣超</div><div class="metric-symbol">資料日：{twse_inst.get('date', 'N/A')}</div>
          <div style="font-weight:700;color:#e0f2fe;font-size:.86rem" class="mono">{spot_txt}</div>
        </div>
        <div class="bridge-card">
          <div class="metric-name">TAIFEX 外資台指期未平倉</div><div class="metric-symbol">資料日：{taifex_oi.get('date', 'N/A')}</div>
          <div style="font-weight:700;color:#e0f2fe;font-size:.84rem" class="mono">{html.escape(oi_txt)}</div>
        </div>
        <div class="bridge-card">
          <div class="metric-name">TSM ADR 隱含價 & 台指期夜盤（同合約）</div><div class="metric-symbol">{"20日均溢價 " + f"{tw_model['adr_prem_20d']:+.2f}%（偏離 {tw_model['adr_prem_diff']:+.2f}%pt）｜換算 {tw_model['adr_implied']:,.1f} 元" if tw_model['adr_implied'] is not None else "ADR 溢價暫缺"}</div>
          <div class="mono" style="font-size:.84rem">{txf_detail_html}</div>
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
    {us_card_html}
    <div class="metrics-grid-3">{macro_cards(TECH_MACRO_SPECS)}</div>
    <h2 class="section-heading">美股科技核心成分股（NVDA 獨立 10% ＋ 七檔等權籃子 35%，已移除 TSLA）</h2>
    <div class="tw-grid">{tech_cards(TECH_LEADER_SPECS)}</div>
    <section class="chart-card"><div class="metric-name">QQQ 納斯達克 100 ETF 近 3 個月與均線走勢</div><div class="chart-wrap"><canvas id="qqqChart"></canvas></div></section>
    <div class="news-grid">
      <div class="news-column"><div class="metric-name">中文美股科技焦點（{len(news_data['tech_zh'])} 則）</div>{news_html(news_data['tech_zh'], 'tech')}</div>
      <div class="news-column"><div class="metric-name">英文美股科技焦點（{len(news_data['tech_en'])} 則）</div>{news_html(news_data['tech_en'], 'tech')}</div>
    </div>
  </main>

  <details class="history-panel" open>
    <summary>📚 歷史訊號追蹤表與 V3.0 驗證統計（[2026試跑] {t26['total']} 天 ｜ [2027正式前向自 {FORWARD_START_DATE} 起算] 累積 {l27['total']} 天）</summary>
    <div style="margin-top:12px;font-size:.84rem;font-weight:700;color:var(--blue)">📊 [2026試跑] 樣本外回補對照（不併入 2027 正式成績｜有效樣本 {t26['settled']} 天｜觀望比例 {t26['wait_ratio']}｜MAE {t26['mae']}｜新 P70 寬度 {t26['half_w']}｜涵蓋率 {t26['coverage']}）</div>
    <div class="stats-grid" style="margin-top:8px">
      <div class="stat-card"><span class="metric-symbol">A. 開盤跳空方向（剔除 ±0.10% 平盤帶）</span><span class="stat-val mono">56/44：{t26['open_all']}</span><span class="metric-symbol mono">舊門檻 60/39：{t26['open_legacy']}</span><span class="metric-symbol mono" style="color:#fde047">基準（只看夜盤/G0）：{t26['baseline_open']}</span></div>
      <div class="stat-card"><span class="metric-symbol">B. 昨收 → 今收方向</span><span class="stat-val mono">56/44：{t26['close_all']}</span><span class="metric-symbol mono">舊門檻 60/39：{t26['close_legacy']}｜永遠猜漲：{t26['always_up_close']}</span><span class="metric-symbol mono">均報：多 {t26['bull_avg_close']} / 觀 {t26['wait_avg_close']} / 空 {t26['bear_avg_close']}</span></div>
      <div class="stat-card"><span class="metric-symbol">C. 今開 → 今收方向</span><span class="stat-val mono">56/44：{t26['intraday_all']}</span><span class="metric-symbol mono">舊門檻 60/39：{t26['intraday_legacy']}｜永遠猜漲：{t26['always_up_intraday']}</span><span class="metric-symbol mono">均報：多 {t26['bull_avg_intra']} / 空 {t26['bear_avg_intra']}</span></div>
    </div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>日期 / 標籤</th><th>結論 (56/44)</th><th>分數 (60/39)</th><th>信心度</th><th>預期跳空</th><th>實際跳空</th><th>昨收→今收</th><th>今開→今收</th><th>跳空命中</th><th>昨收→今收</th><th>今開→今收</th></tr></thead>
        <tbody>{''.join(hist_rows)}</tbody>
      </table>
    </div>
  </details>

  <footer>資料來源：Yahoo Finance、TWSE 證交所、TAIFEX 期交所與 Google News RSS｜{MODEL_VERSION} 初始工程參數，僅供量化研究參考，非投資建議。</footer>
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
    parser = argparse.ArgumentParser(description="台股盤前 × 美股科技 多空推演儀表板 V3.0")
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--simulate-night-fail", action="store_true", help="模擬夜盤抓取失敗以驗收防呆")
    parser.add_argument("--test-run", action="store_true", help="人工測試重算，另存 test_YYYY-MM-DD.json 不覆蓋正式紀錄")
    parser.add_argument("--slot", default="", help="指定排程槽位 (0537 / 0715 / intraday)")
    args = parser.parse_args()

    now_tw = datetime.now(TW_TZ)
    updated_at = now_tw.strftime("%Y-%m-%d %H:%M:%S")
    slot_label = args.slot or ("0537" if (now_tw.hour, now_tw.minute) <= (6, 30) else ("0715" if (now_tw.hour, now_tw.minute) < (8, 30) else "intraday"))
    lookback_hours = m.get_news_lookback_hours(now_tw, CFG.get("news_lookback_hours", 48))
    calendars = m.load_calendars()
    cal_state = m.evaluate_market_calendar_state(now_tw.date(), calendars)
    print(f"=== 建置台股盤前多空推演儀表板 {MODEL_VERSION} ({updated_at}，槽位 {slot_label}，新聞視窗 {lookback_hours}h) ===")

    audit_log = {
        "date": now_tw.date().isoformat(),
        "generated_at": updated_at,
        "counts": {"expired_time_window": 0, "spam_filtered": 0, "duplicate_exact": 0, "dedup_merged": 0, "geo_whitelist_filtered": 0, "crypto_or_excluded": 0, "political_opinion": 0, "non_official_policy": 0},
        "flagged": [],
        "excluded": [],
    }

    indicator_symbols = {"^TWII", "2330.TW", "0050.TW", "QQQ", "^SOX", "TSM", "NVDA", *m.US_TECH_BASKET_SYMBOLS}
    all_symbols = sorted(indicator_symbols | {s["symbol"] for s in US_MACRO_SPECS} | {s["symbol"] for s in TECH_MACRO_SPECS})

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

    twii_d = market_data.get("^TWII", {})
    txf_night = fetch_taifex_txf_night(
        now_tw,
        twii_d.get("close") if twii_d.get("available") else None,
        twii_d.get("pct_change") if twii_d.get("available") else None,
        simulate_fail=args.simulate_night_fail,
    )
    past_history = load_recent_history_records(120)
    major_events = detect_major_events(news_data, audit_log)
    tw_model = build_tw_v3_package(now_tw, market_data, twse_inst, taifex_oi, txf_night, news_data["zh"], news_data["en"], news_data["geo_zh"] + news_data["geo_en"], major_events, past_history)
    tech_model = build_us_tech_v3_package(market_data, news_data["tech_zh"], news_data["tech_en"], major_events)

    is_premarket, mode_label, history_records, hist_stats = manage_v3_history(
        now_tw, slot_label, cal_state, tw_model, tech_model, market_data, taifex_oi, txf_night, twse_inst, audit_log, is_test_run=args.test_run
    )

    html_content = render_html(
        updated_at, lookback_hours, is_premarket, mode_label, cal_state, history_records, hist_stats,
        market_data, twse_inst, taifex_oi, txf_night, news_data, tw_model, tech_model, events,
    )
    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(html_content)

    t26 = hist_stats["trial_2026"]
    print(f"台股結論：{tw_model['conclusion']}（{tw_model['total_score']} 分，原始 {tw_model['raw_total_score']}，信心度：{tw_model['confidence']}）｜開盤預期：{tw_model['open_expectation']}")
    print(f"美股結論：{tech_model['conclusion']}（{tech_model['total_score']} 分，原始 {tech_model['raw_total_score']}，信心度：{tech_model['confidence']}）｜TNX {tech_model['tnx']['bps']} bps ({tech_model['tnx']['level']}) / VIX {tech_model['vix']['level']}")
    print(f"[2026試跑 60日] 開盤命中 {t26['open_all']} (基準 {t26['baseline_open']})｜昨收→今收 {t26['close_all']} (永遠猜漲 {t26['always_up_close']})｜今開→今收 {t26['intraday_all']} (永遠猜漲 {t26['always_up_intraday']})")
    print(f"P70 動態半寬：{t26['half_w']}｜MAE：{t26['mae']}｜涵蓋率：{t26['coverage']}｜觀望比例：{t26['wait_ratio']}")

    if args.open:
        webbrowser.open(pathlib.Path(OUTPUT_HTML).as_uri())


if __name__ == "__main__":
    main()
