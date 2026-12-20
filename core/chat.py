import asyncio
import random
import re
import time
from urllib.parse import unquote

from curl_cffi import requests

from core import kick
from core import tl
from core import cookies_manager


def parse_channel(value):
    """Accepts https://kick.com/slug, kick.com/slug or just slug."""
    value = (value or "").strip().rstrip("/")
    if not value:
        return None
    m = re.search(r"kick\.com/([A-Za-z0-9_\-]+)", value)
    slug = m.group(1) if m else value
    return slug.lower()


def load_chat_settings():
    cfg = tl.get_config()
    sec = cfg["chat"] if "chat" in cfg else {}
    channel = parse_channel(sec.get("channel", ""))
    raw = sec.get("messages", "")
    messages = [m.strip() for m in raw.split("|") if m.strip()]
    try:
        lo = float(sec.get("min_minutes", "5"))
        hi = float(sec.get("max_minutes", "10"))
    except ValueError:
        lo, hi = 5.0, 10.0
    if lo <= 0:
        lo = 5.0
    if hi < lo:
        hi = lo
    return channel, messages, lo, hi


def get_channel_data(slug, cookies=None):
    """Returns (is_live, chatroom_id) from the public channel endpoint."""
    proxy = kick.get_proxy_or_none()
    try:
        s = requests.Session(impersonate="chrome124", proxies=proxy)
        if cookies:
            s.cookies.update(cookies)
        r = s.get(f"https://kick.com/api/v2/channels/{slug}",
                  headers=kick.DEFAULT_HEADERS, timeout=10)
        if r.status_code == 200:
            data = r.json()
            chatroom = (data.get("chatroom") or {}).get("id")
            return bool(data.get("livestream")), chatroom
    except Exception:
        pass
    return False, None


def send_message(chatroom_id, text, cookies):
    """Posts a chat message as the logged in user. Returns (ok, status, body)."""
    session_token = unquote(cookies.get("session_token", ""))
    if not session_token:
        return False, 0, "missing session_token"

    headers = kick.DEFAULT_HEADERS.copy()
    headers.update({
        "Authorization": f"Bearer {session_token}",
        "Content-Type": "application/json",
        "Referer": "https://kick.com/",
    })
    xsrf = cookies.get("XSRF-TOKEN")
    if xsrf:
        headers["X-XSRF-TOKEN"] = unquote(xsrf)

    payload = {
        "content": text,
        "type": "message",
        "message_ref": str(int(time.time() * 1000)),
    }
    proxy = kick.get_proxy_or_none()
    try:
        s = requests.Session(impersonate="chrome124", proxies=proxy)
        s.cookies.update(cookies)
        r = s.post(f"https://kick.com/api/v2/messages/send/{chatroom_id}",
                   headers=headers, json=payload, timeout=10)
        return 200 <= r.status_code < 300, r.status_code, r.text[:200]
    except Exception as e:
        return False, 0, str(e)


async def sleep_interruptible(seconds, should_stop):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if should_stop():
            return False
        await asyncio.sleep(min(2, max(0.1, end - time.monotonic())))
    return True


async def chat_loop(log=print, should_stop=lambda: False, poll_seconds=60):
    channel, messages, lo, hi = load_chat_settings()
    if not channel:
        log("Chat bot: set [chat] channel in config.ini (URL or name of the streamer).")
        return
    if not messages:
        log("Chat bot: set [chat] messages in config.ini (separate several with |).")
        return

    log(f"Chat bot: watching {channel}, a message every {lo:g} to {hi:g} minutes while live.")
    last = None
    next_send_at = None

    while not should_stop():
        cookies = cookies_manager.load_cookies("cookies.txt", silent=True)
        if not cookies:
            log("Chat bot: cookies.txt missing or empty, waiting.")
            if not await sleep_interruptible(poll_seconds, should_stop):
                return
            continue

        is_live, chatroom_id = await asyncio.to_thread(get_channel_data, channel, cookies)

        if not is_live or not chatroom_id:
            if next_send_at is not None:
                log(f"Chat bot: {channel} is offline, paused.")
            next_send_at = None
            if not await sleep_interruptible(poll_seconds, should_stop):
                return
            continue

        now = time.monotonic()
        if next_send_at is None:
            next_send_at = now + random.uniform(lo, hi) * 60
            log(f"Chat bot: {channel} is live, first message in {int((next_send_at - now) // 60)} min.")

        if now >= next_send_at:
            choices = [m for m in messages if m != last] or messages
            text = random.choice(choices)
            ok, status, body = await asyncio.to_thread(send_message, chatroom_id, text, cookies)
            if ok:
                log(f"Chat bot: sent '{text}'")
                last = text
                next_send_at = time.monotonic() + random.uniform(lo, hi) * 60
            else:
                log(f"Chat bot: send failed (HTTP {status}) {body}")
                # back off a bit, do not hammer the API
                next_send_at = time.monotonic() + 120

        if not await sleep_interruptible(min(poll_seconds, 30), should_stop):
            return
