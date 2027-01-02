"""Read the new member list through its normal search form. No legacy backend login."""
from __future__ import annotations

import getpass
import json
import re
import sys
import time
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
            or url.path not in ("", "/") or url.query or url.fragment not in ("", "/login", "/user/user")
            or "\\" in raw or any(c.isspace() for c in raw.strip())):
        raise PortalError("请填写新后台 HTTPS 登录网址、根地址或用户列表网址。")
    return "https://" + url.netloc


def parse_row(cells, *, login_ip=False):
    # Keep only fields needed for lookup. Ignore device data, nickname, etc.
    fields = {}
    for cell in cells:
        for line in cell.splitlines():
            match = re.fullmatch(r"\s*(用户名|注册时间|注册IP|注册地址|渠道编码)\s*[:：]\s*(.*?)\s*", line)
            if match:
                key, value = match.groups()
                if login_ip and key not in ("用户名", "注册时间"):
                    continue
                if key in fields:
                    raise PortalError("后台列格式异常，已停止匹配。")
                fields[key] = "" if value in ("-", "--") else value
    if not fields.get("用户名") or (not login_ip and not {"渠道编码", "注册IP"} <= fields.keys()):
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
        channel = mapping.get(source.casefold()) if source else None
        if not matches:
            status = "后台未查到该账号"
        elif len(matches) > 1:
            status = "同名记录不唯一，未匹配"
        elif not source:
            status = "后台渠道编码为空"
        elif sheet_status:
            status = sheet_status
        elif source.casefold() in mapping and channel is None:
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
                key = core.normalize_source(item[col]).casefold()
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


def open_page(instance, origin, session=None, *, login_page=False):
    context = instance.new_context(locale="zh-CN", storage_state=session,
                                   viewport={"width": 1800, "height": 1050})
    page = context.new_page()
    page.set_default_timeout(20000)
    route = "/#/login" if login_page else "/#/user/user"
    page.goto(origin + route, wait_until="domcontentloaded", timeout=45000)
    page.locator('textarea[placeholder="' + SEARCH + '"], input[type=password]').first.wait_for(state="visible")
    if origin_for_page(page) != origin:
        raise PortalError("后台域名发生跳转，已停止。")
    return page


def url_origin(address):
    url = urlsplit(address)
    return f"{url.scheme}://{url.netloc}"


def origin_for_page(page):
    return url_origin(page.url)


def ready(page, origin):
    require_session(page, origin)
    page.get_by_placeholder(SEARCH, exact=True).wait_for(state="visible")
    table = page.locator(TABLE)
    page.locator(f"{TABLE} tbody tr.el-table__row:visible, {TABLE} .el-table__empty-text:visible, "
                 "input[type=password]:visible").first.wait_for(state="visible")
    table.locator(".el-loading-mask:visible").first.wait_for(state="hidden")
    require_session(page, origin)
    if page.locator(".el-message--error:visible").count():
        raise PortalError("后台返回错误，请核对登录和查询权限。")
    return table


class SessionExpired(PortalError):
    def __init__(self):
        super().__init__(LOGIN_REQUIRED)


def require_session(page, origin):
    if origin_for_page(page) != origin:
        raise PortalError("后台域名发生跳转，已停止。")
    if (urlsplit(page.url).fragment.split("?")[0] == "/login"
            or page.locator("input[type=password]").first.is_visible()):
        raise SessionExpired()


@contextmanager
def state_lock(state_file):
    # The container worker and a separate docker exec login share the same volume.
    with state_file.with_suffix(".lock").open("a+b") as lock:
        if sys.platform == "linux":
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def save_record(state_file, record):
    tmp = state_file.with_suffix(".tmp.enc")
    try:
        core.secure_write_text(tmp, json.dumps(record))
        tmp.replace(state_file)
    finally:
        tmp.unlink(missing_ok=True)


