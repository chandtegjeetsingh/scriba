#!/usr/bin/env python3
"""Серверный бот-секретарь: заходит в видеозвонок по ссылке (headless под Xvfb),
показывает аватар-каплю (фейк-камера), микрофон выключен, пишет звук (PulseAudio -> ffmpeg),
сам ловит конец звонка и отдаёт wav для транскрипции.

Провайдер определяется по ссылке: Яндекс Телемост или Zoom (веб-клиент).
Окружение готовит run_serverbot.sh (Xvfb + pulse null-sink 'botsink').
"""
import re
import sys
import os
import time
import json
import signal
import subprocess
from urllib.parse import urlparse, parse_qs
from playwright.sync_api import sync_playwright

URL = sys.argv[1]
NAME = os.environ.get("BOT_NAME", "Бот-секретарь")
OUTDIR = os.environ.get("BOT_OUT", "/data/recordings")
os.makedirs(OUTDIR, exist_ok=True)
TS = time.strftime("%Y%m%d_%H%M%S")
FOLDER = os.path.join(OUTDIR, TS)
os.makedirs(FOLDER, exist_ok=True)
WAV = os.path.join(FOLDER, "call.wav")
MAX_MINUTES = int(os.environ.get("BOT_MAX_MIN", "180"))
JOIN_WAIT_SEC = int(os.environ.get("BOT_JOIN_WAIT", "600"))  # сколько ждём, пока впустят (зал ожидания)
AVATAR = os.environ.get("BOT_AVATAR")
STOP = {"flag": False}  # SIGTERM/SIGINT -> штатный выход из цикла (запись закрывается в finally)
SILENCE = os.environ.get("BOT_SILENCE")  # тихий WAV в фейк-микрофон, чтобы бот не пищал
REC_T0 = {"t": 0.0}  # когда стартовала запись: от него считаем время интервалов «кто говорит»
SPK = {"events": [], "roster": [], "seen": set(), "stats": {}, "last_log": 0.0}

