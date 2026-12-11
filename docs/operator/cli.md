# Commands and environment

Run lifecycle commands on the head as the service account. Submitters
run `register`, `env`, and `status` from their own sessions.

| Command | What it does |
| --- | --- |
| `init` | Prepare the pool directory, signing key, and configuration. |
| `start` | Start the HTCondor daemons and worker scheduler on this host. |
| `restart` | Start on a replacement host after the old head dies. It checks whether the previous head still responds. |
| `stop` | Stop the head and keep its queue and spool. |
| `status` | Show the last scheduler snapshot. Operators see pool-wide demand and submitters see their own rows. |
| `register` | Store your CADC proxy so the scheduler can launch your workers and mint your Condor IDTOKEN. |
| `env` | Install your Condor IDTOKEN and print the shell commands to configure the client. Run `eval "$(canfar-pool env)"` in each submit shell. |

Use `canfar-pool --help` for available commands and
`canfar-pool COMMAND --help` for command options. Add `-v` for more verbose
logging.

| Variable | What it selects |
| --- | --- |
| `CANFAR_POOL_DIR` | Pool directory, defaulting to `~/canfar-condor-server`. You can also use `--pool-dir`. |
| `CANFAR_SHARED_POOL_DIR` | Older alias, used when `CANFAR_POOL_DIR` is unset. |
| `CANFAR_POOL_PREFIX` | Published install directory, set by its command wrapper. |
| `CANFAR_POOL_RELEASE` | Version directory resolved from the install's `current` link, set by the wrapper. |

See [Build and install the stack](README.md#build-and-install-the-stack) for
how the install and pool directories are laid out.

If the shell reports a missing token, see
[when a submitter is waiting for a token](identity.md#when-a-submitter-is-waiting-for-a-token).
