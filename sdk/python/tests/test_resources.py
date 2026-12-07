"""Resource wiring for routes that the shared conformance cases do not cover.

Run with::

    PYTHONPATH=sdk/python/src python3 -m unittest discover -s sdk/python/tests
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mvm_client import MvmClient, MvmUnsupportedError, Template  # noqa: E402


class Recorder:
    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def __call__(self, method: str, path: str, **kwargs: Any) -> Any:
        self.calls.append((method, path, kwargs))
        return self.reply


class ResourceWiringTests(unittest.TestCase):
    def client(self, reply: Any) -> tuple[MvmClient, Recorder]:
        client = MvmClient(base_url="http://example.invalid", check=False)
        recorder = Recorder(reply)
        client.request = recorder  # type: ignore[method-assign]
        return client, recorder

    def test_templates_list_uses_the_cache_route(self) -> None:
        client, recorder = self.client({
            "templates": [{"name": "a.tar.zst", "path": "/cache/a.tar.zst",
                           "size_bytes": 7, "future": "kept"}],
        })
        rows = client.templates.list()
        self.assertEqual(recorder.calls[0][0:2], ("GET", "/v1/templates"))
        self.assertEqual(recorder.calls[0][2]["timeout"], 120.0)
        self.assertIsInstance(rows[0], Template)
        self.assertEqual(rows[0].name, "a.tar.zst")
        self.assertEqual(rows[0].extra["future"], "kept")

    def test_template_build_sends_the_builtin_source_and_long_deadline(self) -> None:
        client, recorder = self.client({
            "name": "mvm-desktop.tar.zst", "path": "/cache/mvm-desktop.tar.zst",
            "size_bytes": 9, "bake_vmid": 200, "clone_vmid": 201,
        })
        result = client.templates.build("desktop", name="mvm-desktop.tar.zst")
        method, path, kwargs = recorder.calls[0]
        self.assertEqual((method, path), ("POST", "/v1/templates/build"))
        self.assertEqual(kwargs["body"], {
            "name": "mvm-desktop.tar.zst",
            "source": {"kind": "builtin", "template": "desktop"},
        })
        self.assertEqual(kwargs["timeout"], 3600.0)
        self.assertEqual(result.bake_vmid, 200)

    def test_operators_routes(self) -> None:
        client, recorder = self.client({"operators": []})
        client.operators.list()
        client.operators.add("alice")
        client.operators.remove("alice")
        self.assertEqual(
            [(method, path) for method, path, _ in recorder.calls],
            [("GET", "/v1/operators"),
             ("POST", "/v1/operators"),
             ("DELETE", "/v1/operators/alice")],
        )
        self.assertEqual(recorder.calls[1][2]["body"], {"user": "alice"})

    def test_reconcile_carries_the_prune_flag(self) -> None:
        client, recorder = self.client({"ok": True})
        client.reconcile(fix=True, prune=True)
        self.assertEqual(recorder.calls[0][0:2], ("POST", "/v1/reconcile"))
        self.assertEqual(recorder.calls[0][2]["body"],
                         {"fix": True, "prune": True})

    def test_console_is_an_explicit_unsupported_error(self) -> None:
        client, recorder = self.client({})
        with self.assertRaises(MvmUnsupportedError) as caught:
            client.console("pod")
        self.assertEqual(caught.exception.code, "unsupported")
        self.assertEqual(recorder.calls, [])

    def test_removed_routes_have_no_wrapper(self) -> None:
        client, _ = self.client({})
        self.assertFalse(hasattr(client, "guests"))
        self.assertFalse(hasattr(client, "prune"))

    def test_names_are_one_encoded_path_segment(self) -> None:
        client, recorder = self.client({})
        client.instances.destroy("pod?force=true#", dry_run=True)
        method, path, kwargs = recorder.calls[0]
        self.assertEqual(path, "/v1/instances/pod%3Fforce%3Dtrue%23")
        self.assertEqual(kwargs["params"]["dry_run"], "true")
        client.volumes.detach("a/b")
        self.assertEqual(recorder.calls[1][1], "/v1/volumes/a%2Fb/detach")

    def test_restart_is_not_retried_but_start_is(self) -> None:
        client, recorder = self.client({"name": "pod"})
        client.instances.start("pod")
        client.instances.restart("pod")
        self.assertTrue(recorder.calls[0][2]["idempotent"])
        self.assertFalse(recorder.calls[1][2]["idempotent"])

    def test_model_fields_follow_the_api_names(self) -> None:
        from mvm_client.models import Exposure, Instance, Operation, Volume
        inst = Instance.from_dict({"name": "p", "gpu_id": "n:g", "created_at": "t"})
        self.assertEqual((inst.gpu, inst.created), ("n:g", "t"))
        self.assertEqual(inst.extra["gpu_id"], "n:g")
        op = Operation.from_dict({"id": 1, "ts": "t", "result": "ok"})
        self.assertEqual((op.time, op.status), ("t", "ok"))
        self.assertEqual(Exposure.from_dict({"listen_address": "a"}).address, "a")
        vol = Volume.from_dict({"path": "/v", "attached_to": ["p"]})
        self.assertEqual((vol.host_path, vol.instances), ("/v", ["p"]))

    def test_instances_get_flattens_the_inspect_payload(self) -> None:
        client, _ = self.client({"instance": {"name": "p", "vmid": 3},
                                 "state": "running", "live": None})
        inst = client.instances.get("p")
        self.assertEqual((inst.name, inst.vmid, inst.state), ("p", 3, "running"))


class RetryTests(unittest.TestCase):
    def test_a_5xx_is_retried_for_get_but_not_for_post(self) -> None:
        client = MvmClient(base_url="http://example.invalid", check=False)
        replies = [(500, b'{"error":"database is locked"}'), (200, b'{"ok":1}')]
        sent: list[str] = []

        def fake_send(method: str, *_args: Any) -> tuple[int, bytes]:
            sent.append(method)
            return replies.pop(0)

        client._send = fake_send  # type: ignore[method-assign]
        import mvm_client.client as client_mod
        client_mod.time.sleep = lambda _s: None  # type: ignore[assignment]
        self.assertEqual(client.request("GET", "/v1/x"), {"ok": 1})
        self.assertEqual(sent, ["GET", "GET"])
        replies[:] = [(500, b'{"error":"boom"}')]
        from mvm_client import MvmError
        with self.assertRaises(MvmError) as caught:
            client.request("POST", "/v1/x", body={})
        self.assertEqual(caught.exception.status, 500)
        self.assertEqual(sent, ["GET", "GET", "POST"])

    def test_a_non_json_error_page_keeps_its_status(self) -> None:
        client = MvmClient(base_url="http://example.invalid", check=False)
        client._send = lambda *_a: (502, b"<html>Bad Gateway</html>")  # type: ignore
        from mvm_client import MvmError
        with self.assertRaises(MvmError) as caught:
            client.request("POST", "/v1/x", body={})
        self.assertEqual(caught.exception.status, 502)


if __name__ == "__main__":
    unittest.main()