def load_record(origin, state_file):
    if not state_file.is_file():
        raise PortalError(LOGIN_REQUIRED)
    data = json.loads(core.secure_read_text(state_file))
    if data.get("origin") != origin or not isinstance(data.get("session"), dict):
        raise PortalError(LOGIN_REQUIRED)
    return data


def read_session(origin, state_file):
    return load_record(origin, state_file)["session"]


def capture_session(page, origin, session):
    """Persist browser-managed renewal only after successful portal operations."""
    if not isinstance(session, dict):
        return
    state_file = core.DATA_DIR / ".tz_portal.enc"
    if not state_file.is_file():
        return
    require_session(page, origin)
    updated = page.context.storage_state(indexed_db=True)
    if updated == session or not (updated.get("cookies") or updated.get("origins")):
        return
    with state_lock(state_file):
        data = load_record(origin, state_file)
        if data["session"] != session:
            # A newer manual login takes precedence. Use it for the next batch.
            updated = data["session"]
        else:
            data["session"] = updated
            save_record(state_file, data)
        session.clear()
        session.update(updated)


def sign_in(origin, username, password, *, interactive=False):
    with browser() as instance:
        page = open_page(instance, origin, login_page=True)
        if not page.locator("input[type=password]").first.is_visible():
            raise PortalError("未出现登录表单。")
        if origin_for_page(page) != origin or urlsplit(page.url).fragment.split("?")[0] != "/login":
            raise PortalError("登录页地址发生变化。")
        page.get_by_placeholder("用户名", exact=True).fill(username)
        page.locator("input[type=password]").first.fill(password)
        code_field = page.get_by_placeholder("Google 验证码", exact=False)
        if interactive and code_field.is_visible():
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
        verified = open_page(instance, origin, session)
        ready(verified, origin)
        verified.wait_for_load_state("networkidle")
        require_session(verified, origin)
        # Opening the verification page can itself rotate cookies or tokens.
        return verified.context.storage_state(indexed_db=True)


def login(origin, state_file, *, remember=False):
    if not sys.stdin.isatty():
        raise PortalError("请使用 docker exec -it 进行交互登录。")
    if not core.get_fernet_cipher():
        raise PortalError("请设置 CHANNEL_QUERY_MASTER_KEY。")
    print("仅登录此后台：" + origin + "/#/login", flush=True)
    if remember:
        print("启用自动续期。账号和密码将加密保存在本机数据卷，仅用于此后台。", flush=True)
    username = input("后台用户名：").strip()
    password = getpass.getpass("后台密码：")
    if not username or not password:
        raise PortalError("请核对后台地址和登录信息。")
    with state_lock(state_file):
        session = sign_in(origin, username, password, interactive=not remember)
        data = {"origin": origin, "session": session}
        if remember:
            data["renewal"] = {"username": username, "password": password}
        save_record(state_file, data)
    print("登录成功，已启用自动续期和过期重登。" if remember else
          "登录成功，已验证用户列表，未保存密码，过期自动重登已关闭。", flush=True)


def renew_expired(origin, previous):
    state_file = core.DATA_DIR / ".tz_portal.enc"
    with state_lock(state_file):
        data = load_record(origin, state_file)
        if data["session"] != previous:
            return  # A manual login or another renewal has already replaced this session.
        credentials = data.get("renewal")
        if not credentials or data.get("paused"):
            raise PortalError(LOGIN_REQUIRED)
        now = time.time()
        if now < data.get("retry_after", 0):
            raise PortalError("后台登录暂时不可用，请稍后重试。")
        # Limit attempts across container restarts and bursts of group messages.
        data["retry_after"] = now + 900
        save_record(state_file, data)
        try:
            fresh = sign_in(origin, credentials["username"], credentials["password"])
        except Exception as exc:
            data["failures"] = data.get("failures", 0) + 1
            data["paused"] = data["failures"] >= 3
            save_record(state_file, data)
            status = "已暂停，请重新设置自动续期" if data["paused"] else "15 分钟内不再尝试"
            print(f"后台自动登录失败 ({type(exc).__name__})，{status}。", file=sys.stderr)
            raise PortalError("后台自动登录失败，请联系管理员检查登录状态。") from None
        data["session"] = fresh
        data.pop("failures", None)
        data["retry_after"] = time.time() + 60
        save_record(state_file, data)
    print("后台会话已自动重新登录并验证。", flush=True)


