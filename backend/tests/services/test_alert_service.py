# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Tests for AlertService business logic."""

import uuid as uuid_mod
from datetime import UTC, datetime

import pytest

from app.models.alert_history import AlertHistory
from app.models.alert_rule import AlertRule
from app.models.server import Server
from app.models.server_metric import ServerMetric
from app.services.alert_service import AlertService


class TestAlertServiceExtractMetric:
    """Tests for _extract_metric_value."""

    @pytest.mark.asyncio
    async def test_extract_cpu(self, db_session):
        """Should extract CPU value."""
        service = AlertService(db_session)
        metric = ServerMetric(
            server_id=uuid_mod.uuid4(),
            container_id="container123",
            cpu_percent=45.5,
            memory_percent=60.0,
        )
        assert service._extract_metric_value(metric, "cpu") == 45.5

    @pytest.mark.asyncio
    async def test_extract_memory(self, db_session):
        """Should extract memory value."""
        service = AlertService(db_session)
        metric = ServerMetric(
            server_id=uuid_mod.uuid4(),
            container_id="container123",
            cpu_percent=45.5,
            memory_percent=60.0,
        )
        assert service._extract_metric_value(metric, "memory") == 60.0

    @pytest.mark.asyncio
    async def test_extract_unknown(self, db_session):
        """Should return None for unknown metric type."""
        service = AlertService(db_session)
        metric = ServerMetric(server_id=uuid_mod.uuid4())
        assert service._extract_metric_value(metric, "unknown") is None


class TestAlertServiceGetMetrics:
    """Tests for _get_metrics_for_rule."""

    @pytest.mark.asyncio
    async def test_get_metrics_server_scope(self, db_session, test_user):
        """Should get metrics for specific server."""
        server = Server(name="srv", user_id=test_user.id, status="running")
        db_session.add(server)
        await db_session.flush()

        metric = ServerMetric(
            server_id=server.id,
            container_id="container123",
            cpu_percent=50.0,
            memory_percent=60.0,
        )
        db_session.add(metric)
        await db_session.commit()

        rule = AlertRule(
            name="CPU Alert",
            operator="gt",
            metric_type="cpu",
            scope="server",
            target_id=str(server.id),
            threshold=80.0,
            is_active=True,
        )

        service = AlertService(db_session)
        metrics = await service._get_metrics_for_rule(rule)
        assert len(metrics) == 1
        assert metrics[0].server_id == server.id

    @pytest.mark.asyncio
    async def test_get_metrics_user_scope(self, db_session, test_user):
        """Should get metrics for all user servers."""
        server = Server(name="srv", user_id=test_user.id, status="running")
        db_session.add(server)
        await db_session.flush()

        metric = ServerMetric(
            server_id=server.id,
            container_id="container123",
            cpu_percent=50.0,
        )
        db_session.add(metric)
        await db_session.commit()

        rule = AlertRule(
            name="CPU Alert",
            operator="gt",
            metric_type="cpu",
            scope="user",
            target_id=str(test_user.id),
            threshold=80.0,
            is_active=True,
        )

        service = AlertService(db_session)
        metrics = await service._get_metrics_for_rule(rule)
        assert len(metrics) >= 1

    @pytest.mark.asyncio
    async def test_get_metrics_global_scope(self, db_session, test_user):
        """Should get recent metrics globally."""
        server = Server(name="srv", user_id=test_user.id, status="running")
        db_session.add(server)
        await db_session.flush()

        metric = ServerMetric(
            server_id=server.id,
            container_id="container123",
            cpu_percent=50.0,
        )
        db_session.add(metric)
        await db_session.commit()

        rule = AlertRule(
            name="CPU Alert",
            operator="gt",
            metric_type="cpu",
            scope="global",
            threshold=80.0,
            is_active=True,
        )

        service = AlertService(db_session)
        metrics = await service._get_metrics_for_rule(rule)
        assert len(metrics) >= 1


