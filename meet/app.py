# -*- coding: utf-8 -*-
"""Scriba Meet — своя видеосвязь в браузере с записью и расшифровкой.

Рядом работает LiveKit (медиасервер). Дашборд Scriba создаёт ссылку на созвон (ключ MEET_TOKEN), гость открывает
<адрес>/<код>, вводит имя — и он в звонке. Ничего устанавливать не нужно. Ключи LiveKit наружу не уходят.

Запись — только звук. Невидимый наблюдатель подписан на микрофон каждого участника: раскладывает голос по времени
в свою дорожку и отмечает, кто когда говорит. Комната опустела → дорожки сводятся в один m4a → звук и разметка
уходят в Scriba (ключ MEET_INGEST_TOKEN): там расшифровка, разбор и Telegram.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import sqlite3
import subprocess
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
import numpy as np
from aiohttp import web
from livekit import api, rtc

log = logging.getLogger("meet")

LK_URL = os.environ.get("LIVEKIT_URL") or f"http://127.0.0.1:{os.environ.get('LIVEKIT_PORT', '7880')}"
LK_WS = LK_URL.replace("http", "ws", 1)
LK_KEY = os.environ["LIVEKIT_API_KEY"]
LK_SECRET = os.environ["LIVEKIT_API_SECRET"]
# Внешний адрес звонилки (https://meet.example.com): из него ссылки для гостей и адрес сигнала LiveKit (wss://…/rtc)
PUBLIC_BASE = os.environ.get("MEET_PUBLIC_URL", "http://localhost:8791").rstrip("/")
PUBLIC_WS = re.sub(r"^http", "ws", PUBLIC_BASE)
BRAND = os.environ.get("MEET_BRAND", "").strip() or "Видеосвязь"
# Запись звука и расшифровка включены всегда; выключить для всей службы – MEET_RECORD=0,
# на один разговор – кнопка «Не записывать» у ведущего.
RECORD = os.environ.get("MEET_RECORD", "1") == "1"
PANEL_TOKEN = os.environ["MEET_TOKEN"]
TRANSCRIBER = os.environ.get("SCRIBA_URL", "http://127.0.0.1:8770").rstrip("/")
INGEST_TOKEN = os.environ.get("MEET_INGEST_TOKEN", "")
OUT = Path(os.environ.get("OUT_DIR", "/out"))
DATA = Path(os.environ.get("DATA_DIR", "/data"))
STATIC = Path(__file__).resolve().parent / "static"
KEEP_DAYS = int(os.environ.get("MEET_KEEP_DAYS", "120"))
OBSERVER = "rec-observer"
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Europe/Moscow"))
SR = 16000  # частота записи: ровно то, что нужно для расшифровки
LK_JS = "livekit-client-2.22.3.umd.js"
CODE_RE = re.compile(r"[A-Za-z0-9-]{3,40}")


# ------------------------------------------------------------------ база
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DATA / "meet.db", timeout=10)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS rooms(
            code TEXT PRIMARY KEY, lead TEXT, title TEXT, client TEXT,
            created_by TEXT, created_at REAL, expires_at REAL);
        CREATE TABLE IF NOT EXISTS calls(
            id TEXT PRIMARY KEY, code TEXT, egress_id TEXT, status TEXT,
            started_at REAL, ended_at REAL, file TEXT, duration REAL, size INTEGER,
            participants TEXT DEFAULT '[]', speakers TEXT DEFAULT '[]',
            ingest_id TEXT, result TEXT, error TEXT, updated_at REAL);
        CREATE INDEX IF NOT EXISTS calls_code ON calls(code);
        CREATE INDEX IF NOT EXISTS calls_egress ON calls(egress_id);
        """)
        if "discard" not in {r["name"] for r in con.execute("PRAGMA table_info(calls)")}:
            con.execute("ALTER TABLE calls ADD COLUMN discard INTEGER DEFAULT 0")
        if "no_rec" not in {r["name"] for r in con.execute("PRAGMA table_info(rooms)")}:
            con.execute("ALTER TABLE rooms ADD COLUMN no_rec INTEGER DEFAULT 0")


def room_row(code: str):
    with db() as con:
        return con.execute("SELECT * FROM rooms WHERE code=?", (code,)).fetchone()


def call_update(cid: str, **kw) -> None:
    kw["updated_at"] = time.time()
    cols = ", ".join(f"{k}=?" for k in kw)
    with db() as con:
        con.execute(f"UPDATE calls SET {cols} WHERE id=?", (*kw.values(), cid))


