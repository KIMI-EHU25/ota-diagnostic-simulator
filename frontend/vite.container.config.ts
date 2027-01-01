import { defineConfig, mergeConfig } from 'vite';
import live from './vite.live.config.ts';

/**
 * The live page inside the container network.  `vite.live.config.ts` accepts only an API on
 * 127.0.0.1, and that stays as it is.  In a container 127.0.0.1 is the page's own container,
 * so this file names the one other allowed target: the service `backend` of `compose.yaml`.
 * It is a constant on purpose.  No environment variable can point the page somewhere else.
 */
export const CONTAINER_API_TARGET = 'http://backend:8000';

export default mergeConfig(
  live,
  defineConfig({
    preview: {
      // The inside of the container.  compose.yaml publishes the port on 127.0.0.1 only.
      host: '0.0.0.0',
      port: 5173,
      proxy: { '/api': { target: CONTAINER_API_TARGET } },
    },
  }),
);
