# SteveTV Kodi Repository

Official Kodi repository for **SteveTV** (`plugin.video.stevetv`).

## Install in Kodi

1. Open Kodi -> **Settings -> File manager -> Add source**
2. Add URL: `https://techenticer.github.io/repository.stevetv/` (name it `SteveTV`)
3. Go to **Add-ons -> Install from zip file** -> `SteveTV` -> select `repository.stevetv-1.0.0.zip`
4. Go to **Add-ons -> Install from repository -> SteveTV Repository -> Video add-ons -> SteveTV** -> **Install**
5. Open **SteveTV -> Settings -> Account** and enter your SteveTV username & password.

## Rebuilding after addon updates

1. Update files inside `plugin.video.stevetv/` (and bump `version` in `addon.xml`).
2. Run:
   ```bash
   python3 build_repo.py
   ```
3. Commit and push to `main` — GitHub Pages updates automatically.
