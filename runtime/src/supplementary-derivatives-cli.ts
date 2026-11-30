import { execFile } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { promisify } from 'node:util';
import path from 'node:path';
import { repoRoot } from './production-paths.js';
import { runDerivatives } from './supplementary-derivatives.js';

const [file, flag] = process.argv.slice(2);
if (!file || flag !== '--enable') throw new Error('usage: supplementary-derivatives-cli CONFIG --enable');
const config = JSON.parse(await readFile(file, 'utf8')) as { root: string; python: string };
const admit = async () => { await promisify(execFile)(config.python,
  ['-B', path.join(repoRoot, 'deploy/linux/derivatives/launch.py'), 'check'], { timeout: 15000, maxBuffer: 65536 }); };
const result = await runDerivatives(config.root, config.python, { enabled: true, admit });
console.log(JSON.stringify(result));
if ('state' in result && result.state === 'STOPPED_WITH_ERRORS') process.exitCode = 2;
