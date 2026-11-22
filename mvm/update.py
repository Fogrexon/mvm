"""Update mvm from its GitHub releases.

The repository is the source of truth: a tag produces a release whose assets
are the wheel CI built plus ``SHA256SUMS``.  This module checks for a newer
release, verifies it, stages it and swaps it in, keeping the previous package
directory for a rollback.

Only the package directory (``/opt/mvm/mvm``) is replaced - ``deploy.sh``,
``docs/`` and the config stay where they are - so an update is the same code
that ``deploy.sh`` would have copied, without needing the checkout.

Nothing here talks to Proxmox: it fetches, verifies and installs.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
import zipfile
from typing import Any, Callable

REPO_DEFAULT = "Fogrexon/mvm"
TOKEN_ENV = "MVM_GITHUB_TOKEN"
TOKEN_FILE = "/etc/mvm/github.token"
PACKAGE_DIR = "/opt/mvm/mvm"
BACKUP_DIR = "/opt/mvm/mvm.prev"
STAGING_DIR = "/opt/mvm/mvm.stage"   # next to PACKAGE_DIR: same filesystem
DOWNLOAD_DIR = "/var/cache/mvm"
#: The systemd unit that restarts the API a moment after the swap.  Spawning it
#: as a transient timer keeps the restart out of the request we are answering.
RESTART_UNIT = "mvm-self-update"


class UpdateError(RuntimeError):
    """Checking, fetching or installing an update failed."""


# ---------------------------------------------------------------------------
# version helpers
# ---------------------------------------------------------------------------

def parse_version(text: str) -> tuple[int, ...]:
    digits = []
    for part in str(text).strip().lstrip("v").split("."):
        number = ""
        for char in part:
            if not char.isdigit():
                break
            number += char
        digits.append(int(number or 0))
    return tuple(digits) or (0,)


def is_newer(candidate: str, current: str) -> bool:
    return parse_version(candidate) > parse_version(current)


# ---------------------------------------------------------------------------
# GitHub access
# ---------------------------------------------------------------------------

def resolve_token(explicit: str | None = None) -> str:
    """Token for the (private) repository: argument, env, file, or `gh`."""
    if explicit:
        return explicit.strip()
    from_env = os.environ.get(TOKEN_ENV, "").strip()
    if from_env:
        return from_env
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as handle:
            stored = handle.read().strip()
        if stored:
            return stored
    except OSError:
        pass
    gh = shutil.which("gh")
    if gh:
        proc = subprocess.run([gh, "auth", "token"], capture_output=True,
                              text=True, timeout=20)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    raise UpdateError(
        "no GitHub token for the private repository: set MVM_GITHUB_TOKEN,"
        f" write one to {TOKEN_FILE} (root, 0600), or run `gh auth login`"
    )


def _api(url: str, token: str, *, accept: str = "application/vnd.github+json") -> Any:
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "mvm-update",
    })
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = response.read()
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"GitHub {exc.code} for {url}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise UpdateError(f"cannot reach GitHub: {exc.reason}") from exc
    return json.loads(payload.decode("utf-8"))


def fetch_release(*, repo: str = REPO_DEFAULT, token: str | None = None) -> dict[str, Any]:
    """The latest published release with a wheel and a checksum file."""
    token = resolve_token(token)
    meta = _api(f"https://api.github.com/repos/{repo}/releases/latest", token)
    assets = {str(asset.get("name")): str(asset.get("url"))
              for asset in meta.get("assets") or []}
    wheel = next((name for name in assets if name.endswith(".whl")), "")
    sums = next((name for name in assets if name.upper().startswith("SHA256")), "")
    if not wheel or not sums:
        raise UpdateError(
            f"release {meta.get('tag_name')} has no wheel/SHA256SUMS assets"
            " (a tag with the release workflow creates them)"
        )
    return {
        "repo": repo,
        "tag": str(meta.get("tag_name") or ""),
        "version": str(meta.get("tag_name") or "").lstrip("v"),
        "published_at": meta.get("published_at"),
        "wheel": wheel,
        "wheel_api": assets[wheel],
        "wheel_url": str(meta.get("assets") and ""),
        "sums": sums,
        "sums_api": assets[sums],
        "notes": (meta.get("body") or "").strip(),
        "token": token,
    }


def download(url: str, dest: str, *, token: str, accept: str = "application/octet-stream") -> str:
    """Stream one asset to ``dest`` (private repo: the API URL + a token)."""
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "User-Agent": "mvm-update",
    })
    try:
        with urllib.request.urlopen(request, timeout=120) as response, \
                open(dest, "wb") as handle:
            shutil.copyfileobj(response, handle)
    except urllib.error.HTTPError as exc:
        raise UpdateError(f"download failed ({exc.code}): {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise UpdateError(f"download failed: {exc.reason}") from exc
    return dest


# ---------------------------------------------------------------------------
# verification and staging
# ---------------------------------------------------------------------------

def sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_digest(sums_text: str, filename: str) -> str:
    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == filename:
            return parts[0].lower()
    raise UpdateError(f"{filename} is not listed in the checksum file")


def verify(path: str, sums_text: str) -> str:
    name = os.path.basename(path)
    expected = expected_digest(sums_text, name)
    actual = sha256_of(path)
    if actual != expected:
        raise UpdateError(
            f"checksum mismatch for {name}: expected {expected}, got {actual}"
        )
    return actual


def stage_wheel(wheel: str, staging: str) -> dict[str, Any]:
    """Unpack the wheel's ``mvm/`` package into ``staging`` (no pip needed)."""
    if os.path.exists(staging):
        shutil.rmtree(staging)
    os.makedirs(staging)
    with zipfile.ZipFile(wheel) as archive:
        members = [name for name in archive.namelist() if name.startswith("mvm/")]
        if not any(name.endswith("mvm/__init__.py") for name in members):
            raise UpdateError(f"{os.path.basename(wheel)} does not contain the mvm package")
        for name in members:
            archive.extract(name, staging)
    target = os.path.join(staging, "mvm")
    if not os.path.isfile(os.path.join(target, "__init__.py")):
        raise UpdateError("staged wheel has no mvm/__init__.py")
    version = ""
    with open(os.path.join(target, "__init__.py"), "r", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("__version__"):
                version = line.split("=", 1)[1].strip().strip("\"'")
    return {"staging": target, "version": version}


def swap(package_dir: str, staged: str, backup: str) -> dict[str, Any]:
    """Replace ``package_dir`` with ``staged``; the old tree moves to ``backup``."""
    if os.path.exists(backup):
        shutil.rmtree(backup)
    moved_old = False
    if os.path.exists(package_dir):
        os.replace(package_dir, backup)
        moved_old = True
    try:
        os.replace(staged, package_dir)
    except OSError as exc:
        if moved_old:                       # put the old tree back, unchanged
            os.replace(backup, package_dir)
        raise UpdateError(f"cannot install the new package: {exc}") from exc
    shutil.rmtree(os.path.dirname(staged), ignore_errors=True)
    return {"installed": package_dir, "backup": backup if moved_old else ""}


def schedule_restart(*, delay: str = "2", unit: str = RESTART_UNIT) -> bool:
    """Restart mvm-api shortly, from a unit that is not ours.

    The API answers the update request and then restarts itself: doing that
    inline would cut the response and could leave the swap half-verified.
    """
    systemd_run = shutil.which("systemd-run")
    if not systemd_run or os.geteuid() != 0:
        return False
    proc = subprocess.run(
        [systemd_run, "--quiet", "--collect", f"--unit={unit}",
         f"--on-active={delay}", "/bin/systemctl", "restart", "mvm-api"],
        capture_output=True, text=True, timeout=30,
    )
    return proc.returncode == 0


# ---------------------------------------------------------------------------
# plan / apply
# ---------------------------------------------------------------------------

def current_version() -> str:
    from . import __version__

    return __version__


def plan(*, repo: str = REPO_DEFAULT, token: str | None = None,
         version: str | None = None,
         fetch: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """What an update would do (never touches /opt/mvm)."""
    current = current_version()
    if version:
        # Pinned installs use the same release assets, chosen by tag.
        token = resolve_token(token)
        meta = _api(f"https://api.github.com/repos/{repo}/releases/tags/"
                    f"{version if version.startswith('v') else 'v' + version}", token)
        assets = {str(a.get("name")): str(a.get("url")) for a in meta.get("assets") or []}
        wheel = next((n for n in assets if n.endswith(".whl")), "")
        sums = next((n for n in assets if n.upper().startswith("SHA256")), "")
        if not wheel or not sums:
            raise UpdateError(f"release {version} has no wheel/SHA256SUMS")
        release = {"repo": repo, "tag": meta.get("tag_name"),
                   "version": str(meta.get("tag_name") or version).lstrip("v"),
                   "wheel": wheel, "wheel_api": assets[wheel],
                   "sums": sums, "sums_api": assets[sums],
                   "notes": (meta.get("body") or "").strip(), "token": token,
                   "published_at": meta.get("published_at")}
    else:
        release = (fetch or fetch_release)(repo=repo, token=token)
    return {
        "current": current,
        "latest": release["version"],
        "tag": release["tag"],
        "newer": is_newer(release["version"], current),
        "wheel": release["wheel"],
        "release": release,
        "notes": release.get("notes", ""),
    }


def apply(*, repo: str = REPO_DEFAULT, token: str | None = None,
          version: str | None = None, package_dir: str = PACKAGE_DIR,
          backup_dir: str = BACKUP_DIR, download_dir: str = DOWNLOAD_DIR,
          restart: bool = True,
          fetch: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Download, verify, stage and swap the package; optionally restart."""
    prepared = plan(repo=repo, token=token, version=version, fetch=fetch)
    release = prepared["release"]
    token = release["token"]
    os.makedirs(download_dir, mode=0o755, exist_ok=True)
    wheel_path = os.path.join(download_dir, release["wheel"])
    sums_path = wheel_path + ".sha256"
    download(release["sums_api"], sums_path, token=token)
    download(release["wheel_api"], wheel_path, token=token)
    with open(sums_path, "r", encoding="utf-8") as handle:
        sums_text = handle.read()
    digest = verify(wheel_path, sums_text)
    # Staging must live on the same filesystem as the package: os.replace
    # cannot cross devices.
    staging = os.path.join(os.path.dirname(package_dir.rstrip("/")) or "/",
                           "mvm.stage")
    staged = stage_wheel(wheel_path, staging)
    if staged["version"] != release["version"]:
        raise UpdateError(
            f"the wheel says {staged['version']}, the release says {release['version']}"
        )
    moved = swap(package_dir, staged["staging"], backup_dir)
    restarted = schedule_restart() if restart else False
    return {
        "current": prepared["current"],
        "installed": release["version"],
        "tag": release["tag"],
        "wheel": release["wheel"],
        "sha256": digest,
        "backup": moved["backup"],
        "restart_scheduled": restarted,
        "restart_required": not restarted,
    }


def rollback(*, package_dir: str = PACKAGE_DIR, backup_dir: str = BACKUP_DIR,
             restart: bool = True) -> dict[str, Any]:
    """Put the previous package back (``mvm update --rollback``)."""
    if not os.path.isdir(os.path.join(backup_dir, "mvm")) and \
            not os.path.isdir(backup_dir):
        raise UpdateError(f"no previous package at {backup_dir}")
    if not os.path.isfile(os.path.join(backup_dir, "__init__.py")):
        raise UpdateError(f"{backup_dir} is not a package directory")
    failed = package_dir + ".failed"
    if os.path.exists(failed):
        shutil.rmtree(failed)
    os.replace(package_dir, failed)
    try:
        os.replace(backup_dir, package_dir)
    except OSError as exc:
        os.replace(failed, package_dir)
        raise UpdateError(f"rollback failed: {exc}") from exc
    shutil.rmtree(failed, ignore_errors=True)
    restarted = schedule_restart() if restart else False
    return {"rolled_back": True, "installed": package_dir,
            "restart_scheduled": restarted}
