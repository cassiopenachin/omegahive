#!/usr/bin/env bash
# hive-common.sh — shared plumbing for the operator tooling (hive-launch /
# hive-answer / hive-close) and the read-only instruments (hive-metrics /
# hive-score). Sourced, never executed directly.
#
# Two config layers, kept deliberately apart (the project-vs-deployment fact
# boundary, decisions.md 2026-07-21):
#
#   * PROJECT IDENTITY is a committed per-project fact — RUN_ID and CODE_REPO in
#     projects/<name>/project.conf, sourced by load_project_conf. Run identity
#     can therefore never drift with a stray per-shell env var; it lives in a
#     file the worker clones. (Our most recurrent bug class is a misconfigured
#     run id — hence identity is a committed fact, not a default.)
#   * DEPLOYMENT facts are the host paths + worker command below — env-overridable,
#     defaults are the Beastie operator layout (OPERATIONS.md Phase 1). The one
#     per-project deployment fact, CANON_CODE, is derived host-side from
#     CANON_ROOT/<repo basename of CODE_REPO> (resolve_canon_code); nothing
#     host-specific lives in the committed conf. This seam is the first brick of
#     the parked beastie-independence wave; nothing else of that wave is in scope.
#
# Precedence, everywhere: an env override wins over project.conf, which wins over
# the defaults here. HIVE_RUN_ID is the run escape hatch — when set it wins over
# a conf's RUN_ID (the drill points it at a scratch run so the durable spine is
# never touched; a single-run operator op can pin it too).

set -euo pipefail

# Every `sbx` a hive script runs, including through `timeout` or `command`, is the wrapper
# that hides the session bus, so sbx keeps its credentials in its file store and never in
# the login keyring (scripts/sbx-store.sh says why).
HIVE_SBX_BIN="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/bin"
HIVE_SBX_WRAPPER="$HIVE_SBX_BIN/sbx"
PATH="$HIVE_SBX_BIN:$PATH"

# --- the deployment policy (salvage plan D3) ------------------------------------
# One operator-owned file states what this deployment is; the parser beside this checkout
# validates it and prints the values the shell reads here, one NAME<TAB>VALUE per line.
# Each fills a variable only if the environment left it unset, so precedence stays env,
# then the policy, then the defaults below. No file, no parser call: the defaults stand,
# exactly as before the policy existed. An invalid file refuses every operator command
# and names the field, rather than letting half of the deployment fall back to defaults.
_HIVE_POLICY="${OMEGAHIVE_DEPLOYMENT:-$HOME/.config/omegahive/deployment.json}"
if [ -f "$_HIVE_POLICY" ]; then
  _hive_parser="$(dirname "${BASH_SOURCE[0]}")/../src/omegahive/deployment.py"
  _hive_policy_values=$(python3 -I "$_hive_parser" --policy "$_HIVE_POLICY" --shell) \
    || { echo "hive: the deployment policy $_HIVE_POLICY is invalid (above); nothing was run" >&2; exit 1; }
  while IFS=$'\t' read -r _hive_name _hive_value; do
    [ -n "$_hive_name" ] || continue
    [ -n "${!_hive_name:-}" ] || printf -v "$_hive_name" '%s' "$_hive_value"
  done <<<"$_hive_policy_values"
  unset _hive_parser _hive_policy_values _hive_name _hive_value
fi

# --- deployment layer (env-overridable host facts; NOT project identity) -------
: "${OMEGA_DIR:=$HOME/src/SNET/omegahive}"       # canonical STACK dir: compose + emits + deploys run here (ONE shared spine for every run)
: "${CANON_ROOT:=$HOME/src/SNET}"                  # host root of canonical code checkouts (CANON_ROOT/<repo>); resolve_canon_code derives CANON_CODE from it
: "${WS_HUB:=$HOME/repos/hive-workspace.git}"      # local workspace hub (clone source, push target)
: "${OPS_WS:=$HOME/workspaces/hive}"               # operator's workspace clone: order files, project confs, answers
: "${WORK_ROOT:=$HOME/work}"                       # per-worker working trees live under here
# A worker's emit wrapper now lives INSIDE its own task root ($WORK_ROOT/<worker>/run),
# because a runner that scopes the worker to that root cannot execute a file outside it.
# WRAPPER_DIR is kept only so an old deployment's export does not break a sourced script.
: "${WRAPPER_DIR:=$HOME/work/hive-wrappers}"       # legacy; no current script writes here
: "${HIVE_TMUX_SESSION:=hive}"                     # tmux session that holds the worker panes
# There is deliberately no HIVE_WORKER_CMD here any more. The command a worker runs is
# a ROUTE fact — the catalog's `runner` block names the executable, its static arguments
# and the environment variable names it needs — and a deployment string beside the
# catalog was a second, weaker way to say the same thing that recorded no model, vendor,
# billing market or credential pool. Every launch goes through the route resolver.
: "${HIVE_WIP_REVIEW_MAX:=3}"                       # hive-launch refuses at this many live in_review tasks (review debt, excluding abandoned/pruned work, summed across all projects); --anyway overrides

# --- worker execution routing -------------------------------------------------------
# The route catalog is a DEPLOYMENT fact and lives outside every project: it names what
# this host can run, how it runs it, which credential pools exist, and what list prices
# applied when it was captured. It is never committed to a project, and nothing here
# reads its contents — hive-launch pipes its exact bytes to the CLI, which digests and
# validates them. `schemas/route-catalog.example.json` is the redacted shape; the live
# file is the operator's, at this path.
#
# Its presence IS the authorization (runner-trust doctrine, 2026-08-20). There is no
# per-order binding file, no descriptor digest to paste and no promotion state; a route
# with `enabled: true` may carry a worker, and deleting or disabling it is revocation.
# The catalog must therefore live OUTSIDE every worker-writable task root, which the
# default below satisfies and any override must preserve.
: "${HIVE_ROUTE_CATALOG:=$HOME/.config/omegahive/routes.json}"

# There is deliberately no HIVE_EXEC_ROOT here any more, and no request-queue timeout.
# Both belonged to the retired mediator: the first named a trusted state directory OUTSIDE
# every worker root, the second bounded how long a worker waited for a receipt from a
# process that no longer exists. A turn's run-local state now lives under the worker's
# own task root, and it is described honestly for what it is — recovery and provenance
# evidence, not a claimed hostile-process boundary. What actually stops a worker from
# authoring its own execution facts is the gateway's role policy, which is enforced on
# the far side of the CLI and does not care where a wrapper sits.

# RUN / RUN_ID / CODE_REPO / PROJECT / CANON_CODE are resolved per operation by
# load_project_conf (from the order's project) — never hardcoded here, because a
# hardcoded run id is exactly the misconfiguration this whole layer removes. RUN
# stays empty until a project is loaded.
RUN=""
# Used by the sourcing scripts (hive-launch/hive-close), not within this file.
# shellcheck disable=SC2034
OPERATOR_ACTOR="operator"

die() { echo "hive: $*" >&2; exit 1; }

# Who decided, and who executed (salvage plan D4). The operation service runs these
# scripts for a human who decided on the web; it names that human in HIVE_ACTOR, itself
# in HIVE_EXECUTED_BY and the operation in HIVE_DECISION_REF. Only the actor ID changes:
# every emit keeps its role. Unset or empty, the scripts emit exactly what they always did.
if [ -n "${HIVE_ACTOR:-}" ]; then
  [[ "$HIVE_ACTOR" =~ ^[A-Za-z0-9._@-]+$ ]] \
    || die "unsafe HIVE_ACTOR '$HIVE_ACTOR' (allowed: A-Za-z0-9._@-)"
  OPERATOR_ACTOR="$HIVE_ACTOR"
fi

# A human-originated payload, plus `executed_by` and `decision_ref` when they are set.
# With neither set it is printed back byte for byte, so the CLI's payloads never change.
decided() {  # decided <payload-json>  -> prints the payload
  if [ -z "${HIVE_EXECUTED_BY:-}" ] && [ -z "${HIVE_DECISION_REF:-}" ]; then
    printf '%s\n' "$1"
    return 0
  fi
  jq -c --arg e "${HIVE_EXECUTED_BY:-}" --arg d "${HIVE_DECISION_REF:-}" \
    '. + (if $e == "" then {} else {executed_by: $e} end)
       + (if $d == "" then {} else {decision_ref: $d} end)' <<<"$1"
}

# The one failure HIVE_CLI_CMD reliably causes, named rather than left to a traceback.
#
# The seam runs the CLI on the HOST instead of in the container. That is what an operator
# wants in the window between deploying a branch and rebuilding the image — and it is
# wrong everywhere else, because the stack's `.env` names the database by its COMPOSE
# SERVICE hostname (`postgres:5432`). Inside the container that resolves; on the host it
# does not, and the CLI dies with `failed to resolve host 'postgres'` sixty lines into a
# traceback that never mentions the variable that caused it.
#
# It is a hint and not a refusal, because the seam is legitimate wherever the DSN does
# resolve — a checkout with no `.env`, or a shell that exports a host-reachable
# OMEGAHIVE_DATABASE_URL (which is how the test suites use it).
cli_cmd_hint() {  # cli_cmd_hint <combined-output>   -> prints to stderr, or nothing
  [ -n "${HIVE_CLI_CMD:-}" ] || return 0
  case "$1" in
    *"could not translate host name"*|*"failed to resolve host"*|*"Name or service not known"*|*"Connection refused"*) ;;
    *) return 0 ;;
  esac
  {
    echo
    echo "hive: FIRST SUSPECT — HIVE_CLI_CMD is set:"
    echo "        HIVE_CLI_CMD='$HIVE_CLI_CMD'"
    echo "  That runs the CLI on THIS HOST rather than in the container, and the stack's"
    echo "  .env names the database by its compose service hostname, which only resolves"
    echo "  INSIDE the container. The error above is that mismatch, not a broken stack."
    echo "  The seam exists for one window: after deploying a branch, before rebuilding"
    echo "  the image. Once the image is rebuilt, UNSET it — do not correct it."
    echo "        unset HIVE_CLI_CMD      # and remove it from your shell profile"
  } >&2
}

# --- portable digest / encoding helpers ----------------------------------------------
# `sha256sum` is GNU coreutils; macOS and the BSDs ship `shasum -a 256` and nothing
# else. The repo already carries one drill that aborts before its first check on a BSD
# host for exactly this reason (hive-metrics-drill.sh), so new callers go through here.
# Both forms print `<hex>  <name>`; the cut takes the hex.
sha256_hex() {  # sha256_hex  (reads stdin, prints the hex digest)
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 | cut -d' ' -f1
  else
    die "no sha256 tool found (looked for sha256sum, shasum)"
  fi
}

# base64 of a file, on ONE line. GNU base64 wraps at 76 columns by default and BSD does
# not; `-w0` is GNU-only and `tr -d '\n'` is portable, so the newlines are stripped
# after the fact rather than suppressed with a flag only one platform has.
b64() {  # b64 <file>
  [ -f "$1" ] || die "cannot encode a file that does not exist: $1"
  base64 < "$1" | tr -d '\n'
}

# base64 decode, portable. GNU coreutils spells it `-d`, BSD/macOS spells it `-D` and
# rejects `-d`. Callers that decode must go through here or they break on the same hosts
# `env -C` broke on (drill audit C5, 2026-08-13).
unb64() {  # unb64  (reads base64 on stdin, writes bytes on stdout)
  # Probed by TRYING it, never by parsing --help. Two reasons, both already recorded in
  # this repository. `--help | grep -q` is the SIGPIPE-under-pipefail shape the
  # 2026-08-13 drill audit classified as a defect class — `grep -q` exits at the first
  # match, the writer takes EPIPE, and the guard then fails precisely when the pattern
  # DOES match, which here would silently select the BSD flag on a GNU host. And probing
  # by behaviour rather than by presence is what `resolve_compose` below learned the hard
  # way, after a presence check came back green over a dead runtime.
  if printf 'aGk=' | base64 -d >/dev/null 2>&1; then base64 -d; else base64 -D; fi
}

# --- host answers a pure resolver cannot give ----------------------------------------
#
# The resolver is a pure function of bytes: it cannot stat a path or look on PATH, which
# is what makes `--check` genuinely free of side effects. The one thing only the host can
# answer is whether the executable a route names is actually installed, so it is answered
# here and passed in. Both the preflight and the real launch call the SAME helper, because
# a gate that can disagree with what it gates is a defect this tooling has already paid
# for once (retro 2026-07-29 D1).

# {"<executable>": true|false} for every executable named by any route in the catalog.
present_executables_json() {  # present_executables_json <catalog-path>
  local out exe
  out='{}'
  while IFS= read -r exe; do
    [ -n "$exe" ] || continue
    if command -v "$exe" >/dev/null 2>&1; then
      out=$(printf '%s' "$out" | jq --arg k "$exe" '. + {($k): true}')
    else
      out=$(printf '%s' "$out" | jq --arg k "$exe" '. + {($k): false}')
    fi
  done < <(jq -r '.routes[]?.runner.executable // empty' "$1" 2>/dev/null | sort -u)
  printf '%s' "$out"
}

# Refuse a launch whose named executable is not installed. A missing command is a cheap
# deterministic failure, which is exactly the class the doctrine says launch still
# refuses — and finding out from a preflight beats finding out from a dead pane.
require_executable() {  # require_executable <executable> <route-name>
  # Looked up without the hive's own bin: its sbx wrapper is not an installed sbx.
  PATH="${PATH//"$HIVE_SBX_BIN:"/}" command -v "$1" >/dev/null 2>&1 \
    || die "route '$2' names the executable '$1', which is not on PATH.
  Catalog presence authorizes a runner; it cannot install one. Fix the route's
  runner.executable in $HIVE_ROUTE_CATALOG, or install the harness."
}

# --- issuing the worker's run-local interface ----------------------------------------
#
# This writes the shell that a live worker actually runs, so it lives here rather than
# inline in `hive-launch`: the tooling drill issues the very same files, and a second
# copy in a test fixture would drift from the shipped one the first time either changed.
# Everything it needs is a parameter. Nothing is read back out of the worker's root.
#
# Since the `worker-turns` cutover there is ONE transport and it is direct. The worker
# emits through the governed CLI, syncs with ordinary git, and publishes with the
# runner's own git and forge commands. A runner that cannot do those is a runner the
# operator must change: Hive no longer keeps a privileged resident process bridging the
# gap, because that process ended up owning a request queue, a receipt protocol, a
# publication path, the process lifecycle and the terminal record all at once, and its
# absence made a launched pane vanish (2026-08-21, prune-projection-v2).

# --- the review contract's shared parts ------------------------------------------------
#
# A contract is a header naming what is reviewed, the three sections a reviewer is measured
# against, and how to decide a verdict. The last two are the same whoever writes a contract
# -- a task launch from its pinned order, or hive-review-session from a plan step -- so they
# live here once. A second copy of this text would drift within a week.

# Only the three sections a reviewer is measured against. The rest of an order is context
# for the worker -- refs, predictions, prose -- and handing it over invites a review of the
# order instead of the work. Headings match exactly: a prefix match let `## Scope creep`
# into a contract as though it were part of the bar.
review_contract_sections() {  # review_contract_sections <<<"$markdown"  -> Scope, Stop-lines, DoD
  awk '
    /^## (Scope|Stop-lines|Definition of done)[[:space:]]*$/ { keep = 1; print; next }
    /^## / { keep = 0 }
    keep { print }
  '
}

review_contract_body() {  # review_contract_body  -> how to decide the verdict, and dispositions
  cat <<'CONTRACTBODY'

## How to decide the verdict

Answer these two questions, in this order, and say which one you are answering.

**1. Is the Definition of done met?** Take each item above and say met or not met, with the
evidence you checked. The order defines done. A reviewer with no stated bar invents one, and
the one it invents is "unassailable" — across 44 saved reviews on this deployment, not one
returned PASS. An item tagged *(after merge)* exists only once the operator has merged and
deployed: it is the operator's, not yours — list it as "after merge, not judged" and leave it
out of the verdict.

**2. Is anything shipped incorrect?** Blocking findings only. A finding is blocking when, and
only when, one of these holds:

  - a result the work states would be wrong;
  - a published or postable artifact asserts something false;
  - a test claimed to guard a behaviour cannot fail when that behaviour breaks.

Everything else that is correct but not blocking is a **note**. Notes are worth writing and
do not hold up the work.

Then give exactly one verdict line, as the first non-empty line of your response:

    VERDICT: PASS      every Definition-of-done item met, no blocking finding (notes are fine)
    VERDICT: REWORK    a Definition-of-done item is not met, or a blocking finding stands

Work outside Scope, or across a Stop-line, goes under a heading **OUT OF SCOPE**. Name it;
do not require it to be removed, and do not require it to be perfected. Whether to cut or
keep it is the operator's decision, and yours only to surface.

## Findings are numbered, and a closed finding stays closed

Number every finding by its class: B1, B2... blocking; N1, N2... notes; O1, O2... out of
scope. A finding you raise again keeps its number.

From round 2 you are handed the previous round and the worker's dispositions, one line per
finding: `fixed` (with the commit), `listed` (kept in the report, not fixed), or `escalated`
(put to the operator as a question). A finding dispositioned `listed` or `escalated` is closed
for this task. Re-raising it without a new argument that answers the disposition is a defect
in your review, not in the code. An escalated finding does not count toward your verdict:
the operator's answer decides it, and if the answer is to fix it, check the fix. A blocking
finding may only be `fixed` or `escalated`; one dispositioned `listed` is itself a blocking
finding, and you say so.
CONTRACTBODY
}

# The kickoff paragraph that says where the worker's commands run.
#   kickoff_where_text <clone|task-root> <ws-dir-name> <bridge> <emit>
# The issued commands are relative to a clone root (see WORKER_EMIT in hive-launch). Most
# harnesses start every command in the workspace clone, and for those the commands must
# also stand alone: Codex's exec policy exempts a wrapper only when it is the whole
# command, and a chained publication runs sandboxed and is refused by the hub.
# Antigravity under sbx starts each command in the task root and keeps no `cd` between
# commands (measured 2026-12-08: a bare `../run/emit` exited 127), so its worker enters the
# workspace clone in the same command, as the 2026-12-02 Neon worker did unprompted.
kickoff_where_text() {
  local start="$1" ws="$2" bridge="$3" emit="$4"
  case "$start" in
    clone) cat <<WHERE ;;
Every command below is written relative to a clone root, and both clones sit beside the
interface directory, so all of them resolve from the workspace clone and from the code
clone alike. Your turn starts in the workspace clone; run them from a clone root.
Run $bridge and $emit each as a command on its own, never chained with others:
a sandboxed harness exempts them only then, and otherwise the hub refuses your publication.
WHERE
    task-root) cat <<WHERE ;;
Every command below is written relative to the workspace clone ($ws), which sits beside
the interface directory. Your harness starts each command in the task root and does not
keep a cd from one command to the next, so each command below enters the workspace clone
first, in the same command line. Run them exactly as written.
WHERE
    *) echo "kickoff_where_text: unknown start '$start'" >&2; return 1 ;;
  esac
}

