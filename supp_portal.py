"""Read the new member list through its normal search form. No legacy backend login."""
from __future__ import annotations

import getpass
import json
import re
import sys
from contextlib import contextmanager
from urllib.parse import urlsplit

import channel_query_app as core
import telegram_bot as bot


class PortalError(RuntimeError):
    """Only constant, non-sensitive messages are shown to chat members."""


LOGIN_REQUIRED = "新后台尚未登录或登录已过期，请联系管理员在服务器重新登录。"
SEARCH = "单个模糊搜索，多个可换行粘贴"
TABLE = ".member-account-table"
EMPTY = "没有符合条件的账号"


def origin_for(raw):
    url = urlsplit(raw.strip())
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.path not in ("", "/") or url.query or url.fragment not in ("", "/user/user")
            or "\\" in raw or any(c.isspace() for c in raw.strip())):
        raise PortalError("请填写新后台 HTTPS 根地址或用户列表网址。")
    return "https://" + url.netloc


def parse_row(cells):
    # Keep only fields needed for lookup. Ignore device data, nickname, etc.
    fields = {}
    for cell in cells:
        for line in cell.splitlines():
            match = re.fullmatch(r"\s*(用户名|注册时间|注册IP|注册地址|渠道编码)\s*[:：]\s*(.*?)\s*", line)
            if match:
                key, value = match.groups()
                if key in fields:
                    raise PortalError("后台列格式异常，已停止匹配。")
                fields[key] = "" if value in ("-", "--") else value
    if not fields.get("用户名") or "渠道编码" not in fields or "注册IP" not in fields:
        raise PortalError("后台用户列表字段发生变化，请检查页面权限或版本。")
    return fields


def format_results(accounts, rows, mapping, sheet_status=""):
    by_name = {}
    for row in rows:
        by_name.setdefault(row["用户名"], []).append(row)
    lines, found = ["查询结果："], 0
    for name in accounts:
        matches = by_name.get(name, [])
        row = matches[0] if len(matches) == 1 else {}
        source = core.normalize_source(row.get("渠道编码"))
        channel = mapping.get(source) if source else None
        if not matches:
            status = "后台未查到该账号"
        elif len(matches) > 1:
            status = "同名记录不唯一，未匹配"
        elif not source:
            status = "后台渠道编码为空"
        elif sheet_status:
            status = sheet_status
        elif source in mapping and channel is None:
            status = "来源编号对应多个渠道，未匹配"
        elif not channel:
            status = "来源未映射"
        else:
            found += 1
            status = "已匹配"
        lines.extend([
            f"账号：{bot.html_code(name)}",
            f"注册IP：{bot.html_code(row.get('注册IP'))}",
            f"注册省份：{bot.html_text(bot.display_province(row.get('注册地址')))}",
            f"来源编号：{bot.html_code(source)}",
            f"渠道编码：{bot.html_code(channel if status == '已匹配' else '')}",
            f"状态：{status}", "",
        ])
    lines.append(f"合计 {len(accounts)} 个，匹配 {found} 个，未匹配 {len(accounts)-found} 个。")
    return "\n".join(lines)


def sheet_mapping(rows):
    for index, row in enumerate(rows[:30]):
        header = [str(cell).strip() for cell in row]
        if "来源编号" in header:
            col = header.index("来源编号")
            if col == 0 or header[col - 1] != "渠道编码" or header.count("来源编号") != 1:
                break
            mapping = {}
            for item in rows[index + 1:]:
                if len(item) <= col:
                    continue
                key = core.normalize_source(item[col])
                channel = str(item[col - 1]).strip()
                if key and channel and channel != "-":
                    if key in mapping and mapping[key] != channel:
                        mapping[key] = None
                    else:
                        mapping[key] = channel
            return mapping
    raise core.ChannelMapSchemaError("渠道表列不匹配")


def channel_map(settings):
    try:
        url = settings.get("sheet_url") or core.DEFAULT_SHEET_URL
        account = settings.get("service_account_file")
        if not url:
            return {}, "请配置 Google 表格地址"
        if account:
            rows = core.load_sheet_with_service_account(url, account)
        elif core.load_saved_google_oauth_token():
            rows = core.load_sheet_with_google_oauth(url)
        else:
            csv_url = core.google_sheet_to_csv_url(url)
            if not csv_url:
                return {}, "请检查 Google 表格地址"
            rows = core.read_delimited_rows(core.fetch_url_text(csv_url).lstrip("\ufeff"))
        return sheet_mapping(rows), ""
    except core.ChannelMapSchemaError:
        return {}, "渠道表缺少来源编号或渠道编码"
    except Exception as exc:
        print(f"渠道表读取失败 ({type(exc).__name__})", file=sys.stderr)
        return {}, "渠道表读取失败"


@contextmanager
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        instance = pw.chromium.launch(headless=True)
        try:
            yield instance
        finally:
            instance.close()


def open_page(instance, origin, session=None):
    context = instance.new_context(locale="zh-CN", storage_state=session,
                                   viewport={"width": 1800, "height": 1050})
    page = context.new_page()
    page.set_default_timeout(20000)
    page.goto(origin + "/#/user/user", wait_until="domcontentloaded", timeout=45000)
    page.locator('textarea[placeholder="' + SEARCH + '"], input[type=password]').first.wait_for(state="visible")
    if origin_for_page(page) != origin:
        raise PortalError("后台域名发生跳转，已停止。")
    return page


def origin_for_page(page):
    url = urlsplit(page.url)
    return f"{url.scheme}://{url.netloc}"


