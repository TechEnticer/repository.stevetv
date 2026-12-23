import json
import os
import re
import sys
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape as xml_escape

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

ADDON_PATH = xbmcaddon.Addon("plugin.video.stevetv").getAddonInfo("path")
LIB_PATH = os.path.join(ADDON_PATH, "resources", "lib")
if LIB_PATH not in sys.path:
    sys.path.insert(0, LIB_PATH)

from stevetv import (
    live_categories,
    live_streams,
    vod_categories,
    vod_streams,
    all_vod_streams,
    vod_info,
    series_categories,
    series_list,
    all_series_list,
    series_info,
    clear_search_cache,
    build_live_url,
    build_vod_url,
    build_series_url,
    m3u_url,
    epg_url,
)
from kodiutils import ADDON, log, profile_path, get_setting, get_bool
from db_sync import sync_movies, sync_series, sync_daily_delta, clear_stevetv_db, db_stats
from stevetv_net import urlopen_with_dns_fallback
from vod_proxy import get_proxy_url

HANDLE = int(sys.argv[1])
BASE_URL = sys.argv[0]
SEARCH_LIMIT = 250


def build_url(**kwargs):
    return BASE_URL + "?" + urllib.parse.urlencode(kwargs)


def set_view(content="files"):
    xbmcplugin.setContent(HANDLE, content)


def finish():
    xbmcplugin.endOfDirectory(HANDLE)


def get_params():
    if len(sys.argv) > 2 and sys.argv[2]:
        return dict(urllib.parse.parse_qsl(sys.argv[2][1:]))
    return {}


def _m3u_attr(val):
    if val is None:
        return ""
    return str(val).replace('"', "'").replace("\r", " ").replace("\n", " ").strip()


def _send_merge_result(result=None, error=None):
    payload = {"error": str(error)} if error else {"result": result or ""}
    encoded = urllib.parse.quote_plus(json.dumps(payload))
    li = xbmcgui.ListItem(path=encoded)
    xbmcplugin.addDirectoryItem(handle=HANDLE, url=encoded, listitem=li, isFolder=False)
    xbmcplugin.endOfDirectory(HANDLE, succeeded=True)


def _is_excluded_category(name):
    low = (name or "").strip().lower()
    return (
        low == "test"
        or "offline" in low
        or "adult" in low
        or "18+" in low
    )


def _movies_lib_dir():
    p = get_setting("movies_library_path", "").strip()
    if p:
        d = xbmcvfs.translatePath(p)
    else:
        legacy = get_setting("library_path", "").strip()
        if legacy:
            d = os.path.join(xbmcvfs.translatePath(legacy), "movies")
        else:
            d = os.path.join(profile_path(), "library", "movies")
    os.makedirs(d, exist_ok=True)
    return d


def _series_lib_dir():
    p = get_setting("series_library_path", "").strip()
    if p:
        d = xbmcvfs.translatePath(p)
    else:
        legacy = get_setting("library_path", "").strip()
        if legacy:
            d = os.path.join(xbmcvfs.translatePath(legacy), "tvshows")
        else:
            d = os.path.join(profile_path(), "library", "tvshows")
    os.makedirs(d, exist_ok=True)
    return d


def _is_in_kodi_sources(folder_path):
    try:
        src_path = xbmcvfs.translatePath("special://profile/sources.xml")
        if not os.path.exists(src_path):
            return False
        norm_target = os.path.normpath(folder_path).rstrip(os.sep)
        with open(src_path, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
        for m in re.findall(r"<path[^>]*>([^<]+)</path>", txt):
            norm_m = os.path.normpath(xbmcvfs.translatePath(m.strip())).rstrip(os.sep)
            if norm_target == norm_m or norm_target.startswith(norm_m + os.sep):
                return True
    except Exception:
        pass
    return False


def _warn_if_not_source(folder_path, media_type):
    if not _is_in_kodi_sources(folder_path):
        xbmcgui.Dialog().ok(
            "SteveTV Library Source",
            "Saved files to:\n{}\n\n"
            "To appear in Kodi's {} library, add that folder once under:\n"
            "Media -> Videos -> Files -> Add videos... (set content to '{}').".format(
                folder_path, media_type, media_type
            ),
        )


def action_merge_playlist(output_path):
    if not output_path:
        raise ValueError("Missing output file path for merge_playlist")

    dest = xbmcvfs.translatePath(output_path)
    parent = os.path.dirname(dest)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)

    cats = live_categories()
    cat_map = {}
    for c in cats:
        cid = str(c.get("category_id", "")).strip()
        if cid:
            cat_map[cid] = c.get("category_name") or "Live TV"

    raw_selected = get_setting("merge_category_ids", "").strip()
    selected_ids = {x.strip() for x in raw_selected.split(",") if x.strip()} if raw_selected else set()
    skip_adult_offline = get_bool("merge_skip_adult_offline", True)
    use_plugin_urls = get_bool("merge_use_plugin_urls", False)

    streams = live_streams()
    lines = ["#EXTM3U"]
    count = 0

    for s in streams:
        sid = s.get("stream_id")
        if not sid:
            continue

        cid = str(s.get("category_id") or "").strip()
        cname = cat_map.get(cid, "Live TV")

        if selected_ids:
            cids = {str(x).strip() for x in (s.get("category_ids") or [])}
            if cid:
                cids.add(cid)
            if not (cids & selected_ids):
                continue
        elif skip_adult_offline and _is_excluded_category(cname):
            continue

        name = _m3u_attr(s.get("name") or "Channel")
        tvg_id = _m3u_attr(s.get("epg_channel_id") or "")
        logo = _m3u_attr(s.get("stream_icon") or "")
        group = _m3u_attr(cname)

        if use_plugin_urls:
            stream_url = "plugin://plugin.video.stevetv/?action=play_live&sid={}".format(sid)
        else:
            stream_url = build_live_url(sid)

        extinf = '#EXTINF:-1 tvg-id="{}" tvg-name="{}" tvg-logo="{}" group-title="{}",{}'.format(
            tvg_id, name, logo, group, name
        )
        lines.append(extinf)
        lines.append(stream_url)
        count += 1

    with open(dest, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    log("IPTV Merge playlist written: {} channels -> {}".format(count, dest))
    _send_merge_result(result=dest)


def action_merge_epg():
    url = epg_url()
    log("IPTV Merge EPG URL: {}".format(url))
    _send_merge_result(result=url)


def action_merge_select_cats():
    cats = live_categories()
    if not cats:
        xbmcgui.Dialog().ok("SteveTV", "Could not fetch live categories from server.")
        finish()
        return

    current_raw = get_setting("merge_category_ids", "").strip()
    current_ids = {x.strip() for x in current_raw.split(",") if x.strip()} if current_raw else set()

    labels = [c.get("category_name") or "Category {}".format(c.get("category_id")) for c in cats]
    preselect = [i for i, c in enumerate(cats) if str(c.get("category_id", "")).strip() in current_ids]

    selected = xbmcgui.Dialog().multiselect(
        "SteveTV - IPTV Merge Live Categories (Cancel = keep, Empty = All)",
        labels,
        preselect=preselect,
    )
    if selected is None:
        finish()
        return

    chosen_ids = [str(cats[i].get("category_id")).strip() for i in selected if cats[i].get("category_id")]
    ADDON.setSetting("merge_category_ids", ",".join(chosen_ids))
    if chosen_ids:
        msg = "Saved {} live categories for IPTV Merge.".format(len(chosen_ids))
    else:
        msg = "Cleared filter — IPTV Merge will include all live categories."
    xbmcgui.Dialog().notification("SteveTV", msg, xbmcgui.NOTIFICATION_INFO, 5000)

    if xbmc.getCondVisibility("System.HasAddon(plugin.program.iptv.merge)"):
        if xbmcgui.Dialog().yesno("SteveTV", msg + "\n\nRun IPTV Merge now?"):
            xbmc.executebuiltin("RunPlugin(plugin://plugin.program.iptv.merge/?_=merge)")
    finish()


def action_setup_iptv_merge():
    if not xbmc.getCondVisibility("System.HasAddon(plugin.program.iptv.merge)"):
        xbmcgui.Dialog().ok(
            "SteveTV",
            "IPTV Merge (plugin.program.iptv.merge) is not installed.\nInstall it from the SlyGuy repository first.",
        )
        finish()
        return

    xbmc.executebuiltin("RunPlugin(plugin://plugin.program.iptv.merge/?_=setup_addon&addon_id=plugin.video.stevetv)")
    xbmcgui.Dialog().notification(
        "SteveTV",
        "Sent SteveTV playlist + EPG to IPTV Merge.",
        xbmcgui.NOTIFICATION_INFO,
        5000,
    )
    finish()


def action_root():
    set_view("files")
    items = [
        ("Live TV", build_url(action="live_cats"), True),
        ("Movies", build_url(action="vod_cats"), True),
        ("TV Series", build_url(action="series_cats"), True),
        ("Search", build_url(action="search_menu"), True),
        ("Library Sync", build_url(action="library_sync_menu"), True),
        ("Live TV & IPTV Merge Setup", build_url(action="live_setup_menu"), True),
        ("Settings", build_url(action="settings"), False),
    ]
    icon = os.path.join(ADDON_PATH, "icon.png")
    for label, url, folder in items:
        li = xbmcgui.ListItem(label)
        li.setArt({"icon": icon, "thumb": icon})
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=folder)
    finish()