# The kickoff with its @@WHERE@@ marker replaced, and, for a task-root start, every issued
# command (`<dir>/emit`, `<dir>/hive`, `<dir>/review`, wherever it appears) prefixed with
# `cd <ws-dir> && `, so the First: line and every later mention can be run as written.
#   kickoff_with_start <kickoff> <clone|task-root> <ws-dir-name> <bridge> <emit>
# Replacements are quoted: bash 5.2+ reads an unquoted `&` in one as the matched text.
kickoff_with_start() {
  local k="$1" start="$2" ws="$3" bridge="$4" emit="$5" where prefix
  where=$(kickoff_where_text "$start" "$ws" "$bridge" "$emit") || return 1
  if [ "$start" = task-root ]; then
    prefix="$(dirname "$emit")/"
    k="${k//"$prefix"/"cd $ws && $prefix"}"
  fi
  printf '%s' "${k/@@WHERE@@/"$where"}"
}

# Succeeds when the sandbox has the agent it was created for. sbx installs a kit's agent
# during `sbx create`, and a failed install does not fail the create (2026-12-08: the
# launch reported done and the window died on `agy: not found`).
sbx_agent_present() {  # sbx_agent_present <sandbox> <agent>
  sbx exec "$1" bash -lc "command -v $2" >/dev/null 2>&1
}

# Writes the script the emit wrapper runs to reopen a sandbox's spine tunnel.
#   write_spine_tunnel <path> <tunnel-command> [<local-port>]
# The forwarder is a process in the VM, so a VM that stopped and started again has none.
# The script does nothing outside a sandbox (the run directory is visible to the host too,
# and a host must never get a forwarder), and nothing while a forwarder for the port is
# running. That test reads the process list, not the port: a connection to the port would
# open one to Postgres too, and Postgres logs each one that sends no startup packet.
# setsid detaches the forwarder from the caller's session, so a harness that ends a
# command's process group when the command returns does not take the tunnel with it.
write_spine_tunnel() {
  local path="$1" cmd="$2" port="${3:-5432}"
  cat > "$path" <<TUNNEL
#!/usr/bin/env bash
# Reopens this task's spine tunnel after a VM restart. Written by hive-launch.
[ -e "\${HIVE_SANDBOX_MARKER:-/usr/local/lib/sandbox/start-agent}" ] || exit 0
pgrep -f "socat TCP-LISTEN:$port" >/dev/null 2>&1 && exit 0
answers() { (exec 3<>/dev/tcp/127.0.0.1/$port) 2>/dev/null; }
if command -v setsid >/dev/null 2>&1; then
  setsid bash -c $(printf '%q' "$cmd") </dev/null >/dev/null 2>&1
else
  bash -c $(printf '%q' "$cmd") </dev/null >/dev/null 2>&1
fi
for _ in 1 2 3 4 5 6 7 8 9 10; do answers && exit 0; sleep 0.5; done
exit 0
TUNNEL
  chmod 755 "$path"
}

issue_worker_interface() {
  # issue_worker_interface <run-dir> <ws-root> <code-root> <code-branch> <run> <worker>
  #                        [<reviewer>]
  local RUN_DIR="$1" WS_ROOT="$2" CODE_ROOT="$3" CODE_BRANCH="$4"
  local RUN="$5" WORKER="$6" REVIEWER="${7:-}" ROUTE_ENV_NAMES="${8:-}"
  local ORDER_REF="${9:-}" ORDER_SHA="${10:-}"
  local WRAPPER="$RUN_DIR/emit" BRIDGE="$RUN_DIR/hive"
  local INSTRUMENT="$RUN_DIR/emit-instrument" REVIEW="$RUN_DIR/review"
  resolve_compose

  # Everything the worker and the turn runner need, inside the ONE writable root, so a
  # runner that scopes the worker to that root can still execute all of it.
  #
  # These files are worker-writable, and that is honestly stated rather than defended:
  # the run directory is RECOVERY AND PROVENANCE EVIDENCE, not a claimed hostile-process
  # boundary. What keeps a worker from authoring its own execution facts is the gateway's
  # role policy — the instrument wrapper carries `--role instrument`, which the policy
  # authorizes for `execution.*` and for no `task.*` event at all — and that holds
  # wherever the wrapper sits.
  mkdir -p "$RUN_DIR/turns"
  # Where a review lands. It is inside the task root ON PURPOSE: a review written to $TMPDIR
  # is cleaned by the system before anyone can look at it, and on 2026-09-10 that meant the
  # only readable record of six review rounds existed because one worker happened to pass
  # --output. Reading those six side by side showed nine findings on one theme across all of
  # them — a design problem resurfacing, not six independent defects — which is a pattern
  # nobody can see one review at a time.
  mkdir -p "$RUN_DIR/reviews"

  # The historical per-seat wrapper (proto-credential): one file per identity, issued at
  # launch, revocable by deletion; role and actor baked in, not parameters — swapping
  # this for a real per-seat key later changes nothing worker-facing (OPERATIONS.md
  # Phase 2 gate). WORKER/RUN are charset-validated.
  cat > "$WRAPPER" <<WRAP
#!/usr/bin/env bash
# Emit wrapper for worker $WORKER on run $RUN (proto-credential — issued by
# hive-launch, revoke by deleting this file). --run-id/--role/--actor are baked
# in; pass only --type/--task/--payload. Never emit as another actor.
set -euo pipefail
COMPOSE="\${OMEGAHIVE_COMPOSE:-$HIVE_COMPOSE}"
WS_HUB="$WS_HUB"
WRAP
  # The result-ref check (S0 finding 9; salvage plan D6's layer). A quoted heredoc, so the
  # generator interpolates nothing into it: the one value it needs is WS_HUB above.
  cat >> "$WRAPPER" <<'WRAPCHECK'
# A posted result must point at something that exists: every artifact ref's commit on the
# workspace hub, and its path at that commit. Checked here, before the emit, because this is
# the one place that can reach the hub on every route: the host runs this file directly,
# and a sandbox mounts the hub at the same absolute path. Bash and git only; a VM need not
# have jq. Where the hub is not reachable, nothing is refused and the worker is told so.
check_result_refs() {
  local type="" payload="" prev="" arg
  for arg in "$@"; do
    case "$prev" in --type) type="$arg" ;; --payload) payload="$arg" ;; esac
    case "$arg" in --type=*) type="${arg#--type=}" ;; --payload=*) payload="${arg#--payload=}" ;; esac
    prev="$arg"
  done
  [ "$type" = "task.result_posted" ] || return 0
  if [ ! -d "$WS_HUB" ]; then
    echo "wrapper: the workspace hub $WS_HUB is not reachable here; result refs not checked" >&2
    return 0
  fi
  local re='"ref"[[:space:]]*:[[:space:]]*"([^"]*)"' rest="$payload" ref path sha
  while [[ $rest =~ $re ]]; do
    ref="${BASH_REMATCH[1]}"
    rest="${rest#*"${BASH_REMATCH[0]}"}"
    path="${ref%@*}"; sha="${ref##*@}"
    if [ "$path" = "$ref" ] || [ -z "$path" ] || ! [[ $sha =~ ^[0-9a-f]{7,40}$ ]]; then
      echo "wrapper: refused task.result_posted: ref '$ref' is not <path>@<commit sha>" >&2
      exit 1
    fi
    if ! git -C "$WS_HUB" cat-file -e "$sha^{commit}" 2>/dev/null; then
      echo "wrapper: refused task.result_posted: commit $sha (ref '$ref') is not on the hub." >&2
      echo "  Publish it first (../run/hive publish workspace), then post the result again." >&2
      exit 1
    fi
    if ! git -C "$WS_HUB" cat-file -e "$sha:$path" 2>/dev/null; then
      echo "wrapper: refused task.result_posted: path '$path' does not exist at commit $sha" >&2
      echo "  on the hub (ref '$ref'). Name the file as committed at that commit." >&2
      exit 1
    fi
  done
}
check_result_refs "$@"
WRAPCHECK
  cat >> "$WRAPPER" <<WRAP
# A sandboxed task's spine tunnel is a process in its VM, and a VM that stops takes it with
# it. The launch leaves the command that opens it beside this file; running it here brings
# the write path back after any restart. Absent on host routes, and a no-op outside a VM.
_tunnel="\$(dirname "\$0")/spine-tunnel"
[ ! -x "\$_tunnel" ] || "\$_tunnel" || true
# \`cd\` rather than \`env -C\`: -C is GNU coreutils >= 8.28 and does not exist on
# macOS or the BSDs, so every wrapper issued to a non-GNU host failed at first use.
# A subshell-free cd is exactly equivalent and portable everywhere.
# The same seam every operator tool has: HIVE_CLI_CMD runs the CLI directly instead of
# in the container. It is what works between deploying a branch and rebuilding the image,
# and what lets the drills exercise this exact file with no container.
if [ -n "\${HIVE_CLI_CMD:-}" ]; then
  # shellcheck disable=SC2086  # HIVE_CLI_CMD is legitimately several words
  exec \$HIVE_CLI_CMD emit --run-id "$RUN" --role worker --actor "$WORKER" "\$@"
fi
cd "${OMEGA_DIR}" || { echo "wrapper: cannot enter ${OMEGA_DIR}" >&2; exit 1; }
# shellcheck disable=SC2086  # COMPOSE is legitimately two words ("podman compose")
exec \$COMPOSE run --rm -T cli \\
  emit --run-id "$RUN" --role worker --actor "$WORKER" "\$@"
WRAP
  chmod +x "$WRAPPER"

  # The turn runner's own write path. `--role instrument` is the whole separation: the
  # process that watches a turn is structurally incapable of speaking for it, so the
  # `classification` it writes can be derived from the worker's own events without the
  # writer being able to author one of them.
  cat > "$INSTRUMENT" <<INSTWRAP
#!/usr/bin/env bash
# Instrument emit wrapper for the turn runner watching worker $WORKER on run $RUN.
# --run-id/--role/--actor are baked in; pass only --type/--task/--payload.
# role=instrument: this identity may emit execution.* and NOTHING task-shaped.
set -euo pipefail
COMPOSE="\${OMEGAHIVE_COMPOSE:-$HIVE_COMPOSE}"
if [ -n "\${HIVE_CLI_CMD:-}" ]; then
  # shellcheck disable=SC2086  # HIVE_CLI_CMD is legitimately several words
  exec \$HIVE_CLI_CMD emit --run-id "$RUN" --role instrument --actor "turn-$WORKER" "\$@"
fi
cd "${OMEGA_DIR}" || { echo "instrument wrapper: cannot enter ${OMEGA_DIR}" >&2; exit 1; }
# shellcheck disable=SC2086  # COMPOSE is legitimately two words ("podman compose")
exec \$COMPOSE run --rm -T cli \\
  emit --run-id "$RUN" --role instrument --actor "turn-$WORKER" "\$@"
INSTWRAP
  chmod +x "$INSTRUMENT"

  # The sync/publish command. Three operations and no parameters: the branch, the
  # destination, the refspec, the credential and the workspace path all come from the
  # launch, so there is nothing here for a caller to choose.
  cat > "$BRIDGE" <<'BRIDGEHEAD'
#!/usr/bin/env bash
# Workspace sync and publication for one hive worker.
#
#   hive sync workspace        bring the workspace clone up to the hub's main
#   hive publish workspace     publish this worker's report/question commits to the hub
#   hive publish code          publish this worker's branch and open or update its PR
#
# It takes no paths, branches, destinations or credentials. Those are fixed by the
# launch. Every operation runs in the worker's own process with the runner's own git and
# forge commands: if the configured runner cannot reach the hub or the forge, these fail
# loudly and the worker blocks and says so, which is a deployment fact the operator can
# act on. Nothing bridges around it.
set -euo pipefail
BRIDGEHEAD
  cat >> "$BRIDGE" <<BRIDGEVARS
WS_ROOT="$WS_ROOT"
CODE_ROOT="$CODE_ROOT"
CODE_BRANCH="$CODE_BRANCH"
RUN_DIR="$RUN_DIR"
WORKER="$WORKER"
BRIDGEVARS
  cat >> "$BRIDGE" <<'BRIDGEBODY'

# `git rebase` needs a COMMITTER identity, and this rebase is the tooling's own plumbing
# acting on the worker's behalf — not authorship, which the rebase preserves. Depending
# on ambient git config for it was a real defect: a worker runs under a constructed
# environment with no operator gitconfig in reach, so on any host without a global
# identity the rebase died, left the clone DETACHED mid-rebase with the worker's commit
# no longer on HEAD, and the next publication carried nothing. Naming an identity here
# makes the sync work the same way everywhere, and makes it honest about who performed it.
git_as_worker() {  # git_as_worker <git args...>
  git -c "user.name=hive worker $WORKER" -c "user.email=$WORKER@workers.invalid" "$@"
}

# A rebase that fails must leave the clone where it found it. Without the abort, git
# stops with a detached HEAD at the upstream and a rebase in progress — so the worker's
# own commits are not on HEAD, `git status` is confusing, and anything that reads HEAD
# next (a publication, above all) silently operates on the wrong thing.
rebase_onto() {  # rebase_onto <repo> <upstream>
  local out
  if out=$(git_as_worker -C "$1" rebase "$2" 2>&1); then
    return 0
  fi
  printf '%s\n' "$out" >&2
  git -C "$1" rebase --abort >/dev/null 2>&1 || true
  echo "hive: rebase onto $2 failed; your clone was restored to where it was." >&2
  echo "  Resolve whatever the error above names, then run 'sync workspace' again." >&2
  return 1
}

usage() { sed -n '3,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2; exit 2; }

sync_workspace() {
  git -C "$WS_ROOT" fetch --quiet origin main \
    || { echo "hive: git fetch failed" >&2; exit 1; }
  rebase_onto "$WS_ROOT" FETCH_HEAD || exit 1
  echo "workspace synced to $(git -C "$WS_ROOT" rev-parse --short HEAD)"
}

publish_workspace() {
  git -C "$WS_ROOT" push --quiet origin HEAD:main \
    || { echo "hive: push refused; run 'sync workspace', rebase and retry" >&2; exit 1; }
  echo "published $(git -C "$WS_ROOT" rev-parse HEAD)"
}

publish_code() {
  git -C "$CODE_ROOT" push --quiet -u origin "$CODE_BRANCH" \
    || { echo "hive: push of $CODE_BRANCH refused" >&2; exit 1; }
  ( cd "$CODE_ROOT" && gh pr view "$CODE_BRANCH" --json url -q .url 2>/dev/null ) \
    || ( cd "$CODE_ROOT" && gh pr create --fill --head "$CODE_BRANCH" --base main )
}

case "${1:-}${2:+ $2}" in
  "sync workspace")    sync_workspace ;;
  "publish workspace") publish_workspace ;;
  "publish code")      publish_code ;;
  *) usage ;;
esac
BRIDGEBODY
  chmod +x "$BRIDGE"

  # --- the review contract: what the reviewer is measured against ----------------------
  #
  # Written once, at launch, from the order AT ITS PINNED SHA — not at HEAD. By review time
  # `main` has usually moved and the worker's own clone is dirty, so reading the order live
  # would check the work against an order nobody was given.
  #
  # It exists because nothing ever compared a diff to its order. On 2026-09-10 a scope of
  # "move a floor constant" produced 106 files and 5,016 insertions including a 903-line
  # second implementation of the scoring pipeline; the reviewer named it in round 1 and it
  # was still there at round 17. The reviewer was reviewing the diff it was handed, for
  # correctness, which is all it was ever asked to do.
  #
  # One file, three consumers: the wrapper below, and the host-side review skills through
  # HIVE_REVIEW_CONTRACT. A second copy of this text would drift within a week.
  local CONTRACT="$RUN_DIR/review-contract.md"
  if [ -n "$ORDER_REF" ] && [ -n "$ORDER_SHA" ]; then
    local ORDER_TEXT
    ORDER_TEXT=$(git -C "$WS_ROOT" show "$ORDER_SHA:$ORDER_REF" 2>/dev/null) || ORDER_TEXT=""
    if [ -n "$ORDER_TEXT" ]; then
      {
        printf '# Review contract — %s on run %s\n\n' "$WORKER" "$RUN"
        printf 'You are reviewing one hive worker against the order it was given. The order\n'
        printf 'is quoted below at the sha it was pinned to (%s). It is authoritative\n' "${ORDER_SHA:0:12}"
        printf 'about what "done" means; you are not.\n\n'
        printf '## The order\n\n'
        review_contract_sections <<<"$ORDER_TEXT"
        review_contract_body
      } > "$CONTRACT"
    fi
  fi

  issue_review_command "$REVIEW" "$REVIEWER" "$CONTRACT" "$ROUTE_ENV_NAMES"
}

