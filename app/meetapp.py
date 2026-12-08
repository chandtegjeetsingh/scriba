#!/usr/bin/env python3
"""Телемост — автономная страница: вставь ссылку -> бот заходит в звонок, пишет,
по окончании транскрибирует (Groq) и разбирает (analyze) -> запись в архиве
с аудио, расшифровкой, саммари, задачами и участниками. Без Telegram, без Mac.
"""
import os
import re
import json
import html
import time
import glob
import threading
import subprocess
import datetime
from functools import wraps
from flask import Flask, request, jsonify, redirect, make_response, abort, send_from_directory, Response
import hashlib
import hmac

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("DATA_DIR", "/data/cards")
REC = os.environ.get("REC_DIR", "/data/recordings")
RUNBOT = os.environ.get("RUNBOT", os.path.join(ROOT, "run_serverbot.sh"))
VIEW_PASSWORD = os.environ.get("VIEW_PASSWORD", "")
# Саммари в Telegram: бот и чат из настроек (необязательно)
TG_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT_ID", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://localhost:8770")
COOKIE = "tm_auth"
# Vexa (боты Google Meet / Zoom / Teams) — стоит рядом, API только на localhost; ключ в meet.env
VEXA_URL = os.environ.get("VEXA_API_URL", "").rstrip("/")
VEXA_KEY = os.environ.get("VEXA_API_KEY", "")
BOT_NAME = os.environ.get("BOT_NAME", "Бот-секретарь")
# Своя видеосвязь (папка meet/, по желанию): дашборд создаёт ссылки на созвон, звонилка сдаёт сюда звук и разметку
MEET_URL = (os.environ.get("MEET_API_URL") or os.environ.get("MEET_PUBLIC_URL") or "").rstrip("/")
MEET_TOKEN = os.environ.get("MEET_TOKEN", "")
MEET_INGEST_TOKEN = os.environ.get("MEET_INGEST_TOKEN", "")
os.makedirs(DATA, exist_ok=True)

import sys
sys.path.insert(0, ROOT)
import analyze  # noqa: E402

GROQ_URL_T = "https://api.groq.com/openai/v1/audio/transcriptions"

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024

job = {"phase": "idle", "link": "", "folder": None, "participants": [],
       "started": 0.0, "error": "", "note": "", "last_id": None}
job_lock = threading.Lock()


# ---------- утилиты ----------
def _auth_token():
    return hashlib.sha256(("scriba:" + VIEW_PASSWORD).encode("utf-8")).hexdigest()


def authed():
    got = request.cookies.get(COOKIE, "")
    return bool(VIEW_PASSWORD) and hmac.compare_digest(got.encode("utf-8"), _auth_token().encode("utf-8"))


def require_view(fn):
    @wraps(fn)
    def w(*a, **k):
        if not authed():
            return redirect("/login")
        return fn(*a, **k)
    return w


def safe_id(s):
    return re.sub(r"[^0-9A-Za-z_-]", "", s or "")[:40]


def _ffprobe_dur(p):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=noprint_wrappers=1:nokey=1", p], capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def _fmt(sec):
    sec = int(sec)
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# Галлюцинации Whisper на тишине. «Удачи» — только если это вся реплика: в живой речи слово настоящее.
_HALLUC = re.compile(r"субтитр|dimatorzok|продолжение следует|спасибо за просмотр|thanks for watching|subscribe|"
                     r"^\W*удачи\W*$", re.I)
# Whisper на тишине/шуме выдаёт одиночные «и», «а», «ну» — такие строки не речь
_FILLER = re.compile(r"^\W*(и|а|ну|э+|м+|угу|ага|ой)\W*$", re.I)


def _cut_points(wav, dur, chunk, slack=25):
    """Где резать запись: у паузы рядом с отметкой каждые chunk секунд, чтобы не рвать слова."""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", wav, "-af", "silencedetect=noise=-35dB:d=0.35",
                        "-f", "null", "-"], capture_output=True, text=True)
    mids = [(float(a) + float(b)) / 2 for a, b in zip(re.findall(r"silence_start: ([\d.]+)", r.stderr),
                                                      re.findall(r"silence_end: ([\d.]+)", r.stderr))]
    cuts, pos = [0.0], 0.0
    while dur - pos > chunk + slack:
        target = pos + chunk
        near = [m for m in mids if target - slack <= m <= target + slack / 2]
        pos = min(near, key=lambda m: abs(m - target)) if near else target
        cuts.append(pos)
    return cuts + [dur]


def load_speakers(folder):
    """Интервалы «кто говорит» из speakers.json бота Телемоста: [(начало, конец, имя)] в секундах записи."""
    try:
        d = json.load(open(os.path.join(folder, "speakers.json"), encoding="utf-8"))
    except Exception:
        return []
    return [(float(x["start"]), float(x["end"]), x["name"]) for x in d.get("intervals") or [] if x.get("name")]


def speaker_at(a, b, intervals, pad=0.6):
    """Кто говорил на отрезке [a, b]: больше всего пересечения с интервалами (подсветка запаздывает — запас pad)."""
    acc = {}
    for s, e, n in intervals:
        ov = min(b, e + pad) - max(a, s - pad)
        if ov > 0:
            acc[n] = acc.get(n, 0.0) + ov
    if not acc:
        return ""
    n, ov = max(acc.items(), key=lambda kv: kv[1])
    return n if ov >= max(0.3, 0.2 * (b - a)) else ""


def transcribe_wav(wav, language="ru", chunk=120, speakers=None):
    """Куски по ~2 минуты: на 10-минутных Whisper молча пропускал реплики."""
    import requests
    key = analyze._groq_key()
    dur = _ffprobe_dur(wav)
    cuts = _cut_points(wav, dur, chunk)
    lines = []
    for start, end in zip(cuts, cuts[1:]):
        tmp = wav + f".{int(start)}.wav"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", str(start),
                        "-t", str(end - start), "-i", wav, "-ac", "1", "-ar", "16000", tmp], check=True)
        try:
            r, why = None, ""
            for attempt in range(8):  # 429 — лимит, 5xx и обрывы сети — сбой у Groq: ждём и повторяем
                try:
                    with open(tmp, "rb") as fh:
                        r = requests.post(GROQ_URL_T, headers={"Authorization": "Bearer " + key},
                                          files={"file": ("c.wav", fh, "audio/wav")},
                                          data={"model": "whisper-large-v3-turbo", "language": language,
                                                "response_format": "verbose_json"}, timeout=300)
                    if r.status_code != 429 and r.status_code < 500:
                        break
                    why = "ответ %d" % r.status_code
                    wait = float(r.headers.get("retry-after", 0) or 0) or 5 * 2 ** attempt
                except requests.RequestException as ex:
                    r, why, wait = None, "нет связи: %s" % type(ex).__name__, 5 * 2 ** attempt
                print(f"  Groq: {why}, повтор через {min(wait, 60):.0f} с", flush=True)
                time.sleep(min(wait, 60))
            if r is None or r.status_code == 429 or r.status_code >= 500:
                raise RuntimeError(f"Groq не расшифровал запись ({why}) — запись сохранена, нажми «↻ Повторить» чуть позже")
            r.raise_for_status()
            for seg in r.json().get("segments", []):
                t = seg.get("text", "").strip()
                if t and not _HALLUC.search(t) and not _FILLER.match(t):  # галлюцинации Whisper на тишине
                    a = seg["start"] + start
                    who = speaker_at(a, seg.get("end", seg["start"]) + start, speakers) if speakers else ""
                    lines.append(f"[{_fmt(a)}] {who}: {t}" if who else f"[{_fmt(a)}] {t}")
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return "\n".join(lines)


def _meaningful(transcript):
    """Есть ли в расшифровке реальная речь (после фильтра галлюцинаций)."""
    body = re.sub(r"\[[0-9:]+\]", "", transcript or "").strip()
    return len(body) >= 40


def encode_mp3(wav, mp3):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", wav,
                    "-ac", "1", "-ar", "16000", "-b:a", "32k", mp3], check=True)


def audio_path(tid):
    return os.path.join(DATA, tid + ".mp3")


PLATFORMS = {"telemost": "Яндекс Телемост", "google_meet": "Google Meet", "zoom": "Zoom",
             "teams": "Teams", "upload": "Аудиофайл", "meet": "Видеосвязь"}


def calc_duration(tid, transcript=""):
    """Длительность созвона, сек: по аудиозаписи, иначе по последней метке в расшифровке."""
    dur = _ffprobe_dur(audio_path(tid)) if os.path.exists(audio_path(tid)) else 0.0
    if dur <= 0:
        stamps = re.findall(r"^\[(\d+):(\d+)(?::(\d+))?\]", transcript or "", re.M)
        if stamps:
            a, b, c = stamps[-1]
            dur = int(a) * 3600 + int(b) * 60 + int(c) if c else int(a) * 60 + int(b)
    return int(dur)


def fmt_duration(sec):
    sec = int(sec or 0)
    if sec <= 0:
        return ""
    if sec < 60:
        return "меньше минуты"
    h, m = divmod(round(sec / 60), 60)
    if h:
        return f"{h} ч {m} мин" if m else f"{h} ч"
    return f"{m} мин"


def platform_of(it):
    """Платформа записи; у старых записей поля нет — определяем по папке записи."""
    pl = it.get("platform")
    if pl:
        return pl
    folder = os.path.join(REC, it.get("id", ""))
    if glob.glob(os.path.join(folder, "upload.*")):
        return "upload"
    return "telemost"


