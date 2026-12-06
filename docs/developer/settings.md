# Settings (`etc/pool.json`)

Edit the file and wait for the next scheduler poll for image caps (the
scheduler reloads on mtime change). Head/worker Condor knobs that are
baked into `condor_config.*` need `canfar-pool stop` / `start` (or a new
worker session) to take effect.

| Key | Default | Meaning |
| --- | --- | --- |
| `user` | login name | Pool identity user |
| `default_image` | first enabled | Job transform fills `CanfarImage` when missing |
| `images` | `{}` | Map of image reference → `max_workers` |
| `port` | `9618` | Shared port on the head |
| `condor_version` | `24.0.21` | Expected HTCondor version in the shared install |
| `poll_interval` | `30` | Seconds between scheduler polls |
| `max_new_per_cycle` | `64` | Max new sessions per (image, flavour) per poll |
| `create_batch` | `16` | Max replicas per Skaha create |
| `create_concurrency` | `4` | Parallel create requests |
| `create_cooldown` | `300` | Seconds to pause a demand after create failure |
| `register_timeout` | `900` | Delete Running sessions with no slot |
| `noclaim_shutdown` | `600` | Unclaimed worker exit timeout |
| `max_cores` / `max_ram_gb` | `16` / `192` | Largest flavour the scheduler will request |
| `memory_margin` | `0.05` | Fraction kept free by memguard (≥ 256 MB) |
| `job_lease` | `300` | Seconds before a vanished worker's job is requeued |
| `max_job_starts` | `10` | Hold jobs started more times than this |
| `use_ccb` | `true` | Workers register via CCB |
| `http_timeout` | `120` | Skaha HTTP timeout |
| `registry_url` | CANFAR resource-caps | IVOA registry file |
| `skaha_uri` | `ivo://cadc.nrc.ca/skaha` | Registry URI of Skaha |
| `certificate` | `~/.ssl/cadcproxy.pem` | Proxy passed to every canfar Session |
| `release_dir` | set at first start | Pinned shared release path |

Example:

```json
{
  "user": "alice",
  "default_image": "images.canfar.net/lsst/sciplat-lab:20261107",
  "images": {
    "images.canfar.net/lsst/sciplat-lab:20261107": 200,
    "images.canfar.net/skaha/astroml:latest": 20
  },
  "max_new_per_cycle": 64,
  "noclaim_shutdown": 300
}
```
