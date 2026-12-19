#!/usr/bin/env python3
"""madownbuilds build engine.

Subcommands:
  check [--dispatch]   Compare provider bundle versions against docs/data.json.
                       With --dispatch, trigger build.yml for changed targets.
  build --targets id:slot[,id:slot...]  (slot = stable_clone, stable_standard,
                       beta_clone, beta_standard, and for the Morphe trio
                       stable_experimental / beta_experimental)
  build --app ALL|<variant-id> --channel stable|beta|both

All logs go to stderr. Secrets are read from signing/signing.properties and
are never printed.
"""
import argparse
import fnmatch
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "apps.json"
DATA_PATH = ROOT / "docs" / "data.json"
WORK = ROOT / "work"
OUT = ROOT / "out"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

GENERIC_PATCH_LINES = [
    "Playback improvements",
    "Ad-related cleanups",
    "Interface tweaks",
    "Navigation cleanups",
    "Login and session fixes",
    "General quality-of-life fixes",
]


# Strings that must never reach the public Actions log (the disguised
# variant's real package name and source slugs). Populated per variant
# in build_variant / cmd_source_test before any download happens.
REDACT = []


def redact(text):
    text = str(text)
    for s in REDACT:
        if s:
            text = text.replace(s, "<hidden>")
    return text


def log(*args):
    print("[madown]", *(redact(a) for a in args), file=sys.stderr, flush=True)


def load_config():
    cfg = json.loads(CONFIG_PATH.read_text())
    private = ROOT / "private-variants.json"
    if private.exists():
        cfg["variants"] += json.loads(private.read_text())["variants"]
    return cfg


CHANNELS = ("stable", "beta")
MODES = ("clone", "standard", "experimental")
DEFAULT_MODES = ("clone", "standard")


def modes_for(variant):
    """Every variant builds Clone and Standard; the disguised variant
    stays Standard only (its definition lives in the private vault).
    Experimental (newest stock app version, clone package) exists only
    for variants flagged "experimental" in config (the Morphe trio)."""
    if variant.get("disguise"):
        return ("standard",)
    return tuple(variant.get("modes", DEFAULT_MODES))


def slots_for(variant):
    slots = [f"{ch}_{mode}" for ch in CHANNELS for mode in modes_for(variant)]
    if variant.get("experimental") and not variant.get("disguise"):
        slots += [f"{ch}_experimental" for ch in CHANNELS]
    return slots


def parse_slot(slot, variant=None):
    """'stable_clone' -> ('stable', 'clone'). Legacy 'stable'/'beta'
    targets map to the clone slot (standard for the disguised one)."""
    if slot in CHANNELS:
        mode = "standard" if (variant and variant.get("disguise")) else "clone"
        return slot, mode
    channel, mode = slot.rsplit("_", 1)
    if channel not in CHANNELS or mode not in MODES:
        raise ValueError(f"bad slot {slot!r}")
    return channel, mode


def load_data():
    if DATA_PATH.exists():
        data = json.loads(DATA_PATH.read_text())
    else:
        data = {"generated_at": None, "variants": {}}
    # Migrate pre-2026-12-19 data: channels were plain stable/beta and
    # every build was a clone except the disguised standard one.
    for entry in data.get("variants", {}).values():
        channels = entry.get("channels", {})
        for channel in CHANNELS:
            if channel in channels:
                mode = "standard" if entry.get("disguise") else "clone"
                channels.setdefault(f"{channel}_{mode}", channels.pop(channel))
    return data


def save_data(data):
    data["generated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(data, indent=2) + "\n")


def http_get(url, headers=None, timeout=60):
    h = {"User-Agent": UA, "Accept": "application/json, text/html, */*"}
    if headers:
        h.update(headers)
    last_err = None
    for attempt in range(3):
        try:
            cmd = ["curl", "-fsSL", "--max-time", str(timeout)]
            for k, v in h.items():
                cmd += ["-H", f"{k}: {v}"]
            cmd.append(url)
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 30)
            if proc.returncode != 0:
                raise RuntimeError(
                    f"curl failed rc={proc.returncode}: "
                    f"{proc.stderr.decode('utf-8', 'replace')[-300:]}")
            return proc.stdout
        except Exception as e:  # noqa: BLE001 - transient network errors
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise last_err


def http_json(url, headers=None):
    return json.loads(http_get(url, headers=headers).decode("utf-8", "replace"))


def download(url, dest, headers=None):
    dest.parent.mkdir(parents=True, exist_ok=True)
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    cmd = ["curl", "-fsSL", "--retry", "3", "--max-time", "900",
           "-o", str(dest)]
    for k, v in h.items():
        cmd += ["-H", f"{k}: {v}"]
    cmd.append(url)
    proc = subprocess.run(cmd, capture_output=True, timeout=960)
    if proc.returncode != 0:
        raise RuntimeError(
            f"download failed rc={proc.returncode} for {url}: "
            f"{proc.stderr.decode('utf-8', 'replace')[-300:]}")
    return dest


def version_key(v):
    parts = re.split(r"[.\-_+ ]", str(v))
    key = []
    for p in parts:
        key.append((0, int(p), "") if p.isdigit() else (1, 0, p))
    return key


# ---------------------------------------------------------------- providers

def github_headers():
    h = {"Accept": "application/vnd.github+json"}
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    return h


def pick_asset(assets, glob):
    for a in assets:
        if fnmatch.fnmatch(a["name"], glob):
            return a
    return None


def resolve_github(src, channel):
    repo = src["repo"]
    if channel == "stable":
        rel = http_json(f"https://api.github.com/repos/{repo}/releases/latest",
                        headers=github_headers())
    else:
        rels = http_json(
            f"https://api.github.com/repos/{repo}/releases?per_page=30",
            headers=github_headers())
        rel = next((r for r in rels if not r.get("draft")), None)
        if rel is None:
            return None
    asset = pick_asset(rel.get("assets", []), src["asset_glob"])
    if not asset:
        raise RuntimeError(f"no asset matching {src['asset_glob']} in {repo} {rel['tag_name']}")
    meta_url = None
    if src.get("metadata_raw_path"):
        meta_url = (f"https://raw.githubusercontent.com/{repo}/"
                    f"{rel['tag_name']}/{src['metadata_raw_path']}")
    return {"version": rel["tag_name"].lstrip("v"), "tag": rel["tag_name"],
            "bundle_url": asset["browser_download_url"], "metadata_url": meta_url}


def resolve_forgejo(src, channel):
    url = f"{src['host']}/api/v1/repos/{src['repo']}/releases?limit=30"
    rels = [r for r in http_json(url) if not r.get("draft")]
    if channel == "stable":
        rel = next((r for r in rels if "-dev" not in r["tag_name"]), None)
    else:
        rel = rels[0] if rels else None
    if rel is None:
        return None
    asset = pick_asset(rel.get("assets", []), src["asset_glob"])
    if not asset:
        raise RuntimeError(f"no asset matching {src['asset_glob']} in {src['repo']} {rel['tag_name']}")
    meta = pick_asset(rel.get("assets", []), src.get("metadata_asset", ""))
    return {"version": rel["tag_name"].lstrip("v"), "tag": rel["tag_name"],
            "bundle_url": asset["browser_download_url"],
            "metadata_url": meta["browser_download_url"] if meta else None}


def resolve_index(src, channel):
    idx = http_json(src["index_url"])
    rels = idx.get("releases", [])
    if channel == "stable":
        rel = next((r for r in rels if not r.get("prerelease")), None)
    else:
        rel = rels[0] if rels else None
    if rel is None:
        return None
    return {"version": str(rel["version"]).lstrip("v"), "tag": str(rel["version"]),
            "bundle_url": rel["download_url"], "metadata_url": src["index_url"],
            "index_release": rel}


