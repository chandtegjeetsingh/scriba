#!/usr/bin/env python3
"""Анализ транскрипта созвона через Groq (Qwen / GPT-OSS) -> структурный JSON:
формат встречи, короткое и подробное саммари (по каждому участнику), задачи, темы, зоны ответственности.
"""
import os
import re
import sys
import json
import time
import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
# Llama Groq снял (сен-2026, 404). Qwen точнее всех считает даты («к пятнице»), GPT-OSS-120B — саммари.
MAP_MODEL = os.environ.get("GROQ_MAP_MODEL", "qwen/qwen3.8-27b")
REDUCE_MODEL = os.environ.get("GROQ_REDUCE_MODEL", "openai/gpt-oss-120b")
FALLBACK_MODEL = os.environ.get("GROQ_FALLBACK_MODEL", "openai/gpt-oss-20b")

# Команда (необязательно): "Анна Петрова; Пётр Иванов". Нужна, чтобы задачи получали полные имена.
EMPLOYEES = [x.strip() for x in re.split(r"[;,]", os.environ.get("TEAM", "")) if x.strip()]
# Доски (разделы) задач, через запятую.
BOARDS = [x.strip() for x in os.environ.get("TASK_BOARDS", "").split(",") if x.strip()] or ["Общее"]
# Кто обычно ведёт встречи (необязательно): реплики «ведущего» приписываются этому человеку.
HOST = os.environ.get("HOST_NAME", "").strip()
# Пара фраз о вас и ваших встречах (необязательно): помогает модели понимать контекст.
ABOUT = os.environ.get("MEETING_CONTEXT", "").strip()


def _aliases():
    """Имя или фамилия -> полное имя из команды, если такое слово есть только у одного человека."""
    seen = {}
    for full in EMPLOYEES:
        for tok in full.lower().split():
            seen.setdefault(tok, set()).add(full)
    return {tok: next(iter(v)) for tok, v in seen.items() if len(v) == 1}


_NAME_ALIASES = _aliases()


def _canon_assignee(name):
    """Исполнитель -> полное имя из команды; не из команды -> '' (задачу отбросим). Без команды: как прозвучало."""
    n = str(name or "").strip()
    if not EMPLOYEES:
        return "" if n.lower() in ("", "не назначен", "не указан", "нет", "никто") else n
    if n in EMPLOYEES:
        return n
    for tok in re.split(r"[\s.,]+", n.lower()):
        if tok in _NAME_ALIASES:
            return _NAME_ALIASES[tok]
    return ""


def _groq_key():
    k = os.environ.get("GROQ_API_KEY", "")
    if k:
        return k
    p = os.path.join(ROOT, "cloud.json")
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding="utf-8")).get("groq_key", "")
        except Exception:
            return ""
    return ""


TASK_SCHEMA = """{
      "assignee": "имя исполнителя из списка сотрудников или 'не назначен'",
      "task": "что нужно сделать, формулировка-действие",
      "deadline": "YYYY-MM-DD или 'не указан'",
      "board": "одна из досок по смыслу задачи",
      "depends_on": "краткое описание задачи-блокера или ''",
      "priority": "высокий|средний|низкий"
}"""

