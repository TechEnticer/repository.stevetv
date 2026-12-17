#!/usr/bin/env python3
"""SteveTV Restore Wizard - Restore the SteveTV Kodi setup on a fresh install."""
import json
import os
import shutil
import sys
import time
import urllib.parse

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
ADDON_NAME = ADDON.getAddonInfo("name")
ADDON_PATH = xbmcvfs.translatePath(ADDON.getAddonInfo("path"))
PRESETS_DIR = os.path.join(ADDON_PATH, "resources", "presets")
USERDATA_ADDON_DATA = xbmcvfs.translatePath("special://profile/addon_data/")

COMPANION_REPOS = [
    ("repository.slyguy", "SlyGuy Repository"),
    ("repository.aussieaddons", "Aussie Add-ons"),
    ("repository.elementumorg", "ElementumOrg Repository"),
    ("repository.yt.unofficial", "YouTube (Unofficial) Repo"),
]

CORE_ADDONS = [
    ("plugin.video.stevetv", "SteveTV"),
    ("skin.arctic.zephyr.mod", "Arctic: Zephyr - Reloaded"),
    ("weather.ozweather", "OzWeather"),
    ("plugin.video.themoviedb.helper", "TheMovieDb Helper"),
    ("plugin.program.iptv.merge", "IPTV Merge"),
    ("plugin.video.au.freeview", "IPTV AU (Freeview)"),
    ("plugin.audio.au.radio", "RADIO AU"),
    ("plugin.video.abc_iview", "ABC iView"),
    ("slyguy.7plus", "7plus"),
    ("slyguy.9now", "9Now"),
    ("slyguy.10play", "10"),
    ("slyguy.sbs.ondemand", "SBS On Demand"),
]

ELEMENTUM_ADDONS = [
    ("plugin.video.elementum", "Elementum"),
    ("script.elementum.burst", "Elementum Burst"),
    ("context.elementum", "Elementum Context Helper"),
]

BINARY_ADDONS = [
    ("pvr.iptvsimple", "PVR IPTV Simple Client", "kodi-addon-pvr-iptvsimple (AUR)"),
    ("inputstream.adaptive", "InputStream Adaptive", "kodi-addon-inputstream-adaptive"),
    ("inputstream.rtmp", "RTMP Input", "kodi-addon-inputstream-rtmp"),
]


def log(msg, level=xbmc.LOGINFO):
    xbmc.log(f"[{ADDON_ID}] {msg}", level)


def rpc(method, params=None):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        payload["params"] = params
    raw = xbmc.executeJSONRPC(json.dumps(payload))
    try:
        return json.loads(raw)
    except Exception:
        return {}


def get_installed_addons():
    res = rpc("Addons.GetAddons", {"properties": ["enabled", "version", "name"]})
    addons = res.get("result", {}).get("addons", [])
    return {a["addonid"]: a for a in addons}


def is_installed(addon_id):
    return bool(xbmc.getCondVisibility(f"System.HasAddon({addon_id})")) or (
        addon_id in get_installed_addons()
    )


def ensure_enabled(addon_id):
    res = rpc("Addons.SetAddonEnabled", {"addonid": addon_id, "enabled": True})
    return "error" not in res


def install_addon_list(items, title, wait_per_addon=45):
    installed_map = get_installed_addons()
    missing = [(aid, label) for aid, label in items if aid not in installed_map]
    if not missing:
        xbmcgui.Dialog().notification(ADDON_NAME, f"{title}: all already installed")
        return [], []

    pd = xbmcgui.DialogProgress()
    pd.create(ADDON_NAME, f"Installing {title}...")
    succeeded = []
    failed = []
    total = len(missing)

    try:
        for idx, (aid, label) in enumerate(missing, start=1):
            if pd.iscanceled():
                break
            pct = int(((idx - 1) / float(total)) * 100)
            pd.update(pct, f"Installing {label} ({aid}) [{idx}/{total}]...")
            xbmc.executebuiltin(f"InstallAddon({aid})")

            deadline = time.time() + wait_per_addon
            ok = False
            while time.time() < deadline:
                if pd.iscanceled():
                    break
                if is_installed(aid):
                    ensure_enabled(aid)
                    ok = True
                    break
                xbmc.sleep(1000)

            if ok:
                succeeded.append((aid, label))
            else:
                failed.append((aid, label))
    finally:
        pd.close()

    return succeeded, failed


