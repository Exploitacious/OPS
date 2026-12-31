#!/usr/bin/env node
// Agent browser with passkey support. A Chromium driven over a private unix socket, so an agent can use a
// browser T3's built-in one cannot be (no extensions, no virtual authenticator, no second instance, nothing an
// owner can open and click). Passkey private keys are never written here: `creds` exports them to the caller,
// which stores them in the owner's password manager, and `addcred` loads one back for a session. Start and stop it with the
// `agent-browser` command (.claude-config/bin); this file is its daemon and `pkc` its client.
// Three modes (AGENT_BROWSER_MODE; the socket, profile and log each mode uses are in sock.js):
//   ext (default)      full Chromium, persistent profile, every unpacked extension under $AGENT_BROWSER_HOME/ext/*
//                      (a directory holding manifest.json), no virtual authenticator so an extension answers
//                      passkey requests. The extension stays signed in across restarts. This is the browser every
//                      agent shares, and the owner's view shows (the default since 2026-12-09; before that virtual was).
//   virtual            headless shell, ephemeral profile, CDP virtual authenticator, so the agent can create and
//                      use its own passkeys. Closing the daemon drops every cookie and passkey.
//   plain              full Chromium, ephemeral, no extension and no virtual authenticator (nothing draws over the
//                      page, so it is the one to drive ordinary sign-ins with); AGENT_BROWSER_NAME=x gives a
//                      second, third... plain browser its own socket, one per parallel worker.
// With DISPLAY set the full builds draw on that display (the shared view); without it they run headless.
// A request may carry a tab name (pkc reads AGENT_BROWSER_TAB, or derives one from T3CODE_THREAD_ID for ext, see
// sock.js): it runs on that tab's own page, so agents can share one instance. The daemon takes the name as given and
// checks its shape on every request; which name a client uses is the client's business. Requests without one use the
// shared page, as before. State (profile, extensions, logs, node_modules) is $AGENT_BROWSER_HOME, default ~/.local/share/agent-browser.
// `pkb.js --sandbox-test` (`agent-browser sandbox-test`) starts no daemon: one throwaway launch of the mode's build.
const net = require('net'), fs = require('fs'), path = require('path');
const { spawnSync } = require('child_process');
const { randomUUID } = require('crypto');
const { instance, privateSocket, TAB_RE, TAB_PREFIX } = require('./sock');
let INST;
try { INST = instance(); } catch (e) { console.error('FATAL', e.message); process.exit(1); }
const { mode: MODE, sock: SOCK, pidfile: PIDFILE, stateDir: STATE } = INST;
process.umask(0o077);
// Playwright's protocol tracing can write page input, including piped secrets, to the daemon log.
delete process.env.DEBUG;
delete process.env.PWDEBUG;
let chromium;
try { ({ chromium } = require(require.resolve('playwright-core', { paths: [STATE, __dirname] }))); }
catch { console.error(`FATAL playwright-core not found under ${STATE} (run: agent-browser install)`); process.exit(1); }
const HOME = process.env.HOME;
// The owner's files: what they drop on the view (in), what the shared browser downloads (out).
const FILES = process.env.AGENT_BROWSER_FILES || path.join(HOME, 'agent-browser-files');
// Chrome's own sandbox is on in every browser started here (2026-12-31): Playwright adds --no-sandbox unless asked, and
// the shared browser holds the owner's sign-ins under an account that may have passwordless sudo. Only a suite that runs
// inside sandbox-run sets the variable, because no user namespace can be made there.
const SANDBOX = process.env.AGENT_BROWSER_NO_SANDBOX !== '1';
// Chrome asks systemd over the session bus for a scope of its own, which takes it out of the caller's cgroup and so out
// from under the service's memory limit. A bus address that leads nowhere keeps it there. Sign-ins do not depend on that
// bus: Playwright passes --password-store=basic, so no keyring behind it holds the profile's key.
const CHROME_ENV = { ...process.env, DBUS_SESSION_BUS_ADDRESS: 'unix:path=/nonexistent/agent-browser-no-bus' };
// Chrome says why it died in its own log, which Playwright buries under a "browser has been closed" line.
const chromeFatal = e => (String(e.message).match(/:FATAL:\S+\] (.+)/) || [])[1];
// Playwright keeps each Chromium build in a numbered directory, and which numbers a box has depends on when it
// last installed. Take the build playwright-core wants (browsers.json) when present, else the newest one there
// is, so a newer install is picked up and an older one keeps working (before 2026-11-24 the build numbers were
// written in the code and found by hand on each box).
function build(dirPrefix, wantName, exeRel) {
  let root = process.env.PLAYWRIGHT_BROWSERS_PATH || path.join(HOME, '.cache/ms-playwright');
  if (root === '0') root = path.join(path.dirname(require.resolve('playwright-core/package.json', { paths: [STATE, __dirname] })), '.local-browsers');
  let want = '';
  try { // a missing browsers.json only loses the preference, not the newest-build fallback
    const pkg = path.dirname(require.resolve('playwright-core/package.json', { paths: [STATE, __dirname] }));
    want = (JSON.parse(fs.readFileSync(path.join(pkg, 'browsers.json'), 'utf8')).browsers.find(b => b.name === wantName) || {}).revision || '';
  } catch {}
  const found = (fs.existsSync(root) ? fs.readdirSync(root) : []).map(d => d.match(new RegExp('^' + dirPrefix + '-(\\d+)$'))).filter(Boolean)
    .map(m => ({ rev: m[1], exe: path.join(root, m[0], exeRel) })).filter(b => fs.existsSync(b.exe))
    .sort((a, b) => (b.rev === want) - (a.rev === want) || Number(b.rev) - Number(a.rev));
  if (!found.length) throw new Error(`no ${dirPrefix} build under ${root} (run: agent-browser install)`);
  return found[0].exe;
}
// What every launch shares: the mode's build, the sandbox and the environment that keeps Chrome in our cgroup.
const launchOptions = () => ({
  executablePath: MODE === 'virtual' ? build('chromium_headless_shell', 'chromium-headless-shell', 'chrome-headless-shell-linux64/chrome-headless-shell')
    : build('chromium', 'chromium', 'chrome-linux64/chrome'),
  chromiumSandbox: SANDBOX, env: CHROME_ENV });
