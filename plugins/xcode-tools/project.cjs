'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { execFileSync } = require('node:child_process');

function within(folder, candidate) {
  const relative = path.relative(folder, candidate);
  return relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative);
}

// A build may specify a path that does not exist yet. Resolve all existing
// parents, including symlinks, before accepting its destination.
function canonical(candidate) {
  let current = candidate;
  const missing = [];
  while (!fs.lstatSync(current, { throwIfNoEntry: false })) {
    missing.unshift(path.basename(current));
    current = path.dirname(current);
  }
  return path.join(fs.realpathSync(current), ...missing);
}

function asObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function readWorkspaces(result, idField) {
  const rows = new Map();
  function visit(value) {
    if (Array.isArray(value)) {
      value.forEach(visit);
    } else if (asObject(value)) {
      if (typeof value[idField] === 'string' && typeof value.workspacePath === 'string') {
        rows.set(value[idField], value.workspacePath);
      }
      for (const field of ['workspaces', 'windows', 'tabs', 'result', 'results', 'message', 'text']) {
        if (Object.hasOwn(value, field)) visit(value[field]);
      }
    } else if (typeof value === 'string') {
      const text = value.trim();
      if (text.startsWith('{') || text.startsWith('[')) {
        try { return visit(JSON.parse(text)); } catch (error) {
          if (!(error instanceof SyntaxError)) throw error;
        }
      }
      // Both the original windows API and the workspace API have shipped
      // catalogs as one human-readable line per workspace.
      const pattern = new RegExp('^\\s*[-*•]?\\s*' + idField + '\\s*:\\s*([^,\\s]+)\\s*,\\s*workspacePath\\s*:\\s*(.+?)\\s*$');
      for (const line of text.split('\n')) {
        const match = line.match(pattern);
        if (match) rows.set(match[1], match[2]);
      }
    }
  }
  visit(result.structuredContent);
  visit(result.content);
  return Array.from(rows, ([id, workspacePath]) => ({ [idField]: id, workspacePath }));
}

const mobileWorkflows = new Set((
  'boot_sim build_device build_macos build_run_device build_run_macos build_run_sim build_sim ' +
  'clean discover_projs get_app_bundle_id get_coverage_report get_device_app_path get_file_coverage ' +
  'get_mac_app_path get_mac_bundle_id get_sim_app_path install_app_device install_app_sim ' +
  'launch_app_device launch_app_sim launch_mac_app list_devices list_schemes list_sims open_sim ' +
  'record_sim_video screenshot show_build_settings snapshot_ui stop_app_device stop_app_sim stop_mac_app ' +
  'test_device test_macos test_sim'
).split(' '));

const projectInputs = new Set(['workspaceRoot', 'scanPath', 'workspacePath', 'projectPath', 'outputFile']);
const artifactInputs = new Set(['appPath', 'derivedDataPath', 'testProductsPath', 'xctestrunPath', 'xcresultPath']);
const globalAppleTools = new Set([
  'DocumentationSearch', 'XcodeListTemplates', 'DeviceInteractionStartSession',
  'DeviceInteractionSynthesize', 'DeviceInteractionEndSession',
]);

class Project {
  constructor(folder, stateDirectory) {
    this.root = fs.realpathSync(folder);
    if (!fs.statSync(this.root).isDirectory()) throw new Error('The selected project must be a folder.');
    const hash = createHash('sha256').update(this.root).digest('hex').slice(0, 24);
    this.mobileCwd = path.join(stateDirectory, 'projects', hash);
    // MobileBuildMCP v2.7.1 workspace-identity.ts derives its output directory from its cwd.
    // Resolve the private cwd after creation, so aliases such as /var and /private/var agree.
    this.mobileOutputs = null;
    this.devicePids = new Set();
    this.bundleIds = new Set();
    this.appleSessionKeys = new Set();
  }

  prepareMobile() {
    fs.mkdirSync(this.mobileCwd, { recursive: true, mode: 0o700 });
    const cwd = fs.realpathSync(this.mobileCwd);
    const digest = createHash('sha256').update(cwd).digest('hex').slice(0, 12);
    this.mobileOutputs = path.join(os.homedir(), 'Library', 'Developer', 'MobileBuildMCP',
      'workspaces', path.basename(cwd) + '-' + digest);
    return cwd;
  }

