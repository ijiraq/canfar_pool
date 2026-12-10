#!/bin/bash
# Build a self-contained canfar-pool install under PREFIX.
#
# usage: tools/build_release.sh PREFIX
#
# Layout:
#   PREFIX/bin/canfar-pool
#   PREFIX/current -> releases/<version>
#   PREFIX/releases/<version>/{python,venv,libexec,docs,src package}
#   PREFIX/condor/{deb13,el8,current}

set -euo pipefail

PREFIX=${1:?usage: tools/build_release.sh PREFIX}
# Trailing slashes make RELEASE contain "//"; readlink -f collapses them and
# the bundled-interpreter prefix check then fails spuriously.
PREFIX=${PREFIX%/}
if [ -f "$PREFIX/etc/pool.json" ] || [ -f "$PREFIX/etc/server.json" ] ||
   [ -e "$PREFIX/secrets/passwords.d/POOL" ]; then
  echo "choose a release prefix separate from the live pool directory: $PREFIX" >&2
  exit 1
fi
ROOT=$(cd "$(dirname "$0")/.." && pwd)
VERSION=$(python3 -c "import pathlib,re; t=pathlib.Path('$ROOT/pyproject.toml').read_text(); print(re.search(r'^version = \"([^\"]+)\"', t, re.M).group(1))")
CONDOR_VERSION=$(python3 -c "from pathlib import Path; import re, sys; sys.path.insert(0,'$ROOT/src'); from canfar_pool.layout import Settings; print(Settings.condor_version)")
DOWNLOADS=https://htcss-downloads.chtc.wisc.edu/tarball
SERIES=${CONDOR_VERSION%.*}

echo "building canfar-pool $VERSION into $PREFIX"
mkdir -p "$PREFIX"/{bin,releases,condor}
RELEASE="$PREFIX/releases/$VERSION"
rm -rf "$RELEASE"
mkdir -p "$RELEASE"/{libexec,docs}

