"""Kodi helpers."""
import os
import xbmc
import xbmcgui
import xbmcaddon
import xbmcvfs

ADDON = xbmcaddon.Addon("plugin.video.stevetv")


def addon_path():
    return ADDON.getAddonInfo("path")


def profile_path():
    p = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
    if not os.path.exists(p):
        os.makedirs(p, exist_ok=True)
    return p


def log(msg):
    xbmc.log("[SteveTV] {}".format(msg), xbmc.LOGINFO)


def notify(title, msg, icon=xbmcgui.NOTIFICATION_INFO):
    xbmcgui.Dialog().notification(title, msg, icon, 5000)


def progress_dialog(title):
    return xbmcgui.DialogProgress()


def get_setting(key, default=""):
    try:
        v = ADDON.getSetting(key)
        return v if v not in (None, "") else default
    except Exception:
        return default


def get_bool(key, default=False):
    val = get_setting(key, "")
    if val == "":
        return default
    return str(val).strip().lower() in ("true", "1", "yes", "on")