  checkedPath(value, allowArtifacts = false) {
    if (typeof value !== 'string' || !value.trim() || value.includes('\0')) {
      throw new Error('A nonempty file path is required.');
    }
    const expanded = value.startsWith('~/') ? path.join(os.homedir(), value.slice(2)) : value;
    const resolved = canonical(path.resolve(this.root, expanded));
    if (within(this.root, resolved) ||
        (allowArtifacts && this.mobileOutputs && within(canonical(this.mobileOutputs), resolved))) return resolved;
    throw new Error('The path is outside the selected project and its build outputs.');
  }

  mobileArgs(tool, input) {
    const args = { ...input };
    if (tool.name === 'discover_projs') args.workspaceRoot ??= this.root;
    if (tool.name === 'screenshot') args.returnFormat ??= 'base64';
    const fields = tool.inputSchema.properties || {};
    if ('projectPath' in fields && !args.projectPath && !args.workspacePath &&
        !(tool.name.startsWith('test_') && (args.testProductsPath || args.xctestrunPath))) {
      throw new Error('Supply projectPath or workspacePath inside the selected project.');
    }
    for (const [key, value] of Object.entries(args)) {
      if (projectInputs.has(key) || artifactInputs.has(key)) {
        args[key] = this.checkedPath(value, artifactInputs.has(key));
      }
    }
    if (tool.name === 'discover_projs' && input.scanPath && !path.isAbsolute(input.scanPath)) {
      args.scanPath = this.checkedPath(path.join(args.workspaceRoot, input.scanPath));
    }
    if (Array.isArray(args.extraArgs)) {
      for (const argument of args.extraArgs) {
        if (typeof argument !== 'string') throw new Error('Each extraArgs entry must be a string.');
        if (/^-(project|workspace|scheme|target|alltargets|destination|derivedDataPath|testProductsPath|xctestrun|resultBundlePath|resultStreamPath|archivePath|exportPath)(=|$)/i.test(argument) ||
            /^(SRCROOT|SOURCE_ROOT|PROJECT_DIR|SYMROOT|OBJROOT|DSTROOT|BUILD_DIR|CONFIGURATION_BUILD_DIR|TARGET_BUILD_DIR)\s*=/i.test(argument)) {
          throw new Error('Use the named project, destination and output inputs instead of redirecting them through extraArgs.');
        }
        const value = argument.includes('=') ? argument.slice(argument.indexOf('=') + 1) : argument;
        if (path.isAbsolute(value) || value.startsWith('~/') || value.startsWith('../')) this.checkedPath(value, true);
      }
    }
    if (tool.name === 'stop_mac_app') {
      // Upstream uses killall for a name. Resolve a single matching executable
      // and verify its live path even across server restarts or PID reuse.
      if (!args.processId) {
        if (typeof args.appName !== 'string' || !/^[\p{L}\p{N} _.-]+$/u.test(args.appName) || args.appName.startsWith('-')) {
          throw new Error('Supply the app executable name or its positive processId.');
        }
        const literalName = args.appName.replace(/\./g, '\\.');
        const pids = execFileSync('/usr/bin/pgrep', ['-x', literalName], { encoding: 'utf8' }).trim().split(/\s+/);
        if (pids.length !== 1) throw new Error('More than one process has that name. Supply its processId.');
        args.processId = Number(pids[0]);
      }
      if (!Number.isSafeInteger(args.processId) || args.processId <= 0) throw new Error('Supply a positive processId.');
      const executable = execFileSync('/bin/ps', ['-ww', '-p', String(args.processId), '-o', 'comm='], { encoding: 'utf8' }).trim();
      if (!path.isAbsolute(executable) || !this.checkedPath(executable, true).includes('.app/Contents/MacOS/')) {
        throw new Error('The process must be an app from this project or its build outputs.');
      }
      delete args.appName;
    }
    if (tool.name === 'stop_app_device' && !this.devicePids.has(args.deviceId + '/' + args.processId)) {
      throw new Error('Use the deviceId and processId returned when this plugin launched the app.');
    }
    if (tool.name === 'stop_app_sim' &&
        !this.bundleIds.has(args.bundleId)) {
      throw new Error('First obtain the project app identifier with get_app_bundle_id or a build-and-run tool.');
    }
    return args;
  }

