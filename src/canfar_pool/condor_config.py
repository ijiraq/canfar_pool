"""HTCondor configs for the shared multi-user schedd."""

from __future__ import annotations

from pathlib import Path

from .release import pick_condor_root
from .layout import PoolLayout, Settings

__all__ = [
    "render_env",
    "render_head",
    "render_scheduler_env",
    "render_worker",
    "write_configs",
]


def _condor_path(layout: PoolLayout, settings: Settings) -> str:
    try:
        return str(pick_condor_root(layout.release_dir(settings)))
    except FileNotFoundError:
        return str(layout.release_dir(settings) / "condor" / "current")


def _common(layout: PoolLayout, settings: Settings) -> str:
    domain = settings.domain
    service = settings.identity
    # Submitters authenticate as <user>@domain; daemons as service@domain.
    allow_users = f"*@{domain}"
    return f"""\
POOL_DIR = {layout.root}
REQUIRE_LOCAL_CONFIG_FILE = False
LOCAL_CONFIG_FILE =
LOCAL_CONFIG_DIR =

NO_DNS = True
DEFAULT_DOMAIN_NAME = {domain}
ENABLE_IPV6 = False
USE_SHARED_PORT = True
COLLECTOR_HOST = $(CONDOR_HOST):{settings.port}

UID_DOMAIN = {domain}
FILESYSTEM_DOMAIN = {domain}
TRUST_DOMAIN = {domain}
POOL_IDENTITY = {service}

SEC_DEFAULT_AUTHENTICATION = REQUIRED
SEC_DEFAULT_AUTHENTICATION_METHODS = FS, IDTOKENS
SEC_CLIENT_AUTHENTICATION_METHODS = FS, IDTOKENS
SEC_READ_AUTHENTICATION = REQUIRED
SEC_DEFAULT_ENCRYPTION = REQUIRED
SEC_DEFAULT_INTEGRITY = REQUIRED
##  Service daemons plus every registered submitter in this trust domain.
ALLOW_READ = {service}, {allow_users}
ALLOW_WRITE = {service}, {allow_users}
ALLOW_DAEMON = {service}, {allow_users}
ALLOW_NEGOTIATOR = {service}
ALLOW_ADMINISTRATOR = {service}
ALLOW_CONFIG = {service}

DISCARD_SESSION_KEYRING_ON_STARTUP = False
BASE_CGROUP =
MAIL = /bin/true
MAX_DEFAULT_LOG = 20 Mb
MAX_NUM_DEFAULT_LOG = 2
"""