# The review command, issued into a task root by issue_worker_interface and into a session
# directory by hive-review-session: one wrapper, so a task's review and a session's review
# cannot come to mean different things.
issue_review_command() {  # issue_review_command <path> <reviewer> <contract-path> [route-env-names]
  local REVIEW="$1" REVIEWER="$2" CONTRACT="$3" ROUTE_ENV_NAMES="${4:-}"
  # --- the review command, for a route whose reviewer runs inside the sandbox ----------
  #
  # Issued for the two reviewers that are a COMMAND rather than an integration. The codex
  # plugin and the claude skill are reached from inside a session that already has them;
  # `opus-in-sandbox` and `claude-cli` are a second model the worker has to invoke itself,
  # which is the only case where HOW it is invoked is not obvious from the harness it runs.
  #
  # And it is not obvious, because getting it wrong is silent. A sandboxed provider route
  # points Claude Code at its provider through names in the VM's environment file. Those
  # names are process-wide: a review invoked as plain `claude` inherits the WORKER's
  # routing, so the review is another call to the account under test, billed to it, and
  # independent of nothing. Measured 2026-08-28 — an OpenRouter worker's Opus review
  # arrived as ~20 Opus calls on the OpenRouter bill.
  #
  # The strip used to live in a catalog note, which is prose, which was purged when
  # `reviewer` became a schema field. It lives here now because a wrapper is the one form
  # of instruction a worker cannot read and then not follow.
  #
  # WHICH names are stripped is the caller's to say, and that is the point. A hardcoded
  # pair (ANTHROPIC_BASE_URL, ANTHROPIC_API_KEY) would be a list to maintain against a
  # catalog that decides what the VM's environment contains: a route naming
  # ANTHROPIC_AUTH_TOKEN, CLAUDE_CONFIG_DIR or a Bedrock pair would walk straight past it
  # and re-open the same defect silently. The launcher passes the names the ROUTE
  # contributes to that environment, which is complete by construction — everything else
  # in the file is written by the launcher itself and none of it routes a model.
  # Where the review RUNS decides its permission posture, and the two cases are not alike.
  # In a microVM the boundary is the VM and the worker itself runs bypassed, so the reviewer
  # does too. On the host there is no such boundary: a bypassed session there is a bypassed
  # session on the operator's own machine. A reviewer needs to READ the tree and nothing
  # more, so the host case gets an explicit read-only allowance instead — which is the
  # stronger posture anyway, and the reason it is not simply copied into the sandbox case is
  # that a sandboxed reviewer may need to run the tests it is reviewing.
  # WHICH reviewer this wrapper runs, and what it needs to run at all. Everything else about
  # the wrapper -- the round cap, the contract, the incremental preamble, the atomic capture,
  # the sidecar -- is the same whoever reviews, so it is written once and the command swaps.
  # A second body for the codex reviewer would be two implementations of one semantics, which
  # is the shape that produced seventeen review rounds on 2026-09-10.
  local review_posture="" review_cmd="" review_cred="" review_cred_hint="" review_scope=""
  # An environment variable that may stand in for the credential FILE, per reviewer. The
  # Claude reviewers accept a long-lived `claude setup-token` credential, which is what a
  # sandbox is given instead of a copy of the operator's rotating session login. Per
  # reviewer and not globally: a Claude token must never satisfy the codex reviewer, whose
  # credential is ~/.codex/auth.json and which cannot use it.
  local review_cred_env=""
  case "$REVIEWER" in
    opus-in-sandbox)
      review_cred_env='CLAUDE_CODE_OAUTH_TOKEN'
      review_posture='--permission-mode bypassPermissions'
      review_cmd='claude -p --model "${HIVE_REVIEW_MODEL:-opus}"'
      review_cred='$HOME/.claude/.credentials.json'
      review_cred_hint="Do NOT fall back to plain 'claude' -- that reviews this worker on the account under test." ;;
    # Comma-separated, deliberately. `--allowedTools` is variadic (<tools...>), and the
    # prompt is the positional argument immediately after it — a space-separated list would
    # put the review's own prompt in tool position and depend on the parser being lenient
    # about where the list ends. One argument cannot be misread.
    claude-cli)
      review_cred_env='CLAUDE_CODE_OAUTH_TOKEN'
      review_posture='--allowedTools "Read,Grep,Glob,Bash(git diff:*),Bash(git log:*),Bash(git show:*),Bash(git status:*)"'
      review_cmd='claude -p --model "${HIVE_REVIEW_MODEL:-opus}"'
      review_cred='$HOME/.claude/.credentials.json'
      review_cred_hint="Do NOT fall back to plain 'claude' -- that reviews this worker on the account under test." ;;
    # Codex reviews a Claude worker: the other harness AND the other account, which is the
    # whole point of this reviewer. It was reached through the `/codex:review` plugin until
    # 2026-09-14, and that plugin maps to a built-in reviewer taking no custom text — so the
    # order never reached it, and nothing it did was counted, capped or kept. `codex exec
    # review` then opened the instruction slot, but it is still the built-in reviewer, which
    # reads the contract and writes its OWN fixed format: of the nine it wrote on this
    # deployment after the contract landed, seven carried no VERDICT line, where
    # claude-review's nine all did. Plain `codex exec -` is an agent whose instructions ARE
    # the contract, so the contract decides the format, including numbered findings. Its
    # final message is the only thing it writes to stdout (progress goes to stderr), which
    # is exactly what the capture below keeps.
    #
    # `-s read-only` for the reason the claude-cli posture is restrictive: this one runs on
    # the HOST, where there is no VM boundary, and a reviewer needs to read the tree and
    # nothing else. `-` reads the instructions from stdin, which is where the contract is.
    codex-plugin)
      # The sandbox flag belongs to `codex exec`, BEFORE the subcommand: `codex exec review
      # - -s read-only` is rejected with "unexpected argument '-s'". So this reviewer's
      # posture travels inside its command rather than appended after it, and the append
      # below is a no-op for it. Found by running it; the wrapper would have failed on its
      # first real review. `-m` belongs there too, for the same reason.
      #
      # Unlike the Claude reviewers, `-m` here is not optional cosmetics: with no `--model`,
      # `codex exec` falls back to whatever `~/.codex/config.toml` happens to hold, which is
      # the operator's personal interactive default and nothing this catalog controls — a
      # harness invoked for review must be told its model like any other harness is, or it
      # drifts silently with an unrelated file. `HIVE_REVIEW_MODEL` is the same escape hatch
      # the Claude reviewers already accept.
      review_posture=''
      review_cmd='codex exec -s read-only -m "${HIVE_REVIEW_MODEL:-gpt-6.2-sol}" -'
      # Plain words only: this text is written into the issued script inside double quotes,
      # so any shell syntax in it would run there, not be read by the reviewer.
      review_scope='Review the diff of the current branch against its merge-base with main (git merge-base HEAD main, then git diff from that commit); read anything in the repository you need, and change nothing. Your final message is the review, and its first non-empty line is the VERDICT line.'
      review_cred='$HOME/.codex/auth.json'
      review_cred_hint="Do NOT review your own diff with your own harness; that is not an independent review." ;;
  esac

  if [ -n "$review_cmd" ]; then
    local unset_flags="" n
    for n in $ROUTE_ENV_NAMES; do
      unset_flags="$unset_flags -u $n"
    done
    cat > "$REVIEW" <<REVIEWHEAD
#!/usr/bin/env bash
# Independent review for one hive worker.
#
#   git -C <code-clone> diff main... | ../run/review "review this diff: ..."
#   ../run/review "<prompt>"
#
# Runs Opus on the OPERATOR'S subscription rather than on this worker's account, by
# dropping every name this route sets to route a model. Do not invoke \`claude\` directly
# for a review: it would inherit the worker's routing, bill the account under test, and
# produce a review that is not independent of it.
set -euo pipefail
HIVE_REVIEW_STRIP="${unset_flags# }"
HIVE_REVIEW_POSTURE=($review_posture)
HIVE_REVIEW_CONTRACT="\${HIVE_REVIEW_CONTRACT:-$CONTRACT}"
HIVE_REVIEW_CRED="$review_cred"
HIVE_REVIEW_CRED_ENV="$review_cred_env"
HIVE_REVIEW_CRED_HINT="$review_cred_hint"
HIVE_REVIEW_SCOPE="$review_scope"
HIVE_REVIEW_CMD=($review_cmd)
REVIEWHEAD
    cat >> "$REVIEW" <<'REVIEWBODY'
# Phase one: drop the routing and re-enter. On a route that sets none this is a no-op, and
# it still runs, because the check below has to see the environment the HARNESS will get
# rather than the one this script was called in — a route that renames Claude Code's config
# directory would otherwise leave the check reading one login while the review used another.
#
# A reviewer that authenticates by TOKEN also drops the three Anthropic names outright,
# whether or not this route declares them. Measured 2026-09-15: Claude Code given both a
# valid CLAUDE_CODE_OAUTH_TOKEN and an ANTHROPIC_API_KEY does not pick one -- it HANGS,
# producing nothing on either stream until it is killed. A review that hangs is worse than
# one that fails, because nothing tells the worker to stop waiting. The route-derived strip
# covers the routes that declare those names; this covers the ones that merely inherit them,
# including a host review running inside a Claude Code session, which injects
# ANTHROPIC_API_KEY into every child it spawns.
if [ -n "${HIVE_REVIEW_CRED_ENV:-}" ] && [ "${HIVE_REVIEW_CRED_ENV:-}" = "CLAUDE_CODE_OAUTH_TOKEN" ]; then
  HIVE_REVIEW_STRIP="$HIVE_REVIEW_STRIP -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN -u ANTHROPIC_BASE_URL"
fi
if [ -z "${HIVE_REVIEW_STRIPPED:-}" ]; then
  export HIVE_REVIEW_STRIPPED=1
  # shellcheck disable=SC2086  # HIVE_REVIEW_STRIP is a list of -u flags, and must split
  exec env $HIVE_REVIEW_STRIP "$0" "$@"
fi

# Phase two: this environment is the reviewer's.
# A login is a FILE or, for the Claude reviewers, a long-lived token in the environment.
# The token is what a sandbox now carries: copying the operator's ~/.claude/.credentials.json
# shipped a rotating OAuth session whose access token lasts 8 hours and whose refresh token
# the host invalidates the moment it refreshes its own -- so the copy died mid-task, roughly
# one task in seven, and always overnight.
#
# The refusal itself is unchanged in strength, and must stay that way: without a login this
# command would otherwise fall back to plain `claude` and review the worker on the very
# account under test, producing something that reads as a clean independent review.
HIVE_REVIEW_CRED_OK=""
[ -z "$HIVE_REVIEW_CRED" ] || [ ! -f "$HIVE_REVIEW_CRED" ] || HIVE_REVIEW_CRED_OK=1
if [ -n "${HIVE_REVIEW_CRED_ENV:-}" ] && [ -n "${!HIVE_REVIEW_CRED_ENV:-}" ]; then
  HIVE_REVIEW_CRED_OK=1
fi
if [ -n "$HIVE_REVIEW_CRED" ] && [ -z "$HIVE_REVIEW_CRED_OK" ]; then
  echo "review: this review has no login to use." >&2
  echo "        Looked for the file $HIVE_REVIEW_CRED${HIVE_REVIEW_CRED_ENV:+ and the environment variable $HIVE_REVIEW_CRED_ENV}." >&2
  echo "        Block and tell the operator. $HIVE_REVIEW_CRED_HINT" >&2
  exit 1
fi

# The review reads the tree it is reviewing. In print mode an unpermitted tool call is
# denied rather than asked about, so a reviewer with no permission posture answers from
# its prompt alone and exits 0 -- a clean-looking review of nothing. Which posture is set
# by the launch, and differs by where this runs: bypassed inside a microVM, whose boundary
# is the VM, and read-only on the host, where there is no boundary but a reviewer has no
# business writing anything either.
# --- the round cap, and a durable copy to count it from --------------------------------
#
# This command used to `exec claude` and write nothing: the worker redirected stdout
# wherever it liked, so there was no record of a review having happened and nothing to
# count. The cap in `claude-review` therefore did not exist on this path at all -- which is
# the path every sandboxed provider route uses, and so the path with the least supervision.
#
# WORKER.md says "fix or rebut every finding". Against an agentic reviewer on a growing diff
# that has no fixed point: each round's repairs change the code the next round reads, so the
# next round finds what the repairs introduced. Measured 2026-09-10 -- two workers,
# thirty-four reviews, thirty-four REWORK verdicts, no PASS, and round seventeen finding two
# defects introduced by earlier repairs. Both workers diagnosed the loop accurately and only
# once a human said stop, which is why this is a refusal and not a warning.
# ONE budget per TASK, counted over every review in the directory whoever wrote it.
#
# It was per repository, which cannot be implemented here and was double-counted where it
# could. This command cannot know which repository it is reviewing: the diff arrives on
# stdin and a worker's cwd is the WORKSPACE clone, so `git rev-parse --show-toplevel`
# returned `hive` for a review of the CODE clone's diff -- naming and charging every round
# to the wrong repository. And `claude-review` counts its own filename prefix, which these
# files did not match, so a worker able to reach both reviewers had two budgets of four
# rather than the single four WORKER.md promises. One count over `*review*` is the only
# version both paths can agree on, and it is what `hive-cleanup` and `hive-score` read.
#
# The filename therefore claims no repository, because this command has no honest way to
# name one. `claude-review` still names it: there the diff is built from the repo itself,
# so the name is a fact rather than a guess.
ROUND_CAP=${HIVE_REVIEW_ROUND_CAP:-4}
# A non-numeric cap used to disable the cap in silence: the comparison fails, bash prints
# "integer expected" to stderr, the test reads false, and every review runs uncapped. An
# operator typo must not quietly remove the guard it was meant to set.
case "$ROUND_CAP" in
  ''|*[!0-9]*)
    echo "review: HIVE_REVIEW_ROUND_CAP='$ROUND_CAP' is not a number. Refusing, rather than" >&2
    echo "        running uncapped -- which is what an unreadable cap silently used to mean." >&2
    exit 2 ;;
esac
ROUNDS=0
CANONICAL=""
if [ -n "${HIVE_REVIEW_DIR:-}" ]; then
  if mkdir -p "$HIVE_REVIEW_DIR" 2>/dev/null; then
    ROUNDS=$(find "$HIVE_REVIEW_DIR" -maxdepth 1 -type f -name '*review*' 2>/dev/null | wc -l)
    # The pid is in the name because a second-resolution stamp is not unique: two reviews
    # finishing in the same second would land on one path, the second overwriting the
    # first -- destroying an artifact AND leaving the count one short.
    CANONICAL="$HIVE_REVIEW_DIR/review-$(date +%Y%m%dT%H%M%S)-$$.txt"
  else
    # Inside a hive launch this variable is always set, so a directory that cannot be made
    # means something is wrong with the task root -- and the consequence is that this
    # review is neither kept nor counted. Silence would leave a worker trusting a cap that
    # is not running.
    echo "review: WARNING cannot use HIVE_REVIEW_DIR ($HIVE_REVIEW_DIR)." >&2
    echo "        This review will NOT be saved and NOT counted against the round cap." >&2
  fi
fi

if [ -n "$CANONICAL" ] && [ "$ROUND_CAP" -gt 0 ] && [ "$ROUNDS" -ge "$ROUND_CAP" ]; then
  {
    echo "review: REFUSING -- $ROUNDS completed reviews already exist in"
    echo "        $HIVE_REVIEW_DIR, which is this deployment's cap for one task."
    echo
    echo "  Another round is not the next step. Read the existing rounds together and"
    echo "  decide which is true: they are instances of ONE underlying problem the order"
    echo "  never settled, or the scope has grown past what this order can close."
    echo
    echo "  Either way the next action is a question, not a repair:"
    echo "    emit question.asked naming the decision you need, then task.blocked."
    echo "  Say in your report how many rounds ran and what they had in common."
  } >&2
  exit 3
fi

