"""Append-only delegation registry. The store lock covers both validation and append."""
import argparse
import base64
from io import BytesIO
from collections import Counter, defaultdict
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import time


if os.name == 'nt':
    try:
        from msvcrt import locking, LK_LOCK
    except (ImportError, OSError):
        raise SystemExit('no soportado en Windows todavía') from None


SUCCESS = {'accepted', 'aceptado'}
FAILURES = {'second_pass', 'model_refusal', 'premature_abandon', 'wrong_result'}
EXCLUDED = {'permission_block', 'technical_failure', 'cancelled'}
RESULTS = sorted({'accepted'} | FAILURES | EXCLUDED)
REVIEWS = ('approved', 'changes_requested', 'rejected')
ROUTES = ('launcher', 'template', 'headless', 'subagent', 'peer', 'manual')
MACHINE = r'[a-z0-9_-]+-[0-9a-f]{6}'
DELEGATION_ID = re.compile(r'd-[0-9]{8}-(?P<writer>' + MACHINE + r')-[0-9a-f]{8}')
LEGACY_ID = re.compile(r'legacy-[0-9a-f]{12}')
TASK_CLASSES = ('trivial', 'intermediate', 'complex', 'audit', 'review')
FILE_NAME = re.compile(r'events-(?:legacy|' + MACHINE + r')\.jsonl')


class Error(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False) + '\n').encode()


def check(condition, message):
    if not condition:
        raise ValueError(message)


def required_text(row, key):
    value = row.get(key)
    check(isinstance(value, str) and value.strip(), f'{key} requiere texto')
    return value


def validate_target(target, *, launch=False):
    check(isinstance(target, dict), 'destino inválido')
    for key in ('agent', 'model'):
        required_text(target, key)
    if launch:
        required_text(target, 'cli')
        for key in ('bin', 'model_args', 'effort', 'effort_args'):
            check(key in target, f'falta {key} en destino')
    for key in ('bin', 'bin_path', 'effort', 'cli', 'host'):
        if key in target:
            check(target[key] is None or isinstance(target[key], str), f'{key} inválido')
    for key in ('model_args', 'effort_args'):
        if key in target:
            check(isinstance(target[key], list) and all(isinstance(v, str) for v in target[key]), f'{key} inválido')


def validate_open(row):
    required_text(row, 'host')
    # Compact v1 peers send identities only. Full launcher records carry the entire launch contract.
    metadata = ('class', 'cwd', 'coordinator', 'visible', 'task', 'override', 'fallback', 'history_entries')
    full = any(key in row for key in metadata)
    if full:
        for key in (*metadata, 'route'):
            check(key in row, f'falta {key}')
        required_text(row, 'cwd')
        check(row['class'] is None or row['class'] in TASK_CLASSES, 'class inválida')
    check('request_id' in row, 'falta request_id')
    validate_target(row.get('executor'), launch=full)
    if row['reviewer'] is not None:
        validate_target(row['reviewer'], launch=full)
    check(row['selector'] in ('ok', 'override', 'fallback'), 'selector inválido')
    for key in ('coordinator', 'request_id', 'class'):
        check(row.get(key) is None or isinstance(row[key], str), f'{key} inválido')
    for key in ('cwd', 'task'):
        check(key not in row or isinstance(row[key], str), f'{key} inválido')
    check(row.get('route', 'headless') in ROUTES, 'route inválida')
    check(isinstance(row.get('visible', False), bool), 'visible inválido')
    count = row.get('history_entries', 0)
    check(type(count) is int and count >= 0, 'history_entries inválido')
    warnings = row.get('warnings', [])
    check(isinstance(warnings, list) and all(isinstance(w, str) for w in warnings), 'warnings inválidos')
    for key, fields in [('override', ('prefer', 'reason')), ('fallback', ('target', 'error'))]:
        if row['selector'] == key or row.get(key) is not None:
            check(isinstance(row.get(key), dict), f'{key} inválido')
            for field in fields:
                required_text(row[key], field)


def validate_event(row, name):
    check(isinstance(row, dict) and type(row.get('v')) is int and row['v'] == 1, 'versión inválida')
    kind = required_text(row, 'event')
    if kind == 'legacy':
        check(name == 'events-legacy.jsonl', 'archivo de legacy incorrecto')
        for field in ('id', 'date', 'agent', 'model', 'source', 'result_raw'):
            required_text(row, field)
        check(LEGACY_ID.fullmatch(row['id']), 'id legacy inválido')
        check(re.fullmatch(r'.+:[1-9][0-9]*', row['source']), 'source inválido')
        check(legacy_result(row['result_raw']), 'result_raw inválido')
        return
    check(kind in ('open', 'start', 'close', 'review', 'amend', 'select_failed'), 'evento desconocido')
    writer = required_text(row, 'machine')
    check(re.fullmatch(MACHINE, writer) and name == f'events-{writer}.jsonl', 'machine no coincide con archivo')
    when = datetime.fromisoformat(required_text(row, 'ts'))
    check(when.utcoffset() is not None, 'ts requiere zona horaria')
    if kind == 'select_failed':
        check('id' not in row and row.get('class') in TASK_CLASSES, 'select_failed inválido')
        for field in ('host', 'class', 'cwd', 'error'):
            required_text(row, field)
        return
    key = required_text(row, 'id')
    identity = DELEGATION_ID.fullmatch(key)
    check(identity or kind != 'open' and LEGACY_ID.fullmatch(key), 'id inválido')
    if kind == 'open':
        check(identity['writer'] == writer, 'id no coincide con machine')
        validate_open(row)
    elif kind == 'start':
        required_text(row, 'terminal')
    else:
        check(row.get('result') in (REVIEWS if kind == 'review' else RESULTS), 'result inválido')
        check(isinstance(row.get('note'), str), 'note inválida')
        if kind == 'amend':
            required_text(row, 'note')
        if kind == 'close':
            check(row['by'] is None or isinstance(row['by'], str), 'by inválido')
        if kind == 'review' and row['reviewer'] is not None:
            validate_target(row['reviewer'])


