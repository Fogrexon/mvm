"""SQLite state store for mvm.

Proxmox is the source of truth for what exists.  This database is the source of
truth for ownership (which guests mvm may destroy), GPU leases and volume
attachments.  Every mutating operation is appended to ``operations``.

Multi-node: instances and volumes carry the node they live on.  Older databases
are migrated in place (``ALTER TABLE ... ADD COLUMN`` / ``DROP COLUMN``) and
existing rows are backfilled with the configured/only node by the provisioner.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS instances (
    name       TEXT PRIMARY KEY,
    vmid       INTEGER NOT NULL UNIQUE,
    profile    TEXT NOT NULL,
    template   TEXT NOT NULL,
    gpu_id     TEXT,
    gpu_mode   TEXT,
    gpu_mem_mb INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    state      TEXT NOT NULL,
    tags       TEXT NOT NULL DEFAULT '',
    node       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS volumes (
    name       TEXT PRIMARY KEY,
    path       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    node       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS volume_attachments (
    volume     TEXT NOT NULL,
    instance   TEXT NOT NULL,
    mount_path TEXT NOT NULL,
    PRIMARY KEY (volume, instance)
);

-- One row per (GPU, instance): `shared` mode lets several instances hold the
-- same GPU, `exclusive` refuses any second holder.  gpu_id alone is not unique.
CREATE TABLE IF NOT EXISTS gpu_leases (
    gpu_id     TEXT NOT NULL,
    instance   TEXT NOT NULL,
    mode       TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    mem_mb     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (gpu_id, instance)
);

CREATE TABLE IF NOT EXISTS vmid_reservations (
    vmid       INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Addresses claimed by a create in flight (see Provisioner.create): the
-- instance row takes over once it exists, so two concurrent creates can never
-- be handed the same pool address.
CREATE TABLE IF NOT EXISTS ip_reservations (
    ip         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operations (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT,
    result TEXT NOT NULL,
    detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_operations_ts ON operations(ts);
CREATE INDEX IF NOT EXISTS idx_attachments_instance ON volume_attachments(instance);
CREATE INDEX IF NOT EXISTS idx_gpu_leases_instance ON gpu_leases(instance);


-- Scoped tokens for agents inside containers (see mvm/tokens.py).  Only the
-- sha256 of the token is stored; the plaintext is shown once at issue time.
CREATE TABLE IF NOT EXISTS api_tokens (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash     TEXT NOT NULL UNIQUE,
    instance       TEXT NOT NULL,
    actions        TEXT NOT NULL DEFAULT '',
    targets        TEXT NOT NULL DEFAULT '',
    spawn_profiles TEXT NOT NULL DEFAULT '',
    max_children   INTEGER NOT NULL DEFAULT 0,
    expires_at     TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    revoked        INTEGER NOT NULL DEFAULT 0,
    note           TEXT NOT NULL DEFAULT ''
);

-- Port exposure (see mvm/expose.py): a listener on a host address the operator
-- named, forwarding into one guest.  How far it reaches is the host network's
-- decision; mvm adds no firewall rule.
CREATE TABLE IF NOT EXISTS exposures (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL UNIQUE,
    instance       TEXT NOT NULL,
    guest_port     INTEGER NOT NULL,
    listen_address TEXT NOT NULL,
    listen_port    INTEGER NOT NULL UNIQUE,
    created_at     TEXT NOT NULL
);

"""

