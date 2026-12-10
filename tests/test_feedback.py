import base64
import io
import json
import os
import unittest
from email import policy
from email.parser import BytesParser
from urllib.parse import parse_qs
from unittest.mock import MagicMock, patch

import test_auth_authorization as auth_fixture
from PIL import Image
from app import feedback


class FeedbackTests(unittest.TestCase):
    login = auth_fixture.AuthorizationTests.login

    def setUp(self):
        auth_fixture.AuthorizationTests.setUp(self)
        self.addCleanup(auth_fixture.AuthorizationTests.tearDown, self)
        self.payload = {"category": "suggestion", "description": "測試咖啡因飲料回報"}
        config = {"client_id": "test-id", "client_secret": "test-secret", "refresh_token": "test-refresh"}
        self.enterContext(patch.dict(os.environ, FEEDBACK_GMAIL_OAUTH_JSON=json.dumps(config)))
        self.open = self.enterContext(patch("app.feedback.build_opener")).return_value.open
        self.open.side_effect = lambda req, timeout: self.reply(
            {"access_token": "test-access"} if req.full_url == feedback.TOKEN_URL else {"id": "test-id"})

    @staticmethod
    def reply(data):
        cm = MagicMock()
        response = cm.__enter__.return_value
        response.status = 200
        response.read.return_value = json.dumps(data).encode()
        return cm

    def post(self, **extra):
        return self.client.post("/feedback/", headers=self.headers, json={**self.payload, **extra})

    def test_self_mail_includes_utf8_and_clean_screenshot(self):
        photo = io.BytesIO()
        Image.new("RGB", (4, 6)).save(photo, "PNG")
        res = self.post(subject="回饋", screenshot=base64.b64encode(photo.getvalue()).decode())
        self.assertEqual((res.status_code, res.json()), (202, {"status": "accepted"}))
        refresh, send = (call.args[0] for call in self.open.call_args_list)
        self.assertEqual(refresh.full_url, feedback.TOKEN_URL)
        self.assertEqual(parse_qs(refresh.data.decode())["scope"], [feedback.SEND_SCOPE])
        self.assertEqual(send.full_url, feedback.SEND_URL)
        self.assertEqual(send.get_header("Authorization"), "Bearer test-access")
        msg = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(json.loads(send.data)["raw"]))
        for field in ("From", "To"):
            self.assertEqual([a.addr_spec for a in msg[field].addresses], ["wakemateok@gmail.com"])
        self.assertNotIn("Reply-To", msg)
        self.assertIn(self.payload["description"], msg.get_body().get_content())
        self.assertNotIn("a@example.com", msg.get_body().get_content())
        jpg, = msg.iter_attachments()
        self.assertEqual(jpg.get_content_type(), "image/jpeg")
        self.assertEqual(Image.open(io.BytesIO(jpg.get_payload(decode=True))).size, (4, 6))

    def test_login_required_and_no_recipient_override(self):
        self.assertEqual(self.client.post("/feedback/", json=self.payload).status_code, 401)
        self.assertEqual(self.post(to="another@example.com").status_code, 422)
        self.assertEqual(self.post(description=" ").status_code, 422)
        self.assertEqual(self.post(screenshot="not an image").status_code, 422)
        self.open.assert_not_called()

    def test_invalid_configuration_never_delivers(self):
        with patch.dict(os.environ, FEEDBACK_GMAIL_OAUTH_JSON="{}"):
            self.assertEqual(self.post().status_code, 503)
        self.open.assert_not_called()

    def test_expired_grant_does_not_send_or_expose_provider_error(self):
        self.open.side_effect = OSError("test-refresh")
        res = self.post()
        self.assertEqual(res.status_code, 503)
        self.assertNotIn("test-refresh", res.text)
        self.assertEqual(self.open.call_count, 1)

    def test_missing_provider_id_or_timeout_is_not_success_and_no_retry(self):
        for send in [self.reply({}), TimeoutError()]:
            self.open.reset_mock()
            self.open.side_effect = [self.reply({"access_token": "test-access"}), send]
            self.assertEqual(self.post().status_code, 503)
            self.assertEqual(self.open.call_count, 2)

    def test_user_rate_limit(self):
        self.assertEqual([self.post().status_code for _ in range(6)], [202]*5 + [429])
        self.assertEqual(self.open.call_count, 10)
