#!/usr/bin/env bash
# Undo host/x86sim/install.sh (docs/local-linux.md).
#
#   sudo host/x86sim/uninstall.sh [--config FILE]            stop everything, remove the files install.sh placed
#   sudo host/x86sim/uninstall.sh --purge [--config FILE]    also delete the dedicated user and its home (x86sim,
#                                                            the iOS runtime, the devices: tens of GB) and FILE
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
PURGE=0
CONF=/etc/irw/x86sim.conf
while [ $# -gt 0 ]; do
  case $1 in
    --purge) PURGE=1; shift ;;
    --config) CONF=$2; shift 2 ;;
    --config=*) CONF=${1#--config=}; shift ;;
    -h | --help) sed -n '2,7p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "run it as root (sudo $0 ...)" >&2; exit 2; }
[ -r "$CONF" ] && export IRW_X86SIM_CONF=$CONF
# shellcheck source=lib.sh
. "$HERE/lib.sh"

systemctl stop "$IDLE_UNIT.timer" 2> /dev/null || true
for d in $DEVICES; do
  [ -x "$SIM_HOME/x86sim/app/AppRun" ] && { irw_x86sim stop "$d" > /dev/null 2>&1 || true; }
done
systemctl stop "$SLICE" "$GUARD_UNIT" 2> /dev/null || true

rm -f /usr/local/bin/sx /usr/local/bin/sx-bg /usr/local/bin/sx-run /usr/local/bin/sx-sample \
  /usr/local/sbin/irw-x86sim-guard /usr/local/sbin/irw-x86sim-idle-stop "/etc/systemd/system/$SLICE"
rm -rf /usr/local/lib/irw-x86sim "$LOCK_DIR"
systemctl daemon-reload
profile=/etc/apparmor.d/x86sim-$SIM_USER-unshare
if [ -e "$profile" ]; then
  [ -d /sys/kernel/security/apparmor ] && { apparmor_parser -R "$profile" 2> /dev/null || true; }
  rm -f "$profile"
fi
rm -rf "$UNSHARE_DIR"
echo "host files removed"

if [ "$PURGE" = 1 ]; then
  if pgrep -u "$SIM_USER" > /dev/null; then
    echo "processes of $SIM_USER are still running: not deleting the user" >&2
    exit 1
  fi
  userdel -r "$SIM_USER" 2> /dev/null || true
  getent group "$SIM_GROUP" > /dev/null && groupdel "$SIM_GROUP"
  rm -f "$CONF"
  echo "user $SIM_USER, its home and $CONF deleted"
else
  echo "kept: user $SIM_USER and $SIM_HOME (x86sim, runtime, devices), $CONF; --purge deletes them"
fi
