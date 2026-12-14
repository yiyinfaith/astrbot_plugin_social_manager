# 更新记录

## 1.0.0

首个版本，基于 [astrbot_plugin_qqadmin](https://github.com/Zhalstar/astrbot_plugin_qqadmin) 重写，并合并了 [astrbot_plugin_hello-bye](https://github.com/1113-yangfanou/astrbot_plugin_hello-bye) 的进退群消息。

- **入群欢迎和退群通知**：支持文案和图片，图片可以在页面直接上传；「主动退群」和「被踢出群」分开设置。hello-bye 的 4 条指令已去掉，所有内容在页面里按群管理。
- **多平台**：除 OneBot v11 外，支持 Telegram、Discord、飞书、Slack、Mattermost、KOOK、Satori、QQ 官方机器人和 LINE，按平台开放的接口提供功能，用不了的指令会直接说明。
- **设置页面**：改为 AstrBot 面板风格，按平台和群管理，支持每个平台一份默认配置，每个群的每一项都可以单独设置；适配手机和深色模式。
- **指令**：修复原插件里失效的指令；`群管帮助` 返回图片菜单，只显示当前平台能用的指令。
- **数据**：全部保存在 `data/plugin_data/astrbot_plugin_group_admin/`。