# ------------------------------------------------------------------ подписи
def _sig(text: str) -> str:
    raw = hmac.new(PANEL_TOKEN.encode(), text.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw[:18]).decode().rstrip("=")


def video_url(cid: str, hours: int = 12) -> str:
    exp = int(time.time()) + hours * 3600
    return f"{PUBLIC_BASE}/m/v/{cid}.mp4?e={exp}&s={_sig(f'{cid}:{exp}')}"


def host_sig(code: str) -> str:
    return _sig(f"host:{code}")


def links(code: str) -> dict:
    return {"code": code, "guest": f"{PUBLIC_BASE}/{code}", "host": f"{PUBLIC_BASE}/{code}?h={host_sig(code)}"}


def _panel_ok(request: web.Request) -> bool:
    got = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    return bool(got) and hmac.compare_digest(got, PANEL_TOKEN)


def panel_only(handler):
    async def wrap(request: web.Request):
        if not _panel_ok(request):
            return web.json_response({"error": "forbidden"}, status=403)
        return await handler(request)
    return wrap


# ------------------------------------------------------------------ наблюдатель
class Observer:
    """Невидимый участник: кто в комнате и кто когда говорит (секунды эпохи)."""

    def __init__(self, cid: str, code: str):
        self.cid, self.code = cid, code
        self.room = rtc.Room()
        self.names: dict[str, str] = {}
        self.open: dict[str, float] = {}
        self.intervals: list[dict] = []
        self.task: asyncio.Task | None = None
        self.stop_evt = asyncio.Event()
        self.live: set[str] = set()
        self.joined_once = False
        self.empty_since = time.time()
        self.t0: float | None = None  # момент первого звука: от него считаются дорожки и разметка
        self.dir = OUT / code / cid
        self.dir.mkdir(parents=True, exist_ok=True)
        self.heard = 0  # сколько секунд голоса набралось — пустой «прогрев» не шлём

    def _name(self, p) -> str:
        return (p.name or p.identity or "").strip()

    def _seen(self, p) -> None:
        if p.identity == OBSERVER or p.identity.startswith("EG_"):
            return
        n = self._name(p)
        if n:
            self.names[p.identity] = n
        self.live.add(p.identity)
        self.joined_once = True

    def _left(self, p) -> None:
        self.live.discard(p.identity)
        self._close(p.identity, time.time())
        if not self.live:
            self.empty_since = time.time()

    def _published(self, pub, p) -> None:
        # только микрофон: звук демонстрации экрана не голос участника
        if pub.kind == rtc.TrackKind.KIND_AUDIO and pub.source == rtc.TrackSource.SOURCE_MICROPHONE:
            pub.set_subscribed(True)

    def _subscribed(self, track, pub, p) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            asyncio.create_task(self._vad(track, p))

    async def _vad(self, track, p) -> None:
        """Голос участника: пишем в его дорожку и по громкости отмечаем, кто когда говорит.

        События «активный говорящий» от LiveKit приходят не всегда (бывает ноль событий за звонок),
        а своя дорожка у каждого —
        значит, и перебивания разводятся честно.
        """
        stream = rtc.AudioStream(track, sample_rate=SR, num_channels=1, frame_size_ms=20)
        speaking, start, last = False, 0.0, 0.0
        floor = 120.0
        out = open(self.dir / f"{track.sid}.raw", "ab")
        pos = 0  # сколько отсчётов уже в дорожке
        try:
            async for ev in stream:
                raw = bytes(ev.frame.data)
                n = len(raw) // 2
                now = time.time()
                if self.t0 is None:
                    self.t0 = now - n / SR
                at = int((now - self.t0) * SR) - n  # где этот кусок должен лежать на общей шкале
                if at - pos > SR // 5:  # микрофон молчал (выключен) — заполняем тишиной
                    out.write(b"\0\0" * (at - pos))
                    pos = at
                out.write(raw)
                pos += n
                pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
                rms = float(np.sqrt(np.mean(pcm * pcm))) if pcm.size else 0.0
                if rms < floor * 1.5:
                    floor = 0.995 * floor + 0.005 * max(rms, 30.0)
                if rms > max(250.0, floor * 3):
                    if not speaking:
                        speaking, start = True, now
                    last = now
                elif speaking and now - last > 0.6:
                    speaking = False
                    if last - start > 0.3:
                        self.heard += last - start
                        self.intervals.append({"start": start, "end": last,
                                               "name": self.names.get(p.identity, p.identity)})
        except Exception:
            log.exception("запись голоса %s", p.identity)
        finally:
            out.close()
            if speaking and last - start > 0.3:
                self.heard += last - start
                self.intervals.append({"start": start, "end": last,
                                       "name": self.names.get(p.identity, p.identity)})
            await stream.aclose()

    async def _idle_watch(self) -> None:
        """Наблюдатель — тоже участник: пока он сидит, LiveKit комнату не закроет."""
        while not self.stop_evt.is_set():
            await asyncio.sleep(5)
            if self.live:
                continue
            idle = time.time() - self.empty_since
            if idle > (45 if self.joined_once else 300):
                log.info("комната %s пуста %d с — заканчиваю запись", self.code, idle)
                self.stop_evt.set()

    def _close(self, ident: str, now: float) -> None:
        start = self.open.pop(ident, None)
        if start is not None and now - start > 0.2:
            self.intervals.append({"start": start, "end": now,
                                   "name": self.names.get(ident, ident)})

    async def run(self) -> None:
        token = (api.AccessToken(LK_KEY, LK_SECRET).with_identity(OBSERVER)
                 .with_name("Запись").with_grants(api.VideoGrants(
                     room_join=True, room=self.code, hidden=True,
                     can_publish=False, can_subscribe=True, can_publish_data=False))
                 .to_jwt())
        self.room.on("participant_connected", self._seen)
        self.room.on("participant_disconnected", self._left)
        self.room.on("participant_name_changed", lambda p, *_: self._seen(p))
        self.room.on("track_published", self._published)
        self.room.on("track_subscribed", self._subscribed)
        try:
            await self.room.connect(LK_WS, token, rtc.RoomOptions(auto_subscribe=False))
            for p in self.room.remote_participants.values():
                self._seen(p)
                for pub in p.track_publications.values():
                    self._published(pub, p)
            await self._idle_watch()
            await self.room.disconnect()
            await asyncio.sleep(0.5)
        except Exception:
            log.exception("наблюдатель %s упал", self.code)
        finally:
            now = time.time()
            for ident in list(self.open):
                self._close(ident, now)
            self.flush()
            try:
                await self.room.disconnect()
            except Exception:
                pass
            if OBSERVERS.get(self.code) is self:
                OBSERVERS.pop(self.code, None)
            asyncio.create_task(finalize(self.cid, self.t0, self.heard))

    def flush(self) -> None:
        call_update(self.cid, participants=json.dumps(sorted(set(self.names.values())),
                                                      ensure_ascii=False),
                    speakers=json.dumps(self.intervals, ensure_ascii=False))

    def stop(self) -> None:
        self.stop_evt.set()


