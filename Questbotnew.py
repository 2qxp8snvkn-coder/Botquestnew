import requests
import time
import json
import random
import sys
import re
import base64
import traceback
import asyncio
from datetime import datetime, timezone
from typing import Optional, Callable, Dict, Any, List
import os
import threading
import aiohttp
import discord
from discord import app_commands
from config import BOT_TOKEN, PREFIX, EMBED_COLOUR, REQUIRED_STATUS_TEXT
from flask import Flask

BaseLayoutView = getattr(discord.ui, "LayoutView", discord.ui.View)

base = "https://discord.com/api/v9"
poll_iv = 45
hb_iv = 12
auto_yes = True
dbg = True

tasks_ok = [
    "WATCH_VIDEO",
    "PLAY_ON_DESKTOP",
    "STREAM_ON_DESKTOP",
    "PLAY_ACTIVITY",
    "WATCH_VIDEO_ON_MOBILE",
]

RPC_APP_ID = "1062502385025029521"

# hypesquad endpoint wants a context header, base64 of this json
CTX_PROPERTIES = base64.b64encode(json.dumps({"location": "User Settings"}).encode()).decode()


class cfg:
    poll = poll_iv
    hb = hb_iv
    auto = auto_yes
    d = dbg


# ---------------- persistence ----------------

class user_db:
    path = os.path.join("db", "data.json")
    lock = threading.Lock()

    @staticmethod
    def _ensure():
        os.makedirs(os.path.dirname(user_db.path), exist_ok=True)
        if not os.path.exists(user_db.path):
            with open(user_db.path, "w", encoding="utf-8") as f:
                json.dump({"users": []}, f, indent=2)

    @staticmethod
    def load() -> dict:
        with user_db.lock:
            user_db._ensure()
            try:
                with open(user_db.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict) or not isinstance(data.get("users"), list):
                    return {"users": []}
                return data
            except Exception:
                return {"users": []}

    @staticmethod
    def save(data: dict) -> None:
        with user_db.lock:
            user_db._ensure()
            tmp = f"{user_db.path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, user_db.path)

    @staticmethod
    def get(uid: int) -> Optional[dict]:
        data = user_db.load()
        suid = str(uid)
        for u in data.get("users", []):
            if str(u.get("userid")) == suid:
                return u
        return None

    @staticmethod
    def upsert(username: str, userid: int, usertoken: str) -> None:
        data = user_db.load()
        users = data.get("users", [])
        suid = str(userid)
        changed = False
        for u in users:
            if str(u.get("userid")) == suid:
                u["username"] = username
                u["userid"] = suid
                u["usertoken"] = usertoken
                changed = True
                break
        if not changed:
            users.append({"username": username, "userid": suid, "usertoken": usertoken})
        data["users"] = users
        user_db.save(data)

    @staticmethod
    def remove(userid: int) -> bool:
        data = user_db.load()
        users = data.get("users", [])
        suid = str(userid)
        new_users = [u for u in users if str(u.get("userid")) != suid]
        if len(new_users) == len(users):
            return False
        data["users"] = new_users
        user_db.save(data)
        return True

    # NOTE: db lives on disk; on Render free tier the filesystem is ephemeral
    # unless you attach a persistent disk mounted at ./db


# ---------------- build scrape ----------------

class scrape:
    fb = 504649
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
    _build: Optional[int] = None
    _lock = threading.Lock()

    @staticmethod
    def get_build() -> int:
        with scrape._lock:
            if scrape._build is not None:
                return scrape._build
            scrape._build = scrape.bn()
            return scrape._build

    @staticmethod
    def bn() -> int:
        try:
            print("fetching build from discord...")
            r = requests.get("https://discord.com/app", headers={"User-Agent": scrape.ua}, timeout=15)
            if r.status_code != 200:
                print(f"discord page {r.status_code}, using fallback")
                return scrape.fb
            scripts = re.findall(r'/assets/([a-f0-9]+)\.js', r.text)
            if not scripts:
                scripts_alt = re.findall(r'src="(/assets/[^"]+\.js)"', r.text)
                scripts = [s.split('/')[-1].replace('.js', '') for s in scripts_alt]
            if not scripts:
                return scrape.fb
            for h in scripts[-5:]:
                try:
                    ar = requests.get(f"https://discord.com/assets/{h}.js",
                                      headers={"User-Agent": scrape.ua}, timeout=15)
                    m = re.search(r'buildNumber["\s:]+["\s]*(\d{5,7})', ar.text)
                    if m:
                        n = int(m.group(1))
                        print(f"build ok: {n}")
                        return n
                except Exception:
                    continue
            return scrape.fb
        except Exception as e:
            print(f"build scrape err: {e}, fallback {scrape.fb}")
            return scrape.fb

    @staticmethod
    def sp(n: int) -> str:
        o = {
            "os": "Windows",
            "browser": "Discord Client",
            "release_channel": "stable",
            "client_version": "1.0.9175",
            "os_version": "10.0.26100",
            "os_arch": "x64",
            "app_arch": "x64",
            "system_locale": "en-US",
            "browser_user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "discord/1.0.9175 Chrome/128.0.6613.186 "
                "Electron/32.2.7 Safari/537.36"
            ),
            "browser_version": "32.2.7",
            "client_build_number": n,
            "native_build_number": 59498,
            "client_event_source": None,
        }
        return base64.b64encode(json.dumps(o).encode()).decode()


# ---------------- rest session ----------------

class sess:
    def __init__(self, tok: str, bn: int):
        self.t = tok
        self.s = requests.Session()
        self.rl_lock = threading.Lock()
        self.rl_until = 0.0
        self.min_gap = 0.85
        self.last_req = 0.0
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "discord/1.0.9175 Chrome/128.0.6613.186 "
            "Electron/32.2.7 Safari/537.36"
        )
        self.s.headers.update({
            "Authorization": tok,
            "Content-Type": "application/json",
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": ua,
            "X-Super-Properties": scrape.sp(bn),
            "X-Discord-Locale": "en-US",
            "X-Discord-Timezone": "America/New_York",
            "Origin": "https://discord.com",
            "Referer": "https://discord.com/channels/@me",
        })

    def _wait_slot(self):
        with self.rl_lock:
            now = time.time()
            wait_for_rl = max(0.0, self.rl_until - now)
            wait_for_gap = max(0.0, (self.last_req + self.min_gap) - now)
            w = max(wait_for_rl, wait_for_gap)
            if w > 0:
                time.sleep(w)
            self.last_req = time.time()

    def _mark_rate_limited(self, retry_after: float):
        with self.rl_lock:
            self.rl_until = max(self.rl_until, time.time() + max(0.0, retry_after))

    @staticmethod
    def _retry_after_from_resp(r: requests.Response) -> float:
        try:
            j = r.json()
            if isinstance(j, dict) and j.get("retry_after") is not None:
                return float(j.get("retry_after", 2))
        except Exception:
            pass
        hdr = r.headers.get("X-RateLimit-Reset-After")
        if hdr:
            try:
                return float(hdr)
            except Exception:
                pass
        ra = r.headers.get("Retry-After")
        if ra:
            try:
                return float(ra)
            except Exception:
                pass
        return 2.0

    def _req(self, method: str, path: str, pl: Optional[dict] = None, **k) -> requests.Response:
        u = f"{base}{path}"
        k.setdefault("timeout", 15)
        tries = 8
        r = None
        for at in range(1, tries + 1):
            self._wait_slot()
            if dbg:
                print(f"{method} {path} try {at}/{tries}")
            try:
                if method == "get":
                    r = self.s.get(u, **k)
                elif method == "delete":
                    r = self.s.delete(u, **k)
                else:
                    r = self.s.post(u, json=pl, **k)
            except requests.exceptions.RequestException as e:
                if at == tries:
                    raise
                w = min(30.0, (1.8 * at) + random.uniform(0.4, 1.3))
                print(f"network err ({e}), retry in {w:.1f}s")
                time.sleep(w)
                continue
            if dbg:
                print(f"  {r.status_code} {len(r.content)}b")
            if r.status_code != 429:
                if r.status_code >= 500 and at < tries:
                    w = min(30.0, (1.8 * at) + random.uniform(0.4, 1.3))
                    print(f"server {r.status_code}, retry in {w:.1f}s")
                    time.sleep(w)
                    continue
                return r
            ra = self._retry_after_from_resp(r)
            w = min(120.0, ra + random.uniform(1.0, 2.5))
            self._mark_rate_limited(w)
            print(f"rate limit {path}, retry in {w:.1f}s")
            if at == tries:
                return r
            time.sleep(w)
        return r

    def g(self, p: str, **k) -> requests.Response:
        return self._req("get", p, **k)

    def p(self, path: str, pl: Optional[dict] = None, **k) -> requests.Response:
        return self._req("post", path, pl=pl, **k)

    def d(self, path: str, **k) -> requests.Response:
        return self._req("delete", path, **k)

    def ok(self) -> bool:
        try:
            r = self.g("/users/@me")
            if r.status_code == 200:
                u = r.json()
                print(f"token ok: {u.get('username', '?')} id {u['id']}")
                return True
            print(f"bad token {r.status_code}")
            return False
        except Exception as e:
            print(f"connect err: {e}")
            return False

    def has_required_status(self, required_text: str) -> tuple[bool, str]:
        rt = (required_text or "").strip()
        if not rt:
            return True, ""
        try:
            r = self.g("/users/@me/settings")
            if r.status_code != 200:
                return False, f"status check failed ({r.status_code})"
            d = r.json() if r.content else {}
            cs = d.get("custom_status", {}) if isinstance(d, dict) else {}
            txt = str(cs.get("text", "")).strip() if isinstance(cs, dict) else ""
            if txt.lower() == rt.lower():
                return True, txt
            return False, txt
        except Exception:
            return False, ""


