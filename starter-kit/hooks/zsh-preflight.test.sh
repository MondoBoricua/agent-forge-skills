#!/bin/bash
# Test suite for zsh-preflight.sh — captures exit code, stdout, and stderr per case.
# shellcheck shell=bash
# shellcheck disable=SC2016  # literal zsh patterns; do not expand in single quotes.
set -u

ROOT=$(CDPATH='' cd -- "$(dirname "$0")" && pwd)
HOOK="$ROOT/zsh-preflight.sh"
TEST_TMP=$(mktemp -d)
trap 'chmod 755 "$TEST_TMP/missing-parent" 2>/dev/null || true; rm -rf "$TEST_TMP"' EXIT
LOG="$TEST_TMP/zsh-preflight-test.log"
ERRCAP="$TEST_TMP/hook-stderr-capture"
export ZSH_PREFLIGHT_LOG="$LOG"
export ZSH_PREFLIGHT=on

PY=/usr/bin/python3
if [ ! -x "$PY" ]; then
  PY=$(command -v python3)
fi

pass=0
fail=0

# Run the hook without swallowing its real exit code.
run_hook() {
  local json=$1
  printf '%s' "$json" | "$HOOK" 2>"$ERRCAP"
}

json_bash_cmd() {
  "$PY" -c 'import json,sys; print(json.dumps({"tool_name":"Bash","tool_input":{"command":sys.stdin.read()}}))'
}

jbc() {
  printf '%s' "$1" | json_bash_cmd
}

log_lines() {
  if [[ -f "$LOG" ]]; then
    wc -l <"$LOG" | tr -d ' '
  else
    echo 0
  fi
}

# Validate that the last log line has 3 tab-separated fields: ISO timestamp, rule id, decimal length.
assert_last_log_fieldshape() {
  "$PY" -I -c 'import sys,datetime
line=open(sys.argv[1]).read().splitlines()[-1]
f=line.split("\t")
assert len(f)==3, f
datetime.datetime.fromisoformat(f[0])
assert f[1] in ("zsh-modifier","rm-after-semicolon"), f[1]
assert f[2].isdigit(), f[2]' "$LOG" 2>/dev/null
}

run_case() {
  local name=$1 expect=$2 json=$3
  local cmd_fragment=${4:-}
  local expect_rule=${5:-}
  local expect_log_delta=${6:-0}

  local before after out err ec ok=1

  before=$(log_lines)
  out=$(run_hook "$json")
  ec=$?
  err=$(<"$ERRCAP")

  if [[ -n "$err" ]]; then
    ok=0
  fi
  if [[ "$ec" -ne 0 ]]; then
    ok=0
  fi

  if [[ "$expect" == "deny" ]]; then
    if [[ -z "$out" ]]; then
      ok=0
    elif ! printf '%s' "$out" | "$PY" -c '
import json,sys
d=json.load(sys.stdin)
hso=d.get("hookSpecificOutput") or {}
assert hso.get("hookEventName")=="PreToolUse"
assert hso.get("permissionDecision")=="deny"
assert isinstance(hso.get("permissionDecisionReason"), str)
reason=hso.get("permissionDecisionReason","")
assert "zsh-preflight: allow" in reason
' 2>/dev/null; then
      ok=0
    fi
    if [[ -n "$cmd_fragment" ]] && grep -Fq "$cmd_fragment" "$LOG" 2>/dev/null; then
      ok=0
    fi
    after=$(log_lines)
    if [[ "$((after - before))" -ne "$expect_log_delta" ]]; then
      ok=0
    fi
    if [[ "$expect_log_delta" -ge 1 ]] && ! assert_last_log_fieldshape; then
      ok=0
    fi
    if [[ -n "$expect_rule" ]]; then
      local last_rule
      last_rule=$(tail -n 1 "$LOG" | cut -f2)
      if [[ "$last_rule" != "$expect_rule" ]]; then
        ok=0
      fi
    fi
  elif [[ "$expect" == "allow" ]]; then
    if [[ -n "$out" ]]; then
      ok=0
    fi
    after=$(log_lines)
    if [[ "$((after - before))" -ne 0 ]]; then
      ok=0
    fi
  else
    ok=0
  fi

  if [[ "$ok" -eq 1 ]]; then
    printf 'PASS %s\n' "$name"
    pass=$((pass + 1))
  else
    printf 'FAIL %s (expect=%s out=%s ec=%s err=%s)\n' "$name" "$expect" "$out" "$ec" "$err"
    fail=$((fail + 1))
  fi
}