OBSERVERS: dict[str, Observer] = {}
ROOM_LOCKS: dict[str, asyncio.Lock] = {}


def lkapi() -> api.LiveKitAPI:
    return api.LiveKitAPI(LK_URL, LK_KEY, LK_SECRET)


def no_rec(code: str) -> bool:
    r = room_row(code)
    return bool(r and r["no_rec"])


async def start_recording(code: str) -> None:
    if not RECORD or no_rec(code):
        return
    """Запускаем наблюдателя: он и пишет звук, и размечает говорящих. Один на комнату."""
    lock = ROOM_LOCKS.setdefault(code, asyncio.Lock())
    async with lock:
        if code in OBSERVERS:
            return
        cid = dt.datetime.now(TZ).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
        with db() as con:
            con.execute("INSERT INTO calls(id, code, status, started_at, updated_at) VALUES(?,?,?,?,?)",
                        (cid, code, "recording", time.time(), time.time()))
        obs = Observer(cid, code)
        OBSERVERS[code] = obs
        obs.task = asyncio.create_task(obs.run())
        log.info("запись звука %s → %s", code, cid)


async def stop_recording(code: str) -> None:
    obs = OBSERVERS.get(code)
    if obs:
        obs.stop()


async def drop_recording(code: str) -> None:
    """«Не записывать»: запись останавливается, уже записанное удаляется, расшифровки нет.
    Отказ – только на этот разговор: при room_finished флаг снимается."""
    with db() as con:
        con.execute("UPDATE rooms SET no_rec=1 WHERE code=?", (code,))
        con.execute("UPDATE calls SET discard=1 WHERE code=? AND status='recording'", (code,))
    await stop_recording(code)


