# Packaging and publishing

## Build a release

From the checkout, run the build script with a dedicated install prefix.

```bash
./tools/build_release.sh /arc/share/jkavelaars/canfar-pool
```

The build needs `uv`, Python 3 for the build script, network access to PyPI
and the HTCondor download server, and write access to the prefix. It
bundles CPython and installs the package and its dependencies into a
virtual environment. The build also copies the scripts and documentation
and installs the HTCondor binaries.

Use a new version or a fresh prefix when building for a live service.
The build replaces the target version directory and the two HTCondor
build directories within that prefix. Keep the prefix separate from the
live pool directory and readable by submitters and workers.

## Installed layout

```text
PREFIX/
  bin/canfar-pool
  current -> releases/<version>
  releases/<version>/
    python/                # Entry points to the bundled interpreter
    python-uv/             # Bundled CPython
    venv/                  # canfar-pool and its Python dependencies
    libexec/               # startd.sh, scheduler.sh, memguard.py
    docs/
    VERSION
  condor/
    deb13/                 # HTCondor for glibc 2.38 or newer
    el8/                   # HTCondor for older glibc
    current -> deb13 or el8
```

The wrapper runs the Python CLI from `current`. The pool records a
`release_dir` so the running scheduler and new workers use the specified
release. Condor binaries are picked according to the machine's glibc
version. See the [Operator guide](../operator/README.md#use-a-new-release)
for switching a running pool to a new release.

## Use a checkout

After [installing the development dependencies](README.md#run-the-tests),
run `canfar-pool --help` or `./bin/canfar-pool --help` from the checkout.
For a local developer pool, `init` or `start` can download HTCondor when
it cannot find an installed build. Use a published release when workers
will run in separate CANFAR sessions.