# Кто говорит в Телемосте (по образцу Vexa PR #1735). Звонок живёт в iframe /private-join/<id>,
# поэтому скрипт ставится в КАЖДЫЙ фрейм до загрузки страницы. Два источника:
#  1) канал движка звонка (WebSocket goloom): список участников id -> имя и флаг vad «говорит»;
#  2) плитки: у говорящего на корне плитки класс rootStroke_*, имя в span[class*="TextName"].
# Раз в 0,3 с отмечаем говорящих, паузу короче 0,8 с не считаем концом реплики.
SPEAKER_JS = r"""
(() => {
  if (window.__tmSpk) return;
  const SELF = (%(self)s || '').toLowerCase();
  const S = {names: new Map(), speaking: new Set(), sending: new Set(), messages: 0, slotConfigs: 0, vadSlots: 0, sockets: 0};
  const collect = (node, depth) => {
    if (!node || typeof node !== 'object' || depth > 6) return;
    if (Array.isArray(node)) { for (const x of node) collect(x, depth + 1); return; }
    const name = (node.meta && typeof node.meta.name === 'string') ? node.meta.name.trim() : '';
    if (typeof node.id === 'string' && name) {
      S.names.set(node.id, name);
      const snd = typeof node.sendAudio === 'boolean' ? node.sendAudio
        : (node.meta && typeof node.meta.sendAudio === 'boolean') ? node.meta.sendAudio : null;
      if (snd === true) S.sending.add(node.id); else if (snd === false) S.sending.delete(node.id);
    }
    for (const k of Object.keys(node)) { const v = node[k]; if (v && typeof v === 'object') collect(v, depth + 1); }
  };
  const removed = (m) => {
    const r = m && m.removeDescription; if (!r) return [];
    const ids = [];
    for (const key of ['description', 'participantIds', 'ids']) {
      const list = r[key]; if (!Array.isArray(list)) continue;
      for (const x of list) { const id = typeof x === 'string' ? x : (x && typeof x.id === 'string' ? x.id : ''); if (id) ids.push(id); }
    }
    return ids;
  };
  const slotPid = (slot) => {
    if (!slot || typeof slot !== 'object' || slot.selfView || slot.participantScreenSharingByMid) return '';
    for (const k of Object.keys(slot)) { const v = slot[k]; if (v && typeof v === 'object' && typeof v.participantId === 'string') return v.participantId; }
    return typeof slot.participantId === 'string' ? slot.participantId : '';
  };
  const apply = (raw) => {
    if (typeof raw !== 'string') return;
    let m; try { m = JSON.parse(raw); } catch (e) { return; }
    if (!m || typeof m !== 'object') return;
    S.messages++;
    collect(m, 0);
    for (const id of removed(m)) { S.speaking.delete(id); S.sending.delete(id); }
    const cfg = m.slotsConfig;
    if (cfg && typeof cfg === 'object') {
      S.slotConfigs++;
      const sp = new Set();
      for (const list of [cfg.slots, cfg.audioSlots, cfg.videoSlots]) {
        if (!Array.isArray(list)) continue;
        for (const slot of list) { const id = slotPid(slot); if (id && slot.vad === true) { sp.add(id); S.vadSlots++; } }
      }
      S.speaking = sp;
    }
  };
  try {
    const Orig = window.WebSocket;
    if (typeof Orig === 'function') {
      const Tapped = function (url, protocols) {
        const ws = protocols === undefined ? new Orig(url) : new Orig(url, protocols);
        try {
          if (/goloom/i.test(String(url))) {
            S.sockets++;
            ws.addEventListener('message', (ev) => { try { apply(ev.data); } catch (e) {} });
          }
        } catch (e) {}
        return ws;
      };
      Tapped.prototype = Orig.prototype;
      for (const k of ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED']) Tapped[k] = Orig[k];
      window.WebSocket = Tapped;
    }
  } catch (e) {}
  const SPEAK = '[class*="rootStroke_"], [data-speaking="true"], [class*="speaking" i], [class*="talking" i], [class*="activeSpeaker" i], [class*="active-speaker" i]';
  const TILE = '[class*="rootStroke_"], [data-testid*="participant" i], [class*="participant" i], [class*="ParticipantTile" i], [class*="tile" i]';
  const NAMES = ['span[class*="TextName"]', '[data-testid*="name" i]', '[class*="displayName" i]', '[class*="display-name" i]', '[class*="participantName" i]', '[class*="name" i]'];
  const nameIn = (node) => { for (const sel of NAMES) { const el = node.querySelector(sel); const t = el && (el.textContent || '').trim(); if (t) return t; } return null; };
  const tileName = (el) => {
    const own = nameIn(el); if (own) return own;
    const tile = el.parentElement && el.parentElement.closest(TILE);
    const f = tile ? nameIn(tile) : null; if (f) return f;
    return (el.getAttribute('aria-label') || el.getAttribute('title') || '').trim() || null;
  };
  const T = {active: new Map(), events: [], roster: new Set(), lastPrecise: Date.now(), mode: '', marks: 0};
  const tick = () => {
    const now = Date.now();
    const names = new Set(); let marks = 0;
    try {
      document.querySelectorAll(SPEAK).forEach((el) => {
        marks++;
        if (el.closest('[class*="selfView"]')) return;
        const n = tileName(el); if (n) names.add(n);
      });
      document.querySelectorAll('span[class*="TextName"]').forEach((el) => {
        if (el.closest('[class*="selfView"]')) return;
        const t = (el.textContent || '').trim(); if (t) T.roster.add(t);
      });
    } catch (e) {}
    T.marks = marks;
    S.speaking.forEach((id) => { const n = S.names.get(id); if (n) names.add(n); });
    S.names.forEach((n) => T.roster.add(n));
    const sending = new Set(); S.sending.forEach((id) => { const n = S.names.get(id); if (n) sending.add(n); });
    if (names.size) T.lastPrecise = now;
    const fallback = !names.size && sending.size > 0 && now - T.lastPrecise >= 1500;
    const seen = fallback ? sending : names;
    T.mode = fallback ? 'sending' : (S.messages ? 'dom+signal' : 'dom');
    seen.forEach((n) => {
      if (n.toLowerCase() === SELF) return;
      const cur = T.active.get(n);
      if (cur) cur.last = now; else T.active.set(n, {start: now, last: now});
    });
    T.active.forEach((cur, n) => { if (!seen.has(n) && now - cur.last >= 800) { T.events.push({n, s: cur.start, e: cur.last}); T.active.delete(n); } });
  };
  setInterval(tick, 300);
  window.__tmSpk = {
    drain: (final) => {
      if (final) { T.active.forEach((cur, n) => T.events.push({n, s: cur.start, e: cur.last})); T.active.clear(); }
      return {events: T.events.splice(0), roster: Array.from(T.roster), active: Array.from(T.active.keys()),
              mode: T.mode, marks: T.marks, messages: S.messages, sockets: S.sockets, rosterNow: S.names.size,
              slotConfigs: S.slotConfigs, vadSlots: S.vadSlots, path: location.pathname};
    },
  };
})();
"""


