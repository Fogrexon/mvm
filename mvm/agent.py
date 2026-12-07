"""Agent access inside a guest: a scoped token plus the mvm CLI itself.

Every mvm-managed guest should be able to run ``mvm ls`` / ``mvm exec ...``
as the user it runs services as.  The CLI is only an API client, so the
scoped token in ``/etc/mvm/agent-token`` is what actually limits it.
"""
from __future__ import annotations

import os
import subprocess
from typing import Any, Sequence

from . import __version__
from . import tokens as tokens_mod
from .db import Database
from .pve import Pve, guest_exec_argv


CLI_WRAPPER = """#!/bin/sh
# mvm -- scoped control plane CLI for this instance (API mode).
exec env PYTHONPATH=/usr/local/lib/mvm MVM_CONFIG=/etc/mvm/config.yaml \\
    python3 -m mvm "$@"
"""

#: Written inside the guest so the control plane can tell - with one cheap
#: ``cat`` - whether the bundled CLI matches the host's version.
VERSION_PATH = "/usr/local/lib/mvm/VERSION"

CLI_CONFIG = """# Installed by mvm.
# This guest only talks to the control plane over the bridge; the scoped token
# below decides what it may do.
mode: api
api:
  host: {host}
  port: {port}
  socket: ''
token_file: {token_path}
"""

AGENT_ENV = """MVM_API_URL=http://{host}:{port}
MVM_INSTANCE={instance}
MVM_AGENT_TOKEN_FILE={token_path}
"""

# The user a guest runs its services as; the token must be readable by it.
# ``api.agent_user`` overrides this; when unset the guest's first regular user
# (UID 1000-65533) is used, falling back to root.
USER_QUERY = "getent passwd | awk -F: '$3>=1000 && $3<65534 {print $1; exit}'"


class AgentError(RuntimeError):
    """Provisioning agent access inside a guest failed."""


def guest_user(cfg: dict[str, Any], vmid: int) -> str:
    """Which user inside the guest should own the token: config, else detected."""
    configured = str((cfg.get("api") or {}).get("agent_user") or "").strip()
    if configured:
        return configured
    try:
        done = subprocess.run(guest_exec_argv(str(vmid), ["sh", "-c", USER_QUERY]),
                              capture_output=True, timeout=60, text=True)
    except (OSError, subprocess.SubprocessError):
        return "root"
    lines = [line.strip() for line in (done.stdout or "").splitlines() if line.strip()]
    if done.returncode == 0 and lines:
        return lines[0]
    return "root"


def _guest_ok(vmid: int, argv: Sequence[str]) -> bool:
    """Run a command in the guest without raising; True on exit status 0."""
    try:
        done = subprocess.run(guest_exec_argv(str(vmid), [*argv]),
                              capture_output=True, timeout=180)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _copy_into_guest(vmid: int, parent: str, name: str, dest: str) -> None:
    """Stream a host directory into the guest (no network, no shared mounts)."""
    tar = subprocess.Popen(["tar", "-C", parent, "-cf", "-", name],
                           stdout=subprocess.PIPE)
    untar = subprocess.Popen(
        guest_exec_argv(str(vmid), ["tar", "-C", dest,
         "--no-same-owner", "-xf", "-"]),
        stdin=tar.stdout)
    tar.stdout.close()
    untar_rc = untar.wait(timeout=180)
    tar_rc = tar.wait(timeout=180)
    if untar_rc != 0 or tar_rc != 0:
        raise AgentError(f"copying {parent}/{name} into the instance failed")


def _host_yaml_dir() -> str:
    """Where PyYAML lives on this host (the guest has the same Python)."""
    try:
        import yaml  # noqa: PLC0415 - optional dependency, probed at runtime
    except Exception:  # noqa: BLE001
        return ""
    return os.path.dirname(getattr(yaml, "__file__", "") or "")


def _api_endpoint(cfg: dict[str, Any]) -> tuple[str, int, str]:
    api_cfg = cfg.get("api") or {}
    host = str(api_cfg.get("agent_host") or "").strip()
    if not host:
        raise AgentError(
            "api.agent_host is not configured, so guests cannot reach the API"
        )
    port = int(api_cfg.get("port", 8787))
    token_path = str(api_cfg.get("agent_token_path") or "/etc/mvm/agent-token")
    return host, port, token_path


