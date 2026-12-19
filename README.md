# madownbuilds

Pre-patched Android APKs, built automatically in GitHub Actions and published
to the [`all` release](../../releases/tag/all). Download page:
**https://madownbuilds.github.io/**

Checks run **every 30 minutes**; when a patch provider ships a new bundle,
the affected apps are detected and building within ~30 minutes of release.
Stable = newest stable bundle, Beta = newest prerelease bundle (shown only
when a prerelease newer than stable exists). Every app is built as both a
Clone (renamed package, installs beside the stock app) and a Standard
(original package) build, in both channels. YouTube, YouTube Music and
Reddit (Morphe) additionally get Experimental builds: the newest stock app
version the bundle declares experimental support for (never beyond the
newest available), with the same patches and clone package, shown only
while that version is newer than the one the patches officially support.

## Apps

| App | Patch providers |
| --- | --- |
| GBoard | JasonWu |
| Google Photos | MadKarma |
| Instagram | Reseam, Piko |
| Pinterest | Reseam |
| Proton VPN | Cossale |
| Reddit | Reseam, Morphe |
| Twitter | Piko, Reseam |
| YouTube | Reseam, Morphe |
| YouTube Music | Reseam, Morphe |
| Sangeet | Encore |

All builds are **ARM64-v8a only**. Where a bundle offers a clone / package
rename patch, it is applied so the build installs alongside the stock app.

## Install notes

- For Google sign-in in YouTube, YouTube Music and Google Photos, install
  [MicroG RE](https://github.com/MorpheApp/MicroG-RE/releases) **first** and
  set its battery usage to **Unrestricted**.
- Non-cloned builds need the stock app uninstalled first.

## How it works

- `config/apps.json` — apps, providers, clone settings, bundle trust keys.
- `scripts/madown.py` — the build engine: resolves the newest bundle per
  provider/channel, downloads the supported stock APK version from APKMirror
  (sequentially, via FlareSolverr), patches with the Morphe or Reseam CLI,
  verifies ARM64-only native libraries and package name, publishes to the
  `all` release, and updates `docs/data.json` for the site.
- `.github/workflows/check.yml` — every 30 minutes, compares bundle versions
  against `docs/data.json` (metadata only) and dispatches builds for changes.
- `.github/workflows/build.yml` — sequential builds; one variant failing does
  not block the others, but the run still ends red.
- `docs/` — the static download site (GitHub Pages).
- Signing material lives in a separate private repository and is fetched at
  build time; it is never committed here.

## Credits

All patches belong to their authors: **Morphe**, **Reseam**, **Piko**
(crimera), **JasonWu**, **MadKarma**, **Cossale** and the **Encore**
contributors. This repo only automates building and hosting the results.

Personal-use project. Not affiliated with any of the apps or patch projects
listed. Use at your own risk.
