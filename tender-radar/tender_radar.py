#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tender Radar — ежедневный облачный мониторинг заказов по тендерам и автоматизации.

Работает в GitHub Actions по расписанию. Ищет новые заказы на публичных
листингах freelance.tg, фильтрует по ключевым словам, шлёт сводку в Telegram
через бота и сохраняет состояние прочитанных заказов в state/seen.json.

Зависимости: только стандартная библиотека Python.
Секреты (环境变量): TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""

import html
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone, timedelta

MSK = timezone(timedelta(hours=3))
BASE = "https://freelance.tg"
SOURCES = [
    "/zakazy/automation",
    "/zakazy/programmers",
    "/zakazy/parsing",
    "/zakazy/integrations",
]
STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "seen.json")
MAX_CHUNK = 3500
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

# Релевантность: 5 — прицельно под ИИ-анализатор тендеров; 3 — общая автоматизация/боты
RElevance_HIGH = re.compile(r"тендер|закупк|n8n|еис|44-фз|223-фз", re.I)
RElevance_MID = re.compile(r"бот|автоматиз|ии-|иИ |ai-|нейро|чат-бот|make\.com|zapier", re.I)


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ru,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def strip_tags(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def parse_listings(page_html: str):
    """Возвращает список словарей {id, title, budget, date, closed, text}."""
    items = []
    for m in re.finditer(r'href="/project/(\d+)"[^>]*>(.*?)</a>', page_html, re.S):
        pid, title_html = m.group(1), m.group(2)
        title = strip_tags(title_html)
        if not title:
            continue
        # окно после ссылки: статус, даты, бюджет
        tail = page_html[m.end(): m.end() + 900]
        tail_txt = strip_tags(tail)
        budget_m = re.search(r"(\d[\d\s]{2,}(?:\s*[-–—]\s*\d[\d\s]*)?)\s*₽", tail_txt)
        budget = (budget_m.group(1).replace("\n", " ").strip() + " ₽") if budget_m else (
            "по договорённости" if "договорённости" in tail_txt else "не указан")
        date_m = re.search(r"(\d{2}\.\d{2}\.\d{4})", tail_txt)
        date = date_m.group(1) if date_m else ""
        closed = ("Закрыто" in tail_txt) or ("не подтверждена" in tail_txt)
        items.append({
            "id": pid, "title": title, "budget": budget,
            "date": date, "closed": closed, "text": tail_txt[:300],
        })
    # дедуп по id внутри страницы
    uniq = {}
    for it in items:
        uniq.setdefault(it["id"], it)
    return list(uniq.values())


def relevance(item) -> int:
    blob = item["title"] + " " + item["text"]
    if RElevance_HIGH.search(blob):
        return 5
    if RElevance_MID.search(blob):
        return 3
    return 0


def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"seen": [], "last_run": None}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def send_telegram(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID не заданы — пропускаю отправку")
        return False
    chunks = []
    lines = text.split("\n")
    cur = ""
    for line in lines:
        if len(cur) + len(line) + 1 > MAX_CHUNK and cur:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    import urllib.parse
    for ch in chunks:
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": ch}).encode()
        req = urllib.request.Request(
            "https://api.telegram.org/bot%s/sendMessage" % token, data=data)
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode())
        if not body.get("ok"):
            raise RuntimeError("Telegram error: %s" % body)
    return True


def main():
    state = load_state()
    seen = set(state.get("seen", []))
    today = datetime.now(MSK).strftime("%d.%m.%Y")
    fresh, errors = [], []
    for path in SOURCES:
        try:
            page = fetch(BASE + path)
            for it in parse_listings(page):
                it["relevance"] = relevance(it)
                if it["id"] not in seen and it["relevance"] >= 3:
                    fresh.append(it)
        except Exception as e:
            errors.append("%s: %s" % (path, e))
    # сортировка: сначала релевантность 5, потом открытые
    fresh.sort(key=lambda x: (-x["relevance"], x["closed"], x["date"]))
    # ограничение длины отчёта
    fresh = fresh[:25]

    lines = ["📡 Tender Radar — %s" % today]
    if fresh:
        lines.append("Новых заказов: %d" % len(fresh))
        for i, it in enumerate(fresh, 1):
            mark = "✅" if not it["closed"] else "⛔"
            lines.append(
                "%d. [%d/5] %s %s — %s — %s\n    %s/project/%s" % (
                    i, it["relevance"], it["title"], mark, it["budget"],
                    it["date"] or "дата не указана", BASE, it["id"]))
    else:
        lines.append("Новых релевантных заказов за сутки нет.")
    if errors:
        lines.append("Ошибки источников: " + "; ".join(errors))
    report = "\n".join(lines)
    print(report)

    for it in fresh:
        seen.add(it["id"])
    state["seen"] = sorted(seen)[-3000:]
    state["last_run"] = datetime.now(MSK).isoformat()
    save_state(state)

    send_telegram(report)


if __name__ == "__main__":
    main()