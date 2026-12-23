"""SteveTV API client."""
import base64
import json
import os
import time
import urllib.parse
import urllib.request
import xbmcaddon
import xbmcvfs
from stevetv_net import normalize_server_url, urlopen_with_dns_fallback

ADDON = xbmcaddon.Addon("plugin.video.stevetv")
SEARCH_CACHE_TTL = 6 * 3600


def _cfg(key, default=""):
    try:
        v = ADDON.getSetting(key)
        return v if v not in (None, "") else default
    except Exception:
        return default


def server_url():
    return normalize_server_url(_cfg("server_url", "http://live.stevetv.com.au"))


def username():
    return _cfg("username", "").strip()


def password():
    return _cfg("password", "").strip()


def output_format():
    return _cfg("output_format", "m3u8")


def _api(action, extra=None):
    params = {"username": username(), "password": password()}
    if action:
        params["action"] = action
    if extra:
        params.update(extra)
    qs = urllib.parse.urlencode(params)
    url = "{}/player_api.php?{}".format(server_url(), qs)
    req = urllib.request.Request(url, headers={"User-Agent": "SteveTV-Kodi/1.0"})
    with urlopen_with_dns_fallback(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _cache_dir():
    base = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
    d = os.path.join(base, "cache")
    os.makedirs(d, exist_ok=True)
    return d


def _cached_api(cache_name, action, force=False, ttl=SEARCH_CACHE_TTL):
    path = os.path.join(_cache_dir(), cache_name)
    if not force and os.path.exists(path):
        try:
            age = time.time() - os.path.getmtime(path)
            if age < ttl:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return data
        except Exception:
            pass
    data = _api(action) or []
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except Exception:
        pass
    return data


def clear_search_cache():
    for name in ("vod_all.json", "series_all.json"):
        p = os.path.join(_cache_dir(), name)
        if os.path.exists(p):
            try:
                os.remove(p)
            except Exception:
                pass


def user_info():
    return _api(None)


def live_categories():
    return _api("get_live_categories") or []


def live_streams(category_id=None):
    extra = {}
    if category_id is not None:
        extra["category_id"] = category_id
    return _api("get_live_streams", extra) or []


def vod_categories():
    return _api("get_vod_categories") or []


def vod_streams(category_id=None):
    extra = {}
    if category_id is not None:
        extra["category_id"] = category_id
    return _api("get_vod_streams", extra) or []


def all_vod_streams(force=False):
    return _cached_api("vod_all.json", "get_vod_streams", force=force)


def vod_info(stream_id):
    return _api("get_vod_info", {"vod_id": stream_id})


def series_categories():
    return _api("get_series_categories") or []


def series_list(category_id=None):
    extra = {}
    if category_id is not None:
        extra["category_id"] = category_id
    return _api("get_series", extra) or []


def all_series_list(force=False):
    return _cached_api("series_all.json", "get_series", force=force)


def series_info(series_id):
    return _api("get_series_info", {"series_id": series_id})


def short_epg(stream_id, limit=3):
    try:
        d = _api("get_short_epg", {"stream_id": stream_id, "limit": limit})
        return d.get("epg_listings", []) if isinstance(d, dict) else d
    except Exception:
        return []


def build_live_url(stream_id):
    ext = output_format()
    if ext == "ts":
        return "{}/live/{}/{}/{}.ts".format(server_url(), username(), password(), stream_id)
    return "{}/live/{}/{}/{}.m3u8".format(server_url(), username(), password(), stream_id)


def build_vod_url(stream_id, ext="mp4"):
    if not ext:
        ext = "mp4"
    return "{}/movie/{}/{}/{}.{}".format(server_url(), username(), password(), stream_id, ext)


def build_series_url(stream_id, ext="mp4"):
    if not ext:
        ext = "mp4"
    return "{}/series/{}/{}/{}.{}".format(server_url(), username(), password(), stream_id, ext)


def m3u_url():
    fmt = output_format()
    out = "ts" if fmt == "ts" else "m3u8"
    return "{}/get.php?username={}&password={}&type=m3u_plus&output={}".format(
        server_url(), urllib.parse.quote(username()), urllib.parse.quote(password()), out
    )


def epg_url():
    return "{}/xmltv.php?username={}&password={}".format(
        server_url(), urllib.parse.quote(username()), urllib.parse.quote(password())
    )


def b64dec(s):
    try:
        return base64.b64decode(s).decode("utf-8", "replace")
    except Exception:
        return s
