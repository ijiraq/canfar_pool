# Operator guide

Use this guide to run the head, set pool limits, and diagnose jobs or workers
that are stuck. Send submitters to the [Kickstart](../kickstart.md). If you
are changing the package, see the [Developer guide](../developer/README.md).

- [Commands and environment](cli.md)
- [Pool settings and per-user image caps](settings.md)
- [Credentials and authentication](identity.md)

## Build and install the stack

From the source checkout, run the build script with an absolute path to a
dedicated install directory on ARC. The build needs Python 3 and `uv` on
`PATH`, network access to PyPI and the HTCondor download server, and write
access to the install directory. The script takes the install path as its
argument. There are no CANFAR Pool variables to export for the build.

```bash
./tools/build_release.sh /arc/share/jkavelaars/canfar-pool
```

The install prefix contains the software shared by the head, submitters,
and workers. Give those accounts read and directory traversal access.

- `bin/canfar-pool` is the command wrapper. It runs the CLI from the
  version selected by `current`.
- `releases/<version>/` contains bundled CPython, the virtual environment
  with CANFAR Pool and its Python dependencies, and the service scripts.
- `condor/deb13/` and `condor/el8/` contain HTCondor executables and
  libraries. The build sets `condor/current` for the build host. The head
  and workers select a build for their own host's glibc at runtime.

Choose a separate ARC directory for the pool state. The service account
needs write access there. Each pool has its own `etc/` configuration,
`spool/` queue and job files, `log/` logs, and credentials under `secrets/`
and `var/`. Multiple pools can use the same published software with
different state directories. The build replaces software in its target
prefix, so use a fresh prefix when staging an upgrade for a running
service. See [Use a new release](#use-a-new-release).

## Start the head

Run these commands as the pool service account in the session that will
host the head. Use the same pool directory when starting a replacement
head so it can recover the queue and spool from ARC.

```bash
export PATH=/arc/share/jkavelaars/canfar-pool/bin:$PATH
export CANFAR_POOL_DIR=/arc/share/jkavelaars/canfar-condor-server

canfar-pool init
canfar-pool start
canfar-pool status
```

`PATH` selects which installation supplies the `canfar-pool` command.
`CANFAR_POOL_DIR` selects which pool that command operates on. Set it in
operator and submitter sessions that use this pool, or pass `--pool-dir`.
Pointing it at a different directory selects a different pool and its own
state.
If neither is supplied, the CLI checks the older `CANFAR_SHARED_POOL_DIR`
alias before defaulting to `~/canfar-condor-server`.

The wrapper sets `CANFAR_POOL_PREFIX` to its install directory so the CLI
can find the bundled HTCondor. It sets `CANFAR_POOL_RELEASE` to the version
directory resolved from `current`. The wrapper supplies both automatically.
On first initialization, the pool records the release path in
`etc/pool.json` as `release_dir` for the scheduler and worker bootstrap.
Publishing a new `current` changes which CLI the wrapper runs. Switching an
existing pool's recorded service release is a separate step.

`init` prepares the directory, configuration, and signing key. `start`
runs the HTCondor daemons and the worker scheduler. After the head
session dies, use `canfar-pool restart` from its replacement and point it
at the same pool directory. For a planned restart of a live head, use
`canfar-pool stop` then `canfar-pool start` on the head. The job queue and
spool stay on disk.

### Use a new release

Build or obtain a [published release](../developer/packaging.md) that
submitters and workers can read. During a maintenance window, stop the
head from its current environment. Set `release_dir` in `etc/pool.json`
to the new release directory, update the install on `PATH` if its prefix
changed, and start the head. New workers use the configured bootstrap.
Older sessions keep the credentials and startup environment they had
when they launched.

## Require spooled submissions

Tell submitters to run `condor_submit -spool job.sub` when submitting from
private ARC directories. This gives the head a job directory in its spool
that `condor_shadow` can access. The worker can still open the original
directory under the submitter's account.

To enforce this for new vanilla jobs, set `"require_spool": true` in
`etc/pool.json` and stop and start the head so it regenerates its Condor
configuration. The setting defaults to `false`. When enabled, the head
also sets the worker's initial directory to the original submit directory
unless the job already sets `remote_initialdir`. Existing jobs keep the
attributes they were submitted with.

Check that each workflow tool can spool its vanilla jobs before enabling
the requirement. The submit operation must stage the job on the head.
`should_transfer_files` controls the separate transfer between the head and
the worker. The [test job](../kickstart.md#submit-a-test-job) uses shared ARC
storage and sets it to `NO`. The
[developer notes](../developer/architecture.md#spooled-submissions) explain
how the two steps fit together.

### Completed jobs and spool space

After jobs show `C`, the submitter uses `condor_transfer_data` with their
job or cluster ID to retrieve spooled files. See the
[retrieval example](../kickstart.md#retrieve-the-log-stdout-and-stderr).
A completed job in the queue can be waiting for retrieval. The
`StageOutFinish` timestamp records a finished download. With the HTCondor
default for remote spooling, even downloaded jobs can stay in the queue
until the ten-day retention window ends. Keep the spool intact until the
submitter has the files they need.

For future submissions, a submitter can use this setting to keep completed
jobs until their output is fetched, including beyond the default ten days.

```condor
leave_in_queue = (JobStatus == 4) && (StageOutFinish =?= UNDEFINED || StageOutFinish == 0)
```

Place it above `queue` in the submit file. See the
[HTCondor submit manual](https://htcondor.readthedocs.io/en/24.0/man-pages/condor_submit.html)
for the `leave_in_queue` option.

## Share capacity between users

Set `max_pool_workers` to the total number of worker sessions the pool can
use. A value of zero leaves that shared budget unlimited. Each owner also
has a cap per image, shared across resource sizes.

At the shared limit, if eligible work is waiting for another owner, the
scheduler can ask a worker to retire. It uses HTCondor's EffectivePriority
and the number of sessions each owner already has. A retiring worker lets
its current job finish before it exits. Watch the `retiring` counts and
retirement messages in `canfar-pool status`.

Set `soft_drain` to `false` to stop new retirement requests. Workers still
act on requests already recorded. Keep `var` and
`var/worker-retirements` writable only by the service account and let
workers read their own requests. The registration directory has its own
[permissions](identity.md).

## Investigate an unregistered worker

`canfar-pool status` shows counts from the last scheduler poll.
`unregistered` counts sessions that CANFAR reports as running and that
have no matching slot in the Condor collector. Check a worker that stays
in this state across several polls.

Run `canfar ps -k headless -s Running` as the owner of the affected
sessions. Compare the session IDs and names with the collector's
`CanfarSessionId` and `CanfarWorker` columns.

```bash
condor_status -constraint 'CanfarPool =?= "shared"' \
  -af CanfarSessionId CanfarWorker CanfarOwner State Activity
```

Use `canfar logs SESSION_ID` to check the worker's startup messages. When
shared logging is available, look in `log/workers/WORKER_NAME/` under the
pool. `StartLog` shows the collector update attempts, `MasterLog` shows
which daemons started, and `SharedPortLog` shows shared-port startup
failures. Workers fall back to local logs if they cannot write to the
shared directory. See the [authentication checks](identity.md) if the
collector rejects updates.
