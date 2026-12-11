// Screenshots of every card against a running Notes MCP server, through dev/host.html.
//   MCP_URL=http://localhost:8001/mcp MCP_TOKEN=ntp_... [BROWSER=chromium|firefox|webkit] node dev/preview.mjs <out-dir> <scenarios.json>
// Cards must look the same in all three engines (Blink, Gecko, WebKit); BROWSER picks one.
// scenarios.json: [{ "name", "tool", "args", "ask", "theme", "width", "height", "steps": [...] }]
// steps: { "click": "<css in the card>" } | { "wait": ms } | { "shot": "<file>" } | { "fullPage": true }
import { readFileSync, mkdirSync } from 'node:fs';
import { createRequire } from 'node:module';

// Playwright comes from wherever it is installed (globally in CI images), not from this package.
const engines = createRequire(import.meta.url)('playwright');
const engine = engines[process.env.BROWSER || 'chromium'];

const [out = 'shots', file] = process.argv.slice(2);
const MCP = process.env.MCP_URL || 'http://localhost:8001/mcp';
const TOKEN = process.env.MCP_TOKEN;
const html = readFileSync(new URL('../dist/app.html', import.meta.url), 'utf8');
const scenarios = JSON.parse(readFileSync(file, 'utf8'));
mkdirSync(out, { recursive: true });

let id = 0;
async function rpc(method, params) {
  const r = await fetch(MCP, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json, text/event-stream', 'MCP-Protocol-Version': '2025-11-25', Authorization: `Bearer ${TOKEN}` },
    body: JSON.stringify({ jsonrpc: '2.0', id: ++id, method, params }),
  });
  const j = await r.json();
  if (j.error) throw new Error(j.error.message);
  return j.result;
}
// Say we can show cards, as Claude or ChatGPT would.
await rpc('initialize', { protocolVersion: '2025-11-25', clientInfo: { name: 'dev-host', version: '1' },
  capabilities: { extensions: { 'io.modelcontextprotocol/ui': { mimeTypes: ['text/html;profile=mcp-app'] } } } });
await new Promise((r) => setTimeout(r, 300));

const browser = await engine.launch();
for (const s of scenarios) {
  const page = await browser.newPage({ viewport: { width: s.width || 760, height: s.height || 900 }, deviceScaleFactor: s.scale || 2,
    colorScheme: s.theme === 'dark' ? 'dark' : 'light', reducedMotion: s.reducedMotion ? 'reduce' : 'no-preference' });
  page.on('console', (m) => m.type() === 'error' && console.error(`[${s.name}]`, m.text()));
  await page.exposeFunction('hostCallTool', (name, args) => rpc('tools/call', { name, arguments: args }));
  await page.goto(new URL('./host.html', import.meta.url).href);
  if (s.width) await page.evaluate((w) => document.documentElement.style.setProperty('--col', `${w}px`), s.width);
  await page.evaluate((a) => window.runCard(a), { html, tool: s.tool, args: s.args, ask: s.ask, theme: s.theme, holdResult: s.holdResult });
  await page.waitForTimeout(700);
  const card = page.frameLocator('#card');
  for (const step of s.steps || [{ shot: `${s.name}.png` }]) {
    if (step.click) await card.locator(step.click).first().click();
    if (step.finish) await page.evaluate(() => window.finishCard());
    if (step.wait) await page.waitForTimeout(step.wait);
    if (step.shot) await page.screenshot({ path: `${out}/${step.shot}`, fullPage: true });
    if (step.log) console.log(s.name, JSON.stringify(await page.evaluate(() => window.hostLog)));
  }
  await page.close();
}
await browser.close();
