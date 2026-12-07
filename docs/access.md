# Access model

English | [日本語](ja/access.md) | [简体中文](zh-CN/access.md)

Who may do what, and how they prove it:

| Caller | Transport | Credential | Rights |
| --- | --- | --- | --- |
| root, or a user in `/etc/mvm/operators` (or `api.socket_groups`) on the host | `/run/mvm/mvm.sock` | none - the kernel reports the uid (`SO_PEERCRED`) | operator (everything) |
| a script / the web panel / a remote mvm | TCP `api.host:api.port` | admin token (`/etc/mvm/token`, root 0600) | operator |
| an agent inside a guest | TCP `api.agent_host:api.port` | scoped agent token | what the token allows ([Agent tokens](agent-tokens.md)) |

There is nothing to join and nothing to log out of. `deploy.sh` records the
user who ran it; after that:

```bash
mvm token whoami            # kind=admin via=socket uid=... user=alice
mvm ls && mvm enter dev1    # no sudo, no group, no re-login

mvm operator ls             # who is allowed right now
mvm operator add bob        # ... or: sudo mvm operator add bob
mvm operator rm bob         # effective immediately
```

Why this instead of a `docker`-style group:

* **No group means no re-login.** A group is only read at login, so a fresh
  grant seems broken until the user logs out and back in, and every new machine
  needs `groupadd` + `usermod`. Here the daemon reads one small text file per
  request, so `mvm operator add` works in the current shell, on every machine,
  without touching `/etc/group`.
* **Auditable and copyable.** `/etc/mvm/operators` is one name per line next to
  the config; it goes into your provisioning (Ansible, cloud-init, a dotfiles
  script) as a file, not as a side effect of running `usermod`.
* **Groups still work** if you want them: `api.socket_groups: [mvm]` accepts
  members of those groups too (checked against the account database, so
  `gpasswd -d` is immediate). `socket_mode: '0660'` makes the socket file itself
  the gate instead.

Design notes:

* **Being listed is equivalent to the admin token.** An operator can exec as
  root inside any guest, attach host directories under the volume roots and
  pass GPUs through. Only add people you would give root on a guest.
* **The socket is connectable but not usable by everyone.** `api.socket_mode:
  '0666'` lets any local user *connect* - authorisation happens per request and
  a rejected peer gets 403 and is closed. That is the same exposure as the
  loopback TCP port, which every local user can already reach (and is refused
  without a token). Set `0660` if you prefer the filesystem to gate it too.
* **Nothing needs `direct` mode any more.** Every command goes through the API:
  `logs` is `POST /v1/logs`, `token issue --install` / `token install-cli` are
  done by the daemon, and the interactive
  console (`mvm enter`/`shell`) hands the caller's terminal to the daemon with
  `SCM_RIGHTS`, which runs `pct enter` on a pty it relays (resizes are relayed,
  exit codes come back). `--mode direct` remains as a break-glass path **for
  root only** when the API is down; a non-root user gets the precise reason
  instead (API not running, or not listed as an operator).
* **Audit.** Every mutating request is logged in the `mvm-api` journal with its
  caller (`by uid=1000(alice) via socket`, `by token #12 (worker)`); the console
  records `guest.enter` in the operations log.
* **Agents never get the socket.** A guest has no path to `/run/mvm`, its
  installed CLI config pins `socket: ''`, and agent tokens cannot reach the
  console or operator routes at all.