def _local_target(pve: Pve, db: Database, instance: str) -> int:
    row = db.get_instance(instance)
    if not row:
        raise AgentError(f"no such instance: {instance}")
    node = str(row.get("node") or pve.local_node)
    if not pve.is_local(node):
        raise AgentError(
            f"{instance} runs on {node}; its CLI can only be installed from"
            f" that node (pct works locally)"
        )
    return int(row["vmid"])


def install_cli(cfg: dict[str, Any], instance: str, *, db: Database | None = None,
                pve: Pve | None = None) -> dict[str, Any]:
    """Copy the mvm package + wrapper + config into a running guest."""
    host, port, token_path = _api_endpoint(cfg)
    owns_db = db is None
    if owns_db:
        db = Database.open(str(cfg["db_path"]))
    pve = pve or Pve()
    try:
        vmid = _local_target(pve, db, instance)
        if pve.status(str(db.get_instance(instance).get("node") or pve.local_node),
                      vmid) != "running":
            raise AgentError(f"instance {instance} is not running; start it first")
        pve.run(guest_exec_argv(str(vmid), ["mkdir", "-p",
                 "/usr/local/lib/mvm", "/etc/mvm"]), timeout=60)
        pkg_dir = os.path.dirname(os.path.abspath(__file__))
        parent, name = os.path.split(pkg_dir)
        _copy_into_guest(vmid, parent, name, "/usr/local/lib/mvm")
        owner = guest_user(cfg, vmid)
        pve.run(guest_exec_argv(str(vmid), ["sh", "-c",
                 f"id {owner} >/dev/null 2>&1 && chown {owner}:{owner}"
                 f" {token_path} || true"]), timeout=60)
        pve.run(guest_exec_argv(str(vmid), ["sh", "-c",
                 "cat > /etc/mvm/config.yaml"]), timeout=60,
                input_text=CLI_CONFIG.format(host=host, port=port, token_path=token_path))
        pve.run(guest_exec_argv(str(vmid), ["sh", "-c",
                 "cat > /usr/local/bin/mvm"]), timeout=60, input_text=CLI_WRAPPER)
        pve.run(guest_exec_argv(str(vmid), ["chmod", "755",
                 "/usr/local/bin/mvm"]), timeout=60)
        # `pct exec ... -- sh -c` runs with a minimal PATH that does not include
        # /usr/local/bin; /usr/bin is in every PATH, so link it there too.
        pve.run(guest_exec_argv(str(vmid), ["ln", "-sf",
                 "/usr/local/bin/mvm", "/usr/bin/mvm"]), timeout=60)
        pve.run(guest_exec_argv(str(vmid), ["sh", "-c",
                 f"cat > {VERSION_PATH}"]), timeout=60,
                input_text=__version__ + "\n")
        if not _guest_ok(vmid, ["python3", "-c", "import yaml"]):
            # Fresh guests ship stale apt lists, so prefer vendoring the host's
            # PyYAML (same Python minor) over a network install.
            yaml_dir = _host_yaml_dir()
            if yaml_dir:
                _copy_into_guest(vmid, os.path.dirname(yaml_dir),
                                 os.path.basename(yaml_dir), "/usr/local/lib/mvm")
        if not _guest_ok(vmid, ["python3", "-c", "import yaml"]):
            pve.run(guest_exec_argv(str(vmid), ["bash", "-lc",
                     "apt-get update -qq && apt-get install -y -q python3-yaml"]),
                    timeout=300)
        db.record_op("token.install-cli", instance, "ok",
                     f"api=http://{host}:{port} version={__version__}")
        return {"instance": instance, "cli": "/usr/local/bin/mvm",
                "config": "/etc/mvm/config.yaml", "api_url": f"http://{host}:{port}",
                "version": __version__}
    finally:
        if owns_db:
            db.close()


def write_credentials(cfg: dict[str, Any], instance: str, token: str, *,
                      db: Database, pve: Pve, vmid: int) -> dict[str, str]:
    """Write the token + env file into a guest (mode 600, owned by the user)."""
    host, port, token_path = _api_endpoint(cfg)
    env_path = str((cfg.get("api") or {}).get("agent_env_path") or "/etc/mvm/agent.env")
    pve.run(guest_exec_argv(str(vmid), ["mkdir", "-p", "/etc/mvm"]), timeout=60)
    pve.run(guest_exec_argv(str(vmid), ["sh", "-c",
             f"umask 077; cat > {token_path}"]), timeout=60, input_text=token + "\n")
    pve.run(guest_exec_argv(str(vmid), ["sh", "-c",
             f"cat > {env_path}"]), timeout=60,
            input_text=AGENT_ENV.format(host=host, port=port,
                                        instance=instance, token_path=token_path))
    owner = guest_user(cfg, vmid)
    pve.run(guest_exec_argv(str(vmid), ["sh", "-c",
             f"id {owner} >/dev/null 2>&1 && chown {owner}:{owner}"
             f" {token_path} || true"]), timeout=60)
    db.record_op("token.install", instance, "ok",
                 f"url=http://{host}:{port} path={token_path}")
    return {"token_path": token_path, "env_path": env_path,
            "api_url": f"http://{host}:{port}"}


