"""Network, SSL-CA, & DNS fallback helpers for SteveTV (handles Android Errno 7 / DNS / SSL quirks)."""
import http.client
import json
import os
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import xbmc
    import xbmcaddon
    import xbmcvfs
    _IN_KODI = True
except ImportError:
    xbmc = None
    xbmcaddon = None
    xbmcvfs = None
    _IN_KODI = False

_DNS_CACHE = {}
_DNS_LOCK = threading.Lock()
_DNS_TTL = 600  # 10 minutes
_DNS_ERRNOS = {7, -2, -3, -5, 11001, 11004}
_KNOWN_LAST_RESORT_IPS = {
    "live.stevetv.com.au": "206.212.244.149",
}


def _log(msg):
    text = f"[SteveTV-Net] {msg}"
    if _IN_KODI and xbmc is not None:
        try:
            xbmc.log(text, xbmc.LOGINFO)
            return
        except Exception:
            pass


def normalize_server_url(raw_url, default="http://live.stevetv.com.au"):
    url = (raw_url or "").strip()
    if not url:
        url = default
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ("live.stevetv.com.a", "live.stevetv.com", "stevetv.com.a"):
        fixed_host = "live.stevetv.com.au"
        netloc = fixed_host + (f":{parsed.port}" if parsed.port else "")
        parsed = parsed._replace(netloc=netloc)
        _log(f"Auto-corrected server hostname '{host}' -> '{fixed_host}'")
    return urllib.parse.urlunparse(parsed).rstrip("/")


def _find_ca_bundle():
    candidates = []
    if _IN_KODI and xbmcvfs is not None:
        for sp in ("special://xbmc/system/certs/cacert.pem", "special://home/system/certs/cacert.pem"):
            try:
                p = xbmcvfs.translatePath(sp)
                if p and not p.startswith("special://"):
                    candidates.append(p)
            except Exception:
                pass
    try:
        import certifi
        candidates.append(certifi.where())
    except Exception:
        pass
    for path in (
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/ssl/cert.pem",
        "/system/etc/security/cacerts",
    ):
        candidates.append(path)
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return None


def build_ssl_context(verify=True):
    if not verify:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    ca_file = _find_ca_bundle()
    if ca_file:
        try:
            return ssl.create_default_context(cafile=ca_file)
        except Exception:
            pass
    return ssl.create_default_context()


def _disk_cache_path():
    base = None
    if _IN_KODI and xbmcaddon is not None and xbmcvfs is not None:
        try:
            p = xbmcvfs.translatePath(xbmcaddon.Addon("plugin.video.stevetv").getAddonInfo("profile"))
            if p and not p.startswith("special://"):
                base = p
        except Exception:
            pass
    if not base:
        base = os.path.expanduser("~/.kodi/userdata/addon_data/plugin.video.stevetv")
    d = os.path.join(base, "cache")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.join(d, "dns_cache.json")


def _load_disk_ip(host):
    try:
        p = _disk_cache_path()
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            ip = data.get(host)
            if ip:
                socket.inet_aton(ip)
                return ip
    except Exception:
        pass
    return None


def _save_disk_ip(host, ip):
    try:
        p = _disk_cache_path()
        data = {}
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        if data.get(host) == ip:
            return
        data[host] = ip
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, p)
    except Exception:
        pass


def _is_dns_error(exc):
    cur = exc
    for _ in range(6):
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


def _is_ssl_verify_error(exc):
    cur = exc
    for _ in range(6):
        if cur is None:
            break
        if isinstance(cur, ssl.SSLError):
            return True
        msg = str(cur).lower()
        if "certificate_verify_failed" in msg or "certificate verify failed" in msg:
            return True
        cur = getattr(cur, "reason", None) or getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


def _build_dns_query(host):
    tid = 0x4A31
    header = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    labels = b"".join(bytes([len(p)]) + p.encode("ascii") for p in host.split(".") if p)
    return header + labels + b"\x00\x00\x01\x00\x01"  # QTYPE=A, QCLASS=IN


def _parse_dns_a(data):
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


def _udp_dns_a(host, server_ip, timeout=3.0):
    pkt = _build_dns_query(host)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(pkt, (server_ip, 53))
        data, _ = sock.recvfrom(4096)
    finally:
        sock.close()
    return _parse_dns_a(data)


def _tcp_dns_a(host, server_ip, timeout=4.0):
    pkt = _build_dns_query(host)
    framed = struct.pack(">H", len(pkt)) + pkt
    sock = socket.create_connection((server_ip, 53), timeout=timeout)
    try:
        sock.sendall(framed)
        hdr = sock.recv(2)
        if len(hdr) < 2:
            return None
        rlen = struct.unpack(">H", hdr)[0]
        chunks = []
        remaining = rlen
        while remaining > 0:
            chunk = sock.recv(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return _parse_dns_a(b"".join(chunks))
    finally:
        sock.close()


def _doh_dns_a(host, url, timeout=5.0, verify_ssl=True):
    req = urllib.request.Request(
        url.format(host=urllib.parse.quote(host)),
        headers={"Accept": "application/dns-json", "User-Agent": "SteveTV-Kodi/1.0"},
    )
    if url.startswith("https://"):
        ctx = build_ssl_context(verify=verify_ssl)
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))
        resp_cm = opener.open(req, timeout=timeout)
    else:
        resp_cm = urllib.request.urlopen(req, timeout=timeout)
    with resp_cm as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    for ans in data.get("Answer", []):
        if ans.get("type") == 1 and ans.get("data"):
            ip = str(ans["data"]).strip()
            socket.inet_aton(ip)
            return ip
    return None


