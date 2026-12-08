"""Звонилка (meet/) и её связка со Scriba: страницы, ссылки, вход, передача записи в расшифровку.
LiveKit не нужен: проверяется всё, что не ходит в медиасервер. Нужны пакеты из app/ и meet/requirements.txt."""
import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp()
os.environ.update(VIEW_PASSWORD="secret-pw", DATA_DIR=os.path.join(TMP, "cards"), REC_DIR=os.path.join(TMP, "rec"),
                  TG_BOT_TOKEN="", TG_CHAT_ID="", VEXA_API_URL="", TEAM="", HOST_NAME="",
                  MEET_PUBLIC_URL="https://meet.example.com", MEET_API_URL="", MEET_TOKEN="panel-key",
                  MEET_INGEST_TOKEN="ingest-key", MEET_BRAND="Тест-связь", LIVEKIT_API_KEY="k", LIVEKIT_API_SECRET="s" * 32,
                  SCRIBA_URL="http://scriba.test")
os.makedirs(os.environ["REC_DIR"], exist_ok=True)

try:
    import livekit  # noqa: F401
    from aiohttp.test_utils import TestClient, TestServer
    HAVE = True
except ImportError:
    HAVE = False


def load_meet():
    spec = importlib.util.spec_from_file_location("meet_app", os.path.join(ROOT, "meet", "app.py"))
    mod = importlib.util.module_from_spec(spec)
    os.environ["DATA_DIR_SAVED"] = os.environ["DATA_DIR"]
    os.environ["DATA_DIR"], os.environ["OUT_DIR"] = os.path.join(TMP, "meet"), os.path.join(TMP, "meet", "out")
    try:
        spec.loader.exec_module(mod)
    finally:
        os.environ["DATA_DIR"] = os.environ["DATA_DIR_SAVED"]
    return mod


@unittest.skipUnless(HAVE, "нет пакетов звонилки (pip install -r meet/requirements.txt)")
class Meet(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_meet()

    async def asyncSetUp(self):
        self.app = self.m.make_app()
        self.app.on_startup.clear()   # без фоновых опросов
        self.app.on_cleanup.clear()
        self.cl = TestClient(TestServer(self.app))
        await self.cl.start_server()

    async def asyncTearDown(self):
        await self.cl.close()

    async def room(self, **body):
        r = await self.cl.post("/m/api/rooms", json=body, headers={"Authorization": "Bearer panel-key"})
        self.assertEqual(r.status, 200)
        return await r.json()

    async def test_rooms_need_key(self):
        r = await self.cl.post("/m/api/rooms", json={})
        self.assertEqual(r.status, 403)

    async def test_room_page_and_join(self):
        d = await self.room(title="Обсуждение")
        self.assertTrue(d["guest"].startswith("https://meet.example.com/"))
        page = await (await self.cl.get("/" + d["code"])).text()
        self.assertIn("Тест-связь", page)
        self.assertNotIn("__BRAND__", page)
        self.assertNotIn("__STATE__", page)
        self.assertIn('"team": false', page)
        host = await (await self.cl.get("/" + d["code"] + "?h=" + d["host"].split("h=")[1])).text()
        self.assertIn('"team": true', host)
        r = await self.cl.post("/api/join", json={"code": d["code"], "name": "Анна"}, headers={"Host": "meet.example.com"})
        j = await r.json()
        self.assertEqual(j["url"], "wss://meet.example.com")
        self.assertTrue(j["token"].count(".") == 2 and j["team"] is False)

    async def test_fixed_room_is_reused(self):
        a = await self.room(code="planerka", days=3650)
        b = await self.room(code="planerka", days=3650)
        self.assertEqual(a["guest"], b["guest"])

    async def test_gone_and_index(self):
        page = await (await self.cl.get("/nosuchroom")).text()
        self.assertIn('"gone": true', page)
        idx = await (await self.cl.get("/")).text()
        self.assertIn("Тест-связь", idx)

    @unittest.skipUnless(shutil.which("ffmpeg"), "нет ffmpeg")
    async def test_call_goes_to_scriba(self):
        """Звонок закончился: дорожки двух участников сводятся и вместе с разметкой уходят в Scriba → карточка."""
        sys.path.insert(0, os.path.join(ROOT, "app"))
        import analyze
        import meetapp
        m = self.m
        d = await self.room(title="Созвон с клиентом")
        cid, t0 = "20260303-100000-ab12", time.time() - 10
        with m.db() as con:
            con.execute("INSERT INTO calls(id, code, status, started_at, updated_at, participants, speakers) "
                        "VALUES(?,?,?,?,?,?,?)", (cid, d["code"], "recording", t0, t0, json.dumps(["Анна", "Борис"]),
                                                  json.dumps([{"start": t0 + 0.5, "end": t0 + 2, "name": "Анна"},
                                                              {"start": t0 + 2.5, "end": t0 + 4, "name": "Борис"}])))
        folder = m.OUT / d["code"] / cid
        folder.mkdir(parents=True, exist_ok=True)
        for i, f in enumerate((300, 500)):
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                            f"sine=frequency={f}:duration=5", "-f", "s16le", "-ar", "16000", "-ac", "1",
                            str(folder / f"TR_{i}.raw")], check=True)
        scriba = meetapp.app.test_client()
        seen = {}

        def fake_post(url, headers=None, files=None, data=None, timeout=None):
            self.assertEqual(url, "http://scriba.test/api/meet/ingest")
            name, fh, ctype = files["audio"]
            r = scriba.post("/api/meet/ingest", headers=headers, content_type="multipart/form-data",
                            data={**data, "audio": (fh, name, ctype)})

            class R:
                status_code = r.status_code
                def raise_for_status(self):
                    assert r.status_code == 200, r.get_data(as_text=True)
                def json(self):
                    return r.get_json()
            return R()

        def fake_transcribe(wav, **kw):
            seen["speakers"] = kw.get("speakers")
            return "[00:00] Анна: обсудили запуск и сроки по проекту, договорились созвониться. " * 3

        import requests
        real = requests.post, meetapp.transcribe_wav, analyze.analyze
        requests.post, meetapp.transcribe_wav = fake_post, fake_transcribe
        analyze.analyze = lambda *a, **k: {"summary": "Обсудили запуск.", "kind": "Созвон", "summary_long": {},
                                           "tasks": [], "participants": [], "topics": [], "responsibilities": []}
        try:
            await m.finalize(cid, t0, heard=3.0)
            with m.db() as con:
                row = con.execute("SELECT * FROM calls WHERE id=?", (cid,)).fetchone()
            self.assertEqual(row["status"], "transcribing", row["error"])
            tid = row["ingest_id"]
            card = os.path.join(meetapp.DATA, tid + ".json")
            for _ in range(100):
                if os.path.exists(card):
                    break
                await asyncio.sleep(0.2)
        finally:
            requests.post, meetapp.transcribe_wav, analyze.analyze = real
        item = json.load(open(card, encoding="utf-8"))
        self.assertEqual(item["platform"], "meet")
        self.assertEqual(item["summary"], "Обсудили запуск.")
        self.assertEqual(sorted(item["participants"]), ["Анна", "Борис"])
        self.assertEqual([n for _, _, n in seen["speakers"]], ["Анна", "Борис"])
        st = scriba.get("/api/meet/ingest/" + tid, headers={"Authorization": "Bearer ingest-key"}).get_json()
        self.assertEqual(st["status"], "done")


if __name__ == "__main__":
    unittest.main()
