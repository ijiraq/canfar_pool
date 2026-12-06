# canfar-pool kickstart

An HTCondor pool whose execute nodes are Skaha headless sessions. One
command enables an image and starts the head; jobs choose session size
with `request_cpus` / `request_memory`, and choose the image with
`CanfarImage` (or the pool default).

## Prerequisites

- A CANFAR / Skaha account. The platform keeps `~/.ssl/cadcproxy.pem`
  valid; there is no `canfar login` step for the pool.
- A long-lived session (notebook or desktop) for the head.
- Disk on `/arc` for the pool directory (default
  `/arc/home/$USER/canfar-pool`).

## Start

```bash
export PATH=/arc/share/jkavelaars/canfar-pool/bin:$PATH

canfar-pool start images.canfar.net/lsst/sciplat-lab:20261107 --max-workers 200
eval "$(canfar-pool env)"
```

`start` creates the pool directory on first use, downloads nothing from
your image (HTCondor comes from the shared install), starts the head, and
sets that image as the default. Run `start` again with another image to
enable it under the same head; the first image stays the default.

Optional: `canfar-pool probe` once to confirm workers can open TCP to
this session.

## Submit

Any vanilla HTCondor job works:

```bash
cat > hello.sub <<'EOF'
universe = vanilla
executable = /bin/echo
arguments = hello from $(Cluster).$(Process)
output = hello.$(Cluster).$(Process).out
error  = hello.$(Cluster).$(Process).err
log    = hello.log
request_cpus = 1
request_memory = 1024
queue 4
EOF

condor_submit hello.sub
condor_q
```

Session size is `c<cores>-m<ramGB>` after rounding memory up to whole GB.
A different image for some jobs:

```text
MY.CanfarImage = "images.canfar.net/skaha/astroml:latest"
```

That image must already be enabled (`canfar-pool start <image> --max-workers N`).

### BPS

```yaml
site:
  canfar:
    profile:
      condor:
        +CanfarImage: "images.canfar.net/skaha/astroml:latest"
```

`ctrl_bps_htcondor` turns any `profile.condor` key starting with `+` into
a job ClassAd attribute.

## Watch, list, restart, stop

```bash
canfar-pool status --sessions
canfar-pool list            # pools registered on this install
canfar-pool list --scan     # also search /arc/home/*/canfar-pool*
canfar-pool stop            # head only; spool and queued jobs remain
canfar-pool stop --workers  # also delete this pool's headless sessions
```

### Head container died

The schedd spool lives on `/arc`, so queued jobs survive. In a new
notebook or desktop session:

```bash
export PATH=/arc/share/jkavelaars/canfar-pool/bin:$PATH
export CANFAR_POOL_DIR=/arc/home/$USER/canfar-pool   # if not the default
canfar-pool restart
eval "$(canfar-pool env)"
```

`restart` does not need the image again. If the new session has a
different pod IP, old workers cannot reconnect; jobs requeue after the
job lease and the scheduler starts fresh workers against the new
`head.addr`. If you restarted in the same pod, workers reconnect within
the lease.

## Common failures

| Symptom | Likely cause |
| --- | --- |
| `certificate … expired` / cannot list sessions | `~/.ssl/cadcproxy.pem` missing or stale (platform usually refreshes it) |
| Idle jobs, `not enabled` in status | Job's `CanfarImage` was never passed to `canfar-pool start` |
| Probe `worker_to_head_open: false` | Pod network cannot reach this session; do not scale up |
| Jobs held after many starts | Workers dying near the memory limit; raise `request_memory` |
| Head session ends | Restart `canfar-pool start …` in a new session; spool survives on `/arc` |

More detail: [developer guide](developer/README.md).
