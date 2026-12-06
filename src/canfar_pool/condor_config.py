"""Render the HTCondor configuration of the head and of the workers.

Two files are written under ``etc/`` in the pool directory:

``condor_config.head``
    Central manager and submit node in one session: master, collector,
    negotiator, schedd and the scheduler loop.  The tools (``condor_q``,
    ``bps``) on the head read the same file.

``condor_config.worker``
    Execute node: master and one startd with a single slot the size of
    the session.  Per-worker values come from the environment set by
    ``libexec/startd.sh``.

Everything runs as one unprivileged user, so there is no ``CONDOR_IDS``
and no switching of user ids.  Pods have no resolvable host names, hence
``NO_DNS``; the head is found by the address in ``head.addr``.
"""

from __future__ import annotations

from .layout import PoolLayout, Settings
from .release import pick_condor_root

__all__ = ["render_env", "render_head", "render_scheduler_env", "render_worker", "write_configs"]


def _condor_path(layout: PoolLayout, settings: Settings) -> str:
    """Return the HTCondor tree path written into configs.

    When the shared install is not present yet (unit tests, fresh checkout)
    the conventional ``<release>/condor/current`` path is used so configs
    still render; ``start`` refuses to run until the binaries exist.
    """
    try:
        return str(pick_condor_root(layout.release_dir(settings)))
    except FileNotFoundError:
        return str(layout.release_dir(settings) / "condor" / "current")


def _common(layout: PoolLayout, settings: Settings, release: str) -> str:
    return f"""\
POOL_DIR = {layout.root}
RELEASE_DIR = {release}
REQUIRE_LOCAL_CONFIG_FILE = False
LOCAL_CONFIG_FILE =
LOCAL_CONFIG_DIR =

##  Network: pods have addresses but no names.
NO_DNS = True
DEFAULT_DOMAIN_NAME = {settings.domain}
ENABLE_IPV6 = False
USE_SHARED_PORT = True
COLLECTOR_HOST = $(CONDOR_HOST):{settings.port}

##  One user, one trust domain.
UID_DOMAIN = {settings.domain}
FILESYSTEM_DOMAIN = {settings.domain}
TRUST_DOMAIN = {settings.domain}
POOL_IDENTITY = {settings.identity}

##  Security.  The port is reachable from other users' pods, so nothing is
##  allowed by address: every connection authenticates, either as the
##  local user (FS) or with a token signed by the pool key.
SEC_DEFAULT_AUTHENTICATION = REQUIRED
SEC_DEFAULT_AUTHENTICATION_METHODS = FS, IDTOKENS
SEC_CLIENT_AUTHENTICATION_METHODS = FS, IDTOKENS
SEC_READ_AUTHENTICATION = REQUIRED
SEC_DEFAULT_ENCRYPTION = REQUIRED
SEC_DEFAULT_INTEGRITY = REQUIRED
SEC_PASSWORD_DIRECTORY = {layout.passwords}
SEC_PASSWORD_FILE = {layout.signing_key}
SEC_TOKEN_POOL_SIGNING_KEY_FILE = {layout.signing_key}
SEC_TOKEN_DIRECTORY = {layout.tokens}
SEC_TOKEN_SYSTEM_DIRECTORY = {layout.tokens}
ALLOW_READ = $(POOL_IDENTITY)
ALLOW_WRITE = $(POOL_IDENTITY)
ALLOW_DAEMON = $(POOL_IDENTITY)
ALLOW_NEGOTIATOR = $(POOL_IDENTITY)
ALLOW_ADMINISTRATOR = $(POOL_IDENTITY)
ALLOW_CONFIG = $(POOL_IDENTITY)

##  Unprivileged containers: no kernel keyring, no cgroup to manage.
DISCARD_SESSION_KEYRING_ON_STARTUP = False
BASE_CGROUP =
MAIL = /bin/true
MAX_DEFAULT_LOG = 20 Mb
MAX_NUM_DEFAULT_LOG = 2
"""


