import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ProxyOptions } from 'vite';

const load = async () => {
  vi.resetModules();
  return (await import('../vite.container.config.ts')).default;
};

describe('the page in a container', () => {
  afterEach(() => vi.unstubAllEnvs());

  it('has exactly one allowed target, the service of compose.yaml', async () => {
    const proxy = (await load()).preview?.proxy ?? {};
    expect(Object.keys(proxy)).toEqual(['/api']);
    expect((proxy['/api'] as ProxyOptions).target).toBe('http://backend:8000');
  });

  it('keeps the rule of the live page that a broken answer breaks the connection', async () => {
    const proxy = (await load()).preview?.proxy ?? {};
    expect((proxy['/api'] as ProxyOptions).configure).toBeTypeOf('function');
  });

  it('cannot be pointed somewhere else by the environment', async () => {
    vi.stubEnv('OTA_API_TARGET', 'http://127.0.0.1:9999');
    const proxy = (await load()).preview?.proxy ?? {};
    expect((proxy['/api'] as ProxyOptions).target).toBe('http://backend:8000');
    vi.stubEnv('OTA_API_TARGET', 'http://example.invalid:8000');
    await expect(load()).rejects.toThrow('must point at 127.0.0.1');
  });
});
