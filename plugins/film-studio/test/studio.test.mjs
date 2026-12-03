import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { mkdirSync, readFileSync, statSync, symlinkSync, utimesSync, writeFileSync } from 'node:fs';
import { basename, join } from 'node:path';
import { folderIn } from './helpers.mjs';

const { changed, withoutAddress, openBrowser, openIsolated, showEditor, findChromium, previewIn, setPreviewIn, PREVIEW_FLAGS, seedProfile, giveLocalize, localizeIn, films, studio, noteOpened, lastOpened } = await import('../lib/studio.mjs');
const { Project, Refused, OPENFILM_HOME, PLUGIN } = await import('../lib/paths.mjs');

/** A stand-in for spawn that writes down what it was asked and answers as told. */
function starter(how = 'spawn') {
  const seen = [];
  const start = (program, args, options) => {
    seen.push({ program, args, options });
    const child = new EventEmitter();
    child.unref = () => { child.unreffed = true; };
    setImmediate(() => child.emit(how, new Error('no such program')));
    return child;
  };
  return { start, seen };
}

test('openBrowser shows only addresses of the editor', async () => {
  const { start, seen } = starter();
  for (const url of ['http://example.com/', 'https://127.0.0.1:4000/', 'http://127.0.0.1.evil.example:80/', 'http://localhost:4000/', 'http://127.0.0.1/', 'http://127.0.0.1:4000',
    'http://127.0.0.1:4000/ x', 'http://127.0.0.1:4000/;calc', 'http://127.0.0.1:4000/\nx', 'http://127.0.0.1:4000/"', 'file:///etc/passwd', 'calc.exe', '', 'http://127.0.0.1:1/', 'http://127.0.0.1:123456/',
    'http://user@127.0.0.1:4000/', 'http://127.0.0.1:4000/`x`', "http://127.0.0.1:4000/'x", 'http://127.0.0.1:4000/<x>', 'http://127.0.0.1:4000/$(x)']) {
    assert.throws(() => openBrowser(url, { platform: 'linux', start }), Refused, JSON.stringify(url));
  }
  assert.throws(() => openBrowser(undefined, { start }), Refused);
  assert.equal(seen.length, 0, 'nothing was started');
});

test('openBrowser picks the program of each system', async () => {
  const url = 'http://127.0.0.1:4173/studio?key=abc-1_2.3~%20&x=y+z';
  for (const [platform, program, args] of [
    ['linux', 'xdg-open', [url]],
    ['freebsd', 'xdg-open', [url]],
    ['darwin', '/usr/bin/open', [url]],
    ['win32', 'rundll32.exe', ['url.dll,FileProtocolHandler', url]],
  ]) {
    const { start, seen } = starter();
    assert.equal(await openBrowser(url, { platform, start }), true, platform);
    assert.equal(seen.length, 1);
    assert.equal(seen[0].program, program, platform);
    assert.deepEqual(seen[0].args, args, platform);
    assert.equal(seen[0].options.detached, true);
    assert.equal(seen[0].options.stdio, 'ignore');
  }
});

test('openBrowser says false when the program cannot start', async () => {
  const { start } = starter('error');
  assert.equal(await openBrowser('http://127.0.0.1:4173/', { platform: 'linux', start }), false);
});

test('findChromium finds Edge, Chrome or Chromium where each system keeps them', () => {
  const only = (file) => (candidate) => candidate === file;
  const win = { ProgramFiles: 'C:\\Program Files', 'ProgramFiles(x86)': 'C:\\Program Files (x86)', LOCALAPPDATA: 'C:\\Users\\a\\AppData\\Local' };
  const edge = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';
  assert.deepEqual(findChromium({ platform: 'win32', env: win, exists: only(edge) }), { name: 'Microsoft Edge', program: edge });
  const chrome = 'C:\\Users\\a\\AppData\\Local\\Google\\Chrome\\Application\\chrome.exe';
  assert.deepEqual(findChromium({ platform: 'win32', env: win, exists: only(chrome) }), { name: 'Google Chrome', program: chrome });
  const mac = '/Users/a/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
  assert.deepEqual(findChromium({ platform: 'darwin', env: {}, home: '/Users/a', exists: only(mac) }), { name: 'Google Chrome', program: mac });
  assert.deepEqual(findChromium({ platform: 'linux', env: { PATH: '/bin:/usr/bin' }, exists: only('/usr/bin/chromium') }), { name: 'Chromium', program: '/usr/bin/chromium' });
  assert.equal(findChromium({ platform: 'linux', env: { PATH: '/usr/bin' }, exists: () => false }), null);
  assert.equal(findChromium({ platform: 'win32', env: {}, exists: () => true }), null, 'no folders to look in');
});

