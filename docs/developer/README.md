# canfar-pool developer guide

| Document | Contents |
| --- | --- |
| [Architecture](architecture.md) | Head, workers, images, scheduler loop, registry discovery |
| [CLI](cli.md) | `canfar-pool` subcommands |
| [Settings](settings.md) | `etc/pool.json` |
| [Packaging](packaging.md) | Building and publishing under `/arc/share` |
| [Identity](identity.md) | Why the pool stays unprivileged; roadmap to a central service |

User-facing quick start: [../kickstart.md](../kickstart.md).

Source checkout:

```bash
cd /arc/home/jkavelaars/Develop/canfar_cloud_scheduler/canfar_pool
pip install -e ".[test]"
pytest
```

The live NewHorizons `skaha-pool` tree
(`/arc/home/jkavelaars/Develop/canfar_cloud_scheduler/skaha_scheduler`)
is a separate package and must not be edited while that pool is running.