def step_install_repos(interactive=True):
    ok, fail = install_addon_list(COMPANION_REPOS, "Companion Repositories", wait_per_addon=25)
    xbmc.executebuiltin("UpdateAddonRepos")
    xbmc.sleep(3000)
    if interactive:
        if not fail:
            xbmcgui.Dialog().ok(
                ADDON_NAME,
                "Companion repositories are installed and repo index refresh was triggered.",
            )
        else:
            names = ", ".join(f"{lbl} ({aid})" for aid, lbl in fail)
            xbmcgui.Dialog().ok(
                ADDON_NAME,
                f"Some repositories did not finish installing:\n{names}\n\n"
                "Make sure 'Unknown sources' is enabled in Kodi System -> Add-ons, then retry.",
            )
    return ok, fail


def step_install_core_addons(interactive=True):
    xbmc.executebuiltin("UpdateAddonRepos")
    xbmc.sleep(2000)
    ok, fail = install_addon_list(CORE_ADDONS, "Core & AU Add-ons", wait_per_addon=50)
    if interactive:
        if not fail:
            xbmcgui.Dialog().ok(ADDON_NAME, "All core SteveTV & AU catch-up add-ons are installed.")
        else:
            names = "\n".join(f"- {lbl} ({aid})" for aid, lbl in fail)
            xbmcgui.Dialog().ok(
                ADDON_NAME,
                f"These add-ons were not installed automatically:\n{names}\n\n"
                "If companion repos just finished installing, wait 10 seconds and run Step 2 again.",
            )
    return ok, fail


def step_install_elementum(interactive=True):
    ok, fail = install_addon_list(ELEMENTUM_ADDONS, "Elementum Add-ons", wait_per_addon=60)
    if interactive:
        if not fail:
            xbmcgui.Dialog().ok(ADDON_NAME, "Elementum add-ons are installed.")
        else:
            names = "\n".join(f"- {lbl} ({aid})" for aid, lbl in fail)
            xbmcgui.Dialog().ok(ADDON_NAME, f"Not installed:\n{names}")
    return ok, fail


def _copy_preset_dir(addon_id):
    src = os.path.join(PRESETS_DIR, addon_id)
    if not os.path.isdir(src):
        return 0
    dst = os.path.join(USERDATA_ADDON_DATA, addon_id)
    os.makedirs(dst, exist_ok=True)
    count = 0
    for fname in sorted(os.listdir(src)):
        src_file = os.path.join(src, fname)
        if not os.path.isfile(src_file):
            continue
        dst_file = os.path.join(dst, fname)
        if os.path.exists(dst_file):
            shutil.copy2(dst_file, dst_file + ".bak")
        shutil.copy2(src_file, dst_file)
        count += 1
    return count


def step_apply_layout(interactive=True):
    copied = 0
    for target in ("skin.arctic.zephyr.mod", "script.skinshortcuts", "weather.ozweather"):
        copied += _copy_preset_dir(target)

    if is_installed("weather.ozweather"):
        ensure_enabled("weather.ozweather")
        rpc("Settings.SetSettingValue", {"setting": "weather.addon", "value": "weather.ozweather"})

    skin_switched = False
    if is_installed("skin.arctic.zephyr.mod"):
        ensure_enabled("skin.arctic.zephyr.mod")
        res = rpc(
            "Settings.SetSettingValue",
            {"setting": "lookandfeel.skin", "value": "skin.arctic.zephyr.mod"},
        )
        skin_switched = "error" not in res
        xbmc.executebuiltin("ReloadSkin()")

    if interactive:
        msg = (
            f"Applied {copied} preset config file(s) (skin, SteveTV home menu, OzWeather).\n\n"
            + (
                "Active skin switched to Arctic: Zephyr - Reloaded."
                if skin_switched
                else "Install 'Arctic: Zephyr - Reloaded' first, then re-run this step to activate the skin."
            )
        )
        xbmcgui.Dialog().ok(ADDON_NAME, msg)
    return copied, skin_switched


