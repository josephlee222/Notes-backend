import { defineConfig } from 'vite';
import { viteSingleFile } from 'vite-plugin-singlefile';

// One self-contained HTML file: hosts render it in a sandbox with no network, so every script, style and icon is
// inlined. The MCP server serves dist/app.html as ui://notes/app-<hash>.html.
export default defineConfig({
  plugins: [viteSingleFile({ removeViteModuleLoader: true })],
  oxc: { jsx: { runtime: 'automatic', importSource: 'preact' } },
  build: { rollupOptions: { input: 'app.html' }, target: 'es2022', outDir: 'dist', emptyOutDir: true, assetsInlineLimit: 100_000_000, cssCodeSplit: false, reportCompressedSize: false },
});