# ------------------------------------------------------------------ после звонка
async def finalize(cid: str, t0: float | None, heard: float) -> None:
    """Звонок закончился: сводим дорожки участников в один m4a и отдаём транскрибатору."""
    with db() as con:
        row = con.execute("SELECT * FROM calls WHERE id=?", (cid,)).fetchone()
    if not row:
        return
    seen = json.loads(row["participants"] or "[]")
    folder = OUT / row["code"] / cid
    if row["discard"]:  # нажали «Не записывать» – дорожки удаляем, в расшифровку ничего не уходит
        for f in folder.glob("*") if folder.exists() else []:
            f.unlink(missing_ok=True)
        call_update(cid, status="empty", file=None, size=None, ended_at=time.time())
        return
    raws = sorted(folder.glob("*.raw")) if folder.exists() else []
    raws = [r for r in raws if r.stat().st_size > SR]  # меньше полсекунды звука — не дорожка
    if not seen or not raws or t0 is None or heard < 1.0:
        # Экран входа прогрел комнату, а разговора так и не было — это не созвон.
        for r in folder.glob("*") if folder.exists() else []:
            r.unlink(missing_ok=True)
        call_update(cid, status="empty", ended_at=time.time())
        return
    rel = f"{row['code']}/{cid}.m4a"
    try:
        await asyncio.to_thread(mix, raws, OUT / rel)
    except Exception as ex:
        log.exception("сведение звука %s", cid)
        call_update(cid, status="failed", ended_at=time.time(), error=f"звук не свёлся: {ex}"[:500])
        return
    duration = max(r.stat().st_size for r in raws) / 2 / SR
    call_update(cid, status="processing", ended_at=t0 + duration, duration=duration,
                size=(OUT / rel).stat().st_size, file=rel, started_at=t0)
    for r in raws:
        r.unlink(missing_ok=True)
    try:
        folder.rmdir()
    except OSError:
        pass
    try:
        await asyncio.to_thread(send_to_transcriber, cid, t0)
    except Exception as ex:
        log.exception("транскрибатор не принял %s", cid)
        call_update(cid, status="ingest_failed", error=str(ex)[:500])