PART_SYSTEM = """Ты разбираешь ЧАСТЬ расшифровки созвона (русский язык, таймкоды; метки говорящих есть не всегда).
Формат встречи заранее неизвестен: это может быть планёрка команды, встреча группы наставничества, где каждый
рассказывает о СВОЁМ проекте, консультация или переговоры. Определяй его по содержанию. У разных участников могут быть
свои проекты и свой контекст: не приписывай их одной компании и не называй встречу планёркой, если это не она.
Верни СТРОГО JSON: {"mini_summary": "1-2 предложения о чём эта часть",
"participants": ["кто участвует в этой части: кто говорит ИЛИ к кому обращаются по имени"],
"responsibilities": [{"person":"имя","area":"чем человек занимается или за что отвечает"}],
"topics": ["тема"],
"people_notes": [{"who": "кто говорит", "points": ["тезис"]}],
"last_speaker": "кто говорит в самом конце этой части (так же, как в people_notes)"}.
Имена пиши ровно так, как человека назвали в разговоре или как он подписан в звонке. Фамилию добавляй, только если
её произнесли или она есть в подписи: не достраивай имя до знакомого человека («Дмитрий» остаётся «Дмитрий»).
Латинскую подпись можно писать по-русски («Anna Petrova» -> «Анна Петрова»).
people_notes — главное в этой части по КАЖДОМУ, кто говорил по существу: что сделал, какие результаты и цифры,
что мешает, что решил или планирует, что ему посоветовали остальные.
Метка «Имя:» в начале строки поставлена самим звонком (подсветка говорящего) — это точно говорящий, такие строки
не переназначай. Строки без метки относи по смыслу к соседним.
Кто говорит: если меток говорящих нет, определяй по передаче слова («Анна, давай», «Так, остался у нас Пётр»),
по благодарности после выступления («Спасибо, Пётр Сергеевич»), по обращениям и по рассказу от первого лица.
Рассказ одного человека идёт подряд, пока слово не передадут; начало части продолжает рассказ того, кто говорил в конце
предыдущей. Новый рассказ о другом деле и другой жизни (другой бизнес, другие цифры) — это уже другой человек.
Кто ведёт встречу (передаёт слово, задаёт вопросы, следит за временем, напоминает правила, консультирует), называй по имени, а если оно неизвестно, «Ведущий». Слова «модератор», «фасилитатор»
как имя участника не используй никогда. Если имя другого человека уверенно не определить, пиши короткое описание
по сути («участник-дизайнер», «участник, запустивший рекламу»); один и тот же человек — всегда одно описание. Описание из списка известных участников бери, только если это точно тот же человек.
people_notes — всё существенное, обычно 3-10 тезисов на человека. Каждый тезис — одно законченное предложение
с конкретикой (8-30 слов), без обрывков через тире. Непонятные, искажённые распознаванием слова и названия не угадывай:
пиши как в тексте или опусти («в каза» не превращай в «в Казани»).
mini_summary и тезисы — только то, что реально сказано; если в части обрывки или шум, так и напиши
(«обрывки фраз, по делу ничего»), не додумывай. Отвечай только JSON."""

CHUNK_CHARS = int(os.environ.get("CHUNK_CHARS", "7000"))
PACE_SEC = float(os.environ.get("GROQ_PACE_SEC", "22"))  # пауза между кусками, чтобы укладываться в лимит токенов/мин


_PRIORITIES = {"высокий", "средний", "низкий"}
_NO_VALUE = ("", "не назначен", "не указан", "не указано", "нет", "никто", "—", "-")

# Размытые «процессные» формулировки без конкретного результата — это не задача, а рефлексия.
_VAGUE_RE = re.compile(
    r"(работ(ать|а)\s+над|поработать\s+над|"
    r"занима(ться|юсь)|заняться|"
    r"продолж(ать|ить)|"
    r"рассмотреть\s+возможн|"
    r"подума(ть|ем)|обдумать|поразмышлять|"
    r"разобрать?ся|разбираться|вникнуть|"
    r"следить\s+за|мониторить|"
    r"улучш(ить|ать)\s+(работу|процесс|качество\s+работы)|"
    r"проработать\s+вопрос)",
    re.IGNORECASE)


def _is_vague(task):
    """True, если формулировка размытая (процессная, без конкретного результата)."""
    return bool(_VAGUE_RE.search((task or "").strip()))