# Columns added after the first release; applied with ALTER TABLE when missing.
MIGRATIONS = (
    ("instances", "node", "TEXT NOT NULL DEFAULT ''"),
    # Static address handed out by the network.ip_pool allocator.
    ("instances", "ip", "TEXT NOT NULL DEFAULT ''"),
    ("volumes", "node", "TEXT NOT NULL DEFAULT ''"),
    ("volume_attachments", "shared", "INTEGER NOT NULL DEFAULT 0"),
    # Extra instances a token may touch besides its own (see mvm/tokens.py).
    ("api_tokens", "targets", "TEXT NOT NULL DEFAULT ''"),
    # Instances whose files/commands a token may use (exec + inspect) without
    # gaining power/lifecycle rights over them.
    ("api_tokens", "exec_targets", "TEXT NOT NULL DEFAULT ''"),
    # Spawn grants beyond the default (CPU-only, no volumes). Both are still
    # intersected with api.spawn in config.yaml, which the agent cannot edit.
    ("api_tokens", "spawn_gpu", "INTEGER NOT NULL DEFAULT 0"),
    ("api_tokens", "spawn_volumes", "TEXT NOT NULL DEFAULT ''"),
    # Template references an agent token may choose (resolved volids).
    ("api_tokens", "spawn_templates", "TEXT NOT NULL DEFAULT ''"),
    # Which agent token created this instance (0 = created by the admin).
    ("instances", "created_by_token", "INTEGER NOT NULL DEFAULT 0"),
    # Which agent token minted this token (0 = the admin token did).
    # Delegated tokens are clamped to their parent's rights; see
    # tokens.constrain_token_issue().
    ("api_tokens", "parent_token", "INTEGER NOT NULL DEFAULT 0"),
    # Set when mvm re-mints a pod's token (recreated guest, or a fresh token
    # after the old ones were revoked): the old token no longer counts as the
    # pod's, so the new token gains no authority over the children it spawned.
    ("api_tokens", "detached", "INTEGER NOT NULL DEFAULT 0"),
    # VRAM reservation (MiB) an instance asks for on its GPU, kept across
    # stop/start, and the copy its live lease holds (0 = no reservation).
    ("instances", "gpu_mem_mb", "INTEGER NOT NULL DEFAULT 0"),
    ("gpu_leases", "mem_mb", "INTEGER NOT NULL DEFAULT 0"),
)

# Columns dropped from the schema after their feature went away.  Dropping is
# best effort: SQLite only learned ``DROP COLUMN`` in 3.35, and an older engine
# simply leaves the column behind where nothing reads or writes it anymore.
RETIRED_COLUMNS = (
    # size_hint was free-form metadata only; a volume is a plain host directory,
    # so no block is ever reserved for it and no size could be enforced.
    ("volumes", "size_hint"),
)


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class DbError(RuntimeError):
    pass


