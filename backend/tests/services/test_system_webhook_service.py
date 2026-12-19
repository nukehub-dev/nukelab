# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""System webhook endpoints: SSRF policy, encrypted secrets, emission.

Public-IP literals are used for URLs that must pass validation so the tests
never depend on real DNS; hostname cases stub the resolver.
"""

import hashlib
import hmac
import ipaddress
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.core.token_encryption import decrypt_token
from app.models.activity_log import ActivityLog
from app.models.alert_history import AlertHistory
from app.models.alert_rule import AlertRule
from app.models.server import Server
from app.models.system_webhook_endpoint import SystemWebhookEndpoint
from app.services.alert_service import AlertService
from app.services.system_webhook_service import (
    SystemWebhookService,
    decrypt_secret,
    emit_server_system_webhook,
    emit_system_webhook,
)
from app.services.webhook_service import WebhookService, WebhookUrlError, validate_webhook_url

PUBLIC_IP_URL = "https://93.184.216.34/hook"
PRIVATE_IP_URL = "http://192.168.10.5:9000/hook"


async def _resolver(*ips):
    async def resolve(host, port):
        return [ipaddress.ip_address(ip) for ip in ips]

    return resolve


# ─── SSRF policy ───


@pytest.mark.parametrize(
    "url",
    [
        "https://169.254.169.254/latest/meta-data",
        "https://169.254.1.1/hook",
        "https://100.100.100.200/hook",
        "https://168.63.129.16/hook",
        "https://[fd00:ec2::254]/hook",
        "https://[::ffff:169.254.169.254]/hook",
    ],
)
@pytest.mark.asyncio
async def test_metadata_and_linklocal_targets_blocked(url):
    with pytest.raises(WebhookUrlError) as exc:
        await validate_webhook_url(url)
    assert exc.value.code == "webhook_url_ssrf_blocked"


@pytest.mark.parametrize(
    "url",
    [
        "ftp://93.184.216.34/hook",
        "https://user:pass@93.184.216.34/hook",
        "https:///hook",
        "not-a-url",
        "",
    ],
)
@pytest.mark.asyncio
async def test_malformed_targets_rejected(url):
    with pytest.raises(WebhookUrlError) as exc:
        await validate_webhook_url(url)
    assert exc.value.code == "webhook_url_invalid"


@pytest.mark.asyncio
async def test_hostname_resolving_to_metadata_blocked():
    with pytest.raises(WebhookUrlError) as exc:
        await validate_webhook_url(
            "https://hooks.example.com/hook", resolver=await _resolver("169.254.169.254")
        )
    assert exc.value.code == "webhook_url_ssrf_blocked"


@pytest.mark.asyncio
async def test_hostname_resolving_public_or_private_allowed():
    # Chatops receivers on RFC1918 space are an explicit admin use case.
    assert await validate_webhook_url(
        "https://hooks.example.com/hook", resolver=await _resolver("93.184.216.34")
    )
    assert await validate_webhook_url(
        "http://chatops.internal/hook", resolver=await _resolver("10.0.0.8")
    )
    assert await validate_webhook_url(PRIVATE_IP_URL) == PRIVATE_IP_URL


@pytest.mark.asyncio
async def test_unresolvable_hostname_rejected():
    with pytest.raises(WebhookUrlError) as exc:
        await validate_webhook_url("https://missing.example.com/hook", resolver=await _resolver())
    assert exc.value.code == "webhook_url_unresolvable"


# ─── CRUD, encrypted secret, audit ───


@pytest.mark.asyncio
async def test_create_stores_only_ciphertext_and_audits(db_session, admin_user):
    service = SystemWebhookService(db_session)
    endpoint, secret = await service.create_endpoint(
        name="ops-chat",
        url=PUBLIC_IP_URL,
        notify_jobs=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )

    assert secret
    assert endpoint.secret_ciphertext != secret
    assert secret not in endpoint.secret_ciphertext
    assert decrypt_token(endpoint.secret_ciphertext) == secret
    assert decrypt_secret(endpoint) == secret
    assert secret not in str(endpoint.to_dict())
    assert "secret" not in endpoint.to_dict()

    rows = (
        (
            await db_session.execute(
                select(ActivityLog).where(
                    ActivityLog.action == "system_webhook.create",
                    ActivityLog.target_id == endpoint.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].actor_id == admin_user.id
    assert secret not in str(rows[0].after_state)
    assert PUBLIC_IP_URL not in str(rows[0].after_state)


@pytest.mark.asyncio
async def test_create_rejects_metadata_url(db_session, admin_user):
    service = SystemWebhookService(db_session)
    with pytest.raises(Exception) as exc:
        await service.create_endpoint(
            name="bad",
            url="https://169.254.169.254/hook",
            notify_jobs=True,
            actor_id=str(admin_user.id),
            created_by=admin_user.id,
        )
    assert getattr(exc.value, "status_code", None) == 422
    count = await db_session.scalar(select(SystemWebhookEndpoint.id).limit(1))
    assert count is None


@pytest.mark.asyncio
async def test_rotate_secret_replaces_signed_secret(db_session, admin_user):
    service = SystemWebhookService(db_session)
    endpoint, first_secret = await service.create_endpoint(
        name="ops-chat",
        url=PUBLIC_IP_URL,
        notify_jobs=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )
    rotated, second_secret = await service.rotate_secret(endpoint.id, actor_id=str(admin_user.id))

    assert second_secret != first_secret
    assert decrypt_token(rotated.secret_ciphertext) == second_secret
    payload = {"event": "job.completed", "payload": {"job_id": "x"}}
    sig_first = WebhookService()._sign_payload(payload, secret=first_secret)
    sig_second = WebhookService()._sign_payload(payload, secret=second_secret)
    assert sig_first != sig_second
    expected = hmac.new(
        second_secret.encode(),
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(),
        hashlib.sha256,
    ).hexdigest()
    assert sig_second == expected


@pytest.mark.asyncio
async def test_dispatch_signs_with_endpoint_secret(db_session, admin_user):
    service = SystemWebhookService(db_session)
    endpoint, secret = await service.create_endpoint(
        name="ops-chat",
        url=PUBLIC_IP_URL,
        notify_jobs=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )

    captured = {}

    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.__aenter__ = AsyncMock(return_value=mock_response)
    mock_response.__aexit__ = AsyncMock(return_value=False)

    def fake_post(url, json=None, headers=None, **kwargs):
        captured["json"] = json
        captured["headers"] = headers
        captured["allow_redirects"] = kwargs.get("allow_redirects")
        return mock_response

    mock_session = MagicMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=False)
    mock_session.post = MagicMock(side_effect=fake_post)

    with patch("aiohttp.ClientSession", return_value=mock_session):
        result = await WebhookService().dispatch(
            endpoint.url, "job.completed", {"job_id": "1"}, secret=secret, allow_redirects=False
        )

    assert result["success"] is True
    assert captured["allow_redirects"] is False
    expected = hmac.new(
        secret.encode(),
        json.dumps(captured["json"], sort_keys=True, separators=(",", ":")).encode(),
        hashlib.sha256,
    ).hexdigest()
    assert captured["headers"]["X-Nukelab-Signature"] == f"sha256={expected}"


# ─── Event filter + emission isolation ───


def _endpoint_row(**kwargs):
    defaults = {
        "name": "ep",
        "url": PUBLIC_IP_URL,
        "secret_ciphertext": "ciphertext",
        "notify_jobs": False,
        "notify_servers": False,
        "notify_recovery": False,
        "notify_alerts": False,
        "is_active": True,
    }
    defaults.update(kwargs)
    return SystemWebhookEndpoint(**defaults)


@pytest.mark.parametrize(
    "kwargs,event,expected",
    [
        ({"notify_jobs": True}, "job.completed", True),
        ({"notify_jobs": True}, "alert.fired", False),
        ({"notify_recovery": True}, "recovery.attention", True),
        ({"notify_alerts": True}, "alert.fired", True),
        ({"notify_servers": True}, "server.started", True),
        ({"notify_servers": True}, "server.stopped", True),
        ({"notify_servers": True}, "server.failed", True),
        ({"notify_servers": True}, "job.completed", False),
        ({"notify_jobs": True}, "server.started", False),
        ({"notify_jobs": True}, "webhook.test", False),
    ],
)
def test_event_family_matching(kwargs, event, expected):
    assert _endpoint_row(**kwargs).matches(event) is expected


@pytest.mark.asyncio
async def test_emit_enqueues_only_matching_active_endpoints(db_session, admin_user):
    service = SystemWebhookService(db_session)
    jobs_ep, _ = await service.create_endpoint(
        name="jobs",
        url=PUBLIC_IP_URL,
        notify_jobs=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )
    alerts_ep, _ = await service.create_endpoint(
        name="alerts",
        url=PUBLIC_IP_URL,
        notify_alerts=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )
    inactive_ep, _ = await service.create_endpoint(
        name="off",
        url=PUBLIC_IP_URL,
        notify_jobs=True,
        is_active=False,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )

    delays = []
    fake_task = MagicMock()
    fake_task.delay = MagicMock(side_effect=lambda *args: delays.append(args))

    with patch("app.tasks.deliver_system_webhook", fake_task):
        assert (
            await emit_system_webhook(
                db_session, "job.completed", {"job_id": "1", "state": "succeeded"}
            )
            == 1
        )
        assert delays == [(str(jobs_ep.id), "job.completed", {"job_id": "1", "state": "succeeded"})]

        delays.clear()
        assert await emit_system_webhook(db_session, "alert.fired", {"alert_id": "2"}) == 1
        assert delays[0][0] == str(alerts_ep.id)
    assert inactive_ep.is_active is False


@pytest.mark.asyncio
async def test_emit_failure_isolation_one_endpoint_down(db_session, admin_user):
    """A failing enqueue for one endpoint never blocks the others or raises."""
    service = SystemWebhookService(db_session)
    first, _ = await service.create_endpoint(
        name="first",
        url=PUBLIC_IP_URL,
        notify_jobs=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )
    second, _ = await service.create_endpoint(
        name="second",
        url=PUBLIC_IP_URL,
        notify_jobs=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )

    calls = []

    def flaky_delay(*args):
        calls.append(args[0])
        if args[0] == str(first.id):
            raise RuntimeError("broker down")

    fake_task = MagicMock()
    fake_task.delay = MagicMock(side_effect=flaky_delay)

    with patch("app.tasks.deliver_system_webhook", fake_task):
        enqueued = await emit_system_webhook(db_session, "job.completed", {"job_id": "1"})

    assert enqueued == 1
    assert set(calls) == {str(first.id), str(second.id)}


@pytest.mark.asyncio
async def test_record_delivery_bounds_error(db_session, admin_user):
    service = SystemWebhookService(db_session)
    endpoint, _ = await service.create_endpoint(
        name="jobs",
        url=PUBLIC_IP_URL,
        notify_jobs=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )
    await service.record_delivery(endpoint.id, success=False, error="x" * 900)
    refreshed = await service.get_endpoint(endpoint.id)
    assert refreshed.last_delivery_status == "failed"
    assert refreshed.last_delivery_at is not None
    assert len(refreshed.last_delivery_error) == 500


@pytest.mark.asyncio
async def test_finalizer_terminal_emits_system_webhook_despite_owner_failure(
    db_session, admin_user
):
    """_notify_terminal stays best-effort: owner failure cannot block emission."""
    from app.services.batch_job_finalizer import BatchJobFinalizer

    service = SystemWebhookService(db_session)
    endpoint, _ = await service.create_endpoint(
        name="jobs",
        url=PUBLIC_IP_URL,
        notify_jobs=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )

    finalizer = BatchJobFinalizer(db_session, driver=MagicMock())
    finalizer.notifier = MagicMock()
    finalizer.notifier.notify_terminal = AsyncMock(side_effect=RuntimeError("owner down"))

    delays = []
    fake_task = MagicMock()
    fake_task.delay = MagicMock(side_effect=lambda *args: delays.append(args))

    job_id = uuid.uuid4()
    with patch("app.tasks.deliver_system_webhook", fake_task):
        await finalizer._notify_terminal(
            job_id=job_id,
            owner_id=admin_user.id,
            job_name="secret argv name",
            state="cancelled",
            outcome_code="cancelled",
        )

    assert len(delays) == 1
    endpoint_id, event_type, payload = delays[0]
    assert endpoint_id == str(endpoint.id)
    assert event_type == "job.cancelled"
    # Bounded payload: no name/argv/logs/env/email material.
    assert payload == {
        "job_id": str(job_id),
        "state": "cancelled",
        "outcome_code": "cancelled",
    }


# ─── Server lifecycle events ───


def _assert_bounded_server_payload(payload, test_user):
    assert set(payload) == {"server_id", "state", "outcome_code"}
    assert str(test_user.id) not in payload.values()
    assert test_user.email not in str(payload)
    for forbidden in ("argv", "env", "email", "user_id", "owner", "name", "error", "token"):
        assert forbidden not in payload


@pytest.mark.asyncio
async def test_notification_helpers_emit_bounded_server_events(db_session, admin_user, test_user):
    from app.services.notification_service import NotificationService

    service = SystemWebhookService(db_session)
    endpoint, _ = await service.create_endpoint(
        name="servers",
        url=PUBLIC_IP_URL,
        notify_servers=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )
    server_id = uuid.uuid4()
    delays = []
    fake_task = MagicMock()
    fake_task.delay = MagicMock(side_effect=lambda *args: delays.append(args))
    notifier = NotificationService(db_session)

    with patch("app.tasks.deliver_system_webhook", fake_task):
        assert (
            await notifier.server_started(
                user_id=test_user.id,
                server_name="argv --secret-token name",
                server_id=str(server_id),
            )
        ) is not None
        assert delays == [
            (
                str(endpoint.id),
                "server.started",
                {"server_id": str(server_id), "state": "running", "outcome_code": "running"},
            )
        ]

        delays.clear()
        assert (
            await notifier.server_ready(
                user_id=test_user.id, server_name="svc", server_id=str(server_id)
            )
        ) is not None
        assert delays[0][1] == "server.started"
        assert delays[0][2] == {
            "server_id": str(server_id),
            "state": "running",
            "outcome_code": "ready",
        }

        delays.clear()
        assert (
            await notifier.server_stopped(
                user_id=test_user.id,
                server_name="svc",
                reason="maintenance window announced",
                server_id=str(server_id),
            )
        ) is not None
        # Free-text reasons are sanitized to the event fallback.
        assert delays[0][1] == "server.stopped"
        assert delays[0][2] == {
            "server_id": str(server_id),
            "state": "stopped",
            "outcome_code": "stopped",
        }

        delays.clear()
        assert (
            await notifier.server_failed(
                user_id=test_user.id,
                server_name="svc",
                error="Out of memory token=abc123",
                server_id=str(server_id),
            )
        ) is not None
        assert delays[0][1] == "server.failed"
        assert delays[0][2] == {
            "server_id": str(server_id),
            "state": "error",
            "outcome_code": "failed",
        }
        _assert_bounded_server_payload(delays[0][2], test_user)
        assert "abc123" not in str(delays[0][2])
        assert "argv" not in str(delays[0][2])


@pytest.mark.asyncio
async def test_emit_server_system_webhook_family_and_sanitization(db_session, admin_user):
    service = SystemWebhookService(db_session)
    jobs_ep, _ = await service.create_endpoint(
        name="jobs",
        url=PUBLIC_IP_URL,
        notify_jobs=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )
    servers_ep, _ = await service.create_endpoint(
        name="servers",
        url=PUBLIC_IP_URL,
        notify_servers=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )

    delays = []
    fake_task = MagicMock()
    fake_task.delay = MagicMock(side_effect=lambda *args: delays.append(args))
    server_id = uuid.uuid4()

    with patch("app.tasks.deliver_system_webhook", fake_task):
        enqueued = await emit_server_system_webhook(
            db_session,
            "server.failed",
            server_id=server_id,
            state="weird state",
            outcome_code="Bad Code!",
        )
        assert enqueued == 1
        assert delays == [
            (
                str(servers_ep.id),
                "server.failed",
                {"server_id": str(server_id), "state": "error", "outcome_code": "failed"},
            )
        ]
        assert str(jobs_ep.id) not in [call[0] for call in delays]

        delays.clear()
        # Unidentifiable servers and unregistered server events emit nothing.
        assert await emit_server_system_webhook(db_session, "server.started", server_id=None) == 0
        assert (
            await emit_server_system_webhook(db_session, "server.deleted", server_id=server_id) == 0
        )
        assert delays == []


@pytest.mark.asyncio
async def test_server_webhook_failure_never_breaks_notification(db_session, admin_user, test_user):
    """Emit raising at either layer still returns the owner notification."""
    from app.services.notification_service import NotificationService

    service = SystemWebhookService(db_session)
    await service.create_endpoint(
        name="servers",
        url=PUBLIC_IP_URL,
        notify_servers=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )
    notifier = NotificationService(db_session)
    server_id = str(uuid.uuid4())

    with patch(
        "app.services.system_webhook_service.emit_system_webhook",
        AsyncMock(side_effect=RuntimeError("broker down")),
    ):
        notif = await notifier.server_started(
            user_id=test_user.id, server_name="svc", server_id=server_id
        )
    assert notif is not None

    with patch(
        "app.services.system_webhook_service.emit_server_system_webhook",
        AsyncMock(side_effect=RuntimeError("broker down")),
    ):
        notif = await notifier.server_stopped(
            user_id=test_user.id, server_name="svc", server_id=server_id
        )
    assert notif is not None


@pytest.mark.asyncio
async def test_recovery_launch_finalize_emits_server_events(db_session, admin_user, test_user):
    """Recovery finalize paths emit server.failed / server.started once."""
    from app.services.operation_reconciliation import (
        Liveness,
        OperationKind,
        ReconcileDecision,
        RuntimeState,
        TerminalState,
    )
    from app.services.recovery_notifications import RecoveryNotifier
    from tests.services.test_operation_reconciler import add_minimal_launch

    service = SystemWebhookService(db_session)
    endpoint, _ = await service.create_endpoint(
        name="servers-and-recovery",
        url=PUBLIC_IP_URL,
        notify_servers=True,
        notify_recovery=True,
        actor_id=str(admin_user.id),
        created_by=admin_user.id,
    )
    fixture = await add_minimal_launch(db_session, test_user, state="failed", action="create")
    fixture.operation.reason_code = "runtime_absent"
    await db_session.commit()

    delays = []
    fake_task = MagicMock()
    fake_task.delay = MagicMock(side_effect=lambda *args: delays.append(args))
    notifier = RecoveryNotifier(db_session)

    def _decision(terminal):
        return ReconcileDecision(
            kind=OperationKind.LAUNCH,
            operation_id=fixture.operation.id,
            liveness=Liveness.STOPPED,
            proof_source="graceful_marker",
            runtime_state=RuntimeState.ABSENT,
            terminal_state=terminal,
            reason_code="runtime_absent",
        )

    with patch("app.tasks.deliver_system_webhook", fake_task):
        assert (
            await notifier.notify_applied(_decision(TerminalState.FAILED), applied_state="failed")
            is True
        )
        assert [call[1] for call in delays] == ["recovery.attention", "server.failed"]
        failed_payload = delays[1][2]
        assert failed_payload == {
            "server_id": str(fixture.server.id),
            "state": "error",
            "outcome_code": "runtime_absent",
        }
        _assert_bounded_server_payload(failed_payload, test_user)

        delays.clear()
        fixture.operation.state = "succeeded"
        fixture.operation.reason_code = None
        await db_session.commit()
        assert (
            await notifier.notify_applied(
                _decision(TerminalState.SUCCEEDED), applied_state="succeeded"
            )
            is True
        )
        assert [call[1] for call in delays] == ["recovery.completed", "server.started"]
        assert delays[1][0] == str(endpoint.id)
        assert delays[1][2] == {
            "server_id": str(fixture.server.id),
            "state": "running",
            "outcome_code": "succeeded",
        }
        _assert_bounded_server_payload(delays[1][2], test_user)


# ─── Alert rule webhook stub now sends ───


@pytest.mark.asyncio
async def test_alert_rule_webhook_actually_sends(db_session, test_user):
    server = Server(name="srv", user_id=test_user.id, status="running")
    db_session.add(server)
    await db_session.flush()
    rule = AlertRule(
        name="CPU hot",
        metric_type="cpu",
        operator=">",
        threshold=80.0,
        scope="global",
        notify_admin=False,
        notify_user=False,
        email_enabled=False,
        webhook_url=PUBLIC_IP_URL,
        is_active=True,
    )
    db_session.add(rule)
    await db_session.flush()
    alert = AlertHistory(
        rule_id=rule.id,
        server_id=server.id,
        metric_value=95.0,
        threshold=80.0,
    )
    db_session.add(alert)
    await db_session.commit()

    dispatch = AsyncMock(return_value={"success": True, "status_code": 200, "attempt": 1})
    fake_service = MagicMock()
    fake_service.dispatch = dispatch

    with patch("app.services.webhook_service.WebhookService", return_value=fake_service):
        await AlertService(db_session)._send_notifications(rule, alert)

    assert alert.webhook_sent is True
    assert dispatch.await_count == 1
    url, event, payload = dispatch.await_args.args
    assert url == PUBLIC_IP_URL
    assert event == "alert.fired"
    assert payload["rule_id"] == str(rule.id)
    assert payload["metric_type"] == "cpu"
    assert payload["metric_value"] == 95.0
    assert "email" not in payload
    assert test_user.email not in str(payload)


@pytest.mark.asyncio
async def test_alert_rule_webhook_failure_never_raises(db_session, test_user):
    server = Server(name="srv", user_id=test_user.id, status="running")
    db_session.add(server)
    await db_session.flush()
    rule = AlertRule(
        name="CPU hot",
        metric_type="cpu",
        operator=">",
        threshold=80.0,
        scope="global",
        notify_admin=False,
        notify_user=False,
        email_enabled=False,
        webhook_url=PUBLIC_IP_URL,
        is_active=True,
    )
    db_session.add(rule)
    await db_session.flush()
    alert = AlertHistory(rule_id=rule.id, server_id=server.id, metric_value=95.0, threshold=80.0)
    db_session.add(alert)
    await db_session.commit()

    dispatch = AsyncMock(return_value={"success": False, "error": "HTTP 500", "attempts": 3})
    fake_service = MagicMock()
    fake_service.dispatch = dispatch
    with patch("app.services.webhook_service.WebhookService", return_value=fake_service):
        await AlertService(db_session)._send_notifications(rule, alert)

    assert alert.webhook_sent is False


def test_batch_job_webhook_keys_registered():
    """Per-user interim: batch job events exist in the notification catalogue."""
    from app.services.notification_service import EVENT_KEY_MAP, EVENT_KEYS

    assert "batch_job_completed" in EVENT_KEYS
    assert "batch_job_cancelled" in EVENT_KEYS
    assert EVENT_KEY_MAP["batch_job_completed"] == "batch_job_completed"
    assert EVENT_KEY_MAP["batch_job_cancelled"] == "batch_job_cancelled"


# ─── Service failure branches ───


def test_decrypt_secret_undecryptable_returns_none():
    from types import SimpleNamespace

    assert decrypt_secret(SimpleNamespace(secret_ciphertext="not-fernet")) is None
    assert decrypt_secret(SimpleNamespace(secret_ciphertext="")) is None
    assert decrypt_secret(SimpleNamespace(secret_ciphertext=None)) is None


@pytest.mark.asyncio
async def test_create_without_actor_skips_audit(db_session, admin_user):
    service = SystemWebhookService(db_session)
    endpoint, _secret = await service.create_endpoint(
        name="no-actor", url=PUBLIC_IP_URL, notify_jobs=True, actor_id=None
    )
    rows = (
        await db_session.execute(
            select(ActivityLog).where(ActivityLog.target_id == endpoint.id)
        )
    ).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_create_audit_failure_rolls_back(db_session, admin_user, monkeypatch):
    from fastapi import HTTPException

    from app.services import system_webhook_service as webhook_module

    def exploding_record(self, **kwargs):
        raise RuntimeError("audit store down")

    monkeypatch.setattr(webhook_module.ActivityService, "record", exploding_record)
    service = SystemWebhookService(db_session)
    with pytest.raises(HTTPException) as raised:
        await service.create_endpoint(
            name="audit-fail", url=PUBLIC_IP_URL, notify_jobs=True,
            actor_id=str(admin_user.id), created_by=admin_user.id,
        )
    assert raised.value.status_code == 500
    assert raised.value.detail == {"code": "audit_unavailable"}
    assert await db_session.scalar(select(SystemWebhookEndpoint.id).limit(1)) is None


@pytest.mark.asyncio
async def test_create_without_any_family_rejected(db_session, admin_user):
    from fastapi import HTTPException

    service = SystemWebhookService(db_session)
    with pytest.raises(HTTPException) as raised:
        await service.create_endpoint(
            name="silent", url=PUBLIC_IP_URL, actor_id=str(admin_user.id)
        )
    assert raised.value.status_code == 422
    assert raised.value.detail == {"code": "webhook_no_events"}
    assert await db_session.scalar(select(SystemWebhookEndpoint.id).limit(1)) is None


@pytest.mark.asyncio
async def test_update_endpoint_fields_and_guards(db_session, admin_user):
    from fastapi import HTTPException

    service = SystemWebhookService(db_session)
    endpoint, _secret = await service.create_endpoint(
        name="before", url=PUBLIC_IP_URL, notify_jobs=True, actor_id=str(admin_user.id)
    )

    updated = await service.update_endpoint(
        endpoint.id,
        actor_id=str(admin_user.id),
        name="  after  ",
        url=PUBLIC_IP_URL,
        notify_alerts=True,
        is_active=False,
    )
    assert updated.name == "after"
    assert updated.url == PUBLIC_IP_URL
    assert updated.notify_alerts is True
    assert updated.is_active is False

    with pytest.raises(HTTPException) as missing:
        await service.update_endpoint(uuid.uuid4(), name="x")
    assert missing.value.status_code == 404
    assert missing.value.detail == {"code": "webhook_endpoint_not_found"}

    # Clearing the last subscribed family is refused.
    with pytest.raises(HTTPException) as no_events:
        await service.update_endpoint(
            endpoint.id, notify_jobs=False, notify_alerts=False
        )
    assert no_events.value.status_code == 422
    assert no_events.value.detail == {"code": "webhook_no_events"}

    with pytest.raises(HTTPException) as ssrf:
        await service.update_endpoint(
            endpoint.id, url="https://169.254.169.254/latest/meta-data"
        )
    assert ssrf.value.status_code == 422
    assert ssrf.value.detail == {"code": "webhook_url_ssrf_blocked"}


@pytest.mark.asyncio
async def test_rotate_and_delete_missing_endpoint_404(db_session):
    from fastapi import HTTPException

    service = SystemWebhookService(db_session)
    with pytest.raises(HTTPException) as rotate_raised:
        await service.rotate_secret(uuid.uuid4())
    assert rotate_raised.value.status_code == 404
    with pytest.raises(HTTPException) as delete_raised:
        await service.delete_endpoint(uuid.uuid4())
    assert delete_raised.value.status_code == 404


@pytest.mark.asyncio
async def test_delete_endpoint_removes_row(db_session, admin_user):
    service = SystemWebhookService(db_session)
    endpoint, _secret = await service.create_endpoint(
        name="deletable", url=PUBLIC_IP_URL, notify_jobs=True, actor_id=str(admin_user.id)
    )
    await service.delete_endpoint(endpoint.id, actor_id=str(admin_user.id))
    assert await service.get_endpoint(endpoint.id) is None


@pytest.mark.asyncio
async def test_record_delivery_missing_endpoint_is_noop(db_session):
    service = SystemWebhookService(db_session)
    await service.record_delivery(uuid.uuid4(), success=True)  # must not raise


@pytest.mark.asyncio
async def test_emit_system_webhook_listing_failure_returns_zero(db_session, monkeypatch):
    async def exploding_list(self):
        raise RuntimeError("store down")

    monkeypatch.setattr(SystemWebhookService, "list_endpoints", exploding_list)
    monkeypatch.setattr(
        db_session, "rollback", AsyncMock(side_effect=RuntimeError("rollback also down"))
    )
    assert await emit_system_webhook(db_session, "job.completed", {"x": 1}) == 0


@pytest.mark.asyncio
async def test_emit_server_webhook_rejects_unbounded_inputs(db_session):
    from app.services.system_webhook_service import EVENT_SERVER_STARTED

    assert (
        await emit_server_system_webhook(db_session, "server.bogus", server_id="srv-1") == 0
    )
    assert (
        await emit_server_system_webhook(db_session, EVENT_SERVER_STARTED, server_id=None) == 0
    )
    assert (
        await emit_server_system_webhook(
            db_session, EVENT_SERVER_STARTED, server_id="x" * 300
        )
        == 0
    )
