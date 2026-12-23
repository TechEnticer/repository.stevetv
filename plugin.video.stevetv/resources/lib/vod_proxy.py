"""Local multi-connection HTTP range proxy for SteveTV VOD & TV Series streams.

Upstream live.stevetv.com.au throttles individual HTTP connections (~50-200 KB/s)
and caps single responses to 8 MB chunks, which causes Kodi's 30s FFmpeg demuxer
open timeout to fail on MP4 files with multi-megabyte moov atoms.
This local loopback proxy probes the final URL & total size once, then fetches
512 KB byte ranges in parallel across 8 worker threads with a small LRU cache.
"""
from collections import OrderedDict
import concurrent.futures
import http.server
import os
import re
import socket
import socketserver
import threading
import time
import urllib.request

try:
    import xbmcgui
except ImportError:
    xbmcgui = None

from stevetv import build_series_url, build_vod_url
from stevetv_net import urlopen_with_dns_fallback

WINDOW_PROP_PORT = "stevetv.vod_proxy_port"
CHUNK_SIZE = 512 * 1024  # 512 KB
WORKERS = 8
PREFETCH_CHUNKS = 12  # 6 MB sliding prefetch window
META_TTL = 600
MAX_CACHE_CHUNKS = 32  # ~16 MB LRU cache across recent reads
USER_AGENT = "SteveTV-Kodi/1.0"

_META_LOCK = threading.Lock()
_META_CACHE = {}  # (kind, sid, ext) -> (final_url, total_size, content_type, ts)

_CHUNK_LOCK = threading.Lock()
_CHUNK_CACHE = OrderedDict()  # (kind, sid, ext, start, end) -> bytes

_SERVER = None
_THREAD = None


def _get_cached_meta(kind, sid, ext):
    key = (kind, str(sid), ext)
    now = time.time()
    with _META_LOCK:
        entry = _META_CACHE.get(key)
        if entry and (now - entry[3]) < META_TTL:
            return entry[:3]

    upstream = build_vod_url(sid, ext) if kind == "vod" else build_series_url(sid, ext)
    req = urllib.request.Request(
        upstream,
        method="GET",
        headers={"Range": "bytes=0-0", "User-Agent": USER_AGENT},
    )
    with urlopen_with_dns_fallback(req, timeout=20) as resp:
        final_url = resp.geturl()
        ctype = resp.headers.get("Content-Type") or "video/mp4"
        cr = resp.headers.get("Content-Range") or ""
        m = re.search(r"/(\d+)\s*$", cr)
        if m:
            total_size = int(m.group(1))
        else:
            cl = resp.headers.get("Content-Length")
            total_size = int(cl) if cl and cl.isdigit() else 0
        resp.read(1)

    with _META_LOCK:
        _META_CACHE[key] = (final_url, total_size, ctype, now)
    return final_url, total_size, ctype


def _fetch_range(key, final_url, start, end, stop_event):
    cache_key = key + (start, end)
    with _CHUNK_LOCK:
        cached = _CHUNK_CACHE.get(cache_key)
        if cached is not None:
            _CHUNK_CACHE.move_to_end(cache_key)
            return cached

    if stop_event.is_set():
        return b""

    last_err = None
    for attempt in range(3):
        if stop_event.is_set():
            return b""
        try:
            req = urllib.request.Request(
                final_url,
                headers={"Range": f"bytes={start}-{end}", "User-Agent": USER_AGENT},
            )
            with urlopen_with_dns_fallback(req, timeout=25) as resp:
                data = resp.read()
            if data:
                with _CHUNK_LOCK:
                    _CHUNK_CACHE[cache_key] = data
                    _CHUNK_CACHE.move_to_end(cache_key)
                    while len(_CHUNK_CACHE) > MAX_CACHE_CHUNKS:
                        _CHUNK_CACHE.popitem(last=False)
            return data
        except Exception as exc:
            last_err = exc
            if stop_event.is_set():
                return b""
            time.sleep(0.2 * (attempt + 1))
    raise last_err


