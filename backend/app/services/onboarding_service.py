# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Durable onboarding state and starter-default resolution.

Onboarding state lives inside the user's existing JSON ``preferences``
column under the ``onboarding`` key — no new table or tracking events:

    {
        "seen_at": str | None,
        "dismissed_at": str | None,
        "checklist": {"plan": bool, "environment": bool, "volume": bool,
                      "launch": bool, "open": bool},
        "quick_start_accepted": bool,
    }

Users without the key are treated as not-yet-seen, keeping the state
backward compatible for accounts created before onboarding shipped.

Starter defaults resolve catalog IDs (never slugs) for a user from the
eligible catalog: active server plans that are public, visible to the
``user`` role, or granted directly/via a workspace; and active public
environments. Exactly one eligible ``is_starter`` record wins, then the
single eligible record, otherwise no default ("") so the caller asks for
an explicit choice instead of guessing. A stored default (ID or legacy
slug) is honoured only while it still resolves to an eligible record —
legacy slugs are normalised to that record's ID — and a stale stored
value falls back to the resolved starter default.
"""

import copy
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.environment_template import EnvironmentTemplate
from app.models.plan_access import UserPlanAccess, WorkspacePlanAccess
from app.models.server_plan import ServerPlan
from app.models.shared_workspace import WorkspaceMember
from app.models.user import User

CHECKLIST_STEPS = ("plan", "environment", "volume", "launch", "open")

DEFAULT_ONBOARDING_STATE: dict = {
    "seen_at": None,
    "dismissed_at": None,
    "checklist": dict.fromkeys(CHECKLIST_STEPS, False),
    "quick_start_accepted": False,
}


def default_onboarding_state() -> dict:
    return copy.deepcopy(DEFAULT_ONBOARDING_STATE)


def _timestamp_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def normalize_onboarding_state(value: object) -> dict:
    """Return a complete onboarding state built from any stored/patch value."""
    state = default_onboarding_state()
    if not isinstance(value, dict):
        return state
    state["seen_at"] = _timestamp_or_none(value.get("seen_at"))
    state["dismissed_at"] = _timestamp_or_none(value.get("dismissed_at"))
    checklist = value.get("checklist")
    if isinstance(checklist, dict):
        for step in CHECKLIST_STEPS:
            if isinstance(checklist.get(step), bool):
                state["checklist"][step] = checklist[step]
    if isinstance(value.get("quick_start_accepted"), bool):
        state["quick_start_accepted"] = value["quick_start_accepted"]
    return state


def merge_onboarding_state(existing: object, patch: object) -> dict:
    """Deep-merge an onboarding patch over the stored state.

    Checklist steps merge per-step (a patch can only be applied on top of
    the stored booleans); ``seen_at``/``dismissed_at`` honour explicit
    presence so reopening the checklist can clear ``dismissed_at`` with
    ``None``.
    """
    state = normalize_onboarding_state(existing)
    if not isinstance(patch, dict):
        return state
    if "seen_at" in patch:
        state["seen_at"] = _timestamp_or_none(patch.get("seen_at"))
    if "dismissed_at" in patch:
        state["dismissed_at"] = _timestamp_or_none(patch.get("dismissed_at"))
    checklist = patch.get("checklist")
    if isinstance(checklist, dict):
        for step in CHECKLIST_STEPS:
            if isinstance(checklist.get(step), bool):
                state["checklist"][step] = checklist[step]
    if isinstance(patch.get("quick_start_accepted"), bool):
        state["quick_start_accepted"] = patch["quick_start_accepted"]
    return state


def get_base_default_preferences() -> dict:
    """DB-free preference defaults (no catalog resolution possible)."""
    # Imported lazily: notification_service imports the Celery task module.
    from app.services.notification_service import default_notification_preferences

    return {
        "theme": "default",
        "accent_color": None,
        "oled_mode": False,
        "use_gravatar": True,
        "language": "en",
        "timezone": "UTC",
        "default_environment": "",
        "default_plan": "",
        "sidebar_collapsed": False,
        "sidebar_pinned": True,
        "density": "comfortable",
        "pinned_workspace_ids": [],
        "notifications": default_notification_preferences(),
        "dashboard": {
            "default_view": "grid",
            "show_inactive_servers": False,
            "auto_refresh_interval": 30,
            "metrics_time_range": "1h",
        },
        "idle_shutdown_enabled": True,
        "idle_shutdown_timeout": 15,
        "max_server_runtime_enabled": True,
        "max_server_runtime": 1440,
        "stop_on_logout": False,
        "onboarding": default_onboarding_state(),
    }


def _choose_record(records: list) -> object | None:
    """Exactly one starter wins; else the single eligible record; else none."""
    starters = [record for record in records if getattr(record, "is_starter", False)]
    if len(starters) == 1:
        return starters[0]
    if len(records) == 1:
        return records[0]
    return None


def _find_by_id_or_slug(records: list, value: object):
    if not isinstance(value, str) or not value:
        return None
    for record in records:
        if str(record.id) == value or record.slug == value:
            return record
    return None


async def _eligible_plans(db: AsyncSession, user: User | None) -> list[ServerPlan]:
    """Active, server-enabled plans this user can launch (baseline + grants)."""
    result = await db.execute(
        select(ServerPlan)
        .where(ServerPlan.is_active.is_(True), ServerPlan.allow_servers.is_(True))
        .order_by(ServerPlan.priority.desc(), ServerPlan.name)
    )
    plans = list(result.scalars().all())
    granted_ids: set[uuid.UUID] = set()
    if user is not None and user.id and plans:
        plan_ids = [plan.id for plan in plans]
        user_access = await db.execute(
            select(UserPlanAccess.plan_id).where(
                UserPlanAccess.user_id == user.id,
                UserPlanAccess.plan_id.in_(plan_ids),
            )
        )
        granted_ids.update(row[0] for row in user_access.all())
        workspace_access = await db.execute(
            select(WorkspacePlanAccess.plan_id).where(
                WorkspacePlanAccess.plan_id.in_(plan_ids),
                WorkspacePlanAccess.workspace_id.in_(
                    select(WorkspaceMember.workspace_id).where(WorkspaceMember.user_id == user.id)
                ),
            )
        )
        granted_ids.update(row[0] for row in workspace_access.all())

    eligible = []
    for plan in plans:
        if plan.is_public or "user" in (plan.visible_to_roles or []) or plan.id in granted_ids:
            eligible.append(plan)
    return eligible


async def _eligible_environments(db: AsyncSession) -> list[EnvironmentTemplate]:
    """Active public environments (the user-visible baseline for every role)."""
    result = await db.execute(
        select(EnvironmentTemplate)
        .where(EnvironmentTemplate.is_active.is_(True), EnvironmentTemplate.is_public.is_(True))
        .order_by(EnvironmentTemplate.created_at.asc().nulls_last(), EnvironmentTemplate.name)
    )
    return list(result.scalars().all())


async def resolve_starter_defaults(db: AsyncSession, user: User | None) -> dict[str, str]:
    """Resolve ``default_plan``/``default_environment`` catalog IDs for a user."""
    plans = await _eligible_plans(db, user)
    environments = await _eligible_environments(db)
    plan = _choose_record(plans)
    environment = _choose_record(environments)
    return {
        "default_plan": str(plan.id) if plan is not None else "",
        "default_environment": str(environment.id) if environment is not None else "",
    }


async def merge_user_preferences(db: AsyncSession, user: User) -> dict:
    """Base defaults <- resolved starter IDs <- validated stored preferences.

    Stored plan/environment values (ID or legacy slug) are honoured only
    while they resolve to a currently eligible record, normalised to that
    record's ID; stale values fall back to the resolved starter default.
    Onboarding state is normalised over the default (absent key = unseen).
    """
    stored = user.preferences or {}
    merged = get_base_default_preferences()
    starter_defaults = await resolve_starter_defaults(db, user)
    merged.update(starter_defaults)
    merged.update(stored)

    plans = await _eligible_plans(db, user)
    stored_plan = _find_by_id_or_slug(plans, stored.get("default_plan"))
    merged["default_plan"] = (
        str(stored_plan.id) if stored_plan is not None else starter_defaults["default_plan"]
    )

    environments = await _eligible_environments(db)
    stored_environment = _find_by_id_or_slug(environments, stored.get("default_environment"))
    merged["default_environment"] = (
        str(stored_environment.id)
        if stored_environment is not None
        else starter_defaults["default_environment"]
    )

    merged["onboarding"] = normalize_onboarding_state(stored.get("onboarding"))
    return merged
