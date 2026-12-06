# Identity and privilege

## Today (per-user pool)

A Skaha headless session runs as the uid of the user whose certificate
created it. The unprivileged HTCondor startd inside that session can only
run jobs as that same user. Therefore:

- The head, scheduler and workers all run as the submitting user.
- No setuid helper and no ID mapping are required.
- The worker `START` expression also requires
  `TARGET.Owner == MY.CanfarOwner`, so a job submitted as another user
  (if that were possible in this pool) would not match.

FS + IDTOKENS authentication binds every Condor daemon and tool to
`user@canfar-pool-<user>`.

## Roadmap: central multi-user service

A Condor service outside the science containers (analogous to Skaha
itself) would need:

1. **Delegated credentials** so the service can create Skaha sessions on
   behalf of each user (or a per-user agent that holds the user's proxy).
2. **Submit-side isolation**: either a schedd per user, or a privileged
   schedd that maps jobs to the correct unix uid — which conflicts with
   the preference that no client component run privileged.
3. **Image still on the job** (`CanfarImage`), which is already the
   submit interface used here and accepted by BPS via `+CanfarImage`.

That service is out of scope for this package; the per-user pool is the
stepping stone that keeps the same job attributes.
