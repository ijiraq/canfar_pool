# Architecture

## Head and workers

The head runs a standard HTCondor collector, negotiator, and schedd under
`condor_master`. It also runs `canfar_pool.scheduler`, which looks at the
queue and asks Skaha to start headless sessions. The negotiator matches
jobs to the slots those sessions advertise.

Each session runs under the job owner's CANFAR account.
`libexec/startd.sh` sets up the worker's private scratch and IDTOKEN, starts
the memory guard, and runs a foreground `condor_master` with one fixed
Condor slot. The startd checks the job owner, image, and requested
resources before accepting a job. Workers connect to the head's
collector and use Condor Connection Brokering by default.

The pool directory holds the generated Condor configuration, queue and
spool, daemon logs, `head.addr`, and registration records. The head uses
`run/head` as its HTCondor `LOCAL_DIR`. The pool directory stays on ARC
when the head session is replaced. The published install supplies the
Python package, scripts, and HTCondor binaries.

## Images and resource sizes

The scheduler groups idle vanilla jobs by owner, image, and resource
size. It reads `CanfarImage` from the job ad. If the operator set
`default_image`, a schedd transform fills it in for vanilla jobs that
omit it.

A fixed-size worker uses a label such as `c1-m3`. It comes from the
requested CPU count and the memory request rounded up to a whole GB.
When the memory request is below 1024 MB or missing, the scheduler asks
Skaha for a flexible allocation by omitting CPU and RAM from the request.
The flexible worker advertises one CPU and `flex_ram_gb` of memory to
Condor. The worker name encodes the owner prefix, image identifier,
resource size, batch, and replica number so the scheduler can recognize
the session on later polls.

## What the scheduler does each pass

1. Reload pool settings if the file changed and mint tokens for users
   whose registrations need one.
2. Query the schedd for idle vanilla jobs and read the shared worker ads
   from the collector. List headless sessions from Skaha per owner. If a
   listing fails, keep the last known inventory for that owner and pause
   their new launches until a listing succeeds.
3. Reconcile worker ads and session IDs or names. A session that Skaha
   reports as running without a matching Condor ad counts as
   `unregistered`. This still counts against the user's worker cap.
4. Launch sessions for unmet demand within each user's image cap and any
   pool-wide limit. The first time an owner requests an image, the
   scheduler adds it with `default_max_workers` as that user's cap.
5. If peaceful retirement is enabled, ask eligible workers to exit when
   needed to enforce an image cap or free a place for another owner at the
   shared limit. HTCondor's EffectivePriority and current worker counts
   guide those handoffs. The scheduler prefers an available worker when
   choosing a session to retire.
6. Write a snapshot to `scheduler_status.json` for `canfar-pool status`.
   The scheduler may also hold an owner's idle jobs if the registered
   CADC proxy is missing or expired.

Retirement requests are files under `var/worker-retirements`. A capable
worker checks for its own session ID every 15 seconds and uses
`condor_off -peaceful -master` against its local master. This lets its job
finish before the session exits. The scheduler keeps counting the session
until it disappears from Skaha, and accounts for its future departure
when planning further retirements. It only requests retirement for
registered workers that advertise support.

## Spooled submissions

There are two transfers to consider.

1. **Submitter to head.** With `condor_submit -spool`, the client stages the
   job on the head. HTCondor rewrites the job's `Iwd` to its directory in
   the spool and records the original directory as `SUBMIT_Iwd`. The
   head's `condor_shadow` can open its working directory even when the
   submit directory is private.
2. **Head to worker.** `should_transfer_files` controls whether HTCondor
   sends files to the execute sandbox. The shared-ARC example sets it to
   `NO`, uses `remote_initialdir = $$([SUBMIT_Iwd])`, and runs an
   executable already on ARC. Jobs that set `YES` can use staged inputs
   in their execute sandbox.

When `require_spool` is enabled, the generated head configuration checks
new vanilla job ads for HTCondor's spooling-input hold (status 5, hold
code 16). This check rejects a vanilla submission that does not use
spooling. Workflow clients can use the equivalent HTCondor API
operation. The generated job transform copies the original `Iwd` to
`RemoteIwd` if the job leaves it unset. The schedd applies the transform
before it rewrites `Iwd` to the spool.

In the [Kickstart example](../kickstart.md#submit-a-test-job), `log` is the
Condor event log and the relative `output` and `error` paths receive stdout
and stderr through the shadow while the job runs. All three files can be
retrieved with `condor_transfer_data` once the job is completed. This
works with file transfer set to `NO` because the two streams are enabled
explicitly. Files the program writes directly to ARC stay where the
program writes them. HTCondor records `StageOutFinish` when the download
completes.

## Registry and credentials

The scheduler discovers Skaha through the IVOA registry. It resolves
`skaha_uri` in the resource-caps registry, uses the platform session
capability with certificate authentication, and strips the trailing
`/session` to get the client base URL. The resolved endpoint is stored in
`etc/skaha_endpoint.json`.

The scheduler uses each owner's registered CADC proxy for Skaha calls.
Condor IDTOKENs are minted with the head's POOL signing key and distributed
to submitters and workers as described in the
[operator credentials guide](../operator/identity.md).
