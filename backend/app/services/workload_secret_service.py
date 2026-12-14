# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Owner workload-secret CRUD and pinned-version resolution.

Values exist only transiently: create/rotate encrypt immediately, reads
return metadata, and job delivery decrypts the pinned version inside the
worker. Validation failures for a pin are deliberately indistinguishable so
foreign, missing, revoked, rotated and out-of-scope secrets look identical
to the caller.
"""

import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utc_now
from app.core.workload_secret_encryption import (
    MAX_SECRET_VALUE_BYTES,
    SecretDecryptError,
    SecretUnavailableError,
    decrypt_secret_value,
    encrypt_secret_value,
    secrets_enabled,
)
from app.models.environment_template import EnvironmentTemplate
from app.models.user import User
from app.models.workload_secret import (
    SECRET_ACTIVE,
    SECRET_REVOKED,
    BatchJobSecretUse,
    WorkloadSecret,
    WorkloadSecretVersion,
)
from app.schemas.batch_job import JobSecretSummary
from app.schemas.workload_secret import WorkloadSecretDetail
from app.services.activity_service import ActivityService

_NAME_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class SecretError(Exception):
    """Typed owner-facing error carrying a stable code and HTTP status."""

    def __init__(self, code: str, status_code: int, field: str | None = None):
        super().__init__(code)
        self.code = code
        self.status_code = status_code
        self.field = field


class SecretPinUnavailable(Exception):
    """The pinned secret can no longer be delivered (any reason)."""


def require_secrets_available() -> None:
    if not secrets_enabled():
        raise SecretError("secret_unavailable", 503)


def validate_secret_value(value: str) -> bytes:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise SecretError("invalid_request", 422, field="value")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SecretError("invalid_request", 422, field="value") from exc
    if len(encoded) > MAX_SECRET_VALUE_BYTES:
        raise SecretError("invalid_request", 422, field="value")
    return encoded


def validate_secret_name(value: str) -> str:
    if not isinstance(value, str):
        raise SecretError("invalid_request", 422, field="name")
    name = value.strip()
    if not name or len(name) > 120 or _NAME_CONTROL_RE.search(name):
        raise SecretError("invalid_request", 422, field="name")
    return name


def to_detail(secret: WorkloadSecret) -> WorkloadSecretDetail:
    return WorkloadSecretDetail(
        id=secret.id,
        name=secret.name,
        environment_template_id=secret.environment_template_id,
        status=secret.status,
        current_version=int(secret.current_version),
        created_at=secret.created_at,
        updated_at=secret.updated_at,
    )


async def _audit(
    db: AsyncSession,
    *,
    action: str,
    actor_id: uuid.UUID,
    secret: WorkloadSecret,
    details: dict,
) -> None:
    """Stage an explicit audit row; failure rolls back (fail-closed pocket)."""
    try:
        ActivityService(db).record(
            action=action,
            target_type="workload_secret",
            target_id=str(secret.id),
            actor_id=str(actor_id),
            details=details,
        )
        await db.flush()
    except Exception:
        await db.rollback()
        raise SecretError("audit_unavailable", 500) from None


async def get_owned_secret(
    db: AsyncSession, owner_id: uuid.UUID, secret_id: uuid.UUID, *, lock: bool = False
) -> WorkloadSecret | None:
    stmt = select(WorkloadSecret).where(
        WorkloadSecret.id == secret_id, WorkloadSecret.owner_id == owner_id
    )
    if lock:
        stmt = stmt.with_for_update()
    return await db.scalar(stmt.execution_options(populate_existing=True))


async def resolve_secret_for_submit(
    db: AsyncSession,
    *,
    owner_id: uuid.UUID,
    secret_id: uuid.UUID,
    template_id: uuid.UUID | None,
    lock: bool = False,
) -> WorkloadSecret:
    """Resolve the version a new job would pin, or raise indistinguishably."""
    secret = await get_owned_secret(db, owner_id, secret_id, lock=lock)
    if secret is None or secret.status != SECRET_ACTIVE:
        raise SecretPinUnavailable()
    if secret.environment_template_id is not None and secret.environment_template_id != template_id:
        raise SecretPinUnavailable()
    version = await db.scalar(
        select(WorkloadSecretVersion).where(
            WorkloadSecretVersion.secret_id == secret.id,
            WorkloadSecretVersion.version == int(secret.current_version),
        )
    )
    if version is None:
        raise SecretPinUnavailable()
    return secret


async def load_secret_use(db: AsyncSession, job_id: uuid.UUID) -> BatchJobSecretUse | None:
    return await db.scalar(
        select(BatchJobSecretUse)
        .where(BatchJobSecretUse.job_id == job_id)
        .execution_options(populate_existing=True)
    )


async def job_secret_summary(db: AsyncSession, job_id: uuid.UUID) -> JobSecretSummary | None:
    use = await load_secret_use(db, job_id)
    if use is None:
        return None
    name = await db.scalar(select(WorkloadSecret.name).where(WorkloadSecret.id == use.secret_id))
    return JobSecretSummary(
        id=use.secret_id,
        name=str(name or ""),
        version=int(use.secret_version),
        state=use.state,
    )


async def validate_pinned_secret(
    db: AsyncSession,
    *,
    job_id: uuid.UUID,
    owner_id: uuid.UUID,
    template_id: uuid.UUID | None,
) -> tuple[BatchJobSecretUse, WorkloadSecret, WorkloadSecretVersion] | None:
    """Revalidate a job's pin without decrypting; None when it has no secret."""
    use = await load_secret_use(db, job_id)
    if use is None:
        return None
    if not secrets_enabled():
        raise SecretPinUnavailable()
    secret = await db.scalar(
        select(WorkloadSecret)
        .where(WorkloadSecret.id == use.secret_id)
        .execution_options(populate_existing=True)
    )
    if secret is None or secret.owner_id != owner_id or secret.status != SECRET_ACTIVE:
        raise SecretPinUnavailable()
    if int(secret.current_version) != int(use.secret_version):
        raise SecretPinUnavailable()
    if secret.environment_template_id is not None and secret.environment_template_id != template_id:
        raise SecretPinUnavailable()
    version_row = await db.scalar(
        select(WorkloadSecretVersion).where(
            WorkloadSecretVersion.secret_id == secret.id,
            WorkloadSecretVersion.version == int(use.secret_version),
        )
    )
    if version_row is None:
        raise SecretPinUnavailable()
    return use, secret, version_row


