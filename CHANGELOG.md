# 更新记录

## 1.0.0

首个版本，基于 [astrbot_plugin_qqadmin](https://github.com/Zhalstar/astrbot_plugin_qqadmin) 重写，并合并了 [astrbot_plugin_hello-bye](https://github.com/1113-yangfanou/astrbot_plugin_hello-bye) 的进退群消息和 [astrbot_plugin_relationship](https://github.com/Zhalstar/astrbot_plugin_relationship) 的好友与群管理。

- **入群欢迎和退群通知**：支持文案和图片，图片可以在页面直接上传；「主动退群」和「被踢出群」分开设置。hello-bye 的 4 条指令已去掉，所有内容在页面里按群管理。
- **好友与群**：好友申请和群邀请审批、机器人动态通知与自动退群、群列表和好友列表、加删好友、推荐、抽查；同意、拒绝、拉黑与进群审核共用一套指令，审批员改在页面里设置。修复原插件好友备注不生效、被踢后拉黑的是机器人自己、分批转发无效等问题。
- **多平台**：除 OneBot v11 外，支持 Telegram、Discord、飞书、Slack、Mattermost、KOOK、Satori、QQ 官方机器人和 LINE，按平台开放的接口提供功能，用不了的指令会直接说明。
- **私聊管理**：要不要回应、只回应好友、勿扰时段、违禁与刷屏、指令权限，每个私聊都可以单独设置或跟随默认。
- **其他管理**：在页面里处理待审批的进群申请、好友申请和群邀请，包括被 QQ 判定为可疑或过滤掉的，这些也会主动通知。
- **设置页面**：改为 AstrBot 面板风格，按平台、群和私聊管理，支持每个平台一份默认配置，每个群、每个私聊的每一项都可以单独设置；适配手机和深色模式。
- **指令**：修复原插件里失效的指令，新增 `禁言列表` 和 `删除群公告`；`社交帮助` 返回图片菜单，只显示当前平台能用的指令。
- **数据**：全部保存在 `data/plugin_data/astrbot_plugin_social_manager/`。