def install_token(cfg: dict[str, Any], instance: str, token: str, *,
                  db: Database, pve: Pve) -> dict[str, Any]:
    """Write an issued token + API URL + the CLI into a running local guest.

    Used by ``mvm token issue --install`` (through the API, or directly as
    root when the API is down).
    """
    row = db.get_instance(instance)
    if not row:
        raise AgentError(f"no such instance: {instance}")
    node = str(row.get("node") or pve.local_node)
    vmid = int(row["vmid"])
    if not pve.is_local(node):
        raise AgentError(
            f"{instance} runs on {node}; its token can only be installed from"
            " that node"
        )
    if pve.status(node, vmid) != "running":
        raise AgentError(f"instance {instance} is not running; start it first")
    written = write_credentials(cfg, instance, token, db=db, pve=pve, vmid=vmid)
    cli = install_cli(cfg, instance, db=db, pve=pve)
    return {"instance": instance, **written, "cli": cli.get("cli")}


def guest_cli_state(cfg: dict[str, Any], instance: str, *,
                    db: Database, pve: Pve) -> tuple[str, bool]:
    """``(version, linked)`` for the CLI inside a guest, in one exec.

    ``linked`` says whether the wrapper is reachable from the minimal PATH that
    ``pct exec ... -- sh -c`` uses (``/usr/bin/mvm``), not just from a login
    shell.  One cheap call per guest keeps the reconcile timer affordable.
    """
    row = db.get_instance(instance)
    if not row:
        return "", False
    node = str(row.get("node") or pve.local_node)
    vmid = int(row["vmid"])
    if not pve.is_local(node) or pve.status(node, vmid) != "running":
        return "", False
    script = (f"cat {VERSION_PATH} 2>/dev/null; "
              "[ -x /usr/bin/mvm ] && echo LINKED")
    try:
        result = pve.run(guest_exec_argv(str(vmid), ["sh", "-c", script]),
                         timeout=30)
    except Exception:  # noqa: BLE001 - an unreadable guest is "unknown"
        return "", False
    lines = (result.stdout or "").split()
    version = ""
    linked = False
    for line in lines:
        if line == "LINKED":
            linked = True
        elif not version and line[:1].isdigit():
            version = line
    return version, linked


def guest_cli_version(cfg: dict[str, Any], instance: str, *,
                      db: Database, pve: Pve) -> str:
    """The CLI version installed in a guest ('' when it cannot be read)."""
    return guest_cli_state(cfg, instance, db=db, pve=pve)[0]


def ensure_cli(cfg: dict[str, Any], instance: str, *, db: Database,
               pve: Pve) -> dict[str, Any] | None:
    """Install the CLI when the guest has none or an older one.

    Called from ``reconcile --fix`` (the 5-minute timer) and by ``deploy.sh``,
    so a host upgrade reaches every running guest without anyone entering it.
    """
    current, linked = guest_cli_state(cfg, instance, db=db, pve=pve)
    if current == __version__ and linked:
        return None
    try:
        installed = install_cli(cfg, instance, db=db, pve=pve)
    except AgentError as exc:
        db.record_op("token.install-cli", instance, "failed", str(exc))
        return {"instance": instance, "error": str(exc), "was": current}
    installed["was"] = current or "none"
    return installed