class TestAlertServiceAcknowledge:
    """Tests for acknowledge_alert."""

    @pytest.mark.asyncio
    async def test_acknowledge_alert(self, db_session, test_user):
        """Should acknowledge an alert."""
        server = Server(name="srv", user_id=test_user.id, status="running")
        db_session.add(server)
        await db_session.flush()

        rule = AlertRule(
            name="Test",
            metric_type="cpu",
            operator="gt",
            threshold=80.0,
            scope="global",
            is_active=True,
        )
        db_session.add(rule)
        await db_session.flush()

        alert = AlertHistory(
            rule_id=rule.id,
            server_id=server.id,
            status="fired",
            metric_value=90.0,
            threshold=80.0,
        )
        db_session.add(alert)
        await db_session.commit()

        service = AlertService(db_session)
        result = await service.acknowledge_alert(
            str(alert.id), str(test_user.id), notes="Looking into it"
        )
        assert result is not None
        assert result.status == "acknowledged"
        assert result.acknowledged_by == test_user.id
        assert result.notes == "Looking into it"

    @pytest.mark.asyncio
    async def test_acknowledge_alert_not_found(self, db_session, test_user):
        """Should return None for missing alert."""
        service = AlertService(db_session)
        result = await service.acknowledge_alert(str(uuid_mod.uuid4()), str(test_user.id))
        assert result is None


class TestAlertServiceResolve:
    """Tests for resolve_alert."""

    @pytest.mark.asyncio
    async def test_resolve_alert(self, db_session, test_user):
        """Should resolve an alert."""
        server = Server(name="srv", user_id=test_user.id, status="running")
        db_session.add(server)
        await db_session.flush()

        rule = AlertRule(
            name="Test",
            metric_type="cpu",
            operator="gt",
            threshold=80.0,
            scope="global",
            is_active=True,
        )
        db_session.add(rule)
        await db_session.flush()

        alert = AlertHistory(
            rule_id=rule.id,
            server_id=server.id,
            status="fired",
            metric_value=90.0,
            threshold=80.0,
        )
        db_session.add(alert)
        await db_session.commit()

        service = AlertService(db_session)
        result = await service.resolve_alert(str(alert.id), resolved_value=45.0)
        assert result is not None
        assert result.status == "resolved"
        assert result.resolved_value == 45.0
        assert result.resolved_at is not None

    @pytest.mark.asyncio
    async def test_resolve_alert_not_found(self, db_session):
        """Should return None for missing alert."""
        service = AlertService(db_session)
        result = await service.resolve_alert(str(uuid_mod.uuid4()))
        assert result is None