def with_renewal(origin, operation):
    state_file = core.DATA_DIR / ".tz_portal.enc"
    session = read_session(origin, state_file)
    try:
        return operation(session)
    except SessionExpired:
        renew_expired(origin, session)
    # Retry exactly once. This operation reads the portal and never sends a bot reply.
    return operation(read_session(origin, state_file))


def keep_alive(origin):
    def visit(session):
        with browser() as instance:
            page = open_page(instance, origin, session)
            ready(page, origin)
            page.wait_for_load_state("networkidle")
            capture_session(page, origin, session)
    with_renewal(origin, visit)


def maintain(origin):
    if not (core.DATA_DIR / ".tz_portal.enc").is_file():
        return
    try:
        keep_alive(origin)
    except PortalError as exc:
        print(f"后台会话检查：{exc}", file=sys.stderr)
    except Exception as exc:
        print(f"后台会话检查失败 ({type(exc).__name__})，保留原会话。", file=sys.stderr)


def click_and_wait(page, action):
    # Wait for the search to finish before looking at the table. Never use a stale result.
    with page.expect_request_finished(predicate=lambda r: r.resource_type in ("fetch", "xhr")
                                      and r.method != "OPTIONS") as completed:
        action.click()
    response = completed.value.response()
    if response is not None and response.status == 401 and origin_for_page(page) == url_origin(response.url):
        raise SessionExpired()
    if response is None or not response.ok:
        raise PortalError("后台查询未成功，请检查登录状态和权限。")
    page.wait_for_load_state("networkidle")


def search_action(page, origin, action):
    click_and_wait(page, action)
    return ready(page, origin)


def search(page, origin, value, ip=False):
    table = ready(page, origin)
    page.wait_for_load_state("networkidle")
    field = page.get_by_placeholder("登录IP" if ip else SEARCH, exact=True)
    if ip and not field.is_visible():
        raise PortalError("会员管理页面缺少登录IP筛选框。")
    field.fill(value)
    table = search_action(page, origin, page.get_by_role("button", name="搜索", exact=True))
    results, previous = [], set()
    expected = None
    while True:
        if ip:
            # The portal can match login records whose registration and most recent IP differ.
            pager = page.locator(".el-pagination__total:visible")
            if field.input_value().strip() != value or pager.count() != 1:
                raise PortalError("无法核实会员管理登录IP查询条件或总数。")
            count = re.fullmatch(r"\s*共\s*(\d+)\s*条\s*", pager.inner_text().replace(",", ""))
            if not count or (expected is not None and int(count[1]) != expected):
                raise PortalError("登录IP查询条数发生变化，请重试。")
            expected = int(count[1])
        rows = table.locator("tbody tr.el-table__row")
        if not rows.count():
            if not results and not expected and table.get_by_text(EMPTY, exact=True).is_visible():
                return []
            raise PortalError("后台查询结果尚未就绪。")
        batch = [parse_row(row.locator("td").all_inner_texts(), login_ip=ip) for row in rows.all()]
        signature = tuple(row["用户名"] for row in batch)
        if signature in previous:
            raise PortalError("后台翻页异常，请缩小查询范围。")
        previous.add(signature)
        results.extend(batch)
        more = page.get_by_role("button", name="下一页", exact=True)
        has_more = more.is_visible() and more.is_enabled()
        if ip and (len(results) > expected or has_more != (len(results) < expected)):
            raise PortalError("登录IP结果与会员管理总数不一致，请重试。")
        if not has_more:
            return results
        if not ip and len(previous) >= 50:
            raise PortalError("匹配条数过多，请缩小查询范围。")
        table = search_action(page, origin, more)