def action_search_menu():
    set_view("files")
    items = [
        ("Search Movies & TV Series", build_url(action="search_prompt", kind="all"), False),
        ("Search Movies Only", build_url(action="search_prompt", kind="vod"), False),
        ("Search TV Series Only", build_url(action="search_prompt", kind="series"), False),
        ("Search & Add to Library", build_url(action="search_add_library"), False),
        ("Refresh Search Index", build_url(action="refresh_search_cache"), False),
    ]
    icon = os.path.join(ADDON_PATH, "icon.png")
    for label, url, folder in items:
        li = xbmcgui.ListItem(label)
        li.setArt({"icon": icon, "thumb": icon})
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=folder)
    finish()


def action_library_sync_menu():
    set_view("files")
    items = [
        ("Update New Releases Now", build_url(action="db_sync_delta"), False),
        ("Sync Movies to Library", build_url(action="db_sync_movies"), False),
        ("Sync TV Series to Library", build_url(action="db_sync_series"), False),
        ("Remove SteveTV Library Entries", build_url(action="db_clear"), False),
    ]
    icon = os.path.join(ADDON_PATH, "icon.png")
    for label, url, folder in items:
        li = xbmcgui.ListItem(label)
        li.setArt({"icon": icon, "thumb": icon})
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=folder)
    finish()


def action_live_setup_menu():
    set_view("files")
    items = [
        ("Auto-Setup IPTV Merge", build_url(action="setup_iptv_merge"), False),
        ("Choose Live TV Categories", build_url(action="merge_select_cats"), False),
        ("Manual PVR Setup (M3U & EPG URLs)", build_url(action="pvr_setup"), False),
    ]
    icon = os.path.join(ADDON_PATH, "icon.png")
    for label, url, folder in items:
        li = xbmcgui.ListItem(label)
        li.setArt({"icon": icon, "thumb": icon})
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=folder)
    finish()


def action_refresh_search_cache():
    pd = xbmcgui.DialogProgress()
    pd.create("SteveTV", "Refreshing full Movies & Series index...")
    clear_search_cache()
    pd.update(15, "Downloading Movies catalog...")
    vods = all_vod_streams(force=True)
    pd.update(65, "Downloading TV Series catalog...")
    shows = all_series_list(force=True)
    pd.update(100, "Done")
    pd.close()
    xbmcgui.Dialog().notification(
        "SteveTV",
        "Indexed {} movies & {} series".format(len(vods), len(shows)),
        xbmcgui.NOTIFICATION_INFO,
        5000,
    )
    finish()


def action_search_prompt(kind="all"):
    titles = {
        "all": "Search Movies & TV Series",
        "vod": "Search Movies (All Categories)",
        "series": "Search TV Series (All Categories)",
    }
    query = xbmcgui.Dialog().input(titles.get(kind, "Search SteveTV"))
    if not query or not query.strip():
        finish()
        return
    target = build_url(action="search_results", kind=kind, query=query.strip())
    xbmc.executebuiltin("Container.Update({})".format(target))
    finish()


def _match_score(query, name, year=""):
    q = query.strip().lower()
    if not q:
        return None
    title_low = (name or "").lower()
    hay = "{} {}".format(title_low, str(year or "").lower())
    tokens = [t for t in q.split() if t]
    if not all(t in hay for t in tokens):
        return None
    if title_low == q:
        return 0
    if title_low.startswith(q):
        return 1
    if q in title_low:
        return 2
    return 3


