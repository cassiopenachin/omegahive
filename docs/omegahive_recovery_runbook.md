# OmegaHive — Recovery Runbook

**Status:** current, v1. Operational procedures for an OmegaHive deployment: the human-only recovery path,
backup, restore, and drain-before-migrate. Companion to the deployment spec (§5) and
a deployment's record (e.g. `docs/deployments/deployment-0-beastie.md`). Standalone —
a reader needs only this document, a shell on the host, and the deployment's checkout.

All tooling is containerized (deployment spec §4): the host needs only the container
runtime and the compose v2 binary. On a rootless-Podman host, export the socket first:

```sh
export DOCKER_HOST="unix://$XDG_RUNTIME_DIR/podman/podman.sock"
cd <deployment checkout>          # e.g. ~/src/SNET/omegahive
```

Substitute `docker compose` / `docker-compose` for your host's compose invocation.

## 1. Human-only out-of-band recovery path

A human-only, agent-free path exists at all times: **plain SSH with keys only, no agent
in the loop.** No self-managing component can lock humans out; recovery credentials
never live in any agent container.

- **Verify (per release, and after any environment change):** from a second machine, `ssh` into the host while the gateway and any adapters are stopped, and confirm you can reach a shell and drive compose. This is deployment check 8 / drill E2.5.
- The database is bound loopback-only; there is no inbound service to lock you out of the host.

## 2. Stop / start

```sh
# stop everything (data survives in named volumes)
docker compose down

# start the substrate (Postgres + apply migrations)
docker compose up -d postgres
docker compose run --rm migrate
```

Coordinators/workers are one-shot containers; stopping them is `docker compose down`
or killing the specific `up`/`run` invocations. No agent holds host-root or the
container socket — control is entirely operator-side.

## 3. Backup

Backups are a containerized `pg_dump` of the log store (the source of truth for all
coordination history), a `git bundle` of the workspace hub, and a copy of this host's
route catalog, landing in ONE host directory (`${OMEGAHIVE_BACKUP_DIR}`, e.g.
`~/omegahive-backups`) so one directory restores the deployment. The dir is a host bind
mount, so the operator pulls it over the tailnet SSH path
(`rsync beastie:omegahive-backups/ …`). All three families rotate to the newest
`OMEGAHIVE_BACKUP_KEEP` (default 14).

The catalog rides with the bundle because it is a host file no container can see. It is
copied only when it has changed since the newest snapshot, so the window holds the last
fourteen *distinct* catalogs rather than fourteen copies of today's. It is not in git and
is not reconstructible: it records which models this host may spend money on, under which
credential pool, and which reviewer each route pairs with. Its file mode is 0600 in the
backup as it is live.

```sh
# run one now
OMEGAHIVE_BACKUP_DIR=$HOME/omegahive-backups \
  docker compose --profile ops run --rm backup    # -> ${OMEGAHIVE_BACKUP_DIR}/omegahive-<UTC>.sql
~/.local/bin/omegahive-git-bundle                 # -> ${OMEGAHIVE_BACKUP_DIR}/hive-workspace-<UTC>.bundle
                                                  #    and routes-<UTC>.json, when it changed

# list backups
ls -la $HOME/omegahive-backups
```

Scheduled daily by two systemd user timers, `omegahive-backup.timer` (03:00, pg_dump) and
`omegahive-bundle.timer` (03:15, git bundle) — both in `deploy/systemd/`. Check them:
`systemctl --user list-timers 'omegahive-*'`.

### Restoring the route catalog

```sh
install -m 0600 <backup-dir>/routes-<UTC>.json ~/.config/omegahive/routes.json
hive-routes                                       # what resolves, and which route is default
```

Check it before trusting it: a catalog restored from an older snapshot may name a model a
provider has since retired, or a harness this host has not installed. `hive-routes` reports
both — a missing binary is a refusal, not a warning — and `hive-launch … --check` resolves
one route end to end without creating anything.

## 4. Restore from a dump

Restoring **rewinds the log and invalidates every live client cursor** — sequence
values are reused past the restore point, so a client holding an old cursor would
silently skip events. Follow the ordering exactly.

1. **Drain / stop coordinators and workers** (no writers during restore):
   ```sh
   docker compose down          # or stop the specific actor invocations
   docker compose up -d postgres
   ```
2. **Restore** the chosen dump into the live database:
   ```sh
   DUMP=/backups/omegahive-<UTC>.sql
   docker compose --profile ops run --rm --entrypoint sh backup -c "\
     psql \"\$OMEGAHIVE_DATABASE_URL\" -v ON_ERROR_STOP=1 \
       -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;' && \
     psql \"\$OMEGAHIVE_DATABASE_URL\" -v ON_ERROR_STOP=1 -q -f $DUMP"
   ```
