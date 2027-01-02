"""Session lifecycle tests use only temporary, synthetic state and an offline portal."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import importlib.util
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

import supp_portal as portal

ORIGIN = "https://portal.example.test"
OLD = {"cookies": [], "origins": []}
FRESH = {"cookies": [], "origins": [{"origin": ORIGIN, "localStorage": [
    {"name": "fixture", "value": "valid"}]}]}


class RenewalTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.state = Path(folder) / ".tz_portal.enc"
        self.enterContext(patch.object(portal.core, "DATA_DIR", self.state.parent))
        self.enterContext(patch.dict(os.environ, {"CHANNEL_QUERY_MASTER_KEY": Fernet.generate_key().decode()}))
        self.log = io.StringIO()
        self.enterContext(redirect_stderr(self.log))
        self.enterContext(redirect_stdout(self.log))
        self.original = {"origin": ORIGIN, "session": OLD,
                         "renewal": {"username": "example", "password": "private-fixture"}}
        portal.save_record(self.state, self.original)

    def record(self):
        return portal.load_record(ORIGIN, self.state)

    def test_enroll_and_disable(self):
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="example"), \
                patch("getpass.getpass", return_value="private-fixture"), \
                patch.object(portal, "sign_in", return_value=FRESH):
            portal.login(ORIGIN, self.state, remember=True)
            self.assertEqual(self.record()["renewal"], self.original["renewal"])
            self.assertTrue(self.state.read_text().startswith("fernet:"))
            self.assertNotIn("private-fixture", self.state.read_text() + self.log.getvalue())
            portal.login(ORIGIN, self.state)
            self.assertNotIn("renewal", self.record())

    def test_session_rotated_and_stale_writer_ignored(self):
        page = Mock(url=ORIGIN + "/#/user/user")
        page.locator.return_value.first.is_visible.return_value = False
        page.context.storage_state.return_value = FRESH
        snapshot = portal.read_session(ORIGIN, self.state)
        portal.capture_session(page, ORIGIN, snapshot)
        self.assertEqual(snapshot, FRESH)
        self.assertEqual(self.record()["session"], FRESH)
        page.context.storage_state.return_value = {"cookies": [{"name": "old"}]}
        portal.capture_session(page, ORIGIN, OLD.copy())
        with patch.object(portal, "sign_in") as signin:
            portal.renew_expired(ORIGIN, OLD)
            signin.assert_not_called()
        self.assertEqual(self.record()["session"], FRESH)
        self.assertIn("renewal", self.record())

    def test_retry_once_after_expiry(self):
        with patch.object(portal, "sign_in", return_value=FRESH) as signin, \
                patch.object(portal, "query_once", side_effect=[portal.SessionExpired(), "done"]) as query:
            self.assertEqual(portal.query("demo", {"portal": ORIGIN}, False), "done")
            self.assertEqual(query.call_count, 2)
            self.assertEqual(query.call_args.args[-1], FRESH)
            signin.assert_called_once_with(ORIGIN, "example", "private-fixture")
            self.assertEqual(self.record()["session"], FRESH)
            self.assertNotIn("private-fixture", self.log.getvalue())

    def test_no_login_storm_on_repeat_expiry(self):
        op = Mock(side_effect=portal.SessionExpired())
        with patch.object(portal, "sign_in", return_value=FRESH) as signin:
            with self.assertRaises(portal.SessionExpired):
                portal.with_renewal(ORIGIN, op)
            with self.assertRaises(portal.PortalError):
                portal.with_renewal(ORIGIN, op)
            self.assertEqual(op.call_count, 3)
            self.assertEqual(signin.call_count, 1)

    def test_pause_after_three_failures_no_secrets_or_session_loss(self):
        with patch.object(portal, "sign_in", side_effect=RuntimeError("private-fixture")) as signin:
            for moment in [100, 101, 1001, 1902, 2900]:
                with patch.object(portal.time, "time", return_value=moment):
                    with self.assertRaises(portal.PortalError) as err:
                        portal.renew_expired(ORIGIN, OLD)
                    self.assertNotIn("private-fixture", str(err.exception))
            self.assertEqual(signin.call_count, 3)
            self.assertTrue(self.record()["paused"])
            self.assertEqual(self.record()["session"], OLD)
            self.assertNotIn("private-fixture", self.log.getvalue())

    def test_manual_only_or_wrong_origin_never_uses_password(self):
        with patch.object(portal, "sign_in") as signin:
            with self.assertRaises(portal.PortalError):
                portal.renew_expired("https://another.example.test", OLD)
            portal.save_record(self.state, {"origin": ORIGIN, "session": OLD})
            with self.assertRaises(portal.PortalError):
                portal.renew_expired(ORIGIN, OLD)
            signin.assert_not_called()

    def test_network_failure_keeps_original(self):
        original = self.state.read_bytes()
        with patch.object(portal, "browser", side_effect=TimeoutError("private-fixture")), \
                patch.object(portal, "sign_in") as signin:
            portal.maintain(ORIGIN)
            signin.assert_not_called()
            self.assertEqual(self.state.read_bytes(), original)
            self.assertNotIn("private-fixture", self.log.getvalue())

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "Runs in the TZ image")
    def test_browser_renewal_after_expiry(self):
        html = """<!doctype html><meta charset="utf-8">
          <div id="form">
            <input placeholder="用户名"><input type="password">
            <input placeholder="Google 验证码（所属分组开启时填写）">
            <button onclick="signin()">登录</button>
          </div>
          <script>
          function signin() {
            const fields = document.querySelectorAll("input");
            if (location.hash === '#/login' && fields[0].value === 'example' &&
                fields[1].value === 'private-fixture' && !fields[2].value) {
                localStorage.setItem('fixture', 'valid');
                location.hash = '#/user/user';
                render();
            }
          }
          function render() {
            if (location.hash === '#/user/user' && localStorage.getItem('fixture') === 'valid') {
              document.getElementById("form").innerHTML =
                '<textarea placeholder="单个模糊搜索，多个可换行粘贴"></textarea>' +
                '<div class="member-account-table"><div class="el-table__empty-text">' +
                '没有符合条件的账号</div></div>';
              localStorage.setItem('rotated', 'yes');
            }
          }
          render();
          </script>"""
        with portal.browser() as instance:
            def new_context(**kwargs):
                context = instance.new_context(**kwargs)
                context.route("**/*", lambda route: route.fulfill(
                    content_type="text/html; charset=utf-8", body=html))
                return context

            wrapped = Mock()
            wrapped.new_context.side_effect = new_context
            with patch.object(portal, "browser", side_effect=lambda: nullcontext(wrapped)), \
                    patch("getpass.getpass", side_effect=AssertionError("interactive prompt")), \
                    patch.object(portal, "sign_in", wraps=portal.sign_in) as signin:
                portal.keep_alive(ORIGIN)
                portal.keep_alive(ORIGIN)
                self.assertEqual(signin.call_count, 1)
                stored = self.record()["session"]["origins"][0]["localStorage"]
                self.assertIn({"name": "rotated", "value": "yes"}, stored)
