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


OTHER_EXT = re.compile(
    r"\.(zip|rar|7z|tar|gz|tgz|bz2|xz|pdf|doc|docx|xls|xlsx|ppt|pptx|apk|iso|txt|csv|json|epub)$", re.I)


def _probe_url(url, allow_get_fallback=False):
    """Fetch headers for a direct file URL using HEAD, optionally falling back to ranged GET on 405."""
    for method, extra in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"})):
        try:
            req = urllib.request.Request(url, method=method, headers={"User-Agent": UA, **extra})
            with urllib.request.urlopen(req, timeout=5) as res:
                ctype = (res.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                cr = res.headers.get("Content-Range") or ""
                if "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                    size = int(cr.rsplit("/", 1)[1])
                else:
                    size = int(res.headers.get("Content-Length") or 0)
                return ctype, size
        except urllib.error.HTTPError as e:
            if method == "HEAD" and allow_get_fallback and e.code in (405, 501):
                continue
            return "", 0
        except (urllib.error.URLError, OSError, ValueError):
            return "", 0
    return "", 0


def resolve_direct(url):
    """A link that already points at a media or downloadable file: offer it through the engine."""
    path = urlparse(url).path
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    is_media = bool(MEDIA_EXT.search(path))
    is_other = bool(OTHER_EXT.search(path))
    if not is_media and not is_other and is_youtube_url(url):
        return None
    ctype, size = _probe_url(url, allow_get_fallback=(is_media or is_other))
    if ctype.startswith("text/html"):
        return None
    if not is_media and not is_other:
        if not ctype.startswith(("audio/", "video/", "image/")):
            return None
        ext = {"video/mp4": "mp4", "audio/mpeg": "mp3", "image/jpeg": "jpg"}.get(ctype, ctype.split("/")[1].split("+")[0] if "/" in ctype else "bin")
    kind = ("video" if ext in ("mp4", "m4v", "mov", "webm", "mkv", "avi")
            else "audio" if ext in ("mp3", "m4a", "aac", "ogg", "oga", "opus", "wav", "flac")
            else "image" if ext in ("jpg", "jpeg", "png", "gif", "webp")
            else "other")
    if not is_media and not is_other and ctype:
        kind = {"audio": "audio", "video": "video", "image": "image"}.get(ctype.split("/")[0], kind)
    name = os.path.basename(path) or ("file." + ext)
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


def js_runtime_status():
    """Return available JS runtimes for /health diagnostics."""
    found = []
    if shutil.which("deno"):
        found.append("deno")
    else:
        try:
            import sysconfig
            deno_bin = os.path.join(sysconfig.get_path("scripts"), "deno" + (sysconfig.get_config_var("EXE") or ""))
            if os.path.isfile(deno_bin):
                found.append("deno")
        except Exception:
            pass
    if shutil.which("node"):
        found.append("node")
    return found


def is_youtube_url(url):
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in ("youtube.com", "youtu.be", "youtube-nocookie.com"))


def _extract_in_process(yt_dlp, url, cookiefile, clients=None, use_js=False, timeout=12):
    """Run yt_dlp.YoutubeDL directly in memory with no subprocess startup overhead."""
    errors = []
    warnings = []

    class _QuietLogger:
        def debug(self, msg):
            pass
        def warning(self, msg):
            warnings.append(str(msg))
        def error(self, msg):
            errors.append(str(msg))

    opts = {
        "quiet": True,
        "no_warnings": False,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": timeout,
        "retries": 1,
        "extractor_retries": 1,
        "logger": _QuietLogger(),
    }
    proxy = (os.environ.get("YTDLP_PROXY") or "").strip()
    if proxy:
        opts["proxy"] = proxy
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
            return info, None, warnings
    except Exception as exc:
        msg = (errors[-1] if errors else str(exc)) or "yt-dlp could not extract this link."
        return None, msg, warnings


