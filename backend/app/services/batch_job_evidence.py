# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Execution evidence passed from batch runtime recovery into settlement."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class ExecutionDisposition(StrEnum):
    PROVED_UNSTARTED = "proved_unstarted"
    OBSERVED_START = "observed_start"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class JobExecutionEvidence:
    """Classify execution independently of the time the controller observed it.

    An observed execution can be billed only when both bounds are supported
    by runtime evidence. A missing runtime after a possible start leaves the
    disposition unknown until stronger evidence is available.
    """

    disposition: ExecutionDisposition
    started_at: datetime | None = None
    finished_at: datetime | None = None