def drain_speakers(page, final=False):
    """Забираем из всех фреймов накопленные интервалы «кто говорит» и список участников."""
    for fr in list(page.frames):
        try:
            d = fr.evaluate("(f) => window.__tmSpk ? window.__tmSpk.drain(f) : null", final)
        except Exception:
            continue
        if not d:
            continue
        for ev in d.get("events") or []:
            SPK["events"].append(ev)
            if ev["n"] not in SPK["seen"]:
                SPK["seen"].add(ev["n"])
                log("говорит:", ev["n"])
        for n in d.get("roster") or []:
            if n and n != NAME and n not in SPK["roster"]:
                SPK["roster"].append(n)
        if d.get("messages") or d.get("marks") or d.get("roster"):
            SPK["stats"] = {k: d.get(k) for k in ("path", "mode", "messages", "sockets", "rosterNow",
                                                     "slotConfigs", "vadSlots", "marks")}
    if time.time() - SPK["last_log"] > 60 and SPK["stats"]:
        SPK["last_log"] = time.time()
        log("speakers:", json.dumps(SPK["stats"], ensure_ascii=False), "| участники:", SPK["roster"])


def save_speakers():
    """speakers.json: интервалы в секундах от начала записи; соседние куски одного человека склеиваем."""
    t0 = REC_T0["t"] * 1000
    iv = sorted(({"name": e["n"], "start": round((e["s"] - t0) / 1000, 2), "end": round((e["e"] - t0) / 1000 + 0.3, 2)}
                 for e in SPK["events"]), key=lambda x: (x["name"], x["start"]))
    merged = []
    for x in iv:
        if merged and merged[-1]["name"] == x["name"] and x["start"] - merged[-1]["end"] < 1.0:
            merged[-1]["end"] = max(merged[-1]["end"], x["end"])
        else:
            merged.append(dict(x))
    merged.sort(key=lambda x: x["start"])
    with open(os.path.join(FOLDER, "speakers.json"), "w", encoding="utf-8") as f:
        json.dump({"intervals": merged, "roster": SPK["roster"], "stats": SPK["stats"]}, f, ensure_ascii=False, indent=1)
    return merged


def log(*a):
    print("[bot]", *a, flush=True)


def provider_of(url):
    h = (urlparse(url).hostname or "").lower()
    if "zoom.us" in h or "zoom.com" in h:
        return "zoom"
    if "meet.google" in h:
        return "meet"
    return "telemost"


def start_ffmpeg():
    return subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "pulse", "-i", "botsink.monitor", "-ac", "1", "-ar", "16000", WAV],
        stdin=subprocess.DEVNULL)


