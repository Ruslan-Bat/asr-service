# Stage 1: Build static SPA bundle using locked dependencies (requires frontend/package-lock.json).
FROM node:22-alpine AS builder

WORKDIR /app

COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm \
    NODE_OPTIONS="--dns-result-order=ipv4first" \
    npm ci \
      --prefer-offline \
      --no-audit \
      --no-fund \
      --maxsockets=4 \
      --fetch-retries=5 \
      --fetch-retry-mintimeout=20000 \
      --fetch-retry-maxtimeout=120000

COPY index.html tsconfig.json vite.config.ts ./
COPY src ./src

RUN npm run build

# Stage 2: Serve static files via non-root nginx-unprivileged on port 8080 (read_only compatible).
FROM nginxinc/nginx-unprivileged:1.27-alpine

COPY --chown=101:101 nginx.conf /etc/nginx/nginx.conf
COPY --from=builder --chown=101:101 /app/dist /usr/share/nginx/html

USER 101

EXPOSE 8080

# Bypass /docker-entrypoint.d scripts so container starts cleanly under read_only: true.
ENTRYPOINT []
CMD ["nginx", "-g", "daemon off;"]