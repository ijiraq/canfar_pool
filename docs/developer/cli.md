# CLI

Composition root: `canfar_pool.cli`. Lifecycle lives in `ops`; Condor
helpers in `head`.

| Command | Purpose |
| --- | --- |
| `init` | Create signing key, dirs, configs (`etc/pool.json`) |
| `start` | Start `condor_master` + scheduler (no image arg; images auto-enable) |
| `restart` | Start again after the head session died; dual-session guard via `head.addr` |
| `stop` | Stop the head; spool kept |
| `status` | Head address, registrations, scheduler summary |
| `register` | Copy `~/.ssl/cadcproxy.pem` into sticky registrations |
| `env` | Print shell lines + install Condor IDTOKEN into `~/.condor/tokens.d` |

Global:

```bash
canfar-pool --pool-dir DIR …     # or $CANFAR_POOL_DIR
canfar-pool -v …
```

Deprecated: `$CANFAR_SHARED_POOL_DIR` is accepted as an alias for
`$CANFAR_POOL_DIR` for one release. There is no `shared` subcommand and no
personal `start IMAGE --max-workers` flow.
