# canfar-pool

Run HTCondor jobs on CANFAR headless sessions. The pool watches for idle
vanilla jobs and starts workers for each user's requested image and
resources. HTCondor matches jobs to those workers.

- [Kickstart](docs/kickstart.md) for submitting a test job with `-spool` and retrieving its files.
- [Operator guide](docs/operator/README.md) for starting, configuring, and troubleshooting a pool.
- [Developer guide](docs/developer/README.md) for the scheduler, generated Condor configuration, tests, and release builds.

## Submit a job

Add the published install to `PATH` and set `CANFAR_POOL_DIR` to the pool
directory from your operator. Register a valid CADC proxy before your first
submission and whenever the proxy is renewed.

```bash
canfar-pool register
# After the scheduler creates your Condor IDTOKEN
eval "$(canfar-pool env)"
condor_submit -spool job.sub
```

When the job shows `C`, use `condor_transfer_data` with the job or cluster ID
to fetch its spooled files.
