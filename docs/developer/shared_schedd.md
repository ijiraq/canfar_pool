# Pool service (formerly “shared schedd”)

This document used to describe a separate `canfar-pool shared …` mode.
That mode is the **only** mode now: one pool tree, multi-owner scheduler,
sticky registrations, and a flat CLI.

Use:

```bash
export CANFAR_POOL_DIR=/arc/share/jkavelaars/canfar-condor-server
canfar-pool init
canfar-pool start
canfar-pool register    # submitters
eval "$(canfar-pool env)"
```

See [architecture.md](architecture.md), [identity.md](identity.md), and
[../kickstart.md](../kickstart.md).
