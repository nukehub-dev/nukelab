# Build stage
FROM node:24-alpine@sha256:4ba75f835bb8802193e4c114572113d4b26f95f6f094f4b5229d2a77773e0afc AS builder

WORKDIR /app

# Build-time arg for the CDN base URL. Leave unset to serve assets from /.
ARG VITE_CDN_URL

# Copy package files (including .npmrc: legacy-peer-deps is required for
# eslint-plugin-jsx-a11y against ESLint 10)
COPY package*.json .npmrc ./
RUN npm ci

# Copy source and build
COPY . .
RUN npm run build && find dist -name '*.map' -delete

# Production stage
FROM docker.io/library/nginx:alpine@sha256:fb4658584bd9a916ffb6f6e365f97c25cfdb2923801f551ea08356e695f14ff7

# Pick up Alpine security updates published after the pinned base image.
RUN apk upgrade --no-cache

# Copy built assets (sourcemaps already removed in the builder stage;
# vite emits them hidden, so nothing references them at runtime)
COPY --from=builder /app/dist /usr/share/nginx/html

# Copy nginx config
COPY nginx.conf /etc/nginx/conf.d/default.conf

EXPOSE 3000

CMD ["nginx", "-g", "daemon off;"]