async def decrypt_pinned_secret(
    db: AsyncSession,
    *,
    job_id: uuid.UUID,
    owner_id: uuid.UUID,
    template_id: uuid.UUID | None,
) -> bytes | None:
    """Validate the job's pin and decrypt it; None when the job has no secret.

    Revalidates owner, active status, pinned==current version, template
    scope and AAD-bound decryption. Every failure raises
    :class:`SecretPinUnavailable` so callers fail the job truthfully.
    """
    validated = await validate_pinned_secret(
        db, job_id=job_id, owner_id=owner_id, template_id=template_id
    )
    if validated is None:
        return None
    _use, secret, version_row = validated
    try:
        return decrypt_secret_value(
            version_row.ciphertext,
            key_id=version_row.key_id,
            owner_id=secret.owner_id,
            secret_id=secret.id,
            version=int(_use.secret_version),
        )
    except (SecretDecryptError, SecretUnavailableError) as exc:
        raise SecretPinUnavailable() from exc


class WorkloadSecretService:
    """Transactional owner secret operations; values never leave encrypt."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_secrets(self, user: User) -> list[WorkloadSecretDetail]:
        require_secrets_available()
        rows = (
            await self.db.scalars(
                select(WorkloadSecret)
                .where(WorkloadSecret.owner_id == user.id)
                .order_by(WorkloadSecret.created_at.desc(), WorkloadSecret.id.desc())
            )
        ).all()
        return [to_detail(row) for row in rows]

    async def get_secret(self, user: User, secret_id: uuid.UUID) -> WorkloadSecretDetail:
        require_secrets_available()
        secret = await get_owned_secret(self.db, user.id, secret_id)
        if secret is None:
            raise SecretError("secret_not_found", 404)
        return to_detail(secret)

    async def create_secret(
        self,
        user: User,
        *,
        name: str,
        value: str,
        environment_template_id: uuid.UUID | None,
    ) -> WorkloadSecretDetail:
        require_secrets_available()
        clean_name = validate_secret_name(name)
        validate_secret_value(value)
        if environment_template_id is not None:
            template = await self.db.get(EnvironmentTemplate, environment_template_id)
            if template is None:
                raise SecretError("invalid_request", 422, field="environment_template_id")
        secret_id = uuid.uuid4()
        try:
            key_id, ciphertext = encrypt_secret_value(
                value, owner_id=user.id, secret_id=secret_id, version=1
            )
        except SecretUnavailableError as exc:
            raise SecretError("secret_unavailable", 503) from exc
        now = utc_now()
        secret = WorkloadSecret(
            id=secret_id,
            owner_id=user.id,
            name=clean_name,
            environment_template_id=environment_template_id,
            status=SECRET_ACTIVE,
            current_version=1,
            created_at=now,
            updated_at=now,
        )
        self.db.add(secret)
        self.db.add(
            WorkloadSecretVersion(
                id=uuid.uuid4(),
                secret_id=secret_id,
                version=1,
                ciphertext=ciphertext,
                key_id=key_id,
                created_at=now,
            )
        )
        await self.db.flush()
        await _audit(
            self.db,
            action="workload_secret.create",
            actor_id=user.id,
            secret=secret,
            details={"version": 1},
        )
        await self.db.commit()
        return to_detail(secret)

    async def rotate_secret(
        self, user: User, secret_id: uuid.UUID, *, value: str
    ) -> WorkloadSecretDetail:
        require_secrets_available()
        validate_secret_value(value)
        secret = await get_owned_secret(self.db, user.id, secret_id, lock=True)
        if secret is None:
            raise SecretError("secret_not_found", 404)
        if secret.status != SECRET_ACTIVE:
            raise SecretError("secret_revoked", 409)
        new_version = int(secret.current_version) + 1
        try:
            key_id, ciphertext = encrypt_secret_value(
                value, owner_id=user.id, secret_id=secret.id, version=new_version
            )
        except SecretUnavailableError as exc:
            await self.db.rollback()
            raise SecretError("secret_unavailable", 503) from exc
        now = utc_now()
        self.db.add(
            WorkloadSecretVersion(
                id=uuid.uuid4(),
                secret_id=secret.id,
                version=new_version,
                ciphertext=ciphertext,
                key_id=key_id,
                created_at=now,
            )
        )
        secret.current_version = new_version
        secret.updated_at = now
        await self.db.flush()
        await _audit(
            self.db,
            action="workload_secret.rotate",
            actor_id=user.id,
            secret=secret,
            details={"version": new_version},
        )
        await self.db.commit()
        return to_detail(secret)

    async def revoke_secret(self, user: User, secret_id: uuid.UUID) -> WorkloadSecretDetail:
        require_secrets_available()
        secret = await get_owned_secret(self.db, user.id, secret_id, lock=True)
        if secret is None:
            raise SecretError("secret_not_found", 404)
        if secret.status == SECRET_REVOKED:
            return to_detail(secret)
        secret.status = SECRET_REVOKED
        secret.updated_at = utc_now()
        await self.db.flush()
        await _audit(
            self.db,
            action="workload_secret.revoke",
            actor_id=user.id,
            secret=secret,
            details={"version": int(secret.current_version)},
        )
        await self.db.commit()
        return to_detail(secret)


__all__ = [
    "SECRET_ACTIVE",
    "SECRET_REVOKED",
    "SecretError",
    "SecretPinUnavailable",
    "WorkloadSecretService",
    "decrypt_pinned_secret",
    "get_owned_secret",
    "job_secret_summary",
    "load_secret_use",
    "require_secrets_available",
    "resolve_secret_for_submit",
    "to_detail",
    "validate_pinned_secret",
    "validate_secret_name",
    "validate_secret_value",
]
