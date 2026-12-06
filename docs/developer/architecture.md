# Architecture

## Components

```
┌──────────────────────────── submit / head session ───────────────────────────┐
│  condor_submit / DAGMan / bps                                                 │
│       │                                                                       │
│  condor_master ── SHARED_PORT / COLLECTOR / NEGOTIATOR / SCHEDD               │
│       │                                                                       │
│       └── CANFAR_POOL_SCHEDULER  (python -m canfar_pool.scheduler)            │
│                 │  polls idle jobs + slots by (CanfarImage, flavour)          │
│                 └── canfar (certificate + registry URL) → create / destroy     │
└───────────────────────────────│───────────────────────────────────────────────┘
                                │ TCP (workers → head; CCB)
┌───────────────────────────────▼───────────────────────────────────────────────┐
│  Skaha headless session (worker), uid of the submitting user                  │
│  libexec/startd.sh → memguard.py + condor_master (STARTD, one fixed slot)     │
│  START: same CanfarImage, flavour, and Owner                                  │
└───────────────────────────────────────────────────────────────────────────────┘
```

Shared state lives in one pool directory on `/arc` (configs, signing key,
spool, logs, `head.addr`). HTCondor binaries and the Python package come
from the shared install (`CANFAR_POOL_PREFIX`). Session scratch stays on
`/scratch`.

## Images and flavours

- **Flavour** `c<cores>-m<ramGB>` from `RequestCpus` / `RequestMemory`.
- **Image** from job attribute `CanfarImage`, or the pool `default_image`
  via a schedd job transform when the attribute is missing.
- The scheduler keys demand, slots, in-flight creates and cooldowns by
  `(image, flavour)`. Each image has its own `max_workers` cap.
- Session names: `cfp-<pool4>-<slug>-cN-mM-<stamp>-<n>` (≤ 49 characters).
  `<pool4>` is four hex digits of the pool directory path so two pools of
  the same user do not reap each other's workers.

## Scheduler loop

Each poll (default 30 s):

1. Reload `etc/pool.json` if its mtime changed.
2. Query idle vanilla jobs and startd slots (`CanfarPool == pool4`).
3. List Skaha headless sessions with this pool's prefix.
4. Per (image, flavour), launch enough sessions to cover idle work beyond
   unclaimed slots, starting sessions, and in-flight creates, capped by
   the image's `max_workers` and `max_new_per_cycle`.
5. Report idle jobs whose image is not enabled; do not launch them.
6. Delete Running sessions that never show a slot within `register_timeout`.

Workers with no claim exit after `noclaim_shutdown`; there is no explicit
scale-down.

## Registry discovery

Skaha is found through the IVOA registry, not a hard-coded URL:

1. GET `registry_url` (default `https://www.canfar.net/reg/resource-caps`),
   a plain-text `URI = URL` file.
2. Take the capabilities URL for `skaha_uri` (default
   `ivo://cadc.nrc.ca/skaha`).
3. Parse with `pyvo.io.vosi.parse_capabilities`.
4. Prefer capability `http://www.opencadc.org/std/platform#session-1` with
   security method `ivo://ivoa.net/sso#tls-with-certificate`.
5. Strip trailing `/session` → base URL for the `canfar` client
   (today `https://ws-uv.canfar.net/skaha/v1`).

The result is cached in `etc/skaha_endpoint.json`. If the registry is
unreachable, the cached URL is used and `status` reports the problem.

To point a pool at another Skaha instance, set `registry_url` and/or
`skaha_uri` in `pool.json`. Automatic discovery of other Skaha services
via a registry-of-registries is not designed yet.

## Authentication

Every Skaha call builds
`Session(certificate=settings.certificate, url=<endpoint>, timeout=…)`.
That forces runtime credentials so the saved `~/.canfar/config.yaml`
login record (which can go stale while the PEM file stays valid) is never
read.
