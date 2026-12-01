#!/usr/bin/env python3
"""Offline behavioral tests. No HTTP access, including on accidental regressions."""
import contextlib
import copy
import http.client
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse

HERE = Path(__file__).resolve().parent
FIXTURES = Path(os.environ.get('BRIDGE_MODELS_FIXTURES', str(HERE / 'bridge-models-fixtures')))
loader = importlib.machinery.SourceFileLoader('bridge_models', str(HERE / 'bridge-models'))
spec = importlib.util.spec_from_loader(loader.name, loader)
bridge = importlib.util.module_from_spec(spec)
loader.exec_module(bridge)

# Synthetic healthy-group routing fixture (Claude plan 37% is invented for tests). Today's real raw /usage is tested separately below.
USAGE_TABLE = '''Agente      | Ventana                | Usado %                  | Resetea
Claude Code | 7 días                 | 37%                     | —
Codex       | 7 días                 | 46%                      | mar 10 nov 02:41
Cursor      | Included               | 96%                      | jue 19 nov 00:00
            | Auto                   | 97%                      | jue 19 nov 00:00
            | API                    | 64%                      | jue 19 nov 00:00
agy         | Gemini Models · 7 días          | 0%                       | mié 11 nov 11:27
            | Gemini Models · 5 horas         | 0%                       | jue 05 nov 04:56
            | Claude and GPT models · 7 días  | 0%                       | mié 11 nov 23:56
            | Claude and GPT models · 5 horas | 0%                       | jue 05 nov 04:56
            | Gemini 4 Argon · 7 días         | 0%                       | mié 11 nov 11:27
Copilot     | Premium requests (mes) | 1.6%                     | mar 01 dic 00:00
'''


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


def ensure_codex_62_dataset_rows(data):
    """El export real aún no trae 6.2: copiamos filas de 6.1/6-astra solo para métricas/precio en tests offline."""
    models = data['models']
    for new_id, source_id in (('openai/gpt-6.2-sol', 'openai/gpt-6.1-sol'),
                              ('openai/gpt-6.2-astra', 'openai/gpt-6-astra')):
        if any(m['id'] == new_id for m in models):
            continue
        try:
            source = next(m for m in models if m['id'] == source_id)
        except StopIteration:
            continue
        models.append(dict(copy.deepcopy(source), id=new_id,
                           name=source.get('name', '').replace('6.1', '6.2').replace('6 ', '6.2 ') or new_id))


