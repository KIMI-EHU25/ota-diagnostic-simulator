import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

const srcDir = decodeURIComponent(new URL('./src/', import.meta.url).pathname).replace(/\/$/, '');
const env =
  (globalThis as { process?: { env?: Record<string, string | undefined> } }).process?.env ?? {};
const target = env.OTA_API_TARGET ?? 'http://127.0.0.1:8000';
const targetUrl = new URL(target);
if (targetUrl.hostname !== '127.0.0.1') {
  throw new Error('OTA_API_TARGET must point at 127.0.0.1');
}

export default defineConfig({
  base: './',
  publicDir: false,
  plugins: [react()],
  resolve: { alias: [{ find: /^@\//, replacement: `${srcDir}/` }] },
  server: {
    host: '127.0.0.1',
    port: 5174,
    strictPort: true,
    proxy: { '/api': { target, changeOrigin: false } },
  },
  preview: {
    host: '127.0.0.1',
    port: 4174,
    strictPort: true,
    proxy: { '/api': { target, changeOrigin: false } },
  },
  build: {
    outDir: 'dist-live',
    emptyOutDir: true,
    target: 'es2022',
    sourcemap: false,
    rollupOptions: { input: new URL('./live.html', import.meta.url).pathname },
  },
});
