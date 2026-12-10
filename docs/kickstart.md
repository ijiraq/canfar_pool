# canfar-pool kickstart

Use HTCondor to run jobs in CANFAR headless sessions. The pool launches a
worker with the image and resources a job needs. The worker runs as the
person who submitted the job.

If you run the pool, start with the [Operator guide](operator/README.md).
If you have a pool to submit to, follow the steps below.

## Connect to the pool

You need a CANFAR account, a valid CADC proxy at `~/.ssl/cadcproxy.pem`, and
the install and pool paths from your operator. The paths here are examples.

```bash
export PATH=/arc/share/jkavelaars/canfar-pool/bin:$PATH
export CANFAR_POOL_DIR=/arc/share/jkavelaars/canfar-condor-server

canfar-pool register
```

Register again when your proxy is renewed. The scheduler creates your Condor
IDTOKEN on a poll after registration. Once the token is ready, set up each
new submit shell and check that it can see the queue.

```bash
eval "$(canfar-pool env)"
condor_q
```

If `env` says the IDTOKEN is missing, wait for another scheduler poll and
run it again. If that persists, ask the operator to check
[token creation](operator/identity.md#when-a-submitter-is-waiting-for-a-token).

## Submit a test job

Run `condor_submit -spool` from the ARC directory where you want the job to
start. Spooling gives the scheduler and its `condor_shadow` process a working
directory on the head that they can access. The worker can then use your
original ARC directory under your own account. Without spooling, jobs from
private directories can go on hold with `Cannot access initial working
directory`. The head can require `-spool` for new vanilla jobs through the
[`require_spool` setting](operator/settings.md).

The example runs a script that already lives on ARC. Use your own path in
`executable` and make sure the script is executable. For a quick test, the
script can contain the following.

```sh
#!/bin/sh
printf '%s\n' "$*"
printf '%s\n' 'This line goes to stderr.' >&2
```

Save this submit description as `job.sub`.

```condor
MY.CanfarImage = "images.canfar.net/skaha/astroml:latest"
request_cpus = 1
request_memory = 1024
executable = /arc/home/aakash05/script.sh
arguments = hello from $(Cluster).$(Process)
log    = hello.$(Cluster).$(Process)
output = hello.$(Cluster).$(Process).out
error  = hello.$(Cluster).$(Process).err
universe = vanilla
should_transfer_files = NO
remote_initialdir = $$([SUBMIT_Iwd])
transfer_executable = False
stream_output = True
stream_error = True
queue 4
```

```bash
condor_submit -spool job.sub
```

Save the cluster ID printed by `condor_submit`. HTCondor applies the settings
above `queue 4` to all four jobs.

- `remote_initialdir` uses the original submit directory on the worker. The
  worker opens the ARC script and any other ARC inputs as your account.
- `should_transfer_files = NO` and `transfer_executable = False` are for this
  shared-filesystem example. With `should_transfer_files = YES`, you can
  give HTCondor job inputs to copy to the execute sandbox.
- `log` records Condor events such as when the job starts and exits.
  `output` and `error` name the files for stdout and stderr. With streaming
  enabled and these relative file names, the streams go to the head spool
  while the job runs. Files the script writes directly to ARC are already
  there.

This job asks for one CPU and 1024 MB, which gives a `c1-m1` worker. The
pool rounds fixed memory requests up to the next whole GB. A request below
1024 MB, including HTCondor's default when you omit it, asks for a flexible
worker with one advertised CPU. You can omit `MY.CanfarImage` if the operator
has set a default image.

## Retrieve the log, stdout, and stderr

In the same submit environment, wait until the jobs show `C` (completed,
or `JobStatus = 4`). Replace `12345` with your cluster ID.

```bash
cluster=12345
condor_q "$cluster" -nobatch
condor_transfer_data "$cluster"
```

Use a job ID such as `12345.0` to fetch just one job. With the relative file
names above, the files return to the original submit directory. For job
`12345.0`, look for `hello.12345.0` (Condor event log),
`hello.12345.0.out` (stdout), and `hello.12345.0.err` (stderr).

HTCondor's default for a spooled job is to keep the completed entry and
files available for up to ten days. The entry can still show `C` after you
fetch the files. While the job is in the queue, you can confirm that
retrieval finished by checking for a `StageOutFinish` timestamp.

```bash
condor_q "$cluster" -af ClusterId ProcId JobStatus StageOutFinish
```

See [completed-job cleanup](operator/README.md#completed-jobs-and-spool-space)
if you want completed entries to clear as soon as their files are retrieved.

## Submit through LSST BPS

Use a BPS submission path that supports spooling if your operator has
enabled `require_spool`. Test one small workflow first. A typical fixed
request of 2048 MB uses a `c1-m2` worker with one CPU. To choose an image,
set `+CanfarImage` in the Condor profile.

```yaml
site:
  canfar:
    profile:
      condor:
        +CanfarImage: "images.canfar.net/skaha/astroml:latest"
```

For the BPS plugin that omits `request_memory` when `requestMemory` is zero,
set `requestMemory: 0` and leave `memoryMultiplier` unset to request flexible
workers.
