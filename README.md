# amp-orbs-proxmox

Run [Amp self-hosted orbs](https://ampcode.com/docs/orbs/self-hosted) on Proxmox VE.

Each orb is a QEMU VM, cloned in a second or two from a template built from Amp's
orb image. When a thread goes idle, the orb **hibernates**: Proxmox writes its RAM to
disk and stops it. The next message resumes it with every process still running,
so Terminal sessions, portal services, and Desktop apps survive a pause, just like
Amp-hosted orbs. Idle orbs use no CPU or RAM.

> [!WARNING]
> **AI-generated, private project, not for enterprise use.**
> The code and documentation in this repository were generated with Claude Opus 5.5,
> an AI model by Anthropic, through Amp. Review it yourself before you run it. This is
> a personal hobby project shared as is. It is not affiliated with, endorsed by, or supported
> by Amp, Anthropic, or Proxmox. It has no warranty, support, or security response
> process, so do not use it in production, for enterprise workloads, or anywhere
> data or compliance matters. If you are on an Amp Enterprise plan, use
> [Amp's supported setup](https://ampcode.com/docs/orbs/self-hosted) instead.

> **No guarantees.** This project runs code written by AI agents on your hardware.
> Read [docs/security.md](docs/security.md) before you use it, and use it at your own risk.

```
┌──────────────────────── Proxmox VE host ────────────────────────┐
│                                                                 │
│  ┌──────────────────────┐   Proxmox API    ┌─────────────────┐  │
│  │ provider container   │  (token scoped   │ orb VMs         │  │
│  │  amp orb provider    │──to one pool)───▶│ cloned from the │  │
│  │  └─ dispatch.py      │                  │ base template   │  │
│  └──────────┬───────────┘                  └────────┬────────┘  │
└─────────────┼───────────────────────────────────────┼───────────┘
              │ jobs: spawn, pause, delete            │ amp orb bootstrap
              ▼                                       ▼
        ┌─────────────────────────────────────────────────┐
        │ ampcode.com      (outbound HTTPS only)          │
        └─────────────────────────────────────────────────┘
```

## How it works

`amp orb provider` connects out to Amp and runs [`provider/dispatch.py`](provider/dispatch.py)
for every job. The dispatch program talks only to the Proxmox API, with a token that
can manage VMs in one pool and nothing else.

| Job | What happens on Proxmox |
| --- | --- |
| `spawn`, new orb | Linked clone of the project snapshot (if Amp names one and it exists) or of the newest base template, then start. |
| `spawn`, existing orb | Resume from hibernation, or start it if it was shut down. |
| (every `spawn`) | Through the QEMU guest agent: set the clock and hostname, then start `amp orb bootstrap` as `user` in a transient systemd unit. |
| `pause` | Hibernate (`qm suspend --todisk`). With `ORB_SNAPSHOT_ID`: shut down cleanly and save a full copy as a project snapshot template. |
| `delete` | Stop and destroy the VM and its disks. |

Every job is safe to repeat. Orbs are found by name (`orb-<orb id>`) in the pool,
so the provider keeps no local state and can be rebuilt at any time.

Before the provider starts or resumes any orb, it checks the node's **running kernel**
and refuses to start on kernels affected by
[CVE-2026-99999 "PwnEscape"](https://forum.proxmox.com/threads/kvm-escape-cve-2026-99999.187102),
a guest-to-host KVM escape. You need `proxmox-kernel-7.0.14-24-pve` or later. Pausing
and deleting orbs keep working. See [docs/security.md](docs/security.md).

It also **warns when the host needs maintenance**. A timer on the host
([`host/host-status.sh`](host/host-status.sh), every 6 hours) records whether a newer
kernel is installed but not booted, which kernel and hypervisor packages
(`proxmox-kernel-*`, `pve-qemu-kvm`, `qemu-server`, `pve-firmware`, microcode) can be
upgraded, and how many updates are pending. On every spawn the provider:

- prints the warnings to the thread's setup log and the provider log;
- writes a short notice to `/etc/ampcode/AGENTS.md` in the orb, which Amp loads into
  every thread. The agent tells you once at the start of the thread, and doesn't
  try to fix the host.

The notice is refreshed on every spawn and resume and disappears once the host is up
to date. Warnings never block orbs; only a vulnerable running kernel does. If the
status is more than 2 days old, that is reported too.

## Requirements

- Proxmox VE 9 (8 works but cannot pass the kernel check, because its kernels are no longer patched).
- Running kernel `7.0.14-24-pve` or later. Check it with `uname -r`.
- An x86-64 host with hardware virtualization.
- Internet access for the host. By default the installer creates an isolated NAT
  network for orbs, which needs Proxmox VE SDN (8.1 or later).
- About 20 GB free in `/var/tmp` to build the template, and disk for the orbs (see Sizing).
- An Amp account. Self-hosted orbs are free on the Hobby, Individual, and Teams plans.

## Quick start

1. **Create the provider in Amp.** Workspace **Settings → Orbs → Add Orb Provider**, name
   it (for example `proxmox`), and copy the `aop_live_…` token. It is shown once. For a
   provider only you can use, without a workspace admin, click **Add Provider** in your
   personal [Settings → Orbs](https://ampcode.com/settings/orbs) instead. Use each token
   in one provider container only (see Troubleshooting).

2. **Install on the Proxmox host** as root:

   ```sh
   git clone https://github.com/mariusangelmann/amp-orbs-proxmox
   cd amp-orbs-proxmox
   ./install.sh
   ```

   The installer asks for storage, the orb network, and orb size, and for the Amp token. Then it:
   1. checks the running kernel ([`host/check-kernel.sh`](host/check-kernel.sh));
   2. unless you choose an existing bridge, creates an isolated NAT network for orbs
      and host firewall rules that keep them off the host, your LAN, and each other
      ([`host/create-orb-network.sh`](host/create-orb-network.sh),
      [`host/orb-firewall.sh`](host/orb-firewall.sh));
   3. creates the `amp-orbs` pool, a role, the `amp-orbs@pve` user, and an API token
      ([`host/setup-access.sh`](host/setup-access.sh));
   4. builds the base template from Amp's orb image inside a throwaway VM, which takes
      a few minutes ([`host/build-template.sh`](host/build-template.sh));
   5. creates a small Debian container (1 vCPU, 2 GB) that runs `amp orb provider` as a
      systemd service and verifies its API access
      ([`host/create-provider-ct.sh`](host/create-provider-ct.sh)).

   To run it without prompts, set the answers in the environment, for example
   `STORAGE=local ./install.sh </dev/null`, or
   `ORB_NETWORK=bridge BRIDGE=vmbr0 ./install.sh </dev/null` to use an existing bridge. Pass the token with
   `read -rs AMP_ORB_PROVIDER_TOKEN && export AMP_ORB_PROVIDER_TOKEN` first rather than on
   the command line, where it would end up in your shell history.

3. **Start a thread.** In the composer, open **Orb**, choose your provider under
   **Self-Hosted**, and send a prompt. From the CLI:

   ```sh
   amp -ox "hello" --orb-provider proxmox
   ```

   To make it the workspace default, select it in **Settings → Orbs**, or run
   `amp orb provider set-default proxmox --workspace` as a workspace admin.

## Configuration

To change settings later, rerun `./install.sh`. Once an install works (the provider
container passes `amp-orbs-pve check`), it shows the current orb network, storage, orb
size, and running-orb limit, asks what to change, and reruns only what that needs:

| You change | What happens |
| --- | --- |
| vCPUs, RAM, max running orbs, Amp token | `provider.env` is updated and the provider restarts. |
| Disk size | A new base template is built. |
| Storage or orb network | Permissions for the new storage or network are added, and a new base template is built. |

The Proxmox API token is never replaced, and the Amp token only when you enter a new
one. New orbs use the new settings; existing orbs keep theirs. Set the answers in the
environment to skip the prompts, for example `MEMORY_MB=8192 ./install.sh </dev/null`.
`./install.sh --reinstall` runs every install step again instead.

The installer's answers go to the template (network, disk) and to
`/etc/amp-orbs-pve/provider.env` in the provider container (vCPUs and RAM as `ORB_CORES`
and `ORB_MEMORY_MB`). All provider settings are in
[`provider/provider.env.example`](provider/provider.env.example). The most useful ones:

| Setting | Default | Meaning |
| --- | --- | --- |
| `ORB_PAUSE` | `hibernate` | `shutdown` saves the RAM-sized state file per paused orb, but processes stop on pause. `hibernate` also shuts down when the RAM may not fit on the disk. |
| `ORB_CLONE` | `linked` | `full` copies the whole disk for each orb: slower, but independent of the template. |
| `ORB_REQUIRE_FIREWALL` | `1` when isolated | Refuse orbs unless the host reports its orb firewall active since boot. |
| `ORB_MAX_RUNNING` | `0` (no limit) | Refuse new orbs while this many run, to protect the host's RAM. |
| `ORB_MAX_TOTAL` | `0` (no limit) | Refuse new orbs while this many exist, including paused ones. |
| `ORB_MIN_FREE_GB` | `0` (no limit) | Refuse new orbs while a storage they use has less than this free. |
| `ORB_CORES`, `ORB_MEMORY_MB` | template values | Size of new orbs. |
| `ORB_TYPES` | none | Sizes for the provider's orb types, such as `small=2:4096,large=8:16384` (vCPUs:MB). See Orb types. |
| `ORB_BALLOON_MB` | `ORB_MEMORY_MB` (no ballooning) | Lower it to let the host reclaim orb RAM. Orbs then boot with only this much, and Amp caps their commands to what they saw at boot. |
| `ORB_STATE_STORAGE` | VM disk storage | Where hibernation state goes. |

You can also edit that file directly; then run `systemctl restart amp-orb-provider` in the container. To change the
template itself, rebuild it (see Updating).

### Orb types

To let members pick an orb size per thread, add
[orb types](https://ampcode.com/docs/orbs/self-hosted#orb-types) such as `small` and
`large` in the provider's **Edit** dialog in Amp, and give each one a size in
`provider.env`:

```sh
ORB_TYPES=small=2:4096,large=8:16384
```

Amp sends the thread's type with every spawn, and new orbs get that type's vCPUs and
RAM. A type missing from `ORB_TYPES` is refused, so add it here before you add it in
Amp. Without `ORB_TYPES`, every type gets `ORB_CORES` and `ORB_MEMORY_MB`. From the
CLI, `amp -ox "hello" --orb-provider proxmox --orb-size large` picks a type.

### Sizing

The default orb has 2 vCPUs, 4 GB RAM without ballooning, and a 32 GB thin disk.

- **RAM:** only running orbs use RAM, each its full size. Size `ORB_MAX_RUNNING` so the running orbs fit.
- **Disk:** a linked clone starts at a few hundred MB and grows with what the agent
  installs. Each hibernated orb also keeps a state file about as large as its RAM.
  The template is about 5 GB, and each project snapshot is a full copy. Archiving a
  thread keeps its orb; turn on **Idle Orb Cleanup** in the provider's **Edit** dialog
  in Amp to have orbs of inactive threads deleted after 3 to 30 days. Set
  `ORB_MIN_FREE_GB` and `ORB_MAX_TOTAL` to refuse new orbs before the disk is full. They
  do not stop existing orbs from resuming or growing, so for a hard limit put the orbs
  on a storage of their own.
- **Storage type:** any storage works. On directory storage such as `local`, disks are
  qcow2 so that linked clones work. ZFS or LVM-thin clones and snapshots are faster,
  but you don't need to switch.

## Operations

Run these inside the provider container (`pct enter <ctid>`):

```sh
journalctl -fu amp-orb-provider   # provider and dispatch log
amp-orbs-pve check                # API access, permissions, kernel, host updates, template
amp-orbs-pve list                 # orbs, snapshots, base templates
amp-orbs-pve gc                   # what cleanup would delete; add --yes to delete
```

On the host, `amp-orbs-host-status` refreshes the update status immediately, and
`systemctl status amp-orbs-host-status.timer` shows when it last ran.

A daily timer runs `amp-orbs-pve gc --yes`. It deletes project snapshots older than 14
days and base templates that are not the newest. Templates that linked clones still
use are kept.

Inside an orb, `journalctl -u 'amp-orb-bootstrap-*'` shows the bootstrap log. You can
also open the orb's console in the Proxmox UI.

### Updating

- **Amp's orb image:** rerun `host/build-template.sh` with the same settings. New orbs
  use the newest template, existing orbs keep theirs, and `gc` removes old templates
  once no orb uses them. The Amp CLI inside orbs updates itself.
- **This repository:** `git pull`, then rerun `./install.sh` (or `host/create-provider-ct.sh`
  to only update the dispatch program). Your settings and the Amp token are kept.
- **Proxmox kernel:** install updates and reboot as usual. Orbs on a node do not
  start again until it runs a kernel that passes the check.

## Limitations

- **One node.** New orbs run on the node that holds the template, and project
  snapshots stay on the node where they were taken. Clusters work if the template and
  snapshots live on shared storage, but this is not tested.
- **x86-64 only.** The template uses Amp's x64 image.
- **Network.** On the isolated network, orbs can't reach each other, so services
  that span several orbs don't work. In bridge mode, orbs get whatever the bridge
  gives them. See [docs/security.md](docs/security.md).
- **Hibernation clock.** After a resume, the provider resets the guest clock and
  `systemd-timesyncd` keeps it accurate, but programs that measured time across the
  pause see a jump.

## Development

```sh
python3 -m unittest discover -s tests   # dispatch.py against a fake Proxmox API
shellcheck -x install.sh host/*.sh provider/*.sh provider/amp-orbs-pve
```

The tests run `dispatch.py` as a subprocess, the same way `amp orb provider` does,
against [`tests/fake_pve.py`](tests/fake_pve.py). That fake models the Proxmox rules the
dispatch program depends on, such as the hibernation lock and linked clones. Changes
to how VMs are built or booted still need a test on a real host.

See also [docs/troubleshooting.md](docs/troubleshooting.md).

## License

[MIT](LICENSE). The software is provided as is, without warranty of any kind.
It was generated with Claude Opus 5.5 and is not intended for enterprise use (see the
notice at the top).
