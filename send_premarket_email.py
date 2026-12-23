#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日台股盤前摘要 Email 推播腳本 (send_premarket_email.py)

功能：
- 完全不更動 V2.4 模型公式，純粹作為通知出口。
- 讀取當日 history/YYYY-MM-DD.json 與 holdings_radar_history.csv，
  組裝精簡繁體中文盤前摘要信件（結論、分數、信心度、預期跳空、重大事件、持股低檔加碼名單）。
- 內建「每日限寄一次」保護，避免 05:37 / 06:47 雙保險排程重複寄信。
- 透過 Gmail SMTP (smtp.gmail.com:465) 寄送；若未設定環境變數 GMAIL_USER / GMAIL_APP_PASSWORD，
  則自動安靜略過，絕不影響主儀表板更新流程。
"""

import argparse
import csv
import html
import json
import os
import smtplib
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_DIR = os.path.join(BASE_DIR, "history")
RADAR_CSV = os.path.join(BASE_DIR, "holdings_radar_history.csv")
SENT_STATE_PATH = os.path.join(HISTORY_DIR, "last_email_sent.json")
TW_TZ = timezone(timedelta(hours=8))

DASHBOARD_URL = "https://s200620940-coder.github.io/tw-premarket-dashboard/"
RADAR_URL = "https://s200620940-coder.github.io/tw-premarket-dashboard/holdings_radar.html"


def load_today_snapshot(today_str: str) -> dict:
    fp = os.path.join(HISTORY_DIR, f"{today_str}.json")
    if not os.path.exists(fp):
        return None
    with open(fp, "r", encoding="utf-8") as f:
        return json.load(f)


def load_low_tier_holdings(today_str: str) -> list:
    if not os.path.exists(RADAR_CSV):
        return []
    rows = []
    with open(RADAR_CSV, "r", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if r.get("date") == today_str:
                rows.append(r)
    # 若當日尚無資料，取最新一天
    if not rows:
        with open(RADAR_CSV, "r", encoding="utf-8-sig") as f:
            all_r = list(csv.DictReader(f))
        if all_r:
            latest_d = max(r["date"] for r in all_r if r.get("date"))
            rows = [r for r in all_r if r.get("date") == latest_d]
    low_list = [r for r in rows if int(float(r.get("score", 0) or 0)) >= 60]
    low_list.sort(key=lambda x: -float(x.get("score", 0) or 0))
    return low_list


def already_sent_today(today_str: str) -> bool:
    if not os.path.exists(SENT_STATE_PATH):
        return False
    try:
        data = json.load(open(SENT_STATE_PATH, encoding="utf-8"))
        return data.get("last_sent_date") == today_str
    except Exception:
        return False


def mark_sent_today(today_str: str, now_str: str) -> None:
    os.makedirs(HISTORY_DIR, exist_ok=True)
    with open(SENT_STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"last_sent_date": today_str, "sent_at": now_str}, f, ensure_ascii=False, indent=2)


def build_email_content(snap: dict, low_holdings: list) -> tuple:
    d = snap["date"]
    direction = snap.get("direction", "N/A")
    score = snap.get("score", "N/A")
    conf = snap.get("confidence", "N/A")
    gap = snap.get("expected_gap", "N/A")
    sub = snap.get("sub_scores", {})
    raw = snap.get("raw_inputs", {})
    major_events = raw.get("major_events", [])
    night_info = raw.get("taifex_txf_night", {})

    subject = f"[台股盤前 {d}] {direction}（{score}分｜信心度：{conf}）預期跳空 {gap}"

    night_str = (
        f"{night_info['close']:,.0f} 點（{night_info['pct_change']:+.2f}%，{night_info.get('full_timestamp', '')}）"
        if night_info.get("available")
        else f"缺資料 (N/A) — {night_info.get('error_reason', '')}"
    )

    events_html = (
        "".join(
            f"<li><strong>[{html.escape(m.get('event_class', ''))} / {html.escape(m.get('category', ''))}]</strong> "
            f"<a href='{html.escape(m.get('link', '#'))}'>{html.escape(m.get('title', ''))}</a>"
            f"（{html.escape(m.get('source', ''))}）— {html.escape(m.get('impact', ''))}</li>"
            for m in major_events
        )
        if major_events
        else "<li>今日無觸發重大事件風險旗標。</li>"
    )

    holdings_html = (
        "".join(
            f"<li><strong>{r['score']} 分 {html.escape(r['signal'])}</strong> — {html.escape(r['name'])}（1年位階 {r['pct_rank']}%、RSI {r['rsi']}）</li>"
            for r in low_holdings[:6]
        )
        if low_holdings
        else "<li>目前無標的進入 60 分以上分批布局／低檔加碼區。</li>"
    )

    body_html = f"""<!DOCTYPE html>
