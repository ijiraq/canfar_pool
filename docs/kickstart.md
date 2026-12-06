# canfar-pool kickstart

An HTCondor pool whose execute nodes are Skaha headless sessions. 

`canfar-pool start ...` enables an image and starts the condor scheduler; each job sets the session size
(`request_cpus` / `request_memory`), and the CANFAR container image to run the job on
(`CanfarImage` , if not provided in the job file condor uses the pool default).

## Prerequisites

- A CANFAR / Skaha account.
- A interactive session to host the HTCondor head (scheduler).
- A batch job to submit.

## Start

Start up the HTCondor pool. The pool will start headless nodes when asked to by HTCondor.  

*TODD* For now the canfar-pool software stack is in a shared directory owned by user `jkavelaars`. This directory contains the installed software stack and should likely be in CANFAR maintained account.

```bash
export PATH=/arc/share/jkavelaars/canfar-pool/bin:$PATH

canfar-pool start images.canfar.net/lsst/sciplat-lab:20261107 --max-workers 200
eval "$(canfar-pool env)"
```

`start` creates the users session pool directory (default is ${HOME}/canfar-pool) on first use, starts the HTCondor head in the current session, and sets the specified image as the default.  
Run `start` again with another image to enable it for the same HTCondor scheduler; the first image stays the default.

Optional: `canfar-pool probe` once to confirm workers can open connectiosn to HTCondor node.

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

Session size is `c<cores>-m<ramGB>` after rounding memory up to whole GB (note that HTCondor wants the request_memory in MB while CANFAR sets this to the closest integer GB (i.e. MB/104) on launch.

A different image for some jobs is achieved by adding:

```text
MY.CanfarImage = "images.canfar.net/skaha/astroml:latest"
```

to the `job.sub` file

That image must already be enabled (`canfar-pool start <image> --max-workers N`).

Set `max-workers` to something reasonable given your CANFAR allocation and the work you need doing.  The CANFAR queue will handle getting your worker sessions launched once they have been added to the queue by this system.

### BPS - The LSST Batch Processing System 

Skip this section if you aren't using the LSST Science Pipeline's `bps`

The `bps` system accepts a yaml file that describes the job you wish to run, you can add the image you want to use, along with standard `bps` parameters, by adding a `+CanfarImage` setting to the yaml file, e.g.:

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

The schedd spool lives on `/arc`, so the queue will survive a shutdown or ejection of the session running the scheduler but the scheduler itself will need to be restarted. To restart the HTCondor scheduler after a session shutdown: strart a new
notebook or desktop session and enter this command set:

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
the lease otherwise the drain from the session pool when the work they are doing completes.  
Jobs that are stranded during such a restart are automatically on new workers and may redo computations, depending on how your job is configured. 

## Common failures

| Symptom | Likely cause |
| --- | --- |
| `certificate … expired` / cannot list sessions | `~/.ssl/cadcproxy.pem` missing or stale (platform usually refreshes it) |
| Idle jobs, `not enabled` in status | Job's `CanfarImage` was never passed to `canfar-pool start` |
| Probe `worker_to_head_open: false` | Pod network cannot reach this session; do not scale up |
| Jobs held after many starts | Workers dying near the memory limit; raise `request_memory` |
| Head session ends | Restart `canfar-pool start …` in a new session; spool survives on `/arc` |

More detail: [developer guide](developer/README.md).
