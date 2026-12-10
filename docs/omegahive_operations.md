# Operating a hive — the operator's surfaces

**Status:** current, descriptive. This document describes the operator-facing machinery that ships in this repo: the attention notifier, the launch / answer / close loop and its per-project configuration, and the two instruments that fold metrics and prediction scores out of the spine. It is a **description of what exists**, not an operating protocol — the protocol (who may launch what, how an order is written, what a worker must do) lives in the companion **project workspace**, which this repo deliberately does not ship. Prerequisite: [the README](../README.md), through its quickstart. Everything below assumes a stack that is up and migrated.

**On transport and host paths, throughout this document:** examples use `<host>`, `<owner>`, `<project>` placeholders. Where a concrete arrangement is named it is labeled **deployment #0 practice** and recorded in [deployments/deployment-0-beastie.md](deployments/deployment-0-beastie.md); none of it is a requirement for a second deployment.

---

## 1. What needs the workspace, and what doesn't

Two of the three surfaces below run against the spine alone:

| Surface | Needs the companion workspace? |
|---|---|
| The notifier (§2) | No — it reads the spine and posts to Slack (or Telegram) |
| The launch / answer / close loop (§3–§4) | **Yes** — orders, reports and questions are files in it |
| Metrics and prediction scoring (§5) | **Yes** — it reads orders and writes into the workspace |

The workspace is a plain git repo, separate from this one, with a bare *hub* that workers clone from. One command creates the hub, the operator's clone, and a project directory:

```bash
scripts/hive-init-workspace <project> --code-repo git@github.com:<owner>/<repo>.git
```

That creates the bare hub (`WS_HUB`, default `~/repos/hive-workspace.git`), the operator's clone (`OPS_WS`, default `~/workspaces/hive`), and `projects/<project>/` with a `project.conf` and the `orders/`, `reports/`, `questions/`, `metrics/` directories — then commits and pushes, because `hive-launch` refuses an order that isn't on the hub. It is idempotent and never clobbers: re-running adds only what's missing, an existing `project.conf` is kept verbatim, and it refuses rather than overwrite a path that holds something else. Run it again per project to add more.

**Then point the tooling at your host.** `hive-init-workspace` prints the first two exports; the other two it cannot know. All four default to *deployment #0's* directory layout, so on any other host at least some of them are wrong, and `hive-launch` will refuse rather than guess:

```bash
export WS_HUB=~/repos/hive-workspace.git   # the bare hub (printed by hive-init-workspace)
export OPS_WS=~/workspaces/hive            # your workspace clone (likewise)
export OMEGA_DIR=~/src/SNET/omegahive      # THIS repo's checkout — compose and every emit run here
export CANON_ROOT=~/src/SNET               # where project code checkouts live; CANON_CODE = CANON_ROOT/<repo>
```

**What it does not create is the workspace's protocol docs** — `WORKER.md` above all, the one file a launched worker reads and follows — because this repo ships the bootstrap, not the operating doctrine; the seeded `README.md` lists them and a worker has no protocol until you author them.

## 2. The notifier: attention pager + daily heartbeat

