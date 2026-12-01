#!/usr/bin/env python3
"""Offline acceptance check for the delegation registry and peer sync protocol."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
import json
import os
from pathlib import Path
from unittest.mock import patch
import runpy
import shutil
import subprocess
import sys
import tempfile
import time


SCRIPTS = Path(__file__).resolve().parent
USAGE = str(SCRIPTS / 'bridge-models-fixtures/agent-usage-offline.json')


def cli(entry, *args, cwd=None):
    command = [str(entry), '--json', *args]
    completed = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=True, timeout=10)
    return json.loads(completed.stdout)


def compare_history(entry, old, logs):
    read_old = runpy.run_path(str(old))['delegation_history']
    with chdir(logs.parent.parent):
        before = read_old()
    assert logs == logs.parent.parent / 'data/logs' and before
    for expected in (80, 0):
        result = cli(entry, 'delegate', 'import-legacy', str(logs))
        print('delegate import-legacy', logs, '=>', result)
        assert result['added'] == expected
    read_new = runpy.run_path(str(entry))['delegation_history']
    after = read_new()
    missing = before.keys() - after.keys()
    extra = after.keys() - before.keys()
    changed = [k for k in before.keys() & after.keys() if before[k] != after[k]]
    print(f'original={len(before)} registry={len(after)} missing={len(missing)} extra={len(extra)} changed_rates={len(changed)}')
    assert after == before and len(after) == 44


def seed_synthetic_history(entry):
    cli(entry, 'delegate', 'record', '--agent', 'codex', '--model', 'gpt-6.1-sol-medium',
        '--result', 'accepted', '--at', '2026-11-30T10:00:00Z', '--request-id', 'seed-1')
    cli(entry, 'delegate', 'record', '--agent', 'codex', '--model', 'gpt-6.1-sol-medium',
        '--result', 'second_pass', '--at', '2026-11-30T11:00:00Z', '--request-id', 'seed-2')


def check_folders(entry, cwd, expected_entries=None):
    # Explicit quota input bypasses the real sibling agent-usage probe.
    selections = []
    for folder in (cwd, Path('/tmp'), Path.home()):
        result = cli(entry, 'select', '--class', 'intermediate', '--host', 'mac', '--no-sync', '--usage', USAGE, cwd=folder)
        executor = result['executor']
        pair = (result['history_entries'], executor['cli'], executor['model'])
        print(f'{folder}: history_entries={pair[0]} executor={pair[1]}:{pair[2]} used_pct={executor["used_pct"]}')
        assert executor['used_pct'] == 23
        selections.append(pair)
    if expected_entries is not None:
        assert selections[0][0] == expected_entries
    assert selections[0][0] >= 1 and len(set(selections)) == 1


def check_retries(entry):
    def repeat(*args):
        with ThreadPoolExecutor(max_workers=6) as pool:
            return list(pool.map(lambda _: cli(entry, 'delegate', *args), range(12)))
    opened = repeat('open', '--class', 'intermediate', '--prefer', 'codex', '--reason', 'test retries',
                    '--request-id', 'concurrent', '--no-sync', '--usage', USAGE)
    ids = {r['delegation_id'] for r in opened}
    assert len(ids) == 1
    key = ids.pop()
    closed = repeat('close', key, '--result', 'accepted', '--no-sync')
    events = [r['event'] for r in cli(entry, 'delegate', 'show', key)['events']]
    assert sum(r['added'] for r in closed) == 1 and events == ['open', 'close']
    print('12 concurrent opens + 12 closes: unique_ids=1 appended_events=' + ','.join(events))


def check_peer_protocol(temp, entry):
    remote_store = temp / 'peer-store'
    with patch.dict(os.environ, BRIDGE_DELEGATIONS_DIR=str(remote_store), BRIDGE_MODELS_LOCAL_HOST='linux'):
        record = cli(entry, 'delegate', 'record', '--agent', 'test', '--model', 'offline', '--result', 'accepted',
                     '--at', '2026-11-30T12:00:00Z', '--request-id', 'peer')
    # Stand in only for SSH. Run the exact encoded remote command and protocol over local pipes.
    fake = temp / 'ssh'
    fake.write_text(f'#!{sys.executable}\n' + """import os, sys, time