def render_head(layout: PoolLayout, settings: Settings, head_ip: str, scheduler: bool = True) -> str:
    """Return the configuration of the head session."""
    local = layout.head_local(settings)
    release = _condor_path(layout, settings)
    daemons = "MASTER, SHARED_PORT, COLLECTOR, NEGOTIATOR, SCHEDD"
    if scheduler:
        daemons += ", CANFAR_POOL_SCHEDULER"
    scales_memory = (
        "JobUniverse == 5 && PeriodicRelease isnt undefined"
        " && (PeriodicHold is undefined || PeriodicHold =?= false)"
    )
    lost_worker_reason = (
        "The worker session vanished while the job ran. Handling job as if it has gone over memory limit."
    )
    # 1008: the shadow gave up reconnecting to the starter (lease expired).
    lost_worker = (
        "JobStatus == 1 && LastJobStatus == 2 && VacateReasonCode =?= 1008"
        " && LastVacateTime >= JobCurrentStartDate"
    )
    too_many_starts = (
        f"JobUniverse == 5 && JobStatus == 1 && NumJobStarts > (JobMaxRetries ?: {settings.max_job_starts})"
    )
    default_image = settings.default_image.replace('"', '\\"')
    return f"""\
##  Rendered by canfar-pool; edit etc/pool.json and restart instead.
CONDOR_HOST = {head_ip}
{_common(layout, settings, release)}
LOCAL_DIR = {local}
LOG = {layout.head_log}
SPOOL = {layout.spool}
EXECUTE = $(LOCAL_DIR)/execute
LOCK = $(LOCAL_DIR)/lock
RUN = $(LOCAL_DIR)/run

SHARED_PORT_PORT = {settings.port}
DAEMON_LIST = {daemons}

##  The scheduler loop runs under condor_master, which restarts it if it
##  dies.  It is not a DaemonCore program, so it stays out of DC_DAEMON_LIST.
CANFAR_POOL_SCHEDULER = {layout.scheduler_script(settings)}
CANFAR_POOL_SCHEDULER_ARGS = {layout.root}

##  Matchmaking.  A single user owns the pool: no preemption, quick cycles.
NEGOTIATOR_INTERVAL = 20
NEGOTIATOR_MIN_INTERVAL = 5
NEGOTIATOR_CYCLE_DELAY = 5
PREEMPTION_REQUIREMENTS = False
NEGOTIATOR_CONSIDER_PREEMPTION = False
CLAIM_WORKLIFE = 3600

##  Submit side.
MAX_JOBS_RUNNING = 5000
JOB_START_DELAY = 0
JOB_START_COUNT = 50
SCHEDD_INTERVAL = 30
SHADOW_WORKLIFE = 3600
##  Finished jobs stay queryable (bps report reads the history).
MAX_HISTORY_LOG = 209715200

##  Jobs submitted by DAGMan inherit DAGMan's environment, which by default
##  is only a short list of variables.  ctrl_bps_htcondor's jobs run with
##  the environment of `bps submit` (getenv), LD_LIBRARY_PATH included, so
##  DAGMan has to be given all of it.
DAGMAN_MANAGER_JOB_APPEND_GETENV = True

##  Memory.  A pod that reaches its limit is killed whole, so a guard in
##  each worker (memguard.py) kills a job that comes too close; the job is
##  then seen to die of a signal, as after a cgroup OOM kill elsewhere.
##
##  A job that grows faster than the guard polls still loses its worker.
##  The schedd waits for the worker for the length of the job lease and
##  then queues the job again, as it was.  For jobs that have a release
##  policy of their own (ctrl_bps_htcondor's memory scaling) that eviction
##  is turned into the hold that policy reads as "out of memory".
JOB_DEFAULT_LEASE_DURATION = {settings.job_lease}
PERIODIC_EXPR_INTERVAL = 20
JOB_TRANSFORM_NAMES = CanfarDefaultImage, CanfarLostWorker
JOB_TRANSFORM_CanfarDefaultImage @=end
   REQUIREMENTS JobUniverse == 5 && CanfarImage is undefined
   SET CanfarImage = "{default_image}"
@end
JOB_TRANSFORM_CanfarLostWorker @=end
   REQUIREMENTS {scales_memory}
   SET PeriodicHold = {lost_worker}
   SET PeriodicHoldReason = "{lost_worker_reason}"
   SET PeriodicHoldSubCode = 34
@end

##  Whatever the cause, no job is started for ever.
SYSTEM_PERIODIC_HOLD = {too_many_starts}
SYSTEM_PERIODIC_HOLD_REASON = "Job was started too often; its workers were probably lost."
SYSTEM_PERIODIC_HOLD_SUBCODE = 1
"""