test('openIsolated starts the browser on the plugin\'s profile, with the network closed, and only for the editor', async () => {
  const profile = join(folderIn('profile'), 'p');
  const { start, seen } = starter();
  const browser = { name: 'Chromium', program: '/usr/bin/chromium' };
  assert.throws(() => openIsolated('http://example.com/', browser, { profile, start }), Refused);
  assert.equal(seen.length, 0);
  const url = 'http://127.0.0.1:4747/projects/x?key=abc';
  assert.equal(await openIsolated(url, browser, { profile, start }), true);
  assert.equal(seen[0].program, '/usr/bin/chromium');
  assert.equal(seen[0].args[0], `--user-data-dir=${profile}`);
  assert.equal(seen[0].args.at(-1), `--app=${url}`);
  for (const flag of PREVIEW_FLAGS) assert.ok(seen[0].args.includes(flag), flag);
  assert.ok(PREVIEW_FLAGS.some((flag) => flag.startsWith('--host-resolver-rules=MAP * ~NOTFOUND')));
  assert.ok(PREVIEW_FLAGS.includes('--disable-extensions') && PREVIEW_FLAGS.includes('--proxy-server=http://127.0.0.1:9'));
  assert.equal(JSON.parse(readFileSync(join(profile, 'Default', 'Preferences'), 'utf8')).webrtc.ip_handling_policy, 'disable_non_proxied_udp');
  assert.equal(seen[0].options.detached, true);
  assert.ok(statSync(profile).isDirectory());
  assert.equal(await openIsolated(url, browser, { profile, start: starter('error').start }), false);
});

test('seedProfile keeps what the browser wrote and puts WebRTC back to closed', () => {
  const profile = folderIn('seed');
  seedProfile(profile);
  const file = join(profile, 'Default', 'Preferences');
  writeFileSync(file, JSON.stringify({ browser: { window: 1 }, webrtc: { ip_handling_policy: 'default', other: true } }));
  seedProfile(profile);
  const prefs = JSON.parse(readFileSync(file, 'utf8'));
  assert.deepEqual(prefs.browser, { window: 1 });
  assert.deepEqual(prefs.webrtc, { ip_handling_policy: 'disable_non_proxied_udp', other: true, multiple_routes_enabled: false, nonproxied_udp_enabled: false });
  writeFileSync(file, 'not json');
  seedProfile(profile);
  assert.equal(JSON.parse(readFileSync(file, 'utf8')).webrtc.ip_handling_policy, 'disable_non_proxied_udp');
});

