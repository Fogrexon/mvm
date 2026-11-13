"""Per-core CPU sampling for the mvm panel.

Proxmox's API only reports a node-wide average, so per-core truth has to come
from the host itself: this module reads ``/proc`` and ``/sys`` directly.  One
lazily-started daemon thread samples once a second, keeps a rolling history
(``HISTORY_COLUMNS`` samples, five minutes by default) and publishes a snapshot
that ``GET /v1/cpu`` hands out without doing any work of its own.

Only the node running the API can be sampled -- ``/proc/stat`` describes *that*
host, so ``GET /v1/cpu?node=<remote>`` is refused by the API rather than faked
from the cluster average.

Every read is defensive: an offline core, a missing ``cpufreq`` entry, an
unreadable ``/proc/<pid>`` file or a host without ``k10temp`` degrades to
``None`` or a shorter list.  Sampling never raises out of the thread.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Any

try:  # pragma: no cover - constants only, but keep the import side-effect free
    CLOCK_TICKS = int(os.sysconf("SC_CLK_TCK"))
except (AttributeError, ValueError, OSError):  # pragma: no cover
    CLOCK_TICKS = 100

try:  # pragma: no cover
    PAGE_SIZE = int(os.sysconf("SC_PAGE_SIZE"))
except (AttributeError, ValueError, OSError):  # pragma: no cover
    PAGE_SIZE = 4096

CPU_SYSFS = "/sys/devices/system/cpu"
PROC = "/proc"

#: Seconds between samples.  One second is the cadence the panel draws at; a
#: slower sampler would make the heatmap lie about when a core was busy.
SAMPLE_SECONDS = 1.0

#: Rolling window in samples (five minutes at 1 Hz).
HISTORY_COLUMNS = 300

#: Processes reported in the "busy threads" list.
PROC_LIMIT = 12

#: A core keeps the name of the last thread it ran for this long.  Long enough
#: that a quiet core still says what used it, short enough to forget.
CORE_OWNER_TTL = 8.0

#: Defensive cap: a pathological /proc (thousands of threads) must not turn
#: the sampler into a job of its own.
MAX_THREADS = 6000

#: /proc/stat column order (the first eight; guest/guest_nice are subsets of
#: user/nice and would double-count).
STAT_FIELDS = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")


def available() -> bool:
    """True when this host exposes the files the sampler needs."""

    return os.path.isfile(os.path.join(PROC, "stat"))


# -- raw readers ------------------------------------------------------------
def _read_stat() -> tuple[list[int] | None, dict[int, list[int]]]:
    """Return ``(aggregate counters, {core: counters})`` from ``/proc/stat``."""

    total: list[int] | None = None
    cores: dict[int, list[int]] = {}
    with open(os.path.join(PROC, "stat"), "rb") as handle:
        for raw in handle:
            if not raw.startswith(b"cpu"):
                break
            fields = raw.split()
            try:
                values = [int(value) for value in fields[1:9]]
            except ValueError:
                continue
            values += [0] * (8 - len(values))
            if fields[0] == b"cpu":
                total = values
            else:
                try:
                    cores[int(fields[0][3:])] = values
                except ValueError:
                    continue
    return total, cores


def _read_freqs() -> dict[int, int]:
    """Per-core current clock in MHz from cpufreq, when the kernel exposes it."""

    freqs: dict[int, int] = {}
    try:
        names = os.listdir(CPU_SYSFS)
    except OSError:
        return freqs
    for name in names:
        if not name.startswith("cpu") or not name[3:].isdigit():
            continue
        base = os.path.join(CPU_SYSFS, name, "cpufreq")
        for source in ("scaling_cur_freq", "cpuinfo_cur_freq"):
            try:
                with open(os.path.join(base, source), "rb") as handle:
                    khz = int(handle.read().strip() or b"0")
            except (OSError, ValueError):
                continue
            if khz > 0:
                freqs[int(name[3:])] = khz // 1000
                break
    return freqs


def _read_temperature() -> dict[str, Any] | None:
    """Package temperature from k10temp, if this host has one."""

    try:
        hwmons = sorted(os.listdir("/sys/class/hwmon"))
    except OSError:
        return None
    for hwmon in hwmons:
        base = os.path.join("/sys/class/hwmon", hwmon)
        try:
            with open(os.path.join(base, "name"), "rb") as handle:
                if handle.read().strip() not in (b"k10temp", b"coretemp", b"zenpower"):
                    continue
            labels = sorted(
                entry for entry in os.listdir(base)
                if entry.startswith("temp") and entry.endswith("_input")
            )
        except OSError:
            continue
        best: dict[str, Any] | None = None
        for entry in labels:
            try:
                with open(os.path.join(base, entry), "rb") as handle:
                    milli = int(handle.read().strip() or b"0")
            except (OSError, ValueError):
                continue
            label = entry.replace("_input", "")
            try:
                with open(os.path.join(base, label + "_label"), "rb") as handle:
                    label = handle.read().strip().decode("utf-8", "replace") or label
            except OSError:
                pass
            if milli <= 0:
                continue
            reading = {"label": label, "celsius": round(milli / 1000.0, 1)}
            # Prefer the package sensor ("Tctl" on k10temp, "Package id 0" on
            # coretemp); fall back to the first plausible reading.
            if "tctl" in label.lower() or "package" in label.lower():
                return reading
            best = best or reading
        if best:
            return best
    return None


def _read_load() -> dict[str, Any]:
    try:
        with open(os.path.join(PROC, "loadavg"), "rb") as handle:
            parts = handle.read().decode("ascii", "replace").split()
        one, five, fifteen = (float(part) for part in parts[:3])
        running = parts[3] if len(parts) > 3 else ""
        processes, _, threads = running.partition("/")
        return {
            "avg1": round(one, 2),
            "avg5": round(five, 2),
            "avg15": round(fifteen, 2),
            "running": int(processes or 0),
            "threads": int(threads or 0),
        }
    except (OSError, ValueError, IndexError):
        return {"avg1": 0.0, "avg5": 0.0, "avg15": 0.0, "running": 0, "threads": 0}


def _read_threads() -> dict[int, tuple[int, str, int, int]]:
    """Snapshot every thread: ``tid -> (cpu ticks, comm, last core, pid)``."""

    threads: dict[int, tuple[int, str, int, int]] = {}
    try:
        entries = os.listdir(PROC)
    except OSError:
        return threads
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        task_dir = os.path.join(PROC, entry, "task")
        try:
            tids = os.listdir(task_dir)
        except OSError:
            continue
        for tid_name in tids:
            if not tid_name.isdigit():
                continue
            try:
                with open(os.path.join(task_dir, tid_name, "stat"), "rb") as handle:
                    data = handle.read()
            except OSError:
                continue
            close = data.rfind(b")")
            if close < 0:
                continue
            try:
                comm = data[data.find(b"(") + 1:close].decode("utf-8", "replace")
                fields = data[close + 2:].split()
                ticks = int(fields[11]) + int(fields[12])
                core = int(fields[36])
            except (IndexError, ValueError):
                continue
            threads[int(tid_name)] = (ticks, comm, core, pid)
            if len(threads) >= MAX_THREADS:
                return threads
    return threads


def _read_process_meta(pid: int) -> tuple[int, str]:
    """``(rss bytes, command line)`` for one process, best effort."""

    rss = 0
    try:
        with open(os.path.join(PROC, str(pid), "statm"), "rb") as handle:
            rss = int(handle.read().split()[1]) * PAGE_SIZE
    except (OSError, ValueError, IndexError):
        pass
    cmdline = ""
    try:
        with open(os.path.join(PROC, str(pid), "cmdline"), "rb") as handle:
            raw = handle.read(4096)
        cmdline = " ".join(
            part.decode("utf-8", "replace") for part in raw.split(b"\0") if part
        )
    except OSError:
        pass
    return rss, cmdline


# -- delta maths ------------------------------------------------------------
def _fractions(prev: list[int] | None, cur: list[int]) -> dict[str, float] | None:
    """Turn two counter snapshots into user/system/irq/iowait fractions."""

    if prev is None or len(prev) != len(cur):
        return None
    deltas = [after - before for before, after in zip(prev, cur)]
    if any(delta < 0 for delta in deltas):  # counter reset / core readded
        return None
    total = sum(deltas)
    if total <= 0:
        return None
    user, nice, system, idle, iowait, irq, softirq, steal = deltas
    return {
        "usage": (total - idle - iowait) / total,
        "user": (user + nice) / total,
        "system": system / total,
        "irq": (irq + softirq) / total,
        "iowait": iowait / total,
        "steal": steal / total,
        "idle": (idle + iowait) / total,
        "ticks": float(total),
    }


# -- sampler ----------------------------------------------------------------
class CpuSampler:
    """One-second-per-core sampler with a rolling history."""

    def __init__(self, *, tick: float = SAMPLE_SECONDS, history: int = HISTORY_COLUMNS):
        self._tick = max(0.2, float(tick))
        self._history = max(1, int(history))
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._snapshot: dict[str, Any] | None = None
        self._rows: deque[list[int]] = deque(maxlen=self._history)
        self._totals: deque[list[int]] = deque(maxlen=self._history)
        self._stamps: deque[float] = deque(maxlen=self._history)
        self._prev_stat: tuple[list[int] | None, dict[int, list[int]]] | None = None
        self._prev_at = 0.0
        self._prev_threads: dict[int, tuple[int, str, int, int]] = {}
        self._core_owner: dict[int, tuple[str, int, float]] = {}
        #: Thread scanning is the only expensive part of a sample (~20 ms on a
        #: busy 32-thread host).  It only runs while a panel is actually asking
        #: for data; the cheap /proc/stat sample keeps the history warm either
        #: way, so opening the view shows the last few minutes immediately.
        self._watching_until = 0.0

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        """Start the background thread (idempotent) and prime one sample."""

        with self._start_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._prime()
            thread = threading.Thread(target=self._loop, name="mvm-cpu-sampler", daemon=True)
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self._tick):
            try:
                self._sample()
            except Exception:  # pragma: no cover - the thread must survive
                pass

    def _prime(self) -> None:
        """Take a first sample pair so the very first request has real numbers."""

        try:
            self._prev_stat = _read_stat()
            self._prev_at = time.monotonic()
            time.sleep(0.2)
            self._prev_threads = _read_threads()
            self._sample()
        except Exception:  # pragma: no cover - prime is best effort
            pass

    # -- sampling ----------------------------------------------------------
    def _sample(self) -> None:
        stamp = time.monotonic()
        previously = self._prev_stat
        try:
            current = _read_stat()
        except OSError:
            return
        elapsed = stamp - self._prev_at
        if previously is None or elapsed <= 0.05:
            self._prev_stat = current
            self._prev_at = stamp
            return

        prev_total, prev_cores = previously
        cur_total, cur_cores = current
        total = _fractions(prev_total, cur_total) if cur_total is not None else None
        freqs = _read_freqs()
        load = _read_load()
        temperature = _read_temperature()

        threads: dict[int, tuple[int, str, int, int]] = {}
        procs: list[dict[str, Any]] = []
        owners: dict[int, tuple[str, int, float]] = {}
        if stamp < self._watching_until:
            threads = _read_threads()
            procs, owners = self._diff_threads(threads, elapsed)

        now = time.time()
        self._core_owner = {
            core: entry
            for core, entry in {**self._core_owner, **owners}.items()
            if now - entry[2] <= CORE_OWNER_TTL
        }

        cores: list[dict[str, Any]] = []
        for index in sorted(cur_cores):
            split = _fractions(prev_cores.get(index), cur_cores[index])
            freq = freqs.get(index)
            owner = self._core_owner.get(index)
            cores.append(
                {
                    "id": index,
                    "usage": round(split["usage"], 4) if split else 0.0,
                    "user": round(split["user"], 4) if split else 0.0,
                    "system": round(split["system"], 4) if split else 0.0,
                    "irq": round(split["irq"], 4) if split else 0.0,
                    "iowait": round(split["iowait"], 4) if split else 0.0,
                    "steal": round(split["steal"], 4) if split else 0.0,
                    "freq_mhz": freq,
                    "proc": owner[0] if owner else None,
                    "pid": owner[1] if owner else None,
                }
            )

        known = [core["freq_mhz"] for core in cores if core["freq_mhz"]]
        snapshot = {
            "at": time.time(),
            "sampled_at": now,
            "elapsed_ms": int(round(elapsed * 1000)),
            "core_count": len(cores),
            "cores": cores,
            "total": {
                "usage": round(total["usage"], 4) if total else 0.0,
                "user": round(total["user"], 4) if total else 0.0,
                "system": round(total["system"], 4) if total else 0.0,
                "irq": round(total["irq"], 4) if total else 0.0,
                "iowait": round(total["iowait"], 4) if total else 0.0,
                "steal": round(total["steal"], 4) if total else 0.0,
                "core_count": len(cores),
                "freq_mhz": int(sum(known) / len(known)) if known else None,
                "freq_mhz_max": max(known) if known else None,
            },
            "load": load,
            "temperature": temperature,
            "procs": procs,
        }

        with self._lock:
            self._snapshot = snapshot
            self._rows.append([int(round(core["usage"] * 100)) for core in cores])
            self._totals.append(
                [
                    int(round((total["usage"] if total else 0.0) * 100)),
                    int(round((total["iowait"] if total else 0.0) * 100)),
                    int(round((total["irq"] if total else 0.0) * 100)),
                ]
            )
            self._stamps.append(now)
            self._prev_stat = current
            self._prev_at = stamp
            self._prev_threads = threads

    def _diff_threads(
        self, threads: dict[int, tuple[int, str, int, int]], elapsed: float
    ) -> tuple[list[dict[str, Any]], dict[int, tuple[str, int, float]]]:
        """Busiest processes since the previous sample, plus per-core owners."""

        if elapsed <= 0:
            return [], {}
        per_pid: dict[int, dict[str, Any]] = {}
        owners: dict[int, tuple[str, int, float]] = {}
        core_best: dict[int, float] = {}
        stamp = time.time()
        for tid, (ticks, comm, core, pid) in threads.items():
            before = self._prev_threads.get(tid)
            if before is None:
                continue
            delta = ticks - before[0]
            if delta <= 0:
                continue
            cpu = delta / (CLOCK_TICKS * elapsed)
            entry = per_pid.get(pid)
            if entry is None:
                entry = {"pid": pid, "comm": comm, "cpu": 0.0, "core": core, "threads": 0}
                per_pid[pid] = entry
            entry["cpu"] += cpu
            entry["threads"] += 1
            if cpu > entry.get("_top", 0.0):
                entry["_top"] = cpu
                entry["comm"] = comm
                entry["core"] = core
            # Keep the busiest thread seen on this core in this window.
            if cpu > core_best.get(core, -1.0):
                core_best[core] = cpu
                owners[core] = (comm, pid, stamp)

        best = sorted(per_pid.values(), key=lambda item: item["cpu"], reverse=True)[:PROC_LIMIT]
        procs: list[dict[str, Any]] = []
        for entry in best:
            rss, cmdline = _read_process_meta(entry["pid"])
            procs.append(
                {
                    "pid": entry["pid"],
                    "comm": entry["comm"],
                    "cmdline": cmdline,
                    "cpu": round(entry["cpu"], 3),
                    "threads": entry["threads"],
                    "core": entry["core"],
                    "rss": rss,
                }
            )
        return procs, owners

    # -- published snapshot ------------------------------------------------
    def latest(self, *, history: bool = True) -> dict[str, Any]:
        """Return the newest sample, optionally with the rolling history."""

        self.start()
        self._watching_until = time.monotonic() + 15.0
        with self._lock:
            snapshot = self._snapshot
            if snapshot is None:
                payload: dict[str, Any] = {
                    "at": time.time(),
                    "core_count": 0,
                    "cores": [],
                    "total": {"usage": 0.0, "core_count": 0, "freq_mhz": None},
                    "load": _read_load(),
                    "temperature": None,
                    "procs": [],
                    "elapsed_ms": 0,
                }
            else:
                payload = dict(snapshot)
                payload["cores"] = [dict(core) for core in snapshot["cores"]]
                payload["total"] = dict(snapshot["total"])
                payload["procs"] = [dict(proc) for proc in snapshot["procs"]]
            if history:
                rows = list(self._rows)
                totals = list(self._totals)
                stamps = list(self._stamps)
                cores = [list(column) for column in zip(*rows)] if rows else []
                payload["history"] = {
                    "step_ms": int(round(self._tick * 1000)),
                    "columns": len(rows),
                    "cores": cores,
                    "total": [row[0] for row in totals],
                    "iowait": [row[1] for row in totals],
                    "irq": [row[2] for row in totals],
                    "started_at": stamps[0] if stamps else None,
                }
        return payload


_SAMPLER: CpuSampler | None = None
_SAMPLER_LOCK = threading.Lock()


def sampler() -> CpuSampler:
    """Process-wide sampler, started on first use."""

    global _SAMPLER
    with _SAMPLER_LOCK:
        if _SAMPLER is None:
            _SAMPLER = CpuSampler()
        return _SAMPLER


def snapshot(*, history: bool = True) -> dict[str, Any]:
    """Convenience wrapper used by the API endpoint."""

    return sampler().latest(history=history)