def render_worker(layout: PoolLayout, settings: Settings) -> str:
    """Return the configuration shared by every worker session.

    The values that differ between workers are read from the environment
    that ``libexec/startd.sh`` sets.
    """
    release = _condor_path(layout, settings)
    ccb = "CCB_ADDRESS = $(COLLECTOR_HOST)\n" if settings.use_ccb else ""
    return f"""\
##  Rendered by canfar-pool; edit etc/pool.json and restart instead.
CONDOR_HOST = $ENV(CANFAR_POOL_HEAD)
{_common(layout, settings, release)}
LOCAL_DIR = $ENV(CANFAR_POOL_LOCAL)
LOG = $ENV(CANFAR_POOL_LOG)
SPOOL = $(LOCAL_DIR)/spool
EXECUTE = $(LOCAL_DIR)/execute
LOCK = $(LOCAL_DIR)/lock
RUN = $(LOCAL_DIR)/run

DAEMON_LIST = MASTER, SHARED_PORT, STARTD
{ccb}
##  One slot, exactly the size of the session.  The node's own hardware is
##  not what this pod may use, so the size is stated, not detected.
NUM_CPUS = $ENV(CANFAR_POOL_CORES)
MEMORY = $ENV(CANFAR_POOL_RAM_MB)
NUM_SLOTS = 1
NUM_SLOTS_TYPE_1 = 1
SLOT_TYPE_1 = cpus=100%, memory=100%, disk=100%
SLOT_TYPE_1_PARTITIONABLE = False

CanfarPool = "{layout.pool4}"
CanfarImage = "$ENV(CANFAR_POOL_IMAGE)"
CanfarFlavour = "$ENV(CANFAR_POOL_FLAVOUR)"
CanfarWorker = "$ENV(CANFAR_POOL_WORKER)"
CanfarSessionId = "$ENV(CANFAR_POOL_SESSION_ID)"
CanfarOwner = "$ENV(USER)"
STARTD_ATTRS = $(STARTD_ATTRS) CanfarPool CanfarImage CanfarFlavour CanfarWorker CanfarSessionId CanfarOwner

##  Only jobs of this session's image and flavour, submitted by the same
##  user that owns the session.  The request may be an expression that
##  changes with the job's state (ctrl_bps_htcondor memory scaling): the
##  match is made on the idle job and has to be exact; the running job
##  only has to fit.
CANFAR_SAME_FLAVOUR = (quantize(TARGET.RequestMemory, 1024) == MY.Memory)
CANFAR_FITS_RUNNING = (TARGET.JobStatus =?= 2 && TARGET.RequestMemory <= MY.Memory)
START = (TARGET.RequestCpus == MY.Cpus) && (TARGET.CanfarImage == MY.CanfarImage) && (TARGET.Owner == MY.CanfarOwner) && ($(CANFAR_SAME_FLAVOUR) || $(CANFAR_FITS_RUNNING))
SUSPEND = False
PREEMPT = False
KILL = False
WANT_SUSPEND = False
WANT_VACATE = False
RANK = 0
RUNBENCHMARKS = False

##  A worker that gets no job for this long shuts HTCondor down; the
##  bootstrap script then exits and Skaha ends the session.
STARTD_NOCLAIM_SHUTDOWN = {settings.noclaim_shutdown}

##  Jobs get the session owner's HOME; the rest of their environment is
##  set up by the job itself.
STARTER_JOB_ENVIRONMENT = "HOME=$ENV(HOME) USER=$ENV(USER)"
UPDATE_INTERVAL = 120
"""


def render_env(layout: PoolLayout, settings: Settings) -> str:
    """Return the shell lines a user sources to talk to the pool."""
    release = _condor_path(layout, settings)
    return f"""\
# Source this before `condor_submit` / `bps submit` to use the canfar-pool.
export CONDOR_CONFIG={layout.head_config}
export CANFAR_POOL_DIR={layout.root}
export PATH={release}/bin:{release}/sbin:$PATH
"""


def render_scheduler_env(layout: PoolLayout, settings: Settings) -> str:
    """Return the shell lines the scheduler daemon sources.

    ``condor_master`` starts the scheduler with a bare environment.  The
    shared release's wrapper puts the bundled interpreter and HTCondor
    bindings on ``PATH``; here we only point at the pool.
    """
    release_dir = layout.release_dir(settings)
    condor = _condor_path(layout, settings)
    python = release_dir / "venv" / "bin" / "python"
    if not python.exists():
        python = release_dir / "python" / "bin" / "python"
    # Developer checkout: fall back to whatever `python` the wrapper set.
    python_bin = str(python) if python.exists() else "python3"
    return f"""\
# condor_master passes no SHELL.
export SHELL=/bin/bash
export CONDOR_CONFIG={layout.head_config}
export CANFAR_POOL_DIR={layout.root}
export PATH={condor}/bin:{condor}/sbin:$PATH
# HTCondor abi3 bindings shipped with the Condor tree.
export PYTHONPATH={condor}/lib/python3${{PYTHONPATH:+:$PYTHONPATH}}
export CANFAR_POOL_PYTHON={python_bin}
"""


def write_configs(layout: PoolLayout, settings: Settings, head_ip: str, scheduler: bool = True) -> None:
    """Write the head, worker and environment files."""
    layout.etc.mkdir(parents=True, exist_ok=True)
    for path, text in (
        (layout.head_config, render_head(layout, settings, head_ip, scheduler)),
        (layout.worker_config, render_worker(layout, settings)),
        (layout.env_file, render_env(layout, settings)),
        (layout.scheduler_env_file, render_scheduler_env(layout, settings)),
    ):
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text)
        tmp.replace(path)
