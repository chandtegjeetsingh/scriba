FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tini && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
COPY static ./static
ENV PYTHONUNBUFFERED=1 OUT_DIR=/data/meet/out DATA_DIR=/data/meet
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "app.py"]