def step_configure_stevetv(interactive=True):
    if not is_installed("plugin.video.stevetv"):
        xbmcgui.Dialog().ok(
            ADDON_NAME,
            "SteveTV (plugin.video.stevetv) is not installed yet.\nRun Step 2 first.",
        )
        return False

    ensure_enabled("plugin.video.stevetv")
    st_addon = xbmcaddon.Addon("plugin.video.stevetv")
    dlg = xbmcgui.Dialog()

    current_user = st_addon.getSetting("username") or ""
    username = dlg.input("SteveTV Username", defaultt=current_user)
    if not username:
        if interactive:
            dlg.notification(ADDON_NAME, "Skipped SteveTV credential setup")
        return False

    password = dlg.input("SteveTV Password", option=xbmcgui.ALPHANUM_HIDE_INPUT)
    if not password:
        if interactive:
            dlg.notification(ADDON_NAME, "Skipped SteveTV password (unchanged)")
        return False

    st_addon.setSetting("username", username.strip())
    st_addon.setSetting("password", password)
    dlg.notification(ADDON_NAME, "SteveTV credentials saved")

    if is_installed("plugin.program.iptv.merge") and dlg.yesno(
        ADDON_NAME,
        "Configure IPTV Merge with SteveTV now?\n\n"
        "This connects SteveTV Live TV + AU Freeview into PVR IPTV Simple Client.",
    ):
        xbmc.executebuiltin("RunPlugin(plugin://plugin.program.iptv.merge/?_=setup_addon&addon_id=plugin.video.stevetv)")

    if dlg.yesno(
        ADDON_NAME,
        "Run SteveTV Fast DB Sync now to populate Movies & TV Shows into your Kodi library?",
    ):
        xbmc.executebuiltin("RunPlugin(plugin://plugin.video.stevetv/?action=db_sync_movies)")
    return True


def step_check_binaries(interactive=True):
    installed = get_installed_addons()
    missing = []
    present = []
    for aid, label, pkg in BINARY_ADDONS:
        if aid in installed:
            ensure_enabled(aid)
            present.append(f"[OK] {label} ({aid})")
        else:
            missing.append((aid, label, pkg))

    if missing and sys.platform.startswith("linux"):
        lines = present + [f"[MISSING] {lbl} ({aid}) -> Arch pkg: {pkg}" for aid, lbl, pkg in missing]
        if interactive:
            xbmcgui.Dialog().textviewer(
                f"{ADDON_NAME} - Binary Add-on Check",
                "\n".join(lines)
                + "\n\nOn Arch / Omarchy Linux, binary Kodi add-ons come from system packages:\n"
                + "  sudo pacman -S kodi-addon-inputstream-adaptive kodi-addon-inputstream-rtmp\n"
                + "  yay -S kodi-addon-pvr-iptvsimple\n",
            )
    elif missing:
        ok, fail = install_addon_list([(a, l) for a, l, _ in missing], "Binary Add-ons", wait_per_addon=40)
        if interactive and not fail:
            xbmcgui.Dialog().ok(ADDON_NAME, "Binary add-ons installed and enabled.")
    else:
        if interactive:
            xbmcgui.Dialog().ok(ADDON_NAME, "All binary add-ons are installed and enabled:\n\n" + "\n".join(present))
    return missing