def resolve_ipv4(host, force=False, errors=None):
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

    errs = errors if errors is not None else []
    ip = None

    # 1. Explicit AF_INET (avoids Android AF_UNSPEC / AAAA EAI_NODATA bug)
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        if infos:
            ip = infos[0][4][0]
    except Exception as exc:
        errs.append(f"AF_INET: {exc}")

    # 2. Direct UDP DNS A query
    if not ip:
        for dns_srv in ("1.1.1.1", "8.8.8.8", "9.9.9.9"):
            try:
                ip = _udp_dns_a(host, dns_srv)
                if ip:
                    break
                errs.append(f"UDP({dns_srv}): no A record")
            except Exception as exc:
                errs.append(f"UDP({dns_srv}): {exc}")

    # 3. Direct TCP DNS A query (bypasses UDP 53 filters)
    if not ip:
        for dns_srv in ("1.1.1.1", "8.8.8.8"):
            try:
                ip = _tcp_dns_a(host, dns_srv)
                if ip:
                    break
                errs.append(f"TCP({dns_srv}): no A record")
            except Exception as exc:
                errs.append(f"TCP({dns_srv}): {exc}")

    # 4. DNS-over-HTTP/HTTPS (uses Kodi cacert.pem, with unverified SSL fallback for DoH IP endpoints)
    if not ip:
        doh_targets = (
            ("http://1.1.1.1/dns-query?name={host}&type=A", True),
            ("https://1.1.1.1/dns-query?name={host}&type=A", True),
            ("https://8.8.8.8/resolve?name={host}&type=A", True),
            ("https://1.1.1.1/dns-query?name={host}&type=A", False),
            ("https://8.8.8.8/resolve?name={host}&type=A", False),
        )
        for doh_url, verify_ssl in doh_targets:
            try:
                ip = _doh_dns_a(host, doh_url, verify_ssl=verify_ssl)
                if ip:
                    break
                errs.append(f"DoH({doh_url.split('/')[2]}): no A record")
            except Exception as exc:
                errs.append(f"DoH({doh_url.split('/')[2]},verify={verify_ssl}): {exc}")

    # 5. Persisted disk DNS cache or built-in last-resort IP
    if not ip:
        disk_ip = _load_disk_ip(host)
        if disk_ip:
            ip = disk_ip
            _log(f"Using cached disk IP {ip} for {host}")
        elif host.lower() in _KNOWN_LAST_RESORT_IPS:
            ip = _KNOWN_LAST_RESORT_IPS[host.lower()]
            _log(f"Using last-resort IP {ip} for {host} (DNS errors: {'; '.join(errs)})")

    if ip:
        with _DNS_LOCK:
            _DNS_CACHE[host] = (ip, time.time())
        _save_disk_ip(host, ip)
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
        ctx = getattr(self, "_context", None) or build_ssl_context(verify=True)
        self.sock = ctx.wrap_socket(raw_sock, server_hostname=server_hostname)


class _ResolvedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_ResolvedHTTPConnection, req)


class _ResolvedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_ResolvedHTTPSConnection, req, context=self._context)


def _make_fallback_opener(verify_ssl=True):
    return urllib.request.build_opener(
        _ResolvedHTTPHandler(),
        _ResolvedHTTPSHandler(context=build_ssl_context(verify=verify_ssl)),
    )


def urlopen_with_dns_fallback(req, timeout=30):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except Exception as exc:
        if not (_is_dns_error(exc) or _is_ssl_verify_error(exc)):
            raise

        parsed = urllib.parse.urlparse(req.full_url if hasattr(req, "full_url") else str(req))
        host = parsed.hostname or ""
        errs = []
        if _is_dns_error(exc):
            ip = resolve_ipv4(host, force=True, errors=errs)
            if not ip:
                detail = "; ".join(errs[:4]) if errs else "no resolvers succeeded"
                _log(f"DNS fallback failed for {host}: {detail}")
                raise urllib.error.URLError(
                    f"DNS resolution failed for '{host}' ({detail}): {exc}"
                ) from exc

        # Retry with Kodi CA-aware opener (handles both DNS fallback and Android CA bundle)
        try:
            return _make_fallback_opener(verify_ssl=True).open(req, timeout=timeout)
        except Exception as ssl_exc:
            if _is_ssl_verify_error(ssl_exc):
                _log(f"SSL verify retry without strict CA for {host}: {ssl_exc}")
                return _make_fallback_opener(verify_ssl=False).open(req, timeout=timeout)
            raise