# --- what this reviewer is given, beyond the diff -------------------------------------
#
# The contract (the order's Scope, Stop-lines and Definition of done, plus how to decide a
# verdict) travels on STDIN ahead of whatever the worker piped in. It is a file path that is
# read here, never a string interpolated into a command line: an order carries arbitrary
# prose, and on 2026-09-10 a worker ran this very script through `sed` to change one word of
# a prompt. Nothing about the order should be able to reach a shell.
#
# From round 2 the previous round and the incremental range are named too. Re-reading the
# whole branch every round is how one task reached seventeen of them: each round found new
# things in code it had already passed, because it was looking at all of it again.
PREAMBLE=$(mktemp "${TMPDIR:-/tmp}/hive-review-preamble.XXXXXX") || exit 1
trap 'rm -f "$PREAMBLE"' EXIT
{
  if [ -n "${HIVE_REVIEW_CONTRACT:-}" ] && [ -r "${HIVE_REVIEW_CONTRACT:-}" ]; then
    cat "$HIVE_REVIEW_CONTRACT"
  else
    echo "# Review contract"
    echo
    echo "No order was supplied to this review, so SCOPE IS NOT CHECKED and the Definition"
    echo "of done is unknown. Say so in your verdict rather than inventing a bar."
  fi
  echo
  if [ -n "$CANONICAL" ] && [ "$ROUND_CAP" -gt 0 ]; then
    echo "## This round"
    echo
    echo "Round $((ROUNDS + 1)) of $ROUND_CAP for this task."
  fi
  PREV=$(ls -1t "${HIVE_REVIEW_DIR:-/nonexistent}"/*review* 2>/dev/null | head -1 || true)
  if [ -n "$PREV" ]; then
    echo "Your first job this round is whether the previous round's findings were addressed,"
    echo "not to re-derive the whole branch."
    PREV_HEAD=""
    PREV_META="${HIVE_REVIEW_DIR:-}/meta/$(basename "$PREV").head"
    [ ! -r "$PREV_META" ] || PREV_HEAD=$(cat "$PREV_META" 2>/dev/null || true)
    if [ -n "$PREV_HEAD" ]; then
      echo "It reviewed $PREV_HEAD. The incremental diff since then is the primary subject:"
      echo "    git diff $PREV_HEAD..HEAD"
      echo "The full branch diff stays available and is secondary."
    fi
    # QUOTED, not named. A path is an invitation a reviewer can decline, and on 2026-09-25
    # a rebutted finding came back four rounds running from a reviewer that was never shown
    # the rebuttal. The contract's rule that a closed finding stays closed is only
    # enforceable against text the reviewer was actually handed.
    echo
    echo "## The previous round"
    echo
    echo "----- begin $(basename "$PREV") -----"
    cat "$PREV"
    echo "----- end $(basename "$PREV") -----"
    echo
    echo "## The worker's dispositions"
    echo
    DISP="${HIVE_REVIEW_DIR:-}/dispositions.md"
    if [ -r "$DISP" ]; then
      echo "----- begin dispositions.md -----"
      cat "$DISP"
      echo "----- end dispositions.md -----"
    else
      echo "The worker recorded no dispositions for the previous round ($DISP is missing)."
      echo "Treat every previous finding as open, and say in your review that none were recorded."
      # Reported to the worker too, not tolerated in silence: WORKER.md makes the file its
      # duty before the next round, and a round without it cannot close anything.
      echo "review: WARNING no dispositions file at $DISP; every previous finding is treated" >&2
      echo "        as open. Write one line per finding before the next round (WORKER.md)." >&2
    fi
  fi
  echo
} > "$PREAMBLE"

# Printed before the wait, because on a harness that yields control after a second or two
# this is the only output a caller is guaranteed to see. It is also the answer to the
# question that produced the polling: a missing file means running, never failed.
{
  echo "review: this takes MINUTES, not seconds."
  if [ -n "$CANONICAL" ] && [ "$ROUND_CAP" -gt 0 ]; then
    echo "        round $((ROUNDS + 1)) of $ROUND_CAP allowed for this task"
  fi
  echo "        The review is written only when COMPLETE; until then its path does not"
  echo "        exist. Do not poll it, do not re-run this because it seems slow, and do"
  echo "        not start a second one -- a completed review spends a round either way."
} >&2

# No `exec`: the output has to be captured on its way past. It still reaches stdout
# unchanged, so every existing invocation keeps working, and it lands on disk only once the
# reviewer has exited -- a half-written review is indistinguishable from a failed one, and a
# worker that concludes "failed" re-runs, which is a round spent on nothing.
if [ -z "$CANONICAL" ]; then
  # The preamble goes in HERE too. It used to be built and then dropped on this path, so a
  # review run without a usable review directory got neither the order's scope nor the
  # "SCOPE IS NOT CHECKED" fallback -- and silently invented its own bar, which is the
  # exact failure the contract exists to prevent. An uncounted review is still a review.
  # `set +e` around the pipeline, for the same reason the counted path below has always
  # had it: a reviewer is free to answer without draining its input, and most do once they
  # have what they need. The producer then takes SIGPIPE, and under `set -e` with
  # `pipefail` that killed the wrapper with 141 BEFORE the `exit` line could pick the
  # reviewer's own status -- reporting a review that completed normally as a failure.
  #
  # The exposure predates the preamble; what the preamble changed is that the producer now
  # writes enough to still be writing when the reviewer exits, so the race went from
  # almost-never to routine. It passed a full local suite and failed in CI, which is what
  # a race that depends on process scheduling looks like.
  set +e
  { cat "$PREAMBLE"
    [ -z "${HIVE_REVIEW_SCOPE:-}" ] || printf '%s\n\n' "$HIVE_REVIEW_SCOPE"
    [ "$#" -eq 0 ] || printf '%s\n\n' "$*"
    if [ -p /dev/stdin ] || [ -f /dev/stdin ]; then cat; fi
  } | "${HIVE_REVIEW_CMD[@]}" "${HIVE_REVIEW_POSTURE[@]}"
  UNCOUNTED_PIPE=("${PIPESTATUS[@]}")
  set -e
  exit "${UNCOUNTED_PIPE[1]:-0}"
fi
# The in-progress capture lives OUTSIDE the counted directory, and is removed however this
# command ends. Writing it inside was a quiet disaster: its name matched the counting glob
# from the moment `tee` opened it, so any interruption -- a harness timeout, a killed
# exec_command, a caller closing stdout -- left a file that counted as a completed round
# forever. Four interrupted attempts would have refused a worker that never got one review,
# with no way back. It also contradicted what the worker is told, that the review's file
# does not exist until the review is complete, and it inflated the review counts that
# `hive-cleanup` archives and `hive-score` reads.
PARTIAL=$(mktemp "${TMPDIR:-/tmp}/hive-review-partial.XXXXXX") || exit 1
# The reviewer's STDERR, kept as well as passed through. A credential failure does not
# always reach stdout, and the branch that diagnoses one used to read only the captured
# stdout -- so the one failure the diagnosis exists for could arrive on the channel it was
# not watching, and the worker would be told nothing.
PARTIAL_ERR=$(mktemp "${TMPDIR:-/tmp}/hive-review-stderr.XXXXXX") || exit 1
# BOTH temp files. Traps are not additive, so this used to replace the preamble's trap and
# leak one preamble per round, on every task, forever.
trap 'rm -f "$PREAMBLE" "$PARTIAL" "$PARTIAL_ERR"' EXIT
# When this review started, to the second. What a review CONSUMED is not in the review
# text and not anywhere under this task root: it is in the reviewer harness's own
# transcript, in the reviewer's home, under a session id nothing here chose. A later
# harvest can only find it by asking which transcripts moved while the review ran, and
# only this wrapper knows that window -- so the window is captured here and the answer is
# written beside the review, next to the `.head` sidecar.
#
# The worker cannot race it into the same window: it is blocked on this pipe for the whole
# of it. That is what makes an mtime window an exact answer here rather than a heuristic.
REVIEW_T0=$(date +%s)
# Extra context is read from stdin only when stdin is a pipe or a file, which is how a
# caller hands one over. Anything else is not input meant for the reviewer. Claude Code's
# Bash tool runs a command with stdin from /dev/null, EXCEPT when the command contains a
# heredoc: then stdin is a socket the harness holds open for the whole session. A worker
# that writes its prompt with `cat > p <<'E'` and runs this in the same call got `cat` on
# that socket, which never sees end-of-file, so the reviewer waited forever for the end
# of its prompt (2026-11-24, over an hour with no output).
# The uncounted path above applies the same test.
set +e
{ cat "$PREAMBLE"
  [ -z "${HIVE_REVIEW_SCOPE:-}" ] || printf '%s\n\n' "$HIVE_REVIEW_SCOPE"
  [ "$#" -eq 0 ] || printf '%s\n\n' "$*"
  if [ -p /dev/stdin ] || [ -f /dev/stdin ]; then cat; fi
} \
  | "${HIVE_REVIEW_CMD[@]}" "${HIVE_REVIEW_POSTURE[@]}" 2> >(tee "$PARTIAL_ERR" >&2) \
  | tee "$PARTIAL"
PIPE=("${PIPESTATUS[@]}")
set -e
STATUS=${PIPE[1]:-0}
TEE_STATUS=${PIPE[2]:-0}
# Is this failure a CREDENTIAL failure? Asked of the TAIL of each stream, never the whole
# review: a reviewer that dies part-way through reviewing code ABOUT authentication would
# otherwise be diagnosed from the review's own subject matter. The diff that introduced
# this check is itself full of the words "authenticate", "oauth" and "expired", and would
# have tripped it.
# Takes the stdout capture as an argument: by the time the saved-failure branch asks, that
# file has already been MOVED to failures/, and a helper reading $PARTIAL would silently
# find nothing and diagnose nothing.
credential_failure() {
  { tail -5 "${1:-/dev/null}" 2>/dev/null; tail -5 "$PARTIAL_ERR" 2>/dev/null; } \
    | grep -qiE "failed to authenticate|oauth (session|access token)|401|invalid api key|credentials? (are |is )?(expired|invalid)"
}
# What to tell a worker that hits one. The credential is per reviewer -- naming the Claude
# token at a codex reviewer, whose login is ~/.codex/auth.json, would send both the worker
# and the operator at the wrong one.
credential_hint() {
  echo "        This is a CREDENTIAL failure and nothing you do in here will fix it." >&2
  echo "        Ask the operator to check ${HIVE_REVIEW_CRED_ENV:-$HIVE_REVIEW_CRED} for this" >&2
  echo "        sandbox, then emit question.asked and task.blocked. Do not retry first: it" >&2
  echo "        costs nothing from your budget, but it will fail the same way." >&2
}

# A review is KEPT whenever there is one, whatever the reviewer's exit status. `claude -p`
# exits non-zero in real cases after emitting a complete response, and deleting that
# response -- then telling the worker there was "no usable output" while it can see the
# review on its own stdout -- destroys the artifact every later round is read against.
# A reviewer that FAILED did not review, whatever it printed. Its output is kept, because
# it is the only evidence of what went wrong, but under a name the round counter does not
# match -- so an infrastructure failure costs no part of the budget the work never got.
#
# Measured 2026-09-11: a worker's first review returned the forty bytes
# "Invalid API key - Fix external API key", which was saved and counted, leaving it three
# real rounds out of four. That came from folding an earlier review finding too literally:
# "keep a review produced alongside a non-zero exit" is right, and became "count it", which
# is not. Keeping and counting are separate decisions and this is where they part.
if [ "$STATUS" -ne 0 ] && [ -s "$PARTIAL" ] && [ -n "$CANONICAL" ]; then
  FAILED_DIR="$HIVE_REVIEW_DIR/failures"
  mkdir -p "$FAILED_DIR" 2>/dev/null || true
  FAILED="$FAILED_DIR/$(basename "$CANONICAL")"
  mv -f "$PARTIAL" "$FAILED" 2>/dev/null || true
  rm -f "$PREAMBLE"
  trap - EXIT
  echo "review: the reviewer exited $STATUS. Its output is at $FAILED and NO round was" >&2
  echo "        spent -- a reviewer that failed did not review. Fix the cause and retry." >&2
  # Name the one cause a worker cannot fix from in here. On 2026-09-15 a worker met
  # "OAuth session expired and could not be refreshed", diagnosed it correctly and blocked
  # -- which was the right answer, and took it a round of reasoning to reach. A worker that
  # guessed instead would have retried into the same wall.
  ! credential_failure "$FAILED" || credential_hint
  rm -f "$PARTIAL_ERR"
  exit "$STATUS"
fi
if [ ! -s "$PARTIAL" ]; then
  echo "review: the reviewer exited $STATUS and produced no output; NO round was spent." >&2
  # HERE TOO. A reviewer that cannot authenticate often says so on stderr and writes no
  # review at all, which is precisely this branch -- so a diagnosis that lived only in the
  # branch above was absent from the case it was written for.
  ! credential_failure || credential_hint
  # Never exit 0 here. A review that produced nothing is a review that did not happen, and
  # zero is what a worker reads as "reviewed, nothing to fix" -- the one thing WORKER.md
  # says such a review must never be reported as.
  [ "$STATUS" -ne 0 ] || STATUS=1
  exit "$STATUS"
fi
if [ "$TEE_STATUS" -ne 0 ]; then
  # The capture failed part-way. What is on disk may be truncated, and a truncated review
  # counted as a round is worse than no round: later rounds are read against it.
  echo "review: the capture failed (tee exited $TEE_STATUS), so this review was NOT saved" >&2
  echo "        and NO round was spent. The review itself is above, on stdout." >&2
  exit 1
fi
mkdir -p "$HIVE_REVIEW_DIR/meta" 2>/dev/null || true
git rev-parse HEAD > "$HIVE_REVIEW_DIR/meta/$(basename "$CANONICAL").head" 2>/dev/null || true
# Both reviewer homes are scanned rather than the one this route happens to use: one rule
# covers claude and codex, and a reviewer swapped in the catalog cannot silently stop
# being measured. EVERY match is written, never the newest -- if two transcripts moved,
# the attribution is ambiguous and the harvest has to see that rather than receive a
# guess dressed as a fact.
#
# Non-fatal throughout. The review is the deliverable; failing to note what it consumed
# must never lose it, and a missing sidecar is read downstream as "not recorded".
# Scoped to THIS directory, not to the whole reviewer home. On a host route that home is
# the operator's own, holding their live session and every other task root's sessions; any
# of them written during the window matched a bare mtime scan and got listed. A sidecar
# naming two transcripts is refused by the harvest as ambiguous, so a review that ran
# perfectly well recorded no cost at all. Being blocked on this pipe rules out THIS
# worker, which is not the same as ruling out the machine.
#
# Claude Code files a session under a directory named for the cwd with its separators
# flattened, so the cwd names the directory exactly. Codex files by date instead, so its
# rollouts are filtered on the `cwd` in each header record.
{
  find "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects/$(pwd | tr '/' '-')" \
       -type f -name '*.jsonl' -newermt "@$REVIEW_T0" 2>/dev/null
  find "${CODEX_HOME:-$HOME/.codex}/sessions" -type f -name 'rollout-*.jsonl' \
       -newermt "@$REVIEW_T0" 2>/dev/null \
    | while IFS= read -r _roll; do
        head -1 "$_roll" 2>/dev/null | grep -qF "\"cwd\":\"$(pwd)\"" && printf '%s\n' "$_roll"
      done
} > "$HIVE_REVIEW_DIR/meta/$(basename "$CANONICAL").transcripts" 2>/dev/null || true
mv -f "$PARTIAL" "$CANONICAL" || {
  echo "review: the review is complete and above, on stdout, but could not be saved to" >&2
  echo "        $CANONICAL -- so NO round was spent and it is not in the record." >&2
  exit 1
}
# The preamble and the stderr capture, before the trap that would have removed them is
# disarmed. `trap - EXIT` here is correct -- the file it guarded has just been MOVED, so
# cleaning up would delete the review -- but it disarmed the other two as well, leaking a
# pair per successful review. The suite runs this wrapper ~145 times, so a single sandbox
# ended a task with 145 of each and the host had accumulated 1,092.
rm -f "$PREAMBLE" "$PARTIAL_ERR"
trap - EXIT
ROUNDS=$((ROUNDS + 1))
{
  echo
  if [ "$ROUND_CAP" -gt 0 ]; then
    echo "review: round $ROUNDS of $ROUND_CAP, saved at $CANONICAL"
  else
    echo "review: round $ROUNDS (cap disabled), saved at $CANONICAL"
  fi
  if [ "$ROUND_CAP" -gt 0 ] && [ "$ROUNDS" -ge "$ROUND_CAP" ]; then
    echo "        That was the LAST round this task gets; the next call refuses."
    echo "        If these findings are not closable now, emit question.asked naming the"
    echo "        decision you need and then task.blocked, rather than discovering the"
    echo "        refusal after another repair cycle."
  elif [ "$ROUNDS" -ge 3 ]; then
    echo "        Earlier rounds are beside it. Read them together and ask whether these"
    echo "        findings are instances of ONE problem: if they are, fix that instead of"
    echo "        the instance, or raise it as a question."
  fi
} >&2
REVIEWBODY
    chmod +x "$REVIEW"
  fi
}

# --- opencode's generated configuration, for a route whose harness is opencode ---------
#
# opencode reaches a provider through a config file rather than through environment
# variables, so a route that names it needs one written per launch. It cannot be a catalog
# literal and it cannot be the sbx template's global config: it carries this launch's model
# id, this deployment's context limit, and a plugin path under this worker's own task root.
#
# WHERE it goes, and why not simply beside the worker: opencode discovers a project config
# by walking up from the project directory and STOPS at the git root (measured, 1.18.23).
# The worker's project is a clone, so a file in the task root above it is never found, and a
# file inside the clone would be an untracked artifact in a tree the worker is about to
# commit and publish. So it lives in the task root and is named explicitly through
# OPENCODE_CONFIG, which MERGES with the sandbox template's global config rather than
# replacing it — the template's MCP gateway survives, which is the reason a wholesale
# replacement was not used.
#
# The credential is NOT written into this file. opencode interpolates `{env:NAME}` in config
# strings, and the name is already in the VM's environment file at 0600, so the key lives in
# exactly one place instead of two. That is a deliberate improvement on the shape this was
# specified with, for the same reason `.sandbox-env` is not an argument: every additional
# copy of a credential is another thing to leak.
#
# PERMISSIONS are allowed wholesale, and that is the same judgement the in-VM reviewer's
# `--permission-mode bypassPermissions` already makes: inside a microVM the boundary IS the
# VM. It is not merely convenience. A hive worker's cwd is its workspace CLONE, while its
# emit wrapper, its review command, its code clone and its kickoff all sit in the task root
# ABOVE that — every one of them an `external_directory` under opencode's defaults, which
# ask, and an ask in a worker session that nobody is watching is a refusal. Measured
# 2026-09-11: a worker with the defaults spent eighteen steps asking to read its own order
# and never read it.
issue_opencode_config() {
  # issue_opencode_config <task-root> <endpoint> <key-env-name> <model> <context-limit>
  #                       <compaction-model> [<reasoning-effort>] [<output-limit>]
  #                       [<provider-pin,comma,separated>]
  #                       [<compaction-provider-pin,comma,separated>]
  local TASK_ROOT="$1" ENDPOINT="$2" KEY_NAME="$3" MODEL="$4" LIMIT="$5" COMPACTION="$6"
  local EFFORT="${7:-}" OUTPUT="${8:-32000}" PIN="${9:-}" COMPACTION_PIN="${10:-}"
  local CFG="$TASK_ROOT/opencode.json" PLUGIN="$TASK_ROOT/hive-compaction.js"

  # The compaction model is addressed through the SAME provider block as the worker's, so
  # one credential and one endpoint serve both. `openrouter/` prefixes the provider key;
  # everything after the first slash is the model id, which is why a vendor/slug id
  # survives the round trip intact.
  jq -n \
    --arg endpoint "$ENDPOINT" --arg key "$KEY_NAME" --arg model "$MODEL" \
    --arg compaction "$COMPACTION" --argjson limit "$LIMIT" --arg effort "$EFFORT" \
    --argjson output "$OUTPUT" --arg pin "$PIN" \
    --arg compaction_pin "$COMPACTION_PIN" '
    # OpenRouter provider routing: these providers only, in this order, fallbacks off,
    # so an unavailable provider fails the request rather than another upstream serving it.
    def pinned($csv):
      if $csv == "" then {}
      else { provider: { order: ($csv | split(",")), allow_fallbacks: false } } end;
    {
      "$schema": "https://opencode.ai/config.json",
      plugin: ["./hive-compaction.js"],
      provider: {
        openrouter: {
          npm: "@ai-sdk/openai-compatible",
          options: { baseURL: $endpoint, apiKey: "{env:\($key)}" },
          models: (
            { ($model): (
                { reasoning: true, limit: { context: $limit, output: $output } }
                # `options` on a model entry is forwarded into the request body by the
                # openai-compatible provider — verified at the wire on 2026-09-11, where
                # `reasoningEffort: "high"` arrived at OpenRouter as `reasoning_effort`.
                # Omitted entirely when the route states none, so the model default
                # stays a different thing from any level this could have named.
                # The provider pin rides the same path, as the `provider` field of the
                # OpenRouter request.
                + ( ( (if $effort == "" then {} else { reasoningEffort: $effort } end)
                      + pinned($pin)
                    ) as $o
                    | if $o == {} then {} else { options: $o } end )
              ) }
            + (if $compaction == "" or $compaction == $model then {}
               else { ($compaction): (
                 { reasoning: true }
                 + (pinned($compaction_pin) as $o
                    | if $o == {} then {} else { options: $o } end)
               ) } end)
          )
        }
      },
      model: "openrouter/\($model)",
      permission: {
        edit: "allow", bash: "allow", webfetch: "allow",
        external_directory: { "*": "allow" }
      }
    }
    + (if $compaction == "" then {}
       else { agent: { compaction: { model: "openrouter/\($compaction)" } },
              # Titles and other small calls: unset, opencode picks a built-in default
              # model and calls it through OpenRouter unpinned (seen at the wire,
              # 2026-10-09), so it gets the pinned compaction model instead.
              small_model: "openrouter/\($compaction)" } end)
  ' > "$CFG" || die "could not write opencode's configuration to $CFG"

  # The plugin is written verbatim, with nothing interpolated into it. Everything it needs
  # it derives from the project directory opencode hands it, so there is no path, worker id
  # or order ref to quote into JavaScript — and therefore no way for one to arrive escaped.
  cat > "$PLUGIN" <<'HIVEPLUGIN'
// Hive worker state, injected into the summary that replaces this session's context.
//
// A watched session gets told "we are about to compact, record what matters". A worker
// gets nothing: opencode compacts it silently and the default summary is written from the
// transcript alone. What a transcript is worst at is exactly what a worker cannot afford
// to lose — which commits exist, what is still only in the working tree, and what a
// reviewer has already said. Those are cheap to read from disk and expensive to
// reconstruct from prose, so this hook reads them at the moment the loss happens.
//
// WORKER.md already says "externalize your state to committed files as you go". That is a
// standing instruction nothing invokes at the moment it matters. This is the invocation.
//
// Every reading here distinguishes "the command failed" from "the answer is empty", and
// says which. A summary that reports a clean tree because `git status` timed out is worse
// than one that reports nothing, because the worker would believe it — and it would
// believe it about the one fact this hook exists to carry.

import { execFile } from "node:child_process"
import { promisify } from "node:util"
import { mkdir, readdir, readFile, stat, writeFile } from "node:fs/promises"
import { dirname, join } from "node:path"

const run = promisify(execFile)
const BLOCK_CAP = 2500  // characters per block, so no block can crowd out another
const TOTAL_CAP = 8000  // characters of injected context, at most
const LOG_MAX = 25      // commits listed per clone
const DIRTY_MAX = 40    // dirty paths listed per clone

// null means the command did not answer; "" means it answered with nothing. Collapsing
// those two is how a plugin comes to assert a clean tree it never managed to read.
async function git(cwd, ...args) {
  try {
    const { stdout } = await run("git", ["-C", cwd, ...args], {
      timeout: 10_000,
      maxBuffer: 8 * 1024 * 1024,
    })
    return stdout.trim()
  } catch {
    return null
  }
}

async function exists(p) {
  try { await stat(p); return true } catch { return false }
}

function clip(text) {
  return text.length > BLOCK_CAP ? text.slice(0, BLOCK_CAP) + "\n  … (list truncated)" : text
}

// The task root holds `run/` — the worker's own interface — and that is what identifies it.
// Checked at the project directory and at its parent, because a route may start opencode in
// either: the sandbox mounts the task root, and the catalog points the project at the
// workspace clone inside it.
async function findTaskRoot(directory) {
  for (const p of [directory, dirname(directory)]) {
    if (await exists(join(p, "run"))) return p
  }
  return dirname(directory)
}

// Two blocks per clone, deliberately separate. The uncommitted one is the load-bearing
// half — committed work is recoverable from git long after this session ends, while
// uncommitted work is what a compaction can cause a worker to walk away from — so it is
// emitted first and budgeted separately, rather than sharing a tail that truncation eats.
async function cloneState(path) {
  const head = await git(path, "rev-parse", "HEAD")
  if (head === null) return { dirty: "", committed: "" }
  const branch = await git(path, "rev-parse", "--abbrev-ref", "HEAD")
  const label = `${path}  branch ${branch || "?"}  HEAD ${head.slice(0, 12)}`

  const dirty = await git(path, "status", "--porcelain")
  let dirtyBlock
  if (dirty === null) {
    dirtyBlock = `${label}\n  COULD NOT READ the working tree here. Run \`git status\` yourself\n  before assuming anything about it.`
  } else if (dirty) {
    dirtyBlock = clip(
      `${label}\n  UNCOMMITTED — this work exists only in the working tree:\n` +
      dirty.split("\n").slice(0, DIRTY_MAX).map((l) => `    ${l}`).join("\n"),
    )
  } else {
    dirtyBlock = `${label}\n  working tree clean`
  }

  // What this worker has committed: everything its upstream does not have. A clone with no
  // upstream yet falls back to its last few commits rather than reporting nothing.
  const upstream = await git(path, "rev-parse", "--abbrev-ref", "@{upstream}")
  const log = upstream
    ? await git(path, "log", "--oneline", "--no-decorate", `${upstream}..HEAD`)
    : await git(path, "log", "--oneline", "--no-decorate", "-n5")
  let committed
  if (log === null) {
    committed = `${path}: COULD NOT READ the commit log.`
  } else if (log) {
    committed = clip(
      `${path}\n  ${upstream ? `committed, not yet on ${upstream}:` : "recent commits:"}\n` +
      log.split("\n").slice(0, LOG_MAX).map((l) => `    ${l}`).join("\n"),
    )
  } else {
    committed = `${path}: nothing committed beyond ${upstream}`
  }
  return { dirty: dirtyBlock, committed }
}

// Review rounds, with each round's verdict. A worker that cannot recall a finding has not
// addressed it, and the round count is the fact that makes a loop visible from inside it.
//
// The directory is created by `issue_worker_interface` and named to the worker through
// HIVE_REVIEW_DIR, so inside a launch it exists and holds one file per completed round. A
// task root provisioned by some other path may have none, and that is reported as a missing
// READING rather than as "you have not been reviewed" — only one of those is a claim a
// worker would act on, and it is the one that would be false.
async function reviewState(runDir) {
  const dir = join(runDir, "reviews")
  if (!(await exists(dir))) {
    return `No review directory at ${dir}, so this reading says nothing about whether\nyou have been reviewed. Check where your review command writes before assuming\nthere have been no rounds.`
  }
  let names
  try {
    // Files only. The directory also holds a `failures/` subdirectory for reviewers that
    // failed, and those are deliberately not rounds -- listing one as a round with an
    // unreadable verdict would put the failure back into the count in prose.
    const entries = await readdir(dir, { withFileTypes: true })
    names = entries.filter((e) => e.isFile()).map((e) => e.name).sort()
  } catch (err) {
    return `Could not read ${dir}: ${err}`
  }
  if (!names.length) return `No review rounds have been written to ${dir} yet.`
  const lines = [`Reviews so far (${names.length}), in ${dir}:`]
  for (const n of names) {
    let verdict = "verdict not stated in the file"
    try {
      const text = await readFile(join(dir, n), "utf8")
      const m = text.match(/^\s*(?:\*\*)?VERDICT(?:\*\*)?\s*:?\s*(\w+)/im)
      if (m) verdict = m[1].toUpperCase()
    } catch { verdict = "unreadable" }
    lines.push(`  ${n}  ${verdict}`)
  }
  lines.push("Re-read any round you have not addressed before continuing: a finding you")
  lines.push("cannot recall is still outstanding, and repeating a repair is not progress.")
  return clip(lines.join("\n"))
}

async function hiveState(directory) {
  const taskRoot = await findTaskRoot(directory)
  const blocks = []

  const kickoff = join(taskRoot, "kickoff.txt")
  if (await exists(kickoff)) {
    blocks.push(
      `Your order, its scopes and its stop-lines are in the kickoff you were given, kept\n` +
      `at ${kickoff}. Re-read it before your next action: the summary below is a record\n` +
      `of this session, not the order, and it is not authoritative about either.`,
    )
  }

  const entries = await readdir(taskRoot, { withFileTypes: true }).catch(() => [])
  const clones = []
  for (const e of entries) {
    if (!e.isDirectory() || e.name === "run" || e.name === "cli") continue
    const p = join(taskRoot, e.name)
    if (await exists(join(p, ".git"))) clones.push(p)
  }
  const states = await Promise.all(clones.map(cloneState))

  // Ordered by what a truncation may least afford to lose: uncommitted work first,
  // outstanding reviews next, commit history last.
  const dirty = states.map((s) => s.dirty).filter(Boolean)
  if (dirty.length) blocks.push("Working trees of this worker's clones:\n" + dirty.join("\n"))
  blocks.push(await reviewState(join(taskRoot, "run")))
  const committed = states.map((s) => s.committed).filter(Boolean)
  if (committed.length) blocks.push("Committed by this worker:\n" + committed.join("\n"))

  // Never an empty return. A task root with no kickoff, no clone and no review is not a
  // real worker, so an empty result is evidence of a bug in here rather than of a worker
  // with nothing to say — and reporting it as such is what makes that bug findable.
  if (!blocks.length) {
    return (
      "== Hive worker state ==\n\n" +
      `Nothing was found under ${taskRoot}: no kickoff, no git clone, no review round.\n` +
      "That is not what a worker's task root looks like, so treat this as a missing\n" +
      "reading rather than as an empty one."
    )
  }
  let text = "== Hive worker state, read from disk at compaction time ==\n\n" + blocks.join("\n\n")
  if (text.length > TOTAL_CAP) text = text.slice(0, TOTAL_CAP) + "\n… (truncated)"
  return text
}

// What was injected, written where an operator can read it afterwards.
//
// The injection is a PROMPT input: it is never stored as a message, and the summary only
// echoes the parts its model thought worth keeping. So after the fact there is no way to
// tell whether this hook ran, or what it said — which is exactly the question asked of the
// first production compaction on 2026-09-11, and it could not be answered from the session
// store, the logs, or anywhere else. A compaction is also the one moment whose evidence is
// deliberately destroyed, so it is the last place to rely on a transcript.
//
// Deliberately NOT under the review directory: files there are counted as review rounds.
async function trace(directory, text) {
  try {
    const dir = join(await findTaskRoot(directory), "run", "compactions")
    await mkdir(dir, { recursive: true })
    const stamp = new Date().toISOString().replace(/[:.]/g, "-")
    await writeFile(join(dir, `${stamp}.txt`), text, "utf8")
  } catch {
    // A trace that cannot be written must never cost the injection it is recording.
  }
}

export default async ({ directory }) => ({
  "experimental.session.compacting": async (_input, output) => {
    // The SINK is guarded, not only the producer. If `output.context` is ever not an array
    // — the realistic cause being a change to this experimental hook's own signature —
    // then pushing from inside a catch throws again and the error escapes, which lands
    // right back on the silent absence this wrapper exists to prevent.
    if (!Array.isArray(output?.context)) return
    try {
      const state = await hiveState(directory)
      output.context.push(state)
      await trace(directory, state)
    } catch (err) {
      output.context.push(
        "== Hive worker state could not be read at compaction time ==\n\n" +
        `${err}\n\n` +
        "Treat the summary below as incomplete. Before your next action, check `git status`\n" +
        "and `git log` in each clone yourself, and re-read your kickoff and any review\n" +
        "rounds under the task root.",
      )
    }
  },
})
HIVEPLUGIN
  # Checked like the config above it. Unchecked, a failed write here — a full filesystem,
  # an unwritable task root — returns non-zero as this function's LAST command, and `set -e`
  # kills the launch with no message at all, part-way through provisioning.
  [ -s "$PLUGIN" ] || die "could not write the compaction plugin to $PLUGIN"
}

# Read a harness version out of a `--version` probe's combined output.
#
# The probe merges stderr, deliberately: a harness that fails to start says so there and
# an operator needs to see it. But that also means an UNRELATED warning on stderr —
# `bash: warning: setlocale: ...`, a deprecation notice, a proxy complaint — can arrive
# on the first line, and "first token of the first non-empty line" then records that
# warning's first word as the harness version. Observed 2026-08-14: a preflight reported
# `harness: sh:`. On the spine that would be a `harness_version` fact naming a shell.
#
# And the version is not always the first token: `claude --version` prints
# `2.1.231 (Claude Code)` while `codex --version` prints `codex-cli 0.147.0`. A rule that
# takes the first token records the product name for the second, and a harness_version
# fact naming a product is a false fact on a durable log.
#
# So: scan every token and take the first that PARSES as a version (a leading digit,
# optionally after a `v`, then at least one dotted component). Fall back to the first
# token of the first non-empty line when nothing qualifies, because a harness with an
# unusual banner should still record something rather than nothing — and `unknown`
# remains the caller's floor. The Python twin is `Adapter.parse_version`.
harness_version_from() {  # harness_version_from  (reads probe output on stdin)
  awk '
    NF {
      for (i = 1; i <= NF; i++)
        if ($i ~ /^v?[0-9]+(\.[0-9]+)+/) { print $i; found = 1; exit }
      if (!first) first = $1
    }
    END { if (!found && first) print first }
  '
}

# Refuse a tmux session name that cannot be targeted safely. Task, worker and run
# ids are all charset-guarded because they flow into tmux targets and generated
# shell; HIVE_TMUX_SESSION flows into the very same targets and was not — and a
# `:` in it splits `=<session>:<window>` at the wrong place, so a launch seats a
# worker in the wrong session and a nudge types an answer into someone else's
# pane, both silently (tmux exits 0 either way). Same charset as the id guards.
# Callers run this BEFORE any spine write, so an unsafe name refuses a launch
# rather than half-completing one. (tmux itself additionally rejects `.` in a
# session name; that refusal is its own and clear enough.)
require_safe_tmux_session() {  # require_safe_tmux_session   (reads HIVE_TMUX_SESSION)
  [[ "$HIVE_TMUX_SESSION" =~ ^[A-Za-z0-9._-]+$ ]] \
    || die "unsafe HIVE_TMUX_SESSION '$HIVE_TMUX_SESSION' (allowed: A-Za-z0-9._-) — a session name outside this charset cannot be targeted exactly, and tmux would silently act on the wrong session"
}

# --- container runtime layer (which compose command drives the stack) ---------
#
# The deployment spec's generic profile says a host needs only "an OCI runtime +
# compose", but this file used to shell out to `podman compose` literally, so the
# whole operator loop broke on a Docker host despite the README's claim. The
# command is resolved ONCE per shell here and every caller goes through it.
#
# Resolution order, and why podman comes first: deployment #0 runs rootless
# podman, and `podman compose` is what it has always run — a docker-first order
# would silently move the live deployment onto a different compose route, which
# the anyhost order's stop-line forbids. A Docker-only host has no `podman` on
# PATH and therefore lands on the docker route by itself. The one case the
# ordering gets wrong is a host carrying BOTH runtimes where the operator wants
# docker; that is what OMEGAHIVE_COMPOSE is for.
#
# `podman compose` is deliberate and is NOT `podman-compose`: the latter is the
# Python reimplementation whose `depends_on: service_healthy` support is
# unreliable, and our migrations ordering depends on it (deployment spec §7).
# `podman compose` delegates to a genuine compose v2 provider. Never set
# OMEGAHIVE_COMPOSE to `podman-compose`.
#
# DOCKER_HOST is honored, never clobbered: `podman compose` finds the rootless
# socket by itself, and the docker route reads whatever the operator exported.
# The one-line setup where the socket is missing is in the README ("Container
# runtime").
: "${OMEGAHIVE_COMPOSE:=}"   # override: the exact compose command, e.g. "docker compose"
HIVE_COMPOSE=""              # resolved by resolve_compose; empty until first use

# Resolve the compose command into HIVE_COMPOSE, once. Lazy rather than
# resolved at source time so a script that never touches the stack (or a host
# still being provisioned) does not die merely for sourcing this file.
# Each candidate is probed by RUNNING it, never by `command -v` alone. `podman compose`
# in particular is a thin shim that execs an EXTERNAL compose provider, so podman can be
# on PATH and `podman compose` still fail with "looking up compose provider failed" —
# which is a whole class of host (podman from apt, no provider installed, Docker's compose
# plugin present and working). Probing by presence picked podman there and killed the
# operator loop while deploy_checks.sh independently resolved to a working `docker
# compose`, so the two harnesses disagreed and deploy-checks came back green over a dead
# loop. One subprocess per candidate, once per shell, buys that away.
resolve_compose() {  # resolve_compose  (sets HIVE_COMPOSE; idempotent)
  [ -n "$HIVE_COMPOSE" ] && return 0
  if [ -n "$OMEGAHIVE_COMPOSE" ]; then
    # An explicit override is taken at its word, not probed: the operator may be pointing
    # at something not yet running, and second-guessing them here would be the surprise.
    HIVE_COMPOSE="$OMEGAHIVE_COMPOSE"
  elif command -v podman >/dev/null 2>&1 && podman compose version >/dev/null 2>&1; then
    HIVE_COMPOSE="podman compose"
  elif command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    HIVE_COMPOSE="docker compose"
  elif command -v docker-compose >/dev/null 2>&1 && docker-compose version >/dev/null 2>&1; then
    HIVE_COMPOSE="docker-compose"
  else
    die "no WORKING compose command found (probed: podman compose, docker compose, docker-compose) — install one, or set OMEGAHIVE_COMPOSE to the exact command. Note that podman alone is not enough: 'podman compose' needs an external compose provider."
  fi
}

# Refuse a bad OMEGA_DIR with a message that names the actual problem.
#
# OMEGA_DIR defaults to deployment #0's layout ($HOME/src/SNET/omegahive), which is
# acceptable ONLY because it is env-overridable — and that argument holds only if a wrong
# value fails legibly. It did not. `hive()` and `emit()` both run `cd "$OMEGA_DIR" && …`
# inside a command substitution, so on any host without that exact path bash printed a
# bare `cd: …: No such file or directory` and emit() then died with "rejected, or the
# stack is down?" — a MISDIAGNOSIS pointing at the gateway or the database when the real
# fault is a config pointer. It is the first thing a fresh deployer hits on a non-Beastie
# host (observed on macOS, 2026-08-01), and it sent the reader looking in the wrong place.
#
# Cheap enough to run on every call: two shell builtins, no subprocess.
require_omega_dir() {  # require_omega_dir  (reads OMEGA_DIR)
  [ -d "$OMEGA_DIR" ] || die "OMEGA_DIR does not exist: $OMEGA_DIR
  This is the canonical STACK directory — where docker-compose.yml lives and every compose
  call runs. The default is deployment #0's operator layout and is almost certainly wrong
  on any other host. Point it at this host's checkout:
      export OMEGA_DIR=/path/to/omegahive"
  [ -f "$OMEGA_DIR/docker-compose.yml" ] || die "OMEGA_DIR has no docker-compose.yml: $OMEGA_DIR
  The directory exists but is not an omegahive checkout, so no compose command can run
  there. Point OMEGA_DIR at the checkout that holds docker-compose.yml."
}

# The stack CLI, run in the canonical dir (compose file + running pg live there).
#
# HIVE_CLI_CMD overrides the containerized path with a direct invocation. Two uses, both
# real: a drill or test can exercise the operator tooling without a container, and — the
# case that will bite an operator first — a NEWLY MERGED CLI command does not exist in
# the running `cli` image until it is rebuilt, so `HIVE_CLI_CMD='uv run omegahive'` is
# the way to drive the new path from a checkout before the rebuild lands. Unset by
# default; the shipped path is always the container.
hive() {
  if [ -n "${HIVE_CLI_CMD:-}" ]; then
    # shellcheck disable=SC2086  # HIVE_CLI_CMD is legitimately several words
    $HIVE_CLI_CMD "$@"
    return $?
  fi
  require_omega_dir
  resolve_compose
  # shellcheck disable=SC2086  # HIVE_COMPOSE is legitimately two words ("podman compose")
  ( cd "$OMEGA_DIR" && $HIVE_COMPOSE run --rm -T cli "$@" )
}

# Emit one governed event on RUN. Role and actor are explicit here (operator-tier
# emits); the worker's baked-in wrapper is a separate file (see hive-launch). A
# rejection exits the CLI non-zero and prints its code+reason on stdout — we echo
# that and fail hard, never swallow it.
emit() {  # emit <role> <actor> <type> [--task <t>] [--payload <json>]
  local role="$1" actor="$2" type="$3"; shift 3
  local out
  # HIVE_CLI_CMD is the same seam `hive()` honours: run the CLI directly rather than in
  # the container. It used to be missing HERE, which made the operator's documented
  # pre-rebuild path ("export HIVE_CLI_CMD=... until you rebuild the image") silently
  # false for `hive-launch`: its board reads went to the checkout and its board WRITES
  # went to the stale image, so a launch half-worked and refused on a payload field the
  # image had not learned yet. One seam, honoured everywhere it can be.
  if [ -n "${HIVE_CLI_CMD:-}" ]; then
    # shellcheck disable=SC2086  # HIVE_CLI_CMD is legitimately several words
    if ! out=$( $HIVE_CLI_CMD emit --run-id "$RUN" --role "$role" --actor "$actor" \
        --type "$type" "$@" 2>&1 ); then
      echo "$out" >&2
      cli_cmd_hint "$out"
      die "emit failed: $type (role=$role actor=$actor) — the cause is in the output above.
  A GOVERNANCE refusal prints a line starting 'rejected: <CODE>'."
    fi
    echo "$out"
    return 0
  fi
  require_omega_dir
  resolve_compose
  # Capture stderr too: a stack/DB outage is a runtime failure whose error only
  # goes to stderr — swallowing it would misreport an outage as a governance
  # refusal. On failure we surface the full output (the runtime's error or the
  # CLI's `rejected: <CODE>` line) so the operator sees the real cause.
  # shellcheck disable=SC2086  # HIVE_COMPOSE is legitimately two words ("podman compose")
  if ! out=$( cd "$OMEGA_DIR" && $HIVE_COMPOSE run --rm -T cli \
      emit --run-id "$RUN" --role "$role" --actor "$actor" --type "$type" "$@" 2>&1 ); then
    echo "$out" >&2
    # Do NOT guess at the cause. This line used to assert "rejected, or the stack is
    # down?" — two hypotheses, both wrong for the two most common failures on a new host
    # (a missing .env, an OMEGA_DIR pointing nowhere), and both expensive to chase. It
    # sent a reader at the gateway and the database while the truth sat in the output
    # directly above. Name where to look and what distinguishes the cases instead.
    die "emit failed: $type (role=$role actor=$actor) — the cause is in the output above.
  A GOVERNANCE refusal prints a line starting 'rejected: <CODE>'.
  Anything else is this host or its config, most often one of:
    * no .env in $OMEGA_DIR  (it is gitignored; run: cp .env.example .env)
    * the stack is not up    (run: $HIVE_COMPOSE up -d postgres)
    * the runtime or compose command is wrong (resolved: '$HIVE_COMPOSE'; override with OMEGAHIVE_COMPOSE)"
  fi
  echo "$out"
}

# Derive TASK from an order filename: strip a leading YYYY-MM-DD- date and the
# .md suffix. 2026-07-13-notifier-heartbeat.md -> notifier-heartbeat.
task_from_order() {  # task_from_order <filename-or-path>
  local base; base=$(basename "$1")
  base=${base%.md}
  base=$(printf '%s\n' "$base" | sed -E 's/^[0-9]{4}-[0-9]{2}-[0-9]{2}-//')
  [ -n "$base" ] || die "cannot derive task id from order file: $1"
  printf '%s\n' "$base"
}

# Infer the project name from a workspace-relative order path. The path layout is
# the altitude-2 convention: projects/<name>/orders/<file>.md. Anything else is a
# hard error — a launch/answer/close must never guess which project it is acting on.
project_from_order() {  # project_from_order <workspace-relative-order-path> -> prints <name>
  local p="$1"
  case "$p" in
    projects/*/orders/*.md) p=${p#projects/}; printf '%s\n' "${p%%/*}" ;;
    *) die "cannot infer project from order path (expected projects/<name>/orders/<file>.md): $1" ;;
  esac
}

# Source a project's committed conf and set project identity for the operation:
# RUN_ID, CODE_REPO (from the conf), then RUN / PROJECT / CANON_CODE. The conf is
# plain shell-sourceable KEY=VAL and carries ONLY deployment-independent facts.
# Precedence is enforced here: an env override (HIVE_RUN_ID / CODE_REPO) wins over
# the conf. CANON_CODE is a deployment fact, derived host-side (resolve_canon_code).
load_project_conf() {  # load_project_conf <project>
  local proj="$1"
  local conf="$OPS_WS/projects/$proj/project.conf"
  [ -f "$conf" ] || die "no project.conf for project '$proj' (expected $conf) — every project needs a committed conf"
  # Snapshot env overrides so the conf can never clobber them, then source it.
  local env_run="${HIVE_RUN_ID:-}" env_repo="${CODE_REPO:-}"
  RUN_ID=""; CODE_REPO=""
  # shellcheck disable=SC1090
  source "$conf"
  [ -n "$env_run" ]  && RUN_ID="$env_run"      # HIVE_RUN_ID env wins over the conf (drill scratch run / single-run ops)
  [ -n "$env_repo" ] && CODE_REPO="$env_repo"  # CODE_REPO env override wins (symmetry; rarely needed)
  [ -n "$RUN_ID" ]   || die "project.conf for '$proj' sets no RUN_ID: $conf"
  [ -n "$CODE_REPO" ] || die "project.conf for '$proj' sets no CODE_REPO: $conf"
  # RUN_ID becomes a run id in emits and the board column, and a tmux/window value
  # via the wrapper — constrain it to a safe charset (same guard as task/worker ids).
  [[ "$RUN_ID" =~ ^[A-Za-z0-9._-]+$ ]] || die "unsafe RUN_ID '$RUN_ID' in $conf (allowed: A-Za-z0-9._-)"
  PROJECT="$proj"
  RUN="$RUN_ID"
  resolve_canon_code
}

# Resolve CANON_CODE — the per-project canonical code checkout on THIS host — the
# lone per-project deployment fact. Derived from CANON_ROOT/<repo>, where <repo> is
# the basename of the conf's CODE_REPO with any `.git` suffix stripped; the
# operator can still pin CANON_CODE explicitly (env). Must run after CODE_REPO is
# set (load_project_conf).
#
# The REPO names the checkout, not the project directory, because a checkout on
# disk is what `git clone` named it — i.e. the repo. Deriving from the project
# directory name assumed the two always coincide, and the first tenant launch
# refused the moment they did not (project `pln-benchmarks`, repo `plnbench`).
# The interim was a per-launch CANON_CODE env override — exactly the
# misconfigured-run-identity bug class this config layer exists to remove, so the
# derivation is fixed rather than the override made routine.
resolve_canon_code() {  # resolve_canon_code  (reads CODE_REPO/CANON_ROOT/CANON_CODE)
  local repo
  repo=$(basename -- "${CODE_REPO%/}")   # git@host:owner/repo.git · https://host/owner/repo · /path/to/repo
  repo=${repo%.git}
  # A CODE_REPO that yields no usable basename would make CANON_CODE a bare
  # directory (or CANON_ROOT itself) and clone the wrong tree — refuse instead.
  # `:` and `@` catch scp-syntax with no owner path (`git@host:repo.git`, whose
  # basename is the whole string): repo names are [A-Za-z0-9._-], so anything
  # carrying host syntax means the URL did not parse, not that the repo is odd.
  case "$repo" in
    ''|.|..|*/*|*[:@]*) die "cannot derive a repo name from CODE_REPO '$CODE_REPO' (project '$PROJECT') — set CANON_CODE explicitly" ;;
  esac
  : "${CANON_CODE:=$CANON_ROOT/$repo}"
}

