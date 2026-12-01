---
name: agent-bridge
description: >-
  Multi-agent delegation and communication for Claude, Cursor, Codex, and agy. Use for closed briefs,
  isolated worktrees, cross-review, status requests, or "mándale esto al otro agente". Covers live
  sessions, headless CLIs, tmux, SSH, quota-aware model selection, and Bridge 2.0 identity, handoff, and verification.
---

# Agent bridge

Choose the channel that reaches the intended agent and preserves the context the task needs.
Read `verify-first` before reporting success or accepting another agent's findings. A delegated
result is a hypothesis until the receiving coordinator verifies it (for test runs see "once per
tree state").

## Choose a channel

| Channel | Destination | Context | Collect the answer |
|---|---|---|---|
| Native peer listing and messaging, such as `ListAgents` / `SendMessage` | Peers supported by that runtime | Existing thread | Use its completion notification or wait tool |
| `cursor-agent -p`, `codex exec`, `agy -p=` | New local agent | Full context must be in the brief | Read stdout, report, and exit status |
| `copilot -p` | New local agent (GitHub Copilot CLI) | Single prompt; without `--allow-all-tools` it answers but runs no tools; optional `--add-dir` | Read JSONL result or stdout |
| `tmux send-keys` / `capture-pane` | Existing TUI session | Existing thread | Capture the pane; no push notification |
| `/usr/bin/ssh` plus headless agent | Remote server or device | New brief, or explicitly resumed context | Collect stdout/JSON output and exit status |

Peer tools only list agents in their supported runtime and account. An absent peer entry does
not prove that an unrelated CLI or remote session is absent.

## Coordinate with economical models

Use a current economical model family for implementation, tests, bulk searches, and first-pass
reviews. Reserve stronger models for consequential design, production, authentication,
deployment, and difficult debugging decisions. Check the live catalog before pinning an ID;
examples include `gpt-6.2-sol`, `composer-2.5`, and `gemini-4-hydrogen-medium`.
These examples are not a current availability or pricing guarantee.

When acting as the stronger coordinator, plan, divide ownership, write closed briefs, evaluate
evidence, and integrate. Delegate mechanical execution. Take over after two consecutive live
verification failures on the same brief, or when a decision requires the coordinator's judgment.
An executor follows its assigned scope and does not take over root coordination.

### Selection policy

No agent or model should be a permanent favorite; explicit user preferences take precedence,
accompanied by a warning if the chosen route has constraints. Measure quota once, at the root:
`agent-usage --json > usage.json`, then `bridge-models select ... --usage usage.json` (without
`--usage`, `select` calls `agent-usage --json` itself, so running both measures twice). Put the
file path in the brief; lower layers reuse it and re-measure only after a `quota reached` error
or when the file is older than 30 minutes. Then check the repository delegation log and apply the
task-class table below. The bundled `scripts/bridge-models select` helper automates this ranking
(see "Shared benchmark and model selection"):

```bash
agent-usage --json > usage.json   # once, at the root
bridge-models select --class intermediate --host <host> --usage usage.json
bridge-models select --class review --host <host> --executor codex --usage usage.json
bridge-models select --class intermediate --host <host> --usage usage.json --prefer cursor:<model>
```

| Task class | Selection guideline |
|---|---|
| `trivial` | Direct execution by default; `--separable` can select an economical session subagent if plan buckets are measured and usable |
| `intermediate` | Economical external models compete with session subagents; external usage below 50% wins; unknown quota is never free; ties resolve by accepted history, then cost |
| `complex` | High-capability models; native expensive models require explicit justification (`--justify`) or user preference |
| `audit`, `review` | Independent reviewer on a distinct channel from the executor; never self-approval |

Quota bands: `<50%` (usable), `50%–<85%` (acceptable, watch it), `≥85%` (stopped / blocked).
Unknown quota is not free quota. An active provider limit or local block (`bridge-models block`)
excludes the model without silent substitution. A per-machine launcher script can wrap the
individual channels and tmux sessions.

## Isolate and close the brief

Keep the process proportional. A task under about 15 minutes, or one that touches one file, is
done directly or with a prompt-only brief (objective, allowed files, one check): skip
`bridge-handoff`, the JSON contract, and cross-review. Use the full contract when work spans
sessions, hosts, parallel executors, or risky code.

- Assign one worktree per executor: `git worktree add ../app-worker -b task/worker`.
- Prohibit commits to the production branch. The coordinator reviews the diff and the test
  evidence, and integrates.
- Run the full required checks once per tree state; no layer repeats a run it can read:
  - While iterating, an executor or sub-executor runs only the tests of what it touched.
  - The full checks run once, by whoever produced the final tree of the delivery, with the tree
    clean. Save the raw output as `raw-checks.txt`, headed by the command, the exit code, and
    `git rev-parse HEAD`. Save it outside the worktree (the task folder), or declare it in
    `expected_artifacts` and `allowed_files`; a copy left undeclared inside the worktree makes
    `git status --porcelain` non-empty and defeats the clean-tree test.
  - The layer above checks that file instead of re-running, and reads only its header
    (`head -n 5`), never the whole output: a large log read in full costs the same context as
    running the suite again. Only on a failed exit code read more, and then the tail
    (`tail -n 40`) or a `grep` for the failing test. When `git rev-parse HEAD` matches the
    recorded commit and the tree is clean (`git status --porcelain` shows nothing but declared
    artifacts), the run counts. Spend the effort on
    what a test run does not show: the diff against the brief and one live check of the
    requested behavior.
  - Re-run the full checks only when the tree changed after the recorded run (a non-fast-forward
    merge, a rebase, your own edits), the evidence is missing or its commit does not match, the
    checks must also pass on another host or OS, or the change is risky code (servers,
    authentication, deploy path) that warrants an independent run. State which reason applied.
  - Never repeat a passing run on an unchanged tree "to be sure". Name a flaky test and report
    it; do not loop the suite.
  - `bridge-verify --run-checks` and `bridge-handoff ... --run-checks` always execute the checks.
    The layer that owns the full checks is the one that runs `--set verified --run-checks`, and
    that run IS the recorded run. Intermediate layers stop at `submitted`, pass `raw-checks.txt`
    up, and do not call `--set verified`. Plain `bridge-verify` without `--run-checks` exits 2
    (`unverified`, `checks_not_run`), so read its scope, diff, and artifact fields, not its verdict.
  - Name the owner in the brief ("full checks: run once by <role>, saved to raw-checks.txt").
- Run tasks in parallel only when allowed-file lists are disjoint and neither needs the other's
  output. Worktrees prevent interference during execution, not merge conflicts.
- State objective, branch, baseline commit, allowed and forbidden files, expected artifacts,
  completion criteria, commands and working directories, time limit, stop conditions, open
  questions, and the coordinator's live validation expectation.
- Identify existing uncommitted changes so an executor does not overwrite them. Include concrete
  code findings that avoid repeating research. Put durable context in the repository.
- Explicitly require `bridge-whoami` and `verify-first`; do not assume an agent will infer the
  relevant skills from a catalog. `bridge-verify` belongs to the layer that owns verification:
  an executor does not run it (before `done` it always reports `unverified`).

Append this instruction to each brief:

> Apply `verify-first` (`~/.agents/skills/verify-first/SKILL.md`) before asserting anything.
> Supply a claim / command / output table. Mark unmeasured statements as hypotheses. Before
> concluding absence, show a reliable search and explain why an empty result is meaningful.
> End with what you did not verify.

Use [brief-template.md](references/brief-template.md) for the persistent brief and
[handoff-contract.md](references/handoff-contract.md) for the JSON contract.

## Bridge 2.0: identity and bounded handoffs

At delegation start and on receiving a brief, run `bridge-whoami --json`. Use its `agent_family`
as `caller_agent` unless the contract independently corroborates another identity. Inherited
environment signals can conflict; use `unknown` rather than guessing.

| Field | Responsibility |
|---|---|
| `caller_agent` | Current invoker, observed or `unknown` |
| `coordinator_agent` | Root coordinator; receiving a brief does not assign this role |
| `executor_agent` | Assigned executor |

| Counter | Increment | Maximum |
|---|---|---|
| `delegation_depth` | Each coordinator-to-executor handoff; root is zero | 2 |
| `recovery_count` | New execution after interrupted, failed, or cancelled execution of the same task | 2 |
| `round_count` | Coordinator correction after submission | 3 |

Do not re-delegate unless explicitly authorized and depth remains. A timeout is
`status: interrupted` with `interrupt_class: timeout`, never a separate status value.
A recovery retains `task_id`, creates `execution_id`, and increments the recovery counter.
A correction round is not a recovery.

Delivery, verification, and acceptance have separate owners:

| Stage | Owner | Meaning |
|---|---|---|
| `submitted` | Executor | Artifacts and report delivered |
| Evidence report | `bridge-verify` | Baseline diff, scope, artifacts, required checks |
| `verified` / `accepted` | Coordinator or permitted independent verifier | Contract transition and acceptance decision |

`bridge-verify` reports `evidence_ok`, `evidence_failed`, or `unverified`; it does not accept its
own result. Executor self-report is not independent verification.

### Automatic handoff

Every mutation needs a fresh request identifier and the current `--expect-revision`. Generate
identifiers at runtime rather than copying identifiers from another session.

```bash
bridge-handoff new --input brief.json --request-id "$(uuidgen)"
bridge-handoff status "$TASK" --set running --expect-revision 1 --request-id "$(uuidgen)" --note "Started"
bridge-handoff done "$TASK" --result ./REPORT.md --expect-revision 2 --request-id "$(uuidgen)" --note "Submitted"
# only the layer that owns the full checks
bridge-handoff status "$TASK" --set verified --run-checks --expect-revision 3 --request-id "$(uuidgen)" --note "Checks collected"
bridge-handoff status "$TASK" --set accepted --expect-revision 4 --request-id "$(uuidgen)" --note "Accepted"
```

The `new` line belongs to the coordinator. The `running` and `done` lines belong to the
executor; verification and acceptance belong to the appropriate coordinator or verifier. Read the actual revision rather than assuming the
example values after a retry or correction.

If a sandbox prevents reliable identity observation, the coordinator supplies the one-time
`execution_token` emitted by `new`, `--retry`, or `--round` to the executor through its prompt or
`BRIDGE_EXECUTION_TOKEN`. Only its hash belongs in the contract. Do not put the token in reports,
logs, or the persistent brief. It authorizes executor mutations, not identity or independence.
Coordinator and verifier operations must not use a token.

For tasks scoped purely to a remote host or external environment without a local repository diff,
use `repo_scope: "none"` in the handoff contract so Git baseline inspection is bypassed while
still requiring readable non-directory expected artifacts and passing required checks.
Unmodified preexisting untracked files are captured in `baseline_untracked` at creation and do not
count as scope violations. State writes are verified atomically by re-reading and parsing before rename.

The contract records ownership and prevents overlapping active briefs for the same repository
unless overlap is explicitly authorized. Revisions prevent stale writes; request IDs support
idempotent replay. Respect lock errors and do not force-unlock a live process. Journal effects
are persisted in `data/bridge/events.jsonl`; terminal deliveries are logged in
`data/logs/<date>-log.md`. Use reconciliation for a pending journal effect.

`bridge-handoff` exits: 0 success/replay, 1 transition/permission/cycle/scope/budget,
2 I/O, 3 usage/contract, 4 revision/lock. Follow the reference contract for detailed transitions,
lock ordering, state-path exclusions, and independence classifications.

## Headless local agents

A fresh agent needs the complete closed brief in its prompt or an accessible brief file.
Inspect installed CLI documentation and permissions before invoking these examples.

```bash
codex exec --skip-git-repo-check -C "$TASK_DIR" -m gpt-6.2-sol \
  -c model_reasoning_effort=medium -o "$TASK_DIR/final-message.md" - < "$TASK_DIR/brief.md"
cursor-agent -p --mode ask --output-format text "Read-only question"
cursor-agent -p --trust --force --output-format stream-json --stream-partial-output \
  --model composer-2.5 "$(cat "$TASK_DIR/brief.md")"
agy --model gemini-4-hydrogen-medium -p="$(cat "$TASK_DIR/brief.md")"
```

`--force` and other permission-bypass flags grant broad capabilities. Use only within the
user's authorized scope and an isolated workspace; do not assume local aliases provide them.
Check effective aliases and executable paths. Headless permission prompts can stall a job.
Attach agy's prompt to `-p=` to avoid argument ambiguity.

Cursor rules can depend on the working directory and its ancestors. Supply the full contract
when running outside the usual workspace; do not assume a home-directory rule is loaded.
For supported rule locations consult [Cursor CLI documentation](https://cursor.com/docs/cli/using)
and verify installed behavior with a harmless marker probe.

Keep the shell session until the process exits, collect its exit code and report, and notify the
user proactively. Use bounded waits and progress updates. Streamed JSON exposes progress;
text output may remain buffered. A reconnect message does not prove a job is still progressing.
Before retrying, inspect processes and artifacts to avoid duplicate work.

- Redirect headless output to a file in the task folder and poll it with `tail -n 5` or `wc -l`;
  never read a stream or transcript whole. Read the report file, not stdout.

Cursor resumes must use the directory where the chat was created:
`cursor-agent --resume <session-id>`. For a long task, record the directory and session ID in a
private handoff, rather than relying on `--continue` from another folder.

## Existing sessions through tmux

Inspect before sending: identify the pane, current command, directory, and whether it is busy.

```bash
tmux list-panes -a -F '#{session_name}:#{window_index}.#{pane_index} | #{pane_current_command} | #{pane_current_path}'
tmux capture-pane -p -t "$PANE" | tail -20
tmux send-keys -l -t "$PANE" 'Coordinator update: read the brief and report status.'
sleep 1
tmux send-keys -t "$PANE" Enter
tmux capture-pane -p -t "$PANE" | tail -30
```

Send one line, with `Enter` in a separate call. Introduce the sender and state whether a reply is
needed. Do not interrupt a busy session or send secrets into scrollback. Read the answer from
the pane; no notification is implied. Do not treat a grey suggested next prompt as a human draft.
Do not assume `C-u` clears another TUI's input.

If a window stops adapting to attached clients, inspect
`tmux show -wv -t "$PANE" window-size`. A manual resize can leave `window-size manual`;
consider `tmux setw -t "$PANE" window-size latest` after checking the session's needs.
Do not install global hooks or alter another session's configuration without authorization.

To change a live session's model, use its documented model command, submit separately, inspect
any confirmation, and verify the session's acknowledgement. A statusline may lag. Model changes
may also alter global defaults: back up and compare settings before and after, and restore only
the authorized change. A refusal is not a reason to switch models to evade it.

For a separate resumed Claude turn:

```bash
claude -p --resume "$SESSION_ID" --fork-session --model "$MODEL_ID" \
  --output-format json "Read the brief and answer the scoped question."
```

Fork when the original transcript may be live. Verify the returned session and effective model;
do not rely on a display alias.

## Claude Code on remote Windows through SSH

Use a remote machine only within its explicitly authorized scope. Shared folders can make
remote edits immediately visible locally; assign file ownership and designate who commits,
builds, and deploys. Never share platform-specific dependency directories across architectures.

1. Use `/usr/bin/ssh` for noninteractive PowerShell 5.1, bypassing terminal-specific SSH wrappers.
   Disable configured remote commands and TTY allocation for a scripted call.
2. Find the project path Claude actually registered with
   `Get-ChildItem $env:USERPROFILE\.claude\projects -Directory`. Resumption depends on cwd;
   mapped drives and junctions from a GUI session may be unavailable over SSH. Confirm with
   `Test-Path` and `Set-Location`.
3. Inspect `Get-Process claude`. If an existing session must be resumed while live, use
   `--fork-session`. Prefer a new session with a closed brief; resume only when its memory is needed.
4. Encode the script as base64 and write it to `$env:TEMP`. Verify transfer rather than trusting
   a successful-looking copy command.
5. PowerShell 5.1 native argument handling can truncate nested double quotes. Use an ASCII brief
   without embedded double quotes, a single-quoted here-string, and explicit output files.

```bash
cat > bridge.ps1 <<'PSEOF'
Set-Location 'C:\projects\app'
$extra = @()
if (Get-Process claude -ErrorAction SilentlyContinue) { $extra += '--fork-session' }
$msg = @'
Read CLAUDE.md and HANDOFF.md. Follow the closed brief. Report evidence. Do not commit.
'@
$out = Join-Path $env:TEMP 'bridge-result.json'
# New brief by default. To resume context, add --continue and @extra to this call.
& claude -p $msg --output-format json 2>&1 | Out-File $out -Encoding utf8
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$j = Get-Content $out -Raw | ConvertFrom-Json
Write-Output $j.result
PSEOF
BRIDGE_B64=$(base64 < bridge.ps1 | tr -d '\n')
/usr/bin/ssh -o RemoteCommand=none -o RequestTTY=no -o ConnectTimeout=8 example-host \
  "\$p = Join-Path \$env:TEMP 'bridge.ps1'; [IO.File]::WriteAllText(\$p, [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('$BRIDGE_B64'))); powershell -NoProfile -ExecutionPolicy Bypass -File \$p" </dev/null
```

Configure only permissions already authorized for the task. If a shared repository triggers
Git ownership checks, inspect ownership and authorize only that specific safe directory;
do not disable the check globally. Validate live file access: an agent can answer from stale
conversation memory while its file tools are denied. Agree on platform-appropriate build commands.

## Additional channels

### DeepSeek harness

A headless harness such as `dsh --profile headless` needs its own verified credentials and
provider configuration. Supply credentials through the environment without printing them.
Inspect conflicting endpoint variables before overriding them. A profile may not share another
profile's credentials. Keep the task bounded and stop if the agent starts modifying launchers,
services, or authentication outside its brief. Confirm the installed model catalog and CLI syntax.

### OpenCode

Use `opencode run -m <provider>/<model> "Scoped question"` or its JSON mode after checking the
installed provider catalog and authentication. Free-tier availability and subscription coverage
must be measured, not assumed. A coding-plan key may differ from a standard API key.

For programmatic launches, set `PWD` to the absolute working directory as well as the process cwd:
Node `env: { ...process.env, PWD: cwd }`; Python `env["PWD"] = str(cwd)`. Disconnect stdin for
unattended calls. Verify tool writes in an isolated directory before assigning a real brief.
A fast single-turn answer does not establish reliability on multi-step execution. On timeout,
inspect and stop only the service/process belonging to this job; avoid a broad process-name kill.

### ZCode

Installing the `zcode` CLI (built from source, no official installer): [zcode-install.md](references/zcode-install.md).

Examples to check against the installed version:

```bash
zcode --cwd "$TASK_DIR" -p "$(cat "$TASK_DIR/brief.md")"
zcode --json -p "Scoped question"
zcode --mode guarded -p "Scoped question"
zcode -c -p "Continue the current directory's task"
zcode --resume "$SESSION_ID" -p "Continue the scoped task"
zcode doctor --json
```

Inspect permissions rather than inferring them from mode names. Sessions can be directory-specific.
JSON output may have a non-JSON preamble; validate it before parsing. Model selection may reside in
TUI or shared provider configuration rather than a headless flag. Do not edit that configuration
or perform login/logout as part of a bridge brief.

A desktop app and CLI can share credentials while requiring incompatible OAuth formats. Audit
installed documentation before changing authentication; do not reuse credentials blindly or log
out the desktop. Keep credentials and provider configuration out of reports.
For `EPIPE`, inspect the effective error classifier and distinguish local pipe failures from
network failures. Follow [zcode-epipe.md](references/zcode-epipe.md) for isolated diagnosis,
backup, regression, rollback, and explicit approval before altering signed application resources.
Past authorization never authorizes a future signed-app edit.

### GitHub Copilot CLI

Use `copilot -p "$(cat "$TASK_DIR/brief.md")" -s --allow-all-tools -C "$TASK_DIR" --output-format json > "$TASK_DIR/out.jsonl"`.
Each `-p` invocation consumes a premium request from the plan. It is a marginal channel suited for
small, closed briefs rather than multi-round reviews.
Traps to observe:
- Paths outside the working directory are denied by default unless passed via `--add-dir <dir>` or `--allow-all-paths`.
- Shells spawned under Copilot CLI can cause conflicting identity signals in `bridge-whoami`; pass `caller_agent` or an execution token in the brief.
- Session resumption flags (`--resume`/`--continue`) operate globally rather than per directory.

### Remote headless agent on a homelab host

When delegating to an agent running on an internal or homelab server over SSH:
- Verify transport reachability and agent status with noninteractive commands before sending work.
- Transfer the closed brief via `scp`, execute the agent headlessly under a timeout, and retrieve artifacts with `scp` for local inspection.
- For host-only or non-repository tasks, use `repo_scope: "none"` in the handoff contract.
- If the remote agent is unreachable, record an informed block; never substitute an unrelated local agent silently.
- Acceptance belongs to the local coordinator or an independent reviewer after verifying stdout and retrieved artifacts.

### Phone and handheld device agents

When delegating tasks to agents hosted on a phone (such as Termux) or a handheld device:
- Work meant for that device runs on the device's own agents; the device-hosted agent maintains its own persistent sessions and environment.
- Run headless sessions via SSH with explicit `PATH` and project directory configuration rather than interactive wrappers.
- Do not mirror sessions across architectures; keep device-local session logs on that device.

## Independent cross-review and escalation

For destructive, server, authentication, or deployment code, obtain at least two independent
reviews before integration. The review is ordered once, by the root coordinator, on the
integrated diff; executors do not order reviews of partial work. Each reviewer gets an isolated
folder containing the same neutral brief and code, without the other reviewers' findings in the
first round.

1. Collect findings with file:line, reproduction, impact, and proposed fix.
2. Reproduce findings locally; agreement between agents is not proof.
3. For the next round give each reviewer its own previous findings and the updated code. Request
   resolved / partial / unresolved per item, plus new blockers only.
4. When reviewers disagree or a service is at risk, use a bounded confrontation round: anonymize
   and reorder the findings, ask each reviewer to confirm / refute / unknown with evidence.
5. Escalate after two live executor failures; add an independent reviewer for a blocking finding.
   After three nonconverging rounds, stop and provide the human with the state and open decision.
6. End when remaining differences are nonblocking nuance, recording known limits and the decision.

### Measured execution traps

- `codex exec -o <file>` overwrites `<file>` with the agent's final message. Always point `-o` to a
  distinct filename (e.g. `final-message.md`) that the brief does not instruct the agent to write.
- Measured once with agy: a ~4 KB brief inlined as `-p="$(cat brief.md)"` ended with an empty log and
  no deliverable, cause not identified. Store long briefs in a file and pass the path in the prompt.
- In parallel reviews, assign distinct output filenames per reviewer and poll by process name or PID
  rather than directory-name matches.
- Subagents in some harnesses are restricted from writing files outside their assigned worktree;
  keep deliverable text in the final report message and let the coordinator move it if needed.
- Sequential worktree merges that regenerate project files can conflict repeatedly; resolve by
  regenerating the clean project file and validating tests before committing the merge.

Record one durable log line per closed brief: agent, model, elapsed time, accepted / correction /
escalated / discarded, and the concrete failure or limitation. Derive future routing from measured
results rather than private anecdotes or fixed model stereotypes.

## Shared benchmark and model selection (`bridge-models`)

Selection is a measurement, not a habit: no permanent favorite channel and no artificial rotation.
Before delegating, combine three inputs: public benchmark data (LLMBenchmark.ai publishes a daily
dataset under CC BY 4.0 that maps model ids to coding, agentic, terminal and speed scores), the live
quota of every channel (`agent-usage`), and the recorded outcome of earlier delegations. Rank by
host and capability first, then by quota band (<50 % free to use, 50-85 % use with care, >=85 %
or a recorded `quota reached` stops the send until the window resets and a new measurement is
taken), then by accepted history, then by cost. Unknown quota is not free quota: send there only on
an explicit preference, and say so. The reviewer channel must differ from the executor channel, and
an explicit user preference wins but is reported with its quota warning.

A `bridge-models` helper implements this policy (benchmark sync, `top`,
`recommend`, `select --class trivial|intermediate|complex|audit|review --host <host>`, local
`block`/`unblock` records, and a `--local` filter that estimates which open-weight models fit a
VRAM/RAM budget recorded in a local config). It is bundled as `scripts/bridge-models` (Python 3
standard library only; its messages are in Spanish) with its tests (`python3 bridge-models.test.py`).

Adapt it before trusting its answer:

- `scripts/model-channels.json` is an **example map** of one setup. Edit it to the CLIs, plans and
  quota groups you actually have; a model that is not in the map is never selected, and a channel
  you do not have must be removed or it will be proposed. Point `BRIDGE_MODELS_CHANNELS` at your
  own copy to keep it outside the skill folder.
- `--host` takes the device classes of the original setup: `mac` (also the default when the host
  is not recognised, so it means "this machine"), `fold` (Termux), `ally` (Windows), `omarchy`
  (Linux over SSH) and `proxmox` (a homelab node with its own agent). Remote classes use the SSH
  aliases of that setup; on a single machine use `--host mac`.
- Quota comes from `agent-usage --json` on the PATH, or from a file with `--usage`. Without a
  measurement the channel is reported as unknown, which is not free.
- The delegation history is read from `data/logs/*.md` in the current repository, or from the file
  named in `BRIDGE_MODELS_LOG`; with no log the ranking uses quota, benchmark and cost only.
- `select` prints a conditional plan and the command to run. It never launches an agent.

### Delegation registry (`bridge-models delegate`)

Selection history lives in an append-only delegation registry (`scripts/bridge_delegations.py`, wired into `scripts/bridge-models`) rather than per-repo log files, so `select` sees the same history regardless of `cwd`:

```bash
bridge-models --json delegate open --class intermediate --cwd "$PWD" --route headless --task "…"
BRIDGE_DELEGATION_ID=<id> codex exec -m <model> …
bridge-models delegate close <id> --result accepted [--reviewer-result approved] [--note "…"]
bridge-models delegate check <id>   # hooks: 0 open · 1 closed · 6 unknown · 2 store read error
bridge-models delegate list --open --json | show <id> | stats | amend <id> --result … --note "why"
bridge-models delegate record --agent <a> --model <m> --result <r> --at <ISO> --request-id <stable>
```

- **Results and failure rate:** valid results are `accepted`, `second_pass`, `model_refusal`, `permission_block`, `technical_failure`, `premature_abandon`, `wrong_result`, and `cancelled`. Failures counted in the `(agent, model)` rate are `second_pass`, `model_refusal`, `premature_abandon`, and `wrong_result`. Excluded from the rate: `permission_block`, `technical_failure`, `cancelled`, open delegations, and `--route manual` records.
- **Selector failure is never silent:** when no candidate qualifies, `select` / `delegate open` exits `5` and records a `select_failed` event. Re-run with `--prefer agent[:model] --reason "…"` (recorded as `override`) or `--fallback agent:model` (recorded as `fallback`; refused when blocked or `≥85%`).
- **Exit codes:** `0` ok, `1` conflicting close (use `amend`), `2` local I/O error, `3` usage error, `5` selector failed, `6` unknown id.
- **Store and sync:** append-only `events-<machine>.jsonl` files in `~/.local/state/agent-bridge/delegations` (`BRIDGE_DELEGATIONS_DIR` overrides; mode `0700`). Broken lines or files become warnings and are skipped so reads never block selection. Optional hub/spoke sync over SSH (`peers` / `hub` files in the store; disable with `--no-sync` or `BRIDGE_DELEGATIONS_NO_SYNC=1`).

## Quota inspection

Use `scripts/agent-usage --json`, optionally `--only claude,codex` or `--no-cursor`, to inspect
supported channels before splitting work. Verify the installed script and returned schema.
Never print access tokens, account email addresses, or credential files.

| Channel | Inspection mechanism used by the helper |
|---|---|
| Claude Code | OAuth usage endpoint `https://api.anthropic.com/api/oauth/usage`; macOS credential lookup supplies the access token internally |
| Codex | `codex app-server`, initialize protocol, then `account/rateLimits/read` |
| Cursor | Isolated tmux session and interactive `/usage`, then capture and clean up that session |
| agy | `agy --output-format text -p='/usage'` |

Distinguish percent used from percent remaining, and record reset timestamps and unknown values.
Subscription buckets, third-party billing, and data policies differ; check them before selecting
a route. Do not infer a user's quota or prices from another installation's examples.

## Interruptions and collection

| Class | Minimum response |
|---|---|
| Timeout | `interrupted` / `timeout`; checkpoint, inspect process and artifacts before retry |
| Tool error | Record command, exit, evidence; repair only within scope; bounded retry |
| Disconnect | `interrupted` / `disconnect`, `outcome: unknown`; inspect before resending |
| Rate limit | Record window/reset; wait or use an authorized destination with known budget |
| Context exhausted | Durable checkpoint and new execution of the same task |
| Authentication | Block the route; no automatic logout/login |
| Safety refusal | Stop and preserve reason; never change agents to evade it |
| Possible false positive | Provisional classification and evidence; clarify scope or seek review |
| Unknown | Diagnose and deliver partial evidence; no destructive automatic recovery |

**Refusal by an executor: classify before rerouting.** Distinguish a safety/policy refusal (`model_refusal`: stop, preserve the reason, and never switch models to evade it), a sandbox or authorization block (`permission_block`: fix or confirm permissions without penalizing the model's failure rate), and a false positive or scope ambiguity (clarify scope or seek independent review before retrying).

Do not end the coordinating turn with an authorized job uncollected unless the user asks.
For external CLIs use a persistent shell session and bounded waits. Collection is bounded: read
the report's summary and its "not verified" section, the exit status, `git diff --stat` plus the
hunks of allowed files, and the header of `raw-checks.txt`. The one live check of the requested
behavior is done by the root coordinator; intermediate layers do it only if the brief assigns it.

## Included helpers

| Helper | Interface | Result |
|---|---|---|
| `bridge-whoami` | `[--json\|--text] [--panel <url>]` | Identity; 0 including unknown, 2 usage |
| `bridge-verify` | `--worktree <dir> --brief <file> [--run-checks] [--out <json>] [--verifier <family>]` | Evidence; 0 OK, 1 failed, 2 unverified, 3 usage |
| `bridge-handoff` | Contract operations described above and in the reference | Persistent state and journal |
| `agent-usage` | `--json`, channel filters | Usage inspection |
| `bridge-models` | `select --class <class> --host <host> [--prefer agent[:model]] [--executor agent] [--usage file]`, `top`, `recommend`, `scan`, `block` | Conditional executor / reviewer plan from benchmark, quota and history; never launches agents |
| `ai`, `tm` | `ai [safe|new|resume|plan|auth] <agent>`, `ai status|sessions|shell`; `tm [text]` | Per-folder tmux station in YOLO mode and a window picker (bash, tmux, fzf) |
| `claude-auto` | Wrapper with `CLAUDE_AUTO_DRY=1` inspection | Conditional continuation based on history and existing processes |

Inspect `claude-auto` before installation: it contains executable-path and permission defaults
that must suit the local setup. Its process inspection is platform-sensitive. A dry run does
not establish that a real agent can authenticate or complete a task.

Related skills: `verify-first`, `shell-quirks`, and `skill-library`.