<html lang="zh-Hant"><body style="font-family:'Microsoft JhengHei','Noto Sans TC',sans-serif;background:#f8fafc;padding:18px;color:#0f172a;line-height:1.65;">
<div style="max-width:640px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;padding:22px;">
  <h2 style="margin:0 0 8px;color:#0f172a;">📊 台股盤前多空推演摘要（{html.escape(d)}）</h2>
  <p style="margin:0 0 16px;color:#64748b;font-size:13px;">版本：{html.escape(snap.get('model_version','V2.4'))}｜產生時間：{html.escape(snap.get('generated_at',''))}</p>

  <div style="background:#0f172a;color:#f8fafc;border-radius:10px;padding:16px;margin-bottom:16px;">
    <div style="font-size:20px;font-weight:900;">結論：{html.escape(direction)}（{score} / 100 分）</div>
    <div style="margin-top:6px;font-size:14px;">信心度：<strong>{html.escape(conf)}</strong> ｜ 預期開盤跳空：<strong>{html.escape(gap)}</strong></div>
    <div style="margin-top:6px;font-size:13px;color:#cbd5e1;">四維度：隔夜 {sub.get('overnight','-')} ｜ 籌碼 {sub.get('chips','-')} ｜ 技術 {sub.get('technical','-')} ｜ 新聞 {sub.get('news','-')}</div>
    <div style="margin-top:4px;font-size:13px;color:#93c5fd;">台指期夜盤：{html.escape(night_str)}</div>
  </div>

  <h3 style="margin:14px 0 6px;font-size:15px;">🚨 重大事件旗標</h3>
  <ul style="margin:0 0 14px;padding-left:20px;font-size:14px;">{events_html}</ul>

  <h3 style="margin:14px 0 6px;font-size:15px;">🎯 持股低檔買點雷達（≥60 分值得關注）</h3>
  <ul style="margin:0 0 16px;padding-left:20px;font-size:14px;">{holdings_html}</ul>

  <div style="margin:18px 0;text-align:center;">
    <a href="{DASHBOARD_URL}" style="display:inline-block;background:#0284c7;color:#ffffff;text-decoration:none;font-weight:700;padding:10px 18px;border-radius:8px;margin-right:8px;">開啟完整盤前儀表板 ↗</a>
    <a href="{RADAR_URL}" style="display:inline-block;background:#16a34a;color:#ffffff;text-decoration:none;font-weight:700;padding:10px 18px;border-radius:8px;">開啟持股低檔雷達 ↗</a>
  </div>

  <p style="margin:14px 0 0;font-size:12px;color:#64748b;border-top:1px solid #e2e8f0;padding-top:10px;">
    ※ 本訊號僅供短線盤勢觀察與量化研究參考，不應直接推翻長期 ETF（如 0050/006208/00646）定期定額配置，亦非投資建議。
  </p>
</div>
</body></html>"""
    return subject, body_html


def main() -> None:
    parser = argparse.ArgumentParser(description="寄送每日台股盤前摘要 Email")
    parser.add_argument("--dry-run", action="store_true", help="僅組裝並印出信件主旨與摘要，不實際寄信")
    parser.add_argument("--date", default="", help="指定快照日期 YYYY-MM-DD（預設為今日台灣日期）")
    args = parser.parse_args()

    now_tw = datetime.now(TW_TZ)
    today_str = args.date or now_tw.date().isoformat()

    snap = load_today_snapshot(today_str)
    if not snap:
        print(f"[略過] 找不到 {today_str} 的盤前快照檔，不寄送通知。")
        return

    if not args.dry_run and already_sent_today(today_str):
        print(f"[略過] 今日 ({today_str}) 已寄送過盤前摘要信，避免重複寄信。")
        return

    low_holdings = load_low_tier_holdings(today_str)
    subject, body_html = build_email_content(snap, low_holdings)

    if args.dry_run:
        print("=== [乾跑測試] 盤前摘要信件預覽 ===")
        print("主旨:", subject)
        print("低檔／布局區持股數:", len(low_holdings))
        print("HTML 長度:", len(body_html), "字元")
        return

    gmail_user = os.environ.get("GMAIL_USER", "").strip()
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    mail_to = os.environ.get("MAIL_TO", gmail_user).strip()

    if not gmail_user or not gmail_pass:
        print("[略過] 未設定 GMAIL_USER 或 GMAIL_APP_PASSWORD 環境變數，略過 Email 推播。")
        return

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = mail_to
    msg.attach(MIMEText(body_html, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as server:
        server.login(gmail_user, gmail_pass)
        server.sendmail(gmail_user, [mail_to], msg.as_string())

    mark_sent_today(today_str, now_tw.strftime("%Y-%m-%d %H:%M:%S"))
    print(f"[成功] 已寄送盤前摘要信至 {mail_to}（主旨：{subject}）")


if __name__ == "__main__":
    main()
