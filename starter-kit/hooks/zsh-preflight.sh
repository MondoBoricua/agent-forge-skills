#!/bin/sh
# PreToolUse (matcher: Bash). Denies hazardous zsh patterns: $VAR:x and rm after ';'.
# Switch: ZSH_PREFLIGHT=on (always), off (never), auto/unset (only when $SHELL basename is zsh).
# Fail-open: silent on stderr and exits 0 on internal errors; no temp files.
case "${ZSH_PREFLIGHT:-auto}" in
  on) ;;
  off) exit 0 ;;
  auto)
    case "${SHELL##*/}" in
      zsh) ;;
      *) exit 0 ;;
    esac
    ;;
  *) exit 0 ;;
esac
PY=/usr/bin/python3
if [ ! -x "$PY" ]; then
  PY=$(command -v python3 2>/dev/null || true)
fi
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  exit 0
fi
# shellcheck disable=SC2016
exec "$PY" -I -c '
import json
import os
import re
import signal
import sys
from datetime import datetime, timezone

MAX_STDIN_BYTES = 1024 * 1024
TIME_BUDGET_SEC = 0.7
MARKER_HINT = " If this is only text, add the marker `# zsh-preflight: allow`."
MODIFIER_CHARS = set("aAccehlPpQqrstuwux&")

RULE_B_RE = re.compile(
    r"(?<!\\);[\s]*"
    r"(?:(?:sudo(?:[\s]+-n)?|command)[\s]+)?"
    r"(?:(?:/bin/|/usr/bin/))?"
    r"rm(?:\s|$)"
)


def fail_open():
    sys.exit(0)


def arm_timer():
    signal.signal(signal.SIGALRM, lambda _s, _f: fail_open())
    signal.setitimer(signal.ITIMER_REAL, TIME_BUDGET_SEC)


