# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Saved job templates: owner-scoped reusable submit payloads.

A template stores *current* logical ids (revision/plan/volume/secret plus
argv, outputs, input mounts, runtime and retry policy), never frozen
plan/revision snapshots. That is deliberate: admission's ``plan_changed``
rule compares a job's frozen plan snapshot against the live plan, so a
template that froze a snapshot could only ever submit stale jobs. Instead,
using a template means submitting through the normal path (the dialog
prefills from the template; see ``jobInitialValuesFromTemplate`` on the
frontend), which revalidates every choice and freezes whatever is current
at submit time. There is no server-side "use" endpoint for the same reason
``clone`` already covers resubmitting a stored job.

Templates are timeless: ``scheduled_for`` is not stored, so scheduling stays
a per-submission choice. A template referencing a since-revoked secret
stays readable with its logical ``secret_id`` and fails truthfully at
submit (422 ``secret_unavailable``) when the new job re-pins.
"""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.time_utils import utc_now
from app.core.workload_secret_encryption import secrets_enabled
from app.models.batch_job_template import BatchJobTemplate
from app.models.environment_revision import EnvironmentRevision
from app.models.server_plan import ServerPlan
from app.models.user import User
from app.schemas.batch_job import (
    BatchJobTemplateCreateRequest,
    BatchJobTemplateDetail,
    BatchJobTemplateUpdateRequest,
)
from app.services.batch_job_service import BatchJobService, JobError, _authorized_credits
from app.services.workload_secret_service import SecretPinUnavailable, resolve_secret_for_submit

_TEMPLATE_LIST_LIMIT = 100


class BatchJobTemplateService:
    """Owner-scoped template CRUD; choice validation mirrors job submit."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self._jobs = BatchJobService(db)

    async def _require_secret(
        self, user: User, secret_id: uuid.UUID | None, template_id: uuid.UUID | None
    ) -> None:
        """Same pre-validation as submit: a saved reference must resolve now."""
        if secret_id is None:
            return
        if not secrets_enabled():
            raise JobError("secret_unavailable", 503, field="secret_id")
        try:
            await resolve_secret_for_submit(
                self.db,
                owner_id=user.id,
                secret_id=secret_id,
                template_id=template_id,
            )
        except SecretPinUnavailable:
            raise JobError("secret_unavailable", 422, field="secret_id") from None

    def _check_retry_cost_cap(self, plan: ServerPlan, policy: dict[str, int], runtime: int) -> None:
        rate = int(plan.cost_per_hour or 0)
        if rate > 0 and _authorized_credits(rate, runtime) * policy["max_attempts"] > (
            settings.batch_jobs_retry_max_total_credits_per_root
        ):
            raise JobError("retry_cost_cap_exceeded", 422, field="retry_policy")

    async def _validate_choices(
        self,
        user: User,
        *,
        name: str,
        revision_id: uuid.UUID,
        plan_id: uuid.UUID,
        volume_id: uuid.UUID,
        argv: list[str],
        max_runtime_seconds: int | None,
        outputs: list[str] | None,
        input_volumes,
        retry_policy,
        secret_id: uuid.UUID | None,
    ) -> dict[str, Any]:
        """Validate one full payload with exactly the submit validators."""
        jobs = self._jobs
        validated_name = jobs._validate_name(name)
        validated_argv = jobs._validate_argv(argv)
        validated_runtime = jobs._validate_runtime(max_runtime_seconds)
        validated_outputs = jobs._validate_outputs(outputs)
        parsed_inputs = jobs._parse_input_volumes(input_volumes, volume_id)
        normalized_policy = None if retry_policy is None else jobs._normalize_policy(retry_policy)

        revision = await jobs._require_revision(user, revision_id)
        plan = await jobs._require_plan(user, plan_id)
        volume = await jobs._require_volume(user, volume_id)
        input_snapshot = await jobs._require_input_volumes(user, parsed_inputs)
        if normalized_policy is not None:
            self._check_retry_cost_cap(plan, normalized_policy, validated_runtime)
        await self._require_secret(user, secret_id, revision.template_id)

        return {
            "name": validated_name,
            "revision_id": revision.id,
            "plan_id": plan.id,
            "volume_id": volume.id,
            "argv": validated_argv,
            "max_runtime_seconds": validated_runtime,
            "outputs": validated_outputs,
            # Logical mounts only; submit re-derives the frozen snapshot.
            "input_volumes": [
                {"volume_id": entry["volume_id"], "mount_path": entry["mount_path"]}
                for entry in input_snapshot
            ],
            "retry_policy": normalized_policy,
            "secret_id": secret_id,
        }

    async def _find_by_name(
        self, owner_id: uuid.UUID, name: str, *, exclude_id: uuid.UUID | None = None
    ) -> BatchJobTemplate | None:
        conditions = [
            BatchJobTemplate.owner_id == owner_id,
            BatchJobTemplate.name == name,
        ]
        if exclude_id is not None:
            conditions.append(BatchJobTemplate.id != exclude_id)
        return await self.db.scalar(
            select(BatchJobTemplate).where(*conditions).execution_options(populate_existing=True)
        )

    async def _require_name_available(
        self, owner_id: uuid.UUID, name: str, *, exclude_id: uuid.UUID | None = None
    ) -> None:
        if await self._find_by_name(owner_id, name, exclude_id=exclude_id) is not None:
            raise JobError("job_template_name_conflict", 409, field="name")

    async def create_template(
        self, user: User, request: BatchJobTemplateCreateRequest
    ) -> BatchJobTemplate:
        values = await self._validate_choices(
            user,
            name=request.name,
            revision_id=request.revision_id,
            plan_id=request.plan_id,
            volume_id=request.volume_id,
            argv=request.argv,
            max_runtime_seconds=request.max_runtime_seconds,
            outputs=request.outputs,
            input_volumes=request.input_volumes,
            retry_policy=request.retry_policy,
            secret_id=request.secret_id,
        )
        await self._require_name_available(user.id, values["name"])
        now = utc_now()
        template = BatchJobTemplate(
            owner_id=user.id,
            created_at=now,
            updated_at=now,
            **values,
        )
        self.db.add(template)
        try:
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()
            raise JobError("job_template_name_conflict", 409, field="name") from None
        await self.db.refresh(template)
        return template

    async def list_templates(self, user: User) -> list[BatchJobTemplate]:
        rows = (
            await self.db.scalars(
                select(BatchJobTemplate)
                .where(BatchJobTemplate.owner_id == user.id)
                .order_by(BatchJobTemplate.name.asc(), BatchJobTemplate.id.asc())
                .limit(_TEMPLATE_LIST_LIMIT)
            )
        ).all()
        return list(rows)

    async def get_template(self, user: User, template_id: uuid.UUID) -> BatchJobTemplate:
        template = await self.db.scalar(
            select(BatchJobTemplate)
            .where(BatchJobTemplate.id == template_id, BatchJobTemplate.owner_id == user.id)
            .execution_options(populate_existing=True)
        )
        if template is None:
            # Foreign and missing ids are deliberately indistinguishable.
            raise JobError("job_template_not_found", 404)
        return template

    async def update_template(
        self, user: User, template_id: uuid.UUID, request: BatchJobTemplateUpdateRequest
    ) -> BatchJobTemplate:
        """Apply a partial update, revalidating every provided choice.

        Cross-field combinations are revalidated with the submit validators:
        input mounts against the effective output volume, and the effective
        secret against the effective revision whenever either side changes.
        Fields a caller did not provide keep their stored values, so a
        rename stays possible even if an unrelated stored choice went stale;
        that staleness then fails truthfully at submit time.
        """
        jobs = self._jobs
        template = await self.get_template(user, template_id)
        provided = request.model_fields_set

        effective_name = template.name
        if "name" in provided:
            effective_name = jobs._validate_name(request.name)
            await self._require_name_available(user.id, effective_name, exclude_id=template.id)

        effective_argv = list(template.argv or [])
        if "argv" in provided:
            effective_argv = jobs._validate_argv(request.argv)

        effective_runtime = template.max_runtime_seconds
        if "max_runtime_seconds" in provided:
            effective_runtime = jobs._validate_runtime(request.max_runtime_seconds)

        effective_outputs = list(template.outputs or [])
        if "outputs" in provided:
            effective_outputs = jobs._validate_outputs(request.outputs)

        effective_revision_id = template.revision_id
        revision = None
        if "revision_id" in provided:
            revision = await jobs._require_revision(user, request.revision_id)
            effective_revision_id = revision.id

        effective_plan_id = template.plan_id
        plan = None
        if "plan_id" in provided:
            plan = await jobs._require_plan(user, request.plan_id)
            effective_plan_id = plan.id

        effective_volume_id = template.volume_id
        if "volume_id" in provided:
            volume = await jobs._require_volume(user, request.volume_id)
            effective_volume_id = volume.id

        effective_inputs = [
            {"volume_id": str(entry.get("volume_id")), "mount_path": entry.get("mount_path")}
            for entry in (template.input_volumes or [])
            if isinstance(entry, dict)
        ]
        if "input_volumes" in provided or "volume_id" in provided:
            if effective_volume_id is None:
                raise JobError("volume_unavailable", 422, field="volume_id")
            raw_inputs = request.input_volumes if "input_volumes" in provided else effective_inputs
            parsed_inputs = jobs._parse_input_volumes(raw_inputs, effective_volume_id)
            snapshot = await jobs._require_input_volumes(user, parsed_inputs)
            effective_inputs = [
                {"volume_id": entry["volume_id"], "mount_path": entry["mount_path"]}
                for entry in snapshot
            ]

        effective_policy = template.retry_policy
        if "retry_policy" in provided:
            effective_policy = (
                None
                if request.retry_policy is None
                else jobs._normalize_policy(request.retry_policy)
            )

        effective_secret_id = template.secret_id
        if "secret_id" in provided:
            effective_secret_id = request.secret_id
        if "secret_id" in provided or "revision_id" in provided:
            env_template_id = revision.template_id if revision is not None else None
            if env_template_id is None and effective_revision_id is not None:
                stored_revision = await self.db.get(EnvironmentRevision, effective_revision_id)
                env_template_id = stored_revision.template_id if stored_revision else None
            await self._require_secret(user, effective_secret_id, env_template_id)

        if (
            "plan_id" in provided or "max_runtime_seconds" in provided or "retry_policy" in provided
        ) and effective_policy is not None:
            if plan is None and effective_plan_id is not None:
                plan = await self.db.get(ServerPlan, effective_plan_id)
            if plan is not None:
                self._check_retry_cost_cap(plan, effective_policy, effective_runtime)

        template.name = effective_name
        template.argv = effective_argv
        template.max_runtime_seconds = effective_runtime
        template.outputs = effective_outputs
        template.revision_id = effective_revision_id
        template.plan_id = effective_plan_id
        template.volume_id = effective_volume_id
        template.input_volumes = effective_inputs
        template.retry_policy = effective_policy
        template.secret_id = effective_secret_id
        template.updated_at = utc_now()
        try:
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()
            raise JobError("job_template_name_conflict", 409, field="name") from None
        await self.db.refresh(template)
        return template

    async def delete_template(self, user: User, template_id: uuid.UUID) -> bool:
        template = await self.db.scalar(
            select(BatchJobTemplate).where(
                BatchJobTemplate.id == template_id, BatchJobTemplate.owner_id == user.id
            )
        )
        if template is None:
            return False
        await self.db.delete(template)
        await self.db.commit()
        return True


def to_template_detail(template: BatchJobTemplate) -> BatchJobTemplateDetail:
    return BatchJobTemplateDetail(**template.to_dict())