def _add_movie_listitem(s, label_prefix=""):
    sid = s.get("stream_id")
    title = s.get("name") or s.get("title", "Movie")
    icon = s.get("stream_icon") or ""
    ext = s.get("container_extension") or "mp4"
    year = s.get("year") or ""
    rating = s.get("rating") or ""
    plot = s.get("plot") or ""
    genre = s.get("genre") or ""
    dur = s.get("episode_run_time") or 0

    display = "{}{}".format(label_prefix, title)
    if year and str(year) not in title:
        display = "{} ({})".format(display, year)

    url = build_url(action="play_vod", sid=sid, ext=ext, title=title)
    li = xbmcgui.ListItem(display)
    li.setPath(build_vod_url(sid, ext))
    if icon:
        li.setArt({"icon": icon, "thumb": icon, "poster": icon})
    info = {
        "title": title,
        "year": int(year) if str(year).isdigit() else 0,
        "plot": plot,
        "genre": genre,
        "mediatype": "movie",
    }
    try:
        if rating:
            info["rating"] = float(rating)
    except Exception:
        pass
    try:
        if dur:
            info["duration"] = int(dur) * 60
    except Exception:
        pass
    li.setInfo("video", info)
    li.setProperty("IsPlayable", "true")
    add_lib_url = build_url(action="add_movie_to_library", sid=sid, title=title, ext=ext, year=year, icon=icon)
    li.addContextMenuItems([("Add Movie to Kodi Library", "RunPlugin({})".format(add_lib_url))])
    xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=False)


def _add_series_listitem(sh, label_prefix=""):
    sid = sh.get("series_id")
    title = sh.get("name") or sh.get("title", "Show")
    icon = sh.get("cover") or sh.get("stream_icon") or ""
    year = sh.get("year") or ""
    display = "{}{}".format(label_prefix, title)
    if year and str(year) not in title:
        display = "{} ({})".format(display, year)

    url = build_url(action="series_detail", sid=sid, title=title)
    li = xbmcgui.ListItem(display)
    if icon:
        li.setArt({"icon": icon, "thumb": icon, "poster": icon})
    info = {
        "title": title,
        "plot": sh.get("plot") or "",
        "genre": sh.get("genre") or "",
        "mediatype": "tvshow",
    }
    if year and str(year).isdigit():
        info["year"] = int(year)
    li.setInfo("video", info)
    add_lib_url = build_url(action="add_series_to_library", sid=sid, title=title)
    li.addContextMenuItems([("Add TV Show to Kodi Library", "RunPlugin({})".format(add_lib_url))])
    xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=True)


def action_search_results(kind="all", query=""):
    query = (query or "").strip()
    if not query:
        action_search_prompt(kind)
        return

    set_view("videos" if kind == "all" else ("movies" if kind == "vod" else "tvshows"))
    pd = xbmcgui.DialogProgress()
    pd.create("SteveTV", "Searching '{}'...".format(query))

    matches = []
    if kind in ("all", "vod"):
        pd.update(20, "Searching Movies across all categories...")
        for s in all_vod_streams():
            title = s.get("name") or s.get("title") or ""
            score = _match_score(query, title, s.get("year") or "")
            if score is not None:
                matches.append((score, "vod", title.lower(), s))

    if kind in ("all", "series"):
        pd.update(65, "Searching TV Series across all categories...")
        for sh in all_series_list():
            title = sh.get("name") or sh.get("title") or ""
            score = _match_score(query, title, sh.get("year") or "")
            if score is not None:
                matches.append((score, "series", title.lower(), sh))

    pd.close()

    matches.sort(key=lambda x: (x[0], x[2]))
    total_found = len(matches)
    shown = matches[:SEARCH_LIMIT]

    if not shown:
        xbmcgui.Dialog().notification("SteveTV", "No matches for '{}'".format(query), xbmcgui.NOTIFICATION_INFO, 4000)
        finish()
        return

    for _, item_kind, _, item in shown:
        if item_kind == "vod":
            _add_movie_listitem(item, label_prefix="[Movie] " if kind == "all" else "")
        else:
            _add_series_listitem(item, label_prefix="[Series] " if kind == "all" else "")

    if total_found > SEARCH_LIMIT:
        xbmcgui.Dialog().notification(
            "SteveTV",
            "Showing top {} of {} matches — narrow your search for fewer results.".format(SEARCH_LIMIT, total_found),
            xbmcgui.NOTIFICATION_INFO,
            5000,
        )
    finish()