def decoded_lines(lines, name, warnings=None):
    for number, line in enumerate(lines, 1):
        try:
            check(line.endswith(b'\n'), 'línea final incompleta')
            row = json.loads(line.decode('utf-8'))
            validate_event(row, name)
            # Also reject non-finite numbers and unpaired surrogate escapes before forwarding.
            encode(row)
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
            message = f'{name}:{number}: {exc}'
            if warnings is None:
                raise ValueError(message) from exc
            warnings.append(message)
        else:
            yield number, row


def validate_batch(data, name):
    check(FILE_NAME.fullmatch(name), f'nombre de archivo inválido: {name}')
    for _ in decoded_lines(BytesIO(data), name):
        pass


def append_bytes(path, data, *, separate_tail=False):
    if not data:
        return
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if separate_tail and os.lseek(fd, 0, os.SEEK_END):
            os.lseek(fd, -1, os.SEEK_END)
            if os.read(fd, 1) != b'\n':
                data = b'\n' + data
        pending = memoryview(data)
        while pending:
            written = os.write(fd, pending)
            if not written:
                raise OSError(f'{path}: escritura incompleta')
            pending = pending[written:]
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def file_lock(directory):
    if os.name == 'nt':
        with (directory / '.lock').open('a+b') as stream:
            stream.seek(0)
            locking(stream.fileno(), LK_LOCK, 1)
            yield
    else:
        import fcntl
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


class Store:
    def __init__(self, path=None):
        default = Path.home() / '.local/state/agent-bridge/delegations'
        self.path = Path(path or os.getenv('BRIDGE_DELEGATIONS_DIR') or default)
        try:
            self.path = self.path.expanduser()
        except RuntimeError:
            pass  # An unresolved ~user is diagnosed by the absolute-path check in locked().
        self.warnings = []

    def validate_path(self):
        if not self.path.is_absolute():
            raise ValueError(f'{self.path}: BRIDGE_DELEGATIONS_DIR requiere una ruta absoluta')
        resolved = self.path.resolve()
        for parent in (resolved, *resolved.parents):
            if parent.name in ('Mobile Documents', 'com~apple~CloudDocs', 'iCloud Drive'):
                raise OSError(f'registro dentro de iCloud: {self.path}')
    @contextmanager
    def locked(self, *, create=True):
        self.validate_path()
        if create:
            self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.path.stat().st_mode & 0o077 and self.path.is_dir():
                self.path.chmod(0o700)
        with file_lock(self.path):
            yield

    def machine(self, host=None):
        path = self.path / 'machine-id'
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f'{path}: machine-id inválido')
        if not path.exists():
            if host is None:
                return None
            append_bytes(path, f'{host}-{secrets.token_hex(3)}\n'.encode())
        value = path.read_text().strip()
        if not re.fullmatch(MACHINE, value):
            raise ValueError(f'{path}: machine-id inválido')
        return value

    def event_path(self, name):
        if not FILE_NAME.fullmatch(name):
            raise ValueError(f'nombre de archivo inválido: {name}')
        path = self.path / name
        if path.is_symlink() or path.exists() and not path.is_file():
            raise ValueError(f'archivo de eventos inválido: {path}')
        return path

    def files(self):
        files = {}
        for path in sorted(self.path.iterdir()):
            if not path.match('events-*.jsonl'):
                continue
            if not FILE_NAME.fullmatch(path.name) or path.is_symlink() or not path.is_file():
                self.warnings.append(f'archivo de eventos inválido: {path}')
                continue
            files[path.name] = path
        return files

    def located_rows(self, *, require_readable=False):
        before = len(self.warnings)
        files = self.files()
        readable = False
        for name, path in files.items():
            try:
                with path.open('rb') as stream:
                    for number, row in decoded_lines(stream, name, self.warnings):
                        readable = True
                        yield f'{name}:{number}', row
                    readable = True
            except OSError as exc:
                self.warnings.append(str(exc))
        if require_readable and not readable and (files or len(self.warnings) > before):
            raise OSError(self.warnings[before])

    def check_state(self, key):
        self.validate_path()
        # Append-only logs tolerate incomplete tails. Do not acquire the writer
        # lock here: on Windows that would create or modify a .lock file.
        relevant = ((location, row) for location, row in self.located_rows(require_readable=True)
                    if row.get('id') == key)
        row = fold_located(relevant, self.warnings).get(key)
        return 'unknown' if row is None else 'open' if row['result'] is None else 'closed'

    def state(self):
        return fold_located(self.located_rows(), self.warnings)

    def snapshot(self):
        try:
            with self.locked(create=False):
                return self.state()
        except FileNotFoundError:
            self.warnings.append(f'{self.path}: historial vacío')
        except (OSError, ValueError, RuntimeError) as exc:
            self.warnings.append(f'{self.path}: historial vacío ({exc})')
        return {}

    def append(self, machine, rows):
        path = self.event_path(f'events-{machine}.jsonl')
        append_bytes(path, b''.join(encode(row) for row in rows), separate_tail=True)


