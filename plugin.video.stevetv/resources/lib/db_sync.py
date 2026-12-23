"""Direct SQLite library importer for Kodi MyVideos*.db (zero .strm/.nfo files)."""
import concurrent.futures
import datetime
import glob
import json
import os
import re
import shutil
import sqlite3
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

try:
    import xbmcaddon
    import xbmcvfs
    IN_KODI = True
except ImportError:
    xbmcaddon = None
    xbmcvfs = None
    IN_KODI = False

from stevetv_net import normalize_server_url, urlopen_with_dns_fallback

PLUGIN_BASE_PATH = "plugin://plugin.video.stevetv/"
DEFAULT_USERDATA = os.path.expanduser("~/.kodi/userdata")
VIDEO_VERSION_STANDARD_ID = 40400  # "Standard Edition" in Kodi 21 videoversiontype


def _userdata_dir():
    if IN_KODI:
        return xbmcvfs.translatePath("special://userdata")
    return DEFAULT_USERDATA


def _profile_dir():
    if IN_KODI:
        addon = xbmcaddon.Addon("plugin.video.stevetv")
        p = xbmcvfs.translatePath(addon.getAddonInfo("profile"))
    else:
        p = os.path.join(_userdata_dir(), "addon_data", "plugin.video.stevetv")
    os.makedirs(p, exist_ok=True)
    return p


def find_myvideos_db(db_path=None):
    if db_path:
        return os.path.expanduser(db_path)
    search_dirs = []
    if IN_KODI:
        for sp in ("special://database", "special://profile/Database", "special://userdata/Database"):
            p = xbmcvfs.translatePath(sp)
            if p and not p.startswith("special://"):
                p = os.path.normpath(p)
                if p not in search_dirs:
                    search_dirs.append(p)
    if not search_dirs:
        search_dirs.append(os.path.join(_userdata_dir(), "Database"))

    candidates = []
    for db_dir in search_dirs:
        candidates.extend(glob.glob(os.path.join(db_dir, "MyVideos*.db")))
    if not candidates:
        raise FileNotFoundError(f"No MyVideos*.db found in {', '.join(search_dirs)}")

    def _ver(path):
        m = re.search(r"MyVideos(\d+)\.db$", path)
        return int(m.group(1)) if m else 0

    candidates.sort(key=_ver, reverse=True)
    return candidates[0]


def backup_db(db_path):
    bak_path = db_path + ".bak-stevetv"
    # copyfile avoids Android FUSE PermissionError on copystat (utime/chmod)
    shutil.copyfile(db_path, bak_path)
    return bak_path


def _load_creds():
    if IN_KODI:
        addon = xbmcaddon.Addon("plugin.video.stevetv")
        base_url = normalize_server_url(addon.getSetting("server_url"))
        user = (addon.getSetting("username") or "").strip()
        pw = (addon.getSetting("password") or "").strip()
    else:
        settings_xml = os.path.join(_profile_dir(), "settings.xml")
        root = ET.parse(settings_xml).getroot()
        cfg = {el.attrib["id"]: (el.text or "") for el in root.findall("setting") if "id" in el.attrib}
        base_url = normalize_server_url(cfg.get("server_url"))
        user = (cfg.get("username") or "").strip()
        pw = (cfg.get("password") or "").strip()
    if not user or not pw:
        raise ValueError("SteveTV username/password not configured in add-on settings.")
    return base_url, user, pw


def _api_call(base_url, user, pw, action, extra=None, timeout=30, progress_cb=None, progress_label="Downloading..."):
    params = {"username": user, "password": pw, "action": action}
    if extra:
        params.update(extra)
    url = "{}/player_api.php?{}".format(base_url, urllib.parse.urlencode(params))
    req = urllib.request.Request(url, headers={"User-Agent": "SteveTV-Kodi/1.0"})
    with urlopen_with_dns_fallback(req, timeout=timeout) as resp:
        total_hdr = resp.headers.get("Content-Length") if resp.headers else None
        try:
            total_bytes = int(total_hdr) if total_hdr else 0
        except Exception:
            total_bytes = 0
        chunks = []
        downloaded = 0
        last_report = 0.0
        while True:
            chunk = resp.read(262144)
            if not chunk:
                break
            chunks.append(chunk)
            downloaded += len(chunk)
            now = time.monotonic()
            if progress_cb and (now - last_report >= 0.25):
                last_report = now
                mb = downloaded / (1024.0 * 1024.0)
                if total_bytes > 0:
                    tot_mb = total_bytes / (1024.0 * 1024.0)
                    pct = min(99, int(downloaded * 100 / total_bytes))
                    cancelled = progress_cb(pct, f"{progress_label}\n{mb:.1f} / {tot_mb:.1f} MB")
                else:
                    cancelled = progress_cb(None, f"{progress_label}\n{mb:.1f} MB downloaded...")
                if cancelled:
                    raise InterruptedError("Sync cancelled by user")
        if progress_cb:
            mb = downloaded / (1024.0 * 1024.0)
            if progress_cb(100, f"{progress_label}\nParsing {mb:.1f} MB..."):
                raise InterruptedError("Sync cancelled by user")
        return json.loads(b"".join(chunks).decode("utf-8", "replace"))


