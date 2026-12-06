# canfar-pool

An [HTCondor](https://htcondor.org/) pool whose execute nodes are
[Skaha](https://www.canfar.net/) headless sessions.

Like [cloudscheduler](https://github.com/canfar/cloudscheduler), it
launches ephemeral machines sized to idle work. Unlike cloudscheduler it
targets one user, one cloud (Skaha), and a stock HTCondor schedd — so any
HTCondor job can run. Jobs carry `CanfarImage`; the pool default fills it
in when missing.

## Documentation

- **[Kickstart](docs/kickstart.md)** — start, submit, status, stop
- **[Developer guide](docs/developer/README.md)** — architecture, CLI,
  settings, packaging, identity

## Quick start (shared install)

```bash
export PATH=/arc/share/jkavelaars/canfar-pool/bin:$PATH
canfar-pool start images.canfar.net/lsst/sciplat-lab:20261107 --max-workers 200
eval "$(canfar-pool env)"
condor_submit myjobs.sub
canfar-pool status --sessions
canfar-pool stop --workers
```

## Develop

```bash
pip install -e ".[test]"
pytest
./tools/build_release.sh /arc/share/jkavelaars/canfar-pool
```

Requires Python ≥ 3.11. The published install bundles its own CPython and
does not depend on the container's stack.
