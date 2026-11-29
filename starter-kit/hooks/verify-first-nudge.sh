#!/bin/bash
# UserPromptSubmit hook: remind the agent to measure troubleshooting and config claims.
# No match or malformed JSON: no output. This reminder does not block requests.
command -v python3 >/dev/null 2>&1 || exit 0
exec python3 -c '
import json, re, sys
try:
    prompt = json.load(sys.stdin).get("prompt", "") or ""
    if not isinstance(prompt, str):
        sys.exit(0)
except Exception:
    sys.exit(0)
# A failure or a change. A bare "why" / "por que" is not a trigger.
pat = (r"\bno (funciona|sirve|anda|abre|arranca|carga|conecta|aparece|se ve|responde)\b"
       r"|\bfall(a|an|o|ó|ando)\b|\berror(es)?\b|\broto\b|\brota\b|se romp|se cuelga|se congela|\bcrash"
       r"|\barregl|\bfix(ed|ing)?\b|\bdebug|diagn[oó]s|\blent[oa]\b"
       r"|\blimpi[ae]|\bconfigur|\bdesinstal|duplicad"
       r"|troubleshoot|\bbroken\b|not working|doesn.?t work|\bslow\b")
# Install / update words count only next to something that can be installed or updated.
change = r"\b(?:re)?instal[aeoó]|\bactual[ií]z"
target = (r"\b(?:paquetes?|packages?|drivers?|servicios?|services?|dependenc\w+|versi[oó]n(?:es)?|kernel|firmware|sistema|system"
          r"|brew|npm|pnpm|pip|apt|pacman|docker|node|python|plugins?|librer[ií]as?|apps?|aplicaci[oó]n(?:es)?|programas?|cli|sdk)\b")
if re.search(pat, prompt, re.IGNORECASE) or (re.search(change, prompt, re.IGNORECASE) and re.search(target, prompt, re.IGNORECASE)):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
        "additionalContext": "verify-first: this prompt appears to request troubleshooting or a configuration change. Load verify-first. Measure system state, tool behavior, versions and hardware with a command and its output, or cite a source URL. Label anything unverified as a hypothesis and provide the check that would confirm it."}}))
'