  recordMobile(name, args, result) {
    if (result.isError || result.structuredContent?.didError) return;
    const data = result.structuredContent?.data;
    if (!data) return;
    // The released tools put bundle IDs and PIDs in data or data.artifacts.
    for (const row of [data, data.artifacts, data.summary, data.request]) {
      if (!row) continue;
      if (typeof row.bundleId === 'string' &&
          (/^get_(mac_|app_)?bundle_id$/.test(name) || /^(build_run_|launch_)/.test(name))) {
        this.bundleIds.add(row.bundleId);
      }
      if (row.processId && ['build_run_device', 'launch_app_device'].includes(name)) this.devicePids.add(args.deviceId + '/' + row.processId);
    }
    if (name === 'stop_app_device') this.devicePids.delete(args.deviceId + '/' + args.processId);
  }

  workspaces(result, idField) {
    return readWorkspaces(result, idField).filter(row => {
      if (!path.isAbsolute(row.workspacePath)) return false;
      try { return within(this.root, fs.realpathSync(row.workspacePath)); } catch (error) {
        if (['ENOENT', 'ENOTDIR', 'EACCES', 'EPERM'].includes(error.code)) return false;
        throw error;
      }
    });
  }

  selectWorkspace(entries, idField, requested) {
    if (requested !== undefined) {
      if (entries.some(entry => entry[idField] === requested)) return requested;
    } else if (entries.length === 1) {
      return entries[0][idField];
    } else if (idField === 'workspaceIdentifier') {
      // Xcode 27 can report a window-tab ID and a service ID for the same file.
      // Its workspace selector accepts that canonical file path unambiguously.
      const paths = new Set(entries.map(entry => fs.realpathSync(entry.workspacePath)));
      if (paths.size === 1) return paths.values().next().value;
    }
    throw new Error('Select an open workspace inside the current project. List open workspaces for its identifier, or open the project in Xcode.');
  }

  appleArgs(tool, input) {
    const args = { ...input };
    if (tool.name === 'XcodeOpenWorkspace') {
      args.path = this.checkedPath(args.path);
      if (!/\.(xcworkspace|xcodeproj)$/i.test(args.path)) throw new Error('Select a .xcworkspace or .xcodeproj inside this project.');
    } else if (tool.name === 'XcodeNewProject') {
      args.destinationPath = this.checkedPath(args.destinationPath);
      if (typeof args.productName !== 'string' || !args.productName || args.productName === '.' ||
          args.productName === '..' || path.basename(args.productName) !== args.productName) {
        throw new Error('The project name must be one filename.');
      }
    } else {
      // Relative navigator paths have Xcode group semantics; pass their spelling through.
      for (const [key, value] of Object.entries(args)) {
        if (typeof value !== 'string' || !/(^path$|Path$)/.test(key)) continue;
        if (value.split('/').includes('..')) throw new Error('Use a path within the selected Xcode project.');
        if (value) this.checkedPath(value);
      }
    }
    const sessionKey = args.interactionSessionKey ?? args.interactSessionKey;
    if (sessionKey !== undefined && !this.appleSessionKeys.has(sessionKey)) {
      throw new Error('Use the interaction key returned by a session started for this project.');
    }
    return args;
  }

  recordApple(name, args, result) {
    if (result.isError) return;
    if (['DeviceInteractionStartSession', 'DeviceInteractionStartWorkspaceSession'].includes(name)) {
      const key = result.structuredContent?.interactionSessionKey;
      if (typeof key === 'string') this.appleSessionKeys.add(key);
    } else if (name === 'DeviceInteractionEndSession') {
      this.appleSessionKeys.delete(args.interactionSessionKey);
    }
  }
}

module.exports = { Project, mobileWorkflows, globalAppleTools, asObject };
