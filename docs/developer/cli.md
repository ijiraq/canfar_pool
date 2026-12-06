# CLI reference

```bash
canfar-pool [--pool-dir DIR] [-v] COMMAND …
```

Default pool directory: `$CANFAR_POOL_DIR` or `/arc/home/$USER/canfar-pool`.

| Command | Purpose |
| --- | --- |
| `start IMAGE --max-workers N` | Enable image (and start head on first use) |
| `restart` | Restart head after the submit container died (keeps spool) |
| `list [--scan] [--mine] [--images] [--json]` | List registered (and optionally scanned) pools |
| `stop [--workers]` | Stop head; optional delete of worker sessions |
| `status [--sessions]` | Head, images, slots, jobs, scheduler poll |
| `env` | Print shell lines to `eval` before submit tools |
| `probe [--image I] [--port P]` | TCP test to a headless session |
| `launch [--image I] --cores N --ram G -n C` | Manual workers |

## `start`

```bash
canfar-pool start images.canfar.net/org/image:tag --max-workers 200
canfar-pool start images.canfar.net/other/img:1 --max-workers 50   # add image
```

First run: create pool dir, signing key, token, configs; resolve Skaha
endpoint; start head + scheduler. Later runs while the head is up only
update image caps (picked up on the next scheduler poll). The first image
remains `default_image`.

`--no-scheduler` starts a head-only pool; use `launch` for workers.
`--port` overrides the default shared port `9618`.

## `restart`

```bash
canfar-pool restart [--pool-dir DIR]
```

For an already-configured pool directory after the head session ended.
Rewrites configs for this pod's IP, starts `condor_master`, updates
`head.addr` and the shared registry. Does not require the image again.
Spool and queued jobs are kept. See the kickstart note on IP changes.

## `list`

```bash
canfar-pool list
canfar-pool list --scan --mine --images
canfar-pool list --json
```

Reads stamps under `$CANFAR_POOL_PREFIX/var/pools/` (written by
`start` / `restart` / `stop`). States:

| State | Meaning |
| --- | --- |
| `running_here` | `condor_master` is alive in this session |
| `running` | `head.addr` accepts TCP (likely another session) |
| `unreachable` | `head.addr` set but nothing answers (dead head) |
| `stopped` | Deliberate `stop` recorded |
| `missing` | Registry stamp points at a path with no `pool.json` |

`--scan` also finds `/arc/home/*/canfar-pool*` that have `etc/pool.json`.

## `env`

```bash
eval "$(canfar-pool env)"
```

Sets `CONDOR_CONFIG`, `CANFAR_POOL_DIR`, and prepends the shared HTCondor
`bin`/`sbin` to `PATH`.

## `status`

Non-zero exit if the master is down, the certificate is missing/expired,
Condor queries fail, the scheduler poll is stale, or the last poll
recorded problems (including disabled-image idle jobs).

## `stop`

Fast shutdown: shadows drop, running jobs keep their lease on workers,
queued jobs stay in the spool. `--workers` destroys sessions whose names
use this pool's `cfp-<pool4>-` prefix.
