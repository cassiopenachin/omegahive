# shellcheck shell=bash
# sbx's credential store: its own file, never the login keyring. Sourced by hive-common.sh
# and deploy_checks.sh; it loads nothing else, so deploy_checks.sh can use it without the
# deployment policy that hive-common.sh reads.
#
# sbx uses the Secret Service whenever it can reach a session bus. On a host reached over
# SSH, the login keyring it finds there is locked whenever gnome-keyring has restarted, and
# sbx then waits on an unlock prompt nobody can answer (2026-09-08, 2026-12-14). One sbx
# process that still sees the bus also splits the store: it reads the keyring while the rest
# read the file, which gave every `sbx create` a 401 on 2026-12-02. So every sbx process
# runs with the bus hidden (scripts/bin/sbx, and the daemon's unit), and this checks it.

SBX_HIDDEN_BUS="unix:path=/nonexistent"
HIVE_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HIVE_SBX_BIN="$HIVE_REPO_ROOT/scripts/bin"
HIVE_SBX_WRAPPER="$HIVE_SBX_BIN/sbx"

# Puts the wrapper first on PATH, so every `sbx` a script runs, including through `timeout`
# or `command`, hides the bus.
sbx_use_wrapper() {
  case ":$PATH:" in *":$HIVE_SBX_BIN:"*) ;; *) PATH="$HIVE_SBX_BIN:$PATH" ;; esac
}

# Prints the real sbx: the first on PATH that is not a copy of the wrapper, known by its
# line-2 marker under any path, name or link. Fails, printing nothing, when there is none.
sbx_real_path() {
  local dir
  local IFS=:
  for dir in $PATH; do
    [ -n "$dir" ] && [ -x "$dir/sbx" ] || continue
    head -c 64 "$dir/sbx" 2>/dev/null | grep -qx '# hive-sbx-wrapper' && continue
    printf '%s\n' "$dir/sbx"
    return 0
  done
  return 1
}

# Prints the pid of each of this user's running sbx processes whose session bus is not the
# hidden value, one per line; prints nothing when all are hidden or none is running. Only a
# process whose executable is sbx counts: the wrapper is a shell script named sbx, and for a
# moment before it execs the real one it carries the caller's environment. A process gone
# before its environment is read is no longer running. HIVE_PROC_ROOT is for tests.
sbx_unhidden_pids() {
  local pid environ proc="${HIVE_PROC_ROOT:-/proc}"
  for pid in $(pgrep -u "$(id -un)" -x sbx 2>/dev/null); do
    [ "$(basename "$(readlink "$proc/$pid/exe" 2>/dev/null)")" = "sbx" ] || continue
    environ=$(tr '\0' '\n' 2>/dev/null < "$proc/$pid/environ") || continue
    printf '%s\n' "$environ" | grep -qxF "DBUS_SESSION_BUS_ADDRESS=$SBX_HIDDEN_BUS" \
      || echo "$pid"
  done
}

# Succeeds when an sbx daemon is running while the sbx-daemon unit is installed and stopped
# or failed: a daemon that sbx started on its own, which nothing restarts if it ends. A unit
# in transition (activating, deactivating, restarting) may still own the daemon that
# answers, so it does not count. Asks the real sbx, not the wrapper, which would start the
# unit. Fails on a host without the unit.
sbx_daemon_outside_unit() {
  local state real
  state=$(systemctl --user show -p LoadState -p ActiveState sbx-daemon 2>/dev/null) || return 1
  case "$state" in *LoadState=loaded*) ;; *) return 1 ;; esac
  case "$state" in *ActiveState=inactive*|*ActiveState=failed*) ;; *) return 1 ;; esac
  real=$(sbx_real_path) || return 1
  "$real" daemon status 2>/dev/null | grep -q '^Status: running'
}

sbx_file_store_fix_text() {
  cat <<FIX
  Put every sbx process on its file store:
    1. Install the daemon unit from the repository (it hides the bus) and restart it:
         cp $HIVE_REPO_ROOT/deploy/systemd/sbx-daemon.service ~/.config/systemd/user/
         systemctl --user daemon-reload && systemctl --user restart sbx-daemon
    2. Run sbx only through the hive's wrapper. Link it once for your own shell:
         ln -sf $HIVE_SBX_WRAPPER ~/.local/bin/sbx
       Any other sbx process named above must end. A sandboxed worker launched before its
       host moved runs a bare sbx until its task ends; to launch beside one meanwhile, set
       HIVE_SKIP_SBX_STORE_CHECK=1.
    3. On a host that has not moved yet, move the credentials once, as described in
       $HIVE_REPO_ROOT/deploy/systemd/README-sbx.md, section 2.
FIX
}