class TestAlertServiceEvaluate:
    """Tests for evaluate methods."""

    @pytest.mark.asyncio
    async def test_evaluate_all_rules_empty(self, db_session):
        """Should handle no active rules."""
        service = AlertService(db_session)
        await service.evaluate_all_rules()  # Should not raise

    @pytest.mark.asyncio
    async def test_handle_breach_creates_alert(self, db_session, test_user):
        """Should create alert on breach."""
        server = Server(name="srv", user_id=test_user.id, status="running")
        db_session.add(server)
        await db_session.flush()

        rule = AlertRule(
            name="CPU Alert",
            operator="gt",
            metric_type="cpu",
            scope="server",
            target_id=str(server.id),
            threshold=50.0,
            cooldown_seconds=0,
            is_active=True,
        )
        db_session.add(rule)
        await db_session.flush()

        metric = ServerMetric(
            server_id=server.id,
            container_id="container123",
            cpu_percent=75.0,
        )

        service = AlertService(db_session)
        await service._handle_breach(rule, metric, 75.0)

        alerts = await db_session.execute(
            __import__("sqlalchemy", fromlist=["select"])
            .select(AlertHistory)
            .where(AlertHistory.rule_id == rule.id)
        )
        alert = alerts.scalar_one_or_none()
        assert alert is not None
        assert alert.metric_value == 75.0

    @pytest.mark.asyncio
    async def test_check_resolution_resolves_alert(self, db_session, test_user):
        """Should resolve alert when value drops."""
        server = Server(name="srv", user_id=test_user.id, status="running")
        db_session.add(server)
        await db_session.flush()

        rule = AlertRule(
            name="CPU Alert",
            operator="gt",
            metric_type="cpu",
            scope="server",
            target_id=str(server.id),
            threshold=50.0,
            is_active=True,
        )
        db_session.add(rule)
        await db_session.flush()

        alert = AlertHistory(
            rule_id=rule.id,
            server_id=server.id,
            status="fired",
            metric_value=75.0,
            threshold=50.0,
        )
        db_session.add(alert)
        await db_session.commit()

        metric = ServerMetric(server_id=server.id, cpu_percent=30.0)

        service = AlertService(db_session)
        await service._check_resolution(rule, metric, 30.0)

        assert alert.status == "resolved"
        assert alert.resolved_value == 30.0

    @pytest.mark.asyncio
    async def test_handle_breach_respects_cooldown(self, db_session, test_user):
        """Should not create duplicate alert during cooldown."""
        server = Server(name="srv", user_id=test_user.id, status="running")
        db_session.add(server)
        await db_session.flush()

        rule = AlertRule(
            name="CPU Alert",
            operator="gt",
            metric_type="cpu",
            scope="server",
            target_id=str(server.id),
            threshold=50.0,
            cooldown_seconds=3600,
            is_active=True,
        )
        db_session.add(rule)
        await db_session.flush()

        alert = AlertHistory(
            rule_id=rule.id,
            server_id=server.id,
            status="fired",
            metric_value=75.0,
            threshold=50.0,
            fired_at=datetime.now(UTC).replace(tzinfo=None),
        )
        db_session.add(alert)
        await db_session.commit()

        metric = ServerMetric(server_id=server.id, cpu_percent=75.0)

        service = AlertService(db_session)
        await service._handle_breach(rule, metric, 75.0)

        # Should still only have 1 alert
        alerts = await db_session.execute(
            __import__("sqlalchemy", fromlist=["select", "func"])
            .select(__import__("sqlalchemy", fromlist=["func"]).func.count())
            .select_from(AlertHistory)
            .where(AlertHistory.rule_id == rule.id)
        )
        assert alerts.scalar() == 1


async def _alert_world(db_session, test_user, *, metric_cpu=75.0, threshold=50.0, **rule_kwargs):
    server = Server(name="srv", user_id=test_user.id, status="running")
    db_session.add(server)
    await db_session.flush()
    rule = AlertRule(
        name="CPU Alert",
        operator=">",
        metric_type="cpu",
        scope="server",
        target_id=str(server.id),
        threshold=threshold,
        cooldown_seconds=0,
        is_active=True,
        **rule_kwargs,
    )
    db_session.add(rule)
    await db_session.flush()
    metric = ServerMetric(server_id=server.id, container_id="c1", cpu_percent=metric_cpu)
    db_session.add(metric)
    await db_session.commit()
    return server, rule, metric


