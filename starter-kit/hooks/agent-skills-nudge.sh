#!/bin/bash
# SessionStart hook: remind the agent to load agent-bridge and delegate implementation.
# Opt-out: `touch ~/.claude/agent-skills-off` or set CLAUDE_NO_AGENT_SKILLS=1.
# Stdin is ignored on purpose; prints the reminder unless an opt-out is set, and exits 0 on write errors.
[ -e "$HOME/.claude/agent-skills-off" ] && exit 0
[ "${CLAUDE_NO_AGENT_SKILLS:-}" = "1" ] && exit 0
cat <<'EOF' || exit 0
{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"Session policy: load Skill(agent-bridge) when orchestrating or delegating work. Consult bridge-models, agent-usage, capabilities, and prior delegation results before selecting an agent. Do trivial work directly when coordination costs more. Keep the correct host, isolated worktree, and persistent sessions. Delegate implementation with a closed brief and verify-first. Important changes require an independent reviewer; risky code requires 2+ independent reviewers. Opt-out: touch ~/.claude/agent-skills-off."}}
EOF
exit 0