# Resolve <task> to its unique order file (workspace-relative path), searching
# EVERY project's orders dir (projects/*/orders). The match is the exact inverse
# of task_from_order — a file counts iff its own derived task equals <task> — so it
# resolves the same file hive-launch derived the task from (dated <date>-<task>.md
# or bare <task>.md), never collides on a suffix (task 'heartbeat' does not match
# 'notifier-heartbeat.md'), and refuses cross-project ambiguity by listing every
# candidate. Task ids are per-run, so a genuinely-unique task resolves to one file.
find_order() {  # find_order <task>  -> prints workspace-relative path (unique across projects/*/orders)
  local task="$1" f rel
  [ -d "$OPS_WS/projects" ] || die "no projects dir under $OPS_WS"
  local -a m=()
  while IFS= read -r f; do
    rel=${f#"$OPS_WS"/}
    case "$rel" in projects/*/orders/*.md) ;; *) continue ;; esac
    [ "$(task_from_order "$rel")" = "$task" ] && m+=("$rel")
  done < <(find "$OPS_WS/projects" -mindepth 3 -maxdepth 3 -type f -name '*.md' -path '*/orders/*' 2>/dev/null | sort)
  [ "${#m[@]}" -ne 0 ] || die "no order deriving task '$task' under any projects/*/orders in $OPS_WS"
  [ "${#m[@]}" -eq 1 ] \
    || die "task '$task' is ambiguous across projects — ${#m[@]} orders derive it: ${m[*]}. Disambiguate by project."
  printf '%s\n' "${m[0]}"
}

# Fetch the hub and confirm <sha> is reachable from its main — the ONE "is this
# really landed" check every caller needs (order_pin at launch, hive-answer
# --sha), so a future change to what "landed" means (default-branch rename,
# fetch semantics) updates a single place instead of two copies that could
# silently drift apart. Dies with the caller-supplied messages, since a launch
# pin and an answer verification read differently to the operator.
hub_confirms_ancestor() {  # hub_confirms_ancestor <sha> <fetch-fail-msg> <not-ancestor-msg>
  local sha="$1" fetch_msg="$2" notanc_msg="$3"
  git -C "$OPS_WS" fetch --quiet origin || die "$fetch_msg"
  git -C "$OPS_WS" merge-base --is-ancestor "$sha" origin/main || die "$notanc_msg"
}

# Pin a workspace-relative path to its full commit sha, refusing dirty or
# unpushed state — the pin must resolve on the hub, since the worker's fresh
# clone comes from the hub.
order_pin() {  # order_pin <workspace-relative-path>  -> prints sha
  local path="$1" sha
  [ -f "$OPS_WS/$path" ] || die "order file not found in $OPS_WS: $path"
  [ -z "$(git -C "$OPS_WS" status --porcelain -- "$path")" ] \
    || die "$path is dirty in $OPS_WS; commit before launch"
  sha=$(git -C "$OPS_WS" log -1 --format=%H -- "$path")
  [ -n "$sha" ] || die "$path has no commit in $OPS_WS"
  hub_confirms_ancestor "$sha" "cannot fetch hub ($WS_HUB)" \
    "$path@$sha is not pushed to the hub; push before launch"
  printf '%s\n' "$sha"
}

# --- predictions section parsing (the ONE parser; hive-launch's gate and
# hive-score's scorer both call this and nothing else) ------------------------
#
# Retro 2026-07-29 D1: the launch-gate was a human reading a `## Predictions`
# HEADING while hive-score parsed bullet LABELS underneath it — two different
# checks that could (and did) disagree with no error anywhere. A gate that can
# disagree with the scorer is the defect, so the regexes live in exactly one
# place and both callers read their verdict off it.

# predictions_present <order-file> -- exit 0 iff the file carries a
# `## Predictions` heading at all, independent of whether anything under it
# parses. The absent/unparsed distinction (D1's "silent and indistinguishable"
# complaint) starts here.
predictions_present() {  # predictions_present <order-file>
  grep -qE '^##[[:space:]]*Predictions[[:space:]]*$' "$1"
}

# predictions_block <order-file> -- prints the `## Predictions` section body,
# from the heading to the next heading of any level, exclusive. Empty when the
# heading is absent — callers that care about absent-vs-unparsed check
# predictions_present first.
predictions_block() {  # predictions_block <order-file>
  awk '
    /^##[ \t]*Predictions[ \t]*$/ { inblock = 1; next }
    inblock && /^#/                { inblock = 0 }
    inblock                        { print }
  ' "$1"
}

# predictions_declared_unpredicted <block-text> -- the design-partner
# authoring rule's one-line disposition ("one line declaring the task
# deliberately unpredicted and why"), for an order that carries the heading but
# means to skip prediction on purpose. Recognized by a literal phrase so it is
# distinguishable from a mislabeled section (D1's failure mode) rather than
# inferred from an empty parse.
predictions_declared_unpredicted() {  # predictions_declared_unpredicted <block-text>
  printf '%s' "$1" | grep -qiE 'deliberately unpredicted'
}

# parse_predictions <block-text> -- extracts the two SCORED fields (Named risks
# is a third, required-but-unscored bullet). An "Expected questions" field was
# scored until 2026-09-14: no order filled it in thirty tries, so it was deleted
# (retro 2026-09-14). The actual question count is still measured, in
# hive-metrics' own worker-clock table.
# Sets PRED_EFFORT_TXT / PRED_REVIEW_TXT (empty when that field did not parse)
# and PRED_FIELDS_PARSED (0-2).
parse_predictions() {  # parse_predictions <block-text>
  local block="$1" t
  PRED_EFFORT_TXT=$( { printf '%s' "$block" \
    | grep -oiE 'Expected effort:[[:space:]]*[0-9][0-9.–—-]*[[:space:]]*worker-hours?' \
    | head -1 | sed -E 's/^[Ee]xpected effort:[[:space:]]*//'; } || true )
  PRED_REVIEW_TXT=$( { printf '%s' "$block" \
    | grep -oiE 'Expected review outcome:[[:space:]]*[^.]+' \
    | head -1 | sed -E 's/^[Ee]xpected review outcome:[[:space:]]*//'; } || true )
  PRED_FIELDS_PARSED=0
  for t in "$PRED_EFFORT_TXT" "$PRED_REVIEW_TXT"; do
    if [ -n "$t" ]; then PRED_FIELDS_PARSED=$((PRED_FIELDS_PARSED + 1)); fi
  done
}

# predictions_missing_fields -- comma-joined names of the scored fields NOT
# parsed by the last parse_predictions call (e.g. "effort, review outcome").
# Reads the PRED_*_TXT globals parse_predictions just set.
predictions_missing_fields() {
  local out=""
  [ -n "$PRED_EFFORT_TXT" ]    || out="effort"
  if [ -z "$PRED_REVIEW_TXT" ]; then
    [ -z "$out" ] && out="review outcome" || out="$out, review outcome"
  fi
  printf '%s' "$out"
}

# predictions_classify <order-file> -- the ONE classification hive-launch's
# gate and hive-score's coverage line both read. Sets the global PRED_VERDICT
# to one of:
#   absent                 -- no `## Predictions` heading at all
#   declared-unpredicted   -- the heading, with the one-line disposition
#   unparsed               -- heading present, 0 of 2 scored fields parse
#   partial <n>            -- heading present, 1 of 2 fields parses
#   full                   -- heading present, 2 of 2 fields parse
# Also leaves PRED_EFFORT_TXT/PRED_REVIEW_TXT/
# PRED_FIELDS_PARSED set (via parse_predictions), e.g. to quote the verbatim
# prediction text in a calibration entry. A plain call, never `$(...)`: a
# command substitution runs in a subshell, and every one of these globals would
# be set there and vanish the instant the subshell exits.
# shellcheck disable=SC2034  # PRED_VERDICT is read by hive-launch/hive-score, which source this file
predictions_classify() {  # predictions_classify <order-file>
  local f="$1" block
  if ! predictions_present "$f"; then
    PRED_EFFORT_TXT=""; PRED_REVIEW_TXT=""; PRED_FIELDS_PARSED=0
    PRED_VERDICT="absent"
    return 0
  fi
  block=$(predictions_block "$f")
  parse_predictions "$block"
  case "$PRED_FIELDS_PARSED" in
    2) PRED_VERDICT="full" ;;
    0)
      if predictions_declared_unpredicted "$block"; then PRED_VERDICT="declared-unpredicted"
      else PRED_VERDICT="unparsed"; fi ;;
    *) PRED_VERDICT="partial $PRED_FIELDS_PARSED" ;;
  esac
}

