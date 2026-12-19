ARG AUTH_SIDECAR_IMAGE=nukelab-auth-sidecar:latest

FROM ${AUTH_SIDECAR_IMAGE} AS auth-sidecar

# Build the CPU mask library inline. The source lives at
# resources/lib/nukelab/libnukelab_cpu.c relative to the repository root.
FROM debian:13@sha256:9c6e381421d0f48d1b8133e573f33c185ee16cbf505eda9c4a8a4791b25ea8a6 AS cpu-lib-builder
RUN apt-get update && apt-get install -y \
    gcc \
    libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY resources/lib/nukelab/libnukelab_cpu.c /src/libnukelab_cpu.c
RUN gcc -shared -fPIC -o /libnukelab_cpu.so /src/libnukelab_cpu.c -ldl

FROM debian:13@sha256:9c6e381421d0f48d1b8133e573f33c185ee16cbf505eda9c4a8a4791b25ea8a6

LABEL maintainer="NukeLab <nukehub.org>"

ENV DEBIAN_FRONTEND=noninteractive

# Install system dependencies. Debian 13 nginx must include the nginx2root
# backports (DSA-6642-1); the epoch invalidates the cached apt layer when a
# new security update must be picked up.
ARG APT_SECURITY_EPOCH=2026-11-23
RUN echo "apt security epoch: ${APT_SECURITY_EPOCH}" \
    && apt-get update \
    && apt-get install -y \
        curl \
        ca-certificates \
        nginx \
        libnss-wrapper \
    && rm -rf /var/lib/apt/lists/* \
    && dpkg --compare-versions \
        "$(dpkg-query -W -f='${Version}' nginx)" \
        ge "1.26.3-3+deb13u11"

# Create non-root user used by hardened container runtime. Use a high UID/GID
# to avoid collisions with distro default users. Do not create /home/nukelab;
# the runtime mounts the real user's home at /home/<username>.
RUN groupadd -r nukelab -g 65532 && \
    useradd -r -g nukelab -u 65532 -M -s /bin/bash nukelab && \
    mkdir -p /home && chown nukelab:nukelab /home && chmod 755 /home && \
    # Some base packages or tools create a /home/nukelab directory; remove it so
    # the runtime-mounted /home/<username> is the only home users see.
    rm -rf /home/nukelab

# Copy auth sidecar binary from services build and make it executable by all
# users so the hardened non-root runtime can still launch it.
COPY --from=auth-sidecar --chmod=755 /auth-sidecar /usr/local/bin/auth-sidecar

# Copy the CPU mask library from the inline build stage. The .so is baked into
# the base image; no separate cpu-lib image is published. Create the parent
# directory explicitly with traversable permissions before COPY --chmod so the
# non-root runtime can preload the library.
RUN install -d -m 755 /usr/local/lib/nukelab
COPY --from=cpu-lib-builder --chmod=644 /libnukelab_cpu.so /usr/local/lib/nukelab/libnukelab_cpu.so

# Copy shared nginx config
COPY environments/base/nginx.conf /etc/nginx/nginx.conf

# Starting page served while the environment app is still booting (see
# error_page 5xx directive in nginx.conf)
COPY environments/base/starting.html /usr/share/nginx/html/starting.html

# Prepare directories so nginx can run as the non-root nukelab user.
# When the backend enables ReadonlyRootfs, these paths are mounted as tmpfs.
# Drop-in config directory lets child environments add location blocks without
# duplicating the shared auth/sidecar boilerplate.
RUN mkdir -p /var/cache/nginx /var/log/nginx /var/run /etc/nginx/conf.d \
    && chown -R nukelab:nukelab /var/cache/nginx /var/log/nginx /var/run /etc/nginx \
    && chmod 755 /var/cache/nginx /var/log/nginx /var/run /etc/nginx /etc/nginx/conf.d

# Expose the unprivileged port nginx listens on (matches nginx.conf)
EXPOSE 8080

# Make login and interactive shells show the human username instead of the
# fixed hardened-runtime account in the prompt and $USER/$HOME.
COPY environments/base/nukelab-prompt.sh /etc/profile.d/nukelab-prompt.sh
COPY environments/base/skel-bashrc-snippet.sh /tmp/skel-bashrc-snippet.sh
RUN chmod 644 /etc/profile.d/nukelab-prompt.sh && \
    cat /tmp/skel-bashrc-snippet.sh >> /etc/skel/.bashrc && \
    rm /tmp/skel-bashrc-snippet.sh

# Start nginx and the configured application command
COPY --chmod=755 environments/base/start.sh /start.sh
CMD ["/start.sh"]

# Healthcheck probe script. The backend injects the healthcheck at container
# create time (docker_driver.py) — image-level HEALTHCHECK is not used: OCI
# image format drops it and Kubernetes ignores it. Child images declare their
# app probe via ENV NUKELAB_HEALTH_PROBE_URLS (see healthcheck.sh).
COPY --chmod=755 environments/base/healthcheck.sh /usr/local/bin/nukelab-healthcheck.sh
