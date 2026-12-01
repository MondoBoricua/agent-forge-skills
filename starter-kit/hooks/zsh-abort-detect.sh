#!/bin/sh
# PostToolUse / PostToolUseFailure (matcher: Bash). Fail-open; no shell input is executed.
PY=/usr/bin/python3
if [ ! -x "$PY" ]; then
  PY=$(command -v python3 2>/dev/null || true)
fi
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  exit 0
fi
"$PY" -c '
import datetime, ipaddress, json, os, re, shlex, stat, sys, time


LOG_LIMIT = 5 * 1024 * 1024


def excerpt(value, limit):
    """Redact before truncating, so partial secrets never survive a cutoff."""
    value = value if isinstance(value, str) else str(value or "")
    if os.environ.get("VF_AUDIT_FULL") == "1":
        return value
    value = re.sub(r"\b(?:password|clave|token|secret|psk)\s*[=:]\s*(?:\"[^\"]*\"|\x27[^\x27]*\x27|[^\s,;]+)",
                   "<secret>", value, flags=re.I)
    value = re.sub(r"https?://\S+", "<url>", value, flags=re.I)
    value = re.sub(r"(?<![\w:])(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}(?![\w:])", "<mac>", value, flags=re.I)

    def ipv6(match):
        try:
            address = match.group(0).rstrip(".")
            ipaddress.IPv6Address(address)
            return "<ip>" + match.group(0)[len(address):]
        except ValueError:
            return match.group(0)

    value = re.sub(r"(?<![\w:])(?:[0-9a-f]*:){2,}[0-9a-f:.]*(?:%[\w.-]+)?", ipv6, value, flags=re.I)
    value = re.sub(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d)", "<ip>", value)
    value = re.sub(r"[A-Za-z0-9_\-]{20,}", "<token>", value)
    return value[:limit]


def open_log():
    """Prepare one private append; silence failures at the entry point."""
    path = os.path.expanduser(os.environ.get("VF_AUDIT_LOG", "~/.claude/verify-first-audit.jsonl"))
    if os.path.exists(path) and stat.S_IMODE(os.stat(path).st_mode) != 0o600:
        os.chmod(path, 0o600)
    now = time.time()
    for index in (1, 2, 3):
        rotated = path + "." + str(index)
        if os.path.exists(rotated) and now - os.stat(rotated).st_mtime > 30 * 86400:
            os.unlink(rotated)
    if os.path.exists(path) and os.stat(path).st_size > LOG_LIMIT:
        for index in (3, 2, 1):
            source = path if index == 1 else path + "." + str(index - 1)
            target = path + "." + str(index)
            if os.path.exists(source):
                os.replace(source, target)
    # Correct existing permissions before rotating as well as after opening.
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        return os.fdopen(fd, "a", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise


def append(row):
    row["command"] = excerpt(row["command"], 80)
    if "error" in row:
        row["error"] = excerpt(row["error"], 120)
    if "pattern" in row:
        row["pattern"] = excerpt(row["pattern"], 80)
    with open_log() as log:
        log.write(json.dumps(row, ensure_ascii=False) + "\n")


def main():
    data = json.load(sys.stdin)
    event = data.get("hook_event_name", data.get("event"))
    command = data.get("tool_input", {}).get("command", "")
    row = dict(ts=datetime.datetime.now(datetime.timezone.utc).isoformat(),
               session_id=data.get("session_id"), event=event, command=command)
    if event == "PostToolUseFailure":
        row["error"] = data.get("error")
        append(row)
        return
    if event != "PostToolUse":
        return
    # Remove quoted spans before tokenizing. Leave a separator, so fragments on
    # either side cannot become a new token. Escaped characters stay escaped.
    bare = re.sub(r"\\.|\x27(?:[^\x27]*)\x27|\"(?:\\.|[^\"\\])*\"",
                  lambda m: m.group(0) if m.group(0).startswith("\\") else " ", command)
    lexer = shlex.shlex(bare, posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = "#"
    tokens = set(lexer)
    response = data.get("tool_response") or {}
    pattern = re.compile(r"^(?:\(eval\):\d+: no matches found: |zsh:\d+: no matches found: |zsh: command not found: )(.+?)\s*$", re.M)
    for stream in (response.get("stdout", ""), response.get("stderr", "")):
        for match in pattern.finditer(stream or ""):
            pattern_token = match.group(1)
            if pattern_token in tokens:
                via = "token"
            elif (pattern_token in command and "no matches found" not in command
                  and "command not found" not in command):
                via = "literal"
            else:
                continue
            row.update(injected=True, pattern=pattern_token, via=via)
            append(row)
            context = ("zsh aborted the subcommand with `" + pattern_token + "`: that part did NOT run even though the command exited 0. "
                       "Do not conclude something does not exist from this output; retry with find or quote the pattern.")
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": context}}, ensure_ascii=False))
            return


try:
    main()
except Exception:
    pass
' 2>/dev/null
exit 0
