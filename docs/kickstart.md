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

A different image for some jobs:

```text
MY.CanfarImage = "images.canfar.net/skaha/astroml:latest"
```

If omitted, the schedd JOB_TRANSFORM sets `CanfarImage` from
`default_image` in `etc/pool.json`.

### BPS (LSST)

```yaml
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

## Environment

| Variable | Meaning |
| --- | --- |
| `CANFAR_POOL_DIR` | Pool tree (default `~/canfar-condor-server`) |
| `CANFAR_SHARED_POOL_DIR` | Deprecated alias for `CANFAR_POOL_DIR` |
| `CANFAR_POOL_PREFIX` | Published install prefix (set by the release) |