def _enforce_tasks(tasks, meeting_date):
    """ПРАВИЛО: задача = КОНКРЕТНОЕ действие + НАЗВАННЫЙ ответственный. Дедлайн необязателен.
    Нет ответственного или размытая формулировка — это рефлексия/обсуждение, отбрасываем.
    Дедлайн НЕ придумываем: берём, только если реально прозвучал (валидная дата), иначе 'не указан'."""
    out, seen = [], set()
    for t in tasks:
        if not isinstance(t, dict):
            continue
        task = (t.get("task") or "").strip()
        assignee = _canon_assignee(t.get("assignee"))
        # обязательны конкретное действие и ответственный-сотрудник; дедлайн — опционально
        if not task or not assignee or _is_vague(task):
            continue
        norm = (assignee.lower(), re.sub(r"\W+", " ", task.lower()).strip()[:60])
        if norm in seen:
            continue
        seen.add(norm)
        dl = str(t.get("deadline", "")).strip()
        try:
            datetime.date.fromisoformat(dl)
        except ValueError:
            dl = "не указан"  # срок не прозвучал — не выдумываем
        t["deadline"] = dl
        t["assignee"] = assignee
        t["priority"] = t.get("priority") if t.get("priority") in _PRIORITIES else "средний"
        t["board"] = (t.get("board") or "").strip()
        t.pop("deadline_auto", None)
        out.append(t)
    return out


def _groq_chat(messages, key, model, retries=8, extra=None):
    import requests
    body = {"model": model, "temperature": 0.2,
            "response_format": {"type": "json_object"}, "messages": messages, **(extra or {})}
    for attempt in range(retries):
        resp = requests.post(GROQ_URL, json=body, timeout=120,
                             headers={"Authorization": "Bearer " + key})
        if resp.status_code == 429:
            wait = float(resp.headers.get("retry-after", 0)) or (2 ** attempt + 2)
            print(f"  …лимит Groq, жду {min(wait, 60):.0f}с", file=sys.stderr, flush=True)
            time.sleep(min(wait, 60))
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"Groq {resp.status_code}: {resp.text[:300]}")
        return json.loads(resp.json()["choices"][0]["message"]["content"])
    raise RuntimeError("Groq: исчерпаны попытки (429)")


def _chat_fb(messages, key, model, extra=None):
    """Запрос к модели с откатом на запасную (модели Groq иногда снимают — тогда 404)."""
    try:
        return _groq_chat(messages, key, model, extra=extra)
    except Exception as e:
        print(f"  {model} не ответила ({e}), откат на {FALLBACK_MODEL}", file=sys.stderr, flush=True)
        return _groq_chat(messages, key, FALLBACK_MODEL, extra=extra)


_WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")


def _calendar(meeting_date, days=21):
    """Календарь на 3 недели с днями недели: модель не считает даты сама, а смотрит, куда падает «пятница»."""
    try:
        base = datetime.date.fromisoformat(meeting_date)
    except (TypeError, ValueError):
        base = datetime.date.today()
    rows = []
    for i in range(days):
        d = base + datetime.timedelta(days=i)
        rows.append(f"{d.isoformat()} {_WEEKDAYS[d.weekday()]}" + (" (день созвона)" if i == 0 else ""))
    return ("Календарь (для дедлайнов вида «к пятнице» бери БЛИЖАЙШУЮ такую дату ПОСЛЕ дня созвона):\n"
            + "\n".join(rows) + "\n\n")


