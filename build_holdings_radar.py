#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
持股低檔買點雷達 (build_holdings_radar.py)

追蹤「投資紀錄」中的現役 13 檔標的（5 檔台股 ETF + 8 檔境外基金），
以近 1 年日線計算：
  - 1 年區間位階百分位（0% = 一年最低、100% = 一年最高）
  - 距 1 年高點回檔幅度
  - 與 MA60 季線 / MA120 半年線乖離
  - 14 日 RSI
綜合成 0-100「低檔指數」（分數越高代表相對越便宜），並給出：
  80 以上：【低檔加碼區】
  60-79 ：【分批布局區】
  40-59 ：【中性持有】
  39 以下：【偏高暫緩】
輸出 holdings_radar.html 與 holdings_radar_history.csv（每日建冊）。
※ 僅供技術面相對位階參考，非投資建議。
"""

import argparse
import concurrent.futures
import csv
import html
import json
import os
import pathlib
import webbrowser
from datetime import datetime, timedelta, timezone

import pandas as pd
import yfinance as yf

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_HTML = os.path.join(BASE_DIR, "holdings_radar.html")
HISTORY_CSV = os.path.join(BASE_DIR, "holdings_radar_history.csv")
TW_TZ = timezone(timedelta(hours=8))

# 依「投資標的明細」工作表整理（僅標的與代碼，不含任何持股金額）
HOLDINGS = [
    {"name": "006208 富邦台50", "group": "台股 ETF", "role": "台灣大盤核心", "symbols": ["006208.TW"], "unit": "元"},
    {"name": "0050 元大台灣50", "group": "台股 ETF", "role": "台灣大盤核心", "symbols": ["0050.TW"], "unit": "元"},
    {"name": "00646 元大S&P500", "group": "台股 ETF", "role": "美股大盤定期定額", "symbols": ["00646.TW"], "unit": "元"},
    {"name": "00679B 元大美債20年", "group": "台股 ETF", "role": "長天期美債防禦", "symbols": ["00679B.TWO"], "unit": "元"},
    {"name": "00878 國泰永續高股息", "group": "台股 ETF", "role": "高股息衛星", "symbols": ["00878.TW"], "unit": "元"},
    {"name": "安聯收益成長（美元）", "group": "境外基金", "role": "原核心（美股債收益）", "symbols": ["0P0000X7WR"], "unit": "USD"},
    {"name": "安聯收益成長（南非幣）", "group": "境外基金", "role": "高息衛星（南非幣避險）", "symbols": ["0P00015KJW.JO"], "unit": "ZAc"},
    {"name": "安聯歐洲高息（美元避險）", "group": "境外基金", "role": "區域衛星（歐洲高息股）", "symbols": ["LU1302929846.SG", "ZZR9.F"], "unit": "原幣"},
    {"name": "高盛環球非投等債", "group": "境外基金", "role": "收益衛星（非投等債）", "symbols": ["0P0000T1CY"], "unit": "USD"},
    {"name": "法盛投資等級債", "group": "境外基金", "role": "防禦核心（投資等級債）", "symbols": ["0P0000JTTQ"], "unit": "USD"},
    {"name": "貝萊德世界科技", "group": "境外基金", "role": "積極成長（純科技股）", "symbols": ["LU0056508442-USD.LU"], "unit": "USD"},
    {"name": "施羅德環球收益成長", "group": "境外基金", "role": "新核心（全球平衡收益）", "symbols": ["0P0001EYEG"], "unit": "USD"},
    {"name": "野村日本策略價值", "group": "境外基金", "role": "區域衛星（日本價值股）", "symbols": ["0P0001CGLL.T"], "unit": "JPY"},
]


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def rsi14(close: pd.Series) -> float:
    d = close.diff()
    g = d.clip(lower=0).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    l = (-d.clip(upper=0)).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    if pd.isna(l.iloc[-1]):
        return None
    if l.iloc[-1] == 0:
        return 100.0
    return float(100 - 100 / (1 + g.iloc[-1] / l.iloc[-1]))


def fetch_close(symbols: list) -> tuple:
    for sym in symbols:
        try:
            # 採配息還原（總報酬）價格，避免月配息基金因除息造成位階失真
            df = yf.Ticker(sym).history(period="1y", interval="1d", auto_adjust=True)
            s = df["Close"].dropna()
            s.index = [str(i)[:10] for i in s.index]
            s = s.groupby(level=0).last().sort_index()
            if len(s) >= 60:
                return sym, s
        except Exception:
            continue
    return None, None


def analyze(h: dict) -> dict:
    sym, s = fetch_close(h["symbols"])
    if s is None:
        return {**h, "ok": False}

    c = float(s.iloc[-1])
    prev = float(s.iloc[-2])
    hi, lo = float(s.max()), float(s.min())
    pct_rank = (c - lo) / (hi - lo) * 100 if hi > lo else 50.0
    drawdown = (c / hi - 1) * 100
    ma60 = float(s.rolling(60).mean().iloc[-1])
    ma120 = float(s.rolling(120).mean().iloc[-1]) if len(s) >= 120 else None
    bias60 = (c / ma60 - 1) * 100
    bias120 = (c / ma120 - 1) * 100 if ma120 else None
    r = rsi14(s)

    # 波動度標準化：讓債券基金與股票 ETF 的乖離能公平比較
    daily_vol = float(s.pct_change().dropna().std() * 100) or 0.5
    z60 = bias60 / (daily_vol * 7.7)  # 約 60 日波動尺度

    # 低檔指數（越高越便宜）
    s_rank = 100 - pct_rank                                  # 位階 40%
    s_bias = clamp(50 - z60 * 25, 0, 100)                    # 季線乖離 30%
    s_rsi = clamp((70 - r) / 40 * 100, 0, 100) if r is not None else 50  # RSI 30%
    score = round(s_rank * 0.40 + s_bias * 0.30 + s_rsi * 0.30)

    if score >= 80:
        sig, key, advice = "【低檔加碼區】", "buy", "位階接近一年低點且動能偏弱，適合依紀律分批加碼。"
    elif score >= 60:
        sig, key, advice = "【分批布局區】", "accum", "相對位階偏低，可維持定期定額或小額分批。"
    elif score >= 40:
        sig, key, advice = "【中性持有】", "hold", "位階居中，維持原配置即可，不急於加碼。"
    else:
        sig, key, advice = "【偏高暫緩】", "high", "接近一年高點或短線過熱，暫緩單筆加碼、避免追高。"

    return {
        **h, "ok": True, "symbol": sym, "date": s.index[-1], "close": c,
        "pct_change": (c / prev - 1) * 100, "hi": hi, "lo": lo,
        "pct_rank": pct_rank, "drawdown": drawdown, "ma60": ma60, "ma120": ma120,
        "bias60": bias60, "bias120": bias120, "rsi": r, "score": score,
        "signal": sig, "key": key, "advice": advice,
        "spark": [round(float(v), 4) for v in s.iloc[-120:].tolist()],
    }


def save_history(today: str, rows: list) -> int:
    old = []
    if os.path.exists(HISTORY_CSV):
        with open(HISTORY_CSV, encoding="utf-8-sig") as f:
            old = [r for r in csv.DictReader(f) if r["date"] != today]
    new = [{"date": today, "name": r["name"], "close": round(r["close"], 4),
            "score": r["score"], "signal": r["signal"], "pct_rank": round(r["pct_rank"], 1),
            "rsi": round(r["rsi"], 1) if r["rsi"] is not None else ""} for r in rows if r["ok"]]
    allrows = old + new
    with open(HISTORY_CSV, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["date", "name", "close", "score", "signal", "pct_rank", "rsi"])
        w.writeheader()
        w.writerows(allrows)
    return len({r["date"] for r in allrows})


def render(rows: list, updated: str, days: int) -> str:
    ok = sorted([r for r in rows if r["ok"]], key=lambda x: -x["score"])
    bad = [r for r in rows if not r["ok"]]
    cnt = {k: sum(1 for r in ok if r["key"] == k) for k in ("buy", "accum", "hold", "high")}

    cards = []
    for i, r in enumerate(ok):
        chg_cls = "up" if r["pct_change"] > 0 else ("down" if r["pct_change"] < 0 else "flat")
        rsi_s = f"{r['rsi']:.1f}" if r["rsi"] is not None else "N/A"
        b120 = f"{r['bias120']:+.2f}%" if r["bias120"] is not None else "N/A"
        cards.append(f"""
        <div class="card sig-{r['key']}" data-key="{r['key']}" data-group="{html.escape(r['group'])}">
          <div class="top">
            <div><div class="name">{html.escape(r['name'])}</div>
            <div class="sub">{html.escape(r['group'])} · {html.escape(r['role'])} · <span class="mono">{html.escape(r['symbol'])}</span></div></div>
            <div class="score mono">{r['score']}</div>
          </div>
          <div class="sigrow"><span class="badge b-{r['key']}">{r['signal']}</span>
            <span class="price mono">{r['close']:,.2f} <small>{html.escape(r['unit'])}</small>
            <span class="{chg_cls}">{r['pct_change']:+.2f}%</span></span></div>
          <div class="rangebar"><div class="fill" style="left:{r['pct_rank']:.1f}%"></div></div>
          <div class="rangelbl mono"><span>1年低 {r['lo']:,.2f}</span><span>位階 {r['pct_rank']:.0f}%</span><span>1年高 {r['hi']:,.2f}</span></div>
          <div class="grid mono">
            <div><span>距高點</span><b>{r['drawdown']:+.2f}%</b></div>
            <div><span>14日 RSI</span><b>{rsi_s}</b></div>
            <div><span>季線乖離</span><b>{r['bias60']:+.2f}%</b></div>
            <div><span>半年線乖離</span><b>{b120}</b></div>
          </div>
          <canvas id="sp{i}" height="60"></canvas>
          <div class="advice">{html.escape(r['advice'])}</div>
          <div class="date mono">資料日期：{r['date']}</div>
        </div>""")

    spark = json.dumps([{"id": f"sp{i}", "d": r["spark"], "k": r["key"]} for i, r in enumerate(ok)])
    bad_html = "".join(f"<li>{html.escape(r['name'])}（Yahoo Finance 無此級別歷史淨值，暫無法計算位階）</li>" for r in bad)

    return f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>持股低檔買點雷達</title>
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@500;700&family=Noto+Sans+TC:wght@400;700;900&display=swap" rel="stylesheet">
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.4/dist/chart.umd.min.js"></script>
<style>
:root{{--bg:#070d19;--card:#131e33;--bd:#22324f;--tx:#f1f5f9;--mu:#94a3b8;--up:#ff4d5a;--dn:#00d084;
--buy:#22c55e;--accum:#38bdf8;--hold:#facc15;--high:#ef4444}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:"Noto Sans TC","Microsoft JhengHei",sans-serif;background:radial-gradient(circle at 15% 0%,#101f3d,var(--bg) 55%);color:var(--tx);padding:20px;min-height:100vh}}
.mono{{font-family:"JetBrains Mono",Consolas,monospace}}
.wrap{{max-width:1400px;margin:0 auto;display:flex;flex-direction:column;gap:18px}}
header{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;border-bottom:1px solid var(--bd);padding-bottom:14px}}
h1{{font-size:1.5rem;font-weight:900}} .hsub{{color:var(--mu);font-size:.85rem}}
.back{{color:#38bdf8;text-decoration:none;font-weight:700;border:1px solid #38bdf8;padding:7px 14px;border-radius:10px}}
.upd{{background:var(--card);border:1px solid var(--bd);padding:8px 14px;border-radius:10px;font-size:.84rem;color:var(--mu)}}
.summary{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}}
.sum{{background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:14px 16px;cursor:pointer;transition:.15s}}
.sum:hover{{transform:translateY(-2px)}} .sum b{{font-size:2rem;display:block}}
.s-buy{{border-color:var(--buy)}} .s-buy b{{color:var(--buy)}}
.s-accum{{border-color:var(--accum)}} .s-accum b{{color:var(--accum)}}
.s-hold{{border-color:var(--hold)}} .s-hold b{{color:var(--hold)}}
.s-high{{border-color:var(--high)}} .s-high b{{color:var(--high)}}
.filters{{display:flex;gap:8px;flex-wrap:wrap}}
.fb{{border:1px solid var(--bd);background:var(--card);color:var(--mu);padding:6px 14px;border-radius:999px;cursor:pointer;font-family:inherit;font-weight:700}}
.fb.on{{background:#38bdf8;color:#071120;border-color:#38bdf8}}
.cards{{display:grid;grid-template-columns:repeat(3,1fr);gap:16px}}
.card{{background:var(--card);border:1px solid var(--bd);border-left:4px solid var(--bd);border-radius:14px;padding:16px;display:flex;flex-direction:column;gap:10px}}
.card.hide{{display:none}}
.sig-buy{{border-left-color:var(--buy)}} .sig-accum{{border-left-color:var(--accum)}}
.sig-hold{{border-left-color:var(--hold)}} .sig-high{{border-left-color:var(--high)}}
.top{{display:flex;justify-content:space-between;gap:8px}} .name{{font-weight:700}} .sub{{font-size:.74rem;color:var(--mu)}}
.score{{font-size:2rem;font-weight:700;line-height:1}}
.sig-buy .score{{color:var(--buy)}} .sig-accum .score{{color:var(--accum)}} .sig-hold .score{{color:var(--hold)}} .sig-high .score{{color:var(--high)}}
.sigrow{{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px}}
.badge{{font-weight:900;padding:3px 10px;border-radius:8px;font-size:.85rem}}
.b-buy{{background:rgba(34,197,94,.18);color:#86efac}} .b-accum{{background:rgba(56,189,248,.18);color:#7dd3fc}}
.b-hold{{background:rgba(250,204,21,.18);color:#fde047}} .b-high{{background:rgba(239,68,68,.18);color:#fca5a5}}
.price{{font-weight:700}} .price small{{color:var(--mu);font-weight:400}}
.up{{color:var(--up)}} .down{{color:var(--dn)}} .flat{{color:var(--mu)}}
.rangebar{{position:relative;height:8px;border-radius:999px;background:linear-gradient(90deg,#22c55e,#38bdf8 40%,#facc15 65%,#ef4444)}}
.fill{{position:absolute;top:-4px;width:4px;height:16px;background:#fff;border-radius:2px;box-shadow:0 0 8px #fff;transform:translateX(-50%)}}
.rangelbl{{display:flex;justify-content:space-between;font-size:.7rem;color:var(--mu)}}
.grid{{display:grid;grid-template-columns:1fr 1fr;gap:8px}}
.grid div{{background:rgba(7,13,25,.5);border-radius:8px;padding:6px 10px;display:flex;justify-content:space-between;font-size:.8rem}}
.grid span{{color:var(--mu);font-family:"Noto Sans TC"}}
.advice{{font-size:.84rem;color:#cbd5e1;background:rgba(15,23,42,.7);border-radius:8px;padding:8px 10px}}
.date{{font-size:.7rem;color:#64748b}}
.note{{background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:14px 18px;font-size:.84rem;color:var(--mu);line-height:1.8}}
footer{{text-align:center;font-size:.78rem;color:#64748b;border-top:1px solid var(--bd);padding-top:16px}}
@media(max-width:1100px){{.cards{{grid-template-columns:repeat(2,1fr)}}}}
@media(max-width:700px){{.cards,.summary{{grid-template-columns:1fr 1fr}}}}
</style></head><body><div class="wrap">
<header>
  <div><h1>🎯 持股低檔買點雷達</h1><div class="hsub">追蹤投資紀錄現役 {len(rows)} 檔標的｜1 年位階 × 季線乖離 × RSI 綜合低檔指數</div></div>
  <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <a class="back" href="tw_premarket_dashboard.html">⬅ 回盤前多空儀表板</a>
    <div class="upd">更新：<b class="mono">{updated}</b>｜已建冊 {days} 天</div>
  </div>
</header>
<div class="summary">
  <div class="sum s-buy" onclick="flt('buy')"><span>🟢 低檔加碼區（≥80）</span><b class="mono">{cnt['buy']}</b></div>
  <div class="sum s-accum" onclick="flt('accum')"><span>🔵 分批布局區（60–79）</span><b class="mono">{cnt['accum']}</b></div>
  <div class="sum s-hold" onclick="flt('hold')"><span>🟡 中性持有（40–59）</span><b class="mono">{cnt['hold']}</b></div>
  <div class="sum s-high" onclick="flt('high')"><span>🔴 偏高暫緩（≤39）</span><b class="mono">{cnt['high']}</b></div>
</div>
<div class="filters">
  <button class="fb on" onclick="flt('all',this)">全部</button>
  <button class="fb" onclick="flt('g:台股 ETF',this)">台股 ETF</button>
  <button class="fb" onclick="flt('g:境外基金',this)">境外基金</button>
</div>
<div class="cards">{''.join(cards)}</div>
{f'<div class="note"><b>資料暫缺：</b><ul style="margin-left:20px">{bad_html}</ul></div>' if bad else ''}
<div class="note"><b>判讀方式：</b>低檔指數 = 1 年區間位階（40%）＋ 季線乖離（30%，已依各標的波動度標準化，債券與股票可公平比較）＋ 14 日 RSI（30%）。
分數越高代表目前價格在自身一年走勢中「相對越便宜」。<br>
<b>注意：</b>低檔不等於會反彈；若基本面轉壞（如利率結構改變、區域景氣衰退），低檔可能持續更低，建議搭配盤前多空儀表板與資金紀律分批進場。已採配息還原（總報酬）價格計算位階，降低月配息基金因除息造成的低估；卡片上顯示的價格為還原後數值，可能與基金公司公告淨值略有差異。</div>
<footer>資料來源：Yahoo Finance（yfinance）｜僅供技術面相對位階參考，非投資建議或獲利保證。</footer>
</div>
<script>
const SP={spark};
const col={{buy:'#22c55e',accum:'#38bdf8',hold:'#facc15',high:'#ef4444'}};
SP.forEach(s=>new Chart(document.getElementById(s.id),{{type:'line',data:{{labels:s.d.map((_,i)=>i),datasets:[{{data:s.d,borderColor:col[s.k],borderWidth:1.6,pointRadius:0,fill:true,backgroundColor:col[s.k]+'22',tension:.2}}]}},
options:{{plugins:{{legend:{{display:false}},tooltip:{{enabled:false}}}},scales:{{x:{{display:false}},y:{{display:false}}}},animation:false}}}}));
function flt(k,btn){{
  document.querySelectorAll('.fb').forEach(b=>b.classList.remove('on'));
  if(btn)btn.classList.add('on');
  document.querySelectorAll('.card').forEach(c=>{{
    let show = k==='all' || (k.startsWith('g:') ? c.dataset.group===k.slice(2) : c.dataset.key===k);
    c.classList.toggle('hide',!show);
  }});
}}
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser(description="生成持股低檔買點雷達")
    ap.add_argument("--open", action="store_true")
    args = ap.parse_args()

    now = datetime.now(TW_TZ)
    updated = now.strftime("%Y-%m-%d %H:%M")
    print(f"=== 持股低檔買點雷達 ({updated}) ===")

    # 預先於主執行緒初始化 yfinance SQLite 快取，避免多執行緒同時建檔觸發 database is locked
    try:
        yf.Ticker("0050.TW").history(period="5d", interval="1d", auto_adjust=True)
    except Exception:
        pass

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        rows = list(ex.map(analyze, HOLDINGS))

    for r in sorted([r for r in rows if r["ok"]], key=lambda x: -x["score"]):
        print(f"  {r['score']:3d} {r['signal']} {r['name']}（位階 {r['pct_rank']:.0f}%、RSI {r['rsi'] or 0:.0f}）")
    for r in rows:
        if not r["ok"]:
            print(f"  [缺資料] {r['name']}")

    days = save_history(now.date().isoformat(), rows)
    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(render(rows, updated, days))
    print(f"已輸出：{OUTPUT_HTML}")
    if args.open:
        webbrowser.open(pathlib.Path(OUTPUT_HTML).as_uri())


if __name__ == "__main__":
    main()