def event(kind, machine, **fields):
    return dict(v=1, event=kind, machine=machine, ts=timestamp(), **fields)


def fold(events):
    warnings = []
    state = fold_located(((None, row) for row in events), warnings)
    for message in warnings:
        print('Aviso: ' + message, file=sys.stderr)
    return state


def fold_located(events, warnings):
    groups = defaultdict(list)
    for location, row in events:
        if row['event'] != 'select_failed':
            groups[row['id']].append((location, row))
    states = {}
    for key, items in groups.items():
        rows = [row for _, row in items]
        opening = next((r for r in rows if r['event'] in ('open', 'legacy')), None)
        if opening is None:
            for location, row in items:
                warnings.append(f"{location or key}: {row['event']} {key}: falta evento open")
            continue
        legacy = opening['event'] == 'legacy'
        state = dict(opening, terminal=None, result=opening.get('result_raw'), reviews=[])
        if legacy:
            state['executor'] = dict(agent=opening['agent'], model=opening['model'])
        # Open and close are causal anchors even when the machines' clocks differ.
        ordered = sorted((r for r in rows if r['event'] != 'legacy'),
                         key=lambda r: (datetime.fromisoformat(r['ts']), r['machine']))
        for row in ordered:
            kind = row['event']
            if kind == 'start':
                state['terminal'] = row['terminal']
            elif kind == 'close' and state['result'] is None:
                state['result'] = row['result']
            elif kind == 'review':
                state['reviews'].append(row)
        for row in ordered:
            if row['event'] == 'amend':
                state['result'] = row['result']
        state['events'] = [opening, *(r for r in ordered if r is not opening)]
        states[key] = state
    return states


def legacy_result(value):
    return value in ('aceptado', '2º pase', 'descartado') or value.startswith('escalado a ')


def legacy_rows(paths, agent_name, old_ids=None):
    for path in paths:
        occurrences = Counter()
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            record = line.lstrip().removeprefix('- ').strip(' `')
            cells = [v.strip().strip('`') for v in record.split('·')]
            if len(cells) < 5 or not legacy_result(cells[3]):
                continue
            date = path.stem[:10]
            occurrences[line] += 1
            digest = hashlib.sha256(encode([path.name, line, occurrences[line]])).hexdigest()[:12]
            if old_ids is not None:
                old_ids['legacy-' + digest] = 'legacy-' + hashlib.sha256(encode(cells)).hexdigest()[:12]
            yield dict(v=1, event='legacy', id='legacy-' + digest, date=date, agent=agent_name(cells[0]),
                       model=cells[1], result_raw=cells[3], source=f'{path.name}:{number}')


def statistics(states):
    counts = defaultdict(Counter)
    excluded = Counter()
    for row in states.values():
        result = row['result']
        target = row['executor']
        if row.get('route') == 'manual':
            excluded['manual'] += 1
        elif result is None or result in EXCLUDED:
            excluded[result or 'open'] += 1
        else:
            if result not in SUCCESS | FAILURES and not legacy_result(result):
                raise ValueError(f"{row['id']}: resultado desconocido: {result}")
            counts[target['agent'], target['model']]['success' if result in SUCCESS else 'failure'] += 1
    models = [dict(agent=a, model=m, success=c['success'], failure=c['failure'],
                   rate=c['failure'] / c.total()) for (a, m), c in sorted(counts.items())]
    return dict(models=models, excluded=dict(excluded), history_entries=len(models))


def history(states):
    return {(r['agent'], r['model']): r['rate'] for r in statistics(states)['models']}


def import_legacy(store, args, agent_name):
    folder = Path(args.directory)
    if not folder.is_dir():
        raise OSError(f'directorio de logs inexistente: {folder}')
    old_ids = {}
    rows = {r['id']: r for r in legacy_rows(sorted(folder.glob('*.md')), agent_name, old_ids)}
    def missing(state):
        used_old = set()
        new = []
        for key, row in rows.items():
            if key in state:
                continue
            old = old_ids[key]
            if old in state and old not in used_old and state[old]['source'].rsplit(':', 1)[0] == row['source'].rsplit(':', 1)[0]:
                used_old.add(old)
            else:
                new.append(row)
        return new
    if args.dry_run:
        return dict(would_add=len(missing(store.snapshot())), added=0)
    with store.locked():
        new = missing(store.state())
        store.append('legacy', new)
        return dict(added=len(new))


