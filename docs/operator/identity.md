# Credentials and authentication

A CADC proxy lets the scheduler start CANFAR sessions as a submitter.
A Condor IDTOKEN lets that submitter, and the workers started for them,
connect to the Condor pool.

| Who connects | Credential |
| --- | --- |
| Head daemons | The service account's IDTOKEN from `secrets/tokens.d/service.token`. |
| Submitter | An IDTOKEN for their login in the pool's trust domain, usually `canfar-shared`. |
| Worker | The job owner's IDTOKEN, copied to private scratch during startup. |

## How registration works

`canfar-pool register` uses the submitter's login name and copies
`~/.ssl/cadcproxy.pem` to
`$CANFAR_POOL_DIR/var/registrations/$USER/cadcproxy.pem`. Submitters can
create their own directory under the sticky registrations parent. The
scheduler can read the registered proxy and may hold that user's idle
jobs if the proxy is missing or expired. The proxy expiry shown in a
submitter's `status` comes from their local proxy. Register again after
renewing it so the scheduler sees the renewal.

The scheduler uses the head's signing key to mint the user's IDTOKEN
under `var/idtokens`. The submitters' group can traverse this directory.
A per-user ACL lets the owner read their token. `canfar-pool env` installs
a copy in `~/.condor/tokens.d`. Workers read the shared token for their
owner, with a fallback to the owner's token installed by `env`, and stage
a copy in their own scratch at mode `0600`. After matching a job, HTCondor
uses a match password to authenticate between the submit and execute
daemons.

## When a submitter is waiting for a token

After registering, wait for the scheduler to poll, then run
`eval "$(canfar-pool env)"` again. If the warning persists, the operator
can check `pending_condor_mint` and `problems` in
`scheduler_status.json`, then read the scheduler log.

```bash
tail -n 50 "$CANFAR_POOL_DIR/log/head/CanfarPoolSchedulerLog"
```

A mint error can point to the signing key, an ACL on `var/idtokens`, or a
failure in `condor_token_create`. The scheduler checks again on later
polls. Once the token is available, the submitter reruns
`eval "$(canfar-pool env)"` to install it.

## When a worker cannot authenticate

The head's signing key and daemon tokens live under `secrets/` and are
owned by the service account. The directories use mode `0700`, and the
files use `0600`. Pool startup fixes these modes on existing
service-owned credentials.

If a worker's `StartLog` reports `read_secure_file`, check which path
Condor is trying to read and its owner and mode. The current worker
configuration looks for its IDTOKEN in private scratch. An older running
session may still use the previous configuration or credentials. Compare
with a newly launched worker before replacing a stale session.