def step_full_restore():
    dlg = xbmcgui.Dialog()
    if not dlg.yesno(
        ADDON_NAME,
        "Restore the full SteveTV experience on this Kodi install?\n\n"
        "This will:\n"
        "1. Install companion repositories\n"
        "2. Install core SteveTV, Skin, Weather & AU add-ons\n"
        "3. Optionally install Elementum add-ons\n"
        "4. Apply Arctic Zephyr skin, SteveTV home menu & OzWeather preset\n"
        "5. Prompt for your SteveTV login & sync options",
    ):
        return

    step_install_repos(interactive=False)
    _, core_fail = step_install_core_addons(interactive=False)

    if dlg.yesno(ADDON_NAME, "Also install Elementum + Elementum Burst add-ons?"):
        step_install_elementum(interactive=False)

    copied, skin_ok = step_apply_layout(interactive=False)
    missing_bin = step_check_binaries(interactive=False)

    if dlg.yesno(ADDON_NAME, "Enter your SteveTV username/password and sync options now?"):
        step_configure_stevetv(interactive=True)

    summary = [
        f"Layout files applied: {copied}",
        f"Arctic Zephyr skin active: {'Yes' if skin_ok else 'Pending skin install'}",
    ]
    if core_fail:
        summary.append("Pending add-ons (re-run Step 2 after repo refresh): " + ", ".join(a for a, _ in core_fail))
    if missing_bin:
        summary.append("Missing binary add-ons (see Step 6): " + ", ".join(a for a, _, _ in missing_bin))

    dlg.ok(ADDON_NAME, "SteveTV Restore complete!\n\n" + "\n".join(summary))


def step_export_layout():
    dest_dir = os.path.join(USERDATA_ADDON_DATA, ADDON_ID, "exported_layout")
    os.makedirs(dest_dir, exist_ok=True)
    copied = 0
    for target in ("skin.arctic.zephyr.mod", "script.skinshortcuts", "weather.ozweather"):
        src = os.path.join(USERDATA_ADDON_DATA, target)
        if not os.path.isdir(src):
            continue
        dst = os.path.join(dest_dir, target)
        os.makedirs(dst, exist_ok=True)
        for fname in os.listdir(src):
            if target == "script.skinshortcuts" and not (
                fname.endswith(".DATA.xml") or fname == "skin.arctic.zephyr.mod.properties"
            ):
                continue
            if target != "script.skinshortcuts" and fname != "settings.xml":
                continue
            sf = os.path.join(src, fname)
            if os.path.isfile(sf):
                shutil.copy2(sf, os.path.join(dst, fname))
                copied += 1
    xbmcgui.Dialog().ok(ADDON_NAME, f"Exported {copied} layout file(s) to:\n{dest_dir}")


def list_menu(handle):
    base_url = sys.argv[0]
    items = [
        ("Restore Full SteveTV Experience (All Steps)", "full_restore"),
        ("Step 1: Install Companion Repositories", "install_repos"),
        ("Step 2: Install Core & AU Catch-Up Add-ons", "install_core"),
        ("Step 3: Install Elementum Add-ons", "install_elementum"),
        ("Step 4: Apply Skin, Home Menu & OzWeather Layout", "apply_layout"),
        ("Step 5: Configure SteveTV Account, IPTV Merge & Sync", "configure_stevetv"),
        ("Step 6: Check PVR & InputStream Binary Add-ons", "check_binaries"),
        ("Export Current Skin & Menu Layout Snapshot", "export_layout"),
    ]
    for label, action in items:
        url = f"{base_url}?{urllib.parse.urlencode({'action': action})}"
        li = xbmcgui.ListItem(label=label)
        li.setArt({"icon": os.path.join(ADDON_PATH, "icon.png")})
        xbmcplugin.addDirectoryItem(handle=handle, url=url, listitem=li, isFolder=False)
    xbmcplugin.endOfDirectory(handle)


def main():
    handle = int(sys.argv[1])
    qs = sys.argv[2][1:] if len(sys.argv) > 2 and sys.argv[2].startswith("?") else ""
    params = dict(urllib.parse.parse_qsl(qs))
    action = params.get("action", "")

    if not action:
        list_menu(handle)
        return

    dispatch = {
        "full_restore": step_full_restore,
        "install_repos": step_install_repos,
        "install_core": step_install_core_addons,
        "install_elementum": step_install_elementum,
        "apply_layout": step_apply_layout,
        "configure_stevetv": step_configure_stevetv,
        "check_binaries": step_check_binaries,
        "export_layout": step_export_layout,
    }
    fn = dispatch.get(action)
    if fn:
        fn()


if __name__ == "__main__":
    main()
