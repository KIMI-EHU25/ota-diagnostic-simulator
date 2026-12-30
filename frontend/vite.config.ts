import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';
import { wordsFirst } from './words-first.ts';

const srcDir = decodeURIComponent(new URL('./src/', import.meta.url).pathname).replace(/\/$/, '');

export default defineConfig({
  // A relative base keeps the built page and every asset working from any static
  // subdirectory, without a server rewrite.
  base: './',
  plugins: [
    react(),
    wordsFirst(
      'Loading the recorded comparison. On a slow connection this takes a while. If nothing changes, reload the page.',
    ),
  ],
  resolve: {
    alias: [{ find: /^@\//, replacement: `${srcDir}/` }],
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
  },
  preview: {
    host: '127.0.0.1',
    port: 4173,
    strictPort: true,
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    target: 'es2022',
    sourcemap: false,
  },
});