class TestAlertServiceEvaluateRule:
    @pytest.mark.asyncio
    async def test_evaluate_rule_breach_creates_alert(self, db_session, test_user):
        server, rule, _ = await _alert_world(db_session, test_user, metric_cpu=95.0)
        await AlertService(db_session)._evaluate_rule(rule)
        alert = await db_session.scalar(
            __import__("sqlalchemy", fromlist=["select"])
            .select(AlertHistory)
            .where(AlertHistory.rule_id == rule.id)
        )
        assert alert is not None and alert.metric_value == 95.0

    @pytest.mark.asyncio
    async def test_evaluate_rule_below_threshold_resolves_active_alert(self, db_session, test_user):
        server, rule, _ = await _alert_world(db_session, test_user, metric_cpu=10.0)
        active = AlertHistory(
            rule_id=rule.id,
            server_id=server.id,
            status="fired",
            metric_value=99.0,
            threshold=50.0,
        )
        db_session.add(active)
        await db_session.commit()
        await AlertService(db_session)._evaluate_rule(rule)
        await db_session.refresh(active)
        assert active.status == "resolved"
        assert active.resolved_value == 10.0

    @pytest.mark.asyncio
    async def test_evaluate_rule_skips_metric_without_value(self, db_session, test_user):
        server, rule, _ = await _alert_world(db_session, test_user, metric_cpu=None)
        await AlertService(db_session)._evaluate_rule(rule)
        count = await db_session.scalar(
            __import__("sqlalchemy", fromlist=["select", "func"])
            .select(__import__("sqlalchemy", fromlist=["func"]).func.count())
            .select_from(AlertHistory)
            .where(AlertHistory.rule_id == rule.id)
        )
        assert count == 0

    @pytest.mark.asyncio
    async def test_evaluate_all_rules_swallows_one_broken_rule(
        self, db_session, test_user, monkeypatch
    ):
        server, rule, _ = await _alert_world(db_session, test_user, metric_cpu=95.0)
        broken = AlertRule(
            name="Broken",
            operator="gt",
            metric_type="cpu",
            scope="global",
            threshold=1.0,
            is_active=True,
        )
        db_session.add(broken)
        await db_session.commit()
        service = AlertService(db_session)
        original = service._evaluate_rule
        evaluated = []

        async def flaky(candidate):
            evaluated.append(candidate.name)
            if candidate.name == "Broken":
                raise RuntimeError("boom")
            return await original(candidate)

        monkeypatch.setattr(service, "_evaluate_rule", flaky)
        await service.evaluate_all_rules()  # must not raise
        assert "Broken" in evaluated and "CPU Alert" in evaluated
        alert = await db_session.scalar(
            __import__("sqlalchemy", fromlist=["select"])
            .select(AlertHistory)
            .where(AlertHistory.rule_id == rule.id)
        )
        assert alert is not None

    @pytest.mark.asyncio
    async def test_get_metrics_user_scope_without_servers_is_empty(self, db_session):
        rule = AlertRule(
            name="User Alert",
            operator="gt",
            metric_type="cpu",
            scope="user",
            target_id=str(uuid_mod.uuid4()),
            threshold=80.0,
            is_active=True,
        )
        assert await AlertService(db_session)._get_metrics_for_rule(rule) == []


