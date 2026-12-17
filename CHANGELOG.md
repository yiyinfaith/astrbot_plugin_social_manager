# 更新记录

## 1.0.4

- 修复：私聊管理里的「我的电脑」「我的手机」「我的Pad」显示成陌生人的头像和 QQ 号。它们是 QQ 自带的设备，没有 QQ 号，现在显示设备图标；加好友、删好友、推荐名片等操作也不会再碰到同号的陌生人。

## 1.0.1

- **黑白名单**：好友申请和群邀请用的用户名单、群名单可以分别切换成白名单，默认是黑名单，原有名单不变。
- **大模型工具合并**：13 个工具合并为 6 个，功能不变，占用的上下文更少：
  - `get_group_information` 增加精华消息、群公告和群文件的查看。
  - `manage_group_member`：禁言、解除禁言、全体禁言、改群昵称和头衔、踢人、拉黑。
  - `manage_group`：改群名和群头像、发布和删除群公告、设置和取消精华消息、上传和删除群文件。
  - `manage_contact` 增加群列表、好友列表和抽查聊天记录。
  - `get_qq_profile`、`set_bot_profile` 不变。
  - 在 AstrBot 里关闭过旧工具，或者给人格指定过旧工具的，需要按新名称重新设置。
- 修复：大模型把「是否检查权限」留空时会跳过权限检查；漏写禁言对象时会变成全体禁言。
- 修复：审批员引用已经处理过的申请时，提示没有权限而不是「已经处理过了」。
- 修复：群公告里的 `&`、`<`、`>` 等符号显示成 `&amp;` 这样的代码。
- 文档去掉已删除的人格指令。

## 1.0.0

首个版本，基于 [astrbot_plugin_qqadmin](https://github.com/Zhalstar/astrbot_plugin_qqadmin) 重写，并合并了 [astrbot_plugin_hello-bye](https://github.com/1113-yangfanou/astrbot_plugin_hello-bye) 的进退群消息和 [astrbot_plugin_relationship](https://github.com/Zhalstar/astrbot_plugin_relationship) 的好友与群管理、[astrbot_plugin_box](https://github.com/Zhalstar/astrbot_plugin_box) 的资料卡片、[astrbot_plugin_qun_album](https://github.com/Zhalstar/astrbot_plugin_qun_album) 的群相册和 [astrbot_plugin_qqprofile](https://github.com/Zhalstar/astrbot_plugin_qqprofile) 的机器人资料管理。

- **入群欢迎和退群通知**：支持文案和图片，图片可以在页面直接上传；「主动退群」和「被踢出群」分开设置。hello-bye 的 4 条指令已去掉，所有内容在页面里按群管理。
- **好友与群**：好友申请和群邀请审批、机器人动态通知与自动退群、群列表和好友列表、加删好友、推荐、抽查；同意、拒绝、忽略、拉黑与进群审核共用一套指令，审批员改在页面里设置。修复原插件好友备注不生效、被踢后拉黑的是机器人自己、分批转发无效等问题。
- **多平台**：除 OneBot v11 外，支持 Telegram、Discord、飞书、Slack、Mattermost、KOOK、Satori、QQ 官方机器人和 LINE，按平台开放的接口提供功能，用不了的指令会直接说明。
- **私聊管理**：要不要回应、只回应好友、勿扰时段、违禁与刷屏、指令权限，每个私聊都可以单独设置或跟随默认。
- **bot管理**：在页面或用指令修改机器人的昵称、头像、签名和在线状态；给每个人格配一份昵称和头像，在 AstrBot 里切换人格时可以一起换；待审批的进群申请、好友申请和群邀请也在这里处理，包括被 QQ 判定为可疑或过滤掉的，这些也会主动通知。修复原插件手动改过昵称后不再同步、协议端在别的容器里时头像换不了、「Q我吧」状态不对等问题。
- **资料卡片与群相册**：`盒` 查看 QQ 资料卡片，进退群时可以自动展示；`上传群相册` 支持引用图片，或把引用的文字拼成聊天截图。每个群可以单独设置。
- **大模型工具**：新增 `get_group_information`（群资料、成员、禁言列表、群相册）、`get_qq_profile` 和 `set_bot_profile`；在 QQ 群聊里可以真正 @ 群友。
- **设置页面**：改为 AstrBot 面板风格，按平台、群和私聊管理，支持每个平台一份默认配置，每个群、每个私聊的每一项都可以单独设置；适配手机和深色模式。
- **指令**：修复原插件里失效的指令，新增 `禁言列表` 和 `删除群公告`；`社交帮助` 返回图片菜单，只显示当前平台能用的指令。
- **数据**：全部保存在 `data/plugin_data/astrbot_plugin_social_manager/`。
