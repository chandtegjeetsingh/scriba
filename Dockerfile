FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg xvfb xauth pulseaudio pulseaudio-utils xdotool fonts-dejavu-core fonts-noto-color-emoji tini \
    && rm -rf /var/lib/apt/lists/*
COPY app/requirements.txt /tmp/requirements.txt
# Google Chrome нужен именно настоящий (бот Телемоста и сборка PDF); сборка только для x86-64
RUN pip install --no-cache-dir -r /tmp/requirements.txt && playwright install --with-deps chrome \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY app/ /app/
ENV PYTHONUNBUFFERED=1 BIND=0.0.0.0 PORT=8770 DATA_DIR=/data/cards REC_DIR=/data/recordings BOT_OUT=/data/recordings
EXPOSE 8770
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "meetapp.py"]