# Надписи интерфейсов, имена ботов и мусор, который старый бот и модель записывали в участники
_PART_STOP = {
    "гость", "капля — секретарь", "бот-секретарь", "транскрипт-бот", "загружаем видео", "тарифы для бизнеса",
    "тарифами для бизнеса", "создать видеовстречу", "подключиться", "запланировать", "мобильное приложение",
    "поддержка", "частые вопросы", "подробнее", "оцените качество связи", "отправить", "попробовать ещё раз",
    "маслодавы", "моргана", "клод", "клод дизайн", "make", "ассистент", "голос", "паровозик",
    "яндекс телемост", "телемост", "войти", "войдите в аккаунт",
    "приложение", "настройки", "участники", "чат", "демонстрация", "реакции", "запись", "выйти", "ещё",
    "микрофон", "камера", "звук", "видео", "трансляция", "яндекс",
}
_WORD = re.compile(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё'\-.]*")


def _canon_person(n):
    """Имя сотрудника, только если фамилия уже есть и ВСЕ слова указывают на него: «Anna Petrova» -> «Анна Петрова».
    Одно имя («Пётр», «Мария») не достраиваем до фамилии."""
    if n in analyze.EMPLOYEES:
        return n
    toks = [t for t in re.split(r"[\s.,]+", n.lower()) if t]
    canons = {analyze._NAME_ALIASES.get(t, "") for t in toks}
    return canons.pop() if len(toks) >= 2 and len(canons) == 1 and "" not in canons else ""


def clean_participants(names, limit=12, keep_guests=False):
    """Живые участники: имена сотрудников к одному виду («Аня», «Anna Petrova» -> полное имя),
    без надписей интерфейса, имён ботов и обрывков фраз."""
    out = []
    for n in names or []:
        n = re.sub(r"\s+", " ", str(n or "")).strip()
        if keep_guests:  # список из самого звонка: имя такое, каким человек его ввёл, «Гость» — тоже живой человек
            if n and (analyze.GUEST_RE.match(n) or (n.lower() not in _PART_STOP and not _ROLE_RE.match(n))):
                n = _canon_person(n) or n
                if n not in out:
                    out.append(n)
            continue
        if not n or n.lower() in _PART_STOP or any(ch.isdigit() or ch in "?,!:;()" for ch in n) or _ROLE_RE.match(n):
            continue
        canon = _canon_person(n)
        if canon:
            n = canon
        else:
            words = n.split(" ")
            if len(words) > 3 or not all(_WORD.fullmatch(w) for w in words):
                continue
            if len(words) == 1:
                if len(n) < 3 or n.islower() or n.isupper():
                    continue  # «я», «он», «ИЗ», «голос»
            elif n.islower():
                if len(words) != 2:
                    continue  # обрывок фразы
                n = n.title()  # «анна петрова» -> «Анна Петрова»
            elif not all(w[0].isupper() for w in words):
                continue  # «Попробовать ещё раз», «Тарифы для бизнеса»
        if n not in out:
            out.append(n)
    return out[:limit]


def people_of(it):
    """Кто был на созвоне: точный состав от пользователя, иначе его подтверждённые имена (как есть) и кого увидел бот."""
    if it.get("attendees"):
        return list(it["attendees"])
    out, seen = [], set()
    for n in list(it.get("confirmed") or []) + clean_participants(it.get("participants", []),
                                                                 keep_guests=bool(it.get("roster_complete"))):
        if n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


def people_hints(it):
    """Подсказка для разбора: подтверждённые имена с описанием из подробного саммари."""
    about = {p.get("name", "").lower(): p.get("about", "") for p in (it.get("summary_long") or {}).get("people") or []}
    return [n + (" — " + about[n.lower()] if about.get(n.lower()) else "") for n in people_of(it)]


def list_items():
    items = []
    for fn in sorted(os.listdir(DATA), reverse=True):
        if fn.endswith(".json"):
            try:
                items.append(json.load(open(os.path.join(DATA, fn), encoding="utf-8")))
            except Exception:
                pass
    return items


# ---------- пайплайн встречи ----------
def link_provider(link):
    """Какой бот обслуживает ссылку: наш Telemost-бот или Vexa (Meet / Zoom / Teams)."""
    s = (link or "").lower()
    if "telemost.yandex" in s:
        return "telemost"
    if "meet.google.com" in s:
        return "google_meet"
    if "zoom.us" in s or "zoom.com" in s:
        return "zoom"
    if "teams.microsoft.com" in s or "teams.live.com" in s:
        return "teams"
    return ""


def _vexa(method, path, body=None, timeout=30, raw=False):
    import requests
    r = requests.request(method, VEXA_URL + path, json=body, timeout=timeout,
                         headers={"X-API-Key": VEXA_KEY})
    if r.status_code >= 400:
        raise RuntimeError(f"Vexa {method} {path}: {r.status_code} {r.text[:200]}")
    if raw:
        return r.content
    return r.json() if r.content else {}


def _vexa_sec(seg):
    for k in ("start", "start_time"):
        try:
            return float(seg.get(k))
        except (TypeError, ValueError):
            pass
    return 0.0


def _vexa_end(seg):
    for k in ("end", "end_time"):
        try:
            return float(seg.get(k))
        except (TypeError, ValueError):
            pass
    return _vexa_sec(seg)


def _vexa_transcript(doc):
    """Сегменты Vexa -> наш формат «[мм:сс] Спикер: текст» + список спикеров.
    Время у Vexa абсолютное (секунды эпохи) — считаем от начала встречи. Одну реплику Vexa отдаёт
    дважды: целиком с нулевой длительностью, потом нарезанной — нулевую выкидываем."""
    segs = [s for s in (doc.get("segments") or []) if (s.get("text") or "").strip()]
    groups = {}
    for s in segs:
        groups.setdefault((s.get("segment_id") or "").rsplit(":", 1)[0], []).append(s)
    segs = [s for s in segs
            if not (len(groups.get((s.get("segment_id") or "").rsplit(":", 1)[0], [])) > 1
                    and _vexa_end(s) - _vexa_sec(s) < 0.05)]
    segs.sort(key=_vexa_sec)
    t0 = _vexa_sec(segs[0]) if segs else 0.0
    lines, speakers, prev = [], [], None
    for s in segs:
        text = (s.get("text") or "").strip()
        if _HALLUC.search(text) or _FILLER.match(text):
            continue
        sp = (s.get("speaker") or "").strip()
        sp = _canon_person(sp) or sp  # «Anna Petrova» -> «Анна Петрова»
        if (sp, text.lower()) == prev:
            continue  # точный повтор подряд
        prev = (sp, text.lower())
        if sp and sp not in speakers:
            speakers.append(sp)
        lines.append(f"[{_fmt(max(0.0, _vexa_sec(s) - t0))}] " + (f"{sp}: " if sp else "") + text)
    return "\n".join(lines), speakers


def _vexa_audio(meeting_id, folder):
    """Скачивает аудиозапись встречи из Vexa (для плеера в дашборде). Необязательно: нет — нет."""
    try:
        recs = _vexa("GET", f"/recordings?meeting_id={meeting_id}").get("recordings") or []
        for rec in recs:
            media = rec.get("media_files") or []
            media = sorted(media, key=lambda m: 0 if m.get("type") == "audio" else 1)
            for mf in media:
                data = _vexa("GET", f"/recordings/{rec['id']}/media/{mf['id']}/raw", timeout=300, raw=True)
                if data:
                    path = os.path.join(folder, "call." + (mf.get("format") or "webm"))
                    open(path, "wb").write(data)
                    return path
    except Exception:
        pass
    return None


_VEXA_REASON = {
    "join_failure": "не удалось зайти — проверь ссылку (встреча не найдена или уже закрыта)",
    "awaiting_admission_timeout": "бота так и не впустили из зала ожидания",
    "awaiting_admission_rejected": "бота отклонили в зале ожидания",
    "waiting_room_timeout": "бота так и не впустили из зала ожидания",
    "no_one_joined_timeout": "в звонок так никто и не зашёл",
}

_VEXA_NOTE = {
    "requested": "Бот стартует…",
    "joining": "Бот заходит в звонок…",
    "awaiting_admission": "Бот в зале ожидания — впусти его в звонке",
    "stopping": "Звонок закончился, бот выходит…",
}


VEXA_STATE = os.path.join(ROOT, "vexa_active.json")  # активная встреча Vexa — переживает перезапуск


def run_vexa_meeting(link):
    """Meet / Zoom / Teams: заходит и пишет бот Vexa (транскрибация — наш Groq через переходник).
    Мы забираем транскрипт со спикерами и сами делаем разбор и архив — как для Телемоста."""
    try:
        with job_lock:
            job.update(phase="joining", link=link, folder=None, participants=[],
                       started=time.time(), error="", note="Бот стартует…", last_id=None)
        # выходить через 30 с после того, как все ушли (по умолчанию у Vexa — до 10 минут)
        m = _vexa("POST", "/bots", {"meeting_url": link, "bot_name": BOT_NAME, "language": "ru",
                                    "automatic_leave": {"max_time_left_alone": 30000}})
        if not (m.get("platform") and m.get("native_meeting_id") and m.get("id")):
            raise RuntimeError("Vexa не вернула данные встречи")
        state = {"meeting_id": m["id"], "platform": m["platform"], "mid": m["native_meeting_id"],
                 "link": link, "started": time.time(), "status": m.get("status", "requested")}
        with open(VEXA_STATE, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        _vexa_follow(state)
    except Exception as e:
        with job_lock:
            job.update(phase="error", error=str(e), note="")


def _vexa_follow(state):
    """Ведёт встречу Vexa до конца и забирает результат. Состояние в файле — после перезапуска
    дашборда _resume_vexa() продолжает с того же места."""
    try:
        platform, mid, meeting_id = state["platform"], state["mid"], state["meeting_id"]
        status, md = state.get("status", "requested"), {}
        deadline = state.get("started", time.time()) + 4 * 3600
        fails = 0
        while time.time() < deadline and status not in ("completed", "failed"):
            time.sleep(10)
            try:
                md = _vexa("GET", f"/meetings/{meeting_id}")
                status = md.get("status", status)
                fails = 0
            except Exception as e:
                fails += 1
                if fails >= 30:  # 5 минут без ответа — не ждём 4 часа
                    raise RuntimeError("Vexa не отвечает 5 минут: " + str(e)[:120])
                continue
            with job_lock:
                if status == "active":
                    if job["phase"] != "recording":
                        job["started"] = time.time()
                    job["phase"] = "recording"
                job["note"] = _VEXA_NOTE.get(status, "")
        if status not in ("completed", "failed"):
            try:
                _vexa("DELETE", f"/bots/{platform}/{mid}")
            except Exception:
                pass
        with job_lock:
            job.update(phase="processing", note="")
        try:
            doc = _vexa("GET", f"/transcripts/{platform}/{mid}", timeout=60)
        except Exception:
            doc = {}
        transcript, speakers = _vexa_transcript(doc)
        try:  # кто реально был во встрече — по данным Vexa (плитки Meet), плюс распознанные спикеры
            plist = _vexa("GET", f"/meetings/{platform}/{mid}/participants").get("participants") or []
            speakers = speakers + [x.get("name", "") for x in plist if isinstance(x, dict)]
        except Exception:
            pass
        reason = (md.get("completion_reason") or (md.get("data") or {}).get("completion_reason")
                  or status) if isinstance(md, dict) else status
        if not transcript and status == "failed":
            raise RuntimeError("бот не записал звонок: " + _VEXA_REASON.get(reason, reason))
        folder = os.path.join(REC, time.strftime("%Y%m%d_%H%M%S", time.localtime(state.get("started", time.time()))))
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "transcript.txt"), "w", encoding="utf-8") as fh:
            fh.write(transcript)
        wav = _vexa_audio(meeting_id, folder) or os.path.join(folder, "call.wav")
        process_folder(folder, wav, speakers, transcript=transcript, platform=platform)
    except Exception as e:
        with job_lock:
            job.update(phase="error", error=str(e), note="")
    finally:
        try:
            os.unlink(VEXA_STATE)
        except OSError:
            pass


def _resume_vexa():
    """После перезапуска дашборда — продолжить встречу Vexa, которую вели до него."""
    try:
        with open(VEXA_STATE, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return
    with job_lock:
        job.update(phase="recording", link=state.get("link", ""), folder=None, participants=[],
                   started=state.get("started", time.time()), error="",
                   note="Продолжаю вести встречу после перезапуска…", last_id=None)
    threading.Thread(target=_vexa_follow, args=(state,), daemon=True).start()


def run_meeting(link):
    try:
        with job_lock:
            job.update(phase="joining", link=link, folder=None, participants=[],
                       started=time.time(), error="", last_id=None)
        env = dict(os.environ)
        env["XDG_RUNTIME_DIR"] = "/tmp/scriba-runtime"
        os.makedirs("/tmp/scriba-runtime", exist_ok=True)
        before = set(glob.glob(os.path.join(REC, "*")))
        with job_lock:
            job["phase"] = "recording"
        with open(os.path.join(ROOT, "bot_last.log"), "w") as blog:  # лог последнего прогона бота
            subprocess.run(["bash", RUNBOT, link], env=env,
                           stdout=blog, stderr=subprocess.STDOUT, timeout=4 * 3600)
        after = set(glob.glob(os.path.join(REC, "*")))
        new = sorted(after - before)
        folder = new[-1] if new else (sorted(after)[-1] if after else None)
        if not folder:
            raise RuntimeError("бот не создал запись")
        wav = os.path.join(folder, "call.wav")
        meta = {}
        mj = os.path.join(folder, "meeting.json")
        if os.path.exists(mj):
            meta = json.load(open(mj, encoding="utf-8"))
        if meta.get("error"):
            raise RuntimeError(meta["error"])  # бот не зашёл (завершённая встреча и т.п.)
        process_folder(folder, wav, meta.get("participants", []), platform="telemost")
    except Exception as e:
        with job_lock:
            job.update(phase="error", error=str(e))


def _meeting_date(tid):
    m = re.match(r"(\d{4})(\d\d)(\d\d)_", tid or "")
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else datetime.date.today().isoformat()


def _rec_time(folder):
    """Когда закончился созвон: из meeting.json или имени папки — при повторной обработке время не съезжает."""
    try:
        ended = json.load(open(os.path.join(folder, "meeting.json"), encoding="utf-8")).get("ended", "")
        return datetime.datetime.strptime(ended, "%Y%m%d_%H%M%S")
    except Exception:
        pass
    try:
        return datetime.datetime.strptime(os.path.basename(folder)[:15], "%Y%m%d_%H%M%S")
    except ValueError:
        return datetime.datetime.now()


def apply_guest_names(guest_names, participants, transcript):
    """«Гость» -> имя, которое модель узнала из разговора: в списке участников и в подписях расшифровки."""
    for g, n in (guest_names or {}).items():
        participants = [n if p == g else p for p in participants or []]
        transcript = (transcript or "").replace(f"] {g}: ", f"] {n}: ")
    return participants, transcript


def _roster_complete(folder):
    """Список участников пришёл из движка звонка — он полный, другим говорящим взяться неоткуда."""
    try:
        return bool(json.load(open(os.path.join(folder, "meeting.json"), encoding="utf-8")).get("roster_complete"))
    except Exception:
        return False


_NO_SPEECH = "в записи не нашлось речи"


def process_folder(folder, wav, participants=None, transcript=None, platform="telemost"):
    """Как _process_folder, но сбой запоминается в failed.json — запись появится в «Не обработались»."""
    try:
        tid = _process_folder(folder, wav, participants, transcript, platform)
    except Exception as ex:
        if _NO_SPEECH not in str(ex):
            try:
                json.dump({"error": str(ex), "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")},
                          open(os.path.join(folder, "failed.json"), "w", encoding="utf-8"), ensure_ascii=False)
            except OSError:
                pass
        raise
    try:
        os.unlink(os.path.join(folder, "failed.json"))
    except OSError:
        pass
    return tid


