#!/bin/sh
# Smoke test for `mvm update`: release parsing, checksum verification, staging,
# swap and rollback.  A local directory stands in for the GitHub release, so no
# network, no token and no /opt/mvm are touched.
#
#   ./tests/update_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import hashlib
import os
import pathlib
import sys
import tempfile
import zipfile

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import update as U  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        print(f"FAIL: {what}")
        sys.exit(1)
    CHECKS += 1
    print(f"ok   {what}")


def make_wheel(directory, version):
    """A minimal wheel: a zip with mvm/__init__.py holding the version."""
    path = os.path.join(directory, f"mvm-{version}-py3-none-any.whl")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mvm/__init__.py",
                         f'"""wheel"""\n\n__version__ = "{version}"\n')
        archive.writestr("mvm/web/index.html", "<html></html>\n")
    return path


tmp = tempfile.mkdtemp(prefix="mvm-update-")
release_dir = os.path.join(tmp, "release")
os.makedirs(release_dir)
package_dir = os.path.join(tmp, "opt", "mvm")
os.makedirs(package_dir)
with open(os.path.join(package_dir, "__init__.py"), "w") as handle:
    handle.write('__version__ = "0.1.0"\n')
with open(os.path.join(package_dir, "old.py"), "w") as handle:
    handle.write("# the previous tree\n")

wheel = make_wheel(release_dir, "9.9.9")
digest = hashlib.sha256(open(wheel, "rb").read()).hexdigest()
sums = os.path.join(release_dir, "SHA256SUMS")
with open(sums, "w") as handle:
    handle.write(f"{digest}  {os.path.basename(wheel)}\n")
bad_sums = os.path.join(release_dir, "SHA256SUMS.bad")
with open(bad_sums, "w") as handle:
    handle.write("0" * 64 + f"  {os.path.basename(wheel)}\n")

# -- versions ----------------------------------------------------------------
check(U.is_newer("0.7.1", "0.7.0"), "a patch bump is newer")
check(U.is_newer("v1.0.0", "0.9.9"), "v-prefixed versions compare")
check(not U.is_newer("0.7.0", "0.7.0"), "the same version is not newer")
check(not U.is_newer("0.6.9", "0.7.0"), "an older release is not newer")
check(U.parse_version("v0.10.2") == (0, 10, 2), "versions parse numerically")

# -- release metadata (as GitHub would return it) ----------------------------
release = {
    "repo": U.REPO_DEFAULT,
    "tag": "v9.9.9",
    "version": "9.9.9",
    "published_at": "2026-01-01T00:00:00Z",
    "wheel": os.path.basename(wheel),
    "wheel_api": wheel,
    "sums": "SHA256SUMS",
    "sums_api": sums,
    "notes": "test release",
    "token": "unused",
}


def fake_fetch(*, repo=None, token=None):
    return dict(release)


prepared = U.plan(fetch=fake_fetch)
check(prepared["latest"] == "9.9.9", "the plan reports the release version")
check(prepared["newer"] is True, "and that it is newer than this package")
check(prepared["wheel"].endswith(".whl"), "with the wheel asset")

# -- checksum ----------------------------------------------------------------
with open(sums) as handle:
    sums_text = handle.read()
check(U.verify(wheel, sums_text) == digest, "a matching checksum passes")
try:
    U.verify(wheel, open(bad_sums).read())
    check(False, "a mismatching checksum is refused")
except U.UpdateError as exc:
    check("checksum mismatch" in str(exc), "a mismatching checksum is refused")
try:
    U.expected_digest(sums_text, "other.whl")
    check(False, "an unlisted asset is refused")
except U.UpdateError:
    check(True, "an unlisted asset is refused")

# -- staging -----------------------------------------------------------------
staged = U.stage_wheel(wheel, os.path.join(tmp, "stage"))
check(staged["version"] == "9.9.9", "the staged wheel reports its version")
check(os.path.isfile(os.path.join(staged["staging"], "__init__.py")),
      "the package is extracted")
check(os.path.isfile(os.path.join(staged["staging"], "web", "index.html")),
      "with the panel assets")

# -- swap + rollback ---------------------------------------------------------
moved = U.swap(package_dir, staged["staging"], os.path.join(tmp, "opt", "mvm.prev"))
check(os.path.isfile(os.path.join(package_dir, "web", "index.html")),
      "the new package is in place")
check(not os.path.exists(os.path.join(package_dir, "old.py")),
      "and the old files are gone")
check(os.path.isfile(os.path.join(moved["backup"], "old.py")),
      "the previous tree is kept for a rollback")

rolled = U.rollback(package_dir=package_dir, backup_dir=moved["backup"],
                    restart=False)
check(os.path.isfile(os.path.join(package_dir, "old.py")),
      "a rollback restores the previous package")
check(rolled["rolled_back"] is True, "and says so")

# -- the full apply path, with the download replaced by a file copy ----------
real_download = U.download


def local_download(url, dest, *, token, accept="application/octet-stream"):
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    with open(url, "rb") as src, open(dest, "wb") as dst:
        dst.write(src.read())
    return dest


U.download = local_download
try:
    result = U.apply(fetch=fake_fetch, package_dir=package_dir,
                     backup_dir=os.path.join(tmp, "opt", "mvm.prev"),
                     download_dir=os.path.join(tmp, "cache"), restart=False)
finally:
    U.download = real_download
check(result["installed"] == "9.9.9", "apply installs the release")
check(result["sha256"] == digest, "and reports the verified digest")
check(result["restart_required"] is True, "asking for a restart when it could not schedule one")
check(open(os.path.join(package_dir, "__init__.py")).read().count("9.9.9") == 1,
      "the installed package is the release build")

print(f"\nall {CHECKS} checks passed")
PY
