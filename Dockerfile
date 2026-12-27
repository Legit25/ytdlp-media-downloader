FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    MAX_FILESIZE_MB=500 \
    MAX_CONCURRENT_DOWNLOADS=2 \
    DOWNLOAD_TIMEOUT_SECONDS=300

# ffmpeg is required by yt-dlp to merge separate video/audio streams (e.g. 1080p/1440p)
# and to convert extracted audio (MP3/M4A/Opus).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY templates ./templates
COPY static ./static

RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8080

CMD ["python", "app.py"]