def ready(page, origin):
    if origin_for_page(page) != origin or page.locator("input[type=password]").first.is_visible():
        raise PortalError(LOGIN_REQUIRED)
    page.get_by_placeholder(SEARCH, exact=True).wait_for(state="visible")
    table = page.locator(TABLE)
    table.locator("tbody tr.el-table__row:visible, .el-table__empty-text:visible").first.wait_for(state="visible")
    table.locator(".el-loading-mask:visible").first.wait_for(state="hidden")
    if page.locator(".el-message--error:visible").count():
        raise PortalError("后台返回错误，请核对登录和查询权限。")
    return table


def login(origin, state_file):
    if not sys.stdin.isatty():
        raise PortalError("请使用 docker exec -it 进行交互登录。")
    if not core.get_fernet_cipher():
        raise PortalError("请设置 CHANNEL_QUERY_MASTER_KEY。")
    with browser() as instance:
        page = open_page(instance, origin)
        if not page.locator("input[type=password]").first.is_visible():
            raise PortalError("未出现登录表单。")
        print("仅登录此后台：" + origin, flush=True)
        username = input("后台用户名：").strip()
        password = getpass.getpass("后台密码：")
        if not username or not password or origin_for_page(page) != origin:
            raise PortalError("请核对后台地址和登录信息。")
        page.get_by_placeholder("用户名", exact=True).fill(username)
        page.locator("input[type=password]").first.fill(password)
        code_field = page.get_by_placeholder("Google 验证码", exact=False)
        if code_field.is_visible():
            code = getpass.getpass("本次 Google 验证码（未启用直接回车）：").strip()
            if code:
                code_field.fill(code)
        if origin_for_page(page) != origin:
            raise PortalError("登录页域名发生变化。")
        page.get_by_role("button", name="登录", exact=True).click()
        page.locator("input[type=password]").first.wait_for(state="hidden")
        page.wait_for_load_state("networkidle")
        page.goto(origin + "/#/user/user", wait_until="domcontentloaded")
        ready(page, origin)
        session = page.context.storage_state(indexed_db=True)
        # Verify the authenticated session is reusable before replacing any previous session.
        ready(open_page(instance, origin, session), origin)
        tmp = state_file.with_suffix(".tmp")
        core.secure_write_text(tmp, json.dumps({"origin": origin, "session": session}))
        tmp.replace(state_file)
    print("登录成功，已验证用户列表，机器人会自动使用新会话。")


def read_session(origin, state_file):
    if not state_file.is_file():
        raise PortalError(LOGIN_REQUIRED)
    data = json.loads(core.secure_read_text(state_file))
    if data.get("origin") != origin:
        raise PortalError(LOGIN_REQUIRED)
    return data["session"]


def search_action(page, origin, action):
    # Wait for the search to finish before looking at the table. Never use a stale result.
    with page.expect_request_finished(predicate=lambda r: r.resource_type in ("fetch", "xhr")
                                      and r.method != "OPTIONS") as completed:
        action.click()
    response = completed.value.response()
    if response is None or not response.ok:
        raise PortalError("后台查询未成功，请检查登录状态和权限。")
    page.wait_for_load_state("networkidle")
    return ready(page, origin)


def search(page, origin, value, ip=False):
    table = ready(page, origin)
    page.wait_for_load_state("networkidle")
    if ip:
        field = page.get_by_placeholder("注册IP", exact=True)
        if not field.is_visible():
            page.get_by_role("button", name="展开筛选").click()
    else:
        field = page.get_by_placeholder(SEARCH, exact=True)
    field.fill(value)
    table = search_action(page, origin, page.get_by_role("button", name="搜索", exact=True))
    results, previous = [], set()
    for _ in range(50):
        rows = table.locator("tbody tr.el-table__row")
        if not rows.count():
            if not results and table.get_by_text(EMPTY, exact=True).is_visible():
                return []
            raise PortalError("后台查询结果尚未就绪。")
        batch = [parse_row(row.locator("td").all_inner_texts()) for row in rows.all()]
        signature = tuple(row["用户名"] for row in batch)
        if signature in previous:
            raise PortalError("后台翻页异常，请缩小查询范围。")
        previous.add(signature)
        results.extend(batch)
        more = page.get_by_role("button", name="下一页", exact=True)
        if not more.is_visible() or more.is_disabled():
            return results
        table = search_action(page, origin, more)
    raise PortalError("匹配条数过多，请缩小查询范围。")


def query(text, settings, is_ip):
    origin = settings["portal"]
    keys = bot.parse_ip_query(text) if is_ip else core.parse_accounts(text)
    if not keys:
        return "请检查账号或 IPv4 地址格式。"
    session = read_session(origin, core.DATA_DIR / ".tz_portal.enc")
    lines, rows = [], []
    with browser() as instance:
        batches = keys if is_ip else ["\n".join(keys[i:i+50]) for i in range(0, len(keys), 50)]
        for value in batches:
            page = open_page(instance, origin, session)
            batch = search(page, origin, value, is_ip)
            page.context.close()
            if not is_ip:
                requested = set(value.splitlines())
                rows.extend(row for row in batch if row["用户名"] in requested)
                continue
            lines.append("相同注册IP：" + bot.html_code(value))
            exact = [row for row in batch if row["注册IP"] == value]
            for row in exact:
                lines.append("账号：" + bot.html_code(row["用户名"]))
                lines.append("注册时间：" + bot.html_text(row.get("注册时间")))
            lines.extend([f"合计 {len(exact)} 个。", ""])
    if is_ip:
        return "\n".join(lines).strip()
    if not any(row.get("渠道编码") for row in rows):
        return format_results(keys, rows, {})
    return format_results(keys, rows, *channel_map(settings))