# Bring the operator's workspace up to the hub, fast-forward only, before a close writes
# into it. The hub's post-receive hook keeps it current only for pushes made on this host:
# a sandboxed worker pushes from inside its VM, where the hook runs with the agent's $HOME
# and cannot see this clone, so after such a push the workspace is behind and
# commit_metrics's push is refused (S0 inspection report, finding 8). A fast-forward
# cannot resolve a conflict, so this does not relax commit_metrics's refusal to rebase: a
# workspace that has diverged is refused here, loudly, before anything is emitted.
ff_ops_workspace() {  # ff_ops_workspace  -> 0 current or fast-forwarded; dies otherwise
  git -C "$OPS_WS" pull --ff-only --quiet \
    || die "$OPS_WS cannot fast-forward to the hub (diverged, no upstream, or a local change
  in the way — git says why above). Nothing was emitted. Resolve by hand, then re-run:
      cd $OPS_WS && git status && git pull --rebase"
}

# Commit + push a project's regenerated metrics artifacts. Shared by hive-metrics
# and hive-score, which write only under projects/<project>/metrics/.
#
# The instruments used to stop at "written, not committed", which handed the
# operator back three clerical steps the Phase 1 loop had already collapsed —
# and cost more than tedium: the improver reads only committed instruments, so a
# score that exists solely as an uncommitted working tree is invisible to the
# seat that consumes it (the first improver sitting, 2026-07-27, was bitten by
# exactly that). Regenerating and recording it are one act.
#
# Scoped by pathspec to the project's metrics dir, so unrelated work in the
# operator's clone is never swept into the commit. Nothing staged is a SUCCESS,
# not an error: hive-metrics is deterministic, so re-running it on an unchanged
# spine prefix legitimately produces no diff. On a push failure this REFUSES
# rather than rebasing (retro 2026-07-29 ledger item 13, folded early because
# item 5 below raises this path's firing rate to every close): the commit stays
# local and the operator resolves by hand, because an unattended rebase on a
# shared metrics path — now reached automatically, not run by a watching human
# — risks a silent conflict resolution nobody sees. hive-answer's own
# push -> pull --rebase -> push retry is a separate, pre-existing surface and is
# untouched.
commit_metrics() {  # commit_metrics <project> <commit-message>  -> 0 committed/nothing-to-do, non-zero otherwise
  local msg="$2" spec="projects/$1/metrics"
  git -C "$OPS_WS" add -- "$spec" || { echo "hive: git add failed for $spec in $OPS_WS" >&2; return 1; }
  if git -C "$OPS_WS" diff --cached --quiet -- "$spec"; then
    echo "  no change to commit ($spec is already up to date)"
    return 0
  fi
  git -C "$OPS_WS" commit --quiet -m "$msg" -- "$spec" \
    || { echo "hive: git commit failed for $spec in $OPS_WS (git identity unset, a commit hook, or an index lock?)" >&2; return 1; }
  if ! git -C "$OPS_WS" push --quiet 2>/dev/null; then
    {
      echo "hive: push failed for $OPS_WS — committed LOCALLY, NOT on the hub."
      echo "  Refusing to rebase a shared metrics path unattended (this path is now reached on every"
      echo "  close, so an automatic rebase risks a silent conflict resolution nobody is watching for)."
      echo "  Resolve by hand:"
      echo "      cd $OPS_WS && git pull --rebase && git push"
    } >&2
    return 1
  fi
  echo "  committed + pushed: $spec ($msg)"
}

# The one place the human review-verdict vocabulary is validated — hive-close and
# hive-score both call this so the two enums can never drift apart the way the
# unenforced column did before (retro 1's instrument note: `Rework`, `rework`,
# `Clean`, `clean`, and `minor rework` all landed in the same field). Prints the
# canonical lowercase form, or dies naming the legal values verbatim.
validate_review_verdict() {  # validate_review_verdict <value> -> prints canonical lowercase form
  local v; v=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  case "$v" in
    clean|"minor rework"|rework) printf '%s\n' "$v" ;;
    *) die "--review must be one of: clean | minor rework | rework (case-insensitive), got '$1'" ;;
  esac
}

# The folded board as a JSON array (board-view --json): the machine projection —
# one object per task with task/status/owner/depends_on/review. This is the read
# path the tooling parses instead of the rendered table: a task id wider than the
# table's column wraps across lines, which no awk fragment survives (the bug that
# broke the first wrapped-id close). `--json` prints `[]` and exits 0 on an empty
# board, so callers get a well-formed empty array, never a parse error.
board_json() {  # board_json  -> prints the board as a JSON array (or `[]`)
  hive board-view "$RUN" --json 2>/dev/null
}

# The SAME read, but one that cannot be mistaken for an empty board.
#
# `board_json` swallows stderr, and `die()` inside the `hive()` command substitution
# exits only that subshell — so a stack outage, a missing `jq`, a wrong OMEGA_DIR, or a
# `board-view` regression all collapse to the empty string, which every caller reads as
# "no such task". For hive-launch that is not cosmetic: the absent branch re-emits
# `task.created`, which the reducer applies wholesale and which silently regresses an
# owned or in_review task to fresh (the script says so itself, in the comment above its
# own decision table). The review throttle fails open the same way, at exactly the
# moment the spine is unhealthy.
#
# So a launch-grade read validates its result the way hive-metrics and hive-score
# already validate theirs, and refuses rather than guessing. `[]` is a legitimate
# answer; anything that is not a JSON array is an outage.
board_json_strict() {  # board_json_strict <run>  -> prints the board array, or dies
  local run="$1" out err
  # Keep the machine-readable projection on stdout separate from runtime diagnostics.
  # `podman compose` legitimately writes its external-provider banner to stderr even
  # when the CLI succeeds; merging the streams turns a valid JSON array into invalid
  # input and makes every launch refuse. Preserve stderr in a temporary file so a real
  # failure still explains itself, but successful runtime noise never enters `out`.
  err=$(mktemp "${TMPDIR:-/tmp}/hive-board-json.XXXXXX") \
    || die "cannot create a temporary file for board-read diagnostics"
  if ! out=$( hive board-view "$run" --json 2>"$err" ); then
    cat "$err" >&2
    cli_cmd_hint "$(cat "$err")"
    rm -f "$err"
    die "cannot read the board for run '$run' — the cause is in the output above.
  Refusing to act on an unknown board state: an unreadable board is NOT an empty one,
  and treating it as empty is how a live task gets re-created from scratch."
  fi
  rm -f "$err"
  if ! printf '%s' "$out" | jq -e 'type == "array"' >/dev/null 2>&1; then
    printf '%s\n' "$out" >&2
    die "the board read for run '$run' is not a JSON array (output above) — refusing to
  guess. Most often this host has no jq, or the cli image predates board-view --json."
  fi
  printf '%s' "$out"
}