def resolve_provider(cfg, provider_id, channel):
    """Return {version, tag, bundle_url, metadata_url} or None if unavailable.
    Beta is unavailable when the newest release is the stable one (no
    prerelease newer than stable), so we never publish duplicate beta APKs."""
    src = cfg["providers"][provider_id]["source"]
    fn = {"github": resolve_github, "forgejo": resolve_forgejo,
          "index": resolve_index}[src["type"]]
    if channel == "beta":
        stable = fn(src, "stable")
        beta = fn(src, "beta")
        if beta is None or (stable and beta["tag"] == stable["tag"]):
            return None
        if stable:
            def _vt(v):
                base = str(v).lstrip("v").split("-")[0]
                return tuple(int(x) if x.isdigit() else 0 for x in base.split("."))
            if _vt(beta["version"]) <= _vt(stable["version"]):
                return None
        return beta
    return fn(src, "stable")


# ----------------------------------------------------------------- metadata
# Normalised patch entry: {name, id, default, hidden, packages: {pkg: [versions]}}

def parse_morphe_metadata(raw):
    patches = []
    for p in raw.get("patches", []):
        pkgs = {}
        exp_pkgs = {}
        compat = p.get("compatiblePackages")
        if isinstance(compat, dict):  # older format: {pkg: [versions]}
            for pkg, versions in compat.items():
                pkgs[pkg] = list(versions or [])
        elif isinstance(compat, list):
            for c in compat:
                versions = []
                exp_versions = []
                for t in c.get("targets") or []:
                    if not t.get("version"):
                        continue
                    if t.get("isExperimental"):
                        exp_versions.append(t["version"])
                    else:
                        versions.append(t["version"])
                if not versions:  # fall back to experimental targets
                    versions = exp_versions
                pkgs[c["packageName"]] = versions
                exp_pkgs[c["packageName"]] = exp_versions
        patches.append({
            "name": p.get("name"), "id": p.get("name"),
            "default": bool(p.get("default", p.get("use", True))),
            "hidden": bool(p.get("hidden", False)), "packages": pkgs,
            "experimental_packages": exp_pkgs})
    return patches


def parse_reseam_metadata(raw, index_release=None):
    if index_release is not None:
        entries = index_release.get("patches", [])
    elif "releases" in raw:
        entries = raw["releases"][0].get("patches", []) if raw["releases"] else []
    else:
        entries = raw.get("patches", [])
    patches = []
    for p in entries:
        pkgs = {}
        compat = p.get("compatibility") or {}
        for c in compat.get("packages") or []:
            pkgs[c["package"]] = list(c.get("versions") or [])
        patches.append({
            "name": p.get("name"), "id": p.get("id"),
            "default": bool(p.get("enabled_by_default", True)),
            "hidden": bool(p.get("hidden", False)), "packages": pkgs,
            "experimental_packages": {}})
    return patches


def fetch_metadata(cfg, provider_id, resolved, bundle_path=None):
    """Patch list for a provider release. Reseam's official bundle ships no
    metadata file, so it is read back through the CLI's bundle listing."""
    kind = cfg["providers"][provider_id]["kind"]
    if resolved.get("metadata_url"):
        raw = http_json(resolved["metadata_url"])
        if kind == "morphe":
            return parse_morphe_metadata(raw)
        return parse_reseam_metadata(raw, resolved.get("index_release"))
    if bundle_path is not None:
        out = subprocess.run(
            [str(WORK / "tools" / "reseam"), "bundle", "list", "--json",
             str(bundle_path)], capture_output=True, text=True, timeout=300)
        if out.returncode != 0:
            raise RuntimeError(f"reseam bundle list failed: {out.stderr[-500:]}")
        return parse_reseam_metadata(json.loads(out.stdout))
    return []


def generic_patch_names(patches, package, enable_patches=(),
                        disable_patches=()):
    names = []
    for p in patches:
        if p["hidden"] or not p["name"] or p["name"] in disable_patches:
            continue
        if package in p["packages"] and (p["default"] or p["name"] in enable_patches):
            if p["name"] not in names:
                names.append(p["name"])
    for name in enable_patches:
        if name not in names:
            names.append(name)
    return names


def supported_stock_version(patches, package):
    versions = set()
    for p in patches:
        versions.update(p["packages"].get(package, []))
    versions = {v for v in versions if v}
    if not versions:
        return None
    return max(versions, key=version_key)


def experimental_stock_version(patches, package):
    """Newest stock version the bundle itself declares experimental
    targets for, or None. Beyond this the patcher has not even
    fingerprint-checked the app (YT Music 9.51.51 vs declared 9.50.51
    failed 66 of 69 patches), so experimental builds cap here."""
    versions = set()
    for p in patches:
        versions.update(p.get("experimental_packages", {}).get(package, []))
    versions = {v for v in versions if v}
    if not versions:
        return None
    return max(versions, key=version_key)


# --------------------------------------------------------------- APKMirror

class FlareSolverr:
    """One browser session per download so Cloudflare clearance cookies
    persist across app page -> release page -> variant page. Without a
    session every request starts cold and APKMirror serves the challenge
    page, which parses as 'no download variant found'."""

    def __init__(self):
        self.base = os.environ.get("FLARESOLVERR_URL", "http://localhost:8191")
        self.cookies = {}
        self.ua = UA
        self.session = None
        try:
            resp = self._call({"cmd": "sessions.create"})
            self.session = resp.get("session")
        except Exception as e:  # noqa: BLE001 - session is best-effort
            log(f"FlareSolverr session create failed ({e}); continuing cold")

    def _call(self, payload):
        body = json.dumps(payload).encode()
        req = urllib.request.Request(
            self.base + "/v1", data=body,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=200) as r:
            return json.loads(r.read())

    def close(self):
        if self.session:
            try:
                self._call({"cmd": "sessions.destroy",
                            "session": self.session})
            except Exception:  # noqa: BLE001
                pass
            self.session = None

    def get(self, url, wait=0):
        payload = {"cmd": "request.get", "url": url, "maxTimeout": 120000}
        if wait:
            payload["waitInSeconds"] = wait
        if self.session:
            payload["session"] = self.session
        resp = self._call(payload)
        sol = resp.get("solution") or {}
        page = sol.get("response") or ""
        if sol.get("status") not in (200, None) and not page:
            raise RuntimeError(f"FlareSolverr status {sol.get('status')} for {url}")
        if _is_challenge(page):
            raise RuntimeError(
                f"Cloudflare challenge not solved for {url} "
                f"(status {sol.get('status')}, {len(page)} bytes)")
        self.ua = sol.get("userAgent") or self.ua
        for c in sol.get("cookies") or []:
            self.cookies[c["name"]] = c["value"]
        return page

    def cookie_header(self):
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items())


def _is_challenge(page_html):
    head = page_html[:20000].lower()
    return ("just a moment" in head or "challenges.cloudflare.com" in head
            or "cf-chl" in head or "attention required" in head)


def find_links(page_html, base_url):
    links = []
    for m in re.finditer(r'href="([^"]+)"', page_html):
        links.append(urllib.parse.urljoin(base_url, html.unescape(m.group(1))))
    return links


def apkmirror_download(slug, version, dest):
    """Download the arm64-v8a single APK for slug+version (version may be
    None for latest). Sequential with backoff; returns (path, version)."""
    app_url = f"https://www.apkmirror.com/apk/{slug}/"
    last_err = None
    for attempt, wait in enumerate([0, 10, 30, 60]):
        if wait:
            log(f"APKMirror retry in {wait}s ({last_err})")
            time.sleep(wait)
        fs = FlareSolverr()  # fresh session per attempt
        try:
            return _apkmirror_once(fs, slug, version, dest, app_url)
        except Exception as e:  # noqa: BLE001 - retried with backoff
            last_err = e
        finally:
            fs.close()
    raise RuntimeError(f"APKMirror download failed for {slug} {version}: {last_err}")