from pathlib import Path
assert sys.argv[-2] == 'fake-peer'
if 'TEST_CALLS' in os.environ:
    with open(os.environ['TEST_CALLS'], 'a') as log:
        print('ssh', file=log)
if 'TEST_GATE' in os.environ:
    release = Path(os.environ['TEST_GATE'])
    deadline = time.monotonic() + 8
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    print('unreachable (offline fixture)', file=sys.stderr)
    sys.exit(255)
os.environ['BRIDGE_DELEGATIONS_DIR'] = os.environ['TEST_PEER_STORE']
os.environ.update(HOME=os.environ['TEST_REMOTE_HOME'], PATH='/absent')
os.execv('/bin/sh', ['sh', '-c', sys.argv[-1]])
""")
    fake.chmod(0o700)
    assert shutil.which('ssh') == str(fake)
    remote_home = temp / 'remote home'
    install = remote_home / '.local/bin/bridge-models'
    install.parent.mkdir(parents=True)
    install.symlink_to(entry)
    (Path(os.environ['BRIDGE_DELEGATIONS_DIR']) / 'peers').write_text('fake-peer\n')
    with patch.dict(os.environ, TEST_PEER_STORE=str(remote_store), TEST_REMOTE_HOME=str(remote_home),
                    BRIDGE_DELEGATIONS_REMOTE_BIN=''):
        preview = cli(entry, 'delegate', 'sync', '--dry-run')['peers']
        actual = cli(entry, 'delegate', 'sync')['peers']
        assert preview == actual
        second = cli(entry, 'delegate', 'sync')['peers']['fake-peer']
        assert second == {'pulled': [], 'pushed': []}
    assert cli(entry, 'delegate', 'show', record['delegation_id'])['result'] == 'accepted'
    changes = actual['fake-peer']
    print(f"delegate sync (local pipe): pulled={len(changes['pulled'])} pushed={len(changes['pushed'])} "
          "dry_run_matches=True retry_transfers=0")
    check_spoke_protocol(temp, entry, remote_home)


def wait_for(check):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.02)
    raise AssertionError('timed out waiting for detached worker')


def check_spoke_protocol(temp, entry, remote_home):
    local, remote, calls = temp / 'spoke', temp / 'receiver', temp / 'calls'
    local.mkdir()
    (local / 'hub').write_text('fake-peer\n')
    gate = temp / 'release'
    custom = remote_home / "custom install's bridge-models"
    custom.symlink_to(entry)
    # Only the explicit override exists in this receiver's simulated home.
    (remote_home / '.local/bin/bridge-models').unlink()
    with patch.dict(os.environ, BRIDGE_DELEGATIONS_DIR=str(local), BRIDGE_DELEGATIONS_NO_SYNC='0',
                    TEST_PEER_STORE=str(remote), TEST_REMOTE_HOME=str(remote_home), TEST_CALLS=str(calls),
                    BRIDGE_DELEGATIONS_REMOTE_BIN=str(custom)):
        key = cli(entry, 'delegate', 'open', '--class', 'intermediate', '--no-sync', '--usage', USAGE)['delegation_id']
        cli(entry, 'delegate', 'start', key, '--terminal', 'pane')
        # Run the same close on identical input to compare stdout, stderr and exit code byte for byte.
        control = temp / 'control'
        shutil.copytree(local, control)
        command = [str(entry), 'delegate', 'close', key, '--result', 'accepted', '--json']
        with patch.dict(os.environ, BRIDGE_DELEGATIONS_DIR=str(control), BRIDGE_DELEGATIONS_NO_SYNC='1'):
            baseline = subprocess.run(command, capture_output=True, check=True)
        with patch.dict(os.environ, TEST_GATE=str(gate)):
            try:
                actual = subprocess.run(command, capture_output=True, timeout=4, check=True)
                assert (actual.stdout, actual.stderr) == (baseline.stdout, baseline.stderr)
                wait_for(calls.exists)
                pending = cli(entry, 'delegate', 'sync', '--status')
                assert pending['last_attempt'] and pending['last_success'] is None
            finally:
                gate.touch()
        def status():
            return cli(entry, 'delegate', 'sync', '--status')
        assert 'unreachable' in wait_for(lambda: status()['last_error'])
        assert calls.read_text().splitlines() == ['ssh']
        print('blocked/unreachable hub: close exit=0 stdout/stderr identical; status only, ssh calls=1')
        cli(entry, 'delegate', 'amend', key, '--result', 'accepted', '--note', 'retry')
        wait_for(lambda: status()['last_success'])
        assert status()['last_error'] is None
        name = 'events-' + (local / 'machine-id').read_text().strip() + '.jsonl'
        assert (remote / name).read_bytes() == (local / name).read_bytes()
        assert calls.read_text().splitlines() == ['ssh'] * 2
        print('spoke retry: amend delivered identical bytes in 1 call; '
              'remote PATH=/absent, default and override exercised')
        for args in [('review', key, '--result', 'approved'),
                     ('record', '--agent', 'test', '--model', 'm', '--request-id', 'spoke-record',
                      '--at', '2026-11-30T22:00:00-04:00', '--result', 'accepted')]:
            last_success = status()['last_success']
            cli(entry, 'delegate', *args)
            wait_for(lambda: status()['last_success'] != last_success)
            assert (remote / name).read_bytes() == (local / name).read_bytes()
        cli(entry, 'delegate', 'review', key, '--result', 'approved', '--no-sync')
        assert (remote / name).read_bytes() != (local / name).read_bytes()
        result = cli(entry, 'delegate', 'sync')['peers']['fake-peer']
        assert result == dict(pulled=[], pushed=[name]) and (remote / name).read_bytes() == (local / name).read_bytes()
        assert cli(entry, 'delegate', 'sync')['peers']['fake-peer'] == dict(pulled=[], pushed=[])
        assert calls.read_text().splitlines() == ['ssh'] * 6
        print('spoke review + record: 2 calls, identical bytes; manual sync: pulled=0 pushed=1, retry pushed=0')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline', nargs='?', type=Path, help='optional original bridge-models script')
    parser.add_argument('logs', nargs='?', type=Path, help='optional original data/logs directory')
    args = parser.parse_args()
    cwd = Path.cwd()
    print('python', sys.executable, sys.version.split()[0])
    with tempfile.TemporaryDirectory(dir=cwd) as directory:
        temp = Path(directory)
        # Isolate writes even if another registry or log was exported in the calling shell.
        os.environ.update(BRIDGE_DELEGATIONS_DIR=str(temp / 'registry'), BRIDGE_DELEGATIONS_NO_SYNC='1',
                          PYTHONDONTWRITEBYTECODE='1', BRIDGE_MODELS_LOCAL_HOST='mac')
        os.environ.pop('BRIDGE_MODELS_LOG', None)
        entry = temp / 'bridge-models'
        entry.symlink_to(SCRIPTS / 'bridge-models')
        if args.baseline and args.logs:
            compare_history(entry, args.baseline.resolve(), args.logs.resolve())
            expected = 44
        else:
            seed_synthetic_history(entry)
            expected = 1
        check_folders(entry, cwd, expected_entries=expected)
        check_retries(entry)
        # Keep the peer transport offline without shadowing agent-usage.
        os.environ['PATH'] = str(temp) + os.pathsep + os.environ['PATH']
        check_peer_protocol(temp, entry)


if __name__ == '__main__':
    main()