def add_commands(parent, selection_flags, default_host):
    commands = parent.add_subparsers(dest='action', required=True)
    subs = {}
    for name in ('open', 'start', 'close', 'review', 'amend', 'record', 'list', 'show', 'check', 'stats', 'import-legacy', 'sync'):
        sub = subs[name] = commands.add_parser(name, **({'help': 'consulta el estado sin escribir',
            'description': 'Código: 0 abierta, 1 cerrada, 6 desconocida, 2 error de lectura.'}
            if name == 'check' else {}))
        sub.add_argument('--json', action='store_true', default=argparse.SUPPRESS)
    opening = subs['open']
    selection_flags(opening)
    opening.add_argument('--cwd', default=os.getcwd())
    opening.add_argument('--coordinator')
    opening.add_argument('--visible', action='store_true')
    opening.add_argument('--reason')
    opening.add_argument('--fallback', type=parse_target)
    opening.add_argument('--shell', action='store_true')
    for sub in (opening, subs['record']):
        sub.add_argument('--route', choices=ROUTES, default='headless')
        sub.add_argument('--task', default='')
        sub.add_argument('--request-id', required=sub is subs['record'], type=nonempty)
    for name in ('show', 'check', 'start', 'review', 'amend'):
        subs[name].add_argument('id')
    subs['start'].add_argument('--terminal', required=True, type=nonempty)
    group = subs['close'].add_mutually_exclusive_group(required=True)
    group.add_argument('id', nargs='?')
    group.add_argument('--terminal', type=nonempty)
    subs['close'].add_argument('--by')
    subs['close'].add_argument('--reviewer-result', choices=REVIEWS)
    for name in ('close', 'record', 'amend', 'review'):
        subs[name].add_argument('--no-sync', action='store_true')
        subs[name].add_argument('--result', choices=REVIEWS if name == 'review' else RESULTS, required=True)
        subs[name].add_argument('--note', required=name == 'amend', type=nonempty if name == 'amend' else str, default='')
    for flag in ('--agent', '--model'):
        subs['record'].add_argument(flag, required=True, type=nonempty)
    subs['record'].add_argument('--at', required=True, type=iso_time)
    subs['record'].add_argument('--host', default=default_host)
    subs['list'].add_argument('--open', action='store_true')
    subs['import-legacy'].add_argument('directory')
    subs['import-legacy'].add_argument('--dry-run', action='store_true')
    subs['sync'].add_argument('--dry-run', action='store_true', help='abre conexiones para comparar tamaños sin escribir')
    subs['sync'].add_argument('--peer', action='append')
    subs['sync'].add_argument('--status', action='store_true')


def nonempty(value):
    if not value.strip():
        raise argparse.ArgumentTypeError('se requiere texto')
    return value


def parse_target(value):
    agent, sep, model = value.partition(':')
    if not sep or not agent.strip() or not model.strip():
        raise argparse.ArgumentTypeError('se requiere agente:modelo')
    return value


def iso_time(value):
    try:
        when = datetime.fromisoformat(value)
        if when.utcoffset() is None:
            raise ValueError('se requiere zona horaria')
        return when.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError) as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def by_request(state, request_id):
    if request_id:
        return next((row for row in state.values() if row.get('request_id') == request_id), None)


def open_output(row):
    key = row.get('id')
    return dict(delegation_id=key, bin_path=row['executor'].get('bin_path'), selector=row['selector'], direct=False, host=row['host'],
                executor=row['executor'], reviewer=row['reviewer'], history_entries=row.get('history_entries', 0),
                warnings=row.get('warnings', []), env={'BRIDGE_DELEGATION_ID': key} if key else {})


def open_event(args, machine, state, plan, selector, error=None, at=None):
    when = at or timestamp()
    prefix = f'd-{datetime.fromisoformat(when):%Y%m%d}-{machine}-'
    key = prefix + secrets.token_hex(4)
    while key in state:
        key = prefix + secrets.token_hex(4)
    return dict(v=1, event='open', id=key, ts=when, machine=machine, host=args.host,
                **{'class': getattr(args, 'task_class', None)}, cwd=str(Path(getattr(args, 'cwd', '.')).resolve()),
                route=args.route, coordinator=getattr(args, 'coordinator', None), visible=getattr(args, 'visible', False),
                task=args.task, executor=plan['executor'], reviewer=plan.get('reviewer'), selector=selector,
                override=dict(prefer=args.prefer, reason=args.reason) if selector == 'override' else None,
                fallback=dict(target=args.fallback, error=error) if selector == 'fallback' else None,
                history_entries=plan['history_entries'], request_id=args.request_id, warnings=plan.get('warnings', []))