def action_search_add_library():
    query = xbmcgui.Dialog().input("Search Movie / TV Show to Add to Library")
    if not query or not query.strip():
        finish()
        return

    query = query.strip()
    pd = xbmcgui.DialogProgress()
    pd.create("SteveTV", "Searching '{}'...".format(query))

    matches = []
    pd.update(20, "Searching Movies across all categories...")
    for s in all_vod_streams():
        title = s.get("name") or s.get("title") or ""
        score = _match_score(query, title, s.get("year") or "")
        if score is not None:
            matches.append((score, "vod", title.lower(), s))

    pd.update(65, "Searching TV Series across all categories...")
    for sh in all_series_list():
        title = sh.get("name") or sh.get("title") or ""
        score = _match_score(query, title, sh.get("year") or "")
        if score is not None:
            matches.append((score, "series", title.lower(), sh))

    pd.close()
    matches.sort(key=lambda x: (x[0], x[2]))
    shown = matches[:SEARCH_LIMIT]

    if not shown:
        xbmcgui.Dialog().ok("SteveTV", "No movies or TV series matched '{}'.".format(query))
        finish()
        return

    labels = []
    for _, kind, _, item in shown:
        tag = "Movie" if kind == "vod" else "TV Show"
        title = item.get("name") or item.get("title") or "Item"
        year = item.get("year") or ""
        if year and str(year) not in str(title):
            labels.append("[{}] {} ({})".format(tag, title, year))
        else:
            labels.append("[{}] {}".format(tag, title))

    picked = xbmcgui.Dialog().multiselect(
        "Select Movies / TV Shows to Add to Kodi Library",
        labels,
    )
    if not picked:
        finish()
        return

    movies_dir = _movies_lib_dir()
    series_dir = _series_lib_dir()
    pd = xbmcgui.DialogProgress()
    pd.create("SteveTV", "Adding selected items to Kodi library...")
    added_movies = 0
    added_shows = 0
    added_eps = 0
    total = len(picked)

    for idx_pos, item_idx in enumerate(picked):
        if pd.iscanceled():
            break
        _, kind, _, item = shown[item_idx]
        title = item.get("name") or item.get("title") or "Item"
        pd.update(int((idx_pos * 100) / max(1, total)), "Adding {} ({}/{})...".format(title, idx_pos + 1, total))

        if kind == "vod":
            sid = item.get("stream_id")
            ext = item.get("container_extension") or "mp4"
            year = item.get("year") or ""
            icon = item.get("stream_icon") or ""
            movie_obj = None
            try:
                vi = vod_info(sid)
                if isinstance(vi, dict):
                    vinfo = vi.get("info") if isinstance(vi.get("info"), dict) else {}
                    mdata = vi.get("movie_data") if isinstance(vi.get("movie_data"), dict) else {}
                    movie_obj = {
                        "stream_id": sid,
                        "name": mdata.get("name") or vinfo.get("name") or title,
                        "container_extension": mdata.get("container_extension") or ext,
                        "year": (vinfo.get("releasedate") or "")[:4] or year,
                        "plot": vinfo.get("plot") or item.get("plot") or "",
                        "genre": vinfo.get("genre") or item.get("genre") or "",
                        "rating": vinfo.get("rating") or item.get("rating") or "",
                        "stream_icon": vinfo.get("movie_image") or vinfo.get("cover_big") or icon,
                    }
            except Exception:
                movie_obj = None
            export_single_movie(movie_obj or item, movies_dir)
            added_movies += 1
        else:
            sid = item.get("series_id")
            _, eps = export_single_series(sid, title, series_dir, cover_hint=item.get("cover") or "")
            added_shows += 1
            added_eps += eps

    pd.update(100, "Done")
    pd.close()

    xbmcgui.Dialog().notification(
        "SteveTV",
        "Added {} movies, {} shows ({} eps) to library".format(added_movies, added_shows, added_eps),
        xbmcgui.NOTIFICATION_INFO,
        5000,
    )
    if added_movies:
        _warn_if_not_source(movies_dir, "Movies")
    if added_shows:
        _warn_if_not_source(series_dir, "TV shows")
    try:
        xbmc.executebuiltin("UpdateLibrary(video)")
    except Exception:
        pass
    finish()


def action_live_cats():
    set_view("files")
    cats = live_categories()
    icon = os.path.join(ADDON_PATH, "icon.png")
    for c in cats:
        cid = c.get("category_id")
        name = c.get("category_name", "Category")
        url = build_url(action="live_streams", cat=cid, name=name)
        li = xbmcgui.ListItem(name)
        li.setArt({"icon": icon})
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=True)
    finish()


def action_live_streams(cat, name=""):
    set_view("videos")
    streams = live_streams(cat)
    for s in streams:
        sid = s.get("stream_id")
        sname = s.get("name", "Channel")
        icon = s.get("stream_icon") or ""
        url = build_url(action="play_live", sid=sid)
        li = xbmcgui.ListItem(sname)
        li.setPath(build_live_url(sid))
        if icon:
            li.setArt({"icon": icon, "thumb": icon, "poster": icon})
        li.setInfo("video", {"title": sname, "mediatype": "video"})
        li.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=False)
    finish()


def action_play_live(sid):
    sid = int(sid)
    url = build_live_url(sid)
    li = xbmcgui.ListItem(path=url)
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def action_vod_cats():
    set_view("files")
    icon = os.path.join(ADDON_PATH, "icon.png")
    search_li = xbmcgui.ListItem("[Search All Movies]")
    search_li.setArt({"icon": icon, "thumb": icon})
    xbmcplugin.addDirectoryItem(
        handle=HANDLE,
        url=build_url(action="search_prompt", kind="vod"),
        listitem=search_li,
        isFolder=False,
    )
    cats = vod_categories()
    for c in cats:
        cid = c.get("category_id")
        name = c.get("category_name", "Category")
        url = build_url(action="vod_streams", cat=cid, name=name)
        li = xbmcgui.ListItem(name)
        li.setArt({"icon": icon})
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=True)
    finish()


def action_vod_streams(cat, name=""):
    set_view("movies")
    streams = vod_streams(cat)
    for s in streams:
        _add_movie_listitem(s)
    finish()


def action_play_vod(sid, ext="mp4", title=""):
    sid = int(sid)
    url = get_proxy_url("vod", sid, ext) or build_vod_url(sid, ext)
    li = xbmcgui.ListItem(path=url)
    if title:
        li.setInfo("video", {"title": title, "mediatype": "movie"})
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def action_series_cats():
    set_view("files")
    icon = os.path.join(ADDON_PATH, "icon.png")
    search_li = xbmcgui.ListItem("[Search All TV Series]")
    search_li.setArt({"icon": icon, "thumb": icon})
    xbmcplugin.addDirectoryItem(
        handle=HANDLE,
        url=build_url(action="search_prompt", kind="series"),
        listitem=search_li,
        isFolder=False,
    )
    cats = series_categories()
    for c in cats:
        cid = c.get("category_id")
        name = c.get("category_name", "Category")
        url = build_url(action="series_list", cat=cid, name=name)
        li = xbmcgui.ListItem(name)
        li.setArt({"icon": icon})
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=True)
    finish()


def action_series_list(cat, name=""):
    set_view("tvshows")
    shows = series_list(cat)
    for sh in shows:
        _add_series_listitem(sh)
    finish()


def action_series_detail(sid, title=""):
    set_view("seasons")
    try:
        info = series_info(sid)
    except Exception as e:
        log("series_info error: {}".format(e))
        info = {}
    episodes_data = info.get("episodes", {}) if isinstance(info, dict) else {}
    show_info = info.get("info", {}) if isinstance(info, dict) and isinstance(info.get("info"), dict) else (info if isinstance(info, dict) else {})
    cover = show_info.get("cover") or (info.get("cover", "") if isinstance(info, dict) else "")

    add_li = xbmcgui.ListItem("[+ Add Show to Kodi Library]")
    add_li.setArt({"icon": cover or os.path.join(ADDON_PATH, "icon.png"), "thumb": cover})
    xbmcplugin.addDirectoryItem(
        handle=HANDLE,
        url=build_url(action="add_series_to_library", sid=sid, title=title),
        listitem=add_li,
        isFolder=False,
    )

    seasons = sorted(episodes_data.keys(), key=lambda x: int(x) if str(x).isdigit() else 0)
    if not seasons and isinstance(info, dict):
        for s in info.get("seasons", []) if isinstance(info.get("seasons"), list) else []:
            seasons.append(str(s.get("season_number", s)))
    if not seasons:
        seasons = ["1"]

    for sn in seasons:
        url = build_url(action="series_episodes", sid=sid, season=sn, title=title)
        li = xbmcgui.ListItem("Season {}".format(sn))
        li.setArt({"icon": cover, "thumb": cover})
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=True)
    finish()