CHANNEL_INPUT = "请输入渠道编码，一行一个"
STATS_MISMATCH = "渠道统计数据不完整或发生了变化，请稍后重试。"


def resolve_channel(code, mapping):
    # Prefer the final label over a source with the same spelling.
    destinations = {name for name in mapping.values() if name and name.casefold() == code.casefold()}
    if len(destinations) > 1:
        raise PortalError("表格中有大小写不同的同名渠道，请核对渠道编码。")
    if destinations:
        return [source for source, name in mapping.items() if name in destinations]
    return [code] if code.casefold() in mapping else []


def stats_ready(page, origin):
    require_session(page, origin)
    page.get_by_placeholder(CHANNEL_INPUT, exact=True).wait_for(state="visible")
    page.wait_for_load_state("networkidle")
    page.locator(".el-loading-mask:visible").first.wait_for(state="hidden")
    require_session(page, origin)
    if page.locator(".el-message--error:visible").count():
        raise PortalError("渠道统计查询失败，请检查后台权限。")
    for label in ("选择开始时间", "选择结束时间"):
        if page.locator(f'input[placeholder="{label}"]:visible').input_value().strip():
            raise PortalError("无法确认累计注册日期范围。")


def stats_count(page):
    card = page.locator(".summary-item:visible").filter(has_text="总注册").inner_text()
    pager = page.locator(".el-pagination__total:visible").inner_text()
    total = re.fullmatch(r"\s*(\d+)\s*总注册\s*", card.replace(",", ""))
    count = re.fullmatch(r"\s*共\s*(\d+)\s*条\s*", pager.replace(",", ""))
    if not total or not count or int(total[1]) != int(count[1]):
        raise PortalError(STATS_MISMATCH)
    return int(total[1])


def count_platforms(items, allowed):
    total = android = apple = 0
    for source, platform in items:
        if source.strip().casefold() not in allowed:
            # A partial channel match must never contribute to a result.
            continue
        total += 1
        platform = platform.strip().casefold()
        android += platform in ("安卓", "android")
        apple += platform in ("苹果", "ios")
    return total, android, apple


def fetch_counts(page, origin, sources):
    allowed = {source.casefold() for source in sources}
    field = page.get_by_placeholder(CHANNEL_INPUT, exact=True)
    field.fill("\n".join(sources))
    click_and_wait(page, page.get_by_role("button", name="搜索", exact=True))
    stats_ready(page, origin)
    total = stats_count(page)
    if not total:
        if not page.get_by_text("暂无数据", exact=True).first.is_visible():
            raise PortalError(STATS_MISMATCH)
        return 0, 0, 0
    size = page.locator(".el-pagination__sizes:visible")
    if total > 10 and size.is_visible() and "100条/页" not in size.inner_text():
        size.click()
        click_and_wait(page, page.get_by_role("option", name="100条/页", exact=True))
        stats_ready(page, origin)
    headings = [h.strip() for h in page.locator("table.el-table__header:visible th").all_inner_texts()]
    if headings.count("渠道编码") != 1 or headings.count("注册平台") != 1:
        raise PortalError("渠道统计页缺少渠道编码或注册平台。")
    columns = [headings.index(k) for k in ("渠道编码", "注册平台")]
    seen = number = 0
    counts = [0, 0, 0]
    while seen < total:
        number += 1
        current = page.locator(".el-pager .is-active:visible")
        if stats_count(page) != total or (current.is_visible() and current.inner_text().strip() != str(number)):
            raise PortalError(STATS_MISMATCH)
        # Only return these two visible columns to Python. No account details are retained.
        items = page.locator("table.el-table__body:visible tr.el-table__row").evaluate_all(
            "(rows, cols) => rows.map(row => cols.map(i => row.cells[i].innerText))", columns)
        if not items or any(not code.strip() for code, _ in items):
            raise PortalError(STATS_MISMATCH)
        seen += len(items)
        increment = count_platforms(items, allowed)
        counts = [a + b for a, b in zip(counts, increment)]
        more = page.get_by_role("button", name="下一页", exact=True)
        if seen >= total:
            if seen != total or (more.is_visible() and more.is_enabled()):
                raise PortalError(STATS_MISMATCH)
            return tuple(counts)
        if not current.is_visible() or not more.is_visible() or more.is_disabled():
            raise PortalError(STATS_MISMATCH)
        click_and_wait(page, more)
        stats_ready(page, origin)


