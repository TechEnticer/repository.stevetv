"""Network & DNS fallback helpers for SteveTV (handles Android Errno 7 / DNS quirks)."""
import http.client
import json
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_DNS_CACHE = {}
_DNS_LOCK = threading.Lock()
_DNS_TTL = 600  # 10 minutes
_DNS_ERRNOS = {7, -2, -3, -5, 11001, 11004}


def normalize_server_url(raw_url, default="http://live.stevetv.com.au"):
    url = (raw_url or "").strip()
    if not url:
        url = default
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    return url.rstrip("/")


def _is_dns_error(exc):
    cur = exc
    for _ in range(5):
        if cur is None:
            break
        if isinstance(cur, socket.gaierror):
            return True
        if isinstance(cur, OSError) and getattr(cur, "errno", None) in _DNS_ERRNOS:
            return True
        msg = str(cur).lower()
        if "no address associated" in msg or "name or service not known" in msg or "nodename nor servname" in msg:
            return True
        cur = getattr(cur, "reason", None) or getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


def _udp_dns_a(host, server_ip, timeout=3.0):
    tid = 0x4A31
    header = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    labels = b"".join(bytes([len(p)]) + p.encode("ascii") for p in host.split(".") if p)
    question = labels + b"\x00\x00\x01\x00\x01"  # QTYPE=A, QCLASS=IN
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(header + question, (server_ip, 53))
        data, _ = sock.recvfrom(4096)
    finally:
        sock.close()

    if len(data) < 12:
        return None
    _, flags, qdcount, ancount, _, _ = struct.unpack(">HHHHHH", data[:12])
    if (flags & 0x0F) != 0 or ancount == 0:
        return None

    def _skip_name(buf, off):
        while off < len(buf):
            ln = buf[off]
            if ln == 0:
                return off + 1
            if (ln & 0xC0) == 0xC0:
                return off + 2
            off += 1 + ln
        return len(buf)

    pos = 12
    for _ in range(qdcount):
        pos = _skip_name(data, pos) + 4

    for _ in range(ancount):
        pos = _skip_name(data, pos)
        if pos + 10 > len(data):
            break
        rtype, rclass, _, rdlen = struct.unpack(">HHIH", data[pos:pos + 10])
        pos += 10
        if rtype == 1 and rclass == 1 and rdlen == 4 and pos + 4 <= len(data):
            return socket.inet_ntoa(data[pos:pos + 4])
        pos += rdlen
    return None


def _doh_dns_a(host, url, timeout=4.0):
    req = urllib.request.Request(
        url.format(host=urllib.parse.quote(host)),
        headers={"Accept": "application/dns-json", "User-Agent": "SteveTV-Kodi/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    for ans in data.get("Answer", []):
        if ans.get("type") == 1 and ans.get("data"):
            return str(ans["data"]).strip()
    return None


def resolve_ipv4(host, force=False):
    if not host:
        return None
    try:
        socket.inet_aton(host)
        return host
    except OSError:
        pass

    now = time.time()
    with _DNS_LOCK:
        cached = _DNS_CACHE.get(host)
        if not force and cached and (now - cached[1]) < _DNS_TTL:
            return cached[0]

    ip = None
    # 1. Explicit AF_INET (avoids Android AF_UNSPEC / AAAA EAI_NODATA bug)
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        if infos:
            ip = infos[0][4][0]
    except Exception:
        pass

    # 2. Direct UDP DNS A query to public resolvers
    if not ip:
        for dns_srv in ("1.1.1.1", "8.8.8.8", "9.9.9.9"):
            try:
                ip = _udp_dns_a(host, dns_srv)
                if ip:
                    break
            except Exception:
                pass

    # 3. DNS-over-HTTPS via IP literal
    if not ip:
        for doh_url in (
            "https://1.1.1.1/dns-query?name={host}&type=A",
            "https://8.8.8.8/resolve?name={host}&type=A",
        ):
            try:
                ip = _doh_dns_a(host, doh_url)
                if ip:
                    break
            except Exception:
                pass

    if ip:
        with _DNS_LOCK:
            _DNS_CACHE[host] = (ip, time.time())
    return ip


class _ResolvedHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        ip = resolve_ipv4(self.host)
        target = ip or self.host
        self.sock = socket.create_connection((target, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self._tunnel()


class _ResolvedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        ip = resolve_ipv4(self.host)
        target = ip or self.host
        raw_sock = socket.create_connection((target, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self.sock = raw_sock
            self._tunnel()
            server_hostname = self._tunnel_host
        else:
            server_hostname = self.host
        ctx = getattr(self, "_context", None) or ssl.create_default_context()
        self.sock = ctx.wrap_socket(raw_sock, server_hostname=server_hostname)


class _ResolvedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_ResolvedHTTPConnection, req)


class _ResolvedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_ResolvedHTTPSConnection, req, context=self._context)


_FALLBACK_OPENER = urllib.request.build_opener(
    _ResolvedHTTPHandler(),
    _ResolvedHTTPSHandler(),
)


def urlopen_with_dns_fallback(req, timeout=30):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except Exception as exc:
        if not _is_dns_error(exc):
            raise
        parsed = urllib.parse.urlparse(req.full_url if hasattr(req, "full_url") else str(req))
        host = parsed.hostname or ""
        ip = resolve_ipv4(host, force=True)
        if not ip:
            raise urllib.error.URLError(
                f"DNS resolution failed for '{host}' ({parsed.geturl()}): {exc}"
            ) from exc
        return _FALLBACK_OPENER.open(req, timeout=timeout)