def render_head(
    layout: PoolLayout,
    settings: Settings,
    head_ip: str,
    scheduler: bool = True,
) -> str:
    local = layout.root / "run" / "head"
    # Prefer durable LOCAL_DIR under the server tree (not session /scratch) so
    # the service host can restart without losing lock/pid layout conventions.
    # Spool stays on layout.spool.
    release = _condor_path(layout, settings)
    daemons = "MASTER, SHARED_PORT, COLLECTOR, NEGOTIATOR, SCHEDD"
    scheduler_block = ""
    if scheduler:
        daemons += ", CANFAR_POOL_SCHEDULER"
        scheduler_block = f"""
CANFAR_POOL_SCHEDULER = {layout.scheduler_script(settings)}
CANFAR_POOL_SCHEDULER_ARGS = {layout.root}
"""
    too_many_starts = (
        f"JobUniverse == 5 && JobStatus == 1 && NumJobStarts > (JobMaxRetries ?: {settings.max_job_starts})"
    )
    # Match personal-pool transforms so BPS jobs without +CanfarImage still launch,
    # and lost-worker eviction maps to the hold ctrl_bps_htcondor treats as OOM.
    scales_memory = (
        "JobUniverse == 5 && PeriodicRelease isnt undefined"
        " && (PeriodicHold is undefined || PeriodicHold =?= false)"
    )
    lost_worker_reason = (
        "The worker session vanished while the job ran. Handling job as if it has gone over memory limit."
    )
    lost_worker = (
        "JobStatus == 1 && LastJobStatus == 2 && VacateReasonCode =?= 1008"
        " && LastVacateTime >= JobCurrentStartDate"
    )
    default_image = settings.default_image.replace('"', '\\"')
    image_transform = ""
    if settings.default_image:
        image_transform = f"""
JOB_TRANSFORM_CanfarDefaultImage @=end
   REQUIREMENTS JobUniverse == 5 && CanfarImage is undefined
   SET CanfarImage = "{default_image}"
@end
"""
    transform_names = ["CanfarLostWorker"]
    if settings.default_image:
        transform_names.insert(0, "CanfarDefaultImage")

    spool_policy = ""
    if settings.require_spool:
        transform_names.append("CanfarSpooledWorkdir")
        # HTCondor marks a remote-spooled submission with the SpoolingInput
        # hold (16). The transforms run before it rewrites Iwd to the spool.
        spool_policy = """
SUBMIT_REQUIREMENT_NAMES = CanfarRequireSpool
SUBMIT_REQUIREMENT_CanfarRequireSpool = TARGET.JobUniverse =!= 5 || (TARGET.JobStatus =?= 5 && TARGET.HoldReasonCode =?= 16)
SUBMIT_REQUIREMENT_CanfarRequireSpool_REASON = "This CANFAR pool requires spooling for vanilla jobs. Submit with condor_submit -spool job.sub."

JOB_TRANSFORM_CanfarSpooledWorkdir @=end
   REQUIREMENTS JobUniverse =?= 5 && JobStatus =?= 5 && HoldReasonCode =?= 16 && RemoteIwd is undefined
   COPY Iwd RemoteIwd
@end
"""
    return f"""\
##  canfar-pool; edit etc/pool.json and restart.
CONDOR_HOST = {head_ip}
RELEASE_DIR = {release}
{_common(layout, settings)}
SEC_PASSWORD_DIRECTORY = {layout.passwords}
SEC_PASSWORD_FILE = {layout.signing_key}
SEC_TOKEN_POOL_SIGNING_KEY_FILE = {layout.signing_key}
SEC_TOKEN_DIRECTORY = {layout.tokens}
SEC_TOKEN_SYSTEM_DIRECTORY = {layout.tokens}
SEC_ENABLE_MATCH_PASSWORD_AUTHENTICATION = True
LOCAL_DIR = {local}
LOG = {layout.head_log}
SPOOL = {layout.spool}
EXECUTE = $(LOCAL_DIR)/execute
LOCK = $(LOCAL_DIR)/lock
RUN = $(LOCAL_DIR)/run

SHARED_PORT_PORT = {settings.port}
DAEMON_LIST = {daemons}
{scheduler_block}
NEGOTIATOR_INTERVAL = 20
NEGOTIATOR_MIN_INTERVAL = 5
NEGOTIATOR_CYCLE_DELAY = 5
PREEMPTION_REQUIREMENTS = False
NEGOTIATOR_CONSIDER_PREEMPTION = False
CLAIM_WORKLIFE = 3600

MAX_JOBS_RUNNING = 5000
JOB_START_DELAY = 0
JOB_START_COUNT = 50
SCHEDD_INTERVAL = 30
SHADOW_WORKLIFE = 3600
MAX_HISTORY_LOG = 209715200
DAGMAN_MANAGER_JOB_APPEND_GETENV = True

JOB_DEFAULT_LEASE_DURATION = {settings.job_lease}
PERIODIC_EXPR_INTERVAL = 20
JOB_TRANSFORM_NAMES = {", ".join(transform_names)}
{image_transform}JOB_TRANSFORM_CanfarLostWorker @=end
   REQUIREMENTS {scales_memory}
   SET PeriodicHold = {lost_worker}
   SET PeriodicHoldReason = "{lost_worker_reason}"
   SET PeriodicHoldSubCode = 34
@end
{spool_policy}
SYSTEM_PERIODIC_HOLD = {too_many_starts}
SYSTEM_PERIODIC_HOLD_REASON = "Job was started too often; its workers were probably lost."
SYSTEM_PERIODIC_HOLD_SUBCODE = 1
"""