def action_series_episodes(sid, season, title=""):
    set_view("episodes")
    try:
        info = series_info(sid)
    except Exception:
        info = {}
    episodes_data = info.get("episodes", {}) if isinstance(info, dict) else {}
    show_info = info.get("info", {}) if isinstance(info, dict) and isinstance(info.get("info"), dict) else (info if isinstance(info, dict) else {})
    eps = episodes_data.get(str(season), [])
    cover = show_info.get("cover") or (info.get("cover", "") if isinstance(info, dict) else "")

    for ep in eps:
        eid = ep.get("id")
        epnum = ep.get("episode_num")
        name = ep.get("title") or "Episode {}".format(epnum)
        ext = ep.get("container_extension") or "mp4"
        epinfo = ep.get("info", {}) if isinstance(ep.get("info"), dict) else {}
        icon = epinfo.get("movie_image") or cover
        url = build_url(action="play_series", sid=eid, ext=ext, title=name, show=title)
        li = xbmcgui.ListItem("{} - {}".format("E{}".format(epnum) if epnum else "", name))
        li.setPath(build_series_url(eid, ext))
        if icon:
            li.setArt({"icon": icon, "thumb": icon, "poster": icon})
        info_dict = {
            "title": name,
            "tvshowtitle": title,
            "season": int(season) if str(season).isdigit() else 0,
            "episode": int(epnum) if str(epnum).isdigit() else 0,
            "mediatype": "episode",
        }
        if epinfo.get("plot"):
            info_dict["plot"] = epinfo.get("plot")
        if epinfo.get("duration"):
            try:
                info_dict["duration"] = int(epinfo.get("duration")) * 60
            except Exception:
                pass
        if epinfo.get("rating"):
            try:
                info_dict["rating"] = float(epinfo.get("rating"))
            except Exception:
                pass
        li.setInfo("video", info_dict)
        li.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=url, listitem=li, isFolder=False)
    finish()


def action_play_series(sid, ext="mp4", title="", show=""):
    sid = int(sid)
    url = get_proxy_url("series", sid, ext) or build_series_url(sid, ext)
    li = xbmcgui.ListItem(path=url)
    if title or show:
        info = {"mediatype": "episode"}
        if title:
            info["title"] = title
        if show:
            info["tvshowtitle"] = show
        li.setInfo("video", info)
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def action_pvr_setup():
    m3u = m3u_url()
    epg = epg_url()
    txt = (
        "PVR (IPTV Merge / IPTV Simple Client) setup:\n\n"
        "Recommended: Use IPTV Merge!\n"
        "Run 'IPTV Merge: Auto-Setup SteveTV' or open IPTV Merge -> Playlists/EPGs -> Add -> Add-on -> SteveTV.\n\n"
        "Direct URLs (if configuring manually):\n"
        "M3U Playlist URL:\n{}\n\n"
        "EPG (XMLTV) URL:\n{}\n"
    ).format(m3u, epg)
    d = xbmcgui.Dialog()
    d.textviewer("SteveTV PVR Setup", txt)
    if d.yesno("SteveTV", "Save M3U + info to a file now?"):
        try:
            save_pvr_files()
            d.ok("SteveTV", "Saved. Check notification.")
        except Exception as e:
            d.ok("SteveTV", "Error: {}".format(e))
    finish()


def save_pvr_files():
    folder = profile_path()
    m3u_path = os.path.join(folder, "stevetv.m3u")
    info_path = os.path.join(folder, "pvr_info.txt")
    try:
        urllib.request.urlretrieve(m3u_url(), m3u_path)
    except Exception:
        with open(m3u_path, "w", encoding="utf-8") as f:
            f.write(m3u_url() + "\n")
    with open(info_path, "w", encoding="utf-8") as f:
        f.write("M3U: {}\nEPG: {}\n".format(m3u_url(), epg_url()))
    xbmcgui.Dialog().notification("SteveTV", "PVR files saved in profile", xbmcgui.NOTIFICATION_INFO, 5000)


def safe_filename(name):
    name = re.sub(r'[\\/*?:"<>|]', "_", name)
    name = name.strip().replace("  ", " ")
    return name[:120] if name else "item"


def create_nfo(path, lines):
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def _cdata(text):
    return str(text).replace("]]>", "]]]]><![CDATA[>")


def _download_poster(url, dest_path):
    if not url:
        return
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "SteveTV-Kodi/1.0"})
        with urlopen_with_dns_fallback(req, timeout=10) as resp:
            data = resp.read()
        if data:
            with open(dest_path, "wb") as f:
                f.write(data)
    except Exception:
        pass


def export_single_movie(s, movies_dir):
    title = s.get("name") or s.get("title", "Movie")
    year = s.get("year") or ""
    sid = s.get("stream_id")
    ext = s.get("container_extension") or "mp4"
    folder_name = safe_filename("{} ({})".format(title, year) if (year and str(year) not in str(title)) else title)
    movie_dir = os.path.join(movies_dir, folder_name)
    os.makedirs(movie_dir, exist_ok=True)
    with open(os.path.join(movie_dir, "{}.strm".format(folder_name)), "w", encoding="utf-8") as f:
        f.write(build_vod_url(sid, ext))
    lines = ["<movie>", "  <title>{}</title>".format(xml_escape(str(title)))]
    if year and str(year).isdigit():
        lines.append("  <year>{}</year>".format(year))
    if s.get("plot"):
        lines.append("  <plot><![CDATA[{}]]></plot>".format(_cdata(s.get("plot"))))
    if s.get("genre"):
        lines.append("  <genre>{}</genre>".format(xml_escape(str(s.get("genre")))))
    if s.get("rating"):
        lines.append("  <rating>{}</rating>".format(xml_escape(str(s.get("rating")))))
    icon = s.get("stream_icon") or ""
    if icon:
        lines.append("  <thumb>{}</thumb>".format(xml_escape(str(icon))))
        _download_poster(icon, os.path.join(movie_dir, "poster.jpg"))
    lines.append("</movie>")
    create_nfo(os.path.join(movie_dir, "{}.nfo".format(folder_name)), lines)
    return movie_dir


