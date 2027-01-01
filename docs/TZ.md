# TZ 渠道查询机器人

在原渠道查询机器人所在服务器上，使用 [Compose 模板](../docker-compose.tz.yml) 创建或更新独立的 `tz-channel-query` 项目。[镜像构建记录](https://github.com/dayou0168/channel-query/actions/runs/53087041150) 包含离线测试与匿名拉取验证。无需在 TZ 服务器增加端口。

**任意加入该机器人的 TZ 超级群都可以查询，无需群授权。** 回复会显示账号和注册 IP，请留意入群范围，建议使用只有查询权限的后台账号。

## 部署

1. 在 TZ 的 BotFather 创建独立机器人，允许入群，关闭群隐私模式以便接收普通账号文本。已有 TZ 查询机器人可沿用其 Token。同一个 Token 只运行一个实例。
2. 将模板中的 `TZ_BOT_API_BASE` 设为 TZ 的 HTTPS 根地址，去掉末尾的 `/bot`。填写 `TZ_BOT_TOKEN`，将 `TZ_QUERY_PORTAL` 设为新后台完整的 `https://admin.example.com/#/user/user` 形式的网址，保留引号。新后台模式必须设置此项，留空将启用旧版查询逻辑。
3. `CHANNEL_QUERY_MASTER_KEY` 使用原渠道查询容器的主密钥。模板按 [原面板编排](../docker-compose.baota.yml) 只读挂载原配置和数据。实际目录不同可修改冒号左边的路径。`/config/telegram_config.json` 应包含 Google 表格链接，如果旧服务用环境变量指定表格或服务账号，在新项目中也设置 `CHANNEL_QUERY_SHEET_URL` 或 `CHANNEL_QUERY_SERVICE_ACCOUNT_FILE`。
4. `TZ_OWNER_ID` 可留空。如需私聊查询，在这里填自己的 TZ 数字 ID。发送 `/id` 可查看本人的 ID。
5. 拉取镜像并启动，然后在机器人服务器的终端运行以下命令。

```bash
docker exec -it tz-channel-query python tz_bot.py --login
```

核对显示的后台域名，按提示输入新后台用户名、密码和本次 Google 验证码。未启用验证码时直接回车。出现“登录成功”后无需重启。登录过期后重新执行同一命令。密码、验证码和密钥请留在本机。

## 查询

- 超级群内直接发账号，多个账号用换行、逗号或空格分隔。特殊字符可用 `查询 账号`。可先发送 `/help`，然后用已知测试账号核对完整结果。
- 容器内置浏览器，使用用户列表的正常筛选表单。仅保留用户名完全相同的记录。将该行的“渠道编码”与 Google 表格的“来源编号”匹配，再取紧邻左侧“渠道编码”列作为最终结果。不会使用后台“渠道来源”，也不会读取旧的本地 CSV。一个来源编号对应多个不同结果时标为冲突。
- `查IP 192.0.2.1` 或 `/ip 192.0.2.1` 使用新后台的注册 IP 精确匹配，返回账号及注册时间，不查询历史登录记录。

## 数据与排错

- 新后台模式只从旧数据目录同步较新的 Google OAuth 加密文件，原后台登录信息不会用于新站。新后台会话加密存放在独立的 `/state` 卷，轮询进度也保存在该卷。升级保留原项目名和卷。
- `docker exec tz-channel-query python tz_bot.py --check` 检查配置及 TZ 身份，不消费消息。该命令不验证实际后台及 Google 表格查询。
- 遇到 409 时检查重复轮询或 Webhook。若指令有效但普通账号无回复，检查群隐私设置。登录无法验证时核对后台域名、验证码、用户列表访问权限以及服务器访问后台的网络。若表格无法读取，核对表格链接、原主密钥和 Google 授权。通过旧网页工具重新授权后重启 TZ 容器以同步。
