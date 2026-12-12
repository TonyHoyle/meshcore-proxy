#!/bin/sh
# Installs or upgrades meshcore-proxy as a systemd service. Run as root from the source tree.
set -eu

PREFIX=/opt/meshcore-proxy
SERVICE_USER=meshcore-proxy
CONFIG=/etc/default/meshcore-proxy
UNIT=/etc/systemd/system/meshcore-proxy.service
MANPAGE=/usr/local/share/man/man1/meshcore-proxy.1

SRC=$(cd "$(dirname "$0")" && pwd)

if [ "$(id -u)" -ne 0 ]; then
    echo "Run as root: sudo $0" >&2
    exit 1
fi

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    echo "Python 3.11 or later is required (found: $(python3 --version 2>&1))." >&2
    exit 1
fi

if ! python3 -c 'import ensurepip, venv' 2>/dev/null; then
    echo "Python venv support is missing. On Debian or Raspberry Pi OS: apt install python3-venv" >&2
    exit 1
fi

groups=""
for group in dialout bluetooth; do
    if getent group "$group" >/dev/null; then
        groups="${groups:+$groups,}$group"
    fi
done

if id "$SERVICE_USER" >/dev/null 2>&1; then
    [ -n "$groups" ] && usermod -a -G "$groups" "$SERVICE_USER"
else
    useradd --system --user-group --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin ${groups:+--groups "$groups"} "$SERVICE_USER"
fi

# Build from a copy so pip's build artefacts are not left root-owned in the caller's checkout.
build=$(mktemp -d)
trap 'rm -rf "$build"' EXIT
cp -r "$SRC/pyproject.toml" "$SRC/LICENSE" "$SRC/meshcore_proxy" "$build/"

[ -x "$PREFIX/venv/bin/python" ] || python3 -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install --quiet --upgrade pip
"$PREFIX/venv/bin/pip" install --quiet "$build"
# Same version number on every build, so force pip to replace the code it already has.
"$PREFIX/venv/bin/pip" install --quiet --force-reinstall --no-deps "$build"
install -D -m 644 "$SRC/man/meshcore-proxy.1" "$MANPAGE"

first_install=false
if [ ! -f "$CONFIG" ]; then
    install -m 644 "$SRC/deploy/meshcore-proxy.default" "$CONFIG"
    first_install=true
fi

install -m 644 "$SRC/deploy/meshcore-proxy.service" "$UNIT"
systemctl daemon-reload
systemctl enable meshcore-proxy >/dev/null 2>&1

if $first_install; then
    echo "Installed. Set the radio connection in $CONFIG, then: systemctl start meshcore-proxy"
    exit 0
fi

systemctl restart meshcore-proxy
echo "Upgraded and restarted. Logs: journalctl -u meshcore-proxy -f"
