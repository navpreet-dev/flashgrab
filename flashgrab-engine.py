#!/usr/bin/env python3
"""FlashGrab engine: the small local service behind the FlashGrab page.

Run it, open flashgrab.html, and the page finds this engine by itself — no setup.

    python3 flashgrab-engine.py

What it does
    GET  /health        -> the page asks this to show the connection status
    POST /resolve       -> a pasted link in, a title and a list of formats out
    GET  /download?u=…  -> streams one format's bytes to the browser, no copy kept

Direct file links (a URL that already ends in .mp4, .mp3, .jpg and so on) work
out of the box. Links to platform pages (Instagram, TikTok, YouTube, ...) need
yt-dlp installed on this computer:

    pip install yt-dlp

The engine never writes media to disk: it passes bytes from the source straight
to your browser. Only Python's standard library is required.

Configuration: FG_PORT to change the port (default 8765).
"""
import base64
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

PORT = int(os.environ.get("PORT") or os.environ.get("FG_PORT") or 8765)
HOST = os.environ.get("FG_HOST") or ("0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
MEDIA_EXT = re.compile(
    r"\.(mp4|m4v|mov|webm|mkv|avi|mp3|m4a|aac|ogg|oga|opus|wav|flac|jpg|jpeg|png|gif|webp)$", re.I)
CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Range",
    "Access-Control-Expose-Headers": "Content-Length, Content-Range, Content-Type, Content-Disposition, Accept-Ranges, ETag",
    # lets a page served from an https site (like a chat's file preview) reach this
    # local engine in browsers that enforce Private Network Access
    "Access-Control-Allow-Private-Network": "true",
}
HEADER_HINTS = {}
RESOLVE_CACHE = {}
CACHE_TTL = 180
_YTDLP_MOD = None
_YTDLP_LOCK = threading.Lock()


def get_ytdlp_module():
    """Import yt_dlp once and keep it warm in memory so requests have zero startup delay."""
    global _YTDLP_MOD
    if _YTDLP_MOD is not None:
        return _YTDLP_MOD
    with _YTDLP_LOCK:
        if _YTDLP_MOD is None and importlib.util.find_spec("yt_dlp") is not None:
            import yt_dlp
            _YTDLP_MOD = yt_dlp
    return _YTDLP_MOD


def ytdlp_cmd():
    """Return the command list to invoke yt-dlp, whether on PATH or as a Python module."""
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    if importlib.util.find_spec("yt_dlp") is not None:
        return [sys.executable, "-m", "yt_dlp"]
    return None


def remember_headers(url, hdrs):
    if not isinstance(hdrs, dict) or not hdrs:
        return
    if len(HEADER_HINTS) >= 500:
        HEADER_HINTS.clear()
    clean = {str(k): str(v) for k, v in hdrs.items() if k and v}
    if clean:
        HEADER_HINTS[url] = clean


def fail(code, error, message):
    return code, {"error": error, "message": message}


def resolve_direct(url):
    """A link that already points at a media file: offer it through the engine."""
    path = urlparse(url).path
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    if not MEDIA_EXT.search(path):
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=10) as res:
                ctype = (res.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if not ctype.startswith(("audio/", "video/", "image/")):
                return None
            ext = {"video/mp4": "mp4", "audio/mpeg": "mp3", "image/jpeg": "jpg"}.get(ctype, "bin")
        except (urllib.error.URLError, OSError):
            return None
    kind = "video" if ext in ("mp4", "m4v", "mov", "webm", "mkv", "avi") else "audio" if ext in (
        "mp3", "m4a", "aac", "ogg", "oga", "opus", "wav", "flac") else "image"
    name = os.path.basename(path) or ("file." + ext)
    # a HEAD costs one request and gives the browser a real size for the progress bar
    size = 0
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=10) as res:
            size = int(res.headers.get("Content-Length") or 0)
            ctype = (res.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ext == "bin" and ctype:
                ext = ctype.split("/")[1].split("+")[0]
            if not MEDIA_EXT.search(path) and ctype:
                kind = {"audio": "audio", "video": "video", "image": "image"}.get(ctype.split("/")[0], kind)
    except (urllib.error.URLError, OSError, ValueError):
        pass
    return {
        "platform": urlparse(url).hostname or "",
        "type": kind,
        "title": unquote(name),
        "formats": [{"id": "direct", "label": ext.upper() + " · original file", "kind": kind,
                     "ext": ext, "filesize": size, "url": url}],
    }


def cookies_path():
    """Optional yt-dlp cookies file path from YTDLP_COOKIES or YTDLP_COOKIES_B64 env var."""
    raw = os.environ.get("YTDLP_COOKIES") or ""
    b64 = os.environ.get("YTDLP_COOKIES_B64") or ""
    if b64 and not raw:
        try:
            raw = base64.b64decode(b64).decode("utf-8", errors="replace")
        except Exception:
            raw = ""
    if not raw.strip():
        return None
    path = os.path.join(tempfile.gettempdir(), "flashgrab_cookies.txt")
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as fp:
            fp.write(raw)
    return path


def is_youtube_url(url):
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in ("youtube.com", "youtu.be", "youtube-nocookie.com"))


