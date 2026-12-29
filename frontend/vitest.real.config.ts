import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';

const srcDir = decodeURIComponent(new URL('./src/', import.meta.url).pathname).replace(/\/$/, '');

// The real-backend test is run only by scripts/check-live-source.sh; `npm test` does not include it.
export default defineConfig({
  plugins: [react()],
  resolve: { alias: [{ find: /^@\//, replacement: `${srcDir}/` }] },
  test: { environment: 'node', include: ['tests-real/**/*.test.ts'], restoreMocks: true },
});
