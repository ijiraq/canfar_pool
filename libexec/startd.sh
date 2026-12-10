#!/bin/bash
# Join the canfar-pool HTCondor pool as an execute node.
#
# This is the command of a worker headless session.  It reads the head's
# address from the pool directory, runs condor_master (with one startd) in
# the foreground, and exits when HTCondor shuts down, which ends the
# session.
#
# usage: startd.sh POOL_DIR
#
# Environment, set by the launcher:
#   CANFAR_POOL_BASE           base of the worker name; REPLICA_ID is appended
#   CANFAR_POOL_IMAGE          container image this worker advertises
#   CANFAR_POOL_CORES          cores advertised to Condor (1 for flex)
#   CANFAR_POOL_RAM_GB         memory advertised to Condor, GB (ceiling for flex)
#   CANFAR_POOL_FLAVOUR        cN-mM or flex (optional; derived from cores/ram)
#   CANFAR_POOL_MEMORY_MARGIN  fraction of the memory the guard keeps free
#   CANFAR_POOL_RELEASE        pinned release directory (optional)
#   CANFAR_POOL_TOKEN_FILE     shared path to the owner's submitter IDTOKEN

set -u

POOL_DIR=${1:?usage: startd.sh POOL_DIR}

# Resolve Condor: prefer the shared install next to the release, else
# POOL_DIR is not where binaries live.
release_dir=${CANFAR_POOL_RELEASE:-}
if [ -z "$release_dir" ] && [ -f "$POOL_DIR/etc/pool.json" ]; then
  release_dir=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('release_dir',''))" "$POOL_DIR/etc/pool.json" 2>/dev/null || true)
fi
# Shared canfar-condor server tree uses etc/server.json instead of pool.json.
if [ -z "$release_dir" ] && [ -f "$POOL_DIR/etc/server.json" ]; then
  release_dir=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('release_dir',''))" "$POOL_DIR/etc/server.json" 2>/dev/null || true)
fi
# Published layout: PREFIX/{releases/<ver>,condor/{deb13,el8}}.
prefix=${CANFAR_POOL_PREFIX:-}
if [ -z "$prefix" ] && [ -n "$release_dir" ]; then
  if [ -d "$release_dir/../../condor" ]; then
    prefix=$(cd "$release_dir/../.." && pwd)
  elif [ -d "$release_dir/../condor" ]; then
    prefix=$(cd "$release_dir/.." && pwd)
  elif [ -d "$release_dir/condor" ]; then
    prefix=$release_dir
  fi
