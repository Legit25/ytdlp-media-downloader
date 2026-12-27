FROM denoland/deno:bin AS deno

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    MAX_FILESIZE_MB=500 \
    MAX_CONCURRENT_DOWNLOADS=2 \
    DOWNLOAD_TIMEOUT_SECONDS=300

# ffmpeg merges separate video/audio streams (720p-1440p) and converts audio.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Deno JS runtime is used by yt-dlp (+ yt-dlp-ejs from yt-dlp[default]) for YouTube extraction.
COPY --from=deno /deno /usr/local/bin/deno
RUN chmod 755 /usr/local/bin/deno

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