def analyze(transcript, meeting_date=None, people=None, closed=False):
    """people — подсказки «имя — чем занимается»; closed=True — пользователь задал точный состав созвона."""
    key = _groq_key()
    if not key:
        raise RuntimeError("GROQ_API_KEY не задан")
    meeting_date = meeting_date or datetime.date.today().isoformat()
    ctx = (f"Дата созвона: {meeting_date}\nСотрудники: {', '.join(EMPLOYEES)}\n"
           f"Доски задач: {', '.join(BOARDS)}\n\n")
    ctx_map = (f"Дата созвона: {meeting_date}\n"
               + (f"О встречах: {ABOUT}\n" if ABOUT else "")
               + (f"Встречи обычно ведёт {HOST}: реплики ведущего — это {HOST}.\n" if HOST else "")
               + ("Участники встречи (подтверждены, через «;», после тире — чем человек занимается): "
                  + "; ".join(people) + ".\nНазывай людей ТОЧНО этими именами, когда по содержанию понятно, кто есть кто; "
                  "уменьшительные формы («Аня», «Петя») относи к полному имени.\n" if people else "")
               + ("«Гость» — человек, который зашёл в звонок без имени: если из разговора понятно, как его зовут "
                  "(к нему обращаются по имени, ему передают слово), называй его этим именем, иначе «Гость».\n"
                  if people and any(GUEST_RE.match(re.split(r"\s+—\s+", p, 1)[0]) for p in people) else "")
               + ("На созвоне были ТОЛЬКО эти люди, других говорящих не было: каждую реплику отнеси к одному из них. "
                  "Остальных, о ком говорят («вижу, что Олег собирает»), упоминай внутри тезисов, "
                  "в people_notes отдельно их не заводи.\n" if people and closed else "") + "\n")

    chunks = _split_lines(transcript, CHUNK_CHARS)
    last = ""
    merged = {"mini_summaries": [], "participants": [], "topics": [], "responsibilities": [], "notes": []}
    for idx, ch in enumerate(chunks):
        known = _dedupe_list(n["who"] for n in merged["notes"])
        user = ctx_map
        if known:
            user += "Уже известные участники (называй их так же): " + "; ".join(known) + "\n\n"
        if idx:
            user += ("Конец предыдущей части — только чтобы понять, кто сейчас говорит, повторно не разбирай:\n"
                     + chunks[idx - 1][-900:] + "\n"
                     + (f"В конце предыдущей части говорил(а): {last}\n" if last else "") + "\n")
        user += f"Часть {idx + 1} из {len(chunks)} расшифровки:\n{ch}"
        d = _chat_fb([{"role": "system", "content": PART_SYSTEM},
                      {"role": "user", "content": user}], key, MAP_MODEL)
        if d.get("mini_summary"):
            merged["mini_summaries"].append(d["mini_summary"])
        merged["participants"] += d.get("participants", [])
        merged["topics"] += d.get("topics", [])
        merged["responsibilities"] += d.get("responsibilities", [])
        merged["notes"] += _clean_notes(d.get("people_notes"))
        last = str(d.get("last_speaker") or "").strip()
        print(f"  …часть {idx + 1}/{len(chunks)} (саммари)", file=sys.stderr, flush=True)
        if idx < len(chunks) - 1:
            time.sleep(PACE_SEC)  # пауза, чтобы не упереться в лимит Groq

    # ЗАДАЧИ — только там, где их ПРОГОВОРИЛИ вслух (маркер «задача для X», «ответственный — X»).
    # Не доверяем догадкам модели по всему тексту: разбираем ТОЛЬКО куски-вокруг-маркеров.
    tasks = _extract_marked_tasks(transcript, ctx, key, meeting_date)
    summary, kind = _summarize(merged["mini_summaries"], key)
    roster = [re.split(r"\s+—\s+", p, 1)[0].strip() for p in people or []] if closed else []
    summary_long, guest_names = _summarize_long(merged["notes"], merged["mini_summaries"], kind, key, roster)
    return {
        "kind": kind,
        "summary": summary,
        "summary_long": summary_long,
        "guest_names": guest_names,  # «Гость» -> имя, которое модель узнала из разговора
        "participants": _dedupe_participants(merged["participants"]),
        "responsibilities": _dedupe_resp(merged["responsibilities"]),
        "topics": _dedupe_list(merged["topics"]),
        "tasks": tasks,
    }


def _split_lines(text, size):
    """Куски по границам строк: реплика не рвётся посередине."""
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):
        if cur and len(cur) + len(line) > size:
            chunks.append(cur)
            cur = ""
        cur += line
    if cur:
        chunks.append(cur)
    return chunks or [""]


_HOST_RE = re.compile(r"^\W*(ведущ|модератор|фасилитатор)", re.I)


def _clean_notes(notes):
    out = []
    for n in notes or []:
        if not isinstance(n, dict):
            continue
        who = str(n.get("who") or "").strip()
        if HOST and _HOST_RE.match(who):
            who = HOST  # реплики ведущего: тому, кто указан в HOST_NAME
        points = [str(p).strip() for p in (n.get("points") or []) if str(p or "").strip()]
        if who and points:
            out.append({"who": who, "points": points})
    return out


