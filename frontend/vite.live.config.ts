import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';
import type { Connect, Plugin, ProxyOptions } from 'vite';
import { wordsFirst } from './words-first.ts';

const srcDir = decodeURIComponent(new URL('./src/', import.meta.url).pathname).replace(/\/$/, '');
const env =
  (globalThis as { process?: { env?: Record<string, string | undefined> } }).process?.env ?? {};
const target = env.OTA_API_TARGET ?? 'http://127.0.0.1:8000';
const targetUrl = new URL(target);
if (targetUrl.hostname !== '127.0.0.1') {
  throw new Error('OTA_API_TARGET must point at 127.0.0.1');
}

const proxy: Record<string, ProxyOptions> = {
  '/api': {
    target,
    changeOrigin: false,
    configure: (proxyServer) => {
      const server = proxyServer as unknown as {
        on: (
          event: 'proxyRes',
          handler: (
            up: { complete: boolean; on: (event: 'close', handler: () => void) => void },
            req: unknown,
            down: { destroy: () => void },
          ) => void,
        ) => void;
      };
      server.on('proxyRes', (up, _req, down) => {
        up.on('close', () => {
          if (!up.complete) down.destroy();
        });
      });
    },
  },
};

/** `/` leads to the technician's document. */
const openLivePage: Connect.NextHandleFunction = (request, response, next) => {
  const { url = '' } = request as unknown as { url?: string };
  const [pathname, query] = url.split('?', 2);
  if (pathname !== '/') {
    next();
    return;
  }
  response.writeHead(302, { Location: `/live.html${query ? `?${query}` : ''}` });
  response.end();
};
const startPage: Plugin = {
  name: 'start-page',
  configureServer: (server) => void server.middlewares.use(openLivePage),
  configurePreviewServer: (server) => void server.middlewares.use(openLivePage),
};

/** Three documents of their own: the technician, the lab and the evaluation. */
const DOCUMENTS = ['live.html', 'lab.html', 'evaluation.html'];
const wait = 'On a slow connection this takes a while. If nothing changes, reload the page.';

export default defineConfig({
  // No fallback: an unknown address is 404.
  appType: 'mpa',
  base: './',
  publicDir: false,
  plugins: [
    react(),
    wordsFirst({
      'live.html': `Loading the live comparison. ${wait}`,
      'lab.html': `Loading the lab. ${wait}`,
      'evaluation.html': `Loading the evaluation. ${wait}`,
    }),
    startPage,
  ],
  // The comparison page is part of the published recorded page too, which has no such links.
  define: { 'import.meta.env.LIVE_DOCUMENT': 'true' },
  resolve: { alias: [{ find: /^@\//, replacement: `${srcDir}/` }] },
  server: {
    host: '127.0.0.1',
    port: 5174,
    strictPort: true,
    proxy,
  },
  preview: {
    host: '127.0.0.1',
    port: 4174,
    strictPort: true,
    proxy,
  },
  build: {
    outDir: 'dist-live',
    emptyOutDir: true,
    target: 'es2022',
    sourcemap: false,
    rollupOptions: {
      input: DOCUMENTS.map((name) => decodeURIComponent(new URL(name, import.meta.url).pathname)),
    },
  },
});
