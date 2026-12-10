# Packaging and publishing

## Shared install layout

```text
/arc/share/jkavelaars/canfar-pool/
  bin/canfar-pool          # clears PYTHONPATH/LD_LIBRARY_PATH; runs venv python
  current -> releases/0.2.0
  releases/0.2.0/
    venv/                  # canfar, cryptography, pyvo, canfar_pool
    libexec/               # startd.sh, scheduler.sh, memguard.py
    docs/
  condor/
    deb13/                 # HTCondor 24.x for glibc ≥ 2.38
    el8/                   # HTCondor for older glibc
    current -> deb13|el8   # chosen on the build host; workers re-pick by glibc
  var/pools/               # registry stamps written by start/restart/stop
```

A pool records `release_dir` (the resolved `releases/<version>` path) at
start so publishing a new `current` never changes code under a running
head or its workers.

## Build

```bash
cd /arc/home/jkavelaars/Develop/canfar_cloud_scheduler/canfar_pool
./tools/build_release.sh /arc/share/jkavelaars/canfar-pool
```

Requires `uv` (standalone CPython), network access to PyPI and the
HTCondor CDN, and write access to the prefix. Use a release prefix
separate from the live pool directory. Released binaries and scripts
are readable by workers. The pool's signing key and daemon tokens
remain private to the service account.

## Migrating from skaha-pool

1. Drain or finish work on the old pool; `skaha-pool stop --workers`.
2. Do not reuse the old pool directory: start a new one (default
   `/arc/home/$USER/canfar-pool`) with `canfar-pool start IMAGE --max-workers N`.
3. Point submit shells at `eval "$(canfar-pool env)"`.
4. Leave `/arc/projects/NewHorizons/condor_pool` and the
   `skaha_scheduler` checkout alone until that pool is fully retired.

## Developer checkout

```bash
export PATH=/path/to/canfar_pool/bin:$PATH
# or: PYTHONPATH=src python3 -m canfar_pool.cli …
```

Without a published prefix, `start` will download HTCondor into
`$CANFAR_POOL_PREFIX/condor/` or the release directory on first use.
