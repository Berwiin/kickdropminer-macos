import asyncio
import json
import random
import re
import time
from collections import defaultdict, deque
from urllib.parse import unquote

from curl_cffi import requests, AsyncSession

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


def load_join_settings():
    """Settings for joining chat spam waves (LUL, KEKW, OMEGALUL ...)."""
    cfg = tl.get_config()
    sec = cfg["chat"] if "chat" in cfg else {}

    def num(key, default):
        try:
            return float(sec.get(key, default))
        except (TypeError, ValueError):
            return float(default)

    return {
        "enabled": str(sec.get("join_trends", "true")).strip().lower() in ("1", "true", "yes", "on"),
        "threshold": max(2, int(num("join_threshold", 4))),
        "window": max(5.0, num("join_window_seconds", 20)),
        "key_cooldown": max(10.0, num("join_cooldown_seconds", 120)),
        "global_cooldown": max(5.0, num("join_global_cooldown_seconds", 30)),
    }


PUSHER_URL = ("wss://ws-us2.pusher.com/app/32cbd69e4b950bf97679"
              "?protocol=7&client=js&version=8.4.0&flash=false")
EMOTE_RE = re.compile(r"\[emote:\d+:[^\]]+\]")


def trend_key(content):
    """Returns a normalized key when the message looks like a spammable emote or short word, else None."""
    text = (content or "").strip()
    if not text or len(text) > 60:
        return None
    if text[0] in "!/@" or "http" in text.lower() or "@" in text:
        return None
    tokens = text.split()
    if len(tokens) > 3:
        return None
    # emote only messages like [emote:37226:KEKW] or short plain words like LUL / OMEGALUL
    if all(EMOTE_RE.fullmatch(t) for t in tokens):
        return " ".join(tokens)
    if len(tokens) == 1 and len(text) <= 14 and text.isalnum():
        return text.lower() if not text.isdigit() else None
    return None


class TrendDetector:
    """Detects when several different users send the same thing within a short window."""

    def __init__(self, threshold, window, key_cooldown, global_cooldown):
        self.threshold = threshold
        self.window = window
        self.key_cooldown = key_cooldown
        self.global_cooldown = global_cooldown
        self.events = defaultdict(deque)   # key -> deque[(ts, sender, original)]
        self.key_last = {}
        self.global_last = -1e9

    def feed(self, content, sender, now=None):
        """Returns the text to send if a wave is detected, otherwise None."""
        now = time.monotonic() if now is None else now
        key = trend_key(content)
        if key is None:
            return None
        dq = self.events[key]
        dq.append((now, sender, content.strip()))
        while dq and now - dq[0][0] > self.window:
            dq.popleft()
        if len({e[1] for e in dq}) < self.threshold:
            return None
        if now - self.global_last < self.global_cooldown:
            return None
        if now - self.key_last.get(key, -1e9) < self.key_cooldown:
            return None
        return dq[-1][2]

    def mark_sent(self, content, now=None):
        now = time.monotonic() if now is None else now
        key = trend_key(content)
        self.global_last = now
        if key:
            self.key_last[key] = now
            self.events[key].clear()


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


async def listen_chat(chatroom_id, on_message, should_stop, log=print):
    """Reads live chat of a chatroom via Kick's Pusher websocket and calls on_message(content, sender)."""
    channel = f"chatrooms.{chatroom_id}.v2"
    while not should_stop():
        try:
            proxy = kick.get_proxy_or_none()
            async with AsyncSession(proxies=proxy, impersonate="chrome124") as session:
                ws = await session.ws_connect(
                    PUSHER_URL,
                    headers={"Origin": "https://kick.com", "User-Agent": kick.USER_AGENT})
                await ws.send_json({"event": "pusher:subscribe",
                                    "data": {"auth": "", "channel": channel}})
                while not should_stop():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    except asyncio.TimeoutError:
                        continue
                    if isinstance(raw, tuple):
                        raw = raw[0]
                    if isinstance(raw, (bytes, bytearray)):
                        raw = raw.decode("utf-8", "ignore")
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    event = msg.get("event", "")
                    if event == "pusher:ping":
                        await ws.send_json({"event": "pusher:pong", "data": {}})
                    elif event.endswith("ChatMessageEvent"):
                        data = msg.get("data")
                        if isinstance(data, str):
                            data = json.loads(data)
                        sender = (data.get("sender") or {})
                        await on_message(data.get("content", ""),
                                         sender.get("id") or sender.get("username"))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log(f"Chat bot: chat connection problem ({str(e)[:60]}), reconnecting.")
        await asyncio.sleep(5)


