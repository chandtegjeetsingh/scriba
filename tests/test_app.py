"""Проверки без сети: вход, страницы, обработка загруженной записи (расшифровка и модель подменены).
Запуск из корня: python3 -m unittest discover tests   (нужен ffmpeg и пакеты из app/requirements.txt)"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp()
os.environ.update(VIEW_PASSWORD="secret-pw", DATA_DIR=os.path.join(TMP, "cards"), REC_DIR=os.path.join(TMP, "rec"),
                  TG_BOT_TOKEN="", TG_CHAT_ID="", VEXA_API_URL="", TEAM="", HOST_NAME="",
                  MEET_PUBLIC_URL="", MEET_API_URL="", MEET_TOKEN="", MEET_INGEST_TOKEN="ingest-key")
os.makedirs(os.environ["REC_DIR"], exist_ok=True)
sys.path.insert(0, os.path.join(ROOT, "app"))

import analyze  # noqa: E402
import meetapp  # noqa: E402

CARD = {
    "id": "20260101_100000", "title": "Планёрка команды 01.01.2026 10:00", "kind": "Планёрка команды",
    "created": "2026-01-01 10:30", "platform": "upload", "duration_sec": 600,
    "participants": ["Анна Петрова", "Пётр"], "mentioned": [], "topics": ["сайт"], "responsibilities": [],
    "summary": "Обсудили запуск сайта.", "transcript": "[00:01] Анна Петрова: начнём",
    "summary_long": {"overview": "Короткая встреча.", "people": [{"name": "Пётр", "about": "", "points": ["Готовит макет."]}],
                     "agreements": ["Макет к пятнице."]},
    "tasks": [{"board": "Общее", "assignee": "Пётр", "task": "Сделать макет", "deadline": "2026-01-02", "priority": "высокий"}],
}


class Web(unittest.TestCase):
    def setUp(self):
        self.c = meetapp.app.test_client()
        json.dump(CARD, open(os.path.join(meetapp.DATA, CARD["id"] + ".json"), "w", encoding="utf-8"), ensure_ascii=False)

    def login(self, pw="secret-pw"):
        return self.c.post("/login", data={"password": pw})

    def test_pages_need_password(self):
        self.assertEqual(self.c.get("/").status_code, 302)
        self.login("wrong")
        self.assertEqual(self.c.get("/").status_code, 302)
        self.login()
        self.assertEqual(self.c.get("/").status_code, 200)

    def test_cookie_does_not_contain_password(self):
        cookie = self.login().headers.get("Set-Cookie", "")
        self.assertIn(meetapp.COOKIE, cookie)
        self.assertNotIn("secret-pw", cookie)
        self.c.set_cookie(meetapp.COOKIE, "secret-pw")
        self.assertEqual(self.c.get("/").status_code, 302)

    def test_index_and_card_render(self):
        self.login()
        index = self.c.get("/").get_data(as_text=True)
        self.assertIn("Планёрка команды", index)
        self.assertNotIn("Google Meet\" onkeydown", index)       # без Vexa про Google Meet не пишем
        page = self.c.get("/t/" + CARD["id"]).get_data(as_text=True)
        for needle in ("Подробное саммари", "Сделать макет", "function saveTasks", "ft-assignee"):
            self.assertIn(needle, page)

    def test_save_tasks(self):
        self.login()
        r = self.c.post("/api/meet/tasks/" + CARD["id"], json={"tasks": [dict(CARD["tasks"][0], task="Новый макет")]})
        self.assertEqual(r.status_code, 200)
        saved = json.load(open(os.path.join(meetapp.DATA, CARD["id"] + ".json"), encoding="utf-8"))
        self.assertEqual(saved["tasks"][0]["task"], "Новый макет")


@unittest.skipUnless(shutil.which("ffmpeg"), "нет ffmpeg")
class Upload(unittest.TestCase):
    def test_uploaded_record_becomes_a_card(self):
        folder = os.path.join(meetapp.REC, "20260202_120000")
        os.makedirs(folder, exist_ok=True)
        src = os.path.join(folder, "upload.wav")
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "sine=frequency=300:duration=2", src], check=True)
        real_t, real_a = meetapp.transcribe_wav, analyze.analyze
        meetapp.transcribe_wav = lambda wav, **kw: ("[00:00] Обсудили запуск сайта и договорились о макете. " * 3)
        analyze.analyze = lambda *a, **k: {"summary": "Обсудили сайт.", "kind": "Планёрка команды", "summary_long": {},
                                           "tasks": [], "participants": [], "topics": [], "responsibilities": []}
        try:
            meetapp.run_upload(folder, src)
        finally:
            meetapp.transcribe_wav, analyze.analyze = real_t, real_a
        card = json.load(open(os.path.join(meetapp.DATA, "20260202_120000.json"), encoding="utf-8"))
        self.assertEqual(card["summary"], "Обсудили сайт.")
        self.assertEqual(card["platform"], "upload")
        self.assertTrue(card["title"].startswith("Планёрка команды"))


class OwnVideo(unittest.TestCase):
    def setUp(self):
        self.c = meetapp.app.test_client()
        self.c.post("/login", data={"password": "secret-pw"})

    def test_block_only_when_configured(self):
        self.assertNotIn("Своя видеосвязь", self.c.get("/").get_data(as_text=True))
        old = meetapp.MEET_URL, meetapp.MEET_TOKEN
        meetapp.MEET_URL, meetapp.MEET_TOKEN = "https://meet.example.com", "t"
        try:
            self.assertIn("Своя видеосвязь", self.c.get("/").get_data(as_text=True))
        finally:
            meetapp.MEET_URL, meetapp.MEET_TOKEN = old

    def test_room_without_settings(self):
        self.assertEqual(self.c.post("/api/own/room", json={"kind": "new"}).status_code, 503)

    def test_ingest_needs_key(self):
        anon = meetapp.app.test_client()
        self.assertEqual(anon.post("/api/meet/ingest").status_code, 403)
        self.assertEqual(anon.post("/api/meet/ingest", headers={"Authorization": "Bearer wrong"}).status_code, 403)
        self.assertEqual(anon.get("/api/meet/ingest/20260101_000000").status_code, 403)


class Assignee(unittest.TestCase):
    def test_without_team_keeps_spoken_name(self):
        self.assertEqual(analyze._canon_assignee("Маша"), "Маша")
        self.assertEqual(analyze._canon_assignee("не назначен"), "")

    def test_with_team_maps_to_full_name(self):
        old = analyze.EMPLOYEES, analyze._NAME_ALIASES
        analyze.EMPLOYEES = ["Анна Петрова", "Пётр Иванов"]
        analyze._NAME_ALIASES = analyze._aliases()
        try:
            self.assertEqual(analyze._canon_assignee("Анна"), "Анна Петрова")
            self.assertEqual(analyze._canon_assignee("Иванов"), "Пётр Иванов")
            self.assertEqual(analyze._canon_assignee("кто-то"), "")
        finally:
            analyze.EMPLOYEES, analyze._NAME_ALIASES = old


if __name__ == "__main__":
    unittest.main()
