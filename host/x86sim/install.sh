#!/usr/bin/env bash
# Set up a Linux machine for `irw run --backend x86sim` (docs/local-linux.md). Idempotent: run it again after
# changing the configuration, it only does what is missing or different.
#
#   sudo host/x86sim/install.sh [--config FILE]          set up, or bring up to date
#   sudo host/x86sim/install.sh --check [--config FILE]  change nothing: compare what it would place with what is
#                                                        there, file by file, and list what is missing
#
# FILE defaults to /etc/irw/x86sim.conf; a first install creates it from x86sim.conf.example.
# What it does: a dedicated system user, the only one that ever runs x86sim; a private copy of unshare that only
# this user can run, with the AppArmor profile that lets it create user namespaces (no sysctl is changed); a
# memory-capped systemd slice; the guard and idle-stop scripts; the sx helpers; then, as that user, x86sim itself
# (pinned version, checksum verified), the iOS runtime, and the devices.
# `[ test ] && say ... || todo ...`: say never fails
# shellcheck disable=SC2015
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
CHECK=0
CONF=/etc/irw/x86sim.conf
while [ $# -gt 0 ]; do
  case $1 in
    --check) CHECK=1; shift ;;
    --config) CONF=$2; shift 2 ;;
    --config=*) CONF=${1#--config=}; shift ;;
    -h | --help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "run it as root (sudo $0 ...)" >&2; exit 2; }

if [ -r "$CONF" ]; then
  export IRW_X86SIM_CONF=$CONF
else
  [ "$CHECK" = 1 ] && echo "note: $CONF does not exist, checking against the defaults of x86sim.conf.example"
  export IRW_X86SIM_CONF=$HERE/x86sim.conf.example
fi
# shellcheck source=lib.sh
. "$HERE/lib.sh"

changes=0
say() { printf '%-9s %s\n' "$1" "$2"; }
todo() { say "$1" "$2"; changes=$((changes + 1)); }

render() {
  sed -e "s|@SIM_USER@|$SIM_USER|g" -e "s|@SIM_HOME@|$SIM_HOME|g" -e "s|@UNSHARE_DIR@|$UNSHARE_DIR|g" \
    -e "s|@SLICE_MEMORY_MAX@|$SLICE_MEMORY_MAX|g" "$1"
}

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
render "$HERE/templates/x86sim.wrapper" > "$stage/x86sim"
render "$HERE/templates/slice" > "$stage/slice"
render "$HERE/templates/apparmor-unshare" > "$stage/apparmor"

# source, target, mode, owner
FILES=(
  "$HERE/lib.sh /usr/local/lib/irw-x86sim/lib.sh 644 root:root"
  "$HERE/sbin/irw-x86sim-guard /usr/local/sbin/irw-x86sim-guard 755 root:root"
  "$HERE/sbin/irw-x86sim-idle-stop /usr/local/sbin/irw-x86sim-idle-stop 755 root:root"
  "$HERE/bin/sx /usr/local/bin/sx 755 root:root"
  "$HERE/bin/sx-bg /usr/local/bin/sx-bg 755 root:root"
  "$HERE/bin/sx-run /usr/local/bin/sx-run 755 root:root"
  "$HERE/bin/sx-sample /usr/local/bin/sx-sample 755 root:root"
  "$stage/slice /etc/systemd/system/$SLICE 644 root:root"
  "$stage/apparmor /etc/apparmor.d/x86sim-$SIM_USER-unshare 644 root:root"
  "$stage/x86sim $SIM_HOME/bin/x86sim 755 $SIM_USER:$SIM_GROUP"
)

# ---- check: compare, change nothing
check_file() {
  local src=$1 dst=$2 mode=$3 owner=$4 got
  if [ ! -e "$dst" ]; then todo missing "$dst"; return; fi
  got=$(stat -c '%a %U:%G' "$dst")
  if cmp -s "$src" "$dst"; then
    [ "$got" = "$mode $owner" ] && say same "$dst" || todo mode "$dst: $got, wants $mode $owner"
  elif diff -q <(grep -v '^[[:space:]]*#' "$src") <(grep -v '^[[:space:]]*#' "$dst") > /dev/null; then
    say same "$dst (comments differ)"
  else
    todo differs "$dst"
    { diff -u "$dst" "$src" || true; } | sed 's/^/          /' | head -40
  fi
}