# --- standalone CPython via uv ---
if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required (https://docs.astral.sh/uv/)" >&2
  exit 1
fi
UV_PYTHON_INSTALL_DIR="$RELEASE/python-uv" uv python install 3.13
# Never use the session/image interpreter (e.g. LSST stack). Other users' pods
# may not have that path; the share install must be self-contained.
PY=$(
  find "$RELEASE/python-uv" -path '*/bin/python3' \( -type f -o -type l \) 2>/dev/null \
    | sort -V | tail -1
)
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  echo "uv did not install a managed python3 under $RELEASE/python-uv" >&2
  exit 1
fi
PY=$(readlink -f "$PY")
# Compare against a canonicalized release dir (readlink collapses "//" etc.).
case "$PY" in
  "$(readlink -f "$RELEASE")/python-uv"/*) ;;
  *)
    echo "refusing non-bundled interpreter for venv: $PY" >&2
    exit 1
    ;;
esac
mkdir -p "$RELEASE/python/bin"
ln -sfn "$PY" "$RELEASE/python/bin/python"
ln -sfn "$PY" "$RELEASE/python/bin/python3"
"$PY" -m venv "$RELEASE/venv"
# shellcheck disable=SC1091
source "$RELEASE/venv/bin/activate"
python -m pip install -U pip wheel
python -m pip install "$ROOT" "canfar>=1.5" cryptography pyvo
deactivate

# --- package scripts and docs ---
cp -a "$ROOT/libexec/." "$RELEASE/libexec/"
chmod a+x "$RELEASE/libexec/"*.sh "$RELEASE/libexec/memguard.py"
if [ -d "$ROOT/docs" ]; then
  cp -a "$ROOT/docs/." "$RELEASE/docs/"
fi
cp -a "$ROOT/README.md" "$RELEASE/" 2>/dev/null || true

# Record which release this is.
printf '%s\n' "$VERSION" > "$RELEASE/VERSION"

# --- HTCondor builds (deb13 + el8) ---
fetch_condor() {
  local platform=$1 dest=$2
  local name=condor-${CONDOR_VERSION}-${platform}-stripped.tar.gz
  local url=$DOWNLOADS/$SERIES/$CONDOR_VERSION/release
  mkdir -p "$PREFIX/condor"
  local tarball=$PREFIX/condor/$name
  if [ ! -f "$tarball" ]; then
    echo "downloading $name"
    curl -fsSL -o "$tarball.part" "$url/$name"
    mv "$tarball.part" "$tarball"
  fi
  local expected
  expected=$(curl -fsSL "$url/sha256sum.txt" | awk -v n="$name" '$2==n || $NF==n {print $1; exit}')
  if [ -n "$expected" ]; then
    actual=$(sha256sum "$tarball" | awk '{print $1}')
    if [ "$actual" != "$expected" ]; then
      echo "checksum mismatch for $name" >&2
      exit 1
    fi
  fi
  rm -rf "$dest"
  mkdir -p "$dest.tmp"
  tar -xzf "$tarball" -C "$dest.tmp"
  local top
  top=$(ls "$dest.tmp")
  # Debian layout: libexec is under usr/libexec/condor; $ORIGIN/../lib needs a link.
  if [ -d "$dest.tmp/$top/usr/libexec/condor" ] && [ ! -e "$dest.tmp/$top/usr/libexec/lib" ]; then
    ln -s ../lib "$dest.tmp/$top/usr/libexec/lib"
  fi
  mv "$dest.tmp/$top" "$dest"
  rmdir "$dest.tmp"
}

fetch_condor x86_64_Debian13 "$PREFIX/condor/deb13"
fetch_condor x86_64_AlmaLinux8 "$PREFIX/condor/el8"

# Prefer deb13 on this build host when glibc is new enough.
glibc=$(ldd --version 2>&1 | awk '/ldd/{print $NF; exit}')
major=${glibc%%.*}
minor=${glibc#*.}; minor=${minor%%.*}
if [ "${major:-0}" -gt 2 ] || { [ "${major:-0}" -eq 2 ] && [ "${minor:-0}" -ge 38 ]; }; then
  ln -sfn deb13 "$PREFIX/condor/current"
else
  ln -sfn el8 "$PREFIX/condor/current"
fi

# --- wrapper ---
cat > "$PREFIX/bin/canfar-pool" <<EOF
#!/bin/bash
# Self-contained canfar-pool client. Clears the image's Python so the
# bundled interpreter and venv are used regardless of the container.
set -euo pipefail
PREFIX=\$(cd "\$(dirname "\${BASH_SOURCE[0]}")/.." && pwd)
RELEASE=\$(readlink -f "\$PREFIX/current")
export CANFAR_POOL_PREFIX=\$PREFIX
export CANFAR_POOL_RELEASE=\$RELEASE
unset PYTHONPATH PYTHONHOME LD_LIBRARY_PATH
# HTCondor Python bindings from the host-appropriate Condor tree.
if [ -d "\$PREFIX/condor/current/lib/python3" ]; then
  export PYTHONPATH=\$PREFIX/condor/current/lib/python3
fi
exec "\$RELEASE/venv/bin/python" -m canfar_pool.cli "\$@"
EOF
chmod a+x "$PREFIX/bin/canfar-pool"

ln -sfn "releases/$VERSION" "$PREFIX/current"
chmod a+rX "$PREFIX" "$PREFIX/bin" "$PREFIX/releases" "$PREFIX/condor"
chmod -R a+rX "$RELEASE" "$PREFIX/condor/deb13" "$PREFIX/condor/el8"

echo "installed $VERSION"
echo "  wrapper: $PREFIX/bin/canfar-pool"
echo "  release: $RELEASE"
echo "  condor:  $PREFIX/condor/current -> $(readlink "$PREFIX/condor/current")"
