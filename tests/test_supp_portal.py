"""Synthetic inputs only. The container runs these tests with --network none."""
import importlib.util
import io
from contextlib import nullcontext
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

import supp_portal as portal
import tz_bot as tz

ORIGIN = "https://admin.example.test"
SHEET = [["备注"], ["渠道编码", "来源编号"], ["FINAL&01", "0000A00"], ["WRONG", "unused"]]
ROW = ["用户名:alice\n手机号:-\n昵称:Example", "注册IP：192.0.2.1\n注册地址:中国 河南",
       "渠道编码:0000A00\n渠道来源:unused"]


class PortalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)

    def test_only_channel_code_and_exact_name(self):
        row = portal.parse_row(ROW)
        self.assertNotIn("渠道来源", row)
        mapping = portal.sheet_mapping(SHEET)
        result = portal.format_results(["ali", "alice"], [row], mapping)
        for value in ["FINAL&amp;01", "0000A00", "192.0.2.1", "后台未查到该账号", "匹配 1 个"]:
            self.assertIn(value, result)
        self.assertNotIn("WRONG", result)
        self.assertNotIn("unused", result)
        with self.assertRaises(portal.PortalError):
            portal.parse_row(ROW[:2] + ["渠道来源:unused"])

    def test_never_guess(self):
        row = portal.parse_row(ROW)
        mapping = portal.sheet_mapping(SHEET + [["OTHER", "0000A00"], ["FINAL&01", "0000A00"]])
        self.assertIn("对应多个渠道", portal.format_results(["alice"], [row], mapping))
        self.assertIn("不唯一", portal.format_results(["alice"], [row, row], {}))
        self.assertIn("来源未映射", portal.format_results(["alice"], [row], {}))
        row["渠道编码"] = ""
        self.assertIn("编码为空", portal.format_results(["alice"], [row], mapping))
        with self.assertRaises(portal.core.ChannelMapSchemaError):
            portal.sheet_mapping([["渠道来源", "来源编号"]])

    def test_fresh_sheet(self):
        with patch.object(portal.core, "load_saved_google_oauth_token", return_value=True), \
                patch.object(portal.core, "load_sheet_with_google_oauth", side_effect=[
                    SHEET, SHEET[:2] + [["UPDATED", "0000A00"]]]) as read:
            settings = {"sheet_url": "example", "sheet_csv_path": "unused"}
            self.assertEqual(portal.channel_map(settings)[0]["0000A00"], "FINAL&01")
            self.assertEqual(portal.channel_map(settings)[0]["0000A00"], "UPDATED")
            self.assertEqual(read.call_count, 2)

    def test_no_legacy_credentials_and_no_group_gate(self):
        src = self.path / "source"
        src.mkdir()
        (src / ".backend_login.enc").write_bytes(b"unused")
        (src / ".google_oauth_token.enc").write_bytes(b"fernet:fixture")
        config = src / "example.json"
        config.write_text(json.dumps({"backend_token": "unused", "sheet_url": "example"}))
        with patch.dict(os.environ, {"TZ_QUERY_PORTAL": ORIGIN + "/#/user/user"}, clear=True), \
                patch.object(tz.core, "read_saved_backend_token") as legacy:
            settings = tz.load_settings(config, src, self.path, "120:test")
            legacy.assert_not_called()
        self.assertEqual(settings, {"sheet_url": "example", "portal": ORIGIN})
        self.assertFalse((self.path / ".backend_login.enc").exists())
        self.assertTrue((self.path / ".google_oauth_token.enc").exists())
        api = Mock(bot_id=120)
        worker = tz.Worker(api, 0, settings, self.path)
        msg = {"message_id": 3, "chat": {"type": "supergroup", "id": -1000000000033},
               "from": {"id": 7}, "text": "alice"}
        with patch.object(portal, "query", return_value="ok") as query:
            worker.handle(msg)
            query.assert_called_once_with("alice", settings, False)
            api.reply.assert_called_once_with(msg, "ok")
            worker.handle(dict(msg, text="查IP 192.0.2.1"))
            query.assert_called_with("查IP 192.0.2.1", settings, True)

    def test_session_is_bound_to_origin(self):
        for value in ("http://admin.example.test", ORIGIN + "/other", "https://x@y.test"):
            with self.assertRaises(portal.PortalError):
                portal.origin_for(value)
        state = self.path / "test.enc"
        with patch.dict(os.environ, {"CHANNEL_QUERY_MASTER_KEY": Fernet.generate_key().decode()}):
            with self.assertRaises(portal.PortalError):
                portal.read_session(ORIGIN, state)
            portal.core.secure_write_text(state, json.dumps({"origin": ORIGIN, "session": {}}))
            self.assertNotIn(ORIGIN, state.read_text())
            self.assertEqual(portal.read_session(ORIGIN, state), {})
            with self.assertRaises(portal.PortalError):
                portal.read_session("https://other.example.test", state)

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "Runs in the TZ image")
    def test_browser_search_offline(self):
        fixture = """<!doctype html><meta charset="utf-8">
          <textarea placeholder="单个模糊搜索，多个可换行粘贴"></textarea>
          <button onclick="document.querySelector('input').hidden=false">展开筛选</button>
          <input placeholder="注册IP" hidden>
          <button onclick="lookup()">搜索</button>
          <div class="member-account-table"><table><tbody></tbody></table>
          <div class="el-table__empty-text">没有符合条件的账号</div></div>
          <button aria-disabled="true" aria-label="下一页">Next</button>
          <script>
          async function lookup() {
            const key = document.querySelector('input').value || document.querySelector('textarea').value;
            const rows = await (await fetch('/fixture?q='+encodeURIComponent(key))).json();
            document.querySelector('.el-table__empty-text').hidden = rows.length > 0;
            const tbody = document.querySelector('tbody');
            tbody.replaceChildren();
            for(const row of rows) {
              const tr = tbody.insertRow();
              tr.className = 'el-table__row';
              for(const cell of row) { tr.insertCell().innerText = cell; }
            }
          }
          </script>"""

        def respond(route):
            url = route.request.url
            if "/fixture?" in url:
                route.fulfill(json=[ROW] if url.endswith(("=alice", "=192.0.2.1")) else [])
            elif url.startswith(ORIGIN + "/"):
                route.fulfill(content_type="text/html; charset=utf-8", body=fixture)
            else:
                route.abort()

        with portal.browser() as instance:
            context = instance.new_context()
            context.route("**/*", respond)
            wrapped = Mock()
            wrapped.new_context.return_value = context
            page = portal.open_page(wrapped, ORIGIN)
            rows = portal.search(page, ORIGIN, "alice")
            self.assertEqual(rows, [portal.parse_row(ROW)])
            self.assertEqual(portal.search(page, ORIGIN, "missing"), [])
            self.assertEqual(portal.search(page, ORIGIN, "192.0.2.1", True), rows)

    @unittest.skipUnless(importlib.util.find_spec("playwright"), "Runs in the TZ image")
    def test_reopen_after_interactive_login(self):
        html = """<!doctype html><meta charset="utf-8">
          <div id="form">
            <input placeholder="用户名"><input type="password">
            <input placeholder="Google 验证码（所属分组开启时填写）">
            <button onclick="signin()">登录</button>
          </div>
          <script>
          function signin() {
            const fields = document.querySelectorAll("input");
            if (Array.from(fields, e => e.value).join(",") === "demo,example,123456") {
                localStorage.setItem("fixture", "ok");
                render();
            }
          }
          function render() {
            if (localStorage.getItem("fixture") === "ok") {
              document.getElementById("form").innerHTML =
                '<textarea placeholder="单个模糊搜索，多个可换行粘贴"></textarea>' +
                '<div class="member-account-table"><div class="el-table__empty-text">' +
                '没有符合条件的账号</div></div>';
            }
          }
          render();
          </script>"""
        state = self.path / "session.enc"
        key = Fernet.generate_key().decode()
        with portal.browser() as instance:
            def context_for_test(**kwargs):
                context = instance.new_context(**kwargs)
                context.route("**/*", lambda route: route.fulfill(
                    content_type="text/html; charset=utf-8", body=html))
                return context

            wrapped = Mock()
            wrapped.new_context.side_effect = context_for_test
            with patch.object(portal, "browser", return_value=nullcontext(wrapped)), \
                    patch.dict(os.environ, {"CHANNEL_QUERY_MASTER_KEY": key}), \
                    patch("sys.stdin.isatty", return_value=True), \
                    patch("builtins.input", return_value="demo"), \
                    patch("getpass.getpass", side_effect=["example", "123456"]), \
                    patch("sys.stdout", new_callable=io.StringIO):
                portal.login(ORIGIN, state)
                self.assertEqual(wrapped.new_context.call_count, 2)
                restored = portal.read_session(ORIGIN, state)
                self.assertEqual(restored["origins"][0]["localStorage"][0]["value"], "ok")
                self.assertNotIn("123456", json.dumps(restored))
