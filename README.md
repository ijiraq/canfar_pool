# canfar-pool

An [HTCondor](https://htcondor.org/) pool whose execute nodes are
[Skaha](https://www.canfar.net/) headless sessions.

Like [cloudscheduler](https://github.com/canfar/cloudscheduler), it
launches ephemeral machines sized to idle work. Unlike cloudscheduler it
targets Skaha and a stock HTCondor schedd — so any HTCondor job can run.
Jobs carry `CanfarImage`; the pool `default_image` fills it in when missing.

Privacy is the filesystem path of the pool tree: put it under
`/arc/share/…` for a multi-user service, or under `$HOME/…` for a private
tree. There is one mode and one CLI.

## Documentation

- **[Kickstart](docs/kickstart.md)** — init, register, env, submit
- **[Developer guide](docs/developer/README.md)** — architecture, CLI, settings, packaging

## First login (every new session)

```bash
export PATH=/arc/share/jkavelaars/canfar-pool/bin:$PATH
export CANFAR_POOL_DIR=/arc/share/jkavelaars/canfar-condor-server   # or a private path
```

You need a live CADC proxy at `~/.ssl/cadcproxy.pem`. Confirm with
`canfar-pool --help`.

## Submitters

```bash
export PATH=/arc/share/jkavelaars/canfar-pool/bin:$PATH
export CANFAR_POOL_DIR=/arc/share/jkavelaars/canfar-condor-server

# Once per proxy lifetime (re-run when the platform refreshes cadcproxy.pem):
canfar-pool register
# Wait up to ~30s for the scheduler to mint your Condor IDTOKEN

eval "$(canfar-pool env)"
condor_submit myjobs.sub   # or bps submit with +CanfarImage
```

Jobs need a `CanfarImage`. Set it in the submit file / BPS
(`+CanfarImage: "…"`), or omit it and the schedd fills in `default_image`
from `etc/pool.json` (legacy trees may still have `etc/server.json`).

If `env` warns that there is no Condor IDTOKEN, check `canfar-pool status`
(ops side) and wait one more poll cycle.

## Operators (head host)

```bash
export PATH=/arc/share/jkavelaars/canfar-pool/bin:$PATH
export CANFAR_POOL_DIR=/arc/share/jkavelaars/canfar-condor-server

canfar-pool init
canfar-pool start
canfar-pool status
canfar-pool restart   # after the head session died; keeps spool
canfar-pool stop
```

## Develop

```bash
pip install -e ".[test]"
pytest
./tools/build_release.sh /arc/share/jkavelaars/canfar-pool
```

Requires Python ≥ 3.11. The published install bundles its own CPython and
does not depend on the container's stack.
