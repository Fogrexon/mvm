"""Generate sdk/contract/routes.json from mvm/api.py.

The route table is the contract both SDKs copy. It is generated, never
hand-written, so a new route in ``Api._register_routes()`` shows up as a diff
in the SDK repository on the same commit.

    python3 scripts/gen-contract.py            # write sdk/contract/routes.json
    python3 scripts/gen-contract.py --check    # exit 1 if the file is stale
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = ROOT / "mvm" / "api.py"
TARGET = ROOT / "sdk" / "contract" / "routes.json"

#: ``routes.add("GET", r"/v1/health", self.health)`` and the rf-string variant.
_SIGNATURE = re.compile(
    r'routes\.add\(\s*"(?P<method>[A-Z]+)",\s*r[f]?"(?P<path>[^"]+)"\s*,\s*self\.(?P<handler>\w+)',
    re.S,
)

#: Regex fragments the API uses in place of a literal. The SDK surface uses a
#: readable placeholder instead, one per fragment, so both languages can build
#: the same path helper from the same table.
_FRAGMENTS = {
    r"(?P<name>{_REF})": None,  # resolved below: needs the _REF definition
    r"(?P<token_id>\d+)": "{token_id}",
    r"(?P<session>{_REF})": "{session}",
    r"(?P<provider>[a-z0-9][a-z0-9_-]{0,31})": "{provider}",
    r"(?P<user>[A-Za-z0-9_.@-]{1,64}|\d+)": "{user}",
    r"(?P<action>start|stop|restart)": "{action}",
    r"(?P<action>attach|detach)": "{action}",
    r"(?P<action>start|stop)": "{action}",
    r"(?P<action>publish|unpublish)": "{action}",
}

#: Which action ``tokens.classify`` requires, keyed by "METHOD path". Routes not
#: listed are readable with any token (``any``) or resolved from the handler.
_AUTH = {
    "POST /v1/instances": "create",
    "DELETE /v1/instances/{name}": "delete-own",
    "POST /v1/exec": "exec",
    "POST /v1/instances/{name}/exec": "exec",
    "POST /v1/logs": "logs",
    "POST /v1/instances/{name}/agent": "tokens",
    "POST /v1/instances/{name}/gpu-mode": "create",
    "POST /v1/volumes": "volumes",
    "POST /v1/volumes/adopt": "volumes",
    "DELETE /v1/volumes/{name}": "volumes",
    "POST /v1/volumes/{name}/attach": "volumes",
    "POST /v1/volumes/{name}/detach": "volumes",
    "POST /v1/exposures": "expose",
    "DELETE /v1/exposures/{name}": "expose",
    "POST /v1/update": "update",
    "GET /v1/templates": "read",
    "POST /v1/templates/build": "templates",
    "GET /v1/update": "read",
    "POST /v1/tokens": "tokens-admin",
    "DELETE /v1/tokens/{token_id}": "tokens-admin",
    "POST /v1/console": "operator-socket",
    "POST /v1/sessions": "operator-socket",
    "DELETE /v1/sessions/{session}": "operator-socket",
    "POST /v1/sessions/{session}/attach": "operator-socket",
    "GET /v1/sessions": "operator-socket",
    "POST /v1/reconcile": "operator-socket",
    "POST /v1/prune": "operator-socket",
    "GET /v1/operators": "operator-socket",
    "POST /v1/operators": "operator-socket",
    "DELETE /v1/operators/{user}": "operator-socket",
}



def _ref_pattern(source: str) -> str:
    """The ``_REF`` regex the API substitutes into its instance/volume routes."""
    match = re.search(r'^_REF\s*=\s*r?"(?P<value>[^"]+)"', source, re.M)
    if not match:
        raise SystemExit("cannot find _REF in mvm/api.py")
    return match.group("value")


def normalise(raw: str, ref: str) -> str:
    """Turn an API regex into the placeholder form the SDKs build paths from."""
    path = raw
    for fragment, placeholder in _FRAGMENTS.items():
        if placeholder is None:
            path = path.replace(fragment, "{name}")
        else:
            path = path.replace(fragment, placeholder)
    # An unsubstituted _REF (e.g. ``{_REF}`` used bare) resolves to a name too.
    path = path.replace("{" + ref + "}", "{name}")
    return path


def collect() -> dict:
    source = API.read_text(encoding="utf-8")
    ref = _ref_pattern(source)
    routes = []
    for match in _SIGNATURE.finditer(source):
        method = match.group("method")
        raw = match.group("path")
        if not raw.startswith("/"):
            raw = "/" + raw
        path = normalise(raw, ref)
        key = f"{method} {path}"
        routes.append(
            {
                "method": method,
                "path": path,
                "handler": match.group("handler"),
                "auth": _AUTH.get(key, "any"),
            }
        )
    routes.sort(key=lambda row: (row["path"], row["method"]))
    return {
        "_comment": (
            "Generated from mvm/api.py routes.add() by scripts/gen-contract.py."
            " Do not edit by hand."
        ),
        "api": "/v1",
        "routes": routes,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true",
                        help="exit 1 when sdk/contract/routes.json is stale")
    args = parser.parse_args()

    payload = collect()
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if args.check:
        current = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
        if current != text:
            print("sdk/contract/routes.json is stale; run scripts/gen-contract.py",
                  file=sys.stderr)
            return 1
        print(f"routes.json ok ({len(payload['routes'])} routes)")
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(text, encoding="utf-8")
    print(f"wrote {TARGET} ({len(payload['routes'])} routes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