# Маркеры явной постановки задачи вслух. \b перед «ответственн» отсекает «соответственно».
_ASSIGN_MARKER_RE = re.compile(
    r"(задача\s+для|задачу\s+для|\bответственн(ый|ая|ые|ым|ого)|поручаю|поручается|"
    r"твоя\s+задача|тебе\s+задача|задача\s+тебе|задача\s+на\s+тебе|записывай\s+задачу|"
    r"зафиксиру\w*\s+задачу|ставлю\s+задачу|задача\s+номер)",
    re.IGNORECASE)

TASKS_SYSTEM = """Тебе дают КУСКИ расшифровки созвона, выбранные ровно по местам, где ВСЛУХ поставили задачу
(«задача для X», «ответственный — X», «поручаю X», «X, твоя задача …»). Извлеки из них поручения.
Верни СТРОГО JSON: {"tasks": [%s]}.
Правила: бери ТОЛЬКО задачи с ЯВНО названным ответственным (как прозвучало рядом с маркером).
Если дан список сотрудников, приводи имя к полному имени из списка; кого нет в списке — не исполнитель.
Действие — конкретное (что сделать). Дедлайн: если назван — дата YYYY-MM-DD относительно даты созвона; иначе "не указан" (НЕ придумывай).
Если в куске на самом деле нет назначения с именем — не выдумывай задачу. Отвечай только JSON.""" % TASK_SCHEMA


def _marker_segments(transcript, before=130, after=460, cap=8000):
    """Куски текста вокруг каждого маркера явной постановки задачи (с объединением пересечений)."""
    spans = []
    for m in _ASSIGN_MARKER_RE.finditer(transcript):
        a, b = max(0, m.start() - before), min(len(transcript), m.start() + after)
        if spans and a <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], b))
        else:
            spans.append((a, b))
    segs, total = [], 0
    for a, b in spans:
        s = transcript[a:b].strip()
        if s:
            segs.append(s)
            total += len(s)
        if total >= cap:
            break
    return segs


def _extract_marked_tasks(transcript, ctx, key, meeting_date):
    segs = _marker_segments(transcript)
    if not segs:
        print("  …маркеров задач не найдено -> задач нет", file=sys.stderr, flush=True)
        return []
    body = "\n\n--- фрагмент ---\n".join(segs)
    print(f"  …нашёл {len(segs)} мест с маркером задачи", file=sys.stderr, flush=True)
    d = _chat_fb([{"role": "system", "content": TASKS_SYSTEM},
                  {"role": "user", "content": ctx + _calendar(meeting_date) + "Куски с явной постановкой задач:\n" + body}],
                 key, MAP_MODEL)
    return _enforce_tasks(d.get("tasks", []), meeting_date)


SUMMARY_SYSTEM = """Ты сводишь короткие заметки из частей одного созвона в цельное саммари.
На входе — список мини-описаний частей по порядку. Верни СТРОГО JSON:
{"kind": "формат встречи в 2-4 словах с большой буквы, без даты: «Планёрка команды», «Встреча наставничества», «Консультация», «Созвон с партнёром» и т.п.",
"summary": "3-5 предложений, не длиннее 600 знаков, цельный связный рассказ о чём была встреча: ключевые темы и решения, без воды"}.
Формат определяй по содержанию. Если каждый участник рассказывает о своём проекте, это не планёрка одной компании:
не пиши «на планёрке» и не своди разные проекты к одному бизнесу.
Пиши ТОЛЬКО то, что есть в заметках, ничего не додумывай. Если разговора по делу почти не было (обрывки,
шум, проверка связи) — так и напиши одним предложением, например «Содержательного разговора не было —
только проверка связи». Отвечай только JSON."""


