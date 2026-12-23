"""Background Kodi service for automatic daily incremental SteveTV DB updates."""
import os
import sys
import time

import xbmc
import xbmcaddon
import xbmcgui

ADDON_ID = "plugin.video.stevetv"
ADDON_PATH = xbmcaddon.Addon(ADDON_ID).getAddonInfo("path")
LIB_PATH = os.path.join(ADDON_PATH, "resources", "lib")
if LIB_PATH not in sys.path:
    sys.path.insert(0, LIB_PATH)

from db_sync import db_stats, last_delta_sync_info, sync_daily_delta
from kodiutils import get_bool, get_setting, log
from vod_proxy import start_vod_proxy, stop_vod_proxy


def _interval_seconds():
    try:
        hrs = int(get_setting("db_sync_interval_hours", "24") or "24")
        return max(1, hrs) * 3600
    except Exception:
        return 24 * 3600


def _maybe_run_delta(monitor):
    if not get_bool("auto_db_sync", True):
        return
    if xbmc.getCondVisibility("Library.IsScanningVideo"):
        return
    user = (get_setting("username", "") or "").strip()
    pw = (get_setting("password", "") or "").strip()
    if not user or not pw:
        return

    try:
        stats = db_stats()
    except Exception as exc:
        log("service db_stats error: {}".format(exc))
        return

    # Only auto-sync if the user has already populated Kodi DB via Fast DB Sync
    if stats.get("stevetv_db_files", 0) <= 0:
        return

    last_ts = float(last_delta_sync_info().get("ts") or 0)
    if (time.time() - last_ts) < _interval_seconds():
        return

    log("Starting automatic daily SteveTV DB delta sync...")
    bg = None
    try:
        if not xbmc.Player().isPlayingVideo():
            bg = xbmcgui.DialogProgressBG()
            bg.create("SteveTV DB Sync", "Checking for new Movies & Series...")
            bg.update(1, "SteveTV DB Sync", "Checking for new Movies & Series...")

        def _bg_cb(pct, msg):
            if bg is not None:
                safe_pct = 0 if pct is None else max(0, min(100, int(pct)))
                short_msg = str(msg).replace("\n", " - ")
                bg.update(safe_pct, "SteveTV DB Sync", short_msg)
            return monitor.abortRequested()

        res = sync_daily_delta(
            force_refresh=True,
            backup=True,
            max_workers=6,
            progress_cb=_bg_cb,
        )
        added_m = res.get("movies_added", 0)
        added_s = res.get("shows_added", 0)
        added_e = res.get("episodes_added", 0)
        log("Auto delta sync done: +{} movies, +{} shows, +{} eps".format(added_m, added_s, added_e))
        if added_m or added_s or added_e:
            xbmcgui.Dialog().notification(
                "SteveTV",
                "Library updated: +{} movies, +{} shows, +{} eps".format(added_m, added_s, added_e),
                xbmcgui.NOTIFICATION_INFO,
                5000,
            )
    except Exception as exc:
        log("Auto delta sync error: {}".format(exc))
    finally:
        if bg is not None:
            try:
                bg.close()
            except Exception:
                pass


def main():
    monitor = xbmc.Monitor()
    try:
        port = start_vod_proxy()
        log("VOD range proxy listening on 127.0.0.1:{}".format(port))
    except Exception as exc:
        log("VOD range proxy start error: {}".format(exc))
    try:
        # Wait 25s after Kodi boot so skin/library finishes initializing
        if monitor.waitForAbort(25):
            return
        while not monitor.abortRequested():
            _maybe_run_delta(monitor)
            if monitor.waitForAbort(3600):
                break
    finally:
        stop_vod_proxy()


if __name__ == "__main__":
    main()
