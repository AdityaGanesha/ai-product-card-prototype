#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tender Radar v2 — ежедневный мониторинг заказов с бесплатными откликами.

Источники:
  1. freelance.tg — 5 тематических лент (automation, programmers, parsing,
     ai-agents, integrations). Отклик через прямую ссылку на площадку-источник.
  2. FL.ru — общая лента проектов + целевые категории (программирование, ИИ,
     автоматизация бизнеса, Битрикс24). Отклики на проекты «для всех» бесплатны.
  3. Weblancer — лента /jobs/ (отклики бесплатные после регистрации).

Фильтр по ключевым словам (релевантность 5/3), дедупликация через state/seen.json,
отправка сводки в Telegram. Зависимости: только стандартная библиотека Python.
Секреты (переменные окружения): TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.
"""

import html
import json
import os
import re
import sys
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta

# консоль Windows может быть в cp1251 — принудительно UTF-8
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

MSK = timezone(timedelta(hours=3))
TG_BASE = "https://freelance.tg"
TG_SOURCES = [
    "/zakazy/automation",
    "/zakazy/programmers",
    "/zakazy/parsing",
    "/zakazy/ai-agents",
    "/zakazy/integrations",
]
FLRU_BASE = "https://www.fl.ru"
FLRU_SOURCES = [
    "/projects/",
    "/projects/?page=2",
    # целевые категории (те же блоки HTML, что и в общей ленте)
    "/projects/category/programmirovanie/",
    "/projects/category/ai-iskusstvenniy-intellekt/",
    "/projects/category/avtomatizaciya-biznesa/",
    "/projects/category/avtomatizaciya-biznesa/bitrix24/",
]
WB_BASE = "https://www.weblancer.net"
WB_SOURCES = [
    "/jobs/",
]
STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state", "seen.json")
MAX_CHUNK = 3500
MAX_ITEMS = 25
# Правило команды: откликаться только при бюджете от MIN_BUDGET.
# Заказы с указанным бюджетом ниже порога отсеиваются;
# «по договорённости» / «не указан» — остаются (бюджет может быть любым).
MIN_BUDGET = 10000
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"

# Релевантность: 5 — прицельно под тендеры/закупки; 3 — боты/автоматизация/парсинг
# «бот» и «ИИ» — только как отдельные слова (иначе срабатывают внутри «работа», «компании»)
RELEVANCE_HIGH = re.compile(r"тендер|закупк|n8n|еис|44-фз|223-фз", re.I)
RELEVANCE_MID = re.compile(
    r"(?<![а-яёa-zA-Z0-9])бот|чат-бот|автоматиз|"
    r"(?<![а-яёa-zA-Z0-9])ИИ|ai-|нейро|"
    r"make\.com|zapier|парсинг|спарси|интеграц|битрикс|bitrix", re.I)


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ru,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def strip_tags(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def relevance(item) -> int:
    # 5/5 — по названию и описанию; 3/5 — только по названию (описания шумят)
    title, text = item["title"], item["text"]
    if RELEVANCE_HIGH.search(title) or RELEVANCE_HIGH.search(text):
        return 5
    if RELEVANCE_MID.search(title):
        return 3
    return 0


def budget_ok(item) -> bool:
    """Правило: минимум MIN_BUDGET. Численный бюджет ниже порога — отсеиваем.
    Без числа («по договорённости», «не указан») — пропускаем заказ."""
    nums = [int(x.replace(" ", "")) for x in re.findall(r"\d[\d\s]*\d|\d+", item["budget"])
            if x.replace(" ", "").isdigit()]
    if not nums:
        return True
    return max(nums) >= MIN_BUDGET


# ---------- freelance.tg ----------

def parse_freelance_tg(page_html: str):
    items = []
    for m in re.finditer(r'href="/project/(\d+)"[^>]*>(.*?)</a>', page_html, re.S):
        pid, title_html = m.group(1), m.group(2)
        title = strip_tags(title_html)
        if not title:
            continue
        tail = page_html[m.end(): m.end() + 900]
        tail_txt = strip_tags(tail)
        budget_m = re.search(r"(\d[\d\s]{2,}(?:\s*[-–—]\s*\d[\d\s]*)?)\s*₽", tail_txt)
        budget = (budget_m.group(1).replace("\n", " ").strip() + " ₽") if budget_m else (
            "по договорённости" if "договорённости" in tail_txt else "не указан")
        date_m = re.search(r"(\d{2}\.\d{2}\.\d{4})", tail_txt)
        date = date_m.group(1) if date_m else ""
        closed = ("Закрыто" in tail_txt) or ("Закрыт" in tail_txt) or \
                 ("не подтверждена" in tail_txt) or ("В архиве" in tail_txt)
        items.append({
            "key": "tg:" + pid, "platform": "freelance.tg",
            "url": TG_BASE + "/project/" + pid,
            "title": title, "budget": budget, "date": date,
            "closed": closed, "text": tail_txt[:300],
        })
    uniq = {}
    for it in items:
        uniq.setdefault(it["key"], it)
    return list(uniq.values())


# ---------- FL.ru ----------

def parse_flru(page_html: str):
    items = []
    # лента разбита на блоки id="project-item<ID>"
    parts = re.split(r'id="project-item(\d+)"', page_html)
    # parts: [pre, id1, seg1, id2, seg2, ...]
    for i in range(1, len(parts) - 1, 2):
        pid = parts[i]
        seg = parts[i + 1][:6000]
        # заголовок и ссылка
        title_m = re.search(r'href="(/projects/' + pid + r'/[^"]+)"[^>]*>(.*?)</a>', seg, re.S)
        if not title_m:
            continue
        title = strip_tags(title_m.group(2))
        if not title:
            continue
        url = FLRU_BASE + title_m.group(1)
        # бюджет: число с &nbsp;-разделителями перед знаком рубля
        price_m = re.search(r"(\d+(?:&nbsp;\d+)*)(?:&nbsp;|\s)*<span class=\"fl-rub\">", seg)
        if price_m:
            budget = price_m.group(1).replace("&nbsp;", " ") + " ₽"
        elif "Бюджет по договорённости" in seg or "по договорённости" in seg:
            budget = "по договорённости"
        else:
            budget = "не указан"
        # описание
        desc_m = re.search(r'b-post__txt[^>]*>(.*?)</div>', seg, re.S)
        text = strip_tags(desc_m.group(1))[:300] if desc_m else ""
        date_m = re.search(r"(\d{2}\.\d{2}\.\d{4})", seg)
        if date_m:
            date = date_m.group(1)
        else:
            rel_m = re.search(r"\b(сегодня|вчера|позавчера)\b", seg)
            date = rel_m.group(1) if rel_m else ""
        closed = ("Проект выполнен" in seg) or ("Работа выбрана" in seg)
        items.append({
            "key": "flru:" + pid, "platform": "FL.ru",
            "url": url, "title": title, "budget": budget,
            "date": date, "closed": closed, "text": text,
        })
    return items


# ---------- Weblancer ----------

# Курсы для грубой нормализации бюджетов к рублям (правило MIN_BUDGET).
USD_RATE = 90
UAH_RATE = 2.2


def parse_weblancer(page_html: str):
    items = []
    # лента разбита на блоки <article>...</article>
    for block_m in re.finditer(r"<article\b.*?</article>", page_html, re.S):
        seg = block_m.group(0)
        # id и ссылка заказа: /freelance/<категория>-<id>/<заголовок>-<jobid>/
        link_m = re.search(r'href="(/freelance/[^"]+?-(\d+)/)"', seg)
        if not link_m:
            continue
        jid, url_path = link_m.group(2), link_m.group(1)
        title_m = re.search(r"<h2[^>]*>.*?<a[^>]*>(.*?)</a>", seg, re.S)
        if not title_m:
            continue
        title = strip_tags(title_m.group(1))
        if not title:
            continue
        desc_m = re.search(r'<p class="text-gray-600[^"]*"[^>]*>(.*?)</p>', seg, re.S)
        text = strip_tags(desc_m.group(1))[:300] if desc_m else ""
        date_m = re.search(r"(\d{2}\.\d{2}\.\d{4})", strip_tags(seg))
        date = date_m.group(1) if date_m else ""
        # бюджет: число со знаком валюты (₽ / $ / грн)
        seg_txt = strip_tags(seg)
        budget_m = re.search(
            r"(\d[\d\s]*(?:\s*[-–—]\s*\d[\d\s]*)?)\s*(₽|\$|грн)", seg_txt)
        if budget_m:
            raw = budget_m.group(1).replace("\n", " ").strip()
            cur = budget_m.group(2)
            nums = [int(x.replace(" ", "")) for x in re.findall(r"\d[\d\s]*\d|\d+", raw)
                    if x.replace(" ", "").isdigit()]
            if nums and cur == "$":
                budget = "%d ₽ (≈%s $)" % (max(nums) * USD_RATE, raw)
            elif nums and cur == "грн":
                budget = "%d ₽ (≈%s грн)" % (int(max(nums) * UAH_RATE), raw)
            else:
                budget = raw + " ₽"
        else:
            budget = "не указан"
        items.append({
            "key": "wb:" + jid, "platform": "Weblancer",
            "url": WB_BASE + url_path,
            "title": title, "budget": budget, "date": date,
            "closed": False, "text": text,
        })
    uniq = {}
    for it in items:
        uniq.setdefault(it["key"], it)
    return list(uniq.values())


# ---------- состояние ----------

def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            st = json.load(f)
        # миграция со старого формата (голые числовые ID) на новый (tg:/flru:/wb:)
        if st.get("seen") and all(not str(x).startswith(("tg:", "flru:", "wb:")) for x in st["seen"][:5]):
            st["seen"] = ["tg:" + str(x) for x in st.get("seen", [])]
        return st
    except Exception:
        return {"seen": [], "last_run": None}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# ---------- Telegram ----------

def send_telegram(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID не заданы — пропускаю отправку")
        return False
    chunks = []
    cur = ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > MAX_CHUNK and cur:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    for ch in chunks:
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": ch}).encode()
        req = urllib.request.Request(
            "https://api.telegram.org/bot%s/sendMessage" % token, data=data)
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode())
        if not body.get("ok"):
            raise RuntimeError("Telegram error: %s" % body)
    return True


# ---------- main ----------

def main():
    state = load_state()
    seen = set(state.get("seen", []))
    today = datetime.now(MSK).strftime("%d.%m.%Y")
    fresh, errors = [], []

    for path in TG_SOURCES:
        try:
            for it in parse_freelance_tg(fetch(TG_BASE + path)):
                it["relevance"] = relevance(it)
                if it["key"] not in seen and it["relevance"] >= 3 and budget_ok(it):
                    fresh.append(it)
        except Exception as e:
            errors.append("freelance.tg%s: %s" % (path, e))

    for path in FLRU_SOURCES:
        try:
            for it in parse_flru(fetch(FLRU_BASE + path)):
                it["relevance"] = relevance(it)
                if it["key"] not in seen and it["relevance"] >= 3 and budget_ok(it):
                    fresh.append(it)
        except Exception as e:
            errors.append("FL.ru%s: %s" % (path, e))

    for path in WB_SOURCES:
        try:
            for it in parse_weblancer(fetch(WB_BASE + path)):
                it["relevance"] = relevance(it)
                if it["key"] not in seen and it["relevance"] >= 3 and budget_ok(it):
                    fresh.append(it)
        except Exception as e:
            errors.append("Weblancer%s: %s" % (path, e))

    # дедупликация внутри прогона (один заказ может быть в нескольких лентах/категориях)
    uniq = {}
    for it in fresh:
        uniq.setdefault(it["key"], it)
    fresh = list(uniq.values())

    fresh.sort(key=lambda x: (-x["relevance"], x["closed"], x["date"]))
    fresh = fresh[:MAX_ITEMS]

    lines = ["📡 Tender Radar v2 — %s" % today]
    if fresh:
        lines.append("Новых заказов: %d (бюджет от 10 000 ₽ или по договорённости):" % len(fresh))
        for i, it in enumerate(fresh, 1):
            mark = "✅" if not it["closed"] else "⛔"
            lines.append(
                "%d. [%d/5] %s — %s %s — %s — %s\n    %s" % (
                    i, it["relevance"], it["title"], it["platform"], mark,
                    it["budget"], it["date"] or "дата не указана", it["url"]))
    else:
        lines.append("Новых релевантных заказов за сутки нет.")
    if errors:
        lines.append("Ошибки источников: " + "; ".join(errors))
    report = "\n".join(lines)
    print(report)

    for it in fresh:
        seen.add(it["key"])
    state["seen"] = sorted(seen)[-3000:]
    state["last_run"] = datetime.now(MSK).isoformat()
    save_state(state)

    send_telegram(report)


if __name__ == "__main__":
    main()