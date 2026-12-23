import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';

const srcDir = decodeURIComponent(new URL('./src/', import.meta.url).pathname).replace(/\/$/, '');

// Unit tests run in plain Node: no jsdom, happy-dom or other DOM shim is installed.
// Test React output with react-dom/server, pure state machines and data functions;
// everything that needs a real browser belongs to Playwright (`e2e/`).
export default defineConfig({
  plugins: [react()],
  resolve: {
    // Keep the `@/` -> `src/` alias in step with vite.config.ts and tsconfig.json.
    alias: [{ find: /^@\//, replacement: `${srcDir}/` }],
  },
  test: {
    environment: 'node',
    globals: true,
    include: ['src/**/*.{test,spec}.{ts,tsx}', 'tests/**/*.{test,spec}.{ts,tsx}'],
    exclude: ['e2e/**', 'node_modules/**', 'dist/**'],
    restoreMocks: true,
  },
});