def export_single_series(sid, title, series_dir, cover_hint=""):
    try:
        info = series_info(sid)
    except Exception:
        info = {}
    episodes_data = info.get("episodes", {}) if isinstance(info, dict) else {}
    show_info = info.get("info", {}) if isinstance(info, dict) and isinstance(info.get("info"), dict) else (info if isinstance(info, dict) else {})
    show_title = title or show_info.get("name") or show_info.get("title") or "Show"
    cover = show_info.get("cover") or cover_hint or ""
    plot = show_info.get("plot") or ""
    genre = show_info.get("genre") or ""
    show_dir = os.path.join(series_dir, safe_filename(show_title))
    os.makedirs(show_dir, exist_ok=True)

    nfo_lines = ["<tvshow>", "  <title>{}</title>".format(xml_escape(str(show_title)))]
    if plot:
        nfo_lines.append("  <plot><![CDATA[{}]]></plot>".format(_cdata(plot)))
    if genre:
        nfo_lines.append("  <genre>{}</genre>".format(xml_escape(str(genre))))
    if cover:
        nfo_lines.append("  <thumb>{}</thumb>".format(xml_escape(str(cover))))
        _download_poster(cover, os.path.join(show_dir, "poster.jpg"))
    nfo_lines.append("</tvshow>")
    create_nfo(os.path.join(show_dir, "tvshow.nfo"), nfo_lines)

    count_eps = 0
    for sn, eps in (episodes_data or {}).items():
        season_num = int(sn) if str(sn).isdigit() else 1
        season_dir = os.path.join(show_dir, "Season {:02d}".format(season_num))
        os.makedirs(season_dir, exist_ok=True)
        for ep in eps:
            eid = ep.get("id")
            epnum = ep.get("episode_num")
            epname = ep.get("title") or "Episode {}".format(epnum)
            ext = ep.get("container_extension") or "mp4"
            epinfo = ep.get("info", {}) if isinstance(ep.get("info"), dict) else {}
            ep_icon = epinfo.get("movie_image") or cover
            ep_int = int(epnum) if str(epnum).isdigit() else 0
            fname = safe_filename("S{:02d}E{:02d} - {}".format(season_num, ep_int, epname))
            with open(os.path.join(season_dir, "{}.strm".format(fname)), "w", encoding="utf-8") as f:
                f.write(build_series_url(eid, ext))
            lines = ["<episodedetails>", "  <title>{}</title>".format(xml_escape(str(epname)))]
            lines.append("  <season>{}</season>".format(season_num))
            if epnum:
                lines.append("  <episode>{}</episode>".format(xml_escape(str(epnum))))
            if epinfo.get("plot"):
                lines.append("  <plot><![CDATA[{}]]></plot>".format(_cdata(epinfo.get("plot"))))
            if epinfo.get("duration"):
                lines.append("  <runtime>{}</runtime>".format(xml_escape(str(epinfo.get("duration")))))
            if ep_icon:
                lines.append("  <thumb>{}</thumb>".format(xml_escape(str(ep_icon))))
            lines.append("</episodedetails>")
            create_nfo(os.path.join(season_dir, "{}.nfo".format(fname)), lines)
            count_eps += 1
    return show_dir, count_eps


def action_add_movie_to_library(sid, title="", ext="mp4", year="", icon=""):
    lib = _movies_lib_dir()
    movie_obj = None
    try:
        vi = vod_info(sid)
        if isinstance(vi, dict):
            vinfo = vi.get("info") if isinstance(vi.get("info"), dict) else {}
            mdata = vi.get("movie_data") if isinstance(vi.get("movie_data"), dict) else {}
            movie_obj = {
                "stream_id": sid,
                "name": mdata.get("name") or vinfo.get("name") or title or "Movie",
                "container_extension": mdata.get("container_extension") or ext or "mp4",
                "year": vinfo.get("releasedate", "")[:4] or year,
                "plot": vinfo.get("plot") or "",
                "genre": vinfo.get("genre") or "",
                "rating": vinfo.get("rating") or "",
                "stream_icon": vinfo.get("movie_image") or vinfo.get("cover_big") or icon or "",
            }
    except Exception:
        movie_obj = None

    if not movie_obj:
        movie_obj = {
            "stream_id": sid,
            "name": title or "Movie",
            "container_extension": ext or "mp4",
            "year": year,
            "stream_icon": icon,
        }

    export_single_movie(movie_obj, lib)
    xbmcgui.Dialog().notification(
        "SteveTV",
        "Added '{}' to Movies library".format(movie_obj["name"]),
        xbmcgui.NOTIFICATION_INFO,
        5000,
    )
    _warn_if_not_source(lib, "Movies")
    try:
        xbmc.executebuiltin("UpdateLibrary(video)")
    except Exception:
        pass
    finish()


def action_add_series_to_library(sid, title=""):
    lib = _series_lib_dir()
    pd = xbmcgui.DialogProgress()
    pd.create("SteveTV", "Adding '{}' to library...".format(title or "TV Show"))
    pd.update(25, "Fetching episodes & writing .strm files...")
    _, count_eps = export_single_series(sid, title, lib)
    pd.update(100, "Done")
    pd.close()
    xbmcgui.Dialog().notification(
        "SteveTV",
        "Added '{}' ({} episodes) to TV library".format(title or "TV Show", count_eps),
        xbmcgui.NOTIFICATION_INFO,
        5000,
    )
    _warn_if_not_source(lib, "TV shows")
    try:
        xbmc.executebuiltin("UpdateLibrary(video)")
    except Exception:
        pass
    finish()