def _get_cached_catalog(cache_filename, action, ttl=6 * 3600, force=False, progress_cb=None, label="Downloading catalog..."):
    cache_dir = os.path.join(_profile_dir(), "cache")
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, cache_filename)
    if not force and os.path.exists(path) and (time.time() - os.path.getmtime(path) < ttl):
        try:
            if progress_cb:
                progress_cb(None, f"{label}\nReading local cache...")
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except Exception:
            pass
    base_url, user, pw = _load_creds()
    data = _api_call(base_url, user, pw, action, timeout=90, progress_cb=progress_cb, progress_label=label) or []
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)
    return data


def _connect(db_path):
    conn = sqlite3.connect(db_path, timeout=60.0)
    conn.execute("PRAGMA busy_timeout = 60000")
    return conn


def _ensure_plugin_path(cur, now_str):
    row = cur.execute("SELECT idPath FROM path WHERE strPath = ?", (PLUGIN_BASE_PATH,)).fetchone()
    if row:
        return row[0]
    cur.execute(
        "INSERT INTO path (strPath, strContent, strScraper, scanRecursive, useFolderNames, noUpdate, exclude, allAudio, dateAdded) "
        "VALUES (?, '', '', 0, 0, 1, 1, 0, ?)",
        (PLUGIN_BASE_PATH, now_str),
    )
    return cur.lastrowid


def _migrate_legacy_filenames_cur(cur, id_path):
    """Fix legacy '?action=...' strFilename rows so Kodi ConstructPath() resolves full plugin:// URLs."""
    cur.execute(
        "UPDATE files SET strFilename = ? || strFilename "
        "WHERE idPath = ? "
        "AND (strFilename LIKE '?action=play_vod%' OR strFilename LIKE '?action=play_series%') "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM files f2 WHERE f2.idPath = files.idPath AND f2.strFilename = (? || files.strFilename)"
        ")",
        (PLUGIN_BASE_PATH, id_path, PLUGIN_BASE_PATH),
    )
    return cur.rowcount


def migrate_stevetv_filenames(db_path=None, backup=True):
    """Migrate existing '?action=...' SteveTV rows in files.strFilename to full plugin:// URLs."""
    db_path = find_myvideos_db(db_path)
    if backup:
        backup_db(db_path)
    conn = _connect(db_path)
    updated = 0
    try:
        cur = conn.cursor()
        row = cur.execute("SELECT idPath FROM path WHERE strPath = ?", (PLUGIN_BASE_PATH,)).fetchone()
        if row:
            updated = _migrate_legacy_filenames_cur(cur, row[0])
            conn.commit()
    finally:
        conn.close()
    return {"db_path": db_path, "updated": updated}


def _genre_cache(cur):
    return {name: gid for gid, name in cur.execute("SELECT genre_id, name FROM genre").fetchall()}


def _link_genres(cur, gmap, raw_genre, media_type, media_id):
    if not raw_genre:
        return
    parts = [p.strip() for p in re.split(r"[,/|]", str(raw_genre)) if p.strip()]
    seen = set()
    for gname in parts:
        if gname in seen:
            continue
        seen.add(gname)
        gid = gmap.get(gname)
        if gid is None:
            cur.execute("INSERT OR IGNORE INTO genre (name) VALUES (?)", (gname,))
            row = cur.execute("SELECT genre_id FROM genre WHERE name = ?", (gname,)).fetchone()
            if not row:
                continue
            gid = row[0]
            gmap[gname] = gid
        cur.execute(
            "INSERT OR IGNORE INTO genre_link (genre_id, media_id, media_type) VALUES (?, ?, ?)",
            (gid, media_id, media_type),
        )


def _norm_year(val):
    m = re.search(r"(19\d{2}|20\d{2})", str(val or ""))
    return m.group(1) if m else ""


def _norm_date(val, fallback_year=""):
    s = str(val or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    if fallback_year:
        return f"{fallback_year}-01-01"
    return ""


def _parse_rating(val):
    try:
        r = float(val)
        return r if r > 0 else None
    except Exception:
        return None


def _has_videoversion_table(cur):
    row = cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='videoversion'"
    ).fetchone()
    return row is not None


def _default_videoversion_type(cur):
    row = cur.execute(
        "SELECT id FROM videoversiontype WHERE id = ? AND itemType = 0",
        (VIDEO_VERSION_STANDARD_ID,),
    ).fetchone()
    if row:
        return row[0]
    row = cur.execute("SELECT id FROM videoversiontype WHERE itemType = 0 ORDER BY id LIMIT 1").fetchone()
    return row[0] if row else VIDEO_VERSION_STANDARD_ID