# Read a task's status off the folded board. Empty if the task is absent.
board_status() {  # board_status <task>  -> prints status
  board_json | jq -r --arg t "$1" '.[] | select(.task == $t) | .status' 2>/dev/null
}

# Read a task's owner off the folded board. Empty if the task is absent or unowned
# (owner is JSON null -> `// empty` prints nothing). Used with board_status to
# enforce the adopt guard's (ready, unowned) precondition.
board_owner() {  # board_owner <task>  -> prints owner (may be empty)
  board_json | jq -r --arg t "$1" '.[] | select(.task == $t) | .owner // empty' 2>/dev/null
}

# List the in_review task ids on RUN, one per line (empty if none). The review-debt
# signal the launch throttle paces against: `blocked` tasks are answer debt and pruned
# tasks are abandoned work, not review debt, so both are deliberately excluded.
board_in_review() {  # board_in_review  -> prints in_review task ids on RUN, one per line
  board_json \
    | jq -r '.[] | select(.status == "in_review" and .pruned != true) | .task' 2>/dev/null
}

# List in_review tasks across EVERY project that has a committed conf, one
# "<run>: <task>" per line. The WIP limit is the operator's review bandwidth, not
# any one project's, so the throttle sums the whole portfolio. Each project's run
# is read straight from its conf's RUN_ID (the committed fact) in a subshell, so
# this never disturbs the caller's RUN and is independent of any HIVE_RUN_ID
# escape hatch (which is single-run and cannot represent N runs).
global_in_review() {  # global_in_review  -> prints "<run>: <task>" lines across all project runs
  local conf r
  for conf in "$OPS_WS"/projects/*/project.conf; do
    [ -f "$conf" ] || continue
    r=$( RUN_ID=""; # shellcheck disable=SC1090
         source "$conf"; printf '%s' "${RUN_ID:-}" )
    [ -n "$r" ] || continue
    # Strict: a project whose board cannot be read makes the WHOLE throttle unsafe, and
    # a throttle that fails open is worse than no throttle — it reports "0 in review"
    # with the same confidence as a genuinely empty queue.
    board_json_strict "$r" \
      | jq -r --arg r "$r" \
        '.[] | select(.status == "in_review" and .pruned != true) | "\($r): \(.task)"'
  done
}

# --- the turn: one harness process, visible, from prompt to classified exit ----------
#
# A TURN is the whole worker lifecycle unit. One harness process runs in the task's tmux
# window, from a kickoff or resume prompt to process exit; the process may disappear
# between turns, and the durable native session id, the workspace state, the report and
# the spine are what actually constitute the worker. `hive-launch` starts the first turn
# and `hive-answer` starts every later one, but BOTH run the same function below, so a
# resumed worker cannot end up on a second, weaker code path.
#
# What it deliberately is NOT: a daemon, a resident process, a watcher, a queue or a
# separately installed command. It is a preamble and a postlude around one child process,
# living in the same script that launches. There is nothing here to keep running after
# the harness exits, which is the whole point — the last thing that went wrong was a
# resident mediator whose absence made a launched pane vanish.
#
# The turn directory, all of it inside the worker's own task root:
#
#   turn.json      the resolved plan for THIS turn, plus run/worker/task identity
#   started.json   the started payload, once emitted
#   stream.jsonl   the harness's structured output, retained verbatim
#   harness.log    the harness's own stderr
#   facts.json     the normalized scan of the stream
#   exit.json      the classification and the evidence behind it
#   finished.json  the terminal payload — written before emitting, replayed on retry
#   summary.txt    the intelligible terminal summary the pane keeps after exit
#   usage.json     the per-message usage rows behind the totals (no message content)

turn_json() {  # turn_json <turn-dir> <jq-filter>
  jq -r "$2" "$1/turn.json"
}

# Read a JSON string array into a bash array, NUL-separated so no element can be split
# or globbed whatever it contains. `while read -d ''` rather than `mapfile -d ''`: the
# latter needs bash 4.4, and this file must run on the oldest bash a supported host
# ships (macOS still ships 3.2).
read_json_array() {  # read_json_array <target-array-name> <jq-filter> <json-file>
  local __name="$1" __filter="$2" __file="$3" __item
  eval "$__name=()"
  while IFS= read -r -d '' __item; do
    eval "$__name+=(\"\$__item\")"
  done < <(jq -j "$__filter"' | . + "\u0000"' "$__file")
}

turn_now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# Keep a worker's window on screen after its turn's process exits.
#
# tmux closes a window the moment its command returns, which would take the turn's
# summary with it and leave an operator looking at an empty session wondering whether a
# worker ever ran. `remain-on-exit` keeps the pane and its final screen, marked dead, and
# `respawn-pane -k` (which is how hive-answer starts the next turn) revives that very
# pane. This is what makes "the window is the task registry" survive a lifecycle where the
# process is expected to end.
#
# Failure is non-fatal and deliberately so: the turn is already running or prepared by the
# time this is called, and losing a display option is not worth losing a launch.
tmux_keep_window() {  # tmux_keep_window <session> <window-name>
  tmux set-option -w -t "=$1:=$2" remain-on-exit on >/dev/null 2>&1 \
    || echo "hive: WARNING could not set remain-on-exit on window '$2'; its pane will close when the turn ends" >&2
}

# The highest-numbered turn directory under a worker's run dir, or empty.
latest_turn() {  # latest_turn <run-dir>
  local d last=""
  for d in "$1"/turns/*/; do
    [ -f "${d}turn.json" ] || continue
    last="${d%/}"
  done
  printf '%s' "$last"
}

# The next turn number, zero-padded so the glob above keeps sorting correctly past nine.
next_turn_id() {  # next_turn_id <run-dir>
  local last n
  last=$(latest_turn "$1")
  if [ -z "$last" ]; then printf '001'; return; fi
  n=$(basename "$last")
  printf '%03d' "$((10#$n + 1))"
}

# Claim a turn, atomically, or fail.
#
# `set -o noclobber` makes `: > file` fail when the file exists, and the create-or-fail is
# one syscall — which is what an atomic claim needs and what a `[ -f ]` test followed by a
# write is not. `flock` would be the other answer and is not available everywhere this
# shell must run (macOS ships none).
#
# The claim carries the claimant's pid so a STALE claim — a runner killed with the host,
# leaving a file nobody will ever remove — can be told from a live one and taken over.
# Without that a single kill would strand a turn forever, which is a worse failure than
# the race it would be protecting against.
claim_turn() {  # claim_turn <turn-dir>  -> 0 claimed, 1 refused (live claimant)
  local td="$1" holder
  if (set -o noclobber; printf '%s' "$$" > "$td/claim") 2>/dev/null; then
    return 0
  fi
  holder=$(cat "$td/claim" 2>/dev/null || true)
  if [ -n "$holder" ] && kill -0 "$holder" 2>/dev/null && [ "$holder" != "$$" ]; then
    return 1
  fi
  # Stale: the claimant is gone (or is us, on a re-entry). Take it over in place — the
  # file already exists, so this is a plain write and cannot race a fresh `noclobber`
  # create, because any competitor is in exactly this same branch and one of us wins the
  # write. What must not happen is two processes proceeding, and the pid check above is
  # what prevents that.
  printf '%s' "$$" > "$td/claim"
  return 0
}

# Whether a turn is still live. The claim file is written before anything else the runner
# does and removed on the way out; a stale claim whose process is gone is NOT live, which
# is what lets `hive-answer` recover a worker whose pane was killed without waiting for
# anything to time out.
turn_is_live() {  # turn_is_live <turn-dir>
  local pid
  # A turn that recorded its terminal fact is over, whatever a leftover claim says.
  # Checking this FIRST closes the pid-reuse window: the runner's pid is freed the moment
  # it exits, the kernel can hand the same number to something unrelated, and a resume
  # refused because an unrelated process now holds that number would be a refusal an
  # operator cannot act on.
  [ ! -f "$1/finished.json" ] || return 1
  [ -f "$1/claim" ] || return 1
  pid=$(cat "$1/claim" 2>/dev/null) || return 1
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null
}

# --- the terminal fact ---------------------------------------------------------------
# Written once and never rewritten. A second call — a retry after a rejected emit, a
# re-run of the pane command — re-sends the SAME bytes, which the spine's content-derived
# idempotency key collapses onto the original event. Rewriting the payload with a fresh
# timestamp would defeat that and leave two contradictory terminal facts for one turn.
emit_turn_finished() {  # emit_turn_finished <turn-dir> [payload]
  local td="$1" payload="${2:-}" task rd
  rd=$(cd "$td/../.." && pwd)
  if [ ! -f "$td/finished.json" ]; then
    [ -n "$payload" ] || die "emit_turn_finished called with no payload and no finished.json"
    printf '%s\n' "$payload" > "$td/finished.json"
  fi
  task=$(turn_json "$td" '.task')
  if ! "$rd/emit-instrument" --type execution.finished --task "$task" \
        --payload "$(cat "$td/finished.json")" >/dev/null; then
    echo "hive-turn: FAILED to emit execution.finished — the payload is preserved at $td/finished.json" >&2
    echo "  Re-run the turn command to replay it; the bytes are identical and the spine deduplicates." >&2
    return 1
  fi
  return 0
}