def compact(candidate):
    if candidate is not None:
        result = {k: candidate[k] for k in ('agent', 'cli', 'model', 'bin', 'model_args', 'effort', 'effort_args')}
        result['bin_path'] = candidate.get('bin_path')
        if candidate.get('host'):
            result['host'] = candidate['host']
        return result


def open_delegation(store, args, host, select, fallback):
    if args.prefer and not (args.reason or '').strip():
        raise Error('--prefer requiere --reason', 3)
    state = store.snapshot()
    if previous := by_request(state, args.request_id):
        return open_output(previous)
    selector = 'override' if args.prefer else 'ok'
    error = refusal = None
    try:
        plan = select()
        if plan['direct']:
            return dict(delegation_id=None, selector='ok', direct=True, host=args.host, executor=None,
                        bin_path=None, reviewer=None, env={}, warnings=plan['warnings'],
                        history_entries=plan.get('history_entries', len(history(state))))
        if not plan['executor'] or (args.executor and not plan['reviewer']):
            reasons = [r['reason'] for r in plan['rejected']]
            raise ValueError('; '.join(dict.fromkeys([getattr(args, 'usage_error', '') or
                                                      'sin candidato utilizable', *reasons])))
        plan.update(executor=compact(plan['executor']), reviewer=compact(plan['reviewer']))
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        selector = 'fallback'
        if args.fallback:
            try:
                executor, warnings = fallback()
                plan = dict(executor=executor, history_entries=len(history(state)), warnings=[error, *warnings])
            except Error as blocked:
                refusal = blocked
        else:
            refusal = Error(error, 5)
    with ExitStack() as stack:
        try:
            stack.enter_context(store.locked())
            state = store.state()
            if previous := by_request(state, args.request_id):
                return open_output(previous)
            machine = store.machine(host)
        except (OSError, ValueError, RuntimeError) as exc:
            store.warnings.append(f'{store.path}: delegación sin registrar ({exc})')
            if refusal:
                raise refusal
            return open_output(dict(plan, host=args.host, reviewer=plan.get('reviewer'), selector=selector))
        events = []
        if error:
            events.append(event('select_failed', machine, host=args.host, cwd=str(Path(args.cwd).resolve()),
                                error=str(refusal or error), **{'class': args.task_class}))
        if refusal:
            try:
                store.append(machine, events)
            except (OSError, ValueError) as exc:
                store.warnings.append(f'{store.path}: select_failed sin registrar ({exc})')
            raise refusal
        plan['warnings'] = list(dict.fromkeys(plan['warnings'] + store.warnings))
        row = open_event(args, machine, state, plan, selector, error)
        try:
            store.append(machine, [*events, row])
        except (OSError, ValueError) as exc:
            store.warnings.append(f'{store.path}: escritura de la delegación sin confirmar ({exc})')
            row['id'] = None
        return open_output(row)


def resolve(state, args):
    terminal = getattr(args, 'terminal', None)
    if args.action == 'close' and terminal:
        matches = [r for r in state.values() if r['terminal'] == terminal]
        active = [r for r in matches if r['result'] is None]
        if len(active) > 1:
            raise Error(f'terminal ambiguo: {terminal}; indique id', 1)
        if matches:
            return max(active or matches, key=lambda r: max(datetime.fromisoformat(e['ts'])
                       for e in r['events'] if e['event'] == 'start'))
    elif args.id in state:
        return state[args.id]
    raise Error('delegación desconocida: ' + (terminal if args.action == 'close' and terminal else args.id), 6)


def review_fields(row, result, note):
    reviewer = row.get('reviewer')
    return dict(result=result, reviewer={k: reviewer[k] for k in ('agent', 'model')} if reviewer else None, note=note)


def transition(store, args, host):
    with store.locked():
        state = store.state()
        row = resolve(state, args)
        key = row['id']
        if args.action == 'close' and row['result'] is not None:
            if args.result != row['result']:
                raise Error(f'{key} cerrado con {row["result"]}; use amend', 1)
            return dict(delegation_id=key, added=0)
        machine = store.machine(host)
        rows = []
        if args.action == 'start':
            if row['result'] is not None:
                raise Error('delegación cerrada', 1)
            if any(r['terminal'] == args.terminal and r['result'] is None and r['id'] != key for r in state.values()):
                raise Error('terminal ya asociado a otra delegación abierta', 1)
            if args.terminal != row['terminal']:
                rows.append(event('start', machine, id=key, terminal=args.terminal))
        elif args.action == 'amend':
            if row['result'] is None:
                raise Error('amend requiere una delegación cerrada', 1)
            rows.append(event('amend', machine, id=key, result=args.result, note=args.note))
        elif args.action == 'review':
            rows.append(event('review', machine, id=key, **review_fields(row, args.result, args.note)))
        else:
            rows.append(event('close', machine, id=key, result=args.result, note=args.note, by=args.by))
            if args.reviewer_result:
                rows.append(event('review', machine, id=key, **review_fields(row, args.reviewer_result, args.note)))
        store.append(machine, rows)
        return dict(delegation_id=key, added=len(rows))