def _apkmirror_once(fs, slug, version, dest, app_url):
    page = fs.get(app_url)
    links = find_links(page, app_url)
    release_links = []
    for l in links:
        l = l.split("#")[0]
        if "-release/" in l and l not in release_links:
            release_links.append(l)
    if version:
        # Some bundles declare versions with build suffixes APKMirror does
        # not use in URLs (e.g. "...-release-arm64-v8a"); try trimmed forms.
        forms = [version,
                 re.sub(r"-(release|prod)[\w.\-]*$", "", version),
                 re.sub(r"[^0-9.].*$", "", version)]
        wanted = []
        for form in dict.fromkeys(f for f in forms if f):
            wanted = [l for l in release_links
                      if form in l or form.replace(".", "-") in l]
            if wanted:
                break
        if not wanted:
            # Older than the app page lists: guess slug forms (APKMirror
            # uses dots for some apps, dashes for others), then search.
            app_name = slug.split("/")[-1]
            trimmed = forms[-1] if forms else version
            for form in dict.fromkeys(
                    [trimmed, trimmed.replace(".", "-"), version,
                     version.replace(".", "-")]):
                wanted.append(f"https://www.apkmirror.com/apk/{slug}/"
                              f"{app_name}-{form}-release/")
            for query in (f"{app_name} {version}", f"{app_name} {trimmed}",
                          trimmed):
                search = ("https://www.apkmirror.com/?post_type=app_release"
                          "&searchtype=apk&s="
                          + urllib.parse.quote(query))
                try:
                    spage = fs.get(search)
                    found = []
                    for l in find_links(spage, search):
                        l = l.split("#")[0]
                        if ("-release/" in l and f"/apk/{slug}/" in l
                                and (trimmed in l
                                     or trimmed.replace(".", "-") in l
                                     or version.replace(".", "-") in l)):
                            found.append(l)
                    log(f"APKMirror search {query!r}: "
                        f"{len(found)} release link(s)")
                    for l in found:
                        if l not in wanted:
                            wanted.append(l)
                    if found:
                        break
                except Exception as e:  # noqa: BLE001
                    log(f"APKMirror search failed ({e})")
        release_candidates = wanted
    else:
        if not release_links:
            raise RuntimeError(f"no release links on {app_url}")
        release_candidates = release_links[:1]
        m = re.search(r"-([\d][\w.]*)-release/", release_candidates[0])
        version = m.group(1) if m else "unknown"
    page = None
    release_url = None
    for cand in release_candidates:
        log(f"APKMirror release page: {cand}")
        p = fs.get(cand)
        title = re.search(r"<title>([^<]*)</title>", p, re.I)
        if title and "page not found" in title.group(1).lower():
            log("APKMirror: page not found, trying next form")
            continue
        page, release_url = p, cand
        break
    if page is None:
        raise RuntimeError(
            f"no APKMirror release page for {slug} {version} "
            f"(tried {len(release_candidates)} forms)")
    # Variants are linked as ...-android-apk-download/ pages (not table
    # rows anymore). Inspect each variant page's specs + download-link and
    # pick arm64-v8a single APK first, then universal/noarch APK. Bundle
    # (split) input is refused: Reseam would output .apks splits.
    def download_link(html_text, base):
        anchors = re.findall(r"<a[^>]+>", html_text, re.I)
        for pred in (lambda a: 'id="download-link"' in a,
                     lambda a: "download-link" in a):
            for a in anchors:
                if pred(a):
                    m = re.search(r'href="([^"]+)"', a)
                    if m:
                        return urllib.parse.urljoin(
                            base, html.unescape(m.group(1)))
        return None

    variant_urls = []
    for h in find_links(page, release_url):
        h = h.split("#")[0]
        if h.rstrip("/").endswith("-android-apk-download") \
                and h not in variant_urls:
            variant_urls.append(h)
    scored = []  # (score, variant_url, download_url, note)
    direct = download_link(page, release_url)
    if direct and not variant_urls:
        scored.append(((0, 0), release_url, direct, "direct"))
    for vurl in variant_urls[:8]:
        vpage = fs.get(vurl)
        dl = download_link(vpage, vurl)
        if not dl:
            # Proven flow: variant page -> downloadButton href -> page
            # containing id="download-link" with the direct file URL.
            btn_hrefs = []
            for a in re.findall(
                    r'<a[^>]+class="[^"]*downloadButton[^"]*"[^>]*>',
                    vpage, re.I):
                m = re.search(r'href="([^"]+)"', a)
                if m and not m.group(1).startswith("#"):
                    btn_hrefs.append(urllib.parse.urljoin(
                        vurl, html.unescape(m.group(1))))
            for burl in btn_hrefs:
                bpage = fs.get(burl)
                dl = download_link(bpage, burl)
                if dl:
                    break
            if not dl:
                log(f"APKMirror variant has no download-link: {vurl} "
                    f"(downloadButton hrefs {btn_hrefs[:3]})")
                continue
        text = re.sub(r"<[^>]+>", " ", vpage)
        text = re.sub(r"\s+", " ", text)
        type_m = re.search(r"\bType:?\s+(BUNDLE|APK)\b", text)
        is_bundle = (type_m.group(1) == "BUNDLE") if type_m else bool(
            re.search(r"\.(apkm|xapk|apks)\b", dl, re.I))
        arch_m = re.search(
            r"Architecture:?\s+(arm64-v8a|armeabi-v7a|x86_64|x86|"
            r"universal|noarch)", text, re.I)
        arch = arch_m.group(1).lower() if arch_m else ""
        if not arch_m or not type_m:
            i = text.lower().find("architecture")
            log(f"APKMirror specs snippet {vurl}: "
                f"{text[max(0, i - 80):i + 220] if i >= 0 else text[:220]!r}")
        if "arm64-v8a" in arch or "arm64-v8a" in vurl:
            arch_score = 0
        elif arch in ("universal", "noarch", "") and \
                not re.search(r"armeabi|x86", vurl):
            arch_score = 1
        else:
            arch_score = 2
        scored.append(((arch_score, 1 if is_bundle else 0), vurl, dl,
                       f"arch={arch or '?'} bundle={is_bundle}"))
        log(f"APKMirror variant candidate: {vurl} "
            f"arch={arch or '?'} bundle={is_bundle}")
    if not scored:
        title = re.search(r"<title>([^<]*)</title>", page, re.I)
        raise RuntimeError(
            f"no download variant found on {release_url} "
            f"(page {len(page)} bytes, title "
            f"{title.group(1).strip()[:80] if title else '?'!r}, "
            f"variant urls {variant_urls[:5]})")
    scored.sort(key=lambda c: c[0])
    if scored[0][0][0] == 2:
        raise RuntimeError(
            f"no arm64/universal variant for {slug} {version}: "
            f"{[(c[1], c[3]) for c in scored]}")
    # Variant-page arch text is unreliable (the page lists every variant),
    # so validate the downloaded file itself: it must contain arm64 code
    # (an arm64 split, or arm64 libs in a single APK). Wrong-arch
    # downloads are rejected and the next candidate is tried.
    def has_arm64(path):
        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
        except zipfile.BadZipFile:
            return False
        if any("arm64" in n for n in names):
            return True
        # Bundle without an arch split: native code must be in base.apk.
        # A bundle with neither (e.g. en+dpi splits only) has no
        # native libraries at all and crashes instantly on launch.
        if "base.apk" in names:
            import io
            with zipfile.ZipFile(path) as z:
                base = z.read("base.apk")
            with zipfile.ZipFile(io.BytesIO(base)) as bz:
                libs = [n for n in bz.namelist() if n.startswith("lib/")]
            return any("arm64" in n for n in libs)
        libs = [n for n in names if n.startswith("lib/")]
        return not libs or any("arm64" in n for n in libs)

    last_error = None
    for _score, variant_url, dl_url, note in scored:
        log(f"APKMirror variant: {variant_url} ({note})")
        headers = {"User-Agent": fs.ua, "Referer": variant_url}
        if fs.cookies:
            headers["Cookie"] = fs.cookie_header()
        try:
            download(dl_url, dest, headers=headers)
        except Exception as exc:
            last_error = exc
            continue
        if dest.stat().st_size < 100_000 or not zipfile.is_zipfile(dest):
            last_error = RuntimeError(
                f"downloaded file is not a valid APK ({dest.stat().st_size} bytes)")
            continue
        if not has_arm64(dest):
            log(f"APKMirror variant rejected (no arm64 code): {variant_url}")
            last_error = RuntimeError("no arm64 code in downloaded variant")
            continue
        return dest, version
    raise RuntimeError(f"no usable arm64 variant for {slug} {version}: {last_error}")