// One throwaway launch with the sandbox on, whatever the environment says: no profile, no socket, no window. To be run
// before a restart, because a browser that cannot make its sandbox exits at once.
async function sandboxTest() {
  let b;
  try {
    const full = MODE !== 'virtual';
    b = await chromium.launch({ ...launchOptions(), chromiumSandbox: true, headless: !full, args: full ? ['--headless=new'] : [] });
    await (await b.newPage()).evaluate(() => 1);
    console.log('ok');
  } catch (e) {
    console.log('failed:', chromeFatal(e) || String(e.message).split('\n')[0]);
    process.exitCode = 1;
  } finally {
    if (b) await b.close();
  }
}
// Extension mode loads every unpacked extension in ext/: a directory with a manifest.json (a downloaded .crx or
// other stray file there is not one).
function extensions() {
  const dir = path.join(STATE, 'ext');
  const list = (fs.existsSync(dir) ? fs.readdirSync(dir).sort() : []).map(d => path.join(dir, d)).filter(d => fs.existsSync(path.join(d, 'manifest.json')));
  // None is a valid box: the owner picks a password manager, or none, and saved sessions still live in the profile
  // (2026-12-09: a box ships with no extension). Refusing to start here left such a box with no default browser.
  return list;
}
let browser;
(async () => {
  if (process.argv[2] === '--sandbox-test') return sandboxTest();
  let context;
  // flock acts on the open file description shared with the child. Keep our descriptor
  // open until exit so even two direct daemon launches cannot both remove and bind a socket.
  const lock = fs.openSync(SOCK + '.lock', fs.constants.O_CREAT | fs.constants.O_NOFOLLOW | fs.constants.O_RDWR, 0o600);
  const locked = spawnSync('flock', ['-n', '-E', '75', '3'], { stdio: ['ignore', 'ignore', 'inherit', lock] });
  if (locked.status === 75) throw new Error('already running or starting at ' + SOCK);
  if (locked.status !== 0) throw new Error('could not lock ' + SOCK + (locked.error ? ': ' + locked.error.message : ''));
  // Never replace a live instance's socket: the old browser would keep running with nothing to reach it.
  if (privateSocket(SOCK)) {
    await new Promise((resolve, reject) => {
      const c = net.connect(SOCK);
      c.on('connect', () => { c.destroy(); reject(new Error('already running at ' + SOCK)); });
      c.on('error', e => e.code === 'ECONNREFUSED' || e.code === 'ENOENT' ? resolve() : reject(e));
    });
  }
  if (MODE === 'ext') {
    const EXTS = extensions().join(',');
    const EXT_ARGS = EXTS ? [`--disable-extensions-except=${EXTS}`, `--load-extension=${EXTS}`] : [];
    // Downloads wait here, on disk, until saveDownload has kept them. Playwright's own place is under /tmp, which is
    // memory on a box with a tmpfs /tmp, and it keeps each file until the browser closes: weeks, for this one.
    const downloadsPath = path.join(FILES, '.downloading');
    fs.mkdirSync(downloadsPath, { recursive: true, mode: 0o700 });
    context = await chromium.launchPersistentContext(path.join(STATE, 'profile-ext'), { ...launchOptions(), downloadsPath, headless: false,
      viewport: { width: 1280, height: 900 }, locale: 'en-US', timezoneId: 'America/New_York',
      userAgent: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36',
      args: [...(process.env.DISPLAY ? [] : ['--headless=new']), ...EXT_ARGS, '--disable-blink-features=AutomationControlled', '--hide-crash-restore-bubble'] });
    browser = { close: () => context.close() };
  } else if (MODE === 'plain') {
    browser = await chromium.launch({ ...launchOptions(), headless: false, args: [...(process.env.DISPLAY ? [] : ['--headless=new']), '--disable-blink-features=AutomationControlled'] });
    context = await browser.newContext({ viewport: { width: 1280, height: 900 }, locale: 'en-US', timezoneId: 'America/New_York',
      userAgent: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36' });
  } else {
    browser = await chromium.launch({ ...launchOptions(), args: ['--disable-blink-features=AutomationControlled'] });
    const version = browser.version().split('.')[0];
    context = await browser.newContext({ viewport: { width: 1280, height: 900 }, locale: 'en-US', timezoneId: 'America/New_York',
      userAgent: `Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${version}.0.0.0 Safari/537.36` });
  }
  let page = context.pages()[0] || await context.newPage();
  const authenticators = new WeakMap();
  async function authenticator(p) {
    if (MODE !== 'virtual') throw new Error('virtual authenticator requires virtual mode');
    if (!p || p.isClosed()) throw new Error('no active page');
    // CDP authenticators belong to a page. Re-entering that page must reuse its
    // session and credentials instead of enabling the authenticator a second time.
    let setup = authenticators.get(p);
    if (!setup) {
      setup = (async () => {
        const cdp = await context.newCDPSession(p);
        try {
          await cdp.send('WebAuthn.enable');
          const { authenticatorId } = await cdp.send('WebAuthn.addVirtualAuthenticator', { options: { protocol: 'ctap2', transport: 'internal',
            hasResidentKey: true, hasUserVerification: true, isUserVerified: true, automaticPresenceSimulation: true } });
          return { cdp, authenticatorId };
        } catch (e) {
          await cdp.detach();
          throw e;
        }
      })();
      authenticators.set(p, setup);
    }
    try { return await setup; } catch (e) {
      if (authenticators.get(p) === setup) authenticators.delete(p);
      throw e;
    }
  }
  async function webauthn(command, params, p) {
    const { cdp, authenticatorId } = await authenticator(p);
    return cdp.send('WebAuthn.' + command, { ...params, authenticatorId });
  }
  if (MODE === 'virtual') await authenticator(page);
  // Named tabs. `page` stays the shared page of requests with no tab name; a tab's pages live only in its own stack
  // (the last one is current), so neither side's commands can land on the other's page. A page belongs to at most
  // one tab and never to a tab and `page` at once.
  const tabs = new Map();              // name -> its page stack and any creations in progress
  const pageTab = new WeakMap();       // Page -> its tab
  const openedBy = new WeakMap();      // popup Page -> the Page that opened it
  const pending = new Set();           // opener-less page events awaiting a newPage reply
  const unassigned = new WeakSet();    // ambiguous pages need an explicit use
  const sharedCommands = new WeakMap();  // a shared page remains shared while a request is using it
  const closingPages = new Set();      // pages already being closed by another service client
  let creating = 0;
  let usedNamedTabs = false;
  function bind(t, p) {
    unassigned.delete(p);
    pageTab.set(p, t);
    t.stack = t.stack.filter(q => q !== p);
    t.stack.push(p);
  }
  function dropEmpty(t) {
    // Keep the name reserved if a replacement page is still opening when the last page closes.
    if (!t.stack.length && !t.creating && tabs.get(t.name) === t) tabs.delete(t.name);
  }
  function release(p) {
    const t = pageTab.get(p);
    pageTab.delete(p);
    pending.delete(p);
    if (!t) return;
    const wasCurrent = t.stack.at(-1) === p;
    t.stack = t.stack.filter(q => q !== p);
    const opener = openedBy.get(p);
    if (wasCurrent && opener && !opener.isClosed() && pageTab.get(opener) === t) bind(t, opener);
    dropEmpty(t);
  }
  function track(p) {
    // The context's 'page' event fires, then the opener's 'popup', in one synchronous step (playwright-core
    // BrowserContext._onPage), so a popup is bound to its opener's tab before anything else can run.
    p.on('popup', pop => { openedBy.set(pop, p); const t = pageTab.get(p); if (t) bind(t, pop); });
    p.on('close', () => release(p));
  }
  function adopt(p) {
    if (p.isClosed() || p === page || pageTab.has(p)) return;
    const opener = openedBy.get(p);
    // The page event precedes the newPage reply. Keep the page out of use and closepage until its creator claims it.
    if (!opener && creating) pending.add(p);
    // Playwright can lose attribution when the opener closes before the popup event. This can arrive even
    // after the last named tab closes. In a session that has used named tabs, require an explicit use of such pages.
    else if ((!opener && usedNamedTabs) || unassigned.has(opener)) unassigned.add(p);
    else page = p;
  }
  async function onShared(p, run) {
    if (!p || p.isClosed()) throw new Error('no active page');
    // A popup or another request can move the shared pointer while this action is still running.
    sharedCommands.set(p, (sharedCommands.get(p) || 0) + 1);
    try { return await run(); }
    finally {
      const remaining = sharedCommands.get(p) - 1;
      if (remaining) sharedCommands.set(p, remaining); else sharedCommands.delete(p);
    }
  }
  async function createPage(t, url) {
    creating++;
    if (t) t.creating++;
    let opened;
    try {
      opened = await context.newPage();
      if (opened.isClosed()) throw new Error('new page closed before it could be opened');
      pending.delete(opened);
      if (t) bind(t, opened); else page = opened;
    } finally {
      if (!--creating) { for (const q of pending) adopt(q); pending.clear(); }
      if (t) { t.creating--; dropEmpty(t); }
    }
    const prepare = async () => {
      if (MODE === 'virtual') await authenticator(opened);
      if (url) await opened.goto(url, { waitUntil: 'domcontentloaded', timeout: 45000 });
      return opened.url();
    };
    return t ? prepare() : onShared(opened, prepare);
  }
  async function closePage(p) {
    if (!process.env.AGENT_BROWSER_SERVICE) return p.close();
    if (closingPages.has(p)) throw new Error('page is already closing');
    closingPages.add(p);
    try {
      // Chromium exits when its last page closes. Count pending closes so concurrent clients leave a blank page.
      if (context.pages().every(q => q.isClosed() || closingPages.has(q))) await createPage();
      await p.close();
    } finally {
      closingPages.delete(p);
    }
  }
  function tabOf(name) {
    usedNamedTabs = true;
    if (!tabs.has(name)) tabs.set(name, { name, stack: [], ready: null, creating: 0 });
    return tabs.get(name);
  }
  async function tabPage(name) {  // the tab's current page; the first command for a name opens its page
    const t = tabOf(name);
    if (!t.stack.length && !t.ready) t.ready = createPage(t).finally(() => { t.ready = null; });
    await t.ready;
    const current = t.stack.at(-1);
    if (!current || current.isClosed()) throw new Error(`tab ${name} has no page`);
    if (MODE === 'virtual') await authenticator(current);
    return current;
  }
  context.pages().forEach(track);
  context.on('page', p => {
    track(p);
    queueMicrotask(() => adopt(p));
    if (MODE === 'virtual') authenticator(p).catch(() => {
      // A popup can close before CDP attaches. Commands can retry setup on an open page.
      if (!p.isClosed()) console.error('WARNING could not initialize the popup virtual authenticator');
    });
  });
  // The owner's view: asks, the hold, the view size and the files folder (see the handlers below).
  const pageIds = new WeakMap();
  const asks = new Map();              // tab name -> its open ask
  let askSeq = 0;
  let holdUntil = 0;
  let activeActions = 0;
  let viewSize = { w: 1280, h: 900 };
  let windowExtra = null;              // window size minus page size, measured once at the default size
  async function deepText(p) {
    const cdp = await context.newCDPSession(p);
    try {
      const { root } = await cdp.send('DOM.getDocument', { depth: -1, pierce: true });
      const out = [];
      const walk = (n, inShadow) => {
        if (inShadow && n.nodeType === 3 && n.nodeValue.trim()) out.push(n.nodeValue.trim());
        for (const c of n.children || []) walk(c, inShadow);
        for (const r of n.shadowRoots || []) walk(r, true);
        if (n.contentDocument) walk(n.contentDocument, inShadow);
      };
      walk(root, false);
      return out.join('\n').slice(0, 4000);
    } finally { await cdp.detach().catch(() => {}); }
  }
  const holdState = () => {
    const on = Date.now() < holdUntil;
    return { on, until: on ? holdUntil : 0, pending: on && activeActions > 0 };
  };
  function findPage(ref) {
    const pages = context.pages().filter(q => !q.isClosed());
    // A polled page ID survives changes in order. Local callers can still give the current index.
    const q = /^\d+$/.test(ref) ? pages[Number(ref)] : pages.find(p => pageIds.get(p) === ref);
    if (!q) throw new Error('no page ' + ref);
    return q;
  }
  async function windowBounds() {
    const q = context.pages().find(x => !x.isClosed());
    if (!q || MODE === 'virtual' || !process.env.DISPLAY) return null;
    const cdp = await context.newCDPSession(q);
    try {
      const { windowId, bounds } = await cdp.send('Browser.getWindowForTarget');
      return { windowId, ...bounds };
    } finally { await cdp.detach().catch(() => {}); }
  }
  async function fitWindow() {
    const b = await windowBounds();
    if (!b) return;
    if (!windowExtra) windowExtra = { w: Math.max(b.width - 1280, 0), h: Math.max(b.height - 900, 0) };
    const q = context.pages().find(x => !x.isClosed());
    const cdp = await context.newCDPSession(q);
    try {
      await cdp.send('Browser.setWindowBounds', { windowId: b.windowId, bounds: { left: 0, top: 0, width: viewSize.w + windowExtra.w, height: viewSize.h + windowExtra.h, windowState: 'normal' } });
    } finally { await cdp.detach().catch(() => {}); }
  }
  // Commands that only read, and the view's own. Everything else acts on a page and waits while the owner drives.
  const WHILE_HELD = new Set(['ping', 'pages', 'state', 'url', 'title', 'text', 'ui', 'shot', 'wait', 'waitfor', 'frames', 'ftext', 'deeptext', 'peek',
    'creds', 'credinfo', 'extid', 'front', 'ask', 'unask', 'dismiss', 'hold', 'viewsize', 'quit']);
  // A file the browser downloads lands where the view can hand it to the owner.
  async function saveDownload(d) {
    const name = path.basename(d.suggestedFilename()).replace(/^\.+/, '') || 'download';
    const folder = path.join(FILES, 'out');
    await fs.promises.mkdir(folder, { recursive: true, mode: 0o700 });
    const pending = await fs.promises.mkdtemp(path.join(folder, '.download-'));
    const file = path.join(pending, 'file');
    try {
      await d.saveAs(file);
      // The listing should see complete downloads and two exports with the same name should both survive.
      let target = name;
      const { name: stem, ext } = path.parse(name);
      for (let n = 1; ; n++) {
        try { await fs.promises.link(file, path.join(folder, target)); break; }
        catch (e) {
          if (e.code !== 'EEXIST') throw e;
          target = `${stem}-${n}${ext}`;
          if (Buffer.byteLength(target) > 255) target = `${randomUUID()}${Buffer.byteLength(ext) <= 219 ? ext : ''}`;
        }
      }
    } finally {
      await fs.promises.rm(pending, { recursive: true });
    }
    // Kept: drop Playwright's copy. A download that could not be kept stays until the browser closes.
    await d.delete().catch(e => console.error('WARNING temporary copy of a download not removed:', e.message));
  }
  const keepDownloads = q => q.on('download', d => saveDownload(d).catch(e => console.error('WARNING download not kept:', e.message)));
  // A page opened after a resize takes the current size; a closed tab takes its ask with it.
  const sized = q => { if (viewSize.w !== 1280 || viewSize.h !== 900) q.setViewportSize({ width: viewSize.w, height: viewSize.h }).catch(() => {}); };
  if (MODE === 'ext') {
    for (const q of context.pages()) keepDownloads(q);
    context.on('page', q => { keepDownloads(q); sized(q); });
    // Pin the window to the corner of the display and learn its frame, so the view can crop to it.
    await fitWindow().catch(e => console.error('WARNING could not place the window:', e.message));
  }
  const NO_PAGE = new Set(['ping', 'quit', 'extid', 'pages', 'use', 'newpage', 'closepage', 'state', 'front', 'ask', 'unask', 'dismiss', 'hold', 'viewsize', 'sweval', 'peek']);
  const H = {
    goto: async (a, p) => { await p.goto(a[0], { waitUntil: 'domcontentloaded', timeout: 45000 }); return p.url(); },
    ping: async () => 'pong',
    url: async (a, p) => p.url(),
    title: async (a, p) => p.title(),
    fill: async (a, p) => { await p.locator(a[0]).first().fill(a[1], { timeout: 15000 }); return 'ok'; },
    type: async (a, p) => { await p.locator(a[0]).first().pressSequentially(a[1], { delay: 40, timeout: 15000 }); return 'ok'; },
    click: async (a, p) => { await p.locator(a[0]).first().click({ timeout: 15000 }); return 'ok'; },
    press: async (a, p) => { await p.keyboard.press(a[0]); return 'ok'; },
    wait: async (a, p) => { await p.waitForTimeout(Number(a[0] || 1000)); return 'ok'; },
    waitfor: async (a, p) => { await p.locator(a[0]).first().waitFor({ timeout: Number(a[1] || 30000) }); return 'ok'; },
    text: async (a, p) => (await p.evaluate(() => document.body ? document.body.innerText : '')).replace(/\n{2,}/g, '\n').slice(0, 4000),
    ui: async (a, p) => p.evaluate(() => [...document.querySelectorAll('input,button,a[href],[role=button],select,textarea')]
      .filter(e => e.offsetParent !== null).slice(0, 80).map(e => `${e.tagName.toLowerCase()}${e.id ? '#' + e.id : ''}${e.name ? '[name=' + e.name + ']' : ''}${e.type ? ':' + e.type : ''} | ${(e.innerText || e.value && e.type !== 'password' && e.value || e.placeholder || e.getAttribute('aria-label') || '').trim().slice(0, 60)}`).join('\n')),
    shot: async (a, p) => { await p.screenshot({ path: a[0], fullPage: false }); return a[0]; },
    eval: async (a, p) => JSON.stringify(await p.evaluate(a[0])),
    creds: async (a, p) => JSON.stringify((await webauthn('getCredentials', {}, p)).credentials),
    credinfo: async (a, p) => JSON.stringify((await webauthn('getCredentials', {}, p)).credentials.map(c => ({ rpId: c.rpId, signCount: c.signCount, resident: c.isResidentCredential, idLen: c.credentialId.length }))),
    addcred: async (a, p) => {
      for (const credential of [].concat(JSON.parse(a[0]))) {
        credential.signCount = Math.max(credential.signCount || 0, Math.floor(Date.now() / 1000) - 1700000000);
        await webauthn('addCredential', { credential }, p);
      }
      return 'ok';
    },
    clearcreds: async (a, p) => { await webauthn('clearCredentials', {}, p); return 'ok'; },
    pages: async (a, p, name) => {
      const cur = name ? tabs.get(name)?.stack.at(-1) : page;
      return context.pages().map((q, i) => {
        const owner = pageTab.get(q);
        const label = owner ? ` [tab ${owner.name}]` : unassigned.has(q) ? ' [unassigned]' : '';
        return `${i}${q === cur ? '*' : ''} ${q.url()}${label}`;
      }).join('\n');
    },
    // A named tab rebinds to page N only if no other tab owns it and the shared page is not it; the shared page
    // never takes a page a tab owns. The check runs again after the awaits, since another tab can claim N meanwhile.
    use: async (a, p, name) => {
      const selected = context.pages()[Number(a[0])];
      if (!selected) throw new Error('no page with that index');
      const check = () => {
        if (selected.isClosed()) throw new Error(`page ${a[0]} is closed`);
        if (pending.has(selected)) throw new Error(`page ${a[0]} is still opening`);
        const owner = pageTab.get(selected);
        if (owner && owner.name !== name) throw new Error(`page ${a[0]} belongs to tab ${owner.name}`);
        if (name && selected === page) throw new Error(`page ${a[0]} is the shared page`);
        if (name && sharedCommands.has(selected)) throw new Error(`page ${a[0]} has a shared command in progress`);
      };
      check();
      await selected.bringToFront();
      if (MODE === 'virtual') await authenticator(selected);
      check();
      if (name) bind(tabOf(name), selected);
      else { unassigned.delete(selected); page = selected; }
      return selected.url();
    },
    newpage: async (a, p, name) => createPage(name ? tabOf(name) : undefined, a[0]),
    // A tab goes back to the page that opened its current one (its stack); the shared page, as before, to the newest page,
    // leaving out the pages tabs own.
    closepage: async (a, p, name) => {
      if (name) {
        const t = tabs.get(name), cur = t && t.stack.at(-1);
        if (!cur) return 'none';
        await closePage(cur);
        release(cur);
        return t.stack.length ? t.stack.at(-1).url() : 'none';
      }
      const cur = page;
      if (cur && !cur.isClosed()) await onShared(cur, () => closePage(cur));
      if (page === cur) page = context.pages().findLast(q => !q.isClosed() && !pending.has(q) && !pageTab.has(q) && !unassigned.has(q));
      return page ? page.url() : 'none';
    },
    extid: async () => { const sw = context.serviceWorkers()[0]; return sw ? sw.url().split('/')[2] : 'none'; },
    mouse: async (a, p) => { await p.mouse.click(Number(a[0]), Number(a[1])); return 'ok'; },
    // ---- the owner's view (agent-browser-view): what its page shows and what the owner can do from it ----
    // One reply for the page's poll: every page with its owner, which one is on top, open asks, the hold, the size.
    state: async () => {
      const quick = (promise, fallback) => Promise.race([promise.catch(() => fallback), new Promise(r => setTimeout(() => r(fallback), 400))]);
      // Which tab is on top: Playwright makes every page report itself visible, so ask the browser through an
      // extension's own tabs API (ext mode has one) and match by address. Without an extension, nothing is marked.
      const sw = context.serviceWorkers()[0];
      const active = sw ? await quick(sw.evaluate(() => chrome.tabs.query({ active: true }).then(ts => ts.map(t => t.url || t.pendingUrl || ''))), []) : [];
      const pages = await Promise.all(context.pages().filter(q => !q.isClosed()).map(async (q, i) => {
        if (!pageIds.has(q)) pageIds.set(q, randomUUID());
        return { i, id: pageIds.get(q), url: q.url().slice(0, 300), title: (await quick(q.title(), '')).slice(0, 120),
          tab: pageTab.get(q)?.name || (q === page ? '' : null), front: active.includes(q.url()) };
      }));
      const openAsks = [...asks.values()].map(a => ({ ...a, pageId: pageIds.get(tabs.get(a.tab)?.stack.at(-1)) ?? null }));
      return JSON.stringify({ pages, asks: openAsks, hold: holdState(), view: viewSize, frame: windowExtra });
    },
    // The owner's click can bring any page forward, whoever owns it.
    front: async (a) => {
      const q = findPage(a[0]);
      await q.bringToFront();
      return q.url();
    },
    // A thread tells the owner it needs them: one open ask per tab, shown in the view until answered or cleared.
    ask: async (a, p, name) => {
      if (!name) throw new Error('ask needs AGENT_BROWSER_TAB so the owner can see which tab');
      if (!tabs.has(name)) throw new Error('open a page in this tab first, so the owner has something to look at');
      const message = String(a[0] || '').replace(/\s+/g, ' ').trim().slice(0, 200);
      if (!message) throw new Error('usage: ask "what you need from the owner"');
      asks.set(name, { id: ++askSeq, tab: name, message, at: Date.now() });
      return `asked (${askSeq}); the owner sees it in the view. Clear it with unask when done`;
    },
    unask: async (a, p, name) => (name && asks.delete(name) ? 'cleared' : 'none'),
    dismiss: async (a) => { for (const [k, v] of asks) if (String(v.id) === String(a[0])) asks.delete(k); return 'ok'; },
    // "I'm driving": while on, commands that act on a page are refused so nothing clicks or types under the owner.
    // It ends by itself so a forgotten switch cannot stall every thread.
    hold: async (a) => {
      if (a[0] === 'on') holdUntil = Date.now() + Math.min(Math.max(Number(a[1]) || 10, 1), 60) * 60000;
      else if (a[0] === 'off') holdUntil = 0;
      else if (a[0] !== undefined && a[0] !== 'state') throw new Error('usage: hold on [minutes]|off|state');
      return JSON.stringify(holdState());
    },
    // The size of every page and of the window, so the view can match the owner's screen. Default 1280x900.
    viewsize: async (a) => {
      if (a.length) {
        const w = Number(a[0]), h = Number(a[1]);
        // The window with its frame must fit the display's 2560x1440 screen, or the bottom of the page is cut off.
        if (!(w >= 800 && w <= 2400 && h >= 600 && h <= 1300)) throw new Error('size must be 800x600 to 2400x1300');
        viewSize = { w: Math.round(w), h: Math.round(h) };
        for (const q of context.pages()) if (!q.isClosed()) await q.setViewportSize({ width: viewSize.w, height: viewSize.h }).catch(() => {});
        await fitWindow();
      }
      return JSON.stringify({ ...viewSize, window: await windowBounds() });
    },
    // Text inside shadow roots, closed ones included (CDP pierces them; selectors, text and ui do not). This is
    // how a password manager's waiting passkey prompt is read without a screenshot.
    deeptext: async (a, p) => deepText(p),
    // The view's status lights read any page's address, visible text and shadow text.
    peek: async (a) => {
      const q = findPage(a[0]);
      const url = q.url();
      const text = await Promise.race([q.evaluate(() => document.body ? document.body.innerText : '').catch(() => ''), new Promise(r => setTimeout(() => r(''), 1500))]);
      const deep = await deepText(q).catch(() => '');
      if (q.url() !== url) throw new Error('page navigated while being read');
      return JSON.stringify({ url, text: text.slice(0, 3000), deep });
    },
    // Runs in the first extension's service worker, for reading an extension's own state (locked, signed out).
    sweval: async (a) => {
      const sw = context.serviceWorkers()[0];
      if (!sw) throw new Error('no extension service worker');
      return JSON.stringify(await sw.evaluate(a[0]));
    },
    // Puts a file the owner dropped on the view (files/in) into a file input on the caller's page.
    upload: async (a, p) => {
      const name = path.basename(String(a[1] || ''));
      if (!name || name.startsWith('.')) throw new Error('usage: upload SELECTOR NAME (a file in ' + path.join(FILES, 'in') + ')');
      await p.locator(a[0]).first().setInputFiles(path.join(FILES, 'in', name), { timeout: 15000 });
      return 'ok';
    },
    // Puts the caller's page on top in the window, so the owner watching the view sees it without hunting for the tab.
    show: async (a, p) => { await p.bringToFront(); return `showing ${p.url()}`; },
    frames: async (a, p) => p.frames().map((f, i) => `${i} ${f.url().slice(0, 110)}`).join('\n'),
    fclick: async (a, p) => { await p.frames().find(f => f.url().includes(a[0])).locator(a[1]).first().click({ timeout: 15000 }); return 'ok'; },
    ffill: async (a, p) => { await p.frames().find(f => f.url().includes(a[0])).locator(a[1]).first().fill(a[2], { timeout: 15000 }); return 'ok'; },
    ftext: async (a, p) => (await p.frames().find(f => f.url().includes(a[0])).evaluate(() => document.body ? document.body.innerText : '')).replace(/\n{2,}/g, '\n').slice(0, 3000),
    // Run as a service (agent-browser-view), this browser holds the owner's sessions and every thread's tabs: a
    // client never ends it. The unit's own stop arrives as SIGTERM.
    quit: async () => {
      if (process.env.AGENT_BROWSER_SERVICE) throw new Error(`this browser is the service ${process.env.AGENT_BROWSER_SERVICE} and stays up; close your own tab with closepage`);
      setTimeout(shutdown, 100); return 'bye';
    },
  };
  let closing = false;
  async function shutdown() {
    if (closing) return;
    closing = true;
    let code = 0;
    try { await browser.close(); } catch (e) { console.error('FATAL closing browser:', e.message); code = 1; }
    try { fs.unlinkSync(PIDFILE); } catch (e) { if (e.code !== 'ENOENT') { console.error('FATAL removing pid file:', e.message); code = 1; } }
    server.close();
    process.exit(code);
  }
  // SIGTERM is how `agent-browser stop` ends a daemon that no longer answers `quit`; closing the browser first
  // leaves no orphaned Chromium behind.
  try { fs.unlinkSync(SOCK); } catch (e) { if (e.code !== 'ENOENT') throw e; }
  const server = net.createServer({ allowHalfOpen: true }, sock => {
    let buf = '';
    sock.on('error', () => {});  // a client that gave up mid-reply (EPIPE) must not take the browser down
    sock.setEncoding('utf8');
    sock.on('data', d => { buf += d; });
    sock.on('end', async () => {
      let out;
      let request;
      try { request = JSON.parse(buf); } catch {}
      try {
        const { cmd: wireCmd, args = [], tab } = request || {};
        if (typeof wireCmd !== 'string' || !Array.isArray(args) || args.some(a => typeof a !== 'string')) throw new Error('invalid request');
        const named = wireCmd.startsWith(TAB_PREFIX);
        if (named ? typeof tab !== 'string' || !TAB_RE.test(tab) : tab !== undefined) throw new Error('invalid request');
        const cmd = named ? wireCmd.slice(TAB_PREFIX.length) : wireCmd;
        if (!Object.hasOwn(H, cmd)) throw new Error('unknown command ' + cmd);
        // The page is picked once, here: a command that outlives a popup or a newpage elsewhere still ends on its own page.
        // Commands that name or list pages, and the liveness and shutdown ones, need no page and so open none for a tab.
        // Even a read in a new named tab creates a page and can steal the owner's focus.
        const actsOnPage = !WHILE_HELD.has(cmd) || (named && !NO_PAGE.has(cmd) && !tabs.get(tab)?.stack.length);
        if (Date.now() < holdUntil && actsOnPage) throw new Error(`the owner is driving the browser until ${new Date(holdUntil).toTimeString().slice(0, 5)}; wait and retry (reads on open pages still work)`);
        for (const name of asks.keys()) if (!tabs.has(name)) asks.delete(name);
        if (actsOnPage) activeActions++;
        try {
          let result;
          if (NO_PAGE.has(cmd)) result = await H[cmd](args, undefined, tab);
          else if (named) result = await H[cmd](args, await tabPage(tab));
          else {
            const p = page;
            result = await onShared(p, () => H[cmd](args, p));
          }
          out = { ok: true, result };
        } finally {
          if (actsOnPage) activeActions--;
        }
      }
      catch (e) { out = { ok: false, error: String(e.message || e).split('\n')[0] }; }
      sock.end(JSON.stringify(out));
    });
  });
  const old = process.umask(0o177);
  try {
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(SOCK, resolve);
    });
    try {
      const fd = fs.openSync(PIDFILE, fs.constants.O_CREAT | fs.constants.O_TRUNC | fs.constants.O_NOFOLLOW | fs.constants.O_WRONLY, 0o600);
      try { fs.fchmodSync(fd, 0o600); fs.writeFileSync(fd, String(process.pid)); } finally { fs.closeSync(fd); }
    } catch (e) {
      server.close();
      throw e;
    }
  } finally {
    process.umask(old);
  }
  for (const sig of ['SIGTERM', 'SIGINT']) process.on(sig, shutdown);
  // A closed browser can no longer handle commands. Release its socket so start
  // does not mistake a disconnected daemon for a working instance.
  if (MODE === 'ext') context.once('close', shutdown);
  else browser.once('disconnected', shutdown);
  console.log('listening', SOCK);
})().catch(async e => {
  // `agent-browser start` shows only the first FATAL line, so Chrome's own reason goes on it.
  console.error('FATAL', chromeFatal(e) ? `${chromeFatal(e)}\n${e.message}` : e.message);
  try { if (browser) await browser.close(); } catch (err) { console.error('FATAL closing browser:', err.message); }
  process.exit(1);
});
