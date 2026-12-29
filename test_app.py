"""Unit and integration tests for the minimal yt-dlp web downloader."""

from __future__ import annotations

import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import app as web_app
import flask.testing

# Bundled portable Python strips .dist-info metadata; seed Flask's cached string if needed.
if not getattr(flask.testing, "_werkzeug_version", ""):
    try:
        flask.testing._get_werkzeug_version()
    except Exception:
        flask.testing._werkzeug_version = "3.0.0"


class ValidationTests(unittest.TestCase):
    def test_validate_public_url_rejects_unsafe_inputs(self):
        bad_urls = [
            "",
            "ftp://example.com/file.mp4",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "https://user:pass@example.com/video",
            "https://example.com:8443/video",
            "https://example.com/a\\b",
            "https://example.com/video\nX-Injected: 1",
            "http://localhost/video",
            "http://sub.localhost/video",
            "http://printer.local/video",
            "http://127.0.0.1/video",
            "http://10.0.0.1/video",
            "http://172.16.5.4/video",
            "http://192.168.1.10/video",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/video",
            "http://[::ffff:127.0.0.1]/video",
            "http://0.0.0.0/video",
            "https://example.com/" + ("a" * 2100),
        ]
        for bad in bad_urls:
            with self.subTest(url=bad[:60]):
                with self.assertRaises(ValueError):
                    web_app.validate_public_url(bad, resolve_dns=False)

    def test_validate_public_url_blocks_private_dns_resolution(self):
        fake_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.25", 443))]
        with mock.patch("app.socket.getaddrinfo", return_value=fake_info):
            with self.assertRaises(ValueError):
                web_app.validate_public_url("https://public.example/video", resolve_dns=True)

    def test_validate_public_url_accepts_global_dns(self):
        fake_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with mock.patch("app.socket.getaddrinfo", return_value=fake_info):
            url = web_app.validate_public_url("  https://example.com/watch?v=123  ", resolve_dns=True)
        self.assertEqual(url, "https://example.com/watch?v=123")

    def test_validate_options(self):
        for q in (144, 240, 360, 480, 720, 1080, 1440):
            self.assertEqual(web_app.validate_options("both", str(q), "best", True), ("both", q, "best"))
            self.assertEqual(web_app.validate_options("video", str(q), "mp3", False), ("video", q, "best"))

        self.assertEqual(web_app.validate_options("audio", "720", "best", False), ("audio", None, "best"))
        self.assertEqual(web_app.validate_options("audio", "720", "mp3", True), ("audio", None, "mp3"))

        with self.assertRaises(ValueError):
            web_app.validate_options("audio", "720", "mp3", False)
        with self.assertRaises(ValueError):
            web_app.validate_options("both", "2160", "best", True)
        with self.assertRaises(ValueError):
            web_app.validate_options("both", "4320", "best", True)
        with self.assertRaises(ValueError):
            web_app.validate_options("video", "100", "best", True)
        with self.assertRaises(ValueError):
            web_app.validate_options("playlist", "720", "best", True)
        with self.assertRaises(ValueError):
            web_app.validate_options("audio", "720", "flac", True)

    def test_filename_sanitization_and_redaction(self):
        self.assertEqual(web_app.sanitize_title("CON"), "_CON")
        self.assertEqual(web_app.sanitize_title('a/b\\c:d*e?"f<g>h|i'), "a b c d e f g h i")
        self.assertEqual(web_app.build_download_filename("Clip", ".mp4", "both", 1080), "Clip [1080p].mp4")
        self.assertEqual(web_app.build_download_filename("Clip", ".mp4", "video", 480), "Clip [video-only 480p].mp4")
        self.assertEqual(web_app.build_download_filename("Song", ".mp3", "audio", None), "Song [audio].mp3")

        header = web_app.build_content_disposition("Demo Video [720p].mp4")
        self.assertTrue(header.startswith('attachment; filename="Demo Video [720p].mp4"'))

        redacted = web_app.redact_error("failed https://secret.example/a?sig=1 cookie=abc /tmp/job_1/media.mp4")
        self.assertNotIn("secret.example", redacted)
        self.assertNotIn("cookie=abc", redacted)
        self.assertNotIn("/tmp/job_1", redacted)