def try_click(page, sels, label, timeout=2500):
    for s in sels:
        try:
            page.click(s, timeout=timeout)
            log("clicked", label, s)
            return True
        except Exception:
            pass
    return False


def try_fill(page, sels, value, label, timeout=2500):
    for s in sels:
        try:
            page.fill(s, value, timeout=timeout)
            log("filled", label, s)
            return True
        except Exception:
            pass
    return False


def read_participants(page):
    """Запасной путь: имена с плиток по тексту. Звонок Телемоста — в iframe /private-join/<id>,
    поэтому обходим все фреймы (и shadowRoot внутри). Основной источник — канал движка (SPEAKER_JS)."""
    out = []
    for fr in list(page.frames):
        for n in _read_frame_names(fr):
            if n not in out:
                out.append(n)
    return out


def _read_frame_names(frame):
    try:
        return frame.evaluate(r"""() => {
            const out = new Set();
            const BL = new Set(['Яндекс Телемост','Телемост','Яндекс','Войти','Гость','Бот-секретарь','Подключиться',
                                'Отправить','Приложение','Настройки','Участники','Чат','Демонстрация','Реакции',
                                'Запись','Выйти','Ещё','Микрофон','Камера','Звук','Видео','Трансляция']);
            const word = /^[А-ЯЁA-Z][а-яёa-z'\-]*\.?$/;
            const visit = (root) => {
                const w = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
                for (let el = w.nextNode(); el; el = w.nextNode()) {
                    if (el.shadowRoot) visit(el.shadowRoot);
                    let own = '';
                    for (const n of el.childNodes) if (n.nodeType === 3) own += n.textContent;
                    own = own.replace(/\s+/g, ' ').trim();
                    if (own.length < 2 || own.length > 40 || BL.has(own)) continue;
                    const parts = own.split(' ');
                    if (parts.length <= 3 && parts.every(x => word.test(x))) out.add(own);
                }
            };
            visit(document.documentElement);
            return Array.from(out).slice(0, 60);
        }""")
    except Exception:
        return []


def _xdotool(*args):
    try:
        subprocess.run(["xdotool", *args], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=5)
    except Exception:
        pass


def _press_escape():
    """Один Escape на текущем Xvfb-дисплее (закрывает системный диалог Chrome)."""
    _xdotool("key", "--clearmodifiers", "Escape")


def _click_xy(x, y):
    """Клик по координате на Xvfb (для кнопок Телемоста без стабильных селекторов)."""
    _xdotool("mousemove", str(x), str(y), "click", "1")


def _vis(page, sel, timeout=250):
    try:
        return page.locator(sel).first.is_visible(timeout=timeout)
    except Exception:
        return False


def try_force_click(page, text, label, which="first", timeout=8000, exact=False):
    """Force-клик по элементу с данным текстом (кнопки Телемоста — кастомные div-Orb, обычный
    клик капризничает; force кликает по центру элемента, который Playwright находит сам).
    exact=True — только точный текст (иначе «Подключиться» совпадёт с «Подключиться к звонку»)."""
    deadline = time.time() + timeout / 1000.0
    while time.time() < deadline:
        try:
            loc = page.locator(f'text="{text}"' if exact else f"text={text}")
            loc = loc.last if which == "last" else loc.first
            if loc.count() and loc.is_visible(timeout=800):
                loc.click(force=True, timeout=3000)
                log("force-clicked", label)
                return True
        except Exception:
            pass
        time.sleep(1)
    log("не нашёл кнопку:", label)
    return False


