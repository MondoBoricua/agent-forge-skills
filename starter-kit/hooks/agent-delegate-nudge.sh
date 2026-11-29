#!/bin/bash
# UserPromptSubmit hook: remind the coordinator to delegate implementation.
# No match or an input error: exit successfully without output.
[ -e "$HOME/.claude/agent-skills-off" ] && exit 0
[ "${CLAUDE_NO_AGENT_SKILLS:-}" = "1" ] && exit 0
command -v python3 >/dev/null 2>&1 || exit 0
exec python3 -c '
import json, re, sys
try:
    prompt = json.load(sys.stdin).get("prompt", "")
    if not isinstance(prompt, str):
        sys.exit(0)
except Exception:
    sys.exit(0)
# The agent is executing a brief: do not nudge it to delegate again.
if re.search(r"do not re-delegate|allowed files|raw-checks", prompt, re.IGNORECASE):
    sys.exit(0)
# Questions and read-only requests, Spanish and English.
if re.match(r"^\s*[¿?]?\s*(?:qu[eé]|cu[aá]nt[oa]s?|expl[ií]came|mu[eé]strame|lista|verifica si|mide|por qu[eé]|reinicia|borra|p[aá]sale|resume)\b", prompt, re.IGNORECASE):
    sys.exit(0)
if re.match(r"^\s*(?:what|why|how|did|is|are|does|show|list|explain|review|read|summarize)\b", prompt, re.IGNORECASE):
    sys.exit(0)
# A generic verb counts only when a code noun follows within a few words.
verb = (r"(?:crea|cr[eé]ame|hazme|haz|escribe|escr[ií]beme|agrega|agr[eé]gale|a[nñ]ade|m[eé]te(?:le)?|programa|arregla|cambia"
        r"|build|write|add|create|make|port|test|testea|script|fix|change|update)")
noun = (r"(?:functions?|endpoints?|components?|tests?|scripts?|files?|modules?|class(?:es)?|bugs?|features?|hooks?|migrations?"
        r"|backend|wrapper|plugin|PR"
        r"|funci[oó]n(?:es)?|componentes?|pruebas?|archivos?|m[oó]dulos?|clases?|funcionalidad(?:es)?|migraci[oó]n(?:es)?|c[oó]digo)")
pat = (r"\b(?:implementa|desarrolla|codea|parchea|refactor(?:iza)?|migra|portea|compila|implement|refactor|migrate|patch|scripted)\b"
       r"|\b" + verb + r"\b(?:\W+\w+){0,4}?\W+" + noun + r"\b"
       r"|\bconvierte\b.{0,100}\ba\s+(?:python|bash|zsh|node|swift)\b"
       r"|\b(?:un|una)\s+(?:script|wrapper|hook|backend|funci[oó]n|comando|alias|plugin|cask|workflow)\b"
       r"|\b(?:pull request|fork|wire\s+up|hook\s+up|backend|endpoint)\b")
if re.search(pat, prompt, re.IGNORECASE):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
        "additionalContext": "delegate-by-default: this prompt appears to request implementation (code, script, patch, hook or backend). Load agent-bridge if needed. Delegate implementation to an available agent in an isolated worktree with a closed brief: objective, allowed and forbidden files, branch and required checks. Coordinate, read the raw-checks.txt header, review the diff against the brief, do one live check of the requested behavior and synthesize the result; re-run the full checks only for the reasons in agent-bridge. Risky server, authentication or deployment changes need at least two independent reviews. Exceptions: the user explicitly opts out, or the answer is one line without code. If you are executing a brief, ignore this."}}))
'
