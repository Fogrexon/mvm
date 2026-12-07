"""Instance-to-instance name resolution: a managed /etc/hosts block.

Instances talk to each other over the bridge by address; remembering those addresses
is the annoying part (DHCP leases change when an instance is recreated).  mvm
knows every managed instance's address, so it can hand each guest a small block:

    # >>> mvm names >>>
    10.0.0.31  dsh-llm dsh-llm.mvm
    10.0.0.32  dsh-cast dsh-cast.mvm
    # <<< mvm names <<<

Nothing outside the cluster is involved: no DNS server, no resolver change, no
port publishing.  ``mvm dns sync`` rewrites the block in every running managed
guest, and ``create``/``start``/``reconcile --fix`` keep it current.
"""
from __future__ import annotations

import ipaddress
import re
from typing import Any, Iterable

from .pve import Pve, PveError, guest_exec_argv

BEGIN = "# >>> mvm names (managed by mvm, edits are overwritten) >>>"
END = "# <<< mvm names <<<"

#: The name a guest gets inside the cluster.  `<name>` and `<name>.mvm` both
#: resolve, so applications can use either a short or a namespaced form.
SUFFIX = "mvm"


class DnsError(RuntimeError):
    """Syncing the managed /etc/hosts block failed."""


def _valid_name(name: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name or ""))


def render(entries: dict[str, str], *, exclude: str = "") -> str:
    """The managed block for one guest (``exclude`` skips the guest itself)."""
    lines = [BEGIN]
    for name in sorted(entries):
        if name == exclude:
            continue
        address = entries[name]
        lines.append(f"{address}\t{name} {name}.{SUFFIX}")
    lines.append(END)
    return "\n".join(lines) + "\n"


def merge(current: str, block: str) -> str:
    """Replace (or append) the managed block, leaving everything else alone."""
    pattern = re.compile(
        re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n?", re.S
    )
    if pattern.search(current):
        return pattern.sub(block, current, count=1)
    if current and not current.endswith("\n"):
        current += "\n"
    return current + block


class Hosts:
    """Read and rewrite the per-guest /etc/hosts block."""

    def __init__(self, cfg: dict[str, Any], db: Any, pve: Pve | None = None):
        self.cfg = cfg
        self.db = db
        self.pve = pve or Pve()

    # -- addresses -----------------------------------------------------
    def address_of(self, name: str) -> str | None:
        """The instance's address: the static one, else what the guest reports."""
        inst = self.db.get_instance(name)
        if not inst:
            return None
        static = str(inst.get("ip") or "").strip()
        if static:
            try:
                return str(ipaddress.ip_address(static.split("/")[0]))
            except ValueError:
                pass
        node = str(inst.get("node") or self.pve.local_node)
        vmid = int(inst["vmid"])
        try:
            if self.pve.status(node, vmid) != "running":
                return None
            result = self.pve.exec(
                node, vmid,
                ["sh", "-c", "hostname -I 2>/dev/null || ip -4 -o addr show scope global"],
                timeout=30,
            )
        except PveError:
            return None
        if not result.get("success"):
            return None
        for token in str(result.get("stdout") or "").split():
            candidate = token.split("/")[0]
            try:
                address = ipaddress.ip_address(candidate)
            except ValueError:
                continue
            if address.version == 4 and not address.is_loopback:
                return str(address)
        return None

    def entries(self) -> dict[str, str]:
        """name -> address for every running, named instance."""
        out: dict[str, str] = {}
        for inst in self.db.list_instances():
            name = str(inst.get("name") or "")
            if not _valid_name(name):
                continue
            address = self.address_of(name)
            if address:
                out[name] = address
        return out

    # -- sync ----------------------------------------------------------
    def _write(self, name: str, block: str) -> bool:
        inst = self.db.get_instance(name)
        if not inst:
            return False
        node = str(inst.get("node") or self.pve.local_node)
        vmid = int(inst["vmid"])
        if self.pve.status(node, vmid) != "running":
            return False
        try:
            result = self.pve.run(
                guest_exec_argv(str(vmid), ["cat", "/etc/hosts"]),
                timeout=30,
            )
        except PveError as exc:
            raise DnsError(f"cannot read /etc/hosts in {name}: {exc}") from exc
        current = result.stdout if result.returncode == 0 else ""
        merged = merge(current, block)
        if merged == current:
            return False          # already current
        try:
            written = self.pve.run(
                guest_exec_argv(str(vmid), ["sh", "-c",
                 "cat > /etc/hosts.mvm.tmp && mv /etc/hosts.mvm.tmp /etc/hosts"]),
                timeout=30, input_text=merged,
            )
        except PveError as exc:
            raise DnsError(f"cannot write /etc/hosts in {name}: {exc}") from exc
        if written.returncode != 0:
            raise DnsError(
                f"cannot write /etc/hosts in {name}:"
                f" {(written.stderr or '').strip()[:200]}"
            )
        return True

    def sync(self, *, names: Iterable[str] | None = None) -> dict[str, Any]:
        """Rewrite the managed block in every running managed guest."""
        entries = self.entries()
        targets = list(names) if names is not None else [
            str(inst["name"]) for inst in self.db.list_instances()
        ]
        updated: list[str] = []
        skipped: list[dict[str, str]] = []
        for name in targets:
            if not _valid_name(name):
                skipped.append({"name": name, "reason": "invalid name"})
                continue
            if name not in entries:
                skipped.append({"name": name, "reason": "no address (stopped?)"})
                continue
            try:
                if self._write(name, render(entries, exclude=name)):
                    updated.append(name)
            except DnsError as exc:
                skipped.append({"name": name, "reason": str(exc)})
        if updated:
            self.db.record_op(
                "dns.sync", "cluster", "ok",
                f"updated={len(updated)} names={len(entries)}",
            )
        return {
            "entries": entries,
            "updated": updated,
            "skipped": skipped,
            "names": len(entries),
        }