def _extract_via_cli(url, cookiefile):
    cmd = ytdlp_cmd()
    if not cmd:
        return None, "missing_ytdlp", []
    args = cmd + ["-J", "--no-playlist", "--no-warnings", "--no-progress", "--socket-timeout", "12"]
    proxy = (os.environ.get("YTDLP_PROXY") or "").strip()
    if proxy:
        args.extend(["--proxy", proxy])
    if cookiefile:
        args.extend(["--cookies", cookiefile])
    elif is_youtube_url(url):
        args.extend(["--extractor-args", "youtube:player_client=ios_producer,visionos"])
    try:
        out = subprocess.run(args + [url], capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return None, "timeout", []
    if out.returncode != 0:
        tail = (out.stderr or "").strip().splitlines()
        return None, tail[-1] if tail else "yt-dlp could not extract this link.", tail
    try:
        return json.loads(out.stdout), None, []
    except ValueError:
        return None, "yt-dlp returned data this engine could not read.", []


def _collect_entry_formats(entry, prefix=""):
    """Extract normalized candidate formats from a single yt-dlp info/entry dict."""
    raw_formats = list(entry.get("formats") or [])
    if not raw_formats and entry.get("url"):
        raw_formats = [{
            "format_id": entry.get("format_id") or "direct",
            "url": entry["url"],
            "ext": entry.get("ext") or "mp4",
            "protocol": entry.get("protocol") or "",
            "vcodec": entry.get("vcodec") or "",
            "acodec": entry.get("acodec") or "",
            "height": entry.get("height"),
            "abr": entry.get("abr"),
            "tbr": entry.get("tbr"),
            "filesize": entry.get("filesize") or entry.get("filesize_approx") or 0,
            "http_headers": entry.get("http_headers"),
        }]

    combined, video_only, audio_only, images = [], [], [], []
    image_exts = ("jpg", "jpeg", "png", "gif", "webp", "avif")
    audio_exts = ("mp3", "m4a", "aac", "ogg", "oga", "opus", "wav", "flac")
    for f in raw_formats:
        furl = str(f.get("url") or "")
        proto = str(f.get("protocol") or "").lower()
        if not furl.startswith(("http://", "https://")):
            continue
        if proto and proto not in ("http", "https"):
            continue
        ext = str(f.get("ext") or "bin").lower()
        if ext == "unknown_video":
            ext = "mp4"
        vcodec = str(f.get("vcodec") or "")
        acodec = str(f.get("acodec") or "")
        if ext in image_exts:
            kind = "image"
        elif vcodec == "none" or ext in audio_exts:
            kind = "audio"
        else:
            kind = "video"
        size = f.get("filesize") or f.get("filesize_approx") or 0
        note = ""
        if kind == "audio" and f.get("abr"):
            note = f"{round(f['abr'])} kbps"
        elif kind == "video" and f.get("height"):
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
            "url": furl,
            "has_audio": acodec != "none",
            "prefix": prefix,
        }
        remember_headers(furl, f.get("http_headers") or entry.get("http_headers"))
        if kind == "image":
            images.append(item)
        elif kind == "audio":
            audio_only.append(item)
        elif acodec != "none":
            combined.append(item)
        else:
            video_only.append(item)
    return combined, video_only, audio_only, images


