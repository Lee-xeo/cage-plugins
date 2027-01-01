'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { createHash } = require('node:crypto');
const { execFileSync } = require('node:child_process');

const config = path.join(__dirname, 'runtime');
const lock = fs.readFileSync(path.join(config, 'package-lock.json'));
const digest = createHash('sha256').update(lock).digest('hex');
const { dependencies } = require('./runtime/package.json');
const dataRoot = process.env.XDG_DATA_HOME;
const data = path.join(dataRoot && path.isAbsolute(dataRoot) ? dataRoot : path.join(os.homedir(), '.local', 'share'), 'cage-xcode-tools');
const target = path.join(data, 'runtime-' + digest);
const previous = path.join(data, 'runtime-' + dependencies.mobilebuildmcp);

function installed(dir) {
  const installedLock = path.join(dir, 'package-lock.json');
  return fs.existsSync(installedLock) && fs.readFileSync(installedLock).equals(lock) &&
    fs.existsSync(path.join(dir, 'node_modules', '@modelcontextprotocol', 'sdk', 'dist', 'cjs', 'server', 'index.js')) &&
    fs.existsSync(path.join(dir, 'node_modules', 'mobilebuildmcp', 'build', 'cli.js'));
}

// Reuse an installation from the earlier standalone installer when its lock matches.
const runtime = installed(target) ? target : installed(previous) ? previous : target;

function prepare() {
  if (!installed(runtime)) {
    fs.mkdirSync(data, { recursive: true, mode: 0o700 });
    const staging = fs.mkdtempSync(path.join(data, '.xcode-tools-install-'));
    try {
      for (const file of ['package.json', 'package-lock.json']) {
        fs.copyFileSync(path.join(config, file), path.join(staging, file));
      }
      execFileSync('npm', ['ci', '--engine-strict', '--omit=dev', '--ignore-scripts', '--no-audit', '--no-fund',
        '--registry=https://registry.npmjs.org'], { cwd: staging, stdio: 'inherit' });
      if (!installed(staging)) throw new Error('npm did not produce the locked Xcode Tools runtime.');
      try {
        fs.renameSync(staging, target);
      } catch (error) {
        // Two profiles can finish preparing the same locked runtime at once.
        if (!['EEXIST', 'ENOTEMPTY'].includes(error.code)) throw error;
        if (!installed(target)) throw new Error('Move the incomplete runtime aside and run setup again: ' + target);
      }
    } finally {
      fs.rmSync(staging, { recursive: true, force: true });
    }
  }
  console.log('Xcode Tools runtime ready: ' + runtime);
}

if (require.main === module) {
  try {
    prepare();
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}

module.exports = { data, runtime, installed };