3. **Invalidate stale cursors — do both:**
   - **Bump the log generation** (durable signal, port spec §2): a stale cursor then gets
     `GENERATION_MISMATCH`, drops, and re-snapshots.
     ```sh
     docker compose run --rm cli bump-generation --run-id <run>
     ```
     The bump requires a *registered* run; it refuses one that was never opened
     (`run not registered`) rather than fabricating a generation. The `emit` write path
     opens a run idempotently on its first event, so a run under active write traffic —
     `omegahive` included — stays registered and accepts the bump. During a restore writers
     are drained, so if the bump reports `run not registered` (e.g. restoring a dump that
     predates the run's registration) register the run first, then bump:
     ```sh
     docker compose run --rm --entrypoint python cli -c \
       "from omegahive.db import connect; from omegahive.port import open_run
     c=connect(); open_run(c,'<run>'); c.commit()"
     ```
   - **Restart *every* client** — the always-safe floor, independent of the token. It also
     covers any client that snapshotted the run *before* it was registered: such a client
     holds no generation and so would never see the bump on its own.
4. **Restart** coordinators/workers; each re-snapshots through the port.

Verify a restore reproduces the board: deployment check 3 (`scripts/deploy_checks.sh`)
dumps, restores into a scratch database, and asserts the replayed log is identical. The
generation-bump + stale-cursor-mismatch path was drilled against live content on 2026-07-13
(deployment-0 record, Restore drill).

**Phantom-ahead.** A log restore rewinds only the log; the workspace (hub + Mac clone) is
restored separately and is not rewound. Workspace commits newer than the restored log's
newest ref are *phantom-ahead* — unreferenced by any surviving event, suspect until a human
reconciles. List them with `deploy/phantom_ahead.sh <referenced-shas> <hub>`; reconciliation
is human judgment, never automation. Full procedure in the ops RUNBOOK.

## 5. Drain-before-migrate

There is no online-migration story. Before applying migrations or upgrading the
gateway library:

1. Drain coordinators/workers (`docker compose down` the actors).
2. `docker compose run --rm migrate`.
3. Restart the actors against the pinned image.

Never hot-swap the gateway library under a live run; it is pinned per run. A
weeks-long residency run cannot simply be restarted without a board-state story — that
is the run-mapping decision (design §10.3), out of scope for deployment #0.

## 6. Environment change

On any new host / network change / cloud migration, re-run the structural checks
before agents resume: `scripts/deploy_checks.sh` (tier-routing fact + credential-scope
scan are checks 4–5), and — once agents exist — the injection-relevant governance
drills. These are scripts precisely so this checklist is executable, not aspirational.

Moving the deployment to a different unix account on the same host is an environment
change of this kind, and has its own procedure: `docs/archive/omegahive_hive_user_migration.md`
(additive prep, a parallel scratch stack, a restore rehearsal, and the cutover with its
standing rollback). Its replay-identity check reuses `scripts/replay_identity.sql` — an
ordered-event checksum bounded by a sequence number, so a restored copy can be compared
against a live spine that has kept growing since the dump was taken.

## 7. A worker's window died

A worker runs in a tmux window that `hive-launch` names after the task, and the window is
kept after its command exits. When the harness exits early (a crash, or a sandbox whose
agent is missing), restart the same command in the same window. The task keeps its worker,
its clones and its board state, so this is not a relaunch, which the board refuses for an
owned task.

```bash
R=~/work/<worker>                 # the task root, e.g. ~/work/sess-describe-a-and-b-1208
tmux respawn-window -t hive:<task> -e HIVE_KICKOFF="$(cat $R/kickoff.txt)" \
  -e HIVE_REVIEW_DIR=$R/run/reviews -e HIVE_REVIEW_CONTRACT=$R/run/review-contract.md
```

This covers sandboxed routes, whose provider settings live in the VM, and host routes that
route no model. A host route that declares `runner.inherit_env`, `runner.inherit_env_as`
or `runner.env` also had those names, renames and endpoints set on its window by the
launch (`TMUX_ENV` in `scripts/hive-launch`). Pass each of them with `-e` as well, or the
harness comes back on the wrong provider.

On a sandboxed route, `sbx run` starts the VM again if it had stopped. The VM's spine tunnel
does not survive a stop, but the worker's emit wrapper reopens it on the next emit, from the
command the launch left in `$R/run/spine-tunnel`.

If the window died with `<agent>: not found`, the kit's install step failed when the
sandbox was created. Launches now refuse such a sandbox before opening a window; one that
predates that check can be repaired in place by running the kit's own install command
(`setup.install` in `kits/<kit>/spec.yaml`) inside it, then respawning. For Antigravity:

```bash
sbx exec hive-<task> bash -lc 'curl -fsSL https://antigravity.google/cli/install.sh | bash'
```
