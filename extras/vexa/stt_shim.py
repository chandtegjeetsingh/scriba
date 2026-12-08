#!/usr/bin/env python3
"""Переходник транскрибации Vexa -> Groq.

Бот Vexa шлёт OpenAI-параметры, которых Groq не знает: `timestamp_granularities` без `[]`,
`max_speech_duration_s`, `min_silence_duration_ms` — Groq на каждый запрос отвечает 400,
и расшифровка встречи остаётся пустой. Здесь чистим запрос, просим у Groq сегменты и слова
и раскладываем слова по сегментам (Vexa берёт их из segments[i].words).

Слушает только шлюз Docker-сети vexa-lite-net — снаружи сервера не виден.
"""
import os
import sys

import requests
from flask import Flask, Response, jsonify, request

sys.path.insert(0, os.environ.get("SCRIBA_APP", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "app")))
import analyze  # noqa: E402  (ключ из GROQ_API_KEY)

GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
SECRET = os.environ.get("STT_SHIM_TOKEN", "")
PASS_FIELDS = ("model", "language", "prompt", "temperature", "response_format")

app = Flask(__name__)


@app.get("/health")
def health():
    return jsonify(ok=True)


@app.post("/v1/audio/transcriptions")
def transcriptions():
    if SECRET and request.headers.get("Authorization", "") != f"Bearer {SECRET}":
        return jsonify(error={"message": "unauthorized"}), 401
    f = request.files.get("file")
    if not f:
        return jsonify(error={"message": "file is required"}), 400
    fmt = request.form.get("response_format") or "json"
    data = [(k, request.form[k]) for k in PASS_FIELDS if request.form.get(k)]
    if fmt == "verbose_json":
        data += [("timestamp_granularities[]", "segment"), ("timestamp_granularities[]", "word")]
    r = requests.post(GROQ_URL, headers={"Authorization": "Bearer " + analyze._groq_key()},
                      files={"file": (f.filename or "audio.wav", f.stream,
                                      f.mimetype or "application/octet-stream")},
                      data=data, timeout=120)
    if r.status_code != 200 or fmt != "verbose_json":
        return Response(r.content, status=r.status_code,
                        content_type=r.headers.get("Content-Type", "application/json"))
    d = r.json()
    words = d.get("words") or []
    for s in d.get("segments") or []:
        s["words"] = [w for w in words if s.get("start", 0) <= w.get("start", 0) < s.get("end", 0)]
    return jsonify(d)


if __name__ == "__main__":
    app.run(host=os.environ.get("STT_SHIM_HOST", "172.25.0.1"),
            port=int(os.environ.get("STT_SHIM_PORT", "8097")), threaded=True)
