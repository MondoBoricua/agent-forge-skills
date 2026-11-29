import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { parsePsTable, resolveIdentity } from './bridge-whoami';

function tableFromRows(rows) {
  const lines = rows.map((r) => `  ${r.pid} ${r.ppid} ${r.comm}`);
  return parsePsTable(lines.join('\n'));
}

describe('bridge-whoami resolveIdentity', () => {
  it('claude → zsh → node: familia claude', () => {
    const ps = tableFromRows([
      { pid: 100, ppid: 99, comm: 'node' },
      { pid: 99, ppid: 50, comm: 'zsh' },
      { pid: 50, ppid: 1, comm: 'claude' },
    ]);
    const nodeArgs = new Map([[100, 'node /usr/bin/claude']]);
    const r = resolveIdentity({
      psTable: ps,
      startPid: 100,
      nodeArgsByPid: nodeArgs,
      env: {},
    });
    assert.equal(r.agent_family, 'claude');
    assert.equal(r.confidence, 'medium');
  });

  it('codex → zsh → node', () => {
    const ps = tableFromRows([
      { pid: 10, ppid: 9, comm: 'node' },
      { pid: 9, ppid: 8, comm: 'zsh' },
      { pid: 8, ppid: 1, comm: 'codex' },
    ]);
    const r = resolveIdentity({ psTable: ps, startPid: 10, env: {} });
    assert.equal(r.agent_family, 'codex');
  });

  it('anidado claude→codex→zsh→node gana codex (más cercano)', () => {
    const ps = tableFromRows([
      { pid: 1, ppid: 2, comm: 'node' },
      { pid: 2, ppid: 3, comm: 'zsh' },
      { pid: 3, ppid: 4, comm: 'codex' },
      { pid: 4, ppid: 5, comm: 'claude' },
    ]);
    const r = resolveIdentity({ psTable: ps, startPid: 1, env: {} });
    assert.equal(r.agent_family, 'codex');
    assert.ok(r.signals.some((s) => s.value === 'claude'));
  });

  it('cursor-agent en ascendencia', () => {
    const ps = tableFromRows([
      { pid: 7, ppid: 6, comm: 'node' },
      { pid: 6, ppid: 1, comm: 'cursor-agent' },
    ]);
    const r = resolveIdentity({ psTable: ps, startPid: 7, env: {} });
    assert.equal(r.agent_family, 'cursor');
  });

  it('zcode vía node .../zcode.mjs por basename', () => {
    const ps = tableFromRows([
      { pid: 20, ppid: 19, comm: 'node' },
      { pid: 19, ppid: 1, comm: 'zsh' },
    ]);
    const nodeArgs = new Map([[20, 'node /home/user/.zcode/runtime/current/bin/zcode.mjs -p hi']]);
    const r = resolveIdentity({
      psTable: ps,
      startPid: 20,
      nodeArgsByPid: nodeArgs,
      env: {},
    });
    assert.equal(r.agent_family, 'zcode');
  });

  it('sin agente en ascendencia → unknown con hints de env contaminado', () => {
    const ps = tableFromRows([
      { pid: 5, ppid: 4, comm: 'node' },
      { pid: 4, ppid: 1, comm: 'zsh' },
    ]);
    const r = resolveIdentity({
      psTable: ps,
      startPid: 5,
      env: {
        CLAUDECODE: '1',
        CODEX_SESSION_ID: 's1',
        GEMINI_API_KEY: 'secreto',
      },
    });
    assert.equal(r.agent_family, 'unknown');
    assert.equal(r.confidence, 'unknown');
    const json = JSON.stringify(r);
    assert.ok(!json.includes('secreto'));
  });

  it('entorno contradice ascendencia → medium + conflicts', () => {
    const ps = tableFromRows([
      { pid: 11, ppid: 10, comm: 'node' },
      { pid: 10, ppid: 1, comm: 'codex' },
    ]);
    const r = resolveIdentity({
      psTable: ps,
      startPid: 11,
      env: { CLAUDECODE: '1', CLAUDE_CODE_SESSION_ID: 'abc' },
    });
    assert.equal(r.agent_family, 'codex');
    assert.equal(r.confidence, 'medium');
    assert.ok(r.conflicts.length > 0);
  });

  it('macOS: rutas completas en comm — cadena zsh→claude→tmux (medida)', () => {
    const ps = tableFromRows([
      { pid: 57028, ppid: 92160, comm: '/bin/zsh' },
      { pid: 92160, ppid: 28208, comm: '/home/user/.local/bin/claude' },
      { pid: 28208, ppid: 1, comm: 'tmux' },
    ]);
    const r = resolveIdentity({
      psTable: ps,
      startPid: 57028,
      env: { CLAUDE_CODE_SESSION_ID: 'sess-claude' },
      tmux: { pane_id: '%1', tmux_session: 'work' },
    });
    assert.equal(r.agent_family, 'claude');
    assert.equal(r.confidence, 'high');
    assert.ok(r.signals.some((s) => s.kind === 'ancestor' && s.value === 'claude'));
  });

  it('macOS: comm con ruta a cursor-agent', () => {
    const ps = tableFromRows([
      { pid: 100, ppid: 99, comm: '/home/user/.nvm/versions/node/v22.23.2/bin/node' },
      { pid: 99, ppid: 1, comm: '/home/user/.local/bin/cursor-agent' },
    ]);
    const r = resolveIdentity({ psTable: ps, startPid: 100, env: {} });
    assert.equal(r.agent_family, 'cursor');
  });

  it('macOS: node con ruta completa y args zcode.mjs', () => {
    const ps = tableFromRows([
      { pid: 20, ppid: 19, comm: '/home/user/.nvm/versions/node/v22.23.2/bin/node' },
      { pid: 19, ppid: 1, comm: '/bin/zsh' },
    ]);
    const nodeArgs = new Map([
      [
        20,
        'node /home/user/.zcode/runtime/current/bin/zcode.mjs --json',
      ],
    ]);
    const r = resolveIdentity({
      psTable: ps,
      startPid: 20,
      nodeArgsByPid: nodeArgs,
      env: {},
    });
    assert.equal(r.agent_family, 'zcode');
  });

  it('node /app/server.js --label codex-report → unknown (solo basename del script)', () => {
    const ps = tableFromRows([
      { pid: 2, ppid: 1, comm: 'node' },
      { pid: 1, ppid: 0, comm: 'kitty' },
    ]);
    const nodeArgs = new Map([[2, 'node /app/server.js --label codex-report']]);
    const r = resolveIdentity({
      psTable: ps,
      startPid: 2,
      nodeArgsByPid: nodeArgs,
      env: {},
    });
    assert.equal(r.agent_family, 'unknown');
  });

  it('macOS: anidado claude→codex con rutas completas; gana codex', () => {
    const ps = tableFromRows([
      { pid: 1, ppid: 2, comm: '/home/user/.nvm/versions/node/v22.23.2/bin/node' },
      { pid: 2, ppid: 3, comm: '/bin/zsh' },
      { pid: 3, ppid: 4, comm: '/home/user/.local/bin/codex' },
      { pid: 4, ppid: 5, comm: '/home/user/.local/bin/claude' },
    ]);
    const r = resolveIdentity({ psTable: ps, startPid: 1, env: {} });
    assert.equal(r.agent_family, 'codex');
    assert.ok(r.signals.some((s) => s.value === 'claude'));
  });

  it('copilot → bash → node (anidado bajo claude): gana copilot', () => {
    const ps = tableFromRows([
      { pid: 30, ppid: 29, comm: 'node' },
      { pid: 29, ppid: 28, comm: 'bash' },
      { pid: 28, ppid: 20, comm: 'copilot' },
      { pid: 20, ppid: 1, comm: 'claude' },
    ]);
    const r = resolveIdentity({ psTable: ps, startPid: 30, env: {} });
    assert.equal(r.agent_family, 'copilot');
    assert.equal(r.confidence, 'medium');
    assert.ok(r.signals.some((s) => s.value === 'claude'));
  });
});

