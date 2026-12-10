# Architecture

## Components

```
┌──────────────────────────── head host / session ─────────────────────────────┐
│  condor_master ── SHARED_PORT / COLLECTOR / NEGOTIATOR / SCHEDD               │
│       │                                                                       │
│       └── CANFAR_POOL_SCHEDULER  (python -m canfar_pool.scheduler)            │
│                 │  polls idle jobs + slots by (Owner, CanfarImage, flavour)   │
│                 │  mints Condor IDTOKENS for new registrations                │
│                 └── per-owner canfar (registered PEM) → create / destroy      │
└───────────────────────────────│───────────────────────────────────────────────┘
                                │ TCP (workers → head; CCB)
┌───────────────────────────────▼───────────────────────────────────────────────┐
│  Skaha headless session (worker), uid of the job Owner                        │
│  libexec/startd.sh → memguard.py + condor_master (STARTD, one fixed slot)     │
│  START: same CanfarImage, flavour, and CanfarOwner == Owner                   │
└───────────────────────────────────────────────────────────────────────────────┘
```

Shared state lives in one pool directory (`$CANFAR_POOL_DIR`): configs
(`etc/pool.json`, with read-fallback from legacy `etc/server.json`),
signing key, spool, logs, `head.addr`, and sticky
`var/registrations/<user>/`. HTCondor binaries and the Python package come
from the published install (`CANFAR_POOL_PREFIX`). The head's LOCAL_DIR is
`run/head` under the pool tree so a restart after a session death keeps
layout conventions while spool stays on `/arc`.

Privacy is the path: `/arc/share/…` for a multi-user service, or a home
directory for a private tree. There is no separate “personal mode” in code.

## Images and flavours

- **Flavour** `c<cores>-m<ramGB>` from `RequestCpus` / `RequestMemory`, or
  `flex` when `RequestMemory` is missing or below 1 GB. Flexible launches
  omit Skaha `cores` and `ram` (server flexible policy); the worker
  advertises 1 CPU and `flex_ram_gb` of MEMORY.
- **Image** from job attribute `CanfarImage`, or the pool `default_image`
  via a schedd job transform when the attribute is missing.
- The scheduler keys demand by `(owner, image, flavour)`. Per-user caps
  live in `var/user-caps/<user>.json`; unknown images are auto-enabled at
  `default_max_workers`.
- Session names: `cfs-<owner>-<slug>-cN-mM-<stamp>-<n>` or `…-flex-…`
  (≤ 49 characters).

## Scheduler loop

Each poll (default 30 s):

1. Reload `etc/pool.json` if its mtime changed.
2. Mint Condor IDTOKENS for registrations that have a certificate only.
3. Query idle vanilla jobs and startd slots (`CanfarPool == "shared"`).
4. List Skaha headless sessions per owner prefix.
5. Soft drain (when `soft_drain` is true), cloudscheduler-style — never
   destroy a slot with Condor `Activity == Busy`:
   - Cap overshoot: if `(owner, image)` occupancy exceeds that user's
     image cap, destroy soft sessions (Pending first, then Unclaimed,
     then Claimed/Idle) until under cap or `max_drain_per_cycle`.
   - Priority reclaim: if a better Condor EffectivePriority owner has
     Running shortfall (`idle_jobs - useful_slots`; Pending does not
     count as useful), soft-drain worse-priority owners' surplus the
     same way, throttled by the remaining drain budget.
6. Launch enough sessions to cover idle work beyond unclaimed slots,
   starting sessions, and in-flight creates, capped by the user's image
   cap and `max_new_per_cycle`.
7. Hold idle jobs when that owner's registered certificate is missing or
   expired (`hold_on_expired_token`).
8. Delete Running sessions that never show a slot within `register_timeout`.

Workers with no claim also exit after `noclaim_shutdown`. Soft drain is
the explicit cross-user scale-down; owner-private `START` still prevents
Condor from matching one user's jobs onto another's slots.

## Registry discovery

Skaha is found through the IVOA registry, not a hard-coded URL:

1. GET `registry_url` (default `https://www.canfar.net/reg/resource-caps`).
2. Take the capabilities URL for `skaha_uri` (default
   `ivo://cadc.nrc.ca/skaha`).
3. Prefer capability `http://www.opencadc.org/std/platform#session-1` with
   security method `ivo://ivoa.net/sso#tls-with-certificate`.
4. Strip trailing `/session` → base URL for the `canfar` client.

The result is cached in `etc/skaha_endpoint.json`.

## Authentication

Submitters copy `~/.ssl/cadcproxy.pem` into
`var/registrations/$USER/cadcproxy.pem` via `canfar-pool register`. The
scheduler mints `$USER@canfar-shared` Condor IDTOKENS with the POOL signing
key. Skaha creates use the registered PEM (never a shared home PEM for
another user). See [identity.md](identity.md).
