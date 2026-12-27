# Media Downloader (Minimal `yt-dlp` Web Utility)

A minimal, formal web application powered by `yt-dlp` with zero persistent storage:

- **3 download modes only:** Video + Audio (`both`), Video Only (`video`), Audio Only (`audio`)
- **Video quality cap:** `144p`, `240p`, `360p`, `480p`, `720p`, `1080p`, `1440p`
- **Audio formats:** Best Available (Original), or `MP3` / `M4A` / `Opus` (when `ffmpeg` is available)
- **Immediate cleanup:** Each request runs in an isolated temporary directory with `--no-cache-dir`, `--no-cookies-from-browser`, and trapped `TMPDIR`/`TEMP`/`TMP`/`XDG_CACHE_HOME`. The entire directory is deleted immediately after the stream finishes, fails, or disconnects. No database, history, logs, or Google Drive backup are used.
- **Optional ephemeral `cookies.txt`:** Disabled by default. If a site blocks normal cookieless downloads, users can optionally attach a Netscape-format `cookies.txt` (max 512 KB) for that single download. It is saved with owner-only permissions (`0600`) inside the request's temporary folder, zero-overwritten and deleted immediately once `yt-dlp` finishes (even before streaming ends), and wiped again on error or disconnect. Use this only over HTTPS on a deployment you trust.

## Why GitHub alone cannot run this site

GitHub stores source code and **GitHub Pages only serves static HTML/CSS/JS** — it cannot run Python or execute `yt-dlp`. To put this website online:

1. Push **only this `web_app/` folder** to a GitHub repository (do **not** upload `runtime/`, `tools/`, `Settings/`, `Downloads/`, or `Media Downloader.exe`).
2. Connect that GitHub repository to a container host that runs Docker (`render.yaml` is already included for Render, and the `Dockerfile` also works on Railway, Fly.io, Koyeb, Hugging Face Spaces, or any VPS).

> **Google Drive backup:** Not needed here because files are streamed straight to your browser and purged immediately from temporary disk space.

## 1. Push this folder to GitHub

From inside `web_app/`:

```bash
git init
git add .
git commit -m "Initial minimal yt-dlp web downloader"
git branch -M main
git remote add origin https://github.com/<your-username>/<your-repo>.git
git push -u origin main
```

## 2. Deploy from GitHub

### Option A: Render (using included `render.yaml`)

1. Sign in at Render and choose **New + -> Blueprint** (or **Web Service**).
2. Connect your GitHub repository.
3. Render detects `render.yaml` and builds the `Dockerfile` (includes Python 3.12, `ffmpeg`, `yt-dlp`, `Flask`, and `waitress`).
4. Health check endpoint: `/health`.

### Option B: Any Docker host (Railway, Fly.io, Koyeb, VPS)

```bash
docker build -t ytdlp-web .
docker run --rm -p 8080:8080 ytdlp-web
```

## 3. Run locally

```bash
pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:8080`.

### Optional environment variables

| Variable | Default | Purpose |
|---|---|---|
| `HOST` | `0.0.0.0` | Bind address |
| `PORT` | `8080` | Listening port |
| `MAX_FILESIZE_MB` | `500` | Max file size allowed per download |
| `MAX_CONCURRENT_DOWNLOADS` | `2` | Concurrent download limit |
| `DOWNLOAD_TIMEOUT_SECONDS` | `300` | Subprocess timeout per request |
| `YTDLP_PATH` | *(auto)* | Explicit path to `yt-dlp` binary |
| `FFMPEG_LOCATION` | *(auto)* | Explicit path to `ffmpeg` binary or folder |
| `EPHEMERAL_ROOT` | *(OS temp)* | Base directory for per-request temp folders |

## Notes & limitations

- **Cloud IP restrictions:** Some video platforms rate-limit or block datacenter IP addresses with sign-in/bot checks. Public requests run cookieless by default; users can optionally attach a single-use `cookies.txt` that is shredded and removed immediately after the download.
- **`ffmpeg`:** `yt-dlp` needs `ffmpeg` to merge separate video + audio streams (common above 360p/720p) and to convert audio formats (`mp3`/`m4a`/`opus`). The `Dockerfile` installs `ffmpeg` automatically.
- **Keep `yt-dlp` updated:** Rebuild/redeploy periodically to pull the latest `yt-dlp` release.
- **Authorized use:** Use only with publicly accessible media you are authorized to download.