A small long-running service (`omegahive notify`, the compose `notifier` service) follows the spine's **read path** and posts messages so the operator doesn't have to poll the board. `OMEGAHIVE_NOTIFIER_TRANSPORT` picks where: `slack` (the default) posts to one channel, **one thread per task** — the first message about a task opens the thread, every later event about it is a reply, and the attention events (question, blocked, escalated, a turn that ended with nothing said) also show in the channel while results stay in the thread; `telegram` sends to one chat. It is **outbound only** — one POST to `chat.postMessage` (or `sendMessage`), no Events API, no Socket Mode, no `getUpdates`, no webhook, no reading of the channel, no bot commands — so it adds no inbound trust surface. It carries **refs, never file content** (a question's first line is the one quoted body); messages are a lossy phone-glance *render* of an event (the audit home is the spine), rendered as Slack mrkdwn or Telegram HTML with full escaping.

**One notifier watches every run.** Like the board, it is a portfolio surface: runs are discovered from the spine's own registry through the same active-run cut `omegahive portfolio` applies, so a project waking up or going quiet needs no redeploy. There is deliberately **no run id to configure** — a stale one in a deploy env is how the pager spent a week truthfully reporting an empty acceptance run while the real spine moved, and the fix was to delete the setting rather than guard it.

It pages on `question.asked` (and the retired `task.reported(kind=question)`), `task.blocked`, `task.escalated`, `task.result_posted` (the result that prompts your close action), `task.status_override` to `cancelled` (an abandon, naming who decided and why), and a worker turn that ended with no task event. Everything else is silence, by design. On Telegram a burst in one poll interval folds into a single summary; on Slack each event is its own reply in its task's thread. Every message names its run; the task id links to the task's page on Slack and to **that run's** board on Telegram:

```
❓ omegahive · sess-notifier-0728 asks on notifier-portfolio: 2026-07-28-cutover-semantics
⛔ plnbench · sess-slice-0728 is blocked on pw-libpln-slice: needs the active-run cut pinned

🐝 3 attention events · 2 runs
❓ omegahive · sess-a asks on alpha-t1: 2026-07-28-alpha-one
⛔ plnbench · sess-b is blocked on beta-t1: needs the cutover decision
📄 omegahive · sess-a posted a result on alpha-t1: 2026-07-28-alpha-result
```

On top of the pages it sends **one unconditional daily heartbeat** at `HEARTBEAT_HOUR_UTC` (default `06:00Z`) — one message for the whole portfolio, even and especially when nothing happened:

```
🐝 hive daily · 2026-07-28 06:00Z
spine head 15538 · 3 runs
omegahive +241/24h · ❓2 ⛔1 ⬆0 📄3
plnbench +34/24h · ❓0 ⛔0 ⬆0 📄1
sandbox +0/24h · quiet
open blocks: port-sha (omegahive, 26h), slice (plnbench, 3h)
```

The comparison is the point: a run sitting at `+0` beside live runs reads as the anomaly it is, which is exactly what a single-run pager could never show. Runs are listed most-recently-active first (the portfolio's order) and capped at eight lines, with any overflow stated (`… and N more run(s)`), so the message stays one phone screen without ever implying it is complete when it isn't. `lag N` appears on a run's line only when the notifier is actually behind that run's head.

The heartbeat makes silence informative: for a long unattended window, a missing heartbeat means the stack or host is down (log in and check), not that the hive is quiet. It is derived **only** from the notifier's own cursor streams and state file — no board fold, no extra read scope.

### 2.1 Setup

For Slack, use a Slack app whose bot token has the `chat:write` scope, and invite the bot to the channel (otherwise every post fails with `not_in_channel`, which is logged and skipped). For Telegram, create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and set `OMEGAHIVE_NOTIFIER_TRANSPORT=telegram` in `.env`. Either way the credentials go in a per-service secrets env-file — never in the repo, an image, or a log:

```bash
scripts/hive-init-secrets       # creates the secrets dir (0700) + seeds the env-files (0600)
$EDITOR "$OMEGAHIVE_SECRETS_DIR/notifier.env"
# SLACK_BOT_TOKEN=xoxb-…   SLACK_CHANNEL_ID=C…        (slack, the default)
# TELEGRAM_BOT_TOKEN=…     TELEGRAM_CHAT_ID=…         (telegram)
docker compose up -d notifier   # no run id — it follows every active run
```

The notifier refuses to start without the selected transport's pair and says which pair is missing and how to select the other transport. Keeping both pairs filled in makes switching a one-line change in `.env` and a notifier restart. Slack's thread map (task → the parent message's `ts`) is kept in the notifier's state file beside the cursors; it is a cache, so losing it only means the next event about a task opens a new thread.

`hive-init-secrets` creates the directory and seeds a `<service>.env` at 0600 from each committed `<service>.env.example`, never overwriting a file that already exists. The repo ships three: `notifier.env.example`, `gateway.env.example` and `owner.env.example` (`postgres.env` and `harness.env` have no committed example yet and are created by hand). **The two credential files are seeded with every variable commented out**, deliberately: a seeded `gateway.env` that *set* a placeholder would stop the write path falling back to the single-role DSN and break every emit on a host that has not cut over, so this bootstrap is safe to run at any time and the cutover stays an explicit act (README, "Credentials"). `OMEGAHIVE_SECRETS_DIR` defaults to `$HOME/.config/omegahive/secrets` — the canonical location from [the deployment spec](omegahive_deployment_spec.md) §4, and the same default the compose file interpolates, so the pointer and the directory cannot disagree. Set the variable only to move the directory.

`HEARTBEAT_HOUR_UTC` is config, not a secret: it rides the compose environment (`environment: HEARTBEAT_HOUR_UTC=${HEARTBEAT_HOUR_UTC:-6}`), not `notifier.env`. The service carries `restart: unless-stopped`, and its per-run read cursors + heartbeat state persist on the `omegahive-notifier` volume, so a restart resumes without replay or a double heartbeat.

**Do not run `compose config` on the notifier in a shared terminal.** Compose inlines `env_file` contents into the resolved environment, so it prints the bot tokens in plaintext.

### 2.2 Deep links (optional)

Set `OMEGAHIVE_UI_BASE_URL` to whatever origin+prefix your own devices use to reach the web UI, and every task id in a message — page or heartbeat open-block — becomes a tap-through link, assembled from the event itself, never from static config: on Slack to the task's own page, `…/run/<run>/task/<task>`, which shows the task's question, blocker, result reports and review history; on Telegram to the board view of **the run that event came from** (`…/run/<run>/board`), which links each task to its page. With the default loopback access that is `http://127.0.0.1:8811/omegahive` (links open on the host, or through an SSH tunnel); with an ingress in front it is that ingress's origin. It is config, not a secret, and rides the compose environment (`OMEGAHIVE_UI_BASE_URL=${OMEGAHIVE_UI_BASE_URL:-}`) beside `HEARTBEAT_HOUR_UTC`, not `notifier.env`; set it in `.env`, where every service sees it, which is why `secrets-manifest.yaml` declares it in the shared group. Leave it unset and messages render exactly as before — the link is purely additive.

**A link that only resolves on your own devices is a feature, not a limitation.** The UI is never published beyond loopback by anything in this repo, so a deep link works exactly where you have already arranged access and nowhere else. *Deployment #0 practice:* a tailnet arranges that reach, and its base URL is `https://<host>:8443/omegahive`. A tunnel does the same job for one machine. Either way the link's reach is the access you built, which is the posture rather than a gap in it.

### 2.3 Which runs it follows

The board's cut, not a second opinion: a run in the spine's registry with real wall-clock activity inside `OMEGAHIVE_ACTIVE_WINDOW_DAYS` (default 7) that does not match `OMEGAHIVE_PORTFOLIO_EXCLUDE` (default `tooling-drill-*`, so drill debris never pages). `omegahive notify --days N` / `--exclude <globs>` override per invocation. **A run the notifier has never seen arms at its head** — it is never paged for a backlog that predates their meeting. A run that falls out of the window **keeps its cursor**: it left because it went quiet, so the cursor is already at its head and resuming replays nothing, while forgetting it would swallow the first question asked when the project wakes up. Its open blocks leave the heartbeat with it, though — the message shows exactly the cut it claims.

### 2.4 Council routing

When the deployment policy (`deployment.json`) carries a `council` map, the notifier also routes worker attention to each project's council channel, mentioning the project's author seat so the seat wakes without the operator relaying it:

```json
"council": {
  "agimaze": {"channel": "C0CGP5HA34Z", "author": "U0…"}
}
```

Keys are run IDs; `channel` is the council channel's Slack ID and `author` the author seat's Slack **user** ID (never a display name). With no map, nothing is routed and the private channel behaves exactly as before.

- **What goes:** a question, a block, and a submitted result report. A result is "ready for council review", never accepted. A replayed report (the same path at the same commit, a short sha matching a full one) posts nothing; the same path at a new commit is a revision and wakes the seat again.
- **One council thread per task.** The first notice opens it, linking the task page and the task's private notification thread; every later notice replies in it. A new question, a standalone block and a new result mention the author seat; a block posted while the task has an unanswered question does not, because the question already woke the seat.
- **Failures.** A transient Slack error retries from the router's own cursor, separate from the private notices. A permanent one (`not_in_channel`, `channel_not_found`, …) is posted as a fault in the notifications channel, and logged if that post fails too. A run the notifier follows with no mapping is reported there once. If Slack reports a thread's root gone, one replacement thread is opened, linking the old one.
- **What it needs:** the notifier's bot invited to each mapped council channel, the policy file mounted into the container, which is opt-in: add `COMPOSE_FILE=docker-compose.yml:docker-compose.council.yml` to `.env`, and the override mounts `${OMEGAHIVE_DEPLOYMENT:-~/.config/omegahive/deployment.json}` read-only (the file must then exist, or compose creates a directory in its place; without the override the notifier reads no policy and routes nothing). After editing the policy, recreate the notifier (`compose up -d notifier`), not `restart`: the mount relabels the file for SELinux only when the container is created, and, in the council room's gateway, the notifier's bot user added to the author seat's `users` list for that channel, so its mentions wake that seat and nobody else.
- **Rollback:** remove the `council` map (or an entry), or drop the override from `COMPOSE_FILE`, and recreate the notifier. Its state under `council` in the state file may stay; it is delivery metadata, not a record.

### 2.5 Answers approved in Slack (the approval executor)

The approval executor turns an author seat's answer into a recorded answer with one click from the approver, so the operator never copies text between Slack and a terminal. It is its own Slack app ("OmegaHive Executor"), separate from the notifier and the council seats, running as the user unit `omegahive-executor.service` (`hive executor serve`). It holds no database credential: it reads task state through the operation service and the council thread map from the notifier's state file, and records nothing itself.

**The flow.**

1. The notifier opens the task's council thread and mentions the author seat (§2.4).
2. The seat writes its answer as a draft file in the council clone, under `projects/<project>/council/drafts/`, where the approver can open it (the laptop mount of the clone). It does not commit it. When the answer is final, it posts a **publication request** as a separate message in the thread:

   ```text
   Publication request (not an approval)
   Run: agimaze
   Task: nil-chainer-probe
   Question: 22586
   Draft: projects/agi-maze-poc/council/drafts/2026-12-09-answer-q22586.md
   ```

   The answer itself never travels in Slack, so no formatting, escaping or copy-paste can change it. Other lines in the post are ignored.
3. The executor accepts the request only from the run's mapped author seat, in that task's council thread, while the task is blocked on that question with no answer recorded, and only for a regular file directly in a project's council drafts directory. It reads the draft (a one-line answer is recorded without its surrounding whitespace, a multi-line answer without its trailing newlines), writes it to a proposal file under `<receipts_dir>/proposals/` with the worker it is for, and replies under its own identity with a link to the draft (`council_link_base` in the policy makes it open on the approver's machine) and an **Approve** button. A really short draft (up to 280 characters and four lines) is shown in the reply as well; the reply repeats nothing the request already says. A changed answer is a new request and a new reply; the older reply's button stops approving anything.
4. The approver clicks Approve. Nothing is committed before this click; the click both commits the answer and nudges the worker. It counts only from `authority.slack.user` in `authority.slack.team`, on a reply with a stored proposal that is the newest for its question, while the task's worker and latest question are the ones the proposal was made for and the draft file is unchanged since the request (an edited draft is refused: request publication again). The executor then asks the operation service for an `answer` on the `slack` surface. That is the same operation, lock, receipt and `hive-answer` path as the CLI and web, under an ID derived from the reply and the approver, so a second click is the same operation.
5. The outcome is posted in the thread, and the reply's button is replaced by it (the answer text stays as shown):
   - **Refused**, with the reason; nothing recorded.
   - **Answer recorded, nudge confirmed.**
   - **Answer recorded, nudge unconfirmed.** The executor then runs the one recovery, `answer_nudge`. The operation service runs `hive-answer <task> --renudge <sha>`, which sends the answer nudge again (prefixed "reminder, sent once:") for the commit that already holds the answer, and appends and reports nothing. It runs only under the ID `<answer operation>.recovery`, only after an answer that ended unconfirmed, and only while the task is still blocked on that question with the same worker in a live window. If the worker has already unblocked, it is skipped. There is no second recovery.
   - **Answer recorded, nudge impossible** (no window to nudge, for instance).
   - **Answer recorded, nudge not known**, when the service settled an earlier attempt from its commit on the hub. The commit proves the answer, not the nudge, so the one recovery nudge follows.
   - **In the operator workspace but not on the hub**: the answer was committed or written locally and not pushed. Settle it there before anything else; no second answer is accepted meanwhile.
   - **Outcome unknown**, when the service cannot tell whether the answer landed; check the hub's history for the operation's `Operation:` trailer. Asking again repeats the check.

   Where the answer landed is decided by the operation service from the evidence (the hub, the operator workspace, the order's worktree), never from `hive-answer`'s printed words. The approval carries the worker it was made for, so it can never record an answer for a replacement worker.

   A recorded answer reads "Continuation not yet observed" until the worker emits `task.unblocked` naming the question (`{"question_seq": N}`, which the answer nudge asks for). The notifier then posts the continuation in the thread. An unblock that names no question, another question, or comes from another worker is not credited.

**What it does not do.** It never approves on its own, never answers a question the approver has not seen in full, never edits an order, and never wakes a seat: its posts mention nobody, and the gateway's per-channel `users` lists do not include it. A refused request is visible in the thread to the approver; the seat learns of it only if the approver tells it.

**Restart and failures.** Each approved operation is held in `<receipts_dir>/executor-pending/` while the operation service runs it, and is sent again under the same ID on start if the executor stopped meanwhile; the operation service replays or reconciles it. If the operation service does not answer, the executor says so in the thread and holds nothing: clicking Approve again repeats the same operation. A request or click that Slack delivered but the executor had not yet handled when it stopped is not replayed: the seat posts the request again, or the approver clicks again. A seat post that Slack delivers as a `bot_message` with no user is refused with that reason, never ignored.

**Setup.**

- **The Slack app:** create it from `deploy/executor/slack-app-manifest.json`. Socket Mode on, with an app-level token (`connections:write`). Bot scopes `chat:write`, `channels:history` and `groups:history`. Event subscriptions `message.channels` and `message.groups`. Interactivity on (Socket Mode needs no request URL). Install it to the workspace and invite its bot to each mapped council channel.
- **Tokens:** `~/.config/omegahive/secrets/executor.env`, mode 0600, holding `SLACK_EXECUTOR_BOT_TOKEN` (xoxb-) and `SLACK_EXECUTOR_APP_TOKEN` (xapp-). Never in the policy, argv, Slack or a report.
- **Policy:** `authority.slack.user` (the approver's Slack user ID), optionally `authority.slack.team`, the `council` map (§2.4), `council_clone` (default `~/workspaces/hive-council`), optionally `council_link_base`, and `notifier_state`, the notifier's state file on the host. The default is the rootless-podman volume path `~/.local/share/containers/storage/volumes/omegahive_omegahive-notifier/_data/cursor.json`.
- **Unit:** copy `deploy/systemd/omegahive-executor.service` to `~/.config/systemd/user/`, then `systemctl --user daemon-reload && systemctl --user enable --now omegahive-executor`. Missing configuration stops it at start with the names of what is missing.

**Rollback:** `systemctl --user disable --now omegahive-executor`. Nothing else depends on it; answers go back to `hive-answer` and the web. Proposal files and receipts may stay; they are evidence, not state. Removing the app from a channel stops it there.

## 3. The launch / answer / close / abandon loop

The README's worked example spells out the raw emits per hat. Day to day the operator drives four shell wrappers in `scripts/` — one command per judgment (launch, answer, close, abandon), which is the whole point of the loop the hive is built around. They are thin front-ends over `emit` / `board-view` / `report`; the same trust model applies (loopback tool, authority not identity). Put `scripts/` on `PATH` (or symlink the four commands into `~/bin`). They need `git`, `jq` and `tmux` on the host, plus whatever CLI coding agent the worker pane runs.

| Command | The one judgment | What it does |
|---|---|---|
| `hive-launch <order-file> [--route <name>] [--worker <id>] [--anyway]` | *the order is ready* | **infers the project** from the order path (`projects/<name>/orders/...`) and sources its `project.conf` for the run id + code repo, pins the order (refuses dirty/unpushed), **resolves one route from this host's deployment catalog**, seeds `task.created` + `worker.registered` + `task.assigned` on that run, provisions the worker **one task root** (`~/work/<worker>/` holding `hive/`, `<project>/` already on branch `worker/<task>`, and `run/`), issues it an **emit** and a **sync/publish** command inside that root, and opens a tmux pane named after the task running the worker's **first turn**, which starts the harness, retains and renders its structured output, and records how the turn ended. **Configuration is authorization** (runner-trust doctrine, 2026-08-20): a catalog route with `enabled: true` may carry a worker, `--route` overrides the catalog's `defaults.worker` for one launch and writes nothing, and there is no per-order approval file, boundary descriptor, digest, probe or promotion state. A launch refuses only what is cheap and deterministic before model work — malformed configuration, an absent or ambiguous default or route, an unknown adapter name, a missing executable. `--check` is the no-model preflight: it resolves everything and stops. **Adopt:** if the task already exists on the board as `ready` and unowned (e.g. a backlog task seeded by a raw `task.created`), it skips `task.created` and emits only `worker.registered` + `task.assigned` — the task keeps its **original acceptance pin**, which may be stale against the order at HEAD (fine: the worker reads the order at HEAD per the workspace protocol). Any other existing state is refused: `assigned`/`blocked`/`in_progress` → recover via `task.reassigned`; `in_review`/`done` → already awaiting close / closed, not launchable. **Review WIP throttle (global):** refuses to launch once `HIVE_WIP_REVIEW_MAX` (default 3) tasks sit `in_review` **summed across every project with a conf** — the limit is the operator's review bandwidth, not any one project's — listing the tasks awaiting review; `blocked` tasks are answer debt, not review debt, so they never count; `--anyway` overrides for the deliberate exception |
| `hive-answer <task> <text…>` | *here is the answer* | resolves the task across **every** `projects/*/orders` (refusing a cross-project ambiguity, listing the candidates), appends `- <date> — <text>` to the order's `## Answers` section (append-only; body untouched), commits + pushes to the hub, then **resumes the worker** in a new turn of its own native session, respawning or recreating the task's tmux window. `--renudge <sha>` sends the answer nudge once more for an answer already recorded in that commit, appending and reporting nothing (the operation service's `answer_nudge`, §2.5). `--resume-only <reason>` is the recovery mode: same wake, no answer appended and no `task.unblocked` asked for, for a turn that ended `budget`, harness-failed or `unclassified`. SSH-friendly, so an answer costs one line from a phone: `ssh <host> 'hive-answer port-sha "use event time"'` |
| `hive-close <task> [--reason <text>] [--no-score]` | *the result holds* | resolves the task across every project (same ambiguity refusal) and acts on **its** run, verifies the board is `in_review` (refuses otherwise), reads the newest `task.result_posted`'s first ref off the spine, and emits `review.passed` + `status_override(done)`, then runs `hive-score` so calibration is a by-product of closing rather than a separate errand. The ordering is absolute and the coupling one-way: the close emits first, and a scoring failure afterwards is loud but never fatal — it can neither block a close nor make a completed one look failed. `--no-score` skips it. Never merges — merging is a separate act in the GitHub app |
| `hive-abandon <task> --reason <text>` | *stop this exact task* | resolves the task to its project and run, requires an existing non-terminal, non-pruned task plus a non-empty reason, and emits the human-only `task.status_override(cancelled)`. It clears ownership while preserving attempt, result, review, and escalation evidence. It refuses while the task's worker window is still open (stop the worker first; the refusal prints the `tmux kill-window` command), and, like `hive-close`, it fast-forwards the operator workspace before emitting, then harvests what the task consumed (skipped, and said so, when no worker was ever assigned) and refreshes the project's metrics. It reports affected dependents but never cascades, reassigns, or marks worker failure; those dependents remain waiting for a separate human decision. |

The **worker's two commands** live inside its task root, at `~/work/<worker>/run/`, so a
runner that scopes the worker to that root can actually execute them. `run/emit` is its
whole write path: `--run-id`/`--role worker`/`--actor <id>` are baked in, so a worker
cannot emit as anyone else. It is shaped as a proto-credential — one file per identity,
issued at launch, revocable by deletion — so swapping the assertion for a real per-seat key
later changes nothing worker-facing. `run/hive` is its `sync workspace` /
`publish workspace` / `publish code` command, which takes no paths, branches,
destinations or credentials: those come from the launch.

**Both commands run in the worker's own process.** There is one transport and it is
direct: the emit wrapper calls the governed CLI, `sync workspace` is ordinary git, and
publication uses the runner's own git and forge commands. A configured runner that cannot
reach one of them is a deployment fact the operator owns — the command fails loudly, the
worker blocks and says which capability was missing, and nothing crosses the boundary on
its behalf. Hive used to keep a privileged resident process bridging exactly that gap;
it ended up owning a request queue, a receipt protocol, a publication path, the process
lifecycle and the terminal record all at once, and its absence made a launched pane vanish
(2026-08-21). It is retired.

`run/turns/<n>/` holds one directory per **turn** — the resolved plan, the retained
structured stream, the classification and the summary. It lives inside the worker's own
root and is described for what it is: recovery and provenance evidence, not a claimed
boundary. What stops a worker from authoring its own execution facts is the gateway's role
policy, which refuses `execution.*` from the worker role and every `task.*` event from the
instrument role, and holds wherever a wrapper sits. See
[docs/omegahive_worker_harness.md](omegahive_worker_harness.md) for the turn contract, the
catalog and the execution facts.

The wrappers read board state through **`board-view <run> --json`** — a JSON array (one object per task: `task`/`status`/`pruned`/`owner`/`depends_on`/`review`), the machine projection of the same folded board the table renders. They parse this, never the rendered table: a task id wider than the table's column folds across lines, which no `awk`/`grep` survives (a wrapped id once failed a close with "not on the board" while the board plainly showed it `in_review`). An empty board prints `[]` and exits 0. This projection is always the run's **full history** — the active-view filter is a display cut and never reaches it, so a task the operator can no longer see on the table is still found by id here.

## 4. `project.conf`: project identity vs. deployment facts

The hive runs many projects — one **run per project** (run id = project name). Which run a launch/answer/close acts on is a **committed per-project fact**, not a per-shell env var, because a misconfigured run id is the tooling's most recurrent bug class. That fact lives in `projects/<name>/project.conf` in the workspace, a plain shell-sourceable file the operator tooling reads:

```sh
# projects/<name>/project.conf — committed, deployment-independent.
RUN_ID=<name>                                   # the project's run (= project name by convention)
CODE_REPO=git@github.com:<owner>/<repo>.git     # origin the worker's code clone is re-pointed to
```

**The fact boundary.** `project.conf` carries only facts true on *any* host (run id, repo URL). Host-specific facts stay in the **deployment layer** (`scripts/hive-common.sh`): `OMEGA_DIR`, `CANON_ROOT`, `WS_HUB`, `OPS_WS`, `WORK_ROOT`, `HIVE_ROUTE_CATALOG`, `HIVE_TMUX_SESSION`, `HIVE_WIP_REVIEW_MAX`, and the active-view knobs `OMEGAHIVE_ACTIVE_WINDOW_DAYS` / `OMEGAHIVE_PORTFOLIO_EXCLUDE` (display cuts only — the JSON read path the wrappers parse is unaffected). The one *per-project* deployment fact — `CANON_CODE`, the project's canonical code checkout on this host — is derived as `CANON_ROOT/<repo>`, where `<repo>` is the basename of the conf's `CODE_REPO` with any `.git` stripped (override `CANON_CODE` to pin an off-layout checkout). It is the **repo**, not the project directory, because a checkout on disk is whatever `git clone` named it: a project directory `pln-benchmarks` whose repo is `plnbench` is ordinary, and deriving from the directory name refused such a launch outright. This split is the first brick of host-independence: the committed workspace stays portable while host paths live host-side.

`OMEGA_DIR` must point at an omegahive checkout on this host, because `hive-launch` and the issued emit wrappers `cd` there to reach compose. A wrong value used to surface as a bare `cd:` error followed by "rejected, or the stack is down?"; it now refuses by name, showing the offending value and the export that fixes it.

**Precedence** (highest first): an **env override** → `project.conf` → the deployment-layer default. `HIVE_RUN_ID` is the run escape hatch — when set it wins over a conf's `RUN_ID` (single-run ops; the drill points it at a scratch run). Adding a project is one file: create `projects/<name>/project.conf`, ensure its checkout exists at `CANON_ROOT/<repo of CODE_REPO>`, and `hive-launch projects/<name>/orders/<first>.md`.

`scripts/hive-tooling-drill.sh` exercises the full lifecycle and every refusal path (including a second project's end-to-end lifecycle, a third whose directory name differs from its repo, cross-project ambiguity refusal, the global review-WIP throttle summed across projects, a wrapping long id, a heading-less order, an unsafe session name, the close→score→commit coupling and an injected scoring failure, route resolution from a sandbox catalog — default, `--route` override, unknown, disabled and missing-executable refusals — and the `HIVE_RUN_ID` override) against a throwaway sandbox and scratch run ids — run it after changing any of these scripts; never point a drill run id at a durable run.

## 5. Instruments: metrics and prediction scoring

Two more `scripts/` commands, read-only over the spine. They exist because "the hive gets better over time" is a claim that needs instruments rather than anecdotes: the spine already holds every task's full history, and until something extracts it, nothing consumes it.

| Command | What it produces |
|---|---|
| `hive-metrics <project> [--run <id>] [--upto <seq>] [--no-commit]` | `projects/<project>/metrics/tasks.{md,csv}` — one row per **closed** task: create→launch, launch→accept, accept→first result (the production span, worker clock — a later revision never moves it) and accept→last result (the full cycle including any revision rework, mixed clock, never worker-performance signal), answer wait, result→review, review→close, plus question / rejection / reassignment counts, and position statistics over the set. `task.result_posted` is the current revision of a task's result (decisions.md 2026-08-01) — re-fired with a corrected ref on a review revision — which is why there are two spans, not one |
| `hive-score <task> [--project <name>] [--review <verdict>] [--note <text>] [--again] [--effort-uninterpretable <scope-amendment\|host-incident>] [--no-commit]` | **one row per task** (replaced in place with `--again`) in `projects/<project>/metrics/calibration.md` — the order's `## Predictions` quoted verbatim beside the spine's outcome, with a verdict. Effort is scored against `hive-metrics`' accept→first-result span, never the full cycle; `--effort-uninterpretable <scope-amendment\|host-incident>` (requires `--note`) is the one narrow, explicit override for that verdict alone |

**Clock ownership is the whole design.** A task's elapsed time is split between two owners whose numbers mean opposite things, and averaging them produces a figure that means nothing. How long an order waited to be launched, a question waited for an answer, a result waited for review — that is **operator clock**: portfolio reality for the automation lane, and *never* worker-performance signal. The session's own span is **worker clock**. Spans with two owners are labeled *mixed*. `tasks.md` reports the three in separate tables and every summary row carries its label.

**Project identity comes from `project.conf`, like every other command.** `hive-metrics <project>` resolves the run through `load_project_conf`, so the run is the project's committed `RUN_ID` — never the project name by convention. `hive-score <task>` goes one step further: it resolves the order first (searching every project, refusing cross-project ambiguity) and takes the project from the order's own path, exactly as `hive-launch` does; `--project` is needed only for a task with no order file. `--run` on either maps onto `HIVE_RUN_ID`, so precedence stays the tooling's single rule: env → conf → default. A project with no committed conf is refused rather than guessed at — a project whose identity is not committed has nothing well-defined to measure.

**They measure; they do not judge.** No trends, no plots, no comparison against a previous artifact — reading trends belongs to whoever owns improvement in your workspace's protocol, and a tool that pre-chewed the verdict would take that judgment away from the seat that owns it.

**Regeneration is deterministic.** No clock reading, no hostname, no "generated at" — the same spine prefix always renders the same bytes. `tasks.md` records the head seq it was built from, and `hive-metrics <project> --upto <that seq>` reproduces it byte for byte from a later, longer spine. That is what makes a historical regeneration exact rather than approximate, and it is how one retrospective compares against the last.

**Durations come from `logical_ts`**, which under server time is epoch seconds assigned DB-side under the emit's advisory lock (`events/log.py` §6) — monotonic per run and immune to client clock skew. Events landing in the same wall second are pushed forward one second each, so a burst can inflate a span by up to that many seconds; sub-minute figures should be read as "about a minute", never as precision. `tasks.md` carries this and the rest of the caveats in its own Method section, so the artifact travels with them.

`hive-score` records the *absence* of a prediction as loudly as a wrong one: no `## Predictions` section is an entry marked **unpredicted**, a section missing fields is **partial**. The gap is itself the metric — predictions are honest guesses, never commitments, and calibration is the product rather than any single verdict. Review outcome is never inferred: the spine records `review.failed`, not whether a PR needed another round of comments, so that verdict stays `unscored` until a human passes `--review`.

Neither tool emits. Both **commit and push** what they regenerate, scoped by pathspec to `projects/<project>/metrics/`: whoever reads the instruments reads committed files, so an artifact left in a working tree is invisible to its only reader, and stopping at "written" hands the operator back the clerical steps the loop exists to collapse. Deterministic regeneration means an unchanged spine prefix simply has nothing to commit — a success, not a failure. `--no-commit` opts out on either; a `hive-metrics --upto` rebuild never commits, since a historical artifact is an inspection and committing one would rewind the record.

Both accept `HIVE_SPINE_JSON=<dump>` in place of the live read, which is how `scripts/hive-metrics-drill.sh` drives them: a frozen fixture covering a clean cycle, a messy one (question, block/unblock, a coalesced rejection burst, reassignment), a task retired without ever being worked, one closed by `task.failed`, one closed-reopened-reclosed, one still in flight, and a report filed against a task id that never existed. Its scratch project deliberately carries a `RUN_ID` that differs from the project name, so a tool that guessed the run would find nothing. The drill needs neither the stack nor the database and issues no events at all — run it after changing either script.

## 6. Verifying the whole path on a new host

`scripts/hive-bringup-drill.sh` walks the documented bring-up path from a clean clone; its invocations are in [the README's Tests section](../README.md#tests). Two things about it are operator-facing rather than outsider-facing. Its phases run A–J, of which **E is the workspace bootstrap above** — so the drill covers §1 of this document as well as the README's quickstart. And **phase K, the operator loop, is printed rather than run**, because `scripts/hive-tooling-drill.sh` is not project-isolated: run that one deliberately, never pointed at a durable run.

## Revision record

- 2026-08-01 — v1. Created by the README restructure. The notifier (§2), the launch / answer / close loop (§3), `project.conf` (§4), and the metrics/scoring instruments (§5) moved here from `README.md`, which now carries a pointer; that prose is unchanged apart from three deliberate edits — host-specific examples made placeholder-shaped (`ssh <host>`), deployment-#0 arrangements labeled as such, and references to workspace-side protocol files restated as "your workspace's protocol", because this repo ships the bootstrap, not the doctrine. Six passages are **new**, each describing behaviour that already shipped but was documented nowhere: §1's which-surface-needs-the-workspace table and the four `export` lines; the host tooling the loop needs (`git`, `jq`, `tmux`); the compose command baked into an issued emit wrapper; the `compose config` token-leak caution; the `OMEGA_DIR` refusal; and §6.
- 2026-10-06 — §2: Slack as the default transport, one thread per task, Telegram selectable; `question.asked` and cancellations page.
- 2026-12-09 — §2.4 added: council routing from the deployment policy's `council` map. §2.5 added: the Slack approval executor and the one recovery nudge (`hive-answer --renudge`).
