# The live page.  Build context: the root of the repository.

# Node 22.24.0 with npm 10.9.9, Debian 12 slim
FROM node:22.24.0-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS base

FROM base AS build
WORKDIR /app
COPY .node-version .python-version ./
COPY scripts/check-versions.sh scripts/check-versions.sh
COPY frontend/package.json frontend/package-lock.json frontend/.npmrc frontend/
# A wrong Node or npm ends the build here.
RUN scripts/check-versions.sh node npm
WORKDIR /app/frontend
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build:live

FROM base
WORKDIR /app/frontend
COPY --from=build /app/frontend/node_modules node_modules
COPY --from=build /app/frontend/dist-live dist-live
COPY frontend/package.json frontend/vite.live.config.ts frontend/vite.container.config.ts frontend/words-first.ts ./
USER node
EXPOSE 5173
# Not through npm: Vite gets the stop signal itself.  The native loader reads the
# configuration without writing a temporary file, so the file system can be read-only.
CMD ["node", "node_modules/vite/bin/vite.js", "preview", "--config", "vite.container.config.ts", "--configLoader", "native"]
