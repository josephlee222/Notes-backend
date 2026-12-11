// Compares the cards' copied colours and motion values with the web app's, so the two can't drift apart.
// Usage: npm run check-tokens -- ../../../Notes-frontend
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

const front = process.argv[2];
if (!front) {
  console.error('Give the path to a Notes-frontend checkout.');
  process.exit(2);
}
const css = readFileSync(new URL('../src/tokens.css', import.meta.url), 'utf8').toLowerCase();
const read = (p) => readFileSync(join(front, p), 'utf8').toLowerCase();
const sources = { 'src/theme.js': read('src/theme.js'), 'src/motion/tokens.js': read('src/motion/tokens.js'), 'src/notes.js': read('src/notes.js') };
const expected = [
  ['src/theme.js', '#8a5a00'], ['src/theme.js', '#4d3d10'], ['src/theme.js', '#ffe082'], ['src/theme.js', '#1f1a00'],
  ['src/motion/tokens.js', 'cubic-bezier(0.2, 0, 0, 1)'], ['src/motion/tokens.js', 'cubic-bezier(0.05, 0.7, 0.1, 1)'],
  ['src/motion/tokens.js', 'cubic-bezier(0.3, 0, 0.8, 0.15)'],
];
const tints = [...sources['src/notes.js'].matchAll(/light: '(#[0-9a-f]{6})', dark: '(#[0-9a-f]{6})'/g)].flatMap((m) => [m[1], m[2]]);
let bad = 0;
for (const [file, value] of [...expected, ...tints.map((t) => ['src/notes.js', t])]) {
  if (!sources[file].includes(value)) { console.error(`${file} no longer has ${value}: update the check`); bad++; }
  else if (!css.includes(value)) { console.error(`tokens.css is missing ${value} from ${file}`); bad++; }
}
const durs = [...sources['src/motion/tokens.js'].matchAll(/(short|medium|long)(\d): (\d+)/g)];
for (const [, k, n, ms] of durs) {
  if (css.includes(`--dur-${k}${n}:`) && !css.includes(`--dur-${k}${n}: ${ms}ms`)) { console.error(`--dur-${k}${n} should be ${ms}ms`); bad++; }
}
console.log(bad ? `${bad} difference(s)` : 'Cards match the web app.');
process.exit(bad ? 1 : 0);
