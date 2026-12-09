# Identity and credentials

## Condor identity

Every submitter and daemon authenticates in the Condor trust domain
`canfar-shared` (configurable via `Settings.domain`).

| Actor | Condor identity | How it is obtained |
| --- | --- | --- |
| Head daemons | `$service_user@domain` | Minted at `init` into `secrets/tokens.d/service.token` |
| Submitter | `$USER@domain` | Scheduler mints after `register`; client copies into `~/.condor/tokens.d` via `env` |
| Worker startd | same as job Owner | Per-session token / FS on the worker |

`canfar-pool register` always uses the login name. There is no flag that
chooses a different Condor identity.

## CADC / Skaha certificate

Skaha session create needs a valid CADC proxy PEM. Submitters run:

```bash
canfar-pool register
```

which copies `~/.ssl/cadcproxy.pem` into
`$CANFAR_POOL_DIR/var/registrations/$USER/cadcproxy.pem`. The registrations
parent is sticky (`1770`) so each user owns their subdirectory. The
scheduler holds that owner's idle jobs if the PEM is missing or expired.

## Operator vs submitter

| Role | Commands | Holds |
| --- | --- | --- |
| Operator | `init`, `start`, `stop`, `restart`, `status` | Pool signing key, service token |
| Submitter | `register`, `env`, `status` (read-only) | Own PEM under `var/registrations/$USER` |

Details of the schedd and launcher loop: [architecture.md](architecture.md).