class BridgeModelsTests(unittest.TestCase):
    def setUp(self):
        bridge._PROCESS_SCAN_ATTEMPTED = False
        self.temp = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(self.temp.cleanup)
        self.cache = Path(self.temp.name) / 'cache'
        self.cache.mkdir(parents=True, exist_ok=True)
        self.lister_fix = patch.object(bridge, 'run_lister', return_value='offline-model\toffline\n')
        self.lister_fix.start()
        self.addCleanup(self.lister_fix.stop)
        self.payload = fixture('export-fixture.json')
        self.data = self.payload['dataset']
        self.channels = bridge.load_channels(HERE / 'model-channels.json')
        # Host mac + ssh de Mac para que la suite legacy no dependa del OS del runner.
        self.env = patch.dict(os.environ, BRIDGE_MODELS_CACHE=str(self.cache),
                              BRIDGE_MODELS_BASE=bridge.DEFAULT_BASE,
                              BRIDGE_MODELS_CHANNELS=str(HERE / 'model-channels.json'),
                              BRIDGE_MODELS_LOCAL_HOST='mac',
                              BRIDGE_DELEGATIONS_DIR=str(Path(self.temp.name) / 'registry'),
                              BRIDGE_DELEGATIONS_NO_SYNC='1',
                              PREFIX='',
                              TERMUX_VERSION='')
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop('OLLAMA_HOST', None)  # a developer's shell value must not override the config under test
        sibling = patch.object(bridge, 'agent_usage_bin', side_effect=lambda: bridge.installed_bin('agent-usage'))
        sibling.start()
        self.addCleanup(sibling.stop)
        self.real_agent_usage_bin = REAL_AGENT_USAGE_BIN
        inventory = patch.object(bridge.shutil, 'which', side_effect=lambda name: '/local/' + name)
        inventory.start()
        self.addCleanup(inventory.stop)
        self.ssh_fix = patch.object(bridge, 'ssh_bin', return_value='/usr/bin/ssh')
        self.ssh_fix.start()
        self.addCleanup(self.ssh_fix.stop)
        if hasattr(bridge, 'quota_now'):
            clock = patch.object(bridge, 'quota_now', return_value=bridge.stamp('2026-11-05T04:00:00Z'))
            clock.start()
            self.addCleanup(clock.stop)
        self.network = patch.object(bridge.urllib.request, 'urlopen',
                                    side_effect=AssertionError('NETWORK FORBIDDEN'))
        self.network.start()
        self.addCleanup(self.network.stop)

        # Cualquier subprocess real sin parche explícito debe fallar en la suite.
        self.subprocess_guard = patch.object(bridge.subprocess, 'run',
                                            side_effect=AssertionError('SUBPROCESS FORBIDDEN'))
        self.subprocess_guard.start()
        self.addCleanup(self.subprocess_guard.stop)
        self.popen_guard = patch.object(bridge.subprocess, 'Popen',
                                        side_effect=AssertionError('SUBPROCESS FORBIDDEN'))
        self.popen_guard.start()
        self.addCleanup(self.popen_guard.stop)
        if type(self) is BridgeModelsTests and hasattr(bridge, 'local_snapshot'):
            snapshot = patch.object(bridge, 'local_snapshot', return_value={})
            snapshot.start()
            self.addCleanup(snapshot.stop)

    def seed(self, age=0):
        ensure_codex_62_dataset_rows(self.data)
        meta = dict(fetchedAt=bridge.dt.datetime.fromtimestamp(time.time() - age,
                    bridge.dt.timezone.utc).isoformat(), generatedAt=self.data['generatedAt'],
                    source=bridge.BULK_URL, bytes=123, rateLimitRemaining='499',
                    lastModified='Mon, 02 Nov 2026 20:44:35 GMT')
        bridge.atomic_json(self.cache / 'export.json', self.payload)
        bridge.atomic_json(self.cache / 'meta.json', meta)
        return meta

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bridge.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def select(self, task='intermediate', raw=None, *flags):
        ensure_codex_62_dataset_rows(self.data)
        self.seed()
        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(raw if raw is not None else USAGE_TABLE)
        code, out, err = self.run_cli('select', '--class', task, '--usage', str(usage), '--json', *flags)
        self.assertEqual(0, code, err)
        return json.loads(out)

    def add_hydrogen_row(self):
        """The synthetic export has no Hydrogen row; copy Flash's (synthetic price, not a real one) so cost ranks as before."""
        models = self.payload['dataset']['models']
        flash = next(m for m in models if m['id'] == 'google/gemini-3.8-flash')
        models.append(dict(copy.deepcopy(flash), id='google/gemini-4-hydrogen', slug='gemini-4-hydrogen',
                           name='Google: Gemini 4 Hydrogen'))

    def add_neon_row(self, output=7.0, input_=1.4):
        """Fila sintética de Neon para pruebas de capacidad y coste en selección seria."""
        models = self.payload['dataset']['models']
        if any(m['id'] == 'google/gemini-4-neon' for m in models):
            return
        flash = next(m for m in models if m['id'] == 'google/gemini-3.8-flash')
        row = dict(copy.deepcopy(flash), id='google/gemini-4-neon', slug='gemini-4-neon', name='Google: Gemini 4 Neon')
        row['pricing'] = dict(row['pricing'], inputPerM=input_, outputPerM=output)
        models.append(row)

    def test_select_nine_policy_scenarios(self):
        self.priced_hydrogen()  # the real dataset prices Hydrogen ($1.5 / $7.5); the bare fixture has no row
        trivial = self.select('trivial')
        self.assertTrue(trivial['direct'])
        self.assertEqual('self', trivial['executor']['agent'])
        self.assertIsNone(trivial['reviewer'])
        for task in ('intermediate', 'complex', 'audit'):
            with self.subTest(task=task):
                result = self.select(task)
                # complex is the serious tier: Opus (Claude 37 %, band 0 on the measured quota, highest capability) wins;
                # Fable is protected and Argon has no tbench row
                self.assertEqual('claude' if task == 'complex' else 'agy', result['executor']['agent'])
                self.assertEqual('claude-opus-5-5' if task == 'complex' else 'gemini-4-hydrogen-medium',
                                 result['executor']['model'])
                self.assertEqual('complex' if task == 'complex' else 'intermediate', result['executor']['tier'])
                self.assertNotEqual(result['executor']['agent'], result['reviewer']['agent'])
        review = self.select('review', None, '--executor', 'codex')
        self.assertEqual('codex', review['executor']['agent'])
        self.assertNotEqual('codex', review['reviewer']['agent'])
        for host in ('fold', 'ally'):
            result = self.select('intermediate', None, '--host', host)
            for key in ('executor', 'reviewer'):
                self.assertIn('/usr/bin/ssh', result[key + '_command'])
                if host == 'ally':
                    self.assertIn('ai run ', result[key + '_command'])
                else:
                    self.assertNotIn('&& ai ', result[key + '_command'])
                self.assertNotIn('--ephemeral', result[key + '_command'])
                self.assertNotIn('/Users/', result[key + '_command'])
        with patch.object(bridge, 'usage_snapshot', return_value=bridge.parse_usage(USAGE_TABLE)):
            code, out, err = self.run_cli('select', '--class', 'intermediate', '--prefer', 'cursor')
        self.assertEqual(2, code)
        self.assertIn('sin fecha de reinicio: volver a medir', err)
        unknown = self.select('intermediate', '{}')
        self.assertIsNone(unknown['executor'])
        self.assertIsNone(unknown['reviewer'])
        self.assertTrue(any('desconocida ≠ libre' in r['reason'] for r in unknown['rejected']))

    def test_select_existing_executor_preference_is_for_independent_reviewer(self):
        result = self.select('review', USAGE_TABLE.replace('96%', '20%').replace('97%', '20%'), '--executor', 'codex', '--prefer', 'cursor')
        self.assertEqual('codex', result['executor']['agent'])
        self.assertEqual('cursor', result['reviewer']['agent'])
        self.seed()
        with patch.object(bridge, 'usage_snapshot', return_value={}):
            code, out, err = self.run_cli('select', '--class', 'review', '--executor', 'codex', '--prefer', 'codex')
        self.assertEqual(1, code, err)

    def test_select_quota_boundary_and_malformed_windows(self):
        for used in (84.9, 85, 96):
            usage = json.dumps(dict(codex=dict(windows=[dict(window='7 días', used_pct=used)])))
            result = self.select('intermediate', usage, '--claude-mode', 'external')
            self.assertEqual(used < 85, result['executor'] is not None)
        for invalid in (None, -1, 101, True, '0'):
            usage = json.dumps(dict(codex=dict(windows=[dict(window='7 días', used_pct=invalid)])))
            self.assertIsNone(self.select('intermediate', usage, '--claude-mode', 'external')['executor'])
        raw = 'Codex | 7 días | 10% | x\n | 5 horas | n/d | x'
        self.assertIsNone(self.select('intermediate', raw, '--claude-mode', 'external')['executor'])

    def test_select_history_then_cost_without_provider_rotation(self):
        usage = json.dumps({a: dict(windows=[dict(window='Gemini 4 Argon · 7 días' if a == 'agy' else '7 días', used_pct=10)])
                            for a in ('codex', 'agy', 'cursor')})
        candidates = [dict(agent=a, cli=a, model=a, used_pct=10, cost=cost, input_cost=1)
                      for a, cost in [('codex', 10), ('agy', 10), ('cursor', 6)]]
        self.assertEqual('cursor', min(candidates, key=lambda c: bridge.selection_rank(c, {}))['agent'])
        log = Path(self.temp.name) / 'log.md'
        log.write_text('- `codex · gpt-6.1-sol · 6 min · aceptado · real verification`\n'
                       'cursor · grok-4.7-medium-fast · 2 min · descartado · wrong cwd\n')
        with patch.dict(os.environ, BRIDGE_MODELS_LOG=str(log)):
            first = self.select('intermediate', usage)
            self.assertEqual('codex', first['executor']['agent'])
            self.assertEqual(first, self.select('intermediate', usage))

    def test_select_haiku_sonnet_explicit_and_shared_quota_warning(self):
        for task, model in [('trivial', 'claude-haiku-5-5'), ('intermediate', 'claude-sonnet-5-5')]:
            result = self.select(task, None, '--prefer', 'claude:' + model)
            self.assertEqual(model, result['executor']['model'])
            self.assertTrue(any('cuota compartida con la sesión; resuelta por buckets' in w for w in result['warnings']))
            self.assertIn('Agent(', result['executor_command'])

    def test_select_usage_stdin_and_default_read_only_probe(self):
        self.priced_hydrogen()  # the real dataset prices Hydrogen; without a row its unknown cost would rank behind Codex
        self.seed()
        raw = USAGE_TABLE
        with patch.object(bridge.sys, 'stdin', io.StringIO(raw)):
            code, out, err = self.run_cli('select', '--class', 'audit', '--usage', '-', '--json')
        self.assertEqual(0, code, err)
        self.assertEqual('agy', json.loads(out)['executor']['agent'])
        # which() mocked: hosts without agent-usage on PATH (native Windows) must still exercise the local probe.
        with patch.object(bridge.shutil, 'which', side_effect=lambda name: '/local/' + name), \
             patch.object(bridge.subprocess, 'run', return_value=type('Run', (), dict(returncode=0, stdout=raw))()) as run:
            self.assertEqual(0, self.run_cli('select', '--class', 'review')[0])
        cmd = run.call_args.args[0]
        self.assertEqual('--json', cmd[-1])
        self.assertEqual(['/local/bash', '/local/agent-usage', '--json'], cmd)

    def test_select_host_and_cost_rules_cannot_be_overridden(self):
        self.seed()
        for host, preference in [('ally', 'claude'), ('fold', 'dsh'), ('mac', 'cursor:claude-opus-5-5-*')]:
            with patch.object(bridge, 'usage_snapshot', return_value={}):
                self.assertEqual(1, self.run_cli('select', '--class', 'intermediate', '--host', host,
                                             '--prefer', preference)[0])

    def test_select_has_no_permanent_provider_favorite(self):
        for agent in ('codex', 'cursor', 'claude', 'agy'):
            with self.subTest(agent=agent):
                usage = {agent: dict(windows=[dict(window='Gemini Models · 7 días' if agent == 'agy' else 'Auto' if agent == 'cursor' else '7 días', used_pct=0)])}
                result = self.select('intermediate', json.dumps(usage))
                self.assertEqual(bridge.agent_name(agent), result['executor']['agent'])
        usage = dict(claude=dict(windows=[dict(window='7 días', used_pct=0)]))
        result = self.select('trivial', json.dumps(usage), '--prefer', 'claude')
        self.assertEqual('claude-haiku-5-5', result['executor']['model'])

    def test_select_stale_cache_refresh_and_no_sync(self):
        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        base = ['select', '--class', 'intermediate', '--usage', str(usage), '--json']
        meta = self.seed(age=25 * 3600)
        original_generated = self.data['generatedAt']

        def refresh(cache, base_url, force=False, persist_required=True):
            data, cached_meta = bridge.cached(cache)
            touched = dict(cached_meta, fetchedAt=bridge.now())
            bridge.atomic_json(self.cache / 'meta.json', touched)
            return dict(message='sync ok', data=data, meta=touched, **touched)

        with patch.object(bridge, 'sync', side_effect=refresh) as sync:
            code, out, err = self.run_cli(*base)
            sync.assert_called_once()
        payload = json.loads(out)
        self.assertEqual(0, code, err)
        self.assertEqual(original_generated, payload['data_date'])
        self.assertFalse(any('sin refrescar' in w for w in payload['warnings']))
        self.seed(age=25 * 3600)
        with patch.object(bridge, 'sync', side_effect=bridge.Failure('HTTP 503: cache viejo conservado', 2)):
            code, out, err = self.run_cli(*base)
        payload = json.loads(out)
        self.assertEqual(0, code, err)
        self.assertEqual(original_generated, payload['data_date'])
        self.assertTrue(any('benchmark sin refrescar (HTTP 503)' in w for w in payload['warnings']))
        self.seed(age=25 * 3600)
        with patch.object(bridge, 'sync', side_effect=AssertionError('NETWORK FORBIDDEN')):
            self.assertEqual(0, self.run_cli(*base, '--no-sync')[0])

    def test_select_refresh_nonfatal_and_one_hour_backoff(self):
        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        base = ['select', '--class', 'intermediate', '--usage', str(usage), '--json']
        generated = self.data['generatedAt']
        meta = self.seed(age=25 * 3600)
        fetched_before = meta['fetchedAt']
        with patch.object(bridge, 'sync', side_effect=http.client.IncompleteRead(b'stalled')):
            first = json.loads(self.run_cli(*base)[1])
        self.assertEqual(generated, first['data_date'])
        self.assertTrue(any('sin refrescar' in w for w in first['warnings']))
        stored = bridge.read_json(self.cache / 'meta.json')
        self.assertEqual(fetched_before, stored['fetchedAt'])
        self.assertIn('refreshFailedAt', stored)
        with patch.object(bridge, 'sync', side_effect=AssertionError('should not refresh within 1h')) as sync:
            second = json.loads(self.run_cli(*base)[1])
        sync.assert_not_called()
        self.assertEqual(generated, second['data_date'])
        stored['refreshFailedAt'] = bridge.dt.datetime.fromtimestamp(time.time() - 3700,
                    bridge.dt.timezone.utc).isoformat()
        bridge.atomic_json(self.cache / 'meta.json', stored)
        with patch.object(bridge, 'sync', side_effect=lambda *a, **k: dict(message='ok', data=self.data,
                    meta=stored, **stored)) as sync:
            json.loads(self.run_cli(*base)[1])
        sync.assert_called_once()
        self.seed(age=25 * 3600)
        bridge.atomic_json(self.cache / 'meta.json',
                           dict(meta, refreshFailedAt=bridge.dt.datetime.fromtimestamp(time.time() - 7200,
                                bridge.dt.timezone.utc).isoformat()))
        with patch.object(bridge, 'request', return_value=(304, {}, b'')) as req:
            bridge.sync(self.cache, bridge.DEFAULT_BASE)
        req.assert_called_once()

    def test_select_cache_write_nonfatal_and_sync_still_raises(self):
        before = self.seed(age=0)
        payload_text = json.dumps(self.payload)
        new_generated = '2026-12-01T00:00:00Z'
        self.payload['dataset']['generatedAt'] = new_generated
        payload_text = json.dumps(self.payload)
        real_atomic = bridge.atomic_json
        writes = {'count': 0}

        def deny_meta_only(path, value):
            writes['count'] += 1
            if path.name == 'meta.json':
                raise OSError('denied')
            return real_atomic(path, value)

        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        self.seed(age=25 * 3600)
        with patch.object(bridge, 'request', return_value=(200, {}, payload_text.encode())):
            with patch.object(bridge, 'atomic_json', side_effect=deny_meta_only):
                code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage', str(usage), '--json')
        self.assertEqual(0, code, err)
        self.assertEqual(new_generated, json.loads(out)['data_date'])
        with patch.object(bridge, 'request', return_value=(200, {}, payload_text.encode())):
            with patch.object(bridge, 'atomic_json', side_effect=deny_meta_only):
                with self.assertRaises(bridge.Failure):
                    bridge.sync(self.cache, bridge.DEFAULT_BASE, force=True)
        self.data['generatedAt'] = before['generatedAt']
        self.payload['dataset']['generatedAt'] = before['generatedAt']

    def test_select_exit_two_without_cache_or_download(self):
        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        for name in ('export.json', 'meta.json'):
            path = self.cache / name
            if path.exists():
                path.unlink()
        with patch.object(bridge, 'request', return_value=(503, {}, b'offline')):
            code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage', str(usage))
        self.assertEqual(2, code)
        self.assertIn('cache', err.lower())

    def test_select_exit_zero_empty_cache_download_unwritable(self):
        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        payload_text = json.dumps(self.payload)
        if (self.cache / 'export.json').exists():
            (self.cache / 'export.json').unlink()
        if (self.cache / 'meta.json').exists():
            (self.cache / 'meta.json').unlink()

        def deny_all(path, value):
            raise OSError('read-only')

        with patch.object(bridge, 'request', return_value=(200, {}, payload_text.encode())):
            with patch.object(bridge, 'atomic_json', side_effect=deny_all):
                code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage', str(usage), '--json')
        self.assertEqual(0, code, err)
        self.assertEqual(self.data['generatedAt'], json.loads(out)['data_date'])

    def test_select_warns_old_dataset_on_first_download(self):
        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        stale = bridge.dt.datetime.fromtimestamp(time.time() - 8 * 86400, bridge.dt.timezone.utc).isoformat()
        self.payload['dataset']['generatedAt'] = stale
        payload_text = json.dumps(self.payload)
        for name in ('export.json', 'meta.json'):
            path = self.cache / name
            if path.exists():
                path.unlink()
        with patch.object(bridge, 'request', return_value=(200, {}, payload_text.encode())):
            code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage', str(usage), '--json')
        self.assertEqual(0, code, err)
        self.assertTrue(any('benchmark con más de 7 días (' + stale + ')' in w for w in json.loads(out)['warnings']))
        self.data['generatedAt'] = fixture('export-fixture.json')['dataset']['generatedAt']
        self.payload['dataset']['generatedAt'] = self.data['generatedAt']

    def test_select_warns_when_benchmark_cache_exceeds_seven_days(self):
        self.seed(age=0)
        fresh = bridge.now()
        old = self.data['generatedAt']
        stale = bridge.dt.datetime.fromtimestamp(time.time() - 8 * 86400, bridge.dt.timezone.utc).isoformat()
        self.data['generatedAt'] = stale
        bridge.atomic_json(self.cache / 'export.json', self.payload)
        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage', str(usage),
                                      '--json', '--no-sync')
        self.assertEqual(0, code, err)
        warnings = json.loads(out)['warnings']
        self.assertTrue(any('benchmark con más de 7 días (' + stale + ')' in w for w in warnings))
        meta = bridge.read_json(self.cache / 'meta.json')
        fresh_fetched = meta['fetchedAt']
        self.data['generatedAt'] = fresh
        self.payload['dataset']['generatedAt'] = fresh
        self.seed(0)
        bridge.atomic_json(self.cache / 'meta.json', dict(meta, fetchedAt=fresh_fetched, generatedAt=fresh))
        code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage', str(usage),
                                      '--json', '--no-sync')
        self.assertFalse(any('benchmark con más de 7 días' in w for w in json.loads(out)['warnings']), err)

    def test_select_explicit_model_overrides_tier_and_candidate_status(self):
        for model in ('gpt-6-astra', 'gpt-6.1-terra'):
            result = self.select('intermediate', None, '--prefer', 'codex:' + model)
            self.assertEqual(model, result['executor']['model'])
            self.assertTrue(any('capacidad' in w for w in result['warnings']))

    def test_select_remote_default_quota_probe_stays_on_host(self):
        self.seed()
        for host, target in [('fold', 'fold'), ('ally', 'xbox-ally')]:
            with patch.object(bridge.subprocess, 'run', side_effect=OSError('offline')) as run:
                code, out, err = self.run_cli('select', '--class', 'review', '--host', host, '--json')
            self.assertEqual(0, code, err)
            self.assertIsNone(json.loads(out)['reviewer'])
            self.assertEqual([bridge.ssh_bin(), '-o', 'RemoteCommand=none', '-o', 'ConnectTimeout=8',
                              target], run.call_args.args[0][:-1])
            probe = run.call_args.args[0][-1]
            if host == 'ally':
                self.assertEqual('agent-usage --json', probe)
            else:
                self.assertIn('exec bash "$tool" --json', probe)
                self.assertIn('falta agent-usage', probe)

    def test_detect_local_host_ssh_bin_and_local_quota(self):
        base = dict(PREFIX='', TERMUX_VERSION='', BRIDGE_MODELS_LOCAL_HOST='')
        with patch.object(bridge.platform, 'system', return_value='Darwin'):
            with patch.dict(os.environ, base, clear=False):
                self.assertEqual('mac', bridge.detect_local_host())
                self.assertEqual('mac', bridge.default_select_host())
        with patch.object(bridge.platform, 'system', return_value='Windows'):
            with patch.dict(os.environ, base, clear=False):
                self.assertEqual('ally', bridge.detect_local_host())
        termux = dict(TERMUX_VERSION='0.118.0',
                      PREFIX='/data/data/com.termux/files/usr',
                      BRIDGE_MODELS_LOCAL_HOST='')
        with patch.object(bridge.platform, 'system', return_value='Linux'):
            with patch.dict(os.environ, termux, clear=False):
                self.assertEqual('fold', bridge.detect_local_host())
        with patch.object(bridge.platform, 'system', return_value='Linux'), \
             patch.object(bridge, 'os_release_id', return_value=''):
            with patch.dict(os.environ, base, clear=False):
                self.assertIsNone(bridge.detect_local_host())
        with patch.dict(os.environ, dict(BRIDGE_MODELS_LOCAL_HOST='fold'), clear=False):
            self.assertEqual('fold', bridge.detect_local_host())
        # setUp pins ssh_bin for the legacy tests: exercise the real function here.
        self.ssh_fix.stop()
        try:
            for is_file, which, expected in [(True, '/kitty/ssh', '/usr/bin/ssh'),
                                             (False, 'C:/OpenSSH/ssh.exe', 'C:/OpenSSH/ssh.exe'),
                                             (False, None, 'ssh')]:
                with patch.object(bridge.Path, 'is_file', return_value=is_file), \
                     patch.object(bridge.shutil, 'which', return_value=which), patch.object(bridge, 'bin_directories', return_value=[]):
                    self.assertEqual(expected, bridge.ssh_bin())
        finally:
            self.ssh_fix.start()
        with patch.dict(os.environ, dict(BRIDGE_MODELS_LOCAL_HOST='ally'), clear=False):
            with patch.object(bridge.platform, 'system', return_value='Windows'):
                args = type('Args', (), dict(usage=None, host='ally'))()
                with patch.object(bridge.shutil, 'which', return_value=None), patch.object(bridge, 'bin_directories', return_value=[]):
                    err = io.StringIO()
                    with patch.object(bridge, 'warning', side_effect=lambda msg: print(msg, file=err)):
                        usage = bridge.usage_snapshot(args)
                    self.assertEqual({}, usage)
                    self.assertIn('agent-usage no disponible', err.getvalue())

    def test_usage_snapshot_mac_local_vs_remote(self):
        run_ok = type('R', (), dict(returncode=0, stdout='{}'))()
        mac_local = dict(PREFIX='', TERMUX_VERSION='', BRIDGE_MODELS_LOCAL_HOST='')
        with patch.object(bridge.platform, 'system', return_value='Darwin'):
            with patch.dict(os.environ, mac_local, clear=False):
                args = type('Args', (), dict(usage=None, host='mac'))()
                with patch.object(bridge.shutil, 'which', side_effect=lambda name: '/local/' + name):
                    with patch.object(bridge.subprocess, 'run', return_value=run_ok) as run:
                        bridge.usage_snapshot(args)
                    self.assertEqual(['/local/bash', '/local/agent-usage', '--json'], run.call_args.args[0])
        ally_remote = dict(BRIDGE_MODELS_LOCAL_HOST='ally',
                           BRIDGE_MODELS_MAC_SSH='mac-sh',
                           PREFIX='',
                           TERMUX_VERSION='')
        with patch.dict(os.environ, ally_remote, clear=False):
            with patch.object(bridge.platform, 'system', return_value='Windows'):
                args = type('Args', (), dict(usage=None, host='mac'))()
                with patch.object(bridge.subprocess, 'run', return_value=run_ok) as run:
                    bridge.usage_snapshot(args)
                cmd = run.call_args.args[0]
                self.assertEqual(bridge.ssh_bin(), cmd[0])
                self.assertEqual('mac-sh', cmd[5])
                self.assertIn('agent-usage', cmd[6])
        fold_remote = dict(BRIDGE_MODELS_LOCAL_HOST='fold',
                           BRIDGE_MODELS_MAC_SSH='custom-mac',
                           PREFIX='',
                           TERMUX_VERSION='')
        with patch.object(bridge.platform, 'system', return_value='Darwin'):
            with patch.dict(os.environ, fold_remote, clear=False):
                args = type('Args', (), dict(usage=None, host='mac'))()
                with patch.object(bridge.subprocess, 'run', return_value=run_ok) as run:
                    bridge.usage_snapshot(args)
                cmd = run.call_args.args[0]
                self.assertEqual('custom-mac', cmd[5])
                self.assertIn('agent-usage', cmd[6])

    def test_candidate_command_local_ally_omits_ssh(self):
        with patch.dict(os.environ, BRIDGE_MODELS_LOCAL_HOST='ally'):
            cmd = bridge.candidate_command(
                dict(agent='codex', cli='codex', model='gpt-6.1-sol-medium', role='default'), 'ally')
            self.assertNotIn('ssh', cmd)
            self.assertIn('powershell', cmd)

    def test_select_ally_command_preserves_script_through_cmd_shell(self):
        self.priced_hydrogen()
        result = self.select('intermediate', None, '--host', 'ally')
        for key, agent in [('executor', 'agy'), ('reviewer', 'codex')]:
            command = result[key + '_command']
            encoded = command.split('-EncodedCommand ', 1)[1].split()[0]
            script = bridge.base64.b64decode(encoded).decode('utf-16le')
            self.assertIn('Set-Location -LiteralPath "C:\\ruta\\real\\WORKTREE"', script)
            self.assertIn('ai run ' + agent, script)
            self.assertIn('Import-Module "$env:USERPROFILE\\Tools\\ai-station\\source\\AiStation.psm1"', script)
            self.assertTrue(script.endswith('exit $LASTEXITCODE'))

    def test_select_agy_family_quota_is_not_bypassed_by_other_bucket(self):
        raw = json.dumps(dict(agy=dict(windows=[dict(window='Gemini 4 Argon · 7 días', used_pct=90),
                                               dict(window='Claude and GPT models · 7 días', used_pct=0)]),
                              codex=dict(windows=[dict(window='7 días', used_pct=46)])))
        result = self.select('intermediate', raw)
        self.assertEqual('codex', result['executor']['agent'])
        with patch.object(bridge, 'usage_snapshot', return_value=bridge.parse_usage(raw)):
            code, out, err = self.run_cli('select', '--class', 'intermediate', '--prefer', 'agy:gemini-4-argon-medium')
        self.assertEqual(2, code)
        self.assertIn('sin fecha de reinicio: volver a medir', err)

    def test_round2_shared_session_and_separable_haiku(self):
        result = self.select('trivial', None, '--separable')
        self.assertEqual('claude-haiku-5-5', result['executor']['model'])
        self.assertIn('Agent(model="haiku"', result['executor_command'])
        self.assertTrue(any('cuota compartida con la sesión; resuelta por buckets' in w for w in result['warnings']))
        result = self.select('intermediate', '{}')
        self.assertIsNone(result['executor'])
        self.assertTrue(any('desconocida ≠ libre' in r['reason'] for r in result['rejected']
                             if r['channel'].startswith('claude:') and 'fable' not in r['channel']))
        external = self.select('intermediate', '{}', '--claude-mode', 'external')
        self.assertIsNone(external['executor'])
        self.assertTrue(any('desconocida ≠ libre' in r['reason'] for r in external['rejected']
                            if r['channel'].startswith('claude:')))

    def test_round2_external_below_50_wins_and_justified_opus(self):
        self.priced_hydrogen()
        result = self.select('intermediate')
        self.assertEqual('agy', result['executor']['agent'])
        result = self.select('complex', None, '--justify', 'architecture with conflicting evidence')
        self.assertEqual('claude-opus-5-5', result['executor']['model'])
        self.assertIn('Agent(model="opus"', result['executor_command'])
        self.assertNotEqual('claude', result['reviewer']['agent'])
        # a serious class is itself the justification for Opus: it competes without --justify on its measured quota band
        # (37 %, band 0), then capability; Fable is protected and is never chosen automatically
        complex_result = self.select('complex')
        self.assertEqual('claude-opus-5-5', complex_result['executor']['model'])
        reasons = {r['channel']: r['reason'] for r in complex_result['rejected']}
        self.assertIn('protegido', reasons['claude:claude-fable-5-1'])
        result = self.select('complex', None, '--prefer', 'claude:claude-opus-5-5')
        self.assertEqual('claude-opus-5-5', result['executor']['model'])
        self.assertFalse(any('requiere --justify' in w for w in result['warnings']))

    def test_round2_cipher_up_down_and_unknown_never_probes(self):
        self.seed()
        with patch.object(bridge.subprocess, 'run', side_effect=AssertionError('NO NETWORK')):
            for alias in ('cipher', 'hermes'):
                result = self.select('intermediate', None, '--prefer', alias, '--availability', 'cipher=up')
                self.assertEqual('cipher', result['executor']['agent'])
                self.assertEqual('homelab', result['executor']['host'])
                self.assertEqual('candidate', result['executor']['role'])
                self.assertIn('hermes -z', result['executor_command'])
                self.assertIn('hipótesis', ' '.join(result['warnings']))
            result = self.select('intermediate', None, '--prefer', 'cipher')
            self.assertTrue(any('disponibilidad' in w for w in result['warnings']))
            code, out, err = self.run_cli('select', '--class', 'intermediate', '--prefer', 'cipher',
                                         '--availability', 'cipher=down', '--usage', '-')
        self.assertEqual(2, code)
        self.assertIn('BLOQUEADO: Cipher no responde; no se sustituye por otro agente', err)
        self.assertNotIn('Ejecutor:', out)

    def test_round2_proxmox_candidate_and_homelab_scope(self):
        for flags in [('--host', 'proxmox'), ('--homelab',)]:
            result = self.select('intermediate', None, *flags)
            self.assertIsNone(result['executor'])
            self.assertIn('Cipher', result['reason'])
            self.assertTrue(any(r['channel'] == 'cipher:gpt-6.1-sol' and 'candidate' in r['reason']
                                for r in result['rejected']))
        result = self.select('intermediate', None, '--host', 'proxmox', '--prefer', 'cipher',
                             '--availability', 'cipher=up')
        self.assertEqual('cipher', result['executor']['agent'])
        result = self.select('review', None, '--host', 'mac', '--executor', 'cipher')
        self.assertNotEqual('cipher', result['reviewer']['agent'])
        with patch.object(bridge.subprocess, 'run', side_effect=AssertionError('NO NODE PROBE')):
            code, out, err = self.run_cli('select', '--class', 'intermediate', '--host', 'proxmox', '--json')
        self.assertEqual(0, code, err)
        self.assertIsNone(json.loads(out)['executor'])

    def test_round2_sonnet_ties_external_on_history(self):
        raw = json.dumps(dict(codex=dict(windows=[dict(window='7 días', used_pct=50)]),
                              claude=dict(windows=[dict(window='7 días', used_pct=37)])))
        log = Path(self.temp.name) / 'history.md'
        for winner, winner_model, loser, loser_model in (
                ('claude', 'claude-sonnet-5-5', 'codex', 'gpt-6.2-sol'),
                ('codex', 'gpt-6.2-sol', 'claude', 'claude-sonnet-5-5')):
            log.write_text(f'{winner} · {winner_model} · 1 min · aceptado · verified\n'
                           f'{loser} · {loser_model} · 1 min · descartado · failed\n')
            with patch.dict(os.environ, BRIDGE_MODELS_LOG=str(log)):
                self.assertEqual(winner, self.select('intermediate', raw)['executor']['agent'])

    def test_round3_bare_channel_uses_cheap_default_without_changing_cli(self):
        for task in ('intermediate', 'review'):
            result = self.select(task, None, '--prefer', 'agy')
            self.assertEqual('gemini-4-hydrogen-medium', result['executor']['model'])
        # complex con solo el canal: primario serious del escalón (no el daily default Hydrogen)
        complex_agy = self.select('complex', None, '--prefer', 'agy')
        self.assertIn(complex_agy['executor']['model'], ('gemini-4-neon-high', 'gemini-4-argon-high'))
        result = self.select('review', None, '--executor', 'agy')
        self.assertEqual('gemini-4-hydrogen-medium', result['executor']['model'])
        for cli, model in [('zcode', 'GLM-5.3'), ('claude-zai', 'glm-5.3[1m]')]:
            result = self.select('intermediate', None, '--prefer', cli)
            self.assertEqual((cli, model), (result['executor']['cli'], result['executor']['model']))
        result = self.select('intermediate', None, '--prefer', 'agy:gemini-3.8-flash-medium')
        self.assertEqual('fallback', result['executor']['role'])

    def test_round3_history_and_cost_win_within_quota_bands(self):
        log = Path(self.temp.name) / 'history.md'
        log.write_text(('agy · gemini-4-argon-medium · 1 min · descartado · failed\n' * 5)
                       + ('codex · gpt-6.1-sol · 1 min · aceptado · checked\n' * 10))
        for codex_used, agy_used in [(1, 0), (46, 0), (0, 49)]:
            raw = json.dumps(dict(codex=dict(windows=[dict(window='7 días', used_pct=codex_used)]),
                                  agy=dict(windows=[dict(window='Gemini 4 Argon · 7 días', used_pct=agy_used)])))
            with patch.dict(os.environ, BRIDGE_MODELS_LOG=str(log)):
                self.assertEqual('codex', self.select('intermediate', raw)['executor']['agent'])

    def test_round3_explicit_low_composer_and_existing_self(self):
        for preference, expected in [('agy:gemini-4-argon-low', 'gemini-4-argon-low'),
                                     ('cursor:composer-2.5', 'composer-2.5')]:
            result = self.select('intermediate', USAGE_TABLE.replace('97%', '20%'), '--prefer', preference)
            self.assertEqual(expected, result['executor']['model'])
        result = self.select('review', None, '--executor', 'self')
        self.assertEqual('self', result['executor']['agent'])
        self.assertNotEqual('claude', result['reviewer']['agent'])

    def test_round3_fold_templates_are_headless_and_keep_model_and_cwd(self):
        for preference, expected in [('codex', 'codex exec'), ('agy', '--print'),
                                     ('cursor', 'cursor-agent -p')]:
            result = self.select('intermediate', USAGE_TABLE.replace('96%', '20%').replace('97%', '20%'), '--host', 'fold', '--prefer', preference)
            command = result['executor_command']
            self.assertIn('ssh -o RemoteCommand=none', command)
            self.assertIn('~/projects/REPO-WORKTREE', command)
            self.assertIn(expected, command)
            self.assertNotIn('ssh -t', command)
            self.assertNotIn('&& ai ', command)
            self.assertNotIn('--ephemeral', command)

    def test_omarchy_host_accepted_and_command_is_posix_over_ssh_alias(self):
        result = self.select('intermediate', USAGE_TABLE.replace('96%', '20%'), '--host', 'omarchy')
        for key in ('executor', 'reviewer'):
            command = result[key + '_command']
            self.assertIn('ssh -o RemoteCommand=none', command)
            self.assertIn(' omarchy ', command)
            self.assertNotIn('xbox-ally', command)
            self.assertNotIn('powershell', command)
            self.assertNotIn('ai run ', command)
            self.assertIn('~/projects/REPO-WORKTREE', command)
            self.assertNotIn('--ephemeral', command)
        local = dict(BRIDGE_MODELS_LOCAL_HOST='omarchy')
        with patch.dict(os.environ, local, clear=False):
            command = bridge.candidate_command(
                dict(agent='codex', cli='codex', model='gpt-6.1-sol-medium', role='default'), 'omarchy')
        self.assertNotIn('ssh', command)
        self.assertNotIn('powershell', command)

    def test_omarchy_remote_quota_probe_uses_omarchy_alias(self):
        self.seed()
        with patch.object(bridge.subprocess, 'run', side_effect=OSError('offline')) as run:
            code, out, err = self.run_cli('select', '--class', 'review', '--host', 'omarchy', '--json')
        self.assertEqual(0, code, err)
        self.assertEqual([bridge.ssh_bin(), '-o', 'RemoteCommand=none', '-o', 'ConnectTimeout=8',
                          'omarchy'], run.call_args.args[0][:-1])
        self.assertIn('exec bash "$tool" --json', run.call_args.args[0][-1])

    def test_omarchy_detection_from_os_release_keeps_other_hosts(self):
        base = dict(PREFIX='', TERMUX_VERSION='', BRIDGE_MODELS_LOCAL_HOST='')
        with patch.object(bridge.platform, 'system', return_value='Linux'), \
             patch.dict(os.environ, base, clear=False):
            with patch.object(bridge, 'os_release_id', return_value='omarchy'):
                self.assertEqual('omarchy', bridge.detect_local_host())
                self.assertEqual('omarchy', bridge.default_select_host())
            with patch.object(bridge, 'os_release_id', return_value='arch'):
                self.assertIsNone(bridge.detect_local_host())
            termux = dict(base, TERMUX_VERSION='0.118.0')
            with patch.dict(os.environ, termux, clear=False), \
                 patch.object(bridge, 'os_release_id', return_value='omarchy'):
                self.assertEqual('fold', bridge.detect_local_host())
        with patch.object(bridge.platform, 'system', return_value='Darwin'), \
             patch.dict(os.environ, base, clear=False), \
             patch.object(bridge, 'os_release_id', return_value='omarchy'):
            self.assertEqual('mac', bridge.detect_local_host())
        with patch.dict(os.environ, dict(BRIDGE_MODELS_LOCAL_HOST='omarchy'), clear=False):
            self.assertEqual('omarchy', bridge.detect_local_host())

    def test_os_release_id_parses_quotes_and_missing_file(self):
        with patch.object(bridge.Path, 'read_text', return_value='NAME="Omarchy"\nID=omarchy\n'):
            self.assertEqual('omarchy', bridge.os_release_id())
        with patch.object(bridge.Path, 'read_text', return_value='ID="Arch"\n'):
            self.assertEqual('arch', bridge.os_release_id())
        with patch.object(bridge.Path, 'read_text', side_effect=FileNotFoundError()):
            self.assertEqual('', bridge.os_release_id())
        with patch.object(bridge.Path, 'read_text',
                          side_effect=UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte')):
            self.assertEqual('', bridge.os_release_id())

    def test_omarchy_cipher_blocked_and_claude_not_restricted(self):
        cipher = dict(agent='cipher', cli='cipher')
        self.assertEqual('host: Cipher corre en homelab, no en omarchy', bridge.host_block(cipher, 'omarchy'))
        self.assertIsNone(bridge.host_block(dict(agent='claude', cli='claude'), 'omarchy'))
        self.assertIsNotNone(bridge.host_block(dict(agent='claude', cli='claude'), 'ally'))

    def test_round3_quota_band_tie_does_not_ping_pong(self):
        for first, second in [(1, 2), (2, 1)]:
            a = dict(agent='a', cli='a', model='m', used_pct=first, cost=10, input_cost=2)
            b = dict(agent='b', cli='b', model='m', used_pct=second, cost=10, input_cost=2)
            self.assertEqual('a', min([a, b], key=lambda c: bridge.selection_rank(c, {}))['agent'])

    def test_round4_agy_groups_are_independent(self):
        candidates = bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(json.dumps(fixture('agy-usage.json'))))
        for model, expected in [('gemini-4-argon-medium', 100), ('gemini-3.8-flash-medium', 2),
                                ('claude-sonnet-5-5-medium', 0)]:
            c = next(c for c in candidates if c['cli'] == 'agy' and c['model'] == model)
            self.assertEqual(expected, c['used_pct'])
        windows = fixture('agy-usage.json')['agy']['windows']
        table = '\n'.join(f"{('agy' if i == 0 else '')} | {w['group']} · {w['window']} | {w['used_pct']}% | {w['resets_at']}"
                          for i, w in enumerate(windows))
        text_candidates = bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(table))
        self.assertEqual([(c['model'], c['used_pct'], c['quota_status']) for c in candidates],
                         [(c['model'], c['used_pct'], c['quota_status']) for c in text_candidates])

    def test_round4_explicit_exhausted_group_is_blocked_without_substitution(self):
        self.seed()
        code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage',
            str(FIXTURES / 'agy-usage.json'), '--prefer', 'agy:gemini-4-argon-high')
        self.assertEqual(2, code)
        self.assertIn('agotado hasta 2026-11-07', err)
        self.assertNotIn('Ejecutor:', out)
        self.assertNotIn('gemini-3.8-flash', out)
        result = self.select('review', json.dumps(fixture('agy-usage.json')), '--executor', 'agy:gemini-4-argon-medium')
        self.assertEqual('agy', result['executor']['agent'])
        self.assertIsNone(result['reviewer'])
        self.assertTrue(any('ejecutor previo (no relanzar)' in w for w in result['warnings']))

    def test_channel_only_preference_uses_the_ready_fallback_but_a_named_model_is_never_replaced(self):
        raw = json.dumps(fixture('agy-usage.json'))  # Argon exhausted, Gemini Models available
        result = self.select('intermediate', raw, '--prefer', 'agy')
        self.assertEqual('gemini-4-hydrogen-medium', result['executor']['model'])
        self.assertEqual('cheap-default', result['executor']['role'])  # Hydrogen is the agy default, not a fallback
        complex_pref = self.select('complex', raw, '--prefer', 'agy')
        self.assertIn(complex_pref['executor']['model'], ('gemini-4-neon-high', 'gemini-4-argon-high'))
        self.assertFalse(any('fuera del escalón complex' in w for w in complex_pref['warnings']))
        # the default itself blocked by a model record: the ready Flash fallback of the same tier stands in, reported as fallback
        self.run_cli('block', 'agy:gemini-4-hydrogen-medium', '--until', '2026-11-06T12:00:00Z', '--reason', 'quota reached')
        result = self.select('intermediate', raw, '--prefer', 'agy')
        self.assertEqual('gemini-4-neon-medium', result['executor']['model'])  # otro cheap-default antes del Flash
        self.assertTrue(any('primario agy:gemini-4-hydrogen-medium no utilizable; se usa agy:gemini-4-neon-medium' in w
                            for w in result['warnings']), result['warnings'])
        self.run_cli('block', 'agy:gemini-4-neon-medium', '--until', '2026-11-06T12:00:00Z', '--reason', 'quota reached')
        result = self.select('intermediate', raw, '--prefer', 'agy')
        self.assertEqual('gemini-3.8-flash-medium', result['executor']['model'])
        self.assertTrue(any('fallback' in w for w in result['warnings']), result['warnings'])
        self.run_cli('unblock', 'agy:gemini-4-neon-medium')
        self.run_cli('unblock', 'agy:gemini-4-hydrogen-medium')
        # a named model that is blocked still fails with its reason
        code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage',
            str(FIXTURES / 'agy-usage.json'), '--prefer', 'agy:gemini-4-argon-medium')
        self.assertEqual(2, code)
        self.assertIn('no se sustituye', err)
        self.assertNotIn('Ejecutor:', out)
        # the channel alone, with its fallback group exhausted too, is blocked as well
        code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage',
            str(FIXTURES / 'agy-usage-gemini-exhausted.json'), '--prefer', 'agy')
        self.assertEqual(2, code)
        self.assertNotIn('Ejecutor:', out)

    def test_round4_bare_channel_preference_picks_requested_tier_primary(self):
        self.priced_hydrogen()
        raw = self.serious_usage()
        # complex + solo canal agy: primario serious, sin aviso fuera de escalón
        result = self.select('complex', raw, '--prefer', 'agy')
        self.assertIn(result['executor']['model'], ('gemini-4-neon-high', 'gemini-4-argon-high'))
        self.assertEqual('complex', result['executor']['tier'])
        self.assertFalse(any('fuera del escalón complex' in w for w in result['warnings']))
        # intermediate: el default Hydrogen del canal sigue igual que hoy
        self.assertEqual('gemini-4-hydrogen-medium',
                         self.select('intermediate', raw, '--prefer', 'agy')['executor']['model'])
        # :modelo explícito en otro escalón: no se sustituye y sí avisa
        named = self.select('complex', raw, '--prefer', 'agy:gemini-4-hydrogen-medium')
        self.assertEqual('gemini-4-hydrogen-medium', named['executor']['model'])
        self.assertTrue(any('fuera del escalón complex' in w for w in named['warnings']))
        # todos los primarios complex de agy agotados: vuelve al default daily con aviso (comportamiento viejo)
        raw_agy = json.dumps(fixture('agy-usage.json'))
        for model in ('gemini-4-argon-high', 'gemini-4-neon-high'):
            self.run_cli('block', f'agy:{model}', '--until', '2026-11-06T12:00:00Z', '--reason', 'quota reached')
        exhausted = self.select('complex', raw_agy, '--prefer', 'agy')
        self.assertEqual('gemini-4-hydrogen-medium', exhausted['executor']['model'])
        self.assertTrue(any('fuera del escalón complex' in w for w in exhausted['warnings']))
        self.run_cli('unblock', 'agy:gemini-4-argon-high')
        self.run_cli('unblock', 'agy:gemini-4-neon-high')
        # --executor no se sustituye por un primario del escalón
        self.assertEqual('gemini-4-hydrogen-medium',
                         self.select('review', raw, '--executor', 'agy')['executor']['model'])
        # Fable protegido: --prefer claude en complex no lo auto-elige
        claude_pref = self.select('complex', raw, '--prefer', 'claude')
        self.assertNotEqual('claude-fable-5-1', claude_pref['executor']['model'])
        # por canal en fixtures (serious_usage medido): el escalón pedido cuando hay primario usable
        for cli, model in (('codex', 'gpt-6.2-astra'), ('claude', 'claude-opus-5-5')):
            pick = self.select('complex', raw, '--prefer', cli)
            self.assertEqual(model, pick['executor']['model'])
            self.assertFalse(any('fuera del escalón complex' in w for w in pick['warnings']),
                             cli)
        cursor_pick = self.select('complex', raw, '--prefer', 'cursor')
        self.assertEqual('composer-2.5', cursor_pick['executor']['model'])  # sin primario complex usable: default daily
        self.assertTrue(any('fuera del escalón complex' in w for w in cursor_pick['warnings']))
        grok_pick = self.select('complex', raw, '--prefer', 'grok')
        self.assertEqual('grok-4.7-medium', grok_pick['executor']['model'])  # cuota grok no medida: no sube a -high
        self.assertTrue(any('fuera del escalón complex' in w for w in grok_pick['warnings']))

    def test_round4_fallback_review_uses_its_own_live_group(self):
        raw = fixture('agy-usage.json')
        raw['codex'] = dict(windows=[dict(window='7 días', used_pct=46)])
        self.add_hydrogen_row()
        result = self.select('intermediate', json.dumps(raw))
        self.assertEqual('gemini-4-hydrogen-medium', result['executor']['model'])
        result = self.select('review', json.dumps(raw), '--executor', 'codex')
        self.assertEqual('gemini-4-hydrogen-medium', result['reviewer']['model'])
        self.assertEqual('Gemini Models', result['reviewer']['quota_group'])

    def test_hydrogen_without_a_price_row_still_beats_flash_but_not_a_cheaper_measured_channel(self):
        # The benchmark cache may not carry Hydrogen yet: its cost is unknown (never treated as free).
        raw = fixture('agy-usage.json')
        result = self.select('intermediate', json.dumps(raw))
        self.assertEqual('gemini-4-hydrogen-medium', result['executor']['model'])  # Flash is not ready while a primary is usable
        raw['codex'] = dict(windows=[dict(window='7 días', used_pct=46)])
        result = self.select('intermediate', json.dumps(raw))
        self.assertEqual('codex', result['executor']['cli'])  # same quota band, known cost wins over unknown cost

    def test_round4_missing_argon_group_never_inherits_generic_gemini_quota(self):
        raw = fixture('agy-usage.json')
        raw['agy']['windows'] = [r for r in raw['agy']['windows'] if r['group'] != 'Gemini 4 Argon']
        candidates = bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(json.dumps(raw)))
        argon = next(c for c in candidates if c['model'] == 'gemini-4-argon-medium')
        self.assertIsNone(argon['used_pct'])

    def test_round4_reset_expiry_requires_new_measurement_and_restrictive_window_wins(self):
        raw = fixture('agy-usage.json')
        raw['agy']['windows'].append(dict(group='Gemini 4 Argon', window='Gemini 4 Argon · 5 horas',
                                         used_pct=90, resets_at='2026-11-08T15:00:00-04:00'))
        with patch.object(bridge, 'quota_now', create=True, return_value=bridge.stamp('2026-11-05T04:00:00Z')):
            c = next(c for c in bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(json.dumps(raw)))
                     if c['model'] == 'gemini-4-argon-medium')
        self.assertEqual(100, c['used_pct'])
        self.assertEqual(bridge.stamp('2026-11-08T19:00:00Z'), bridge.stamp(c['quota_resets_at']))
        with patch.object(bridge, 'quota_now', return_value=bridge.stamp('2026-11-08T14:00:00Z')):
            c = next(c for c in bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(json.dumps(raw)))
                     if c['model'] == 'gemini-4-argon-medium')
        self.assertEqual('exhausted', c['quota_status'])
        self.assertEqual(90, c['used_pct'])
        self.assertEqual(bridge.stamp('2026-11-08T19:00:00Z'), bridge.stamp(c['quota_resets_at']))
        with patch.object(bridge, 'quota_now', create=True, return_value=bridge.stamp('2026-11-09T04:00:00Z')):
            c = next(c for c in bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(json.dumps(raw)))
                     if c['model'] == 'gemini-4-argon-medium')
        self.assertIsNone(c['used_pct'])
        self.assertEqual('unknown', c['quota_status'])
        self.assertTrue(c['quota_stale'])
        raw['agy']['windows'] = [dict(group='Gemini 4 Argon', window='Gemini 4 Argon · 7 días',
                                     used_pct=5, resets_at='2026-11-15T15:00:00-04:00')]
        with patch.object(bridge, 'quota_now', return_value=bridge.stamp('2026-11-09T04:00:00Z')):
            c = next(c for c in bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(json.dumps(raw)))
                     if c['model'] == 'gemini-4-argon-medium')
        self.assertEqual((5, 'available'), (c['used_pct'], c['quota_status']))

    def test_round5_codex_limit_id_does_not_inherit_other_limit_quota(self):
        raw = fixture('codex-usage.json')
        raw['codex']['windows'].append(dict(bucket='other',window='7 días',used_pct=100,state='exhausted'))
        result = self.select('intermediate', json.dumps(raw))
        self.assertEqual(('codex', 52, 'available'), tuple(result['executor'][k] for k in ('agent','used_pct','quota_status')))
        self.assertIsNone(result['reviewer'])
        # A null secondary is reported unknown, not made into a fictitious 5-hour allocation.
        self.assertEqual('unknown', raw['codex']['windows'][1]['state'])
        raw['codex']['windows'] = [r for r in raw['codex']['windows'] if r['bucket'] != 'codex']
        self.assertIsNone(self.select('intermediate', json.dumps(raw))['executor'])

    def test_round5_cursor_model_buckets_and_cost_boundary(self):
        usage = bridge.parse_usage(json.dumps(fixture('cursor-usage.json')))
        candidates = bridge.selection_candidates(self.data, self.channels, usage)
        for model, expected in [('grok-4.7-medium-fast',96),('composer-2.5',97),('claude-opus-5-5-*',64)]:
            c=next(c for c in candidates if c['cli']=='cursor' and c['model']==model)
            self.assertEqual(expected,c['used_pct'])
        self.assertIsNone(self.select('intermediate', json.dumps(fixture('cursor-usage.json')))['executor'])
        for preference in ('cursor', 'cursor:composer-2.5'):
            with patch.object(bridge, 'usage_snapshot', return_value=usage):
                code,out,err=self.run_cli('select','--class','intermediate','--prefer',preference)
            self.assertEqual(2,code)
            self.assertIn('agotado hasta',err)
            self.assertNotIn('Ejecutor:',out)
        # Free API capacity never permits forbidden Cursor Claude/GPT/Gemini models.
        with patch.object(bridge,'usage_snapshot',return_value=usage):
            self.assertEqual(1,self.run_cli('select','--class','intermediate','--prefer','cursor:claude-opus-5-5-*')[0])

    def known_usage(self, pct=10):
        """Every channel the map knows reports a low, measured bucket, except Grok Build (agent-usage has no grok key)."""
        def rows(*buckets):
            return dict(windows=[dict(bucket=b, window='w', used_pct=pct, remaining_pct=100 - pct,
                                      resets_at=None, state='available', reason='') for b in buckets])
        return json.dumps(dict(
            codex=rows('codex'), cursor=rows('Included', 'Auto', 'API'),
            claude=rows('seven_day', 'five_hour', 'seven_day_sonnet', 'seven_day_opus'),
            agy=rows('Gemini 4 Argon', 'Gemini Models', 'Claude and GPT models')))

    def test_cursor_default_is_composer_and_grok_in_cursor_is_only_a_fallback(self):
        usage = self.known_usage()
        for task in ('intermediate', 'complex', 'audit', 'review'):
            with self.subTest(task=task):
                result = self.select(task, usage)
                for key in ('executor', 'reviewer'):
                    self.assertFalse(result[key]['model'].startswith('grok'), result[key])
                grok = [r for r in result['rejected'] if r['channel'].startswith('cursor:grok')]
                self.assertEqual(2, len(grok))
                self.assertTrue(all('fallback' in r['reason'] for r in grok), grok)
        for task in ('intermediate', 'complex'):
            with self.subTest(prefer_cursor=task):
                result = self.select(task, usage, '--prefer', 'cursor')
                self.assertEqual(('cursor', 'composer-2.5'), (result['executor']['cli'], result['executor']['model']))

    def test_explicit_cursor_grok_fallback_still_selectable_with_warning(self):
        result = self.select('intermediate', self.known_usage(), '--prefer', 'cursor:grok-4.7-medium-fast')
        self.assertEqual(('cursor', 'grok-4.7-medium-fast'), (result['executor']['cli'], result['executor']['model']))
        self.assertIn('--model grok-4.7-medium-fast', result['executor_command'])
        self.assertTrue(any(w.startswith('preferencia explícita: capacidad: fallback') for w in result['warnings']))

    def test_grok_build_channel_needs_explicit_preference_while_quota_unknown(self):
        usage = self.known_usage()
        result = self.select('intermediate', usage)
        self.assertNotEqual('grok', result['executor']['cli'])
        self.assertNotEqual('grok', result['reviewer']['cli'])
        grok = next(r for r in result['rejected'] if r['channel'] == 'grok:grok-4.7-medium')
        self.assertIn('cuota desconocida ≠ libre', grok['reason'])
        candidate = next(c for c in bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(usage))
                         if c['cli'] == 'grok' and c['model'] == 'grok-4.7-medium')
        self.assertEqual(('unknown', None), (candidate['quota_status'], candidate['used_pct']))
        for preference in ('grok', 'grok:grok-4.7-medium'):
            with self.subTest(preference=preference):
                result = self.select('intermediate', usage, '--prefer', preference)
                self.assertEqual(('grok', 'grok-4.7-medium'), (result['executor']['cli'], result['executor']['model']))
                self.assertIn('preferencia explícita: cuota desconocida ≠ libre', result['warnings'])

    def test_grok_build_command_template_and_effort_tiers(self):
        usage = self.known_usage()
        for model, effort, tier in [('grok-4.7-low', 'low', 'intermediate'), ('grok-4.7-medium', 'medium', 'intermediate'),
                                    ('grok-4.7-high', 'high', 'complex')]:
            with self.subTest(model=model):
                result = self.select(tier, usage, '--prefer', 'grok:' + model)
                self.assertEqual(tier, result['executor']['tier'])
                self.assertIn('grok-headless --model grok-4.7 --effort ' + effort + ' --prompt-file', result['executor_command'])
                self.assertNotIn('cursor-agent', result['executor_command'])

    def test_grok_build_channel_is_blocked_outside_the_mac(self):
        usage = self.known_usage()
        for host, text in [('fold', 'canal no documentado en fold'), ('ally', 'canal no documentado en ally'),
                           ('omarchy', 'canal no documentado en omarchy'),
                           ('proxmox', 'canal no documentado en el nodo homelab')]:
            with self.subTest(host=host):
                result = self.select('intermediate', usage, '--host', host)
                grok = next(r for r in result['rejected'] if r['channel'] == 'grok:grok-4.7-medium')
                self.assertIn(text, grok['reason'])
                self.seed()
                with patch.object(bridge, 'usage_snapshot', return_value=bridge.parse_usage(usage)):
                    self.assertEqual(1, self.run_cli('select', '--class', 'intermediate', '--host', host,
                                                     '--prefer', 'grok')[0])

    def test_grok_build_command_derives_model_and_effort_from_the_id(self):
        base = dict(agent='grok', cli='grok', subagent=False)
        for model, expected in [('grok-4.8-medium', '--model grok-4.8 --effort medium'),
                                ('grok-4.7-high', '--model grok-4.7 --effort high'),
                                ('x$(id)-low', "--model 'x$(id)' --effort low"),
                                ('grok-4.7-hi gh', "--model grok-4.7 --effort 'hi gh'")]:
            command = bridge.candidate_command(dict(base, model=model), 'mac')
            self.assertIn('grok-headless ' + expected + ' --prompt-file', command)

    def test_cursor_fallback_is_never_ready_even_with_composer_exhausted(self):
        """Guards the agy-only readiness condition: a Cursor fallback must not become automatic."""
        usage = json.loads(self.known_usage())
        auto = next(r for r in usage['cursor']['windows'] if r['bucket'] == 'Auto')
        auto.update(used_pct=90, remaining_pct=10, state='exhausted', resets_at='2026-11-19T00:00:00-04:00')
        raw = json.dumps(usage)
        for task in ('intermediate', 'complex', 'audit', 'review'):
            with self.subTest(task=task):
                result = self.select(task, raw)
                for key in ('executor', 'reviewer'):
                    picked = result[key]
                    self.assertFalse(picked and picked['cli'] == 'cursor', picked)
                reasons = {r['channel']: r['reason'] for r in result['rejected']}
                self.assertIn('requiere preferencia explícita', reasons['cursor:grok-4.7-medium-fast'])
        self.seed()
        with patch.object(bridge, 'usage_snapshot', return_value=bridge.parse_usage(raw)):
            code, out, err = self.run_cli('select', '--class', 'intermediate', '--prefer', 'cursor')
        self.assertEqual(2, code)
        self.assertIn('BLOQUEADO: cursor:composer-2.5', err)
        self.assertNotIn('Ejecutor:', out)

    def priced_hydrogen(self, output=7.5, input_=1.5):
        """Hydrogen row with the real list price (synthetic fixture copy of Flash, repriced)."""
        self.add_hydrogen_row()
        row = next(m for m in self.payload['dataset']['models'] if m['id'] == 'google/gemini-4-hydrogen')
        row['pricing'] = dict(row['pricing'], inputPerM=input_, outputPerM=output)

    def test_nominal_price_is_used_only_when_the_dataset_has_no_price(self):
        usage = bridge.parse_usage(self.known_usage())
        composer = lambda: next(c for c in bridge.selection_candidates(self.data, self.channels, usage)
                                if c['model'] == 'composer-2.5')
        self.assertEqual(('cursor', 5, 1), (composer()['cli'], composer()['cost'], composer()['input_cost']))
        self.assertEqual({'inputPerM': 1, 'outputPerM': 5}, self.channels['cursor/composer-2.5'][0]['nominal_price'])
        # a real dataset price always wins over the nominal one
        self.data['models'].append(dict(id='cursor/composer-2.5', slug='composer-2.5', name='Cursor: Composer 2.5', metrics={},
                                        pricing=dict(inputPerM=3.0, outputPerM=12.0)))
        self.assertEqual((12.0, 3.0), (composer()['cost'], composer()['input_cost']))
        # an entry without nominal price and without dataset price stays unknown, never free
        unpriced = next(c for c in bridge.selection_candidates(self.data, copy.deepcopy(self.channels), usage)
                    if c['model'] == 'gemini-4-hydrogen-medium')
        self.assertIsNone(unpriced['cost'])

    def test_composer_wins_default_selection_with_known_low_quota_and_agy_default_is_hydrogen(self):
        self.priced_hydrogen()
        usage = self.known_usage()
        for task in ('intermediate', 'review'):
            with self.subTest(task=task):
                result = self.select(task, usage)
                self.assertEqual(('cursor', 'composer-2.5'), (result['executor']['cli'], result['executor']['model']))
                self.assertEqual(5, result['executor']['cost'])
                self.assertNotEqual('cursor', result['reviewer']['cli'])
                self.assertEqual('gemini-4-hydrogen-medium', result['reviewer']['model'])
        self.assertEqual('gemini-4-hydrogen-medium', self.select('intermediate', usage, '--prefer', 'agy')['executor']['model'])
        argon = self.select('intermediate', usage, '--prefer', 'agy:gemini-4-argon-medium')
        self.assertEqual('gemini-4-argon-medium', argon['executor']['model'])
        self.assertEqual('cheap-default', argon['executor']['role'])
        self.assertTrue(any(w.startswith('preferencia explícita: capacidad: fuera del escalón intermediate') for w in argon['warnings']))
        # serious tier: Hydrogen is a daily model and never competes; Opus wins on capability at equal quota band (Fable is protected)
        self.assertEqual('claude-opus-5-5', self.select('complex', usage)['executor']['model'])

    def test_argon_scarce_owner_situation_hydrogen_stays_default(self):
        self.priced_hydrogen()
        raw = json.loads(self.known_usage())
        for row in raw['agy']['windows']:
            row.update(used_pct=60 if row['bucket'] == 'Gemini 4 Argon' else 5)
            row['remaining_pct'] = 100 - row['used_pct']
        for task, model in [('intermediate', 'cursor:composer-2.5'), ('complex', 'claude:claude-opus-5-5')]:
            with self.subTest(task=task):
                result = self.select(task, json.dumps(raw))
                self.assertEqual(model, result['executor']['cli'] + ':' + result['executor']['model'])
        self.assertEqual('gemini-4-hydrogen-medium', self.select('intermediate', json.dumps(raw), '--prefer', 'agy')['executor']['model'])

    def test_malformed_nominal_price_is_ignored_never_crashes_never_used(self):
        usage = bridge.parse_usage(self.known_usage())
        bad = ['5', 5, [5], {}, None, {'inputPerM': -1, 'outputPerM': -5}, {'inputPerM': float('nan'), 'outputPerM': float('nan')},
               {'inputPerM': float('inf'), 'outputPerM': float('inf')}, {'inputPerM': True, 'outputPerM': True},
               {'inputPerM': '1', 'outputPerM': '5'}, {'inputPerM': [1], 'outputPerM': {'a': 1}}]
        for value in bad:
            with self.subTest(value=repr(value)):
                channels = copy.deepcopy(self.channels)
                channels['cursor/composer-2.5'][0]['nominal_price'] = value
                composer = next(c for c in bridge.selection_candidates(self.data, channels, usage) if c['model'] == 'composer-2.5')
                self.assertEqual((None, None, None), (composer['cost'], composer['input_cost'], composer['cost_source']))
                path = Path(self.temp.name) / 'channels.json'
                path.write_text(json.dumps(dict(version=1, models=channels)))  # NaN/inf serialise as JSON extensions Python reads back
                with patch.dict(os.environ, BRIDGE_MODELS_CHANNELS=str(path)):
                    self.select('intermediate', self.known_usage(), '--prefer', 'cursor')
        # one side valid, the other not: only the valid side is used
        channels = copy.deepcopy(self.channels)
        channels['cursor/composer-2.5'][0]['nominal_price'] = {'inputPerM': 1, 'outputPerM': -5}
        composer = next(c for c in bridge.selection_candidates(self.data, channels, usage) if c['model'] == 'composer-2.5')
        self.assertEqual((None, 1), (composer['cost'], composer['input_cost']))
        valid = next(c for c in bridge.selection_candidates(self.data, self.channels, usage) if c['model'] == 'composer-2.5')
        self.assertEqual((5, 1, 'nominal'), (valid['cost'], valid['input_cost'], valid['cost_source']))

    def test_cost_source_label_in_json_and_human_warning(self):
        self.priced_hydrogen()
        usage = self.known_usage()
        result = self.select('intermediate', usage)
        self.assertEqual(('cursor:composer-2.5', 'nominal'),
                         (result['executor']['cli'] + ':' + result['executor']['model'], result['executor']['cost_source']))
        self.assertEqual('dataset', result['reviewer']['cost_source'])
        self.assertIn('precio nominal (no medido): cursor:composer-2.5', result['warnings'])
        dataset_only = self.select('intermediate', usage, '--prefer', 'agy')
        self.assertEqual('dataset', dataset_only['executor']['cost_source'])
        self.assertFalse(any(w.startswith('precio nominal') and 'agy:' in w for w in dataset_only['warnings']))  # the reviewer may be composer
        # human output carries the same warning
        self.seed()
        with patch.object(bridge, 'usage_snapshot', return_value=bridge.parse_usage(usage)):
            code, out, err = self.run_cli('select', '--class', 'intermediate')
        self.assertEqual(0, code, err)
        self.assertIn('Aviso: precio nominal (no medido): cursor:composer-2.5', out)

    def test_existing_executor_is_never_replaced_by_a_ready_fallback(self):
        raw = self.agy_usage()
        with self.subTest('flash_listo_primarios_bloqueados'):
            self.run_cli('block', 'agy:gemini-4-hydrogen-medium', '--until', '2026-11-06T12:00:00Z', '--reason', 'quota reached')
            self.run_cli('block', 'agy:gemini-4-neon-medium', '--until', '2026-11-06T12:00:00Z', '--reason', 'quota reached')
            result = self.select('review', raw, '--executor', 'agy:gemini-4-hydrogen-medium')
            self.assertEqual('gemini-4-hydrogen-medium', result['executor']['model'])
            self.assertTrue(any('ejecutor previo (no relanzar)' in w for w in result['warnings']), result['warnings'])
            self.run_cli('unblock', 'agy:gemini-4-hydrogen-medium')
            self.run_cli('unblock', 'agy:gemini-4-neon-medium')
        with self.subTest('alterno_primario_disponible'):
            self.run_cli('block', 'agy:gemini-4-hydrogen-medium', '--until', '2026-11-06T12:00:00Z', '--reason', 'quota reached')
            result = self.select('review', raw, '--executor', 'agy:gemini-4-hydrogen-medium')
            self.assertEqual('gemini-4-hydrogen-medium', result['executor']['model'])
            self.assertEqual('gemini-4-neon-medium', self.select('intermediate', raw, '--prefer', 'agy')['executor']['model'])
            self.run_cli('unblock', 'agy:gemini-4-hydrogen-medium')

    def test_preferred_fallbacks_keeps_lowest_priority_per_channel_and_tier(self):
        def fb(model, priority, cost, tier='intermediate', cli='agy', role='fallback'):
            return dict(cli=cli, model=model, tier=tier, role=role, cost=cost, fallback_priority=priority)
        a, b = fb('a', 1, 20), fb('b', 2, 1)
        self.assertEqual([a], bridge.preferred_fallbacks([b, a]))  # priority beats cost
        self.assertEqual([a], bridge.preferred_fallbacks([a, b]))
        none_, flag = fb('n', None, 0), fb('t', True, 0)
        self.assertEqual([b], bridge.preferred_fallbacks([none_, b, flag]))  # absent and boolean priorities are the lowest
        missing = dict(a)
        del missing['fallback_priority']
        self.assertEqual([b], bridge.preferred_fallbacks([missing, b]))
        self.assertEqual([none_, flag], bridge.preferred_fallbacks([none_, flag]))  # equal (lowest) priorities all stay
        high = fb('h', 3, 5, tier='complex')
        self.assertEqual([a, high], bridge.preferred_fallbacks([a, b, high]))  # tiers are judged independently
        other = fb('c', 5, 5, cli='cursor')
        self.assertEqual([a, other], bridge.preferred_fallbacks([a, b, other]))  # so are channels
        primary = fb('p', 9, 1, role='cheap-default')
        self.assertEqual([primary, a], bridge.preferred_fallbacks([primary, a, b]))  # non-fallbacks pass through

    SERIOUS = {'claude:claude-fable-5-1', 'codex:gpt-6.2-astra', 'claude:claude-opus-5-5',
               'agy:gemini-4-argon-high', 'agy:gemini-4-neon-high'}
    SERIOUS_IDS = dict(fable='anthropic/claude-fable-5.1', astra='openai/gpt-6.2-astra',
                       opus='anthropic/claude-opus-5.5', argon='google/gemini-4-argon', neon='google/gemini-4-neon')

    def serious_usage(self, claude=10, codex=10, argon=10, gemini=10, cursor=10):
        """Measured usage per bucket; None leaves a channel out (unmeasured, so unknown, never free)."""
        def rows(pct, *buckets):
            return dict(windows=[dict(bucket=b, window='w', used_pct=pct, remaining_pct=100 - pct, resets_at=None,
                                      state='exhausted' if pct >= 85 else 'available', reason='') for b in buckets])
        usage = {}
        if claude is not None:
            usage['claude'] = rows(claude, 'seven_day', 'five_hour', 'seven_day_sonnet', 'seven_day_opus')
        if codex is not None:
            usage['codex'] = rows(codex, 'codex')
        if cursor is not None:
            usage['cursor'] = rows(cursor, 'Included', 'Auto', 'API')
        agy = (rows(argon, 'Gemini 4 Argon')['windows'] if argon is not None else []) + \
              (rows(gemini, 'Gemini Models', 'Claude and GPT models')['windows'] if gemini is not None else [])
        if agy:
            usage['agy'] = dict(windows=agy)
        return json.dumps(usage)

    def set_capability(self, **caps):
        """Give a serious model capability `value` (mean of its three capability metrics) or None (terminal row missing)."""
        metrics = ('aa_intelligence_index', 'aa_terminal_bench_4', 'aa_frontiercode_2',
                   'tbench_4_0_accuracy', 'epoch_frontiercode')
        for key, value in caps.items():
            model = self.SERIOUS_IDS[key]
            self.data['scores'][:] = [r for r in self.data['scores'] if not (r['modelId'] == model and r['metric'] in metrics)]
            for metric, scale in (('aa_intelligence_index', 1), ('aa_terminal_bench_4', 100), ('aa_frontiercode_2', 100)):
                if value is not None or metric != 'aa_terminal_bench_4':
                    self.data['scores'].append(dict(modelId=model, source='test', metric=metric, value=(value or 50) / scale,
                                                    unit='x', observedAt='2026-11-16', sourceUrl='x'))

    def test_policy_tiers_serious_daily_trivial(self):
        ensure_codex_62_dataset_rows(self.data)
        candidates = bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(self.serious_usage()))
        tiers = {}
        for c in candidates:
            if c['tier'] and c['role'] not in ('candidate', 'avoid', 'fallback') and not c.get('explicit_only'):
                tiers.setdefault(c['tier'], set()).add(c['cli'] + ':' + c['model'])
        # Grok Build CLI -high has complex tier but needs explicit --prefer; Cursor grok-* is fallback (not listed here)
        self.assertEqual(self.SERIOUS | {'grok:grok-4.7-high'}, tiers['complex'])
        self.assertEqual({'claude:claude-haiku-5-5'}, tiers['trivial'])  # nothing more expensive is offered for trivial
        for daily in ('cursor:composer-2.5', 'agy:gemini-4-hydrogen-medium', 'agy:gemini-4-neon-medium',
                      'claude:claude-sonnet-5-5', 'codex:gpt-6.2-sol'):
            self.assertIn(daily, tiers['intermediate'])
        by_model = {c['cli'] + ':' + c['model']: c for c in candidates}
        self.assertEqual([None, None, 'complex'], [by_model['agy:gemini-4-argon-' + e]['tier'] for e in ('low', 'medium', 'high')])
        self.assertEqual([None, 'intermediate', 'complex', None],
                         [by_model['agy:gemini-4-neon-' + e]['tier'] for e in ('low', 'medium', 'high', 'xhigh')])
        self.assertEqual(['intermediate', 'intermediate', None, None],
                         [by_model['agy:gemini-4-hydrogen-' + e]['tier'] for e in ('low', 'medium', 'high', 'xhigh')])
        # Previous-generation Codex ids stay mapped but are fallback-only (not auto-eligible)
        for fb in ('codex:gpt-6.1-sol', 'codex:gpt-6-astra'):
            self.assertEqual('fallback', by_model[fb]['role'])
            blocked = bridge.candidate_blocks(by_model[fb], 'intermediate' if 'sol' in fb else 'complex', 'mac')
            self.assertTrue(blocked)
            self.assertIn('fallback', blocked[0])

    def test_codex_62_ranks_above_previous_generation_in_auto_selection(self):
        """gpt-6.2-* primary; gpt-6.1-sol / gpt-6-astra reachable only via explicit preference or promotion."""
        ensure_codex_62_dataset_rows(self.data)
        raw = self.serious_usage(claude=90, codex=10, argon=90)
        usage = bridge.parse_usage(raw)
        candidates = bridge.apply_blocks(bridge.selection_candidates(self.data, self.channels, usage), usage, {})
        task = 'complex'
        available = [c for c in candidates if not bridge.candidate_blocks(c, task, 'mac')]
        codex_serious = [c for c in available if c['cli'] == 'codex' and c['tier'] == 'complex']
        self.assertTrue(any(c['model'] == 'gpt-6.2-astra' for c in codex_serious))
        self.assertFalse(any(c['model'] == 'gpt-6-astra' for c in codex_serious))
        rank = lambda c: bridge.selection_rank(c, {}, True)
        self.assertEqual('gpt-6.2-astra', min(codex_serious, key=rank)['model'])
        raw_daily = self.serious_usage(claude=10, codex=10, argon=10)
        daily = bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(raw_daily))
        sol62 = next(c for c in daily if c['cli'] == 'codex' and c['model'] == 'gpt-6.2-sol')
        sol61 = next(c for c in daily if c['cli'] == 'codex' and c['model'] == 'gpt-6.1-sol')
        self.assertEqual('cheap-default', sol62['role'])
        self.assertEqual('fallback', sol61['role'])
        sol61_block = bridge.candidate_blocks(sol61, 'intermediate', 'mac')
        self.assertTrue(sol61_block)
        self.assertIn('fallback', sol61_block[0])
        self.priced_hydrogen()
        pick = self.select('intermediate', raw_daily, '--prefer', 'codex')
        self.assertEqual('gpt-6.2-sol', pick['executor']['model'])

    def test_argon_is_never_auto_selected_for_daily_or_trivial_classes(self):
        self.priced_hydrogen()
        # Argon is the only agy model with quota; every other channel is unmeasured
        raw = self.serious_usage(claude=None, codex=None, cursor=None, argon=0, gemini=None)
        for task in ('intermediate', 'review', 'audit'):
            with self.subTest(task=task):
                result = self.select(task, raw)
                self.assertIsNone(result['executor'])
                reasons = {r['channel']: r['reason'] for r in result['rejected']}
                for effort in ('low', 'medium', 'high'):
                    self.assertIn('fuera del escalón intermediate', reasons['agy:gemini-4-argon-' + effort])
        result = self.select('trivial', self.serious_usage(argon=0, gemini=None, codex=None, cursor=None), '--separable')
        self.assertEqual('claude-haiku-5-5', result['executor']['model'])
        # still selectable explicitly, with the out-of-tier warning
        for effort in ('medium', 'high', 'low'):
            with self.subTest(effort=effort):
                result = self.select('intermediate', raw, '--prefer', 'agy:gemini-4-argon-' + effort)
                self.assertEqual('gemini-4-argon-' + effort, result['executor']['model'])
                self.assertTrue(any(w.startswith('preferencia explícita: capacidad: fuera del escalón intermediate')
                                    for w in result['warnings']))
        # and it is not what `--prefer agy` resolves to
        self.assertEqual('gemini-4-hydrogen-medium', self.select('intermediate', self.serious_usage(), '--prefer', 'agy')['executor']['model'])

    def test_argon_competes_for_complex_by_capability_and_leaves_on_its_own_quota(self):
        self.priced_hydrogen()
        self.set_capability(fable=50, astra=51, opus=52, argon=60)
        result = self.select('complex', self.serious_usage())
        self.assertEqual('gemini-4-argon-high', result['executor']['model'])
        self.assertEqual(60, result['executor']['capability'])
        # worse band than a competitor (Argon 60 % -> band 1, Astra 10 % -> band 0): quota beats capability
        result = self.select('complex', self.serious_usage(argon=60, claude=60))
        self.assertEqual('gpt-6.2-astra', result['executor']['model'])
        # its own bucket at or above 85 %: out, whatever its capability
        result = self.select('complex', self.serious_usage(argon=85))
        self.assertNotEqual('gemini-4-argon-high', result['executor']['model'])
        reasons = {r['channel']: r['reason'] for r in result['rejected']}
        self.assertIn('cuota 85% ≥ 85%', reasons['agy:gemini-4-argon-high'])
        # Argon's quota does not depend on the Gemini Models bucket the daily agy models draw from
        result = self.select('complex', self.serious_usage(gemini=99))
        self.assertEqual('gemini-4-argon-high', result['executor']['model'])

    def test_daily_models_never_win_complex_while_a_serious_model_is_usable(self):
        self.priced_hydrogen()
        for serious in ({'claude': None, 'codex': None, 'argon': 0}, {'claude': None, 'codex': 80, 'argon': None},
                        {'claude': 80, 'codex': None, 'argon': None}):
            with self.subTest(serious=serious):
                # daily channels are cheaper, fresher and all measured; the one usable serious model still gets the task
                raw = self.serious_usage(gemini=0, cursor=0, **serious)
                result = self.select('complex', raw, '--claude-mode', 'external')
                self.assertIn(result['executor']['cli'] + ':' + result['executor']['model'], self.SERIOUS)
                self.assertFalse(any(w.startswith('ningún modelo de nivel serio') for w in result['warnings']))
        # the reviewer of a serious task comes from the daily tier (the reviewer is always chosen as class `review`) on another channel
        result = self.select('complex', self.serious_usage())
        self.assertEqual('intermediate', result['reviewer']['tier'])
        self.assertNotEqual(result['executor']['agent'], result['reviewer']['agent'])

    def test_complex_with_no_usable_serious_model_degrades_to_daily_with_warning(self):
        self.priced_hydrogen()
        raw = self.serious_usage(claude=90, codex=90, argon=90, gemini=90)
        result = self.select('complex', raw)
        self.assertEqual('intermediate', result['executor']['tier'])
        self.assertEqual(('cursor', 'composer-2.5'), (result['executor']['cli'], result['executor']['model']))
        self.assertEqual('ningún modelo de nivel serio (Fable/Astra/Opus/Argon/Neon) disponible: tarea compleja degradada a cursor:composer-2.5',
                         result['warnings'][0])
        # not for daily classes, and not when the owner names the channel
        self.assertFalse(any(w.startswith('ningún modelo') for w in self.select('intermediate', raw)['warnings']))
        self.assertFalse(any(w.startswith('ningún modelo') for w in self.select('complex', raw, '--prefer', 'cursor')['warnings']))
        # one serious model back in quota: no degradation
        self.assertFalse(any(w.startswith('ningún modelo') for w in self.select('complex', self.serious_usage(codex=10, claude=90, argon=90))['warnings']))
        # nothing usable at all: still no executor (no invented fallback)
        self.assertIsNone(self.select('complex', '{}')['executor'])

    def test_opus_competes_for_complex_without_justify_fable_is_protected_and_both_stay_gated_elsewhere(self):
        self.priced_hydrogen()
        raw = self.serious_usage(codex=None, argon=None, gemini=None, cursor=None, claude=0)  # only Claude is measured, at 0 %
        for mode in ('subagent', 'external'):
            result = self.select('complex', raw, '--claude-mode', mode)
            self.assertEqual('claude-opus-5-5', result['executor']['model'], mode)  # Fable is never automatic, not even at 0 %
            self.assertFalse(any('requiere --justify' in w for w in result['warnings']))
            self.assertFalse(any('tope Fable' in w for w in result['warnings']))
            reasons = {r['channel']: r['reason'] for r in result['rejected']}
            self.assertIn('protegido', reasons['claude:claude-fable-5-1'])
        for task in ('intermediate', 'review', 'audit'):
            with self.subTest(task=task):
                reasons = {r['channel']: r['reason'] for r in self.select(task, raw)['rejected']}
                for channel in ('claude:claude-fable-5-1', 'claude:claude-opus-5-5'):
                    self.assertIn('Opus/Fable requiere --justify o preferencia explícita', reasons[channel])
        # --justify keeps its meaning for complex: the shared-session Opus subagent
        self.assertEqual('claude-opus-5-5', self.select('complex', raw, '--justify')['executor']['model'])

    def test_fable_is_protected_usable_only_explicitly_with_the_cap_warning(self):
        self.priced_hydrogen()
        raw = self.serious_usage()
        result = self.select('complex', raw, '--prefer', 'claude:claude-fable-5-1')
        self.assertEqual('claude-fable-5-1', result['executor']['model'])
        self.assertIn('tope Fable 50 % semanal no medible por agent-usage; uso conservador', result['warnings'])
        self.assertFalse(any('protegido' in w for w in result['warnings']))  # an explicit choice is not blocked
        self.assertFalse(any(w.startswith('tope Fable') for w in self.select('complex', raw)['warnings']))
        # --justify reaches it only when it is the best usable serious model (Opus subagent blocked, Astra and Argon out)
        self.run_cli('block', 'claude:claude-opus-5-5', '--until', '2026-11-06T12:00:00Z', '--reason', 'quota reached')
        result = self.select('complex', self.serious_usage(claude=0, codex=90, argon=90), '--justify')
        self.assertEqual('claude-fable-5-1', result['executor']['model'])
        self.assertIn('tope Fable 50 % semanal no medible por agent-usage; uso conservador', result['warnings'])
        # never the automatic fallback: Opus, Astra and Argon unusable, Claude general quota at 0 %
        result = self.select('complex', self.serious_usage(claude=0, codex=90, argon=90, gemini=90))
        self.assertEqual(('intermediate', True), (result['executor']['tier'], result['degraded']))
        self.assertNotEqual('claude', result['executor']['agent'])
        self.assertFalse(any(w.startswith('tope Fable') for w in result['warnings']))

    def test_opus_wins_complex_on_real_like_numbers_and_argon_wins_when_others_are_in_band_one(self):
        self.priced_hydrogen()
        result = self.select('complex', self.serious_usage(claude=14, codex=64, argon=56))
        self.assertEqual(('claude-opus-5-5', 14), (result['executor']['model'], result['executor']['used_pct']))
        self.assertEqual('nivel serio', result['reason'][:11])
        result = self.select('complex', self.serious_usage(claude=60, codex=60, argon=10))
        self.assertEqual(('gemini-4-argon-high', 10), (result['executor']['model'], result['executor']['used_pct']))
        self.assertFalse(any(w.startswith('ningún modelo') for w in result['warnings']))

    def claude_usage(self, seven_day=14, opus=None, five_hour=None):
        def row(bucket, pct):  # same shape as agent-usage: a null window is `applicable: false`, a measured one has no such key
            base = dict(bucket=bucket, window='w', used_pct=pct, remaining_pct=None if pct is None else 100 - pct, resets_at=None,
                        state='unknown' if pct is None else 'exhausted' if pct >= 85 else 'available',
                        reason='ventana null/ausente: no medida' if pct is None else '')
            return base if pct is not None else dict(base, applicable=False)
        usage = json.loads(self.serious_usage(claude=None, argon=None, gemini=None, cursor=None, codex=10))
        usage['claude'] = dict(windows=[row('five_hour', five_hour), row('seven_day', seven_day), row('seven_day_opus', opus),
                                        row('seven_day_sonnet', None)])
        return json.dumps(usage)

    def test_unmeasured_model_window_is_reported_and_a_measured_one_is_the_stricter(self):
        self.priced_hydrogen()
        result = self.select('complex', self.claude_usage())
        self.assertEqual('claude-opus-5-5', result['executor']['model'])
        lines = [w for w in result['warnings'] if 'ventanas no medidas' in w]
        self.assertEqual(['claude:claude-opus-5-5: ventanas no medidas (five_hour, seven_day_opus); se usa seven_day'], lines)  # one line, configured order
        self.assertEqual(14, result['executor']['used_pct'])
        # Sonnet reviews/works with its own null window: same generic warning, driven by its configured windows
        sonnet = self.select('intermediate', self.claude_usage(), '--prefer', 'claude:claude-sonnet-5-5')
        self.assertEqual(['claude:claude-sonnet-5-5: ventanas no medidas (five_hour, seven_day_sonnet); se usa seven_day'],
                         [w for w in sonnet['warnings'] if 'ventanas no medidas' in w])
        # executor and reviewer on two different models with unmeasured windows: one line each (the CLI never pairs two Claude
        # models, so this drives the warning builder directly)
        candidates = bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(self.claude_usage()))
        opus, sonnet_c = (next(c for c in candidates if c['model'] == m) for m in ('claude-opus-5-5', 'claude-sonnet-5-5'))
        args = type('A', (), dict(task_class='intermediate', prefer=None, executor=None, justify=None, availability='cipher=unknown'))()
        self.assertEqual(['claude:claude-opus-5-5: ventanas no medidas (five_hour, seven_day_opus); se usa seven_day',
                          'claude:claude-sonnet-5-5: ventanas no medidas (five_hour, seven_day_sonnet); se usa seven_day'],
                         [w for w in bridge.selection_warnings(args, opus, sonnet_c) if 'ventanas no medidas' in w])
        # a measured specific window is honoured: no warning, and the stricter value counts
        result = self.select('complex', self.claude_usage(opus=60), '--prefer', 'claude:claude-opus-5-5')
        self.assertEqual(('claude-opus-5-5', 60), (result['executor']['model'], result['executor']['used_pct']))
        self.assertEqual(['claude:claude-opus-5-5: ventanas no medidas (five_hour); se usa seven_day'],  # only what is still null
                         [w for w in result['warnings'] if 'ventanas no medidas' in w])
        full = self.select('complex', self.claude_usage(opus=60, five_hour=20), '--prefer', 'claude:claude-opus-5-5')
        self.assertFalse(any('no medida' in w for w in full['warnings']))  # everything configured is measured: no line
        # at 60 % Opus is band 1: Astra (Codex 10 %, band 0) now wins the automatic serious ranking
        self.assertEqual('gpt-6.2-astra', self.select('complex', self.claude_usage(opus=60))['executor']['model'])
        result = self.select('complex', self.claude_usage(opus=90))
        self.assertNotEqual('claude', result['executor']['agent'])  # Opus exhausted by its own window; another serious model wins
        self.assertEqual('gpt-6.2-astra', result['executor']['model'])
        reasons = {r['channel']: r['reason'] for r in result['rejected']}
        self.assertIn('agotado', reasons['claude:claude-opus-5-5'])
        # no warning when the main bucket itself is unknown (nothing was measured)
        self.assertFalse(any('no medida' in w for w in self.select('complex', '{}')['warnings']))

    def test_degradation_is_structured_in_json_and_missing_capability_is_reported(self):
        self.priced_hydrogen()
        result = self.select('complex', self.serious_usage(claude=90, codex=90, argon=90, gemini=90))
        self.assertEqual((True, 'cursor:composer-2.5'), (result['degraded'], result['degraded_to']))
        result = self.select('complex', self.serious_usage())
        self.assertEqual((False, None), (result['degraded'], result['degraded_to']))
        # Argon has no tbench row in the fixture: its missing capability is said, not silently last
        reasons = {r['channel']: r['reason'] for r in result['rejected']}
        self.assertIn('capacidad no calculable', reasons['agy:gemini-4-argon-high'])
        argon = self.select('complex', self.serious_usage(claude=90, codex=90))
        self.assertEqual('gemini-4-argon-high', argon['executor']['model'])
        self.assertIn('capacidad no calculable (falta una métrica del dataset): agy:gemini-4-argon-high; se ordena último', argon['warnings'])

    def test_serious_ranking_is_band_then_history_then_capability_then_cost(self):
        base = dict(agent='a', cli='a', model='m', used_pct=10, cost=10, input_cost=2, capability=50.0)
        rank = lambda **kw: bridge.selection_rank(dict(base, **kw), {}, True)
        self.assertLess(rank(capability=51), rank())  # higher capability first
        self.assertLess(rank(capability=50, cost=10), rank(capability=50, cost=11))  # cost only breaks capability ties
        self.assertLess(rank(capability=None, cost=1), rank(capability=None, cost=2))
        for missing in (None, float('nan'), float('inf'), True, '60'):
            with self.subTest(capability=repr(missing)):
                self.assertLess(rank(capability=1), rank(capability=missing, cost=0))  # missing = worst, never NaN
                self.assertFalse(any(isinstance(v, float) and v != v for v in rank(capability=missing)))
        self.assertLess(rank(capability=1, used_pct=10), rank(capability=99, used_pct=60))  # quota band first
        history = {('a', 'm'): 0.0}
        worse = {('a', 'm'): 0.5}
        self.assertLess(bridge.selection_rank(dict(base, capability=1), history, True),
                        bridge.selection_rank(dict(base, capability=99), worse, True))  # history before capability
        # daily ranking is unchanged: capability plays no part
        self.assertEqual(bridge.selection_rank(dict(base, capability=1), {}), bridge.selection_rank(dict(base, capability=99), {}))
        row = dict(metrics={'aa_intelligence_index': 60, 'tbench_4_0_accuracy': 0.6, 'epoch_frontiercode': 0.3})
        self.assertEqual(50.0, bridge.capability(row))
        for gone in (('aa_intelligence_index', None), ('aa_terminal_bench_4', 'tbench_4_0_accuracy'),
                     ('aa_frontiercode_2', 'epoch_frontiercode')):
            metrics = dict(row['metrics'])
            for alias in (gone[0], gone[1]):
                if alias:
                    metrics.pop(alias, None)
            self.assertIsNone(bridge.capability(dict(metrics=metrics)))
        self.assertIsNone(bridge.capability(dict(metrics={})))
        self.assertIsNone(bridge.capability(dict()))

    def set_daily_capability(self, model_id, capability):
        """Tres métricas del dataset para que capability() devuelva el valor pedido."""
        self.data['scores'][:] = [r for r in self.data['scores']
                                  if not (r['modelId'] == model_id and r['metric'] in (
                                      'aa_intelligence_index', 'aa_terminal_bench_4', 'aa_frontiercode_2'))]
        observed = '2026-11-16T00:00:00Z'
        for metric, scale in (('aa_intelligence_index', 1), ('aa_terminal_bench_4', 100), ('aa_frontiercode_2', 100)):
            self.data['scores'].append(dict(modelId=model_id, source='test', metric=metric,
                                            value=capability / scale, unit='x', observedAt=observed, sourceUrl='test'))

    def test_round8_cache_output_export_meta_legacy_scan_reviewer(self):
        generated = self.data['generatedAt']
        self.seed(25 * 3600)
        with patch.object(bridge, 'request', return_value=(200, {}, json.dumps(self.payload).encode())):
            code, out, err = self.run_cli('sync')
        self.assertEqual(0, code)
        self.assertIn(generated, out + err, msg='sync humano debe fijar data_date real en pie')
        payload = json.loads(self.run_cli('sync', '--json')[1])
        self.assertEqual(generated, payload['generatedAt'])
        self.assertNotIn('models', payload)
        self.assertNotIn('data', payload)
        status = json.loads(self.run_cli('status', '--json')[1])
        self.assertEqual(generated, status['generatedAt'])
        usage = Path(self.temp.name) / 'usage-round8.txt'
        usage.write_text(USAGE_TABLE)
        (self.cache / 'meta.json').unlink()
        self.assertEqual(generated, bridge.cached(self.cache)[0]['generatedAt'])
        code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage', str(usage), '--json', '--no-sync')
        self.assertEqual(0, code, err)
        self.assertEqual(generated, json.loads(out)['data_date'])
        stale_meta = bridge.dt.datetime.fromtimestamp(time.time() - 10 * 86400, bridge.dt.timezone.utc).isoformat()
        bridge.atomic_json(self.cache / 'meta.json', dict(fetchedAt=bridge.now(), generatedAt=stale_meta))
        self.assertEqual(generated, bridge.cached(self.cache)[0]['generatedAt'])
        bridge.atomic_json(self.cache / 'meta.json', dict(refreshFailed=True))
        self.seed(25 * 3600)
        with patch.object(bridge, 'sync', side_effect=lambda *a, **k: dict(message='ok', data=self.data, meta={},
                                                                          generatedAt=generated)) as sync:
            self.run_cli('select', '--class', 'intermediate', '--usage', str(usage), '--json')
        sync.assert_called_once()
        calls = []

        def deny_meta(path, value):
            if path.name == 'meta.json':
                raise OSError('denied')
            return bridge.atomic_json(path, value)

        self.seed(25 * 3600)
        with patch.object(bridge, 'request', return_value=(304, {}, b'')):
            with patch.object(bridge, 'atomic_json', side_effect=deny_meta):
                picked = json.loads(self.run_cli('select', '--class', 'intermediate', '--usage', str(usage), '--json')[1])
        self.assertTrue(any('benchmark sin refrescar' in w for w in picked['warnings']))

        now = bridge.now()
        legacy_scan = dict(scannedAt=now, clis=dict(
            agy=dict(ok=False, error='falló', listed=['keep-scan-id'], unmapped=['u-scan']),
            codex=dict(ok=True, error='', listed=['gpt-6.1-sol'], unmapped=[], attemptedAt=now, okAt=now)))
        bridge.atomic_json(self.cache / 'scan.json', legacy_scan)
        loaded = bridge.load_scan(self.cache / 'scan.json')
        self.assertEqual('keep-scan-id', loaded['clis']['agy']['listed'][0])
        self.assertEqual(now, loaded['clis']['agy']['okAt'])

        def fail_agy(argv):
            if argv[0] == 'agy':
                raise ValueError('exit 1')
            return '{"models":[{"slug":"gpt-6.1-sol"}]}' if argv[0] == 'codex' else 'composer-9 - nine\n'

        bridge._PROCESS_SCAN_ATTEMPTED = False
        with patch.object(bridge, 'run_lister', side_effect=fail_agy):
            bridge.scan_models(self.channels, cache=self.cache, force=False)
        agy = bridge.read_json(self.cache / 'scan.json')['clis']['agy']
        self.assertIn('keep-scan-id', agy.get('listed', []))
        self.assertEqual(['good'], bridge.parse_codex_model_json('{"models":[{"slug":""},{"slug":"good"}]}'))
        self.assertIsNone(bridge.normalize_cli_entry(dict(ok=True, listed=['x'])))
        with patch.object(bridge, 'load_scan', side_effect=RuntimeError('scan corrupto')):
            code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage', str(usage), '--json')
        self.assertEqual(0, code, err)
        self.assertTrue(any('escaneo de modelos no disponible: scan corrupto' in w
                            for w in json.loads(out)['warnings']))

        self.priced_hydrogen()
        self.add_neon_row(7.5, 1.5)
        self.set_daily_capability('google/gemini-4-hydrogen', 40)
        self.set_daily_capability('google/gemini-4-neon', 55)
        raw = json.dumps(dict(agy=dict(windows=[dict(window='Gemini Models · 7 días', used_pct=10)])))
        self.run_cli('block', 'cursor:composer-2.5', '--until', '2026-12-01T00:00:00Z', '--reason', 'test')
        ignore_clis = []
        real_drop = bridge.drop_dominated

        def track_drop(available, history, ignore_cli=None):
            ignore_clis.append(ignore_cli)
            return real_drop(available, history, ignore_cli=ignore_cli)

        with patch.object(bridge, 'drop_dominated', side_effect=track_drop):
            review = self.select('review', raw, '--executor', 'codex')
        self.assertEqual('codex', ignore_clis[-1])
        self.assertNotEqual('codex', review['reviewer']['agent'])
        self.run_cli('unblock', 'cursor:composer-2.5')

    def test_daily_tier_drops_dominated_benchmark_candidates(self):
        self.priced_hydrogen()
        self.add_neon_row(7.5, 1.5)
        self.set_daily_capability('google/gemini-4-hydrogen', 40)
        self.set_daily_capability('google/gemini-4-neon', 55)
        raw = json.dumps(dict(agy=dict(windows=[dict(window='Gemini Models · 7 días', used_pct=10)])))
        self.run_cli('block', 'cursor:composer-2.5', '--until', '2026-12-01T00:00:00Z', '--reason', 'test')
        pick = self.select('intermediate', raw)
        self.assertEqual('gemini-4-neon-medium', pick['executor']['model'])
        reasons = {r['channel']: r['reason'] for r in pick['rejected']}
        self.assertIn('dominado por', reasons['agy:gemini-4-hydrogen-medium'])

        def no_prune(available, history, ignore_cli=None):
            return available, []

        with patch.object(bridge, 'drop_dominated', side_effect=no_prune):
            fallback = self.select('intermediate', raw)
        self.assertEqual('gemini-4-hydrogen-medium', fallback['executor']['model'])
        self.run_cli('unblock', 'cursor:composer-2.5')
        review = self.select('review', USAGE_TABLE, '--executor', 'codex')
        self.assertEqual('codex', review['executor']['agent'])
        self.assertNotEqual('codex', review['reviewer']['agent'])
        self.assertIn('dominado por', '; '.join(r['reason'] for r in review['rejected']
                                                if r['channel'].startswith('agy:gemini-4-hydrogen')))

    def test_fable_bare_prefer_claude_complex_skips_protected_primary(self):
        self.priced_hydrogen()
        self.seed()
        raw = self.serious_usage(claude=0, codex=90, argon=90)
        self.run_cli('block', 'claude:claude-opus-5-5', '--until', '2026-12-01T00:00:00Z', '--reason', 'test')
        usage = Path(self.temp.name) / 'usage-fable.txt'
        usage.write_text(raw)
        pick = self.select('complex', raw, '--prefer', 'claude')
        self.assertNotEqual('claude-fable-5-1', pick['executor']['model'])
        self.run_cli('unblock', 'claude:claude-opus-5-5')
        fable = next(c for c in bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(raw))
                      if c['model'] == 'claude-fable-5-1')
        with patch.object(bridge, 'matching_candidates', return_value=[fable]):
            code, out, err = self.run_cli('select', '--class', 'complex', '--usage', str(usage), '--prefer', 'claude')
        self.assertEqual(1, code, err)
        self.assertIn('canal sin modelo', err)
        with patch.object(bridge, 'matching_candidates', return_value=[fable]):
            with patch.object(bridge, 'bare_channel_matches', side_effect=lambda m, *a, **k: m):
                bad = json.loads(self.run_cli('select', '--class', 'complex', '--usage', str(usage),
                                              '--prefer', 'claude', '--json')[1])
            self.assertEqual('claude-fable-5-1', bad['executor']['model'])
        with patch.object(bridge, 'matching_candidates', return_value=[fable]):
            with patch.object(bridge, 'bare_channel_matches', return_value=[]):
                code, out, err = self.run_cli('select', '--class', 'complex', '--usage', str(usage), '--prefer', 'claude')
            self.assertEqual(1, code, err)

    def test_fable_guard_regression_without_auto_select_filter(self):
        self.priced_hydrogen()
        raw = self.serious_usage(claude=0, codex=90, argon=90)
        self.assertEqual('claude-opus-5-5', self.select('complex', raw)['executor']['model'])
        candidates = bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(raw))
        fable = next(c for c in candidates if c['model'] == 'claude-fable-5-1')
        self.assertIs(fable.get('auto_select'), False)
        tracked = dict(fable, used_pct=10, quota_status='available', cost_source='dataset')
        rival = dict(tracked, model='claude-fable-shadow', capability=20, cost=99, auto_select=True)
        blocks = bridge.candidate_blocks(tracked, 'complex', 'mac')
        self.assertTrue(any('protegido' in b for b in blocks))
        args = type('A', (), dict(task_class='complex', host='mac', prefer=None, executor=None,
                                  justify=None, separable=False, availability='cipher=unknown'))()
        guarded = bridge.choose_candidate([tracked, rival], args, {})
        self.assertEqual('claude-fable-shadow', guarded['model'])
        real_blocks = bridge.candidate_blocks

        def without_protection(candidate, task_class, host):
            return [r for r in real_blocks(candidate, task_class, host) if 'protegido' not in r]

        with patch.object(bridge, 'candidate_blocks', side_effect=without_protection):
            self.assertEqual('claude-fable-5-1', bridge.choose_candidate([tracked, rival], args, {})['model'])

    def test_selection_reason_mentions_failure_rate_history(self):
        result = self.select('complex')
        self.assertIn('historial (tasa de fallos)', result['reason'])
        trivial = self.select('trivial')
        self.assertTrue(trivial['direct'])

    def test_prefer_bare_channel_uses_serious_primary(self):
        row = dict(cli='codex', agent='codex', model='gpt-6.2-astra', tier='complex', role='serious',
                   used_pct=10, cost=2, input_cost=1, capability=55, cost_source='dataset', default=True)
        args = type('A', (), dict(task_class='complex', host='mac', prefer='codex', executor=None, justify=None))()
        picked = bridge.choose_candidate([row], args, {}, preference='codex')
        self.assertEqual('gpt-6.2-astra', picked['model'])

    def test_scan_bookkeeping_attempted_at_ok_at_and_retry_rules(self):
        now = bridge.now()

        def ok_lister(argv):
            return 'x\ty\n' if argv[0] == 'agy' else ('{"models":[{"slug":"gpt-6.1-sol"}]}' if argv[0] == 'codex'
                                                        else 'composer-9 - nine\n')

        with patch.object(bridge, 'run_lister', side_effect=ok_lister):
            result = bridge.scan_models(self.channels, cache=self.cache, force=True)
        agy = result['clis']['agy']
        self.assertTrue(agy['ok'])
        self.assertEqual(agy['attemptedAt'], agy['okAt'])
        self.assertIn('listed', agy)
        old = bridge.dt.datetime.fromtimestamp(time.time() - 9 * 86400, bridge.dt.timezone.utc).isoformat()
        prior = dict(agy, listed=['keep-me'], unmapped=['unmapped-keep'], attemptedAt=old, okAt=agy['okAt'])
        bridge.atomic_json(self.cache / 'scan.json', dict(scannedAt=old, clis=dict(agy=prior, codex=result['clis']['codex'],
                                                                                     cursor=result['clis']['cursor'])))

        def fail_agy(argv):
            if argv[0] == 'agy':
                raise ValueError('exit 1')
            return ok_lister(argv)

        bridge._PROCESS_SCAN_ATTEMPTED = False
        with patch.object(bridge, 'run_lister', side_effect=fail_agy):
            failed = bridge.scan_models(self.channels, cache=self.cache, force=False)
        agy_failed = failed['clis']['agy']
        self.assertFalse(agy_failed['ok'])
        self.assertEqual(['keep-me'], agy_failed['listed'])
        self.assertEqual(['unmapped-keep'], agy_failed['unmapped'])
        fresh = bridge.dt.datetime.now(bridge.dt.timezone.utc).isoformat()
        due = dict(agy_failed, attemptedAt=bridge.dt.datetime.fromtimestamp(time.time() - 90000,
                    bridge.dt.timezone.utc).isoformat())
        self.assertTrue(bridge.cli_needs_rescan(due, False))
        due_fail = dict(agy_failed, ok=False, attemptedAt=bridge.dt.datetime.fromtimestamp(time.time() - 90000,
                        bridge.dt.timezone.utc).isoformat())
        self.assertTrue(bridge.cli_needs_rescan(due_fail, False))
        recent_ok = dict(agy_failed, ok=True, attemptedAt=fresh, okAt=fresh)
        self.assertFalse(bridge.cli_needs_rescan(recent_ok, False))
        stale_codex = dict(result['clis']['codex'], attemptedAt=old, okAt=result['clis']['codex']['okAt'])
        stale_cursor = dict(result['clis']['cursor'], attemptedAt=old, okAt=result['clis']['cursor']['okAt'])
        bridge.atomic_json(self.cache / 'scan.json', dict(scannedAt=fresh,
                         clis=dict(agy=recent_ok, codex=stale_codex, cursor=stale_cursor)))
        calls = []
        bridge._PROCESS_SCAN_ATTEMPTED = False
        with patch.object(bridge, 'run_lister', side_effect=lambda argv: (calls.append(argv[0]) or ok_lister(argv))):
            bridge.maybe_scan(self.cache, self.channels, no_sync=False)
            bridge.maybe_scan(self.cache, self.channels, no_sync=False)
        self.assertEqual({'codex', 'cursor-agent'}, set(calls))
        with patch.object(bridge, 'run_lister', side_effect=ok_lister):
            with patch.object(bridge, 'atomic_json', side_effect=OSError('read-only')):
                bridge.scan_models(self.channels, cache=self.cache, force=True)
        bridge._PROCESS_SCAN_ATTEMPTED = False
        calls.clear()
        with patch.object(bridge, 'run_lister', side_effect=lambda argv: (calls.append(argv[0]) or ok_lister(argv))):
            bridge.maybe_scan(self.cache, self.channels, no_sync=False)
            bridge.maybe_scan(self.cache, self.channels, no_sync=False)
        self.assertLessEqual(len(calls), 3)

    def test_capability_accepts_new_metric_names_and_old_fallback(self):
        new = dict(metrics={'aa_intelligence_index': 60, 'aa_terminal_bench_4': 0.6, 'aa_frontiercode_2': 0.3})
        self.assertEqual(50.0, bridge.capability(new))
        old = dict(metrics={'aa_intelligence_index': 60, 'tbench_4_0_accuracy': 0.6, 'epoch_frontiercode': 0.3})
        self.assertEqual(50.0, bridge.capability(old))
        mixed = dict(metrics={'aa_intelligence_index': 60, 'aa_terminal_bench_4': 0.6, 'epoch_frontiercode': 0.3})
        self.assertIsNone(bridge.capability(mixed))
        all_four = dict(metrics=dict(new['metrics'], tbench_4_0_accuracy=0.1, epoch_frontiercode=0.1))
        self.assertEqual(50.0, bridge.capability(all_four))

    def test_capability_missing_metric_ranks_last_and_json_exposes_the_value(self):
        ensure_codex_62_dataset_rows(self.data)
        self.priced_hydrogen()
        self.set_capability(fable=50, astra=40, opus=45, argon=None)  # Argon has no tbench row
        raw = self.serious_usage()
        result = self.select('complex', raw)  # Fable (50) is protected: Opus (45) wins the serious tier at the same band
        self.assertEqual(('claude-opus-5-5', 45), (result['executor']['model'], result['executor']['capability']))
        candidates = bridge.selection_candidates(self.data, self.channels, bridge.parse_usage(raw))
        caps = {c['cli'] + ':' + c['model']: c['capability'] for c in candidates}
        self.assertIsNone(caps['agy:gemini-4-argon-high'])
        self.assertEqual((40, 45), (caps['codex:gpt-6.2-astra'], caps['claude:claude-opus-5-5']))
        self.assertEqual(50, caps['claude:claude-fable-5-1'])
        # order at equal band: Opus (45) > Astra (40) > Argon (no capability, last); each step removes the previous winner by quota
        for claude, codex, expected in [(10, 10, 'claude-opus-5-5'), (90, 10, 'gpt-6.2-astra'), (90, 90, 'gemini-4-argon-high')]:
            with self.subTest(claude=claude, codex=codex):
                self.assertEqual(expected, self.select('complex', self.serious_usage(claude=claude, codex=codex))['executor']['model'])
        json.dumps(result, allow_nan=False)  # no NaN/inf anywhere in the output

    def test_round5_claude_present_plan_nulls_and_model_locks(self):
        raw=fixture('claude-usage-synthetic-normalized.json')
        self.assertEqual('unknown',raw['claude']['windows'][0]['state'])
        result=self.select('intermediate',json.dumps(raw))
        self.assertEqual(('claude-sonnet-5-5',37), (result['executor']['model'],result['executor']['used_pct']))
        raw['claude']['windows'][-1].update(state='blocked',reason='spend_limit_reached',used_pct=100)
        # Extra usage is informational and cannot enable or disable the included plan.
        self.assertEqual('claude',self.select('intermediate',json.dumps(raw))['executor']['agent'])
        raw['claude']['windows'][3].update(applicable=True,state='blocked',used_pct=5,reason='model locked',resets_at='2026-11-12T12:00:00Z')
        self.assertIsNone(self.select('intermediate',json.dumps(raw))['executor'])
        self.assertEqual('claude-opus-5-5',self.select('complex',json.dumps(raw),'--justify')['executor']['model'])
        raw['claude']['windows'][1].update(state='blocked',reason='plan locked')
        self.assertIsNone(self.select('complex',json.dumps(raw),'--justify')['executor'])
        with patch.object(bridge,'usage_snapshot',return_value=bridge.parse_usage(json.dumps(raw))):
            code,out,err=self.run_cli('select','--class','intermediate','--prefer','claude')
        self.assertEqual(2,code)
        self.assertIn('plan locked',err)
        self.assertNotIn('Ejecutor:',out)

    def test_round5_codex_reached_state_overrides_low_percentage_and_credits(self):
        raw=fixture('codex-usage.json')
        raw['codex']['credits_informational']={'hasCredits':True,'unlimited':True,'balance':'999'}
        raw['codex']['windows'][0].update(used_pct=1,remaining_pct=99,state='blocked',reason='rateLimitReachedType=weekly')
        self.assertIsNone(self.select('intermediate',json.dumps(raw))['executor'])
        with patch.object(bridge,'usage_snapshot',return_value=bridge.parse_usage(json.dumps(raw))):
            code,out,err=self.run_cli('select','--class','intermediate','--prefer','codex')
        self.assertEqual(2,code)
        self.assertIn('rateLimitReachedType=weekly',err)
        self.assertIn('2026-11-10',err)

    def test_round5_unknown_requires_explicit_preference_including_native_claude(self):
        for prefer in ('claude','opencode','zcode','claude-zai'):
            result=self.select('intermediate','{}','--prefer',prefer)
            self.assertEqual('unknown',result['executor']['quota_status'])
            self.assertTrue(any('desconocida ≠ libre' in w for w in result['warnings']))
        self.assertIsNone(self.select('intermediate','{}')['executor'])
        self.assertIsNone(self.select('trivial','{}','--separable')['executor'])
        self.assertTrue(self.select('trivial','{}')['direct'])

    def test_round5_block_and_unblock_roundtrip_is_local_exact_channel_model(self):
        with patch.object(bridge.subprocess,'run',side_effect=AssertionError('NO AGENTS')):
            code,out,err=self.run_cli('block','codex:gpt-6.2-sol','--until','2026-11-06T12:00:00Z','--reason','quota reached','--json')
        self.assertEqual(0,code,err)
        self.assertIn('codex:gpt-6.2-sol',bridge.load_blocks(self.cache))
        result=self.select('intermediate')
        self.assertTrue(any(r['channel']=='codex:gpt-6.2-sol' and 'bloqueado hasta' in r['reason'] for r in result['rejected']))
        with patch.object(bridge,'usage_snapshot',return_value=bridge.parse_usage(USAGE_TABLE)):
            code,out,err=self.run_cli('select','--class','intermediate','--prefer','codex')
        self.assertEqual(2,code)
        self.assertIn('quota reached',err)
        self.assertNotIn('Ejecutor:',out)
        self.assertEqual('codex',self.select('complex',None,'--prefer','codex:gpt-6-astra')['executor']['agent'])
        code,out,err=self.run_cli('unblock','codex:gpt-6.2-sol','--json')
        self.assertEqual(0,code,err)
        self.assertEqual({},bridge.load_blocks(self.cache))
        self.assertEqual(0,self.run_cli('block','zcode:GLM-5.3','--until','2026-11-06T12:00:00Z','--reason','usage limit')[0])
        result=self.select('intermediate','{}','--prefer','claude-zai')
        self.assertEqual('claude-zai',result['executor']['cli'])

    def test_round5_elapsed_block_requires_observation_after_until(self):
        self.run_cli('block','codex:gpt-6.2-sol','--until','2026-11-05T03:00:00Z','--reason','rate limit')
        raw=fixture('codex-usage.json')
        row=raw['codex']['windows'][0]
        for observed in (None,'2026-11-05T02:59:59Z'):
            row['observed_at']=observed
            self.assertIsNone(self.select('intermediate',json.dumps(raw))['executor'])
        explicit=self.select('intermediate',json.dumps(raw),'--prefer','codex')
        self.assertIsNone(explicit['executor']['used_pct'])
        self.assertTrue(any('reinicio vencido: volver a medir' in w for w in explicit['warnings']))
        row['observed_at']='2026-11-05T03:30:00Z'
        self.assertEqual(52,self.select('intermediate',json.dumps(raw))['executor']['used_pct'])
        self.assertIn('codex:gpt-6.2-sol',bridge.load_blocks(self.cache)) # selection never mutates history
        row.update(state='unknown',used_pct=None)
        self.assertIsNone(self.select('intermediate',json.dumps(raw))['executor'])

    def test_round5_invalid_block_registry_and_dates_fail_closed(self):
        for target,until in [('codex','2026-11-06T12:00:00Z'),('codex:fake','2026-11-06T12:00:00Z'),
                             ('codex:gpt-6.1-sol','2026-11-06T12:00:00')]:
            self.assertEqual(1,self.run_cli('block',target,'--until',until,'--reason','quota reached')[0])
        self.seed(); bridge.atomic_json(self.cache/'blocks.json',{'wrong':True})
        code,out,err=self.run_cli('select','--class','intermediate','--usage',str(FIXTURES/'codex-usage.json'))
        self.assertEqual(2,code)
        self.assertIn('no se asume disponibilidad',err)

    def test_round5_uniform_table_matches_json_and_restrictive_window_wins(self):
        raw=fixture('codex-usage.json')
        raw.update(fixture('agy-usage.json')); raw.update(fixture('cursor-usage.json'))
        lines=['Agente | Bucket | Ventana | Usado % | Restante % | Resetea | Estado | Motivo']
        for a,v in raw.items():
            for r in v['windows']:
                pct=lambda x: 'n/d' if x is None else str(x)+'%'
                lines.append(' | '.join([a,r['bucket'],r['window'],pct(r['used_pct']),pct(r['remaining_pct']),r['resets_at'] or '—',r['state'],r['reason']]))
        a=self.select('intermediate',json.dumps(raw)); b=self.select('intermediate','\n'.join(lines))
        self.assertEqual(a['executor'],b['executor'])
        self.assertEqual(a['reviewer'],b['reviewer'])
        raw['codex']['windows'].append(dict(bucket='codex',window='5 horas',used_pct=90,remaining_pct=10,state='exhausted',resets_at='2026-11-08T12:00:00Z'))
        self.assertTrue(any(r['channel']=='codex:gpt-6.1-sol' and 'agotado hasta' in r['reason'] for r in self.select('intermediate',json.dumps(raw))['rejected']))

    def test_round5_no_cross_tier_or_proxy_availability(self):
        result=self.select('complex',json.dumps(fixture('codex-usage.json')))
        self.assertEqual('gpt-6.2-astra',result['executor']['model'])
        c=next(c for c in bridge.selection_candidates(self.data,self.channels,bridge.parse_usage(json.dumps(fixture('codex-usage.json')))) if c['cli']=='cipher')
        self.assertIsNone(c['used_pct'])
        self.assertEqual(52,c['quota_proxy_used_pct'])
        self.assertEqual('unknown',c['quota_status'])
        raw=fixture('codex-usage.json'); raw['codex']['windows'][0]['remaining_pct']=99
        self.assertIsNone(self.select('intermediate',json.dumps(raw))['executor'])

    def test_round5_expired_local_record_cannot_weaken_provider_exhaustion(self):
        self.seed()
        self.run_cli('block','agy:gemini-4-argon-high','--until','2026-11-05T03:00:00Z','--reason','quota reached')
        with patch.object(bridge,'usage_snapshot',return_value=bridge.parse_usage(json.dumps(fixture('agy-usage.json')))):
            code,out,err=self.run_cli('select','--class','complex','--prefer','agy:gemini-4-argon-high')
        self.assertEqual(2,code)
        self.assertIn('2026-11-07',err)
        self.run_cli('block','agy:gemini-4-argon-high','--until','2026-11-06T12:00:00Z','--reason','quota reached')
        with patch.object(bridge,'usage_snapshot',return_value=bridge.parse_usage(json.dumps(fixture('agy-usage.json')))):
            code,out,err=self.run_cli('select','--class','complex','--prefer','agy:gemini-4-argon-high')
        self.assertEqual(2,code)
        self.assertIn('2026-11-07',err)  # latest of provider and local reset, not the earlier record

    def test_round5_model_block_on_one_tier_does_not_affect_other_tiers(self):
        self.run_cli('block','agy:gemini-4-argon-high','--until','2026-11-06T12:00:00Z','--reason','quota reached')
        self.add_hydrogen_row()
        result=self.select('intermediate')
        self.assertEqual('gemini-4-hydrogen-medium',result['executor']['model'])
        result=self.select('complex')
        # a block on the serious Argon model leaves the daily tier alone and the serious tier competes without it
        self.assertEqual('claude-opus-5-5',result['executor']['model'])
        reasons={r['channel']:r['reason'] for r in result['rejected']}
        self.assertIn('bloqueado',reasons['agy:gemini-4-argon-high'])
        self.assertEqual(('gemini-4-hydrogen-medium','available'),(result['reviewer']['model'],result['reviewer']['quota_status']))  # daily tier untouched

    # --- Gemini 4 Hydrogen: generic brace groups, xhigh tier, prioritised fallback ---
    def agy_usage(self, name='agy-usage.json'):
        return json.dumps(fixture(name))

    def test_scan_parsers_unmapped_wildcards_and_resilience(self):
        agy_out = 'Fetching available models...\nbrand-new-high\tBrand\nclaude-sonnet-5-5-medium\tSonnet\n'
        codex_out = '{"models":[{"slug":"gpt-6.1-sol"},{"slug":"gpt-99-new"}]}'
        cursor_out = 'Available models\ncomposer-2.5 - Composer 2.5\ncomposer-brand-new - New\nclaude-4 - Other\n'
        self.assertEqual(['brand-new-high', 'claude-sonnet-5-5-medium'], bridge.parse_agy_model_lines(agy_out))
        self.assertEqual(['gpt-6.1-sol', 'gpt-99-new'], bridge.parse_codex_model_json(codex_out))
        self.assertEqual(['composer-2.5', 'composer-brand-new', 'claude-4'], bridge.parse_cursor_model_lines(cursor_out))
        for bad in ('[]', '{}', '{"models":[]}', '{"models":[{"slug":42}]}', 'Fetching only\n'):
            with self.subTest(bad=bad[:24]):
                if bad.startswith('Fetch'):
                    with self.assertRaises(ValueError):
                        bridge.parse_agy_model_lines(bad)
                else:
                    with self.assertRaises(ValueError):
                        bridge.parse_codex_model_json(bad)
        self.assertTrue(bridge.model_is_mapped('cursor', 'claude-opus-5-5-extra', self.channels))
        self.assertTrue(bridge.model_is_mapped('agy', 'gemini-4-hydrogen-xhigh', self.channels))
        self.assertFalse(bridge.model_is_mapped('agy', 'gemini-4-unknown', self.channels))

        def fake_lister(argv):
            if argv[0] == 'agy':
                return agy_out
            if argv[0] == 'codex':
                return codex_out
            return cursor_out

        with patch.object(bridge, 'run_lister', side_effect=fake_lister):
            result = bridge.scan_models(self.channels, cache=self.cache, force=True)
            self.assertIn('brand-new-high', result['clis']['agy']['unmapped'])
            self.assertIn('gpt-99-new', result['clis']['codex']['unmapped'])
            self.assertIn('composer-brand-new', result['clis']['cursor']['unmapped'])
            self.assertNotIn('claude-4', result['clis']['cursor']['listed'])
            with patch.object(bridge, 'run_lister', side_effect=fake_lister):
                code, out, err = self.run_cli('scan', '--force')
            self.assertEqual(0, code, err)
            self.assertIn('Escaneo:', out)
            self.assertNotIn('LLMBenchmark', out)
            self.assertEqual(1, out.count('brand-new-high'))
        with patch.object(bridge, 'run_lister', side_effect=lambda argv: (_ for _ in ()).throw(ValueError('exit 1'))):
            failed = bridge.scan_models(self.channels, cache=self.cache, force=True)
        self.assertFalse(failed['clis']['agy']['ok'])
        self.assertIn('brand-new-high', failed['clis']['agy']['unmapped'])

    def test_scan_invalid_cache_shapes_and_malformed_lister_output(self):
        for payload in ('[]', '{"clis": {"agy": []}}', '{"scannedAt": ', ):
            (self.cache / 'scan.json').write_text(payload)
            self.assertIsNone(bridge.load_scan(self.cache / 'scan.json'))
        now = bridge.now()
        mixed = dict(scannedAt=now, clis=dict(
            agy=dict(ok=True, listed=['ok-model'], unmapped=[], attemptedAt=now, okAt=now),
            codex=[],
            cursor=dict(ok=True, listed=['a', 42], unmapped=[], attemptedAt=now, okAt=now)))
        bridge.atomic_json(self.cache / 'scan.json', mixed)
        loaded = bridge.load_scan(self.cache / 'scan.json')
        self.assertIn('agy', loaded['clis'])
        self.assertNotIn('codex', loaded['clis'])
        self.assertNotIn('cursor', loaded['clis'])
        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        self.seed()
        for payload in ('[]', '{"clis": {"agy": []}}', ):
            bridge._PROCESS_SCAN_ATTEMPTED = False
            (self.cache / 'scan.json').write_text(payload)
            self.assertEqual(0, self.run_cli('select', '--class', 'intermediate', '--usage', str(usage),
                                               '--json', '--no-sync')[0])

        def bad_lister(argv):
            bodies = dict(agy='no-tab\n', codex='[]', **{'cursor-agent': 'header only\n'})
            return bodies.get(argv[0], 'x\ty\n')
        with patch.object(bridge, 'run_lister', side_effect=bad_lister):
            out = bridge.scan_models(self.channels, cache=self.cache, force=True)
        for cli in ('agy', 'codex', 'cursor'):
            self.assertFalse(out['clis'][cli]['ok'])
            self.assertIn('salida no reconocida', out['clis'][cli]['error'])
        rows = 'composer-2.5 - A\nother - B\ncomposer-2.5 - dup\n'
        self.assertEqual(['composer-2.5', 'other'], bridge.parse_cursor_model_lines(rows))

    def test_select_scan_executor_failure_is_non_fatal_warning(self):
        self.seed()
        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        with patch.object(bridge.concurrent.futures, 'ThreadPoolExecutor',
                          side_effect=RuntimeError('pool no disponible')):
            code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage', str(usage), '--json')
        self.assertEqual(0, code, err)
        self.assertTrue(any(w.startswith('escaneo de modelos no disponible:') for w in json.loads(out)['warnings']))

    def test_select_scan_warnings_respects_fresh_cache_and_no_sync(self):
        self.seed()
        now = bridge.now()
        scan = dict(scannedAt=now, clis=dict(
            agy=dict(ok=True, error='', listed=['x'], unmapped=['unmapped-agy-model'],
                     attemptedAt=now, okAt=now),
            codex=dict(ok=True, error='', listed=[], unmapped=[], attemptedAt=now, okAt=now),
            cursor=dict(ok=True, error='', listed=[], unmapped=[], attemptedAt=now, okAt=now)))
        bridge.atomic_json(self.cache / 'scan.json', scan)
        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        base = ['select', '--class', 'intermediate', '--usage', str(usage), '--json']
        with patch.object(bridge, 'run_lister', side_effect=AssertionError('no rescan')):
            warnings = json.loads(self.run_cli(*base)[1])['warnings']
        self.assertTrue(any('modelos no catalogados en agy: unmapped-agy-model' in w for w in warnings))
        aged = bridge.dt.datetime.fromtimestamp(time.time() - 8 * 86400, bridge.dt.timezone.utc).isoformat()
        stale = dict(scan, scannedAt=aged,
                     clis={k: dict(v, attemptedAt=aged, okAt=v.get('okAt')) for k, v in scan['clis'].items()})
        bridge.atomic_json(self.cache / 'scan.json', stale)
        with patch.object(bridge, 'run_lister', side_effect=AssertionError('no rescan with no-sync')):
            json.loads(self.run_cli(*base, '--no-sync')[1])
        calls = []

        def refresh_lister(argv):
            calls.append(argv[0])
            if argv[0] == 'agy':
                return 'fresh-unmapped\tx\n'
            if argv[0] == 'codex':
                return '{"models":[]}'
            return 'composer-9 - nueve\n'

        bridge._PROCESS_SCAN_ATTEMPTED = False
        with patch.object(bridge, 'run_lister', side_effect=refresh_lister):
            result = json.loads(self.run_cli(*base)[1])
        self.assertEqual({'agy', 'codex', 'cursor-agent'}, set(calls))
        self.assertTrue(any('modelos no catalogados en agy' in w for w in result['warnings']))
        calls.clear()
        bridge._PROCESS_SCAN_ATTEMPTED = True
        with patch.object(bridge, 'run_lister', side_effect=refresh_lister):
            json.loads(self.run_cli(*base)[1])
        self.assertEqual([], calls, 'un rescaneo por proceso cuando el cache ya intentó escribir')

    def test_expand_model_ids_any_group_size(self):
        self.assertEqual(['m-low', 'm-medium', 'm-high'], bridge.expand_model_ids('m-{low,medium,high}'))
        self.assertEqual(['m-low', 'm-medium', 'm-high', 'm-xhigh'], bridge.expand_model_ids('m-{low,medium,high,xhigh}'))
        self.assertEqual(['gpt-6.1-sol'], bridge.expand_model_ids('gpt-6.1-sol'))
        with self.assertRaises(bridge.Failure):
            bridge.expand_model_ids('m-{a,b}-{c,d}')
        for malformed in ('gemini-{4-hydrogen,}-medium', 'm-{,a}', 'm-{a,,b}', 'm-{a b,c}', 'm-{a,a}', 'm-{a,b', 'm-a,b}',
                          'm-{a,{b}}', 'm-{}'):
            with self.assertRaises(bridge.Failure, msg=malformed):
                bridge.expand_model_ids(malformed)
        self.assertEqual(['glm-5.3[1m]'], bridge.expand_model_ids('glm-5.3[1m]'))
        self.assertEqual(['claude-opus-5-5-*'], bridge.expand_model_ids('claude-opus-5-5-*'))
        self.assertEqual(['m-a', 'm-b'], bridge.expand_model_ids('m-{ a , b }'))

    def test_explicit_only_variants_and_xhigh_tier(self):
        braced, plain = 'gemini-4-hydrogen-{low,medium,high,xhigh}', 'gpt-6.1-sol'
        self.assertEqual([True, False, False, True],
                         [bridge.explicit_only_variant(braced, m) for m in bridge.expand_model_ids(braced)])
        self.assertFalse(bridge.explicit_only_variant(plain, plain))
        entry = dict(cli='agy', role='fallback')
        self.assertEqual('complex', bridge.selection_tier(entry, 'gemini-4-hydrogen-xhigh'))
        self.assertEqual('complex', bridge.selection_tier(entry, 'gemini-4-hydrogen-high'))
        self.assertEqual('intermediate', bridge.selection_tier(entry, 'gemini-4-hydrogen-medium'))
        self.assertEqual('intermediate', bridge.selection_tier(entry, 'gemini-4-hydrogen-low'))

    def test_hydrogen_map_entry_and_all_variants_are_candidates(self):
        entry = self.channels['google/gemini-4-hydrogen'][0]
        self.assertEqual(('cheap-default', 'Gemini Models', 'gemini-4-hydrogen-medium'),
                         (entry['role'], entry['quota_group'], entry['default_model']))
        self.assertNotIn('fallback_priority', entry)
        self.assertEqual('fallback', self.channels['google/gemini-3.8-flash'][0]['role'])
        self.assertNotIn('default_model', self.channels['google/gemini-4-argon'][0])
        self.assertEqual(2, self.channels['google/gemini-3.8-flash'][0]['fallback_priority'])
        usage = bridge.parse_usage(self.agy_usage())
        models = [c['model'] for c in bridge.selection_candidates(self.data, self.channels, usage) if 'hydrogen' in c['model']]
        self.assertEqual(['gemini-4-hydrogen-' + v for v in ('low', 'medium', 'high', 'xhigh')], models)

    def test_prefer_hydrogen_variants_accepted_while_argon_exhausted(self):
        self.add_hydrogen_row()
        for variant in ('high', 'xhigh', 'low'):
            with self.subTest(variant=variant):
                result = self.select('review', self.agy_usage(), '--prefer', 'agy:gemini-4-hydrogen-' + variant)
                self.assertEqual('gemini-4-hydrogen-' + variant, result['executor']['model'])
        code, out, err = self.run_cli('block', 'agy:gemini-4-hydrogen-xhigh', '--until', '2026-11-06T12:00:00Z', '--reason', 'quota reached')
        self.assertEqual(0, code, err)

    def test_hydrogen_is_the_automatic_primary_when_argon_exhausted(self):
        self.add_hydrogen_row()
        raw = self.agy_usage()
        # complex: Argon agotado; Neon-high sigue siendo serio y gana automático (Hydrogen queda para daily)
        for task, expected, degraded in [('intermediate', 'gemini-4-hydrogen-medium', False),
                                         ('complex', 'gemini-4-neon-high', False)]:
            with self.subTest(task=task):
                result = self.select(task, raw)
                self.assertEqual(expected, result['executor']['model'])
                self.assertEqual('cheap-default', result['executor']['role'])
                self.assertFalse(any('fallback' in w for w in result['warnings']))
                self.assertEqual(degraded, any(w.startswith('ningún modelo de nivel serio') for w in result['warnings']))
                rejected = {r['channel']: r['reason'] for r in result['rejected']}
                self.assertNotIn('agy:gemini-4-hydrogen-low', result['executor']['cli'] + ':' + result['executor']['model'])
                self.assertIn('preferencia de modelo explícita', rejected['agy:gemini-4-hydrogen-low'])
                self.assertIn('preferencia de modelo explícita', rejected['agy:gemini-4-hydrogen-xhigh'])
        review = self.select('review', raw)
        self.assertEqual('gemini-4-hydrogen-medium', review['executor']['model'])

    def test_flash_is_used_when_both_agy_primaries_are_unusable(self):
        self.add_hydrogen_row()
        raw = self.agy_usage()
        # Hydrogen bloqueado: Neon-medium es el otro cheap-default; Flash solo cuando ambos primarios fallan.
        self.run_cli('block', 'agy:gemini-4-hydrogen-medium', '--until', '2026-11-06T12:00:00Z', '--reason', 'quota reached')
        self.assertEqual('gemini-4-neon-medium', self.select('intermediate', raw)['executor']['model'])
        self.run_cli('block', 'agy:gemini-4-neon-medium', '--until', '2026-11-06T12:00:00Z', '--reason', 'quota reached')
        self.assertEqual('gemini-3.8-flash-medium', self.select('intermediate', raw)['executor']['model'])
        self.run_cli('unblock', 'agy:gemini-4-neon-medium')
        self.run_cli('unblock', 'agy:gemini-4-hydrogen-medium')
        # Flash readiness needs every agy primary of the daily tier unusable. Argon is serious-tier now, so its quota is irrelevant.
        usage = bridge.parse_usage(raw)
        args = type('A', (), dict(host='mac', claude_mode='subagent', justify=None, prefer=None, task_class='intermediate'))()
        for argon_status in ('exhausted', 'available'):
            for hydrogen_status, neon_status, flash_ready in (
                    ('blocked', 'available', False), ('available', 'available', False),
                    ('blocked', 'blocked', True)):
                with self.subTest(argon=argon_status, hydrogen=hydrogen_status, neon=neon_status):
                    candidates = bridge.selection_candidates(self.data, self.channels, usage)
                    for c in candidates:
                        if c['model'] == 'gemini-4-hydrogen-medium':
                            c.update(quota_status=hydrogen_status, used_pct=None if hydrogen_status == 'blocked' else 0)
                        if c['model'] == 'gemini-4-neon-medium':
                            c.update(quota_status=neon_status, used_pct=None if neon_status == 'blocked' else 0)
                        if c['model'] == 'gemini-4-argon-high':
                            c.update(quota_status=argon_status, used_pct=100 if argon_status == 'exhausted' else 0)
                    candidates = bridge.selection_context(candidates, args)
                    flash = next(c for c in candidates if c['model'] == 'gemini-3.8-flash-medium')
                    self.assertEqual(flash_ready, bool(flash['fallback_ready']))

    def test_neon_high_ranks_argon_by_capability_with_no_history(self):
        self.add_neon_row(output=6.0, input_=1.0)
        self.add_hydrogen_row()
        self.set_capability(argon=55, neon=60)
        result = self.select('complex', self.serious_usage(argon=10, gemini=10, claude=90, codex=90, cursor=None))
        self.assertEqual('gemini-4-neon-high', result['executor']['model'])
        self.assertEqual(60, result['executor']['capability'])
        self.set_capability(argon=65, neon=60)
        self.assertEqual('gemini-4-argon-high', self.select('complex', self.serious_usage(argon=10, gemini=10,
                                 claude=90, codex=90, cursor=None))['executor']['model'])

    def test_neon_medium_is_automatic_intermediate_candidate(self):
        self.add_hydrogen_row()
        raw = self.agy_usage('agy-usage-argon-available.json')
        usage = bridge.parse_usage(raw)
        candidates = bridge.selection_candidates(self.data, self.channels, usage)
        neon = next(c for c in candidates if c['model'] == 'gemini-4-neon-medium')
        self.assertEqual(('cheap-default', 'intermediate', False), (neon['role'], neon['tier'], neon['explicit_only']))
        self.assertFalse(bridge.candidate_blocks(neon, 'intermediate', 'mac'))
        self.run_cli('block', 'agy:gemini-4-hydrogen-medium', '--until', '2026-11-06T12:00:00Z', '--reason', 'quota reached')
        self.assertEqual('gemini-4-neon-medium', self.select('intermediate', raw)['executor']['model'])
        self.run_cli('unblock', 'agy:gemini-4-hydrogen-medium')

    def test_orchestrator_ids_require_explicit_preference(self):
        raw = self.agy_usage()
        result = self.select('intermediate', raw)
        for model in ('gemini-pro-orchestrator-neon', 'gemini-pro-orchestrator-argon', 'gemini-pro-orchestrator'):
            self.assertNotEqual(model, result['executor']['model'])
            reasons = {r['channel']: r['reason'] for r in result['rejected']}
            self.assertIn('candidate', reasons['agy:' + model])

    def test_prefer_neon_xhigh_is_accepted(self):
        self.add_neon_row()
        result = self.select('complex', self.agy_usage(), '--prefer', 'agy:gemini-4-neon-xhigh')
        self.assertEqual('gemini-4-neon-xhigh', result['executor']['model'])
        self.assertFalse(any('protegido' in w for w in result['warnings']))

    def test_argon_available_is_serious_only_hydrogen_is_daily(self):
        self.add_hydrogen_row()
        raw = self.agy_usage('agy-usage-argon-available.json')  # agy only: every other channel is unmeasured
        for task, expected in [('intermediate', 'gemini-4-hydrogen-medium'), ('complex', 'gemini-4-argon-high'),
                               ('review', 'gemini-4-hydrogen-medium')]:
            with self.subTest(task=task):
                result = self.select(task, raw)
                self.assertEqual(expected, result['executor']['model'])
                self.assertEqual('cheap-default', result['executor']['role'])
                self.assertFalse(any('fallback' in w for w in result['warnings']))
                self.assertFalse(any(w.startswith('ningún modelo de nivel serio') for w in result['warnings']))
                reasons = {r['channel']: r['reason'] for r in result['rejected']}
                self.assertIn('requiere preferencia explícita', reasons['agy:gemini-3.8-flash-medium'])
                if task != 'complex':  # Argon has quota and is the only other agy model, but is never spent on daily tasks
                    self.assertIn('fuera del escalón intermediate', reasons['agy:gemini-4-argon-high'])
                    self.assertIn('fuera del escalón intermediate', reasons['agy:gemini-4-argon-medium'])

    def test_gemini_models_exhausted_proposes_neither_fallback_and_says_why(self):
        self.add_hydrogen_row()
        result = self.select('intermediate', self.agy_usage('agy-usage-gemini-exhausted.json'))
        self.assertIsNone(result['executor'])
        reasons = {r['channel']: r['reason'] for r in result['rejected']}
        for model in ('gemini-4-hydrogen-medium', 'gemini-3.8-flash-medium'):
            self.assertIn('agotado hasta 2026-11-14', reasons['agy:' + model])
        self.assertIn('requiere preferencia explícita', reasons['agy:gemini-3.8-flash-medium'])
        self.assertNotIn('requiere preferencia explícita', reasons['agy:gemini-4-hydrogen-medium'])
        code, out, err = self.run_cli('select', '--class', 'intermediate', '--usage',
                                      str(FIXTURES / 'agy-usage-gemini-exhausted.json'),
                                      '--prefer', 'agy:gemini-4-hydrogen-high')
        self.assertEqual(2, code)
        self.assertIn('agotado hasta 2026-11-14', err)
        self.assertNotIn('Ejecutor:', out)

    def test_prefer_hydrogen_does_not_bypass_reviewer_independence_or_unknown_quota(self):
        self.add_hydrogen_row()
        result = self.select('review', self.agy_usage(), '--executor', 'agy:gemini-4-hydrogen-high')
        self.assertEqual('agy', result['executor']['agent'])
        self.assertIsNone(result['reviewer'])
        raw = fixture('agy-usage.json')
        raw['agy']['windows'] = [w for w in raw['agy']['windows'] if w['group'] != 'Gemini Models']
        result = self.select('intermediate', json.dumps(raw), '--prefer', 'agy:gemini-4-hydrogen-medium')
        self.assertIsNone(result['executor']['used_pct'])
        self.assertTrue(any('preferencia explícita' in w for w in result['warnings']))
        self.seed()
        auto = self.select('intermediate', json.dumps(raw))
        self.assertIsNone(auto['executor'])

    def test_ours_and_show_work_for_hydrogen(self):
        self.add_hydrogen_row()
        self.seed()
        code, out, err = self.run_cli('--json', 'ours', '--no-sync')
        self.assertEqual(0, code, err)
        row = next(r for r in json.loads(out) if r['id'] == 'google/gemini-4-hydrogen')
        self.assertIn('agy:gemini-4-hydrogen-{low,medium,high,xhigh}', row['canal'])
        code, out, err = self.run_cli('show', 'gemini-4-hydrogen')
        self.assertEqual(0, code, err)
        self.assertIn('google/gemini-4-hydrogen', out)

    def test_round6_active_block_keeps_latest_existing_reset(self):
        until='2026-11-06T12:00:00Z'
        for status in ('blocked','exhausted'):
            for provider_reset,expected in [(None,until),('2026-11-07T12:00:00Z','2026-11-07T12:00:00Z'),
                                            ('2026-11-06T06:00:00Z',until)]:
                with self.subTest(status=status,provider_reset=provider_reset):
                    c=dict(cli='codex',model='gpt-6.1-sol',quota_status=status,
                           quota_resets_at=provider_reset,quota_reason='provider lock')
                    blocks={'codex:gpt-6.1-sol':dict(until=until,reason='quota reached')}
                    actual=bridge.apply_blocks([c],{},blocks)[0]
                    self.assertEqual(bridge.stamp(expected),bridge.stamp(actual['quota_resets_at']))
                    self.assertIn('provider lock',actual['quota_reason'])
                    self.assertIn('quota reached',actual['quota_reason'])

    def test_round6_no_reset_reports_remeasurement_without_inventing_date(self):
        for status in ('blocked','exhausted'):
            reason=bridge.quota_block_reason(dict(quota_status=status,quota_resets_at=None))
            self.assertIn('sin fecha de reinicio: volver a medir',reason)
            self.assertNotIn('hasta',reason)

    def test_export_wrapped_and_static(self):
        before = copy.deepcopy(self.payload)
        self.assertEqual(15, len(bridge.dataset(self.payload)['models']))
        self.assertEqual(len(self.payload['dataset']['scores']), len(bridge.dataset(self.data)['scores']))
        self.assertGreater(len(bridge.dataset(self.data)['scores']), 100)
        self.assertEqual(self.payload, before)
        for invalid in ([], {}, {'generatedAt': 'date', 'models': {}, 'scores': [], 'sources': []}):
            with self.assertRaises(ValueError):
                bridge.dataset(invalid)

    def test_duplicate_newest_then_maximum_and_no_mutation(self):
        rows = [dict(modelId='a', metric='m', value=value, observedAt=date)
                for date, value in [('2026-10-01', 99), ('2026-11-01', 3),
                                    ('2026-11-01', 7), ('2026-11-01', 4)]]
        before = copy.deepcopy(rows)
        for order in (rows, list(reversed(rows))):
            self.assertEqual(7, bridge.select_metrics({'scores': order})[('a', 'm')]['value'])
        self.assertEqual(before, rows)

    def test_duplicate_timezone_instants(self):
        rows = [dict(modelId='a', metric='m', value=value, observedAt=date)
                for date, value in [('2026-11-01T10:00:00Z', 2),
                                    ('2026-11-01T06:00:00-04:00', 5)]]
        self.assertEqual(5, bridge.select_metrics({'scores': rows})[('a', 'm')]['value'])

    def test_ours_one_row_per_map_sorted_missing_and_avoid(self):
        channels = dict(self.channels, missing=[dict(cli='test', id='x', role='candidate')])
        pos_id, zero_id, miss_id = 'sort/pos-agentic', 'sort/zero-agentic', 'sort/miss-agentic'
        for mid, metrics in ((pos_id, {'livebench_long_agentic': 80}), (zero_id, {'livebench_long_agentic': 0}), (miss_id, {})):
            channels[mid] = [dict(cli='test', id='x', role='candidate')]
            self.data['models'].append(dict(id=mid, name=mid))
            for metric, value in metrics.items():
                self.data['scores'].append(dict(modelId=mid, source='test', metric=metric, value=value,
                                                unit='x', observedAt='2026-11-20', sourceUrl='x'))
        rows = bridge.ours_rows(self.data, channels)
        self.assertEqual(set(channels), {r['id'] for r in rows})
        order = [r['id'] for r in rows if r['id'] in (pos_id, zero_id, miss_id)]
        self.assertEqual([pos_id, zero_id, miss_id], order)
        self.assertEqual({}, next(r for r in rows if r['id'] == 'missing')['metrics'])
        self.assertIn('(cursor:claude-opus-5-5-* avoid)',
                      next(r for r in rows if r['id'] == 'anthropic/claude-opus-5.5')['canal'])

    def test_top_coding_and_terminal_use_new_metric_spellings(self):
        mid = 'test/bridge-new-metrics-only'
        self.data['models'].append(dict(id=mid, name='fixture new metrics', openWeights=True))
        observed = '2026-11-20'
        for metric, value in (('livebench_coding', 88.5), ('aa_terminal_bench_4', 0.42)):
            self.data['scores'].append(dict(modelId=mid, source='test', metric=metric, value=value,
                                            unit='x', observedAt=observed, sourceUrl='x'))
        channels = dict(self.channels, **{mid: [dict(cli='test', id='x', role='candidate')]})
        coding = bridge.top_rows(self.data, channels, 'coding', only_ours=True)
        terminal = bridge.top_rows(self.data, channels, 'terminal', only_ours=True)
        self.assertIn(mid, [r['id'] for r in coding])
        self.assertIn(mid, [r['id'] for r in terminal])

    def test_show_default_includes_livebench_long_agentic(self):
        mid = 'test/show-agentic-only'
        self.data['models'].append(dict(id=mid, name='agentic only', openWeights=True))
        self.data['scores'].append(dict(modelId=mid, source='test', metric='livebench_long_agentic', value=71.0,
                                        unit='x', observedAt='2026-11-20', sourceUrl='x'))
        channels = dict(self.channels, **{mid: [dict(cli='test', id='x', role='candidate')]})
        shown = bridge.find_model(self.data, channels, mid)
        self.assertEqual({'livebench_long_agentic': 71.0}, shown['metrics'])

    def test_top_all_categories_filters_and_limits(self):
        subset = {'openai/gpt-6.1-sol': self.channels['openai/gpt-6.1-sol']}
        for category in bridge.CATEGORIES:
            rows = bridge.top_rows(self.data, subset, category, limit=2)
            self.assertLessEqual(len(rows), 2)
            self.assertEqual(sorted([r['value'] for r in rows], reverse=True), [r['value'] for r in rows])
            ours = bridge.top_rows(self.data, subset, category, True)
            self.assertTrue(all(r['id'] in subset for r in ours))
        with self.assertRaises(bridge.Failure) as error:
            bridge.top_rows(self.data, subset, 'unknown')
        self.assertEqual(1, error.exception.code)

    def test_recommend_fixture_query_timeout_mapping_and_raw_json(self):
        payload = fixture('recommend-agentic-maxprice.json')
        with patch.object(bridge, 'fetch', return_value=(200, {}, json.dumps(payload).encode())) as fetch:
            code, output, error = self.run_cli('recommend', 'agentic terminal work', '--max-out', '12',
                                               '--min-ctx', '100000', '--open-weights', '--top', '5')
        self.assertEqual((0, ''), (code, error))
        url, timeout, headers = fetch.call_args.args
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertEqual(30, timeout)
        self.assertEqual(['12.0'], query['max_output_price_per_m'])
        self.assertEqual(['100000'], query['min_context_tokens'])
        self.assertEqual(['true'], query['open_weights_only'])
        self.assertEqual(['5'], query['top_k'])
        self.assertEqual(['agentic terminal work'], query['task'])
        self.assertIn('codex:gpt-6.1-sol', output)
        self.assertIn(payload['recommendations'][0]['why'], output)
        self.assertTrue(output.rstrip().endswith(bridge.attribution(payload['data_date'])))
        with patch.object(bridge, 'fetch', return_value=(200, {}, json.dumps(payload).encode())):
            code, output, error = self.run_cli('--json', 'recommend', 'coding')
        self.assertEqual(payload, json.loads(output))
        self.assertEqual(0, code)

    def test_recommend_coding_fixture_and_unmapped(self):
        payload = fixture('recommend-coding.json')
        with patch.object(bridge, 'fetch', return_value=(200, {}, json.dumps(payload).encode())):
            code, output, error = self.run_cli('recommend', 'coding')
        self.assertEqual(0, code)
        self.assertIn('Vibe Coding Index', output)
        self.assertEqual('-', bridge.recommendation_channels('unknown', self.channels))

    def test_recommend_http_422_detail(self):
        exc = urllib.error.HTTPError('url', 422, 'Invalid', {},
                                      io.BytesIO(json.dumps(fixture('recommend-422.json')).encode()))
        with patch.object(bridge, 'fetch', side_effect=exc):
            code, output, error = self.run_cli('recommend', 'coding')
        self.assertEqual(1, code)
        self.assertIn('Field required', error)
        self.assertIn('task', error)

    def test_http_429_retry_after(self):
        exc = urllib.error.HTTPError('url', 429, 'Too many requests', {'Retry-After': '3600'}, None)
        with patch.object(bridge, 'fetch', side_effect=exc):
            code, output, error = self.run_cli('recommend', 'coding')
        self.assertEqual(2, code)
        self.assertIn('Retry-After 3600', error)

    def test_recommend_network_timeout_http_and_bad_json(self):
        for exc in (socket.timeout('timed out'), urllib.error.URLError('offline'),
                    urllib.error.HTTPError('url', 503, 'Unavailable', {}, None)):
            with self.subTest(exc=exc), patch.object(bridge, 'fetch', side_effect=exc):
                code, output, error = self.run_cli('recommend', 'coding')
                self.assertEqual(2, code)
                if not isinstance(exc, urllib.error.HTTPError):
                    self.assertIn('sin red: usa `bridge-models top`', error)
        for raw in (b'bad json', b'[]', b'{"recommendations":[{}]}'):
            with patch.object(bridge, 'fetch', return_value=(200, {}, raw)):
                self.assertEqual(2, self.run_cli('recommend', 'coding')[0])

    def test_sync_success_metadata_and_fresh_skip_force(self):
        raw = json.dumps(self.data).encode()
        response = (200, {'Last-Modified': 'date', 'X-RateLimit-Remaining': '498'}, raw)
        with patch.object(bridge, 'fetch', return_value=response) as fetch:
            result = bridge.sync(self.cache, bridge.DEFAULT_BASE)
            self.assertEqual((bridge.BULK_URL, 120, {}), fetch.call_args.args)
            self.assertEqual('498', result['rateLimitRemaining'])
            self.assertEqual(len(raw), result['bytes'])
            bridge.sync(self.cache, bridge.DEFAULT_BASE)
            self.assertEqual(1, fetch.call_count)
            bridge.sync(self.cache, bridge.DEFAULT_BASE, force=True)
            self.assertEqual(2, fetch.call_count)
        self.assertEqual(self.data, bridge.cached(self.cache)[0])

    def test_sync_invalid_network_preserves_both_old_files(self):
        self.seed(30 * 3600)
        before = {p.name: p.read_bytes() for p in self.cache.iterdir()}
        for raw in (b'not json', b'{}', b'{"models":[],"sources":[],"scores":[],"generatedAt":null}'):
            with patch.object(bridge, 'fetch', return_value=(200, {}, raw)):
                self.assertEqual(2, self.run_cli('sync')[0])
            self.assertEqual(before, {p.name: p.read_bytes() for p in self.cache.iterdir()})
        with patch.object(bridge, 'fetch', side_effect=TimeoutError('timeout')):
            self.assertEqual(2, self.run_cli('sync')[0])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.cache.iterdir()})

    def test_sync_conditional_304_never_rewrites(self):
        self.seed(30 * 3600)
        export = self.cache / 'export.json'
        before = (export.read_bytes(), export.stat().st_mtime_ns)
        old_fetched = bridge.read_json(self.cache / 'meta.json')['fetchedAt']
        for response in ((304, {}, b''), urllib.error.HTTPError('url', 304, 'Not Modified', {}, None)):
            kwargs = {'side_effect': response} if isinstance(response, Exception) else {'return_value': response}
            with patch.object(bridge, 'fetch', **kwargs) as fetch:
                result = bridge.sync(self.cache, bridge.DEFAULT_BASE, force=True)
                self.assertIn('sin cambios', result['message'])
                self.assertEqual({'If-Modified-Since': 'Mon, 02 Nov 2026 20:44:35 GMT'}, fetch.call_args.args[2])
            self.assertEqual(before, (export.read_bytes(), export.stat().st_mtime_ns))
            meta = bridge.read_json(self.cache / 'meta.json')
            self.assertGreater(bridge.stamp(meta['fetchedAt']), bridge.stamp(old_fetched))
            self.assertLess(bridge.age(meta), 60)

    def test_sync_custom_base(self):
        with patch.object(bridge, 'fetch', return_value=(200, {}, json.dumps(self.data).encode())) as fetch:
            bridge.sync(self.cache, 'http://localhost:9999')
        self.assertEqual('http://localhost:9999/data/dataset.json', fetch.call_args.args[0])

    def test_atomic_replace_cleanup_and_failure_preserves_file(self):
        target = self.cache / 'target.json'
        bridge.atomic_json(target, {'version': 1})
        replace = bridge.os.replace
        def check(source, destination):
            self.assertEqual({'version': 1}, bridge.read_json(target))
            self.assertEqual(target.parent, Path(source).parent)
            self.assertEqual({'version': 2}, bridge.read_json(Path(source)))
            replace(source, destination)
        with patch.object(bridge.os, 'replace', side_effect=check):
            bridge.atomic_json(target, {'version': 2})
        with patch.object(bridge.os, 'replace', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError):
                bridge.atomic_json(target, {'version': 3})
        self.assertEqual({'version': 2}, bridge.read_json(target))
        self.assertEqual([target], list(self.cache.iterdir()))

    def test_auto_sync_absent_stale_no_sync_and_fresh(self):
        raw = json.dumps(self.data).encode()
        for command in (('ours',), ('top', 'terminal', '--ours')):
            for age in (None, 25 * 3600, 23 * 3600):
                if age is None:
                    for path in self.cache.glob('*'):
                        path.unlink()
                else:
                    self.seed(age)
                with patch.object(bridge, 'fetch', return_value=(200, {}, raw)) as fetch:
                    self.assertEqual(0, self.run_cli(*command)[0])
                    self.assertEqual(0 if age == 23 * 3600 else 1, fetch.call_count)
            self.seed(25 * 3600)
            with patch.object(bridge, 'fetch', side_effect=AssertionError('must stay offline')):
                self.assertEqual(0, self.run_cli(*command, '--no-sync')[0])
        for path in self.cache.iterdir():
            path.unlink()
        self.assertEqual(3, self.run_cli('ours', '--no-sync')[0])

    def test_auto_sync_failure_does_not_silently_use_old_cache(self):
        self.seed(30 * 3600)
        with patch.object(bridge, 'fetch', side_effect=TimeoutError('timeout')):
            self.assertEqual(2, self.run_cli('ours')[0])
        self.assertEqual(0, self.run_cli('ours', '--no-sync')[0])

    def test_show_status_never_sync_missing_ambiguous_all(self):
        self.assertEqual(3, self.run_cli('status')[0])
        self.assertEqual(3, self.run_cli('show', 'sol')[0])
        self.seed(30 * 3600)
        code, output, error = self.run_cli('show', 'gpt-6.1-sol')
        self.assertEqual(0, code)
        self.assertIn('knowledgeCutoff', output)
        self.assertEqual(1, self.run_cli('show', 'gpt')[0])
        self.assertIn('openai/gpt-6.1-sol', self.run_cli('show', 'gpt')[2])
        self.assertEqual(1, self.run_cli('show', 'nonexistent')[0])
        default = bridge.find_model(self.data, self.channels, 'gpt-6.1-sol')
        all_rows = bridge.find_model(self.data, self.channels, 'gpt-6.1-sol', True)
        self.assertGreater(len(all_rows['metrics']), len(default['metrics']))
        status = json.loads(self.run_cli('status', '--json')[1])
        self.assertEqual(len(set(self.channels) - {m['id'] for m in self.data['models']}), status['missingCount'])
        self.assertEqual('499', status['rateLimitRemaining'])
        self.assertIn('channels', status)

    def test_show_exact_short_id_wins_over_pro_variant(self):
        extra = dict(next(m for m in self.data['models'] if m['id'] == 'openai/gpt-6.1-sol'),
                     id='openai/gpt-6.1-sol-pro', name='Sol Pro')
        data = dict(self.data, models=[extra, *self.data['models']])
        result = bridge.find_model(data, self.channels, 'gpt-6.1-sol')
        self.assertEqual('openai/gpt-6.1-sol', result['id'])

    def test_argument_codes_and_json_placement(self):
        for args in ([], ['nonsense'], ['top', 'nonsense'], ['recommend', 'x', '--top', '11'],
                     ['recommend', 'x', '--max-out', 'nan'], ['top', 'coding', '--top', '0']):
            self.assertEqual(1, self.run_cli(*args)[0], args)
        self.seed()
        before = json.loads(self.run_cli('--json', 'ours', '--no-sync')[1])
        after = json.loads(self.run_cli('ours', '--no-sync', '--json')[1])
        self.assertEqual(before, after)

    def test_real_script_path_resolves_symlink_channels(self):
        link = Path(self.temp.name) / 'bridge-models'
        link.symlink_to(HERE / 'bridge-models')
        with patch.dict(os.environ, {}, clear=True), patch.object(bridge, '__file__', str(link)):
            self.assertEqual(HERE / 'model-channels.json', bridge.locations()[2])

    def test_fetch_user_agent(self):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value = response
        response.status, response.headers = 200, {'X-RateLimit-Remaining': '497'}
        response.read.return_value = b'{}'
        with patch.object(bridge.urllib.request, 'urlopen', return_value=response) as open_url:
            self.assertEqual((200, response.headers, b'{}'), bridge.fetch('https://example.invalid', 120))
        request = open_url.call_args.args[0]
        self.assertEqual(bridge.USER_AGENT, request.get_header('User-agent'))
        self.assertEqual(120, open_url.call_args.kwargs['timeout'])