check() {
  local f d
  for f in "${FILES[@]}"; do
    # shellcheck disable=SC2086
    check_file $f
  done
  if id "$SIM_USER" > /dev/null 2>&1; then
    [ "$(id -u "$SIM_USER")" = "$SIM_UID" ] && say same "user $SIM_USER, uid $SIM_UID" || todo differs "user $SIM_USER: uid $(id -u "$SIM_USER"), configuration says $SIM_UID"
    [ "$(getent passwd "$SIM_USER" | cut -d: -f6)" = "$SIM_HOME" ] || todo differs "user $SIM_USER: home is not $SIM_HOME"
    [ "$(stat -c %a "$SIM_HOME")" = 750 ] && say same "$SIM_HOME 0750" || todo mode "$SIM_HOME: $(stat -c %a "$SIM_HOME"), wants 750"
  else
    todo missing "user $SIM_USER"
  fi
  if [ -e "$UNSHARE_DIR/unshare" ] && cmp -s /usr/bin/unshare "$UNSHARE_DIR/unshare"; then
    got=$(stat -c '%a %U:%G' "$UNSHARE_DIR" "$UNSHARE_DIR/unshare" | tr '\n' ' ')
    [ "$got" = "750 root:$SIM_GROUP 750 root:$SIM_GROUP " ] && say same "$UNSHARE_DIR/unshare" || todo mode "$UNSHARE_DIR: $got"
  else
    todo missing "$UNSHARE_DIR/unshare (a copy of /usr/bin/unshare)"
  fi
  if [ -d /sys/kernel/security/apparmor ]; then
    grep -q "^x86sim-$SIM_USER-unshare " /sys/kernel/security/apparmor/profiles && say same "AppArmor profile x86sim-$SIM_USER-unshare loaded" \
      || todo missing "AppArmor profile x86sim-$SIM_USER-unshare not loaded"
  fi
  [ "$(systemctl show -p MemoryMax --value "$SLICE")" != infinity ] && say same "$SLICE loaded" || todo missing "$SLICE not loaded"
  [ "$(stat -c %a "$LOCK_DIR" 2> /dev/null)" = 1777 ] && say same "$LOCK_DIR" || todo missing "$LOCK_DIR (1777)"
  local appimage="$SIM_HOME/x86sim/dl/x86sim-$X86SIM_VERSION-x86_64.AppImage"
  if [ -f "$appimage" ] && echo "$X86SIM_SHA256  $appimage" | sha256sum -c --quiet - 2> /dev/null; then
    say same "x86sim $X86SIM_VERSION (checksum verified)"
  else
    todo missing "x86sim $X86SIM_VERSION in $SIM_HOME/x86sim/dl"
  fi
  [ -x "$SIM_HOME/x86sim/app/AppRun" ] && say same "x86sim unpacked" || todo missing "x86sim unpacked in $SIM_HOME/x86sim/app"
  if compgen -G "$SIM_HOME/.local/share/x86sim/runtimes/ios-*-$RUNTIME_BUILD-*" > /dev/null; then
    say same "iOS runtime $RUNTIME_BUILD"
  else
    todo missing "iOS runtime $RUNTIME_BUILD"
  fi
  [ -e "$SIM_HOME/.local/share/x86sim/applesim/stamp.json" ] && say same "SimulatorHID and CoreSimulatorBridge" \
    || say missing "SimulatorHID and CoreSimulatorBridge (XCODE_XIP): devices boot, without input or hinge"
  if [ -x "$SIM_HOME/x86sim/app/AppRun" ]; then
    for d in $DEVICES; do
      if irw_x86sim device path "$d" > /dev/null 2>&1; then say same "device $d"; else todo missing "device $d ($MODEL)"; fi
    done
  fi
  echo
  [ "$changes" = 0 ] && echo "nothing to do" || echo "$changes thing(s) an install would add or change"
}

if [ "$CHECK" = 1 ]; then
  check
  exit 0
fi

# ---- install
as_sim() {      # a shell command as the dedicated user, in the slice
  irw_sandbox_args
  systemd-run "${IRW_ARGS[@]}" --wait --pipe /bin/bash -c "$1" < /dev/null
}