def _summarize(mini_summaries, key):
    parts = [s for s in (mini_summaries or []) if str(s or "").strip()]
    if not parts:
        return "", ""
    joined = "\n".join(f"- {p}" for p in parts)
    try:
        d = _chat_fb([{"role": "system", "content": SUMMARY_SYSTEM},
                      {"role": "user", "content": joined}], key, REDUCE_MODEL)
        s = str(d.get("summary", "")).strip()
        kind = re.sub(r"\s+", " ", str(d.get("kind", "")).strip(" .«»\"'"))[:40]
        if s:
            return s, kind
    except Exception as e:
        print(f"  саммари на {REDUCE_MODEL} не вышло ({e}), беру склейку частей", file=sys.stderr, flush=True)
    return " ".join(parts), ""


LONG_SYSTEM = """Ты пишешь ПОДРОБНОЕ саммари созвона по заметкам из его частей (идут по порядку выступлений).
Верни СТРОГО JSON: {"overview": "3-5 предложений: что это была за встреча и в каком формате, кто собрался, общий итог",
"people": [{"name": "имя или короткое описание участника", "about": "одна фраза: кто это и чем занимается, его проект",
            "points": ["главные тезисы этого человека, обычно 5-10"]}],
"agreements": ["договорённости, о которых условились вслух: решения, сроки, следующая встреча"]}.
Правила:
- Один человек — один блок. Сведи вместе его заметки из разных частей: если по содержанию «участник-дизайнер» и
  «Олег» — одно лицо, объедини под именем.
- points — основные моменты и тезисы человека: что сделал, результаты с цифрами, трудности, выводы, планы, что ему
  посоветовали. Каждый тезис — законченное предложение с конкретикой, 15-35 слов, без обрывков через тире.
- Порядок людей — как они выступали. Реплики ведущего идут в блок того, кого ведущим назвали по имени;
  если имя ведущего неизвестно, это блок «Ведущий».
- Один человек под разными описаниями («Оля», «участница (Оля)», «участница-маркетолог») — один блок под именем.
- У каждого свой контекст: не своди проекты разных людей к одной компании.
- agreements — только явные договорённости. Отчёт или план одного человека договорённостью не считается;
  если явных договорённостей не было, верни пустой список.
- По объёму подробное саммари примерно в 10 раз больше короткого: сохрани все существенные тезисы из заметок,
  но только то, что в них есть, ничего не додумывай. Если по человеку заметок мало, пиши меньше, без воды.
Пиши литературным русским языком. Отвечай только JSON."""
LONG_INPUT_CHARS = int(os.environ.get("LONG_INPUT_CHARS", "11000"))  # лимит Groq 8000 токенов/мин на запрос


GUEST_RE = re.compile(r"^\W*гост(ь|ья)(\s*\d+)?\W*$", re.I)


def _roster_name(name, roster):
    """Имя блока -> имя из точного состава: совпадение целиком или по первому слову («Аня» не ловим, «Анна» — да)."""
    low = name.lower().strip()
    for r in roster:
        if low == r.lower():
            return r
    first = low.split()[0] if low.split() else ""
    hits = [r for r in roster if r.lower().split()[0] == first]
    return hits[0] if len(hits) == 1 else ""