class LocalTests(unittest.TestCase):
    # Reuse the offline harness; keep the original 22 tests in their own class.
    setUp = BridgeModelsTests.setUp
    seed = BridgeModelsTests.seed
    run_cli = BridgeModelsTests.run_cli
    def config(self):
        return bridge.load_local(HERE / 'model-channels.json')

    def local_seed(self):
        self.payload = fixture('export-openweights-fixture.json')
        self.data = bridge.dataset(self.payload)
        self.seed()
        bridge.atomic_json(self.cache / 'ollama-local.json', dict(
            fixture('ollama-local-api-tags.json'), fetchedAt=bridge.now(),
            host=self.config()['ollama_host']))

    def test_params_names(self):
        for name, expected in [('x/Model-27B', (27e9, None)),
                               ('gemma-4-26B-A4B-it', (26e9, 4e9)),
                               ('Mistral-Large-4-1T-A52B', (1e12, 52e9)),
                               ('unknown-3.8', (None, None))]:
            self.assertEqual(expected, bridge.name_params(name))

    def test_params_hf(self):
        qwen = fixture('hf-model-qwen3.8-27b.json')
        before = copy.deepcopy(qwen)
        self.assertEqual(qwen['safetensors']['total'], bridge.hf_params(qwen, qwen['id'])[0])
        gemma = fixture('hf-model-gemma-4-26b-a4b.json')
        self.assertEqual(4e9, bridge.hf_params(gemma, gemma['id'])[1])
        mistral = fixture('hf-model-mistral-large-4-1t.json')
        self.assertEqual((1e12, 52e9), bridge.hf_params(mistral, mistral['id']))
        self.assertEqual(before, qwen)

    def test_calibrated_weights_and_runtime(self):
        for params, quant, gb in [(27.3e9, 'Q6_K', 23.4), (31e9, 'Q4_K_M', 19.9),
                                  (20.9e9, 'MXFP4', 13.8), (32.8e9, 'Q4_K_M', 19.9)]:
            self.assertLess(abs(bridge.weight_gb(params, quant) / gb - 1), .10)
        self.assertEqual(8.5, bridge.BPW['Q8_0'])
        self.assertEqual(16, bridge.BPW['F16'])
        self.assertAlmostEqual(bridge.weight_gb(27e9, 'Q4_K_M') * 1.15 + 1,
                               bridge.memory_gb(27e9, 'Q4_K_M'))

    def test_fit_three_cases_and_unknown(self):
        cfg = self.config()
        self.assertEqual('gpu', bridge.fit(20, cfg))
        self.assertEqual('gpu+ram', bridge.fit(60, cfg))
        self.assertEqual('no', bridge.fit(100, cfg))
        self.assertEqual('?', bridge.fit(None, cfg))
        self.assertEqual('gpu', bridge.fit(43.2, cfg))
        self.assertEqual('gpu+ram', bridge.fit(88.8, cfg))
        self.assertEqual('no', bridge.fit(88.80001, cfg))

    def test_ollama_names_overrides_and_null(self):
        cfg = self.config()
        for mid, expected in [('qwen/qwen3.8-27b', ['qwen3.8:27b']),
                              ('google/gemma-4-31b-it', ['gemma4:31b']),
                              ('openai/gpt-oss-20b', ['gpt-oss:20b']),
                              ('z-ai/glm-5.3-flash', [])]:
            self.assertEqual(expected, bridge.ollama_names(dict(id=mid), cfg))
        cfg = dict(cfg, ollama_name_overrides={})
        self.assertEqual(['gemma4:26b'],
                         bridge.ollama_names(dict(id='google/gemma-4-26b-a4b-it'), cfg))

    def test_pulled_matching_cloud_size_and_family(self):
        models = bridge.pulled_models(fixture('ollama-local-api-tags.json'))
        self.assertTrue(all(':cloud' not in r['name'] and r['size'] > 0 for r in models))
        row = dict(id='qwen/qwen3.8-27b', huggingFaceId='Qwen/Qwen3.8-27B')
        found = bridge.match_pulled(row, 27.8e9, models)
        self.assertIsNotNone(found)
        self.assertIn('qwen', found['name'].lower())
        self.assertIsNone(bridge.match_pulled(dict(id='other/model-27b'), 27.8e9, models))
        self.assertIsNone(bridge.match_pulled(row, 70e9, models))

    def test_gguf_rejects_other_model_prefix(self):
        results = [dict(id='unsloth/GLM-5.3-Flash-GGUF', tags=['base_model:zai-org/GLM-5.3-Flash']),
                   dict(id='unsloth/GLM-5.3-GGUF'),
                   dict(id='other/GLM-5.3-Flash-GGUF')]
        self.assertEqual(['unsloth/GLM-5.3-GGUF'], bridge.matching_gguf_repos(results, 'zai-org/GLM-5.3'))
        qwen = fixture('hf-gguf-search-qwen3.8-27b.json')
        self.assertEqual('unsloth/Qwen3.8-27B-GGUF',
                         bridge.matching_gguf_repos(qwen, 'Qwen/Qwen3.8-27B')[0])

    def test_registry_200_404_and_cached(self):
        ctx = bridge.local_context(self.cache, self.config(), True)
        ctx['no_sync'] = False
        raw = json.dumps(fixture('ollama-registry-manifest-gpt-oss-20b.json')).encode()
        with patch.object(bridge, 'fetch', return_value=(200, {}, raw)) as fetch:
            entry = bridge.registry_info(ctx, 'gpt-oss:20b')
            self.assertEqual(13793422816, entry['download_bytes'])
            self.assertEqual(200, entry['status'])
            self.assertEqual(entry, bridge.registry_info(ctx, 'gpt-oss:20b'))
            self.assertEqual(1, fetch.call_count)
        exc = urllib.error.HTTPError('url', 404, 'Not Found', {}, io.BytesIO(b'not found'))
        with patch.object(bridge, 'fetch', side_effect=exc):
            self.assertEqual(404, bridge.registry_info(ctx, 'absent:latest')['status'])
        self.assertEqual(404, bridge.read_json(self.cache / 'ollama-registry.json')['absent:latest']['status'])

    def test_hf_cache_search_no_sync_and_budget(self):
        ctx = bridge.local_context(self.cache, self.config(), True)
        row = dict(id='qwen/qwen3.8-27b', huggingFaceId='Qwen/Qwen3.8-27B')
        self.assertIsNone(bridge.hf_info(ctx, row).get('gguf_repos'))
        ctx['no_sync'] = False
        responses = [(200, {}, json.dumps(fixture(n)).encode()) for n in
                     ('hf-model-qwen3.8-27b.json', 'hf-gguf-search-qwen3.8-27b.json')]
        with patch.object(bridge, 'fetch', side_effect=responses) as fetch:
            info = bridge.hf_info(ctx, row)
            self.assertEqual(2, fetch.call_count)
            self.assertEqual(27781427952, info['params_total'])
            self.assertLessEqual(len(info['gguf_repos']), 3)
            self.assertEqual(info, bridge.hf_info(ctx, row))
        ctx['hf_count'] = 120
        with patch.object(bridge, 'fetch', side_effect=AssertionError('budget exceeded')):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                info = bridge.hf_info(ctx, dict(id='test/unknown', huggingFaceId='test/unknown'), include_gguf=False)
            self.assertIsNone(info['gguf_repos'])
            self.assertIn('120', err.getvalue())
        ctx['registry_count'] = 30
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertIsNone(bridge.registry_info(ctx, 'unknown:latest'))
        self.assertIn('30', err.getvalue())

    def test_local_top_filter_all_sizes_and_no_network(self):
        self.local_seed()
        with patch.object(bridge, 'fetch', side_effect=AssertionError('no-sync network')):
            code, out, err = self.run_cli('top', 'coding', '--local', '--no-sync', '--json', '--top', '200')
            self.assertEqual(0, code, err)
            rows = json.loads(out)
            self.assertTrue(rows)
            self.assertTrue(all(r.get('huggingFaceId') and r['cabe'] != 'no' for r in rows))
            code, out, err = self.run_cli('top', 'coding', '--local', '--no-sync', '--all-sizes',
                                         '--json', '--top', '200')
            self.assertEqual(0, code, err)
            all_rows = json.loads(out)
            self.assertGreater(len(all_rows), len(rows))
            self.assertTrue(any(r['cabe'] == 'no' for r in all_rows))
        self.assertEqual(sorted([r['value'] for r in rows], reverse=True), [r['value'] for r in rows])

    def test_ollama_down_exit_zero_no_stale_pulled(self):
        self.local_seed()
        with patch.object(bridge, 'fetch', side_effect=TimeoutError('offline')):
            code, out, err = self.run_cli('top', 'coding', '--local', '--all-sizes', '--top', '1')
            # The fresh snapshot is valid; force expiry for the failure case.
            snapshot = bridge.read_json(self.cache / 'ollama-local.json')
            bridge.atomic_json(self.cache / 'ollama-local.json', dict(snapshot, fetchedAt='2000-01-01'))
            code, out, err = self.run_cli('top', 'coding', '--local', '--all-sizes', '--top', '1')
        self.assertEqual(0, code, err)
        self.assertNotIn('pulled:', out)
        self.assertIn('Ollama', err)

    def test_local_recommend_query_and_why_first_fit(self):
        self.local_seed()
        models = [dict(model='Large', slug='large-1000b', category_score=99, open_weights=True, why='too big'),
                  dict(model='Small', slug='qwen3-8-27b', category_score=80, open_weights=True, why='fits')]
        payload = dict(recommendations=models, data_date='today')
        with patch.object(bridge, 'fetch', return_value=(200, {}, json.dumps(payload).encode())) as fetch:
            code, out, err = self.run_cli('recommend', 'coding', '--local', '--no-sync', '--top', '1')
        self.assertEqual(0, code, err)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(fetch.call_args.args[0]).query)
        self.assertEqual(['true'], query['open_weights_only'])
        self.assertEqual(['10'], query['top_k'])
        self.assertIn('fits', out)
        self.assertNotIn('too big', out)

    def test_local_config_host_flags_status_show(self):
        self.local_seed()
        with patch.dict(os.environ, OLLAMA_HOST='http://example.invalid:11434'):
            self.assertEqual('http://example.invalid:11434', self.config()['ollama_host'])
        cfg = bridge.local_options(self.config(), bridge.parser().parse_args(
            ['top', 'coding', '--local', '--vram', '24', '--ram', '32']))
        self.assertEqual([24], cfg['vram_gb'])
        self.assertEqual(32, cfg['ram_gb'])
        with patch.object(bridge, 'fetch', side_effect=TimeoutError('offline')):
            code, out, err = self.run_cli('show', 'qwen3.8-27b')
            self.assertEqual(0, code, err)
            self.assertIn('Q4/Q8 GB', out)
            code, out, err = self.run_cli('status', '--json')
            self.assertEqual(0, code, err)
            self.assertIn('local', json.loads(out))


    def test_actual_hf_and_registry_budgets(self):
        ctx = bridge.local_context(self.cache, self.config())
        def response(url, timeout, headers=None):
            if 'registry.ollama' in url:
                return 404, {}, b''
            return 200, {}, b'[]' if '?' in url else b'{"safetensors":{"total":3000000000}}'
        with patch.object(bridge, 'fetch', side_effect=response) as fetch:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                for i in range(125):
                    bridge.hf_info(ctx, dict(id=f'test/model-{i}', huggingFaceId=f'test/model-{i}'))
                for i in range(35):
                    bridge.registry_info(ctx, f'absent{i}:latest')
            hf = [c for c in fetch.call_args_list if 'huggingface.co' in c.args[0]]
            registry = [c for c in fetch.call_args_list if 'registry.ollama' in c.args[0]]
        self.assertEqual((160, 30), (len(hf), len(registry)))
        self.assertEqual((120, 40), (ctx['hf_count'], ctx['gguf_count']))
        self.assertIn('40', err.getvalue())
        self.assertIn('120', err.getvalue())
        self.assertIn('30', err.getvalue())

    def test_expiry_refresh_and_no_sync_keeps_stale(self):
        ctx = bridge.local_context(self.cache, self.config(), True)
        row = dict(id='qwen/qwen3.8-27b', huggingFaceId='Qwen/Qwen3.8-27B')
        old = dict(params_total=27e9, params_active=None, gguf_repos=[], fetchedAt='2000-01-01')
        ctx['hf'][row['huggingFaceId']] = old
        self.assertFalse(bridge.fresh(old, 7 * 86400))
        self.assertEqual(old, bridge.hf_info(ctx, row))
        ctx['no_sync'] = False
        raw = json.dumps(fixture('hf-model-qwen3.8-27b.json')).encode()
        with patch.object(bridge, 'fetch', side_effect=[(200, {}, raw), (200, {}, b'[]')]):
            self.assertEqual(27781427952, bridge.hf_info(ctx, row)['params_total'])
        before = copy.deepcopy(row)
        with patch.object(bridge, 'fetch', return_value=(404, {}, b'')):
            annotated = bridge.local_annotation(ctx, row, [])
        self.assertEqual(before, row)
        self.assertEqual('no', annotated['gguf'])
        self.assertEqual('-', annotated['ollama'])

    def test_hf_only_for_shortlist_and_empty_results(self):
        self.local_seed()
        ctx = bridge.local_context(self.cache, self.config(), True)
        rows = [dict(id=f'test/m-{i}b', huggingFaceId=f'test/m-{i}b', value=100-i, canal='-')
                for i in (1000, 27, 20)]
        before = copy.deepcopy(rows)
        info = dict(params_total=27e9, params_active=None, gguf_repos=None)
        with patch.object(bridge, 'hf_info', return_value=info) as hf:
            result = bridge.local_rows(rows, ctx, 1)
        self.assertEqual('test/m-20b', result[0]['id'])
        self.assertEqual(1, hf.call_count)
        self.assertEqual(before, rows)
        with patch.object(bridge, 'hf_info', side_effect=AssertionError('excluded model')):
            self.assertEqual([], bridge.local_rows(rows[:1], ctx, 1))

    def test_invalid_local_configuration_and_arguments(self):
        base = json.loads((HERE / 'model-channels.json').read_text())
        for invalid in [dict(vram_gb=[-1]), dict(ram_gb=float('inf')),
                        dict(usable_vram_fraction=1.1), dict(ollama_name_overrides=[]),
                        dict(ollama_host='file:///tmp/a')]:
            target = Path(self.temp.name) / 'channels.json'
            target.write_text(json.dumps(dict(base, local=dict(base['local'], **invalid))))
            with self.assertRaises(bridge.Failure) as failure:
                bridge.load_local(target)
            self.assertEqual(1, failure.exception.code)
        for flags in [('--vram', '24'), ('--ram', '32'), ('--all-sizes',)]:
            self.assertEqual(1, self.run_cli('top', 'coding', *flags)[0])
        for flags in [('--vram', '-1'), ('--ram', 'nan')]:
            self.assertEqual(1, self.run_cli('top', 'coding', '--local', *flags)[0])


    def test_metadata_before_gguf_only_selected_rows(self):
        ctx = bridge.local_context(self.cache, self.config(), True)
        ctx['no_sync'] = False
        rows = [dict(id='test/huge', huggingFaceId='test/huge', value=99, canal='-'),
                dict(id='test/small', huggingFaceId='test/small', value=80, canal='-')]
        urls = []
        def response(url, timeout, headers=None):
            urls.append(url)
            if '/api/tags' in url:
                return 200, {}, b'{"models":[]}'
            if 'registry.ollama' in url:
                return 404, {}, b''
            if '?' in url:
                return 200, {}, b'[]'
            total = 1000e9 if url.endswith('/huge') else 20e9
            return 200, {}, json.dumps(dict(safetensors=dict(total=total))).encode()
        with patch.object(bridge, 'fetch', side_effect=response):
            result = bridge.local_rows(rows, ctx, 1)
        self.assertEqual(['test/small'], [r['id'] for r in result])
        self.assertEqual((2, 1), (ctx['hf_count'], ctx['gguf_count']))
        self.assertFalse(any('search=huge' in u for u in urls))
        self.assertEqual(1, sum('search=small' in u for u in urls))

    def test_unknown_does_not_take_top_slot_or_change_json_list(self):
        self.local_seed()
        ctx = bridge.local_context(self.cache, self.config(), True)
        rows = [dict(id='test/unknown', huggingFaceId='test/unknown', value=99, canal='-'),
                dict(id='test/model-20b', huggingFaceId='test/model-20b', value=80, canal='-')]
        selected = bridge.local_rows(rows, ctx, 1)
        self.assertEqual(['test/model-20b'], [r['id'] for r in selected])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            bridge.local_summary(selected, ctx, 'metric')
        self.assertIn('1 modelos sin datos de tamaño (HF)', output.getvalue())
        self.assertIn('sin --no-sync o sube el límite', output.getvalue())
        selected = bridge.local_rows(rows, ctx, 1, True)
        self.assertEqual('?', selected[0]['params'])
        code, out, err = self.run_cli('top', 'terminal', '--local', '--no-sync', '--json')
        self.assertEqual((0, []), (code, json.loads(out)), err)

    def test_registry_explicit_size_no_latest_and_sanity(self):
        ctx = bridge.local_context(self.cache, self.config(), True)
        huge = dict(id='qwen/qwen3.8-2.4t-a95b', huggingFaceId='Qwen/Qwen3.8-2.4T-A95B')
        self.assertEqual(['qwen3.8:2400b'], bridge.ollama_names(huge, self.config()))
        self.assertEqual(['qwen3.8:latest'], bridge.ollama_names(dict(id='qwen/qwen3.8'), self.config()))
        info = dict(params_total=2.4e12, params_active=95e9, gguf_repos=[])
        with patch.object(bridge, 'registry_info', return_value=dict(status=404)) as registry:
            self.assertEqual('-', bridge.local_annotation(ctx, huge, [], info)['ollama'])
        self.assertEqual(['qwen3.8:2400b'], [c.args[1] for c in registry.call_args_list])
        with patch.object(bridge, 'registry_info', return_value=dict(status=200, download_bytes=16.8e9)):
            label = bridge.local_annotation(ctx, huge, [], info)['ollama']
        self.assertEqual('lib?:qwen3.8:2400b 16.8 GB (tamaño no cuadra)', label)
        for gb, prefix in [(13.793422816, 'lib:'), (100, 'lib?:')]:
            with patch.object(bridge, 'registry_info', return_value=dict(status=200, download_bytes=gb*1e9)):
                label = bridge.local_annotation(ctx, dict(id='openai/gpt-oss-20b'), [],
                           dict(params_total=20.9e9, params_active=None, gguf_repos=[]))['ollama']
            self.assertTrue(label.startswith(prefix), label)

    def test_empty_table_explains_candidates_and_nearest(self):
        self.local_seed()
        with patch.object(bridge, 'fetch', side_effect=AssertionError('offline')):
            code, out, err = self.run_cli('top', 'terminal', '--local', '--no-sync', '--top', '8')
        self.assertEqual(0, code, err)
        self.assertIn('0 de 2 candidatos open-weight con aa_terminal_bench_4', out)
        self.assertIn('48 GB (+76 GB offload)', out)
        self.assertIn('los más cercanos:', out)
        self.assertIn('Q4 ', out)
        self.assertIn('prueba --all-sizes', out)
        self.assertNotIn('0 de ', err)

    def test_pulled_variant_labels(self):
        ctx = bridge.local_context(self.cache, self.config(), True)
        row = dict(id='qwen/qwen3.8-27b', huggingFaceId='Qwen/Qwen3.8-27B')
        info = dict(params_total=27.8e9, params_active=None, gguf_repos=[])
        for name in ['huihui_ai/qwen3.8-abliterated:27b', 'qwen3.8-uncensored:27b',
                     'hf.co/author/qwen3.8:27b', 'qwen3.8:27b']:
            pulled = dict(name=name, size=23.4e9, details=dict(parameter_size='27.3B', quantization_level='Q6_K'))
            label = bridge.local_annotation(ctx, row, [pulled], info)['ollama']
            self.assertIn('pulled:' + name, label)
            self.assertEqual(name != 'qwen3.8:27b', '(variante)' in label)
            if name != 'qwen3.8:27b':
                self.assertIn(name + ' (variante)', label)

    def test_help_limits_and_functions_below_50_lines(self):
        import ast
        tree = ast.parse((HERE / 'bridge-models').read_text())
        oversized = [(n.name, n.end_lineno - n.lineno + 1) for n in ast.walk(tree)
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.end_lineno - n.lineno + 1 >= 50]
        self.assertEqual([], oversized)
        help_text = bridge.parser()._subparsers._group_actions[0].choices['top'].format_help()
        for phrase in ['120 fichas HF', '40 búsquedas GGUF', '30 manifiestos']:
            self.assertIn(phrase, ' '.join(help_text.split()))


