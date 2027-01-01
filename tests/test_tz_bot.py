import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest.mock import Mock, patch

import tz_bot as tz


GROUP = -1000000000044


def message(text, chat_id=GROUP, user=48):
    return {"message_id": 27, "chat": {"id": chat_id, "type": "supergroup" if chat_id < 0 else "private"},
            "from": {"id": user, "is_bot": False}, "text": text}


def response(result):
    return io.BytesIO(json.dumps({"ok": True, "result": result}).encode())


class TestTZChannelQuery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.api = tz.TZ("https://tz.example.test/", "120:test")
        self.api.http = Mock()
        self.worker = tz.Worker(self.api, 42, {"backend_token": "demo"}, self.path)

    def payload(self, index):
        request = self.api.http.open.call_args_list[index].args[0]
        if request.get_method() == "GET":
            url, _, query = request.full_url.partition("?")
            return url, {k: json.loads(v) for k, v in urllib.parse.parse_qsl(query)}
        return request.full_url, json.loads(request.data)

    def test_direct_group_query_and_offset_after_restart(self):
        csv = self.path / "example.csv"
        csv.write_text("渠道编码,来源编号\nA&B,abc12\n", encoding="utf-8")
        self.worker.config["sheet_csv_path"] = str(csv)
        self.api.http.open.side_effect = [
            response({"id": 120, "is_bot": True, "username": "example_bot"}), response({"url": ""}),
            response([{"update_id": 4, "message": message("wpp_123\nwpp999")}]),
            response({"message_id": 28}), response([]),
        ]
        self.api.check(42)
        with patch.object(tz.core, "call_backend_user", side_effect=[
            {"sms_phone": "https://abc12.example.test", "address": "192.0.2.7", "font_rgb": "中国 河南 许昌"},
            None,
        ]) as backend:
            self.worker.poll()
        self.assertEqual([call.args[0] for call in backend.call_args_list], ["wpp_123", "wpp999"])
        self.assertEqual(self.payload(2), ("https://tz.example.test/bot120:test/getUpdates",
                                           {"timeout": 30, "offset": 0, "allowed_updates": ["message"]}))
        url, reply = self.payload(3)
        self.assertEqual(url, "https://tz.example.test/bot120:test/sendMessage")
        self.assertEqual(reply["chat_id"], GROUP)
        self.assertEqual(reply["reply_to_message_id"], 27)
        self.assertEqual(reply["parse_mode"], "HTML")
        for fragment in ("<code>A&amp;B</code>", "河南 许昌", "192.0.2.7", "wpp999", "未查到"):
            self.assertIn(fragment, reply["text"])
        tz.Worker(self.api, 0, {}, self.path).poll()
        self.assertEqual(self.payload(4)[1]["offset"], 5)
        self.assertNotIn("wpp_123", self.worker.path.read_text())

    def test_any_group_and_ip_query_without_owner(self):
        self.worker.owner = 0
        self.api.http.open.side_effect = [response({}), response({})]
        with patch.object(tz.core, "call_backend_users_by_ip", return_value=[{"username": "sample"}]) as backend:
            self.worker.handle(message("查IP 192.0.2.8"))
            self.worker.handle(message("192.0.2.8", GROUP - 3, 908))
        self.assertEqual(backend.call_count, 2)
        self.assertIn("sample", self.payload(1)[1]["text"])
        self.assertEqual(self.payload(1)[1]["chat_id"], GROUP - 3)

    def test_skip_unrelated_messages(self):
        for msg in (message("+100"), message("开始"), message(""), message("/ip@other_bot 192.0.2.1"),
                    message("a", 48), message("a", 42, 48), message("a", GROUP, 120),
                    dict(message("a"), ephemeral_message_id=72),
                    dict(message("a"), **{"from": {"id": 50, "is_bot": True}})):
            self.worker.handle(msg)
        self.api.http.open.assert_not_called()

    def test_private_owner_and_no_leaked_errors(self):
        self.api.http.open.return_value = response({})
        with patch.object(tz.queries, "query_text", side_effect=RuntimeError("secret")), patch("sys.stderr", new=io.StringIO()) as log:
            self.worker.handle(message("demo", 42, 42))
            self.assertNotIn("secret", log.getvalue())
        self.assertNotIn("secret", self.payload(0)[1]["text"])

    def test_webhook_and_wrong_bot_are_rejected(self):
        self.api.http.open.side_effect = [response({"id": 120, "is_bot": True}), response({"url": "https://test"}),
                                          response({"id": 121, "is_bot": True})]
        for _ in range(2):
            with self.assertRaises(tz.TZError):
                self.api.check(42)
        self.assertEqual(self.api.http.open.call_count, 3)

    def test_no_redirect_or_token_exposure(self):
        for base in ("", "https://api.telegram.org", "http://test", "https://test/bot", "https://x@y"):
            with self.assertRaises(tz.TZError):
                tz.TZ(base, "120:test")
        self.assertIsNone(tz.NoRedirect().redirect_request(None, None, 302, "", {}, "https://elsewhere"))
        self.api.http.open.side_effect = urllib.error.HTTPError(self.api.prefix, 502, "secret", {}, io.BytesIO(b"secret"))
        with self.assertRaises(tz.Retry) as error:
            self.api.call("getUpdates")
        self.assertNotIn("120:test", str(error.exception))
        self.assertNotIn("secret", str(error.exception))

    def test_read_methods_get_and_write_post(self):
        self.api.http.open.side_effect = [response({}) for _ in range(4)]
        for method in ("getMe", "getWebhookInfo", "getUpdates"):
            self.api.call(method)
            request = self.api.http.open.call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.full_url, self.api.prefix + method)
            self.assertIsNone(request.data)
            self.assertFalse(request.has_header("Content-type"))
            self.assertIn("TZ-Channel-Query", request.get_header("User-agent"))
        self.api.call("sendMessage", text="hello")
        request = self.api.http.open.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, self.api.prefix + "sendMessage")
        self.assertEqual(json.loads(request.data), {"text": "hello"})

    def test_403_diagnostics_no_secrets(self):
        for headers, expected in [
            ({"cf-mitigated": "challenge", "CF-Ray": "abcd1234abcd5678-SIN"}, "Cloudflare 验证页，CF-Ray=abcd1234abcd5678-SIN"),
            ({"Content-Type": "text/html", "CF-Ray": "secret"}, "HTML"),
            ({"Content-Type": "application/json"}, "JSON"),
        ]:
            self.api.http.open.side_effect = urllib.error.HTTPError(
                self.api.prefix, 403, "secret", headers, io.BytesIO(b"secret"))
            with self.assertRaises(tz.Forbidden) as exc:
                tz.check_identity(self.api, 0, True)
            self.assertIn(expected, str(exc.exception))
            self.assertNotIn("secret", str(exc.exception))
            self.assertNotIn("120:test", str(exc.exception))
            with self.assertRaises(tz.TZError) as denied:
                self.api.call("sendMessage", text="demo")
            self.assertNotIsInstance(denied.exception, tz.Forbidden)

    def test_startup_getme_waits_without_polling_or_restarting(self):
        self.api.http.open.side_effect = [
            urllib.error.HTTPError(self.api.prefix, 403, "blocked", {}, io.BytesIO()),
            response({"id": 120, "is_bot": True}), response({"url": ""})]
        with patch("tz_bot.time.sleep") as sleep, patch("sys.stderr", new=io.StringIO()):
            tz.check_identity(self.api, 0, False)
        sleep.assert_called_once_with(60)
        self.assertEqual([c.args[0].full_url.split("/")[-1] for c in self.api.http.open.call_args_list],
                         ["getMe", "getMe", "getWebhookInfo"])

    def test_transient_send_does_not_skip_update(self):
        self.api.http.open.side_effect = [response([{"update_id": 12, "message": message("/help")}]), TimeoutError()]
        with self.assertRaises(tz.Retry):
            self.worker.poll()
        self.assertEqual(self.worker.offset, 0)

    def test_source_config_stays_separate(self):
        source = self.path / "source"
        source.mkdir()
        config = source / "example.json"
        config.write_text(json.dumps({"telegram_bot_token": "99:original", "backend_base": "https://backend.example.test"}))
        with patch.dict(os.environ, {"CHANNEL_QUERY_MASTER_KEY": tz.core.generate_master_key()}, clear=True), \
             patch.object(tz.core, "BACKEND_TOKEN_FILE", self.path / ".backend_token.enc"):
            original = source / ".backend_token.enc"
            tz.core.secure_write_text(original, "sample")
            before = original.read_bytes()
            settings = tz.load_settings(config, source, self.path, "120:test")
            self.assertEqual(settings, {"backend_base": "https://backend.example.test"})
            self.assertEqual(tz.core.read_saved_backend_token(), "sample")
            tz.core.secure_write_text(tz.core.BACKEND_TOKEN_FILE, "changed")
            self.assertEqual(original.read_bytes(), before)
            with self.assertRaises(tz.TZError):
                tz.load_settings(config, source, self.path, "99:original")