async def sleep_interruptible(seconds, should_stop):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if should_stop():
            return False
        await asyncio.sleep(min(2, max(0.1, end - time.monotonic())))
    return True


async def chat_loop(log=print, should_stop=lambda: False, poll_seconds=60):
    channel, messages, lo, hi = load_chat_settings()
    join = load_join_settings()
    if not channel:
        log("Chat bot: set [chat] channel in config.ini (URL or name of the streamer).")
        return
    if not messages and not join["enabled"]:
        log("Chat bot: set [chat] messages in config.ini (separate several with |).")
        return

    if messages:
        log(f"Chat bot: watching {channel}, a message every {lo:g} to {hi:g} minutes while live.")
    if join["enabled"]:
        log(f"Chat bot: joins chat waves ({join['threshold']} different users within {join['window']:g}s).")

    state = {"last": None, "next_send_at": None, "listener": None, "chatroom": None}
    detector = TrendDetector(join["threshold"], join["window"],
                             join["key_cooldown"], join["global_cooldown"])
    send_lock = asyncio.Lock()

    async def on_message(content, sender):
        if not join["enabled"] or state["chatroom"] is None:
            return
        text = detector.feed(content, sender)
        if text is None:
            return
        # reserve right away so parallel messages do not trigger twice
        detector.mark_sent(text)
        await asyncio.sleep(random.uniform(1.0, 4.0))
        if should_stop():
            return
        cookies = cookies_manager.load_cookies("cookies.txt", silent=True)
        if not cookies:
            return
        async with send_lock:
            ok, status, body = await asyncio.to_thread(send_message, state["chatroom"], text, cookies)
        if ok:
            log(f"Chat bot: joined the wave with '{text}'")
            if state["next_send_at"] is not None:
                # do not follow a wave with a scheduled message right away
                state["next_send_at"] = max(state["next_send_at"], time.monotonic() + 60)
        else:
            log(f"Chat bot: wave message failed (HTTP {status}) {body}")

    def stop_listener():
        t = state["listener"]
        if t and not t.done():
            t.cancel()
        state["listener"] = None
        state["chatroom"] = None

    try:
        while not should_stop():
            cookies = cookies_manager.load_cookies("cookies.txt", silent=True)
            if not cookies:
                log("Chat bot: cookies.txt missing or empty, waiting.")
                if not await sleep_interruptible(poll_seconds, should_stop):
                    return
                continue

            is_live, chatroom_id = await asyncio.to_thread(get_channel_data, channel, cookies)

            if not is_live or not chatroom_id:
                if state["next_send_at"] is not None or state["listener"] is not None:
                    log(f"Chat bot: {channel} is offline, paused.")
                state["next_send_at"] = None
                stop_listener()
                if not await sleep_interruptible(poll_seconds, should_stop):
                    return
                continue

            now = time.monotonic()
            state["chatroom"] = chatroom_id
            if join["enabled"] and (state["listener"] is None or state["listener"].done()):
                state["listener"] = asyncio.create_task(
                    listen_chat(chatroom_id, on_message, should_stop, log))

            if state["next_send_at"] is None:
                state["next_send_at"] = now + random.uniform(lo, hi) * 60
                if messages:
                    log(f"Chat bot: {channel} is live, first message in "
                        f"{int((state['next_send_at'] - now) // 60)} min.")
                else:
                    log(f"Chat bot: {channel} is live.")

            if messages and now >= state["next_send_at"]:
                choices = [m for m in messages if m != state["last"]] or messages
                text = random.choice(choices)
                async with send_lock:
                    ok, status, body = await asyncio.to_thread(send_message, chatroom_id, text, cookies)
                if ok:
                    log(f"Chat bot: sent '{text}'")
                    state["last"] = text
                    state["next_send_at"] = time.monotonic() + random.uniform(lo, hi) * 60
                else:
                    log(f"Chat bot: send failed (HTTP {status}) {body}")
                    # back off a bit, do not hammer the API
                    state["next_send_at"] = time.monotonic() + 120

            if not await sleep_interruptible(min(poll_seconds, 30), should_stop):
                return
    finally:
        stop_listener()
