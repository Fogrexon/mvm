#!/usr/bin/env python3
"""Run the language-independent conformance cases against the real API handler.

    python3 sdk/python/tests/conformance.py REPO
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mvm_client import MvmClient  # noqa: E402


def wait_info(path: Path, proc: subprocess.Popen[bytes]) -> dict[str, Any]:
    deadline = time.time() + 20
    while time.time() < deadline:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                pass
        if proc.poll() is not None:
            detail = proc.stderr.read().decode("utf-8", "replace")
            raise SystemExit(f"harness exited with {proc.returncode}: {detail}")
        time.sleep(0.05)
    raise SystemExit("harness did not start in 20s")


def plain(value: Any) -> Any:
    if hasattr(value, "as_dict"):
        return value.as_dict()
    if isinstance(value, list):
        return [plain(item) for item in value]
    return value


def check(cond: bool, message: str) -> None:
    if not cond:
        raise AssertionError(message)


def run_case(client: MvmClient, case: dict[str, Any], limited: MvmClient) -> None:
    call = case["call"]
    kwargs = dict(call.get("kwargs") or {})
    stdin = None
    if "stdin_b64" in kwargs:
        stdin = base64.b64decode(kwargs.pop("stdin_b64"))
        kwargs["stdin"] = stdin

    target = client if case.get("auth") != "limited" else limited
    obj: Any = target
    for part in call["method"].split("."):
        obj = getattr(obj, part)

    expect = case["expect"]
    try:
        value = plain(obj(*call.get("args", []), **kwargs))
    except Exception as exc:  # noqa: BLE001 - conformance checks the error type
        wanted = expect.get("error")
        check(wanted is not None,
              f"{case['name']}: unexpected {type(exc).__name__}: {exc}")
        check(type(exc).__name__ == wanted["type"],
              f"{case['name']}: error type {type(exc).__name__} != {wanted['type']}"
              f" ({exc!r})")
        check(int(getattr(exc, "status", -1)) == int(wanted["status"]),
              f"{case['name']}: error status {getattr(exc, 'status', None)}"
              f" != {wanted['status']}")
        if "code" in wanted:
            check(getattr(exc, "code", None) == wanted["code"],
                  f"{case['name']}: code {getattr(exc, 'code', None)!r}"
                  f" != {wanted['code']!r}")
        if "message_contains" in wanted:
            check(wanted["message_contains"] in str(exc),
                  f"{case['name']}: message {str(exc)!r} does not contain"
                  f" {wanted['message_contains']!r}")
        return

    if "error" in expect:
        raise AssertionError(
            f"{case['name']}: expected {expect['error']['type']}, got {value!r}")
    subject = value[0] if expect.get("list") else value
    check(isinstance(subject, dict), f"{case['name']}: expected an object, got {subject!r}")
    for key in expect.get("keys", []):
        check(key in subject, f"{case['name']}: missing key {key!r}")
    for key, wanted in expect.get("equals", {}).items():
        check(subject.get(key) == wanted,
              f"{case['name']}: {key}={subject.get(key)!r} != {wanted!r}")
    for key, wanted in expect.get("extra_equals", {}).items():
        check(subject.get("extra", {}).get(key) == wanted,
              f"{case['name']}: extra[{key!r}] was not preserved")
    if expect.get("stdout_md5_of_stdin"):
        digest = hashlib.md5(stdin).hexdigest()  # noqa: S324 - test vector
        check(str(subject.get("stdout", "")).split()[0] == digest,
              f"{case['name']}: stdout is not md5 of the stdin payload")


def main() -> int:
    repo = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parents[2]
    contract = repo / "sdk" / "contract"
    cases_dir = contract / "conformance"
    info_path = contract / "harness-info.json"
    info_path.unlink(missing_ok=True)
    proc = subprocess.Popen(
        [sys.executable, str(contract / "harness.py"), str(repo), str(info_path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    try:
        info = wait_info(info_path, proc)
        client = MvmClient(base_url=info["base_url"], token=info["token"],
                           check=False)
        limited = MvmClient(base_url=info["base_url"],
                            token=info["limited_token"], check=False)

        count = 0
        for path in sorted(cases_dir.glob("*.json")):
            case = json.loads(path.read_text(encoding="utf-8"))
            run_case(client, case, limited)
            count += 1
            print(f"ok {count:02d} - {case['name']}")
        print(f"\nPython: {count} conformance cases passed")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        info_path.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (AssertionError, SystemExit) as exc:
        if isinstance(exc, AssertionError):
            print(f"FAIL: {exc}", file=sys.stderr)
            raise SystemExit(1)
        raise