def _parse_range_header(header_val, total_size):
    if not header_val:
        return 0, total_size - 1, False
    m = re.match(r"bytes=(\d*)-(\d*)", header_val.strip())
    if not m:
        return 0, total_size - 1, False
    start_s, end_s = m.group(1), m.group(2)
    if start_s == "" and end_s == "":
        return 0, total_size - 1, False
    if start_s == "":
        suffix = int(end_s)
        start = max(0, total_size - suffix)
        end = total_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else (total_size - 1)
    if end >= total_size:
        end = total_size - 1
    return start, end, True


class _ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        return

    def _parse_route(self):
        path = self.path.split("?", 1)[0]
        m = re.match(r"^/(vod|series)/(\d+)\.([A-Za-z0-9]+)$", path)
        if not m:
            return None
        return m.group(1), m.group(2), m.group(3)

    def _handle(self, is_head):
        route = self._parse_route()
        if not route:
            self.send_error(404, "Not found")
            return
        kind, sid, ext = route
        try:
            final_url, total_size, ctype = _get_cached_meta(kind, sid, ext)
        except Exception as exc:
            self.send_error(502, f"Upstream error: {exc}")
            return

        if total_size <= 0:
            self.send_response(302)
            self.send_header("Location", final_url)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return

        start, end, is_partial = _parse_range_header(self.headers.get("Range"), total_size)
        if start > end or start >= total_size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total_size}")
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return

        length = end - start + 1
        self.send_response(206 if is_partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if is_partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
        self.send_header("Connection", "close")
        self.end_headers()

        if is_head:
            return

        ranges = []
        pos = start
        while pos <= end:
            c_end = min(pos + CHUNK_SIZE - 1, end)
            ranges.append((pos, c_end))
            pos = c_end + 1

        stop_event = threading.Event()
        key = (kind, sid, ext)
        total_chunks = len(ranges)

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS)
        pending = {}
        next_submit = 0
        while next_submit < total_chunks and next_submit < PREFETCH_CHUNKS:
            s_off, e_off = ranges[next_submit]
            pending[next_submit] = pool.submit(_fetch_range, key, final_url, s_off, e_off, stop_event)
            next_submit += 1

        try:
            for idx in range(total_chunks):
                fut = pending.pop(idx)
                data = fut.result()
                if next_submit < total_chunks and not stop_event.is_set():
                    s_off, e_off = ranges[next_submit]
                    pending[next_submit] = pool.submit(_fetch_range, key, final_url, s_off, e_off, stop_event)
                    next_submit += 1
                if not data:
                    break
                self.wfile.write(data)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            stop_event.set()
        except Exception:
            stop_event.set()
        finally:
            stop_event.set()
            for fut in pending.values():
                fut.cancel()
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                pool.shutdown(wait=False)

    def do_HEAD(self):
        self._handle(is_head=True)

    def do_GET(self):
        self._handle(is_head=False)


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_vod_proxy():
    global _SERVER, _THREAD
    if _SERVER is not None:
        return _SERVER.server_address[1]
    _SERVER = _ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    port = _SERVER.server_address[1]
    _THREAD = threading.Thread(target=_SERVER.serve_forever, name="stevetv-vod-proxy", daemon=True)
    _THREAD.start()
    if xbmcgui is not None:
        try:
            xbmcgui.Window(10000).setProperty(WINDOW_PROP_PORT, str(port))
        except Exception:
            pass
    return port


def stop_vod_proxy():
    global _SERVER, _THREAD
    if xbmcgui is not None:
        try:
            xbmcgui.Window(10000).clearProperty(WINDOW_PROP_PORT)
        except Exception:
            pass
    srv = _SERVER
    _SERVER = None
    _THREAD = None
    if srv is not None:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass


def get_proxy_url(kind, sid, ext="mp4"):
    """Return local proxy URL if service proxy is alive, else None."""
    if xbmcgui is None:
        return None
    try:
        raw = xbmcgui.Window(10000).getProperty(WINDOW_PROP_PORT)
        port = int(raw) if raw else 0
    except Exception:
        port = 0
    if port <= 0:
        return None
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            pass
    except OSError:
        return None
    clean_ext = (ext or "mp4").strip() or "mp4"
    return f"http://127.0.0.1:{port}/{kind}/{int(sid)}.{clean_ext}"