// Process snapshot: POSIX quoting and a failed live snapshot
describe('bridge-whoami process snapshot', () => {
  it('POSIX: comilla literal en ruta no rompe clasificación de args', () => {
    // Sin ancestro zcode: la familia solo puede salir de los args de node.
    const ps = tableFromRows([{ pid: 10, ppid: 0, comm: 'node' }]);
    const zcodeLine = 'node /tmp/a"b/zcode.mjs --version';
    const rZ = resolveIdentity({
      psTable: ps,
      startPid: 10,
      platform: 'darwin',
      nodeArgsByPid: new Map([[10, zcodeLine]]),
      env: {},
    });
    assert.equal(rZ.agent_family, 'zcode');
    const serverLine = 'node /tmp/a"b/server.mjs --file /tmp/codex.js';
    const ps2 = tableFromRows([{ pid: 10, ppid: 1, comm: 'node' }]);
    const rCodex = resolveIdentity({
      psTable: ps2,
      startPid: 10,
      platform: 'linux',
      nodeArgsByPid: new Map([[10, serverLine]]),
      env: {},
    });
    assert.equal(rCodex.agent_family, 'unknown');
  });


  it('readSnapshot fallido añade hint process_snapshot_failed', () => {
    const r = resolveIdentity({
      readSnapshot: () => ({
        psTable: new Map(),
        nodeArgsByPid: new Map(),
        hints: [{ kind: 'process_snapshot_failed', detail: 'timeout' }],
      }),
      env: {},
    });
    assert.ok(r.hints.some((h) => h.kind === 'process_snapshot_failed'));
    assert.equal(r.agent_family, 'unknown');
  });
});