def _extract_in_process(yt_dlp, url, cookiefile, clients=None, use_js=False, timeout=12):
    """Run yt_dlp.YoutubeDL directly in memory with no subprocess startup overhead."""
    errors = []

    class _QuietLogger:
        def debug(self, msg):
            pass
        def warning(self, msg):
            pass
        def error(self, msg):
            errors.append(str(msg))

    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": timeout,
        "retries": 1,
        "extractor_retries": 1,
        "logger": _QuietLogger(),
    }
    if cookiefile:
        opts["cookiefile"] = cookiefile
    if clients:
        opts["extractor_args"] = {"youtube": {"player_client": list(clients)}}
    if use_js:
        runtimes = {"deno": {}}
        if shutil.which("node"):
            runtimes["node"] = {}
        opts["js_runtimes"] = runtimes
    else:
        opts["js_runtimes"] = {}

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                raise ValueError(errors[-1] if errors else "yt-dlp returned no media info.")
            return info, None
    except Exception as exc:
        msg = (errors[-1] if errors else str(exc)) or "yt-dlp could not extract this link."
        return None, msg


def _extract_via_cli(url, cookiefile):
    cmd = ytdlp_cmd()
    if not cmd:
        return None, "missing_ytdlp"
    args = cmd + ["-J", "--no-playlist", "--no-warnings", "--no-progress", "--socket-timeout", "12"]
    if cookiefile:
        args.extend(["--cookies", cookiefile])
    elif is_youtube_url(url):
        args.extend(["--extractor-args", "youtube:player_client=ios_producer,visionos"])
    try:
        out = subprocess.run(args + [url], capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    if out.returncode != 0:
        tail = (out.stderr or "").strip().splitlines()
        return None, tail[-1] if tail else "yt-dlp could not extract this link."
    try:
        return json.loads(out.stdout), None
    except ValueError:
        return None, "yt-dlp returned data this engine could not read."


def resolve_ytdlp(url, base):
    """A platform page: let yt-dlp extract it, then hand out its direct media URLs."""
    cookiefile = cookies_path()
    yt_dlp = get_ytdlp_module()
    info, err = None, None
    if yt_dlp is not None:
        if is_youtube_url(url) and not cookiefile:
            # Fast pass: JS-less clients skip downloading player.js and running Deno (~1-2s)
            info, err = _extract_in_process(
                yt_dlp, url, None, clients=["ios_producer", "visionos"], use_js=False, timeout=10
            )
            if not info or not (info.get("formats") or []):
                # Fallback pass: single JS-capable client with Deno/Node
                info2, err2 = _extract_in_process(
                    yt_dlp, url, None, clients=["tv_samsung"], use_js=True, timeout=15
                )
                if info2 and (info2.get("formats") or []):
                    info, err = info2, None
                elif err2 and not err:
                    err = err2
        else:
            info, err = _extract_in_process(yt_dlp, url, cookiefile, use_js=True, timeout=15)
    else:
        info, err = _extract_via_cli(url, cookiefile)
        if err == "missing_ytdlp":
            return fail(422, "unsupported",
                        "This platform link needs yt-dlp on this computer. Install it with  pip install yt-dlp  and restart the engine.")
        if err == "timeout":
            return fail(504, "unavailable", "The platform took too long to answer.")

    if not info:
        sys.stderr.write("yt-dlp error for %s: %s\n" % (url, err))
        msg = str(err or "yt-dlp could not extract this link.").splitlines()[-1][:220]
        private = any(w in msg.lower() for w in ("private", "login", "sign in", "cookies"))
        if "failed to extract any player response" in msg.lower():
            msg = "YouTube returned no player data from this server IP. Try again in a moment or configure YTDLP_COOKIES."
        return fail(422, "private" if private else "unavailable", msg)
    combined, video_only, audio_only = [], [], []
    for f in info.get("formats") or []:
        proto = str(f.get("protocol") or "").lower()
        if not f.get("url") or proto not in ("http", "https"):
            continue
        ext = str(f.get("ext") or "bin").lower()
        vcodec = str(f.get("vcodec") or "none")
        acodec = str(f.get("acodec") or "none")
        is_audio = (vcodec == "none") or ext in ("mp3", "m4a", "aac", "ogg", "oga", "opus", "wav", "flac")
        kind = "audio" if is_audio else "video"
        size = f.get("filesize") or f.get("filesize_approx") or 0
        note = ""
        if kind == "audio" and f.get("abr"):
            note = f"{round(f['abr'])} kbps"
        elif f.get("height"):
            note = f"{f['height']}p"
        item = {
            "tbr": f.get("tbr") or 0,
            "abr": f.get("abr") or 0,
            "height": f.get("height") or 0,
            "kind": kind,
            "ext": ext,
            "note": note,
            "size": size if isinstance(size, (int, float)) else 0,
            "fid": str(f.get("format_id") or ""),
            "url": f["url"],
            "has_audio": acodec != "none",
        }
        remember_headers(f["url"], f.get("http_headers"))
        if kind == "audio":
            audio_only.append(item)
        elif acodec != "none":
            combined.append(item)
        else:
            video_only.append(item)

    combined.sort(key=lambda f: (f["height"], f["ext"] == "mp4", f["tbr"]), reverse=True)
    video_only.sort(key=lambda f: (f["height"], f["ext"] == "mp4", f["tbr"]), reverse=True)
    audio_only.sort(key=lambda f: (f["ext"] in ("m4a", "mp3"), f["abr"], f["tbr"]), reverse=True)

    formats, seen_video, seen_audio = [], set(), set()
    video_pool = combined if combined else video_only
    for f in video_pool:
        key = (f["ext"], f["note"])
        if f["fid"] in seen_video or key in seen_video:
            continue
        seen_video.add(f["fid"])
        seen_video.add(key)
        suffix = "" if f["has_audio"] else " (video only)"
        label = f["ext"].upper() + (" · " + f["note"] if f["note"] else "") + suffix
        formats.append({"id": f["fid"], "label": label, "kind": "video", "ext": f["ext"],
                        "quality": f["note"], "filesize": round(f["size"]), "url": f["url"]})
        if len(formats) >= 4:
            break

    audio_added = 0
    for f in audio_only:
        key = (f["ext"], f["note"])
        if f["fid"] in seen_audio or key in seen_audio:
            continue
        seen_audio.add(f["fid"])
        seen_audio.add(key)
        label = f["ext"].upper() + (" · " + f["note"] if f["note"] else " · audio")
        formats.append({"id": f["fid"], "label": label, "kind": "audio", "ext": f["ext"],
                        "quality": f["note"], "filesize": round(f["size"]), "url": f["url"]})
        audio_added += 1
        if audio_added >= 2:
            break

    if not formats:
        return fail(422, "unsupported", "No downloadable stream was found for this link.")
    return 200, {
        "platform": str(info.get("extractor_key") or info.get("extractor") or "").split(":")[0].lower(),
        "type": "video" if formats[0]["kind"] == "video" else "audio",
        "title": str(info.get("title") or "").strip(),
        "author": str(info.get("uploader") or info.get("channel") or "").strip(),
        "thumbnail": str(info.get("thumbnail") or ""),
        "duration": info.get("duration") or 0,
        "formats": formats,
    }


def proxy_url(url, base):
    return base + "/download?u=" + quote(url, safe="")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FlashGrabEngine/1"

    def log_message(self, fmt, *args):  # one short line per request
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _headers(self, code, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in CORS.items():
            self.send_header(k, v)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        return extra or {}

    def do_OPTIONS(self):
        self._headers(204, "text/plain")
        self.end_headers()

    def do_HEAD(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/flashgrab.html", "/health"):
            ctype = "application/json" if parsed.path == "/health" else "text/html; charset=utf-8"
            self._headers(200, ctype)
            self.end_headers()
        else:
            self._headers(404, "application/json")
            self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            body = json.dumps({"ok": True, "name": "flashgrab-engine", "version": 1,
                               "yt_dlp": bool(ytdlp_cmd())}).encode()
            self._headers(200, "application/json", {"Content-Length": str(len(body))})
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path in ("/", "/flashgrab.html"):
            page = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flashgrab.html")
            if os.path.isfile(page):
                with open(page, "rb") as fp:
                    body = fp.read()
                self._headers(200, "text/html; charset=utf-8", {"Content-Length": str(len(body))})
                self.end_headers()
                self.wfile.write(body)
            else:
                body = b'{"error":"unsupported","message":"flashgrab.html not found."}'
                self._headers(404, "application/json", {"Content-Length": str(len(body))})
                self.end_headers()
                self.wfile.write(body)
        elif parsed.path == "/download":
            self.stream(parse_qs(parsed.query).get("u", [""])[0])
        else:
            body = b'{"error":"unsupported","message":"Unknown path."}'
            self._headers(404, "application/json", {"Content-Length": str(len(body))})
            self.end_headers()
            self.wfile.write(body)

    def do_POST(self):
        if urlparse(self.path).path != "/resolve":
            return self.do_GET()
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 100000)
            payload = json.loads(self.rfile.read(length) or b"{}")
            url = str(payload.get("url") or "").strip()
        except (ValueError, OSError):
            return self.reply(*fail(400, "unsupported", "The request body was not valid JSON."))
        if not re.match(r"^https?://", url):
            return self.reply(*fail(422, "unsupported", "Only http and https links can be resolved."))
        req_host = (self.headers.get("Host") or "").strip()
        req_proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip()
        if req_host and not req_host.startswith("0.0.0.0"):
            base = "%s://%s" % (req_proto, req_host)
        else:
            base = "http://%s:%d" % ("127.0.0.1" if HOST == "0.0.0.0" else HOST, PORT)
        try:
            now = time.time()
            cached = RESOLVE_CACHE.get(url)
            if cached and now - cached[0] < CACHE_TTL:
                data = json.loads(json.dumps(cached[1]))
                for f in data["formats"]:
                    f["url"] = proxy_url(f["url"], base)
                return self.reply(200, data)

            result = resolve_direct(url)
            if result:
                if len(RESOLVE_CACHE) >= 100:
                    RESOLVE_CACHE.clear()
                RESOLVE_CACHE[url] = (now, json.loads(json.dumps(result)))
                for f in result["formats"]:
                    f["url"] = proxy_url(f["url"], base)
                return self.reply(200, result)
            code, data = resolve_ytdlp(url, base)
            if code == 200 and isinstance(data, dict) and data.get("formats"):
                if len(RESOLVE_CACHE) >= 100:
                    RESOLVE_CACHE.clear()
                RESOLVE_CACHE[url] = (now, json.loads(json.dumps(data)))
                for f in data["formats"]:
                    f["url"] = proxy_url(f["url"], base)
            self.reply(code, data)
        except Exception as e:  # a resolver bug must never drop the connection
            self.reply(*fail(500, "unavailable", "The engine hit an internal error: %s" % e))

    def reply(self, code, data):
        body = json.dumps(data).encode()
        self._headers(code, "application/json", {"Content-Length": str(len(body))})
        self.end_headers()
        self.wfile.write(body)

    def stream(self, target):
        if not re.match(r"^https?://", target):
            return self.reply(*fail(422, "unsupported", "Only http and https files can be streamed."))
        headers = {"User-Agent": UA, "Accept": "*/*"}
        for k, v in HEADER_HINTS.get(target, {}).items():
            if k.lower() in ("user-agent", "referer", "origin"):
                headers[k] = v
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        req = urllib.request.Request(target, headers=headers)
        try:
            upstream = urllib.request.urlopen(req, timeout=20)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                return self.reply(*fail(502, "unavailable", "The source redirected unexpectedly."))
            return self.reply(*fail(502, "unavailable", "The source answered with HTTP %d." % e.code))
        except (urllib.error.URLError, OSError, ValueError):
            return self.reply(*fail(502, "unavailable", "The source could not be reached."))
        with upstream:
            total = upstream.headers.get("Content-Length")
            name = os.path.basename(urlparse(target).path) or "download"
            name = re.sub(r"[^A-Za-z0-9._ -]", "", unquote(name)).strip() or "download"
            disp = 'attachment; filename="%s"' % name
            extra = {"Content-Disposition": disp, "Accept-Ranges": "bytes"}
            if total:
                extra["Content-Length"] = total
            else:
                # no length known: tell the client the response ends with the connection
                extra["Connection"] = "close"
                self.close_connection = True
            if upstream.headers.get("Content-Range"):
                extra["Content-Range"] = upstream.headers["Content-Range"]
            ctype = upstream.headers.get("Content-Type") or "application/octet-stream"
            self._headers(upstream.status, ctype, extra)
            self.end_headers()
            try:
                while True:
                    chunk = upstream.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the browser stopped the download; nothing to clean up


def main():
    global PORT
    # the page looks for 8765 first, then 8766, so a busy port is not a failure
    ports = [PORT] if (os.environ.get("PORT") or os.environ.get("FG_PORT")) else [8765, 8766]
    server = None
    for p in ports:
        try:
            PORT = p
            server = ThreadingHTTPServer((HOST, p), Handler)
            break
        except OSError:
            if os.environ.get("PORT") or os.environ.get("FG_PORT"):
                print("Port %d is busy — set FG_PORT to a free port and start again." % p)
                return
            print("Port %d is busy, trying the next one..." % p)
    if not server:
        print("No port was free (tried %s) — close other engines or set FG_PORT." % ", ".join(map(str, ports)))
        return
    print("FlashGrab engine running on http://%s:%d" % (HOST, PORT))
    print("Keep this window open, then open flashgrab.html — the page connects by itself.")
    print("Platform links need yt-dlp: %s" % ("found" if ytdlp_cmd() else "not installed (pip install yt-dlp)"))
    threading.Thread(target=get_ytdlp_module, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEngine stopped.")


if __name__ == "__main__":
    main()