def action_export_movies():
    cats = vod_categories()
    labels = ["ALL CATEGORIES"] + [c.get("category_name", "Cat") for c in cats]
    idx = xbmcgui.Dialog().select("Export movies - choose category", labels)
    if idx < 0:
        finish()
        return
    selected_cats = cats if idx == 0 else [cats[idx - 1]]
    lib = _movies_lib_dir()
    pd = xbmcgui.DialogProgress()
    pd.create("SteveTV", "Exporting movies...")
    all_streams = []
    for c in selected_cats:
        try:
            all_streams.extend(vod_streams(c.get("category_id")))
        except Exception:
            pass
    total = len(all_streams)
    count = 0
    pd.update(0, "0 / {}".format(total))
    for i, s in enumerate(all_streams):
        if pd.iscanceled():
            break
        title = s.get("name") or s.get("title", "Movie")
        export_single_movie(s, lib)
        count += 1
        if total:
            pct = int(i * 100 / total)
            pd.update(pct, "{} / {}\n{}".format(count, total, title))
    pd.close()
    xbmcgui.Dialog().notification("SteveTV", "Exported {} movies".format(count), xbmcgui.NOTIFICATION_INFO, 5000)
    _warn_if_not_source(lib, "Movies")
    try:
        xbmc.executebuiltin("UpdateLibrary(video)")
    except Exception:
        pass
    finish()


def action_export_series():
    cats = series_categories()
    labels = ["ALL CATEGORIES"] + [c.get("category_name", "Cat") for c in cats]
    idx = xbmcgui.Dialog().select("Export series - choose category", labels)
    if idx < 0:
        finish()
        return
    selected_cats = cats if idx == 0 else [cats[idx - 1]]
    lib = _series_lib_dir()
    pd = xbmcgui.DialogProgress()
    pd.create("SteveTV", "Exporting series...")
    all_series = []
    for c in selected_cats:
        try:
            all_series.extend(series_list(c.get("category_id")))
        except Exception:
            pass
    total = len(all_series)
    count_shows = 0
    count_eps = 0
    pd.update(0, "0 / {}".format(total))
    for i, sh in enumerate(all_series):
        if pd.iscanceled():
            break
        sid = sh.get("series_id")
        title = sh.get("name") or sh.get("title", "Show")
        _, eps_written = export_single_series(sid, title, lib, cover_hint=sh.get("cover") or "")
        count_eps += eps_written
        count_shows += 1
        if total:
            pct = int(i * 100 / total)
            pd.update(pct, "{} shows / {} eps\n{}".format(count_shows, count_eps, title))
    pd.close()
    xbmcgui.Dialog().notification(
        "SteveTV",
        "Exported {} shows, {} episodes".format(count_shows, count_eps),
        xbmcgui.NOTIFICATION_INFO,
        5000,
    )
    _warn_if_not_source(lib, "TV shows")
    try:
        xbmc.executebuiltin("UpdateLibrary(video)")
    except Exception:
        pass
    finish()


def _guard_not_scanning():
    if xbmc.getCondVisibility("Library.IsScanningVideo"):
        xbmcgui.Dialog().ok(
            "SteveTV Fast DB Sync",
            "Kodi is currently scanning the video library.\nPlease wait for the scan to finish before syncing.",
        )
        return False
    return True


def action_db_sync_delta():
    if not _guard_not_scanning():
        finish()
        return
    pd = xbmcgui.DialogProgress()
    pd.create("SteveTV Fast DB Sync", "Preparing daily update...")
    pd.update(1, "Preparing daily update...")

    def _cb(pct, msg):
        safe_pct = 0 if pct is None else max(0, min(100, int(pct)))
        pd.update(safe_pct, msg)
        return pd.iscanceled()

    res = None
    try:
        res = sync_daily_delta(force_refresh=True, max_workers=8, progress_cb=_cb)
    except Exception as exc:
        log("db_sync_delta error: {}".format(exc))
        xbmcgui.Dialog().ok("SteveTV Fast DB Sync Error", str(exc))
        finish()
        return
    finally:
        pd.close()

    prefix = "Delta Sync Cancelled" if res.get("cancelled") else "Delta Sync"
    xbmcgui.Dialog().notification(
        "SteveTV",
        "{}: +{} movies, +{} shows, +{} eps".format(
            prefix,
            res.get("movies_added", 0),
            res.get("shows_added", 0),
            res.get("episodes_added", 0),
        ),
        xbmcgui.NOTIFICATION_INFO,
        6000,
    )
    try:
        xbmc.executebuiltin("Container.Refresh")
    except Exception:
        pass
    finish()


def action_db_sync_movies():
    if not _guard_not_scanning():
        finish()
        return
    cat_pd = xbmcgui.DialogProgress()
    cat_pd.create("SteveTV Fast DB Sync", "Loading movie categories...")
    cat_pd.update(10, "Loading movie categories from SteveTV...")
    try:
        cats = vod_categories()
    except Exception as exc:
        log("db_sync_movies categories error: {}".format(exc))
        cat_pd.close()
        xbmcgui.Dialog().ok("SteveTV Fast DB Sync Error", str(exc))
        finish()
        return
    finally:
        cat_pd.close()

    labels = ["ALL MOVIES (Instant, Zero Files)"] + [c.get("category_name", "Cat") for c in cats]
    sel = xbmcgui.Dialog().multiselect("Fast DB Sync Movies - Choose Categories", labels)
    if sel is None or not sel:
        finish()
        return
    cat_ids = None if 0 in sel else [cats[i - 1].get("category_id") for i in sel if i > 0]
    pd = xbmcgui.DialogProgress()
    pd.create("SteveTV Fast DB Sync", "Syncing Movies to Kodi database...")
    pd.update(1, "Starting movie sync...")

    def _cb(pct, msg):
        safe_pct = 0 if pct is None else max(0, min(100, int(pct)))
        pd.update(safe_pct, msg)
        return pd.iscanceled()

    res = None
    try:
        res = sync_movies(category_ids=cat_ids, progress_cb=_cb)
    except Exception as exc:
        log("db_sync_movies error: {}".format(exc))
        xbmcgui.Dialog().ok("SteveTV Fast DB Sync Error", str(exc))
        finish()
        return
    finally:
        pd.close()

    prefix = "DB Movies Cancelled" if res.get("cancelled") else "DB Movies"
    xbmcgui.Dialog().notification(
        "SteveTV",
        "{}: +{} added ({} already present)".format(prefix, res["inserted"], res["skipped"]),
        xbmcgui.NOTIFICATION_INFO,
        6000,
    )
    try:
        xbmc.executebuiltin("Container.Refresh")
    except Exception:
        pass
    finish()


