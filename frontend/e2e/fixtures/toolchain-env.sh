# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause
#
# Activation script for the disposable e2e toolchain fixture. The conda-base
# manifest generator sources this file in a clean shell (PATH-family variables
# unset first, NUKE_DIR exported), so expansions below resolve to the
# toolchain's own absolute paths. PATH/LD_LIBRARY_PATH land in the manifest's
# env_prepend block; the NUKE_* scalars land in env.

PATH="/opt/nuke/bin${PATH:+:$PATH}"
LD_LIBRARY_PATH="/opt/nuke/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export PATH LD_LIBRARY_PATH

NUKE_E2E_TOOLCHAIN="fixture"
NUKE_TOOLCHAIN_DATA_DIR="${NUKE_DIR:-/opt/nuke}/data"
export NUKE_E2E_TOOLCHAIN NUKE_TOOLCHAIN_DATA_DIR