# ---------------- RPC (rich presence via gateway) ----------------

ACTIVITY_TYPES = {
    "playing": 0,
    "streaming": 1,
    "listening": 2,
    "watching": 3,
    "competing": 5,
}


class rpc_session:
    GW = "wss://gateway.discord.gg/?v=9&encoding=json"

    def __init__(self, tok: str, cfgd: dict):
        self.tok = tok
        self.cfg = cfgd
        self.stop_evt = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.status_msg = "starting"
        self.large_mp: Optional[str] = None
        self.small_mp: Optional[str] = None
        self.last_error: str = ""
        # computed ONCE here — survives reconnects, so the elapsed timer never resets
        now = time.time()
        self.ts_start: Optional[int] = None
        self.ts_end: Optional[int] = None
        start_off = cfgd.get("start_offset", 0) or 0
        end_off = cfgd.get("end_offset")
        self.ts_start = int(now - start_off)
        if end_off:
            self.ts_end = int(now - start_off + int(end_off))

    @staticmethod
    def to_mp_path(url: str) -> Optional[str]:
        u = (url or "").strip()
        if not u:
            return None
        # Discord CDN attachment -> mp:attachments/...
        for host in ("https://cdn.discordapp.com/", "http://cdn.discordapp.com/",
                     "https://media.discordapp.net/", "http://media.discordapp.net/"):
            if u.startswith(host):
                path = u[len(host):]
                if path.startswith("attachments/"):
                    return f"mp:{path}"
        # Already an mp: path
        if u.startswith("mp:attachments/"):
            return u
        # External images can work as "external/..." in some clients, but gateway user presence
        # is picky; keep safe fallback by returning None and letting caller warn.
        return None

    def _presence(self) -> dict:
        c = self.cfg
        act = {
            "name": c.get("title", "Discord"),
            "type": int(c.get("type_id", 0)),
            "application_id": RPC_APP_ID,
            "timestamps": {"start": self.ts_start},
        }
        if self.ts_end:
            act["timestamps"]["end"] = self.ts_end
        if c.get("details"):
            act["details"] = c["details"]
        if c.get("state"):
            act["state"] = c["state"]
        assets = {}
        if self.large_mp:
            assets["large_image"] = self.large_mp
            assets["large_text"] = c.get("large_text") or c.get("title", "")
        if self.small_mp:
            assets["small_image"] = self.small_mp
            assets["small_text"] = c.get("small_text") or c.get("state") or c.get("title", "")
        if assets:
            act["assets"] = assets
        btns = c.get("buttons") or []
        # Discord expects buttons as list[str] and metadata separately for some clients,
        # but for user gateway presence the common working shape is buttons + metadata.
        labels = []
        meta = []
        for b in btns[:2]:
            label = str(b.get("label", "")).strip()
            url = str(b.get("url", "")).strip()
            if label and url:
                labels.append(label[:32])
                meta.append({"label": label[:32], "url": url[:512]})
        if labels:
            act["buttons"] = labels
            act["metadata"] = {"button_urls": [m["url"] for m in meta]}
        # streaming type needs a url — always attach one so purple works
        if int(c.get("type_id", 0)) == 1:
            act["url"] = c.get("stream_url", "https://www.twitch.tv/discord")
        return {
            "since": int(time.time() * 1000),
            "activities": [act],
            "status": c.get("presence_status", "online"),
            "afk": False,
        }

    def start(self):
        large_url = self.cfg.get("large_url")
        small_url = self.cfg.get("small_url")
        if large_url:
            self.large_mp = self.to_mp_path(large_url)
            if not self.large_mp:
                print(f"rpc: large image not a Discord attachment URL, skipped: {large_url}")
        if small_url:
            self.small_mp = self.to_mp_path(small_url)
            if not self.small_mp:
                print(f"rpc: small image not a Discord attachment URL, skipped: {small_url}")
        self.thread = threading.Thread(target=self._run, daemon=True, name="rpc-gw")
        self.thread.start()

    def stop(self):
        self.stop_evt.set()
        self.status_msg = "stopping"

    def _run(self):
        while not self.stop_evt.is_set():
            try:
                asyncio.run(self._main())
            except Exception as e:
                self.last_error = str(e)
                self.status_msg = f"gateway err: {e}"
                print(f"rpc gateway err: {e}")
            if not self.stop_evt.is_set():
                self.stop_evt.wait(5)
        self.status_msg = "stopped"

    async def _main(self):
        seq = None
        session_id = None
        async with aiohttp.ClientSession() as http:
            ws = await http.ws_connect(self.GW, heartbeat=None, max_msg_size=0)
            try:
                hello_raw = await ws.receive(timeout=30)
                hello = json.loads(hello_raw.data)
                if hello.get("op") != 10:
                    raise RuntimeError(f"gateway hello op={hello.get('op')}")
                hb_ms = hello["d"]["heartbeat_interval"]
                last_hb_ack = time.time()

                identify = {
                    "op": 2,
                    "d": {
                        "token": self.tok,
                        "capabilities": 65,
                        "properties": {
                            "os": "Windows",
                            "browser": "Chrome",
                            "device": "desktop",
                            "system_locale": "en-US",
                            "browser_user_agent": (
                                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                "AppleWebKit/537.36 (KHTML, like Gecko) "
                                "Chrome/128.0.0.0 Safari/537.36"
                            ),
                            "browser_version": "128.0.0.0",
                            "os_version": "10",
                            "referrer": "",
                            "referring_domain": "",
                            "release_channel": "stable",
                            "client_build_number": scrape.get_build(),
                        },
                        "presence": self._presence(),
                        "compress": False,
                        "client_state": {"guild_versions": {}},
                    },
                }
                await ws.send_json(identify)
                self.status_msg = "connecting"

                async def hb_loop():
                    nonlocal last_hb_ack
                    while not self.stop_evt.is_set() and not ws.closed:
                        await ws.send_json({"op": 1, "d": seq})
                        await asyncio.sleep(hb_ms / 1000.0)
                        # if ack is too stale, force reconnect
                        if time.time() - last_hb_ack > (hb_ms / 1000.0) * 3:
                            raise RuntimeError("heartbeat ack timeout")

                hb_task = asyncio.create_task(hb_loop())
                try:
                    # send presence update again after identify to be extra sure
                    await asyncio.sleep(1.2)
                    await ws.send_json({"op": 3, "d": self._presence()})

                    while not self.stop_evt.is_set():
                        msg = await ws.receive(timeout=hb_ms / 1000.0 + 15)
                        if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                            raise RuntimeError("gateway closed")
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            d = json.loads(msg.data)
                        except Exception:
                            continue

                        if d.get("s") is not None:
                            seq = d.get("s")
                        op = d.get("op")
                        evt = d.get("t")

                        if op == 11:
                            last_hb_ack = time.time()
                        elif op == 1:
                            await ws.send_json({"op": 1, "d": seq})
                        elif op == 7:
                            raise RuntimeError("gateway requested reconnect")
                        elif op == 9:
                            # invalid session; reconnect cleanly
                            raise RuntimeError("invalid session")
                        elif op == 0:
                            if evt == "READY":
                                session_id = (d.get("d") or {}).get("session_id")
                                self.status_msg = "active"
                                # Push presence once more after READY (some accounts need this)
                                await ws.send_json({"op": 3, "d": self._presence()})
                            elif evt == "SESSIONS_REPLACE":
                                # session replaced/updated; refresh presence
                                await ws.send_json({"op": 3, "d": self._presence()})
                            elif evt == "RESUMED":
                                self.status_msg = "active"
                finally:
                    hb_task.cancel()
                    try:
                        await hb_task
                    except Exception:
                        pass
            finally:
                try:
                    await ws.close()
                except Exception:
                    pass


class rpc_manager:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions: dict[int, rpc_session] = {}

    def start(self, uid: int, tok: str, cfgd: dict) -> str:
        with self.lock:
            old = self.sessions.pop(uid, None)
        if old:
            old.stop()
        rs = rpc_session(tok, cfgd)
        with self.lock:
            self.sessions[uid] = rs
        rs.start()
        return "rpc started"

    def stop(self, uid: int) -> str:
        with self.lock:
            rs = self.sessions.pop(uid, None)
        if not rs:
            return "no rpc running for this account"
        rs.stop()
        return "rpc stopped"

    def status(self, uid: int) -> str:
        with self.lock:
            rs = self.sessions.get(uid)
        if not rs:
            return "rpc: off"
        extra = f" | err: {rs.last_error}" if rs.last_error and rs.status_msg.startswith("gateway err") else ""
        return f"rpc: {rs.status_msg}{extra}"

    def stop_all(self):
        with self.lock:
            for rs in self.sessions.values():
                rs.stop()
            self.sessions.clear()