def sync_movies(
    db_path=None,
    category_ids=None,
    force_refresh=False,
    backup=True,
    progress_cb=None,
):
    """Direct-insert SteveTV VOD movies into MyVideos*.db with zero .strm/.nfo files."""
    db_path = find_myvideos_db(db_path)
    if backup:
        if progress_cb and progress_cb(2, "Backing up Kodi video database..."):
            return {"db_path": db_path, "inserted": 0, "skipped": 0, "total_considered": 0, "cancelled": True}
        backup_db(db_path)

    def _dl_cb(sub_pct, msg):
        if not progress_cb:
            return False
        pct = 4 if sub_pct is None else (4 + int(sub_pct * 0.16))
        return progress_cb(pct, msg)

    if progress_cb and progress_cb(4, "Loading SteveTV movie catalog..."):
        return {"db_path": db_path, "inserted": 0, "skipped": 0, "total_considered": 0, "cancelled": True}
    try:
        vods = _get_cached_catalog(
            "vod_all.json",
            "get_vod_streams",
            force=force_refresh,
            progress_cb=_dl_cb,
            label="Loading SteveTV movie catalog...",
        )
    except InterruptedError:
        return {"db_path": db_path, "inserted": 0, "skipped": 0, "total_considered": 0, "cancelled": True}

    cat_filter = {str(c).strip() for c in category_ids} if category_ids else None
    if cat_filter:
        filtered = []
        for s in vods:
            cids = {str(x).strip() for x in (s.get("category_ids") or [])}
            if s.get("category_id") is not None:
                cids.add(str(s.get("category_id")).strip())
            if cids & cat_filter:
                filtered.append(s)
        vods = filtered

    if progress_cb and progress_cb(22, f"Checking existing library ({len(vods):,} movies)..."):
        return {"db_path": db_path, "inserted": 0, "skipped": 0, "total_considered": len(vods), "cancelled": True}

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = _connect(db_path)
    inserted = 0
    skipped = 0
    cancelled = False
    try:
        cur = conn.cursor()
        id_path = _ensure_plugin_path(cur, now_str)
        _migrate_legacy_filenames_cur(cur, id_path)
        existing_files = {
            row[0] for row in cur.execute("SELECT strFilename FROM files WHERE idPath = ?", (id_path,)).fetchall()
        }
        gmap = _genre_cache(cur)
        has_vv = _has_videoversion_table(cur)
        vv_type = _default_videoversion_type(cur) if has_vv else None

        total = len(vods)
        step = max(25, min(250, total // 40 or 1))
        seen_filenames = set(existing_files)
        for idx, s in enumerate(vods):
            sid = s.get("stream_id")
            if sid:
                ext = (s.get("container_extension") or "mp4").strip() or "mp4"
                query_part = f"?action=play_vod&sid={sid}&ext={ext}"
                full_url = PLUGIN_BASE_PATH + query_part
                if full_url in seen_filenames or query_part in seen_filenames:
                    skipped += 1
                else:
                    seen_filenames.add(full_url)

                    title = str(s.get("name") or s.get("title") or f"Movie {sid}").strip()
                    plot = str(s.get("plot") or "").strip()
                    cast = str(s.get("cast") or "").strip()
                    director = str(s.get("director") or "").strip()
                    genre_raw = str(s.get("genre") or "").strip()
                    genre_kodi = " / ".join(p.strip() for p in re.split(r"[,/|]", genre_raw) if p.strip())
                    year = _norm_year(s.get("year") or s.get("release_date"))
                    premiered = _norm_date(s.get("release_date"), year)
                    icon = str(s.get("stream_icon") or "").strip()
                    trailer = str(s.get("youtube_trailer") or "").strip()
                    trailer_url = f"plugin://plugin.video.youtube/play/?video_id={trailer}" if trailer else ""
                    try:
                        runtime_sec = int(s.get("episode_run_time") or 0) * 60
                    except Exception:
                        runtime_sec = 0

                    # Kodi ConstructPath() returns strFilename verbatim when path.strPath is plugin://
                    cur.execute(
                        "INSERT INTO files (idPath, strFilename, dateAdded) VALUES (?, ?, ?)",
                        (id_path, full_url, now_str),
                    )
                    id_file = cur.lastrowid

                    cur.execute(
                        "INSERT INTO movie (idFile, c00, c01, c06, c07, c10, c11, c14, c15, c16, c19, c22, c23, premiered) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            id_file,
                            title,
                            plot,
                            cast,
                            year,
                            title,
                            str(runtime_sec) if runtime_sec > 0 else "",
                            genre_kodi,
                            director,
                            title,
                            trailer_url,
                            full_url,
                            id_path,
                            premiered,
                        ),
                    )
                    id_movie = cur.lastrowid

                    rval = _parse_rating(s.get("rating"))
                    if rval is not None:
                        cur.execute(
                            "INSERT INTO rating (media_id, media_type, rating_type, rating, votes) VALUES (?, 'movie', 'default', ?, 0)",
                            (id_movie, rval),
                        )
                        cur.execute("UPDATE movie SET c05 = ? WHERE idMovie = ?", (cur.lastrowid, id_movie))

                    if has_vv:
                        cur.execute(
                            "INSERT INTO videoversion (idFile, idMedia, media_type, itemType, idType) VALUES (?, ?, 'movie', 0, ?)",
                            (id_file, id_movie, vv_type),
                        )

                    if icon:
                        cur.execute(
                            "INSERT INTO art (media_id, media_type, type, url) VALUES (?, 'movie', 'poster', ?)",
                            (id_movie, icon),
                        )

                    _link_genres(cur, gmap, genre_raw, "movie", id_movie)
                    inserted += 1

            if progress_cb and (idx % step == 0 or idx + 1 == total):
                pct = 24 + int((idx + 1) * 74 / max(total, 1))
                if progress_cb(pct, f"Movies {idx + 1:,}/{total:,}\n+{inserted:,} added ({skipped:,} existing)"):
                    cancelled = True
                    break

        if progress_cb and not cancelled:
            progress_cb(99, f"Saving {inserted:,} movies to Kodi database...")
        conn.commit()
    finally:
        conn.close()

    return {"db_path": db_path, "inserted": inserted, "skipped": skipped, "total_considered": len(vods), "cancelled": cancelled}


def _series_lm_path():
    cache_dir = os.path.join(_profile_dir(), "cache")
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, "series_last_modified.json")