def resolve_ytdlp(url, base):
    """A platform page: let yt-dlp extract it, then hand out its direct media URLs."""
    cookiefile = cookies_path()
    yt_dlp = get_ytdlp_module()
    info, err, warns = None, None, []
    if yt_dlp is not None:
        if is_youtube_url(url) and not cookiefile:
            # Fast pass: JS-less clients skip downloading player.js and running Deno (~1-2s)
            info, err, warns = _extract_in_process(
                yt_dlp, url, None, clients=["ios_producer", "visionos"], use_js=False, timeout=10
            )
            if not info or not (info.get("formats") or info.get("url") or info.get("entries")):
                # Fallback pass: JS-capable clients with Deno/Node
                info2, err2, warns2 = _extract_in_process(
                    yt_dlp, url, None, clients=["web_embedded", "tv_samsung"], use_js=True, timeout=15
                )
                warns.extend(warns2)
                if info2 and (info2.get("formats") or info2.get("url") or info2.get("entries")):
                    info, err = info2, None
                elif err2 and not err:
                    err = err2
        else:
            info, err, warns = _extract_in_process(yt_dlp, url, cookiefile, use_js=True, timeout=15)
    else:
        info, err, warns = _extract_via_cli(url, cookiefile)
        if err == "missing_ytdlp":
            return fail(422, "unsupported",
                        "This platform link needs yt-dlp on this computer. Install it with  pip install yt-dlp  and restart the engine.")
        if err == "timeout":
            return fail(504, "unavailable", "The platform took too long to answer.")

    if not info:
        sys.stderr.write("yt-dlp error for %s: %s | warnings: %s\n" % (url, err, " ; ".join(warns[-4:])))
        joined = " ".join([str(err or "")] + warns).lower()
        msg = str(err or "yt-dlp could not extract this link.").splitlines()[-1][:220]
        private = any(w in joined for w in ("private", "login", "sign in", "cookies", "not a bot"))
        if "not a bot" in joined or "sign in to confirm" in joined:
            msg = "YouTube asked to sign in from this server IP (bot check). Configure YTDLP_COOKIES in Render to bypass."
        elif "failed to extract any player response" in msg.lower():
            hint = warns[-1][:140] if warns else ""
            msg = "YouTube returned no player data from this server IP" + (f" ({hint})" if hint else "") + ". Configure YTDLP_COOKIES in Render if this IP is blocked."
        return fail(422, "private" if private else "unavailable", msg)

    # Unwrap single-item playlists or flatten multi-item carousels (e.g. Instagram/TikTok slides)
    entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
    if entries and not (info.get("formats") or info.get("url")):
        if len(entries) == 1:
            single = entries[0]
            for k in ("title", "uploader", "channel", "thumbnail", "extractor_key", "extractor", "duration"):
                if not single.get(k) and info.get(k):
                    single[k] = info[k]
            info = single
            entries = []

    formats = []
    if entries:
        for idx, entry in enumerate(entries[:8], 1):
            c, vo, ao, imgs = _collect_entry_formats(entry, prefix=f"Item {idx} · ")
            c.sort(key=lambda f: (f["height"], f["ext"] == "mp4", f["tbr"]), reverse=True)
            vo.sort(key=lambda f: (f["height"], f["ext"] == "mp4", f["tbr"]), reverse=True)
            pick = (c or vo or imgs or ao)
            if pick:
                f = pick[0]
                label = f["prefix"] + f["ext"].upper() + (" · " + f["note"] if f["note"] else "")
                formats.append({"id": f"{idx}-{f['fid']}", "label": label, "kind": f["kind"], "ext": f["ext"],
                                "quality": f["note"], "filesize": round(f["size"]), "url": f["url"]})
    else:
        combined, video_only, audio_only, images = _collect_entry_formats(info)
        combined.sort(key=lambda f: (f["height"], f["ext"] == "mp4", f["tbr"]), reverse=True)
        video_only.sort(key=lambda f: (f["height"], f["ext"] == "mp4", f["tbr"]), reverse=True)
        audio_only.sort(key=lambda f: (f["ext"] in ("m4a", "mp3"), f["abr"], f["tbr"]), reverse=True)

        seen_video, seen_audio, seen_img = set(), set(), set()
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
            for f in images:
                key = (f["ext"], f["url"])
                if key in seen_img:
                    continue
                seen_img.add(key)
                label = f["ext"].upper() + (" · " + f["note"] if f["note"] else " · image")
                formats.append({"id": f["fid"] or "img", "label": label, "kind": "image", "ext": f["ext"],
                                "quality": f["note"], "filesize": round(f["size"]), "url": f["url"]})
                if len(formats) >= 4:
                    break

    if not formats:
        return fail(422, "unsupported", "No downloadable stream was found for this link.")
    return 200, {
        "platform": str(info.get("extractor_key") or info.get("extractor") or "").split(":")[0].lower(),
        "type": formats[0]["kind"],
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
            yt_mod = get_ytdlp_module()
            yt_ver = getattr(getattr(yt_mod, "version", None), "__version__", None) if yt_mod else None
            body = json.dumps({"ok": True, "name": "flashgrab-engine", "version": 1,
                               "yt_dlp": bool(yt_mod or ytdlp_cmd()), "yt_dlp_version": yt_ver,
                               "js_runtimes": js_runtime_status(), "cookies": bool(cookies_path())}).encode()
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
            if k.lower() in ("user-agent", "referer", "origin", "cookie", "accept", "accept-language"):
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
