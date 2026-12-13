#!/usr/bin/env python3
"""
Soompi -> Telegram.

Проверяет новые статьи на soompi.com и присылает их в Telegram-бот/канал.
Никакой БД нет: состояние (id уже отправленных статей + дата последней статьи)
хранится в маленьком файле state.json, который скрипт читает и обновляет сам.

Переменные окружения:
  TELEGRAM_BOT_TOKEN   токен бота от @BotFather (обязательно)
  TELEGRAM_CHAT_ID     id чата/канала: @my_channel или -1001234567890.
                       Можно не задавать: тогда бот привяжет первый чат,
                       который напишет ему /start, и запомнит id в state.json.
  STATE_FILE           путь к state.json (по умолчанию рядом со скриптом)
  MAX_POSTS_PER_RUN    сколько статей максимум отправить за запуск (15)
  INITIAL_SEND         сколько последних статей отправить при самом первом
                       запуске (0 = не отправлять ничего, только запомнить)
  DRY_RUN              1 = ничего не отправлять, только напечатать
  DRY_RUN_SAVE_STATE   1 = в dry-run всё-таки сохранять состояние

Запуск:
  python bot.py
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

POSTS_API = "https://www.soompi.com/wp-json/wp/v2/posts"
TG_API = "https://api.telegram.org/bot{token}/{method}"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
FIELDS = "id,date,date_gmt,link,title,jetpack_featured_media_url"
CAPTION_LIMIT = 1024
MAX_SEEN_IDS = 400        # сколько id хранить в state.json
LATEST_PAGE_SIZE = 20     # всегда смотрим последние статьи (ловит «запланированные»)
BACKFILL_PAGES = 3        # сколько страниц догружать после даты последней отправки


def log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# Windows-консоль любит cp1251/cp866 — принудительно UTF-8, чтобы русский текст
# читался и локально, и в логах GitHub Actions.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


# --------------------------------------------------------------------------- state

def state_path() -> Path:
    default = Path(__file__).resolve().parent / "state.json"
    return Path(os.environ.get("STATE_FILE", str(default)))


def load_state(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    except json.JSONDecodeError:
        log(f"{path}: повреждён JSON, начинаю с чистого состояния")
        state = {}
    state.setdefault("seen_ids", [])
    state.setdefault("last_date_gmt", None)
    state.setdefault("heartbeat", "")
    state.setdefault("chat_id", None)
    state.setdefault("last_update_id", None)
    return state


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    tmp.replace(path)


# --------------------------------------------------------------------------- soompi

def _get_posts(session: requests.Session, params: dict) -> list[dict] | None:
    """Один запрос к WP REST API. None = страниц больше нет."""
    for attempt in range(3):
        try:
            r = session.get(POSTS_API, params=params, timeout=30)
        except requests.RequestException as exc:
            log(f"Soompi: сетевая ошибка ({exc}), попытка {attempt + 1}/3")
            time.sleep(3 * (attempt + 1))
            continue
        if r.status_code == 200:
            return r.json()
        if r.status_code == 400:  # rest_post_invalid_page_number
            return None
        log(f"Soompi: HTTP {r.status_code}, попытка {attempt + 1}/3")
        time.sleep(3 * (attempt + 1))
    raise SystemExit("Не удалось получить данные с Soompi — выхожу с ошибкой")


def fetch_posts(session: requests.Session, after: str | None) -> list[dict]:
    """
    Возвращает статьи без повторов:
      * последние LATEST_PAGE_SIZE — всегда (так ловятся статьи, вышедшие
        с «датой в прошлом»);
      * всё, что опубликовано после `after`, — догружаем страницами,
        если бот пропустил несколько запусков.
    """
    base = {"orderby": "date", "order": "desc", "_fields": FIELDS}
    posts: dict[int, dict] = {}

    latest = _get_posts(session, {**base, "per_page": LATEST_PAGE_SIZE}) or []
    for post in latest:
        posts[post["id"]] = post

    if after:
        # order=asc: сначала самые старые из пропущенных, чтобы при большом
        # бэклоге ничего не потерялось между запусками.
        for page in range(1, BACKFILL_PAGES + 1):
            batch = _get_posts(
                session,
                {**base, "order": "asc", "per_page": 50, "page": page, "after": after},
            )
            if not batch:
                break
            for post in batch:
                posts[post["id"]] = post
            if len(batch) < 50:
                break

    return list(posts.values())


# --------------------------------------------------------------------------- telegram

def tg_call(
    session: requests.Session,
    method: str,
    data: dict | None = None,
    files: dict | None = None,
) -> dict:
    url = TG_API.format(token=TOKEN, method=method)
    for attempt in range(4):
        try:
            if files is not None:
                r = session.post(url, data=data, files=files, timeout=90)
            else:
                r = session.post(url, data=data, timeout=45)
        except requests.RequestException as exc:
            log(f"Telegram: сетевая ошибка ({exc}), попытка {attempt + 1}/4")
            time.sleep(2 ** attempt)
            continue

        try:
            resp = r.json()
        except ValueError:
            log(f"Telegram: HTTP {r.status_code}, не JSON")
            time.sleep(2 ** attempt)
            continue

        if resp.get("ok"):
            return resp

        retry_after = (resp.get("parameters") or {}).get("retry_after")
        if r.status_code == 429 and retry_after:
            log(f"Telegram: лимит запросов, жду {retry_after} с")
            time.sleep(int(retry_after) + 1)
            continue

        log(f"Telegram {method}: {resp.get('description')}")
        return resp
    return {"ok": False, "description": "нет ответа от Telegram"}


def tg_get_updates(session: requests.Session, last_update_id: int | None) -> list[dict]:
    data = {"timeout": 0, "limit": 100}
    if last_update_id:
        data["offset"] = last_update_id + 1
    resp = tg_call(session, "getUpdates", data)
    return resp.get("result") or []


def handle_updates(
    session: requests.Session, state: dict, chat_id: int | str | None
) -> int | str | None:
    """
    Читает сообщения, которые написали боту:
      * если chat_id ещё неизвестен — привязывает чат первого написавшего
        и сохраняет его в state.json;
      * отвечает на /start и /chatid, чтобы можно было узнать id канала.
    """
    if DRY_RUN:
        return chat_id

    for upd in tg_get_updates(session, state.get("last_update_id")):
        uid = upd.get("update_id")
        if isinstance(uid, int) and uid > (state.get("last_update_id") or 0):
            state["last_update_id"] = uid

        msg = (
            upd.get("message")
            or upd.get("channel_post")
            or upd.get("edited_message")
            or upd.get("edited_channel_post")
        )
        if not msg:
            continue
        chat = msg.get("chat") or {}
        new_chat_id = chat.get("id")
        if new_chat_id is None:
            continue

        if chat_id is None:
            chat_id = new_chat_id
            state["chat_id"] = chat_id
            who = chat.get("title") or chat.get("username") or chat.get("type")
            log(f"чат привязан: {chat_id} ({who})")
            tg_call(
                session,
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "✅ Готово! Теперь новые статьи Soompi будут приходить сюда.",
                },
            )
            continue

        text = (msg.get("text") or "").strip()
        if text.startswith("/start") or text.startswith("/chatid"):
            tg_call(
                session,
                "sendMessage",
                {"chat_id": new_chat_id, "text": f"chat_id этого чата: {new_chat_id}"},
            )

    return chat_id


def build_caption(post: dict) -> str:
    raw_title = post.get("title", {}).get("rendered", "")
    title = re.sub(r"\s+", " ", html.unescape(raw_title)).strip()
    caption = (
        f"<b>{html.escape(title, quote=False)}</b>\n\n"
        f'🔗 <a href="{post["link"]}">📰 Читать полную статью на Soompi</a>'
        f" · soompi.com"
    )
    if len(caption) > CAPTION_LIMIT:
        caption = caption[: CAPTION_LIMIT - 1].rstrip() + "…"
    return caption


def send_post(session: requests.Session, post: dict) -> bool:
    caption = build_caption(post)
    photo = post.get("jetpack_featured_media_url")

    if DRY_RUN:
        log("DRY RUN: " + caption.replace("\n", " | ") + f"  [фото: {photo or '—'}]")
        return True

    if photo:
        # 1) пробуем отдать Telegram ссылку на картинку
        resp = tg_call(
            session,
            "sendPhoto",
            {
                "chat_id": CHAT_ID,
                "photo": photo,
                "caption": caption,
                "parse_mode": "HTML",
            },
        )
        if resp.get("ok"):
            return True

        # 2) не вышло — скачиваем и загружаем файлом
        try:
            img = session.get(photo, headers={"User-Agent": USER_AGENT}, timeout=60)
            img.raise_for_status()
            resp = tg_call(
                session,
                "sendPhoto",
                {"chat_id": CHAT_ID, "caption": caption, "parse_mode": "HTML"},
                files={"photo": ("photo.jpg", img.content)},
            )
            if resp.get("ok"):
                return True
        except requests.RequestException as exc:
            log(f"не удалось скачать картинку: {exc}")

    # 3) последний вариант — текстом
    resp = tg_call(
        session,
        "sendMessage",
        {
            "chat_id": CHAT_ID,
            "text": caption,
            "parse_mode": "HTML",
            "disable_web_page_preview": "false",
        },
    )
    return bool(resp.get("ok"))


# --------------------------------------------------------------------------- main

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
MAX_POSTS_PER_RUN = int(os.environ.get("MAX_POSTS_PER_RUN", "15"))
INITIAL_SEND = int(os.environ.get("INITIAL_SEND", "0"))
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
DRY_RUN_SAVE_STATE = os.environ.get("DRY_RUN_SAVE_STATE", "").strip().lower() in (
    "1",
    "true",
    "yes",
)


def get_me(session: requests.Session) -> dict:
    resp = tg_call(session, "getMe", {})
    return (resp.get("result") or {}) if resp.get("ok") else {}


def bind_mode() -> int:
    """Ждёт сообщение боту и сохраняет chat_id. Запуск: python bot.py --bind"""
    if not TOKEN:
        raise SystemExit("Задайте переменную окружения TELEGRAM_BOT_TOKEN")
    path = state_path()
    state = load_state(path)
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    username = get_me(session).get("username")
    if username:
        log(f"Откройте https://t.me/{username} и отправьте боту /start")
    else:
        log("Откройте бота в Telegram, нажмите Start и отправьте /start")

    deadline = time.time() + 180
    while time.time() < deadline:
        chat_id = handle_updates(session, state, state.get("chat_id") or CHAT_ID or None)
        if chat_id is not None:
            save_state(path, state)
            log(f"Готово: chat_id={chat_id} сохранён в {path}")
            return 0
        time.sleep(3)

    save_state(path, state)
    log("За 3 минуты сообщений не было — попробуйте ещё раз")
    return 1


def main() -> int:
    global CHAT_ID
    if not TOKEN and not DRY_RUN:
        raise SystemExit("Задайте переменную окружения TELEGRAM_BOT_TOKEN")

    path = state_path()
    state = load_state(path)
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    # chat_id: из переменной окружения, из state.json или привязка по /start.
    chat_id = CHAT_ID or state.get("chat_id")
    before = (state.get("last_update_id"), state.get("chat_id"))
    chat_id = handle_updates(session, state, chat_id)
    changed = (state.get("last_update_id"), state.get("chat_id")) != before

    if chat_id is None:
        if DRY_RUN:
            CHAT_ID = "dry-run"
        else:
            log("chat_id ещё не известен — напишите боту /start в Telegram.")
            log("Привязка сработает при следующем запуске; локально — "
                "py -3.12 bot.py --bind")
            if changed:
                save_state(path, state)
            return 0
    else:
        CHAT_ID = chat_id

    after = state.get("last_date_gmt")
    posts = fetch_posts(session, after)
    log(
        f"получено статей: {len(posts)}"
        + (f" (после {after} UTC)" if after else " (первый запуск)")
    )

    seen = set(state["seen_ids"])

    if not after:
        # Первый запуск: запоминаем всё, чтобы не заспамить канал старой лентой.
        fresh: list[dict] = []
        if posts:
            state["last_date_gmt"] = max(p["date_gmt"] for p in posts)
            state["seen_ids"].extend(p["id"] for p in posts)
            changed = True
            log(
                "первый запуск: состояние инициализировано, "
                f"старые статьи не отправляются (INITIAL_SEND={INITIAL_SEND})"
            )
        if INITIAL_SEND > 0:
            fresh = sorted(posts, key=lambda p: p["date_gmt"])[-INITIAL_SEND:]
    else:
        fresh = [p for p in posts if p["id"] not in seen]

    # Старые — первыми, чтобы в канале был хронологический порядок.
    fresh.sort(key=lambda p: p["date_gmt"])
    if len(fresh) > MAX_POSTS_PER_RUN:
        log(
            f"новых статей {len(fresh)}, отправлю {MAX_POSTS_PER_RUN} "
            "(остальные — при следующих запусках)"
        )
        fresh = fresh[:MAX_POSTS_PER_RUN]

    sent = 0
    for post in fresh:
        title = html.unescape(post.get("title", {}).get("rendered", ""))[:90]
        if send_post(session, post):
            sent += 1
            changed = True
            if post["id"] not in seen:
                state["seen_ids"].append(post["id"])
            seen.add(post["id"])
            state["last_date_gmt"] = max(
                state["last_date_gmt"] or "", post["date_gmt"]
            )
            log(f"{'готово (dry run)' if DRY_RUN else 'отправлено'}: {title}")
        else:
            log(f"НЕ отправлено (повторю в следующий раз): {title}")
        time.sleep(1.5)

    # Чистим дубли и держим только последние MAX_SEEN_IDS id.
    state["seen_ids"] = list(dict.fromkeys(state["seen_ids"]))[-MAX_SEEN_IDS:]

    # Суточный «пульс»: GitHub Actions отключает scheduled workflow после
    # 60 дней без активности в репозитории, а коммит раз в день это лечит.
    today = time.strftime("%Y-%m-%d")
    if state.get("heartbeat") != today:
        state["heartbeat"] = today
        changed = True

    if DRY_RUN and not DRY_RUN_SAVE_STATE:
        log("DRY RUN: состояние не сохраняю")
    elif changed:
        save_state(path, state)
        log(f"состояние сохранено: {path}")

    log(f"итого отправлено: {sent}, новых было: {len(fresh)}")
    return 0


if __name__ == "__main__":
    if "--bind" in sys.argv[1:]:
        sys.exit(bind_mode())
    sys.exit(main())
