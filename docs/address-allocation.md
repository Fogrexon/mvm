# Address allocation

English | [日本語](ja/address-allocation.md) | [简体中文](zh-CN/address-allocation.md)

By default `mvm create` lets the container take a **DHCP** lease. That is fine
for a handful of guests but has two failure modes at scale:

- the router's DHCP range runs out (a `/24` router default of 64 leases is easy
  to exhaust with phones, laptops and containers), and
- many containers booting at once contend for leases and come up slowly or not
  at all.

Both are solved without touching the containers: either widen the router's
DHCP range, or let mvm hand out **static** addresses from its own pool.

```yaml
network:
  default_ip: dhcp          # dhcp | manual | pool | CIDR
  cidr: 24
  ip_pool:
    start: 192.0.2.200   # keep OUTSIDE the router's DHCP range
    end: 192.0.2.249
    exclude: []
```

```bash
mvm create web-01 --ip pool       # static from the pool
mvm create web-02                 # DHCP (default)
mvm create web-03 --ip 192.0.2.60/24
mvm ip pool                       # usage: total / used / free + allocations
```

`default_ip: pool` makes the pool the default for every new instance. The
allocator skips addresses that are already recorded, configured on any guest, or
answering on the LAN, and it persists the address on the instance so
`mvm inspect` shows it and `mvm ip pool` can report usage.

> **Template gotcha.** A base LXC template built from a running container can
> carry that container's `/var/lib/dhcp/dhclient.*.leases`. Every clone then
> asks for that same old address, gets `DHCPNAK`, and ends up with no IP. Clear
> the lease files when building the template (see INSTALL.md step 4); this is
> covered in the troubleshooting table too.
