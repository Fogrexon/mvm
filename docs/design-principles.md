# Design principles

English | [日本語](ja/design-principles.md) | [简体中文](zh-CN/design-principles.md)

## No hidden fallbacks

The code should be the simplest thing that is correct. A fallback that turns a
failure into a plausible-looking success is a bug: it removes the signal that
would have told us something broke. Do not add one.

In particular:

- Do not catch an exception just to continue with a guess. Either handle it
  with a deliberate, documented recovery, or propagate it to the caller.
- Do not keep two behaviours behind one flag (for example a "strict" and a
  "lenient" mode). Name the operation after what it does and make it do one
  thing.
- Do not keep compatibility leftovers for callers that no longer exist. If a
  command or route is removed, remove it everywhere, without an alias.
- `check=False` is only for commands where a non-zero exit is an expected
  outcome that the caller inspects, never for hiding a failure.

`tests/no_swallow_smoke.sh` counts `except Exception` occurrences, exception
handlers whose body is only `pass` (AST, not grep), and `check=False` sites in
`mvm/*.py`. The ceilings may go down; they may not go up. When a catch must
stay, write the reason in a comment next to it.

## The database is the source of truth

Ideally the database tracks every instance and nothing outside it is ever
shown as an mvm instance. A running instance with a `gpu_id` must hold a GPU lease
row; if the lease cannot be acquired, the operation fails rather than silently
continuing. `tests/invariants_smoke.sh` checks this after operations and
`tests/start_failure_smoke.sh` checks that a failed start leaves no lease.

## reconcile and prune are a safety net, not a routine

`mvm reconcile` is a manual diagnostic tool. It must not silently repair state
that the normal code path is responsible for, and it must not run on a timer.
Pruning is an explicit recovery action (`mvm reconcile --prune`), not a
periodic job and not a second command with its own API route.

## Do not require sudo on the caller

Operations that need host root (template baking) are performed by `mvm-api`,
which already runs as root. The caller uses the
operator socket's uid authentication or a scoped token; it must never need
`sudo` just to reach a root-side capability. Server-side bakes are
serialized and clean up bake/clone containers in a `finally` block.
