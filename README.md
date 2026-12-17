# SteveTV Kodi Repository

GitHub Pages-hosted Kodi repository for **SteveTV** (`plugin.video.stevetv`) and bundled companion add-on repositories.

> **Requirement:** `plugin.video.stevetv` requires an active IPTV account at **https://stevetv.com.au/**.

- **Repository URL (Kodi File Manager):** `https://techenticer.github.io/repository.stevetv/`
- **Direct Repo Zip:** `https://techenticer.github.io/repository.stevetv/repository.stevetv-1.0.0.zip`
- **GitHub Source:** `https://github.com/TechEnticer/repository.stevetv`

### Included Repositories & Add-ons
- `repository.stevetv` (`1.0.0`)
- `plugin.video.stevetv` (`1.0.4`) — SteveTV IPTV + Kodi DB Sync
- `plugin.program.stevetv.wizard` (`1.0.0`) — **SteveTV Restore Wizard** (one-click restore of companion repos, add-ons, Arctic Zephyr skin, home menu, OzWeather, and SteveTV setup on a fresh Kodi install)
- `repository.aussieaddons` (`1.2.0`) — Aussie Add-ons
- `repository.elementumorg` (`0.0.9`) — ElementumOrg
- `repository.slyguy` (`0.0.9`) — SlyGuy Repository
- `repository.yt.unofficial` (`2.0.7`) — YouTube (Unofficial)

### Fresh Kodi Reinstall Flow
1. In Kodi **Settings -> File Manager -> Add source**, add `https://techenticer.github.io/repository.stevetv/`
2. **Add-ons -> Install from zip file** -> select **`repository.stevetv-1.0.0.zip`**
3. **Add-ons -> Install from repository -> SteveTV Repository -> Program add-ons -> SteveTV Restore Wizard**
4. Open **SteveTV Restore Wizard** and run **Restore Full SteveTV Experience (All Steps)**.

---

## 1. Install in Kodi (any device)

1. Open Kodi -> **Settings** (gear icon) -> **System** -> **Add-ons** -> enable **Unknown sources**.
2. Go back to **Settings** -> **File manager** -> **Add source**.
3. Click **\<None\>**, enter:
   ```text
   https://techenticer.github.io/repository.stevetv/
   ```
   Name it `SteveTV` and click **OK**.
4. Go to **Add-ons** -> **Install from zip file** (package icon top-left) -> select **SteveTV** -> select **`repository.stevetv-1.0.0.zip`**.
   *(Wait for the "SteveTV Repository Add-on installed" notification.)*
5. Go to **Add-ons** -> **Install from repository** -> **SteveTV Repository** -> **Video add-ons** -> **SteveTV** -> **Install**.

*(Alternative: download `repository.stevetv-1.0.0.zip` directly on the device and choose it via **Install from zip file**.)*

---

## 2. Configure Your Account

1. Open **Add-ons** -> **Video add-ons** -> highlight **SteveTV** -> open **Settings** (or press `C` / long-press -> **Settings**).
2. Under **Account**:
   - **Server URL:** `http://live.stevetv.com.au`
   - **Username:** enter your SteveTV username
   - **Password:** enter your SteveTV password
   - **Live stream format:** `m3u8` (default) or `ts`
3. Click **OK**.

---

## 3. Optional: Live TV Guide via IPTV Merge / PVR

1. Install **PVR IPTV Simple Client** and **IPTV Merge** (`plugin.program.iptv.merge`, from the SlyGuy repository).
2. Inside **SteveTV**, run the **IPTV Merge** setup action to register the live channel playlist and XMLTV EPG automatically.

---

## 4. Updating & Rebuilding the Repository

Local working copy: `/home/steve/kodi-repos/repository.stevetv/`

1. Edit the add-on files inside `plugin.video.stevetv/`.
2. Increment `version="..."` in `plugin.video.stevetv/addon.xml` (Kodi only auto-updates when the version number increases).
3. Make sure **no personal credentials** are written into `plugin.video.stevetv/resources/settings.xml` (keep `username` and `password` `default=""`).
4. Rebuild the zips, `addons.xml`, and MD5 checksum:
   ```bash
   python3 build_repo.py
   ```
5. Commit and push to `main`:
   ```bash
   git add .
   git commit -m "Update plugin.video.stevetv to vX.Y.Z"
   git push
   ```
   GitHub Pages republishes `https://techenticer.github.io/repository.stevetv/` automatically (~30–60 seconds).

---

## 5. Troubleshooting

- **Can't see `repository.stevetv-1.0.0.zip` in File manager:** Check the source URL has the trailing slash (`https://techenticer.github.io/repository.stevetv/`).
- **Add-on won't install / update:** Force a repository refresh in **Add-ons -> Install from repository** (open context menu on **SteveTV Repository** -> **Check for updates**).
- **Verify hosted endpoints:**
  - `https://techenticer.github.io/repository.stevetv/zips/addons.xml`
  - `https://techenticer.github.io/repository.stevetv/zips/addons.xml.md5`