test('showEditor never falls back to the person\'s browser: a window of its own, or nothing and the reason', async () => {
  const url = 'http://127.0.0.1:4747/projects/x?key=abc';
  const profile = join(folderIn('show'), 'p');
  const edge = { name: 'Microsoft Edge', program: 'C:\\msedge.exe' };
  /** The two ways to show it, each with a stand-in for spawn that writes down what it was asked. */
  const ways = (ownWindow = 'spawn') => {
    const window = starter(ownWindow);
    const system = starter();
    return {
      window, system,
      isolated: (address, browser) => openIsolated(address, browser, { profile, start: window.start }),
      own: (address) => openBrowser(address, { platform: 'win32', start: system.start }),
    };
  };

  // a browser was found, but it is not a program: on Windows spawn throws at once
  const throwing = starter();
  const thrown = await showEditor(url, {
    system: false, find: () => edge,
    isolated: (address, browser) => openIsolated(address, browser, { profile, start: () => { throw Object.assign(new Error('spawn UNKNOWN'), { code: 'UNKNOWN' }); } }),
    own: (address) => openBrowser(address, { platform: 'win32', start: throwing.start }),
  });
  assert.equal(thrown.unavailable, 'Microsoft Edge could not be started');
  assert.equal(throwing.seen.length, 0, 'the person\'s browser was not opened');

  // a browser was found, but it could not be started
  let w = ways('error');
  assert.deepEqual(await showEditor(url, { system: false, find: () => edge, isolated: w.isolated, own: w.own }),
    { shown: false, where: 'own', unavailable: 'Microsoft Edge could not be started', browser: 'Microsoft Edge' });
  assert.equal(w.window.seen.length, 1, 'the window of its own was tried');
  assert.equal(w.system.seen.length, 0, 'the person\'s browser was not opened');

  // no browser was found
  w = ways();
  const none = await showEditor(url, { system: false, find: () => null, isolated: w.isolated, own: w.own });
  assert.equal(none.shown, false);
  assert.match(none.unavailable, /no Microsoft Edge, Google Chrome or Chromium/);
  assert.equal(w.window.seen.length + w.system.seen.length, 0, 'nothing was started');

  // it opens
  w = ways();
  assert.deepEqual(await showEditor(url, { system: false, find: () => edge, isolated: w.isolated, own: w.own }), { shown: true, where: 'own', browser: 'Microsoft Edge' });
  assert.equal(w.system.seen.length, 0);

  // the person's own browser only when they said so
  w = ways();
  assert.deepEqual(await showEditor(url, { system: true, find: () => edge, isolated: w.isolated, own: w.own }), { shown: true, where: 'system' });
  assert.equal(w.window.seen.length, 0);
  assert.deepEqual(w.system.seen[0].args, ['url.dll,FileProtocolHandler', url]);

  // by default it is what the settings say: a window of its own
  assert.equal(previewIn(), 'own');
  w = ways('error');
  assert.equal((await showEditor(url, { find: () => edge, isolated: w.isolated, own: w.own })).shown, false);
  assert.equal(w.system.seen.length, 0);
  setPreviewIn('system');
  w = ways();
  assert.equal((await showEditor(url, { find: () => edge, isolated: w.isolated, own: w.own })).where, 'system');
  setPreviewIn('own');
});

test('previewIn is own until the person chooses their own browser', () => {
  assert.equal(previewIn(), 'own');
  setPreviewIn('system');
  assert.equal(previewIn(), 'system');
  assert.throws(() => setPreviewIn('other'), Refused);
  setPreviewIn('own');
  assert.equal(previewIn(), 'own');
});

test('giveLocalize copies lib/localize.mjs into a film, and only when it is a film', () => {
  const root = folderIn('studio');
  const project = new Project(root);
  const film = join(root, 'f');
  mkdirSync(film);
  giveLocalize(film, project);
  assert.throws(() => statSync(localizeIn(film)), 'no film.html, no copy');
  writeFileSync(join(film, 'film.html'), '<p>');
  giveLocalize(film, project);
  const source = readFileSync(join(PLUGIN, 'lib', 'localize.mjs'), 'utf8');
  assert.equal(localizeIn(film), join(film, '.film', 'film-studio', 'localize.mjs'));
  assert.equal(readFileSync(localizeIn(film), 'utf8'), source);
  // up to date: not written again
  utimesSync(localizeIn(film), 1000, 1000);
  giveLocalize(film, project);
  assert.equal(statSync(localizeIn(film)).mtimeMs, 1_000_000);
  // out of date: replaced
  writeFileSync(localizeIn(film), 'old');
  giveLocalize(film, project);
  assert.equal(readFileSync(localizeIn(film), 'utf8'), source);
});

test('giveLocalize will not write through a link out of the project', (t) => {
  const base = folderIn('studio');
  const root = join(base, 'p');
  const film = join(root, 'f');
  mkdirSync(film, { recursive: true });
  mkdirSync(join(base, 'out'));
  writeFileSync(join(film, 'film.html'), '<p>');
  try { symlinkSync(join(base, 'out'), join(film, '.film'), 'junction'); } catch { t.skip('links cannot be made here'); return; }
  assert.throws(() => giveLocalize(film, new Project(root)), Refused);
  assert.throws(() => statSync(join(base, 'out', 'film-studio')));
});