def log_deny(rule_id, cmd_len):
    path = os.environ.get("ZSH_PREFLIGHT_LOG") or os.path.join(
        os.path.expanduser("~"), ".claude", "zsh-preflight.log"
    )
    try:
        line = f"{datetime.now(timezone.utc).isoformat()}\t{rule_id}\t{cmd_len}\n"
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        fd = os.open(path, flags, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError:
        pass


def emit_deny(reason):
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    sys.stdout.write(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    sys.stdout.flush()
    fail_open()


def escape_allow(cmd):
    return "# zsh-preflight: allow" in cmd


def is_ascii_var_name(chunk, start, end):
    if end <= start:
        return False
    c0 = chunk[start]
    if not (
        (c0 >= "A" and c0 <= "Z")
        or (c0 >= "a" and c0 <= "z")
        or c0 == "_"
    ):
        return False
    for i in range(start + 1, end):
        c = chunk[i]
        if not (
            (c >= "A" and c <= "Z")
            or (c >= "a" and c <= "z")
            or (c >= "0" and c <= "9")
            or c == "_"
        ):
            return False
    return True


def find_quoted_heredoc_spans(cmd):
    spans = []
    i = 0
    n = len(cmd)
    while i < n - 1:
        if cmd[i : i + 2] != "<<":
            i += 1
            continue
        j = i + 2
        while j < n and cmd[j] in " \t":
            j += 1
        if j < n and cmd[j] == "-":
            j += 1
            while j < n and cmd[j] in " \t":
                j += 1
        quoted = False
        if j < n and cmd[j] in "\"\047":
            quoted = True
            q = cmd[j]
            j += 1
            delim_start = j
            while j < n and cmd[j] != q:
                j += 1
            if j >= n:
                break
            j += 1
            delim = cmd[delim_start : j - 1] if delim_start < j - 1 else ""
        elif j < n and cmd[j] == "\\":
            quoted = True
            j += 1
            delim_start = j
            while j < n and (
                (cmd[j] >= "A" and cmd[j] <= "Z")
                or (cmd[j] >= "a" and cmd[j] <= "z")
                or (cmd[j] >= "0" and cmd[j] <= "9")
                or cmd[j] == "_"
            ):
                j += 1
            delim = cmd[delim_start:j]
        else:
            i += 2
            continue
        if not quoted:
            i += 2
            continue
        while j < n and cmd[j] in " \t":
            j += 1
        if j < n and cmd[j] == "\n":
            j += 1
        body_start = j
        found_end = None
        pos = j
        while pos < n:
            line_start = pos
            while pos < n and cmd[pos] != "\n":
                pos += 1
            line = cmd[line_start:pos]
            if line.strip() == delim:
                found_end = line_start
                break
            if pos < n:
                pos += 1
        if found_end is not None:
            spans.append((body_start, found_end))
            i = pos
        else:
            i = j + 1
    return spans


def mask_spans(text, spans):
    if not spans:
        return text
    chars = list(text)
    for a, b in spans:
        for k in range(max(0, a), min(len(chars), b)):
            chars[k] = " "
    return "".join(chars)


def iter_rule_a_chunks(cmd):
    heredoc_spans = find_quoted_heredoc_spans(cmd)
    work = mask_spans(cmd, heredoc_spans)
    i = 0
    n = len(work)
    while i < n:
        c = work[i]
        if c == "\047":
            i += 1
            while i < n:
                if work[i] == "\047":
                    if i + 1 < n and work[i + 1] == "\047":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if c == chr(34):
            i += 1
            chunk = []
            while i < n:
                if work[i] == "\\" and i + 1 < n:
                    chunk.append(work[i : i + 2])
                    i += 2
                    continue
                if work[i] == chr(34):
                    chunk.append(work[i])
                    i += 1
                    break
                chunk.append(work[i])
                i += 1
            yield "".join(chunk)
            continue
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        start = i
        while i < n and work[i] not in "\"\047":
            if work[i] == "\\" and i + 1 < n:
                i += 2
                continue
            i += 1
        if i > start:
            yield work[start:i]


def rule_a_match(cmd):
    for chunk in iter_rule_a_chunks(cmd):
        i = 0
        n = len(chunk)
        while i < n:
            if chunk[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if chunk[i] != "$":
                i += 1
                continue
            i += 1
            if i < n and chunk[i] == "{":
                depth = 1
                i += 1
                while i < n and depth:
                    if chunk[i] == "{":
                        depth += 1
                    elif chunk[i] == "}":
                        depth -= 1
                    i += 1
                continue
            name_start = i
            while i < n and (
                (chunk[i] >= "A" and chunk[i] <= "Z")
                or (chunk[i] >= "a" and chunk[i] <= "z")
                or (chunk[i] >= "0" and chunk[i] <= "9")
                or chunk[i] == "_"
            ):
                i += 1
            if i == name_start or not is_ascii_var_name(chunk, name_start, i):
                continue
            name = chunk[name_start:i]
            if i >= n or chunk[i] != ":":
                continue
            i += 1
            if i >= n:
                continue
            nxt = chunk[i]
            if nxt in "/$" or nxt.isdigit() or nxt.isspace():
                continue
            if nxt in MODIFIER_CHARS:
                frag_start = max(0, i - len(name) - 2)
                frag_end = min(n, i + 12)
                fragment = chunk[frag_start:frag_end].replace("\n", " ")
                if len(fragment) > 40:
                    fragment = fragment[:37] + "..."
                return ("zsh-modifier", f"${name}:{nxt}", fragment)
    return None


def rule_b_excluded(text, m):
    before = text[: m.start()]
    window = before[-12:]
    if re.search(r"-exec[\s]+rm\b", window):
        return True
    tail = before.rstrip()
    if re.search(r"\b(do|then)[\s]*$", tail):
        return True
    if re.search(r"(&&|\|\|)[\s]*$", tail):
        return True
    return False


def rule_b_match(cmd):
    text = mask_spans(cmd, find_quoted_heredoc_spans(cmd))
    for m in RULE_B_RE.finditer(text):
        if rule_b_excluded(text, m):
            continue
        frag = text[m.start() : m.end()].strip()
        if len(frag) > 40:
            frag = frag[:37] + "..."
        return ("rm-after-semicolon", frag)
    return None


def build_reason(a_info, b_info):
    if a_info and b_info:
        reason = (
            "zsh applies `:x` as a parameter modifier; use `${NAME}:` (or `\"$NAME\":`) "
            f"instead. Fragment: «{a_info[2]}»."
        )
        reason += (
            " Also: put each `rm` in its own command (or after `&&`), "
            "never after `;`."
        )
        return reason + MARKER_HINT
    if a_info:
        return (
            "zsh applies `:x` as a parameter modifier; use `${NAME}:` (or `\"$NAME\":`) "
            f"instead. Fragment: «{a_info[2]}»."
        ) + MARKER_HINT
    return (
        "Put each `rm` in its own command (or after `&&`), never after `;`. "
        f"Fragment: «{b_info[1]}»."
    ) + MARKER_HINT


def analyze(cmd):
    if escape_allow(cmd):
        return
    a = rule_a_match(cmd)
    b = rule_b_match(cmd)
    if not a and not b:
        return
    if a and b:
        log_deny("zsh-modifier", len(cmd))
        emit_deny(build_reason(a, b))
    if a:
        log_deny("zsh-modifier", len(cmd))
        emit_deny(build_reason(a, None))
    log_deny("rm-after-semicolon", len(cmd))
    emit_deny(build_reason(None, b))


def main():
    arm_timer()
    try:
        raw_bytes = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
    except Exception:
        fail_open()
    if len(raw_bytes) > MAX_STDIN_BYTES:
        fail_open()
    if not raw_bytes:
        fail_open()
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        fail_open()
    try:
        data = json.loads(raw)
    except Exception:
        fail_open()
    if not isinstance(data, dict):
        fail_open()
    if data.get("tool_name") != "Bash":
        fail_open()
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        fail_open()
    command = tool_input.get("command")
    if not isinstance(command, str) or command == "":
        fail_open()
    try:
        analyze(command)
    except Exception:
        fail_open()
    fail_open()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        fail_open()
' 2>/dev/null
exit 0
