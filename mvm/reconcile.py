"""Reconciliation between the mvm database and live Proxmox state.

Rules:
  * Proxmox is the source of truth for what exists.
  * The mvm database is the source of truth for ownership and leases.

The report is cluster-wide: every guest carries the node it lives on, and each
owned instance is checked against that node.

Classification
--------------
* ``mvm-`` hostname prefix = mvm ownership marker.  A guest with that prefix
  that is not in the database is reported as a Proxmox-only orphan.
* Any other guest (e.g. the hand-managed infra containers 301-308) is listed as
  ignored and is never touched, even when its VMID happens to fall inside the
  configured ``vmid_pool``.

``reconcile(fix=True)`` only ever releases stale leases, updates stale
bookkeeping and marks missing instances as ``LOST``.  It never destroys a
Proxmox guest.
"""

from __future__ import annotations

import os
from typing import Any

from .config import is_managed_name
from .db import Database, DbError, utcnow
from .pve import Pve, PveError


class Reconciler:
    def __init__(self, cfg: dict[str, Any], db: Database, pve: Pve | None = None,
                 default_node: str | None = None):
        self.cfg = cfg
        self.db = db
        self.pve = pve or Pve()
        self.default_node = default_node or self.pve.local_node

    def _pool(self) -> tuple[int, int]:
        pool = self.cfg.get("vmid_pool") or {}
        return int(pool.get("start", 0)), int(pool.get("end", 0))

    def _node_of(self, inst: dict[str, Any]) -> str:
        return str(inst.get("node") or self.default_node)

    def run(self, *, fix: bool = False) -> dict[str, Any]:
        start, end = self._pool()
        try:
            guests = self.pve.cluster_guests()
            pve_error = None
        except PveError as exc:
            guests = []
            pve_error = str(exc)
        try:
            nodes = self.pve.nodes()
        except PveError:
            nodes = []
        live = {int(guest["vmid"]): guest for guest in guests}
        instances = self.db.list_instances()
        db_by_vmid = {int(inst["vmid"]): inst for inst in instances}

        report: dict[str, Any] = {
            "ts": utcnow(),
            "local_node": self.pve.local_node,
            "nodes": [row["node"] for row in nodes],
            "fix": fix,
            "vmid_pool": {"start": start, "end": end},
            "counts": {
                "db_instances": len(instances),
                "pve_guests": len(guests),
                "db_only": 0,
                "pve_only": 0,
                "unowned_ignored": 0,
                "state_drift": 0,
                "node_drift": 0,
                "stale_gpu_leases": 0,
                "missing_gpu_leases": 0,
                "stale_volume_attachments": 0,
                "missing_volume_dirs": 0,
                "fixed": 0,
            },
            "db_only": [],
            "pve_only": [],
            "ignored": [],
            "state_drift": [],
            "node_drift": [],
            "stale_gpu_leases": [],
            "missing_gpu_leases": [],
            "stale_volume_attachments": [],
            "missing_volume_dirs": [],
            "port_drift": {},
            "fixed": [],
            "pve_error": pve_error,
            "ok": pve_error is None,
        }

        # DB-only: owned in the database but absent from the whole cluster.
        for inst in instances:
            vmid = int(inst["vmid"])
            if vmid in live:
                continue
            entry = {
                "name": inst["name"],
                "vmid": vmid,
                "node": self._node_of(inst),
                "db_state": inst["state"],
                "action": "mark LOST" if fix else "would mark LOST",
            }
            report["db_only"].append(entry)
            if fix:
                self.db.update_instance_state(inst["name"], "LOST")
                self.db.record_op(
                    "instance.mark_lost",
                    inst["name"],
                    "ok",
                    f"vmid={vmid} not present on any node",
                )
                report["fixed"].append({"action": "mark_lost", "instance": inst["name"]})

        # Proxmox-only: mvm-named guests that mvm does not own; everything else
        # is ignored (infra guests are never touched, in-pool or not).
        for guest in guests:
            vmid = int(guest["vmid"])
            if vmid in db_by_vmid:
                continue
            name = str(guest.get("name") or "")
            in_pool = start <= vmid <= end
            managed_looking = is_managed_name(self.cfg, name)
            entry = {
                "vmid": vmid,
                "name": name,
                "node": guest.get("node"),
                "status": guest.get("status"),
                "type": guest.get("type"),
                "in_vmid_pool": in_pool,
                "managed_name": managed_looking,
                "classification": "mvm-orphan" if managed_looking else "unowned",
            }
            # An orphan must both carry the mvm- prefix and sit inside the
            # mvm vmid pool.  A pre-existing hand-managed guest that merely
            # happens to use the prefix (e.g. the mvm-base template container
            # outside the pool) is ignored, like any other infra guest.
            if managed_looking and in_pool:
                report["pve_only"].append(entry)
            else:
                # Cua Spaces and their template containers live outside the
                # instance bookkeeping on purpose: they are mvm-managed, just
                # by the spaces tables rather than by `instances`.
                if self.db.get_space_image_by_template(vmid):
                    entry["classification"] = "space-template"
                elif self.db.get_space_by_vmid(vmid):
                    entry["classification"] = "space"
                else:
                    entry["classification"] = (
                        "mvm-named-outside-pool" if managed_looking else "unowned"
                    )
                report["ignored"].append(entry)

        # Drift for guests present in both.
        for inst in instances:
            vmid = int(inst["vmid"])
            guest = live.get(vmid)
            if not guest:
                continue
            db_node = self._node_of(inst)
            live_node = str(guest.get("node") or "")
            if live_node and live_node != db_node:
                entry = {
                    "name": inst["name"],
                    "vmid": vmid,
                    "db_node": db_node,
                    "live_node": live_node,
                    "action": "update node" if fix else "would update node",
                }
                report["node_drift"].append(entry)
                if fix:
                    self.db.update_instance_node(inst["name"], live_node)
                    report["fixed"].append(
                        {"action": "update_node", "instance": inst["name"],
                         "node": live_node}
                    )
            live_state = str(guest.get("status") or "unknown")
            if inst["state"] in {"LOST", "missing"} or inst["state"] != live_state:
                entry = {
                    "name": inst["name"],
                    "vmid": vmid,
                    "node": live_node or db_node,
                    "db_state": inst["state"],
                    "live_state": live_state,
                    "action": "update state" if fix else "would update state",
                }
                report["state_drift"].append(entry)
                if fix:
                    self.db.update_instance_state(inst["name"], live_state)
                    report["fixed"].append(
                        {"action": "update_state", "instance": inst["name"],
                         "state": live_state}
                    )

        # Stale GPU leases.
        for lease in self.db.list_leases():
            inst = self.db.get_instance(lease["instance"])
            gpu_id = str(lease["gpu_id"])
            lease_node = gpu_id.split(":", 1)[0] if ":" in gpu_id else ""
            reason = None
            if not inst:
                reason = "instance no longer in mvm database"
            elif int(inst["vmid"]) not in live:
                reason = f"instance {lease['instance']} not present on any node"
            elif lease_node and lease_node != self._node_of(inst):
                reason = (
                    f"instance moved to node {self._node_of(inst)}"
                    f" but the GPU lease is on {lease_node}"
                )
            elif str(live.get(int(inst["vmid"]), {}).get("status") or "") == "stopped":
                # The lease follows the running state (see Provisioner.stop):
                # a stopped guest holding a GPU blocks every other GPU pod.
                reason = (
                    f"instance {lease['instance']} is stopped but still holds"
                    " the GPU lease"
                )
            if not reason:
                continue
            report["stale_gpu_leases"].append({**lease, "reason": reason})
            if fix:
                self.db.release_lease(gpu_id)
                self.db.record_op(
                    "gpu.lease.release",
                    gpu_id,
                    "ok",
                    f"instance={lease['instance']} stale: {reason}",
                )
                report["fixed"].append(
                    {"action": "release_gpu_lease", "gpu_id": gpu_id}
                )

        # Missing GPU leases: a *running* instance whose row names a GPU but
        # which holds no lease row.  That happens after a guest is started
        # outside mvm (pct start, onboot after a reboot) or when a failed
        # `start` gave the lease back while the guest kept running; the GPU
        # then looks free and a second pod can be granted it.  Repairing this
        # needs no restart - the devices are already attached to the guest.
        for inst in instances:
            gpu_id = str(inst.get("gpu_id") or "")
            if not gpu_id:
                continue
            guest = live.get(int(inst["vmid"]))
            if not guest or str(guest.get("status") or "") != "running":
                continue
            lease = self.db.get_lease(gpu_id)
            if lease is not None and str(lease.get("instance")) == inst["name"]:
                continue
            entry = {
                "name": inst["name"],
                "vmid": int(inst["vmid"]),
                "node": str(guest.get("node") or self._node_of(inst)),
                "gpu_id": gpu_id,
                "mode": str(inst.get("gpu_mode") or "exclusive"),
                "action": "acquire lease" if fix else "would acquire lease",
            }
            if lease is not None:
                # Two instances on one GPU: never resolved automatically (that
                # would silently unlease a pod that may be using it), but it
                # must be visible.
                entry["action"] = "resolve conflict by hand"
                entry["leased_to"] = str(lease.get("instance"))
                report["missing_gpu_leases"].append(entry)
                continue
            report["missing_gpu_leases"].append(entry)
            if fix:
                try:
                    self.db.acquire_lease(gpu_id, inst["name"], entry["mode"])
                except DbError as exc:
                    entry["error"] = str(exc)
                    continue
                self.db.record_op(
                    "gpu.lease.acquire", gpu_id, "ok",
                    f"instance={inst['name']} (reconcile: running without a lease)",
                )
                report["fixed"].append(
                    {"action": "acquire_gpu_lease", "gpu_id": gpu_id,
                     "instance": inst["name"]}
                )

        # Stale volume attachments.
        for attachment in self.db.list_attachments():
            inst = self.db.get_instance(attachment["instance"])
            reason = None
            if not inst:
                reason = "instance no longer in mvm database"
            elif int(inst["vmid"]) not in live:
                reason = "instance not present on any node"
            if not reason:
                continue
            report["stale_volume_attachments"].append({**attachment, "reason": reason})
            if fix and not inst:
                self.db.delete_attachment(attachment["volume"], attachment["instance"])
                self.db.record_op(
                    "volume.detach",
                    attachment["volume"],
                    "ok",
                    f"instance={attachment['instance']} stale: {reason}",
                )
                report["fixed"].append(
                    {
                        "action": "drop_attachment",
                        "volume": attachment["volume"],
                        "instance": attachment["instance"],
                    }
                )

        # Volume directories that vanished (only verifiable where we can stat).
        for volume in self.db.list_volumes():
            node = str(volume.get("node") or self.default_node)
            if node != self.pve.local_node:
                continue
            try:
                exists = os.path.isdir(volume["path"])
            except OSError:
                exists = False
            if not exists:
                report["missing_volume_dirs"].append(
                    {"name": volume["name"], "node": node, "path": volume["path"]}
                )

        # Published ports: DB is the intent, tailscale serve is the reality.
        try:
            from .ports import PortError, PortMapper

            ports = PortMapper(self.cfg, self.db, self.pve)
            report["port_drift"] = ports.drift() if ports.enabled else {}
        except PortError as exc:
            report["port_drift"] = {"error": str(exc), "drift": False}
        except Exception as exc:  # noqa: BLE001 - reconcile must not fail on this
            report["port_drift"] = {"error": str(exc), "drift": False}

        report["counts"].update(
            {
                "db_only": len(report["db_only"]),
                "pve_only": len(report["pve_only"]),
                "unowned_ignored": len(report["ignored"]),
                "state_drift": len(report["state_drift"]),
                "node_drift": len(report["node_drift"]),
                "stale_gpu_leases": len(report["stale_gpu_leases"]),
                "missing_gpu_leases": len(report["missing_gpu_leases"]),
                "stale_volume_attachments": len(report["stale_volume_attachments"]),
                "missing_volume_dirs": len(report["missing_volume_dirs"]),
                "port_drift": len(report["port_drift"].get("missing_in_serve") or [])
                + len(report["port_drift"].get("retargeted") or []),
                "fixed": len(report["fixed"]),
            }
        )
        drift = any(
            report["counts"][key]
            for key in (
                "db_only",
                "pve_only",
                "state_drift",
                "node_drift",
                "stale_gpu_leases",
                "stale_volume_attachments",
                "missing_volume_dirs",
                "port_drift",
            )
        )
        report["drift"] = bool(drift)
        if fix and report["port_drift"].get("drift"):
            try:
                from .ports import PortMapper

                repaired = PortMapper(self.cfg, self.db, self.pve).repair()
                for item in repaired.get("fixed") or []:
                    report["fixed"].append({"action": "port_repair", **item})
                for item in repaired.get("errors") or []:
                    report["fixed"].append({"action": "port_repair_failed", **item})
            except Exception as exc:  # noqa: BLE001
                report["fixed"].append({"action": "port_repair_failed",
                                        "error": str(exc)})
        if fix:
            self.db.record_op(
                "reconcile",
                "cluster",
                "ok",
                f"fix=true drift={drift} fixed={len(report['fixed'])}"
                f" nodes={len(report['nodes'])} db_only={report['counts']['db_only']}"
                f" pve_only={report['counts']['pve_only']}"
                f" stale_gpu={report['counts']['stale_gpu_leases']}"
                f" stale_attach={report['counts']['stale_volume_attachments']}",
            )
        return report
