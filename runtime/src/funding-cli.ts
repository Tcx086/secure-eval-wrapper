import { runFunding } from './funding.js';

const [root, python, seconds = '1800', flag] = process.argv.slice(2);
if (!root || !python || flag !== undefined && flag !== '--enable') throw new Error('usage: funding-cli ROOT PYTHON [SECONDS] [--enable]');
const result = await runFunding(root, python, Number(seconds) * 1000, flag === '--enable');
console.log(JSON.stringify(result));
if ('production_coverage_certified' in result && Object.values(result.sources).some(s => s.state === 'TERMINAL')) process.exitCode = 2;
