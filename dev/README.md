# mvm development container

A dedicated, long-lived LXC for developing mvm itself: it holds a checkout of
this repository and can install that checkout on the Proxmox node it runs on,
which is exactly what `deploy.sh` does.

```
 host (Proxmox node)                        guest `mvm-dev`
 ───────────────────                        ────────────────
 /mnt/volumes/mvm-dev/src  ──bind──▶  /workspace/src        the checkout
 /mnt/volumes/mvm-dev/deploy ─bind──▶ /workspace/deploy     socket + helpers
 /opt/mvm                              (written by deploy.sh)
 /etc/mvm, /usr/local/bin, systemd     (written by deploy.sh)
        ▲
        │  mvm-dev-deployd (root)  ◀── unix socket ──  mvm-dev-deploy
        └── runs `bash /mnt/volumes/mvm-dev/src/deploy.sh --restart`
```

The guest is an ordinary **unprivileged** mvm instance. It can create and
destroy its own child containers, but it has no host root, no bind mount of
`/opt/mvm`, and no access to other pods. The only privileged operation it can
trigger is `deploy.sh` from its own checkout, through a small root daemon whose
entire surface is that one command.

## Why not a privileged container with `/opt/mvm` mounted?

That works, but it hands the guest the host's root filesystem, systemd and
`/etc/mvm` (including the admin token) permanently. Deploying already means
"root on this node" the moment the package is installed - mvm-api runs as
root - so the daemon does not reduce the *effective* power; it makes the
escalation explicit, single-purpose and easy to audit (`journalctl -u
mvm-dev-deployd`), and keeps the container itself unprivileged. If you would
rather have the direct-mount variant, it is a small change to `setup.sh`:
create with a `unprivileged: false` profile and add `--mp0 /opt/mvm,mp=/opt/mvm`
plus a bind of the host's systemd sockets.

## Quick start

```bash
sudo dev/host/setup.sh            # create or repair everything (idempotent)
sudo mvm enter mvm-dev            # shell in the guest
```

Inside the guest:

```bash
cd /workspace/src
mvm-dev ls                        # run the checkout against the host API
mvm-dev-check                     # the CI gates that do not need Proxmox
mvm-dev-deploy --dry-run          # what deploy.sh would change on the host
mvm-dev-deploy                    # install the checkout + restart services
```

`mvm-dev-deploy status` compares the checkout with `/opt/mvm`:

```
source     /workspace/src  0.7.2 (a1b2c3d)
installed  /opt/mvm/mvm    0.7.2
```

## What is inside

| path | purpose |
| --- | --- |
| `/workspace/src` | the checkout (host: `/mnt/volumes/mvm-dev/src`) |
| `/workspace/deploy` | guest helpers, deploy socket, git/gh material |
| `/usr/local/bin/mvm` | the release CLI installed by the host (talks to mvm-api) |
| `/usr/local/bin/mvm-dev` | the same CLI entry point, but `PYTHONPATH=/workspace/src` |
| `/usr/local/bin/mvm-dev-deploy` | client for the host-side deploy agent |
| `/usr/local/bin/mvm-dev-check` | compile/import/CLI/smoke-test gate |
| `/etc/mvm/agent-token` | scoped token: this pod + children it creates |

The token has `inspect,exec,start,stop,restart,logs,create,delete,tokens`,
`templates` (build an LXC template from an OCI image, `mvm-dev space
image-build`) and `update` (install a release over `/opt/mvm`, `mvm-dev
update`) - the latter two run with the API's node root, exactly like
`mvm-dev-deploy` already does for this checkout. It may spawn
`lightweight`/`standard` children (max 4, names must start with `mvm-dev-`) and
nothing else. It cannot touch the other pods on the node, and it cannot
create/exec/delete Cua Spaces (that would be the broader `spaces` action).

## Daily loop

```bash
# inside mvm-dev
cd /workspace/src
git switch -c feature/x         # or work on the seeded working tree
$EDITOR mvm/cli.py
mvm-dev-check                   # fast local gate
mvm-dev ls                      # try the client against the live API
mvm-dev space images            # the template cache (read-only)
mvm-dev space image-build ghcr.io/trycua/linux:24.04   # OCI image -> template
mvm-dev update --check          # is there a newer release than /opt/mvm?
mvm-dev-deploy --dry-run        # sanity-check the install plan
mvm-dev-deploy                  # ship it to /opt/mvm, restart mvm-api
```

`deploy.sh` runs from the checkout, so `git` and the working tree are the only
state. To get changes back to the host checkout:

```bash
cd /workspace/src && git push origin HEAD     # gh credential is preconfigured
# on the host
cd ~/mvm-src && git pull
```

The volume is seeded once from the host checkout (working tree included, so
uncommitted work carries over). Re-seeding is destructive:

```bash
sudo dev/host/setup.sh --reseed
```

## Deploy agent

`dev/host/mvm-dev-deployd.py` runs as root on the node
(`mvm-dev-deployd.service`) and listens on
`/mnt/volumes/mvm-dev/deploy/deploy.sock`. It accepts two JSON-line actions:

* `status` - source vs installed version/commit
* `deploy` - runs `<src>/deploy.sh` with at most `--restart` and `--dry-run`

Only uid 0 and the volume owner (`volume_uid`, 100000 by default) may connect.
No part of the request becomes argv, so the guest cannot turn it into a shell;
the worst it can do is deploy the checkout it already owns - which is the
feature.

Logs:

```bash
sudo journalctl -u mvm-dev-deployd -f
sudo systemctl status mvm-dev-deployd
```

## Troubleshooting

| symptom | check |
| --- | --- |
| `cannot reach /workspace/deploy/deploy.sock` | `sudo systemctl status mvm-dev-deployd` on the host |
| `uid ... may not deploy` | the volume was adopted with a different `volume_uid`; fix `MVM_DEV_UID` in the unit |
| `another deploy is already running` | wait, or `sudo journalctl -u mvm-dev-deployd` |
| deploy fails halfway | the output is deploy.sh's; the host keeps the last good package until the swap (`mvm update --rollback` works too) |
| `mvm-dev ls` gets 403 | the token is scoped to this pod; re-run `sudo dev/host/setup.sh` after deleting `/mnt/volumes/mvm-dev/deploy/.token-issued` |

## Uninstall

```bash
sudo systemctl disable --now mvm-dev-deployd
sudo rm -f /etc/systemd/system/mvm-dev-deployd.service /opt/mvm-dev/mvm-dev-deployd.py
sudo systemctl daemon-reload
mvm destroy mvm-dev            # the volume and its source survive
mvm volume detach mvm-dev      # if it is still attached
mvm volume rm mvm-dev          # this deletes /mnt/volumes/mvm-dev
```
