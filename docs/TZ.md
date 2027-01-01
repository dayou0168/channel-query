# TZ 渠道查询机器人

在原渠道查询服务器上新建 Compose 项目 `tz-channel-query`，导入 [docker-compose.tz.yml](../docker-compose.tz.yml)。项目使用独立的 [TZ 镜像](https://github.com/dayou0168/channel-query/actions/runs/53085083740)，不占用主机端口。原 Telegram 容器、数据和镜像标签可以保留。

**所有能把该机器人加入 TZ 超级群的人都能让该群成员发起查询。** 无需绑定或管理员审批。结果含注册 IP 和账号信息，请控制好机器人的入群范围。

## 部署

1. 在 TZ 的 BotFather 新建独立机器人，允许加入群组，关闭群隐私模式以便接收普通账号文本。不要复用记账机器人的 Token。
2. 在 Compose 中设置 `TZ_BOT_API_BASE` 为已有 TZ Bot API 的 HTTPS 根地址，去掉末尾的 `/bot`。设置 `TZ_BOT_TOKEN` 为新 Token。服务使用 `getMe`、`getWebhookInfo`、`getUpdates`、`sendMessage`，沿用已有反向代理。
3. 将 `CHANNEL_QUERY_MASTER_KEY` 填为原渠道查询服务的主密钥。仅在服务器填写。模板使用原 [面板编排](../docker-compose.baota.yml) 的 `/opt/chaxun-shuiyuan/config` 和 `/opt/chaxun-shuiyuan/data`，如果实际路径不同，只调整冒号左侧路径。两个源目录必须存在。若原实例用环境变量覆盖后台或表格，需在新服务单独填入对应的 `WPPCHAT_BACKEND_URL`、`CHANNEL_QUERY_SHEET_URL`、`CHANNEL_QUERY_SERVICE_ACCOUNT_FILE` 或 `CHANNEL_QUERY_SHEET_CSV_PATH`。
4. `TZ_OWNER_ID` 留空即可在群内查询。如需宿主私聊查询，填写自己的 TZ 数字 ID。私聊发送 `/id` 可查看本人的 ID。
5. 保存并启动新项目。在 TZ 超级群发送 `/help`，再发一个已知测试账号核对结果。支持直接发账号、换行或空格分隔的批量账号、`查IP 192.0.2.1`、`/ip 192.0.2.1`。包含特殊字符的账号可用 `查询 账号`。对含有账号的普通消息，机器人会引用原消息回复。

## 数据与排错

- 旧配置和数据目录以只读方式挂载。新服务从 `/config/telegram_config.json` 读取查询设置。启动时将较新的后台登录、令牌和 Google OAuth 加密文件复制到专用 `/state` 卷，续登录结果和轮询进度写入该卷。原服务重新登录后，可重启新容器同步。两个实例仍使用同一后台账号，若后台限制并发登录，需单独配置后台账号。
- 可先执行 `docker compose -f docker-compose.tz.yml run --rm tz-query --check`，只检查本地配置和 TZ 身份，不拉取群消息，不测试真实查询。Token 不要发到聊天、日志或 GitHub。
- 若返回 409，检查该 Token 是否被其他进程轮询或已设置 Webhook。若能响应指令但收不到普通账号，检查群隐私设置。若提示后台登录不可用，检查旧配置路径、原主密钥以及原后台登录是否有效。
- 本版本只运行查询机器人，沿用原来的网页工具管理表格和登录。无需给 TZ 服务器增加端口。停用时停止新 Compose 项目即可。