rpc_mgr = rpc_manager()


# ---------------- quest parsing ----------------

class qp:
    @staticmethod
    def u(d, *ks):
        if d is None:
            return None
        for x in ks:
            if x in d:
                return d[x]
        return None

    @staticmethod
    def tc(q: dict):
        c = q.get("config", {})
        return qp.u(c, "taskConfig", "task_config", "taskConfigV2", "task_config_v2")

    @staticmethod
    def nm(q: dict) -> str:
        c = q.get("config", {})
        m = c.get("messages", {})
        n = qp.u(m, "questName", "quest_name")
        if n:
            return str(n).strip()
        g = qp.u(m, "gameTitle", "game_title")
        if g:
            return str(g).strip()
        an = ((c.get("application") or {}).get("name"))
        if an:
            return str(an)
        return f"quest#{q.get('id', '?')}"

    @staticmethod
    def exp(q: dict):
        c = q.get("config", {})
        return qp.u(c, "expiresAt", "expires_at")

    @staticmethod
    def us(q: dict) -> dict:
        x = qp.u(q, "userStatus", "user_status")
        return x if isinstance(x, dict) else {}

    @staticmethod
    def can(q: dict) -> bool:
        e = qp.exp(q)
        if e:
            try:
                dt = datetime.fromisoformat(str(e).replace("Z", "+00:00"))
                if dt <= datetime.now(timezone.utc):
                    return False
            except Exception:
                pass
        t = qp.tc(q)
        if not t or "tasks" not in t:
            return False
        ts = t.get("tasks") or {}
        return any(ts.get(x) is not None for x in tasks_ok)

    @staticmethod
    def in_(q: dict) -> bool:
        return bool(qp.u(qp.us(q), "enrolledAt", "enrolled_at"))

    @staticmethod
    def done(q: dict) -> bool:
        return bool(qp.u(qp.us(q), "completedAt", "completed_at"))

    @staticmethod
    def claimed(q: dict) -> bool:
        return bool(qp.u(qp.us(q), "claimedAt", "claimed_at"))

    @staticmethod
    def tt(q: dict):
        t = qp.tc(q)
        if not t or "tasks" not in t:
            return None
        ts = t.get("tasks") or {}
        for x in tasks_ok:
            if ts.get(x) is not None:
                return x
        return None

    @staticmethod
    def need(q: dict) -> int:
        t = qp.tc(q)
        k = qp.tt(q)
        if not t or not k:
            return 0
        return int((t.get("tasks") or {}).get(k, {}).get("target", 0) or 0)

    @staticmethod
    def got(q: dict) -> float:
        k = qp.tt(q)
        if not k:
            return 0.0
        pr = qp.us(q).get("progress", {}) or {}
        v = (pr.get(k, {}) or {}).get("value", 0)
        try:
            return float(v or 0)
        except Exception:
            return 0.0

    @staticmethod
    def en_at(q: dict):
        return qp.u(qp.us(q), "enrolledAt", "enrolled_at")


# ---------------- quest progress tracking ----------------

class quest_progress:
    def __init__(self, account_name: str, total_fetched: int, actionable: int, selected: List[dict]):
        self.account_name = account_name
        self.total_fetched = total_fetched
        self.actionable = actionable
        self.selected_total = len(selected)
        self.selected_names = [qp.nm(q) for q in selected]
        self.current_name: Optional[str] = None
        self.current_task: Optional[str] = None
        self.current_need: int = 0
        self.current_got: float = 0.0
        self.done_count = 0
        self.failed_count = 0
        self.skipped_count = 0
        self.events: List[str] = []
        self.per_quest: Dict[str, str] = {name: "pending" for name in self.selected_names}
        self.started_at = time.time()
        self.finished = False
        self.cancelled = False
        self.lock = threading.Lock()

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "account_name": self.account_name,
                "total_fetched": self.total_fetched,
                "actionable": self.actionable,
                "selected_total": self.selected_total,
                "selected_names": list(self.selected_names),
                "current_name": self.current_name,
                "current_task": self.current_task,
                "current_need": self.current_need,
                "current_got": self.current_got,
                "done_count": self.done_count,
                "failed_count": self.failed_count,
                "skipped_count": self.skipped_count,
                "events": list(self.events[-8:]),
                "per_quest": dict(self.per_quest),
                "started_at": self.started_at,
                "finished": self.finished,
                "cancelled": self.cancelled,
            }

    def log(self, msg: str):
        with self.lock:
            ts = datetime.now().strftime("%H:%M:%S")
            self.events.append(f"[{ts}] {msg}")
            if len(self.events) > 30:
                self.events = self.events[-30:]

    def set_current(self, name: str, task: str, need: int, got: float):
        with self.lock:
            self.current_name = name
            self.current_task = task
            self.current_need = need
            self.current_got = got
            self.per_quest[name] = "running"
        self.log(f"started: {name} ({task})")

    def update_progress(self, name: str, got: float, need: int):
        with self.lock:
            if self.current_name == name:
                self.current_got = got
                self.current_need = need
                self.per_quest[name] = f"running {int(got)}/{int(need)}s"

    def mark_done(self, name: str):
        with self.lock:
            self.done_count += 1
            self.per_quest[name] = "done"
            if self.current_name == name:
                self.current_got = self.current_need
        self.log(f"done: {name}")

    def mark_failed(self, name: str, reason: str = "failed"):
        with self.lock:
            self.failed_count += 1
            self.per_quest[name] = f"failed: {reason[:60]}"
        self.log(f"failed: {name} ({reason[:60]})")

    def mark_skipped(self, name: str, reason: str = "skipped"):
        with self.lock:
            self.skipped_count += 1
            self.per_quest[name] = f"skipped: {reason[:60]}"
        self.log(f"skipped: {name} ({reason[:60]})")

    def finish(self, cancelled: bool = False):
        with self.lock:
            self.finished = True
            self.cancelled = cancelled
            self.current_name = None
            self.current_task = None
        self.log("cancelled" if cancelled else "all selected quests processed")


def _progress_bar(got: float, need: float, width: int = 14) -> str:
    if need <= 0:
        return "[------------?-]"
    ratio = max(0.0, min(1.0, got / need))
    filled = int(round(ratio * width))
    return "[" + ("#" * filled) + ("-" * (width - filled)) + "]"