def record(store, args, host, target):
    with store.locked():
        state = store.state()
        previous = by_request(state, args.request_id)
        if previous:
            if previous['result'] is not None:
                return dict(delegation_id=previous['id'], added=0)
            # Only finish a partially persisted one-shot record. A live open owns its request ID.
            if previous.get('class') is not None:
                raise Error(f"request-id en uso por {previous['id']}; use close", 1)
        machine = store.machine(host)
        plan = dict(executor=target(args.agent, args.model), history_entries=len(history(state)))
        row = previous or open_event(args, machine, state, plan, 'ok', at=args.at)
        close = dict(event('close', machine, id=row['id'], result=args.result, note=args.note, by=None), ts=args.at)
        events = [close] if previous else [row, close]
        store.append(machine, events)
        return dict(delegation_id=row['id'], added=len(events))


def fingerprint(data):
    return [len(data), hashlib.sha256(data).hexdigest()]


class FilePeer:
    """Both sides use the writer's lock; a stale snapshot can only extend an identical prefix."""
    def __init__(self, store):
        self.store = store

    def manifest(self):
        if not self.store.path.exists():
            return {}
        with self.store.locked(create=False):
            items = {}
            for name, path in self.store.files().items():
                try:
                    items[name] = fingerprint(path.read_bytes())
                except OSError as exc:
                    items[name] = [None, str(exc)]
            return items

    def read(self, name):
        with self.store.locked(create=False):
            return self.store.event_path(name).read_bytes()

    def merge(self, name, incoming, dry_run=False):
        validate_batch(incoming, name)
        if dry_run and not self.store.path.exists():
            return bool(incoming)
        with self.store.locked(create=not dry_run):
            path = self.store.event_path(name)
            if name == f'events-{self.store.machine()}.jsonl':
                raise ValueError(f'{name}: se rechazan datos remotos para el archivo propio')
            old = path.read_bytes() if path.exists() else b''
            if old.startswith(incoming):
                return False
            if not incoming.startswith(old):
                raise ValueError(f'{name}: historiales divergentes')
            if not dry_run:
                append_bytes(path, incoming[len(old):])
            return True


# Bootstrap through the real installed script directory, including symlinks on Termux.
PEER_BOOT = """import runpy,shutil,sys
from pathlib import Path
p = Path(sys.argv[1]).expanduser() if sys.argv[1] else Path.home()/'.local/bin/bridge-models'
if not sys.argv[1] and not p.exists():
    p = Path(shutil.which('bridge-models') or p)
runpy.run_path(str(p.resolve(strict=True).with_name('bridge_delegations.py')),run_name='__main__')
"""


def peer_request(peer, request):
    op = request['op']
    if op == 'manifest':
        return peer.manifest()
    if op == 'read':
        data = peer.read(request['name'])
        validate_batch(data, request['name'])
        return base64.b64encode(data).decode('ascii')
    if op == 'merge':
        return peer.merge(request['name'], base64.b64decode(request['data'], validate=True), request['dry_run'])
    raise ValueError(f'operación desconocida: {op}')


class SshPeer:
    def __init__(self, name):
        if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9@_.-]*', name):
            raise ValueError(f'alias SSH inválido: {name}')
        self.name = name

    def call(self, op, **fields):
        remote = shlex.join(['python3', '-c', PEER_BOOT, os.getenv('BRIDGE_DELEGATIONS_REMOTE_BIN', '')])
        search = '/opt/homebrew/bin:/usr/local/bin:/data/data/com.termux/files/usr/bin:/usr/bin:/bin'
        command = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5', '-o', 'RemoteCommand=none',
                   self.name, f'PATH="{search}:$PATH" {remote}']
        try:
            run = subprocess.run(command, input=encode(dict(op=op, **fields)), capture_output=True, timeout=15)
        except subprocess.TimeoutExpired as exc:
            raise OSError('SSH excedió el límite de 15 s') from exc
        if run.returncode:
            raise OSError(f'ssh exit {run.returncode}: {run.stderr.decode(errors="replace").strip()}')
        return json.loads(run.stdout)

    def manifest(self):
        return self.call('manifest')

    def read(self, name):
        return base64.b64decode(self.call('read', name=name), validate=True)

    def merge(self, name, incoming, dry_run=False):
        return self.call('merge', name=name, data=base64.b64encode(incoming).decode('ascii'), dry_run=dry_run)


def copy_longer(peer_name, source, dest, available, existing, dry_run, problems, sources=None):
    changed = []
    for name, info in available.items():
        try:
            check(FILE_NAME.fullmatch(name), f'nombre remoto inválido: {name}')
            size, digest = info
            other_size, other_digest = existing.get(name, [0, None])
            for length, checksum in (info, (other_size, other_digest)):
                check(type(length) is int and length >= 0, f'{name}: {checksum}')
            if size == other_size and other_digest:
                check(digest == other_digest, f'{name}: historiales divergentes')
            if size <= other_size:
                continue
            reader = (sources or {}).get(name, source)
            data = reader.read(name)
            # Check the prefix before forwarding a divergent or malformed local copy.
            if other_size:
                check(fingerprint(data[:other_size])[1] == other_digest, f'{name}: historiales divergentes')
            validate_batch(data, name)
            if dest.merge(name, data, dry_run):
                changed.append(name)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            detail = str(exc)
            message = f'{peer_name}: {detail}' if name in detail else f'{peer_name}: {name}: {detail}'
            if message not in problems:
                problems.append(message)
    return changed


