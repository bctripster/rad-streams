#!/bin/sh
# Rad Streams: turn on SiriusXM stations (sxm:<channel> in the Stream URL column).
#
# Run inside the Dispatcharr container:
#   docker exec -it dispatcharr sh /data/plugins/rad_streams/siriusxm-setup.sh
#
# 1. Installs the aiosxm library (and aiohttp) into /data/rad_streams/vendor,
#    so Dispatcharr's own Python packages are left alone.
# 2. Asks for your SiriusXM login and saves it to /data/rad_streams/siriusxm.env,
#    readable only by the dispatch user. It is never put in the plugin settings.
#
# Options: --login-only (skip the install), --install-only (skip the login).
set -e
DATA=/data/rad_streams
AIOSXM_VERSION=0.3.1
PY=/dispatcharrpy/bin/python
[ -x "$PY" ] || PY=$(command -v python3)

if [ "$1" != "--login-only" ]; then
    echo "Installing aiosxm $AIOSXM_VERSION into $DATA/vendor ..."
    mkdir -p "$DATA/vendor"
    if command -v uv >/dev/null 2>&1; then
        uv pip install --quiet --python "$PY" --target "$DATA/vendor" "aiosxm==$AIOSXM_VERSION"
    else
        "$PY" -m pip install --quiet --target "$DATA/vendor" "aiosxm==$AIOSXM_VERSION"
    fi
    chown -R dispatch "$DATA/vendor" 2>/dev/null || true
    echo "Installed."
fi

if [ "$1" != "--install-only" ]; then
    printf 'SiriusXM email: '; read -r u
    printf 'SiriusXM password (not shown): '; stty -echo; read -r p; stty echo; echo
    umask 077
    printf 'SXM_USERNAME=%s\nSXM_PASSWORD=%s\n' "$u" "$p" > "$DATA/siriusxm.env"
    chown dispatch "$DATA/siriusxm.env" 2>/dev/null || true
    chmod 600 "$DATA/siriusxm.env"
    echo "Saved $DATA/siriusxm.env"
fi
echo "Done. Add stations as sxm:<channel number or name>, press Validate, then Sync Stations."