def _load_series_lm():
    p = _series_lm_path()
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _save_series_lm(lm_map):
    p = _series_lm_path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(lm_map, f)
    os.replace(tmp, p)


def _last_delta_path():
    cache_dir = os.path.join(_profile_dir(), "cache")
    os.makedirs(cache_dir, exist_ok=True)
    return os.path.join(cache_dir, "last_delta_sync.json")


def last_delta_sync_info():
    p = _last_delta_path()
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def seed_series_last_modified(shows=None):
    """Build last_modified map for shows already cached in series_info/ so daily delta skips them."""
    if shows is None:
        shows = _get_cached_catalog("series_all.json", "get_series", force=False)
    cache_dir = _series_info_cache_dir()
    lm_map = _load_series_lm()
    added = 0
    for sh in shows:
        sid = sh.get("series_id")
        if not sid:
            continue
        key = str(sid)
        if key not in lm_map and os.path.exists(os.path.join(cache_dir, f"{sid}.json")):
            lm_map[key] = str(sh.get("last_modified") or "")
            added += 1
    if added:
        _save_series_lm(lm_map)
    return lm_map


def _series_info_cache_dir():
    d = os.path.join(_profile_dir(), "cache", "series_info")
    os.makedirs(d, exist_ok=True)
    return d


def _fetch_series_info_cached(base_url, user, pw, sid, cache_dir):
    cpath = os.path.join(cache_dir, f"{sid}.json")
    if os.path.exists(cpath):
        try:
            with open(cpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return sid, data, True
        except Exception:
            pass
    last_err = None
    for attempt in range(3):
        try:
            data = _api_call(base_url, user, pw, "get_series_info", {"series_id": sid}, timeout=25)
            if isinstance(data, dict):
                tmp = f"{cpath}.{os.getpid()}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f)
                os.replace(tmp, cpath)
                return sid, data, False
        except Exception as exc:
            last_err = exc
            time.sleep(0.6 * (attempt + 1))
    return sid, {"_error": str(last_err or "unknown")}, False


def sync_series(
    db_path=None,
    category_ids=None,
    force_refresh=False,
    backup=True,
    max_workers=8,
    limit=0,
    progress_cb=None,
    shows_override=None,
):
    """Direct-insert SteveTV TV series + episodes into MyVideos*.db (zero .strm/.nfo files)."""
    db_path = find_myvideos_db(db_path)
    if backup:
        if progress_cb and progress_cb(2, "Backing up Kodi video database..."):
            return {"db_path": db_path, "shows_added": 0, "episodes_added": 0, "episodes_skipped": 0, "errors": 0, "cancelled": True}
        backup_db(db_path)

    if shows_override is not None:
        shows = list(shows_override)
    else:
        def _dl_cb(sub_pct, msg):
            if not progress_cb:
                return False
            pct = 4 if sub_pct is None else (4 + int(sub_pct * 0.14))
            return progress_cb(pct, msg)

        if progress_cb and progress_cb(4, "Loading SteveTV TV series catalog..."):
            return {"db_path": db_path, "shows_added": 0, "episodes_added": 0, "episodes_skipped": 0, "errors": 0, "cancelled": True}
        try:
            shows = _get_cached_catalog(
                "series_all.json",
                "get_series",
                force=force_refresh,
                progress_cb=_dl_cb,
                label="Loading SteveTV TV series catalog...",
            )
        except InterruptedError:
            return {"db_path": db_path, "shows_added": 0, "episodes_added": 0, "episodes_skipped": 0, "errors": 0, "cancelled": True}

        cat_filter = {str(c).strip() for c in category_ids} if category_ids else None
        if cat_filter:
            filtered = []
            for sh in shows:
                cids = {str(x).strip() for x in (sh.get("category_ids") or [])}
                if sh.get("category_id") is not None:
                    cids.add(str(sh.get("category_id")).strip())
                if cids & cat_filter:
                    filtered.append(sh)
            shows = filtered

    if limit and limit > 0:
        shows = shows[:limit]

    if progress_cb and progress_cb(19, f"Reading existing library ({len(shows):,} series)..."):
        return {"db_path": db_path, "shows_added": 0, "episodes_added": 0, "episodes_skipped": 0, "errors": 0, "cancelled": True}

    base_url, user, pw = _load_creds()
    cache_dir = _series_info_cache_dir()
    lm_map = _load_series_lm()

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    shows_added = 0
    eps_added = 0
    eps_skipped = 0
    errors = 0

    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        id_path = _ensure_plugin_path(cur, now_str)
        _migrate_legacy_filenames_cur(cur, id_path)
        existing_files = {
            row[0]: row[1]
            for row in cur.execute("SELECT strFilename, idFile FROM files WHERE idPath = ?", (id_path,)).fetchall()
        }
        existing_shows = {
            row[0]: row[1]
            for row in cur.execute(
                "SELECT t.c00, t.idShow FROM tvshow t "
                "JOIN tvshowlinkpath l ON l.idShow = t.idShow WHERE l.idPath = ?",
                (id_path,),
            ).fetchall()
        }
        gmap = _genre_cache(cur)
        conn.commit()
    finally:
        conn.close()

    valid_shows = [sh for sh in shows if sh.get("series_id")]
    total = len(valid_shows)
    completed = 0
    cancelled = False
    batch_size = 50
    step = max(1, min(10, total // 40 or 1))

    if progress_cb and progress_cb(22, f"Fetching episodes for {total:,} series..."):
        return {"db_path": db_path, "shows_added": 0, "episodes_added": 0, "episodes_skipped": 0, "errors": 0, "cancelled": True}

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        for start in range(0, total, batch_size):
            chunk = valid_shows[start : start + batch_size]
            futures = {
                pool.submit(_fetch_series_info_cached, base_url, user, pw, sh["series_id"], cache_dir): sh
                for sh in chunk
            }
            fetched = []
            for fut in concurrent.futures.as_completed(futures):
                sh = futures[fut]
                completed += 1
                sid, info, _from_cache = fut.result()
                fetched.append((sh, sid, info))
                if progress_cb and (completed % step == 0 or completed == total):
                    pct = 22 + int(completed * 75 / max(total, 1))
                    if progress_cb(pct, f"Series {completed:,}/{total:,}\n+{shows_added:,} shows, +{eps_added:,} episodes"):
                        cancelled = True
                        for pending in futures:
                            pending.cancel()
                        break

            if progress_cb and not cancelled:
                pct = min(98, 22 + int(completed * 75 / max(total, 1)))
                if progress_cb(pct, f"Saving batch {completed:,}/{total:,} to Kodi DB..."):
                    cancelled = True

            # Hold SQLite write lock only for the brief local insert of this batch (<50ms)
            conn = _connect(db_path)
            try:
                cur = conn.cursor()
                for sh, sid, info in fetched:
                    if not isinstance(info, dict) or "_error" in info:
                        errors += 1
                        continue

                    episodes_data = info.get("episodes") if isinstance(info.get("episodes"), dict) else {}
                    if not episodes_data:
                        continue

                    show_info = info.get("info") if isinstance(info.get("info"), dict) else {}
                    title = str(sh.get("name") or show_info.get("name") or f"Series {sid}").strip()
                    plot = str(show_info.get("plot") or sh.get("plot") or "").strip()
                    genre_raw = str(show_info.get("genre") or sh.get("genre") or "").strip()
                    genre_kodi = " / ".join(p.strip() for p in re.split(r"[,/|]", genre_raw) if p.strip())
                    cover = str(show_info.get("cover") or sh.get("cover") or "").strip()
                    backdrop = ""
                    bdrop_list = show_info.get("backdrop_path") or sh.get("backdrop_path") or []
                    if isinstance(bdrop_list, list) and bdrop_list:
                        backdrop = str(bdrop_list[0] or "").strip()
                    year = _norm_year(sh.get("year") or show_info.get("releaseDate") or show_info.get("release_date"))
                    premiered = _norm_date(show_info.get("releaseDate") or show_info.get("release_date"), year)

                    id_show = existing_shows.get(title)
                    if id_show is None:
                        cur.execute(
                            "INSERT INTO tvshow (c00, c01, c05, c08, c15) VALUES (?, ?, ?, ?, ?)",
                            (title, plot, premiered, genre_kodi, title),
                        )
                        id_show = cur.lastrowid
                        existing_shows[title] = id_show
                        cur.execute("INSERT OR IGNORE INTO tvshowlinkpath (idShow, idPath) VALUES (?, ?)", (id_show, id_path))

                        rval = _parse_rating(show_info.get("rating") or sh.get("rating"))
                        if rval is not None:
                            cur.execute(
                                "INSERT INTO rating (media_id, media_type, rating_type, rating, votes) VALUES (?, 'tvshow', 'default', ?, 0)",
                                (id_show, rval),
                            )
                            cur.execute("UPDATE tvshow SET c04 = ? WHERE idShow = ?", (cur.lastrowid, id_show))

                        if cover:
                            cur.execute(
                                "INSERT INTO art (media_id, media_type, type, url) VALUES (?, 'tvshow', 'poster', ?)",
                                (id_show, cover),
                            )
                        if backdrop:
                            cur.execute(
                                "INSERT INTO art (media_id, media_type, type, url) VALUES (?, 'tvshow', 'fanart', ?)",
                                (id_show, backdrop),
                            )
                        _link_genres(cur, gmap, genre_raw, "tvshow", id_show)
                        shows_added += 1

                    season_map = {
                        snum: sid_row
                        for sid_row, snum in cur.execute(
                            "SELECT idSeason, season FROM seasons WHERE idShow = ?", (id_show,)
                        ).fetchall()
                    }
                    if -1 not in season_map:
                        cur.execute("INSERT INTO seasons (idShow, season, name) VALUES (?, -1, '')", (id_show,))
                        season_map[-1] = cur.lastrowid

                    for sn, eps in episodes_data.items():
                        if not isinstance(eps, list) or not eps:
                            continue
                        season_num = int(sn) if str(sn).isdigit() else 1
                        id_season = season_map.get(season_num)
                        if id_season is None:
                            cur.execute(
                                "INSERT INTO seasons (idShow, season, name) VALUES (?, ?, ?)",
                                (id_show, season_num, f"Season {season_num}"),
                            )
                            id_season = cur.lastrowid
                            season_map[season_num] = id_season

                        for ep in eps:
                            eid = ep.get("id")
                            if not eid:
                                continue
                            ext = (ep.get("container_extension") or "mp4").strip() or "mp4"
                            query_part = f"?action=play_series&sid={eid}&ext={ext}"
                            full_url = PLUGIN_BASE_PATH + query_part
                            if full_url in existing_files or query_part in existing_files:
                                eps_skipped += 1
                                continue

                            ep_num = str(ep.get("episode_num") or "0")
                            ep_title = str(ep.get("title") or f"Episode {ep_num}").strip()
                            epinfo = ep.get("info") if isinstance(ep.get("info"), dict) else {}
                            ep_plot = str(epinfo.get("plot") or "").strip()
                            ep_aired = _norm_date(epinfo.get("releasedate") or epinfo.get("air_date"))
                            ep_thumb = str(epinfo.get("movie_image") or cover or "").strip()
                            try:
                                ep_runtime = int(epinfo.get("duration_secs") or 0)
                            except Exception:
                                ep_runtime = 0

                            cur.execute(
                                "INSERT INTO files (idPath, strFilename, dateAdded) VALUES (?, ?, ?)",
                                (id_path, full_url, now_str),
                            )
                            id_file = cur.lastrowid
                            existing_files[full_url] = id_file

                            cur.execute(
                                "INSERT INTO episode (idFile, c00, c01, c05, c09, c12, c13, c15, c16, c17, c18, c19, idShow, idSeason) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, -1, -1, -1, ?, ?, ?, ?)",
                                (
                                    id_file,
                                    ep_title,
                                    ep_plot,
                                    ep_aired,
                                    str(ep_runtime) if ep_runtime > 0 else "",
                                    str(season_num),
                                    ep_num,
                                    full_url,
                                    id_path,
                                    id_show,
                                    id_season,
                                ),
                            )
                            id_ep = cur.lastrowid
                            if ep_thumb:
                                cur.execute(
                                    "INSERT INTO art (media_id, media_type, type, url) VALUES (?, 'episode', 'thumb', ?)",
                                    (id_ep, ep_thumb),
                                )
                            eps_added += 1
                    lm_map[str(sid)] = str(sh.get("last_modified") or "")
                conn.commit()
            finally:
                conn.close()

            if cancelled:
                break

    _save_series_lm(lm_map)

    return {
        "db_path": db_path,
        "shows_added": shows_added,
        "episodes_added": eps_added,
        "episodes_skipped": eps_skipped,
        "errors": errors,
        "cancelled": cancelled,
    }


def clear_stevetv_db(db_path=None, backup=True):
    """Remove only SteveTV plugin:// entries from MyVideos*.db without touching local files."""
    db_path = find_myvideos_db(db_path)
    if backup:
        backup_db(db_path)

    conn = _connect(db_path)
    removed_movies = 0
    removed_shows = 0
    removed_eps = 0
    try:
        cur = conn.cursor()
        row = cur.execute("SELECT idPath FROM path WHERE strPath = ?", (PLUGIN_BASE_PATH,)).fetchone()
        if not row:
            return {"db_path": db_path, "removed_movies": 0, "removed_shows": 0, "removed_episodes": 0}
        id_path = row[0]

        file_ids = [
            r[0]
            for r in cur.execute(
                "SELECT idFile FROM files WHERE idPath = ? "
                "AND ("
                "  strFilename LIKE ? OR strFilename LIKE ? "
                "  OR strFilename LIKE '?action=play_vod%' OR strFilename LIKE '?action=play_series%'"
                ")",
                (id_path, f"{PLUGIN_BASE_PATH}?action=play_vod%", f"{PLUGIN_BASE_PATH}?action=play_series%"),
            ).fetchall()
        ]
        show_ids = [r[0] for r in cur.execute("SELECT idShow FROM tvshowlinkpath WHERE idPath = ?", (id_path,)).fetchall()]

        if file_ids:
            # Delete in chunks of 500 to stay well below SQLite variable limits
            for i in range(0, len(file_ids), 500):
                chunk = file_ids[i : i + 500]
                qmarks = ",".join("?" for _ in chunk)
                cur.execute(f"DELETE FROM movie WHERE idFile IN ({qmarks})", chunk)
                removed_movies += cur.rowcount
                cur.execute(f"DELETE FROM episode WHERE idFile IN ({qmarks})", chunk)
                removed_eps += cur.rowcount
                cur.execute(f"DELETE FROM files WHERE idFile IN ({qmarks})", chunk)

        if show_ids:
            for i in range(0, len(show_ids), 500):
                chunk = show_ids[i : i + 500]
                qmarks = ",".join("?" for _ in chunk)
                cur.execute(f"DELETE FROM seasons WHERE idShow IN ({qmarks})", chunk)
                cur.execute(f"DELETE FROM tvshowlinkpath WHERE idShow IN ({qmarks})", chunk)
                cur.execute(f"DELETE FROM tvshow WHERE idShow IN ({qmarks})", chunk)
                removed_shows += cur.rowcount

        remaining = cur.execute("SELECT COUNT(*) FROM files WHERE idPath = ?", (id_path,)).fetchone()[0]
        if remaining == 0:
            cur.execute("DELETE FROM path WHERE idPath = ?", (id_path,))
        conn.commit()
    finally:
        conn.close()

    return {
        "db_path": db_path,
        "removed_movies": removed_movies,
        "removed_shows": removed_shows,
        "removed_episodes": removed_eps,
    }


def db_stats(db_path=None):
    db_path = find_myvideos_db(db_path)
    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        total_movies = cur.execute("SELECT COUNT(*) FROM movie_view").fetchone()[0]
        total_shows = cur.execute("SELECT COUNT(*) FROM tvshow_view").fetchone()[0]
        total_eps = cur.execute("SELECT COUNT(*) FROM episode_view").fetchone()[0]
        row = cur.execute("SELECT idPath FROM path WHERE strPath = ?", (PLUGIN_BASE_PATH,)).fetchone()
        stv_files = cur.execute("SELECT COUNT(*) FROM files WHERE idPath = ?", (row[0],)).fetchone()[0] if row else 0
    finally:
        conn.close()
    return {
        "db_path": db_path,
        "movies_visible": total_movies,
        "shows_visible": total_shows,
        "episodes_visible": total_eps,
        "stevetv_db_files": stv_files,
    }


def sync_series_delta(
    db_path=None,
    force_refresh=True,
    backup=True,
    max_workers=8,
    progress_cb=None,
):
    """Fetch get_series once and update only shows with a changed last_modified or new series_id."""
    db_path = find_myvideos_db(db_path)

    def _dl_cb(sub_pct, msg):
        if not progress_cb:
            return False
        pct = 4 if sub_pct is None else (4 + int(sub_pct * 0.16))
        return progress_cb(pct, msg)

    if progress_cb and progress_cb(4, "Checking SteveTV TV series for updates..."):
        return {
            "db_path": db_path,
            "changed_shows": 0,
            "shows_added": 0,
            "episodes_added": 0,
            "episodes_skipped": 0,
            "errors": 0,
            "cancelled": True,
        }
    try:
        shows = _get_cached_catalog(
            "series_all.json",
            "get_series",
            force=force_refresh,
            progress_cb=_dl_cb,
            label="Checking SteveTV TV series for updates...",
        )
    except InterruptedError:
        return {
            "db_path": db_path,
            "changed_shows": 0,
            "shows_added": 0,
            "episodes_added": 0,
            "episodes_skipped": 0,
            "errors": 0,
            "cancelled": True,
        }

    lm_map = _load_series_lm()
    if not lm_map:
        lm_map = seed_series_last_modified(shows)

    cache_dir = _series_info_cache_dir()
    changed = []
    for sh in shows:
        sid = sh.get("series_id")
        if not sid:
            continue
        key = str(sid)
        cur_lm = str(sh.get("last_modified") or "")
        if key not in lm_map or lm_map.get(key) != cur_lm:
            # Drop stale per-show episode cache so sync_series fetches fresh episodes
            cpath = os.path.join(cache_dir, f"{sid}.json")
            if os.path.exists(cpath):
                try:
                    os.remove(cpath)
                except OSError:
                    pass
            changed.append(sh)

    if not changed:
        if progress_cb:
            progress_cb(100, "TV Series already up to date.")
        return {
            "db_path": db_path,
            "changed_shows": 0,
            "shows_added": 0,
            "episodes_added": 0,
            "episodes_skipped": 0,
            "errors": 0,
            "cancelled": False,
        }

    def _sub_cb(sub_pct, msg):
        if not progress_cb:
            return False
        pct = 20 if sub_pct is None else (20 + int(sub_pct * 0.80))
        return progress_cb(pct, msg)

    res = sync_series(
        db_path=db_path,
        force_refresh=False,
        backup=backup,
        max_workers=max_workers,
        progress_cb=_sub_cb,
        shows_override=changed,
    )
    res["changed_shows"] = len(changed)
    return res


def sync_daily_delta(
    db_path=None,
    force_refresh=True,
    backup=True,
    max_workers=8,
    progress_cb=None,
):
    """Incremental daily update for both Movies and TV Series (fast, zero .strm files)."""
    def _m_cb(pct, msg):
        if progress_cb:
            val = 0 if pct is None else int(pct * 0.45)
            return progress_cb(val, msg)
        return False

    def _s_cb(pct, msg):
        if progress_cb:
            val = 45 if pct is None else (45 + int(pct * 0.55))
            return progress_cb(val, msg)
        return False

    m_res = sync_movies(db_path=db_path, force_refresh=force_refresh, backup=backup, progress_cb=_m_cb)
    if m_res.get("cancelled"):
        return {
            "ts": time.time(),
            "movies_added": m_res.get("inserted", 0),
            "changed_shows": 0,
            "shows_added": 0,
            "episodes_added": 0,
            "errors": 0,
            "cancelled": True,
        }

    s_res = sync_series_delta(
        db_path=db_path,
        force_refresh=force_refresh,
        backup=False,
        max_workers=max_workers,
        progress_cb=_s_cb,
    )

    summary = {
        "ts": time.time(),
        "movies_added": m_res.get("inserted", 0),
        "changed_shows": s_res.get("changed_shows", 0),
        "shows_added": s_res.get("shows_added", 0),
        "episodes_added": s_res.get("episodes_added", 0),
        "errors": s_res.get("errors", 0),
        "cancelled": s_res.get("cancelled", False),
    }
    if not summary["cancelled"]:
        p = _last_delta_path()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(summary, f)
        os.replace(tmp, p)
    return summary


def _cli():
    import argparse

    parser = argparse.ArgumentParser(description="Direct Kodi DB importer for SteveTV VOD & TV Series")
    parser.add_argument("--db", help="Path to MyVideos*.db (auto-detected if omitted)")
    parser.add_argument("--movies", action="store_true", help="Import VOD movies into Kodi DB")
    parser.add_argument("--series", action="store_true", help="Import TV series & episodes into Kodi DB")
    parser.add_argument("--delta", action="store_true", help="Run incremental daily update (new movies + changed series)")
    parser.add_argument("--cats", help="Comma-separated category IDs to import (omit for all)")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent workers for get_series_info (default 8)")
    parser.add_argument("--limit", type=int, default=0, help="Optional limit on series count (0 = all)")
    parser.add_argument("--refresh", action="store_true", help="Force refresh cached VOD/series catalog")
    parser.add_argument("--clear", action="store_true", help="Remove all SteveTV entries from Kodi DB")
    parser.add_argument("--fix-paths", action="store_true", help="Migrate legacy '?action=...' strFilename rows to full plugin:// URLs")
    parser.add_argument("--stats", action="store_true", help="Show Kodi DB counts")
    args = parser.parse_args()

    cats = [x.strip() for x in args.cats.split(",") if x.strip()] if args.cats else None

    if args.fix_paths:
        print(json.dumps(migrate_stevetv_filenames(db_path=args.db), indent=2))
    if args.clear:
        print(json.dumps(clear_stevetv_db(db_path=args.db), indent=2))
    if args.delta:
        print(json.dumps(sync_daily_delta(db_path=args.db, force_refresh=True, max_workers=args.workers), indent=2))
    if args.movies:
        print(json.dumps(sync_movies(db_path=args.db, category_ids=cats, force_refresh=args.refresh), indent=2))
    if args.series:
        print(
            json.dumps(
                sync_series(
                    db_path=args.db,
                    category_ids=cats,
                    force_refresh=args.refresh,
                    max_workers=args.workers,
                    limit=args.limit,
                ),
                indent=2,
            )
        )
    if args.stats or not (args.clear or args.fix_paths or args.delta or args.movies or args.series):
        print(json.dumps(db_stats(db_path=args.db), indent=2))


if __name__ == "__main__":
    _cli()
