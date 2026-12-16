import { build } from 'esbuild';
import { writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const outHtml = resolve(__dirname, '..', 'bin', 'dashboard.html');

const result = await build({
  entryPoints: [resolve(__dirname, 'main.ts')],
  bundle: true,
  minify: true,
  format: 'iife',
  target: ['es2022'],
  write: false,
});

const js = result.outputFiles[0].text.replace(/<\/script>/gi, '<\\/script>');

const html = `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Agent Usage Hub</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    html, body {
      width: 100%;
      height: 100%;
      overflow: hidden;
      background: var(--color-background-primary, #020617);
      color: var(--color-text-primary, #e2e8f0);
      font-family: var(--font-sans, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif);
    }
    #hub-frame {
      width: 100%;
      height: 100%;
      border: 0;
      display: block;
      background: transparent;
    }
    #status-overlay {
      position: fixed;
      inset: 0;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 10px;
      padding: 24px;
      text-align: center;
      background: var(--color-background-primary, #020617);
      z-index: 10;
    }
    #status-title { font-size: 14px; font-weight: 600; }
    #status-desc { font-size: 12px; color: var(--color-text-secondary, #94a3b8); max-width: 360px; line-height: 1.5; }
    .actions { display: flex; gap: 8px; margin-top: 6px; }
    button {
      border: 1px solid var(--color-border-primary, #334155);
      background: var(--color-background-secondary, #0f172a);
      color: var(--color-text-primary, #e2e8f0);
      padding: 6px 12px;
      border-radius: 8px;
      font-size: 12px;
      cursor: pointer;
    }
    button.primary {
      background: #4f46e5;
      border-color: #4f46e5;
      color: #ffffff;
    }
  </style>
</head>
<body>
  <div id="status-overlay">
    <div id="status-title">正在连接 Agent Usage Hub</div>
    <div id="status-desc">初始化 MCP App 通道...</div>
    <div class="actions">
      <button id="btn-retry" class="primary" type="button" style="display:none">重试连接</button>
      <button id="btn-external" type="button">浏览器打开</button>
    </div>
  </div>
  <iframe id="hub-frame" allow="clipboard-write"></iframe>
  <script>${js}</script>
</body>
</html>
`;

writeFileSync(outHtml, html, 'utf-8');
console.log('Built single-file MCP App HTML:', outHtml, `(${html.length} bytes)`);