# ---------- TELEMOST ----------
# Заход на ЖИВУЮ встречу в браузере (сен-2026), как у обычного участника:
#   /j/<id> -> «Продолжить в браузере» -> экран входа -> камера и микрофон ВЫКЛ -> «Подключиться».
# Поверх страницы всплывает системный диалог Chrome «открыть приложение» — гасим Escape.
# Кнопки Телемоста — кастомные Orb-компоненты без стабильных селекторов, поэтому при промахе
# селектора кликаем по фиксированным координатам (экран Xvfb закреплён 1280x1024 в run_serverbot.sh).
def join_telemost(page):
    def open_link():
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log("goto (продолжаем):", repr(e)[:100])  # sub-навигация app-open иногда даёт ERR_ABORTED
        time.sleep(3)  # дорисовка; промо и системный диалог цикл ниже дождётся сам

    open_link()
    # Смотрим на экран. Escape — только когда поверх экрана входа что-то висит (промо / системный
    # диалог): на голом экране «Подключение к звонку» Escape закрывает его и уводит на главную.
    def on_prejoin():  # экран входа: кнопка «Подключиться» (точно) / «Ваше имя» / плашка «Групповой звонок»
        return any(_vis(page, sel) for sel in ('text="Подключиться"', "text=Ваше имя", "text=Групповой звонок"))

    clicked = reopened = 0
    for _ in range(14):
        if _vis(page, "text=Номер звонка") or _vis(page, "text=Подключиться к звонку"):
            if reopened < 1:  # могли сами уйти на главную — открываем ссылку ещё раз
                reopened, clicked = reopened + 1, 0
                log("попали на главную — открываю ссылку заново")
                open_link()
                continue
            raise RuntimeError("встреча не найдена или уже завершилась — создай новую и пришли свежую ссылку")
        if on_prejoin():
            break
        if _vis(page, "text=Звучит отлично") or _vis(page, "text=Большое обновление"):
            _press_escape()  # промо или системный диалог поверх — Escape бьёт по верхнему окну
            log("Escape: промо поверх экрана")
            time.sleep(1.2)
            continue
        if _vis(page, "text=Продолжить в браузере"):
            if clicked:
                _press_escape()  # прошлый клик не прошёл — снимаем системный диалог
                log("Escape: клик не прошёл")
                time.sleep(1.2)
            try_force_click(page, "Продолжить в браузере", "continue-in-browser", timeout=3000)
            clicked += 1
            time.sleep(2.5)
            continue
        time.sleep(1)  # экран меняется — ждём, НЕ жмём Escape (он закрывает экран входа)
    try:
        page.screenshot(path=os.path.join(FOLDER, "join.png"))  # для разбора, если что-то пойдёт не так
    except Exception:
        pass
    if not on_prejoin():
        raise RuntimeError("не удалось открыть экран входа в звонок Телемоста")
    time.sleep(2)  # экран входа дорисовывается
    try:  # инпуты и подписи кнопок экрана входа — чтобы переименовать «Гость» и найти кнопку камеры
        log("prejoin:", page.evaluate("""() => JSON.stringify({inputs:[...document.querySelectorAll('input,[contenteditable=true]')].map(e=>({t:e.type||e.tagName,v:(e.value||e.textContent||'').slice(0,20),ph:e.placeholder||''})), buttons:[...document.querySelectorAll('button')].map(b=>b.getAttribute('aria-label')||b.textContent.trim().slice(0,20)).filter(Boolean).slice(0,25)})"""))
    except Exception as e:
        log("prejoin err:", repr(e)[:80])
    try:  # разметка поля имени — чтобы научиться переписывать «Гость» на имя бота
        log("name-el:", page.evaluate("""() => { const el=[...document.querySelectorAll('*')].find(e=>e.childElementCount===0&&e.textContent.trim()==='Гость'); if(!el) return 'нет'; let p=el; for(let i=0;i<3&&p.parentElement;i++) p=p.parentElement; return p.outerHTML.slice(0,600); }"""))
    except Exception as e:
        log("name-el err:", repr(e)[:80])
    try_fill(page, ["input[placeholder*='мя']", "input[type=text]"], NAME, "name", timeout=400)
    # Камера и микрофон ВЫКЛ до входа (плитка бота — с инициалами; звук и так тихий — silence.wav).
    if not try_click(page, ["button[aria-label*='Выключить камеру']", "button[aria-label*='Выключить видео']",
                            "button[aria-label*='амер']", "button[aria-label*='идео']"],
                     "cam-off", timeout=400):
        _click_xy(580, 721)   # иконка камеры слева от «Подключиться»
    if not try_click(page, ["button[aria-label*='Выключить микрофон']", "button[title*='Выключить микрофон']"],
                     "mic-off", timeout=800):
        _click_xy(524, 721)   # иконка микрофона
    time.sleep(0.7)
    if not try_force_click(page, "Подключиться", "join", which="last", timeout=1500, exact=True):
        _click_xy(836, 721)  # координатный фолбэк кнопки «Подключиться»
    time.sleep(4)


