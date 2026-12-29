"""存储后端的统一接口：只按名称存取整块内容，不关心里面是什么。"""

from __future__ import annotations

from typing import Protocol

from ..options import CuaError


class StorageError(CuaError):
    """存不进去或读不出来；网络恢复或改好配置后可以重试。"""


class Missing(StorageError):
    """确定没有这个文件，重试也没有用。"""


class Backend(Protocol):
    async def put(self, name: str, data: bytes) -> None: ...

    async def get(self, name: str) -> bytes: ...

    async def delete(self, name: str) -> None:
        """文件本来就没有时不算错。"""

    async def close(self) -> None: ...