def _summarize_long(notes, mini_summaries, kind, key, roster=None):
    """Подробное саммари: по каждому участнику его тезисы. Тезисы копятся по частям, сводит большая модель."""
    by = {}
    for n in notes or []:
        k = re.sub(r"\W+", " ", n["who"].lower()).strip()
        by.setdefault(k, {"who": n["who"], "points": []})["points"] += n["points"]
    if not by:
        return {}, {}
    for cap in (40, 12, 8, 6, 4, 3):
        body = "".join("## %s\n%s\n" % (g["who"], "\n".join("- " + p for p in _dedupe_list(g["points"])[:cap]))
                       for g in by.values())
        if len(body) <= LONG_INPUT_CHARS:
            break
    parts = "\n".join("- " + p for p in (mini_summaries or []) if str(p or "").strip())
    user = (("Точный состав созвона: " + "; ".join(roster) + ". Блоки — только для этих людей. «Гость» зашёл без "
             "имени: если по заметкам понятно, как его зовут, назови блок этим именем.\n" if roster else "")
            + f"Формат встречи (предварительно): {kind or 'не определён'}\n\n"
            f"Заметки по участникам:\n{body[:LONG_INPUT_CHARS]}\nКраткое содержание частей:\n{parts[:2500]}")
    time.sleep(PACE_SEC)  # перед большим запросом даём минутному лимиту Groq восстановиться
    try:
        # рассуждения на low: на medium модель тратит весь минутный лимит и возвращает пустой JSON
        d = _chat_fb([{"role": "system", "content": LONG_SYSTEM},
                      {"role": "user", "content": user}], key, REDUCE_MODEL, extra={"reasoning_effort": "low"})
    except Exception as e:
        print(f"  подробное саммари не вышло ({e})", file=sys.stderr, flush=True)
        return {}, {}
    people, by_name = [], {}
    guests_left = [r for r in roster or [] if GUEST_RE.match(r)]
    guest_names = {}
    for p in d.get("people") or []:
        if not isinstance(p, dict):
            continue
        pts = [str(x).strip() for x in (p.get("points") or []) if str(x or "").strip()]
        name = str(p.get("name") or "").strip()
        if HOST and _HOST_RE.match(name):
            name = HOST
        if roster:
            fixed = _roster_name(name, roster)
            if not fixed and guests_left:  # гость без имени, которого модель узнала по разговору
                guest_names[guests_left.pop(0)] = name
                fixed = name
            if not fixed:
                print(f"  блок «{name}» не из состава созвона — убран", file=sys.stderr, flush=True)
                continue
            name = fixed
        if not (name and pts):
            continue
        if name.lower() in by_name:  # «Ведущий» и имя ведущего — один блок
            by_name[name.lower()]["points"] += pts
            continue
        by_name[name.lower()] = {"name": name, "about": str(p.get("about") or "").strip(), "points": pts}
        people.append(by_name[name.lower()])
    agreements = [str(x).strip() for x in (d.get("agreements") or []) if str(x or "").strip()]
    overview = str(d.get("overview") or "").strip()
    if not (overview or people):
        return {}, {}
    return {"overview": overview, "people": people, "agreements": agreements}, guest_names


RENAME_SYSTEM = """Пользователь поправил имена участников в саммари созвона. Тебе дают замены «как было → как на самом деле»,
короткое саммари и подробное саммари в JSON, где в полях name уже стоят новые имена.
Перепиши тексты под новые имена: старые обозначения в любых падежах и формах («участник-дизайнер», «участнику-дизайнеру»,
«ведущий», «ведущему», «дизайнер») замени новыми именами в нужном падеже. Род глаголов и местоимений согласуй с новым
именем, если пол по имени очевиден (Провела -> Провёл). Безымянные упоминания («один из участников», «другой участник»),
которые однозначно относятся к переименованному человеку, тоже замени его именем.
В about убери обозначение, которое стало именем, суть оставь.
Больше ничего не меняй: смысл, факты, цифры, порядок людей, число и порядок тезисов остаются прежними.
Верни СТРОГО JSON той же формы: {"summary": "...", "overview": "...",
"people": [{"name": "...", "about": "...", "points": ["..."]}], "agreements": ["..."]}. Отвечай только JSON."""


def _label_re(label):
    """Обозначение участника в тексте: регистр и вид дефиса не важны («Участник‑дизайнер» = «участник-дизайнер»)."""
    parts = [re.escape(x) for x in re.split(r"[-\u2010\u2011\u2013]", label)]
    return re.compile(r"(?<!\w)" + r"[-\u2010\u2011\u2013]".join(parts) + r"(?!\w)", re.IGNORECASE)


def _replace_labels(summary, long, changes):
    """Запасной путь без модели: меняем обозначения в именительном падеже."""
    def fix(t):
        for old, new in changes:
            t = _label_re(old).sub(new, t)
        return t
    out = json.loads(json.dumps(long, ensure_ascii=False))
    out["overview"] = fix(out.get("overview", ""))
    out["agreements"] = [fix(x) for x in out.get("agreements") or []]
    for p in out.get("people") or []:
        p["about"] = fix(p.get("about", ""))
        p["points"] = [fix(x) for x in p.get("points") or []]
    return fix(summary or ""), out


