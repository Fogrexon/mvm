# contrib

Helpers that are **not** part of the control plane itself. Nothing here is
imported by `mvm`; it is here so a procedure everybody needs has exactly one
implementation.

## `push2pod` — put a directory into a running pod (interim, until 0.8.1)

### Why this exists

mvm has no first-class file-copy command:

- `pct push` is host-side only, and mvm's REST API does not expose it.
- `POST /v1/instances/{name}/exec` carries the `command` argv and, since 0.8.0,
  an optional `stdin_b64` for that command's stdin. `Pve.run()` itself stays
  `text=True` (`input=input_text`); exec stdout/stderr stay text too, so there
  is still no byte-exact file transfer in either direction.
- `mvm cp` is the real answer. It is scheduled for **0.8.1** (`exec --stdin`
  ships first, in 0.8.0).

Until then the standard is **rsync over ssh**. This is deliberately a temporary
procedure: when `mvm cp` lands, `push2pod` and this section go away, and
anything built on them should call `mvm cp` instead.

### How it works

```
local tree ──rsync -a over ssh──▶ pod:$HOME/incoming/<name>
              ▲
              └─ public key installed through `mvm exec` (no host access)
                 md5 of every file compared on both ends afterwards
```

The helper needs `mvm`, `ssh` and `rsync` locally. The **guest** needs an
account that may log in by public key, a running `sshd`, and `rsync`; the mvm
base image (`local:vztmpl/mvm-base.tar.zst`) has all of them, with `fogrex` as
the only account `sshd` accepts (`AllowUsers fogrex`, `PermitRootLogin no`,
`PasswordAuthentication no`).

### Usage

```bash
./contrib/push2pod POD SRC [DEST]

  POD    running mvm instance
  SRC    local directory; its contents are copied, not the directory itself
  DEST   default ~/incoming/<basename SRC>, relative to the ssh account's home
```

Options: `-u/--user` (default `fogrex`), `-k/--key` (default
`$MVM_PUSH_KEY` or `~/.ssh/id_ed25519_push2pod`, created on first use),
`-i/--ip` (only when the address cannot be discovered), `--delete`,
`--no-verify`, `-n/--dry-run`.

First run creates the key, installs the public key in the guest through
`mvm exec` (idempotent), starts `sshd` if it is not running, copies, then
compares an md5 list of every file on both sides.

Doing it by hand is the same four steps; the script is the reference for the
exact `authorized_keys` / `systemctl start ssh` / `md5sum` sequence.

### Measured (2026-11-28, mvm-dev → mvm-dev-p0t, lightweight, same bridge)

| case | result |
| --- | --- |
| 100 files / 1,003,520 B, nested `sub/deep/` | `ok: 100 files, 1003520 bytes, md5 identical`, **1.77 s** |
| + names with a space and UTF-8 (`with space.bin`, `日本語ファイル.bin`) | `ok: 102 files, 1024000 bytes, md5 identical`, **1.91 s** |
| second run (key already installed) | same, idempotent |
| `-n/--dry-run` | `nothing written` |

One command, no host access, no sudo: the wrapper only used `mvm exec` and
`ssh`/`rsync` from the calling pod.

### Limits

- one direction only (local → pod) and directories only
- `DEST` must be writable by the ssh account; `/workspace` (a volume) is not,
  by default — pass `~/...` or fix ownership first
- `DEST` must not contain spaces (rsync's remote-path syntax), file names may
- not suitable for large trees until `mvm cp`: every run re-hashes both sides
