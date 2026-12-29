"""会话能不能用沙盒、有多少容量。每次操作前在服务端检查，不看页面传来的内容。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..schema import BY_DAY, BY_USAGE, FREE, SECTIONS, clean_value
from ..services.access import is_direct
from ..store import CHAT_PREFIX
from .options import GIB, CuaDenied

if TYPE_CHECKING:
    from ..app import App
    from .database import Database

Account = tuple[str, str]
FIELDS = ("enabled", "quota", "keep_days", "forever")


@dataclass(frozen=True)
class Rules:
    enabled: bool
    quota: int
    keep_seconds: int
    forever: bool
    # 哪些是这个会话单独设置的
    own: tuple[str, ...] = ()


def section_of(scope: str) -> str:
    return "chat_cua" if scope.startswith(CHAT_PREFIX) else "cua"


class Permissions:
    def __init__(self, app: App, db: Database) -> None:
        self.app = app
        self.db = db

    def account_of(self, umo: str) -> Account:
        """会话属于哪个账户。网页聊天等没有账户，用平台和会话号代替，不收费。"""
        if known := self.app.billing.account_of(umo):
            return known
        if found := self.db.workspaces.get(umo):
            # 平台暂时没有运行时，仍然算原来的账户
            return found.account
        pid, _, rest = umo.partition(":")
        return pid, rest.partition(":")[2]

    def rules(self, umo: str, account: Account | None = None) -> Rules:
        """群或私聊的设置，加上这个会话单独的设置。"""
        pid, scope = account or self.account_of(umo)
        data = dict(self.app.store.peek(pid, scope, section_of(scope)))
        own = self.db.overrides.get(umo, {})
        data.update({k: v for k, v in own.items() if k in FIELDS})
        return Rules(
            data["enabled"],
            int(data["quota"] * GIB),
            data["keep_days"] * 86400,
            data["forever"],
            tuple(k for k in FIELDS if k in own),
        )

    @staticmethod
    def clean_override(values: Any) -> dict[str, Any]:
        """检查单独设置；只留填了的项，空的继承群或私聊。"""
        if not isinstance(values, dict):
            return {}
        fields = SECTIONS["cua"]
        return {
            key: clean_value(fields[key], values[key])
            for key in FIELDS
            if values.get(key) is not None
        }

    # ---------- 检查 ----------

    def check(self, umo: str, event: Any = None, charged: bool = False) -> bool:
        """不能用时抛出 CuaDenied；返回这次是不是管理员在用（余额不足也放行）。

        charged 是沙盒现在有没有开启任何一项收费。
        """
        account = self.account_of(umo)
        pid, scope = account
        if event is not None and event.unified_msg_origin != umo:
            # 后台任务可能带着别处的消息，不能用它的身份
            event = None
        if not self.rules(umo, account).enabled:
            raise CuaDenied("当前会话没有开放沙盒，机器人管理员可以在插件页面里开启")
        self._check_access(account, event)
        admin = bool(event and is_direct(event) and self.app.is_admin(event))
        if self.app.billing.account_of(umo) is None:
            return admin
        if reason := self.unpaid(account, charged):
            if not admin:
                raise CuaDenied(reason)
        return admin

    def _check_access(self, account: Account, event: Any) -> None:
        pid, scope = account
        access, chat = self.app.access, ""
        group = scope
        if scope.startswith(CHAT_PREFIX):
            group, chat = "", scope.removeprefix(CHAT_PREFIX)
        if event is not None:
            denied = access.denied(event, pid, group, chat)
        else:
            denied = access.group_denied(pid, group) if group else False
            denied = denied or bool(chat and access.user_denied(pid, "", chat))
        if denied:
            raise CuaDenied("当前会话不能使用机器人")

    def unpaid(self, account: Account, charged: bool) -> str:
        """因为没余额或到期不能用沙盒的原因；能用时为空。"""
        data = self.app.billing.config(account)
        wallet = self.app.ledger.wallet(account)
        if data["mode"] == FREE or wallet.valid():
            return ""
        if data["mode"] == BY_DAY:
            return "当前会话已到期，充值后才能继续使用沙盒；已保存的文件会保留"
        if charged and data["rate"] > 0 and wallet.balance <= 0:
            return "当前会话余额不足，充值后才能继续使用沙盒；已保存的文件会保留"
        return ""

    def paying(self, account: Account) -> bool:
        """这个账户现在按用量付费。"""
        return (
            account[0] in self.app.ops
            and self.app.billing.config(account)["mode"] == BY_USAGE
            and not self.app.ledger.wallet(account).valid()
        )