fi
RELEASE=""
if [ -n "$prefix" ] && [ -d "$prefix/condor" ]; then
  glibc=$(ldd --version 2>&1 | awk '/ldd/{print $NF; exit}')
  major=${glibc%%.*}
  minor=${glibc#*.}; minor=${minor%%.*}
  if [ "${major:-0}" -gt 2 ] || { [ "${major:-0}" -eq 2 ] && [ "${minor:-0}" -ge 38 ]; }; then
    cand=$prefix/condor/deb13
  else
    cand=$prefix/condor/el8
  fi
  [ -x "$cand/sbin/condor_master" ] || cand=$prefix/condor/el8
  [ -x "$cand/sbin/condor_master" ] || cand=$prefix/condor/deb13
  [ -x "$cand/sbin/condor_master" ] || cand=$prefix/condor/current
  [ -x "$cand/sbin/condor_master" ] && RELEASE=$cand
fi
if [ -z "${RELEASE:-}" ] && [ -n "$release_dir" ] && [ -x "$release_dir/condor/current/sbin/condor_master" ]; then
  RELEASE=$(cd "$release_dir/condor/current" && pwd)
fi
if [ -z "${RELEASE:-}" ] || [ ! -x "$RELEASE/sbin/condor_master" ]; then
  echo "canfar-pool startd: HTCondor not found; set CANFAR_POOL_PREFIX" >&2
  exit 2
fi

cores=${CANFAR_POOL_CORES:?CANFAR_POOL_CORES is not set}
ram_gb=${CANFAR_POOL_RAM_GB:?CANFAR_POOL_RAM_GB is not set}
worker="${CANFAR_POOL_BASE:-cfp-manual}-${REPLICA_ID:-1}"

if [ -z "${USER:-}" ]; then
    USER=$(id -un) || exit 2
fi
export USER
export HOME=${HOME:-/arc/home/$USER}

export CANFAR_POOL_WORKER=$worker
# Launcher sets CANFAR_POOL_FLAVOUR=flex for flexible sessions.
export CANFAR_POOL_FLAVOUR=${CANFAR_POOL_FLAVOUR:-c${cores}-m${ram_gb}}
export CANFAR_POOL_RAM_MB=$((ram_gb * 1024))
export CANFAR_POOL_SESSION_ID=${skaha_sessionid:-}
export CANFAR_POOL_LOG="$POOL_DIR/log/workers/$worker"
export CANFAR_POOL_IMAGE=${CANFAR_POOL_IMAGE:?CANFAR_POOL_IMAGE is not set}

scratch=/scratch
[ -w "$scratch" ] || scratch=${TMPDIR:-/tmp}
export CANFAR_POOL_LOCAL="$scratch/canfar-pool/$worker"

mkdir -p "$CANFAR_POOL_LOCAL"/{execute,lock,run,spool} || exit 2
install -d -m 700 "$CANFAR_POOL_LOCAL"/{tokens.d,passwords.d} || exit 2
if ! mkdir -p "$CANFAR_POOL_LOG" || [ ! -w "$CANFAR_POOL_LOG" ]; then
    echo "canfar-pool startd: shared worker log is unavailable; using local logs" >&2
    export CANFAR_POOL_LOG="$CANFAR_POOL_LOCAL/log"
    mkdir -p "$CANFAR_POOL_LOG" || exit 2
fi
log="$CANFAR_POOL_LOG/bootstrap.log"
say() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" | tee -a "$log"; }

if ! read -r head_addr < "$POOL_DIR/head.addr"; then
    say "no head address in $POOL_DIR/head.addr; is the pool started?"
    exit 3
fi
export CANFAR_POOL_HEAD=${head_addr%%:*}

token_source=${CANFAR_POOL_TOKEN_FILE:-}
token_name=${token_source##*/}
if [ -n "$token_name" ]; then
    # Legacy pools may only have the token installed from canfar-pool env.
    if [ ! -r "$token_source" ] || [ ! -s "$token_source" ]; then
        token_source="$HOME/.condor/tokens.d/$token_name"
    fi
fi
if [ -z "$token_name" ] || [ ! -f "$token_source" ] || [ ! -r "$token_source" ] || [ ! -s "$token_source" ]; then
    say "no readable Condor IDTOKEN for $USER; run canfar-pool register and eval its env"
    exit 3
fi
# HTCondor expects the daemon to own its local token file and rejects group
# or other access. The shared token is owned by the head and delivered by ACL.
if ! install -m 600 -- "$token_source" "$CANFAR_POOL_LOCAL/tokens.d/worker.token"; then
    say "could not stage the Condor IDTOKEN for $USER"
    exit 3
fi

export CANFAR_POOL_CONDOR_ROOT="$RELEASE"
export CONDOR_CONFIG="$POOL_DIR/etc/condor_config.worker"
export PATH="$RELEASE/bin:$RELEASE/sbin:$PATH"
# The image's own libraries must not shadow the ones the release ships.
unset LD_LIBRARY_PATH PYTHONPATH PYTHONHOME

# Watch only this session's request. Resolve the master from its local
# address file so a worker never sends the command to the pool head.
export CANFAR_POOL_RETIREMENT=false
retirement_pid=
condor_off="$RELEASE/sbin/condor_off"
[ -x "$condor_off" ] || condor_off="$RELEASE/bin/condor_off"
if [ -x "$condor_off" ] && [[ "$CANFAR_POOL_SESSION_ID" =~ ^[a-zA-Z0-9_-]+$ ]]; then
    export CANFAR_POOL_RETIREMENT=true
    request="$POOL_DIR/var/worker-retirements/$CANFAR_POOL_SESSION_ID"
    (
        while sleep 15; do
            if [ -f "$request" ] && read -r owner < "$request" && [ "$owner" = "$USER" ] &&
                read -r master_addr < "$CANFAR_POOL_LOCAL/run/master.address"; then
                if "$condor_off" -peaceful -master -addr "$master_addr"; then
                    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) peaceful retirement requested for $CANFAR_POOL_SESSION_ID"
                    exit 0
                fi
            fi
        done
    ) >> "$log" 2>&1 &
    retirement_pid=$!
fi

say "worker $worker image $CANFAR_POOL_IMAGE flavour $CANFAR_POOL_FLAVOUR" \
    "session ${CANFAR_POOL_SESSION_ID:-unknown} host $(hostname) head $head_addr"

# Prefer the release's interpreter for memguard; fall back to system python3.
guard="$(dirname "$(readlink -f "$0")")/memguard.py"
py=${CANFAR_POOL_PYTHON:-}
if [ -z "$py" ] && [ -n "${release_dir:-}" ] && [ -x "$release_dir/venv/bin/python" ]; then
  py=$release_dir/venv/bin/python
fi
py=${py:-python3}
"$py" "$guard" --margin "${CANFAR_POOL_MEMORY_MARGIN:-0.05}" >> "$log" 2>&1 &
guard_pid=$!

"$RELEASE/sbin/condor_master" -f
rc=$?
kill "$guard_pid" 2>/dev/null
[ -z "$retirement_pid" ] || kill "$retirement_pid" 2>/dev/null
say "condor_master exited with $rc"
if [ "$rc" -ne 0 ]; then
    for daemon_log in "$CANFAR_POOL_LOG/MasterLog" "$CANFAR_POOL_LOG/StartLog"; do
        [ ! -f "$daemon_log" ] || tail -n 20 "$daemon_log" >&2
    done
fi
exit "$rc"
