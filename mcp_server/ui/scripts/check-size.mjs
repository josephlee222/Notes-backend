// Fails the build when the card page grows past its budget (gzipped), so cards stay quick to load in every chat.
import { readFileSync } from 'node:fs';
import { gzipSync } from 'node:zlib';

const BUDGET = 60 * 1024;
const html = readFileSync(new URL('../dist/app.html', import.meta.url));
const gz = gzipSync(html, { level: 9 }).length;
const kb = (n) => `${(n / 1024).toFixed(1)} KB`;
console.log(`dist/app.html: ${kb(html.length)}, ${kb(gz)} gzipped (budget ${kb(BUDGET)})`);
if (gz > BUDGET) {
  console.error('Over the size budget. Keep cards small: no large libraries, no inlined fonts.');
  process.exit(1);
}
