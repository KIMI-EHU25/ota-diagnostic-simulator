#!/usr/bin/env node
// Minimal static file server for the built comparison page.
//
// It serves frontend/dist below a subpath and deliberately has no SPA fallback:
// unknown files are 404, so Playwright exercises the same relative-asset and
// no-rewrite behaviour as a plain static host.
//
// Defaults match playwright.config.ts:
//   http://127.0.0.1:4173/ota-demo/
// Override with SERVE_HOST, SERVE_PORT and SERVE_BASE_PATH (e.g. "/").
import { createReadStream } from 'node:fs';
import { stat } from 'node:fs/promises';
import { createServer } from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const distRoot = path.resolve(here, '../../dist');

const host = process.env.SERVE_HOST ?? '127.0.0.1';
const port = Number(process.env.SERVE_PORT ?? 4173);
const rawBase = process.env.SERVE_BASE_PATH ?? '/ota-demo/';
const trimmedBase = rawBase.replace(/^\/+/, '').replace(/\/+$/, '');
const basePath = trimmedBase === '' ? '/' : `/${trimmedBase}/`;

const MIME_TYPES = {
  '.css': 'text/css; charset=utf-8',
  '.html': 'text/html; charset=utf-8',
  '.ico': 'image/x-icon',
  '.jpeg': 'image/jpeg',
  '.jpg': 'image/jpeg',
  '.js': 'text/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.map': 'application/json; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.png': 'image/png',
  '.svg': 'image/svg+xml',
  '.txt': 'text/plain; charset=utf-8',
  '.wasm': 'application/wasm',
  '.webmanifest': 'application/manifest+json; charset=utf-8',
  '.webp': 'image/webp',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.xml': 'application/xml; charset=utf-8',
};

function sendText(response, status, text, extraHeaders = {}) {
  const body = Buffer.from(text, 'utf8');
  response.writeHead(status, {
    'Content-Type': 'text/plain; charset=utf-8',
    'Content-Length': body.length,
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    ...extraHeaders,
  });
  response.end(body);
}

async function resolveFile(response, relative, hadTrailingSlash) {
  // `relative` comes from the URL path below the base path and is already decoded.
  const candidate = path.resolve(distRoot, relative);
  if (candidate !== distRoot && !candidate.startsWith(`${distRoot}${path.sep}`)) {
    sendText(response, 403, 'Forbidden');
    return null;
  }

  let file = candidate;
  let info = await stat(file).catch(() => null);

  if (info?.isDirectory()) {
    if (!hadTrailingSlash) {
      response.writeHead(308, { Location: `${basePath}${relative}/` });
      response.end();
      return null;
    }
    file = path.join(file, 'index.html');
    info = await stat(file).catch(() => null);
  }

  if (!info?.isFile()) {
    sendText(response, 404, 'Not found');
    return null;
  }
  return { file, size: info.size };
}

const server = createServer(async (request, response) => {
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    sendText(response, 405, 'Method not allowed', { Allow: 'GET, HEAD' });
    return;
  }

  let pathname;
  try {
    pathname = decodeURIComponent(new URL(request.url ?? '/', `http://${host}`).pathname);
  } catch {
    sendText(response, 400, 'Bad request');
    return;
  }

  if (basePath !== '/' && pathname === basePath.slice(0, -1)) {
    response.writeHead(308, { Location: basePath });
    response.end();
    return;
  }

  if (!pathname.startsWith(basePath)) {
    sendText(response, 404, 'Not found');
    return;
  }

  const relative = pathname.slice(basePath.length).replace(/^\/+/, '');
  const resolved = await resolveFile(response, relative, pathname.endsWith('/'));
  if (!resolved) {
    return;
  }

  const extension = path.extname(resolved.file).toLowerCase();
  response.writeHead(200, {
    'Content-Type': MIME_TYPES[extension] ?? 'application/octet-stream',
    'Content-Length': resolved.size,
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
  });

  if (request.method === 'HEAD') {
    response.end();
    return;
  }

  const stream = createReadStream(resolved.file);
  stream.on('error', () => {
    response.destroy();
  });
  stream.pipe(response);
});

server.listen(port, host, () => {
  process.stdout.write(`Serving built page at http://${host}:${port}${basePath}\n`);
});

function shutdown() {
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 500).unref();
}

process.on('SIGINT', shutdown);
process.on('SIGTERM', shutdown);
