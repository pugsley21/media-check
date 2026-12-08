FROM python:3.12-slim

LABEL org.opencontainers.image.title="media-check" \
      org.opencontainers.image.description="Finds empty, truncated and unreadable video and JPEG files, with a web report" \
      org.opencontainers.image.source="https://github.com/pugsley21/media-check" \
      org.opencontainers.image.licenses="MIT"

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY checker.py app.py ./
COPY static ./static

ENV MEDIA_PATHS=/media \
    DB_PATH=/data/media_check.db \
    JOBS=4 \
    SCAN_INTERVAL_HOURS=0 \
    SCAN_ON_START=false \
    PYTHONUNBUFFERED=1

EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/status')"

# one worker on purpose: the scanner runs in a background thread inside that process
CMD ["gunicorn", "-w", "1", "--threads", "8", "-b", "0.0.0.0:8080", "--access-logfile", "-", "app:app"]
