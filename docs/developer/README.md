# Developer guide

Start here if you are changing how the pool works. For running a pool or
looking up a setting, see the [Operator guide](../operator/README.md).
For submitting jobs, see the [Kickstart](../kickstart.md).

- [Architecture](architecture.md) describes the scheduler, workers, and the generated submit policy.
- [Packaging and publishing](packaging.md) describes release builds and the installed layout.

## Run the tests

From a checkout, use Python 3.11 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
pytest
```

Use a published install for a pool whose workers run in separate CANFAR
sessions. Those workers need to be able to read the release and the
generated worker configuration from ARC.
