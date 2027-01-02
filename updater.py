"""
BrightLink Echo — auto-update helpers.

All network errors are swallowed silently; updating is best-effort and
should never crash or block the main application.
"""

import json
import brand
import data_paths
import install_layout
import os
import re
import subprocess
import sys
import system_tools
import tempfile
import threading
import time
import urllib.request
from typing import Callable, Optional

_GITHUB_API = f"https://api.github.com/repos/{brand.GITHUB_REPO}/releases/latest"
# The update channel. Deliberately NOT the download people see: every
# installed copy, and the CRM's download button, look for this exact name.
_DOWNLOAD_FILENAME = brand.UPDATE_ASSET

_cached_release: Optional[dict] = None

# A release exe bundles Python + models glue; anything smaller than this is a
# GitHub error page or a truncated download, never a real build.
_MIN_EXE_BYTES = 5 * 1024 * 1024

_APPLY_LOCK = threading.Lock()
_apply_started = False

# One update run per process. The automatic updater, the Update Now button and
# the CRM's /update call each used to start their own run, and two runs shared
# one download file: the second deleted the first's VERIFIED download and began
# rewriting it, the first then installed (exiting the process mid-download),
# and the swap script copied a 21 MB prefix of a 130 MB exe over the install
# (v1.6.81 on Ryan's machine, 2026-09-21). A second caller now joins the run in
# flight; asking to install now only shortens that run's idle wait.
_RUN_LOCK = threading.Lock()
_run_active = False
_apply_now = threading.Event()

_DOWNLOAD_PREFIX = brand.FILE_SLUG + "-new"
_SETUP_PREFIX = brand.FILE_SLUG + "-setup-new"
# What v1.8.4 and older named the same downloads: still swept when stale.
_LEGACY_PREFIXES = (brand.UPDATE_ASSET[:-4] + "-new",
                    brand.LEGACY_SETUP_UPDATE_ASSET[:-4] + "-new")
_STALE_DOWNLOAD_SECS = 3600

# The installer is an Inno Setup exe, not a PyInstaller one: no archive marker
# to check, so its integrity rests on GitHub's SHA-256 (required, not optional,
# on this path) and our Authenticode signature.
_MIN_SETUP_BYTES = 1024 * 1024
_STAGE_TIMEOUT_SECS = 15 * 60
# The bridge falls back to the onefile swap after this many failed installer
# attempts on one version, so a machine that blocks installers still updates.
_MIGRATION_ATTEMPTS = 3


def _app_data_dir() -> str:
    """Per-user local data dir shared with app.py (data_paths.local_dir)."""
    d = data_paths.local_dir()
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def _last_version_path() -> str:
    return os.path.join(_app_data_dir(), "last-version.txt")


