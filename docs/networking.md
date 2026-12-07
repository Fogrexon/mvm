# Networking and exposure

English | [日本語](ja/networking.md) | [简体中文](zh-CN/networking.md)

Every instance gets a bridged interface on `network.bridge` (`vmbr0`) and an
address (DHCP, `--ip`, or the static pool). instances talk to each other over that
bridge; mvm adds names on top of it, and one operator-controlled way out:

### Names (`/etc/hosts`)

`mvm dns sync` writes one managed block into every running managed guest:

```
# >>> mvm names (managed by mvm, edits are overwritten) >>>
10.0.0.31	dsh-llm dsh-llm.mvm
10.0.0.32	dsh-cast dsh-cast.mvm
# <<< mvm names <<<
```

- `mvm dns ls` prints the name -> address map (static `--ip` first, otherwise
  what the guest reports via `hostname -I`).
- `mvm dns sync [INSTANCE]` rewrites the block; `create` and `start` refresh it
  automatically, and a manual `reconcile --fix` keeps it current.
- The block is delimited, so everything else in `/etc/hosts` survives. A guest
  never names itself, and stopped guests are skipped.
- Both `<name>` and `<name>.mvm` resolve, so `curl http://dsh-cast:7861` works
  from any other instance.

No DNS server, resolver change or daemon is involved.

### Interactive console (`mvm enter`)

`mvm enter` hands your own terminal to `pct enter` inside the guest - one
interactive shell, no session that outlives it:

```
client ──terminal fds (SCM_RIGHTS) over the operator socket──► mvm-api
                                                                  │ pty
                                                                  ▼
                                                     pct enter in the guest
```

- `mvm enter instance` (or its alias `mvm shell`) starts one console and returns
  its exit code. Run it again and you get a new shell; nothing is kept alive
  between runs.
- The daemon receives the caller's stdin/stdout/stderr with `SCM_RIGHTS`, runs
  `pct enter` on a pty and relays both directions (window size changes
  included), so no bytes are proxied and there is no extra latency.
- The console is operator-socket only (file descriptors cannot cross TCP); over
  TCP use `mvm exec`. The `guest.enter` call is recorded in the operations log.
- Closing the terminal, exiting the shell or restarting `mvm-api` ends the
  console.
- `mvm enter --dry-run` only resolves the guest and prints the `pct enter` argv.

### Published ports (`mvm expose`)

An operator gives an instance port a stable address on the host; the listener
re-resolves the guest address for every connection, so a recreated instance keeps
its published port:

```bash
mvm expose add dsh-cast 7861 --bind 127.0.0.1               # -> 127.0.0.1:17000
mvm expose add dsh-llm  8080 --bind 10.0.0.9 --as 18080     # pick the port yourself
mvm expose ls                                               # PUBLISHED-AT -> ROUTES-TO, guest ip
mvm expose rm dsh-cast-7861
```

- `--bind` is required and names who may reach the listener: `127.0.0.1` for a
  proxy on the host, or a host address on an outside network to publish it
  there. There is no default, and `0.0.0.0` (and any IPv6 address) is refused.
- **mvm adds no firewall or NAT rule.** An exposure only opens a socket on the
  host; whether other machines can reach it is decided by the host's own
  network and firewall. For traffic leaving the host, put a gateway instance in
  front.
- Instances do not need an exposure to reach each other: `dsh-cast:7861` through
  the managed `/etc/hosts` block works directly.
- Ports are allocated from `api.expose.range` (default `17000-17999`).
- Exposures are stored in the database and restored when `mvm-api` starts;
  `mvm destroy` removes an instance's exposures.
- Operator only. An agent token cannot publish a port: choosing which host
  address to open is a decision about the host's network, not the instance.

Typical layout:

```
instance-a ──► dsh-cast:7861          (names, direct)
host proxy ──► 127.0.0.1:17000        (mvm expose, stable across instance recreation)
outside ──► gateway instance (Caddy) ──► instance addresses   (the only public thing)
```