# ---------------------------------------------------------------------------------
# run_turn — the whole lifecycle. Called by `hive-launch --turn` and nothing else.
# ---------------------------------------------------------------------------------
run_turn() {  # run_turn <turn-dir>
  local TD RUN_DIR
  TD="${1%/}"
  [ -d "$TD" ] || die "turn dir does not exist: $TD"
  [ -f "$TD/turn.json" ] || die "no turn.json in $TD"
  command -v jq >/dev/null 2>&1 || die "jq is required to run a turn"
  RUN_DIR=$(cd "$TD/../.." && pwd)
  [ -x "$RUN_DIR/emit-instrument" ] \
    || die "no executable emit-instrument in $RUN_DIR — the turn runner has no write path"

  # --- 0. claim this turn, before reading or writing anything else -------------------
  # Two runners on one turn would share a stream file, overwrite each other's terminal
  # payload, and — because they would capture different cursors — emit two DIFFERENT
  # `execution.finished` payloads for one turn, which content-addressed idempotency cannot
  # collapse. The claim is the first thing that happens for that reason.
  if ! claim_turn "$TD"; then
    die "turn $(basename "$TD") is already being run by pid $(cat "$TD/claim" 2>/dev/null).
  Two runners on one turn would race for the same native session and write two different
  terminal facts for it. Watch the live one, or kill it and re-run this command."
  fi
  # From here on, every exit path releases the claim. Without the trap a runner killed by
  # the operator would leave a claim its own pid-liveness check can only clear by luck.
  # shellcheck disable=SC2064  # $TD is expanded NOW, deliberately: the trap must not
  # depend on a variable a later line could change.
  trap "rm -f '$TD/claim'" EXIT

  # Already terminal? Replay the recorded fact and stop, so re-running the pane command
  # is safe instead of being a second execution of the same approved turn.
  if [ -f "$TD/finished.json" ]; then
    echo "hive-turn: this turn already recorded a terminal fact; re-emitting it and exiting" >&2
    [ -f "$TD/summary.txt" ] && cat "$TD/summary.txt"
    emit_turn_finished "$TD" || return 1
    return 0
  fi

  local EXEC_ID TASK RUN WORKER ADAPTER ROUTE TURN_ID TURN_KIND RESUMED
  local PINNED_MODEL USAGE_EXTRACTOR ACTIVITY_JQ STRUCTURED CWD
  EXEC_ID=$(turn_json "$TD" '.execution_id')
  TASK=$(turn_json "$TD" '.task')
  RUN=$(turn_json "$TD" '.run_id')
  WORKER=$(turn_json "$TD" '.worker')
  CWD=$(turn_json "$TD" '.cwd // empty')
  ADAPTER=$(turn_json "$TD" '.identity.adapter')
  ROUTE=$(turn_json "$TD" '.identity.route')
  TURN_ID=$(turn_json "$TD" '.turn_id')
  TURN_KIND=$(turn_json "$TD" '.turn_kind')
  RESUMED=$(turn_json "$TD" '.resume_session_id // ""')
  PINNED_MODEL=$(turn_json "$TD" '.identity.model')
  USAGE_EXTRACTOR=$(turn_json "$TD" '.usage_extractor')
  ACTIVITY_JQ=$(turn_json "$TD" '.activity_jq')
  STRUCTURED=$(turn_json "$TD" '.structured_format')

  local ARGV VERSION_ARGV ENV_PAIRS
  read_json_array ARGV '.argv[]' "$TD/turn.json"
  read_json_array VERSION_ARGV '.version_argv[]' "$TD/turn.json"
  read_json_array ENV_PAIRS '(.env | to_entries[] | "\(.key)=\(.value)")' "$TD/turn.json"
  [ "${#ARGV[@]}" -gt 0 ] || die "this turn carries an empty argv"
  [ "${#VERSION_ARGV[@]}" -gt 0 ] || die "this turn carries an empty version_argv"
  # `env -i` builds the child's environment from nothing, so PATH must be among the
  # pairs or `env` cannot resolve the harness at all. The adapter allowlists PATH; this
  # is the assertion a future allowlist edit cannot quietly break.
  case " ${ENV_PAIRS[*]} " in
    *" PATH="*) : ;;
    *) die "the resolved environment carries no PATH; env -i could not resolve the harness" ;;
  esac

  # --- 1. probe the harness version — no model call, no tokens -----------------------
  # Failing here means the turn never happened. That is recorded as a terminal failure
  # with no `started` fact, which is exactly what the projection should show: approved,
  # never started, failed.
  local HARNESS_VERSION VERSION_OUT probe_payload
  if ! VERSION_OUT=$("${VERSION_ARGV[@]}" 2>&1); then
    echo "hive-turn: harness version probe failed: ${VERSION_ARGV[*]}" >&2
    printf '%s\n' "$VERSION_OUT" >&2
    # `unclassified`, not `failed`. The process view is honest — nothing started, exit
    # 127 — but the TASK view has no evidence at all: there is no structured harness
    # terminal to read and no cursor was ever taken, so nothing can be placed relative to
    # this turn. Writing `failed` here would be a classification derived from a preflight
    # exit code, which is the one thing the two-authority rule forbids. The operator is
    # notified either way; `unclassified` tells them the truth about why.
    probe_payload=$(jq -c -n --slurpfile t "$TD/turn.json" --arg fin "$(turn_now)" \
      --arg r "harness did not start; version probe failed" \
      '$t[0] as $p |
       {execution_id: $p.execution_id, purpose: $p.purpose, attempt: $p.attempt,
        identity: $p.identity, outcome: "failure", outcome_certainty: "certain",
        exit_code: 127, finished_at: $fin, model_evidence: "none",
        usage: {status: "unavailable", reason: $r},
        price_basis: $p.price_basis,
        classification: "unclassified",
        classification_reason: "harness_did_not_start: version_probe_failed",
        harness_terminal_kind: "missing", harness_terminal_reason: "version_probe_failed",
        turn_id: $p.turn_id, turn_kind: $p.turn_kind}')
    emit_turn_finished "$TD" "$probe_payload" || true
    return 1
  fi
  HARNESS_VERSION=$(printf '%s\n' "$VERSION_OUT" | harness_version_from)
  [ -n "$HARNESS_VERSION" ] || HARNESS_VERSION="unknown"

  # --- 2. recover, or take a fresh cursor -------------------------------------------
  # RECOVERY FIRST. A turn dir that already holds a stream but no terminal fact is a turn
  # whose process was killed between running and recording — the pane died, the host
  # rebooted. Re-running the harness there would spend a second model call, destroy the
  # only copy of what the first one said, and answer with a cursor taken after events the
  # first turn itself emitted. So the retained evidence is classified INSTEAD, against the
  # cursor that turn actually started from, which `started.json` carries for exactly this.
  local RECOVERING=""
  if [ -s "$TD/stream.jsonl" ] && [ -f "$TD/started.json" ]; then
    RECOVERING=1
    echo "hive-turn: RECOVERING turn $(basename "$TD") — it has a retained stream and no" >&2
    echo "  terminal fact, so its process died between running and recording. Classifying" >&2
    echo "  the evidence it left; the harness is NOT run again." >&2
  fi

  # The cursor is read BEFORE the harness can write anything, and everything the
  # classifier considers must be strictly after it. That is what stops a PRIOR turn's
  # `task.blocked` from being read as this turn's exit — the most likely way to get an
  # exit wrong. On a recovery it is read back from `started.json` rather than re-taken,
  # because the window that matters is the one the dead process ran in.
  local CURSOR CURSOR_JSON
  if [ -n "$RECOVERING" ]; then
    CURSOR_JSON=$(jq -r '.spine_cursor // "null"' "$TD/started.json")
  else
    CURSOR=""
    CURSOR=$(hive head-seq "$RUN" 2>/dev/null) || CURSOR=""
    case "$CURSOR" in
      ''|*[!0-9]*) CURSOR_JSON="null" ;;
      *) CURSOR_JSON="$CURSOR" ;;
    esac
  fi
  case "$CURSOR_JSON" in
    ''|*[!0-9]*) CURSOR_JSON="null" ;;
  esac
  if [ "$CURSOR_JSON" = "null" ]; then
    echo "hive-turn: WARNING the spine head for run '$RUN' could not be read before this" >&2
    echo "  turn. Nothing can be placed relative to a cursor that does not exist, so this" >&2
    echo "  turn will be recorded as unclassified(cursor_unavailable) however it ends." >&2
    echo "  The evidence is kept; continue the worker with hive-answer --resume-only." >&2
  fi

  # --- 3. start the harness, then say so --------------------------------------------
  # `started.json` is written BEFORE the child exists and carries the cursor, because it
  # is the only durable record of the window this turn ran in. A recovery reads it back;
  # without it, a killed turn could only be re-classified against a window that had
  # already moved. `spine_cursor` is local state and is deliberately not on the emitted
  # payload — `execution.started`'s own sequence already IS that cursor on the spine.
  local STARTED_PAYLOAD
  if [ -z "$RECOVERING" ]; then
    STARTED_PAYLOAD=$(jq -c -n --slurpfile t "$TD/turn.json" \
      --arg v "$HARNESS_VERSION" --arg st "$(turn_now)" \
      '$t[0] as $p |
       {execution_id: $p.execution_id, purpose: $p.purpose, attempt: $p.attempt,
        identity: $p.identity, harness_version: $v,
        model_requested: $p.model_requested, started_at: $st,
        turn_id: $p.turn_id, turn_kind: $p.turn_kind,
        resumed_session_id:
          (if ($p.resume_session_id // "") == "" then null else $p.resume_session_id end)}')
    printf '%s\n' "$STARTED_PAYLOAD" \
      | jq -c --argjson cur "$CURSOR_JSON" '. + {spine_cursor: $cur}' > "$TD/started.json"
    if ! "$RUN_DIR/emit-instrument" --type execution.started --task "$TASK" \
          --payload "$STARTED_PAYLOAD" >/dev/null; then
      # A missing `started` is a gap in the record but not a reason to abandon a turn
      # about to run. Say so loudly and carry on to the terminal fact, which matters more.
      echo "hive-turn: WARNING could not emit execution.started (payload kept at $TD/started.json)" >&2
    fi
  fi

  {
    echo
    echo "  hive turn $TURN_ID ($TURN_KIND) — task $TASK   worker $WORKER"
    echo "    route $ROUTE   model $PINNED_MODEL   harness $HARNESS_VERSION   adapter $ADAPTER"
    [ -n "$RESUMED" ] && echo "    resuming native session $RESUMED"
    echo "    execution $EXEC_ID   cursor ${CURSOR_JSON}   stream $TD/stream.jsonl"
    echo "  ------------------------------------------------------------------"
  } >&2

  # --- 4. run it, retaining the stream AND rendering it -----------------------------
  # Two consumers of one stdout, and both are required: `tee` retains the structured
  # stream verbatim as evidence, and the renderer turns it into something an operator can
  # actually watch. A raw JSON stream alone is retained evidence, not an operator
  # interface.
  #
  # The renderer reads with `jq -R` (RAW input) on purpose. A malformed or truncated line
  # must render as a marker and never kill the renderer — the renderer is the operator's
  # only view of a live worker, and one bad line must not blind it.
  #
  # stdin is /dev/null: both shipped harnesses run non-interactively, and a harness left
  # attached to a terminal it will never read from is how a pane hangs looking alive.
  # The harness starts in the worker's workspace clone, not wherever this script was
  # invoked. tmux already opens the pane there, but `hive-launch --turn` must behave the
  # same way when an operator runs it by hand in a recovery terminal — a turn whose cwd
  # depends on the caller is a turn that reads a different CLAUDE.md.
  [ -z "$CWD" ] || cd "$CWD" || die "cannot enter the worker's workspace clone: $CWD"
  # Compile the renderer's program ONCE, before the harness starts. A jq program that
  # does not compile exits immediately, `tee` then takes EPIPE, and the harness is killed
  # mid-turn by its own display code — a pane bug becoming a worker death. So the program
  # is checked first and a broken one degrades to raw passthrough with a warning, which is
  # ugly and honest rather than fatal and mysterious.
  local RENDER_OK=1
  if [ "$STRUCTURED" = "jsonl" ]; then
    if ! printf '' | jq -R -r "$ACTIVITY_JQ" >/dev/null 2>&1; then
      RENDER_OK=""
      echo "hive-turn: WARNING this adapter's activity renderer did not compile; the pane" >&2
      echo "  will show the raw stream. The turn itself is unaffected and the stream is" >&2
      echo "  retained either way." >&2
    fi
  fi

  local RC=0
  # The pid of THIS runner, so the operator can see who holds the turn. The CLAIM file
  # above is what actually prevents a second runner; this is the readable companion to it.
  printf '%s' "$$" > "$TD/pid"
  if [ -n "$RECOVERING" ]; then
    # The exit code the dead process returned is unknowable — the process that would have
    # reported it is gone. It is recorded as absent rather than as a zero that would read
    # as a clean exit.
    RC=""
    cat "$TD/summary-recovery.txt" 2>/dev/null || true
  else
    : > "$TD/stream.jsonl"
    set +e
    if [ "$STRUCTURED" = "jsonl" ] && [ -n "$RENDER_OK" ]; then
      env -i "${ENV_PAIRS[@]}" "${ARGV[@]}" < /dev/null 2>>"$TD/harness.log" \
        | tee -a "$TD/stream.jsonl" \
        | jq -R -r --unbuffered "$ACTIVITY_JQ"
      RC=${PIPESTATUS[0]}
    else
      # No structured surface (the `generic` adapter). The output is still retained and
      # still shown; it simply cannot be scanned, and the classification says so.
      env -i "${ENV_PAIRS[@]}" "${ARGV[@]}" < /dev/null 2>>"$TD/harness.log" \
        | tee -a "$TD/stream.jsonl"
      RC=${PIPESTATUS[0]}
    fi
    set -e
  fi

  # --- 5. scan the stream and classify the exit -------------------------------------
  # One call, and the only place either decision is made: the same code answers a live
  # turn and a later re-classification of the same saved bytes, so the two can never
  # disagree.
  local TURN_OUT RC_JSON
  RC_JSON="${RC:-null}"
  if ! TURN_OUT=$(jq -n \
        --arg a "$ADAPTER" --rawfile s "$TD/stream.jsonl" \
        --argjson rc "$RC_JSON" --argjson cur "$CURSOR_JSON" \
        --arg run "$RUN" --arg task "$TASK" --arg worker "$WORKER" \
        --arg tid "$TURN_ID" --arg tk "$TURN_KIND" --arg route "$ROUTE" \
        '{adapter:$a, stream:$s, exit_code:$rc, cursor:$cur, run:$run, task:$task,
          worker:$worker, turn_id:$tid, turn_kind:$tk, route:$route}' \
        | hive harness-turn); then
    # The classifier itself failed to run. That is not a licence to guess an outcome: the
    # stream is on disk, the cursor is on the started fact, and re-running the turn
    # command replays the classification against the very same bytes.
    echo "hive-turn: the exit classifier could not run; the stream is preserved at $TD/stream.jsonl" >&2
    TURN_OUT=$(jq -n --argjson rc "$RC_JSON" --argjson cur "$CURSOR_JSON" \
      '{ok:true,
        facts:{terminal:{kind:"missing",reason:"unknown",
                         detail:"the classifier did not run"},
               session_id:null, model_resolved:null, harness_version:null, usage:null,
               records:0, malformed:0, truncated:false, digest:"",
               unavailable_reason:"the classifier did not run", notes:[]},
        exit:{classification:"unclassified",
              classification_reason:"classifier_unavailable",
              task_disposition:null, terminal_event_seq:null,
              harness_terminal_kind:"missing", harness_terminal_reason:"unknown",
              exit_code:$rc, spine_cursor:$cur, spine_basis:"unavailable",
              harness_failed_after_disposition:false, considered_events:0},
        summary:["  [?] the exit classifier could not run; the evidence is retained"]}')
  fi
  printf '%s' "$TURN_OUT" | jq '.facts' > "$TD/facts.json"
  printf '%s' "$TURN_OUT" | jq '.exit'  > "$TD/exit.json"

  # --- 6. read the consumption surface ----------------------------------------------
  # Never fatal. An unreadable surface is `unavailable` with a named reason, which is a
  # legitimate record; losing the terminal fact over a parser problem would not be.
  local USAGE_JSON MODEL_RESOLVED MODEL_EVIDENCE MODEL_MISMATCH SRC REASON UOUT
  USAGE_JSON='{"status":"unavailable","reason":"usage was never extracted"}'
  MODEL_RESOLVED=""; MODEL_EVIDENCE="none"; MODEL_MISMATCH="false"
  SRC=""; REASON=""
  case "$USAGE_EXTRACTOR" in
    claude-code-transcript)
      local sid cfg
      sid=$(turn_json "$TD" '.usage_hint.session_id // empty')
      cfg=$(turn_json "$TD" '.usage_hint.config_dir // empty')
      [ -n "$cfg" ] || cfg="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
      if [ -z "$sid" ]; then
        REASON="no session id was pinned, so the transcript cannot be located"
      else
        # Search rather than recompute the project-slug directory: the slug rule is the
        # harness's, not ours, and a wrong guess would silently read nothing.
        SRC=$(find "$cfg/projects" -maxdepth 2 -type f -name "$sid.jsonl" 2>/dev/null | head -1)
        [ -n "$SRC" ] || REASON="no transcript named $sid.jsonl under $cfg/projects"
      fi
      ;;
    codex-turn-stream)
      # Codex reports its usage inside the very stream this turn already retained, so the
      # evidence and the totals come from one file and cannot describe two different runs.
      SRC="$TD/stream.jsonl"
      ;;
    fake-usage-file)
      SRC=$(turn_json "$TD" '.usage_hint.usage_file // empty')
      if [ -z "$SRC" ] || [ ! -f "$SRC" ]; then
        REASON="fake usage file not present"; SRC=""
      fi
      ;;
    none)
      REASON=$(turn_json "$TD" '.unproven_reason // "harness has no usage surface established on this deployment"')
      ;;
    *)
      REASON="no usage extractor named '$USAGE_EXTRACTOR' on this deployment"
      ;;
  esac
  if [ -z "$SRC" ]; then
    USAGE_JSON=$(jq -c -n --arg r "$REASON" '{status:"unavailable", reason:$r}')
  elif UOUT=$( hive harness-usage --extractor "$USAGE_EXTRACTOR" \
                 --pinned-model "$PINNED_MODEL" < "$SRC" ); then
    USAGE_JSON=$(printf '%s' "$UOUT" | jq -c '.usage')
    MODEL_RESOLVED=$(printf '%s' "$UOUT" | jq -r '.model_resolved // empty')
    MODEL_EVIDENCE=$(printf '%s' "$UOUT" | jq -r '.model_evidence')
    MODEL_MISMATCH=$(printf '%s' "$UOUT" | jq -r '.model_mismatch')
    # The audit trail: the per-message rows behind the totals, and nothing else. No
    # message content ever reaches this file.
    printf '%s' "$UOUT" | jq '{rows, notes, main_chain_models}' > "$TD/usage.json"
    USAGE_JSON=$(printf '%s' "$USAGE_JSON" \
      | jq -c --arg ref "$TD/usage.json" '. + {evidence_ref: $ref}')
  else
    USAGE_JSON=$(jq -c -n --arg r "the usage extractor failed to run" \
      '{status:"unavailable", reason:$r}')
  fi

  # --- 7. the terminal fact ----------------------------------------------------------
  # `outcome` stays the PROCESS view it has always been, and `classification` is the new,
  # separate answer about the TASK. Keeping both means no pre-cutover reader has to learn
  # that `success` acquired a second sense, and no OS exit code can ever become a
  # `task.failed`.
  # `interrupted` is the honest process view for a recovery: the runner did not reap
  # this process and cannot say how it ended, which is what `outcome_certainty` exists to
  # record.
  local OUTCOME="success" CERTAINTY="certain" FINISHED
  if [ -n "$RECOVERING" ]; then
    OUTCOME="interrupted"; CERTAINTY="uncertain"
  elif [ "$RC" -ne 0 ]; then
    OUTCOME="failure"
  fi
  # The model check is a stop-line, not a warning: a turn whose harness reports a model
  # other than the one the operator signed for did not execute the approved route,
  # whatever its exit code.
  if [ "$MODEL_MISMATCH" = "true" ]; then
    echo "hive-turn: MODEL MISMATCH: pinned '$PINNED_MODEL', harness reported '$MODEL_RESOLVED' — recording terminal failure" >&2
    OUTCOME="failure"
  fi

  FINISHED=$(jq -c -n \
    --slurpfile t "$TD/turn.json" --slurpfile x "$TD/exit.json" --slurpfile f "$TD/facts.json" \
    --arg outcome "$OUTCOME" --arg certainty "$CERTAINTY" --arg fin "$(turn_now)" \
    --arg resolved "$MODEL_RESOLVED" --arg evidence "$MODEL_EVIDENCE" \
    --argjson usage "$USAGE_JSON" --argjson code "$RC_JSON" \
    '$t[0] as $p | $x[0] as $e | $f[0] as $facts |
     {execution_id: $p.execution_id, purpose: $p.purpose, attempt: $p.attempt,
      identity: $p.identity, outcome: $outcome, outcome_certainty: $certainty,
      exit_code: $code, finished_at: $fin,
      model_resolved: (if $evidence == "harness-reported" then $resolved else null end),
      model_evidence: $evidence, usage: $usage, price_basis: $p.price_basis,
      classification: $e.classification,
      classification_reason: $e.classification_reason,
      task_disposition: $e.task_disposition,
      terminal_event_seq: $e.terminal_event_seq,
      harness_terminal_kind: $e.harness_terminal_kind,
      harness_terminal_reason: $e.harness_terminal_reason,
      spine_cursor: $e.spine_cursor, spine_basis: $e.spine_basis,
      harness_failed_after_disposition: $e.harness_failed_after_disposition,
      turn_id: $p.turn_id, turn_kind: $p.turn_kind,
      session_id: $facts.session_id,
      stream_digest: (if $facts.digest == "" then null else $facts.digest end),
      stream_records: $facts.records, stream_malformed: $facts.malformed,
      stream_truncated: $facts.truncated}')

  # --- 8. the summary the pane keeps after the process is gone ------------------------
  # Written to a file AND printed, because the pane is where an operator looks and the
  # file is what a later recovery reads. The pane keeps the printed copy after the
  # process is gone, which is the difference between a window that ended and a window
  # that vanished.
  printf '%s' "$TURN_OUT" | jq -r '.summary[]' > "$TD/summary.txt"
  cat "$TD/summary.txt"
  # Kept so a later recovery can re-show what this turn's pane showed, rather than
  # printing a summary that describes only the recovery.
  cp "$TD/summary.txt" "$TD/summary-recovery.txt" 2>/dev/null || true

  # An unrecorded terminal fact is the ONE outcome this whole path exists to prevent, so
  # it is never a zero exit. The payload is on disk and re-running the command replays it
  # byte-for-byte; what must not happen is a pane that closes green over a turn the spine
  # has no record of.
  if ! emit_turn_finished "$TD" "$FINISHED"; then
    rm -f "$TD/pid"
    return 70
  fi
  rm -f "$TD/pid"
  # A recovery has no exit code of its own to return; the terminal fact is the product.
  [ -n "$RC" ] || return 0
  return "$RC"
}

# --- pre-registering the worker's directory as trusted ---------------------------------
#
# Claude Code and Codex each ask, on first use of a directory, whether its contents are
# trusted, and record the answer per absolute path — `~/.claude.json` under
# `projects.<path>.hasTrustDialogAccepted`, `~/.codex/config.toml` under
# `[projects."<path>"] trust_level`. Every launch mints a fresh task root, so every launch
# asks, and the worker sits on the dialog until a human answers it.
#
# The question is being put to the wrong party. `hive-launch` created that directory
# seconds earlier and cloned into it from the hub and the canonical checkout; the operator
# answering "yes" is relaying what the launcher already knows. So the launcher records it.
#
# This is NOT auto-consent, and the distinction is worth keeping sharp: "workers trust the
# task roots my own launcher minted" is one operator policy, applied mechanically. A process
# that watched panes and answered whatever dialog appeared would be something else entirely,
# because the next dialog might be a licence agreement.
#
# Measured 2026-09-09: trust is EXACT PATH, not a prefix. A trusted parent does not cover a
# child, so one entry for ~/work would not do — hence per-root registration, and hence the
# pruning below, without which these files grow by one stanza per task forever (15 stale
# codex entries had accumulated, the oldest from August, all naming deleted directories).
: "${HIVE_CLAUDE_CONFIG:=$HOME/.claude.json}"
: "${HIVE_CODEX_CONFIG:=$HOME/.codex/config.toml}"

# An EMPTY <abs-dir> means prune only, registering nothing. That is what a cleanup run
# needs: it has just deleted the roots whose entries are now collectable, and it has no
# directory it wants to add.
trust_dir_claude() {  # trust_dir_claude [<abs-dir>]
  local dir="${1:-}" cfg="$HIVE_CLAUDE_CONFIG"
  python3 - "$cfg" "$dir" <<'PY' || echo "  trust: WARNING could not record Claude trust for $dir (it will ask)" >&2
import json, os, sys, tempfile
cfg, wanted = sys.argv[1], sys.argv[2]
try:
    with open(cfg) as fh:
        doc = json.load(fh)
except FileNotFoundError:
    doc = {}
except (OSError, ValueError):
    # A config we cannot parse is one we must not rewrite: it is the operator's, it holds
    # far more than trust, and a launcher that truncates it has done real damage to fix a
    # dialog. Leave it and let the worker ask.
    sys.exit(1)
projects = doc.setdefault("projects", {})
if wanted:
    projects.setdefault(wanted, {})["hasTrustDialogAccepted"] = True
# Prune entries naming directories that no longer exist. Only ever entries this launcher
# would itself have created — under the work root — so an operator's own project entries,
# with their history and allowlists, are never touched.
work_root = os.environ.get("WORK_ROOT") or os.path.join(os.path.expanduser("~"), "work")
for path in [p for p in projects if p != wanted]:
    if path.startswith(work_root + os.sep) and not os.path.isdir(path):
        del projects[path]
d = os.path.dirname(os.path.abspath(cfg)) or "."
fd, tmp = tempfile.mkstemp(dir=d, prefix=".hive-trust-")
try:
    with os.fdopen(fd, "w") as fh:
        json.dump(doc, fh, indent=2)
    os.replace(tmp, cfg)          # atomic: a crash mid-write must not lose the config
except BaseException:
    os.path.exists(tmp) and os.unlink(tmp)
    raise
PY
}

trust_dir_codex() {  # trust_dir_codex [<abs-dir>]
  local dir="${1:-}" cfg="$HIVE_CODEX_CONFIG"
  mkdir -p "$(dirname "$cfg")" 2>/dev/null || true
  python3 - "$cfg" "$dir" <<'PY' || echo "  trust: WARNING could not record Codex trust for $dir (it will ask)" >&2
import os, re, sys, tempfile
cfg, wanted = sys.argv[1], sys.argv[2]
try:
    text = open(cfg).read()
except FileNotFoundError:
    text = ""
except OSError:
    sys.exit(1)
# Line-oriented rather than a TOML round-trip: the stdlib can read TOML and cannot write it,
# and this file carries the operator's model defaults and MCP server blocks. Rewriting it
# through a lossy parser to add one stanza is not a trade worth making. Only stanzas of the
# exact shape this function writes are ever touched.
head = re.compile(r'^\[projects\."(.+)"\]\s*$')
out, i, lines, seen = [], 0, text.splitlines(), False
work_root = os.environ.get("WORK_ROOT") or os.path.join(os.path.expanduser("~"), "work")
while i < len(lines):
    m = head.match(lines[i])
    if not m:
        out.append(lines[i]); i += 1; continue
    path = m.group(1)
    block = [lines[i]]; i += 1
    while i < len(lines) and not lines[i].startswith("["):
        block.append(lines[i]); i += 1
    if path == wanted:
        seen = True
        out.extend(block)
    elif path.startswith(work_root + os.sep) and not os.path.isdir(path):
        pass                      # a stanza for a task root that no longer exists
    else:
        out.extend(block)
if wanted and not seen:
    if out and out[-1].strip():
        out.append("")
    out.append('[projects."%s"]' % wanted)
    out.append('trust_level = "trusted"')
d = os.path.dirname(os.path.abspath(cfg)) or "."
fd, tmp = tempfile.mkstemp(dir=d, prefix=".hive-trust-")
try:
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(out).rstrip("\n") + "\n")
    os.replace(tmp, cfg)
except BaseException:
    os.path.exists(tmp) and os.unlink(tmp)
    raise
PY
}

# Which store, if any, this harness reads. Absent from the case is the answer for a harness
# whose trust the launcher does not own: Antigravity's is inside its sandbox, seeded by the
# kit that builds it, and a harness nobody has measured must ask rather than be assumed.
register_workspace_trust() {  # register_workspace_trust <harness> <abs-dir>
  [ -n "${2:-}" ] || return 0
  case "$1" in
    claude-code|claude) trust_dir_claude "$2"; echo "  trust:  $2 (Claude)" ;;
    codex)              trust_dir_codex  "$2"; echo "  trust:  $2 (Codex)" ;;
  esac
}

# Prune both stores without registering anything. Called by `hive-cleanup` once it has
# deleted the roots that make entries collectable — per-root would rewrite the files
# dozens of times for one net effect.
prune_trust_stores() {
  trust_dir_claude ""
  trust_dir_codex ""
}
