"""沙盒的收费：运行时长、沙盒创建、文件存储和上传下载，都从会话已有的余额里扣。

每一项都记累计的总量，由账本按总量结算；重复结算、重启后再结算都不会多收。
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from astrbot.api import logger

from .. import clock
from ..ledger import Wallet
from ..price_text import number
from .options import (
    CREATE,
    DOWNLOAD,
    GIB,
    MIB,
    RUN,
    STORE,
    UPLOAD,
    USAGE_PREFIX,
)

if TYPE_CHECKING:
    from ..app import App
    from .database import Database, Sandbox, Workspace
    from .permissions import Permissions

SCALE = 1_000_000
# 插件停用期间不收存储费；两次结算最多隔这么久
STORE_GAP = 1800
STORE_EVERY = 600
# 各项价格的设置名，和 1 个用量单位占价格单位的多少分之一
PRICES = {
    # 单位是秒，价格按分钟
    RUN: ("cua_run_price", 60),
    CREATE: ("cua_create_price", 1),
    # 单位是 MiB·分钟，价格按 GiB·天
    STORE: ("cua_store_price", GIB // MIB * 1440),
    # 单位是 MiB，价格按 GiB
    UPLOAD: ("cua_upload_price", GIB // MIB),
    DOWNLOAD: ("cua_download_price", GIB // MIB),
}

# 发给群友看的名称和单位
WORDS = {
    RUN: ("运行", "元/分钟"),
    CREATE: ("创建", "元/次"),
    STORE: ("文件存储", "元/GiB·天"),
    UPLOAD: ("上传", "元/GiB"),
    DOWNLOAD: ("下载", "元/GiB"),
}


def step_up(value: float, step: int = 1) -> int:
    """不足一个计费单位的按一个算；时长的单位是 1 分钟，文件和流量是 1 MiB。"""
    return math.ceil(value / step - 1e-9) * step


class CuaBilling:
    def __init__(self, app: App, db: Database, permissions: Permissions) -> None:
        self.app = app
        self.db = db
        self.permissions = permissions

    @property
    def settings(self) -> dict[str, Any]:
        return self.app.store.settings()

    def charged(self) -> bool:
        """有没有开启任何一项收费。"""
        settings = self.settings
        return any(settings[name] > 0 for name, _ in PRICES.values())

    def outline(self, umo: str, account: tuple[str, str], rate: float) -> str:
        """这个会话实际的沙盒价格，已经乘好倍率；用不了沙盒或不收费时为空。"""
        if not self.permissions.rules(umo, account).enabled:
            return ""
        prices = {k: self.settings[name] * rate for k, (name, _) in PRICES.items()}
        return "，".join(
            f"{WORDS[k][0]} {number(Decimal(str(v)))} {WORDS[k][1]}"
            for k, v in prices.items()
            if v
        )

    async def _meter(
        self, kind: str, key: str, umo: str, units: int, day: str, cap: bool = False
    ) -> int:
        """结算一项；免费的会话和没有定价的也记用量，之后开启收费时不会补收。"""
        account = self.permissions.account_of(umo)
        name, per = PRICES[kind]

        def price(wallet: Wallet, count: int) -> int:
            value = self.settings[name]
            if not value or not self.permissions.paying(account):
                return 0
            rate = self.app.billing.config(account)["rate"]
            cost = math.ceil(count * value * rate * SCALE / per - 1e-6)
            # 存储费不能把余额扣成负数，否则一直不用也会欠费
            return max(0, min(cost, wallet.balance)) if cap else cost

        try:
            return await self.app.ledger.meter(
                account, key, kind, umo, day, units, USAGE_PREFIX + kind, price
            )
        except Exception:
            logger.exception("[社交] 沙盒扣费失败，稍后会重新结算")
            return 0

    @staticmethod
    def _today() -> str:
        return clock.now().strftime("%Y-%m-%d")

    async def created(self, item: Sandbox) -> None:
        """创建并恢复成功后才收。"""
        await self._meter(CREATE, f"create:{item.name}", item.umo, 1, self._today())

    async def ran(self, item: Sandbox) -> None:
        units = step_up(item.seconds, 60)
        await self._meter(RUN, f"run:{item.name}", item.umo, units, self._today())

    async def traffic(self, umo: str, uploaded: int, downloaded: int) -> None:
        day = self._today()
        for kind, size in ((UPLOAD, uploaded), (DOWNLOAD, downloaded)):
            if size:
                key = f"{kind}:{umo}:{day}"
                total = await self.db.add(key, day, size)
                await self._meter(kind, key, umo, step_up(total / MIB), day)

    async def stored(self, item: Workspace, now: int, force: bool = False) -> None:
        """按现在的大小累计存储用量。"""
        passed = now - item.metered_at
        if not force and 0 <= passed < STORE_EVERY:
            return
        item.metered_at = now
        await self.db.save_workspace(item)
        size = item.logical if self.settings["cua_store_raw"] else item.physical
        if not size or not 0 < passed <= STORE_GAP:
            return
        day = self._today()
        key = f"{STORE}:{item.umo}:{day}"
        units = step_up(size / MIB) * passed / 60
        total = await self.db.add(key, day, units)
        await self._meter(STORE, key, item.umo, int(total), day, cap=True)

    async def settle(self) -> None:
        """重启后把已经记下、还没有扣的用量补上，并清掉过去的计数。"""
        today = self._today()
        for key, day, value in await self.db.counters():
            kind, _, rest = key.partition(":")
            umo = rest.rpartition(":")[0]
            if kind == STORE:
                await self._meter(STORE, key, umo, int(value), day, cap=True)
            elif kind in (UPLOAD, DOWNLOAD):
                units = step_up(value / MIB)
                await self._meter(kind, key, umo, units, day)
            if day < today:
                await self.db.execute("DELETE FROM counters WHERE key=?", (key,))
        for item in list(self.db.sandboxes.values()):
            if item.ready:
                await self.created(item)
                await self.ran(item)