def configured_peers(store):
    path = store.path / 'peers'
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text().splitlines() if line.strip() and not line.startswith('#')]


def connect_peer(entry, transport):
    """A peers line may list alternate SSH hosts for one machine: `host|host-wg`. The first that answers wins."""
    hosts = [part.strip() for part in entry.split('|') if part.strip()]
    failures = []
    for host in hosts:
        try:
            remote = transport(host)
            return remote, remote.manifest()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            failures.append(str(exc) if len(hosts) == 1 else f'{host}: {exc}')
    raise OSError(' | '.join(failures) or 'entrada de peers vacía')


def sync_hub(store, peers, dry_run, transport):
    warnings, pulled, transfers = [], {}, {}
    local = FilePeer(store)
    if peers and not dry_run:
        with store.locked():
            (store.path / 'last-sync-attempt').touch(mode=0o600)
    preview, sources = local.manifest() if dry_run else {}, {}
    healthy = set()
    for name in peers:
        try:
            remote, theirs = connect_peer(name, transport)
            issues = []
            files = copy_longer(name, remote, local, theirs, preview if dry_run else local.manifest(), dry_run, issues)
            if dry_run:
                for filename in files:
                    preview[filename], sources[filename] = theirs[filename], remote
            pulled[name] = (remote, theirs, files, issues)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            warnings.append(f'{name}: {exc}')
    for name, (remote, theirs, files, issues) in pulled.items():
        try:
            pushed = copy_longer(name, local, remote, preview if dry_run else local.manifest(), theirs, dry_run, issues, sources)
            if not issues or files or pushed:
                healthy.add(name)
            transfers[name] = dict(pulled=files, pushed=pushed)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            warnings.append(f'{name}: {exc}')
        warnings.extend(issues)
    if warnings and not healthy:
        raise Error('; '.join(warnings), 2)
    return dict(peers=transfers, warnings=warnings, dry_run=dry_run)


def sync_role(store):
    if (store.path / 'peers').is_file():
        return 'hub'
    return 'spoke' if (store.path / 'hub').is_file() else 'standalone'


def read_sync_state(store):
    path = store.path / 'sync-state.json'
    try:
        state = json.loads(path.read_bytes())
        keys = ('last_attempt', 'last_success', 'last_error')
        check(isinstance(state, dict) and all(k in state and (state[k] is None or isinstance(state[k], str))
                                              for k in keys), 'estado de sincronización inválido')
    except FileNotFoundError:
        # A hub upgraded from the first release may already have an attempt marker.
        try:
            last = (store.path / 'last-sync-attempt').stat().st_mtime
        except FileNotFoundError:
            last = None
        return dict(last_attempt=datetime.fromtimestamp(last, timezone.utc).isoformat() if last is not None else None,
                    last_success=None, last_error=None)
    except (ValueError, RecursionError) as exc:
        store.warnings.append(f'{path}: estado de sincronización inválido ({exc})')
        return dict(last_attempt=None, last_success=None, last_error=None)
    return state


def update_sync_state(store, *, attempt=None, success=False, error=None):
    # Never hold the registry lock across a connection. An older worker may finish last.
    with store.locked():
        state = read_sync_state(store)
        starting = attempt is None
        if starting:
            attempt = state['last_attempt'] = timestamp()
        if success:
            state['last_success'] = timestamp()
        if state['last_attempt'] == attempt and (not starting or error):
            state['last_error'] = error[:2048] if error else None
        tmp = tempfile.NamedTemporaryFile(dir=store.path, delete=False)
        try:
            with tmp:
                tmp.write(encode(state))
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, store.path / 'sync-state.json')
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        return attempt


def push_own(store, peers, dry_run, transport):
    hub = (store.path / 'hub').read_text().strip()
    if not hub or len(hub.split()) != 1:
        raise ValueError('hub requiere un único host SSH')
    if peers and set(peers) != {hub}:
        raise Error(f'este spoke solo sincroniza con {hub}', 3)
    with store.locked(create=False):
        machine = store.machine()
        if machine is None:
            return dict(peers={}, warnings=['sin eventos locales'], dry_run=dry_run)
        name = f'events-{machine}.jsonl'
        path = store.event_path(name)
        if not path.exists():
            return dict(peers={}, warnings=['sin eventos locales'], dry_run=dry_run)
        data = path.read_bytes()
    try:
        validate_batch(data, name)
        changed = transport(hub).merge(name, data, dry_run)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise Error(f'{hub}: {exc}', 2) from exc
    changes = dict(pulled=[], pushed=[name] if changed else [])
    return dict(peers={hub: changes}, warnings=[], dry_run=dry_run)


