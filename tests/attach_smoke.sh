#!/bin/sh
# Smoke test for native-tool attach (mvm/attach.py) without a container:
# GuestFs runs against a temporary directory standing in for the guest root.
#
# Covers confinement (.., absolute symlinks, symlinked parents), versioned
# writes for several concurrent agents, edit/move/delete semantics, the spawn
# argv shape, the guest-socket identity rule and route classification.
#
#   ./tests/attach_smoke.sh
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import os
import sys
import tempfile

REPO = sys.argv[1]
sys.path.insert(0, REPO)

from mvm import attach, tokens  # noqa: E402
from mvm.attach import FsError, GuestFs  # noqa: E402

CHECKS = 0


def check(cond, what):
    global CHECKS
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    CHECKS += 1
    print(f"ok   {what}")


def fails(code, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except FsError as exc:
        return exc.code == code
    return False


outside = tempfile.mkdtemp(prefix="mvm-attach-outside-")
with open(os.path.join(outside, "secret"), "w") as handle:
    handle.write("host secret\n")
root = tempfile.mkdtemp(prefix="mvm-attach-root-")
os.makedirs(os.path.join(root, "etc"))
os.makedirs(os.path.join(root, "home/dev/proj"))
with open(os.path.join(root, "etc/passwd"), "w") as handle:
    handle.write("root:x:0:0:root:/root:/bin/bash\n"
                 "dev:x:1000:1000::/home/dev:/bin/bash\n")
with open(os.path.join(root, "etc/hostname"), "w") as handle:
    handle.write("guest\n")
# Escape attempts: an absolute symlink and a symlinked directory.
os.symlink(os.path.join(outside, "secret"), os.path.join(root, "home/dev/abs-link"))
os.symlink("/etc/hostname", os.path.join(root, "home/dev/host-link"))
os.symlink(outside, os.path.join(root, "home/dev/outdir"))

fs = GuestFs(0, root_dir=root)

# -- confinement --------------------------------------------------------------
check(fs.read_text("/../../../etc/hostname")["text"] == "guest\n",
      ".. cannot climb out of the guest root")
check(fs.read_text("/home/dev/host-link")["text"] == "guest\n",
      "an absolute symlink resolves inside the guest")
check(fails("FS_NOT_FOUND", fs.read_text, "/home/dev/abs-link"),
      "a symlink to a host path does not reach the host file")
check(fails("FS_NOT_FOUND", fs.write_text, "/home/dev/outdir/pwned", "x", None, mkdirs=False)
      or not os.path.exists(os.path.join(outside, "pwned")),
      "writing through a symlinked directory stays inside")
check(not os.path.exists(os.path.join(outside, "pwned")), "nothing was written on the host")
check(fails("FS_NOT_FOUND", fs.write_text, "/home/dev/outdir/inside", "ok"),
      "mkdirs refuses a directory symlink that dangles inside the guest (like mkdir -p)")
check(not os.path.exists(os.path.join(outside, "inside")), "and writes nothing on the host")
listing = fs.list_dir("/home/dev")["entries"]
abs_row = next(row for row in listing if row["name"] == "abs-link")
check(abs_row["type"] == "other" and "size" not in abs_row,
      "list does not stat a host file through a dangling-in-guest symlink")

# -- read / text rules ---------------------------------------------------------
with open(os.path.join(root, "home/dev/bin.dat"), "wb") as handle:
    handle.write(b"\x00\x01\x02")
check(fails("FS_NOT_TEXT", fs.read_text, "/home/dev/bin.dat"), "binary files are not text")
check(fs.read_bytes("/home/dev/bin.dat")["data"] == "AAEC", "readBytes returns base64")
small = GuestFs(0, root_dir=root, max_read_bytes=4)
check(fails("FS_TOO_LARGE", small.read_text, "/etc/hostname"), "reads are capped")
small.close()
check(fails("FS_NOT_REGULAR_FILE", fs.read_text, "/home/dev"), "a directory is not a file")
check(fs.stat("/nope") is None, "stat of a missing path is None")
check(fs.lstat("/home/dev/host-link")["type"] == "symlink", "lstat sees the link itself")
check(fs.normalise("proj/a.py", "/home/dev") == "/home/dev/proj/a.py",
      "relative paths resolve against cwd")
check(fails("FS_NOT_FOUND", fs.normalise, "a.py", None), "relative path needs a cwd")

# -- versioned writes (several agents, one container) --------------------------
path = "/home/dev/proj/main.py"
created = fs.write_text(path, "print(1)\n", {"kind": "createIfAbsent"})
check(created["operation"] == "create" and created["before"] is None, "create reports create")
check(fails("FS_ALREADY_EXISTS", fs.write_text, path, "x", {"kind": "createIfAbsent"}),
      "createIfAbsent refuses an existing file")
v1 = created["version"]
upd = fs.write_text(path, "print(2)\n", {"kind": "replaceIfVersion", "version": v1})
check(upd["operation"] == "update" and upd["before"] == "print(1)\n",
      "replaceIfVersion with the current version updates")
check(fails("FS_STALE_VERSION", fs.write_text, path, "print(3)\n",
            {"kind": "replaceIfVersion", "version": v1}),
      "a second agent holding the old version is refused")
check(fs.read_text(path)["text"] == "print(2)\n", "the refused write changed nothing")
os.chmod(os.path.join(root, "home/dev/proj/main.py"), 0o750)
fs.write_text(path, "print(4)\n")
check(oct(os.stat(os.path.join(root, "home/dev/proj/main.py")).st_mode & 0o777) == "0o750",
      "a rewrite keeps the file mode")
check(not [n for n in os.listdir(os.path.join(root, "home/dev/proj")) if n.endswith(".tmp")],
      "no temp files are left behind")
fs.write_text("/home/dev/host-link", "renamed\n")
check(os.path.islink(os.path.join(root, "home/dev/host-link"))
      and fs.read_text("/etc/hostname")["text"] == "renamed\n",
      "writing a symlink writes through it and keeps the link")
fs.write_text("/home/dev/new/deep/file.txt", "x")
check(os.path.isfile(os.path.join(root, "home/dev/new/deep/file.txt")), "write creates parents")

# -- edit -------------------------------------------------------------------
fs.write_text(path, "a = 1\nb = 1\n")
check(fails("FS_AMBIGUOUS_EDIT", fs.edit_text, path, "= 1", "= 2"), "ambiguous edit refused")
check(fails("FS_EDIT_NOT_FOUND", fs.edit_text, path, "zzz", "y"), "missing old_string refused")
out = fs.edit_text(path, "= 1", "= 2", replace_all=True)
check(out["after"] == "a = 2\nb = 2\n" and out["replacements"] == 2, "replaceAll edits all")
check(fails("FS_STALE_VERSION", fs.edit_text, path, "a = 2", "a = 3",
            expected_version="1:2:3"), "edit honours the expected version")
out = fs.edit_text(path, "a = 2", "a = 3", expected_version=out["version"])
check(out["before"] == "a = 2\nb = 2\n", "edit with the current version applies")

# -- move / delete -------------------------------------------------------------
fs.write_text("/home/dev/m1.txt", "one")
fs.write_text("/home/dev/m2.txt", "two")
check(fails("FS_ALREADY_EXISTS", fs.move, "/home/dev/m1.txt", "/home/dev/m2.txt"),
      "move does not overwrite by default")
check(fails("FS_SAME_TARGET", fs.move, "/home/dev/m1.txt", "/home/dev/m1.txt"),
      "move onto itself is refused")
moved = fs.move("/home/dev/m1.txt", "/home/dev/m2.txt", overwrite=True)
check(moved["sourceDeleted"] and moved["destination"]["before"] == "two"
      and fs.read_text("/home/dev/m2.txt")["text"] == "one", "move with overwrite")
gone = fs.delete("/home/dev/m2.txt")
check(gone["before"] == "one" and fs.stat("/home/dev/m2.txt") is None, "delete")
check(fails("FS_NOT_FOUND", fs.delete, "/home/dev/m2.txt"), "deleting twice is not found")

# -- binary write ----------------------------------------------------------------
out = fs.write_bytes("/usr/local/lib/mvm/bin/tool", b"\x7fELF\x00bin", mode=0o755)
st = os.stat(os.path.join(root, "usr/local/lib/mvm/bin/tool"))
check(out["operation"] == "create" and st.st_mode & 0o777 == 0o755,
      "writeBytes writes binary data with the requested mode")

# -- users ---------------------------------------------------------------------
check(fs.user()["name"] == "dev", "default user is the first regular user")
check(fs.user("root")["uid"] == 0, "a named user resolves from the guest passwd")
check(fs.user(None, "root")["name"] == "root", "api.agent_user overrides the default")
check(fails("FS_NOT_FOUND", fs.user, "nobody-here"), "unknown users are refused")
fs.close()

# -- spawn argv ----------------------------------------------------------------
argv = attach.build_spawn_argv(352, ["ls", "-la"], uid=1000, gid=1000,
                               env={"PATH": "/bin", "HOME": "/home/dev"}, cwd="/srv",
                               setsid="/usr/bin/setsid", pty=False)
check(argv[:3] == [attach.LXC_ATTACH, "-n", "352"] and "--clear-env" in argv,
      "spawn uses lxc-attach with a clean environment")
check(argv[argv.index("-u") + 1] == "1000" and "PATH=/bin" in argv, "uid and env are passed")
tail = argv[argv.index("--") + 1:]
check(tail[:2] == ["/usr/bin/setsid", "-w"] and tail[-3:] == ["/srv", "ls", "-la"],
      "the command runs in its own process group, cwd first")
pty_argv = attach.build_spawn_argv(352, ["bash"], uid=0, gid=0, env={}, cwd="/",
                                   setsid="/usr/bin/setsid", pty=True)
check(pty_argv[pty_argv.index("--") + 1] == "/bin/sh",
      "pty mode leaves the session to lxc-attach (no inner setsid)")

# -- routes and identity -----------------------------------------------------------
check(tokens.classify("POST", "/v1/instances/pod/fs", {"name": "pod"}) == ("exec", "pod"),
      "/fs needs exec on the instance")
check(tokens.classify("POST", "/v1/instances/pod/spawn", {"name": "pod"}) == ("exec", "pod"),
      "/spawn needs exec on the instance")
for method, route in (("POST", "/v1/instances/pod/guest-socket"),
                      ("DELETE", "/v1/instances/pod/guest-socket"),
                      ("GET", "/v1/guest-sockets")):
    try:
        tokens.classify(method, route, {"name": "pod"})
        refused = False
    except tokens.TokenError:
        refused = True
    check(refused, f"{method} {route} is operator-only")

from mvm import api as api_mod  # noqa: E402


class FakeDb:
    def __init__(self, rows):
        self.rows = rows

    def get_token_by_hash(self, digest):
        return self.rows.get(digest)

    def list_tokens(self, include_revoked=False):
        return list(self.rows.values())

    def get_instance(self, name):
        return {"name": name, "vmid": 1, "node": "n"}


tok_a, tok_b = "tok-a", "tok-b"
rows = {tokens.hash_token(tok_a): {"id": 1, "instance": "dsh", "actions": "exec",
                                   "exec_targets": "dsh-paper"},
        tokens.hash_token(tok_b): {"id": 2, "instance": "other", "actions": "exec",
                                   "exec_targets": "dsh-paper"}}
fake = api_mod.Api.__new__(api_mod.Api)
fake.cfg = {}
fake.token = "admin-secret"
fake.token_path = "/nonexistent"
fake.socket = {"operators": "", "groups": []}
db = FakeDb(rows)
params = {"name": "dsh-paper"}
route = "/v1/instances/dsh-paper/fs"
principal = fake.authenticate(db, method="POST", path=route, params=params, body={},
                              bearer=tok_a, guest="dsh")
check(principal.instance == "dsh", "a pod's own token works on its own socket")
for bearer, what in ((tok_b, "another pod's token"), ("admin-secret", "the admin token")):
    try:
        fake.authenticate(db, method="POST", path=route, params=params, body={},
                          bearer=bearer, guest="dsh")
        refused = False
    except tokens.TokenError as exc:
        refused = exc.code == "wrong_socket"
    check(refused, f"{what} is refused on a guest socket")
try:
    fake.authenticate(db, method="POST", path="/v1/instances/dsh-game/fs",
                      params={"name": "dsh-game"}, body={}, bearer=tok_a, guest="dsh")
    refused = False
except tokens.TokenError:
    refused = True
check(refused, "a bot token reaches only its exec_targets")

print(f"attach smoke: {CHECKS} checks passed")
PY