# --- Deny A ---
run_case deny_a_scp_loop deny "$(jbc 'for h in host1 host2; do /usr/bin/scp -q "$S/rm-tool.py" $h:rm-tool.py && echo ok; done')" 'rm-tool' zsh-modifier 1
run_case deny_a_scp_h_tmp deny "$(jbc 'scp x "$h:tmp/f"')" 'tmp/f' zsh-modifier 1

# --- Allow A ---
run_case allow_a_brace allow "$(jbc 'scp x "${h}:tmp/f"')"
run_case allow_a_quote_break allow "$(jbc 'scp x "$h":tmp/f')"
run_case allow_a_path allow "$(jbc 'export PATH=$HOME/.local/bin:/opt/homebrew/bin:$PATH')"
run_case allow_a_two_vars allow "$(jbc 'echo $a:$b')"
run_case allow_a_ssh_single allow "$(jbc "ssh host 'echo \$h:rm'")"

# --- Deny B ---
run_case deny_b_py_rm deny "$(jbc 'python3 ~/rm-tool.py; rm ~/rm-tool.py')" 'rm-tool' rm-after-semicolon 1
run_case deny_b_cp_echo deny "$(jbc 'cp a.mp4 A.mp4 && echo ok; rm A.mp4 b.mp4')" '' rm-after-semicolon 1
run_case deny_b_ssh_single deny "$(jbc "ssh host 'cd /tmp; rm -r x'")" '' rm-after-semicolon 1
run_case deny_b_sudo_rm deny "$(jbc 'foo;sudo -n rm -rf /tmp/x')" '' rm-after-semicolon 1

# --- Allow B ---
run_case allow_b_and_rm allow "$(jbc 'cd ~ && rm -r ~/tmp-probe')"
run_case allow_b_exec allow "$(jbc "find . -name '*.tmp' -exec rm {} \\;")"
run_case allow_b_rmdir allow "$(jbc 'ls; rmdir x')"
run_case allow_b_do_rm allow "$(jbc 'for f in a b; do rm "$f"; done')"

# --- Quoted heredoc ---
HERED=$'cat > f.sh <<\'EOF\'\n# note $h:rm here\nfoo; rm x\nEOF'
run_case allow_heredoc_quoted allow "$(jbc "$HERED")"

# --- Escape hatch: both patterns + marker ---
run_case allow_marker_both allow "$(jbc 'echo $h:tmp; rm x # zsh-preflight: allow')"

# --- Non-Bash / malformed ---
run_case allow_read_tool allow '{"tool_name":"Read","tool_input":{"command":"true; rm x"}}'
run_case allow_empty_stdin allow ''
run_case allow_not_json allow 'not json'
run_case allow_no_command allow '{"tool_name":"Bash","tool_input":{}}'

# --- 200 KB ---
big=$("$PY" -c 'print("echo " + "x"*200_000)')
start=$("$PY" -c 'import time; print(int(time.time()*1000))')
out=$(run_hook "$(jbc "$big")")
ec=$?
err=$(<"$ERRCAP")
end=$("$PY" -c 'import time; print(int(time.time()*1000))')
ms=$((end - start))
if [[ -z "$out" && -z "$err" && "$ec" -eq 0 && "$ms" -lt 1000 ]]; then
  printf 'PASS huge_200kb_allow (%sms)\n' "$ms"
  pass=$((pass + 1))
else
  printf 'FAIL huge_200kb_allow (out=%s err=%s ec=%s ms=%s)\n' "$out" "$err" "$ec" "$ms"
  fail=$((fail + 1))
fi

# --- 5 MB fast fail-open ---
huge=$("$PY" -c 'print("echo "+"x"*5_000_000)')
start=$("$PY" -c 'import time; print(int(time.time()*1000))')
out=$(run_hook "$(jbc "$huge")")
ec=$?
err=$(<"$ERRCAP")
end=$("$PY" -c 'import time; print(int(time.time()*1000))')
ms=$((end - start))
if [[ -z "$out" && -z "$err" && "$ec" -eq 0 && "$ms" -lt 1000 ]]; then
  printf 'PASS huge_5mb_fail_open (%sms)\n' "$ms"
  pass=$((pass + 1))
