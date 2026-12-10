# Pool settings

Edit `etc/pool.json` under `CANFAR_POOL_DIR`. The scheduler picks up
changes such as `max_pool_workers` and `soft_drain` on its next poll.
Changes to the generated Condor configuration, including `require_spool`,
`default_image`, and the head port, take effect after
`canfar-pool stop` and `canfar-pool start`. Existing workers can keep their
startup configuration until they exit.

Pools with only the older `etc/server.json` can still load it. The next
save writes `etc/pool.json`.

| Key | Default | What it controls |
| --- | --- | --- |
| `domain` | `canfar-shared` | Condor trust, UID, and filesystem domain. |
| `service_user` | Login name | Account that runs `condor_master` and the worker scheduler. |
| `require_spool` | `false` | Require `condor_submit -spool` or equivalent for new vanilla jobs. Use their original submit directory on the worker unless the job supplies `remote_initialdir`. |
| `default_image` | Empty | Image assigned when a vanilla job omits `CanfarImage`. |
| `default_max_workers` | `20` | Initial cap when the scheduler adds an image for a user. |
| `port` | `9618` | Port used by the head. |
| `condor_version` | `24.0.21` | HTCondor version to download when a build is needed. |
| `poll_interval` | `30` | Seconds the scheduler waits between passes. |
| `max_new_per_cycle` | `20` | Most sessions launched per user, image, and resource size in one pass. |
| `create_concurrency` | `4` | Number of Skaha creation threads when the scheduler starts. |
| `max_pool_workers` | `0` | Shared worker-session limit. Zero leaves the shared budget unlimited. |
| `soft_drain` | `true` | Allow workers to finish their current job and retire to enforce image caps or free space for another user. |
| `max_drain_per_cycle` | `20` | Maximum retirement requests per pass across the pool. |
| `noclaim_shutdown` | `600` | Seconds before an unclaimed Condor worker shuts down. |
| `max_cores` / `max_ram_gb` | `32` / `192` | Largest fixed resource size the scheduler will request. |
| `flex_ram_gb` | `32` | Memory advertised to Condor by a flexible worker. |
| `memory_margin` | `0.05` | Fraction of memory the worker's memory guard tries to keep free. |
| `job_lease` | `300` | Default job lease duration in seconds. |
| `max_job_starts` | `10` | Hold an idle vanilla job when its start count exceeds this limit, unless it sets `JobMaxRetries`. |
| `use_ccb` | `true` | Enable Condor Connection Brokering for worker contact addresses. |
| `http_timeout` | `120` | Skaha HTTP timeout in seconds. |
| `registry_url` | CANFAR resource-caps URL | IVOA registry used to locate Skaha. |
| `skaha_uri` | `ivo://cadc.nrc.ca/skaha` | Registry entry for Skaha. |
| `hold_on_expired_token` | `true` | Hold a user's idle jobs when the registered CADC proxy is missing or expired. |
| `ops_group` | `canfar-condor-ops` | Group that can read registered proxies for the service. |
| `submitters_group` | `skaha-users` | Group that can create registration directories and traverse the IDTOKEN directory. |
| `release_dir` | Set at first init or start | Path to the release used for the scheduler and new workers. |

`register_timeout` and `token_ttl` are accepted settings reserved for
future use. The current scheduler does not clean up unregistered sessions
on a timer or use `token_ttl` to set IDTOKEN lifetime.

## Change a user's worker cap

Each user's caps are in `var/user-caps/USER.json`. Each number is the
total worker limit for that image across resource sizes. For example,
this is a cap of 20 sessions for one image.

```json
{
  "user": "aakash05",
  "images": {
    "images.canfar.net/skaha/astroml:latest": 20
  }
}
```

Changing `default_max_workers` affects newly added entries. To change an
existing cap, edit that user's entry. See
[sharing capacity](README.md#share-capacity-between-users) for the
interaction with the pool-wide limit.
