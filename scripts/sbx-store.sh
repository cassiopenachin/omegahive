# shellcheck shell=bash
# sbx's credential store: its own file, never the login keyring. Sourced by hive-launch and
# deploy_checks.sh. Kept apart from hive-common.sh because sourcing that also loads the
# deployment policy, and because only these two callers need it.
#
# sbx uses the Secret Service whenever it can reach a session bus. On a host reached over
# SSH, the login keyring it finds there is locked whenever gnome-keyring has restarted, and
# sbx then waits on an unlock prompt nobody can answer (2026-09-08, 2026-12-14). One sbx
# process that still sees the bus also splits the store: it reads the keyring while the rest
# read the file, which gave every `sbx create` a 401 on 2026-12-02. So every sbx process
# runs with the bus hidden (scripts/bin/sbx, and the daemon's unit), and this checks it.

SBX_HIDDEN_BUS="unix:path=/nonexistent"

# Prints the pid of each of this user's running sbx processes whose session bus is not the
# hidden value, one per line; prints nothing when all are hidden or none is running.
# HIVE_PROC_ROOT is for tests.
sbx_unhidden_pids() {
  local pid proc="${HIVE_PROC_ROOT:-/proc}"
  for pid in $(pgrep -u "$(id -un)" -x sbx 2>/dev/null); do
    tr '\0' '\n' < "$proc/$pid/environ" 2>/dev/null \
      | grep -qxF "DBUS_SESSION_BUS_ADDRESS=$SBX_HIDDEN_BUS" || echo "$pid"
  done
}

sbx_file_store_fix_text() {
  cat <<'FIX'
  Put every sbx process on its file store:
    1. Install the daemon unit from the repository (it hides the bus) and restart it:
         cp deploy/systemd/sbx-daemon.service ~/.config/systemd/user/
         systemctl --user daemon-reload && systemctl --user restart sbx-daemon
    2. Stop any other sbx process named above, and run sbx only through the hive's wrapper,
       scripts/bin/sbx. Link it once for your own shell:
         ln -sf "$PWD/scripts/bin/sbx" ~/.local/bin/sbx
    3. On a host that has not moved yet, move the credentials once, as described in
       deploy/systemd/README-sbx.md, section 2.
FIX
}