else
  printf 'FAIL huge_5mb_fail_open (out=%s err=%s ec=%s ms=%s)\n' "$out" "$err" "$ec" "$ms"
  fail=$((fail + 1))
fi

# --- JSON deny keys (dedicated) ---
deny_out=$(run_hook "$(jbc 'true; rm x')")
deny_ec=$?
deny_err=$(<"$ERRCAP")
if [[ "$deny_ec" -eq 0 && -z "$deny_err" ]] && printf '%s' "$deny_out" | "$PY" -c '
import json,sys
d=json.load(sys.stdin)
assert set(d.keys())=={"hookSpecificOutput"}
assert set(d["hookSpecificOutput"].keys())=={"hookEventName","permissionDecision","permissionDecisionReason"}
' 2>/dev/null; then
  printf 'PASS deny_json_shape\n'
  pass=$((pass + 1))
else
  printf 'FAIL deny_json_shape out=%s ec=%s err=%s\n' "$deny_out" "$deny_ec" "$deny_err"
  fail=$((fail + 1))
fi

# --- Log line + mode 600 ---
before_lines=$(log_lines)
run_hook "$(jbc 'oops; rm z')" >/dev/null
log_ec=$?
log_err=$(<"$ERRCAP")
after_lines=$(log_lines)
mode=$(stat -f '%OLp' "$LOG" 2>/dev/null || stat -c '%a' "$LOG")
logged_cmd=0
if grep -Fq 'oops' "$LOG" 2>/dev/null; then logged_cmd=1; fi
if assert_last_log_fieldshape; then log_shape_ok=1; else log_shape_ok=0; fi
if [[ "$log_ec" -eq 0 && -z "$log_err" && "$((after_lines - before_lines))" -eq 1 && "$mode" == "600" && "$logged_cmd" -eq 0 && "$log_shape_ok" -eq 1 ]]; then
  printf 'PASS log_append_mode600_no_cmd_text\n'
  pass=$((pass + 1))
else
  printf 'FAIL log_append_mode600_no_cmd_text delta=%s mode=%s logged_cmd=%s shape=%s err=%s\n' \
    "$((after_lines - before_lines))" "$mode" "$logged_cmd" "$log_shape_ok" "$log_err"
  fail=$((fail + 1))
fi

# --- Edge cases ---
run_case allow_a_escaped_dollar allow "$(jbc 'echo \$h:tmp')"
run_case allow_a_slash allow "$(jbc 'scp x $h:/tmp/f')"
run_case allow_a_dollar_other allow "$(jbc 'echo $h:$OTHER')"
run_case allow_a_digit allow "$(jbc 'echo $h:1234')"
run_case allow_a_space_after allow "$(jbc 'echo $h: text')"
run_case deny_a_unquoted_mod deny "$(jbc 'echo $h:tempsuffix')" '' zsh-modifier 1
run_case allow_b_command_rm allow "$(jbc 'test -f x || command rm x')"
run_case allow_b_or_rm allow "$(jbc 'false || rm x')"
run_case deny_b_usrl_rm deny "$(jbc 'x; /usr/bin/rm y')" '' rm-after-semicolon 1
run_case deny_b_command_prefix deny "$(jbc 'x; command /bin/rm z')" '' rm-after-semicolon 1
run_case allow_b_heredoc_dquote allow "$(jbc $'cat <<"EOF"\n$h:tmp\n; rm q\nEOF')"
run_case deny_both_rules deny "$(jbc 'echo $h:tmp; rm foo')" '' zsh-modifier 1
run_case allow_non_bash_empty_cmd allow '{"tool_name":"Bash","tool_input":{"command":""}}'
run_case allow_malformed_json allow '{broken'

# --- Grammar A, boundary B, spaced heredoc, hostile envs ---
run_case allow_a_numeric_positional allow "$(jbc 'echo $1:tmp')"
run_case allow_a_unicode_name allow "$(jbc 'echo $é:tmp')"
run_case allow_b_punctuation allow "$(jbc 'echo ok; rm.txt')"
run_case deny_b_no_space deny "$(jbc 'echo ok;rm x')" '' rm-after-semicolon 1
run_case deny_b_newline deny "$(jbc $'echo ok;\n  rm x')" '' rm-after-semicolon 1
run_case allow_heredoc_space_before_quote allow "$(jbc $'cat << \'EOF\'\n$h:tmp\n; rm x\nEOF')"
run_case allow_heredoc_tabstrip allow "$(jbc $'cat <<- "EOF"\n$h:tmp\n; rm x\nEOF')"