if [ ! -e "$CONF" ]; then
  install -D -m 0644 "$HERE/x86sim.conf.example" "$CONF"
  echo "created $CONF from the example: review it, then run this again if you change anything"
fi

getent group "$SIM_GROUP" > /dev/null || groupadd -g "$SIM_UID" "$SIM_GROUP"
if ! id "$SIM_USER" > /dev/null 2>&1; then
  useradd -r -u "$SIM_UID" -g "$SIM_GROUP" -d "$SIM_HOME" -m -s /usr/sbin/nologin "$SIM_USER"
fi
chmod 0750 "$SIM_HOME"
install -d -o "$SIM_USER" -g "$SIM_GROUP" -m 0755 "$SIM_HOME/bin"
install -d -o "$SIM_USER" -g "$SIM_GROUP" -m 0700 "$SIM_HOME/.run"

install -d -o root -g "$SIM_GROUP" -m 0750 "$UNSHARE_DIR"
install -o root -g "$SIM_GROUP" -m 0750 /usr/bin/unshare "$UNSHARE_DIR/unshare"

install -d -m 0755 /usr/local/lib/irw-x86sim /usr/local/sbin /usr/local/bin
for f in "${FILES[@]}"; do
  read -r src dst mode owner <<< "$f"
  install -D -m "$mode" -o "${owner%%:*}" -g "${owner##*:}" "$src" "$dst"
done
if [ -d /sys/kernel/security/apparmor ]; then
  apparmor_parser -r "/etc/apparmor.d/x86sim-$SIM_USER-unshare"
fi
install -d -m 1777 "$LOCK_DIR"
systemctl daemon-reload

# x86sim, as the dedicated user: pinned version, checksum checked before anything of it runs
as_sim "set -e
  mkdir -p x86sim/dl
  f=x86sim/dl/x86sim-$X86SIM_VERSION-x86_64.AppImage
  if ! echo '$X86SIM_SHA256  '\$f | sha256sum -c --quiet - 2> /dev/null; then
    curl -fL --retry 3 -o \$f.part https://github.com/x86sim/x86sim/releases/download/v$X86SIM_VERSION/x86sim-$X86SIM_VERSION-x86_64.AppImage
    echo '$X86SIM_SHA256  '\$f.part | sha256sum -c --quiet -
    mv \$f.part \$f
    rm -rf x86sim/app
  fi
  if [ ! -x x86sim/app/AppRun ]; then
    chmod +x \$f
    rm -rf x86sim/squashfs-root
    (cd x86sim && ./dl/x86sim-$X86SIM_VERSION-x86_64.AppImage --appimage-extract > /dev/null)
    mv x86sim/squashfs-root x86sim/app
  fi"
irw_x86sim check || echo "x86sim check reported a problem (above)"

if ! compgen -G "$SIM_HOME/.local/share/x86sim/runtimes/ios-*-$RUNTIME_BUILD-*" > /dev/null; then
  echo "fetching the iOS runtime $RUNTIME_BUILD from Apple's public catalog (several GB)"
  irw_x86sim runtime fetch "$RUNTIME_BUILD"
fi
if [ ! -e "$SIM_HOME/.local/share/x86sim/applesim/stamp.json" ]; then
  if [ -n "$XCODE_XIP" ]; then
    install -D -o "$SIM_USER" -g "$SIM_GROUP" -m 0640 "$XCODE_XIP" "$SIM_HOME/x86sim/xcode/Xcode.xip"
    irw_x86sim ctl xip applesim "$SIM_HOME/x86sim/xcode/Xcode.xip"
  else
    echo "XCODE_XIP is not set: devices will boot without input (no hinge for a foldable); see docs/local-linux.md"
  fi
fi

first=""
for d in $DEVICES; do
  if irw_x86sim device path "$d" > /dev/null 2>&1; then
    first=${first:-$d}
    continue
  fi
  if [ -z "$first" ]; then
    irw_x86sim device create --model "$MODEL" "$d"
    irw_x86sim gpu "$d" set "$GPU"
    irw_x86sim aot --device "$d" build
    first=$d
  else
    # a clone: the source must be off
    irw_x86sim stop "$first" > /dev/null 2>&1 || true
    irw_x86sim clone "$first" "$d"
    irw_x86sim gpu "$d" set "$GPU"
  fi
done
echo "done. Check: sudo $0 --check; try: python3 -m irw x86sim status"