class CommandBuilderTests(unittest.TestCase):
    def test_format_selectors_and_ephemeral_flags(self):
        job_dir = Path(tempfile.gettempdir()) / "unit_test_job_dir"
        cmd = web_app.build_ytdlp_command(
            ytdlp_cmd=["yt-dlp"],
            url="https://example.com/watch?v=1",
            mode="audio",
            quality=None,
            audio_format="mp3",
            job_dir=job_dir,
            ffmpeg_path="/usr/bin/ffmpeg",
        )
        for required_flag in (
            "--ignore-config",
            "--no-config-locations",
            "--no-plugin-dirs",
            "--no-cache-dir",
            "--no-cookies",
            "--no-cookies-from-browser",
            "--no-playlist",
            "--no-simulate",
            "--max-filesize",
            "--ffmpeg-location",
            "-x",
            "--audio-format",
            "mp3",
        ):
            self.assertIn(required_flag, cmd)
        self.assertEqual(cmd[-2:], ["--", "https://example.com/watch?v=1"])

        self.assertIn("bv[height<=1440]", web_app.build_format_selector("video", 1440, True))
        self.assertNotIn("+ba", web_app.build_format_selector("video", 720, True))
        self.assertIn("+ba", web_app.build_format_selector("both", 720, True))
        self.assertEqual(web_app.build_format_selector("both", 720, False), "b[height<=720]/b[width<=720]")
        self.assertEqual(web_app.build_format_selector("audio", None, False), "ba/b")

        cookies_file = job_dir / "cookies.txt"
        cmd_with_cookies = web_app.build_ytdlp_command(
            ytdlp_cmd=["yt-dlp"],
            url="https://example.com/watch?v=1",
            mode="both",
            quality=720,
            audio_format="best",
            job_dir=job_dir,
            ffmpeg_path="/usr/bin/ffmpeg",
            cookies_path=cookies_file,
        )
        self.assertIn("--cookies", cmd_with_cookies)
        self.assertIn(str(cookies_file), cmd_with_cookies)
        self.assertNotIn("--no-cookies", cmd_with_cookies)
        self.assertIn("--no-cookies-from-browser", cmd_with_cookies)

    def test_cookie_validation_rules(self):
        sample = (
            "# Netscape HTTP Cookie File\n"
            "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1900000000\tSID\tvalue123\n"
        ).encode("utf-8")
        self.assertEqual(web_app.validate_cookies_bytes(sample), sample)

        no_header = b".example.com\tTRUE\t/\tTRUE\t1900000000\tfoo\tbar\n"
        normalized = web_app.validate_cookies_bytes(no_header)
        self.assertTrue(normalized.startswith(b"# Netscape HTTP Cookie File\n"))

        with self.assertRaises(ValueError):
            web_app.validate_cookies_bytes(b"not a cookie file at all")
        with self.assertRaises(ValueError):
            web_app.validate_cookies_bytes(b"abc\x00def")
        with self.assertRaises(ValueError):
            web_app.validate_cookies_bytes(b"a" * (web_app.MAX_COOKIES_BYTES + 1))

    def test_friendly_ytdlp_error_details(self):
        msg = web_app.friendly_ytdlp_error(
            "ERROR: [youtube] abc123: Video unavailable. This content isn't available, try again later.",
            "",
            "both",
            720,
            used_cookies=True,
        )
        self.assertIn("datacenter IP", msg)
        self.assertIn("ERROR: [youtube] abc123", msg)

        msg_non404 = web_app.friendly_ytdlp_error(
            "ERROR: Failed with code 1404", "", "both", 720, used_cookies=False
        )
        self.assertNotIn("has been removed", msg_non404)
        self.assertIn("1404", msg_non404)

        msg_404 = web_app.friendly_ytdlp_error(
            "ERROR: HTTP Error 404: Not Found", "", "both", 720, used_cookies=False
        )
        self.assertIn("unavailable or has been removed", msg_404)


class EphemeralCleanupAndHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp_root = Path(tempfile.mkdtemp(prefix="ytdlp_test_root_"))
        self.orig_root = web_app.CACHE_ROOT
        web_app.CACHE_ROOT = self.temp_root
        self.app = web_app.create_app()
        self.client = self.app.test_client()

    def tearDown(self):
        web_app.CACHE_ROOT = self.orig_root
        shutil.rmtree(self.temp_root, ignore_errors=True)

    def test_home_health_and_security_headers(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        for text in ("Video + Audio", "Video Only", "Audio Only", "144p", "720p", "1080p", "1440p"):
            self.assertIn(text, body)
        self.assertNotIn("2160p", body)
        self.assertIn("no-store", r.headers.get("Cache-Control", ""))
        self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(r.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(r.headers.get("Referrer-Policy"), "no-referrer")
        self.assertIn("script-src 'self'", r.headers.get("Content-Security-Policy", ""))

        h = self.client.get("/health")
        self.assertEqual(h.status_code, 200)
        data = h.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["storage_policy"], "ephemeral-immediate-delete")
        self.assertEqual(data["active_downloads"], 0)

    def test_invalid_download_returns_inline_error(self):
        r = self.client.post(
            "/download",
            data={"url": "http://127.0.0.1/secret", "mode": "both", "quality": "720"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("Private or local IP addresses are not allowed.", r.get_data(as_text=True))

    def test_successful_stream_deletes_temp_dir_immediately(self):
        created_dirs: list[Path] = []
        payload = b"FAKE_MP4_DATA_" * 5000

        def fake_run(url, mode, quality, audio_format, job_dir, cookies_path=None):
            created_dirs.append(job_dir)
            out_file = job_dir / "out" / "media.mp4"
            out_file.write_bytes(payload)
            # Simulate stray cache file inside job_dir.
            (job_dir / ".cache" / "ytdlp.json").write_text("{}", encoding="utf-8")
            (job_dir / "out" / "media.mp4.part").write_bytes(b"partial")
            return out_file, "Test Video"

        fake_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with (
            mock.patch("app.socket.getaddrinfo", return_value=fake_info),
            mock.patch("app.find_ffmpeg_path", return_value="/usr/bin/ffmpeg"),
            mock.patch("app.run_ytdlp_download", side_effect=fake_run),
        ):
            r = self.client.post(
                "/download",
                data={
                    "url": "https://example.com/watch?v=1",
                    "mode": "both",
                    "quality": "1080",
                    "download_token": "abcdef1234567890",
                },
                buffered=False,
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["Content-Length"], str(len(payload)))
            self.assertIn("Test Video [1080p].mp4", r.headers["Content-Disposition"])
            self.assertIn("dl_done=abcdef1234567890", r.headers.get("Set-Cookie", ""))
            self.assertEqual(len(created_dirs), 1)
            self.assertTrue(created_dirs[0].exists())

            received = r.get_data()
            r.close()

        self.assertEqual(received, payload)
        self.assertFalse(created_dirs[0].exists(), "Temporary directory must be deleted immediately")
        self.assertEqual(list(self.temp_root.iterdir()), [])
        self.assertEqual(self.client.get("/health").get_json()["active_downloads"], 0)

    def test_early_disconnect_deletes_temp_dir_immediately(self):
        created_dirs: list[Path] = []
        payload = b"X" * (600 * 1024)

        def fake_run(url, mode, quality, audio_format, job_dir, cookies_path=None):
            created_dirs.append(job_dir)
            out_file = job_dir / "out" / "media.mp4"
            out_file.write_bytes(payload)
            return out_file, "Abort Test"

        fake_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with (
            mock.patch("app.socket.getaddrinfo", return_value=fake_info),
            mock.patch("app.run_ytdlp_download", side_effect=fake_run),
        ):
            r = self.client.post(
                "/download",
                data={"url": "https://example.com/v", "mode": "video", "quality": "720"},
                buffered=False,
            )
            it = r.response
            _first_chunk = next(it)
            r.close()

        self.assertEqual(len(created_dirs), 1)
        self.assertFalse(created_dirs[0].exists())
        self.assertEqual(self.client.get("/health").get_json()["active_downloads"], 0)

    def test_failed_download_deletes_temp_dir_and_preserves_input(self):
        created_dirs: list[Path] = []

        def fake_fail(url, mode, quality, audio_format, job_dir, cookies_path=None):
            created_dirs.append(job_dir)
            (job_dir / "out" / "partial.part").write_bytes(b"123")
            raise RuntimeError("No video-only stream is available at or below 1440p for this link.")

        fake_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with (
            mock.patch("app.socket.getaddrinfo", return_value=fake_info),
            mock.patch("app.run_ytdlp_download", side_effect=fake_fail),
        ):
            r = self.client.post(
                "/download",
                data={"url": "https://example.com/v", "mode": "video", "quality": "1440"},
            )
        self.assertEqual(r.status_code, 502)
        text = r.get_data(as_text=True)
        self.assertIn("No video-only stream is available", text)
        self.assertIn("https://example.com/v", text)
        self.assertEqual(len(created_dirs), 1)
        self.assertFalse(created_dirs[0].exists())
        self.assertEqual(self.client.get("/health").get_json()["active_downloads"], 0)

    def test_stale_dir_sweep_respects_active_dir(self):
        active = web_app.create_job_dir()
        stale = self.temp_root / "job_stale_old"
        stale.mkdir()
        (stale / "leftover.mp4").write_bytes(b"old")
        old_time = time.time() - 3600
        os.utime(stale, (old_time, old_time))

        try:
            removed = web_app.sweep_stale_dirs(max_age_seconds=60)
            self.assertEqual(removed, 1)
            self.assertFalse(stale.exists())
            self.assertTrue(active.exists())
        finally:
            web_app.remove_job_dir(active)
        self.assertFalse(active.exists())

    def test_concurrency_limit_returns_429(self):
        fake_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        # Drain all semaphore permits temporarily.
        acquired = 0
        while web_app._DOWNLOAD_SLOTS.acquire(blocking=False):
            acquired += 1
        try:
            with mock.patch("app.socket.getaddrinfo", return_value=fake_info):
                r = self.client.post(
                    "/download",
                    data={"url": "https://example.com/v", "mode": "audio", "audio_format": "best"},
                )
            self.assertEqual(r.status_code, 429)
            self.assertIn("busy handling other downloads", r.get_data(as_text=True))
        finally:
            for _ in range(acquired):
                web_app._DOWNLOAD_SLOTS.release()

    def test_waitress_live_smoke(self):
        """Start waitress on an ephemeral port, probe endpoints, then stop."""
        import urllib.parse
        import urllib.request
        from waitress.server import create_server

        created_dirs: list[Path] = []
        payload = b"WAITRESS_STREAM_CHUNK_" * 4000

        def fake_run(url, mode, quality, audio_format, job_dir, cookies_path=None):
            created_dirs.append(job_dir)
            out_file = job_dir / "out" / "media.mp4"
            out_file.write_bytes(payload)
            return out_file, "Live Test"

        server = create_server(self.app, host="127.0.0.1", port=0, threads=4)
        port = server.effective_port
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(base + "/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b'"status":"ok"', resp.read().replace(b" ", b""))
            with urllib.request.urlopen(base + "/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b"Media Downloader", resp.read())
            with urllib.request.urlopen(base + "/static/style.css", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            with urllib.request.urlopen(base + "/static/app.js", timeout=5) as resp:
                self.assertEqual(resp.status, 200)

            form = urllib.parse.urlencode(
                {"url": "https://example.com/v", "mode": "both", "quality": "720"}
            ).encode("utf-8")
            req = urllib.request.Request(base + "/download", data=form, method="POST")
            with (
                mock.patch("app.validate_public_url", return_value="https://example.com/v"),
                mock.patch("app.find_ffmpeg_path", return_value="/usr/bin/ffmpeg"),
                mock.patch("app.run_ytdlp_download", side_effect=fake_run),
            ):
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    data = resp.read()
                    self.assertEqual(data, payload)
                    self.assertIn("Live Test [720p].mp4", resp.headers.get("Content-Disposition", ""))
            # Give waitress a brief tick to finish calling close() hook.
            deadline = time.time() + 2.0
            while created_dirs and created_dirs[0].exists() and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual(len(created_dirs), 1)
            self.assertFalse(created_dirs[0].exists(), "Temp dir must be purged after waitress stream")
        finally:
            server.close()
            thread.join(timeout=3)

    def test_ephemeral_cookies_shredded_before_streaming_and_on_error(self):
        import io

        cookie_data = (
            b"# Netscape HTTP Cookie File\n"
            b".example.com\tTRUE\t/\tTRUE\t1900000000\tSESSION\tsupersecret\n"
        )
        seen: dict = {}
        payload = b"COOKIE_MEDIA_OK" * 200

        def fake_run(url, mode, quality, audio_format, job_dir, cookies_path=None):
            seen["job_dir"] = job_dir
            seen["cookies_path"] = cookies_path
            seen["existed_during_run"] = cookies_path is not None and cookies_path.is_file()
            seen["contents_matched"] = cookies_path.read_bytes() == cookie_data
            out_file = job_dir / "out" / "media.mp4"
            out_file.write_bytes(payload)
            return out_file, "Cookies Clip"

        fake_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with (
            mock.patch("app.socket.getaddrinfo", return_value=fake_info),
            mock.patch("app.find_ffmpeg_path", return_value="/usr/bin/ffmpeg"),
            mock.patch("app.run_ytdlp_download", side_effect=fake_run),
        ):
            r = self.client.post(
                "/download",
                data={
                    "url": "https://example.com/v",
                    "mode": "both",
                    "quality": "720",
                    "cookies_file": (io.BytesIO(cookie_data), "cookies.txt"),
                },
                content_type="multipart/form-data",
                buffered=False,
            )
            self.assertEqual(r.status_code, 200)
            self.assertTrue(seen["existed_during_run"])
            self.assertTrue(seen["contents_matched"])
            # Cookies must ALREADY be gone even before the HTTP body finishes streaming.
            self.assertFalse(seen["cookies_path"].exists())
            body = r.get_data()
            r.close()
        self.assertEqual(body, payload)
        self.assertFalse(seen["job_dir"].exists())

        # Failure path must also shred & delete cookies.txt.
        failed_paths: dict = {}

        def fake_fail(url, mode, quality, audio_format, job_dir, cookies_path=None):
            failed_paths["dir"] = job_dir
            failed_paths["cookies"] = cookies_path
            raise RuntimeError("Sign in to confirm you're not a bot")

        with (
            mock.patch("app.socket.getaddrinfo", return_value=fake_info),
            mock.patch("app.run_ytdlp_download", side_effect=fake_fail),
        ):
            r2 = self.client.post(
                "/download",
                data={
                    "url": "https://example.com/v",
                    "mode": "audio",
                    "audio_format": "best",
                    "cookies_file": (io.BytesIO(cookie_data), "cookies.txt"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(r2.status_code, 502)
        self.assertFalse(failed_paths["cookies"].exists())
        self.assertFalse(failed_paths["dir"].exists())

        # Invalid cookies upload must be rejected cleanly with 400.
        with mock.patch("app.socket.getaddrinfo", return_value=fake_info):
            r3 = self.client.post(
                "/download",
                data={
                    "url": "https://example.com/v",
                    "mode": "both",
                    "quality": "720",
                    "cookies_file": (io.BytesIO(b"random garbage"), "bad.txt"),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(r3.status_code, 400)
        self.assertIn("Netscape cookies.txt", r3.get_data(as_text=True))


class AdminCookiesTests(unittest.TestCase):
    def setUp(self):
        self.temp_root = Path(tempfile.mkdtemp(prefix="ytdlp_admin_jobs_"))
        self.admin_dir = Path(tempfile.mkdtemp(prefix="ytdlp_admin_state_"))
        self.orig_root = web_app.CACHE_ROOT
        self.orig_admin_dir = web_app.ADMIN_STATE_DIR
        self.orig_cookies = web_app.SHARED_COOKIES_PATH
        self.orig_meta = web_app.SHARED_COOKIES_META_PATH

        web_app.CACHE_ROOT = self.temp_root
        web_app.ADMIN_STATE_DIR = self.admin_dir
        web_app.SHARED_COOKIES_PATH = self.admin_dir / "cookies.txt"
        web_app.SHARED_COOKIES_META_PATH = self.admin_dir / "cookies_meta.json"
        web_app._LOGIN_FAILS_BY_IP.clear()
        web_app._LOGIN_FAILS_GLOBAL.clear()

    def tearDown(self):
        web_app.CACHE_ROOT = self.orig_root
        web_app.ADMIN_STATE_DIR = self.orig_admin_dir
        web_app.SHARED_COOKIES_PATH = self.orig_cookies
        web_app.SHARED_COOKIES_META_PATH = self.orig_meta
        web_app._LOGIN_FAILS_BY_IP.clear()
        web_app._LOGIN_FAILS_GLOBAL.clear()
        shutil.rmtree(self.temp_root, ignore_errors=True)
        shutil.rmtree(self.admin_dir, ignore_errors=True)

    @staticmethod
    def _extract_csrf(html: str) -> str:
        import re
        match = re.search(r'name="csrf_token" value="([a-f0-9]+)"', html)
        assert match is not None, "CSRF token missing from HTML"
        return match.group(1)

    def test_admin_fails_closed_when_unconfigured(self):
        with mock.patch.dict(os.environ, {"ADMIN_USERNAME": "", "ADMIN_PASSWORD": ""}, clear=False):
            app = web_app.create_app()
            client = app.test_client()
            r = client.get("/admin")
            self.assertEqual(r.status_code, 503)
            self.assertIn("ADMIN_USERNAME", r.get_data(as_text=True))

    def test_admin_auth_csrf_and_rate_limit(self):
        env = {"ADMIN_USERNAME": "owner", "ADMIN_PASSWORD": "StrongPassword!123", "YTDLP_COOKIES_B64": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            app = web_app.create_app()
            client = app.test_client()

            # Missing/invalid CSRF rejected
            client.get("/admin")
            bad_csrf = client.post("/admin/login", data={"username": "owner", "password": "StrongPassword!123", "csrf_token": "wrong"})
            self.assertEqual(bad_csrf.status_code, 403)

            # Unauthenticated upload rejected
            html = client.get("/admin").get_data(as_text=True)
            csrf = self._extract_csrf(html)
            no_auth = client.post("/admin/cookies", data={"csrf_token": csrf})
            self.assertEqual(no_auth.status_code, 401)

            # Five bad logins trigger rate limit on next attempt
            for _ in range(5):
                r_bad = client.post("/admin/login", data={"username": "owner", "password": "wrong", "csrf_token": csrf})
                self.assertEqual(r_bad.status_code, 401)
            r_limited = client.post("/admin/login", data={"username": "owner", "password": "StrongPassword!123", "csrf_token": csrf})
            self.assertEqual(r_limited.status_code, 429)

    def test_admin_upload_applies_copy_to_public_downloads_and_deletes(self):
        import io

        master_cookies = (
            b"# Netscape HTTP Cookie File\n"
            b"#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t1900000000\tSID\tTOP_SECRET_VALUE\n"
        )
        visitor_cookies = (
            b"# Netscape HTTP Cookie File\n"
            b".example.com\tTRUE\t/\tTRUE\t1900000000\tVIS\tVISITOR_ONLY_VALUE\n"
        )
        env = {"ADMIN_USERNAME": "owner", "ADMIN_PASSWORD": "StrongPassword!123", "YTDLP_COOKIES_B64": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            app = web_app.create_app()
            admin_client = app.test_client()
            public_client = app.test_client()

            login_html = admin_client.get("/admin").get_data(as_text=True)
            csrf = self._extract_csrf(login_html)
            r_login = admin_client.post(
                "/admin/login",
                data={"username": "owner", "password": "StrongPassword!123", "csrf_token": csrf},
                follow_redirects=True,
            )
            self.assertEqual(r_login.status_code, 200)
            dash_html = r_login.get_data(as_text=True)
            self.assertIn("Not set", dash_html)
            dash_csrf = self._extract_csrf(dash_html)

            r_up = admin_client.post(
                "/admin/cookies",
                data={
                    "csrf_token": dash_csrf,
                    "cookies_file": (io.BytesIO(master_cookies), "cookies.txt"),
                },
                content_type="multipart/form-data",
                follow_redirects=True,
            )
            self.assertEqual(r_up.status_code, 200)
            up_html = r_up.get_data(as_text=True)
            self.assertIn("Active", up_html)
            self.assertIn("Cookies uploaded and activated", up_html)
            # Raw cookie values must NEVER appear on the admin page.
            self.assertNotIn("TOP_SECRET_VALUE", up_html)

            # Public visitor download automatically receives an isolated copy of admin cookies.
            seen: dict = {}
            fake_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

            def fake_run(url, mode, quality, audio_format, job_dir, cookies_path=None):
                seen["cookies_path"] = cookies_path
                seen["content"] = cookies_path.read_bytes() if cookies_path else None
                seen["job_dir"] = job_dir
                # Simulate yt-dlp rewriting its passed cookie file on exit.
                if cookies_path is not None:
                    cookies_path.write_bytes(b"MUTATED_BY_YTDLP")
                out_file = job_dir / "out" / "media.mp4"
                out_file.write_bytes(b"VIDEO_BYTES")
                return out_file, "Shared Cookie Clip"

            with (
                mock.patch("app.socket.getaddrinfo", return_value=fake_info),
                mock.patch("app.find_ffmpeg_path", return_value="/usr/bin/ffmpeg"),
                mock.patch("app.run_ytdlp_download", side_effect=fake_run),
            ):
                r_dl = public_client.post(
                    "/download",
                    data={"url": "https://example.com/v", "mode": "both", "quality": "720"},
                )
            self.assertEqual(r_dl.status_code, 200)
            self.assertEqual(r_dl.get_data(), b"VIDEO_BYTES")
            self.assertEqual(seen["content"], master_cookies)
            # Job copy must be deleted, master file must remain intact and unmutated.
            self.assertFalse(seen["cookies_path"].exists())
            self.assertFalse(seen["job_dir"].exists())
            self.assertNotEqual(seen["cookies_path"], web_app.SHARED_COOKIES_PATH)
            self.assertEqual(web_app.SHARED_COOKIES_PATH.read_bytes(), master_cookies)

            # Per-request visitor cookie overrides admin cookie without changing master.
            with (
                mock.patch("app.socket.getaddrinfo", return_value=fake_info),
                mock.patch("app.find_ffmpeg_path", return_value="/usr/bin/ffmpeg"),
                mock.patch("app.run_ytdlp_download", side_effect=fake_run),
            ):
                r_override = public_client.post(
                    "/download",
                    data={
                        "url": "https://example.com/v",
                        "mode": "both",
                        "quality": "720",
                        "cookies_file": (io.BytesIO(visitor_cookies), "v.txt"),
                    },
                    content_type="multipart/form-data",
                )
            self.assertEqual(r_override.status_code, 200)
            self.assertEqual(seen["content"], visitor_cookies)
            self.assertEqual(web_app.SHARED_COOKIES_PATH.read_bytes(), master_cookies)

            # Delete saved cookies -> subsequent download runs cookieless.
            r_del = admin_client.post(
                "/admin/cookies/delete",
                data={"csrf_token": dash_csrf},
                follow_redirects=True,
            )
            self.assertEqual(r_del.status_code, 200)
            self.assertIn("Not set", r_del.get_data(as_text=True))
            self.assertFalse(web_app.SHARED_COOKIES_PATH.exists())

            with (
                mock.patch("app.socket.getaddrinfo", return_value=fake_info),
                mock.patch("app.find_ffmpeg_path", return_value="/usr/bin/ffmpeg"),
                mock.patch("app.run_ytdlp_download", side_effect=fake_run),
            ):
                r_after = public_client.post(
                    "/download",
                    data={"url": "https://example.com/v", "mode": "both", "quality": "720"},
                )
            self.assertEqual(r_after.status_code, 200)
            self.assertIsNone(seen["cookies_path"])

            # Logout revokes session.
            r_out = admin_client.post("/admin/logout", data={"csrf_token": dash_csrf}, follow_redirects=True)
            self.assertEqual(r_out.status_code, 200)
            self.assertIn("Sign In", r_out.get_data(as_text=True))
            new_csrf = self._extract_csrf(r_out.get_data(as_text=True))
            self.assertEqual(admin_client.post("/admin/cookies/delete", data={"csrf_token": new_csrf}).status_code, 401)

    def test_env_seed_cookies_b64(self):
        import base64

        raw = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1900000000\tSID\tENV_SEED\n"
        encoded = base64.b64encode(raw).decode("ascii")
        with mock.patch.dict(os.environ, {"YTDLP_COOKIES_B64": encoded}, clear=False):
            web_app.create_app()
            status = web_app._get_shared_cookies_status()
            self.assertTrue(status["active"])
            self.assertEqual(status["entry_count"], 1)
            self.assertIn("YTDLP_COOKIES_B64", status["source"])
            self.assertEqual(web_app.SHARED_COOKIES_PATH.read_bytes(), raw)


class BandwidthMeterTests(unittest.TestCase):
    def setUp(self):
        web_app._BANDWIDTH_CACHE["data"] = None
        web_app._BANDWIDTH_CACHE["expires_at"] = 0.0

    def tearDown(self):
        web_app._BANDWIDTH_CACHE["data"] = None
        web_app._BANDWIDTH_CACHE["expires_at"] = 0.0

    def test_bandwidth_hidden_when_unconfigured(self):
        with mock.patch.dict(os.environ, {"RENDER_API_KEY": "", "RENDER_SERVICE_ID": ""}, clear=False):
            self.assertIsNone(web_app.fetch_render_bandwidth())
            app = web_app.create_app()
            html = app.test_client().get("/").get_data(as_text=True)
            self.assertNotIn("Monthly bandwidth", html)

    def test_bandwidth_fetched_cached_and_rendered_without_inline_style(self):
        import io
        import json as _json

        fake_payload = _json.dumps(
            [
                {
                    "labels": [{"field": "resourceId", "value": "srv-demo"}],
                    "values": [
                        {"timestamp": "2026-12-01T00:00:00Z", "bytes": 750_000_000},
                        {"timestamp": "2026-12-02T00:00:00Z", "bytes": 500_000_000},
                    ],
                }
            ]
        ).encode("utf-8")

        class _FakeResp(io.BytesIO):
            status = 200
            def __enter__(self): return self
            def __exit__(self, *_a): self.close()

        env = {"RENDER_API_KEY": "rnd_fake_key", "RENDER_SERVICE_ID": "srv-demo"}
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("app.urllib.request.urlopen", return_value=_FakeResp(fake_payload)) as m_open,
        ):
            app = web_app.create_app()
            client = app.test_client()
            html = client.get("/").get_data(as_text=True)
            # Second call should hit the 5-minute in-memory cache.
            _html2 = client.get("/").get_data(as_text=True)
            self.assertEqual(m_open.call_count, 1)

        self.assertIn("Monthly bandwidth", html)
        self.assertIn("3.75 GB left", html)
        self.assertIn("1.25 GB / 5 GB used", html)
        self.assertIn('<progress class="quota-bar" value="25.0" max="100"', html)
        self.assertNotIn("style=", html)
        self.assertNotIn("rnd_fake_key", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