class Database:
    """Small SQLite wrapper.

    A connection is opened per instance; the API creates one per request so
    ThreadingHTTPServer threads never share a connection.
    """

    def __init__(self, path: str):
        self.path = path
        self.conn = sqlite3.connect(path, timeout=15)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()
        # The database records ownership and the operations log; keep it root-only.
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _migrate(self) -> None:
        self._migrate_gpu_leases()
        for table, column, definition in MIGRATIONS:
            existing = {
                row["name"]
                for row in self.conn.execute(f"PRAGMA table_info({table})")
            }
            if column not in existing:
                self.conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                )
        for table, column in RETIRED_COLUMNS:
            existing = {
                row["name"]
                for row in self.conn.execute(f"PRAGMA table_info({table})")
            }
            if column not in existing:
                continue
            try:
                self.conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            except sqlite3.OperationalError:
                pass

    def _migrate_gpu_leases(self) -> None:
        """Rebuild gpu_leases when it still has ``gpu_id`` as the only key.

        Sharing a GPU means several rows per gpu_id, which a single-column
        primary key cannot store; SQLite cannot alter a primary key in place,
        so the table is rebuilt once and the rows carried over.
        """
        rows = self.conn.execute("PRAGMA table_info(gpu_leases)").fetchall()
        if not rows:
            return
        primary = [row["name"] for row in rows if int(row["pk"] or 0) > 0]
        if primary != ["gpu_id"]:
            return
        self.conn.execute("ALTER TABLE gpu_leases RENAME TO gpu_leases_old")
        self.conn.execute(
            "CREATE TABLE gpu_leases (gpu_id TEXT NOT NULL, instance TEXT NOT NULL,"
            " mode TEXT NOT NULL, acquired_at TEXT NOT NULL,"
            " PRIMARY KEY (gpu_id, instance))"
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO gpu_leases(gpu_id, instance, mode, acquired_at)"
            " SELECT gpu_id, instance, mode, acquired_at FROM gpu_leases_old"
        )
        self.conn.execute("DROP TABLE gpu_leases_old")
        self.conn.commit()

    # -- lifecycle -----------------------------------------------------
    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @classmethod
    def open(cls, path: str) -> "Database":
        directory = os.path.dirname(path) or "."
        if not os.path.isdir(directory):
            # Creating the directory keeps a fresh, non-root install working
            # (``$XDG_DATA_HOME/mvm``) while still failing loudly with a clear
            # message when the location is genuinely unusable.
            try:
                os.makedirs(directory, exist_ok=True)
            except OSError as exc:
                raise DbError(
                    f"database directory does not exist: {directory} "
                    f"(expected a writable location such as /var/lib/mvm): {exc}"
                ) from exc
        try:
            return cls(path)
        except sqlite3.Error as exc:
            raise DbError(f"cannot open database {path}: {exc}") from exc

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # -- operations log ------------------------------------------------
    def record_op(
        self, action: str, target: str | None, result: str, detail: str | None = None
    ) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO operations(ts, action, target, result, detail) VALUES (?,?,?,?,?)",
                (utcnow(), action, target, result, detail),
            )
            return int(cur.lastrowid or 0)

    def list_operations(self, limit: int = 100) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT id, ts, action, target, result, detail FROM operations"
            " ORDER BY id DESC LIMIT ?",
            (int(limit),),
        )
        return [dict(row) for row in cur.fetchall()]

    # -- instances -----------------------------------------------------
    def get_instance(self, name: str) -> dict[str, Any] | None:
        cur = self.conn.execute("SELECT * FROM instances WHERE name = ?", (name,))
        row = cur.fetchone()
        return dict(row) if row else None

    def get_instance_by_vmid(self, vmid: int) -> dict[str, Any] | None:
        cur = self.conn.execute("SELECT * FROM instances WHERE vmid = ?", (int(vmid),))
        row = cur.fetchone()
        return dict(row) if row else None

    def list_instances(self) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM instances ORDER BY vmid")
        return [dict(row) for row in cur.fetchall()]

    def insert_instance(
        self,
        *,
        name: str,
        vmid: int,
        profile: str,
        template: str,
        gpu_id: str | None,
        gpu_mode: str | None,
        state: str,
        node: str,
        tags: str = "",
        ip: str = "",
        created_by_token: int = 0,
        gpu_mem_mb: int = 0,
    ) -> None:
        if self.get_instance(name):
            raise DbError(f"instance already exists in database: {name}")
        if self.get_instance_by_vmid(vmid):
            raise DbError(f"vmid {vmid} already owned by another instance")
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO instances(name, vmid, profile, template, gpu_id, gpu_mode,"
                " created_at, state, tags, node, ip, created_by_token, gpu_mem_mb)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (name, int(vmid), profile, template, gpu_id, gpu_mode, utcnow(),
                 state, tags, node, ip, int(created_by_token or 0),
                 int(gpu_mem_mb or 0)),
            )

    def update_instance_gpu_mode(self, name: str, mode: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE instances SET gpu_mode = ? WHERE name = ?", (str(mode), name)
            )

    def update_instance_gpu_mem(self, name: str, mem_mb: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE instances SET gpu_mem_mb = ? WHERE name = ?",
                (int(mem_mb), name),
            )

    def update_instance_state(self, name: str, state: str) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE instances SET state = ? WHERE name = ?", (state, name))

    def update_instance_node(self, name: str, node: str) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE instances SET node = ? WHERE name = ?", (node, name))

    def update_instance_gpu(self, name: str, gpu_id: str | None, gpu_mode: str | None) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE instances SET gpu_id = ?, gpu_mode = ? WHERE name = ?",
                (gpu_id, gpu_mode, name),
            )

    def delete_instance(self, name: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM instances WHERE name = ?", (name,))

    def count_unnoded_rows(self) -> int:
        total = 0
        for table in ("instances", "volumes"):
            cur = self.conn.execute(
                f"SELECT COUNT(*) AS n FROM {table} WHERE node IS NULL OR node = ''"
            )
            total += int(cur.fetchone()["n"])
        return total

    def backfill_instance_nodes(self, default_node: str) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE instances SET node = ? WHERE node IS NULL OR node = ''",
                (default_node,),
            )
            return cur.rowcount

    # -- vmid reservations --------------------------------------------
    def reserve_vmid(self, vmid: int, name: str) -> bool:
        """Atomically claim a vmid. Returns False if someone else already holds it."""
        import sqlite3 as _sq
        try:
            self.conn.execute(
                "INSERT INTO vmid_reservations (vmid, name, created_at) VALUES (?, ?, ?)",
                (int(vmid), str(name), utcnow()),
            )
            self.conn.commit()
            return True
        except _sq.IntegrityError:
            self.conn.rollback()
            return False

    def release_vmid(self, vmid: int) -> None:
        self.conn.execute(
            "DELETE FROM vmid_reservations WHERE vmid = ?", (int(vmid),)
        )
        self.conn.commit()

    def list_reserved_vmids(self) -> set[int]:
        rows = self.conn.execute("SELECT vmid FROM vmid_reservations").fetchall()
        return {int(r["vmid"]) for r in rows}

    def clear_stale_reservations(self, max_age_seconds: int = 3600) -> int:
        """Drop reservations that were never turned into an instance (crashed create)."""
        import datetime as _dt
        cutoff = (_dt.datetime.now(_dt.timezone.utc)
                  - _dt.timedelta(seconds=max_age_seconds)).isoformat()
        cur = self.conn.execute(
            "DELETE FROM vmid_reservations WHERE created_at < ?", (cutoff,)
        )
        dropped = cur.rowcount
        cur = self.conn.execute(
            "DELETE FROM ip_reservations WHERE created_at < ?", (cutoff,)
        )
        self.conn.commit()
        return dropped + cur.rowcount

    # -- port exposure -------------------------------------------------
    def list_exposures(self) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM exposures ORDER BY listen_port")
        return [dict(row) for row in cur.fetchall()]

    def get_exposure(self, name: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM exposures WHERE name = ?", (str(name),)
        ).fetchone()
        return dict(row) if row else None

    def insert_exposure(self, *, name: str, instance: str, guest_port: int,
                        listen_address: str, listen_port: int) -> dict[str, Any]:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO exposures(name, instance, guest_port, listen_address,"
                " listen_port, created_at) VALUES (?,?,?,?,?,?)",
                (str(name), str(instance), int(guest_port), str(listen_address),
                 int(listen_port), utcnow()),
            )
        row = self.get_exposure(name)
        assert row is not None
        return row

    def delete_exposure(self, name: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM exposures WHERE name = ?", (str(name),))

    def delete_exposures_for_instance(self, instance: str) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM exposures WHERE instance = ?", (str(instance),)
            )
            return cur.rowcount

    # -- volumes -------------------------------------------------------
    def allocated_ips(self) -> dict[str, str]:
        """Addresses in use or claimed by a create in flight: {ip: instance}."""
        out = {
            str(row["ip"]): str(row["name"])
            for row in self.conn.execute(
                "SELECT name, ip FROM ip_reservations").fetchall()
        }
        rows = self.conn.execute(
            "SELECT name, ip FROM instances WHERE ip IS NOT NULL AND ip != ''"
        ).fetchall()
        out.update({str(row["ip"]): str(row["name"]) for row in rows})
        return out

    def reserve_ip(self, ip: str, name: str) -> bool:
        """Atomically claim an address; False when an instance or another
        create already has it."""
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            taken = self.conn.execute(
                "SELECT 1 FROM instances WHERE ip = ?", (str(ip),)).fetchone()
            if taken:
                self.conn.rollback()
                return False
            self.conn.execute(
                "INSERT INTO ip_reservations (ip, name, created_at) VALUES (?, ?, ?)",
                (str(ip), str(name), utcnow()),
            )
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            self.conn.rollback()
            return False

    def release_ip(self, ip: str) -> None:
        self.conn.execute("DELETE FROM ip_reservations WHERE ip = ?", (str(ip),))
        self.conn.commit()



    def get_volume(self, name: str) -> dict[str, Any] | None:
        cur = self.conn.execute("SELECT * FROM volumes WHERE name = ?", (name,))
        row = cur.fetchone()
        return dict(row) if row else None

    def list_volumes(self) -> list[dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM volumes ORDER BY name")
        return [dict(row) for row in cur.fetchall()]

    def insert_volume(self, *, name: str, path: str, node: str) -> None:
        if self.get_volume(name):
            raise DbError(f"volume already exists: {name}")
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO volumes(name, path, created_at, node) VALUES (?,?,?,?)",
                (name, path, utcnow(), node),
            )

    def delete_volume(self, name: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM volume_attachments WHERE volume = ?", (name,))
            conn.execute("DELETE FROM volumes WHERE name = ?", (name,))

    def backfill_volume_nodes(self, default_node: str) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE volumes SET node = ? WHERE node IS NULL OR node = ''",
                (default_node,),
            )
            return cur.rowcount

    def get_attachment(self, volume: str, instance: str) -> dict[str, Any] | None:
        cur = self.conn.execute(
            "SELECT * FROM volume_attachments WHERE volume = ? AND instance = ?",
            (volume, instance),
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def list_attachments(self, instance: str | None = None) -> list[dict[str, Any]]:
        if instance is None:
            cur = self.conn.execute("SELECT * FROM volume_attachments ORDER BY volume")
        else:
            cur = self.conn.execute(
                "SELECT * FROM volume_attachments WHERE instance = ? ORDER BY volume",
                (instance,),
            )
        return [dict(row) for row in cur.fetchall()]

    def list_attachments_for_volume(self, volume: str) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM volume_attachments WHERE volume = ? ORDER BY instance",
            (volume,),
        )
        return [dict(row) for row in cur.fetchall()]

    def insert_attachment(self, *, volume: str, instance: str, mount_path: str,
                          shared: bool = False) -> None:
        if self.get_attachment(volume, instance):
            raise DbError(f"volume {volume} is already attached to {instance}")
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO volume_attachments(volume, instance, mount_path, shared)"
                " VALUES (?,?,?,?)",
                (volume, instance, mount_path, 1 if shared else 0),
            )

    def delete_attachment(self, volume: str, instance: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM volume_attachments WHERE volume = ? AND instance = ?",
                (volume, instance),
            )

    def delete_attachments_for_instance(self, instance: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM volume_attachments WHERE instance = ?", (instance,))

    # -- gpu leases ----------------------------------------------------
    def get_lease(self, gpu_id: str) -> dict[str, Any] | None:
        """The exclusive holder of a GPU (None when it is free or shared)."""
        for row in self.list_leases(gpu_id):
            if str(row.get("mode")) == "exclusive":
                return row
        return None

    def get_instance_lease(self, gpu_id: str, instance: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM gpu_leases WHERE gpu_id = ? AND instance = ?",
            (gpu_id, str(instance)),
        ).fetchone()
        return dict(row) if row else None

    def has_lease(self, gpu_id: str, instance: str) -> bool:
        cur = self.conn.execute(
            "SELECT 1 FROM gpu_leases WHERE gpu_id = ? AND instance = ?",
            (gpu_id, str(instance)),
        )
        return cur.fetchone() is not None

    def list_leases(self, gpu_id: str | None = None) -> list[dict[str, Any]]:
        if gpu_id is None:
            cur = self.conn.execute(
                "SELECT * FROM gpu_leases ORDER BY gpu_id, instance"
            )
        else:
            cur = self.conn.execute(
                "SELECT * FROM gpu_leases WHERE gpu_id = ? ORDER BY instance",
                (gpu_id,),
            )
        return [dict(row) for row in cur.fetchall()]

    def acquire_lease(
        self,
        gpu_id: str,
        instance: str,
        mode: str,
        mem_mb: int | None = None,
        validate: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> None:
        """Take (or refresh) ``mode`` on ``gpu_id`` for ``instance``.

        ``shared`` holders coexist; an ``exclusive`` holder blocks everyone, and
        asking for ``exclusive`` while someone else holds the GPU is refused
        (you cannot un-share a GPU that another pod is already using).

        ``mem_mb`` is the VRAM reservation the lease records (``None`` keeps the
        current one on a refresh).  ``validate`` sees the current holders and
        may raise to refuse, e.g. when the reservations would overcommit the
        GPU.  The check and the write run in one ``BEGIN IMMEDIATE``
        transaction, so two concurrent requests cannot both fit into the last
        free slot.
        """
        mode = "shared" if str(mode) == "shared" else "exclusive"
        with self.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            current = [dict(row) for row in conn.execute(
                "SELECT * FROM gpu_leases WHERE gpu_id = ? ORDER BY instance",
                (gpu_id,),
            ).fetchall()]
            holders = [row for row in current
                       if str(row.get("instance")) != str(instance)]
            if holders:
                exclusive = [row for row in holders if row.get("mode") == "exclusive"]
                if exclusive:
                    raise DbError(
                        f"GPU {gpu_id} is exclusively leased to"
                        f" {exclusive[0]['instance']} since {exclusive[0]['acquired_at']}"
                    )
                if mode == "exclusive":
                    raise DbError(
                        f"GPU {gpu_id} is shared with "
                        + ", ".join(str(row["instance"]) for row in holders)
                        + "; it cannot be taken exclusively while they hold it"
                    )
            if mem_mb is None:
                mine = next((row for row in current
                             if str(row.get("instance")) == str(instance)), None)
                mem_mb = int((mine or {}).get("mem_mb") or 0)
            if validate is not None:
                validate(current)
            conn.execute(
                "INSERT INTO gpu_leases(gpu_id, instance, mode, acquired_at, mem_mb)"
                " VALUES (?,?,?,?,?) ON CONFLICT(gpu_id, instance) DO UPDATE SET"
                " mode=excluded.mode, acquired_at=excluded.acquired_at,"
                " mem_mb=excluded.mem_mb",
                (gpu_id, str(instance), mode, utcnow(), int(mem_mb)),
            )

    def set_lease_mode(self, gpu_id: str, instance: str, mode: str,
                       validate: Callable[[list[dict[str, Any]]], None] | None = None,
                       ) -> None:
        """Change the mode of an existing lease (see acquire_lease for the rules)."""
        self.acquire_lease(gpu_id, instance, mode, validate=validate)

    def release_lease(self, gpu_id: str, instance: str | None = None) -> int:
        """Drop one instance's lease (or every holder when ``instance`` is None)."""
        with self.transaction() as conn:
            if instance is None:
                cur = conn.execute(
                    "DELETE FROM gpu_leases WHERE gpu_id = ?", (gpu_id,)
                )
            else:
                cur = conn.execute(
                    "DELETE FROM gpu_leases WHERE gpu_id = ? AND instance = ?",
                    (gpu_id, str(instance)),
                )
            return cur.rowcount

    def release_leases_for_instance(self, instance: str) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM gpu_leases WHERE instance = ?", (str(instance),)
            )
            return cur.rowcount

    def migrate_gpu_lease_ids(self, default_node: str) -> int:
        """Prefix node-less lease ids (pre-multi-node databases) with a node."""
        changed = 0
        for lease in self.list_leases():
            gpu_id = str(lease["gpu_id"])
            if ":" in gpu_id:
                continue
            new_id = f"{default_node}:{gpu_id}"
            instance = str(lease["instance"])
            with self.transaction() as conn:
                # Per (gpu, instance): a shared GPU has several rows, and only
                # the one that already exists under the new id is a duplicate.
                if self.get_instance_lease(new_id, instance):
                    conn.execute(
                        "DELETE FROM gpu_leases WHERE gpu_id = ? AND instance = ?",
                        (gpu_id, instance),
                    )
                else:
                    conn.execute(
                        "UPDATE gpu_leases SET gpu_id = ? WHERE gpu_id = ?"
                        " AND instance = ?",
                        (new_id, gpu_id, instance),
                    )
            changed += 1
        return changed

    # -- agent tokens --------------------------------------------------
    def insert_token(self, *, token_hash: str, instance: str, actions: str,
                     targets: str = "", spawn_profiles: str = "",
                     spawn_gpu: int = 0, spawn_volumes: str = "",
                     spawn_templates: str = "",
                     max_children: int = 0, expires_at: str = "",
                     note: str = "", parent_token: int = 0,
                     exec_targets: str = "") -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO api_tokens(token_hash, instance, actions, targets,"
                " exec_targets, spawn_profiles, spawn_gpu, spawn_volumes,"
                " spawn_templates, max_children, expires_at, created_at, note,"
                " parent_token)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (token_hash, str(instance), str(actions), str(targets),
                 str(exec_targets), str(spawn_profiles), int(spawn_gpu),
                 str(spawn_volumes), str(spawn_templates),
                 int(max_children), str(expires_at),
                 utcnow(), str(note), int(parent_token or 0)),
            )
            return int(cur.lastrowid or 0)

    def get_token(self, token_id: int) -> dict[str, Any] | None:
        cur = self.conn.execute(
            "SELECT * FROM api_tokens WHERE id = ?", (int(token_id),))
        row = cur.fetchone()
        return dict(row) if row else None

    def get_token_by_hash(self, token_hash: str) -> dict[str, Any] | None:
        cur = self.conn.execute(
            "SELECT * FROM api_tokens WHERE token_hash = ?", (str(token_hash),))
        row = cur.fetchone()
        return dict(row) if row else None

    def list_tokens(self, *, include_revoked: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM api_tokens"
        if not include_revoked:
            query += " WHERE revoked = 0"
        query += " ORDER BY id"
        return [dict(row) for row in self.conn.execute(query).fetchall()]

    def revoke_token(self, token_id: int) -> bool:
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE api_tokens SET revoked = 1 WHERE id = ? AND revoked = 0",
                (int(token_id),),
            )
            return cur.rowcount > 0

    def detach_tokens(self, instance: str) -> list[int]:
        """Revoke every token of ``instance`` and drop it from the pod's family.

        Returns the detached token ids.  Instances those tokens created keep
        ``created_by_token`` (for audit), but no later token of ``instance``
        owns them any more: they are left to the operator.
        """
        with self.transaction() as conn:
            ids = [int(row["id"]) for row in conn.execute(
                "SELECT id FROM api_tokens WHERE instance = ? AND detached = 0",
                (str(instance),),
            ).fetchall()]
            if ids:
                conn.execute(
                    "UPDATE api_tokens SET revoked = 1, detached = 1"
                    " WHERE instance = ? AND detached = 0",
                    (str(instance),),
                )
            return ids

    def count_children(self, token_id: int) -> int:
        cur = self.conn.execute(
            "SELECT COUNT(*) AS n FROM instances WHERE created_by_token = ?",
            (int(token_id),),
        )
        return int(cur.fetchone()["n"])

    def mark_created_by_token(self, name: str, token_id: int) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE instances SET created_by_token = ? WHERE name = ?",
                (int(token_id), str(name)),
            )

    # -- misc ----------------------------------------------------------
    def counts(self) -> dict[str, int]:
        out = {}
        for table in (
            "instances",
            "volumes",
            "volume_attachments",
            "gpu_leases",
            "operations",
        ):
            cur = self.conn.execute(f"SELECT COUNT(*) AS n FROM {table}")
            out[table] = int(cur.fetchone()["n"])
        return out
