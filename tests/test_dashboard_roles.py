import base64
import io
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import db, escalation, reviewer_api as api


class DashboardRoleTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "REVIEWER_ACCOUNTS": '{"101":{"chat_id":101}}',
            "STAFF_ACCOUNTS": (
                '{"202":{"chat_id":202,"role":"admin"},'
                '"303":{"chat_id":303,"role":"cooperative","reviewer_chat_ids":[101,404]}}'
            ),
        }))
        self.enterContext(patch.object(api, "settings", SimpleNamespace(
            escalation_chat_ids=(101,), urgent_escalation_chat_ids=(), telegram_token="mock",
        )))
        self.enterContext(patch.object(api, "_codes", {}))
        self.enterContext(patch.object(api, "_sessions", {}))

    def sign_in(self, contact):
        with patch.object(api.httpx, "post") as telegram:
            api.send_code(contact)
            telegram.assert_called_once()
        token = api.verify_code(contact, api._codes[contact][0])
        self.assertIsNotNone(token)
        return "Basic " + base64.b64encode(f"{contact}:{token}".encode()).decode()

    def test_roles_and_cooperative_scope_come_from_server_accounts(self):
        self.assertEqual(api.authenticate(self.sign_in("101"))[1], (101, "reviewer", ()))
        self.assertEqual(api.authenticate(self.sign_in("202"))[1], (202, "admin", ()))
        self.assertEqual(api.authenticate(self.sign_in("303"))[1], (303, "cooperative", (101,)))

    def test_staff_cannot_use_reviewer_actions_and_logout_revokes_the_token(self):
        auth = self.sign_in("303")
        reply = Mock()
        body = b'{"id":"ABC","rupees":200}'
        headers = Mock()
        headers.get.side_effect = {"Authorization": auth, "Content-Length": str(len(body))}.get
        headers.get_content_type.return_value = "application/json"
        handler = SimpleNamespace(headers=headers, rfile=io.BytesIO(body), reply=reply, path="/api/reviewer/fee")
        api.ReviewerHandler.do_POST(handler)
        self.assertEqual(reply.call_args.args[0], 403)
        handler.path = "/api/reviewer/logout"
        handler.rfile = io.BytesIO(body)
        api.ReviewerHandler.do_POST(handler)
        self.assertIsNone(api.authenticate(auth))

    def test_reassigned_account_cannot_reuse_an_existing_session(self):
        auth = self.sign_in("202")
        with patch.dict(os.environ, {"STAFF_ACCOUNTS": '{"202":{"chat_id":505,"role":"admin"}}'}):
            self.assertIsNone(api.authenticate(auth))

    def test_admin_can_manage_new_accounts_without_overwriting_bootstrap_roles(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(db, "settings", SimpleNamespace(database_path=directory / "accounts.sqlite3")))
        self.enterContext(patch.object(escalation, "settings", api.settings))
        self.enterContext(patch.dict(os.environ, {"MANAGE_STAKEHOLDER_ACCOUNTS": "1"}))
        db.init_db()
        admin = self.sign_in("202")
        cooperative = self.sign_in("303")

        def save(auth, **account):
            content = api.json.dumps(account).encode()
            headers = Mock()
            headers.get.side_effect = {"Authorization": auth, "Content-Length": str(len(content))}.get
            headers.get_content_type.return_value = "application/json"
            handler = SimpleNamespace(headers=headers, rfile=io.BytesIO(content), reply=Mock(), path="/api/reviewer/stakeholder")
            api.ReviewerHandler.do_POST(handler)
            return handler.reply.call_args.args[0]

        reviewer = {"chat_id": 404, "display_name": "Synthetic reviewer", "role": "reviewer", "enabled": True,
                    "vip": True, "areas": [], "reviewer_ids": [], "consent_confirmed": True}
        self.assertEqual(save(cooperative, **reviewer), 403)
        self.assertEqual(save(admin, **{**reviewer, "chat_id": 101}), 409)
        self.assertEqual(save(admin, **{**reviewer, "consent_confirmed": False}), 409)
        self.assertEqual(save(admin, **reviewer), 200)
        self.assertEqual(escalation._targets_for_case({"chat_id": 999, "contact_priority": "priority"}),
                         ((404, 101), "priority", 1))
        new_reviewer = self.sign_in("404")
        new_cooperative = {**reviewer, "chat_id": 505, "role": "cooperative", "vip": False,
                           "areas": [" Test   Village "], "reviewer_ids": [404]}
        self.assertEqual(save(admin, **new_cooperative), 200)
        self.assertEqual(api.dashboard_account("505"), (505, "cooperative", (404,)))
        self.assertEqual(api.staff_areas("505"), ("test village",))
        self.assertEqual(save(admin, **{**reviewer, "enabled": False}), 200)
        self.assertIsNone(api.authenticate(new_reviewer))
        self.assertEqual(api.dashboard_account("505"), (505, "cooperative", ()))