class RegistryTests(unittest.TestCase):
    setUp = BridgeModelsTests.setUp
    seed = BridgeModelsTests.seed
    run_cli = BridgeModelsTests.run_cli

    @property
    def store(self):
        return bridge.delegations.Store()

    def call(self, *args, code=0):
        status, out, err = self.run_cli('--json', 'delegate', *args)
        self.assertEqual(code, status, (args, out, err))
        return json.loads(out)

    def opening(self, *flags, code=0):
        self.seed()
        usage = Path(self.temp.name) / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        return self.call('open', '--class', 'intermediate', '--usage', str(usage), '--no-sync', *flags, code=code)

    def record(self, key, result, *flags):
        return self.call('record', '--agent', 'codex', '--model', 'm', '--result', result, '--request-id', key,
                         '--at', '2026-11-30T09:00:00-04:00', *flags)

    def test_delegate_check_states(self):
        key = self.opening()['delegation_id']
        self.call('start', key, '--terminal', 'check-pane')
        def check_state(key, state, expected):
            before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                      for p in self.store.path.iterdir()}
            with patch.object(bridge, 'select_agents', side_effect=AssertionError('quota')), \
                 patch.object(bridge.delegations, 'maybe_sync', side_effect=AssertionError('sync')):
                for flags in ((), ('--json',)):
                    code, out, err = self.run_cli('delegate', 'check', key, *flags)
                    self.assertEqual((expected, ''), (code, err))
                    self.assertEqual(dict(delegation_id=key, state=state) if flags else '',
                                     json.loads(out) if flags else out)
            self.assertEqual(before, {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                                      for p in self.store.path.iterdir()})
        check_state(key, 'open', 0)
        check_state('unknown-id', 'unknown', 6)
        self.call('close', key, '--result', 'cancelled', '--no-sync')
        self.call('amend', key, '--result', 'accepted', '--note', 'corrected', '--no-sync')
        check_state(key, 'closed', 1)

    def test_delegate_check_unreadable(self):
        bad = self.store.path
        bad.touch()
        for flags in ((), ('--json',)):
            code, out, err = self.run_cli('delegate', 'check', 'unknown-id', *flags)
            self.assertEqual((2, ''), (code, out))
            self.assertEqual(1, len(err.splitlines()))
            self.assertIn(str(bad), err)
        self.assertEqual(b'', bad.read_bytes())

    def test_delegate_check_partial_history(self):
        key = self.opening()['delegation_id']
        own = next(iter(self.store.files().values()))
        with own.open('ab') as stream:
            stream.write(b'{broken}\n')
        denied = self.store.path / 'events-any-ffffff.jsonl'
        denied.touch(mode=0)
        self.addCleanup(denied.chmod, 0o600)
        code, out, err = self.run_cli('--json', 'delegate', 'check', key)
        self.assertEqual(0, code)
        self.assertEqual(dict(delegation_id=key, state='open'), json.loads(out))
        self.assertIn(denied.name, err)
        self.assertIn(own.name, err)
        own.chmod(0)
        self.addCleanup(own.chmod, 0o600)
        code, out, err = self.run_cli('delegate', 'check', key)
        self.assertEqual((2, '', 1), (code, out, len(err.splitlines())))

    def test_open_request_id_mode_machine_and_override(self):
        self.assertIn('--reason', self.opening('--prefer', 'codex', code=3)['error'])
        opened = self.opening('--request-id', 'ticket', '--prefer', 'codex', '--reason', 'requested',
                              '--coordinator', 'session', '--visible', '--route', 'launcher', '--task', 'unit test')
        key = opened['delegation_id']
        self.assertRegex(key, r'^d-\d{8}-mac-[0-9a-f]{6}-[0-9a-f]{8}$')
        self.assertEqual({'BRIDGE_DELEGATION_ID': key}, opened['env'])
        self.assertEqual(0o700, self.store.path.stat().st_mode & 0o777)
        machine = (self.store.path / 'machine-id').read_text().strip()
        self.assertIn(machine, key)
        log = self.store.path / f'events-{machine}.jsonl'
        before = log.read_bytes()
        self.assertEqual(opened, self.opening('--request-id', 'ticket'))
        self.assertEqual(before, log.read_bytes())
        row = self.call('show', key)
        self.assertEqual(dict(prefer='codex', reason='requested'), row['override'])
        self.assertEqual(('override', 'launcher', 'session', True, 'unit test'), tuple(row[k] for k in
                         ('selector', 'route', 'coordinator', 'visible', 'task')))
        exe = opened['executor']
        self.assertEqual(('codex', ['-m', exe['model']], 'medium', ['-c', 'model_reasoning_effort=medium']),
                         (exe['bin'], exe['model_args'], exe['effort'], exe['effort_args']))

    def test_store_with_git_ancestor(self):
        (self.store.path.parent / '.git').mkdir()
        opened = self.opening('--request-id', 'dotfiles-home')
        key = opened['delegation_id']
        self.assertIsNotNone(key)
        self.call('close', key, '--result', 'accepted', '--no-sync')
        self.assertEqual('accepted', self.call('show', key)['result'])
        self.assertIn(key, self.store.snapshot())
        with self.assertRaisesRegex(OSError, 'registro dentro de iCloud:'):
            with bridge.delegations.Store(self.store.path.parent / 'iCloud Drive' / 'registry').locked():
                pass

    def test_terminal_close_review_conflict_and_amend(self):
        key = self.opening()['delegation_id']
        self.assertEqual([key], [r['id'] for r in self.call('list', '--open')['delegations']])
        self.call('amend', key, '--result', 'accepted', '--note', 'early', code=1)
        self.call('start', key, '--terminal', 'pane-7')
        self.call('close', '--terminal', 'pane-7', '--result', 'wrong_result', '--by', 'panel',
                  '--reviewer-result', 'changes_requested')
        self.assertEqual(0, self.call('close', key, '--result', 'wrong_result')['added'])
        self.assertIn('amend', self.call('close', key, '--result', 'accepted', code=1)['error'])
        self.call('amend', key, '--result', 'accepted', '--note', 'verified')
        self.call('review', key, '--result', 'approved', '--note', 'checked')
        self.assertEqual([], self.call('list', '--open')['delegations'])
        row = self.call('show', key)
        self.assertEqual(['open', 'start', 'close', 'review', 'amend', 'review'], [e['event'] for e in row['events']])
        self.assertEqual(('wrong_result', 'panel'), (row['events'][2]['result'], row['events'][2]['by']))
        self.assertEqual('accepted', row['result'])
        self.assertEqual(['changes_requested', 'approved'], [r['result'] for r in row['reviews']])
        self.assertEqual(0.0, self.call('stats')['models'][0]['rate'])

    def test_results_exclusions_and_idempotent_record(self):
        for result in ('accepted', 'second_pass', 'model_refusal', 'premature_abandon', 'wrong_result',
                       'permission_block', 'technical_failure', 'cancelled'):
            self.assertEqual(2, self.record(result, result)['added'])
            self.assertEqual(0, self.record(result, result)['added'])
        self.record('manual', 'wrong_result', '--route', 'manual')
        self.opening()
        stats = self.call('stats')
        self.assertEqual([dict(agent='codex', model='m', failure=4, success=1, rate=4/5)], stats['models'])
        self.assertEqual(dict(permission_block=1, technical_failure=1, cancelled=1, open=1, manual=1), stats['excluded'])
        self.assertEqual({('codex', 'm'): 4/5}, bridge.delegation_history())

    def test_direct_shell_unknown_and_usage(self):
        direct = self.call('open', '--class', 'trivial', '--no-sync')
        self.assertTrue(direct['direct'])
        self.assertIsNone(direct['executor'])
        self.assertIsNone(direct['delegation_id'])
        self.assertFalse(self.store.path.exists())
        self.call('close', '--terminal', 'unknown', '--result', 'accepted', code=6)
        self.call('show', 'unknown', code=6)
        self.call('record', '--agent', 'a', code=3)
        self.call('list', '--bogus', code=3)
        self.call('open', '--class', 'intermediate', '--fallback', 'codex', code=3)
        key = self.opening('--request-id', 'shell')['delegation_id']
        for flags in ([], ['--shell']):
            code, out, err = self.run_cli('delegate', 'open', '--class', 'intermediate', '--request-id', 'shell', *flags)
            self.assertEqual(0, code, err)
            lines = out.splitlines()
            self.assertEqual('export BRIDGE_DELEGATION_ID=' + key, lines[-1])
            self.assertEqual(bool(flags), len(lines) == 1)

    def test_selection_errors_and_explicit_fallback(self):
        self.store.path.mkdir()
        with patch.object(bridge, 'select_agents', side_effect=RuntimeError('provider unavailable')):
            self.assertEqual({'error': 'provider unavailable', 'selector': 'failed'}, self.opening(code=5))
            opened = self.opening('--fallback', 'codex:gpt-6.2-sol')
        self.assertEqual(('fallback', 'gpt-6.2-sol', 'codex'),
                         (opened['selector'], opened['executor']['model'], opened['executor']['bin']))
        row = self.call('show', opened['delegation_id'])
        self.assertEqual(dict(target='codex:gpt-6.2-sol', error='provider unavailable'), row['fallback'])
        file = next(iter(self.store.files().values()))
        rows = [json.loads(line) for line in file.read_text().splitlines()]
        self.assertEqual(['select_failed', 'select_failed', 'open'], [e['event'] for e in rows])
        self.assertNotIn('id', rows[0])
        with patch.object(bridge.shutil, 'which', return_value=None), patch.object(bridge, 'bin_directories', return_value=[]):
            result = self.call('open', '--class', 'intermediate', '--no-sync', code=5)
        self.assertIn('agent-usage no disponible', result['error'])

    def test_host_detection_bin_filter_and_remote_warning(self):
        with patch.dict(os.environ, BRIDGE_MODELS_LOCAL_HOST=''), patch.object(bridge.platform, 'system', return_value='Linux'), \
                patch.object(bridge.Path, 'is_dir', autospec=True, side_effect=lambda p: str(p) == '/etc/pve'):
            self.assertEqual('proxmox', bridge.detect_local_host())
        with patch.dict(os.environ, BRIDGE_MODELS_LOCAL_HOST='proxmox'), patch.object(bridge, 'bin_directories', return_value=[]), \
                patch.object(bridge.shutil, 'which', side_effect=lambda name: '/bin/claude' if name == 'claude' else None):
            opened = self.opening()
            self.assertEqual(('proxmox', 'claude'), (opened['host'], opened['executor']['bin']))
            self.assertIsNone(opened['reviewer'])
            result = self.call('open', '--class', 'intermediate', '--usage', str(Path(self.temp.name) / 'usage.txt'),
                               '--prefer', 'codex', '--reason', 'test', '--no-sync', code=5)
            self.assertIn('host: codex no está instalado aquí', result['error'])
        with patch.object(bridge.shutil, 'which', return_value=None):
            remote = self.opening('--host', 'fold')
            self.assertTrue(any('host remoto' in w for w in remote['warnings']))
            self.assertIsNotNone(remote['executor'])

    def test_legacy_import_rates_hash_and_relative_logs(self):
        folder = Path(self.temp.name) / 'data/logs'
        folder.mkdir(parents=True)
        log = folder / '2026-11-01.md'
        lines = ['- Claude Code · m · 4m · ' + result + ' · x' for result in
                 ('aceptado', '2º pase', 'descartado', 'escalado a otro')]
        log.write_text('\n'.join(lines))
        with contextlib.chdir(folder.parent.parent):
            self.assertEqual({}, bridge.delegation_history())
        self.assertEqual(4, self.call('import-legacy', str(folder), '--dry-run')['would_add'])
        self.assertFalse(self.store.path.exists())
        self.assertEqual(4, self.call('import-legacy', str(folder))['added'])
        before = (self.store.path / 'events-legacy.jsonl').read_bytes()
        log.write_text('heading\n' + '\n'.join(lines))
        self.assertEqual(0, self.call('import-legacy', str(folder))['added'])
        self.assertEqual(before, (self.store.path / 'events-legacy.jsonl').read_bytes())
        self.assertEqual({('claude', 'm'): 0.75}, bridge.delegation_history())

    def test_two_writers_sync_append_prefix_and_peer_failure(self):
        reg = bridge.delegations
        local = self.store
        self.record('first', 'accepted')
        peer = reg.Store(Path(self.temp.name) / 'peer')
        with patch.dict(os.environ, BRIDGE_DELEGATIONS_DIR=str(peer.path), BRIDGE_MODELS_LOCAL_HOST='fold'):
            peer_id = self.record('second', 'wrong_result')['delegation_id']
        def transport(name):
            if name == 'down':
                raise OSError('unreachable')
            return reg.FilePeer(peer)
        self.assertEqual({}, reg.sync(local, ['up'], False, lambda _: self.fail('unexpected SSH'))['peers'])
        (local.path / 'peers').write_text('down\nup\n')
        for dry in (True, False):
            result = reg.sync(local, ['down', 'up'], dry, transport)
            self.assertEqual(['down: unreachable'], result['warnings'])
            self.assertEqual((1, 1), tuple(len(result['peers']['up'][field]) for field in ('pulled', 'pushed')))
            self.assertEqual(1 if dry else 2, len(peer.files()))
        self.assertEqual(local.snapshot(), peer.snapshot())
        self.call('amend', peer_id, '--result', 'accepted', '--note', 'checked')
        result = reg.sync(local, ['up'], False, transport)
        self.assertEqual(1, len(result['peers']['up']['pushed']))
        self.assertEqual(local.snapshot(), peer.snapshot())
        self.assertEqual({('codex', 'm'): 0.0}, reg.history(peer.snapshot()))
        self.assertEqual({'pulled': [], 'pushed': []}, reg.sync(local, ['up'], False, transport)['peers']['up'])
        with self.assertRaises(reg.Error) as ctx:
            reg.sync(local, ['down'], False, transport)
        self.assertEqual(2, ctx.exception.code)

    def test_divergent_sync_preserves_both_logs(self):
        reg = bridge.delegations
        self.record('first', 'accepted')
        local = self.store
        (local.path / 'peers').write_text('up\n')
        peer = reg.Store(Path(self.temp.name) / 'peer')
        reg.sync(local, ['up'], transport=lambda _: reg.FilePeer(peer))
        name, path = next(iter(local.files().items()))
        original = path.read_bytes()
        other = peer.path / name
        for new in (b'cancelled', b'notvalid'):
            modified = original.replace(b'accepted', new)
            self.assertNotEqual(original, modified)
            other.write_bytes(modified)  # simulate a divergent backup, including equal-length copies
            with self.assertRaisesRegex(reg.Error, 'divergentes'):
                reg.sync(local, ['up'], transport=lambda _: reg.FilePeer(peer))
            self.assertEqual((original, modified), (path.read_bytes(), other.read_bytes()))

    def test_argv_for_catalog_and_explicit_legacy_log_duplicates(self):
        for entries in self.channels.values():
            for entry in entries:
                model = bridge.expand_model_ids(entry['id'])[0]
                target = bridge.launch_target(entry['cli'], model)
                self.assertTrue(target['bin'])
                self.assertIsInstance(target['model_args'], list)
                self.assertIsInstance(target['effort_args'], list)
        self.assertEqual(bridge.launch_target('grok', 'base-medium')['effort_args'], ['--effort', 'medium'])
        self.assertEqual(bridge.launch_target('cursor', 'm')['model_args'], ['--model', 'm'])
        self.assertEqual(bridge.launch_target('zcode', 'm')['model_args'], [])
        log = Path(self.temp.name) / 'repeated.md'
        accepted = 'Codex · m · 1 · aceptado · x\n'
        log.write_text(accepted * 2 + 'Codex · m · 1 · descartado · x\n')
        with patch.dict(os.environ, BRIDGE_MODELS_LOG=str(log)):
            self.assertEqual({('codex', 'm'): 1/3}, bridge.delegation_history())

    def test_background_sync_throttle_opt_out_and_no_peers(self):
        reg = bridge.delegations
        args = type('Args', (), {'no_sync': False})()
        self.record('seed', 'accepted')
        with patch.dict(os.environ, BRIDGE_DELEGATIONS_NO_SYNC='0'), patch.object(bridge.subprocess, 'Popen') as popen:
            reg.maybe_sync(self.store, args, HERE / 'bridge-models')
            popen.assert_not_called()
            (self.store.path / 'peers').write_text('fold\n')
            args.no_sync = True
            reg.maybe_sync(self.store, args, HERE / 'bridge-models')
            popen.assert_not_called()
            args.no_sync = False
            for _ in range(2):
                reg.maybe_sync(self.store, args, HERE / 'bridge-models')
            popen.assert_called_once()
            self.assertEqual(bridge.sys.executable, popen.call_args.args[0][0])
            os.utime(self.store.path / 'last-sync-attempt', (0, 0))
            reg.maybe_sync(self.store, args, HERE / 'bridge-models')
            self.assertEqual(2, popen.call_count)

    def test_record_stores_both_event_times_in_utc(self):
        key = self.call('record', '--agent', 'a', '--model', 'm', '--result', 'accepted', '--request-id', 'utc',
                        '--at', '2026-11-30T22:00:00.123456-04:00')['delegation_id']
        self.assertTrue(key.startswith('d-20261201-'))
        self.assertEqual(['2026-12-01T02:00:00.123456+00:00'] * 2,
                         [e['ts'] for e in self.call('show', key)['events']])

    def test_spoke_schedules_only_new_close_amend_review_and_record(self):
        self.store.path.mkdir()
        (self.store.path / 'hub').write_text('up\n')
        self.seed()
        usage = self.store.path.parent / 'usage.txt'
        usage.write_text(USAGE_TABLE)
        with patch.dict(os.environ, BRIDGE_DELEGATIONS_NO_SYNC='0'), patch.object(bridge.subprocess, 'Popen') as launch:
            key = self.call('open', '--class', 'intermediate', '--usage', str(usage))['delegation_id']
            self.call('start', key, '--terminal', 'pane')
            launch.assert_not_called()
            self.call('close', key, '--result', 'accepted', '--reviewer-result', 'approved')
            self.call('close', key, '--result', 'accepted')
            self.call('close', key, '--result', 'wrong_result', code=1)
            launch.assert_called_once()
            for arg in ('stdin', 'stdout', 'stderr'):
                self.assertEqual(bridge.subprocess.DEVNULL, launch.call_args.kwargs[arg])
            if os.name != 'nt':
                self.assertTrue(launch.call_args.kwargs['start_new_session'])
            self.call('amend', key, '--result', 'wrong_result', '--note', 'verified')
            self.assertEqual(2, launch.call_count)
            self.call('review', key, '--result', 'approved')
            self.assertEqual(3, launch.call_count)
            self.record('one-shot', 'accepted')
            self.record('one-shot', 'accepted')
            self.assertEqual(4, launch.call_count)

    def test_spoke_auto_push_opt_out_by_flag_and_environment(self):
        self.store.path.mkdir()
        (self.store.path / 'hub').write_text('up\n')
        with patch.object(bridge.subprocess, 'Popen') as launch:
            for disabled, flags in [('0', ['--no-sync']), ('1', [])]:
                with patch.dict(os.environ, BRIDGE_DELEGATIONS_NO_SYNC=disabled):
                    key = self.opening()['delegation_id']
                    self.call('close', key, '--result', 'accepted', *flags)
                    self.call('amend', key, '--result', 'accepted', '--note', 'check', *flags)
                    self.call('review', key, '--result', 'approved', *flags)
                    self.record('opt-out-' + disabled, 'accepted', *flags)
            launch.assert_not_called()
            self.assertIsNone(self.call('sync', '--status')['last_attempt'])

    def test_roles_and_status_do_not_contact_a_peer(self):
        empty = dict(last_attempt=None, last_success=None, last_error=None)
        self.assertEqual(dict(role='standalone', **empty), self.call('sync', '--status'))
        self.assertFalse(self.store.path.exists())
        self.store.path.mkdir()
        (self.store.path / 'hub').write_text('up\n')
        self.assertEqual(dict(role='spoke', **empty), self.call('sync', '--status'))
        (self.store.path / 'peers').touch()
        self.assertEqual(dict(role='hub', **empty), self.call('sync', '--status'))
        with patch.dict(os.environ, BRIDGE_DELEGATIONS_NO_SYNC='0'), patch.object(bridge.subprocess, 'Popen') as launch:
            key = self.record('one-shot', 'accepted')['delegation_id']
            self.call('amend', key, '--result', 'accepted', '--note', 'check')
            self.call('review', key, '--result', 'approved')
            launch.assert_not_called()

    def test_spoke_manual_push_only_own_file_and_rejects_divergence(self):
        reg = bridge.delegations
        store = self.store
        self.record('one-shot', 'accepted')
        name, own = next(iter(store.files().items()))
        (store.path / 'hub').write_text('up\n')
        (store.path / 'events-legacy.jsonl').touch()
        remote = reg.Store(store.path.parent / 'up')
        def transport(peer):
            self.assertEqual('up', peer)
            return reg.FilePeer(remote)
        def push(dry=False):
            return reg.sync(store, None, dry, transport)['peers']['up']
        expected = dict(pulled=[], pushed=[name])
        self.assertEqual(expected, push(True))
        self.assertFalse(remote.path.exists())
        self.assertIsNone(self.call('sync', '--status')['last_attempt'])
        self.assertEqual(expected, push())
        self.assertEqual([name], list(remote.files()))
        original = own.read_bytes()
        other = remote.path / name
        self.assertEqual(original, other.read_bytes())
        other.write_bytes(original + original)
        self.assertEqual(dict(pulled=[], pushed=[]), push())
        self.assertEqual(original, own.read_bytes())
        success = self.call('sync', '--status')['last_success']
        self.assertIsNotNone(success)
        divergent = original.replace(b'accepted', b'notvalid')
        other.write_bytes(divergent)
        with self.assertRaisesRegex(reg.Error, 'divergentes'):
            push()
        status = self.call('sync', '--status')
        self.assertIn('divergentes', status['last_error'])
        self.assertEqual(success, status['last_success'])
        self.assertEqual((original, divergent), (own.read_bytes(), other.read_bytes()))

    def test_spoke_worker_launch_failure_does_not_change_cli_result(self):
        key = self.opening()['delegation_id']
        (self.store.path / 'hub').write_text('up\n')
        with patch.dict(os.environ, BRIDGE_DELEGATIONS_NO_SYNC='0'), \
                patch.object(bridge.subprocess, 'Popen', side_effect=OSError('cannot spawn')):
            code, out, err = self.run_cli('delegate', 'close', key, '--result', 'accepted', '--json')
        self.assertEqual((0, ''), (code, err))
        self.assertEqual(dict(delegation_id=key, added=1), json.loads(out))
        status = self.call('sync', '--status')
        self.assertEqual('cannot spawn', status['last_error'])
        self.assertIsNotNone(status['last_attempt'])
        self.assertIsNone(status['last_success'])

    def test_concurrent_status_keeps_newer_error_and_older_success(self):
        reg = bridge.delegations
        with patch.object(reg, 'timestamp', side_effect=['attempt-1', 'attempt-2', 'success-1']):
            first = reg.update_sync_state(self.store)
            second = reg.update_sync_state(self.store)
            reg.update_sync_state(self.store, attempt=second, error='hub offline')
            reg.update_sync_state(self.store, attempt=first, success=True)
        self.assertEqual(dict(last_attempt=second, last_success='success-1', last_error='hub offline'),
                         reg.read_sync_state(self.store))

    def test_spoke_manual_failure_json_and_human_status(self):
        key = self.record('one-shot', 'accepted')['delegation_id']
        (self.store.path / 'hub').write_text('fake-peer\n')
        with patch.object(bridge.delegations.SshPeer, 'merge', side_effect=OSError('hub offline')):
            err = self.call('sync', code=2)['error']
        self.assertIn('fake-peer: hub offline', err)
        code, out, stderr = self.run_cli('delegate', 'sync', '--status')
        self.assertEqual((0, ''), (code, stderr))
        self.assertIn('Rol: spoke', out)
        self.assertIn('Último error: ' + err, out)
        self.assertEqual('accepted', self.call('show', key)['result'])