def build_quest_progress_embed(prog: quest_progress) -> discord.Embed:
    snap = prog.snapshot()
    doneish = snap["done_count"] + snap["failed_count"] + snap["skipped_count"]
    total = max(1, snap["selected_total"])
    pct = int((doneish / total) * 100)
    color = EMBED_COLOUR
    try:
        # allow hex int or discord.Color-like ints
        if isinstance(color, str):
            color = int(color.replace("#", ""), 16)
    except Exception:
        color = 0x5865F2

    title = "Quest Run Progress"
    if snap["finished"]:
        title = "Quest Run Finished" if not snap["cancelled"] else "Quest Run Cancelled"

    desc = (
        f"**Account:** `{snap['account_name']}`\n"
        f"**Total quests fetched:** `{snap['total_fetched']}`\n"
        f"**Actionable quests:** `{snap['actionable']}`\n"
        f"**Selected to run:** `{snap['selected_total']}`\n"
        f"**Completed:** `{snap['done_count']}`  |  **Failed:** `{snap['failed_count']}`  |  **Skipped:** `{snap['skipped_count']}`\n"
        f"**Overall:** `{doneish}/{snap['selected_total']}` ({pct}%)"
    )
    em = discord.Embed(title=title, description=desc, color=color, timestamp=datetime.now(timezone.utc))

    cur = snap["current_name"]
    if cur and not snap["finished"]:
        need = snap["current_need"] or 0
        got = snap["current_got"] or 0
        bar = _progress_bar(got, need)
        em.add_field(
            name="Currently Doing",
            value=(
                f"**{cur}**\n"
                f"Type: `{snap['current_task'] or 'unknown'}`\n"
                f"Progress: `{bar}` `{int(got)}/{int(need)}s`"
            ),
            inline=False,
        )
    elif snap["finished"]:
        em.add_field(name="Status", value="Run finished. You can pick more quests with `/quest`.", inline=False)

    # per-quest status (compact)
    lines = []
    for name in snap["selected_names"][:12]:
        st = snap["per_quest"].get(name, "pending")
        icon = "⏳"
        low = st.lower()
        if low == "done":
            icon = "✅"
        elif low.startswith("running"):
            icon = "⚙️"
        elif low.startswith("failed"):
            icon = "❌"
        elif low.startswith("skipped"):
            icon = "⏭️"
        elif low == "pending":
            icon = "🕒"
        lines.append(f"{icon} **{name[:60]}** — `{st}`")
    if len(snap["selected_names"]) > 12:
        lines.append(f"... and {len(snap['selected_names']) - 12} more")
    em.add_field(name="Quest Status", value="\n".join(lines) if lines else "No quests", inline=False)

    ev = snap["events"][-6:]
    if ev:
        em.add_field(name="Recent Activity", value="
```

text\n" + "\n".join(ev) + "\n

```", inline=False)
em.set_footer(text="Nexus Quest Runner | live progress")
    return em


# ---------------- quest runner ----------------

class run:
    def __init__(self, sx: sess):
        self.sx = sx
        self.did: set = set()

    def fq(self) -> list:
        try:
            r = self.sx.g("/quests/@me")
            if r.status_code == 200:
                d = r.json()
                if isinstance(d, dict):
                    qs = d.get("quests", [])
                    bl = qp.u(d, "quest_enrollment_blocked_until")
                    if bl:
                        print(f"enroll blocked until {bl}")
                    return qs
                if isinstance(d, list):
                    return d
                return []
            print(f"quest fetch {r.status_code}: {r.text[:200]}")
            return []
        except Exception as e:
            print(f"fetch quests: {e}")
            return []

    def en1(self, q: dict) -> bool:
        nm = qp.nm(q)
        qid = q["id"]
        for at in range(1, 4):
            try:
                r = self.sx.p(f"/quests/{qid}/enroll", {
                    "location": 11,
                    "is_targeted": False,
                    "metadata_raw": None,
                    "metadata_sealed": None,
                    "traffic_metadata_raw": q.get("traffic_metadata_raw"),
                    "traffic_metadata_sealed": q.get("traffic_metadata_sealed"),
                })
                if r.status_code == 429:
                    time.sleep(self.sx._retry_after_from_resp(r) + 1)
                    continue
                if r.status_code in (200, 201, 204):
                    print(f"enrolled: {nm}")
                    return True
                print(f"enroll fail {nm} {r.status_code}: {r.text[:200]}")
                return False
            except Exception as e:
                print(f"enroll err {nm}: {e}")
                return False
        return False

    def auto(self, qs: list) -> list:
        if not cfg.auto:
            return qs
        bad = [x for x in qs if not qp.in_(x) and not qp.done(x) and qp.can(x)]
        if not bad:
            return qs
        print(f"{len(bad)} not enrolled, auto-accept...")
        for x in bad:
            self.en1(x)
            time.sleep(1.5)
        return self.fq()

    def vid(self, q: dict, stop_flag: Optional[threading.Event] = None, prog: Optional[quest_progress] = None):
        nm = qp.nm(q)
        qid = q["id"]
        sn = qp.need(q)
        sd = qp.got(q)
        eat = qp.en_at(q)
        ets = datetime.fromisoformat(eat.replace("Z", "+00:00")).timestamp() if eat else time.time()
        print(f"video {nm} ({sd:.0f}/{sn}s)")
        if prog:
            prog.update_progress(nm, sd, sn)
        mf = 10
        sp = 9
        iv = 1
        while sd < sn:
            if stop_flag and stop_flag.is_set():
                if prog:
                    prog.log(f"stopped by user during {nm}")
                return False
            ma = (time.time() - ets) + mf
            df = ma - sd
            ts = sd + sp
            if df >= sp:
                try:
                    r = self.sx.p(f"/quests/{qid}/video-progress",
                                  {"timestamp": min(sn, ts + random.random())})
                    if r.status_code == 200:
                        b = r.json()
                        if b.get("completed_at"):
                            print(f"done: {nm}")
                            if prog:
                                prog.update_progress(nm, sn, sn)
                            return True
                        sd = min(sn, ts)
                        print(f"  [{nm}] {sd:.0f}/{sn}s")
                        if prog:
                            prog.update_progress(nm, sd, sn)
                    elif r.status_code == 429:
                        time.sleep(self.sx._retry_after_from_resp(r) + 1)
                        continue
                    else:
                        print(f"  video {r.status_code}: {r.text[:200]}")
                except Exception as e:
                    print(f"  err: {e}")
            if ts >= sn:
                break
            time.sleep(iv)
        try:
            self.sx.p(f"/quests/{qid}/video-progress", {"timestamp": sn})
        except Exception:
            pass
        print(f"done: {nm}")
        if prog:
            prog.update_progress(nm, sn, sn)
        return True

    def hb(self, q: dict, track_key: Optional[str] = None, stop_flag: Optional[threading.Event] = None, prog: Optional[quest_progress] = None):
        nm = qp.nm(q)
        qid = q["id"]
        tt = qp.tt(q)
        sn = qp.need(q)
        sd = qp.got(q)
        left = max(0, sn - sd)
        print(f"{tt} {nm} (~{left // 60} min left)")
        if prog:
            prog.update_progress(nm, sd, sn)
        pid = random.randint(1000, 30000)
        while sd < sn:
            if stop_flag and stop_flag.is_set():
                if prog:
                    prog.log(f"stopped by user during {nm}")
                return False
            try:
                r = self.sx.p(f"/quests/{qid}/heartbeat", {
                    "stream_key": f"call:0:{pid}",
                    "terminal": False,
                })
                if r.status_code == 200:
                    b = r.json()
                    pr = b.get("progress", {})
                    if pr and track_key and track_key in pr:
                        sd = float(pr[track_key].get("value", sd) or sd)
                    elif pr and tt in pr:
                        sd = float(pr[tt].get("value", sd) or sd)
                    print(f"  [{nm}] {sd:.0f}/{sn}s")
                    if prog:
                        prog.update_progress(nm, sd, sn)
                    if b.get("completed_at") or sd >= sn:
                        break
                elif r.status_code == 429:
                    time.sleep(self.sx._retry_after_from_resp(r) + 1)
                    continue
                else:
                    print(f"  hb {r.status_code}: {r.text[:200]}")
            except Exception as e:
                print(f"  hb err: {e}")
            time.sleep(cfg.hb)
        try:
            self.sx.p(f"/quests/{qid}/heartbeat", {"stream_key": f"call:0:{pid}", "terminal": True})
        except Exception:
            pass
        print(f"done: {nm}")
        if prog:
            prog.update_progress(nm, sn, sn)
        return True

    def one(self, q: dict, stop_flag: Optional[threading.Event] = None, prog: Optional[quest_progress] = None) -> str:
        qid = q.get("id")
        nm = qp.nm(q)
        tt = qp.tt(q)
        if not tt:
            print(f"{nm} unsupported task, skip")
            if prog:
                prog.mark_skipped(nm, "unsupported task")
            return "skipped"
        if qid in self.did:
            if prog:
                prog.mark_skipped(nm, "already processed")
            return "skipped"
        print(f"--- start {nm} ({tt}) ---")
        if prog:
            prog.set_current(nm, tt, qp.need(q), qp.got(q))
        ok = True
        try:
            if tt in ("WATCH_VIDEO", "WATCH_VIDEO_ON_MOBILE"):
                ok = self.vid(q, stop_flag=stop_flag, prog=prog)
            elif tt in ("PLAY_ON_DESKTOP", "STREAM_ON_DESKTOP"):
                ok = self.hb(q, stop_flag=stop_flag, prog=prog)
            elif tt == "PLAY_ACTIVITY":
                ok = self.hb(q, track_key="PLAY_ACTIVITY", stop_flag=stop_flag, prog=prog)
            else:
                if prog:
                    prog.mark_skipped(nm, f"unsupported {tt}")
                return "skipped"
        except Exception as e:
            if prog:
                prog.mark_failed(nm, str(e))
            return "failed"

        if stop_flag and stop_flag.is_set() and not ok:
            if prog:
                prog.mark_failed(nm, "stopped")
            return "stopped"

        self.did.add(qid)
        if prog:
            prog.mark_done(nm)
        return "done"

    def list_actionable(self, qs: list) -> list:
        return [x for x in qs
                if qp.in_(x) and not qp.done(x) and qp.can(x)
                and x.get("id") not in self.did]


class extras:
    HOUSES = {1: "Bravery", 2: "Brilliance", 3: "Balance"}

    @staticmethod
    def set_house(sx: sess, house_id: int) -> tuple[bool, str]:
        try:
            r = sx.p("/hypesquad/online", {"house_id": house_id},
                     headers={"X-Context-Properties": CTX_PROPERTIES})
            if r.status_code in (200, 201, 204):
                return True, f"joined **{extras.HOUSES[house_id]}**"
            # surface the real API error so failures are diagnosable
            try:
                msg = r.json().get("message", r.text[:150])
            except Exception:
                msg = r.text[:150]
            return False, f"API {r.status_code}: {msg}"
        except Exception as e:
            return False, f"err: {e}"

    @staticmethod
    def remove_house(sx: sess) -> tuple[bool, str]:
        try:
            r = sx.d("/hypesquad/online",
                     headers={"X-Context-Properties": CTX_PROPERTIES})
            if r.status_code in (200, 204):
                return True, "badge removed"
            try:
                msg = r.json().get("message", r.text[:150])
            except Exception:
                msg = r.text[:150]
            return False, f"API {r.status_code}: {msg}"
        except Exception as e:
            return False, f"err: {e}"

    @staticmethod
    def claim_completed(sx: sess, rn: run) -> tuple[list, list]:
        claimed, failed = [], []
        qs = rn.fq()
        for q in qs:
            if not qp.done(q):
                continue
            if qp.claimed(q):
                continue
            nm = qp.nm(q)
            qid = q["id"]
            ok = False
            err = ""
            for at in range(3):
                try:
                    r = sx.p(f"/quests/{qid}/claim-reward",
                             headers={"X-Context-Properties": CTX_PROPERTIES})
                    if r.status_code in (200, 201, 204):
                        claimed.append(nm)
                        print(f"claimed: {nm}")
                        ok = True
                        break
                    if r.status_code == 429:
                        time.sleep(sx._retry_after_from_resp(r) + 1)
                        continue
                    try:
                        err = r.json().get("message", r.text[:150])
                    except Exception:
                        err = r.text[:150]
                    break
                except Exception as e:
                    err = str(e)
            if not ok:
                failed.append(f"{nm} ({err or 'unknown'})")
                print(f"claim fail {nm}: {err}")
        return claimed, failed


class user_ctx:
    def __init__(self, name: str, tok: str, sx: sess, rn: run):
        self.name = name
        self.tok = tok
        self.sx = sx
        self.rn = rn
        self.running = False
        self.stop_flag = threading.Event()
        self.current_progress: Optional[quest_progress] = None


# ---------------- UI helpers ----------------

def _add_v2_container(view, title: str, body: str) -> None:
    Container = getattr(discord.ui, "Container", None)
    TextDisplay = getattr(discord.ui, "TextDisplay", None)
    Separator = getattr(discord.ui, "Separator", None)
    if not Container or not TextDisplay:
        return
    try:
        children = [TextDisplay(content=f"## {title}\n{body}")]
        if Separator:
            children.append(Separator())
        view.add_item(Container(*children))
    except Exception:
        return


def _add_v2_action_row(view, *items) -> None:
    ActionRow = getattr(discord.ui, "ActionRow", None)
    if not ActionRow:
        for item in items:
            view.add_item(item)
        return
    try:
        view.add_item(ActionRow(*items))
    except Exception:
        for item in items:
            view.add_item(item)


def _required_status_value() -> str:
    return (REQUIRED_STATUS_TEXT or "").strip()


def _required_status_hint() -> str:
    need = _required_status_value()
    if not need:
        return "status check: disabled"
    return f"required status text: `{need}`"


# ---------------- modals / views ----------------

class connect_modal(discord.ui.Modal, title="Connect Discord Token"):
    token = discord.ui.TextInput(
        label="User Token",
        placeholder="Paste your Discord user token",
        required=True,
        style=discord.TextStyle.paragraph,
        max_length=400,
    )

    def __init__(self, bot_ref: "quest_bot"):
        super().__init__()
        self.bot_ref = bot_ref

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        tok = str(self.token.value).strip()
        if not tok:
            await interaction.followup.send("empty token, try again", ephemeral=True)
            return
        try:
            bn = scrape.get_build()
            sx = sess(tok, bn)
            if not await asyncio.to_thread(sx.ok):
                await interaction.followup.send("bad token, connect failed", ephemeral=True)
                return
            me = await asyncio.to_thread(lambda: sx.g("/users/@me"))
            me_name, me_id = "unknown", interaction.user.id
            if me.status_code == 200:
                mj = me.json()
                me_name = mj.get("username", "unknown")
                try:
                    me_id = int(mj.get("id"))
                except (TypeError, ValueError):
                    pass
            status_ok, current_status = await asyncio.to_thread(sx.has_required_status, REQUIRED_STATUS_TEXT)
            if not status_ok and _required_status_value():
                await interaction.followup.send(
                    f"set custom status text to `{_required_status_value()}` first, then connect again\n"
                    f"current status: `{current_status or 'empty'}`",
                    ephemeral=True,
                )
                return
            self.bot_ref.user_sessions[me_id] = user_ctx(me_name, tok, sx, run(sx))
            await asyncio.to_thread(user_db.upsert, me_name, me_id, tok)
            view = BaseLayoutView(timeout=180)
            _add_v2_container(
                view, "Connection Confirmed",
                f"Logged in as **{me_name}**.\nCommands: `/quest` `/orbs` `/hypersquad` `/rpc` `/rpcstop` `/accounts` `/status` `/stopquest`",
            )
            await interaction.followup.send(view=view, ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"connect err: {e}", ephemeral=True)


class connect_button(discord.ui.Button):
    def __init__(self, bot_ref: "quest_bot"):
        super().__init__(label="Connect", style=discord.ButtonStyle.success)
        self.bot_ref = bot_ref

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(connect_modal(self.bot_ref))


class connect_view(BaseLayoutView):
    def __init__(self, bot_ref: "quest_bot", body: str = "Click **Connect**, then paste token."):
        super().__init__(timeout=300)
        self.bot_ref = bot_ref
        _add_v2_container(
            self, "Quest Connector",
            f"{body}\n{_required_status_hint()}\n"
            f"Multiple people can each connect their own account and use it at the same time.",
        )
        _add_v2_action_row(self, connect_button(bot_ref))


class quest_select(discord.ui.Select):
    def __init__(self, bot_ref: "quest_bot", uid: int, qs: list, stats: dict):
        self.bot_ref = bot_ref
        self.uid = uid
        self.q_by_id = {q.get("id"): q for q in qs}
        self.stats = stats
        options = []
        for q in qs[:25]:
            nm = qp.nm(q)[:100]
            tt = qp.tt(q) or "UNKNOWN"
            need = qp.need(q)
            got = int(qp.got(q))
            options.append(discord.SelectOption(
                label=nm,
                description=f"{tt} | {got}/{need}s"[:100],
                value=str(q.get("id")),
            ))
        super().__init__(
            placeholder="Select one or more quests",
            min_values=1,
            max_values=max(1, len(options)),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.uid:
            await interaction.response.send_message("this menu is not for you", ephemeral=True)
            return
        ctx = self.bot_ref.user_sessions.get(self.uid)
        if not ctx:
            await interaction.response.send_message("session expired. run /connect again", ephemeral=True)
            return
        if ctx.running:
            await interaction.response.send_message("quest run already in progress", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)

        chosen = [self.q_by_id[x] for x in dict.fromkeys(self.values) if x in self.q_by_id]
        if not chosen:
            await interaction.followup.send("no valid quests selected", ephemeral=True)
            return

        prog = quest_progress(
            account_name=ctx.name,
            total_fetched=self.stats.get("total", 0),
            actionable=self.stats.get("actionable", 0),
            selected=chosen,
        )
        ctx.running = True
        ctx.stop_flag = threading.Event()
        ctx.current_progress = prog

        # Send initial live progress embed
        msg = await interaction.followup.send(embed=build_quest_progress_embed(prog), ephemeral=True)
        loop = asyncio.get_running_loop()
        last_edit = 0.0
        edit_lock = asyncio.Lock()

        async def push_update(force: bool = False):
            nonlocal last_edit
            async with edit_lock:
                now = time.time()
                if not force and (now - last_edit) < 2.5:
                    return
                last_edit = now
                try:
                    await msg.edit(embed=build_quest_progress_embed(prog))
                except Exception:
                    pass

        def progress_hook(_event: str, _payload: dict):
            # Called from worker thread; schedule throttled update
            try:
                asyncio.run_coroutine_threadsafe(push_update(force=False), loop)
            except Exception:
                pass

        # Attach hook by wrapping progress methods lightly
        orig_log = prog.log
        orig_update = prog.update_progress
        orig_set_current = prog.set_current
        orig_done = prog.mark_done
        orig_fail = prog.mark_failed
        orig_skip = prog.mark_skipped
        orig_finish = prog.finish

        def wrap(fn, event_name):
            def inner(*a, **k):
                fn(*a, **k)
                progress_hook(event_name, {})
            return inner

        prog.log = wrap(orig_log, "log")
        prog.update_progress = wrap(orig_update, "update")
        prog.set_current = wrap(orig_set_current, "set_current")
        prog.mark_done = wrap(orig_done, "done")
        prog.mark_failed = wrap(orig_fail, "failed")
        prog.mark_skipped = wrap(orig_skip, "skipped")
        prog.finish = wrap(orig_finish, "finish")

        async def refresher():
            # periodic refresh so timer/progress feels alive even during long sleeps
            while not prog.finished:
                await asyncio.sleep(5)
                await push_update(force=True)

        refresher_task = asyncio.create_task(refresher())

        def _work():
            try:
                for q in chosen:
                    if ctx.stop_flag.is_set():
                        break
                    name = qp.nm(q)
                    # refresh quest state before running (helps stale progress)
                    try:
                        fresh = ctx.rn.fq()
                        fresh_map = {x.get("id"): x for x in fresh}
                        q = fresh_map.get(q.get("id"), q)
                    except Exception:
                        pass
                    if qp.done(q):
                        prog.mark_skipped(name, "already completed")
                        continue
                    if not qp.in_(q):
                        # try enroll once more
                        ok_en = ctx.rn.en1(q)
                        if ok_en:
                            try:
                                fresh = ctx.rn.fq()
                                q = {x.get("id"): x for x in fresh}.get(q.get("id"), q)
                            except Exception:
                                pass
                        if not qp.in_(q):
                            prog.mark_skipped(name, "not enrolled")
                            continue
                    ctx.rn.one(q, stop_flag=ctx.stop_flag, prog=prog)
                prog.finish(cancelled=ctx.stop_flag.is_set())
            except Exception as e:
                prog.log(f"runner error: {e}")
                prog.finish(cancelled=ctx.stop_flag.is_set())

        try:
            await asyncio.to_thread(_work)
            await push_update(force=True)
        except Exception as e:
            prog.log(f"fatal: {e}")
            prog.finish(cancelled=True)
            await push_update(force=True)
            await interaction.followup.send(f"quest run err: {e}", ephemeral=True)
        finally:
            refresher_task.cancel()
            try:
                await refresher_task
            except Exception:
                pass
            ctx.running = False
            ctx.stop_flag.clear()
            # keep ctx.current_progress for /status


class quest_view(BaseLayoutView):
    def __init__(self, bot_ref: "quest_bot", uid: int, qs: list, stats: dict):
        super().__init__(timeout=600)
        ctx = bot_ref.user_sessions.get(uid)
        owner = ctx.name if ctx else f"user{uid}"
        stats_text = (
            f"**Account:** `{owner}`\n"
            f"**Total quests fetched:** `{stats.get('total', 0)}`\n"
            f"**Completable quests:** `{stats.get('completable', 0)}`\n"
            f"**Actionable now:** `{stats.get('actionable', 0)}`\n"
            f"Select one or more quests below. A live progress embed will load after selection."
        )
        _add_v2_container(self, f"Quest Selector - {owner}", f"{stats_text}\n{_required_status_hint()}")
        _add_v2_action_row(self, quest_select(bot_ref, uid, qs, stats))


class house_select(discord.ui.Select):
    def __init__(self, bot_ref: "quest_bot", uid: int):
        self.bot_ref = bot_ref
        self.uid = uid
        opts = [
            discord.SelectOption(label="Bravery", value="1", description="HypeSquad Bravery"),
            discord.SelectOption(label="Brilliance", value="2", description="HypeSquad Brilliance"),
            discord.SelectOption(label="Balance", value="3", description="HypeSquad Balance"),
            discord.SelectOption(label="Remove badge", value="remove", description="Leave house"),
        ]
        super().__init__(placeholder="Choose a HypeSquad house", min_values=1, max_values=1, options=opts)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.uid:
            await interaction.response.send_message("this menu is not for you", ephemeral=True)
            return
        ctx = self.bot_ref.user_sessions.get(self.uid)
        if not ctx:
            await interaction.response.send_message("session expired. run /connect again", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if self.values[0] == "remove":
                ok, msg = await asyncio.to_thread(extras.remove_house, ctx.sx)
            else:
                ok, msg = await asyncio.to_thread(extras.set_house, ctx.sx, int(self.values[0]))
        except Exception as e:
            ok, msg = False, f"err: {e}"
        out = msg if ok else f"failed - {msg}"
        await interaction.followup.send(f"**{ctx.name}** - {out}", ephemeral=True)


# ---------------- RPC UI ----------------

class rpc_modal(discord.ui.Modal):
    def __init__(self, bot_ref: "quest_bot", uid: int, type_key: str):
        title = f"Set RPC - {type_key.capitalize()}"
        super().__init__(title=title[:45])
        self.bot_ref = bot_ref
        self.uid = uid
        self.type_key = type_key
        self.title_f = discord.ui.TextInput(
            label="Title (activity name)", placeholder="e.g. Visual Studio Code",
            required=True, max_length=128)
        self.details_f = discord.ui.TextInput(
            label="Details", placeholder="optional line under the title",
            required=False, max_length=128)
        self.state_f = discord.ui.TextInput(
            label="Status (state line)", placeholder="optional e.g. building project...",
            required=False, max_length=128)
        self.images_f = discord.ui.TextInput(
            label="Images: large URL | small URL",
            placeholder="Discord attachment URLs only (https://cdn.discordapp.com/attachments/...)",
            required=False, max_length=600)
        self.buttons_f = discord.ui.TextInput(
            label="Buttons: label1 | url1 ; label2 | url2",
            placeholder="Website | https://example.com ; Docs | https://docs.example.com",
            required=False, max_length=600)
        self.add_item(self.title_f)
        self.add_item(self.details_f)
        self.add_item(self.state_f)
        self.add_item(self.images_f)
        self.add_item(self.buttons_f)

    async def on_submit(self, interaction: discord.Interaction):
        # IMPORTANT: cannot defer then send_modal. We must respond with a view containing a button
        # that opens the extras modal.
        if interaction.user.id != self.uid:
            await interaction.response.send_message("this menu is not for you", ephemeral=True)
            return
        ctx = self.bot_ref.user_sessions.get(self.uid)
        if not ctx:
            await interaction.response.send_message("session expired. run /connect again", ephemeral=True)
            return

        large_url, small_url = None, None
        imgs = str(self.images_f.value).strip()
        if imgs:
            parts = [p.strip() for p in imgs.split("|")]
            if parts and parts[0]:
                large_url = parts[0]
            if len(parts) > 1 and parts[1]:
                small_url = parts[1]

        buttons = []
        bts = str(self.buttons_f.value).strip()
        if bts:
            for chunk in bts.split(";"):
                chunk = chunk.strip()
                if not chunk:
                    continue
                pp = [p.strip() for p in chunk.split("|", 1)]
                if len(pp) >= 2 and pp[0] and pp[1]:
                    buttons.append({"label": pp[0][:80], "url": pp[1][:512]})
        buttons = buttons[:2]

        base_data = {
            "type_key": self.type_key,
            "title": str(self.title_f.value).strip(),
            "details": str(self.details_f.value).strip() or None,
            "state": str(self.state_f.value).strip() or None,
            "large_url": large_url,
            "small_url": small_url,
            "buttons": buttons,
            "type_id": ACTIVITY_TYPES.get(self.type_key, 0),
            "presence_status": "online",
        }

        view = BaseLayoutView(timeout=300)
        _add_v2_container(
            view,
            "RPC Step 2 - Extras",
            f"**Type:** `{self.type_key}`\n**Title:** `{base_data['title']}`\n"
            f"Buttons: `{len(buttons)}` | Large image: `{'yes' if large_url else 'no'}` | Small image: `{'yes' if small_url else 'no'}`\n"
            "Click **Open Extras** to set purple/stream badge and timer, then RPC will start.",
        )
        _add_v2_action_row(view, rpc_open_extras_button(self.bot_ref, self.uid, base_data))
        await interaction.response.send_message(view=view, ephemeral=True)


class rpc_extra_modal(discord.ui.Modal, title="RPC Extras"):
    purple_f = discord.ui.TextInput(
        label="Purple/stream badge? yes/no",
        placeholder="yes or no",
        required=True,
        max_length=3,
        default="no",
    )
    timer_f = discord.ui.TextInput(
        label="Timer: start secs ago | end secs from now",
        placeholder="e.g. 0 | 3600  (blank end = no countdown)",
        required=False,
        max_length=40,
        default="0 |",
    )
    stream_url_f = discord.ui.TextInput(
        label="Stream URL (only matters for purple/streaming)",
        placeholder="https://www.twitch.tv/discord",
        required=False,
        max_length=200,
        default="https://www.twitch.tv/discord",
    )

    def __init__(self, bot_ref: "quest_bot", uid: int, base_data: dict):
        super().__init__()
        self.bot_ref = bot_ref
        self.uid = uid
        self.base_data = base_data

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.user.id != self.uid:
            await interaction.followup.send("this menu is not for you", ephemeral=True)
            return
        ctx = self.bot_ref.user_sessions.get(self.uid)
        if not ctx:
            await interaction.followup.send("session expired. run /connect again", ephemeral=True)
            return

        cfgd = dict(self.base_data)
        purple = str(self.purple_f.value).strip().lower() in ("y", "yes", "1", "true")
        # purple badge = streaming type; keep the chosen display type otherwise
        if purple:
            cfgd["type_id"] = 1
        else:
            cfgd["type_id"] = ACTIVITY_TYPES.get(cfgd.get("type_key", "playing"), 0)

        start_off, end_off = 0, None
        tf = str(self.timer_f.value).strip()
        if tf:
            parts = [p.strip() for p in tf.split("|")]
            if parts and parts[0]:
                try:
                    start_off = max(0, int(float(parts[0])))
                except ValueError:
                    pass
            if len(parts) > 1 and parts[1]:
                try:
                    end_off = max(1, int(float(parts[1])))
                except ValueError:
                    end_off = None

        cfgd["start_offset"] = start_off
        cfgd["end_offset"] = end_off
        stream_url = str(self.stream_url_f.value).strip() or "https://www.twitch.tv/discord"
        if stream_url.startswith(("http://", "https://")):
            cfgd["stream_url"] = stream_url

        try:
            msg = await asyncio.to_thread(rpc_mgr.start, self.uid, ctx.tok, cfgd)
            # quick status check after a moment
            await asyncio.sleep(1.5)
            st = await asyncio.to_thread(rpc_mgr.status, self.uid)
            t_desc = f"timer start=now-{start_off}s" + (f", end=+{end_off}s" if end_off else ", no end")
            warns = []
            if cfgd.get("large_url") and not rpc_session.to_mp_path(cfgd["large_url"]):
                warns.append("large image skipped (must be Discord CDN attachment URL)")
            if cfgd.get("small_url") and not rpc_session.to_mp_path(cfgd["small_url"]):
                warns.append("small image skipped (must be Discord CDN attachment URL)")
            warn_txt = ("\nWarnings:\n- " + "\n- ".join(warns)) if warns else ""
            await interaction.followup.send(
                f"**{ctx.name}** - {msg}\n"
                f"Type: **{cfgd.get('type_key', 'playing')}** | Purple badge: **{'yes' if purple else 'no'}** | {t_desc}\n"
                f"Buttons: **{len(cfgd.get('buttons') or [])}** | "
                f"Images: large={'yes' if rpc_session.to_mp_path(cfgd.get('large_url','')) else 'no'}, "
                f"small={'yes' if rpc_session.to_mp_path(cfgd.get('small_url','')) else 'no'}\n"
                f"Status: `{st}`{warn_txt}",
                ephemeral=True,
            )
        except Exception as e:
            await interaction.followup.send(f"rpc err: {e}", ephemeral=True)


class rpc_open_extras_button(discord.ui.Button):
    def __init__(self, bot_ref: "quest_bot", uid: int, base_data: dict):
        super().__init__(label="Open Extras & Start RPC", style=discord.ButtonStyle.primary)
        self.bot_ref = bot_ref
        self.uid = uid
        self.base_data = base_data

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.uid:
            await interaction.response.send_message("this menu is not for you", ephemeral=True)
            return
        ctx = self.bot_ref.user_sessions.get(self.uid)
        if not ctx:
            await interaction.response.send_message("session expired. run /connect again", ephemeral=True)
            return
        await interaction.response.send_modal(rpc_extra_modal(self.bot_ref, self.uid, self.base_data))


class rpc_select(discord.ui.Select):
    def __init__(self, bot_ref: "quest_bot", uid: int):
        self.bot_ref = bot_ref
        self.uid = uid
        opts = [
            discord.SelectOption(label="Playing", value="playing", description="type: Playing a game"),
            discord.SelectOption(label="Streaming", value="streaming", description="type: Streaming (purple)"),
            discord.SelectOption(label="Listening", value="listening", description="type: Listening to"),
            discord.SelectOption(label="Watching", value="watching", description="type: Watching"),
            discord.SelectOption(label="Competing", value="competing", description="type: Competing in"),
            discord.SelectOption(label="Stop RPC", value="stop", description="Clear rich presence"),
        ]
        super().__init__(placeholder="Choose RPC type or stop", min_values=1, max_values=1, options=opts)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.uid:
            await interaction.response.send_message("this menu is not for you", ephemeral=True)
            return
        ctx = self.bot_ref.user_sessions.get(self.uid)
        if not ctx:
            await interaction.response.send_message("session expired. run /connect again", ephemeral=True)
            return
        if self.values[0] == "stop":
            await interaction.response.defer(ephemeral=True, thinking=True)
            msg = await asyncio.to_thread(rpc_mgr.stop, self.uid)
            await interaction.followup.send(f"**{ctx.name}** - {msg}", ephemeral=True)
            return
        # step 1: main form
        await interaction.response.send_modal(rpc_modal(self.bot_ref, self.uid, self.values[0]))


# ---------------- bot ----------------

class quest_bot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.user_sessions: dict[int, user_ctx] = {}
        self._loaded = False

    async def setup_hook(self):
        await self.tree.sync()

    async def on_ready(self):
        if self._loaded:
            return
        self._loaded = True
        bn = scrape.get_build()
        print(f"logged in as {self.user} - loading saved accounts...")
        for u in user_db.load().get("users", []):
            try:
                uid = int(u["userid"])
            except (KeyError, ValueError, TypeError):
                continue
            if uid in self.user_sessions:
                continue
            tok = u.get("usertoken")
            name = u.get("username", f"user{uid}")
            if not tok:
                continue
            sx = sess(tok, bn)
            if sx.ok():
                self.user_sessions[uid] = user_ctx(name, tok, sx, run(sx))
                print(f"loaded account: {name}")
            else:
                print(f"skipped dead token: {name}")
        print(f"{len(self.user_sessions)} account(s) active")

    async def close(self):
        rpc_mgr.stop_all()
        await super().close()

    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.content.startswith(PREFIX):
            return
        rest = message.content[len(PREFIX):].strip()
        if not rest:
            return
        cmd = rest.split()[0].lower()
        if cmd == "connect":
            await message.channel.send(view=connect_view(bot))
        elif cmd == "quest":
            await handle_quest_message(message)
        elif cmd == "orbs":
            await handle_orbs_message(message)
        elif cmd == "hypersquad":
            await handle_hypersquad_message(message)
        elif cmd == "rpc":
            await handle_rpc_message(message)
        elif cmd == "rpcstop":
            await handle_rpcstop_message(message)
        elif cmd == "accounts":
            await handle_accounts_message(message)
        elif cmd == "status":
            await handle_status_message(message)
        elif cmd == "stopquest":
            await handle_stopquest_message(message)


bot = quest_bot()


# ---------------- accounts / status ----------------

def _accounts_text() -> str:
    if not bot.user_sessions:
        return "no accounts connected. use /connect"
    lines = ["## Connected Accounts", f"total: **{len(bot.user_sessions)}**\n"]
    for uid, ctx in bot.user_sessions.items():
        state = "busy" if ctx.running else "idle"
        rpc_state = " | rpc on" if uid in rpc_mgr.sessions else " | rpc off"
        lines.append(f"- **{ctx.name}** (`{ctx.sx.t[:8]}...`) - {state}{rpc_state}")
    return "\n".join(lines)


def _status_text(uid: int) -> str:
    ctx = bot.user_sessions.get(uid)
    if not ctx:
        return "not connected. run /connect first"
    lines = [
        f"## Status - {ctx.name}",
        f"- running: `{'yes' if ctx.running else 'no'}`",
        f"- {rpc_mgr.status(uid)}",
    ]
    p = ctx.current_progress
    if p:
        snap = p.snapshot()
        lines.append(f"- last/active quest run: `{snap['done_count']}/{snap['selected_total']}` done, failed `{snap['failed_count']}`, skipped `{snap['skipped_count']}`")
        if snap.get("current_name") and not snap.get("finished"):
            lines.append(f"- current: `{snap['current_name']}` ({snap.get('current_task')}) `{int(snap.get('current_got',0))}/{int(snap.get('current_need',0))}s`")
        lines.append(f"- finished: `{'yes' if snap.get('finished') else 'no'}`")
    return "\n".join(lines)


@bot.tree.command(name="accounts", description="List all connected accounts")
async def accounts_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    await interaction.followup.send(_accounts_text(), ephemeral=True)


@bot.tree.command(name="status", description="Show your account/rpc/quest status")
async def status_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    await interaction.followup.send(_status_text(interaction.user.id), ephemeral=True)


@bot.tree.command(name="stopquest", description="Stop your currently running quest job")
async def stopquest_cmd(interaction: discord.Interaction):
    ctx = bot.user_sessions.get(interaction.user.id)
    if not ctx:
        await interaction.response.send_message("not connected. run /connect first", ephemeral=True)
        return
    if not ctx.running:
        await interaction.response.send_message("no quest run in progress", ephemeral=True)
        return
    ctx.stop_flag.set()
    await interaction.response.send_message("stop requested. current quest will stop at the next safe check.", ephemeral=True)


async def handle_accounts_message(message: discord.Message):
    await message.channel.send(_accounts_text())


async def handle_status_message(message: discord.Message):
    await message.channel.send(_status_text(message.author.id))


async def handle_stopquest_message(message: discord.Message):
    ctx = bot.user_sessions.get(message.author.id)
    if not ctx:
        await message.channel.send(f"not connected. run `{PREFIX}connect` first")
        return
    if not ctx.running:
        await message.channel.send("no quest run in progress")
        return
    ctx.stop_flag.set()
    await message.channel.send("stop requested. current quest will stop at the next safe check.")


# ---------------- /connect ----------------

@bot.tree.command(name="connect", description="Connect your token via button modal")
async def connect_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(view=connect_view(bot), ephemeral=True)


# ---------------- /quest ----------------

async def _quest_result(uid: int) -> dict:
    ctx = bot.user_sessions.get(uid)
    if not ctx:
        return {"content": f"not connected. run /connect or `{PREFIX}connect` first", "view": None}
    if ctx.running:
        return {"content": "quest run already in progress. please wait", "view": None}
    status_ok, current_status = await asyncio.to_thread(ctx.sx.has_required_status, REQUIRED_STATUS_TEXT)
    if not status_ok:
        return {"content": (f"required custom status missing. set `{_required_status_value()}` first.\n"
                            f"current: `{current_status or 'empty'}`"), "view": None}
    qs = await asyncio.to_thread(ctx.rn.fq)
    if not qs:
        return {"content": "no quests available right now", "view": None}
    total = len(qs)
    avail = [x for x in qs if qp.can(x)]
    if not avail:
        return {"content": "quests found but none are completable right now", "view": None}
    qs = await asyncio.to_thread(ctx.rn.auto, qs)
    todo = await asyncio.to_thread(ctx.rn.list_actionable, qs)
    if not todo:
        return {"content": "no actionable quests right now (working/done/not eligible)", "view": None}
    stats = {
        "total": len(qs) if qs else total,
        "completable": len([x for x in qs if qp.can(x)]),
        "actionable": len(todo),
    }
    return {"content": None, "view": quest_view(bot, uid, todo, stats)}


@bot.tree.command(name="quest", description="Show available quests for YOUR account")
async def quest_cmd(interaction: discord.Interaction):
    ctx = bot.user_sessions.get(interaction.user.id)
    if not ctx:
        await interaction.response.send_message("not connected. run /connect first", ephemeral=True)
        return
    if ctx.running:
        await interaction.response.send_message("quest run already in progress", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        result = await _quest_result(interaction.user.id)
        if result["view"] is not None:
            await interaction.followup.send(view=result["view"], ephemeral=True)
        else:
            await interaction.followup.send(result["content"], ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"quest list err: {e}", ephemeral=True)


async def handle_quest_message(message: discord.Message):
    uid = message.author.id
    ctx = bot.user_sessions.get(uid)
    if not ctx:
        await message.channel.send(f"not connected. run `{PREFIX}connect` first")
        return
    placeholder = await message.channel.send("checking quests...")
    try:
        result = await _quest_result(uid)
        if result["view"] is not None:
            await placeholder.edit(content=None, view=result["view"])
        else:
            await placeholder.edit(content=result["content"])
    except Exception as e:
        await placeholder.edit(content=f"quest list err: {e}")


# ---------------- /orbs ----------------

def _claim_for_ctx(ctx: user_ctx) -> str:
    try:
        claimed, failed = extras.claim_completed(ctx.sx, ctx.rn)
    except Exception as e:
        return f"claim err: {e}"
    if not claimed and not failed:
        # tell the user why nothing was claimed
        try:
            qs = ctx.rn.fq()
            done_n = sum(1 for x in qs if qp.done(x))
            unclaimed_n = sum(1 for x in qs if qp.done(x) and not qp.claimed(x))
        except Exception:
            done_n = unclaimed_n = -1
        if done_n == 0:
            return "nothing to claim - no completed quests yet (finish a quest first)"
        if unclaimed_n == 0:
            return "nothing to claim - all completed quests are already claimed"
        return f"nothing claimed (done {done_n}, unclaimed {unclaimed_n} - see console for API errors)"
    out = []
    if claimed:
        out.append(f"claimed {len(claimed)}: " + ", ".join(claimed))
    if failed:
        out.append(f"failed {len(failed)}: " + ", ".join(failed))
    return "\n".join(out)


@bot.tree.command(name="orbs", description="Claim rewards (orbs) from completed quests - YOUR account")
async def orbs_cmd(interaction: discord.Interaction):
    ctx = bot.user_sessions.get(interaction.user.id)
    if not ctx:
        await interaction.response.send_message("not connected. run /connect first", ephemeral=True)
        return
    if ctx.running:
        await interaction.response.send_message("another job in progress", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        result = await asyncio.to_thread(_claim_for_ctx, ctx)
        await interaction.followup.send(f"**{ctx.name}** - {result}", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"orbs err: {e}", ephemeral=True)


async def handle_orbs_message(message: discord.Message):
    uid = message.author.id
    ctx = bot.user_sessions.get(uid)
    if not ctx:
        await message.channel.send(f"not connected. run `{PREFIX}connect` first")
        return
    placeholder = await message.channel.send("claiming rewards...")
    try:
        result = await asyncio.to_thread(_claim_for_ctx, ctx)
        await placeholder.edit(content=f"**{ctx.name}** - {result}")
    except Exception as e:
        await placeholder.edit(content=f"orbs err: {e}")


# ---------------- /hypersquad ----------------

@bot.tree.command(name="hypersquad", description="Join/switch/remove HypeSquad house - YOUR account")
async def hypersquad_cmd(interaction: discord.Interaction):
    if not bot.user_sessions.get(interaction.user.id):
        await interaction.response.send_message("not connected. run /connect first", ephemeral=True)
        return
    v = BaseLayoutView(timeout=300)
    _add_v2_container(v, "HypeSquad", "Pick a house (1=Bravery, 2=Brilliance, 3=Balance) or remove the badge.")
    _add_v2_action_row(v, house_select(bot, interaction.user.id))
    await interaction.response.send_message(view=v, ephemeral=True)


async def handle_hypersquad_message(message: discord.Message):
    uid = message.author.id
    ctx = bot.user_sessions.get(uid)
    if not ctx:
        await message.channel.send(f"not connected. run `{PREFIX}connect` first")
        return
    parts = message.content.split()
    if len(parts) < 2 or parts[1].lower() not in ("1", "2", "3", "remove"):
        await message.channel.send(f"usage: `{PREFIX}hypersquad 1|2|3|remove` (1=Bravery 2=Brilliance 3=Balance)")
        return
    arg = parts[1].lower()
    try:
        if arg == "remove":
            ok, msg = await asyncio.to_thread(extras.remove_house, ctx.sx)
        else:
            ok, msg = await asyncio.to_thread(extras.set_house, ctx.sx, int(arg))
    except Exception as e:
        ok, msg = False, f"err: {e}"
    await message.channel.send(f"**{ctx.name}** - {msg if ok else f'failed - {msg}'}")


# ---------------- /rpc ----------------

@bot.tree.command(name="rpc", description="Set rich presence on YOUR account (dropdown -> form -> extras)")
async def rpc_cmd(interaction: discord.Interaction):
    ctx = bot.user_sessions.get(interaction.user.id)
    if not ctx:
        await interaction.response.send_message("not connected. run /connect first", ephemeral=True)
        return
    v = BaseLayoutView(timeout=300)
    _add_v2_container(
        v, "Rich Presence",
        f"**Current:** `{rpc_mgr.status(interaction.user.id)}`\n"
        "Pick a presence type from the dropdown, then fill the form:\n"
        "title, details, state, large + small image URLs (Discord attachments only), "
        "up to 2 buttons with links - then the extras step (purple badge, timer).",
    )
    _add_v2_action_row(v, rpc_select(bot, interaction.user.id))
    await interaction.response.send_message(view=v, ephemeral=True)


@bot.tree.command(name="rpcstop", description="Stop rich presence on YOUR account")
async def rpcstop_cmd(interaction: discord.Interaction):
    ctx = bot.user_sessions.get(interaction.user.id)
    if not ctx:
        await interaction.response.send_message("not connected. run /connect first", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    msg = await asyncio.to_thread(rpc_mgr.stop, interaction.user.id)
    await interaction.followup.send(f"**{ctx.name}** - {msg}", ephemeral=True)


async def handle_rpc_message(message: discord.Message):
    uid = message.author.id
    if not bot.user_sessions.get(uid):
        await message.channel.send(f"not connected. run `{PREFIX}connect` first")
        return
    v = BaseLayoutView(timeout=300)
    _add_v2_container(v, "Rich Presence", f"**Current:** `{rpc_mgr.status(uid)}`\nPick a presence type from the dropdown below.")
    _add_v2_action_row(v, rpc_select(bot, uid))
    await message.channel.send(view=v)


async def handle_rpcstop_message(message: discord.Message):
    uid = message.author.id
    ctx = bot.user_sessions.get(uid)
    if not ctx:
        await message.channel.send(f"not connected. run `{PREFIX}connect` first")
        return
    msg = await asyncio.to_thread(rpc_mgr.stop, uid)
    await message.channel.send(f"**{ctx.name}** - {msg}")


# ---------------- flask (render web service) ----------------

flask_app = Flask(__name__)


@flask_app.get("/")
def home():
    n = len(bot.user_sessions)
    return {"status": "ok", "accounts": n, "rpc": len(rpc_mgr.sessions)}


@flask_app.get("/health")
def health():
    return "ok", 200


def run_flask():
    port = int(os.environ.get("PORT", "8080"))
    flask_app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)


# ---------------- main ----------------

def main():
    bt = BOT_TOKEN
    if not bt:
        print("set BOT_TOKEN in config.py and run again")
        sys.exit(1)
    # start flask first so render sees the port open immediately
    threading.Thread(target=run_flask, daemon=True, name="flask").start()
    print(f"bot starting... prefix={PREFIX}")
    print("commands: /connect /quest /orbs /hypersquad /rpc /rpcstop /accounts /status /stopquest")
    bot.run(bt)


if __name__ == "__main__":
    main()
```