# ------------------------------------------------------- fallback sources
# Trusted genuine sources only, in priority order. APKMirror stays
# primary so updates stay uniform; APKPure and Uptodown run ONLY when
# APKMirror fails. The requested version is pinned to the bundle's
# supported version on every source, and every file must prove arm64
# native code before patching.

def _has_arm64_code(path):
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
    except zipfile.BadZipFile:
        return False
    if any("arm64" in n for n in names):
        return True
    if "base.apk" in names:
        import io
        with zipfile.ZipFile(path) as z:
            base = z.read("base.apk")
        with zipfile.ZipFile(io.BytesIO(base)) as bz:
            libs = [n for n in bz.namelist() if n.startswith("lib/")]
        return any("arm64" in n for n in libs)
    libs = [n for n in names if n.startswith("lib/")]
    return not libs or any("arm64" in n for n in libs)


def _download_verified(url, dest, headers=None):
    download(url, dest, headers=headers)
    if dest.stat().st_size < 100_000 or not zipfile.is_zipfile(dest):
        raise RuntimeError("downloaded file is not a valid APK")
    if not _has_arm64_code(dest):
        raise RuntimeError("downloaded file has no arm64 native code")
    return dest


def _anchors(page_html, base_url):
    """(url, visible text) for every anchor on the page."""
    out = []
    for m in re.finditer(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
                         page_html, re.I | re.S):
        text = re.sub(r"<[^>]+>", " ", m.group(2))
        text = re.sub(r"\s+", " ", html.unescape(text)).strip()
        out.append((urllib.parse.urljoin(base_url,
                                         html.unescape(m.group(1))), text))
    return out


def _file_link(page_html, patterns):
    for pat in patterns:
        m = re.search(pat, page_html, re.I)
        if m:
            return html.unescape(m.group(1))
    return None


def _apkpure_version_list(package):
    # curl via http_get, not urllib: the version list for big apps is
    # large and urllib dies with IncompleteRead on it.
    api = ("https://tapi.pureapk.com/v3/get_app_his_version"
           f"?package_name={package}&hl=en")
    data = http_json(api, headers={
        "Ual-Access-Businessid": "projecta",
        "Ual-Access-ProjectA": '{"device_info":{"os_ver":"34"}}',
    })
    return data.get("version_list") or []


def apkpure_latest_version(package):
    """Newest clean stock version APKPure lists for a package, or None.
    This is the experimental slots' version discovery: cheap JSON, no
    FlareSolverr, so the 30-minute check can use it too. Suffixed
    listings (e.g. "21.51.367-SECONDARY") are ignored; the actual APK
    still comes through download_stock pinned to this version, with
    APKMirror primary and the same arm64/package gates."""
    try:
        entries = _apkpure_version_list(package)
    except Exception as e:  # noqa: BLE001 - discovery is best-effort
        log(f"APKPure latest-version lookup failed for {package}: {e}")
        return None
    versions = [e.get("version_name") for e in entries
                if re.fullmatch(r"\d+(\.\d+)+", e.get("version_name") or "")]
    if not versions:
        return None
    return max(versions, key=version_key)


def apkpure_download(variant, version, dest):
    entries = _apkpure_version_list(variant["package"])
    if version:
        entries = [e for e in entries
                   if e.get("version_name") == version]
    if not entries:
        raise RuntimeError(f"APKPure has no download for {version}")
    # Prefer an arm64 variant when the listing names architectures.
    def arch_rank(e):
        blob = json.dumps(e).lower()
        return 0 if "arm64" in blob else 1
    entries.sort(key=arch_rank)
    last_err = None
    for e in entries[:4]:
        asset = e.get("asset") or {}
        url = asset.get("url")
        if not url:
            continue
        try:
            log(f"APKPure asset: {asset.get('type')} "
                f"version_code={e.get('version_code')}")
            _download_verified(url, dest, {"User-Agent": UA})
            return dest, version or e.get("version_name")
        except Exception as ex:  # noqa: BLE001 - next variant
            log(f"APKPure variant failed: {ex}")
            last_err = ex
    raise RuntimeError(f"APKPure download failed: {last_err}")