def read_last_run_version() -> str:
    """Version the app last ran as, or "" (fresh install / file missing)."""
    try:
        with open(_last_version_path(), "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def write_last_run_version(version: str) -> None:
    try:
        with open(_last_version_path(), "w", encoding="utf-8") as f:
            f.write(version)
    except Exception:
        pass


def _last_name_path() -> str:
    return os.path.join(_app_data_dir(), "last-product-name.txt")


def read_last_run_name() -> str:
    """Product name the app last ran under, or "" when nothing recorded it:
    a fresh install, or any version from before names were recorded."""
    try:
        with open(_last_name_path(), "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def write_last_run_name(name: str) -> None:
    try:
        with open(_last_name_path(), "w", encoding="utf-8") as f:
            f.write(name)
    except Exception:
        pass


def update_announcement(prev_version: str, prev_name: str,
                        version: str, name: str) -> Optional[dict]:
    """What to tell the user on the first launch after an update, or None.

    Returns {"title", "message", "toast", "toast_ms"}. A rename gets its own
    wording: an unfamiliar name appearing in the tray after a silent
    auto-update reads like something else got installed. It is ONE notice, not
    an update notice plus a rename notice racing for the same tray balloon.

    prev_name is "" for every version from before names were recorded, and
    all of those shipped as brand.UNRECORDED_PRODUCT_NAME.
    """
    if not prev_version or not is_newer(version, prev_version):
        return None
    before = prev_name or brand.UNRECORDED_PRODUCT_NAME
    # Case alone ("Brightlink" to "BrightLink") is a spelling fix, not news.
    if before.casefold() != name.casefold():
        return {
            "title": f"{before} is now {name}",
            "message": f"Updated to v{version}. Same app and settings, new name.",
            "toast": f"{before} is now {name} (v{version})",
            "toast_ms": 9000,
        }
    return {
        "title": name,
        "message": f"Updated to v{version} ✓",
        "toast": f"{name} updated to v{version} ✓",
        "toast_ms": 6000,
    }


def cached_release() -> Optional[dict]:
    """Return the last successful result from get_latest_release(), or None."""
    return _cached_release


def _version_tuple(v: str):
    """Tolerant parse: 'v1.6.0-beta' / '1.6.0rc1' -> (1, 6, 0). A non-numeric
    tag must not make is_newer fail closed and hide real updates."""
    parts = []
    for seg in v.lstrip("vV").split("."):
        digits = ""
        for ch in seg:
            if ch.isdigit():
                digits += ch
            else:
                break
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def is_newer(latest: str, current: str) -> bool:
    """Return True if *latest* is strictly newer than *current*."""
    try:
        return _version_tuple(latest) > _version_tuple(current)
    except Exception:
        return False


def get_latest_release() -> Optional[dict]:
    """
    Query GitHub Releases API and return {"version": str, "download_url": str},
    or None on any error. Result is cached in _cached_release.
    """
    global _cached_release
    try:
        req = urllib.request.Request(
            _GITHUB_API,
            headers={"User-Agent": brand.UPDATER_USER_AGENT},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())

        info = parse_release(data)
        if info:
            _cached_release = info
            return _cached_release
    except Exception:
        pass
    return None


def _asset(assets: list, name: str) -> dict:
    """{"url", "size", "sha256"} for the asset called exactly *name*, or {}."""
    a = next((a for a in assets if a.get("name") == name), None)
    if not a or not a.get("browser_download_url"):
        return {}
    digest = str(a.get("digest") or "")
    return {
        "url": a["browser_download_url"],
        # Exact asset size lets the download/verify path detect truncation
        # even when a proxy strips Content-Length.
        "size": int(a.get("size") or 0),
        # GitHub's own SHA-256 of the asset, when the API gives one: proves the
        # download is the file CI published, byte for byte.
        "sha256": digest[7:].lower() if digest.startswith("sha256:") else "",
    }


def parse_release(data: dict) -> Optional[dict]:
    """The fields the updater needs from one GitHub release, or None when it
    has no onefile asset (every release has one: pre-1.8 updaters need it).

    "download_url"/"size"/"sha256" describe UPDATE_ASSET, the onefile bridge,
    exactly as before v1.8.0. "setup" describes the installer and "rollout"
    the migration switch; each is {} when the release does not carry it."""
    tag = data.get("tag_name", "")
    try:
        install_layout.version_component(tag)
    except ValueError:
        print("[Updater] Release has an unsafe version tag; refusing it.")
        return None
    assets = data.get("assets", []) or []
    onefile = _asset(assets, _DOWNLOAD_FILENAME)
    if not (tag and onefile):
        return None
    return {
        "version": tag,
        "download_url": onefile["url"],
        "size": onefile["size"],
        "sha256": onefile["sha256"],
        "setup": _asset(assets, brand.SETUP_UPDATE_ASSET),
        "rollout": _asset(assets, brand.ROLLOUT_ASSET),
    }


def manual_download_url() -> str:
    """What a person downloads by hand when the in-app update cannot run: the
    latest installer, which installs into the right folder from any version.
    Never the onefile bridge, which only an updater should ever fetch."""
    return (f"https://github.com/{brand.GITHUB_REPO}/releases/latest/download/"
            f"{brand.DOWNLOAD_ASSET}")


def fetch_rollout(rollout: dict) -> Optional[dict]:
    """Download and parse the release's rollout file. None on any problem,
    which the gate reads as "do not migrate"."""
    if not rollout or not rollout.get("url"):
        return None
    try:
        import hashlib
        req = urllib.request.Request(rollout["url"],
                                     headers={"User-Agent": brand.UPDATER_USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read(64 * 1024 + 1)
        if len(body) > 64 * 1024:
            return None
        want = rollout.get("sha256") or ""
        if want and hashlib.sha256(body).hexdigest() != want:
            return None
        data = json.loads(body.decode("utf-8-sig"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def is_known_bad(version: str, root: str = "") -> bool:
    """True for the version activate.ps1 last rolled back because it died at
    start. It is skipped until a strictly newer release appears, instead of
    being downloaded, switched in and rolled back every six hours."""
    bad = install_layout.read_bad_version(root)
    return bool(bad) and bad == version.lstrip("vV")


def check_for_update(current_version: str, callback: Callable[[str, str], None]) -> None:
    """
    Check for a newer release in a background thread.
    Calls callback(version, download_url) on the calling thread if an update
    is found — the caller is responsible for routing this onto the UI thread.
    """
    import threading

    def _worker():
        info = get_latest_release()
        if info and is_newer(info["version"], current_version) \
                and not is_known_bad(info["version"]):
            callback(info["version"], info["download_url"])

    threading.Thread(target=_worker, daemon=True, name="update-check").start()


# ── Live progress (the Updates card's bar) ───────────────────────────────────
# One state for the one run per process: Update Now usually JOINS the run the
# automatic updater already started, so a per-caller callback would never
# fire for it. The UI polls update_progress() from the Tk thread.
# phase: "download" | "verify" | "prepare" | "ready" | "install" | ""
_PROGRESS_LOCK = threading.Lock()
_progress = {"phase": "", "version": "", "done": 0, "total": 0, "started": 0.0}
_rate_samples: list = []           # (monotonic seconds, bytes done)
_RATE_WINDOW_SECS = 3.0
_ETA_MIN_SECS = 1.0                # no "seconds left" before this much data...
_ETA_MIN_FRACTION = 0.02           # ...and this share of the file
_STAGE_POLL_SECS = 1.0


def _set_progress(phase: str, version: str = None, total: int = 0) -> None:
    with _PROGRESS_LOCK:
        _progress.update(phase=phase, done=0, total=max(0, int(total or 0)),
                         started=time.monotonic())
        if version is not None:
            _progress["version"] = version.lstrip("vV")
        _rate_samples.clear()


def _progress_bytes(done: int, total: int = 0) -> None:
    now = time.monotonic()
    with _PROGRESS_LOCK:
        _progress["done"] = int(done)
        if total:
            _progress["total"] = int(total)
        _rate_samples.append((now, int(done)))
        while _rate_samples and now - _rate_samples[0][0] > _RATE_WINDOW_SECS:
            _rate_samples.pop(0)


# The last run's failure, kept until the next run starts so the Updates card
# can say what went wrong instead of going blank (audit 2026-10-28: a blocked
# download or a killed helper left no trace on screen).
# stage: "release" | "download" | "verify" | "stage" | "check" | "handover"
_failure = {"stage": "", "version": "", "detail": "", "time": 0.0}


def _set_failure(stage: str, version: str = "", detail: str = "") -> None:
    with _PROGRESS_LOCK:
        _failure.update(stage=stage, version=(version or "").lstrip("vV"),
                        detail=str(detail)[:300], time=time.time())


def _clear_failure() -> None:
    with _PROGRESS_LOCK:
        _failure.update(stage="", version="", detail="", time=0.0)


def update_failure() -> dict:
    """Why the last update run stopped ({"stage": ""} when it did not)."""
    with _PROGRESS_LOCK:
        return dict(_failure)


def _fail(on_status, on_event, stage: str, version: str, event: str,
          detail: str) -> None:
    """Record a failed run: the failure first, so a UI that redraws on the
    cleared status already sees it."""
    _set_failure(stage, version, detail)
    on_status("")
    _set_progress("")
    _emit(on_event, event, False, str(detail)[:300])


def running_version(fallback: str) -> str:
    """The tag of the version the run is installing: it changes when a newer
    release replaces the one a caller asked for."""
    with _PROGRESS_LOCK:
        v = _progress["version"]
    return f"v{v}" if v else fallback


def update_progress() -> dict:
    """What the update in flight is doing, for display. "fraction" is None
    when the size is unknown, "seconds_left" is None until enough of the
    download has been timed to measure its speed (download phase only)."""
    with _PROGRESS_LOCK:
        p = dict(_progress)
        samples = list(_rate_samples)
    p["running"] = _run_active
    total, done = p["total"], p["done"]
    p["fraction"] = min(1.0, done / total) if total else None
    # Speed over the last window up to NOW, not up to the last chunk: a
    # stalled download then slows the estimate, and one with no bytes for a
    # whole window has no measured speed (and so no "seconds left").
    now = time.monotonic()
    samples = [s for s in samples if now - s[0] <= _RATE_WINDOW_SECS]
    rate = 0.0
    if len(samples) >= 2 and now > samples[0][0]:
        rate = (samples[-1][1] - samples[0][1]) / (now - samples[0][0])
    p["bytes_per_sec"] = rate
    p["seconds_left"] = None
    if (p["phase"] == "download" and total and rate > 0
            and now - p["started"] >= _ETA_MIN_SECS
            and done / total >= _ETA_MIN_FRACTION):
        p["seconds_left"] = max(0.0, (total - done) / rate)
    return p


def _layout_bytes(manifest: dict) -> int:
    """Bytes a whole installed layout holds, from its manifest."""
    try:
        return int(manifest["exe"].get("size") or 0) + sum(
            int(f.get("size") or 0) for f in manifest["files"])
    except Exception:
        return 0


def _tree_bytes(path: str) -> int:
    total = 0
    stack = [path]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _running_layout_bytes() -> int:
    """Size of the running version's installed layout: the closest known
    measure of what staging the next version writes. 0 when unknown (source
    run, or the onefile bridge, which has no manifest)."""
    exe = current_exe_path()
    if not exe:
        return 0
    name = install_layout.exe_contents_dir(exe)
    if not name:
        return 0
    return _layout_bytes(install_layout.load_manifest(os.path.join(
        os.path.dirname(exe), name, install_layout.MANIFEST_NAME)))


def _watch_staging(pending: str, total: int, stop: threading.Event) -> None:
    """Report how much of pending-<version>\\ the silent installer has written.
    Capped below 100%: *total* is the running version's size, an estimate of
    the new one's, so only stage_installer returning means done."""
    cap = int(total * 0.99)
    while not stop.wait(_STAGE_POLL_SECS):
        _progress_bytes(min(cap, _tree_bytes(pending)), total)


def download_update(
    url: str,
    dest_path: str,
    progress_cb: Callable[[int, int], None],
    expected_bytes: int = 0,
) -> None:
    """
    Download *url* to *dest_path*, calling progress_cb(bytes_done, total_bytes)
    after each chunk. Raises on network/IO errors.

    expected_bytes (the GitHub asset size) guards against truncation even when
    a proxy re-chunks the response and strips Content-Length — without it a
    mid-stream cut produces a partial file that still starts with 'MZ' and
    passes the size floor, and installing it bricks the app.
    """
    req = urllib.request.Request(url, headers={"User-Agent": brand.UPDATER_USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        with open(dest_path, "wb") as f:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                progress_cb(done, total)
    if total and done != total:
        raise IOError(f"Truncated download: got {done} of {total} bytes")
    if expected_bytes and done != expected_bytes:
        raise IOError(
            f"Truncated download: got {done}, release asset is {expected_bytes} bytes"
        )


# PyInstaller's onefile exe ends with its app archive, closed by this marker
# and the archive length. A file cut short anywhere after the PE header (which
# is all the version resource needs) has no marker, and its bootloader dies
# with "Could not load PyInstaller's embedded PKG archive". The marker sits
# 88 bytes from the end; a code signature appended later moves it back a few
# KB, so the tail is searched rather than read at a fixed offset.
_PYI_COOKIE = b"MEI\x0c\x0b\x0a\x0b\x0e"
_PYI_TAIL_SEARCH = 256 * 1024


def pyi_archive_intact(path: str) -> bool:
    """True when *path* is a whole PyInstaller onefile exe: its archive marker
    is present and the archive it describes fits inside the file."""
    import struct
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            start = max(0, size - _PYI_TAIL_SEARCH)
            f.seek(start)
            tail = f.read()
    except OSError:
        return False
    i = tail.rfind(_PYI_COOKIE)
    if i < 0 or len(tail) - i < 24:
        return False
    (pkg_len,) = struct.unpack("!I", tail[i + 8:i + 12])
    end_of_cookie = start + i + 88
    return 0 < pkg_len <= min(size, end_of_cookie)


def verify_exe(path: str, min_bytes: int = _MIN_EXE_BYTES,
               expected_bytes: int = 0) -> None:
    """Sanity-check a downloaded update before it is allowed to replace the
    installed exe. Raises IOError on anything suspicious — installing a
    corrupt/HTML-error-page 'exe' bricks the install until manual reinstall."""
    size = os.path.getsize(path)
    if size < min_bytes:
        raise IOError(f"Downloaded file too small ({size} bytes), not a release exe")
    if expected_bytes and size != expected_bytes:
        raise IOError(
            f"Downloaded file is {size} bytes but the release asset is "
            f"{expected_bytes} - truncated or tampered download"
        )
    with open(path, "rb") as f:
        if f.read(2) != b"MZ":
            raise IOError("Downloaded file is not a Windows executable (no MZ header)")
    if not pyi_archive_intact(path):
        raise IOError("Downloaded file is incomplete (no PyInstaller archive at the end)")


def file_sha256(path: str) -> str:
    """Lower-case hex SHA-256 of a file."""
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def authenticode_signer(path: str) -> tuple:
    """(status, subject, issuer) of *path*'s Authenticode signature, as
    Windows sees it. ("", "", "") when it cannot be read."""
    p = system_tools.ps_quote(path)
    ps = (f"$s = Get-AuthenticodeSignature -LiteralPath '{p}'; "
          "Write-Output ([string]$s.Status); "
          "Write-Output ([string]$s.SignerCertificate.Subject); "
          "Write-Output ([string]$s.SignerCertificate.Issuer)")
    try:
        r = subprocess.run([system_tools.powershell_exe(), "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=60,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        lines = [ln.strip() for ln in (r.stdout or "").strip().splitlines()]
        lines += [""] * (3 - len(lines))
        return (lines[0], lines[1], lines[2])
    except Exception as exc:
        print(f"[Updater] Could not read the signature of {path}: {exc}")
        return ("", "", "")


# Azure Artifact Signing issues our short-lived certificates from one of
# Microsoft's "ID Verified" code-signing CAs (seen: "AOC CA 03"; the CA number
# and the EOC/AOC kind rotate). Pinning the issuer as well as the subject means
# a certificate someone else obtained with our company name, from any other CA,
# is still refused.
_SIGNER_ISSUER_RE = re.compile(
    r"^CN=Microsoft ID Verified CS [A-Z]{3} CA \d{2}, O=Microsoft Corporation, C=US$")


def check_signature(path: str, signer=authenticode_signer, what: str = "File") -> None:
    """Raises IOError unless *path* carries a Valid Authenticode signature by
    exactly brand.SIGNER_SUBJECT, issued by Microsoft's ID Verified CA."""
    sig = tuple(signer(path) or ())
    status = sig[0] if len(sig) > 0 else ""
    subject = sig[1] if len(sig) > 1 else ""
    issuer = sig[2] if len(sig) > 2 else ""
    if status != "Valid" or subject != brand.SIGNER_SUBJECT:
        raise IOError(f"{what} signature is {status or 'unreadable'} ({subject or 'no signer'})")
    if not _SIGNER_ISSUER_RE.match(issuer or ""):
        raise IOError(f"{what} is signed by our name but issued by "
                      f"'{issuer or 'an unreadable issuer'}', not Microsoft ID Verified")


def verify_installer(path: str, expected_bytes: int, sha256: str,
                     signer=authenticode_signer) -> None:
    """The installer may run only when it is byte for byte the file CI
    published (GitHub's SHA-256, REQUIRED here) and is signed by our
    certificate. Raises IOError otherwise."""
    size = os.path.getsize(path)
    if size < _MIN_SETUP_BYTES:
        raise IOError(f"Installer too small ({size} bytes)")
    if expected_bytes and size != expected_bytes:
        raise IOError(f"Installer is {size} bytes but the release asset is {expected_bytes}")
    with open(path, "rb") as f:
        if f.read(2) != b"MZ":
            raise IOError("Installer is not a Windows executable (no MZ header)")
    if not sha256:
        raise IOError("The release gives no SHA-256 for the installer: not running it")
    if file_sha256(path) != sha256.lower():
        raise IOError("Installer does not match the release checksum")
    check_signature(path, signer, "Installer")


def _launch_flags() -> int:
    """The swap script's launch contract: CREATE_NO_WINDOW and a new process
    group, NEVER DETACHED_PROCESS (see spawn_swap_script)."""
    return subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP


def stage_installer(setup: str, version: str, timeout: float = _STAGE_TIMEOUT_SECS,
                    root: str = "") -> str:
    """Run the verified installer in stage-only mode while the app keeps
    working: it writes pending-<version>\\ and nothing else. Returns that folder
    once its files match the version's manifest. Raises on any failure."""
    import pyi_runtime
    root = root or install_layout.install_dir()
    log = os.path.join(root, f"setup-{install_layout.version_component(version)}.log")
    # Always name the folder: an installer run with /STAGEONLY and no /DIR
    # takes it for a v1.8.0 to v1.8.4 updater and stages in the legacy folder.
    cmd = [setup, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/STAGEONLY",
           f"/DIR={root}", f"/LOG={log}"]
    proc = subprocess.Popen(cmd, creationflags=_launch_flags(),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env=pyi_runtime.clean_launch_env())
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise IOError("Installer did not finish staging in time")
    if code != 0:
        raise IOError(f"Installer exited with code {code} (log: {log})")
    return verify_pending(version, root)


def verify_pending(version: str, root: str = "", full_hash: bool = True) -> str:
    """pending-<version>\\ as the manifest describes it, or IOError."""
    root = root or install_layout.install_dir()
    pending = os.path.join(root, install_layout.pending_dir_name(version))
    manifest = install_layout.load_manifest(os.path.join(
        pending, install_layout.contents_dir_name(version), install_layout.MANIFEST_NAME))
    if not manifest or manifest.get("version") != version.lstrip("vV"):
        raise IOError(f"No manifest for {version} in {pending}")
    problems = install_layout.verify_tree(pending, manifest, full_hash=full_hash)
    if problems:
        raise IOError("Staged update is incomplete: " + "; ".join(problems[:5]))
    return pending


def spawn_activation(version: str, pid: int, root: str = "",
                     launch: bool = True) -> str:
    """Start the NEW version's activate.ps1 (copied out of the folder it will
    move) to switch versions once *pid* has exited. Returns the script path."""
    import shutil
    import pyi_runtime
    root = root or install_layout.install_dir()
    v = version.lstrip("vV")
    src = os.path.join(root, install_layout.pending_dir_name(v),
                       install_layout.contents_dir_name(v), "activate.ps1")
    script = os.path.join(root, f"activate-{v}.ps1")
    shutil.copyfile(src, script)
    cmd = [system_tools.powershell_exe(), "-NoProfile", "-ExecutionPolicy", "Bypass",
           "-File", script,
           "-InstallDir", root, "-Version", v, "-Mode", "Update",
           "-WaitPid", str(pid)]
    if launch:
        cmd.append("-Relaunch")
    std = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL, env=pyi_runtime.clean_launch_env())
    global _helper_proc
    try:
        _helper_proc = subprocess.Popen(cmd, creationflags=_launch_flags()
                                        | subprocess.CREATE_BREAKAWAY_FROM_JOB, **std)
    except OSError:
        _helper_proc = subprocess.Popen(cmd, creationflags=_launch_flags(), **std)
    return script


# How long the app waits for the helper it started (activate.ps1 or the swap
# script) to log its first line before exiting. A started powershell.exe
# proves nothing: antivirus can kill it the moment it starts (Avast did to the
# uninstaller's, 2026-10-12), and an app that exited anyway just vanished.
_HELPER_CONFIRM_SECONDS = 30.0
# After the helper confirms, how long the app waits for idle before exiting
# anyway: the wait for confirmation can outlast the idle check that preceded
# it, and activate.ps1 stops waiting for this process after 10 minutes.
_EXIT_IDLE_WAIT_SECONDS = 480.0
# The helper last started (the Popen), so one that never confirmed can be
# stopped: left alone it could start late and close the app mid-dictation.
_helper_proc = None


def _abandon_helper() -> bool:
    """Stop the helper that never confirmed. True when it is gone, so another
    attempt cannot race it."""
    proc = _helper_proc
    if proc is None:
        return True
    try:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)
        return proc.poll() is not None
    except Exception as e:
        print(f"[Updater] Could not stop the update helper: {e}")
        return False


def _unconfirmed(what: str, root: str = "") -> bool:
    """The helper did not start: stop it and allow another attempt (Update
    Now) when it is certainly gone. Always returns False for the caller."""
    global _apply_started
    gone = _abandon_helper()
    if gone:
        with _APPLY_LOCK:
            _apply_started = False
    msg = (f"{what} did not start within {_HELPER_CONFIRM_SECONDS:.0f}s; not exiting"
           + ("." if gone else " (it could not be stopped, so no retry until restart)."))
    print(f"[Updater] {msg}")
    if root:
        install_layout.log(msg, root)
    return False


def _exit_when_idle(is_idle: Optional[Callable[[], bool]]) -> None:
    deadline = time.monotonic() + _EXIT_IDLE_WAIT_SECONDS
    while is_idle is not None and time.monotonic() < deadline:
        try:
            if is_idle():
                break
        except Exception:
            break
        time.sleep(0.5)
    os._exit(0)


def _log_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def helper_confirmed(log_path: str, offset: int, marker: str,
                     wait: Optional[float] = None) -> bool:
    """True once *marker* appears in *log_path* after *offset* bytes (the
    log's size before the helper started, so an older attempt's line never
    counts)."""
    wanted = (marker.encode("ascii"), marker.encode("utf-16-le"))
    if wait is None:
        wait = _HELPER_CONFIRM_SECONDS
    deadline = time.monotonic() + wait
    while True:
        try:
            with open(log_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(offset if f.tell() >= offset else 0)
                data = f.read()
            if any(w in data for w in wanted):
                return True
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def apply_installed_update(version: str, root: str = "",
                           is_idle: Optional[Callable[[], bool]] = None) -> bool:
    """Hand over to activate.ps1 and exit, so nothing of ours holds the files
    it swaps. Guarded like apply_update: only the first caller acts.

    Exits only once activate.ps1 has logged that it is running, and then
    only when *is_idle* says so (a dictation may have started meanwhile).
    Returns False when it did not start (antivirus killed it, most likely):
    the helper is stopped so it cannot start late and close the app, and the
    app keeps running and may try again."""
    global _apply_started
    with _APPLY_LOCK:
        if _apply_started:
            return False
        _apply_started = True
    root = root or install_layout.install_dir()
    pid = os.getpid()
    log_path = os.path.join(root, install_layout.UPDATE_LOG)
    offset = _log_size(log_path)
    spawn_activation(version, pid, root)
    if not helper_confirmed(log_path, offset, f"Started. Mode=Update WaitPid={pid}"):
        return _unconfirmed(f"activate.ps1 for {version.lstrip('vV')}", root)
    _exit_when_idle(is_idle)
    return True


def _swap_log_path() -> str:
    return os.path.join(tempfile.gettempdir(), f"{brand.FILE_SLUG}_update.log")


def apply_update(new_exe: str, current_exe: str,
                 sha256: Optional[str] = None,
                 is_idle: Optional[Callable[[], bool]] = None) -> bool:
    """
    Launch a detached PowerShell script that waits for this process to exit,
    installs the new exe over the current one (with retries for AV file locks),
    relaunches, then self-deletes. Exits the current process immediately via
    os._exit.

    *sha256* is the hash of the file as VERIFIED. The script installs only a
    file that still has it, and only through a staged copy that has it too, so
    a download changed or cut short after verification can never replace the
    install. Hashed here when the caller has none.

    Idempotent per process: the manual "Update Now" button and the automatic
    updater can both reach this — only the first caller wins, the rest no-op
    (two swap scripts racing over the same exe corrupts the install).

    Exits only once the script has logged that it is running; returns False
    (and keeps running) when it did not, as apply_installed_update does.
    """
    global _apply_started
    with _APPLY_LOCK:
        if _apply_started:
            return False
        _apply_started = True
    if not sha256:
        sha256 = file_sha256(new_exe)
    pid = os.getpid()
    log_path = _swap_log_path()
    offset = _log_size(log_path)
    spawn_swap_script(new_exe, current_exe, pid, sha256=sha256, log_file=log_path)
    if not helper_confirmed(log_path, offset, f"Update started. PID={pid}"):
        return _unconfirmed("The swap script")
    # os._exit guarantees the process dies at once so the PS script unblocks
    _exit_when_idle(is_idle)
    return True


def spawn_swap_script(new_exe: str, current_exe: str, pid: int,
                      sha256: str = "", ps_file: Optional[str] = None,
                      log_file: Optional[str] = None,
                      launch: bool = True) -> str:
    """Write + launch the detached PowerShell swap script. Waits for *pid* to
    exit, then installs new_exe over current_exe and relaunches. Returns the log
    file path. Split from apply_update so it can be exercised against a dummy
    process in tests without killing the caller.

    The install is: check new_exe still hashes to *sha256* → copy it to a
    staging file beside current_exe → check the staged copy's hash → swap it in
    with File.Replace (one rename, the old exe kept as a backup) → check the
    installed hash, restoring the backup if it is wrong. A plain Copy-Item over
    the exe reported success for a truncated file; nothing here can."""
    # Escape single quotes in paths for PowerShell single-quoted strings
    new_ps  = system_tools.ps_quote(new_exe)
    cur_ps  = system_tools.ps_quote(current_exe)
    want = (sha256 or "").lower().replace("'", "")
    launch_flag = "$true" if launch else "$false"
    # Beside the exe, never %TEMP%: "-ExecutionPolicy Bypass -File" on a script
    # in %TEMP% is a behaviour rule Avast scores as malware (2026-10-12). The
    # folder is writable, since the script replaces the exe in it.
    ps_file = ps_file or os.path.join(os.path.dirname(os.path.abspath(current_exe)),
                                      f"{brand.FILE_SLUG}_update.ps1")
    log_file = system_tools.ps_quote(log_file or _swap_log_path())
    script = f"""
$NewExe = '{new_ps}'
$CurExe = '{cur_ps}'
$Want   = '{want}'
$Log    = '{log_file}'
$Stage  = "$CurExe.staging"
$Backup = "$CurExe.previous"
function Log($msg) {{ "[$(Get-Date -Format 'HH:mm:ss')] $msg" | Add-Content -Path $Log -Encoding UTF8 }}
# .NET, never Get-FileHash: a powershell.exe that inherits PowerShell 7's
# PSModulePath cannot load it (installer/activate.ps1 has the story).
function HashOf($p) {{
    try {{
        $s = [System.IO.File]::Open($p, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
        try {{
            $h = [System.Security.Cryptography.SHA256]::Create()
            try {{ ([System.BitConverter]::ToString($h.ComputeHash($s)) -replace '-', '').ToLower() }} finally {{ $h.Dispose() }}
        }} finally {{ $s.Dispose() }}
    }} catch {{ '' }}
}}
Log "Update started. PID={pid}"
Log "New: $NewExe"
Log "Cur: $CurExe"
Log "Want sha256: $Want"
# Wait for the old process to fully exit
while (Get-Process -Id {pid} -ErrorAction SilentlyContinue) {{
    Start-Sleep -Milliseconds 500
}}
Log "Old process exited."
# Kill any OTHER instances still holding the installed exe open. A double-launch
# leaves a second process whose loaded image locks $CurExe, so Copy-Item fails
# every retry and the update silently never replaces the exe. Match by full path
# first (precise), then by leaf name as a backstop.
try {{
    Get-Process -ErrorAction SilentlyContinue |
        Where-Object {{ $_.Path -eq $CurExe }} |
        Stop-Process -Force -ErrorAction SilentlyContinue
}} catch {{}}
try {{
    $leaf = [System.IO.Path]::GetFileNameWithoutExtension($CurExe)
    Get-Process -Name $leaf -ErrorAction SilentlyContinue |
        Stop-Process -Force -ErrorAction SilentlyContinue
}} catch {{}}
Start-Sleep -Milliseconds 800
Log "Cleared any sibling instances holding the exe."
# Remove Mark-of-the-Web so Defender releases its scan lock on the download
Unblock-File -Path $NewExe -ErrorAction SilentlyContinue
Log "Unblocked download. Brief settle before copy (retry loop handles any remaining scan lock)..."
Start-Sleep -Seconds 3
$ok = $false
# The download must still be the file that was verified. If anything changed
# it since (a second download reusing the path, AV remediation, a cut-off
# write), install nothing and relaunch the version already installed.
$newGood = ($Want -ne '') -and ((HashOf $NewExe) -eq $Want)
if (-not $newGood) {{
    Log "NOT installing: $NewExe no longer matches the verified download (sha256 $(HashOf $NewExe))."
}} else {{
    # Up to 30 attempts, 2 s apart (60 s) for AV / lingering file locks.
    for ($i = 0; $i -lt 30; $i++) {{
        try {{
            Copy-Item -Path $NewExe -Destination $Stage -Force -ErrorAction Stop
            if ((HashOf $Stage) -ne $Want) {{ throw "staged copy does not match the verified download" }}
            if (Test-Path -LiteralPath $CurExe) {{
                Remove-Item -LiteralPath $Backup -Force -ErrorAction SilentlyContinue
                [System.IO.File]::Replace($Stage, $CurExe, $Backup)
            }} else {{
                [System.IO.File]::Move($Stage, $CurExe)
            }}
            if ((HashOf $CurExe) -ne $Want) {{
                Log "Installed file does not match after the swap: restoring the previous exe."
                if (Test-Path -LiteralPath $Backup) {{ Copy-Item -Path $Backup -Destination $CurExe -Force -ErrorAction SilentlyContinue }}
                throw "installed hash mismatch"
            }}
            $ok = $true
            Log "Installed and verified on attempt $($i + 1)."
            break
        }} catch {{
            Log "Install attempt $($i + 1) failed: $_"
            Remove-Item -LiteralPath $Stage -Force -ErrorAction SilentlyContinue
            Start-Sleep -Seconds 2
        }}
    }}
}}
# Launch the installed exe when it was replaced; otherwise the verified download
# if it is intact (the install was merely locked); otherwise the old exe as-is.
$launch = if ($ok -or -not $newGood) {{ $CurExe }} else {{ $NewExe }}
Unblock-File -Path $launch -ErrorAction SilentlyContinue
Log "Launching: $launch (installed=$ok)"
if ({launch_flag}) {{ Start-Process -FilePath $launch }}
Remove-Item -Path $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue
if ($ok) {{
    Remove-Item -LiteralPath $NewExe -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $Backup -Force -ErrorAction SilentlyContinue
}}
Log "Done."
"""
    try:
        with open(ps_file, "w", encoding="utf-8") as f:
            f.write(script)
    except OSError as e:
        # An update that runs from %TEMP% still beats no update at all.
        print(f"[Updater] Could not write {ps_file} ({e}); using %TEMP% instead.")
        ps_file = os.path.join(tempfile.gettempdir(), f"{brand.FILE_SLUG}_update.ps1")
        with open(ps_file, "w", encoding="utf-8") as f:
            f.write(script)

    cmd = [
        system_tools.powershell_exe(),
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", ps_file,
    ]
    # NEVER combine DETACHED_PROCESS with CREATE_NO_WINDOW: they are conflicting
    # console modes and powershell.exe exits 0 without ever running -File. That
    # exact combination shipped in every build ≤1.6.3 — the app killed itself
    # via os._exit and the swap script silently never started, which is why
    # updates never applied. CREATE_NO_WINDOW alone gives the child its own
    # hidden console, and children outlive their parent by default on Windows.
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    # env: the script's Start-Process hands ITS environment to the new exe. Ours
    # carries this process's PyInstaller bootloader variables, and a new exe
    # that inherits them skips unpacking and runs on OUR old native libraries —
    # which is how v1.6.79 lost every dictation (see pyi_runtime). NEVER drop it.
    import pyi_runtime
    std = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL, env=pyi_runtime.clean_launch_env())
    global _helper_proc
    try:
        # Break out of any job object (Task Scheduler wraps the logon-task app
        # in one) so the swap script can't be reaped when the task's process
        # tree is torn down at os._exit.
        _helper_proc = subprocess.Popen(
            cmd, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **std
        )
    except OSError:
        _helper_proc = subprocess.Popen(cmd, creationflags=flags, **std)
    return log_file


def current_exe_path() -> Optional[str]:
    """Return the path to the running EXE, or None when running from source."""
    if getattr(sys, "frozen", False):
        return sys.executable
    return None


def _fresh_download_path(preferred: str) -> str:
    """Return a writable path for the update download.

    A stale or LOCKED leftover at the fixed path is the single most common way
    an install gets stranded on an old build: every download fails to (over)write
    it, so run_auto_update gives up and the manual button falls back to the
    browser — every time. Clear the leftover; if it can't be removed (AV hold or
    a zombie process keeping the handle), download to a fresh sibling name so the
    update still proceeds instead of failing forever.
    """
    try:
        if os.path.exists(preferred):
            os.remove(preferred)
        return preferred
    except OSError:
        pass
    base, ext = os.path.splitext(preferred)
    for i in range(1, 20):
        alt = f"{base}-{i}{ext}"
        try:
            if os.path.exists(alt):
                os.remove(alt)
            return alt
        except OSError:
            continue
    return preferred  # give up — download_update will surface the real error


def _emit(on_event, stage: str, ok, detail: str = "") -> None:
    """Best-effort telemetry hook — never let a logging failure affect updates."""
    if on_event is None:
        return
    try:
        on_event(stage, ok, detail)
    except Exception:
        pass


def _sweep_stale_downloads(keep: str = "") -> None:
    """Remove update downloads left by a run that never finished (a crash, a
    power cut). Only files over an hour old: a younger one may be another
    run's download, verified and waiting for the app to go idle."""
    d = _app_data_dir()
    try:
        names = os.listdir(d)
    except OSError:
        return
    now = time.time()
    for name in names:
        if not (name.startswith((_DOWNLOAD_PREFIX, _SETUP_PREFIX) + _LEGACY_PREFIXES)
                and name.lower().endswith(".exe")):
            continue
        path = os.path.join(d, name)
        if keep and os.path.normcase(path) == os.path.normcase(keep):
            continue
        try:
            if now - os.path.getmtime(path) > _STALE_DOWNLOAD_SECS:
                os.remove(path)
        except OSError:
            pass


class _NewerRelease(Exception):
    """A newer release came out while this one waited to be installed."""

    def __init__(self, info: dict):
        super().__init__(info["version"])
        self.version, self.url = info["version"], info["download_url"]


def _wait_to_install(version: str, is_idle: Callable[[], bool],
                     poll_interval: float, idle_samples: int) -> None:
    """Block until *version* may be installed: the person is away, or pressed
    Update Now. Then ask GitHub once more, because the wait can last hours: on
    2 Jan 2027 a laptop restarted into 1.8.71, 1.8.72 and 1.8.73 in turn, each
    of the first two already out of date. Raises _NewerRelease when a newer one
    is out. A failed check installs the verified copy already here."""
    while True:
        consecutive = 0
        while consecutive < idle_samples and not _apply_now.is_set():
            _apply_now.wait(poll_interval)
            consecutive = consecutive + 1 if is_idle() else 0
        info = get_latest_release()
        if (info and is_newer(info["version"], version)
                and not is_known_bad(info["version"])):
            raise _NewerRelease(info)
        # The check can take seconds: never restart someone who came back.
        if _apply_now.is_set() or is_idle():
            return


def run_auto_update(
    version: str,
    url: str,
    current_exe: str,
    is_idle: Callable[[], bool],
    on_status: Callable[[str], None] = lambda _msg: None,
    apply_fn: Callable[..., None] = None,
    poll_interval: float = 5.0,
    idle_samples: int = 6,
    on_event: Optional[Callable[[str, object, str], None]] = None,
    apply_now: bool = False,
    layout: Optional[str] = None,
    activate_fn: Optional[Callable[..., None]] = None,
    stage_fn: Optional[Callable[..., str]] = None,
    signer: Optional[Callable[[str], tuple]] = None,
) -> bool:
    """
    Fully automatic update: download → verify → wait for the app to be idle →
    apply (restart). Blocking — run in a daemon thread.

    ONE run per process. A second call while a run is in flight downloads
    nothing and returns True ("joined"): the run in flight installs the update.
    apply_now=True (the Update Now button, the CRM) makes that run install as
    soon as its download is verified instead of waiting for the idle window.

    Returns False when the download failed after every retry (or the verified
    file changed before install). On success apply_update exits the process,
    so a real run never returns True.

    is_idle() must be cheap and thread-safe; the update is only applied after
    *idle_samples* consecutive polls report idle, so a restart never lands in
    the middle of a dictation.

    apply_fn(new_exe, current_exe, sha256=...) is injectable for tests; the
    default (apply_update) exits the process and never returns.

    on_event(stage, ok, detail) is an optional fire-and-forget telemetry hook —
    called at "download_start" / "download_ok" / "download_fail" / "swap_started"
    so update outcomes can be tracked across the fleet.
    """
    global _run_active
    with _RUN_LOCK:
        if apply_now:
            _apply_now.set()
        if _run_active:
            return True
        _run_active = True
    _clear_failure()
    try:
        while True:
            # Named before the first event, so telemetry reports the version
            # really being installed after a switch to a newer one.
            _set_progress("download", version)
            try:
                route = update_route(version, layout, root=_app_data_dir())
                if route == "none":
                    _fail(on_status, on_event, "release", version, "download_fail",
                          "release has no installer")
                    return False
                if route == "installer":
                    ok = _run_installer_update(version, is_idle, on_status, poll_interval,
                                               idle_samples, on_event, activate_fn,
                                               stage_fn, signer)
                    if not ok and (layout or install_layout.running_layout()) == "onefile":
                        n = install_layout.record_migration_failure(version, root=_app_data_dir())
                        install_layout.log(f"Migration to {version} failed ({n}/{_MIGRATION_ATTEMPTS}).", _app_data_dir())
                    return ok
                return _run_auto_update_once(version, url, current_exe, is_idle,
                                             on_status, apply_fn, poll_interval,
                                             idle_samples, on_event, signer)
            except _NewerRelease as newer:
                install_layout.log(
                    f"Skipping {version.lstrip('vV')}: {newer.version.lstrip('vV')} "
                    "is out, installing that instead.", _app_data_dir())
                version, url = newer.version, newer.url
    finally:
        # A real install exits the process before this; reaching it means the
        # run is over, so the bar must not stay up.
        _set_progress("")
        with _RUN_LOCK:
            _run_active = False
            _apply_now.clear()


def update_route(version: str, layout: Optional[str] = None,
                 rollout_fetch: Callable[[dict], Optional[dict]] = None,
                 root: str = "") -> str:
    """How this process installs *version*:

    "installer"  the installed (onedir) layout always; the onefile bridge only
                 when the release's rollout file lets this machine migrate and
                 fewer than _MIGRATION_ATTEMPTS tries have failed
    "onefile"    the pre-1.8 swap of UPDATE_ASSET (onefile builds only)
    "none"       an installed copy facing a release without an installer: a
                 onefile exe over a onedir install would work, but it is a
                 mistake in the release and is not papered over
    """
    layout = layout or install_layout.running_layout()
    rel = cached_release() or {}
    if str(rel.get("version", "")).lstrip("vV") != version.lstrip("vV"):
        rel = {}
    setup = rel.get("setup") or {}
    usable = bool(setup.get("url") and setup.get("sha256"))
    if layout == "onedir":
        return "installer" if usable else "none"
    if not usable:
        return "onefile"
    if install_layout.migration_failures(version, root) >= _MIGRATION_ATTEMPTS:
        return "onefile"
    rollout = (rollout_fetch or fetch_rollout)(rel.get("rollout") or {})
    return "installer" if install_layout.rollout_allows(rollout) else "onefile"


def migration_due(current_version: str, layout: Optional[str] = None,
                  rollout_fetch: Callable[[dict], Optional[dict]] = None,
                  root: str = "") -> bool:
    """True when this onefile bridge should move to the installed layout now,
    although the latest release is its OWN version (a newer one takes the
    normal update path, which migrates by itself). Needs the release checked
    first (cached_release)."""
    layout = layout or install_layout.running_layout()
    if layout != "onefile":
        return False
    rel = cached_release() or {}
    if str(rel.get("version", "")).lstrip("vV") != current_version.lstrip("vV"):
        return False
    return update_route(current_version, layout, rollout_fetch,
                        root or _app_data_dir()) == "installer"


def _pending_exe_ok(version: str, root: str) -> bool:
    v = version.lstrip("vV")
    pending = os.path.join(root, install_layout.pending_dir_name(v))
    manifest = install_layout.load_manifest(os.path.join(
        pending, install_layout.contents_dir_name(v), install_layout.MANIFEST_NAME))
    try:
        exe = os.path.join(pending, brand.CANONICAL_EXE_NAME)
        return bool(manifest) and file_sha256(exe) == manifest["exe"]["sha256"]
    except Exception:
        return False


def _run_installer_update(version, is_idle, on_status, poll_interval, idle_samples,
                          on_event, activate_fn, stage_fn, signer) -> bool:
    """download the installer -> verify (size, SHA-256, signer) -> stage it
    while the app keeps working -> check every staged file -> wait for idle ->
    hand over to the new version's activate.ps1. Returns False on failure; on
    success the process exits."""
    root = _app_data_dir()
    v = version.lstrip("vV")
    setup = (cached_release() or {}).get("setup") or {}
    dest = _fresh_download_path(os.path.join(
        root, f"{_SETUP_PREFIX}-{os.getpid()}-{int(time.time())}.exe"))
    _sweep_stale_downloads(keep=dest)
    _emit(on_event, "download_start", None, f"v{v} installer")

    last_exc = None
    for attempt, backoff in enumerate((0, 20, 60), start=1):
        if backoff:
            time.sleep(backoff)
        try:
            on_status(f"Downloading update v{v}…")
            size = int(setup.get("size") or 0)
            _set_progress("download", v, size)
            download_update(setup["url"], dest,
                            lambda d, t: _progress_bytes(d, t or size),
                            expected_bytes=size)
            _set_progress("verify")
            verify_installer(dest, int(setup.get("size") or 0), setup.get("sha256", ""),
                             signer=signer or authenticode_signer)
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            print(f"[Updater] Installer download attempt {attempt} failed: {exc}")
    if last_exc is not None:
        _fail(on_status, on_event,
              "verify" if update_progress()["phase"] == "verify" else "download",
              v, "download_fail", f"installer: {last_exc}")
        install_layout.log(f"Installer for {v} refused: {last_exc}", root)
        try:
            os.remove(dest)
        except OSError:
            pass
        return False
    _emit(on_event, "download_ok", True, f"installer {os.path.getsize(dest)} bytes")

    on_status(f"Preparing update v{v}…")
    stage_total = _running_layout_bytes()
    _set_progress("prepare", total=stage_total)
    stop_watch = threading.Event()
    if stage_total:
        threading.Thread(target=_watch_staging, daemon=True, name="update-stage-progress",
                         args=(os.path.join(root, install_layout.pending_dir_name(v)),
                               stage_total, stop_watch)).start()
    try:
        (stage_fn or stage_installer)(dest, v, root=root)
    except Exception as exc:
        _fail(on_status, on_event, "stage", v, "stage_fail", str(exc))
        install_layout.log(f"Staging {v} failed: {exc}", root)
        return False
    finally:
        stop_watch.set()
        try:
            os.remove(dest)
        except OSError:
            pass
    _emit(on_event, "stage_ok", True, f"v{v}")
    install_layout.log(f"Staged {v}; waiting for idle.", root)

    _set_progress("ready")
    on_status("Update ready, installing when idle…")
    _wait_to_install(v, is_idle, poll_interval, idle_samples)

    # Staged files can be quarantined or deleted while we waited.
    try:
        verify_pending(v, root, full_hash=False)
        if not _pending_exe_ok(v, root):
            raise IOError("the staged exe changed before install")
    except Exception as exc:
        _fail(on_status, on_event, "check", v, "stage_fail", f"pre-install check: {exc}")
        install_layout.log(f"Not installing {v}: {exc}", root)
        return False

    _set_progress("install")
    on_status(f"Installing v{v} - restarting…")
    _emit(on_event, "swap_started", True, f"v{v} installer")
    install_layout.log(f"Handing over to activate.ps1 for {v}.", root)
    activate = activate_fn or (lambda ver, r: apply_installed_update(ver, r, is_idle=is_idle))
    if activate(v, root) is False:
        _fail(on_status, on_event, "handover", v, "swap_fail",
              "activate.ps1 did not start (antivirus?)")
    return False


def _run_auto_update_once(version, url, current_exe, is_idle, on_status,
                          apply_fn, poll_interval, idle_samples, on_event,
                          signer=None) -> bool:
    # A download file of this run's own: nothing else may write it between
    # verification and install. The shared fixed name is what let a second run
    # truncate a verified download.
    dest = _fresh_download_path(os.path.join(
        _app_data_dir(), f"{_DOWNLOAD_PREFIX}-{os.getpid()}-{int(time.time())}.exe"))
    _sweep_stale_downloads(keep=dest)
    _emit(on_event, "download_start", None, f"v{version.lstrip('v')}")

    # Exact asset size and GitHub's SHA-256 from the release check (the same
    # release): detect truncation even without a Content-Length header, and
    # prove the bytes are the ones CI published. Both the SHA-256 and our
    # Authenticode signature are REQUIRED, as on the installer path: without
    # them a swapped download would be installed and run.
    rel = cached_release() or {}
    expected = 0
    want_sha = ""
    if str(rel.get("version", "")).lstrip("vV") == version.lstrip("vV"):
        expected = int(rel.get("size") or 0)
        want_sha = str(rel.get("sha256") or "").lower()
    if not want_sha:
        msg = (f"release v{version.lstrip('vV')} gives no SHA-256 for "
               f"{_DOWNLOAD_FILENAME}: not downloading it")
        print(f"[Updater] Not updating: {msg}")
        install_layout.log(f"Onefile update refused: {msg}", _app_data_dir())
        _fail(on_status, on_event, "release", version, "download_fail", msg)
        return False

    # Download with retries — transient network errors must not strand the
    # user on an old build until the next 6-hour check.
    last_exc = None
    digest = ""
    for attempt, backoff in enumerate((0, 20, 60), start=1):
        if backoff:
            time.sleep(backoff)
        try:
            on_status(f"Downloading update v{version.lstrip('v')}…")
            _set_progress("download", version, expected)
            download_update(url, dest,
                            lambda d, t: _progress_bytes(d, t or expected),
                            expected_bytes=expected)
            _set_progress("verify")
            verify_exe(dest, expected_bytes=expected)
            digest = file_sha256(dest)
            if digest != want_sha:
                raise IOError(f"Download does not match the release checksum "
                              f"({digest[:12]}… vs {want_sha[:12]}…)")
            check_signature(dest, signer or authenticode_signer, "Update")
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            print(f"[Updater] Download attempt {attempt} failed: {exc}")
    if last_exc is not None:
        # The next 6-hour check (or Update Now) retries from scratch.
        _fail(on_status, on_event,
              "verify" if update_progress()["phase"] == "verify" else "download",
              version, "download_fail", str(last_exc))
        install_layout.log(f"Onefile update to {version.lstrip('vV')} refused: {last_exc}",
                           _app_data_dir())
        try:
            os.remove(dest)
        except OSError:
            pass
        return False

    _emit(on_event, "download_ok", True, f"{os.path.getsize(dest)} bytes")
    _set_progress("ready")
    on_status("Update downloaded, installing when idle…")
    try:
        _wait_to_install(version, is_idle, poll_interval, idle_samples)
    except _NewerRelease:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise

    # The file installed must be the file verified: check it again right
    # before handing it over (the swap script checks the hash a third time).
    try:
        verify_exe(dest, expected_bytes=expected)
        if file_sha256(dest) != digest:
            raise IOError("the verified download changed before install")
    except Exception as exc:
        print(f"[Updater] Not installing: {exc}")
        _fail(on_status, on_event, "check", version, "download_fail",
              f"pre-install check: {exc}")
        try:
            os.remove(dest)
        except OSError:
            pass
        return False

    _set_progress("install")
    on_status(f"Installing v{version.lstrip('v')} - restarting…")
    _emit(on_event, "swap_started", True, f"v{version.lstrip('v')}")
    apply = apply_fn or (lambda n, c, sha256: apply_update(n, c, sha256=sha256, is_idle=is_idle))
    if apply(dest, current_exe, sha256=digest) is False:
        _fail(on_status, on_event, "handover", version, "swap_fail",
              "swap script did not start (antivirus?)")
    return False