def action_db_sync_series():
    if not _guard_not_scanning():
        finish()
        return
    cat_pd = xbmcgui.DialogProgress()
    cat_pd.create("SteveTV Fast DB Sync", "Loading TV series categories...")
    cat_pd.update(10, "Loading TV series categories from SteveTV...")
    try:
        cats = series_categories()
    except Exception as exc:
        log("db_sync_series categories error: {}".format(exc))
        cat_pd.close()
        xbmcgui.Dialog().ok("SteveTV Fast DB Sync Error", str(exc))
        finish()
        return
    finally:
        cat_pd.close()

    labels = ["ALL CATEGORIES (Resumable)"] + [c.get("category_name", "Cat") for c in cats]
    sel = xbmcgui.Dialog().multiselect("Fast DB Sync TV Series - Choose Categories", labels)
    if sel is None or not sel:
        finish()
        return
    cat_ids = None if 0 in sel else [cats[i - 1].get("category_id") for i in sel if i > 0]
    pd = xbmcgui.DialogProgress()
    pd.create("SteveTV Fast DB Sync", "Syncing TV Series to Kodi database...")
    pd.update(1, "Starting TV series sync...")

    def _cb(pct, msg):
        safe_pct = 0 if pct is None else max(0, min(100, int(pct)))
        pd.update(safe_pct, msg)
        return pd.iscanceled()

    res = None
    try:
        res = sync_series(category_ids=cat_ids, max_workers=8, progress_cb=_cb)
    except Exception as exc:
        log("db_sync_series error: {}".format(exc))
        xbmcgui.Dialog().ok("SteveTV Fast DB Sync Error", str(exc))
        finish()
        return
    finally:
        pd.close()

    prefix = "DB Series Cancelled" if res.get("cancelled") else "DB Series"
    xbmcgui.Dialog().notification(
        "SteveTV",
        "{}: +{} shows, +{} episodes".format(prefix, res["shows_added"], res["episodes_added"]),
        xbmcgui.NOTIFICATION_INFO,
        6000,
    )
    try:
        xbmc.executebuiltin("Container.Refresh")
    except Exception:
        pass
    finish()


def action_db_clear():
    if not _guard_not_scanning():
        finish()
        return
    try:
        stats = db_stats()
    except Exception as exc:
        log("db_clear stats error: {}".format(exc))
        xbmcgui.Dialog().ok("SteveTV Fast DB Sync Error", str(exc))
        finish()
        return
    ok = xbmcgui.Dialog().yesno(
        "SteveTV Fast DB Sync",
        "Remove all SteveTV virtual library entries ({} DB files)?\nYour local movie/TV files are untouched.".format(
            stats.get("stevetv_db_files", 0)
        ),
    )
    if not ok:
        finish()
        return
    try:
        res = clear_stevetv_db()
    except Exception as exc:
        log("db_clear error: {}".format(exc))
        xbmcgui.Dialog().ok("SteveTV Fast DB Sync Error", str(exc))
        finish()
        return
    xbmcgui.Dialog().notification(
        "SteveTV",
        "Removed {} movies, {} shows, {} eps".format(
            res["removed_movies"], res["removed_shows"], res["removed_episodes"]
        ),
        xbmcgui.NOTIFICATION_INFO,
        6000,
    )
    finish()


def action_settings():
    ADDON.openSettings()
    finish()


def action_noop():
    finish()


def main():
    params = get_params()
    action = params.get("action", "root")
    is_merge_rpc = action in ("merge_playlist", "merge_epg") or "_run_plugin" in params
    try:
        if action == "root":
            action_root()
        elif action == "search_menu":
            action_search_menu()
        elif action == "library_sync_menu":
            action_library_sync_menu()
        elif action == "live_setup_menu":
            action_live_setup_menu()
        elif action == "search_prompt":
            action_search_prompt(params.get("kind", "all"))
        elif action == "search_results":
            action_search_results(params.get("kind", "all"), params.get("query", ""))
        elif action == "search_add_library":
            action_search_add_library()
        elif action == "refresh_search_cache":
            action_refresh_search_cache()
        elif action == "add_movie_to_library":
            action_add_movie_to_library(
                params.get("sid"),
                params.get("title", ""),
                params.get("ext", "mp4"),
                params.get("year", ""),
                params.get("icon", ""),
            )
        elif action == "add_series_to_library":
            action_add_series_to_library(params.get("sid"), params.get("title", ""))
        elif action == "merge_playlist":
            action_merge_playlist(params.get("output", ""))
        elif action == "merge_epg":
            action_merge_epg()
        elif action == "merge_select_cats":
            action_merge_select_cats()
        elif action == "setup_iptv_merge":
            action_setup_iptv_merge()
        elif action == "live_cats":
            action_live_cats()
        elif action == "live_streams":
            action_live_streams(params.get("cat"), params.get("name", ""))
        elif action == "play_live":
            action_play_live(params.get("sid"))
        elif action == "vod_cats":
            action_vod_cats()
        elif action == "vod_streams":
            action_vod_streams(params.get("cat"), params.get("name", ""))
        elif action == "play_vod":
            action_play_vod(params.get("sid"), params.get("ext", "mp4"), params.get("title", ""))
        elif action == "series_cats":
            action_series_cats()
        elif action == "series_list":
            action_series_list(params.get("cat"), params.get("name", ""))
        elif action == "series_detail":
            action_series_detail(params.get("sid"), params.get("title", ""))
        elif action == "series_episodes":
            action_series_episodes(params.get("sid"), params.get("season", "1"), params.get("title", ""))
        elif action == "play_series":
            action_play_series(params.get("sid"), params.get("ext", "mp4"), params.get("title", ""), params.get("show", ""))
        elif action == "pvr_setup":
            action_pvr_setup()
        elif action == "export_movies":
            action_export_movies()
        elif action == "export_series":
            action_export_series()
        elif action == "db_sync_delta":
            action_db_sync_delta()
        elif action == "db_sync_movies":
            action_db_sync_movies()
        elif action == "db_sync_series":
            action_db_sync_series()
        elif action == "db_clear":
            action_db_clear()
        elif action == "settings":
            action_settings()
        else:
            action_root()
    except Exception as e:
        log("Error: {}".format(e))
        import traceback
        log(traceback.format_exc())
        if is_merge_rpc:
            try:
                _send_merge_result(error=str(e))
            except Exception:
                pass
            return
        xbmcgui.Dialog().notification("SteveTV", str(e), xbmcgui.NOTIFICATION_ERROR, 6000)
        try:
            finish()
        except Exception:
            pass


if __name__ == "__main__":
    main()
