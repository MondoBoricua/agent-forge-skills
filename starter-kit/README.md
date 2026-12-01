# Agent Ops starter kit

Install from the repository root (the folder containing `skills/` and `starter-kit/`). These commands install files; review existing destinations and back them up before replacing anything.

## Requirements

- Python 3.9 or newer for `skill-find` and the hooks; Python standard library only.
- Node 20 or newer for Bridge 2.0; Git for worktree verification. The Bridge test suite passes on Node 20–22; on Node 24 and newer one known filesystem-mock test fails (report it, do not fix it), which does not affect the commands themselves.
- Bash for the hooks and shell entrypoints. tmux, SSH and each agent CLI are optional and only needed for their respective channels. `agent-usage` also calls provider tools and, for some providers, platform credential storage; inspect it before use.
- Ruby is optional, used only for the YAML validation command below.
- Sign in to every agent CLI you want the selector to use (Claude Code, Codex, Cursor, Antigravity, Copilot) before running `bridge-models select`. It only proposes agents whose quota `agent-usage` can read; an unread quota is reported as unknown, never as free, and that agent is offered only when you name it with `--prefer`.
- macOS, Linux and Termux read quotas. On native Windows `agent-usage` (a bash script built for those systems) does not, so `bridge-models select` answers that the quota is unknown until you pass it with `--usage <file>`; the hooks also need a bash environment there.

## 1. Install skills and the search command

The same commands install on a clean machine and update an existing one. For each folder: absent, copy it; identical (`diff -rq`, ignoring `__pycache__` and `*.new`), leave it; different, apply the update rule below. Never `cp -R` over an existing folder.

```bash
mkdir -p ~/.agents/skills ~/.agents/skills-library ~/.local/bin ~/.claude/hooks
for s in skill-library verify-first shell-quirks agent-bridge; do
  src="skills/agent-ops/$s"; dst="$HOME/.agents/skills/$s"
  if [ ! -e "$dst" ]; then cp -R "$src" "$dst" && echo "$s: installed"
  elif diff -rq -x __pycache__ -x '*.new' "$src" "$dst" >/dev/null; then echo "$s: current"
  else echo "$s: differs, apply the update rule"; fi
done
chmod +x ~/.agents/skills/skill-library/scripts/skill-find
[ -e "$HOME/.local/bin/skill-find" ] && [ ! -L "$HOME/.local/bin/skill-find" ] ||
  ln -sfn "$HOME/.agents/skills/skill-library/scripts/skill-find" "$HOME/.local/bin/skill-find"
```

Update rule: move the installed folder to `~/.agents/backups/agent-forge-skills/<timestamp>/<agent-root>/<skill>` (never inside a skills directory, or the backup becomes a second discoverable skill), then copy the repository version. Keep an edited `agent-bridge/scripts/model-channels.json` and save the repository's next to it as `model-channels.json.new`.

Create a link only when the name is absent or already a symlink into `~/.agents/skills` (`ln -sfn`); inspect an existing one with `ls -l ~/.local/bin/skill-find`. If another `skill-find` exists there, do not replace it. Add `~/.local/bin` to your shell's startup file only if it is not already there. For the current shell:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

Active skills live under `~/.agents/skills/<name>/SKILL.md`; reserve skills live under `~/.agents/skills-library/<name>/SKILL.md`. Install any reserve guides you want separately: this kit does not ship a full library. Search examines direct child skill folders; do not copy the `agent-ops` grouping folder into the active root.

The finder writes only a derived index, by default `~/.cache/skill-find/index.json`. Override roots with `--roots active=/path/to/active library=/path/to/library`; override the index with `--index /path/to/index.json` or `SKILL_FIND_INDEX`. Its source comment mentioning a separate indexer is provenance, not an executable dependency.

For Claude Code, also install real copies into its skill directory:

```bash
mkdir -p ~/.claude/skills
for s in skill-library verify-first shell-quirks agent-bridge; do
  src="skills/agent-ops/$s"; dst="$HOME/.claude/skills/$s"
  if [ ! -e "$dst" ]; then cp -R "$src" "$dst" && echo "$s: installed"
  elif diff -rq -x __pycache__ -x '*.new' "$src" "$dst" >/dev/null; then echo "$s: current"
  else echo "$s: differs, apply the update rule"; fi
done
```

Agent-specific discovery can vary; check your tool's skill list after installation.

Optionally expose the Bridge commands (keep their modules beside the originals), with the same link rule:

```bash
for c in bridge-whoami bridge-verify bridge-handoff agent-usage bridge-models claude-auto; do
  [ -e "$HOME/.local/bin/$c" ] && [ ! -L "$HOME/.local/bin/$c" ] && { echo "$c: exists, not replaced"; continue; }
  ln -sfn "$HOME/.agents/skills/agent-bridge/scripts/$c" "$HOME/.local/bin/$c"
done
```

## 2. Add operating rules