import {
  parseWin32ProcessJson,
  parseWin32CreationDate,
  tokenizeCommandLine,
  classifyComm,
  classifyNodeArgs,
  normalizeCommName,
} from './bridge-whoami-resolve-helpers.mjs';

describe('bridge-whoami win32 helpers', () => {
  it('parseWin32ProcessJson: objeto único, null CommandLine, JSON inválido', () => {
    const one = parseWin32ProcessJson(
      JSON.stringify({
        ProcessId: 9,
        ParentProcessId: 8,
        Name: 'node.exe',
        CommandLine: '"C:\\nvm\\node.exe" C:\\cursor-agent\\index.js',
      }),
    );
    assert.equal(one.psTable.size, 1);
    assert.equal(one.psTable.get(9).comm, 'node.exe');
    assert.ok(one.nodeArgsByPid.has(9));
    const empty = parseWin32ProcessJson('{not json');
    assert.equal(empty.psTable.size, 0);
    const noCmd = parseWin32ProcessJson(
      JSON.stringify({ ProcessId: 1, ParentProcessId: 0, Name: 'idle', CommandLine: null }),
    );
    assert.equal(noCmd.nodeArgsByPid.size, 0);
  });

  it('classifyComm quita .exe y toma basename con backslashes', () => {
    assert.equal(classifyComm('C:\\Windows\\System32\\codex.exe'), 'codex');
    assert.equal(classifyComm('pwsh.exe'), null);
    assert.equal(normalizeCommName('node.exe'), 'node');
  });

  it('classifyNodeArgs: cursor-agent por segmento de ruta, no index.js suelto', () => {
    const win32 = { platform: 'win32' };
    const cursorLine =
      '"C:\\Users\\user\\cursor-agent\\versions\\1\\node.exe" C:\\Users\\user\\cursor-agent\\versions\\1\\index.js';
    assert.equal(classifyNodeArgs(cursorLine, win32), 'cursor');
    assert.equal(classifyNodeArgs('node scripts\\server.mjs', win32), null);
    const codexLine =
      '"C:\\Program Files\\nodejs\\node.exe" "C:\\Users\\X\\AppData\\Roaming\\npm\\node_modules\\@openai\\codex\\bin\\codex.js"';
    assert.equal(classifyNodeArgs(codexLine, win32), 'codex');
  });

  it('classifyNodeArgs: basename POSIX cursor-agent.js (regresión baseline)', () => {
    assert.equal(classifyNodeArgs('node /opt/bin/cursor-agent.js', { platform: 'darwin' }), 'cursor');
    assert.equal(
      classifyNodeArgs('node /tmp/a"b/zcode.mjs --version', { platform: 'darwin' }),
      'zcode',
    );
    assert.equal(
      classifyNodeArgs('node /tmp/a"b/server.mjs --file /tmp/codex.js', { platform: 'darwin' }),
      null,
    );
  });

  it('tokenizeCommandLine: ruta parcialmente citada y comilla escapada', () => {
    const glued = String.raw`node.exe "C:\Program Files"\cursor-agent\index.js`;
    const tokens = tokenizeCommandLine(glued);
    assert.equal(tokens.length, 2);
    assert.equal(tokens[1], String.raw`C:\Program Files\cursor-agent\index.js`);
    assert.equal(classifyNodeArgs(glued, { platform: 'win32' }), 'cursor');
    const fullyQuoted = String.raw`node.exe "C:\Program Files\cursor-agent\index.js"`;
    assert.deepEqual(tokenizeCommandLine(fullyQuoted), [
      'node.exe',
      String.raw`C:\Program Files\cursor-agent\index.js`,
    ]);
    const escaped = 'node "say \\"hi\\""';
    assert.deepEqual(tokenizeCommandLine(escaped), ['node', 'say "hi"']);
    const posix = 'node /home/user/.zcode/runtime/current/bin/zcode.mjs -p hi';
    assert.deepEqual(tokenizeCommandLine(posix), posix.trim().split(/\s+/));
  });

  it('parseWin32CreationDate: CIM /Date(ms)/ e ISO', () => {
    assert.equal(parseWin32CreationDate('/Date(1794373448138)/'), 1794373448138);
    assert.ok(parseWin32CreationDate('2026-11-10T12:00:00.000Z'));
    assert.equal(parseWin32CreationDate('nope'), null);
  });

  function cimRows(rows) {
    return rows.map((r) => ({
      ProcessId: r.pid,
      ParentProcessId: r.ppid,
      Name: r.comm,
      CommandLine: r.commandLine ?? null,
      CreationDate: r.creationDate ?? null,
    }));
  }

  function winChain(rows, startPid, extra = {}) {
    const { psTable, nodeArgsByPid } = parseWin32ProcessJson(JSON.stringify(cimRows(rows)));
    const merged = extra.nodeArgsByPid
      ? new Map([...nodeArgsByPid, ...extra.nodeArgsByPid])
      : nodeArgsByPid;
    return resolveIdentity({
      psTable,
      startPid,
      nodeArgsByPid: merged,
      env: extra.env ?? {},
      platform: extra.platform ?? 'win32',
    });
  }

  it('cadenas Windows: codex, opencode, cursor, claude, agy', () => {
    const codexChain = winChain(
      [
        { pid: 40, ppid: 39, comm: 'node.exe' },
        { pid: 39, ppid: 38, comm: 'cmd.exe' },
        { pid: 38, ppid: 37, comm: 'pwsh.exe' },
        { pid: 37, ppid: 1, comm: 'codex.exe' },
      ],
      40,
    );
    assert.equal(codexChain.agent_family, 'codex');

    const opencodeChain = winChain(
      [
        { pid: 50, ppid: 49, comm: 'node.exe' },
        { pid: 49, ppid: 48, comm: 'cmd.exe' },
        { pid: 48, ppid: 47, comm: 'opencode.exe' },
        { pid: 47, ppid: 46, comm: 'pwsh.exe' },
        { pid: 46, ppid: 1, comm: 'herdr-core.exe' },
      ],
      50,
    );
    assert.equal(opencodeChain.agent_family, 'opencode');

    const cursorChain = winChain(
      [
        {
          pid: 60,
          ppid: 59,
          comm: 'node.exe',
          commandLine: '"C:\\cursor-agent\\node.exe" C:\\cursor-agent\\2026.11.10\\index.js',
        },
        { pid: 59, ppid: 58, comm: 'pwsh.exe' },
      ],
      60,
    );
    assert.equal(cursorChain.agent_family, 'cursor');

    assert.equal(
      winChain([{ pid: 70, ppid: 69, comm: 'node.exe' }, { pid: 69, ppid: 1, comm: 'claude.exe' }], 70)
        .agent_family,
      'claude',
    );
    assert.equal(
      winChain([{ pid: 80, ppid: 79, comm: 'node.exe' }, { pid: 79, ppid: 1, comm: 'agy.exe' }], 80).agent_family,
      'agy',
    );
  });

  it('procesos Windows que no son agentes', () => {
    for (const comm of [
      'codex-windows-sandbox-service.exe',
      'codex-computer-use-swift.exe',
      'codex-code-mode-host.exe',
      'security-agent.exe',
      'VendorSwAgent.exe',
      'herdr-core.exe',
      'ChatGPT.exe',
    ]) {
      const r = winChain([{ pid: 2, ppid: 1, comm: 'node.exe' }, { pid: 1, ppid: 0, comm }], 2);
      assert.equal(r.agent_family, 'unknown', comm);
    }
  });

  it('rechaza padre con PID reutilizado (CreationDate más nuevo que el hijo)', () => {
    const day10 = '2026-11-10T00:00:00.000Z';
    const day11 = '2026-11-11T00:00:00.000Z';
    const r = winChain(
      [
        { pid: 10, ppid: 20, comm: 'node.exe', creationDate: day10 },
        { pid: 20, ppid: 0, comm: 'codex.exe', creationDate: day11 },
      ],
      10,
    );
    assert.equal(r.agent_family, 'unknown');
  });

  it('ciclo 10→20→10 termina sin colgarse', () => {
    const t = '2026-11-10T12:00:00.000Z';
    const r = winChain(
      [
        { pid: 10, ppid: 20, comm: 'node.exe', creationDate: t },
        { pid: 20, ppid: 10, comm: 'cmd.exe', creationDate: t },
      ],
      10,
    );
    assert.equal(r.agent_family, 'unknown');
    assert.ok(r.signals.length <= 2);
  });
});