def pcount_telemost(page):
    for fr in list(page.frames):  # плашка «Групповой звонок · 2 участника · 00:09» — внутри iframe звонка
        try:
            m = re.search(r"(\d+)\s+участник", fr.inner_text("body", timeout=2000))
            if m:
                return int(m.group(1))
        except Exception:
            pass
    for sel in ["button:has-text('Участники')", "[aria-label*='частник']"]:
        try:
            t = page.inner_text(sel, timeout=1500)
            m = re.search(r"(\d+)", t)
            if m:
                return int(m.group(1))
        except Exception:
            pass
    return None


def ended_telemost(body):
    return any(s in body for s in [
        "звонок завершён", "звонок завершен", "встреча завершена", "встреча завершилась",
        "конференция завершена", "call ended", "meeting ended", "вы покинули", "вы вышли",
        "оцените качество связи"])


# ---------- ZOOM (веб-клиент) ----------
def zoom_web_url(url):
    """Прямая ссылка на веб-клиент: /j/<id>?pwd=... -> /wc/join/<id>?pwd=..."""
    u = urlparse(url)
    m = re.search(r"/(?:j|wc/join)/(\d+)", u.path)
    if not m:
        return url  # незнакомый формат — откроем как есть
    mid = m.group(1)
    pwd = (parse_qs(u.query).get("pwd") or [""])[0]
    base = f"{u.scheme}://{u.hostname}/wc/join/{mid}"
    return base + (f"?pwd={pwd}" if pwd else "")


def join_zoom(page):
    wc = zoom_web_url(URL)
    log("zoom web-client url:", wc)
    page.goto(wc, wait_until="domcontentloaded", timeout=60000)
    time.sleep(7)
    # иногда сначала лендинг с 'Launch Meeting' -> 'Join from Your Browser'
    try_click(page, ["a:has-text('Join from Your Browser')", "text=Join from Your Browser",
                     "text=join from your browser"], "zoom-web-link", timeout=3000)
    time.sleep(2)
    # капча? — обойти не можем, честно логируем
    try:
        body = page.inner_text("body", timeout=2000).lower()
        if "captcha" in body or page.query_selector("iframe[src*='captcha'], iframe[title*='captcha' i]"):
            log("ZOOM CAPTCHA обнаружена — гость не может зайти автоматически")
    except Exception:
        pass
    # имя
    try_fill(page, ["#input-for-name", "input#inputname", "input[aria-label*='name' i]",
                    "input[placeholder*='name' i]", "input[type=text]"], NAME, "zoom-name", timeout=3000)
    # пароль, если отдельным полем (обычно уже в ссылке)
    try_fill(page, ["#input-for-pwd", "input[aria-label*='passcode' i]", "input[type=password]"],
             (parse_qs(urlparse(URL).query).get("pwd") or [""])[0], "zoom-pwd", timeout=1500)
    # прежвью: микрофон выкл, камера вкл (для капли)
    try_click(page, ["#preview-audio-control-button[aria-label*='Mute' i]",
                     "button[aria-label*='Mute' i]", "button:has-text('Mute')"], "zoom-mic-off", timeout=2000)
    if AVATAR:
        try_click(page, ["button[aria-label*='Start Video' i]", "#preview-video-control-button[aria-label*='Start' i]"],
                  "zoom-cam-on", timeout=2000)
    else:
        try_click(page, ["button[aria-label*='Stop Video' i]"], "zoom-cam-off", timeout=2000)
    time.sleep(0.5)
    try_click(page, ["#joinBtn", "button:has-text('Join')", ".preview-join-button",
                     "button[class*='join' i]"], "zoom-join")
    time.sleep(6)
    # после входа — «Join Audio by Computer», чтобы слышать звонок (иначе аудио не подключено)
    try_click(page, ["button:has-text('Join Audio by Computer')", ".join-audio-by-voip__join-btn",
                     "button:has-text('Computer Audio')"], "zoom-audio", timeout=4000)
    # подстраховка мьюта
    try_click(page, ["button[aria-label*='Mute' i]", "button:has-text('Mute')"], "zoom-mute-backup", timeout=1500)