def provision(cfg: dict[str, Any], db: Database, instance: str, *,
              pve: Pve | None = None) -> dict[str, Any] | None:
    """Make a running guest agent-ready: token (once) + CLI (always).

    Idempotent: an instance that already owns a token only gets the CLI
    refreshed, so repeated starts do not mint credentials.
    """
    api_cfg = cfg.get("api") or {}
    if not bool(api_cfg.get("auto_agent", True)):
        return None
    _host, _port, token_path = _api_endpoint(cfg)
    pve = pve or Pve()
    row = db.get_instance(instance)
    if not row:
        raise AgentError(f"no such instance: {instance}")
    node = str(row.get("node") or pve.local_node)
    vmid = int(row["vmid"])
    if pve.status(node, vmid) != "running":
        return None
    existing = [t for t in db.list_tokens() if str(t.get("instance")) == instance]
    if existing and not _guest_ok(vmid, ["test", "-s", token_path]):
        # A recreated instance reuses the name but not the old guest's files:
        # retire the stale rows instead of handing the CLI a dead token.
        for row_token in existing:
            db.revoke_token(int(row_token["id"]))
        existing = []
    result: dict[str, Any] = {"token_issued": False}
    if not existing:
        # mvm is (re)creating this pod's token.  Any earlier token of the same
        # name - a recreated guest's, or one the operator revoked - is cut off
        # from the family, so the new token is not admin of the old children.
        detached = db.detach_tokens(instance)
        if detached:
            db.record_op("token.detach", instance, "ok",
                         "token_ids=" + ",".join(str(i) for i in detached))
        grant, creator_id = _creator_grant(cfg, db, row)
        token_row, plaintext = tokens_mod.issue(
            db, instance=instance,
            actions=grant.get("actions"),
            ttl=grant.get("ttl"),
            targets=None,
            spawn_profiles=grant.get("spawn_profiles") or None,
            spawn_gpu=bool(grant.get("spawn_gpu")),
            spawn_volumes=grant.get("spawn_volumes") or None,
            spawn_templates=grant.get("spawn_templates") or None,
            max_children=int(grant.get("max_children") or 0),
            note=("auto-provisioned with the instance" if not creator_id else
                  f"auto-provisioned with the instance (delegated from token"
                  f" #{creator_id}, rights clamped)"),
            parent_token=creator_id,
        )
        result.update(write_credentials(cfg, instance, plaintext, db=db, pve=pve,
                                        vmid=vmid))
        result["token_id"] = token_row["id"]
        result["token_issued"] = True
        result["parent_token"] = creator_id
        result["detached_tokens"] = detached
    result.update(install_cli(cfg, instance, db=db, pve=pve))
    return result


def _split(value: Any) -> list[str]:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(part).strip() for part in value if str(part).strip()]


def _creator_grant(
    cfg: dict[str, Any], db: Database, row: dict[str, Any]
) -> tuple[dict[str, Any], int]:
    """Token grants for a freshly created guest.

    An instance the *operator* created gets ``api.agent_actions`` (default: inspect,
    exec, start, stop, restart, logs).  An instance another token created inherits
    that token's own rights, clamped by the same rules as an explicit
    delegation - so the child is at most as powerful as the token that spawned
    it, and never more.  Targets are deliberately *not* inherited: a child
    starts with no say over the instances around it.
    """
    api_cfg = cfg.get("api") or {}
    default_actions = api_cfg.get("agent_actions") or None
    creator_id = int(row.get("created_by_token") or 0)
    creator = db.get_token(creator_id) if creator_id else None
    if not creator:
        return {"actions": default_actions}, 0
    if not bool(api_cfg.get("child_inherit", True)):
        # Strict least privilege: a spawned pod starts with the same plain
        # default set as an operator-created one (no create, no volumes).
        return {"actions": default_actions}, creator_id
    principal = tokens_mod.Principal(admin=False, token=creator)
    # 0 on a token means "no limit"; -1 is how issue() spells that for create.
    want_children = -1 if principal.max_children == 0 else principal.max_children
    body: dict[str, Any] = {
        "instance": str(row.get("name") or ""),
        "actions": str(creator.get("actions") or "") or None,
        "targets": [],
        "spawn_profiles": _split(creator.get("spawn_profiles")),
        "spawn_gpu": bool(int(creator.get("spawn_gpu") or 0)),
        "spawn_volumes": _split(creator.get("spawn_volumes")),
        "spawn_templates": _split(creator.get("spawn_templates")),
        "max_children": want_children,
    }
    try:
        tokens_mod.constrain_token_issue(principal, body, db=db, cfg=cfg)
        return body, creator_id
    except tokens_mod.TokenError as exc:
        # The operator narrowed api.spawn since that token was issued.  Fall
        # back to the plain default set rather than leaving the pod keyless.
        db.record_op("token.delegate", str(row.get("name") or ""), "fallback",
                     f"parent_token={creator_id} error={exc}"[:300])
        return {"actions": (cfg.get("api") or {}).get("agent_actions") or None}, creator_id