def channel_counts(instance, origin, session, sources):
    context = instance.new_context(locale="zh-CN", storage_state=session,
                                   viewport={"width": 1800, "height": 1050})
    try:
        page = context.new_page()
        page.set_default_timeout(20000)
        page.goto(origin + "/#/channel-stats", wait_until="domcontentloaded", timeout=45000)
        page.locator('textarea[placeholder="' + CHANNEL_INPUT + '"], input[type=password]').first.wait_for()
        stats_ready(page, origin)
        counts = [0, 0, 0]
        for offset in range(0, len(sources), 50):
            result = fetch_counts(page, origin, sources[offset:offset + 50])
            counts = [a + b for a, b in zip(counts, result)]
        capture_session(page, origin, session)
        return tuple(counts)
    finally:
        context.close()


def format_stats(code, counts):
    total, android, apple = counts
    lines = [f"渠道编码：{bot.html_code(code)}", f"总下载量（累计注册）：{total}",
             f"安卓：{android}", f"苹果：{apple}"]
    if total > android + apple:
        lines.append(f"其他平台：{total - android - apple}")
    return "\n".join(lines)


def query(text, settings, is_ip):
    return with_renewal(settings["portal"], lambda session: query_once(text, settings, is_ip, session))


def query_once(text, settings, is_ip, session):
    origin = settings["portal"]
    mode = "auto"
    if not is_ip and text.startswith(("查询 ", "/query ", "渠道 ", "来源 ")):
        prefix, text = text.split(maxsplit=1)
        mode = {"渠道": "channel", "来源": "source"}.get(prefix, "account")
    keys = bot.parse_ip_query(text) if is_ip else core.parse_accounts(text)
    if not keys:
        return "请检查账号或 IPv4 地址格式。"
    lines, rows = [], []
    sheet = None
    code = not is_ip and mode != "account" and len(keys) == 1 and keys[0] == text
    if mode in ("channel", "source") and not code:
        return "请发送单个渠道编码或来源编号。"
    sources = []
    if code:
        if mode == "source":
            sources = [text]
        else:
            sheet = channel_map(settings)
            sources = resolve_channel(text, sheet[0])
            if mode == "channel" and not sources:
                if sheet[1]:
                    return sheet[1]
                sources = [text]
        if not sources and re.search(r"[\u4e00-\u9fff]", text):
            return ""
    with browser() as instance:
        if sources:
            return format_stats(text, channel_counts(instance, origin, session, sources))
        batches = keys if is_ip else ["\n".join(keys[i:i+50]) for i in range(0, len(keys), 50)]
        for value in batches:
            page = open_page(instance, origin, session)
            batch = search(page, origin, value, is_ip)
            capture_session(page, origin, session)
            page.context.close()
            if not is_ip:
                requested = set(value.splitlines())
                rows.extend(row for row in batch if row["用户名"] in requested)
                continue
            lines.append("登录IP：" + bot.html_code(value))
            if not batch:
                lines.append("会员管理未查到符合条件的账号。")
            for row in batch:
                lines.append("账号：" + bot.html_code(row["用户名"]))
                lines.append("注册时间：" + bot.html_text(row.get("注册时间")))
            lines.extend([f"合计 {len(batch)} 个。", ""])
        if code and not rows and not sheet[1]:
            counts = channel_counts(instance, origin, session, [text])
            if counts[0]:
                return format_stats(text, counts)
    if is_ip:
        return "\n".join(lines).strip()
    if not any(row.get("渠道编码") for row in rows):
        return format_results(keys, rows, {})
    return format_results(keys, rows, *(sheet or channel_map(settings)))