def pcount_zoom(page):
    for sel in ["[aria-label*='participant' i]", "[aria-label*='Participants' i]",
                ".footer-button__number-counter", "button:has-text('Participants')"]:
        try:
            t = page.inner_text(sel, timeout=1500)
            m = re.search(r"(\d+)", t)
            if m:
                return int(m.group(1))
        except Exception:
            pass
    return None


def ended_zoom(body):
    return any(s in body for s in [
        "this meeting has been ended", "meeting has been ended by host", "meeting is ended",
        "you have been removed", "host has ended", "meeting ended", "the meeting has ended"])


PROVIDER = provider_of(URL)
JOINERS = {"telemost": join_telemost, "zoom": join_zoom}
PCOUNTERS = {"telemost": pcount_telemost, "zoom": pcount_zoom}
ENDERS = {"telemost": ended_telemost, "zoom": ended_zoom}


def run_browser(result):
    with sync_playwright() as p:
        launch_kw = {"headless": False, "args": [
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
            "--autoplay-policy=no-user-gesture-required",
            "--disable-background-timer-throttling",
            "--no-sandbox", "--disable-dev-shm-usage"]}
        if AVATAR and os.path.exists(AVATAR):
            launch_kw["args"].append("--use-file-for-fake-video-capture=" + AVATAR)
            log("avatar fake-camera:", AVATAR)
        if SILENCE and os.path.exists(SILENCE):
            launch_kw["args"].append("--use-file-for-fake-audio-capture=" + SILENCE)  # тихий микрофон
        # RU-прокси для Телемоста: с NL-IP Яндекс не открывается, ходим через тоннель на Гермес.
        _proxy = os.environ.get("BOT_PROXY")
        if _proxy:
            launch_kw["proxy"] = {"server": _proxy}
            # WebRTC-медиа тоже гоним через прокси (иначе UDP уходит с NL-IP и звонок молчит)
            launch_kw["args"].append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
            log("proxy:", _proxy)
        _ch = os.environ.get("BOT_BROWSER_CHANNEL")
        if _ch:
            launch_kw["channel"] = _ch  # 'chrome' на сервере (Playwright Chromium не идёт на Ubuntu 26.04)
        browser = p.chromium.launch(**launch_kw)
        try:
            ctx = browser.new_context(permissions=["microphone", "camera"], locale="ru-RU",
                                      viewport={"width": 1280, "height": 800})
            if PROVIDER == "telemost":
                ctx.add_init_script(SPEAKER_JS % {"self": json.dumps(NAME, ensure_ascii=False)})
            page = ctx.new_page()
            # Любые всплывающие вкладки (авторизация Яндекса и т.п.) сразу закрываем: иначе клики
            # по координатам уходят в них, а не в звонок.
            ctx.on("page", lambda p: (log("закрыл всплывающую вкладку:", p.url[:80]), p.close()))

            joiner = JOINERS.get(PROVIDER, join_telemost)
            pcount = lambda: PCOUNTERS.get(PROVIDER, pcount_telemost)(page)
            ender = ENDERS.get(PROVIDER, ended_telemost)
            joiner(page)

            def call_ended():
                try:
                    body = page.inner_text("body", timeout=2000).lower()
                except Exception:
                    return False
                return ender(body)

            result["participants"] = read_participants(page)
            log("participants:", result["participants"])

            # Монитор: ждём впуск (зал ожидания), затем ловим конец звонка.
            # gone-выход срабатывает ТОЛЬКО после того как нас впустили (видели счётчик хоть раз).
            alone_since = gone_since = None
            seen_count_once = False
            start = time.time()
            max_sec = int(os.environ.get("BOT_MAX_SEC", "0"))
            deadline = start + (max_sec if max_sec > 0 else MAX_MINUTES * 60)
            while time.time() < deadline and not STOP["flag"]:
                time.sleep(8)
                if STOP["flag"]:
                    break
                if PROVIDER == "telemost" and seen_count_once and "/j/" not in page.url:
                    log("ушли со страницы встречи ->", page.url[:60], "-> звонок закончился")
                    break
                drain_speakers(page)
                for n in SPK["roster"] or read_participants(page):  # с экрана — только если звонок не дал список
                    if n not in result["participants"]:
                        result["participants"].append(n)
                        log("участник:", n)
                if call_ended():
                    log("экран завершения звонка -> выход")
                    break
                cnt = pcount()
                if cnt is not None:
                    seen_count_once = True
                # ещё не впустили (зал ожидания) — просто ждём до JOIN_WAIT_SEC
                if not seen_count_once:
                    if time.time() - start > JOIN_WAIT_SEC:
                        log(f"не впустили за {JOIN_WAIT_SEC}с (зал ожидания) -> выход")
                        break
                    continue
                if cnt is not None and cnt <= 1:
                    alone_since = alone_since or time.time()
                    if time.time() - alone_since > 20:
                        log(f"участников {cnt} -> конец звонка")
                        break
                else:
                    alone_since = None
                if cnt is None:
                    gone_since = gone_since or time.time()
                    if time.time() - gone_since > 90:
                        log("счётчик участников пропал >90с -> звонок закончился, выход")
                        break
                else:
                    gone_since = None
        finally:
            try:
                drain_speakers(page, final=True)
                for n in SPK["roster"]:
                    if n not in result["participants"]:
                        result["participants"].append(n)
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass


