# Identity and credentials

## Condor identity

Every submitter and daemon authenticates in the Condor trust domain
`canfar-shared` (configurable via `Settings.domain`).

| Actor | Condor identity | How it is obtained |
| --- | --- | --- |
| Head daemons | `$service_user@domain` | Minted at `init` into `secrets/tokens.d/service.token` |
| Submitter | `$USER@domain` | Scheduler mints after `register`; client copies into `~/.condor/tokens.d` via `env` |
| Worker startd | same as job Owner | The owner’s IDTOKEN copied into private worker scratch at startup |

`canfar-pool register` always uses the login name. There is no flag that
chooses a different Condor identity.

## CADC / Skaha certificate

Skaha session create needs a valid CADC proxy PEM. Submitters run:

```bash
canfar-pool register
```

which copies `~/.ssl/cadcproxy.pem` into
`$CANFAR_POOL_DIR/var/registrations/$USER/cadcproxy.pem`. The registrations
parent is sticky (`1770`) so each user owns their subdirectory. Condor
IDTOKENS are minted into ops-owned `var/idtokens/$USER@$domain` (group
`skaha-users` can traverse; each file has a read ACL for that user).
They are **not** under `secrets/` — that tree stays mode `0700` for the
POOL signing key, and `chmod 0700` on an ACL-bearing directory zeros the
ACL mask so named-user grants cannot open a path. `canfar-pool env` copies
the token into `~/.condor/tokens.d`. Client `status` reports proxy expiry
from `~/.ssl/cadcproxy.pem` only; the registration copy is for the
scheduler. The scheduler holds that owner's idle jobs if the registered
PEM is missing or expired.

After register, wait one poll (~30s) then **`eval`** the env (required):

```bash
eval "$(canfar-pool env --pool-dir $CANFAR_POOL_DIR)"
```

If `env` warns that there is no Condor IDTOKEN yet, the registration PEM
is present but the scheduler has not written `var/idtokens/$USER@$domain`.
That mint is ops-side only (needs the POOL signing key under `secrets/`).

A worker reads only its owner’s IDTOKEN from `var/idtokens`, with a fallback
to that owner's token installed by `canfar-pool env`. It stores a private
copy in its scratch directory for authentication to the head. Condor’s
match password authenticates the connection between the execute and submit
daemons. The head’s POOL signing key stays on the head.

### Collector authentication and file modes

On the head, the service account must own the POOL signing key and
daemon tokens under `secrets/`. Keep the directories at mode `0700`
and these files at mode `0600`. HTCondor rejects credentials that are
readable by other users. Pool startup corrects the modes of existing
service-owned files, preserving the key and token contents.

If a worker's `StartLog` reports `read_secure_file` and `100644`,
correct the modes on the named files as the service account and check
`condor_status` after the next collector retry.

### Ops check when mint is stuck

`scheduler_status.json` records who still needs a token and any mint
errors. Scheduler logs go to a file under the pool (not Condor’s
`SchedulerLog` — `condor_master` discards the daemon’s stderr):

```bash
python3 -c "import json; d=json.load(open('$CANFAR_POOL_DIR/scheduler_status.json')); print('pending', d.get('pending_condor_mint')); print('problems', d.get('problems'))"
tail -50 "$CANFAR_POOL_DIR/log/head/CanfarPoolSchedulerLog"
ls -la "$CANFAR_POOL_DIR/var/idtokens/" "$CANFAR_POOL_DIR/var/registrations/"
```

| Signal | Meaning |
| --- | --- |
| `pending_condor_mint: ["user"]` | Certificate registered; token not written yet or last mint failed |
| `problems` / log `cannot mint Condor IDTOKEN` | `condor_token_create` or write to `var/idtokens` failed |
| Token file present, `env` still warns | Submitter must re-`eval` env so the token is copied to `~/.condor/tokens.d` |

The next successful poll clears `pending_condor_mint` for that user. No
head restart is required for a one-off mint once the underlying error is
fixed; for a stuck long-running scheduler process, SIGHUP / reconfig so
`condor_master` respawns `CANFAR_POOL_SCHEDULER`.

## Operator vs submitter

| Role | Commands | Holds |
| --- | --- | --- |
| Operator | `init`, `start`, `stop`, `restart`, `status` | Pool signing key, service token |
| Submitter | `register`, `env`, `status` (own rows only) | Own `~/.ssl/cadcproxy.pem`; never stats another user's registration PEM |
| Scheduler | poll / launch / mint | Ops-readable `var/registrations/<user>/cadcproxy.pem` when acting on behalf of that user |

Details of the schedd and launcher loop: [architecture.md](architecture.md).
