import base64
import hashlib
import hmac
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["RUN_BACKGROUND_JOBS"] = "false"

from fastapi.testclient import TestClient
from passlib.context import CryptContext
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app import line_models, models
from app.database import Base, get_db
from app import line_client
from app.line_dispatch import dispatch_due_reminders
from app.line_models import LineBinding, LineBindState, LineDelivery
from app.line_schema import LINE_ROLLBACK_STATEMENTS, LINE_TABLE_STATEMENTS
from app.line_webhook import signature_matches
from app.line_flex import build_caffeine_flex
from app.line_recommendations import current_recommendations
from app.main import app


class LineReminderTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.user_id = uuid4()
        self.db.add(models.User(
            user_id=self.user_id,
            name="Line user",
            email="line@example.com",
            hashed_password="unused",
        ))
        self.db.commit()

        def get_test_db():
            yield self.db

        app.dependency_overrides[get_db] = get_test_db
        self.client = TestClient(app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        app.dependency_overrides.clear()
        self.db.close()
        self.engine.dispose()

    def add_recommendation(self, timing, amount, active=True, run_id=None, source=None, updated=None):
        row = models.RecommendationsCaffeine(
            user_id=self.user_id,
            recommended_caffeine_amount=amount,
            recommended_caffeine_intake_timing=timing,
            updated_at=updated or datetime.now(timezone.utc),
            source_data_latest_at=source or datetime.now(timezone.utc),
            is_active=active,
            run_id=run_id or uuid4(),
        )
        self.db.add(row)
        self.db.commit()
        return row

    def test_flex_uses_model_time_and_dose_in_three_languages(self):
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        zh = build_caffeine_flex(timing, 50, "zh")
        en = build_caffeine_flex(timing, 50, "en")
        indo = build_caffeine_flex(timing, 50, "id")
        self.assertEqual(zh["type"], "flex")
        self.assertEqual(zh["altText"], "WakeMate 咖啡因提醒｜13:30 建議攝取 50 mg 咖啡因")
        self.assertIn("13:30", json.dumps(zh, ensure_ascii=False))
        self.assertIn("50 mg", json.dumps(zh, ensure_ascii=False))
        self.assertEqual(zh["contents"]["body"]["contents"][0]["backgroundColor"], "#FFAD24")
        button = zh["contents"]["footer"]["contents"][1]
        self.assertEqual(button["backgroundColor"], "#FFAD24")
        self.assertEqual(button["contents"][0]["color"], "#60371F")
        self.assertEqual(button["action"]["type"], "uri")
        self.assertEqual(zh["contents"]["footer"]["contents"][0]["type"], "separator")
        self.assertTrue(en["contents"]["body"]["contents"][1]["contents"][0]["wrap"])
        self.assertTrue(indo["contents"]["footer"]["contents"][1]["contents"][0]["wrap"])
        self.assertIn("recommended 50 mg", en["altText"])
        self.assertIn("disarankan 50 mg", indo["altText"])

    def test_current_recommendations_ignore_inactive_and_invalid_amounts(self):
        run_id = uuid4()
        source = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)
        self.add_recommendation(timing, 75, run_id=run_id, source=source)
        self.add_recommendation(timing + timedelta(hours=1), 40, active=False, run_id=run_id, source=source)
        self.add_recommendation(timing + timedelta(hours=2), 0, run_id=run_id, source=source)
        self.add_recommendation(timing + timedelta(hours=3), 600, run_id=run_id, source=source)
        current = current_recommendations(self.db, self.user_id)
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0][2], 75)

    def test_dispatch_sends_one_flex_and_does_not_repeat_after_recalculation(self):
        now = datetime(2026, 12, 14, 5, 32, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        run_id = uuid4()
        self.add_recommendation(timing, 50, run_id=run_id)
        self.db.add(line_models.LineBinding(
            user_id=self.user_id,
            line_user_id="U123",
            enabled=True,
            language_code="zh",
        ))
        self.db.commit()
        sent = []

        def fake_push(line_user_id, message, retry_key=None):
            sent.append(message)
            return 200, {}

        env = {
            "LINE_SEND_ENABLED": "true",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "LINE_TEST_ALLOWLIST": "U123",
        }
        with patch.dict(os.environ, env), \
                patch("app.line_client.read_quota", return_value={
                    "ok": True, "type": "limited", "value": 200, "consumption": 10, "remaining": 190,
                }), \
                patch("app.line_client.push_flex", side_effect=fake_push):
            first = dispatch_due_reminders(self.db, now=now)
            self.add_recommendation(timing, 50, run_id=uuid4())
            second = dispatch_due_reminders(self.db, now=now)

        self.assertEqual(first["sent"], 1)
        self.assertEqual(second["sent"], 0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["type"], "flex")
        self.assertEqual(len(sent[0]["contents"]["footer"]["contents"]), 2)

    def test_dispatch_skips_changed_recommendation_and_expired_grace(self):
        now = datetime(2026, 12, 14, 5, 50, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        self.add_recommendation(timing, 50)
        self.db.add(line_models.LineBinding(
            user_id=self.user_id,
            line_user_id="U999",
            enabled=True,
            language_code="en",
        ))
        self.db.commit()
        env = {"LINE_SEND_ENABLED": "true", "LINE_CHANNEL_ACCESS_TOKEN": "test-token"}
        with patch.dict(os.environ, env), \
                patch("app.line_client.read_quota", return_value={
                    "ok": True, "type": "none", "value": None, "consumption": 1, "remaining": None,
                }), \
                patch("app.line_client.push_flex") as push:
            result = dispatch_due_reminders(self.db, now=now)
        self.assertEqual(result["sent"], 0)
        push.assert_not_called()

    def test_line_status_requires_session(self):
        response = self.client.get("/line/status")
        self.assertEqual(response.status_code, 401)

    def test_dispatch_endpoint_rejects_missing_secret(self):
        response = self.client.post("/line/internal/dispatch")
        self.assertEqual(response.status_code, 401)

    def login_headers(self):
        passwords = CryptContext(schemes=["argon2", "bcrypt"], deprecated="auto",
                                 argon2__memory_cost=512, argon2__time_cost=1, argon2__parallelism=1)
        user = self.db.query(models.User).filter(models.User.user_id == self.user_id).one()
        user.hashed_password = passwords.hash("Line-password-2026")
        self.db.commit()
        patcher = patch("app.auth.passwords", passwords)
        patcher.start()
        self.addCleanup(patcher.stop)
        response = self.client.post("/login/", json={"email": "line@example.com", "password": "Line-password-2026"})
        self.assertEqual(response.status_code, 200, response.text)
        return {"Authorization": "Bearer " + response.json()["access_token"]}

    def test_binding_enable_disable_and_unlink(self):
        headers = self.login_headers()
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-bind", enabled=True, language_code="zh"))
        self.db.commit()
        status = self.client.get("/line/status", headers=headers)
        self.assertEqual(status.status_code, 200)
        self.assertTrue(status.json()["linked"])
        disabled = self.client.post("/line/disable", headers=headers)
        self.assertEqual(disabled.status_code, 200)
        self.assertFalse(disabled.json()["enabled"])
        enabled = self.client.post("/line/enable", headers=headers)
        self.assertTrue(enabled.json()["enabled"])
        unlinked = self.client.post("/line/unlink", headers=headers)
        self.assertEqual(unlinked.json()["linked"], False)
        self.assertIsNone(self.db.query(LineBinding).filter(LineBinding.user_id == self.user_id).first())

    def test_bind_start_returns_line_login_url(self):
        headers = self.login_headers()
        env = {
            "LINE_LOGIN_CHANNEL_ID": "1234567890",
            "LINE_LOGIN_CHANNEL_SECRET": "login-secret",
            "LINE_LOGIN_CALLBACK_URL": "https://wakemate.wakemateok.workers.dev/line/login/callback",
        }
        with patch.dict(os.environ, env):
            response = self.client.post("/line/bind/start", headers=headers, json={"language_code": "en"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("https://access.line.me/oauth2/v2.1/authorize?", response.json()["authorize_url"])

    def test_webhook_rejects_invalid_signature_and_disables_on_unfollow(self):
        secret = "channel-secret"
        body = json.dumps({
            "events": [{"type": "unfollow", "source": {"userId": "U-follow"}}],
        }).encode("utf-8")
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-follow", enabled=True, language_code="zh"))
        self.db.commit()
        with patch.dict(os.environ, {"LINE_CHANNEL_SECRET": secret}):
            rejected = self.client.post("/line/webhook", content=body, headers={"X-Line-Signature": "bad"})
            self.assertEqual(rejected.status_code, 400)
            signature = base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("utf-8")
            accepted = self.client.post("/line/webhook", content=body, headers={"X-Line-Signature": signature})
        self.assertEqual(accepted.status_code, 200, accepted.text)
        binding = self.db.query(LineBinding).filter(LineBinding.line_user_id == "U-follow").one()
        self.assertFalse(binding.enabled)
        self.assertTrue(signature_matches(body, signature, secret))

    def test_emergency_stop_blocks_sending(self):
        now = datetime(2026, 12, 14, 5, 32, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        self.add_recommendation(timing, 50)
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-stop", enabled=True, language_code="zh"))
        self.db.commit()
        env = {
            "LINE_SEND_ENABLED": "true",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "LINE_TEST_ALLOWLIST": "U-stop",
            "LINE_EMERGENCY_STOP": "true",
        }
        with patch.dict(os.environ, env), patch("app.line_client.push_flex") as push:
            result = dispatch_due_reminders(self.db, now=now)
        self.assertTrue(result["disabled"])
        self.assertTrue(result["emergency_stop"])
        push.assert_not_called()

    def test_expired_reminder_is_recorded_and_not_sent(self):
        now = datetime(2026, 12, 14, 5, 50, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        self.add_recommendation(timing, 50)
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-late", enabled=True, language_code="id"))
        self.db.commit()
        env = {"LINE_SEND_ENABLED": "true", "LINE_CHANNEL_ACCESS_TOKEN": "test-token", "LINE_TEST_ALLOWLIST": "U-late"}
        with patch.dict(os.environ, env), \
                patch("app.line_client.read_quota", return_value={
                    "ok": True, "type": "limited", "value": 200, "consumption": 4, "remaining": 196,
                }), \
                patch("app.line_client.push_flex") as push:
            dispatch_due_reminders(self.db, now=now)
        push.assert_not_called()
        recorded = self.db.query(LineDelivery).filter(LineDelivery.user_id == self.user_id).one()
        self.assertEqual(recorded.status, "skipped_past")
        self.assertEqual(recorded.recommended_amount, 50)

    def test_quota_exhaustion_stops_sending(self):
        now = datetime(2026, 12, 14, 5, 32, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        self.add_recommendation(timing, 50)
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-quota", enabled=True, language_code="zh"))
        self.db.commit()
        env = {"LINE_SEND_ENABLED": "true", "LINE_CHANNEL_ACCESS_TOKEN": "test-token", "LINE_TEST_ALLOWLIST": "U-quota"}
        with patch.dict(os.environ, env), \
                patch("app.line_client.read_quota", return_value={
                    "ok": True, "type": "limited", "value": 200, "consumption": 200, "remaining": 0,
                }), \
                patch("app.line_client.push_flex") as push:
            result = dispatch_due_reminders(self.db, now=now)
        self.assertEqual(result["sent"], 0)
        push.assert_not_called()
        recorded = self.db.query(LineDelivery).filter(LineDelivery.user_id == self.user_id).one()
        self.assertEqual(recorded.status, "quota_exhausted")

    def test_line_tables_are_created_without_dropping_existing_tables(self):
        tables = set(inspect(self.engine).get_table_names())
        for name in ("line_bindings", "line_bind_states", "line_deliveries", "line_quota_snapshots", "users", "recommendations_caffeine"):
            self.assertIn(name, tables)
        self.assertTrue(all(
            "CREATE TABLE IF NOT EXISTS" in statement
            or "CREATE INDEX IF NOT EXISTS" in statement
            or "ADD COLUMN IF NOT EXISTS" in statement
            for statement in LINE_TABLE_STATEMENTS
        ))

    def test_recalculation_with_new_amount_does_not_repeat_same_time(self):
        now = datetime(2026, 12, 14, 5, 32, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        self.add_recommendation(timing, 50)
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U123", enabled=True, language_code="zh"))
        self.db.commit()
        sent = []

        def fake_push(line_user_id, message, retry_key=None):
            sent.append(message)
            return 200, {}

        env = {
            "LINE_SEND_ENABLED": "true",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "LINE_TEST_ALLOWLIST": "U123",
        }
        with patch.dict(os.environ, env), \
                patch("app.line_client.read_quota", return_value={
                    "ok": True, "type": "limited", "value": 200, "consumption": 10, "remaining": 190,
                }), \
                patch("app.line_client.push_flex", side_effect=fake_push):
            first = dispatch_due_reminders(self.db, now=now)
            for row in self.db.query(models.RecommendationsCaffeine).filter(
                models.RecommendationsCaffeine.user_id == self.user_id
            ):
                row.is_active = False
            self.db.commit()
            self.add_recommendation(timing, 80, run_id=uuid4())
            second = dispatch_due_reminders(self.db, now=now)
        self.assertEqual(first["sent"], 1)
        self.assertEqual(second["sent"], 0)
        self.assertEqual(len(sent), 1)

    def test_manual_disable_stays_off_after_follow(self):
        headers = self.login_headers()
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-manual", enabled=True, language_code="zh"))
        self.db.commit()
        disabled = self.client.post("/line/disable", headers=headers)
        self.assertFalse(disabled.json()["enabled"])
        secret = "channel-secret"
        body = json.dumps({
            "events": [
                {"type": "unfollow", "source": {"userId": "U-manual"}},
                {"type": "follow", "source": {"userId": "U-manual"}},
            ],
        }).encode("utf-8")
        signature = base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("utf-8")
        with patch.dict(os.environ, {"LINE_CHANNEL_SECRET": secret}):
            response = self.client.post("/line/webhook", content=body, headers={"X-Line-Signature": signature})
        self.assertEqual(response.status_code, 200, response.text)
        binding = self.db.query(LineBinding).filter(LineBinding.line_user_id == "U-manual").one()
        self.assertFalse(binding.enabled)
        self.assertTrue(binding.disabled_by_user)

    def test_follow_restores_notifications_after_unfollow_without_manual_disable(self):
        self.db.add(LineBinding(
            user_id=self.user_id,
            line_user_id="U-rejoin",
            enabled=True,
            disabled_by_user=False,
            language_code="zh",
        ))
        self.db.commit()
        secret = "channel-secret"

        def post_event(event_type):
            body = json.dumps({
                "events": [{"type": event_type, "source": {"userId": "U-rejoin"}}],
            }).encode("utf-8")
            signature = base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("utf-8")
            return self.client.post("/line/webhook", content=body, headers={"X-Line-Signature": signature})

        with patch.dict(os.environ, {"LINE_CHANNEL_SECRET": secret}):
            self.assertEqual(post_event("unfollow").status_code, 200)
            self.assertEqual(post_event("follow").status_code, 200)
        binding = self.db.query(LineBinding).filter(LineBinding.line_user_id == "U-rejoin").one()
        self.assertTrue(binding.enabled)

    def test_account_outside_allowlist_is_not_notified(self):
        now = datetime(2026, 12, 14, 5, 32, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        self.add_recommendation(timing, 50)
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-other", enabled=True, language_code="zh"))
        self.db.commit()
        env = {
            "LINE_SEND_ENABLED": "true",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "LINE_TEST_ALLOWLIST": "U-allowed",
        }
        with patch.dict(os.environ, env), patch("app.line_client.push_flex") as push:
            result = dispatch_due_reminders(self.db, now=now)
        self.assertEqual(result["sent"], 0)
        push.assert_not_called()
        self.assertEqual(self.db.query(LineDelivery).filter(LineDelivery.user_id == self.user_id).count(), 0)

    def test_flex_contains_only_time_amount_and_site_link(self):
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        message = build_caffeine_flex(timing, 50, "zh")
        body_text = json.dumps(message, ensure_ascii=False)
        self.assertIn("13:30", body_text)
        self.assertIn("50 mg", body_text)
        self.assertIn("建議攝取時間", body_text)
        self.assertIn("建議咖啡因量", body_text)
        self.assertNotIn("問卷", body_text)
        self.assertNotIn("睡眠", body_text)
        self.assertEqual(message["type"], "flex")

    def test_dispatch_accepts_cron_secret(self):
        with patch.dict(os.environ, {"LINE_CRON_SECRET": "cron-secret", "LINE_SEND_ENABLED": "false"}):
            rejected = self.client.post("/line/internal/dispatch", headers={"x-wakemate-line-cron": "wrong"})
            accepted = self.client.post("/line/internal/dispatch", headers={"x-wakemate-line-cron": "cron-secret"})
        self.assertEqual(rejected.status_code, 401)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertTrue(accepted.json()["disabled"])

    def test_latest_source_keeps_every_active_app_recommendation(self):
        source = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
        older = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        newer = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
        self.add_recommendation(older, 50, run_id=uuid4(), source=source, updated=source)
        self.add_recommendation(newer, 80, run_id=uuid4(), source=source, updated=source + timedelta(minutes=5))
        self.add_recommendation(older - timedelta(hours=2), 30, source=source - timedelta(days=1))
        current = current_recommendations(self.db, self.user_id)
        self.assertEqual(sorted(item[2] for item in current), [50, 80])

    def test_same_minute_uses_the_newer_active_amount_once(self):
        source = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        self.add_recommendation(timing, 50, source=source, updated=source)
        self.add_recommendation(timing, 80, source=source, updated=source + timedelta(minutes=1))
        current = current_recommendations(self.db, self.user_id)
        self.assertEqual([item[2] for item in current], [80])

    def test_empty_allowlist_sends_nothing(self):
        now = datetime(2026, 12, 14, 5, 32, tzinfo=timezone.utc)
        self.add_recommendation(datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc), 50)
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-open", enabled=True, language_code="zh"))
        self.db.commit()
        env = {
            "LINE_SEND_ENABLED": "true",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "LINE_TEST_ALLOWLIST": "",
            "LINE_ALLOW_ALL_USERS": "false",
            "LINE_EMERGENCY_STOP": "false",
        }
        with patch.dict(os.environ, env), patch("app.line_client.push_flex") as push:
            result = dispatch_due_reminders(self.db, now=now)
        self.assertEqual(result["sent"], 0)
        push.assert_not_called()

    def test_quota_unavailable_does_not_block_a_later_send(self):
        now = datetime(2026, 12, 14, 5, 32, tzinfo=timezone.utc)
        self.add_recommendation(datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc), 50)
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-later", enabled=True, language_code="zh"))
        self.db.commit()
        env = {
            "LINE_SEND_ENABLED": "true",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "LINE_TEST_ALLOWLIST": "U-later",
        }
        with patch.dict(os.environ, env), \
                patch("app.line_client.read_quota", return_value={
                    "ok": False, "type": None, "value": None, "consumption": None, "remaining": None,
                }), \
                patch("app.line_client.push_flex") as push:
            blocked = dispatch_due_reminders(self.db, now=now)
        self.assertEqual(blocked["sent"], 0)
        self.assertTrue(blocked["quota_unavailable"])
        push.assert_not_called()
        self.assertEqual(self.db.query(LineDelivery).count(), 0)
        with patch.dict(os.environ, env), \
                patch("app.line_client.read_quota", return_value={
                    "ok": True, "type": "limited", "value": 200, "consumption": 1, "remaining": 199,
                }), \
                patch("app.line_client.push_flex", return_value=(200, {})) as push:
            sent = dispatch_due_reminders(self.db, now=now)
        self.assertEqual(sent["sent"], 1)
        push.assert_called_once()

    def test_unknown_quota_type_does_not_send(self):
        now = datetime(2026, 12, 14, 5, 32, tzinfo=timezone.utc)
        self.add_recommendation(datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc), 50)
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-unknown", enabled=True, language_code="zh"))
        self.db.commit()
        env = {
            "LINE_SEND_ENABLED": "true",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "LINE_TEST_ALLOWLIST": "U-unknown",
        }
        with patch.dict(os.environ, env), \
                patch("app.line_client.read_quota", return_value={
                    "ok": True, "type": "unexpected", "value": None, "consumption": None, "remaining": None,
                }), \
                patch("app.line_client.push_flex") as push:
            result = dispatch_due_reminders(self.db, now=now)
        self.assertEqual(result["sent"], 0)
        push.assert_not_called()
        self.assertEqual(self.db.query(LineDelivery).count(), 0)

    def test_push_refuses_without_send_flag_allowlist_or_during_stop(self):
        message = {"type": "flex", "altText": "test", "contents": {"type": "bubble"}}
        with patch("app.line_client._request") as request:
            with patch.dict(os.environ, {"LINE_SEND_ENABLED": "false", "LINE_CHANNEL_ACCESS_TOKEN": "token", "LINE_TEST_ALLOWLIST": "U1"}):
                with self.assertRaises(RuntimeError):
                    line_client.push_flex("U1", message)
            with patch.dict(os.environ, {
                "LINE_SEND_ENABLED": "true",
                "LINE_EMERGENCY_STOP": "true",
                "LINE_CHANNEL_ACCESS_TOKEN": "token",
                "LINE_TEST_ALLOWLIST": "U1",
            }):
                with self.assertRaises(RuntimeError):
                    line_client.push_flex("U1", message)
            with patch.dict(os.environ, {
                "LINE_SEND_ENABLED": "true",
                "LINE_EMERGENCY_STOP": "false",
                "LINE_CHANNEL_ACCESS_TOKEN": "token",
                "LINE_TEST_ALLOWLIST": "U-allowed",
                "LINE_ALLOW_ALL_USERS": "false",
            }):
                with self.assertRaises(RuntimeError):
                    line_client.push_flex("U-other", message)
        request.assert_not_called()

    def test_flex_button_opens_wakemate(self):
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        message = build_caffeine_flex(timing, 50, "zh")
        button = message["contents"]["footer"]["contents"][1]
        self.assertEqual(button["action"]["uri"], "https://wakemate.wakemateok.workers.dev")
        self.assertEqual(button["action"]["label"], "前往 WakeMate")
        self.assertEqual(len(message["contents"]["body"]["contents"][1]["contents"]), 2)

    def signed_webhook(self, events, secret="channel-secret"):
        body = json.dumps({"events": events}).encode("utf-8")
        signature = base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("utf-8")
        with patch.dict(os.environ, {"LINE_CHANNEL_SECRET": secret}):
            return self.client.post("/line/webhook", content=body, headers={"X-Line-Signature": signature})

    def bind_through_login(self, line_user_id):
        headers = self.login_headers()
        env = {
            "LINE_LOGIN_CHANNEL_ID": "1234567890",
            "LINE_LOGIN_CHANNEL_SECRET": "login-secret",
            "LINE_LOGIN_CALLBACK_URL": "https://wakemate.wakemateok.workers.dev/line/login/callback",
        }
        with patch.dict(os.environ, env):
            started = self.client.post("/line/bind/start", headers=headers, json={"language_code": "zh"})
        self.assertEqual(started.status_code, 200, started.text)
        self.assertIn("bot_prompt=aggressive", started.json()["authorize_url"])
        state = self.db.query(LineBindState).filter(LineBindState.user_id == self.user_id).one().state
        with patch("app.line_client.exchange_code", return_value="access"), \
                patch("app.line_client.fetch_profile", return_value=line_user_id):
            callback = self.client.get("/line/login/callback", params={"code": "auth-code", "state": state})
        self.assertEqual(callback.status_code, 200, callback.text)
        self.assertIn("line_bind=linked", callback.text)
        self.assertIn("location.replace", callback.text)
        return self.db.query(LineBinding).filter(LineBinding.user_id == self.user_id).one()

    def test_callback_reports_cancel_failure_expiry_and_duplicate_binding(self):
        cancelled = self.client.get("/line/login/callback", params={"error": "access_denied"})
        self.assertEqual(cancelled.status_code, 400)
        self.assertIn("已取消 LINE 授權。", cancelled.text)
        self.assertIn("line_bind=cancelled", cancelled.text)

        failed = self.client.get("/line/login/callback")
        self.assertEqual(failed.status_code, 400)
        self.assertIn("line_bind=failed", failed.text)

        self.db.add(LineBindState(
            state="expired-state",
            user_id=self.user_id,
            language_code="zh",
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        ))
        self.db.commit()
        expired = self.client.get("/line/login/callback", params={"code": "auth-code", "state": "expired-state"})
        self.assertEqual(expired.status_code, 400)
        self.assertIn("line_bind=expired", expired.text)

        other_id = uuid4()
        self.db.add(models.User(
            user_id=other_id,
            name="Other",
            email="other-line@example.com",
            hashed_password="unused",
        ))
        self.db.add(LineBinding(user_id=other_id, line_user_id="U-taken", enabled=True, language_code="zh"))
        self.db.commit()
        headers = self.login_headers()
        env = {
            "LINE_LOGIN_CHANNEL_ID": "1234567890",
            "LINE_LOGIN_CHANNEL_SECRET": "login-secret",
            "LINE_LOGIN_CALLBACK_URL": "https://wakemate.wakemateok.workers.dev/line/login/callback",
        }
        with patch.dict(os.environ, env):
            started = self.client.post("/line/bind/start", headers=headers, json={"language_code": "zh"})
        self.assertEqual(started.status_code, 200, started.text)
        state = self.db.query(LineBindState).filter(
            LineBindState.user_id == self.user_id,
            LineBindState.state != "expired-state",
        ).one().state
        with patch("app.line_client.exchange_code", return_value="access"), \
                patch("app.line_client.fetch_profile", return_value="U-taken"):
            taken = self.client.get("/line/login/callback", params={"code": "auth-code", "state": state})
        self.assertEqual(taken.status_code, 409)
        self.assertIn("line_bind=taken", taken.text)
        self.assertIsNone(self.db.query(LineBinding).filter(LineBinding.user_id == self.user_id).first())

    def test_friend_first_does_not_bind_until_web_login(self):
        followed = self.signed_webhook([{"type": "follow", "source": {"userId": "U-friend-first"}}])
        self.assertEqual(followed.status_code, 200, followed.text)
        self.assertEqual(self.db.query(LineBinding).count(), 0)
        binding = self.bind_through_login("U-friend-first")
        self.assertTrue(binding.enabled)
        self.assertFalse(binding.disabled_by_user)

    def test_web_login_first_binds_before_any_follow_event(self):
        binding = self.bind_through_login("U-web-first")
        self.assertTrue(binding.enabled)
        self.assertFalse(binding.disabled_by_user)
        followed = self.signed_webhook([{"type": "follow", "source": {"userId": "U-web-first"}}])
        self.assertEqual(followed.status_code, 200, followed.text)
        self.db.refresh(binding)
        self.assertTrue(binding.enabled)

    def test_manual_disable_stays_off_when_friend_is_added_again(self):
        binding = self.bind_through_login("U-off")
        headers = self.login_headers()
        disabled = self.client.post("/line/disable", headers=headers)
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.signed_webhook([
            {"type": "unfollow", "source": {"userId": "U-off"}},
            {"type": "follow", "source": {"userId": "U-off"}},
        ])
        self.db.refresh(binding)
        self.assertFalse(binding.enabled)
        self.assertTrue(binding.disabled_by_user)

    def test_postgres_changes_are_additive_and_rollback_drops_only_line_tables(self):
        combined = "\n".join(LINE_TABLE_STATEMENTS).lower()
        self.assertIn("create table if not exists line_bindings", combined)
        self.assertIn("create table if not exists line_deliveries", combined)
        self.assertIn("add column if not exists retry_key", combined)
        self.assertNotIn("drop table", combined)
        self.assertNotIn("users", combined)
        self.assertNotIn("recommendations_caffeine", combined)
        rollback = " ".join(LINE_ROLLBACK_STATEMENTS).lower()
        for name in ("line_quota_snapshots", "line_deliveries", "line_bind_states", "line_bindings"):
            self.assertIn(f"drop table if exists {name}", rollback)
        self.assertNotIn("users", rollback)
        self.assertNotIn("recommendations", rollback)

    def test_retry_uses_one_line_key_and_conflict_is_not_sent_again(self):
        now = datetime(2026, 12, 14, 5, 32, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        self.add_recommendation(timing, 50)
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-retry", enabled=True, language_code="zh"))
        self.db.commit()
        keys = []

        def fake_push(line_user_id, message, retry_key=None):
            keys.append(retry_key)
            return (500, {}) if len(keys) == 1 else (409, {})

        env = {
            "LINE_SEND_ENABLED": "true",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "LINE_TEST_ALLOWLIST": "U-retry",
        }
        quota = {"ok": True, "type": "limited", "value": 200, "consumption": 1, "remaining": 199}
        with patch.dict(os.environ, env), patch("app.line_client.read_quota", return_value=quota), \
                patch("app.line_client.push_flex", side_effect=fake_push):
            failed = dispatch_due_reminders(self.db, now=now)
            retried = dispatch_due_reminders(self.db, now=now)
            again = dispatch_due_reminders(self.db, now=now)
        self.assertEqual(failed["failed"], 1)
        self.assertEqual(retried["sent"], 1)
        self.assertEqual(again["sent"], 0)
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(len(keys[0]), 36)
        saved = self.db.query(LineDelivery).one()
        self.assertEqual(saved.status, "sent")
        self.assertEqual(saved.detail, "line_retry_deduped")
        self.assertEqual(saved.retry_key, keys[0])

    def test_in_flight_send_is_not_claimed_by_another_dispatch(self):
        now = datetime(2026, 12, 14, 5, 32, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        self.add_recommendation(timing, 50)
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-flight", enabled=True, language_code="zh"))
        self.db.add(LineDelivery(
            user_id=self.user_id,
            reminder_key="2026-12-14T13:30",
            recommended_timing=timing,
            recommended_amount=50,
            status="sending",
            detail="claim:current",
            retry_key="11111111-1111-4111-8111-111111111111",
            created_at=now,
        ))
        self.db.commit()
        env = {
            "LINE_SEND_ENABLED": "true",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "LINE_TEST_ALLOWLIST": "U-flight",
        }
        quota = {"ok": True, "type": "limited", "value": 200, "consumption": 1, "remaining": 199}
        with patch.dict(os.environ, env), patch("app.line_client.read_quota", return_value=quota), \
                patch("app.line_client.push_flex") as push:
            result = dispatch_due_reminders(self.db, now=now)
        push.assert_not_called()
        self.assertEqual(result["sent"], 0)
        self.assertEqual(self.db.query(LineDelivery).one().status, "sending")

    def test_stuck_send_retries_the_same_line_key(self):
        now = datetime(2026, 12, 14, 5, 32, tzinfo=timezone.utc)
        timing = datetime(2026, 12, 14, 5, 30, tzinfo=timezone.utc)
        self.add_recommendation(timing, 50)
        self.db.add(LineBinding(user_id=self.user_id, line_user_id="U-stuck", enabled=True, language_code="zh"))
        self.db.add(LineDelivery(
            user_id=self.user_id,
            reminder_key="2026-12-14T13:30",
            recommended_timing=timing,
            recommended_amount=50,
            status="sending",
            detail="claim:crashed",
            retry_key="22222222-2222-4222-8222-222222222222",
            created_at=now - timedelta(minutes=3),
        ))
        self.db.commit()
        env = {
            "LINE_SEND_ENABLED": "true",
            "LINE_CHANNEL_ACCESS_TOKEN": "test-token",
            "LINE_TEST_ALLOWLIST": "U-stuck",
        }
        quota = {"ok": True, "type": "limited", "value": 200, "consumption": 1, "remaining": 199}
        with patch.dict(os.environ, env), patch("app.line_client.read_quota", return_value=quota), \
                patch("app.line_client.push_flex", return_value=(409, {})) as push:
            result = dispatch_due_reminders(self.db, now=now)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(push.call_args.args[2], "22222222-2222-4222-8222-222222222222")
        self.assertEqual(self.db.query(LineDelivery).one().status, "sent")
