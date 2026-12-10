# Settings (`etc/pool.json`)

Edit the file and wait for the next scheduler poll for caps (the scheduler
reloads on mtime change). Head/worker Condor knobs baked into
`condor_config.*` need `canfar-pool stop` / `start` (or a new worker) to
take effect.

If only legacy `etc/server.json` exists, it is loaded; the next save
writes `etc/pool.json`.

| Key | Default | Meaning |
| --- | --- | --- |
| `domain` | `canfar-shared` | Condor TRUST/UID/FILESYSTEM domain |
| `service_user` | login name | Account that runs `condor_master` |
| `require_spool` | `false` | Require submit-side spooling for new vanilla jobs and use their original submit directory on the worker. Takes effect on head restart. |
| `default_image` | `""` | Job transform fills `CanfarImage` when missing |
| `default_max_workers` | `20` | Cap when auto-enabling a new image for a user |
| `port` | `9618` | Shared port on the head |
| `condor_version` | `24.0.21` | HTCondor version when downloading into the prefix |
| `poll_interval` | `30` | Seconds between scheduler polls |
| `max_new_per_cycle` | `20` | Max new sessions per (owner, image, flavour) per poll |
| `create_concurrency` | `4` | Parallel Skaha create requests |
| `max_pool_workers` | `0` | Shared worker-session budget. Zero leaves cross-user capacity uncapped. |
| `soft_drain` | `true` | Request peaceful retirement for image-cap overshoot and cross-user handoffs at the shared budget |
| `max_drain_per_cycle` | `20` | Retirement requests per poll across all owners |
| `register_timeout` | `600` | Reserved for unregistered-worker cleanup |
| `noclaim_shutdown` | `600` | Unclaimed worker exit timeout |
| `max_cores` / `max_ram_gb` | `32` / `192` | Largest fixed flavour the scheduler will request |
| `flex_ram_gb` | `32` | Condor MEMORY ceiling for flexible (`flex`) workers |
| `memory_margin` | `0.05` | Fraction kept free by memguard |
| `job_lease` | `300` | Seconds before a vanished worker's job is requeued |
| `max_job_starts` | `10` | Hold jobs started more times than this |
| `use_ccb` | `true` | Workers register via CCB |
| `http_timeout` | `120` | Skaha HTTP timeout |
| `registry_url` | CANFAR resource-caps | IVOA registry file |
| `skaha_uri` | `ivo://cadc.nrc.ca/skaha` | Registry URI of Skaha |
| `token_ttl` | 7 days | Hint for Condor token lifetime |
| `hold_on_expired_token` | `true` | Hold idle jobs when PEM missing/expired |
| `ops_group` | `canfar-condor-ops` | Group for sticky registrations parent |
| `submitters_group` | `skaha-users` | Group allowed to create registration dirs |
| `release_dir` | set at first init | Pinned shared release path |

Per-user image caps: `var/user-caps/<user>.json` (not in `pool.json`).

Example:

```json
{
  "service_user": "jkavelaars",
  "default_image": "images.canfar.net/lsst/sciplat-lab:20261107",
  "default_max_workers": 20,
  "max_new_per_cycle": 20
}
```
