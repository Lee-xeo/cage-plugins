// The editor (OpenFilm's Studio) and the project's films: opening the editor in
// the person's own browser, which films there are, and a small picture of each.
import { createHash } from 'node:crypto';
import { spawn } from 'node:child_process';
import { copyFileSync, existsSync, mkdirSync, readFileSync, readdirSync, realpathSync, rmSync, statSync, writeFileSync } from 'node:fs';
import path, { basename, join } from 'node:path';
import { CACHE, DATA, HOME, OPENFILM_HOME, PLUGIN, Refused } from './paths.mjs';
import { outputsOf } from './jobs.mjs';
import { openfilm, parseOpen } from './openfilm.mjs';
import { ffmpeg } from './runtime.mjs';

const json = (file) => { try { return JSON.parse(readFileSync(file, 'utf8')); } catch { return null; } };

/**
 * Text without the editor's address or key, which open it with the person's
 * rights: OpenFilm prints them where it opens the editor itself.
 */
export const withoutAddress = (text) => String(text)
  .replace(/https?:\/\/(?:127\.0\.0\.1|localhost|\[::1\]):\d+[^\s"'<>)]*/gi, '(the editor)')
  .replace(/\b(key|agentKey|x-studio-key)(["']?\s*[=:]\s*["']?)[0-9a-f]{16,}/gi, '$1$2…');

/** Whether the editor runs. Its address and key stay where they are. */
export function studio() {
  const run = json(join(OPENFILM_HOME, 'run.json'));
  if (!run?.pid) return { running: false };
  try { process.kill(run.pid, 0); return { running: true }; } catch { return { running: false }; }
}

/** Only an address of the editor is ever opened: it is told by what it must look like. */
function editorAddress(url) {
  if (!/^http:\/\/127\.0\.0\.1:\d{2,5}\/[\w\-.~%/?=&+]*$/.test(url)) throw new Refused('that is not an address of the editor');
}

/** Show an address of the editor in the person's own browser. */
export function openBrowser(url, { platform = process.platform, start = spawn } = {}) {
  editorAddress(url);
  const [program, args] = platform === 'win32' ? ['rundll32.exe', ['url.dll,FileProtocolHandler', url]]
    : platform === 'darwin' ? ['/usr/bin/open', [url]] : ['xdg-open', [url]];
  return new Promise((done) => {
    let child;
    try { child = start(program, args, { detached: true, stdio: 'ignore', windowsHide: true }); } catch { done(false); return; }
    child.on('error', () => done(false));
    child.on('spawn', () => { child.unref(); done(true); });
  });
}

/**
 * The browser the editor is shown in by default: one of the computer's
 * Chromium browsers (Edge, Chrome, Chromium), started on a profile of the
 * plugin's own, so none of the person's sign-ins, cookies or extensions are
 * there, and with the network closed but for this computer's own addresses,
 * as the drawing browser has it. The film's pages run in it.
 */
export const PREVIEW_FLAGS = [
  '--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1 , EXCLUDE localhost',
  '--proxy-server=http://127.0.0.1:9', // what is not this computer goes to a port that answers nothing (an address by number too)
  '--dns-prefetch-disable',
  '--no-first-run', '--no-default-browser-check', '--disable-extensions', '--disable-sync', '--disable-default-apps',
  '--disable-background-networking', '--disable-component-update',
];

/**
 * WebRTC, which no page policy covers, is closed by the profile's own
 * preferences: no UDP but through a proxy, and the proxy answers nothing. (The
 * command-line switch for it is not heeded by the browsers of today.)
 */
export const PREVIEW_PREFERENCES = { webrtc: { ip_handling_policy: 'disable_non_proxied_udp', multiple_routes_enabled: false, nonproxied_udp_enabled: false } };

/** Make the plugin's profile, or bring its preferences back to what they must be. */
export function seedProfile(profile) {
  const file = join(profile, 'Default', 'Preferences');
  mkdirSync(join(profile, 'Default'), { recursive: true });
  const kept = json(file) ?? {};
  writeFileSync(file, JSON.stringify({ ...kept, webrtc: { ...(kept.webrtc ?? {}), ...PREVIEW_PREFERENCES.webrtc } }));
}

/** A Chromium browser of this computer's, by what it is called, or null. */
export function findChromium({ platform = process.platform, env = process.env, exists = existsSync, home = HOME } = {}) {
  const places = platform === 'win32'
    ? [['Microsoft Edge', 'Microsoft\\Edge\\Application\\msedge.exe'], ['Google Chrome', 'Google\\Chrome\\Application\\chrome.exe'], ['Chromium', 'Chromium\\Application\\chrome.exe']]
      .flatMap(([name, rest]) => [env.ProgramFiles, env['ProgramFiles(x86)'], env.LOCALAPPDATA].filter(Boolean).map((root) => [name, path.win32.join(root, rest)]))
    : platform === 'darwin'
      ? [['Microsoft Edge', 'Microsoft Edge.app/Contents/MacOS/Microsoft Edge'], ['Google Chrome', 'Google Chrome.app/Contents/MacOS/Google Chrome'], ['Chromium', 'Chromium.app/Contents/MacOS/Chromium']]
        .flatMap(([name, rest]) => ['/Applications', path.posix.join(home, 'Applications')].map((root) => [name, path.posix.join(root, rest)]))
      : [['Microsoft Edge', 'microsoft-edge'], ['Microsoft Edge', 'microsoft-edge-stable'], ['Google Chrome', 'google-chrome'], ['Google Chrome', 'google-chrome-stable'], ['Chromium', 'chromium'], ['Chromium', 'chromium-browser']]
        .flatMap(([name, program]) => (env.PATH ?? '').split(':').filter(Boolean).map((dir) => [name, path.posix.join(dir, program)]));
  const found = places.find(([, file]) => exists(file));
  return found ? { name: found[0], program: found[1] } : null;
}

/** Show an address of the editor in a window of its own, on the plugin's profile; false when it cannot start. */
export function openIsolated(url, browser, { profile = join(DATA, 'preview-profile'), start = spawn } = {}) {
  editorAddress(url);
  seedProfile(profile);
  return new Promise((done) => {
    let child;
    // a program that is not one fails at once on Windows, and later elsewhere
    try { child = start(browser.program, [`--user-data-dir=${profile}`, ...PREVIEW_FLAGS, `--app=${url}`], { detached: true, stdio: 'ignore', windowsHide: false }); } catch { done(false); return; }
    child.on('error', () => done(false));
    child.on('spawn', () => { child.unref(); done(true); });
  });
}

/** Where the person would rather the editor were shown: 'own' (a window of its own, the default) or 'system'. */
export function previewIn() {
  return json(join(DATA, 'preferences.json'))?.preview === 'system' ? 'system' : 'own';
}
export function setPreviewIn(where) {
  if (!['own', 'system'].includes(where)) throw new Refused('preview is own or system');
  mkdirSync(DATA, { recursive: true });
  writeFileSync(join(DATA, 'preferences.json'), `${JSON.stringify({ ...(json(join(DATA, 'preferences.json')) ?? {}), preview: where })}\n`);
}

/**
 * Show the editor at its address where the person chose. In a window of its own
 * unless they chose their own browser (`system`, from their settings or from
 * their answer just now): when that window cannot be had, nothing is opened and
 * the reason is given, for the person to choose.
 */
export async function showEditor(url, { system = previewIn() === 'system', find = findChromium, isolated = openIsolated, own = openBrowser } = {}) {
  if (system) return { shown: await own(url), where: 'system' };
  const browser = find();
  if (!browser) return { shown: false, where: 'own', unavailable: 'no Microsoft Edge, Google Chrome or Chromium was found on this computer', browser: null };
  if (!await isolated(url, browser)) return { shown: false, where: 'own', unavailable: `${browser.name} could not be started`, browser: browser.name };
  return { shown: true, where: 'own', browser: browser.name };
}

/**
 * Open a film in the editor (made if it is not there), and show the editor
 * unless a page of it is open already (showEditor). The address holds the
 * person's key, so it is never answered. `system`: the person said to use their
 * own browser this time.
 */
export async function openEditor(folder, project, { system = false } = {}) {
  // A project's folder is one only when a film is in it: the film gets a folder of its own otherwise.
  if (folder === project.root && !existsSync(join(folder, 'film.html'))) throw new Refused('the film needs a folder of its own inside the project');
  const answer = await openfilm(['open', folder], { cwd: project.root, agent: false });
  const opened = parseOpen(`${answer.stdout}\n${answer.stderr}`);
  if (answer.code !== 0 || !opened.url) throw new Refused(withoutAddress((answer.stderr || answer.stdout).trim()) || 'the editor did not start');
  giveLocalize(folder, project);
  if (opened.alreadyOpen) return { folder, alreadyOpen: true, shown: true, where: null };
  return { folder, alreadyOpen: false, ...await showEditor(opened.url, { system: system || previewIn() === 'system' }) };
}

/** Where a film's copy of lib/localize.mjs is. */
export const localizeIn = (folder) => join(folder, '.film', 'film-studio', 'localize.mjs');

/** Put lib/localize.mjs where the caller can run it: in the film's folder, which they reach too. */
export function giveLocalize(folder, project) {
  if (!existsSync(join(folder, 'film.html'))) return;
  const to = project.inside(localizeIn(folder), 'a file');
  const from = join(PLUGIN, 'lib', 'localize.mjs');
  if (existsSync(to) && readFileSync(to, 'utf8') === readFileSync(from, 'utf8')) return;
  mkdirSync(path.dirname(to), { recursive: true });
  copyFileSync(from, to);
}

const STATE = join(DATA, 'state.json');
export function noteOpened(folder) {
  mkdirSync(DATA, { recursive: true });
  writeFileSync(STATE, JSON.stringify({ lastOpened: { folder, at: new Date().toISOString() } }));
}

const within = (root, folder) => { const back = path.relative(root, folder); return back !== '..' && !back.startsWith(`..${path.sep}`) && !path.isAbsolute(back); };

export function lastOpened(project) {
  const last = json(STATE)?.lastOpened;
  return last?.folder && within(project.root, last.folder) ? { ...last, shown: last.folder } : null;
}

const SKIP = new Set(['node_modules', 'assets', 'scenes', 'dist', 'build', 'target', 'vendor']);
const DEEP = 3;
const MOST_FOLDERS = 600;
const MOST_FILMS = 40;

/** Mark a film as shown already: the editor is opened by film_open, not by a look or a render. */
export function markShown(folder) {
  const marks = join(folder, '.film');
  mkdirSync(marks, { recursive: true });
  if (!existsSync(join(marks, 'opened'))) writeFileSync(join(marks, 'opened'), '');
}

const OF_A_FILM = /\.(html?|css|m?js|json|svg|png|jpe?g|webp|gif)$/i;

/** When a film last changed: film.html, or a page, style, script or picture beside it or in a folder of it; null without film.html. */
export function changed(folder) {
  let newest;
  try { newest = statSync(join(folder, 'film.html')).mtimeMs; } catch { return null; }
  let looked = 0;
  const look = (dir, deep) => {
    let entries = [];
    try { entries = readdirSync(dir, { withFileTypes: true }); } catch { /* not readable */ }
    for (const entry of entries) {
      if (entry.name.startsWith('.') || entry.name === 'node_modules' || (looked += 1) > 400) continue;
      if (entry.isDirectory()) { if (deep < DEEP) look(join(dir, entry.name), deep + 1); } else if (entry.isFile() && OF_A_FILM.test(entry.name)) {
        try { newest = Math.max(newest, statSync(join(dir, entry.name)).mtimeMs); } catch { /* gone */ }
      }
    }
  };
  look(folder, 0);
  return newest;
}

/** One film as the page lists it. */
function film(folder) {
  const at = changed(folder);
  const modified = at === null ? null : new Date(at).toISOString();
  let video = null;
  for (const ext of ['mp4', 'webm', 'mov']) {
    const file = join(folder, `${basename(folder)}.${ext}`);
    try { video = { path: file, shown: file, bytes: statSync(file).size }; break; } catch { /* not rendered */ }
  }
  return { folder, shown: folder, name: basename(folder), modified, exists: modified !== null, video };
}

/** The films in the project's folder, changed last first. */
export function films(project) {
  const found = [];
  let looked = 0;
  let level = [project.root];
  for (let deep = 0; deep <= DEEP && level.length; deep += 1) {
    const next = [];
    for (const folder of level) {
      if ((looked += 1) > MOST_FOLDERS || found.length >= MOST_FILMS) break;
      if (existsSync(join(folder, 'film.html'))) found.push(film(folder));
      let entries = [];
      try { entries = readdirSync(folder, { withFileTypes: true }); } catch { /* not readable */ }
      for (const entry of entries) if (entry.isDirectory() && !entry.name.startsWith('.') && !SKIP.has(entry.name)) next.push(join(folder, entry.name));
    }
    level = next;
  }
  return found.sort((a, b) => String(b.modified).localeCompare(String(a.modified)));
}

let turn = Promise.resolve();

/** A small picture of the film. One at a time: each may start a browser. */
export function thumbnail(folder) {
  const result = turn.then(() => makeThumbnail(folder));
  turn = result.catch(() => {});
  return result;
}

async function makeThumbnail(folder) {
  const at = changed(folder);
  if (at === null) throw new Refused('there is no film.html in the folder');
  // the cover the person chose in the editor, else a frame. (Not the editor's own poster: it may be the one before the last change.)
  const cover = ['jpg', 'jpeg', 'png', 'webp'].map((ext) => join(folder, '.film', `cover.${ext}`)).find((file) => existsSync(file) && within(folder, realpathSync(file)));
  const hash = (text) => createHash('sha1').update(text).digest('hex').slice(0, 20);
  const thumbs = join(CACHE, 'thumbs');
  const mine = `${hash(folder)}-`;
  const name = `${mine}${hash(`${at}\n${cover ? statSync(cover).mtimeMs : ''}`)}.jpg`;
  const target = join(thumbs, name);
  if (!existsSync(target)) {
    mkdirSync(thumbs, { recursive: true });
    let source = cover;
    if (!source) {
      markShown(folder);
      const looked = await openfilm(['look', '1'], { cwd: folder, seconds: 55 });
      source = outputsOf(looked.stdout, folder).find((file) => /\.(jpe?g|png)$/i.test(file) && existsSync(file));
      if (!source) throw new Refused(`no picture of the film yet: ${(looked.stderr || looked.stdout).trim().split('\n').pop() || 'it may be empty'}`);
    }
    if (!ffmpeg(['-i', source, '-vf', 'scale=320:-2', '-frames:v', '1', '-q:v', '6', target]) || !existsSync(target)) throw new Refused('the picture could not be made smaller (is ffmpeg installed?)');
    for (const old of readdirSync(thumbs)) if (old.startsWith(mine) && old !== name) rmSync(join(thumbs, old), { force: true });
  }
  return `data:image/jpeg;base64,${readFileSync(target).toString('base64')}`;
}