def mix(raws: list[Path], dest: Path) -> None:
    """Дорожки (16 кГц, моно, s16le, общая шкала времени) → один m4a. Громкость не делим: говорят по очереди."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    for r in raws:
        cmd += ["-f", "s16le", "-ar", str(SR), "-ac", "1", "-i", str(r)]
    if len(raws) > 1:
        cmd += ["-filter_complex", f"amix=inputs={len(raws)}:duration=longest:normalize=0"]
    cmd += ["-c:a", "aac", "-b:a", "48k", str(dest)]
    subprocess.run(cmd, check=True)


def send_to_transcriber(cid: str, started: float) -> None:
    with db() as con:
        row = con.execute("SELECT * FROM calls WHERE id=?", (cid,)).fetchone()
        room = con.execute("SELECT * FROM rooms WHERE code=?", (row["code"],)).fetchone()
    m4a = OUT / row["file"]  # сводный звук созвона, хранится KEEP_DAYS — для повтора
    intervals = [{"start": round(max(0.0, x["start"] - started), 2),
                  "end": round(max(0.0, x["end"] - started), 2), "name": x["name"]}
                 for x in json.loads(row["speakers"] or "[]")]
    participants = json.loads(row["participants"] or "[]")
    meeting = {"provider": "meet", "participants": participants, "roster_complete": bool(participants),
               "ended": dt.datetime.fromtimestamp(row["ended_at"] or time.time(), TZ).strftime("%Y%m%d_%H%M%S"),
               "started": dt.datetime.fromtimestamp(started, TZ).strftime("%Y-%m-%d %H:%M"),
               "title": (room["title"] if room else "") or "",
               "selftest": bool(room and room["created_by"] == "selftest")}
    if not INGEST_TOKEN:
        raise RuntimeError("нет INGEST_TOKEN")
    import requests
    with open(m4a, "rb") as fh:
        r = requests.post(f"{TRANSCRIBER}/api/meet/ingest",
                          headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
                          files={"audio": (m4a.name, fh, "audio/mp4")},
                          data={"meeting": json.dumps(meeting, ensure_ascii=False),
                                "speakers": json.dumps({"intervals": intervals}, ensure_ascii=False),
                                "external_id": cid},
                          timeout=600)
    r.raise_for_status()
    got = r.json()
    call_update(cid, status="transcribing", ingest_id=got.get("id", ""))


async def poll_transcriber(app: web.Application) -> None:
    """Отмечаем, что карточка готова; без ожидающих созвонов не ходим никуда. Telegram шлёт сама Scriba."""
    while True:
        await asyncio.sleep(60)
        try:
            with db() as con:
                rows = con.execute("SELECT id, ingest_id, ended_at FROM calls WHERE status='transcribing'").fetchall()
            for r in rows:
                async with app["http"].get(f"{TRANSCRIBER}/api/meet/ingest/{r['ingest_id']}",
                                           headers={"Authorization": f"Bearer {INGEST_TOKEN}"},
                                           timeout=aiohttp.ClientTimeout(total=30)) as resp:
                    code = resp.status
                    got = await resp.json() if code == 200 else {}
                if code == 404:  # карточки и записи в транскрибаторе нет — спрашивать дальше бессмысленно
                    call_update(r["id"], status="transcribe_failed", error="транскрибатор не знает эту запись")
                    continue
                if code != 200:
                    if time.time() - (r["ended_at"] or 0) > 6 * 3600:
                        call_update(r["id"], status="transcribe_failed", error=f"транскрибатор отвечает {code} 6 часов")
                    continue
                st = got.get("status")
                if st == "done":
                    item = got.get("item") or {}
                    # весь итог: краткое и подробное саммари, задачи, расшифровка
                    call_update(r["id"], status="done", result=json.dumps(
                        {k: item.get(k) for k in ("id", "title", "summary", "summary_long", "tasks", "transcript")},
                        ensure_ascii=False))
                elif st == "failed":
                    call_update(r["id"], status="transcribe_failed", error=got.get("error", "")[:500])
                elif time.time() - (r["ended_at"] or 0) > 6 * 3600:
                    call_update(r["id"], status="transcribe_failed", error="транскрибатор не ответил за 6 часов")
        except Exception:
            log.exception("опрос транскрибатора")


async def housekeeping(app: web.Application) -> None:
    """Раз в сутки: записи старше MEET_KEEP_DAYS удаляем."""
    while True:
        try:
            edge = time.time() - KEEP_DAYS * 86400
            with db() as con:
                old = con.execute("SELECT id, file FROM calls WHERE ended_at < ? AND file IS NOT NULL", (edge,)).fetchall()
            for r in old:
                (OUT / r["file"]).unlink(missing_ok=True)
                call_update(r["id"], file=None)
        except Exception:
            log.exception("уборка")
        await asyncio.sleep(86400)


# ------------------------------------------------------------------ вебхук LiveKit
async def hook(request: web.Request):
    body = await request.text()
    try:
        ev = request.app["webhook"].receive(body, request.headers.get("Authorization", ""))
    except Exception:
        return web.Response(status=401)
    code = ev.room.name if ev.HasField("room") else (
        ev.egress_info.room_name if ev.HasField("egress_info") else "")
    kind = ev.event
    if kind == "participant_joined":
        p = ev.participant
        if p.identity != OBSERVER and not p.identity.startswith("EG_") and room_row(code):
            asyncio.create_task(start_recording(code))
    elif kind == "room_finished":
        with db() as con:  # отказ от записи – только на этот разговор
            con.execute("UPDATE rooms SET no_rec=0 WHERE code=?", (code,))
        asyncio.create_task(stop_recording(code))
    return web.Response(text="ok")


# ------------------------------------------------------------------ API дашборда
@panel_only
async def api_room_create(request: web.Request):
    """Новая ссылка на созвон. code — постоянная комната (например, «planerka»): если есть — та же."""
    body = await request.json()
    fixed = str(body.get("code") or "").strip().lower()
    days = min(int(body.get("days") or 14), 3650)
    if fixed:
        if not CODE_RE.fullmatch(fixed):
            return web.json_response({"error": "код: латиница, цифры, дефис"}, status=400)
        if room_row(fixed):
            with db() as con:
                con.execute("UPDATE rooms SET expires_at=MAX(expires_at, ?) WHERE code=?",
                            (time.time() + days * 86400, fixed))
            return web.json_response(links(fixed))
    code = fixed or secrets.token_urlsafe(9).replace("-", "x").replace("_", "y")
    with db() as con:
        con.execute("INSERT INTO rooms(code, lead, title, client, created_by, created_at, expires_at) VALUES(?,?,?,?,?,?,?)",
                    (code, "", str(body.get("title") or "")[:200], str(body.get("client") or "")[:120],
                     str(body.get("by") or "")[:120], time.time(), time.time() + days * 86400))
    return web.json_response(links(code))


@panel_only
async def api_room_get(request: web.Request):
    r = room_row(request.match_info["code"])
    if not r:
        return web.json_response({"error": "nope"}, status=404)
    return web.json_response({**dict(r), "expired": r["expires_at"] < time.time(), **links(r["code"])})


@panel_only
async def api_rooms(request: web.Request):
    """Последние ссылки для дашборда: какие живы и что было в последнем созвоне."""
    with db() as con:
        rows = con.execute("SELECT * FROM rooms WHERE created_by != 'selftest' ORDER BY created_at DESC LIMIT 20").fetchall()
        out = []
        for r in rows:
            last = con.execute("SELECT status, started_at, duration FROM calls WHERE code=? AND status != 'empty' "
                               "ORDER BY started_at DESC LIMIT 1", (r["code"],)).fetchone()
            out.append({**dict(r), **links(r["code"]), "expired": r["expires_at"] < time.time(),
                        "last": dict(last) if last else None})
    return web.json_response({"rooms": out})


@panel_only
async def api_calls(request: web.Request):
    with db() as con:
        rows = con.execute("SELECT * FROM calls WHERE status != 'empty' ORDER BY started_at DESC LIMIT 50").fetchall()
    out = []
    for r in rows:
        res = json.loads(r["result"] or "{}") if r["result"] else {}
        out.append({**{k: r[k] for k in ("id", "code", "status", "error", "started_at", "duration", "participants", "ingest_id")},
                    "summary": res.get("summary") or "", "summary_long": res.get("summary_long") or {},
                    "tasks": res.get("tasks") or [], "transcript": res.get("transcript") or "",
                    "audio": video_url(r["id"]) if r["file"] and (r["size"] or 0) > 0 else ""})
    return web.json_response({"calls": out})


@panel_only
async def api_retry(request: web.Request):
    cid = request.match_info["id"]
    with db() as con:
        row = con.execute("SELECT * FROM calls WHERE id=?", (cid,)).fetchone()
    if not row or row["status"] not in ("ingest_failed", "transcribe_failed"):
        return web.json_response({"error": "нечего повторять"}, status=400)
    try:
        await asyncio.to_thread(send_to_transcriber, cid, row["started_at"])
    except Exception as ex:
        call_update(cid, status="ingest_failed", error=str(ex)[:500])
        return web.json_response({"error": str(ex)[:200]}, status=502)
    return web.json_response({"ok": True})


# ------------------------------------------------------------------ комната (страница гостя)
def _host_ok(code: str, h: str) -> bool:
    return bool(h) and hmac.compare_digest(h, host_sig(code))


async def room_page(request: web.Request):
    code = request.match_info["code"]
    r = room_row(code)
    gone = not r or r["expires_at"] < time.time()
    h = request.query.get("h", "")
    state = {"code": code, "gone": bool(gone), "team": _host_ok(code, h), "h": h, "record": RECORD,
             "brand": BRAND,
             "title": "" if gone else (r["title"] or "")}
    page = (STATIC / "room.html").read_text(encoding="utf-8")
    page = page.replace("__BRAND__", html.escape(BRAND)).replace("__STATE__", json.dumps(state, ensure_ascii=False).replace("</", "<\\/"))
    return web.Response(text=page,
                        content_type="text/html",
                        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow",
                                 "Permissions-Policy": "camera=(self), microphone=(self), display-capture=(self)"})


async def api_warm(request: web.Request):
    """Экран входа открыт: создаём комнату и сразу сажаем наблюдателя — первые слова не теряются."""
    body = await request.json()
    code = str(body.get("code") or "")
    r = room_row(code)
    if not r or r["expires_at"] < time.time():
        return web.json_response({"error": "ссылка устарела"}, status=404)
    try:
        async with lkapi() as lk:
            await lk.room.create_room(api.CreateRoomRequest(name=code, empty_timeout=300, departure_timeout=60))
    except Exception as ex:
        log.warning("комната %s не создалась: %s", code, ex)
        return web.json_response({"ok": False})
    asyncio.create_task(start_recording(code))
    return web.json_response({"ok": True})


async def api_join(request: web.Request):
    body = await request.json()
    code = str(body.get("code") or "")
    r = room_row(code)
    if not r or r["expires_at"] < time.time():
        return web.json_response({"error": "ссылка устарела"}, status=404)
    team = _host_ok(code, str(body.get("h") or ""))
    name = str(body.get("name") or "").strip()[:60] or "Гость"
    role = "team" if team else "guest"
    ident = f"{role}-x{secrets.token_hex(4)}"
    token = (api.AccessToken(LK_KEY, LK_SECRET).with_identity(ident).with_name(name)
             .with_attributes({"role": role}).with_ttl(dt.timedelta(hours=6))
             .with_grants(api.VideoGrants(room_join=True, room=code, can_publish=True,
                                          can_subscribe=True, can_publish_data=True))
             .to_jwt())
    # Зашли по IP или по sslip.io (домен у гостя не открывается) — сигнал идёт на тот же адрес, иначе страница упрётся в DNS.
    host = request.host.split(":")[0]
    ok = re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host) or re.fullmatch(r"meet\.\d{1,3}(-\d{1,3}){3}\.sslip\.io", host)
    url = f"wss://{host}" if ok else PUBLIC_WS
    return web.json_response({"token": token, "url": url, "identity": ident, "team": team,
                              "record": RECORD, "no_rec": no_rec(code)})


async def api_rec(request: web.Request):
    """Кнопки «Не записывать» / «Включить запись» в звонке – только у ведущего (ссылка с подписью h)."""
    body = await request.json()
    code = str(body.get("code") or "")
    if not room_row(code):
        return web.json_response({"error": "комната не найдена"}, status=404)
    if not _host_ok(code, str(body.get("h") or "")):
        return web.json_response({"error": "запись выключает только ведущий"}, status=403)
    if body.get("on"):
        with db() as con:
            con.execute("UPDATE rooms SET no_rec=0 WHERE code=?", (code,))
        await start_recording(code)
    else:
        await drop_recording(code)
    log.info("запись %s: %s", code, "включена" if body.get("on") else "отключена, записанное удаляется")
    return web.json_response({"ok": True, "no_rec": no_rec(code)})


async def api_quality(request: web.Request):
    """Страница сообщает, когда у кого-то портится связь — в журнал, чтобы разбирать жалобы по фактам."""
    try:
        b = await request.json()
    except Exception:
        return web.Response(status=400)
    code = str(b.get("code") or "")[:40]
    if room_row(code) and b.get("q") == "media":
        log.info("устройства %s: «%s» микрофон=%s камера=%s | %s", code, str(b.get("me") or "")[:60],
                 str(b.get("audio") or "ok")[:40], str(b.get("video") or "ok")[:40], str(b.get("ua") or "")[:180])
    elif room_row(code) and b.get("q") == "stat":
        log.info("качество %s: %s: ↓%s (мин. %s к/с) ↑%s (мин. %s к/с) упор %s, %s, потери приёма %s%%", code,
                 str(b.get("me") or "")[:60], str(b.get("rx") or "-")[:24], b.get("rxmin") or "-", str(b.get("tx") or "-")[:24],
                 b.get("txmin") or "-", str(b.get("lim") or "-")[:12], str(b.get("proto") or "?")[:4], b.get("loss"))
    elif room_row(code) and b.get("q") == "down":
        log.info("связь %s: %s принимает «%s» слоем ниже → %s (потери %s%%, рывков %s, выброшено кадров %s%%)", code,
                 str(b.get("me") or "")[:60], str(b.get("who") or "")[:60], {0: "360p", 1: "720p"}.get(b.get("layer"), "?"),
                 b.get("loss"), b.get("frz"), b.get("drop"))
    elif room_row(code) and b.get("q") == "joinerr":
        # «Войти» не дошло до LiveKit – попытка, ошибка, браузер
        log.warning("вход %s: «%s» не подключился (попытка %s): %s | %s | %s", code, str(b.get("me") or "")[:60], b.get("n"),
                    str(b.get("err") or "")[:200], str(b.get("url") or "")[:80], str(b.get("ua") or "")[:180])
    elif room_row(code) and b.get("q") == "tcp":
        log.info("связь %s: у «%s» медиа идёт по TCP, UDP не прошёл (rtt %s мс, потери %s%%) — задержка и подвисания, видео не выше 720p", code,
                 str(b.get("me") or "")[:60], b.get("rtt"), b.get("loss"))
    elif room_row(code) and b.get("q") == "cpu":
        log.info("связь %s: у «%s» не успевает процессор — камера на 720p (слал %sp, %s к/с)", code,
                 str(b.get("me") or "")[:60], b.get("sentH"), b.get("fps"))
    elif room_row(code):
        log.info("связь %s: %s видит у «%s» %s (rtt %s мс, потери %s%%, джиттер %s мс, шлёт %sp %s к/с, упор %s)", code,
                 str(b.get("me") or "")[:60], str(b.get("who") or "")[:60], str(b.get("q") or "")[:12],
                 b.get("rtt"), b.get("loss"), b.get("jitter"), b.get("sentH"), b.get("fps"), str(b.get("lim") or "")[:12])
    return web.Response(status=204)


async def lk_js(request: web.Request):
    return web.FileResponse(STATIC / LK_JS, headers={"Cache-Control": "public, max-age=31536000, immutable",
                                                     "Content-Type": "application/javascript; charset=utf-8"})


async def index(request: web.Request):
    page = (STATIC / "index.html").read_text(encoding="utf-8").replace("__BRAND__", html.escape(BRAND))
    return web.Response(text=page, content_type="text/html",
                        headers={"X-Robots-Tag": "noindex, nofollow"})


# ------------------------------------------------------------------ видео
async def video(request: web.Request):
    cid = request.match_info["id"]
    try:
        exp = int(request.query.get("e", "0"))
    except ValueError:
        exp = 0
    if exp < time.time() or not hmac.compare_digest(request.query.get("s", ""), _sig(f"{cid}:{exp}")):
        return web.Response(status=403, text="Ссылка на видео устарела")
    with db() as con:
        row = con.execute("SELECT file FROM calls WHERE id=?", (cid,)).fetchone()
    if not row or not row["file"] or not (OUT / row["file"]).exists():
        return web.Response(status=404, text=f"Записи нет: она хранится {KEEP_DAYS} дней")
    ext = Path(row["file"]).suffix or ".m4a"
    ctype = {".m4a": "audio/mp4", ".mp4": "video/mp4"}.get(ext, "application/octet-stream")
    return web.FileResponse(OUT / row["file"], headers={"Cache-Control": "private, max-age=3600", "Content-Type": ctype,
                                                        "Content-Disposition": f'inline; filename="{cid}{ext}"'})


async def health(request: web.Request):
    with db() as con:
        n = con.execute("SELECT status, count(*) c FROM calls GROUP BY status").fetchall()
    return web.json_response({"ok": True, "calls": {r["status"]: r["c"] for r in n},
                              "observers": list(OBSERVERS)})


async def on_start(app: web.Application) -> None:
    app["http"] = aiohttp.ClientSession()
    app["webhook"] = api.WebhookReceiver(api.TokenVerifier(LK_KEY, LK_SECRET))
    # Сервис перезапустили посреди звонка: наблюдатель пропал — запись этого звонка не досведётся.
    with db() as con:
        con.execute("UPDATE calls SET status='failed', error='служба перезапущена посреди звонка' "
                    "WHERE status IN ('starting', 'recording')")
    app["bg"] = [asyncio.create_task(poll_transcriber(app)), asyncio.create_task(housekeeping(app))]


async def on_stop(app: web.Application) -> None:
    for t in app["bg"]:
        t.cancel()
    for obs in list(OBSERVERS.values()):
        obs.stop()
    await app["http"].close()


def make_app() -> web.Application:
    init_db()
    app = web.Application(client_max_size=2 * 1024 ** 2)
    app.add_routes([
        web.post("/m/hook", hook),
        web.post("/m/api/rooms", api_room_create),
        web.get("/m/api/rooms", api_rooms),
        web.get("/m/api/rooms/{code}", api_room_get),
        web.get("/m/api/calls", api_calls),
        web.post("/m/api/calls/{id}/retry", api_retry),
        web.get("/m/v/{id}.mp4", video),
        web.get("/m/health", health),
        web.post("/api/warm", api_warm),
        web.post("/api/join", api_join),
        web.post("/api/rec", api_rec),
        web.post("/api/q", api_quality),
        web.get("/lk.js", lk_js),
        web.static("/static", STATIC),
        web.get("/", index),
        web.get(r"/{code:[A-Za-z0-9-]{3,40}}", room_page),
    ])
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    web.run_app(make_app(), host=os.environ.get("MEET_BIND", "127.0.0.1"), port=int(os.environ.get("MEET_PORT", "8791")))
