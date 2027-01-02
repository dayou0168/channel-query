"""TZ-only channel query worker. The Telegram process and its files stay separate."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import channel_query_app as core
import telegram_bot as queries
import supp_portal


class TZError(RuntimeError):
    """Safe to print. Never include URLs, upstream response bodies or query data."""


class Retry(TZError):
    pass


class Forbidden(TZError):
    """An HTTP 403 on a read-only API request. Never replay a send."""


def forbidden_hint(headers):
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    ray = headers.get("cf-ray", "")
    detail = "请检查反代或访问规则"
    if headers.get("cf-mitigated", "").lower() == "challenge":
        detail = "Cloudflare 验证页"
    elif "text/html" in headers.get("content-type", "").lower():
        detail = "收到 HTML 拒绝页面，请检查反代或访问规则"
    elif "application/json" in headers.get("content-type", "").lower():
        detail = "收到 JSON 拒绝响应，请检查 API 权限或访问规则"
    if re.fullmatch(r"[a-fA-F0-9]{12,32}(?:-[a-zA-Z]{3})?", ray):
        detail += f"，CF-Ray={ray}"
    return detail


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TZ:
    def __init__(self, origin, token):
        origin = origin.strip().rstrip("/")
        url = urllib.parse.urlsplit(origin)
        host = (url.hostname or "").lower().rstrip(".")
        if (not host or url.scheme != "https" or url.username is not None or url.path
                or "?" in origin or "#" in origin or host == "telegram.org"
                or host.endswith(".telegram.org") or "\\" in origin):
            raise TZError("TZ_BOT_API_BASE 应为 TZ 的 HTTPS 根地址，不含 /bot。")
        if not re.fullmatch(r"[1-9][0-9]*:[a-zA-Z0-9_-]+", token):
            raise TZError("请填写 TZ_BOT_TOKEN。")
        self.bot_id = int(token.split(":")[0])
        self.prefix = f"{origin}/bot{token}/"
        self.http = urllib.request.build_opener(NoRedirect)
        self.username = ""

    def call(self, method, **params):
        url = self.prefix + method
        headers = {"Accept": "application/json", "User-Agent": "TZ-Channel-Query/1.0",
                   "Cache-Control": "no-store, no-cache"}
        read_only = method in {"getMe", "getWebhookInfo", "getUpdates"}
        data = None
        if read_only:
            if params:
                url += "?" + urllib.parse.urlencode({
                    key: json.dumps(value, separators=(",", ":")) for key, value in params.items()
                })
        else:
            headers["Content-Type"] = "application/json"
            data = json.dumps(params).encode()
        request = urllib.request.Request(url, data=data, headers=headers)
        try:
            with self.http.open(request, timeout=50) as response:
                body = json.load(response)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 403:
                error = Forbidden if read_only else TZError
                raise error(f"TZ {method} HTTP 403，{forbidden_hint(exc.headers)}") from None
            error = Retry if exc.code == 429 or exc.code >= 500 else TZError
            hint = {401: "，请检查 TZ Token", 409: "，请检查重复轮询或 Webhook"}.get(exc.code, "")
            raise error(f"TZ {method} HTTP {exc.code}{hint}") from None
        except (OSError, ValueError, urllib.error.URLError):
            raise Retry(f"TZ {method} 连接或响应异常") from None
        if not isinstance(body, dict) or body.get("ok") is not True or "result" not in body:
            raise TZError(f"TZ {method} 请求失败")
        return body["result"]

    def check(self, owner):
        me = self.call("getMe")
        if not me.get("is_bot") or me.get("id") != self.bot_id or self.bot_id == owner:
            raise TZError("请检查 TZ 机器人与宿主数字 ID。")
        if self.call("getWebhookInfo").get("url") != "":
            raise TZError("该机器人已有 Webhook，已停止，未修改原设置。")
        self.username = me.get("username") or ""

    def reply(self, msg, text):
        for chunk in queries.split_message(text):
            params = dict(chat_id=msg["chat"]["id"], text=chunk, parse_mode="HTML",
                          disable_web_page_preview=True, reply_to_message_id=msg["message_id"])
            self.call("sendMessage", **params)


def load_settings(path: Path, source: Path, state: Path, token: str):
    if not path.is_file():
        raise TZError("找不到渠道查询配置，请核对 /config 的挂载目录。")
    config = queries.load_config(str(path))
    if token == config.get("telegram_bot_token"):
        raise TZError("TZ 机器人必须使用独立 Token。")
    portal = os.getenv("TZ_QUERY_PORTAL", "").strip()
    settings = {key: config[key] for key in (
        "backend_base", "backend_token", "sheet_url", "sheet_csv_path",
        "sheet_csv_encoding", "service_account_file", "ip_query_limit",
    ) if key in config}
    names = (".backend_token.enc", ".backend_login.enc", ".google_oauth_token.enc")
    if portal:
        settings = {k: config[k] for k in ("sheet_url", "service_account_file") if k in config}
        settings["portal"] = supp_portal.origin_for(portal)
        names = (".google_oauth_token.enc",)
    if source.resolve() == state.resolve():
        raise TZError("TZ 工作目录必须与旧版数据目录分开。")
    # Copy only encrypted state, never the old bot's chats or login draft.
    # A newer login saved via the existing web app is imported on restart.
    for name in names:
        src, dst = source / name, state / name
        if src.is_symlink() or not src.is_file():
            continue
        if dst.exists() and dst.stat().st_mtime_ns >= src.stat().st_mtime_ns:
            continue
        data = src.read_bytes()
        if not data.startswith(b"fernet:"):
            raise TZError("仅支持原 Linux 版的加密配置。")
        tmp = dst.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(dst)
    if not portal and not settings.get("backend_token") and not core.read_saved_backend_token():
        raise TZError("后台登录不可用，请核对原主密钥、数据目录及后台登录状态。")
    return settings


class Worker:
    def __init__(self, api, owner, config, state_dir):
        self.api = api
        self.owner = owner
        self.config = config
        self.path = state_dir / f"tz-{api.bot_id}.json"
        state = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        self.offset = state.get("offset", 0)

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"offset": self.offset}), encoding="utf-8")
        tmp.replace(self.path)

    def handle(self, msg):
        chat, sender = msg.get("chat") or {}, msg.get("from") or {}
        cid, uid = chat.get("id"), sender.get("id")
        text = (msg.get("text") or "").strip()
        if (not text or not isinstance(uid, int) or uid <= 0 or sender.get("is_bot")
                or uid == self.api.bot_id or msg.get("ephemeral_id")
                or msg.get("ephemeral_message_id") or msg.get("sender_chat")
                or not isinstance(cid, int) or not msg.get("message_id")):
            return
        private = chat.get("type") == "private" and cid == uid
        group = chat.get("type") == "supergroup" and cid < -1000000000000
        if not (private or group):
            return
        if text.startswith("/"):
            parts = text.split(maxsplit=1)
            command, _, target = parts[0].partition("@")
            if target and target.lower() != self.api.username.lower():
                return
            text = " ".join([command.lower(), *parts[1:]])
        if text in ("/id", "我的ID"):
            self.api.reply(msg, f"TZ 用户 ID：<code>{uid}</code>\n会话 ID：<code>{cid}</code>")
            return
        if private and uid != self.owner:
            if text in ("/start", "/help"):
                self.api.reply(msg, "请在 TZ 超级群中使用渠道查询。")
            return
        if text in ("/start", "/help"):
            label = "登录IP" if self.config.get("portal") else "IP"
            extra = ("\n直接发渠道编码或来源编号查累计注册，优先识别表格最终编码。"
                     "\n重名时用 查询 账号 或 来源 编号。" if self.config.get("portal") else "")
            self.api.reply(msg, "发送账号，多个用空格、逗号或换行分隔。\n"
                                f"同{label}查询可发 <code>查IP 192.0.2.1</code>。" + extra)
            return
        if queries.is_ip_command(text) or queries.parse_ip_query(text):
            query = queries.query_ip_text
        else:
            # Ignore ledger commands, other bots and ordinary conversation.
            if self.config.get("portal") and text.startswith(("查询 ", "/query ", "渠道 ", "来源 ")):
                pass
            elif text.startswith(("查询 ", "/query ")):
                text = text.split(maxsplit=1)[1]
            elif not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.,，;；@\-\s]*", text):
                if not self.config.get("portal") or not re.fullmatch(r"[\w.-]*[0-9][\w.-]*", text):
                    return
            query = queries.query_text
        try:
            if self.config.get("portal"):
                result = supp_portal.query(text, self.config, query is queries.query_ip_text)
            else:
                result = query(text, self.config)
        except supp_portal.PortalError as exc:
            result = str(exc)
        except Exception as exc:
            print(f"渠道查询失败 ({type(exc).__name__})，请检查后台登录和渠道表。", file=sys.stderr)
            result = "查询失败，请联系宿主检查后台登录和渠道表。"
        if result:
            self.api.reply(msg, result)

    def poll(self):
        updates = self.api.call("getUpdates", offset=self.offset, timeout=30, allowed_updates=["message"])
        if not isinstance(updates, list):
            raise TZError("TZ 更新格式错误")
        for update in updates:
            index = update["update_id"]
            if type(index) is not int or index < self.offset:
                continue
            try:
                self.handle(update.get("message") or {})
            except Retry:
                raise
            except TZError as exc:
                # A permanently rejected reply must not block later commands.
                print(exc, file=sys.stderr)
            self.offset = index + 1
            self.save()


def check_identity(api, owner, once):
    while True:
        try:
            api.check(owner)
            return
        except Forbidden as exc:
            if once:
                raise
            print(f"{exc}，60 秒后重试。", file=sys.stderr)
            time.sleep(60)


def main():
    parser = argparse.ArgumentParser(description="TZ 渠道查询")
    parser.add_argument("--check", action="store_true", help="校验配置和机器人身份，不消费消息")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--login", action="store_true", help="仅保存会话，关闭过期自动重登")
    mode.add_argument("--auto-login", action="store_true", help="交互登录并加密保存账号密码，开启自动重登")
    args = parser.parse_args()
    os.umask(0o077)
    if args.login or args.auto_login:
        origin = supp_portal.origin_for(os.getenv("TZ_QUERY_PORTAL", ""))
        try:
            supp_portal.login(origin, core.DATA_DIR / ".tz_portal.enc", remember=args.auto_login)
        except supp_portal.PortalError:
            raise
        except Exception as exc:
            raise TZError(f"后台登录或会话验证失败 ({type(exc).__name__})，请检查地址、账号、验证码和权限。") from None
        return
    token = os.getenv("TZ_BOT_TOKEN", "").strip()
    api = TZ(os.getenv("TZ_BOT_API_BASE", ""), token)
    owner = os.getenv("TZ_OWNER_ID", "").strip()
    if owner and not re.fullmatch(r"[1-9][0-9]*", owner):
        raise TZError("TZ_OWNER_ID 请填你的 TZ 数字 ID。")
    owner = int(owner or 0)
    settings = load_settings(Path("/config/telegram_config.json"), Path("/data"), core.DATA_DIR, token)
    check_identity(api, owner, args.check)
    print(f"TZ 渠道查询已连接 @{api.username}，ID {api.bot_id}", flush=True)
    if settings.get("portal") and not (core.DATA_DIR / ".tz_portal.enc").is_file():
        print("请在容器中运行 python tz_bot.py --auto-login 开启自动续期，或用 --login 仅保存会话。", flush=True)
    if args.check:
        return
    worker = Worker(api, owner, settings, core.DATA_DIR)
    backoff = queries.RetryBackoff()
    next_check = 0
    while True:
        if settings.get("portal") and time.monotonic() >= next_check:
            supp_portal.maintain(settings["portal"])
            next_check = time.monotonic() + 600
        try:
            worker.poll()
            backoff.reset()
        except Forbidden as exc:
            print(f"{exc}，60 秒后重试。", file=sys.stderr)
            time.sleep(60)
        except Retry as exc:
            delay = backoff.next_delay()
            print(f"{exc}，{delay} 秒后重试。", file=sys.stderr)
            time.sleep(delay)


if __name__ == "__main__":
    try:
        main()
    except (TZError, supp_portal.PortalError) as exc:
        sys.exit(str(exc))
    except Exception as exc:
        sys.exit(f"TZ 启动或轮询异常 ({type(exc).__name__})，请检查配置和挂载目录。")
