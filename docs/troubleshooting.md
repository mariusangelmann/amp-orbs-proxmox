# Troubleshooting

Start with these:

```sh
pct enter <provider ctid>
amp-orbs-pve check                  # API, permissions, kernel, template
journalctl -u amp-orb-provider -n 200
amp-orbs-pve list
```

Spawn output also appears in the thread's setup log in Amp.

## The provider container stops

The container's `amp orb provider` service restarts itself after any exit, so a stopped
container means something outside the service stopped it. On the host, find out what:

```sh
ct=$(pct list | awk '/amp-orb-provider/ {print $1}')
pct config "$ct" | grep -E '^(memory|swap|onboot):'
journalctl -b -1 -k | grep -iE 'out of memory|oom' | tail      # also the current boot: -b 0
journalctl -u "pve-container@$ct" --since -7d | tail -n 50
pvenode task list --vmid "$ct" --limit 20                      # vzstop, vzshutdown, vzdump
pct exec "$ct" -- journalctl -b -1 -n 50                       # the container's last boot
```

Containers created by earlier versions had 512 MB. `amp orb provider` grows past that,
so the kernel kills it again and again (systemd restarts it each time) and eventually
kills the container's own systemd, PID 1, which stops the container. The host's kernel
log then shows an OOM kill of `systemd` in the container's cgroup a second or two before
the stop, and the container's task log shows no stop task.

Rerun `host/create-provider-ct.sh` to raise the container to 2 GB of memory and 1 GB of
swap (set `CT_MEMORY` and `CT_SWAP` for other sizes), or do it by hand and start it:

```sh
pct set "$ct" --memory 2048 --swap 1024 && pct start "$ct"
```

Then watch the provider's memory for a few days with
`pct exec "$ct" -- systemctl show amp-orb-provider -p MemoryCurrent`. If it levels off,
the container is big enough; if it keeps climbing, the Amp CLI leaks memory, so
[report it](https://ampcode.com/docs/support/reporting-bugs) with the numbers.

## `refusing to run orbs on node …: kernel … is older than 7.0.14-24-pve`

The node's **running** kernel is affected by CVE-2026-99999, a KVM escape. Install
updates (`apt update && apt full-upgrade`), make sure `proxmox-kernel-7.0` is at least
7.0.14-24, and **reboot**. `proxmox-boot-tool kernel list` shows which kernel boots
next, in case one is pinned. See [security.md](security.md).

## `refusing to run orbs on node …: its orb firewall is …`

In isolated mode, the provider starts orbs only after the host reports that its orb
firewall rules are loaded since the last boot. On the host:

```sh
systemctl status amp-orbs-firewall      # did the rules load?
nft list table inet amp_orbs            # are they there?
amp-orbs-host-status                    # report the state now (also runs 30 s after boot)
```

## The template build fails in guestfish or virt-customize

The build runs in small libguestfs VMs. `LIBGUESTFS_DEBUG=1 LIBGUESTFS_TRACE=1
host/build-template.sh` shows what happens inside them, and `libguestfs-test-tool`
checks the setup. They need `/dev/kvm` and network access for `apt`.

## `no base template (amp-orb-base-*) in pool amp-orbs`

The template build failed or ran with a different `POOL`. Run `host/build-template.sh`
on the host and read its output.

## `token lacks privileges on /pool/amp-orbs`

Rerun `host/setup-access.sh` with the same `POOL`, `STORAGE`, `BRIDGE`, and `SDN_ZONE`
as the installer. If spawn fails with `403` on `/storage/…` or `/sdn/…`, the orbs use a
storage or bridge the token was not granted.

## `guest agent in VM … did not answer`

The orb did not boot, or it has no network so systemd waited. Open the VM's console
(**>_ Console**, or `qm terminal <vmid>` for the serial console) and check
`systemctl status qemu-guest-agent`. A template built from a broken image boots to an
emergency shell; rebuild it.

## The orb starts but the thread never connects

Inside the orb, which you can reach through the console:

```sh
journalctl -u 'amp-orb-bootstrap-*' -n 100
ip -br a; resolvectl status; curl -sSI https://ampcode.com | head -1
```

Usually DNS, DHCP, or outbound HTTPS is blocked on the orb's bridge, VLAN, or firewall.
If the clock is wrong, TLS fails. The bootstrap sets it from the host on every spawn,
so check the host's time.

## `cannot clone`, `VM is locked (suspended)`, or snapshot saves fail

A hibernated VM cannot be cloned. The dispatch program resumes it and shuts it down
first, which needs the guest agent. If a VM is stuck with a lock after a crash, clear
it on the host with `qm unlock <vmid>`. Delete a broken orb with `qm destroy <vmid> --purge`;
the next message in its thread creates a new one, and Amp sets it up again.

## Orbs run out of memory while Proxmox shows plenty free

Amp limits an orb's commands to a share of the RAM the orb sees when Amp starts in it
(`systemctl cat amp-workload.slice` in the orb shows the limit). With ballooning,
Proxmox starts the VM at its balloon minimum and gives the rest back later, so the limit
stays small. Orbs no longer balloon unless `ORB_BALLOON_MB` is set. After updating
from a version that ballooned, rerun `./install.sh`: it gives the templates and
orbs in the pool all of their RAM and updates the provider. A running or hibernated
orb keeps its small limit until Amp sets the limit again. If it still runs out,
delete it with `qm destroy <vmid> --purge`. The thread's next message creates a new one.

## Disk fills up

Every hibernated orb keeps a state file as large as its RAM, and every project snapshot
is a full copy. Run `amp-orbs-pve gc` to see what cleanup would remove. Archiving a
thread only pauses its orb; deleting the thread deletes it. Turn on **Idle Orb Cleanup**
in the provider's **Edit** dialog in Amp to delete the orbs of inactive threads, or set
`ORB_PAUSE=shutdown` to stop saving RAM.

To keep it from happening again, set `ORB_MIN_FREE_GB` and `ORB_MAX_TOTAL` in
`provider.env`. New orbs are then refused with the reason in the provider log. Paused
orbs still resume, because Idle Orb Cleanup has to resume an orb before it deletes it.

## `VM is locked (suspending)`

The disk filled up while Proxmox saved the orb's RAM. The orb is stopped with an I/O
error, and its RAM is intact as long as you do not stop or reset the VM. Free up space,
then run on the Proxmox host:

```sh
qm unlock <vmid> && qm resume <vmid>
```

The provider avoids this by shutting an orb down instead of hibernating it when its RAM
may not fit. Its files stay, but its processes stop, as with `ORB_PAUSE=shutdown`.

## The provider log says another provider is connected

Amp expects one `amp orb provider` per token. Without a terminal, a new one logs the
other provider and waits for it to stop. If the other one runs elsewhere, such as a test
run in a terminal or against another Proxmox host or pool, it takes a share of the jobs
and starts orbs this pool does not have. Stop it.

## `orb type … is not in ORB_TYPES`

The thread picked an orb type that `ORB_TYPES` in `provider.env` gives no size. Add it
(`name=vCPUs:MB`) and run `systemctl restart amp-orb-provider`.

## Reporting bugs

For problems in this repository, open a GitHub issue with the provider log lines and
your `pveversion -v` output. Remove tokens first. If the cause is on Amp's side,
[send a bug report](https://ampcode.com/docs/support/reporting-bugs) from the thread.