# --- Quiet stderr under restricted environments ---
empty_path_out=$(PATH='' run_hook "$(jbc 'echo $h:tmp')")
empty_path_ec=$?
empty_path_err=$(<"$ERRCAP")
if [[ "$empty_path_ec" -eq 0 && -z "$empty_path_err" && -n "$empty_path_out" ]]; then
  printf 'PASS env_empty_path_quiet\n'
  pass=$((pass + 1))
else
  printf 'FAIL env_empty_path_quiet ec=%s err=%s out=%s\n' "$empty_path_ec" "$empty_path_err" "$empty_path_out"
  fail=$((fail + 1))
fi

bad_tmp_out=$(TMPDIR=/nonexistent run_hook "$(jbc 'echo $h:tmp')")
bad_tmp_ec=$?
bad_tmp_err=$(<"$ERRCAP")
if [[ "$bad_tmp_ec" -eq 0 && -z "$bad_tmp_err" && -n "$bad_tmp_out" ]]; then
  printf 'PASS env_bad_tmpdir_quiet\n'
  pass=$((pass + 1))
else
  printf 'FAIL env_bad_tmpdir_quiet ec=%s err=%s\n' "$bad_tmp_ec" "$bad_tmp_err"
  fail=$((fail + 1))
fi

UNW_LOG="$TEST_TMP/missing-parent/nested.log"
mkdir -p "$TEST_TMP/missing-parent"
chmod 555 "$TEST_TMP/missing-parent"
unw_out=$(ZSH_PREFLIGHT_LOG="$UNW_LOG" run_hook "$(jbc 'echo $h:tmp; rm z')")
unw_ec=$?
unw_err=$(<"$ERRCAP")
chmod 755 "$TEST_TMP/missing-parent" 2>/dev/null || true
rmdir "$TEST_TMP/missing-parent" 2>/dev/null || true
if [[ "$unw_ec" -eq 0 && -z "$unw_err" && -n "$unw_out" ]]; then
  printf 'PASS env_unwritable_log_still_denies\n'
  pass=$((pass + 1))
else
  printf 'FAIL env_unwritable_log_still_denies ec=%s err=%s out=%s\n' "$unw_ec" "$unw_err" "$unw_out"
  fail=$((fail + 1))
fi

bin_out=$(printf '\000\377\376{' | "$HOOK" 2>"$ERRCAP")
bin_ec=$?
bin_err=$(<"$ERRCAP")
if [[ "$bin_ec" -eq 0 && -z "$bin_err" && -z "$bin_out" ]]; then
  printf 'PASS stdin_binary_fail_open\n'
  pass=$((pass + 1))
else
  printf 'FAIL stdin_binary_fail_open ec=%s err=%s out=%s\n' "$bin_ec" "$bin_err" "$bin_out"
  fail=$((fail + 1))
fi

# --- ZSH_PREFLIGHT shell switch ---
ZSH_PREFLIGHT=auto SHELL=/bin/bash run_case switch_bash_auto_allow allow "$(jbc 'echo "$value:tag"')"
ZSH_PREFLIGHT=on SHELL=/bin/bash run_case switch_bash_on_deny deny "$(jbc 'echo "$value:tag"')" '' zsh-modifier 1
ZSH_PREFLIGHT=off SHELL=/bin/zsh run_case switch_zsh_off_allow allow "$(jbc 'echo "$value:tag"')"

unset_out=$(printf '%s' "$(jbc 'echo "$value:tag"')" | env -u ZSH_PREFLIGHT SHELL=/bin/bash "$HOOK" 2>"$ERRCAP")
unset_ec=$?
unset_err=$(<"$ERRCAP")
if [[ "$unset_ec" -eq 0 && -z "$unset_err" && -z "$unset_out" ]]; then
  printf 'PASS switch_bash_unset_allow\n'
  pass=$((pass + 1))
else
  printf 'FAIL switch_bash_unset_allow ec=%s err=%s out=%s\n' "$unset_ec" "$unset_err" "$unset_out"
  fail=$((fail + 1))
fi

printf 'Total: %d passed, %d failed\n' "$pass" "$fail"
if [[ "$fail" -eq 0 ]]; then
  exit 0
fi
exit 1