Read [RULES.md](RULES.md), then install its marked block (from `<!-- agent-forge-rules:start v... -->` to `<!-- agent-forge-rules:end -->`, markers included) in the global rules file of **every** agent you use (each agent reads only its own file, and skill syncs do not carry them). Per file: if the markers exist, replace the block when the version differs and leave it when it matches; if the three headings exist without markers, replace those sections; otherwise append.

| Agent | Global rules file |
|---|---|
| Claude Code | `~/.claude/CLAUDE.md` |
| Codex CLI | `~/.codex/AGENTS.md` |
| Gemini CLI / Antigravity | `~/.gemini/GEMINI.md` |
| OpenCode | `~/.config/opencode/AGENTS.md` |
| ZCode | `~/.zcode/AGENTS.md` |
| Cursor | exactly `~/.cursor/rules/agent-forge-rules.mdc` with `alwaysApply: true` (Cursor reads `.cursor/rules` from the repo and every ancestor directory, so this applies to repos inside `$HOME` only) |

Create the file if it does not exist. Keep any existing project constraints and resolve conflicts deliberately. Rules are instructions; hooks are selective reminders and do not enforce compliance.

## 3. Install Claude Code hooks

```bash
cp starter-kit/hooks/verify-first-nudge.sh ~/.claude/hooks/
cp starter-kit/hooks/agent-delegate-nudge.sh ~/.claude/hooks/
cp starter-kit/hooks/skill-find-nudge.sh ~/.claude/hooks/
cp starter-kit/hooks/agent-skills-nudge.sh ~/.claude/hooks/
cp starter-kit/hooks/zsh-preflight.sh ~/.claude/hooks/
cp starter-kit/hooks/zsh-abort-detect.sh ~/.claude/hooks/
chmod +x \
  ~/.claude/hooks/verify-first-nudge.sh \
  ~/.claude/hooks/agent-delegate-nudge.sh \
  ~/.claude/hooks/skill-find-nudge.sh \
  ~/.claude/hooks/agent-skills-nudge.sh \
  ~/.claude/hooks/zsh-preflight.sh \
  ~/.claude/hooks/zsh-abort-detect.sh
```

The three `UserPromptSubmit` nudges and `agent-skills-nudge.sh` are reminders only (and `zsh-abort-detect.sh` only adds warning context after an aborted zsh subcommand). `zsh-preflight.sh` is the only hook that can deny a command, and it only checks when the Bash tool runs zsh:

- **Shell detection & switch (`ZSH_PREFLIGHT=on|off|auto`)**: by default (`auto` or unset), `zsh-preflight.sh` only checks when the basename of `$SHELL` is `zsh`, and exits `0` with no output otherwise. To confirm which shell Claude Code's Bash tool runs, ask the agent to run `echo "$ZSH_VERSION"` (non-empty means zsh). Set `ZSH_PREFLIGHT=on` to always check, `off` to never check, or `auto` for the default `$SHELL` basename check.
- **Known limit**: `zsh-preflight.sh` masks quoted heredocs, but a literal `; rm` or `$var:x` inside ordinary quotes is also denied. Adding `# zsh-preflight: allow` on the command lets it through.

Merge the following `hooks` entry into `~/.claude/settings.json`. Preserve existing settings and hook arrays; do not replace the whole file, and skip an entry whose command is already present. The commands use `$HOME`, so there is no machine-specific absolute path.

```json
{
  "hooks": {
    "SessionStart": [
      {
        "hooks": [
          { "type": "command", "command": "bash \"$HOME/.claude/hooks/agent-skills-nudge.sh\"" }
        ]
      }
    ],
    "UserPromptSubmit": [
      {
        "hooks": [
          { "type": "command", "command": "bash \"$HOME/.claude/hooks/verify-first-nudge.sh\"" },
          { "type": "command", "command": "bash \"$HOME/.claude/hooks/agent-delegate-nudge.sh\"" },
          { "type": "command", "command": "bash \"$HOME/.claude/hooks/skill-find-nudge.sh\"" }
        ]
      }
    ],
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          { "type": "command", "command": "sh \"$HOME/.claude/hooks/zsh-preflight.sh\"" }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          { "type": "command", "command": "sh \"$HOME/.claude/hooks/zsh-abort-detect.sh\"" }
        ]
      }
    ],
    "PostToolUseFailure": [
      {
        "matcher": "Bash",
        "hooks": [
          { "type": "command", "command": "sh \"$HOME/.claude/hooks/zsh-abort-detect.sh\"" }
        ]
      }
    ]
  }
}
```

