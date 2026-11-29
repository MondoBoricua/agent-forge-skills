/**
 * Trozos de resolveIdentity — cada helper cabe en <50 líneas y es puro para tests.
 */
import { basename } from 'node:path';

/** Mapa comm → familia (mismas reglas que bridge-whoami). */
export const COMM_RULES = [
  [/^claude$/i, 'claude'],
  [/^codex$/i, 'codex'],
  [/^cursor-agent$/i, 'cursor'],
  [/^Cursor$/i, 'cursor'],
  [/^agy$/i, 'agy'],
  [/^antigravity$/i, 'agy'],
  [/^zcode$/i, 'zcode'],
  [/^zcode-cli$/i, 'zcode'],
  [/^opencode$/i, 'opencode'],
  [/^gemini$/i, 'gemini'],
  [/^dsh$/i, 'deepseek'],
  [/^copilot$/i, 'copilot'],
];

export const NODE_SCRIPT_RULES = [
  [/^zcode\.mjs$/i, 'zcode'],
  [/^zcode-cli\.mjs$/i, 'zcode'],
  [/^cursor-agent/i, 'cursor'],
  [/^codex/i, 'codex'],
  [/^claude/i, 'claude'],
  [/^agy/i, 'agy'],
  [/^opencode/i, 'opencode'],
  [/^gemini/i, 'gemini'],
];

/** Basename del ejecutable o comm; en Windows quita `.exe` y acepta `\` o `/`. */
export function normalizeCommName(comm) {
  let c = (comm || '').trim().replace(/\\/g, '/');
  c = basename(c);
  if (/\.exe$/i.test(c)) c = c.slice(0, -4);
  return c;
}

export function classifyComm(comm) {
  const c = normalizeCommName(comm);
  for (const [re, family] of COMM_RULES) {
    if (re.test(c)) return family;
  }
  if (/^node(\d+)?$/i.test(c) || /^nodejs$/i.test(c)) return '__node__';
  return null;
}

/**
 * Tokeniza argv al estilo MSVC: espacio solo fuera de comillas; texto citado
 * y sin citar puede formar UN solo argumento (`"C:\\Foo"\\bar`); backslashes ante `"` siguen reglas 2n/2n+1.
 */
export function tokenizeCommandLine(line) {
  if (!line) return [];
  const s = line.trim();
  const tokens = [];
  let i = 0;
  while (i < s.length) {
    while (i < s.length && /\s/.test(s[i])) i += 1;
    if (i >= s.length) break;
    let tok = '';
    let inQuotes = false;
    while (i < s.length) {
      if (!inQuotes && /\s/.test(s[i])) break;
      if (s[i] === '\\') {
        let bs = 0;
        while (i < s.length && s[i] === '\\') {
          bs += 1;
          i += 1;
        }
        if (i < s.length && s[i] === '"') {
          if (bs % 2 === 1) {
            tok += '\\'.repeat((bs - 1) / 2);
            tok += '"';
            i += 1;
          } else {
            tok += '\\'.repeat(bs / 2);
            inQuotes = !inQuotes;
            i += 1;
          }
          continue;
        }
        tok += '\\'.repeat(bs);
        continue;
      }
      if (s[i] === '"') {
        inQuotes = !inQuotes;
        i += 1;
        continue;
      }
      tok += s[i];
      i += 1;
    }
    tokens.push(tok);
  }
  return tokens;
}

function classifyScriptPath(scriptPath) {
  const norm = String(scriptPath).replace(/\\/g, '/');
  const segments = norm.split('/').filter(Boolean);
  // Segmento de directorio cursor-agent (Windows) además de la regla POSIX por basename
  if (segments.some((seg) => /^cursor-agent$/i.test(seg))) return 'cursor';
  const base = basename(norm);
  for (const [re, family] of NODE_SCRIPT_RULES) {
    if (re.test(base)) return family;
  }
  return null;
}

/** Solo el primer script tras `node` (sin flags); el resto de args no cuenta. */
export function classifyNodeArgs(argsLine, opts = {}) {
  if (!argsLine) return null;
  // POSIX `ps` usa split por espacios; MSVC solo en snapshots win32
  const platform = opts.platform ?? process.platform;
  const parts =
    platform === 'win32' ? tokenizeCommandLine(argsLine) : argsLine.trim().split(/\s+/);
  let i = 0;
  const head = platform === 'win32' ? normalizeCommName(parts[0] || '') : basename(parts[0] || '');
  if (/^node(\d+)?$/i.test(head) || /^nodejs$/i.test(head)) i = 1;
  while (i < parts.length && parts[i].startsWith('-')) i += 1;
  if (i >= parts.length) return null;
  return platform === 'win32' ? classifyScriptPath(parts[i]) : (() => {
    const base = basename(parts[i]);
    for (const [re, family] of NODE_SCRIPT_RULES) {
      if (re.test(base)) return family;
    }
    return null;
  })();
}

/** CreationDate de CIM: /Date(ms)/ en PS 5.1 u ISO en versiones nuevas. */
export function parseWin32CreationDate(value) {
  if (value == null || value === '') return null;
  const str = String(value).trim();
  const m = str.match(/^\/Date\((-?\d+)\)\/$/);
  if (m) {
    const ms = Number(m[1]);
    return Number.isFinite(ms) ? ms : null;
  }
  const parsed = Date.parse(str);
  return Number.isFinite(parsed) ? parsed : null;
}

