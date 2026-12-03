# shellcheck shell=bash
# The login keyring and sbx-daemon: recovery text and one diagnostic, sourced by
# hive-launch and deploy_checks.sh. Kept apart from hive-common.sh because sourcing that also
# loads the deployment policy, and because only these two callers need it.
#
# sbx keeps its Docker Hub credential in the Secret Service when a keyring is resident, and
# in a file otherwise. sbx-daemon makes that choice when it starts. A daemon started with no
# keyring resident keeps using the file after a keyring appears, while the CLI (`sbx login`)
# saves to the keyring, and every `sbx create` then gets a 401 from the daemon (2026-12-02).
# Restarting sbx-daemon makes both read the same store.

# Succeeds when sbx-daemon is running and started clearly before the process that owns the
# Secret Service bus name, i.e. it may still hold the store it chose before that keyring
# existed. This is a hint, not proof: a keyring restarted while sbx-daemon already used the
# keyring also looks like this. Callers warn on it; nothing refuses on it. Any probe that
# cannot answer means "not stale".
#
# The owner is asked of the bus daemon itself (GetConnectionUnixProcessID), which never
# activates gnome-keyring, and which names the process that actually serves the secrets,
# not whichever process mentions the name. The 5s margin keeps a keyring that sbx-daemon
# itself activated at startup from counting as newer.
sbx_daemon_predates_keyring() {
  command -v busctl >/dev/null 2>&1 && command -v systemctl >/dev/null 2>&1 || return 1
  local kpid spid kage sage
  kpid=$(timeout 10 busctl --user call org.freedesktop.DBus /org/freedesktop/DBus \
    org.freedesktop.DBus GetConnectionUnixProcessID s org.freedesktop.secrets 2>/dev/null) \
    || return 1
  kpid=${kpid#u }
  spid=$(systemctl --user show -p MainPID --value sbx-daemon 2>/dev/null) || return 1
  [[ "$kpid" =~ ^[0-9]+$ && "$spid" =~ ^[0-9]+$ && "$spid" != 0 ]] || return 1
  kage=$(ps -o etimes= -p "$kpid" 2>/dev/null | tr -d ' ') || return 1
  sage=$(ps -o etimes= -p "$spid" 2>/dev/null | tr -d ' ') || return 1
  [[ "$kage" =~ ^[0-9]+$ && "$sage" =~ ^[0-9]+$ ]] || return 1
  [ "$sage" -gt "$((kage + 5))" ]
}

sbx_daemon_restart_text() {
  cat <<'FIX'
  Restart sbx's daemon so it reads the same credential store as the sbx CLI, when
  'sbx ls' shows no sandbox you need running:
       systemctl --user restart sbx-daemon
FIX
}

# The one recovery for a locked login keyring.
sbx_keyring_fix_text() {
  cat <<'FIX'
  Unlock it from an interactive shell on the host (not 'ssh host <command>' or 'bash -c',
  whose command line the pkill pattern would match). One line, so nothing can activate a
  new locked daemon between the stop and the start; type the login password at the silent
  prompt:
       read -rs P && pkill -u "$USER" -f '[g]nome-keyring-daemon'; printf %s "$P" | gnome-keyring-daemon --unlock --daemonize --components=secrets; unset P
  A locked keyring holds nothing in memory, and the keyring file on disk is untouched.
  '--unlock' alone leaves the locked daemon in charge of the bus, and '--replace' needs
  GNOME_KEYRING_CONTROL, which an SSH shell does not have.
  Then check that it took (it should print: b false):
       busctl --user get-property org.freedesktop.secrets /org/freedesktop/secrets/collection/login org.freedesktop.Secret.Collection Locked
FIX
  sbx_daemon_restart_text
  cat <<'FIX'
  It stays unlocked until the next reboot. On a host that keeps sbx's credential in a file
  instead (deploy/systemd/README-sbx.md), stop the daemon and leave it stopped:
       pkill -u "$USER" -f '[g]nome-keyring-daemon'
FIX
}