def _on_signal(signum, _frame):
    STOP["flag"] = True
    log("сигнал", signum, "-> штатная остановка")


def main():
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    ff = start_ffmpeg()
    REC_T0["t"] = time.time()
    log("ffmpeg recording ->", WAV, "| provider:", PROVIDER)
    result = {"folder": FOLDER, "wav": WAV, "participants": [], "started": TS, "provider": PROVIDER}
    try:
        run_browser(result)
    except Exception as e:
        log("ОШИБКА бота:", repr(e))
        result["error"] = str(e)
    finally:
        # ГАРАНТИРОВАННО глушим ffmpeg (иначе он пишет вечно и забивает диск) и пишем meeting.json.
        try:
            ff.send_signal(signal.SIGINT)
            ff.wait(timeout=10)
        except Exception:
            try:
                ff.kill()
            except Exception:
                pass
        result["ended"] = time.strftime("%Y%m%d_%H%M%S")
        if PROVIDER == "telemost":
            try:
                iv = save_speakers()
                result["speaker_intervals"] = len(iv)
                result["roster_complete"] = bool(SPK["stats"].get("rosterNow"))  # список из движка звонка — полный
                log("speakers.json:", len(iv), "интервалов,", len(SPK["seen"]), "говорящих")
            except Exception as e:
                log("не смог записать speakers.json:", repr(e))
        try:
            with open(os.path.join(FOLDER, "meeting.json"), "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log("не смог записать meeting.json:", repr(e))
        log("DONE", json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