test('films finds films to depth 3 and skips node_modules, hidden and other folders', () => {
  const root = folderIn('films');
  const project = new Project(root);
  const make = (path, at) => {
    mkdirSync(join(root, path), { recursive: true });
    writeFileSync(join(root, path, 'film.html'), '<p>');
    utimesSync(join(root, path, 'film.html'), at, at);
  };
  make('.', 5000);
  make('a', 4000);
  make('b/c', 3000);
  make('b/c/d', 2000);
  make('b/c/d/e', 1000); // depth 4: too deep
  make('node_modules/x', 9000);
  make('.hidden/x', 9000);
  make('assets/x', 9000);
  make('vendor/x', 9000);
  make('dist/x', 9000);
  writeFileSync(join(root, 'a', 'a.mp4'), 'twelve bytes');
  const found = films(project);
  assert.deepEqual(found.map((film) => film.folder), [root, join(root, 'a'), join(root, 'b/c'), join(root, 'b/c/d')]);
  assert.deepEqual(found.map((film) => film.name), [basename(root), 'a', 'c', 'd']);
  assert.ok(found.every((film) => film.exists && film.shown === film.folder && typeof film.modified === 'string'));
  assert.deepEqual(found[1].video, { path: join(root, 'a', 'a.mp4'), shown: join(root, 'a', 'a.mp4'), bytes: 12 });
  assert.equal(found[0].video, null);
});

test('a film changes when a page, style or picture of it does, not when it is rendered', () => {
  const root = folderIn('changed');
  assert.equal(changed(root), null);
  const put = (name, at) => { mkdirSync(join(root, name, '..'), { recursive: true }); writeFileSync(join(root, name), 'x'); utimesSync(join(root, name), at, at); };
  put('film.html', 1000);
  assert.equal(changed(root), 1_000_000);
  put('title.html', 2000);
  assert.equal(changed(root), 2_000_000);
  put('assets/vendor/a/b.css', 3000);
  assert.equal(changed(root), 3_000_000);
  for (const name of ['film.mp4', 'sound.wav', '.film/cache/x.png', 'node_modules/x/y.js']) put(name, 9000);
  assert.equal(changed(root), 3_000_000);
});

test('withoutAddress takes out the editor\'s address and key', () => {
  const printed = 'Studio http://127.0.0.1:4747/open?key=0123456789abcdef0123456789abcdef0123456789abcdef\n'
    + 'at http://localhost:4748/x, "agentKey":"fedcba9876543210fedcba9876543210" key=0123456789abcdef0123 [::1]\n'
    + 'https://fonts.googleapis.com/css2?family=Inter stays, and so does a key of 3 letters: key=abc';
  const out = withoutAddress(printed);
  for (const gone of ['4747', '4748', '0123456789abcdef', 'fedcba9876543210', '127.0.0.1', 'localhost']) assert.ok(!out.includes(gone), gone);
  assert.ok(out.includes('https://fonts.googleapis.com/css2?family=Inter') && out.includes('key=abc'), out);
});

test('films: none, and a project with no films', () => {
  assert.deepEqual(films(new Project(folderIn('films'))), []);
});

test('studio() says whether the editor runs, and keeps its address to itself', () => {
  assert.deepEqual(studio(), { running: false });
  mkdirSync(OPENFILM_HOME, { recursive: true });
  writeFileSync(join(OPENFILM_HOME, 'run.json'), JSON.stringify({ pid: process.pid, origin: 'http://127.0.0.1:4173', key: 'k' }));
  assert.deepEqual(studio(), { running: true });
  writeFileSync(join(OPENFILM_HOME, 'run.json'), JSON.stringify({ pid: 2 ** 22 + 12345, origin: 'x', key: 'k' }));
  assert.deepEqual(studio(), { running: false });
  writeFileSync(join(OPENFILM_HOME, 'run.json'), 'not json');
  assert.deepEqual(studio(), { running: false });
});

test('the last film opened is remembered, if it is in the project', () => {
  const root = folderIn('last');
  const project = new Project(root);
  assert.equal(lastOpened(project), null);
  noteOpened(join(root, 'f'));
  const last = lastOpened(project);
  assert.equal(last.folder, join(root, 'f'));
  assert.equal(last.shown, join(root, 'f'));
  assert.match(last.at, /^\d{4}-\d\d-\d\dT/);
  noteOpened(join(folderIn('last'), 'g'));
  assert.equal(lastOpened(project), null);
});
