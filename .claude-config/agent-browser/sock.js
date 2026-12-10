// Which instance an environment names, shared by the daemon (pkb.js) and the client (bin/pkc) so the two
// can never disagree about a socket path. One socket per instance under a private runtime directory:
//   ext (default)      agent-browser-ext.sock
//   virtual            agent-browser.sock
//   plain              agent-browser-plain.sock, or agent-browser-plain-<name>.sock with AGENT_BROWSER_NAME=<name>
// An unknown mode or a malformed name is an error, never a quiet fallback: a typo that fell back to the
// default socket would drive (or, for the daemon, replace) another worker's browser.
// The default is ext, the shared full Chrome with the owner's sessions (2026-12-09: every agent on every box uses
// it without setting anything). The socket names did not change when the default did: virtual keeps
// agent-browser.sock, so a daemon that is already running is found by the same name before and after.
const path = require('path');
const fs = require('fs');
const crypto = require('crypto');

const MODES = ['virtual', 'ext', 'plain'];
const DEFAULT_MODE = 'ext';

function runtimeDir(env) {
  const requested = env.XDG_RUNTIME_DIR || `/tmp/agent-browser-${process.getuid()}`;
  if (!path.isAbsolute(requested) || /[\r\n]/.test(requested)) throw new Error('runtime directory must be an absolute path on one line');
  const dir = path.resolve(requested);
  if (!env.XDG_RUNTIME_DIR) {
    try { fs.mkdirSync(dir, { mode: 0o700 }); } catch (e) { if (e.code !== 'EEXIST') throw e; }
  }
  const stat = fs.lstatSync(dir);
  if (!stat.isDirectory() || stat.uid !== process.getuid() || (stat.mode & 0o077)) {
    throw new Error(`runtime directory must be private and owned by this user: ${dir}`);
  }
  return dir;
}

// In particular, don't pipe a secret to a symlink or to a socket with broad permissions.
function privateSocket(sock) {
  const stat = fs.lstatSync(sock, { throwIfNoEntry: false });
  if (!stat) return false;
  if (!stat.isSocket() || stat.uid !== process.getuid() || (stat.mode & 0o077)) {
    throw new Error(`socket must be private and owned by this user: ${sock}`);
  }
  return true;
}

function instance(env = process.env) {
  const mode = env.AGENT_BROWSER_MODE || DEFAULT_MODE;
  if (!MODES.includes(mode)) throw new Error(`AGENT_BROWSER_MODE=${mode} is not one of ${MODES.join(', ')}`);
  const rawName = env.AGENT_BROWSER_NAME || '';
  if (rawName && mode !== 'plain') throw new Error('AGENT_BROWSER_NAME only applies to plain instances');
  if (rawName && !/^[a-z0-9]{1,12}$/.test(rawName)) throw new Error(`AGENT_BROWSER_NAME=${rawName} must be 1 to 12 characters of a-z and 0-9`);
  const name = mode === 'plain' && rawName ? '-' + rawName : '';
  const dir = runtimeDir(env);
  const sock = path.join(dir, mode === 'virtual' ? 'agent-browser.sock' : `agent-browser-${mode}${name}.sock`);
  // Node may truncate a longer Linux sockaddr_un path to an entirely different socket.
  if (Buffer.byteLength(sock) >= 108) throw new Error(`socket path is too long: ${sock}`);
  const stateDir = env.AGENT_BROWSER_HOME || path.join(env.HOME, '.local/share/agent-browser');
  const tag = mode === 'virtual' ? '' : `-${mode}${name}`;
  return { mode, name, sock, pidfile: sock.replace(/\.sock$/, '.pid'), stateDir, log: path.join(stateDir, `pkb${tag}.log`) };
}

// A tab name (AGENT_BROWSER_TAB) picks one page inside an instance, so agents sharing it do not share a page. The
// client checks it before connecting and the daemon checks every request again. Set but empty is an error, not
// "unset": a script whose variable came out empty must not fall back to the shared page it was meant to avoid.
const TAB_RE = /^[a-z0-9-]{1,24}$/;
// Old daemons reject this command prefix. A tab field alone would be ignored and the command would hit their shared page.
const TAB_PREFIX = 'tab:';
// With no AGENT_BROWSER_TAB, an ext client inside a T3 thread gets a tab of its own, named from the thread id
// (2026-12-09): the default browser is shared by every thread, and a thread that has to set a variable on every call
// lands on the shared page the first time it forgets. The id is hashed, not used raw, because a thread id is longer
// than a tab name may be; 10 hex characters of SHA-256 is 40 bits, so two threads share a tab with odds near one in
// a trillion. Only ext: virtual and plain are one worker's own browser, where a tab adds nothing. Subagents inherit
// T3CODE_THREAD_ID, so they share their thread's tab; a helper that needs its own sets AGENT_BROWSER_TAB.
const THREAD_VAR = 'T3CODE_THREAD_ID';
function tabInfo(env = process.env) {
  const raw = env.AGENT_BROWSER_TAB;
  if (raw !== undefined) {
    if (!TAB_RE.test(raw)) throw new Error('AGENT_BROWSER_TAB must be 1 to 24 characters of a-z, 0-9 and -');
    return { name: raw, source: 'AGENT_BROWSER_TAB' };
  }
  if (env[THREAD_VAR] && (env.AGENT_BROWSER_MODE || DEFAULT_MODE) === 'ext') {
    return { name: 't-' + crypto.createHash('sha256').update(env[THREAD_VAR]).digest('hex').slice(0, 10), source: THREAD_VAR };
  }
  return { name: undefined, source: undefined };
}
function tabName(env = process.env) {
  return tabInfo(env).name;
}

module.exports = { instance, privateSocket, runtimeDir, tabName, tabInfo, TAB_RE, TAB_PREFIX, MODES, DEFAULT_MODE };