def render_worker(layout: PoolLayout, settings: Settings) -> str:
    ccb = "CCB_ADDRESS = $(COLLECTOR_HOST)\n" if settings.use_ccb else ""
    return f"""\
##  Shared-server worker; per-session values from startd.sh env.
CONDOR_HOST = $ENV(CANFAR_POOL_HEAD)
RELEASE_DIR = $ENV(CANFAR_POOL_CONDOR_ROOT)
{_common(layout, settings)}
LOCAL_DIR = $ENV(CANFAR_POOL_LOCAL)
# The worker authenticates to the head with the owner's token. Condor's
# match password authenticates traffic between execute and submit daemons.
SEC_TOKEN_DIRECTORY = $(LOCAL_DIR)/tokens.d
SEC_TOKEN_SYSTEM_DIRECTORY = $(LOCAL_DIR)/tokens.d
SEC_PASSWORD_DIRECTORY = $(LOCAL_DIR)/passwords.d
SEC_PASSWORD_FILE = $(SEC_PASSWORD_DIRECTORY)/POOL
SEC_TOKEN_POOL_SIGNING_KEY_FILE = $(SEC_PASSWORD_FILE)
SEC_ENABLE_MATCH_PASSWORD_AUTHENTICATION = True
LOG = $ENV(CANFAR_POOL_LOG)
SPOOL = $(LOCAL_DIR)/spool
EXECUTE = $(LOCAL_DIR)/execute
LOCK = $(LOCAL_DIR)/lock
RUN = $(LOCAL_DIR)/run

DAEMON_LIST = MASTER, SHARED_PORT, STARTD
MASTER_ADDRESS_FILE = $(RUN)/master.address
# The submitter owns this execute session. Its watcher uses local FS auth
# to shut down this master peacefully when the service requests retirement.
MASTER.ALLOW_ADMINISTRATOR = {settings.identity}, $ENV(USER)@{settings.domain}
MASTER.SEC_ADMINISTRATOR_AUTHENTICATION_METHODS = FS
{ccb}
NUM_CPUS = $ENV(CANFAR_POOL_CORES)
MEMORY = $ENV(CANFAR_POOL_RAM_MB)
NUM_SLOTS = 1
NUM_SLOTS_TYPE_1 = 1
SLOT_TYPE_1 = cpus=100%, memory=100%, disk=100%
SLOT_TYPE_1_PARTITIONABLE = False

CanfarPool = "shared"
CanfarImage = "$ENV(CANFAR_POOL_IMAGE)"
CanfarFlavour = "$ENV(CANFAR_POOL_FLAVOUR)"
CanfarWorker = "$ENV(CANFAR_POOL_WORKER)"
CanfarSessionId = "$ENV(CANFAR_POOL_SESSION_ID)"
CanfarOwner = "$ENV(USER)"
CanfarRetirement = "$ENV(CANFAR_POOL_RETIREMENT)"
STARTD_ATTRS = $(STARTD_ATTRS) CanfarRetirement CanfarPool CanfarImage CanfarFlavour CanfarWorker CanfarSessionId CanfarOwner

CANFAR_FLEXIBLE = (MY.CanfarFlavour =?= "flex")
CANFAR_SAME_FLAVOUR = (quantize(TARGET.RequestMemory, 1024) == MY.Memory)
CANFAR_FITS_FLEX = ($(CANFAR_FLEXIBLE) && TARGET.RequestMemory <= MY.Memory)
CANFAR_FITS_RUNNING = (TARGET.JobStatus =?= 2 && TARGET.RequestMemory <= MY.Memory)
START = (TARGET.RequestCpus == MY.Cpus) && (TARGET.CanfarImage == MY.CanfarImage) && (TARGET.Owner == MY.CanfarOwner) && ($(CANFAR_SAME_FLAVOUR) || $(CANFAR_FITS_FLEX) || $(CANFAR_FITS_RUNNING))
SUSPEND = False
PREEMPT = False
KILL = False
WANT_SUSPEND = False
WANT_VACATE = False
RANK = 0
RUNBENCHMARKS = False
STARTD_NOCLAIM_SHUTDOWN = {settings.noclaim_shutdown}
STARTER_JOB_ENVIRONMENT = "HOME=$ENV(HOME) USER=$ENV(USER)"
UPDATE_INTERVAL = 120
"""


def render_env(layout: PoolLayout, settings: Settings) -> str:
    release = _condor_path(layout, settings)
    return f"""\
# canfar-pool — eval before condor_submit / bps submit.
# Also need a Condor IDTOKEN for $USER@{settings.domain} (see: canfar-pool register).
export CONDOR_CONFIG={layout.head_config}
export CANFAR_POOL_DIR={layout.root}
export PATH={release}/bin:{release}/sbin:$PATH
"""


def render_scheduler_env(layout: PoolLayout, settings: Settings) -> str:
    """Shell env sourced by ``scheduler.sh`` under ``condor_master``.

    Mirrors personal-pool ``render_scheduler_env``: Condor on ``PATH`` and the
    abi3 ``htcondor2`` bindings on ``PYTHONPATH`` so the shared loop can poll
    the schedd and mint Condor IDTOKENS.
    """
    release_dir = layout.release_dir(settings)
    condor = _condor_path(layout, settings)
    python = release_dir / "venv" / "bin" / "python"
    if not python.exists():
        python = Path("python3")
    return f"""\
# condor_master passes no SHELL.
export SHELL=/bin/bash
export CONDOR_CONFIG={layout.head_config}
export CANFAR_POOL_DIR={layout.root}
export PATH={condor}/bin:{condor}/sbin:$PATH
# HTCondor abi3 bindings shipped with the Condor tree.
export PYTHONPATH={condor}/lib/python3${{PYTHONPATH:+:$PYTHONPATH}}
export CANFAR_POOL_PYTHON={python}
"""


def write_configs(
    layout: PoolLayout,
    settings: Settings,
    head_ip: str,
    scheduler: bool = True,
) -> None:
    layout.etc.mkdir(parents=True, exist_ok=True)
    layout.head_config.write_text(render_head(layout, settings, head_ip, scheduler=scheduler))
    layout.worker_config.write_text(render_worker(layout, settings))
    layout.env_file.write_text(render_env(layout, settings))
    layout.scheduler_env_file.write_text(render_scheduler_env(layout, settings))