def failed_recordings():
    """Записи, которые упали при обработке и ещё не стали карточкой."""
    out = []
    for name in sorted(os.listdir(REC), reverse=True)[:80]:
        folder = os.path.join(REC, name)
        wav = os.path.join(folder, "call.wav")
        if (not os.path.exists(os.path.join(folder, "failed.json")) or not os.path.exists(wav)
                or os.path.exists(os.path.join(DATA, name + ".json"))):
            continue
        try:
            info = json.load(open(os.path.join(folder, "failed.json"), encoding="utf-8"))
        except Exception:
            info = {}
        out.append({"id": name, "error": info.get("error", ""), "dur": _ffprobe_dur(wav)})
    return out


def run_retry(folder):
    try:
        try:
            meta = json.load(open(os.path.join(folder, "meeting.json"), encoding="utf-8"))
        except Exception:
            meta = {}
        platform = "upload" if glob.glob(os.path.join(folder, "upload.*")) else (meta.get("provider") or "telemost")
        process_folder(folder, os.path.join(folder, "call.wav"), meta.get("participants") or [], platform=platform)
    except Exception as ex:
        with job_lock:
            job.update(phase="error", error=str(ex))


def _process_folder(folder, wav, participants=None, transcript=None, platform="telemost"):
    """Общая обработка: транскрипция -> анализ -> запись в архив. Для ботов (Telemost/Vexa) и файла.
    transcript уже готов (Vexa) — не транскрибируем повторно."""
    with job_lock:
        job.update(phase="processing", folder=folder, participants=participants or [])
    if transcript is None:
        transcript = transcribe_wav(wav, speakers=load_speakers(folder)) if os.path.exists(wav) and _ffprobe_dur(wav) > 1 else ""
    if not _meaningful(transcript):
        # пустую карточку в архив не пишем — показываем причину в дашборде
        raise RuntimeError("в записи не нашлось речи — проверь, что звук звонка доходил до бота")
    analysis = {}
    roster_full = _roster_complete(folder)
    if _meaningful(transcript):
        for attempt in range(3):
            try:
                analysis = analyze.analyze(transcript, _meeting_date(os.path.basename(folder)),
                                           clean_participants(participants, keep_guests=roster_full),
                                           closed=roster_full)
                if analysis.get("summary") or analysis.get("tasks"):
                    break
            except Exception as e:
                analysis = {"error": str(e)}
                time.sleep(30)  # дать лимиту Groq восстановиться перед повтором
    participants, transcript = apply_guest_names(analysis.get("guest_names"), participants, transcript)
    tid = os.path.basename(folder)
    if os.path.exists(wav):
        try:
            encode_mp3(wav, audio_path(tid))
        except Exception:
            pass
    now = _rec_time(folder)
    duration = calc_duration(tid, transcript)
    item = {
        "id": tid,
        "title": (analysis.get("kind") or "Созвон") + " " + now.strftime("%d.%m.%Y %H:%M"),
        "kind": analysis.get("kind", ""),
        "created": now.strftime("%Y-%m-%d %H:%M"),
        "platform": platform,
        "duration_sec": duration,
        "participants": clean_participants(participants, keep_guests=roster_full),
        "roster_complete": roster_full,
        "mentioned": [n for n in clean_participants(analysis.get("participants")) if n not in clean_participants(participants)],
        "summary": analysis.get("summary", ""),
        "summary_long": analysis.get("summary_long") or {},
        "tasks": analysis.get("tasks", []),
        "topics": analysis.get("topics", []),
        "responsibilities": analysis.get("responsibilities", []),
        "transcript": transcript,
    }
    json.dump(item, open(os.path.join(DATA, tid + ".json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    with job_lock:
        job.update(phase="done", last_id=tid)
    if TG_TOKEN and TG_CHAT:
        threading.Thread(target=_tg_auto, args=(tid,), daemon=True).start()
    return tid


def run_upload(folder, src_path):
    try:
        wav = os.path.join(folder, "call.wav")
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", src_path,
                        "-ac", "1", "-ar", "16000", wav], check=True)
        process_folder(folder, wav, [], platform="upload")
    except Exception as e:
        with job_lock:
            job.update(phase="error", error=str(e))


# ---------- страницы ----------
PAGE = """<!DOCTYPE html><html lang=ru><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>{title}</title><style>
:root{{--bg:#0b0d12;--bg2:#0f131a;--card:#161a22;--card2:#1b2029;--line:#272d39;--txt:#eef1f6;--mut:#98a2b3;--acc:#5b8cff;--acc2:#23c08a;--red:#e0594f;--warn:#f5b544}}
*{{box-sizing:border-box}}body{{margin:0;background:radial-gradient(1200px 600px at 70% -10%,#16203a 0,var(--bg) 55%);color:var(--txt);font:15px/1.55 -apple-system,Segoe UI,Roboto,Helvetica,sans-serif;min-height:100vh}}
a{{color:var(--acc);text-decoration:none}}a:hover{{text-decoration:underline}}
.bar{{display:flex;align-items:center;gap:12px;max-width:1000px;margin:0 auto;padding:18px 20px}}
.brand{{font-weight:800;font-size:18px;letter-spacing:.2px;display:flex;align-items:center;gap:9px}}
.brand .dot{{width:11px;height:11px;border-radius:50%;background:linear-gradient(135deg,var(--acc),var(--acc2));box-shadow:0 0 14px var(--acc)}}
.wrap{{max-width:1000px;margin:0 auto;padding:6px 20px 70px}}
h1{{font-size:22px;margin:0 0 4px}}h2{{font-size:15px;color:var(--mut);font-weight:600;margin:26px 4px 12px;text-transform:uppercase;letter-spacing:.6px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px;margin-bottom:14px}}
.mut{{color:var(--mut);font-size:13px}}.top{{display:flex;align-items:center;gap:12px}}.sp{{flex:1}}
input,select{{font:inherit;background:#0e1218;color:var(--txt);border:1px solid var(--line);border-radius:11px;padding:13px 14px;outline:none}}
input:focus,select:focus{{border-color:var(--acc)}}
/* выпадающие списки: своя стрелка-шеврон в 10px от правой границы */
select{{appearance:none;-webkit-appearance:none;-moz-appearance:none;padding-right:30px;
background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6' viewBox='0 0 10 6'%3E%3Cpath d='M1 1l4 4 4-4' fill='none' stroke='%23eef1f6' stroke-width='1.6' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");background-repeat:no-repeat;background-position:right 10px center;background-size:10px 6px}}
select::-ms-expand{{display:none}}
button{{font:inherit;font-weight:700;border:0;border-radius:11px;padding:13px 22px;background:linear-gradient(135deg,var(--acc),#4a78e6);color:#fff;cursor:pointer;transition:.15s}}
button:hover{{filter:brightness(1.07)}}button:disabled{{opacity:.45;cursor:default;filter:none}}
.btn-ghost{{background:#222936;border:1px solid var(--line)}}
.hero{{background:linear-gradient(135deg,#19233b,#141925);border:1px solid #2a3450;border-radius:20px;padding:22px}}
.hero .row{{display:flex;gap:10px;margin-top:14px;flex-wrap:wrap}}.hero input{{flex:1;min-width:240px;font-size:15px}}
.status{{display:flex;align-items:center;gap:9px;margin-top:14px;font-size:14px}}
.led{{width:9px;height:9px;border-radius:50%;background:var(--mut)}}.led.on{{background:var(--acc2);animation:p 1.2s infinite}}.led.rec{{background:var(--red);animation:p 1s infinite}}.led.warn{{background:var(--warn)}}
@keyframes p{{50%{{opacity:.35}}}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:14px}}
.rec{{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px;transition:.15s;display:block}}
.rec:hover{{border-color:var(--acc);transform:translateY(-2px);text-decoration:none}}
.rec .ttl{{font-weight:700;font-size:16px;color:var(--txt)}}.rec .meta{{color:var(--mut);font-size:12.5px;margin-top:6px}}
.plat{{display:inline-block;font-size:11.5px;font-weight:600;border-radius:6px;padding:1px 8px;margin-right:6px;border:1px solid var(--line);background:#1f2734;color:#cfd6e2}}
.plat.telemost{{background:rgba(255,204,0,.10);border-color:rgba(255,204,0,.35);color:#ffd84d}}
.plat.google_meet{{background:rgba(35,192,138,.10);border-color:rgba(35,192,138,.35);color:#5fe0b0}}
.plat.upload{{background:rgba(152,162,179,.10);color:var(--mut)}}
.plat.meet{{background:rgba(222,128,92,.12);border-color:rgba(222,128,92,.4);color:#f0a07f}}
/* своя видеосвязь — отдельная тёплая карточка, чтобы не сливалась с блоком записи */
.own{{margin-top:14px;border-radius:20px;padding:20px 22px;background:linear-gradient(135deg,#3b2119 0%,#2a1813 55%,#21141a 100%);border:1px solid rgba(222,128,92,.38)}}
.own-top{{display:flex;gap:14px;align-items:center}}
.own-ico{{flex:none;width:42px;height:42px;border-radius:12px;display:grid;place-items:center;background:rgba(222,128,92,.16);color:#f0a07f}}
.own svg{{width:20px;height:20px;fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round;flex:none}}
.own-ico svg{{width:22px;height:22px}}
.own-t{{font-size:19px;font-weight:800;color:#fbe9e0}}.own-sub{{color:#d4b3a6;font-size:13.5px;margin-top:2px}}
.own .row2{{display:flex;gap:8px;margin-top:16px;flex-wrap:wrap}}
.own-main,.own-link a{{display:inline-flex;align-items:center;gap:8px;background:linear-gradient(135deg,#d9734d,#b9553a);color:#fff;padding:11px 18px;font-size:14px;border-radius:11px;font-weight:700;text-decoration:none}}
.own-ghost,.own-link button{{background:rgba(222,128,92,.10);border:1px solid rgba(222,128,92,.45);color:#f6d5c7;padding:11px 18px;font-size:14px}}
.own-ghost:hover,.own-link button:hover{{background:rgba(222,128,92,.2)}}.own-link a:hover{{text-decoration:none;filter:brightness(1.07)}}
#ownbox{{margin-top:16px;padding-top:14px;border-top:1px solid rgba(222,128,92,.25)}}#ownbox .mut{{color:#d4b3a6}}
.own-link{{display:flex;gap:8px;margin-top:8px;flex-wrap:wrap}}
.own-link input{{flex:1 1 220px;min-width:0;font-size:14px;padding:10px 12px;background:#1a0f0c;border-color:rgba(222,128,92,.3)}}.own-link input:focus{{border-color:#d9734d}}
.rec .ppl{{color:var(--mut);font-size:12.5px;margin-top:5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.tags{{margin-top:11px;display:flex;gap:6px;flex-wrap:wrap}}.tag{{font-size:12px;background:#1f2734;border:1px solid var(--line);border-radius:20px;padding:3px 9px;color:#cfd6e2}}
.tag.a{{color:#aee9d2;border-color:#225}}.tag.t{{color:#bcd0ff}}
.failed{{margin-top:14px;border-color:rgba(245,181,68,.35)}}.frow{{display:flex;align-items:center;gap:12px;margin-top:12px;padding-top:12px;border-top:1px solid var(--line)}}
.frow>div{{flex:1;min-width:0}}.frow .mut{{overflow-wrap:anywhere}}.fttl{{font-weight:600}}.frow button{{padding:9px 14px;font-size:13px;flex:none}}
.lov{{margin:10px 0 2px}}.lp{{margin-top:16px;padding-top:14px;border-top:1px solid var(--line)}}
.lpn{{font-weight:600;font-size:15.5px}}.lpa{{color:var(--mut);font-size:13.5px;margin-top:2px}}
.lp ul{{margin:8px 0 0;padding-left:20px}}.lp li{{margin:5px 0}}
.pen{{background:none;border:0;color:var(--mut);padding:2px 6px;margin-left:4px;font-size:14px;font-weight:400}}.pen:hover{{color:var(--txt)}}
#longcard.edit .pen{{display:none}}.lpi{{width:100%;max-width:420px;padding:8px 11px;font-size:15px;font-weight:600}}
#pbar{{display:none;position:sticky;bottom:0;background:var(--card);margin-top:16px;padding:10px 0 4px;border-top:1px solid var(--line)}}
#pbar button{{padding:10px 16px;font-size:14px}}
#longcard.edit #pbar{{display:block}}
#pdfpanel{{display:none;margin-top:12px;padding:12px;border:1px solid var(--line);border-radius:12px;background:var(--bg2)}}#pdfpanel.open{{display:block}}
.pdfrow{{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}}.pdfrow>*{{flex:1 1 150px;text-align:center;padding:11px 14px;font-size:14px}}
.pdfa{{display:inline-block;border-radius:11px;color:var(--txt);font-weight:700}}.pdfa:hover{{text-decoration:none;filter:brightness(1.07)}}
#pdfmsg:not(:empty){{margin-top:8px}}
.chip{{display:inline-block;background:#1f2734;border:1px solid var(--line);border-radius:20px;padding:5px 12px;margin:3px 4px 0 0;font-size:13.5px}}
pre{{white-space:pre-wrap;word-wrap:break-word;background:#0e1218;border:1px solid var(--line);border-radius:12px;padding:16px;font:13px/1.7 ui-monospace,Menlo,monospace;max-height:60vh;overflow:auto}}
table{{width:100%;border-collapse:collapse;font-size:14px}}th{{color:var(--mut);font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.4px}}
td,th{{border-bottom:1px solid var(--line);padding:10px 8px;text-align:left;vertical-align:top}}tr:last-child td{{border-bottom:0}}
.pri-высокий{{color:#ff8f8f}}.pri-средний{{color:#f5c869}}.pri-низкий{{color:#9fd6ff}}
.sect b{{font-size:13px;color:var(--mut);text-transform:uppercase;letter-spacing:.5px}}
audio{{width:100%;margin-top:6px}}
.dl{{display:inline-flex;align-items:center;gap:6px;font-size:13px;background:#222936;border:1px solid var(--line);border-radius:9px;padding:8px 13px;color:var(--txt);margin:0 8px 8px 0}}.dl:hover{{border-color:var(--acc);text-decoration:none}}
#tasktbl td{{padding:6px 6px;vertical-align:top}}#tasktbl input,#tasktbl select,#tasktbl textarea{{padding:7px 8px;border-radius:8px;font-size:13px;width:100%;font-family:inherit}}#tasktbl select{{padding-right:26px;background-position:right 8px center}}
.tscroll{{overflow-x:auto;-webkit-overflow-scrolling:touch}}#tasktbl{{min-width:620px}}#tasktbl .ft-task{{min-width:240px;min-height:52px;line-height:1.4;resize:vertical}}#tasktbl td:nth-child(3){{width:42%}}
.ygok{{color:var(--acc2);font-size:12px;white-space:nowrap}}.delx{{background:transparent;border:0;color:var(--mut);font-size:19px;cursor:pointer;padding:0 6px;font-weight:400}}.delx:hover{{color:var(--red)}}
</style></head><body>
<div class=bar><div class=brand><span class=dot></span>Scriba</div><div class=sp></div><span class=mut><a href='/logout'>выйти</a></span></div>
<div class=wrap>{body}</div></body></html>"""


@app.get("/login")
def login_form():
    return PAGE.format(title="Вход", body=(
        "<h1>Scriba</h1>"
        "<form method=post action='/login'>"
        "<p class=mut>Пароль для доступа.</p>"
        "<input name=password type=password placeholder=пароль autofocus> <button>Войти</button>"
        "</form>"))


@app.post("/login")
def login():
    if VIEW_PASSWORD and hmac.compare_digest((request.form.get("password") or "").encode("utf-8"), VIEW_PASSWORD.encode("utf-8")):
        r = make_response(redirect("/"))
        r.set_cookie(COOKIE, _auth_token(), max_age=2592000, httponly=True, samesite="Lax")
        return r
    return redirect("/login")


@app.get("/logout")
def logout():
    r = make_response(redirect("/login"))
    r.delete_cookie(COOKIE)
    return r


CONTROL = """
<div class=hero>
  <div style="font-size:19px;font-weight:800">Записать конференцию</div>
  <div class=mut style="margin-top:5px">Вставь ссылку на звонок в Телемосте или Google Meet. Бот зайдёт (тихо, без микрофона), запишет, расшифрует и разложит на саммари и задачи.</div>
  <div class=row>
    <input id=link placeholder="Ссылка на Телемост или Google Meet" onkeydown="if(event.key==='Enter')startMeet()">
    <button id=go onclick=startMeet()>● Запустить</button>
    <input type=file id=audiofile accept=".wav,.mp3,.m4a,.ogg,.flac,audio/*" style="display:none" onchange="uploadAudio()">
    <button class=btn-ghost id=upl onclick="document.getElementById('audiofile').click()">＋ Аудиофайл</button>
  </div>
  <div class=mut style="margin-top:6px;font-size:12.5px">Или загрузи готовую запись (WAV/MP3) — расшифрую и разберу её так же.</div>
  <div class=status><span id=led class=led></span><span id=mstatus>Готово к запуску.</span><span class=sp></span><span id=mtimer class=mut></span><button class=btn-ghost id=retrybtn style="display:none;padding:8px 13px;font-size:13px" onclick="retryRec(this.dataset.id)">↻ Повторить</button></div>
</div>
__OWN__
<script>
let prev='';
async function uploadAudio(){
  const inp=document.getElementById('audiofile'); const f=inp.files[0]; if(!f) return;
  const fd=new FormData(); fd.append('file', f);
  document.getElementById('go').disabled=true; document.getElementById('upl').disabled=true;
  document.getElementById('mstatus').textContent='Загружаю файл «'+f.name+'»…';
  document.getElementById('led').className='led on';
  try{ const r=await fetch('/api/meet/upload',{method:'POST',body:fd}); const d=await r.json();
    if(!d.ok){ document.getElementById('mstatus').textContent='Ошибка: '+(d.error||''); document.getElementById('go').disabled=false; document.getElementById('upl').disabled=false; return; }
  }catch(e){ document.getElementById('mstatus').textContent='Ошибка загрузки: '+e; return; }
  inp.value=''; poll();
}
function fmt(s){s=s||0;const m=Math.floor(s/60);return String(m).padStart(2,'0')+':'+String(s%60).padStart(2,'0');}
async function startMeet(){
  const link=document.getElementById('link').value.trim();
  if(/zoom[.](us|com)/i.test(link)){document.getElementById('mstatus').textContent='Zoom не пускает ботов: у него встроенная защита, отключить её нельзя. Включи запись в самом Zoom и загрузи файл через «+ Аудиофайл»';return;}
  if(!/telemost[.]yandex|meet[.]google[.]com/i.test(link)){document.getElementById('mstatus').textContent='Вставь ссылку Телемоста или Google Meet';return;}
  document.getElementById('go').disabled=true;
  try{ const r=await fetch('/api/meet/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({link})}); const d=await r.json();
    if(!d.ok){ document.getElementById('mstatus').textContent='Ошибка: '+(d.error||''); document.getElementById('go').disabled=false; return; }
  }catch(e){ document.getElementById('mstatus').textContent='Ошибка запуска: '+e; document.getElementById('go').disabled=false; return; }
  poll();
}
async function poll(){
  let d; try{ d=await (await fetch('/api/meet/status')).json(); }catch(e){ return; }
  const s=document.getElementById('mstatus'),go=document.getElementById('go'),led=document.getElementById('led'),tm=document.getElementById('mtimer');
  const map={idle:['Готово к запуску.',''],joining:['Бот заходит в звонок…','on'],recording:['Идёт запись звонка — бот выйдет сам, когда все разойдутся','rec'],processing:['Расшифровка и разбор через ИИ…','on'],done:['Готово — запись добавлена ниже ✓','on'],error:['Ошибка: '+(d.error||''),'warn']};
  const m=map[d.phase]||[d.phase,''];
  s.textContent=(d.note&&['joining','recording'].includes(d.phase))?d.note:m[0]; led.className='led '+(m[1]||'');
  tm.textContent=(d.phase==='recording')?fmt(d.elapsed):'';
  const busy=['joining','recording','processing'].includes(d.phase);
  go.disabled=busy; const upl=document.getElementById('upl'); if(upl) upl.disabled=busy;
  const rb=document.getElementById('retrybtn'); rb.style.display=(d.phase==='error'&&d.retry)?'':'none'; rb.dataset.id=d.retry||'';
  if(prev==='processing'&&d.phase==='done'){setTimeout(()=>location.reload(),1200);}
  prev=d.phase;
  if(['joining','recording','processing'].includes(d.phase)) setTimeout(poll,2500);
}
async function ownRoom(kind){
  const box=document.getElementById('ownbox'); box.hidden=false; box.textContent='Создаю ссылку…';
  try{
    const r=await fetch('/api/own/room',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind})});
    const d=await r.json(); if(!d.ok) throw new Error(d.error||('ошибка '+r.status));
    const plan=kind==='planerka';
    box.innerHTML='<div class=mut></div><div class=own-link><input readonly onclick="this.select()"><button class=btn-ghost>Скопировать</button><a target=_blank rel=noopener>Войти</a></div>';
    box.querySelector('.mut').textContent=plan?'Постоянная ссылка планёрки, одна и та же каждый раз:':'Ссылка для гостей, работает 14 дней:';
    const inp=box.querySelector('input'); inp.value=d.guest; box.querySelector('a').href=d.host;
    box.querySelector('button').onclick=async (e)=>{ try{ await navigator.clipboard.writeText(d.guest); e.target.textContent='Скопировано ✓'; }catch(x){ inp.select(); } };
  }catch(e){ box.textContent='Не получилось: '+e.message; }
}
async function retryRec(id){
  if(!id) return;
  document.querySelectorAll('.retry').forEach(b=>b.disabled=true);
  try{ const d=await (await fetch('/api/meet/retry/'+id,{method:'POST'})).json();
    if(!d.ok){ document.getElementById('mstatus').textContent='Ошибка: '+(d.error||''); document.querySelectorAll('.retry').forEach(b=>b.disabled=false); return; }
  }catch(e){ document.querySelectorAll('.retry').forEach(b=>b.disabled=false); return; }
  window.scrollTo({top:0,behavior:'smooth'}); prev='processing'; poll();
}
poll();
</script>
"""


OWN_BLOCK = """<div class=own>
  <div class=own-top><span class=own-ico><svg viewBox="0 0 24 24"><rect x="3" y="6" width="13" height="12" rx="2"/><path d="M16 10.5 21 7v10l-5-3.5"/></svg></span>
    <div><div class=own-t>Своя видеосвязь</div><div class=own-sub>Ссылка открывается в браузере, запись и расшифровка включаются сами.</div></div></div>
  <div class=row2><button class=own-main onclick="ownRoom('new')"><svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>Новая ссылка на созвон</button><button class=own-ghost onclick="ownRoom('planerka')">Планёрка</button></div>
  <div id=ownbox hidden></div>
</div>"""


@app.get("/")
@require_view
def index():
    cards = ""
    for it in list_items():
        tags = ""
        if os.path.exists(audio_path(it["id"])):
            tags += "<span class='tag a'>🎧 аудио</span>"
        if it.get("transcript"):
            tags += "<span class='tag t'>📝 текст</span>"
        if it.get("tasks"):
            tags += "<span class=tag>✅ %d задач</span>" % len(it["tasks"])
        ppl = people_of(it)
        ppl_txt = ", ".join(ppl[:4]) + (f" +{len(ppl) - 4}" if len(ppl) > 4 else "")
        pl = platform_of(it)
        cards += """<a class=rec href='/t/{id}'>
<div class=ttl>{title}</div>
<div class=meta><span class='plat {pl}'>{pl_name}</span> {created}{dur}</div>
{ppl}<div class=tags>{tags}</div></a>""".format(
            id=html.escape(it["id"]), title=html.escape(it.get("title") or it["id"]),
            created=html.escape(it.get("created", "")), pl=pl, pl_name=PLATFORMS.get(pl, pl),
            dur=(" · ⏱ " + fmt_duration(it.get("duration_sec"))) if it.get("duration_sec") else "",
            ppl=("<div class=ppl>👥 %s</div>" % html.escape(ppl_txt)) if ppl else "",
            tags=tags or "<span class=mut>обработка…</span>")
    grid = ("<div class=grid>" + cards + "</div>") if cards else \
        "<p class=mut>Пока пусто — вставь ссылку выше и нажми «Запустить».</p>"
    failed = failed_recordings()
    failed_html = ("<div class='card failed'><div class=sect><b>Не обработались</b></div>"
                   "<div class=mut style='margin-top:4px'>Запись звонка сохранена, но расшифровка или разбор упали. "
                   "Нажми «Обработать», чтобы попробовать ещё раз.</div>" + "".join(
        "<div class=frow><div><div class=fttl>Созвон %s · %s</div><div class=mut>%s</div></div>"
        "<button class='btn-ghost retry' onclick=\"retryRec('%s')\">↻ Обработать</button></div>" % (
            html.escape(_rec_when(f["id"])), html.escape(fmt_duration(f["dur"])),
            html.escape(f["error"][:160]), html.escape(f["id"])) for f in failed) + "</div>") if failed else ""
    control = CONTROL if VEXA_URL else CONTROL.replace(" или Google Meet", "")
    control = control.replace("__OWN__", OWN_BLOCK if (MEET_URL and MEET_TOKEN) else "")
    body = control + failed_html + "<h2>Записи созвонов</h2>" + grid
    return PAGE.format(title="Scriba", body=body)


def _rec_when(rid):
    m = re.match(r"(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)", rid)
    return f"{m.group(3)}.{m.group(2)}.{m.group(1)} {m.group(4)}:{m.group(5)}" if m else rid


def long_summary_html(it):
    lg = it.get("summary_long") or {}
    if not lg:
        return ("<div class=card><div class=sect><b>Подробное саммари</b></div><p class=mut style='margin:8px 0 0'>"
                "Для этой записи его ещё нет: нажми «↻ Разобрать заново».</p></div>") if it.get("transcript") else ""
    h = ["<p class=lov>%s</p>" % html.escape(lg["overview"])] if lg.get("overview") else []
    for p in lg.get("people") or []:
        name = p.get("name", "")
        h.append("<div class=lp><div class=lpn><span class=lpt>%s</span>"
                 "<button class=pen onclick='peopleEdit(this)' title='Исправить имя'>✎</button></div>%s<ul>%s</ul></div>" % (
            html.escape(name[:1].upper() + name[1:]),
            "<div class=lpa>%s</div>" % html.escape(p["about"]) if p.get("about") else "",
            "".join("<li>%s</li>" % html.escape(x) for x in p.get("points") or [])))
    if lg.get("agreements"):
        h.append("<div class=lp><div class=lpn>Договорились</div><ul>%s</ul></div>"
                 % "".join("<li>%s</li>" % html.escape(x) for x in lg["agreements"]))
    bar = ("<div id=pbar><div class=mut>Саммари перепишется под новые имена. Если дать двум блокам одно имя, они объединятся.</div>"
           "<div style='display:flex;gap:8px;margin-top:10px'>"
           "<button id=psave onclick=peopleSave()>Сохранить имена</button>"
           "<button class=btn-ghost onclick=location.reload()>Отмена</button></div>"
           "<div id=pmsg class=mut style='margin-top:8px'></div></div>") if lg.get("people") else ""
    head = ("<div class=top style='flex-wrap:wrap;row-gap:8px'><div class=sect><b>Подробное саммари</b></div><span class=sp></span>"
            "<div style='display:flex;gap:8px'>"
            + ("<button class=btn-ghost onclick='peopleEdit()' style='padding:8px 13px;font-size:13px'>✎ Имена</button>"
               if lg.get("people") else "")
            + "<button class=btn-ghost id=pdfbtn onclick='pdfToggle()' style='padding:8px 13px;font-size:13px'>Отправить PDF</button></div></div>"
            "<div id=pdfpanel><div class=mut>Бот пришлёт тебе в Telegram короткое саммари и PDF с полным. "
            "Оттуда их можно переслать в любой чат.</div>"
            "<div class=pdfrow><button id=tgbtn onclick='tgSend()'>✈ Прислать в Telegram</button>"
            "<a class='btn-ghost pdfa' href='/download/%s/summary.pdf' download>⬇ Сохранить</a>"
            "<button class=btn-ghost id=sharebtn onclick='pdfShare()' style='display:none'>↗ Поделиться…</button></div>"
            "<div id=pdfmsg class=mut></div></div>" % it["id"])
    return "<div class=card id=longcard>" + head + "".join(h) + bar + "</div>"


@app.get("/t/<tid>")
@require_view
def view(tid):
    tid = safe_id(tid)
    p = os.path.join(DATA, tid + ".json")
    if not os.path.exists(p):
        abort(404)
    it = json.load(open(p, encoding="utf-8"))
    parts = "".join("<span class=chip>%s</span>" % html.escape(x) for x in people_of(it)) \
        or "<span class=mut>Бот не увидел список участников в звонке</span>"
    ment = [n for n in clean_participants(it.get("mentioned", [])) if n.lower() not in {x.lower() for x in people_of(it)}]
    if ment:
        parts += ("<div class=mut style='margin-top:12px;font-size:13px'>Упоминались в разговоре: "
                  + html.escape(", ".join(ment)) + "</div>")
    def _opts(options, cur):
        cur = (cur or "").strip()
        opts = list(options)
        if cur and cur not in opts:
            opts = [cur] + opts
        return "".join("<option%s>%s</option>" % (
            " selected" if o == cur else "", html.escape(o)) for o in opts)

    tasks = it.get("tasks", [])
    tr = []
    for t in tasks:
        tr.append(
            "<tr>"
            "<td><select class=ft-board>{bo}</select></td>"
            "<td><input class=ft-assignee list=emplist value=\"{who}\" placeholder=\"не назначен\"></td>"
            "<td><textarea class=ft-task rows=2>{task}</textarea></td>"
            "<td><input type=date class=ft-deadline value=\"{dl}\"></td>"
            "<td><select class=ft-priority>{po}</select></td>"
            "<td><button class=delx onclick=delRow(this) title=удалить>×</button></td></tr>".format(
                bo=_opts(analyze.BOARDS, t.get("board")), who=html.escape(t.get("assignee", ""), quote=True),
                task=html.escape(t.get("task", "")).replace('"', "&quot;"),
                dl=html.escape(t.get("deadline", "")),
                po=_opts(["высокий", "средний", "низкий"], t.get("priority"))))
    tasks_html = (
        "<datalist id=emplist>" + "".join("<option value='%s'>" % html.escape(n, quote=True) for n in analyze.EMPLOYEES)
        + "</datalist><div class=tscroll><table id=tasktbl><tr><th>Доска</th><th>Ответственный</th><th>Задача</th>"
        "<th>Срок</th><th>Приоритет</th><th></th></tr>" + "".join(tr) + "</table></div>"
        "<div class=top style=margin-top:12px;gap:8px;flex-wrap:wrap>"
        "<button class=btn-ghost onclick=addRow()>+ Задача</button>"
        "<button class=btn-ghost id=savebtn onclick=saveTasks()>Сохранить</button></div>")
    audio_html = ""
    if os.path.exists(audio_path(tid)):
        audio_html = ("<div class=card><div class=sect><b>Аудиозапись</b></div>"
                      "<audio controls preload=none src='/audio/{id}'></audio>"
                      "<div style='margin-top:10px'><a class=dl href='/audio/{id}' download>⬇ Скачать аудио (mp3)</a></div></div>").format(id=tid)
    topics = it.get("topics", [])
    topics_html = ("<div class=card><div class=sect><b>Темы</b></div><div style='margin-top:8px'>"
                   + "".join("<span class=chip>%s</span>" % html.escape(x) for x in topics)
                   + "</div></div>") if topics else ""
    body = """<div class=top><a href='/'>← к записям</a><span class=sp></span><span class=mut>{created}</span></div>
<h1>{title}</h1>
<div style='margin:-4px 0 14px'><span class='plat {pl}'>{pl_name}</span><span class=mut style='font-size:13px'>{dur}</span></div>
<div class=card id=attcard><div class=top><div class=sect><b>Участники</b></div><span class=sp></span>
<button class=btn-ghost onclick='attEdit()' id=attbtn style='padding:8px 13px;font-size:13px'>✎ Кто был</button></div>
<div id=attview style='margin-top:8px'>{parts}</div>
<div id=attedit style='display:none;margin-top:10px'>
<div class=mut>Оставь только тех, кто был на созвоне. Саммари пересоберётся на этот состав, остальные останутся упоминаниями.</div>
<div id=attchips style='margin-top:10px'></div>
<div style='display:flex;gap:8px;margin-top:10px;flex-wrap:wrap'><input id=attin list=attlist placeholder='Добавить имя' style='flex:1 1 180px;padding:10px 12px' onkeydown="if(event.key==='Enter'){{attAdd();}}">
<button class=btn-ghost onclick='attAdd()' style='padding:10px 14px;font-size:14px'>+ Добавить</button></div>
<datalist id=attlist>{att_suggest}</datalist>
<div style='display:flex;gap:8px;margin-top:12px'><button id=attsave onclick='attSave()' style='padding:10px 16px;font-size:14px'>Сохранить и пересобрать</button>
<button class=btn-ghost onclick='location.reload()' style='padding:10px 16px;font-size:14px'>Отмена</button></div>
<div id=attmsg class=mut style='margin-top:8px'></div></div></div>
{audio}
<div class=card><div class=top><div class=sect><b>Саммари</b></div><span class=sp></span><button class=btn-ghost id=rebtn onclick="reanalyze('{id}')" style="padding:8px 13px;font-size:13px">↻ Разобрать заново</button></div><div id=summbox style='margin-top:8px;white-space:pre-wrap'>{summary}</div></div>
{long}
<div class=card><div class=sect><b>Задачи</b></div><div class=tscroll style='margin-top:10px'>{tasks}</div></div>
{topics}
<div class=card><div class=top><div class=sect><b>Полная расшифровка</b></div><span class=sp></span>
<a class=dl href='/download/{id}/transcript.txt'>⬇ Текст (.txt)</a>
<a class=dl href='/download/{id}/report.txt'>⬇ Документ целиком</a></div>
<pre style='margin-top:12px'>{transcript}</pre></div>
<script>
async function reanalyze(id){{
  const b=document.getElementById('rebtn'); b.disabled=true; b.textContent='Разбираю…';
  document.getElementById('summbox').textContent='⏳ Анализирую через ИИ… (2-4 минуты)';
  try{{ await fetch('/api/meet/reanalyze/'+id,{{method:'POST'}}); }}catch(e){{}}
  const t=setInterval(async()=>{{ let d; try{{ d=await (await fetch('/api/meet/status')).json(); }}catch(e){{ return; }}
    if(d.phase==='done'){{ clearInterval(t); location.reload(); }}
    else if(d.phase==='error'){{ clearInterval(t); document.getElementById('summbox').textContent='Ошибка: '+(d.error||''); b.disabled=false; b.textContent='↻ Разобрать заново'; }}
  }}, 3000);
}}
var BOARDS={boards_js}, PRIOS=['высокий','средний','низкий'], TID='{id}';
function _opt(a,c){{return a.map(function(o){{return '<option'+(o===c?' selected':'')+'>'+o+'</option>';}}).join('');}}
function addRow(){{
  var tb=document.getElementById('tasktbl'); var tr=tb.insertRow(-1);
  tr.innerHTML='<td><select class=ft-board>'+_opt(BOARDS,BOARDS[0])+'</select></td>'+
   '<td><input class=ft-assignee list=emplist placeholder="не назначен"></td>'+
   '<td><textarea class=ft-task rows=2></textarea></td><td><input type=date class=ft-deadline></td>'+
   '<td><select class=ft-priority>'+_opt(PRIOS,'средний')+'</select></td>'+
   '<td><button class=delx onclick=delRow(this)>×</button></td>';
}}
function delRow(b){{ b.closest('tr').remove(); }}
var ATT={att_js};
function attDraw(){{
  var box=document.getElementById('attchips');
  box.innerHTML=ATT.length?'':'<span class=mut>Никого — добавь участников ниже.</span>';
  ATT.forEach(function(n,i){{
    var c=document.createElement('span'); c.className='chip'; c.textContent=n+' ';
    var x=document.createElement('button'); x.className='pen'; x.textContent='×'; x.title='Убрать';
    x.onclick=function(){{ ATT.splice(i,1); attDraw(); }};
    c.appendChild(x); box.appendChild(c);
  }});
}}
function attEdit(){{
  document.getElementById('attview').style.display='none'; document.getElementById('attbtn').style.display='none';
  document.getElementById('attedit').style.display='block'; attDraw(); document.getElementById('attin').focus();
}}
function attAdd(){{
  var i=document.getElementById('attin'), v=i.value.replace(/[ ]+/g,' ').trim();
  if(v && !ATT.some(function(n){{ return n.toLowerCase()===v.toLowerCase(); }})) ATT.push(v);
  i.value=''; attDraw(); i.focus();
}}
async function attSave(){{
  if(document.getElementById('attin').value.trim()) attAdd();
  var msg=document.getElementById('attmsg'), b=document.getElementById('attsave');
  if(!ATT.length){{ msg.textContent='Добавь хотя бы одного участника.'; return; }}
  b.disabled=true; b.textContent='Пересобираю…'; msg.textContent='Пересобираю саммари на этот состав, обычно 2–4 минуты.';
  try{{
    var r=await fetch('/api/meet/attendees/'+TID,{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{names:ATT}})}});
    var d=await r.json(); if(!d.ok) throw new Error(d.error||('ошибка '+r.status));
  }}catch(e){{ msg.textContent='Не получилось: '+e.message; b.disabled=false; b.textContent='Сохранить и пересобрать'; return; }}
  var t=setInterval(async function(){{
    var d; try{{ d=await (await fetch('/api/meet/status')).json(); }}catch(e){{ return; }}
    if(d.phase==='done'){{ clearInterval(t); location.reload(); }}
    else if(d.phase==='error'){{ clearInterval(t); msg.textContent='Состав сохранён, но пересборка упала: '+(d.error||''); b.disabled=false; b.textContent='Сохранить и пересобрать'; }}
  }},3000);
}}
var PDFFILE=null, PDFJOB=null, PDFNAME={pdf_name_js};
function canShareFiles(){{
  try{{ return !!(navigator.canShare && navigator.canShare({{files:[new File(['x'],'a.pdf',{{type:'application/pdf'}})]}})); }}catch(e){{ return false; }}
}}
function pdfPrep(){{
  if(!PDFJOB) PDFJOB=fetch('/download/'+TID+'/summary.pdf').then(function(r){{
    if(!r.ok) throw new Error('ошибка '+r.status);
    return r.blob();
  }}).then(function(b){{ PDFFILE=new File([b], PDFNAME, {{type:'application/pdf'}}); return PDFFILE; }})
    .catch(function(e){{ PDFJOB=null; throw e; }});
  return PDFJOB;
}}
function pdfToggle(){{
  var p=document.getElementById('pdfpanel'), sb=document.getElementById('sharebtn');
  if(!p.classList.toggle('open') || !canShareFiles()) return;
  sb.style.display='';
  if(PDFFILE) return;
  sb.disabled=true;
  pdfPrep().then(function(){{ sb.disabled=false; }}).catch(function(){{ sb.style.display='none'; }});
}}
async function tgSend(){{
  var b=document.getElementById('tgbtn'), msg=document.getElementById('pdfmsg');
  b.disabled=true; b.textContent='Отправляю…'; msg.textContent='';
  try{{
    var r=await fetch('/api/meet/telegram/'+TID,{{method:'POST'}}), d=await r.json();
    if(!d.ok) throw new Error(d.error||('ошибка '+r.status));
    b.textContent='✓ Отправлено'; msg.textContent='Саммари и PDF у тебя в Telegram.';
    setTimeout(function(){{ b.disabled=false; b.textContent='✈ Прислать в Telegram'; }},4000);
  }}catch(e){{ b.disabled=false; b.textContent='✈ Прислать в Telegram'; msg.textContent='Не отправилось: '+e.message; }}
}}
async function pdfShare(){{
  var msg=document.getElementById('pdfmsg'), f=PDFFILE;
  if(!f){{ msg.textContent='PDF ещё готовится, секунду…'; return; }}
  msg.textContent='';
  try{{ await navigator.share({{files:[f]}}); }}
  catch(e){{ if(e.name!=='AbortError') msg.textContent='Не открылось меню «Поделиться»: '+e.message; }}
}}
function peopleEdit(btn){{
  var card=document.getElementById('longcard');
  if(!card.classList.contains('edit')){{
    card.classList.add('edit');
    card.querySelectorAll('.lpt').forEach(function(t){{
      var i=document.createElement('input'); i.className='lpi'; i.value=t.textContent;
      i.onkeydown=function(e){{ if(e.key==='Enter') peopleSave(); }};
      t.replaceWith(i);
    }});
  }}
  var f=(btn && btn.parentNode.querySelector('.lpi')) || card.querySelector('.lpi');
  if(f){{ f.focus(); f.select(); }}
}}
async function peopleSave(){{
  var names=[].map.call(document.querySelectorAll('#longcard .lpi'), function(i){{ return i.value.trim(); }});
  var msg=document.getElementById('pmsg'), b=document.getElementById('psave');
  if(names.some(function(n){{ return !n; }})){{ msg.textContent='Имя не может быть пустым'; return; }}
  b.disabled=true; b.textContent='Переписываю саммари…'; msg.textContent='Обычно 10–30 секунд';
  try{{
    var r=await fetch('/api/meet/people/'+TID,{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{names:names}})}});
    var d=await r.json(); if(!d.ok) throw new Error(d.error||('ошибка '+r.status));
    if(d.rewritten===false){{ msg.textContent='Имена заменил, но переписать текст модель не успела — нажми «✎ Имена» и сохрани ещё раз чуть позже.'; setTimeout(function(){{ location.reload(); }},3500); return; }}
    location.reload();
  }}catch(e){{ msg.textContent='Не получилось: '+e.message; b.disabled=false; b.textContent='Сохранить имена'; }}
}}
function collect(){{
  var out=[]; document.querySelectorAll('#tasktbl tr').forEach(function(r){{
    var ti=r.querySelector('.ft-task'); if(!ti) return;
    out.push({{board:r.querySelector('.ft-board').value, assignee:r.querySelector('.ft-assignee').value,
      task:ti.value, deadline:r.querySelector('.ft-deadline').value, priority:r.querySelector('.ft-priority').value}});
  }}); return out;
}}
async function saveTasks(){{
  var b=document.getElementById('savebtn'); b.textContent='Сохраняю…';
  await fetch('/api/meet/tasks/'+TID,{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{tasks:collect()}})}});
  b.textContent='Сохранено ✓'; setTimeout(function(){{b.textContent='Сохранить';}},1500);
}}
</script>""".format(
        created=html.escape(it.get("created", "")), title=html.escape(it.get("title") or tid),
        parts=parts, audio=audio_html, summary=html.escape(it.get("summary", "") or "—"), long=long_summary_html(it),
        pl=platform_of(it), pl_name=PLATFORMS.get(platform_of(it), platform_of(it)),
        dur=("⏱ длительность " + fmt_duration(it.get("duration_sec"))) if it.get("duration_sec") else "",
        tasks=tasks_html, topics=topics_html, id=tid, pdf_name_js=json.dumps(pdf_name(it), ensure_ascii=False),
        att_js=json.dumps(people_of(it), ensure_ascii=False),
        att_suggest="".join("<option value='%s'>" % html.escape(n, quote=True) for n in _att_suggest(it)),
        boards_js=json.dumps(analyze.BOARDS, ensure_ascii=False),
        transcript=html.escape(it.get("transcript", "") or "—"))
    return PAGE.format(title=it.get("title") or "Встреча", body=body)


def _report_text(it):
    L = [it.get("title", "Планёрка"), it.get("created", ""),
         "ПЛАТФОРМА: " + PLATFORMS.get(platform_of(it), platform_of(it))]
    if it.get("duration_sec"):
        L.append("ДЛИТЕЛЬНОСТЬ: " + fmt_duration(it["duration_sec"]))
    L.append("")
    ppl = people_of(it)
    if ppl:
        L += ["УЧАСТНИКИ: " + ", ".join(ppl), ""]
    ment = [n for n in clean_participants(it.get("mentioned", [])) if n.lower() not in {x.lower() for x in ppl}]
    if ment:
        L += ["УПОМИНАЛИСЬ В РАЗГОВОРЕ: " + ", ".join(ment), ""]
    if it.get("summary"):
        L += ["САММАРИ:", it["summary"], ""]
    lg = it.get("summary_long") or {}
    if lg:
        L.append("ПОДРОБНОЕ САММАРИ:")
        if lg.get("overview"):
            L += [lg["overview"], ""]
        for p in lg.get("people") or []:
            name = p.get("name", "")
            L.append(name[:1].upper() + name[1:] + (" — " + p["about"] if p.get("about") else ""))
            L += ["  • " + x for x in p.get("points") or []] + [""]
        if lg.get("agreements"):
            L += ["Договорились:"] + ["  • " + x for x in lg["agreements"]] + [""]
    if it.get("tasks"):
        L.append("ЗАДАЧИ:")
        for i, t in enumerate(it["tasks"], 1):
            L.append("%d. [%s] %s — %s (срок %s, %s)" % (
                i, t.get("board", ""), t.get("assignee", ""), t.get("task", ""),
                t.get("deadline", ""), t.get("priority", "")))
        L.append("")
    L += ["РАСШИФРОВКА:", it.get("transcript", "") or ""]
    return "\n".join(L)


PDF_CSS = """
@page { size: A4; margin: 16mm 16mm 18mm; }
body { margin: 0; font-family: "Liberation Sans", "DejaVu Sans", Arial, sans-serif; color: #1b2230; font-size: 10.5pt; line-height: 1.5; }
.kicker { color: #3f6fe0; font-size: 8pt; font-weight: 700; letter-spacing: .09em; text-transform: uppercase; }
h1 { font-size: 19pt; line-height: 1.2; margin: 4px 0 5px; }
.meta { color: #667085; font-size: 9.5pt; }
.accent { width: 44px; height: 3px; border-radius: 2px; background: #3f6fe0; margin: 12px 0 4px; }
h2 { font-size: 8.5pt; color: #667085; letter-spacing: .08em; text-transform: uppercase; margin: 18px 0 7px;
     padding-bottom: 4px; border-bottom: 1px solid #e4e7ec; break-after: avoid; }
p { margin: 0 0 6px; }
.chips span { display: inline-block; border: 1px solid #d0d5dd; border-radius: 20px; padding: 2px 10px; margin: 0 5px 5px 0; font-size: 9.5pt; }
.person { margin-top: 12px; }
.pn { font-weight: 700; font-size: 11.5pt; break-after: avoid; }
.pa { color: #667085; font-size: 9.5pt; margin-top: 1px; break-after: avoid; }
ul { margin: 5px 0 0; padding-left: 17px; }
li { margin: 3px 0; break-inside: avoid; }
table { width: 100%; border-collapse: collapse; font-size: 9.5pt; }
th { text-align: left; color: #667085; font-weight: 700; font-size: 8pt; text-transform: uppercase; letter-spacing: .05em; }
td, th { border-bottom: 1px solid #e4e7ec; padding: 5px 6px 5px 0; vertical-align: top; }
"""
PDF_FOOTER = ("<div style='width:100%;text-align:center;font-size:8px;color:#98a2b3;"
              "font-family:Liberation Sans,DejaVu Sans,sans-serif'>стр. <span class=pageNumber></span> из "
              "<span class=totalPages></span></div>")
_pdf_lock = threading.Lock()


def pdf_name(it):
    return re.sub(r'[\\/:*?"<>|]+', "-", it.get("title") or it.get("id", "саммари")).strip() + ".pdf"


def summary_pdf_html(it):
    e = html.escape
    created = _ru_date(it.get("created", ""))
    meta = [created if created not in (it.get("title") or "") else "", PLATFORMS.get(platform_of(it), platform_of(it))]
    if it.get("duration_sec"):
        meta.append(fmt_duration(it["duration_sec"]))
    b = ["<div class=kicker>Саммари встречи</div><h1>%s</h1><div class=meta>%s</div><div class=accent></div>"
         % (e(it.get("title") or it["id"]), e(" · ".join(x for x in meta if x)))]
    ppl = people_of(it)
    if ppl:
        b.append("<h2>Участники</h2><div class=chips>%s</div>" % "".join("<span>%s</span>" % e(n) for n in ppl))
    if it.get("summary"):
        b.append("<h2>Коротко</h2><p>%s</p>" % e(it["summary"]))
    lg = it.get("summary_long") or {}
    if lg:
        b.append("<h2>Подробно</h2>")
        if lg.get("overview"):
            b.append("<p>%s</p>" % e(lg["overview"]))
        for p in lg.get("people") or []:
            name = p.get("name", "")
            b.append("<div class=person><div class=pn>%s</div>%s<ul>%s</ul></div>" % (
                e(name[:1].upper() + name[1:]), "<div class=pa>%s</div>" % e(p["about"]) if p.get("about") else "",
                "".join("<li>%s</li>" % e(x) for x in p.get("points") or [])))
        if lg.get("agreements"):
            b.append("<h2>Договорились</h2><ul>%s</ul>" % "".join("<li>%s</li>" % e(x) for x in lg["agreements"]))
    tasks = [t for t in it.get("tasks") or [] if str(t.get("task") or "").strip()]
    if tasks:
        b.append("<h2>Задачи</h2><table><tr><th>Кто</th><th>Что сделать</th><th>Срок</th></tr>%s</table>" % "".join(
            "<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (e(t.get("assignee", "")), e(t.get("task", "")),
                                                            e(_ru_date(t.get("deadline", "")) or "не указан"))
            for t in tasks))
    return ("<!DOCTYPE html><html lang=ru><head><meta charset=utf-8><style>%s</style></head><body>%s</body></html>"
            % (PDF_CSS, "".join(b)))


