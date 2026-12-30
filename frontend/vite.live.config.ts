import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';
import type { ProxyOptions } from 'vite';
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

export default defineConfig({
  base: './',
  publicDir: false,
  plugins: [
    react(),
    wordsFirst(
      'Loading the live comparison. On a slow connection this takes a while. If nothing changes, reload the page.',
    ),
  ],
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
    rollupOptions: { input: new URL('./live.html', import.meta.url).pathname },
  },
});