/**
 * JSON de Get-CimInstance Win32_Process (un objeto o arreglo).
 * @returns {{ psTable: Map<number,{pid,ppid,comm,creationMs}>, nodeArgsByPid: Map<number,string> }}
 */
export function parseWin32ProcessJson(text) {
  const psTable = new Map();
  const nodeArgsByPid = new Map();
  const raw = (text || '').trim();
  if (!raw) return { psTable, nodeArgsByPid };
  let data;
  try {
    data = JSON.parse(raw);
  } catch {
    return { psTable, nodeArgsByPid };
  }
  const rows = Array.isArray(data) ? data : [data];
  for (const row of rows) {
    if (!row || typeof row !== 'object') continue;
    const pid = Number(row.ProcessId);
    const ppid = Number(row.ParentProcessId);
    const name = row.Name != null ? String(row.Name).trim() : '';
    if (!Number.isFinite(pid)) continue;
    psTable.set(pid, {
      pid,
      ppid: Number.isFinite(ppid) ? ppid : 0,
      comm: name,
      creationMs: parseWin32CreationDate(row.CreationDate),
    });
    const cmd = row.CommandLine;
    if (cmd == null || !String(cmd).trim()) continue;
    const commKey = normalizeCommName(name);
    if (/^node(\d+)?$/i.test(commKey) || /^nodejs$/i.test(commKey)) {
      nodeArgsByPid.set(pid, String(cmd).trim());
    }
  }
  return { psTable, nodeArgsByPid };
}

/** Sube la cadena de padres y devuelve señales + familia más cercana. */
export function resolveClosestFromChain(chain, nodeArgsByPid, readNodeArgs, opts = {}) {
  const signals = [];
  let closestFamily = null;
  let closestDistance = Infinity;
  for (let i = 0; i < chain.length; i++) {
    const { pid, comm } = chain[i];
    let family = classifyComm(comm);
    if (family === '__node__') {
      const argsLine = nodeArgsByPid.get(pid) ?? readNodeArgs?.(pid);
      family = classifyNodeArgs(argsLine, { platform: opts.platform });
    }
    if (family && family !== '__node__') {
      signals.push({ kind: 'ancestor', value: family, distance: i });
      if (i < closestDistance) {
        closestDistance = i;
        closestFamily = family;
      }
    }
  }
  return { signals, closestFamily };
}

const ENV_NAME_ALLOWLIST = new Set([
  'CLAUDECODE',
  'CLAUDE_CODE_SESSION_ID',
  'CLAUDE_CODE_CHILD_SESSION',
  'CODEX_SESSION_ID',
  'CODEX_THREAD_ID',
]);

const ENV_PREFIX_ALLOW = ['CURSOR_', 'ZCODE_', 'GEMINI_CLI', 'OPENCODE'];

const SESSION_ID_KEYS = new Set([
  'CLAUDE_CODE_SESSION_ID',
  'CODEX_SESSION_ID',
  'CODEX_THREAD_ID',
]);

/** Pistas de entorno permitidas (nunca decide familia sola). */
export function scanEnvFamilies(env) {
  const hints = [];
  const envFamilies = new Set();
  for (const key of Object.keys(env)) {
    let allowed = ENV_NAME_ALLOWLIST.has(key);
    if (!allowed) {
      for (const prefix of ENV_PREFIX_ALLOW) {
        if (key.startsWith(prefix)) {
          allowed = true;
          break;
        }
      }
    }
    if (!allowed) continue;
    if (key.includes('API_KEY') || key.includes('SECRET') || key.includes('TOKEN')) continue;
    let fam = null;
    if (key.startsWith('CLAUDE')) fam = 'claude';
    else if (key.startsWith('CODEX')) fam = 'codex';
    else if (key.startsWith('CURSOR')) fam = 'cursor';
    else if (key.startsWith('ZCODE')) fam = 'zcode';
    else if (key.startsWith('GEMINI_CLI')) fam = 'gemini';
    else if (key.startsWith('OPENCODE')) fam = 'opencode';
    if (fam) envFamilies.add(fam);
    if (SESSION_ID_KEYS.has(key) && env[key]) {
      hints.push({ kind: 'env_session', name: key, family: fam });
    }
  }
  return { hints, envFamilies, sessionIdKeys: SESSION_ID_KEYS };
}

/** Confianza y conflictos a partir de ascendencia + env. */
export function decideAgentFromAncestor(closestFamily, envFamilies) {
  const conflicts = [];
  let confidence = 'unknown';
  let agent_family = 'unknown';
  let reason = 'sin señal de ascendencia';
  if (!closestFamily) {
    return { agent_family, confidence, reason, conflicts };
  }
  agent_family = closestFamily;
  const envCorroborates = envFamilies.has(closestFamily);
  const envContradicts = [...envFamilies].some((f) => f !== closestFamily);
  if (envCorroborates && !envContradicts) {
    confidence = 'high';
    reason = 'ascendencia y entorno coinciden';
  } else if (envContradicts) {
    confidence = 'medium';
    reason = 'ascendencia con entorno contradictorio';
    for (const f of envFamilies) {
      if (f !== closestFamily) {
        conflicts.push({ kind: 'env_vs_ancestor', env_family: f, ancestor_family: closestFamily });
      }
    }
  } else {
    confidence = 'medium';
    reason = 'solo ascendencia';
  }
  return { agent_family, confidence, reason, conflicts };
}