See the [Claude Code hook documentation](https://code.claude.com/docs/en/hooks) for the host's configuration schema.

### Codex CLI

Codex runs the same three scripts unchanged: its `UserPromptSubmit` hook receives the same
`{"prompt": ...}` JSON and accepts the same `hookSpecificOutput.additionalContext` reply
(see the [Codex hooks documentation](https://learn.chatgpt.com/docs/hooks.md)). Create or
merge `~/.codex/hooks.json` (keep the scripts in `~/.claude/hooks/` or copy them next to it):

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          { "type": "command", "command": "bash \"$HOME/.claude/hooks/verify-first-nudge.sh\"" },
          { "type": "command", "command": "bash \"$HOME/.claude/hooks/agent-delegate-nudge.sh\"" },
          { "type": "command", "command": "bash \"$HOME/.claude/hooks/skill-find-nudge.sh\"" }
        ]
      }
    ]
  }
}
```

Codex skips non-managed hooks until you review and trust them once: open the Codex TUI and run
`/hooks`. Run it again whenever a hook script is added or updated: a changed script needs a new approval. Verified with Codex CLI 0.165.0: a
troubleshooting prompt produced three `hook: UserPromptSubmit Completed` lines and the
verify-first reminder appeared in the session transcript; without the file it did not.

## 4. Check installation

```bash
skill-find "docker compose"
printf '%s\n' '{"prompt":"Fix a broken configuration"}' | bash ~/.claude/hooks/verify-first-nudge.sh
printf '%s\n' '{"prompt":"Implement a backend feature"}' | bash ~/.claude/hooks/agent-delegate-nudge.sh
printf '%s\n' '{"prompt":"Build docker compose container deployment"}' | bash ~/.claude/hooks/skill-find-nudge.sh
printf '%s\n' '{}' | bash ~/.claude/hooks/agent-skills-nudge.sh
printf '%s\n' '{"tool_name":"Bash","tool_input":{"command":"scp x $h:tmp/f"}}' | sh ~/.claude/hooks/zsh-preflight.sh
printf '%s\n' '{"hook_event_name":"PostToolUse","tool_input":{"command":"ls *.nope; echo ok"},"tool_response":{"stdout":"","stderr":"zsh:1: no matches found: *.nope\n"}}' | sh ~/.claude/hooks/zsh-abort-detect.sh
```

The first command lists matching skills if installed. `verify-first-nudge.sh`, `agent-delegate-nudge.sh`, and `agent-skills-nudge.sh` print JSON containing `hookSpecificOutput.additionalContext` (`SessionStart` for `agent-skills-nudge.sh`). `zsh-preflight.sh` prints JSON with `hookSpecificOutput.permissionDecision == "deny"` when active (set `ZSH_PREFLIGHT=on` if testing from a non-zsh `$SHELL`, and it logs the rule id and command length, without command text, to `~/.claude/zsh-preflight.log`). `zsh-abort-detect.sh` prints JSON with `hookSpecificOutput.hookEventName == "PostToolUse"` and `additionalContext` (and appends a redacted audit line to `~/.claude/verify-first-audit.jsonl`). `ZSH_PREFLIGHT_LOG` and `VF_AUDIT_LOG` are log-path overrides meant for tests; `VF_AUDIT_FULL=1` is a sensitive opt-in that stores unredacted command excerpts instead of redacting secrets, URLs, IPs, MACs, and tokens. `skill-find-nudge.sh` is selective: it needs a matching reserve skill, at least two matched tokens and score 8; the highest scoring match must not already be active. With no suitable reserve guide it correctly prints nothing. For a deterministic probe, add a temporary reserve guide:

```bash
mkdir -p ~/.agents/skills-library/starter-smoke-guide
cat > ~/.agents/skills-library/starter-smoke-guide/SKILL.md <<'GUIDE'
---
name: starter-smoke-guide
description: Docker compose container deployment guide.
---
GUIDE
printf '%s\n' '{"prompt":"Build docker compose container deployment"}' | bash ~/.claude/hooks/skill-find-nudge.sh
```

Use that folder only if it does not already exist; remove the temporary guide afterward. An existing active guide can suppress this suggestion by design. In Claude Code, submit the same three prompts and check the hook output or debug log to confirm that host integration also runs them. Standalone script checks do not prove host integration.

Optional checks, run once, from the repository root (the clone, not the installed folder, so no `__pycache__` appears there) and only when `agent-bridge` was installed or changed:

```bash
cd skills/agent-ops/agent-bridge/scripts
node --test ./*.test.mjs
python3 bridge-models.test.py
```

Node 20–22; on 24+ one known filesystem-mock test fails: report it, do not fix.

Optional YAML check, run once for each installed `SKILL.md`:

```bash
ruby -ryaml -e 'f=ARGV[0]; t=File.read(f).split(/^---\s*$/)[1]; h=YAML.safe_load(t); abort("bad #{f}") unless h["name"] && h["description"]; puts "ok #{f}"' ~/.agents/skills/verify-first/SKILL.md
```

To uninstall hooks, remove these entries from `~/.claude/settings.json` (and `~/.codex/hooks.json` if configured) and delete their corresponding scripts in `~/.claude/hooks/`. Keep skills or rules if you still use them. `agent-delegate-nudge.sh` and `agent-skills-nudge.sh` support `CLAUDE_NO_AGENT_SKILLS=1` or `~/.claude/agent-skills-off`; the remaining hooks stay active unless removed from settings.
