# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause
#
# Disposable toolchain fixture for runtime-composition tests. It extends the
# real conda-base image (not scratch): the backend's toolchain population
# helpers exec `sh -c` (cp/cat) inside the toolchain image, so the image must
# ship a shell and coreutils. Building from conda-base also runs the canonical
# manifest generator during the build, exactly like a domain toolchain image.
# Build from the repository root so the COPY paths resolve:
#
#   docker build \
#     -f frontend/e2e/fixtures/toolchain.Dockerfile \
#     --build-arg BASE_IMAGE=nukelab-environment-conda-base:latest \
#     -t nukelab-e2e-toolchain:latest .
#
# Or via the CI helper, which builds it after conda-base:
#
#   ./scripts/ci/e2e-stack.sh fixtures --toolchain

ARG BASE_IMAGE=nukelab-environment-conda-base:latest

FROM ${BASE_IMAGE}

LABEL maintainer="NukeLab <nukehub.org>" \
      org.nukelab.e2e.fixture="toolchain"

# Activation script sourced by the manifest generator; PATH/LD_LIBRARY_PATH
# become env_prepend entries and the NUKE_* scalars become env entries in
# /opt/nuke/nukelab-toolchain.json.
COPY frontend/e2e/fixtures/toolchain-env.sh /opt/nuke/etc/toolchain-env.sh
RUN nukelab-generate-toolchain-manifest \
        --name e2e-toolchain \
        --version fixture-1

# Probe binary on the prepended PATH: a workspace container composed with this
# toolchain must resolve it by name and see the fixture env values.
RUN mkdir -p /opt/nuke/bin /opt/nuke/lib /opt/nuke/data \
    && printf '%s\n' \
        '#!/bin/sh' \
        'printf "e2e-toolchain:%s:%s\n" "${NUKE_E2E_TOOLCHAIN}" "${NUKE_TOOLCHAIN_DATA_DIR}"' \
        > /opt/nuke/bin/e2e-toolchain-probe \
    && chmod 755 /opt/nuke/bin/e2e-toolchain-probe