REAL_WHICH = bridge.shutil.which
REAL_AGENT_USAGE_BIN = bridge.agent_usage_bin


class RoundThreeTests(unittest.TestCase):
    setUp = BridgeModelsTests.setUp
    seed = BridgeModelsTests.seed
    run_cli = BridgeModelsTests.run_cli
    store = RegistryTests.store
    call = RegistryTests.call
    opening = RegistryTests.opening
    record = RegistryTests.record

    def test_history_readers_and_append_after_torn_tail(self):
        key = self.record('one', 'accepted')['delegation_id']
        own = next(iter(self.store.files().values()))
        original = own.read_bytes() + b'{broken}\n{"v":'
        own.write_bytes(original)
        stray = self.store.path / 'events-stray.jsonl'
        stray.touch()
        unread = self.store.path / 'events-any-ffffff.jsonl'
        unread.touch(mode=0)
        self.addCleanup(unread.chmod, 0o600)
        self.seed()
        select = ('select', '--class', 'intermediate', '--host', 'mac', '--no-sync',
                  '--usage', str(FIXTURES / 'agy-usage-argon-available.json'))
        for args in [select, ('delegate', 'list'), ('delegate', 'show', key), ('delegate', 'stats')]:
            with self.subTest(args=args):
                code, out, _ = self.run_cli('--json', *args)
                self.assertEqual(0, code)
                warnings = json.loads(out)['warnings']
                for location in (own.name + ':3', own.name + ':4', stray.name, unread.name):
                    self.assertTrue(any(location in w for w in warnings), warnings)
                code, _, err = self.run_cli(*args)
                self.assertEqual(0, code)
                self.assertIn(own.name + ':3', err)
        with patch.object(bridge, 'select_agents', side_effect=ValueError('offline')):
            result = self.opening('--fallback', 'codex:gpt-6.2-sol')
        self.assertEqual('fallback', result['selector'])
        self.assertTrue(own.read_bytes().startswith(original + b'\n{'))
        self.assertEqual(1, self.call('stats')['history_entries'])
        self.assertIn(result['delegation_id'], self.store.snapshot())

    def test_missing_relative_file_and_unreadable_directory(self):
        directory = self.store.path
        afile = directory.parent / 'file'
        afile.touch()
        denied = directory.parent / 'denied'
        denied.mkdir(mode=0)
        self.addCleanup(denied.chmod, 0o700)
        self.seed()
        for value in (str(directory), 'relative-store', str(afile), str(denied)):
            with self.subTest(path=value), patch.dict(os.environ, BRIDGE_DELEGATIONS_DIR=value):
                code, out, err = self.run_cli('--json', 'select', '--class', 'intermediate', '--no-sync',
                    '--usage', str(FIXTURES / 'agy-usage-argon-available.json'))
                self.assertEqual(0, code, err)
                result = json.loads(out)
                self.assertEqual(0, result['history_entries'])
                self.assertEqual(1, sum(value in w for w in result['warnings']))
                if value == str(directory):
                    self.assertTrue(any('historial vacío' in w for w in result['warnings']))
                if value == str(afile):
                    with patch.object(bridge, 'select_agents', side_effect=ValueError('offline')):
                        opened = self.opening('--fallback', 'codex:gpt-6.2-sol')
                    self.assertEqual('fallback', opened['selector'])
                    self.assertIsNone(opened['delegation_id'])

    def test_schema_and_orphans(self):
        key = self.record('one', 'accepted')['delegation_id']
        path = next(iter(self.store.files().values()))
        opening, closed = map(json.loads, path.read_bytes().splitlines())
        orphan = key[:-8] + 'abcd1234'
        invalid = [dict(opening, ts='2026-11-30T12:00:00'), dict(closed, result='x'),
                   {k: v for k, v in closed.items() if k != 'result'}, dict(opening, event='other'),
                   dict(opening, executor={'model': 'm'}), dict(opening, reviewer=[]),
                   *[{k: v for k, v in opening.items() if k != field} for field in
                     ('ts', 'machine', 'request_id', 'host', 'class', 'cwd', 'history_entries', 'selector', 'route')]]
        orphans = [dict(closed, id=orphan, event=k, **fields) for k, fields in [
            ('close', {}), ('amend', {'note': 'reason'}), ('review', {'result': 'approved', 'reviewer': None}),
            ('start', {'terminal': 'pane'})]]
        with path.open('ab') as f:
            for row in invalid + orphans:
                f.write(bridge.delegations.encode(row))
        result = self.call('list')
        self.assertEqual([key], [r['id'] for r in result['delegations']])
        for n in range(3, 3 + len(invalid) + len(orphans)):
            self.assertTrue(any(f'{path.name}:{n}:' in w for w in result['warnings']))
        peer = bridge.delegations.FilePeer(bridge.delegations.Store(self.store.path.parent / 'remote'))
        for row in invalid:
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, ':2:'):
                peer.merge(path.name, bridge.delegations.encode(opening) + bridge.delegations.encode(row))
            self.assertFalse((peer.store.path / path.name).exists())

    def test_refuse_self_even_with_valid_prefix(self):
        self.record('one', 'accepted')
        path = next(iter(self.store.files().values()))
        data = path.read_bytes()
        with self.assertRaisesRegex(ValueError, path.name):
            bridge.delegations.FilePeer(self.store).merge(path.name, data + data)
        self.assertEqual(data, path.read_bytes())

    def test_sync_state_corruption_and_durability(self):
        self.store.path.mkdir()
        state = self.store.path / 'sync-state.json'
        for bad in (b'', b'{', b'[]'):
            state.write_bytes(bad)
            result = self.call('sync', '--status')
            self.assertIsNone(result['last_attempt'])
            self.assertIn(state.name, ' '.join(result['warnings']))
            self.assertEqual(bad, state.read_bytes())
        order = []
        real_fsync, real_replace = os.fsync, os.replace

        def flush(fd):
            real_fsync(fd)
            order.append('fsync')

        def replace(src, dest):
            order.append('rename')
            real_replace(src, dest)

        with patch.object(os, 'fsync', flush), patch.object(os, 'replace', replace):
            bridge.delegations.update_sync_state(self.store)
            self.assertEqual(['fsync', 'rename'], order[:2])
        self.assertTrue(self.call('sync', '--status')['last_attempt'])

    def test_quota_probe_minimal_path_sibling(self):
        root = Path(self.temp.name)
        scripts = root / 'scripts'
        scripts.mkdir()
        link = root / 'bridge-models'
        real = scripts / 'bridge-models'
        real.touch()
        link.symlink_to(real)
        extras = root / 'extra'
        extras.mkdir()
        helper = extras / 'quota-helper'
        helper.write_text('#!/bin/sh\nprintf \'%s\\n\' \'{"codex": {"windows": [{"bucket": "codex", "used_pct": 12}]}}\'\n')
        helper.chmod(0o700)
        sibling = scripts / 'agent-usage'
        sibling.write_text('#!/missing/env bash\nquota-helper\n')
        sibling.chmod(0o700)
        args = type('Args', (), dict(usage=None, host='mac'))()
        self.subprocess_guard.stop()
        self.popen_guard.stop()
        try:
            with patch.dict(os.environ, PATH='/usr/bin:/bin'), \
                    patch.object(bridge, '__file__', str(link)), \
                    patch.object(bridge, 'agent_usage_bin', self.real_agent_usage_bin), \
                    patch.object(bridge, 'bin_directories', return_value=[extras]), \
                    patch.object(bridge.shutil, 'which', wraps=REAL_WHICH):
                self.assertEqual(12, bridge.usage_snapshot(args)['codex'][0]['used_pct'])
                self.assertEqual('/usr/bin:/bin', os.environ['PATH'])
                caller = root / 'caller'
                caller.mkdir()
                path_probe = caller / 'agent-usage'
                extra_probe = extras / 'agent-usage'
                for probe in (path_probe, extra_probe):
                    probe.touch(mode=0o700)
                with patch.dict(os.environ, PATH=str(caller) + ':/usr/bin:/bin'):
                    self.assertEqual(str(sibling), bridge.agent_usage_bin())
                    sibling.unlink()
                    self.assertEqual(str(path_probe), bridge.agent_usage_bin())
                    path_probe.unlink()
                    self.assertEqual(str(extra_probe), bridge.agent_usage_bin())
        finally:
            self.subprocess_guard.start()
            self.popen_guard.start()

    def test_quota_missing_executable_reported(self):
        raw = json.dumps({'codex': {'error': 'consulta fallida'},
                          'cursor': {'error': 'consulta fallida'},
                          'claude': {'windows': []}})
        for rc in (0, 1):
            args = type('Args', (), dict(usage=None, host='mac'))()
            run = type('Run', (), dict(returncode=rc, stdout=raw, stderr=''))()
            with patch.object(bridge, 'agent_usage_bin', return_value='/fake/agent-usage'), \
                    patch.object(bridge, 'installed_bin', side_effect=lambda name: None if name in ('codex', 'cursor-agent') else '/fake/' + name), \
                    patch.object(bridge.subprocess, 'run', return_value=run), \
                    patch.dict(os.environ, AGENT_USAGE_CODEX_RAW='', AGENT_USAGE_CURSOR_RAW=''), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                bridge.usage_snapshot(args)
                self.assertIn('codex: falta codex', args.usage_error)
                self.assertIn('cursor: falta cursor-agent', args.usage_error)
                self.assertIn(args.usage_error, err.getvalue())
                self.assertNotIn('claude: falta', args.usage_error)

    def test_binary_lookup_minimal_path(self):
        root = Path(self.temp.name)
        with patch.dict(os.environ, HOME=str(root), PATH='/absent', PREFIX=str(root / 'termux')), \
                patch.object(bridge.shutil, 'which', wraps=REAL_WHICH):
            dirs = list(bridge.bin_directories())
            self.assertIn(Path('/opt/homebrew/bin'), dirs)
            self.assertIn(Path('/usr/local/bin'), dirs)
            for folder in (root / '.local/bin', root / 'termux/bin', root / '.local/share/mise/shims',
                           root / '.local/share/mise/command-wrappers/bin', root / '.nvm/versions/node/v22.10.0/bin'):
                folder.mkdir(parents=True)
                exe = folder / 'round-three-exe'
                exe.touch(mode=0o700)
                self.assertEqual(str(exe), bridge.installed_bin(exe.name))
                exe.unlink()
            older = root / '.nvm/versions/node/v22.9.0/bin'
            older.mkdir(parents=True)
            for folder in (older, root / '.nvm/versions/node/v22.10.0/bin'):
                (folder / 'unique').touch(mode=0o700)
            self.assertEqual(str(root / '.nvm/versions/node/v22.10.0/bin/unique'), bridge.installed_bin('unique'))
            exe = root / '.local/bin/codex'
            exe.touch(mode=0o700)
            result = self.opening('--prefer', 'codex', '--reason', 'test')
            self.assertEqual(str(exe), result['executor']['bin_path'])
            self.assertEqual(str(exe), result['bin_path'])
            self.assertIsNone(self.opening('--host', 'fold')['bin_path'])

    def test_fallback_membership_and_quota(self):
        self.opening('--fallback', 'codex:unmapped', code=3)
        with patch.object(bridge, 'select_agents', side_effect=RuntimeError('offline')):
            usage = Path(self.temp.name) / 'usage.json'
            for window in ({'used_pct': 85}, {'used_pct': 2, 'state': 'blocked'}, {}):
                usage.write_text(json.dumps({'codex': {'windows': [dict(bucket='codex', **window)]}}))
                result = self.call('open', '--class', 'intermediate', '--usage', str(usage), '--no-sync',
                                   '--fallback', 'codex:gpt-6.2-sol', code=5 if window else 0)
                if window:
                    self.assertIn('cuota', result['error'])
                else:
                    self.assertIn('cuota desconocida', ' '.join(result['warnings']))
                    raw = self.call('show', result['delegation_id'])['events'][0]
                    self.assertIn('cuota desconocida', ' '.join(raw['warnings']))

    def test_duplicate_legacy_across_days_and_retries(self):
        logs = Path(self.temp.name) / 'logs'
        logs.mkdir()
        line = 'Codex · m · 4m · aceptado · x\n'
        (logs / '2026-11-01.md').write_text(line * 2)
        (logs / '2026-11-02.md').write_text(line)
        self.assertEqual(3, self.call('import-legacy', str(logs))['added'])
        with contextlib.chdir(logs.parent):
            self.assertEqual(0, self.call('import-legacy', 'logs')['added'])

    def test_partial_pull_recovers_when_open_arrives(self):
        reg = bridge.delegations
        hub = self.store
        hub.path.mkdir()
        peer = reg.Store(hub.path.parent / 'fold')
        with patch.dict(os.environ, BRIDGE_DELEGATIONS_DIR=str(peer.path), BRIDGE_MODELS_LOCAL_HOST='omarchy'):
            key = self.record('partial', 'accepted')['delegation_id']
        source = next(iter(peer.files().values()))
        opening, closed = map(json.loads, source.read_bytes().splitlines())
        source.write_bytes(reg.encode(opening))
        (peer.path / 'events-fold-bbbbbb.jsonl').write_bytes(reg.encode(dict(closed, machine='fold-bbbbbb')))

        class Flaky(reg.FilePeer):
            def read(self, name):
                if name == source.name:
                    raise OSError('SSH excedió el límite de 15 s')
                return super().read(name)

        result = reg.sync_hub(hub, ['fold'], False, lambda _: Flaky(peer))
        self.assertEqual(['events-fold-bbbbbb.jsonl'], result['peers']['fold']['pulled'])
        self.assertIn(source.name, ' '.join(result['warnings']))
        self.assertEqual({}, hub.snapshot())
        self.assertIn('falta evento open', ' '.join(hub.warnings))
        retry = reg.sync_hub(hub, ['fold'], False, lambda _: reg.FilePeer(peer))
        self.assertEqual([source.name], retry['peers']['fold']['pulled'])
        self.assertEqual('accepted', self.call('show', key)['result'])

    def test_peers_line_falls_back_to_alternate_host(self):
        reg = bridge.delegations
        hub = self.store
        hub.path.mkdir()
        peer = reg.Store(hub.path.parent / 'fold')
        with patch.dict(os.environ, BRIDGE_DELEGATIONS_DIR=str(peer.path), BRIDGE_MODELS_LOCAL_HOST='fold'):
            key = self.record('alternate', 'accepted')['delegation_id']
        tried = []

        def transport(host):
            tried.append(host)
            if host == 'fold':
                raise OSError('Network is unreachable')
            return reg.FilePeer(peer)

        result = reg.sync_hub(hub, ['fold|fold-alt'], False, transport)
        self.assertEqual(['fold', 'fold-alt'], tried)
        self.assertEqual([], result['warnings'])
        self.assertEqual('accepted', self.call('show', key)['result'])
        with self.assertRaises(reg.Error) as raised:
            reg.sync_hub(hub, ['fold|fold-alt'], False, lambda host: (_ for _ in ()).throw(OSError('down ' + host)))
        self.assertIn('down fold-alt', str(raised.exception))

    def test_divergence_is_per_file_both_directions(self):
        reg = bridge.delegations
        hub = self.store
        self.record('send', 'accepted')
        local_name = next(iter(hub.files()))
        peer = reg.Store(hub.path.parent / 'peer')
        with patch.dict(os.environ, BRIDGE_DELEGATIONS_DIR=str(peer.path), BRIDGE_MODELS_LOCAL_HOST='fold'):
            self.record('fetch', 'accepted')
        remote_name = next(iter(peer.files()))
        name = 'events-legacy.jsonl'
        common = dict(v=1, event='legacy', id='legacy-123456abcdef', date='2026-11-01', agent='a',
                      model='m', result_raw='aceptado', source='log.md:1')
        for replacement in ('n', 'longer', 'x'):
            with self.subTest(replacement=replacement):
                left = reg.encode(dict(common, model='original' if replacement == 'x' else 'm'))
                right = reg.encode(dict(common, model=replacement))
                (hub.path / name).write_bytes(left)
                (peer.path / name).write_bytes(right)
                result = reg.sync_hub(hub, ['peer'], False, lambda _: reg.FilePeer(peer))
                self.assertIn('divergentes', ' '.join(result['warnings']))
                self.assertEqual(dict(pulled=[remote_name], pushed=[local_name]), result['peers']['peer'])
                self.assertEqual((left, right), ((hub.path / name).read_bytes(), (peer.path / name).read_bytes()))
                (hub.path / remote_name).unlink()
                (peer.path / local_name).unlink()

    def test_invalid_events_never_reach_peer_merge(self):
        reg = bridge.delegations
        hub = self.store
        self.record('one', 'accepted')
        own = next(iter(hub.files().values()))
        opening, closed = map(json.loads, own.read_bytes().splitlines())
        own.write_bytes(reg.encode(opening) + reg.encode(dict(closed, result='unknown')))
        peers = {name: reg.FilePeer(reg.Store(hub.path.parent / name)) for name in ('one', 'two')}
        for peer in peers.values():
            peer.merge = self.fail
        with self.assertRaisesRegex(ValueError, f'{own.name}:2: result inválido'):
            reg.peer_request(reg.FilePeer(hub), dict(op='read', name=own.name))
        with self.assertRaisesRegex(reg.Error, f'{own.name}:2: result inválido'):
            reg.sync_hub(hub, list(peers), False, peers.get)
        for peer in peers.values():
            self.assertFalse(peer.store.path.exists())

    def test_stdin_fallback_enforces_local_and_provider_blocks(self):
        self.seed()
        target = 'codex:gpt-6.2-sol'
        args = ('open', '--class', 'intermediate', '--no-sync', '--usage', '-', '--fallback', target)
        def no_selection(*_):
            raise ValueError('selector sin candidato')
        for local in (False, True):
            if local:
                self.run_cli('block', target, '--until', '2027-01-01T00:00:00Z', '--reason', 'manual')
            raw = json.dumps({'codex': {'windows': [dict(bucket='codex', used_pct=12 if local else 85)]}})
            with patch.object(bridge.sys, 'stdin', io.StringIO(raw)), patch.object(bridge, 'existing_executor', no_selection):
                result = self.call(*args, code=5)
                self.assertIn('manual' if local else '85%', result['error'])

    def test_previous_import_id_is_consumed_once(self):
        import hashlib
        reg = bridge.delegations
        logs = Path(self.temp.name) / 'logs'
        logs.mkdir()
        cells = ['Codex', 'm', '4m', 'aceptado', 'x']
        name = '2026-11-01.md'
        (logs / name).write_text((' · '.join(cells) + '\n') * 2)
        row, _ = reg.legacy_rows([logs / name], bridge.agent_name)
        row['id'] = 'legacy-' + hashlib.sha256(reg.encode(cells)).hexdigest()[:12]
        with self.store.locked():
            self.store.append('legacy', [row])
        self.assertEqual(1, self.call('import-legacy', str(logs))['added'])
        self.assertEqual(0, self.call('import-legacy', str(logs))['added'])
        self.assertEqual(2, self.call('stats')['models'][0]['success'])

    def test_sync_help_documents_connections(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit):
            bridge.parser().parse_args(['delegate', 'sync', '--help'])
        self.assertIn('conexiones', out.getvalue())

    def test_windows_missing_lock_fails_at_import(self):
        import runpy
        import sys
        with patch.dict(sys.modules, msvcrt=None), patch.object(os, 'name', 'nt'):
            with self.assertRaisesRegex(SystemExit, '^no soportado en Windows todavía$'):
                runpy.run_path(str(HERE / 'bridge_delegations.py'))


if __name__ == '__main__':
    unittest.main()