def _uptodown_eapi_url(app_id, file_id):
    """Resolve an Uptodown file id to its dw.uptodown.com URL via the
    public eAPI with anonymous HMAC auth (same flow as their app)."""
    import hashlib, hmac, secrets, time
    import urllib.parse
    ua = ("Dalvik/2.1.0 (Linux; U; Android 16; Pixel 8 Pro "
          "Build/BP4A.260205.001)")
    identifier = secrets.token_hex(8)
    ts = str(int(time.time()))
    sig = hmac.new(b"MDGMXUMdvHJBG/vjdFgmqX6LUdy7ecfwvYNd0gyfOCs=",
                   ts.encode(), hashlib.sha256).hexdigest()
    body = urllib.parse.urlencode({
        "identifier": identifier, "id_plataforma": "13", "lang": "en",
        "unixtime": ts, "hmac": sig}).encode()
    req = urllib.request.Request(
        "https://www.uptodown.app/eapi/auth/token"
        f"?identifier={identifier}", data=body, headers={
            "User-Agent": ua, "Identificador": "Uptodown_Android",
            "Identificador-Version": "739",
            "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=60) as r:
        token = json.loads(r.read())["token"]
    req = urllib.request.Request(
        f"https://www.uptodown.app/eapi/apps/{app_id}"
        f"/file/{file_id}/downloadUrl", headers={
            "User-Agent": ua, "Identificador": "Uptodown_Android",
            "Identificador-Version": "739",
            "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read())
    url = (data.get("data") or {}).get("downloadURL")
    if not url:
        raise RuntimeError("Uptodown eAPI returned no downloadURL")
    return url


def uptodown_download(variant, version, dest):
    slug = variant.get("uptodown_slug")
    if not slug:
        raise RuntimeError("no uptodown_slug configured")
    fs = FlareSolverr()
    try:
        base = f"https://{slug}.en.uptodown.com/android"
        versions_url = base + "/versions"
        page = fs.get(versions_url)
        # Version entries link to /android/download/<numeric id>; the
        # version number itself is in the entry's visible text. Several
        # entries can share a version (arch / min-SDK variants) - prefer
        # an xapk/arm64-looking one, the arm64 gate has the final say.
        entries = [(u, t) for u, t in _anchors(page, versions_url)
                   if "/android/download/" in u]
        # Current layout: version rows are divs, not anchors -
        # <div data-url=".../android" data-version-id="123"
        #      data-extra-url="download"> <span class="type xapk">
        #      <span class="version">5.20.98.0</span>
        for m in re.finditer(
                r'data-url="([^"]+)"\s+data-version-id="(\d+)"[^>]*>'
                r'\s*<span class="type[^"]*"[^>]*>([^<]*)</span>'
                r'\s*<span class="version">([^<]+)</span>', page):
            entries.append((f"{m.group(1)}/download/{m.group(2)}",
                            f"{m.group(3)} {m.group(4)}"))
        if version:
            matches = [(u, t) for u, t in entries
                       if version in t or version in u
                       or version.replace(".", "-") in u]
        else:
            matches = entries[:1]
        if not matches:
            raise RuntimeError(
                f"Uptodown has no download for {version} "
                f"(entries seen: {[t[:60] for _, t in entries[:6]]})")
        matches.sort(key=lambda e: (
            0 if "arm64" in e[1].lower() else
            1 if "xapk" in e[1].lower() else 2))
        last_err = None
        for wanted, text in matches[:4]:
            try:
                log(f"Uptodown download page: {wanted} ({text[:80]})")
                dl_page = fs.get(wanted)
                file_url = _file_link(dl_page, [
                    r'(https://dw\.uptodown\.com/dwn/[^"\'\s]+)',
                    r'href="(https://[^"]+\.(?:apk|xapk)(?:\?[^"]*)?)"',
                ])
                if not file_url:
                    # Button carries data-app-id/data-file-id; the file
                    # URL comes from Uptodown's eAPI (anonymous auth).
                    m = re.search(
                        r'id="detail-download-button"[^>]*'
                        r'data-app-id="(\d+)" data-file-id="(\d+)"',
                        dl_page)
                    if not m:
                        raise RuntimeError("no Uptodown file link found")
                    file_url = _uptodown_eapi_url(m.group(1), m.group(2))
                headers = {"User-Agent": fs.ua, "Referer": wanted}
                if fs.cookies:
                    headers["Cookie"] = fs.cookie_header()
                _download_verified(file_url, dest, headers)
                return dest, version
            except Exception as e:  # noqa: BLE001 - next variant entry
                log(f"Uptodown entry failed: {e}")
                last_err = e
        raise RuntimeError(f"Uptodown download failed: {last_err}")
    finally:
        fs.close()


def download_stock(variant, version, dest):
    forced = os.environ.get("MADOWN_FORCE_SOURCE", "").lower()
    sources = [
        ("apkmirror", lambda: apkmirror_download(
            variant["apkmirror_slug"], version, dest)),
        ("apkpure", lambda: apkpure_download(variant, version, dest)),
        ("uptodown", lambda: uptodown_download(variant, version, dest)),
    ]
    if forced:
        sources = [x for x in sources if x[0] == forced] or sources
    last_err = None
    for name, fn in sources:
        try:
            result = fn()
            log(f"stock source: {name}")
            return result
        except Exception as e:  # noqa: BLE001 - try next trusted source
            log(f"stock source {name} failed: {e}")
            last_err = e
    raise RuntimeError(f"all stock sources failed: {last_err}")


# ------------------------------------------------------------------ signing

def load_signing():
    props = {}
    path = ROOT / "signing" / "signing.properties"
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    props["_keystore_path"] = str(ROOT / "signing" / props["keystore"])
    return props


# ------------------------------------------------------------------ patching

def run_capture(cmd, env_extra=None, timeout=1800):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    shown = []
    hide_next = False
    for c in cmd:
        c = str(c)
        if hide_next:
            shown.append("***")
            hide_next = False
        else:
            shown.append(c)
            if "password" in c.lower():
                hide_next = True
    log("run:", " ".join(shown))
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, env=env)
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return proc.returncode, output


def parse_morphe_output(output):
    applied, failed = [], []
    for line in output.splitlines():
        m = re.search(r"Applied:\s*(.+?)\s*$", line)
        if m and m.group(1) not in applied:
            applied.append(m.group(1))
        m = re.search(r"(?:Failed to apply|Failed):\s*(.+?)(?::\s|$)", line)
        if m and m.group(1) not in failed:
            failed.append(m.group(1).strip())
    return applied, failed


def parse_reseam_output(output, patches):
    """Map patch ids/names mentioned as applied/failed in CLI output to plain
    names via bundle metadata. Returns (applied_names, failed_names)."""
    by_id = {p["id"]: p["name"] for p in patches if p["id"]}
    applied, failed = [], []
    for line in output.splitlines():
        low = line.lower()
        is_fail = any(w in low for w in ("fail", "error", "skipped", "left out"))
        is_apply = any(w in low for w in ("applied", "applying", "patched", "ok"))
        if not (is_fail or is_apply):
            continue
        for pid, name in by_id.items():
            if pid in line or (name and name in line):
                target = failed if is_fail else applied
                if name and name not in target:
                    target.append(name)
    applied = [a for a in applied if a not in failed]
    return applied, failed


def patch_morphe(variant, mode, bundle_path, stock_apk, out_apk, signing):
    # enable_patches / morphe_options are the clone mechanism (Clone,
    # Clone app, NewX: Clone + package options). Standard mode omits
    # them and disables default-on rename/GmsCore patches instead, so
    # the built APK keeps the original package name. Experimental mode
    # is a clone build on a newer-than-supported stock version, so it
    # also passes --force (skip the CLI's version-compatibility check).
    cmd = ["java", "-jar", str(WORK / "tools" / "morphe.jar"), "patch",
           "-p", str(bundle_path)]
    if mode in ("clone", "experimental"):
        for name in variant.get("enable_patches", []):
            cmd += ["--enable", name]
        for opt in variant.get("morphe_options", []):
            cmd += ["-O" + opt]
        if mode == "experimental":
            cmd += ["--force"]
    else:
        for name in variant.get("standard_disable_patches", []):
            cmd += ["--disable", name]
    result_file = WORK / f"result-{variant['id']}-{mode}.json"
    cmd += ["--striplibs=arm64-v8a", "--continue-on-error",
            "--result-file", str(result_file),
            "--keystore", signing["_keystore_path"],
            "--keystore-password", signing["keystore_password"],
            "--keystore-entry-alias", signing["alias"],
            "--out", str(out_apk), str(stock_apk)]
    return run_capture(cmd)


def patch_reseam(cfg, variant, mode, bundles, stock_apk, out_apk, signing):
    """bundles: list of (provider_id, path). Identity-crisis is always added
    by the caller; failures are surfaced, never silently dropped."""
    cmd = [str(WORK / "tools" / "reseam"), "patch", str(stock_apk)]
    for provider_id, path in bundles:
        cmd += ["--bundle", str(path)]
        key = cfg["providers"][provider_id].get("trust_key")
        if key:
            cmd += ["--trust", key]
    if mode in ("clone", "experimental"):
        for name in variant.get("enable_patches", []):
            cmd += ["--enable", name]
        for opt in variant.get("reseam_options", []):
            cmd += ["--option", opt]
    else:
        # Clone Instagram is default-on; GmsCore support (YouTube,
        # YouTube Music, Photos, Pinterest) redirects Google services
        # to MicroG and renames the package. Both must be off for a
        # standard build that keeps the original package.
        for name in variant.get("standard_disable_patches", []):
            cmd += ["--disable", name]
    cmd += ["--abi", "arm64-v8a", "--leave-out-failed",
            "--keystore", signing["_keystore_path"],
            "--output", str(out_apk)]
    return run_capture(cmd, env_extra={
        "RESEAM_KEYSTORE_PASSWORD": signing["keystore_password"]})


def strip_non_arm64(apk, signing):
    """Reseam --abi does not always drop other ABIs from merged bundles.
    Rewrite the zip without non-arm64 lib dirs and re-sign."""
    with zipfile.ZipFile(apk) as z:
        names = z.namelist()
    bad = [n for n in names
           if re.match(r"lib/(?!arm64-v8a/)[^/]+/", n)]
    if not bad:
        return
    log(f"stripping {len(bad)} non-arm64 lib entries from {apk.name}")
    tmp = apk.with_suffix(".stripped.apk")
    with zipfile.ZipFile(apk) as zin, \
            zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            if item.filename in bad:
                continue
            if re.match(r"META-INF/.*\.(SF|RSA|DSA|EC)$", item.filename):
                continue
            zout.writestr(item, zin.read(item.filename))
    aapt2 = os.environ.get("AAPT2", "")
    apksigner = str(Path(aapt2).parent / "apksigner") if aapt2 else "apksigner"
    signed = apk.with_suffix(".signed.apk")
    rc, out = run_capture(
        [apksigner, "sign", "--ks", signing["_keystore_path"],
         "--ks-pass", "env:KS_PASS", "--ks-key-alias", signing["alias"],
         "--out", str(signed), str(tmp)],
        env_extra={"KS_PASS": signing["keystore_password"]}, timeout=600)
    if rc != 0 or not signed.exists():
        raise RuntimeError(f"apksigner re-sign failed rc={rc}: {out[-500:]}")
    signed.replace(apk)
    tmp.unlink(missing_ok=True)


# ------------------------------------------------------------------- verify

def verify_apk(apk, check_abis=True):
    abis = set()
    with zipfile.ZipFile(apk) as z:
        for name in z.namelist():
            m = re.match(r"lib/([^/]+)/", name)
            if m:
                abis.add(m.group(1))
    bad = abis - {"arm64-v8a"}
    if check_abis and bad:
        raise RuntimeError(f"non-arm64 native libs present: {sorted(bad)}")
    package, version_name = None, None
    aapt2 = os.environ.get("AAPT2")
    if aapt2 and Path(aapt2).exists():
        rc, out = run_capture([aapt2, "dump", "badging", str(apk)], timeout=120)
        m = re.search(r"package: name='([^']+)'.*versionName='([^']*)'", out)
        if m:
            package, version_name = m.group(1), m.group(2)
    if package is None:
        reseam = WORK / "tools" / "reseam"
        if reseam.exists():
            rc, out = run_capture([str(reseam), "info", str(apk)], timeout=120)
            m = re.search(r"package[:\s]+([\w.]+)", out, re.I)
            if m:
                package = m.group(1)
            m = re.search(r"version[:\s]+([\w.\-]+)", out, re.I)
            if m:
                version_name = m.group(1)
    return {"package": package, "version_name": version_name,
            "abis": sorted(abis), "size": apk.stat().st_size,
            "sha256": hashlib.sha256(apk.read_bytes()).hexdigest()}


def publish(apk):
    repo = os.environ.get("GITHUB_REPOSITORY", "madownbuilds/madownbuilds.github.io")
    rc, _ = run_capture(["gh", "release", "view", "all", "--repo", repo],
                        timeout=120)
    if rc != 0:
        rc, out = run_capture(
            ["gh", "release", "create", "all", "--repo", repo,
             "--title", "madownbuilds", "--notes",
             "Latest pre-patched builds. See the download site for details."],
            timeout=300)
        if rc != 0:
            raise RuntimeError(f"gh release create failed: {out[-500:]}")
    rc, out = run_capture(
        ["gh", "release", "upload", "all", str(apk), "--repo", repo,
         "--clobber"], timeout=900)
    if rc != 0:
        raise RuntimeError(f"gh release upload failed: {out[-500:]}")
    return f"https://github.com/{repo}/releases/download/all/{apk.name}"


def output_name(variant, channel, mode):
    # Clone names are unchanged from before (existing download URLs
    # keep working); standard builds get a -standard suffix and
    # experimental builds -experimental / -beta-experimental. The
    # disguised variant is standard-only and keeps its plain name.
    base = variant["output"][:-4]
    if mode == "experimental":
        base += "-beta-experimental" if channel == "beta" else "-experimental"
        return base + ".apk"
    if mode == "standard" and not variant.get("disguise"):
        base += "-standard"
    if channel == "beta":
        base += "-beta"
    return base + ".apk"


def prepare_stock(stock_apk):
    """APKMirror mostly ships split bundles (.apkm) now. Merge base +
    arm64 config + en/xxhdpi config + feature splits into one APK with
    APKEditor so both CLIs get a single-APK input."""
    with zipfile.ZipFile(stock_apk) as z:
        names = z.namelist()
    if "AndroidManifest.xml" in names:
        return stock_apk
    splits = [n for n in names if n.endswith(".apk")]
    if not splits:
        raise RuntimeError(f"downloaded file has no APKs inside: {names[:10]}")
    keep = []
    for n in splits:
        base = Path(n).name
        if base.startswith("split_i18n_") and "_en" not in base:
            continue  # non-English language splits only add weight
        if base.startswith("split_config."):
            # APKMirror .apkm naming
            if "arm64_v8a" in base or base in (
                    "split_config.en.apk", "split_config.xxhdpi.apk"):
                keep.append(n)
        elif base.startswith("config."):
            # APKPure/Uptodown .xapk naming: config.<qualifier>.apk.
            # Keep only arm64 + English + xxhdpi; merging another
            # arch's config split would fight the arm64 one.
            if base in ("config.arm64_v8a.apk", "config.en.apk",
                        "config.xxhdpi.apk"):
                keep.append(n)
        else:
            keep.append(n)  # base + feature splits
    if not any("arm64_v8a" in Path(n).name for n in keep):
        # Native code lives in base.apk for these apps; the trimmed
        # selection above is still correct, no need to merge everything.
        log(f"stock bundle has no arm64 split (splits: "
            f"{[Path(n).name for n in splits][:12]}); "
            f"merging trimmed selection")
    log(f"merging splits: {[Path(n).name for n in keep]}")
    split_dir = stock_apk.with_suffix(".splits")
    if split_dir.exists():
        shutil.rmtree(split_dir)
    split_dir.mkdir(parents=True)
    with zipfile.ZipFile(stock_apk) as z:
        for n in keep:
            (split_dir / Path(n).name).write_bytes(z.read(n))
    merged = stock_apk.with_suffix(".merged.apk")
    if merged.exists():
        merged.unlink()
    rc, out = run_capture(
        ["java", "-jar", str(WORK / "tools" / "apkeditor.jar"),
         "m", "-i", str(split_dir), "-o", str(merged), "-f"], timeout=900)
    if rc != 0 or not merged.exists():
        raise RuntimeError(f"APKEditor merge failed rc={rc}: {out[-800:]}")
    return merged


# --------------------------------------------------------------------- build

def build_variant(cfg, data, variant, slot, signing, bundle_cache):
    channel, mode = parse_slot(slot, variant)
    slot = f"{channel}_{mode}"
    vid = variant["id"]
    provider_id = variant["provider"]
    kind = cfg["providers"][provider_id]["kind"]
    entry = data["variants"].setdefault(vid, {
        "app": variant["app"], "provider": cfg["providers"][provider_id]["label"],
        "channels": {}})
    entry["app"] = variant["app"]
    entry["provider"] = cfg["providers"][provider_id]["label"]
    if variant.get("disguise"):
        for key in ("package", "expected_package", "apkmirror_slug",
                    "apkpure_slug", "uptodown_slug"):
            if variant.get(key):
                REDACT.append(variant[key])
                # Slug segments alone (e.g. the app-name part used in
                # APKMirror search queries) identify it just as well.
                REDACT.extend(p for p in re.split(r"[/\-]", variant[key])
                              if len(p) > 3)
    entry["original_package"] = None if variant.get("disguise") else variant["package"]
    entry["disguise"] = bool(variant.get("disguise"))
    entry["experimental"] = bool(variant.get("experimental")) \
        and not variant.get("disguise")
    prev = entry["channels"].get(slot, {})

    def fail(msg):
        entry["channels"][slot] = {**prev, "status": "failed",
                                      "error": redact(msg)[:500],
                                      "attempted_at": datetime.now(timezone.utc)
                                      .strftime("%Y-%m-%dT%H:%M:%SZ")}
        save_data(data)
        raise RuntimeError(msg)

    try:
        cache_key = (provider_id, channel)
        if cache_key not in bundle_cache:
            resolved = resolve_provider(cfg, provider_id, channel)
            if resolved is None:
                entry["channels"][slot] = {**prev, "status": "unavailable"}
                save_data(data)
                log(f"{vid} [{slot}]: no {channel} bundle available, skipping")
                return "unavailable"
            bundle_path = WORK / "bundles" / f"{provider_id}-{channel}.bundle"
            download(resolved["bundle_url"], bundle_path)
            patches = fetch_metadata(cfg, provider_id, resolved, bundle_path)
            bundle_cache[cache_key] = (resolved, bundle_path, patches)
        resolved, bundle_path, patches = bundle_cache[cache_key]
        log(f"{vid} [{slot}]: bundle {provider_id} {resolved['version']}")

        supported_version = supported_stock_version(patches, variant["package"])
        stock_version = supported_version
        discovered_latest = None
        if mode == "experimental":
            # Newest available stock, clone package, capped at the
            # newest version the bundle declares experimental targets
            # for. When that is not newer than what the bundle
            # officially supports (or cannot be determined), there is
            # nothing experimental to offer: mark unavailable, never
            # failed, and record what was checked so the 30-minute
            # check does not re-dispatch until a newer stock or
            # bundle appears.
            latest_stock = apkpure_latest_version(variant["package"])
            discovered_latest = latest_stock
            cap = experimental_stock_version(patches, variant["package"])
            target_stock = latest_stock
            if cap and latest_stock and \
                    version_key(cap) < version_key(latest_stock):
                target_stock = cap
            log(f"{vid} [{slot}]: latest stock {latest_stock}, "
                f"bundle experimental cap {cap}, "
                f"bundle supports {supported_version}, "
                f"building on {target_stock}")
            if target_stock is None or (supported_version and
                    version_key(target_stock) <= version_key(supported_version)):
                entry["channels"][slot] = {
                    **prev, "status": "unavailable",
                    "bundle_version": resolved["version"],
                    "checked_stock_version": latest_stock,
                    "supported_stock_version": supported_version}
                save_data(data)
                log(f"{vid} [{slot}]: no newer stock than supported, "
                    f"experimental suppressed")
                return "unavailable"
            prev_stock = prev.get("stock_version") or ""
            prev_clean = re.match(r"\d+(\.\d+)+", prev_stock)
            if prev.get("status") == "ok" and prev_clean and \
                    version_key(prev_clean.group(0)) > version_key(target_stock):
                # Already built successfully on a newer stock than
                # the current cap allows (e.g. stable bundle cap lags
                # beta). Never downgrade the experimental stock.
                target_stock = prev_clean.group(0)
                log(f"{vid} [{slot}]: keeping experimental stock "
                    f"{target_stock} from previous build")
            stock_version = target_stock
        stock_apk = WORK / "stock" / f"{vid}-{stock_version or 'latest'}.apk"
        if not stock_apk.exists():
            _, stock_version = download_stock(
                variant, stock_version, stock_apk)
        log(f"{vid} [{slot}]: stock {stock_version}")
        stock_apk = prepare_stock(stock_apk)

        out_apk = OUT / output_name(variant, channel, mode)
        out_apk.parent.mkdir(parents=True, exist_ok=True)
        if out_apk.exists():
            out_apk.unlink()
        stock_info = verify_apk(stock_apk, check_abis=False)
        original_package = stock_info["package"] or variant["package"]
        if not variant.get("disguise"):
            entry["original_package"] = original_package
        log(f"{vid} [{slot}]: original package {original_package}")
        generic = generic_patch_names(
            patches, variant["package"],
            variant.get("enable_patches", ()) if mode != "standard" else (),
            variant.get("standard_disable_patches", ())
            if mode == "standard" else ())
        if kind == "morphe":
            rc, output = patch_morphe(variant, mode, bundle_path, stock_apk,
                                      out_apk, signing)
            applied, failed = parse_morphe_output(output)
            for line in output.splitlines():
                if any(k in line for k in ("Clone", "clone", "Applied",
                                           "Failed", "Skipped", "skipped",
                                           "not compatible", "WARNING")):
                    log(f"{vid} [{slot}] cli: {line.strip()[:200]}")
            result_file = WORK / f"result-{vid}-{mode}.json"
            if result_file.exists():
                try:
                    result = json.loads(result_file.read_text())
                    log(f"{vid} [{slot}]: result applied="
                        f"{result.get('appliedPatches')}")
                    for key in ("failedPatches", "failed_patches", "failures"):
                        for item in result.get(key) or []:
                            log(f"{vid} [{slot}]: FAILED PATCH {item}")
                except Exception as exc:
                    log(f"{vid} [{slot}]: result-file unreadable {exc}")
            patches_mode = "applied" if applied else "generic"
            if not applied:
                applied = [n for n in generic if n not in failed]
        else:
            bundles = [(provider_id, bundle_path)]
            for extra in variant.get("extra_bundles", []):
                ekey = (extra, channel)
                if ekey not in bundle_cache:
                    eres = resolve_provider(cfg, extra, channel) or \
                        resolve_provider(cfg, extra, "stable")
                    epath = WORK / "bundles" / f"{extra}-{channel}.bundle"
                    download(eres["bundle_url"], epath)
                    bundle_cache[ekey] = (eres, epath,
                                          fetch_metadata(cfg, extra, eres, epath))
                bundles.append((extra, bundle_cache[ekey][1]))
            ikey = ("identity-crisis", "stable")
            if ikey not in bundle_cache:
                ires = resolve_provider(cfg, "identity-crisis", "stable")
                ipath = WORK / "bundles" / "identity-crisis.bundle"
                download(ires["bundle_url"], ipath)
                bundle_cache[ikey] = (ires, ipath, fetch_metadata(
                    cfg, "identity-crisis", ires, ipath))
            bundles.append(("identity-crisis", bundle_cache[ikey][1]))
            rc, output = patch_reseam(cfg, variant, mode, bundles, stock_apk,
                                      out_apk, signing)
            applied, failed = parse_reseam_output(output, patches)
            patches_mode = "applied" if applied else "generic"
            if not applied:
                applied = [n for n in generic if n not in failed]
        if mode == "standard":
            # Intentionally disabled rename/GmsCore patches can be
            # mentioned as skipped in CLI output; that is the design,
            # not a failure. Genuine dependents still surface.
            failed = [f for f in failed
                      if f not in variant.get("standard_disable_patches", ())]
        log(f"{vid} [{slot}]: patch rc={rc} applied={len(applied)} "
            f"failed={len(failed)} mode={patches_mode}")
        if rc != 0 or not out_apk.exists():
            tail = "\n".join(output.splitlines()[-25:])
            fail(f"patcher failed rc={rc}\n{tail}")

        strip_non_arm64(out_apk, signing)
        info = verify_apk(out_apk)
        is_clone = bool(info["package"]) and info["package"] != original_package
        log(f"{vid} [{slot}]: built package {info['package']} "
            f"({'clone' if is_clone else 'standard'})")
        if mode in ("clone", "experimental") and not is_clone:
            fail(f"{mode} build came out standard: built package "
                 f"{info['package']} matches original {original_package}; "
                 f"universal/clone patch did not take effect")
        if mode == "standard" and is_clone:
            fail(f"standard build came out clone: built package "
                 f"{info['package']} != original {original_package}; "
                 f"a rename patch is still applying")
        if mode in ("clone", "experimental") and \
                variant.get("expected_package") and \
                info["package"] and \
                info["package"] != variant["expected_package"]:
            log(f"WARNING {vid}: package {info['package']} != expected "
                f"{variant['expected_package']}")
        url = publish(out_apk)

        if variant.get("disguise"):
            shown_patches = GENERIC_PATCH_LINES[:max(1, min(
                len(GENERIC_PATCH_LINES), len(applied)))]
            shown_failed = []
        else:
            shown_patches, shown_failed = applied, failed
        entry["channels"][slot] = {
            "status": "ok",
            "channel": channel,
            "mode": mode,
            "bundle_version": resolved["version"],
            "stock_version": info["version_name"] or stock_version,
            "package": None if variant.get("disguise") else
                       (info["package"] or variant.get("expected_package")),
            "is_clone": is_clone,
            "filename": out_apk.name,
            "download_url": url,
            "size": info["size"],
            "sha256": info["sha256"],
            "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "patches": shown_patches,
            "patches_mode": patches_mode,
            "applied_count": len(applied),
            "failed_count": len(failed),
            "failed_patches": shown_failed,
        }
        if mode == "experimental":
            entry["channels"][slot]["supported_stock_version"] = \
                supported_version
            # Record the newest stock seen, not just the one built
            # on, so the check does not re-dispatch every cycle while
            # the bundle cap holds the build below the latest stock.
            entry["channels"][slot]["checked_stock_version"] = \
                discovered_latest or stock_version
        save_data(data)
        log(f"{vid} [{slot}]: published {out_apk.name}")
        return "ok"
    except Exception as e:  # noqa: BLE001
        entry["channels"][slot] = {**prev, "status": "failed",
                                      "error": str(e)[:500],
                                      "attempted_at": datetime.now(timezone.utc)
                                      .strftime("%Y-%m-%dT%H:%M:%SZ")}
        save_data(data)
        raise


def cmd_build(args):
    cfg = load_config()
    data = load_data()
    signing = load_signing()
    variants = {v["id"]: v for v in cfg["variants"]}
    targets = []
    if args.targets:
        for t in args.targets.split(","):
            t = t.strip()
            if t:
                vid, slot = t.rsplit(":", 1)
                targets.append((vid, slot))
    else:
        channels = list(CHANNELS) if args.channel == "both" else [args.channel]
        ids = list(variants) if args.app == "ALL" else [args.app]
        targets = [(vid, f"{ch}_{mode}") for vid in ids
                   for ch in channels for mode in modes_for(variants[vid])]
    WORK.mkdir(parents=True, exist_ok=True)
    bundle_cache = {}
    failures = []
    for vid, slot in targets:
        if vid not in variants:
            failures.append(f"{vid}:{slot} unknown variant")
            continue
        try:
            build_variant(cfg, data, variants[vid], slot, signing, bundle_cache)
        except Exception as e:  # noqa: BLE001 - continue other variants
            log(f"FAILED {vid} [{slot}]: {e}")
            failures.append(f"{vid}:{slot}")
    (WORK / "summary.json").write_text(json.dumps(
        {"targets": [f"{v}:{c}" for v, c in targets], "failures": failures}))
    if failures:
        log(f"build finished with failures: {failures}")
    else:
        log("build finished: all targets ok")
    return 0  # workflow fails the job after committing data.json


# --------------------------------------------------------------------- check

def cmd_check(args):
    cfg = load_config()
    data = load_data()
    changed = []
    provider_versions = {}
    latest_stock_cache = {}
    for variant in cfg["variants"]:
        for slot in slots_for(variant):
            channel, mode = parse_slot(slot, variant)
            key = (variant["provider"], channel)
            if key not in provider_versions:
                try:
                    resolved = resolve_provider(cfg, variant["provider"], channel)
                    provider_versions[key] = resolved["version"] if resolved else None
                except Exception as e:  # noqa: BLE001
                    log(f"check: cannot resolve {key}: {e}")
                    provider_versions[key] = "error"
            latest = provider_versions[key]
            if latest == "error":
                continue
            slot_entry = (data["variants"].get(variant["id"], {})
                          .get("channels", {}).get(slot, {}))
            recorded = slot_entry.get("bundle_version")
            if latest is None:
                # Beta suppressed (no prerelease newer than stable):
                # dispatch once so a stale beta slot is marked
                # unavailable instead of showing an old download.
                if slot_entry.get("status") in ("ok", "failed"):
                    changed.append(f"{variant['id']}:{slot}")
                    log(f"changed: {variant['id']} [{slot}] "
                        f"beta no longer available")
                continue
            if recorded != latest or slot_entry.get("status") == "failed":
                changed.append(f"{variant['id']}:{slot}")
                log(f"changed: {variant['id']} [{slot}] "
                    f"{recorded} -> {latest}")
            elif mode == "experimental":
                # Bundle unchanged, but a newer stock app version may
                # have appeared since the experimental build (or since
                # it was suppressed as not-newer-than-supported).
                package = variant["package"]
                if package not in latest_stock_cache:
                    latest_stock_cache[package] = \
                        apkpure_latest_version(package)
                latest_stock = latest_stock_cache[package]
                channels = (data["variants"].get(variant["id"], {})
                            .get("channels", {}))
                supported = (channels.get(f"{channel}_clone", {})
                             .get("stock_version")
                             or channels.get(f"{channel}_standard", {})
                             .get("stock_version")
                             or slot_entry.get("supported_stock_version"))
                built_stock = slot_entry.get("stock_version")
                if latest_stock and supported and \
                        version_key(latest_stock) > version_key(supported) and \
                        not (built_stock and slot_entry.get("status") == "ok"
                             and version_key(built_stock)
                             >= version_key(latest_stock)) and \
                        not (slot_entry.get("status") in ("ok", "unavailable")
                             and slot_entry.get("checked_stock_version")
                             == latest_stock):
                    changed.append(f"{variant['id']}:{slot}")
                    log(f"changed: {variant['id']} [{slot}] newer stock "
                        f"{latest_stock} (supported {supported})")
    if not changed:
        log("check: nothing changed")
        return 0
    log(f"check: {len(changed)} changed target(s)")
    if args.dispatch:
        repo = os.environ.get("GITHUB_REPOSITORY", "madownbuilds/madownbuilds.github.io")
        rc, out = run_capture(
            ["gh", "run", "list", "--repo", repo, "--workflow", "build.yml",
             "--limit", "10", "--json", "status",
             "-q", '[.[] | select(.status=="in_progress" or .status=="queued")] | length'],
            timeout=120)
        active = int(out.strip() or 0) if rc == 0 else 0
        if active:
            log("check: a build is already running/queued; "
                "next check will re-detect these changes")
            return 0
        rc, out = run_capture(
            ["gh", "workflow", "run", "build.yml", "--repo", repo,
             "-f", f"targets={','.join(changed)}",
             "-f", "app=ALL", "-f", "channel=both"], timeout=120)
        if rc != 0:
            log(f"check: dispatch failed: {out[-500:]}")
            return 1
        log("check: build dispatched")
    else:
        print(",".join(changed))
    return 0


def cmd_source_test(args):
    """Download one variant's stock APK from ONE named source and verify
    it (arm64, package, version). Publishes nothing, touches no site
    data - this is how a fallback source earns trust before the day
    APKMirror actually fails."""
    cfg = load_config()
    variant = next((v for v in cfg["variants"] if v["id"] == args.variant),
                   None)
    if variant is None:
        log(f"source-test: unknown variant {args.variant}")
        return 1
    if variant.get("disguise"):
        for key in ("package", "expected_package", "apkmirror_slug",
                    "apkpure_slug", "uptodown_slug"):
            if variant.get(key):
                REDACT.append(variant[key])
                REDACT.extend(p for p in re.split(r"[/\-]", variant[key])
                              if len(p) > 3)
    version = args.version or None
    if version == "latest":
        version = None  # exercise the unpinned path explicitly
    elif version is None:
        data = load_data()
        version = (data["variants"].get(args.variant, {})
                   .get("channels", {}).get("stable_clone", {})
                   .get("stock_version"))
    log(f"source-test: {args.variant} from {args.source}, "
        f"version {version or '(latest)'}")
    WORK.mkdir(parents=True, exist_ok=True)
    dest = WORK / "stock" / f"source-test-{args.variant}.apk"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    os.environ["MADOWN_FORCE_SOURCE"] = args.source
    try:
        download_stock(variant, version, dest)
        prepared = prepare_stock(dest)
        info = verify_apk(prepared, check_abis=False)
    except Exception as e:  # noqa: BLE001
        log(f"source-test FAILED: {e}")
        return 1
    log(f"source-test downloaded: package {info['package']}, "
        f"version {info['version_name']}, abis {info['abis']}, "
        f"size {info['size']}")
    if info["package"] and info["package"] != variant["package"]:
        log(f"source-test FAILED: package {info['package']} != "
            f"expected {variant['package']}")
        return 1
    if version and info["version_name"] and \
            not (info["version_name"] == version
                 or version.startswith(info["version_name"])
                 or info["version_name"].startswith(
                     re.sub(r"[^0-9.].*$", "", version))):
        log(f"source-test FAILED: version {info['version_name']} != "
            f"pinned {version}")
        return 1
    log("source-test PASSED")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--dispatch", action="store_true")
    b = sub.add_parser("build")
    b.add_argument("--targets", default="")
    b.add_argument("--app", default="ALL")
    b.add_argument("--channel", default="both",
                   choices=["stable", "beta", "both"])
    s = sub.add_parser("source-test")
    s.add_argument("--variant", required=True)
    s.add_argument("--source", required=True,
                   choices=["apkmirror", "apkpure", "uptodown"])
    s.add_argument("--version", default="")
    args = ap.parse_args()
    if args.cmd == "check":
        return cmd_check(args)
    if args.cmd == "source-test":
        return cmd_source_test(args)
    return cmd_build(args)


if __name__ == "__main__":
    sys.exit(main())