class TestAlertServiceSendNotifications:
    async def _alert_for_user(self, db_session, test_user, **rule_kwargs):
        # _send_notifications resolves the recipient as User.id == alert.server_id,
        # so exercise it with a server row whose id is the user id (satisfies the
        # alert_history.server_id FK and the lookup contract as written).
        db_session.add(
            Server(id=test_user.id, name="owner-srv", user_id=test_user.id, status="running")
        )
        await db_session.flush()
        rule = AlertRule(
            name="CPU Alert",
            operator="gt",
            metric_type="cpu",
            scope="global",
            threshold=50.0,
            is_active=True,
            **rule_kwargs,
        )
        db_session.add(rule)
        await db_session.flush()
        alert = AlertHistory(
            rule_id=rule.id,
            server_id=test_user.id,
            status="fired",
            metric_value=75.0,
            threshold=50.0,
        )
        db_session.add(alert)
        await db_session.commit()
        return rule, alert

    @pytest.mark.asyncio
    async def test_notify_user_creates_in_app_notification(
        self, db_session, test_user, monkeypatch
    ):
        from unittest.mock import AsyncMock

        rule, alert = await self._alert_for_user(
            db_session, test_user, notify_user=True, notify_admin=True
        )
        captured = {}

        async def fake_create(self, **kwargs):
            captured.update(kwargs)

        monkeypatch.setattr(
            "app.services.notification_service.NotificationService.create", fake_create
        )
        # Keep the system-webhook fan-out out of this test's scope.
        monkeypatch.setattr("app.services.system_webhook_service.emit_system_webhook", AsyncMock())
        await AlertService(db_session)._send_notifications(rule, alert)
        assert alert.user_notified is True
        assert alert.admin_notified is True
        assert captured["user_id"] == test_user.id
        assert captured["title"] == "Alert: CPU Alert"
        assert "75.0" in captured["message"] and "50.0" in captured["message"]
        assert captured["action_url"] == f"/servers/{test_user.id}"

    @pytest.mark.asyncio
    async def test_email_sent_marks_alert(self, db_session, test_user, monkeypatch):
        from unittest.mock import AsyncMock

        rule, alert = await self._alert_for_user(db_session, test_user, email_enabled=True)
        sent = {}

        class FakeEmailService:
            enabled = True

            def render_template(self, name, context):
                sent["template"] = (name, context)
                return "<p>hi</p>"

            async def send_email(self, **kwargs):
                sent.update(kwargs)
                return {"success": True}

        monkeypatch.setattr("app.services.email_service.EmailService", FakeEmailService)
        monkeypatch.setattr("app.services.system_webhook_service.emit_system_webhook", AsyncMock())
        await AlertService(db_session)._send_notifications(rule, alert)
        assert alert.email_sent is True
        assert sent["to_email"] == test_user.email
        assert sent["subject"] == "[NukeLab Alert] CPU Alert"
        assert "CPU" in sent["text_body"]

    @pytest.mark.asyncio
    async def test_email_failure_does_not_mark_alert(self, db_session, test_user, monkeypatch):
        from unittest.mock import AsyncMock

        rule, alert = await self._alert_for_user(db_session, test_user, email_enabled=True)

        class FailingEmailService:
            enabled = True

            def render_template(self, name, context):
                return "<p>hi</p>"

            async def send_email(self, **kwargs):
                return {"success": False}

        monkeypatch.setattr("app.services.email_service.EmailService", FailingEmailService)
        monkeypatch.setattr("app.services.system_webhook_service.emit_system_webhook", AsyncMock())
        await AlertService(db_session)._send_notifications(rule, alert)
        assert not alert.email_sent

    @pytest.mark.asyncio
    async def test_webhook_url_blocked_by_policy(self, db_session, test_user, monkeypatch):
        from unittest.mock import AsyncMock

        rule, alert = await self._alert_for_user(
            db_session, test_user, webhook_url="http://169.254.169.254/latest/meta-data"
        )
        monkeypatch.setattr("app.services.system_webhook_service.emit_system_webhook", AsyncMock())
        await AlertService(db_session)._send_notifications(rule, alert)
        assert alert.webhook_sent is False

    @pytest.mark.asyncio
    async def test_webhook_delivery_success_and_failure(self, db_session, test_user, monkeypatch):
        from unittest.mock import AsyncMock

        rule, alert = await self._alert_for_user(
            db_session, test_user, webhook_url="https://hooks.example.com/alert"
        )
        monkeypatch.setattr("app.services.system_webhook_service.emit_system_webhook", AsyncMock())
        # URL policy (SSRF/DNS) is covered by webhook service tests; stub the
        # resolver here so the delivery wiring is what is exercised.
        monkeypatch.setattr("app.services.webhook_service.validate_webhook_url", AsyncMock())
        calls = []

        async def fake_dispatch(self, url, event_type, payload, allow_redirects=False):
            calls.append((url, event_type, payload))
            return {"success": True}

        monkeypatch.setattr("app.services.webhook_service.WebhookService.dispatch", fake_dispatch)
        await AlertService(db_session)._send_notifications(rule, alert)
        assert alert.webhook_sent is True
        assert calls[0][1] == "alert.fired"
        assert calls[0][2]["outcome_code"] == "alert_fired"

        async def boom_dispatch(self, url, event_type, payload, allow_redirects=False):
            raise RuntimeError("connection reset")

        monkeypatch.setattr("app.services.webhook_service.WebhookService.dispatch", boom_dispatch)
        alert.webhook_sent = None
        await AlertService(db_session)._send_notifications(rule, alert)
        assert alert.webhook_sent is False

    @pytest.mark.asyncio
    async def test_system_webhook_failure_is_deferred_not_fatal(
        self, db_session, test_user, monkeypatch
    ):
        from unittest.mock import AsyncMock

        rule, alert = await self._alert_for_user(db_session, test_user)
        monkeypatch.setattr(
            "app.services.system_webhook_service.emit_system_webhook",
            AsyncMock(side_effect=RuntimeError("registry down")),
        )
        await AlertService(db_session)._send_notifications(rule, alert)  # must not raise
        await db_session.refresh(alert)
        assert alert.status == "fired"