def rename_people(summary, long, names):
    """names — новые имена блоков подробного саммари по порядку. Блоки с одинаковым именем сливаются в один.
    Возвращает (summary, long, rewritten): rewritten=False, если модель не ответила и сработала простая замена."""
    people = (long or {}).get("people") or []
    changes, merged, order = [], {}, []
    for p, new in zip(people, names):
        old = str(p.get("name") or "")
        if new.lower() != old.lower():
            changes.append((old, new))
        k = new.lower()
        if k in merged:
            merged[k]["points"] += list(p.get("points") or [])
        else:
            merged[k] = {"name": new, "about": p.get("about", ""), "points": list(p.get("points") or [])}
            order.append(k)
    new_long = dict(long, people=[merged[k] for k in order])
    if not changes and len(order) == len(people):
        return summary, new_long, True
    plain_summary, plain_long = _replace_labels(summary, new_long, changes)
    user = ("Замены:\n" + "\n".join(f"«{o}» → «{n}»" for o, n in changes)
            + f"\n\nКороткое саммари:\n{summary}\n\nПодробное саммари:\n{json.dumps(new_long, ensure_ascii=False)}")
    try:
        d = _chat_fb([{"role": "system", "content": RENAME_SYSTEM}, {"role": "user", "content": user}],
                     _groq_key(), REDUCE_MODEL, extra={"reasoning_effort": "low"})
        out_people = d.get("people") or []
        same_shape = (len(out_people) == len(new_long["people"]) and all(
            isinstance(a, dict) and len(a.get("points") or []) == len(b["points"])
            for a, b in zip(out_people, new_long["people"])))
        if same_shape and str(d.get("summary") or "").strip():
            res = dict(new_long, overview=str(d.get("overview") or new_long.get("overview", "")).strip(),
                       agreements=[str(x).strip() for x in d.get("agreements") or new_long.get("agreements") or []],
                       people=[{"name": b["name"], "about": str(a.get("about") or "").strip(),
                                "points": [str(x).strip() for x in a["points"]]}
                               for a, b in zip(out_people, new_long["people"])])
            return str(d["summary"]).strip(), res, True
        print("  переименование: модель изменила структуру, беру простую замену", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"  переименование через модель не вышло ({e}), беру простую замену", file=sys.stderr, flush=True)
    return plain_summary, plain_long, False


def _dedupe_list(items):
    seen, out = set(), []
    for x in items or []:
        x = str(x or "").strip()
        k = re.sub(r"\W+", " ", x.lower()).strip()
        if k and k not in seen:
            seen.add(k)
            out.append(x)
    return out


def _dedupe_resp(items):
    seen, out = set(), []
    for r in items or []:
        if not isinstance(r, dict):
            continue
        person = str(r.get("person") or "").strip()
        area = str(r.get("area") or "").strip()
        if not person and not area:
            continue
        k = (person.lower(), re.sub(r"\W+", " ", area.lower()).strip())
        if k in seen:
            continue
        seen.add(k)
        out.append({"person": person, "area": area})
    return out


def _dedupe_participants(names):
    seen, out = set(), []
    for n in names:
        n = str(n or "").strip()
        if n and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


def main():
    if len(sys.argv) < 2:
        print("usage: analyze.py <folder|transcript.txt>", file=sys.stderr)
        sys.exit(1)
    arg = sys.argv[1]
    path = os.path.join(arg, "transcript.txt") if os.path.isdir(arg) else arg
    transcript = open(path, encoding="utf-8").read()
    m = re.search(r"(\d{8})_", os.path.basename(os.path.dirname(path)))
    mdate = (f"{m.group(1)[:4]}-{m.group(1)[4:6]}-{m.group(1)[6:8]}" if m else None)
    result = analyze(transcript, mdate)
    out_path = os.path.join(os.path.dirname(path), "analysis.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"\nСохранено: {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