def _ru_date(s):
    """2026-09-28 09:34 -> 28.09.2026 09:34; не дата — как есть."""
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)(.*)$", s or "")
    return f"{m.group(3)}.{m.group(2)}.{m.group(1)}{m.group(4)}" if m else (s or "")


def build_pdf(tid):
    """PDF саммари через Chrome на сервере; готовый файл пересобираем, только если запись или шаблон изменились."""
    src = os.path.join(DATA, tid + ".json")
    out_dir = os.path.join(DATA, "pdf")
    out = os.path.join(out_dir, tid + ".pdf")
    fresh = lambda: os.path.exists(out) and os.path.getmtime(out) >= max(os.path.getmtime(src), os.path.getmtime(__file__))
    if fresh():
        return out
    with _pdf_lock:
        if fresh():
            return out
        from playwright.sync_api import sync_playwright
        os.makedirs(out_dir, exist_ok=True)
        page_html = summary_pdf_html(json.load(open(src, encoding="utf-8")))
        with sync_playwright() as p:
            br = p.chromium.launch(channel="chrome", headless=True, args=["--no-sandbox"])
            try:
                pg = br.new_page()
                pg.set_content(page_html, wait_until="load")
                pg.pdf(path=out + ".tmp", format="A4", print_background=True, prefer_css_page_size=True,
                       display_header_footer=True, header_template="<span></span>", footer_template=PDF_FOOTER)
            finally:
                br.close()
        os.replace(out + ".tmp", out)
    return out


