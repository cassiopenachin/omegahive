# The sandbox runtime, and the credential that is not in a file

Every route whose `runner.executable` is `sbx` builds a microVM with `sbx create` — ask
`hive-routes` which ones those are rather than trusting a count here. Two host facts make that fragile in ways nothing else here is,
and both cost a full outage on 2026-09-08.

## 1. Supervise the daemon

`sbx daemon start` was a hand-run process. Install `sbx-daemon.service` so it survives a
reboot, and enable lingering so it starts without a login session:

```
systemctl --user enable --now sbx-daemon.service
loginctl enable-linger "$USER"          # once per host
```

`loginctl enable-linger` is the half that is easy to miss: without it a user unit stops
when the last session closes, which on a box reached only over SSH means the sandboxed
routes work while you are logged in and not otherwise.

The unit restarts the daemon only when it fails. `sbx logout` and `sbx daemon stop` stop it
cleanly, and any later sbx command would then start a daemon of its own that nothing
supervises. The hive's wrapper (`scripts/bin/sbx`, section 2) prevents that: when the unit
is stopped or failed and no daemon runs, it starts the unit and waits for its daemon before
running the command. It starts the unit once per command, so a daemon that keeps failing
does not spin; the wrapper prints systemd's refusal, and the failures stay in
`journalctl --user -u sbx-daemon`. Check 9 of `scripts/deploy_checks.sh` fails while a daemon runs outside the unit; hand it
over, with no sandboxed worker running, by `/usr/bin/sbx daemon stop` and then
`systemctl --user start sbx-daemon`.

## 2. Credentials stay in sbx's file store, never in the login keyring

sbx keeps its Docker Hub session and its secrets (such as the `github` token its credential
proxy gives a VM) in the OS Secret Service **whenever it can reach a session bus**, and in
its own file store under `~/.config/com.docker.sandboxes/` otherwise. That file store is
protected by permissions (0700 directories, 0600 files) rather than a password; sbx says so
when it saves there:

```
No keychain detected - this secret will be stored on disk, protected by file permissions
```

The keyring is the wrong store for an unattended runtime on a host reached over SSH. Over
SSH with key authentication nothing unlocks the login keyring, and `gnome-keyring-daemon`
is D-Bus-activatable: whenever it restarts (a crash, a reboot, a process asking for a
secret), it comes back locked. sbx then asks it, gets an unlock prompt nobody can answer,
and **hangs**: the daemon logs `could not acquire docker hub refresh lock` every few
minutes, and every `sbx` call, including `sbx ls`, waits. This cost outages on 2026-09-08
and 2026-12-14. A host whose processes split between the two stores fails differently:
`sbx login` saves to one, the daemon reads the other, and every `sbx create` gets a 401
(2026-12-02).

So **no sbx process sees a session bus**. The desktop, if the host has one, keeps its
keyring for everything else; only sbx is kept away from it.

- The daemon's unit sets `DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent`. A path that does
  not exist, not an empty value: with none set, the D-Bus library falls back to
  `$XDG_RUNTIME_DIR/bus` and finds the keyring anyway.
- `scripts/bin/sbx` sets the same value and runs the real sbx. `hive-common.sh` and
  `deploy_checks.sh` put its directory first on PATH, and a sandboxed worker's tmux window
  runs it by absolute path, because the tmux server's PATH holds neither the scripts nor
  `~/bin`.
- `hive-launch` refuses a sandboxed route, and deploy check 9 fails, while any running sbx
  process can see the bus (`sbx_unhidden_pids` in `scripts/sbx-store.sh`).

Run sbx by hand only through the wrapper. Link it once:

```
ln -sf "$PWD/scripts/bin/sbx" ~/.local/bin/sbx
```

The credential at rest is as safe as the file permissions: readable by the user's own
processes (including host-route workers, which read the whole filesystem), not by a
sandbox, which mounts only its task's directories.

### Moving a host onto the file store

Once per host, with no sandboxed worker running:

1. Sign out through the **real** bus, so that a caller the change missed fails as "not
   authenticated" rather than half-working on the old session: `timeout 60 /usr/bin/sbx logout`.
   It also stops every running sandbox. On a host whose login keyring is locked, this
   times out on the unlock prompt; go on regardless, since a caller the change missed
   then hangs on the same prompt and the store check names it.
2. Install the unit and restart the daemon:
   ```
   cp deploy/systemd/sbx-daemon.service ~/.config/systemd/user/
   systemctl --user daemon-reload && systemctl --user restart sbx-daemon
   ```
3. Link the wrapper (above), then sign in through it: `sbx login`. It must print the
   `No keychain detected` line; if it does not, the bus is not hidden, so stop and find out
   why.
4. Put the secrets back, through the wrapper: `sbx secret set github --command 'gh auth
   token'`, then check `sbx secret ls` lists `github`.
5. `scripts/deploy_checks.sh` check 9 passes, `journalctl --user -u sbx-daemon` shows no
   refresh-lock warnings, and one sandboxed launch builds its VM.

Repeat the check after every sbx upgrade: the mechanism relies on sbx treating an
unreachable bus as "no keychain", which a new release could change.