def sync(store, peers, dry_run=False, transport=SshPeer):
    role = sync_role(store)
    if role == 'standalone':
        warning = ['falta el archivo peers; sincronización desactivada'] if peers else []
        return dict(peers={}, warnings=warning, dry_run=dry_run)
    if role == 'hub':
        peers = list(dict.fromkeys(peers if peers is not None else configured_peers(store)))
        if not peers:
            return dict(peers={}, warnings=[], dry_run=dry_run)
    operation = sync_hub if role == 'hub' else push_own
    if dry_run:
        return operation(store, peers, True, transport)
    attempt = update_sync_state(store)
    try:
        result = operation(store, peers, False, transport)
    except (Error, OSError, ValueError, subprocess.SubprocessError) as exc:
        update_sync_state(store, attempt=attempt, error=str(exc))
        raise
    update_sync_state(store, attempt=attempt, success=bool(result['peers']), error='; '.join(result['warnings']))
    return result


def launch_sync(script, output):
    process_flags = (dict(creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
                     if os.name == 'nt' else dict(start_new_session=True))
    subprocess.Popen([sys.executable, str(script), 'delegate', 'sync', '--json'],
                     stdin=subprocess.DEVNULL, stdout=output, stderr=output, **process_flags)


def schedule_hub_sync(store, script):
    with store.locked():
        last = store.path / 'last-sync-attempt'
        if last.exists() and time.time() - last.stat().st_mtime <= 600:
            return
        last.touch(mode=0o600)
        try:
            with (store.path / 'sync.log').open('ab') as log:
                launch_sync(script, log)
        except OSError as exc:
            print(f'Aviso: no se pudo iniciar delegate sync: {exc}', file=sys.stderr)
            raise


def maybe_sync(store, args, script, *, added=True):
    if args.no_sync or os.getenv('BRIDGE_DELEGATIONS_NO_SYNC') == '1':
        return
    action = getattr(args, 'action', 'close')
    try:
        role = sync_role(store)
        if role == 'hub' and action in ('open', 'close'):
            schedule_hub_sync(store, script)
        elif role == 'spoke' and added and action in ('close', 'record', 'amend', 'review'):
            launch_sync(script, subprocess.DEVNULL)
    except (OSError, ValueError) as exc:
        # The event is durable. A scheduling failure is diagnostic only.
        try:
            update_sync_state(store, error=str(exc))
        except (OSError, ValueError):
            pass  # A store that cannot persist diagnostics must still return the event result.


def check_command(args):
    store = Store()
    try:
        state = store.check_state(args.id)
    except (OSError, ValueError, RuntimeError) as exc:
        print('bridge-models: ' + ' '.join(str(exc).splitlines()), file=sys.stderr)
        return 2
    for message in dict.fromkeys(store.warnings):
        print('Aviso: ' + message, file=sys.stderr)
    if args.json:
        print(json.dumps(dict(delegation_id=args.id, state=state), ensure_ascii=False))
    return {'open': 0, 'closed': 1, 'unknown': 6}[state]


def execute(args, host, select, target, agent_name, script, fallback=None):
    store = Store()
    try:
        result = execute_store(store, args, host, select, target, agent_name, script, fallback)
    except Error as exc:
        exc.warnings = list(dict.fromkeys(store.warnings))
        raise
    if store.warnings:
        result = dict(result, warnings=list(dict.fromkeys(result.get('warnings', []) + store.warnings)))
    return result


def execute_store(store, args, host, select, target, agent_name, script, fallback):
    action = args.action
    if action == 'open':
        result = open_delegation(store, args, host, select, fallback)
    elif action in ('close', 'start', 'amend', 'review'):
        result = transition(store, args, host)
    elif action == 'record':
        result = record(store, args, host, target)
    elif action == 'sync':
        if args.status:
            return dict(role=sync_role(store), **read_sync_state(store))
        return sync(store, args.peer, args.dry_run)
    elif action == 'import-legacy':
        return import_legacy(store, args, agent_name)
    else:
        state = store.snapshot()
        if action == 'stats':
            return statistics(state)
        if action == 'show':
            return resolve(state, args)
        return dict(delegations=[{k: v for k, v in row.items() if k != 'events'}
                                 for row in state.values() if not args.open or row['result'] is None])
    if action != 'start' and result.get('delegation_id'):
        maybe_sync(store, args, script, added=bool(result.get('added')))
    return result


def render(args, result):
    for warning in result.get('warnings', []):
        print('Aviso: ' + warning, file=sys.stderr)
    if args.action == 'sync' and args.status:
        for key, label in [('role', 'Rol'), ('last_attempt', 'Último intento'), ('last_success', 'Último éxito'),
                           ('last_error', 'Último error')]:
            print(f'{label}: {result[key] or "—"}')
        return
    if args.action != 'open':
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return
    if not args.shell:
        target = result['executor']
        print('Trabajo directo' if result['direct'] else f"Ejecutor: {target['agent']} · {target['model']}")
    if result['delegation_id']:
        print('export BRIDGE_DELEGATION_ID=' + result['delegation_id'])


if __name__ == '__main__':
    try:
        print(json.dumps(peer_request(FilePeer(Store()), json.load(sys.stdin))))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(str(exc))