def _tg_visible_len(text):
    """Длина так, как считает Telegram: видимый текст в единицах UTF-16 (эмодзи — две)."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)).encode("utf-16-le")) // 2


def tg_send_summary(tid):
    """в Telegram одним сообщением: PDF с полным саммари, в подписи — шапка и короткое саммари."""
    import requests
    if not (TG_TOKEN and TG_CHAT):
        raise RuntimeError("бот Telegram не настроен: нет TG_BOT_TOKEN или TG_CHAT_ID в meet.env")
    it = json.load(open(os.path.join(DATA, tid + ".json"), encoding="utf-8"))
    path = build_pdf(tid)
    e = html.escape
    meta = [PLATFORMS.get(platform_of(it), platform_of(it))]
    if it.get("duration_sec"):
        meta.append(fmt_duration(it["duration_sec"]))
    head = "<b>%s</b>\n%s" % (e(it.get("title") or tid), e(" · ".join(meta)))
    if people_of(it):
        head += "\n👥 " + e(", ".join(people_of(it)))
    link = "\n\n<a href=\"%s/t/%s\">Открыть в дашборде</a>" % (PUBLIC_URL, tid)
    api = "https://api.telegram.org/bot%s/" % TG_TOKEN

    def call(method, **kw):
        r = requests.post(api + method, timeout=90, **kw)
        d = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if not d.get("ok"):
            raise RuntimeError("Telegram: %s" % (d.get("description") or r.status_code))

    with open(path, "rb") as fh:  # одно сообщение: PDF и комментарий к нему всегда вместе
        call("sendDocument", data={"chat_id": TG_CHAT, "caption": tg_caption(head, it.get("summary", ""), link),
                                   "parse_mode": "HTML"},
             files={"document": (pdf_name(it), fh, "application/pdf")})


def tg_caption(head, summary, link, limit=1010):
    """Подпись к PDF в лимит Telegram (1024 знака): шапка + короткое саммари; не влезает — убираем
    последние предложения целиком и отсылаем к PDF."""
    sents = [x for x in re.split(r"(?<=[.!?…])\s+", (summary or "").strip()) if x]
    tail = ""
    while True:
        body = " ".join(sents) + tail
        cap = head + ("\n\n" + html.escape(body) if body.strip() else "") + link
        if _tg_visible_len(cap) <= limit:
            return cap
        if len(sents) > 1:
            sents.pop()
            tail = " Подробнее в PDF."
            continue
        room = limit - _tg_visible_len(head + link) - 30
        return head + ("\n\n" + html.escape(sents[0][:max(room, 0)].rstrip() + "… Подробнее в PDF.") if sents else "") + link


def _tg_auto(tid):
    """После каждого созвона — саммари в Telegram; сбой отправки не ломает обработку."""
    try:
        tg_send_summary(tid)
        print(f"[tg] саммари {tid} отправлено", flush=True)
    except Exception as ex:
        print(f"[tg] саммари {tid} не отправилось: {ex}", flush=True)


def _load(tid):
    p = os.path.join(DATA, safe_id(tid) + ".json")
    if not os.path.exists(p):
        abort(404)
    return json.load(open(p, encoding="utf-8"))


@app.post("/api/meet/telegram/<tid>")
@require_view
def meet_telegram(tid):
    tid = safe_id(tid)
    _load(tid)
    try:
        tg_send_summary(tid)
    except Exception as ex:
        return jsonify({"ok": False, "error": str(ex)}), 502
    return jsonify({"ok": True})


@app.get("/download/<tid>/summary.pdf")
@require_view
def download_pdf(tid):
    tid = safe_id(tid)
    it = _load(tid)
    try:
        path = build_pdf(tid)
    except Exception as e:
        return Response("PDF не собрался: %s" % e, status=500, mimetype="text/plain; charset=utf-8")
    from urllib.parse import quote
    resp = make_response(open(path, "rb").read())
    resp.headers["Content-Type"] = "application/pdf"
    resp.headers["Content-Disposition"] = "attachment; filename=summary.pdf; filename*=UTF-8''" + quote(pdf_name(it))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/download/<tid>/transcript.txt")
@require_view
def dl_transcript(tid):
    it = _load(tid)
    return Response(it.get("transcript", "") or "", mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=transcript_%s.txt" % safe_id(tid)})


@app.get("/download/<tid>/report.txt")
@require_view
def dl_report(tid):
    it = _load(tid)
    return Response(_report_text(it), mimetype="text/plain; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=planerka_%s.txt" % safe_id(tid)})


@app.get("/audio/<tid>")
@require_view
def audio(tid):
    tid = safe_id(tid)
    if not os.path.exists(audio_path(tid)):
        abort(404)
    return send_from_directory(DATA, tid + ".mp3", mimetype="audio/mpeg")


@app.post("/api/meet/start")
@require_view
def meet_start():
    data = request.get_json(silent=True) or {}
    link = (data.get("link") or "").strip()
    provider = link_provider(link)
    if provider == "zoom":
        return jsonify({"ok": False, "error": "Zoom не пускает ботов: у него встроенная защита, отключить её нельзя. Включи запись в самом Zoom и загрузи файл через «+ Аудиофайл»"}), 400
    if provider not in ("telemost", "google_meet"):
        return jsonify({"ok": False, "error": "нужна ссылка Телемоста или Google Meet"}), 400
    if provider != "telemost" and not (VEXA_URL and VEXA_KEY):
        return jsonify({"ok": False, "error": "Vexa не настроена (VEXA_API_URL/KEY)"}), 503
    with job_lock:
        if job["phase"] in ("joining", "recording", "processing"):
            return jsonify({"ok": False, "error": "уже идёт встреча"}), 409
    target = run_meeting if provider == "telemost" else run_vexa_meeting
    threading.Thread(target=target, args=(link,), daemon=True).start()
    return jsonify({"ok": True, "provider": provider})


@app.post("/api/meet/upload")
@require_view
def meet_upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "нет файла"}), 400
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in (".wav", ".mp3", ".m4a", ".aac", ".ogg", ".webm", ".mp4", ".flac"):
        return jsonify({"ok": False, "error": "поддерживаются WAV/MP3 (и др. аудио)"}), 400
    with job_lock:
        if job["phase"] in ("joining", "recording", "processing"):
            return jsonify({"ok": False, "error": "уже идёт обработка"}), 409
        job.update(phase="processing", link="файл: " + f.filename, folder=None,
                   participants=[], started=time.time(), error="", last_id=None)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = os.path.join(REC, ts)
    os.makedirs(folder, exist_ok=True)
    src = os.path.join(folder, "upload" + ext)
    f.save(src)
    threading.Thread(target=run_upload, args=(folder, src), daemon=True).start()
    return jsonify({"ok": True})


def run_reanalyze(tid):
    try:
        p = os.path.join(DATA, tid + ".json")
        it = json.load(open(p, encoding="utf-8"))
        with job_lock:
            job.update(phase="processing", link="переразбор", folder=None,
                       participants=[], started=time.time(), error="", last_id=None)
        res = {}
        for attempt in range(3):
            try:
                res = analyze.analyze(it.get("transcript", ""), _meeting_date(tid), people_hints(it),
                                      closed=bool(it.get("attendees")))
                if res.get("summary") or res.get("tasks"):
                    break
            except Exception as e:
                res = {"error": str(e)}
                time.sleep(30)
        it["summary"] = res.get("summary") or it.get("summary", "")
        it["summary_long"] = res.get("summary_long") or it.get("summary_long", {})
        it["participants"], it["transcript"] = apply_guest_names(res.get("guest_names"), it.get("participants"),
                                                                 it.get("transcript", ""))
        if res.get("kind"):
            it["kind"] = res["kind"]
            m = re.match(r"^.*? (\d\d\.\d\d\.\d{4} \d\d:\d\d)$", it.get("title") or "")
            if m:
                it["title"] = res["kind"] + " " + m.group(1)
        it["tasks"] = res.get("tasks") or it.get("tasks", [])
        it["mentioned"] = [n for n in clean_participants(res.get("participants"))
                           if n.lower() not in {x.lower() for x in people_of(it)}] or it.get("mentioned", [])
        it["topics"] = res.get("topics") or it.get("topics", [])
        it["responsibilities"] = res.get("responsibilities") or it.get("responsibilities", [])
        json.dump(it, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
        with job_lock:
            job.update(phase="done", last_id=tid)
    except Exception as e:
        with job_lock:
            job.update(phase="error", error=str(e))


@app.post("/api/meet/reanalyze/<tid>")
@require_view
def meet_reanalyze(tid):
    tid = safe_id(tid)
    if not os.path.exists(os.path.join(DATA, tid + ".json")):
        abort(404)
    with job_lock:
        if job["phase"] in ("joining", "recording", "processing"):
            return jsonify({"ok": False, "error": "уже идёт обработка"}), 409
    threading.Thread(target=run_reanalyze, args=(tid,), daemon=True).start()
    return jsonify({"ok": True})


_people_lock = threading.Lock()


def _att_suggest(it):
    names = list(analyze.EMPLOYEES) + [p.get("name", "") for p in (it.get("summary_long") or {}).get("people") or []]
    names += clean_participants(it.get("mentioned", [])) + people_of(it)
    return [n for n in dict.fromkeys(n.strip() for n in names) if n and not _ROLE_RE.match(n)]


@app.post("/api/meet/attendees/<tid>")
@require_view
def meet_attendees(tid):
    """Пользователь задаёт точный состав созвона — саммари пересобирается только на этих людей."""
    tid = safe_id(tid)
    p = os.path.join(DATA, tid + ".json")
    if not os.path.exists(p):
        abort(404)
    names = (request.get_json(silent=True) or {}).get("names")
    if not isinstance(names, list):
        return jsonify({"ok": False, "error": "нет списка"}), 400
    names = list(dict.fromkeys(n for n in (re.sub(r"\s+", " ", str(x or "")).strip()[:60] for x in names) if n))[:20]
    if not names:
        return jsonify({"ok": False, "error": "добавь хотя бы одного участника"}), 400
    with job_lock:
        if job["phase"] in ("joining", "recording", "processing"):
            return jsonify({"ok": False, "error": "сейчас идёт другая обработка, попробуй через пару минут"}), 409
    with _people_lock:
        it = json.load(open(p, encoding="utf-8"))
        it["attendees"] = names
        it["confirmed"] = names
        json.dump(it, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    threading.Thread(target=run_reanalyze, args=(tid,), daemon=True).start()
    return jsonify({"ok": True})
_ROLE_RE = re.compile(r"^(участни|ведущ|психолог|модератор|фасилитатор|гость|спикер|организатор|куратор|наставни|кандидат)", re.I)


@app.post("/api/meet/people/<tid>")
@require_view
def meet_people(tid):
    """Пользователь поправил имена в подробном саммари — модель переписывает оба саммари под новые имена."""
    tid = safe_id(tid)
    p = os.path.join(DATA, tid + ".json")
    if not os.path.exists(p):
        abort(404)
    names = (request.get_json(silent=True) or {}).get("names")
    with _people_lock:
        it = json.load(open(p, encoding="utf-8"))
        lg = it.get("summary_long") or {}
        if not isinstance(names, list) or len(names) != len(lg.get("people") or []):
            return jsonify({"ok": False, "error": "саммари уже изменилось — обнови страницу"}), 409
        names = [re.sub(r"\s+", " ", str(n or "")).strip()[:60] for n in names]
        if not all(names):
            return jsonify({"ok": False, "error": "имя не может быть пустым"}), 400
        old_list = [str(p.get("name", "")) for p in lg.get("people") or []]
        old_names = {n.lower() for n in old_list}
        if it.get("attendees"):
            ren = {o.lower(): n for o, n in zip(old_list, names)}
            it["attendees"] = list(dict.fromkeys(ren.get(a.lower(), a) for a in it["attendees"]))
        summary, lg, rewritten = analyze.rename_people(it.get("summary", ""), lg, names)
        it["summary"], it["summary_long"] = summary, lg
        # имена пользователя храним как есть: «Анна» (ведущий) не достраиваем до фамилии из команды
        keep = [n for n in it.get("confirmed") or [] if n.lower() not in old_names]
        it["confirmed"] = list(dict.fromkeys(keep + [n for n in names if not _ROLE_RE.match(n)]))
        json.dump(it, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    return jsonify({"ok": True, "rewritten": rewritten})


@app.post("/api/meet/tasks/<tid>")
@require_view
def save_tasks(tid):
    tid = safe_id(tid)
    p = os.path.join(DATA, tid + ".json")
    if not os.path.exists(p):
        abort(404)
    data = request.get_json(silent=True) or {}
    it = json.load(open(p, encoding="utf-8"))
    it["tasks"] = data.get("tasks", it.get("tasks", []))
    json.dump(it, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    return jsonify({"ok": True})


@app.get("/api/meet/meta")
@require_view
def meet_meta():
    return jsonify({"boards": analyze.BOARDS, "employees": analyze.EMPLOYEES})


ingest_lock = threading.Lock()


def _ingest_ok():
    got = request.headers.get("Authorization", "").replace("Bearer ", "", 1).strip()
    return bool(MEET_INGEST_TOKEN and got and hmac.compare_digest(got.encode("utf-8"), MEET_INGEST_TOKEN.encode("utf-8")))


def run_ingest(folder, src, participants):
    """По одной записи и только когда бот не занят: очередь общая с ботами Телемоста и Vexa."""
    with ingest_lock:
        while True:
            with job_lock:
                if job["phase"] not in ("joining", "recording", "processing"):
                    job.update(phase="processing", link=PLATFORMS["meet"], folder=folder,
                               participants=participants, started=time.time(), error="", last_id=None)
                    break
            time.sleep(20)
        try:
            wav = os.path.join(folder, "call.wav")
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", src,
                            "-ac", "1", "-ar", "16000", wav], check=True)
            process_folder(folder, wav, participants, platform="meet")
        except Exception as e:
            if not os.path.exists(os.path.join(folder, "failed.json")):
                json.dump({"error": str(e), "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M")},
                          open(os.path.join(folder, "failed.json"), "w", encoding="utf-8"), ensure_ascii=False)
            with job_lock:
                job.update(phase="error", error=str(e))


@app.post("/api/meet/ingest")
def meet_ingest():
    """Звонилка (meet/) сдаёт звук созвона, разметку «кто говорит» и состав. Ключ — MEET_INGEST_TOKEN."""
    if not _ingest_ok():
        abort(403)
    f = request.files.get("audio")
    if not f:
        return jsonify({"ok": False, "error": "нет звука"}), 400
    try:
        meeting = json.loads(request.form.get("meeting") or "{}")
        speakers = json.loads(request.form.get("speakers") or "{}")
    except ValueError:
        return jsonify({"ok": False, "error": "meeting/speakers не JSON"}), 400
    ts = re.sub(r"[^0-9_]", "", str(meeting.get("ended") or ""))[:15] or datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    tid, n = ts, 1
    while os.path.exists(os.path.join(REC, tid)):
        n += 1
        tid = f"{ts}_{n}"
    folder = os.path.join(REC, tid)
    os.makedirs(folder)
    ext = os.path.splitext(f.filename or "")[1].lower()
    src = os.path.join(folder, "meet" + (ext if ext in (".m4a", ".wav", ".mp3", ".ogg") else ".m4a"))
    f.save(src)
    meeting["external_id"] = request.form.get("external_id", "")
    meeting["provider"] = "meet"
    json.dump(meeting, open(os.path.join(folder, "meeting.json"), "w", encoding="utf-8"), ensure_ascii=False)
    json.dump(speakers, open(os.path.join(folder, "speakers.json"), "w", encoding="utf-8"), ensure_ascii=False)
    threading.Thread(target=run_ingest, args=(folder, src, meeting.get("participants") or []), daemon=True).start()
    return jsonify({"ok": True, "id": tid})


@app.get("/api/meet/ingest/<tid>")
def meet_ingest_status(tid):
    if not _ingest_ok():
        abort(403)
    if not re.fullmatch(r"[0-9_]+", tid):
        abort(404)
    card = os.path.join(DATA, tid + ".json")
    if os.path.exists(card):
        return jsonify({"status": "done", "item": json.load(open(card, encoding="utf-8"))})
    failed = os.path.join(REC, tid, "failed.json")
    if os.path.exists(failed):
        try:
            err = json.load(open(failed, encoding="utf-8")).get("error", "")
        except Exception:
            err = "ошибка обработки"
        return jsonify({"status": "failed", "error": err})
    if not os.path.isdir(os.path.join(REC, tid)):
        abort(404)
    return jsonify({"status": "processing"})


@app.post("/api/own/room")
@require_view
def own_room():
    """Ссылка на созвон в своей видеосвязи: новая на 14 дней или постоянная планёрки."""
    import requests
    if not (MEET_URL and MEET_TOKEN):
        return jsonify({"ok": False, "error": "видеосвязь не настроена: MEET_PUBLIC_URL и MEET_TOKEN в .env"}), 503
    kind = (request.get_json(silent=True) or {}).get("kind")
    body = {"by": "dashboard", "days": 14, "title": ""}
    if kind == "planerka":
        body.update(code="planerka", days=3650, title="Планёрка")
    try:
        r = requests.post(MEET_URL + "/m/api/rooms", json=body, timeout=20,
                          headers={"Authorization": "Bearer " + MEET_TOKEN})
        d = r.json()
    except Exception as ex:
        return jsonify({"ok": False, "error": "видеосвязь не ответила: %s" % type(ex).__name__}), 502
    if r.status_code != 200 or not d.get("guest"):
        return jsonify({"ok": False, "error": d.get("error") or "ссылка не создалась"}), 502
    return jsonify({"ok": True, "guest": d["guest"], "host": d["host"]})


@app.post("/api/meet/retry/<rid>")
@require_view
def meet_retry(rid):
    rid = safe_id(rid)
    folder = os.path.join(REC, rid)
    if not os.path.exists(os.path.join(folder, "call.wav")):
        abort(404)
    with job_lock:
        if job["phase"] in ("joining", "recording", "processing"):
            return jsonify({"ok": False, "error": "уже идёт обработка"}), 409
        job.update(phase="processing", link="повтор", folder=folder, participants=[],
                   started=time.time(), error="", last_id=None)
    threading.Thread(target=run_retry, args=(folder,), daemon=True).start()
    return jsonify({"ok": True})


@app.get("/api/meet/status")
@require_view
def meet_status():
    with job_lock:
        folder = job.get("folder") or ""
        retry = os.path.basename(folder) if (job["phase"] == "error" and folder
                                             and os.path.exists(os.path.join(folder, "failed.json"))) else ""
        return jsonify({"phase": job["phase"], "error": job["error"], "note": job.get("note", ""), "retry": retry,
                        "participants": job["participants"],
                        "elapsed": int(time.time() - job["started"]) if job["started"] else 0})


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "items": len(list_items())})


if __name__ == "__main__":
    _resume_vexa()  # только в самом сервисе, не при импорте из скриптов
    if not VIEW_PASSWORD:
        sys.exit("Задайте VIEW_PASSWORD в .env: без пароля дашборд не запускается.")
    app.run(host=os.environ.get("BIND", "127.0.0.1"), port=int(os.environ.get("PORT", "8770")), threaded=True)
