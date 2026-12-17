# shellcheck shell=bash disable=SC2034,SC2016
# Shared by the x86sim host scripts of ios-runtime-wrks: the configuration, and the sandbox every x86sim command
# runs in. Installed as /usr/local/lib/irw-x86sim/lib.sh. The Python side (irw/x86sim.py) builds the same sandbox
# and has the same defaults; tests/test_x86sim.py checks that they agree.
#
# The sandbox: the dedicated user (never the caller, never root), inside the memory-capped slice, without swap,
# with every person's home directory hidden.

IRW_X86SIM_CONF=${IRW_X86SIM_CONF:-/etc/irw/x86sim.conf}

# defaults (override them in the configuration file)
SIM_USER=irwsim
SIM_HOME='/home/${SIM_USER}'
X86SIM='${SIM_HOME}/bin/x86sim'
STATE_DIR='${SIM_HOME}/irw'
MODEL="iPhone 17"
DEVICES="phone1"
SLICE=irw-x86sim.slice
UNIT_PREFIX=irw-x86sim
UNIT_MEMORY_MAX=12G
GUARD=/usr/local/sbin/irw-x86sim-guard
GUARD_UNIT=irw-x86sim-guard
START_MIN_AVAILABLE_MB=8192
IDLE_MINUTES=15
BOOT_NO_FRAME_SECONDS=120
IDLE_STOP=/usr/local/sbin/irw-x86sim-idle-stop
IDLE_UNIT=irw-x86sim-idle
LOCK_DIR=/var/lib/irw-x86sim/locks
KEEP_APPS=2
STALE_MARKERS=""
# used by install.sh and the guard only
SIM_UID=1999
SLICE_MEMORY_MAX=22G
GUARD_MIN_AVAILABLE_MB=5120
GPU=cpu
RUNTIME_BUILD=24B8117
X86SIM_VERSION=0.13.1
X86SIM_SHA256=6265556cdfb652a0ef803bad0913399bff5a14c46b630c879009668227d8e60b
XCODE_XIP=""

if [ -r "$IRW_X86SIM_CONF" ]; then
  # shellcheck source=/dev/null
  . "$IRW_X86SIM_CONF"
fi
# the defaults above refer to each other: expand what the file left as is
eval "SIM_HOME=\"$SIM_HOME\""
eval "X86SIM=\"$X86SIM\""
eval "STATE_DIR=\"$STATE_DIR\""
SIM_GROUP=${SIM_GROUP:-$SIM_USER}
UNSHARE_DIR=/usr/local/lib/x86sim-$SIM_USER

irw_hidden_paths() {
  awk -F: -v u="$SIM_USER" '$1 != u && $3 >= 1000 && $3 < 65534 && $6 != "/" && $6 != "" { print $6 }' /etc/passwd | sort -u
}

# IRW_ARGS: the systemd-run options of the sandbox
irw_sandbox_args() {
  IRW_ARGS=(--quiet --collect "--slice=$SLICE" "--uid=$SIM_USER" "--gid=$SIM_GROUP"
    -p "WorkingDirectory=$SIM_HOME" -p "Environment=HOME=$SIM_HOME" -p "Environment=XDG_RUNTIME_DIR=$SIM_HOME/.run"
    -p "Environment=PATH=$SIM_HOME/bin:/usr/local/bin:/usr/bin:/bin" -p "MemoryMax=$UNIT_MEMORY_MAX" -p MemorySwapMax=0)
  local h
  while read -r h; do IRW_ARGS+=(-p "InaccessiblePaths=-$h"); done < <(irw_hidden_paths)
}

irw_device_unit() { local v="UNIT_$1"; echo "${!v:-$UNIT_PREFIX-$1}"; }
irw_device_lock() { local v="LOCK_$1"; echo "${!v:-$LOCK_DIR/$1.lock}"; }

irw_root() { if [ "$(id -u)" = 0 ]; then "$@"; else sudo -n "$@"; fi; }

# x86sim ARGS as the sandbox user, waiting for the end
irw_x86sim() {
  irw_sandbox_args
  irw_root systemd-run "${IRW_ARGS[@]}" --wait --pipe "$X86SIM" "$@"
}
