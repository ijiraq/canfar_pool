#!/bin/bash
# Run the scheduler loop.  condor_master on the head starts this script
# (it is the CANFAR_POOL_SCHEDULER entry of DAEMON_LIST) and restarts it
# if it exits.
#
# usage: scheduler.sh POOL_DIR

POOL_DIR=${1:?usage: scheduler.sh POOL_DIR}

# shellcheck disable=SC1091
source "$POOL_DIR/etc/scheduler_env.sh" || exit 2

py=${CANFAR_POOL_PYTHON:-python3}
exec "$py" -m canfar_pool.scheduler --pool-dir "$POOL_DIR"
