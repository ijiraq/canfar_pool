# canfar-pool kickstart

An HTCondor pool whose execute nodes are Skaha headless sessions.

Privacy is the pool directory path (`$CANFAR_POOL_DIR`). Operators run the
head; submitters register a certificate and submit jobs. Images are
auto-enabled from job `CanfarImage` (or the pool `default_image`).

## Prerequisites

- A CANFAR / Skaha account and a live `~/.ssl/cadcproxy.pem`.
- The published install on `PATH`.
- For operators: a session (or host) that will run `condor_master`.

## Operators: start the head

```bash
export PATH=/arc/share/jkavelaars/canfar-pool/bin:$PATH
export CANFAR_POOL_DIR=/arc/share/jkavelaars/canfar-condor-server

canfar-pool init
canfar-pool start
canfar-pool status
```

`init` creates the signing key, configs, and sticky registrations dir.
`start` launches the schedd and the multi-owner scheduler. Use
`canfar-pool restart` if the head session died but spool on `/arc` remains.

## Submitters: register and submit

```bash
export PATH=/arc/share/jkavelaars/canfar-pool/bin:$PATH
export CANFAR_POOL_DIR=/arc/share/jkavelaars/canfar-condor-server

canfar-pool register
# wait up to one poll (~30s) for Condor IDTOKEN mint
eval "$(canfar-pool env)"
```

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

Session size is `c<cores>-m<ramGB>` after rounding memory up to whole GB
(HTCondor `request_memory` is MB; Skaha ram is integer GB).

Omit `request_memory` (or set it below 1024 MB) to use Skaha **flexible**
mode: the pool launches workers without `cores`/`ram`, so the container
starts small and may burst up to `flex_ram_gb` (default 32 GB). Condor
still advertises that ceiling so jobs match.

A different image for some jobs:

```text
MY.CanfarImage = "images.canfar.net/skaha/astroml:latest"
```

If omitted, the schedd JOB_TRANSFORM sets `CanfarImage` from
`default_image` in `etc/pool.json`.

### Job submission from private ARC directories

With `"require_spool": true` in the pool's `etc/pool.json`, the head
requires submit-side spooling for new vanilla jobs. The setting takes
effect when the head starts with a regenerated configuration. Submit from
the desired ARC directory using:

```bash
condor_submit -spool job.sub
# After the job completes:
condor_transfer_data <job-id>
```

The submit client stages the job sandbox. The head preserves the original
submit directory as the worker's working directory unless the submit file
sets `remote_initialdir`. With `should_transfer_files = YES`, the worker
can find staged files in `_CONDOR_SCRATCH_DIR`. Files the job writes directly
to ARC are already there.

Check that workflow tools stage their vanilla jobs before enabling this
requirement. The ordinary `condor_submit` command needs the `-spool` flag,
and API-based submitters need to use the equivalent spooling operation.

### BPS (LSST)

Fixed size (default BPS `requestMemory` is 2048 MB → `c1-m2`):

```yaml
site:
  canfar:
    profile:
      condor:
        +CanfarImage: "images.canfar.net/skaha/astroml:latest"
```

Flexible (override BPS default; `0` is falsy so HTCondor gets no
`request_memory` line → flavour `flex`):

```yaml
requestMemory: 0
# leave memoryMultiplier unset / empty
site:
  canfar:
    profile:
      condor:
        +CanfarImage: "images.canfar.net/skaha/astroml:latest"
```

## Status and stop

```bash
canfar-pool status
canfar-pool stop          # operators; queued jobs stay in spool
```

Submitters see their own idle jobs, workers, caps, and hints (cached
scheduler snapshot — no Skaha poll). Operators see pool-wide demand.
`unregistered` counts Skaha sessions that report Running while their slots
are still missing from Condor. If that count persists, check the affected
worker's `StartLog` or the output of `canfar logs <session-id>`.

## Share worker capacity across users

Set `max_pool_workers` in the pool's `etc/pool.json` to the number of
worker sessions you want the pool to share. A value of `0` leaves the
shared budget uncapped. Each owner's image caps still apply.

When the shared budget is full and a waiting owner needs room, the
scheduler uses Condor EffectivePriority and current worker allocation
to choose which workers should retire. A retiring worker finishes its
current job before exiting. Watch the pool limit, retirement requests,
and each demand's `retiring` count with `canfar-pool status`.

On upgrade, check that the pool's pinned `release_dir` is the new
release at the next planned head restart. Workers launched with the new
bootstrap and worker config advertise retirement support. Existing
workers can run out naturally. Keep `var` and `var/worker-retirements`
service-owned and writable only by the service account.

Setting `soft_drain` to `false` stops new retirement requests.
Requests already published are picked up by their workers.

## Ops check: Condor IDTOKEN mint stuck

`register` only copies the CADC proxy. The scheduler mints
`$USER@$domain` into `var/idtokens/` on the next poll (~30s). If
`canfar-pool env` still warns `no Condor IDTOKEN yet` after a minute:

```bash
# Who is waiting for a mint?
python3 -c "import json; print(json.load(open('$CANFAR_POOL_DIR/scheduler_status.json')).get('pending_condor_mint'))"

# Mint / registration errors (condor_master discards scheduler stderr)
tail -50 "$CANFAR_POOL_DIR/log/head/CanfarPoolSchedulerLog"
```

`pending_condor_mint` non-empty, or a `cannot mint Condor IDTOKEN` line in
`problems` / the log, means the scheduler could not write the token (POOL
key, permissions on `var/idtokens`, or `condor_token_create`). Fix the
cause; the next poll retries. After a successful mint the submitter must
re-run `eval "$(canfar-pool env …)"`.

Also confirm the file exists and is readable by that user:

```bash
ls -la "$CANFAR_POOL_DIR/var/idtokens/"
ls -la "$CANFAR_POOL_DIR/var/registrations/"
```

Details: [developer/identity.md](developer/identity.md).

## Environment

| Variable | Meaning |
| --- | --- |
| `CANFAR_POOL_DIR` | Pool tree (default `~/canfar-condor-server`) |
| `CANFAR_SHARED_POOL_DIR` | Deprecated alias for `CANFAR_POOL_DIR` |
| `CANFAR_POOL_PREFIX` | Published install prefix (set by the release) |
