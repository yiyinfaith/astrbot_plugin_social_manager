"""本地密钥：保护存储桶的密钥，以及上传到存储桶的文件内容。

密钥只放在 plugin_data 里的一个文件，不进数据库、不上传，也不在页面上显示。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from pathlib import Path

from .options import CuaError

LOST = (
    "解不开已加密的内容：密钥文件 secret.key 丢失或被换过。请从备份里还原它，"
    "没有备份时只能重新填写存储桶密钥，已加密的文件无法找回"
)


class Vault:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._key: bytes | None = None

    def _load(self, create: bool) -> bytes:
        if self._key is None:
            if not self.path.exists():
                if not create:
                    raise CuaError(LOST)
                self.path.parent.mkdir(parents=True, exist_ok=True)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                with os.fdopen(os.open(self.path, flags, 0o600), "wb") as file:
                    file.write(base64.b64encode(os.urandom(32)))
                    file.flush()
                    os.fsync(file.fileno())
            try:
                key = base64.b64decode(self.path.read_bytes(), validate=True)
            except ValueError:
                key = b""
            if len(key) != 32:
                raise CuaError(LOST)
            self._key = key
        return self._key

    def _derive(self, use: str, create: bool = True) -> bytes:
        return hmac.digest(self._load(create), use.encode(), "sha256")

    def seal(self, data: bytes, bind: bytes) -> bytes:
        """AES-256-GCM 加密；bind 是这段内容的身份，换到别处就解不开。"""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = os.urandom(12)
        return nonce + AESGCM(self._derive("content")).encrypt(nonce, data, bind)

    def unseal(self, data: bytes, bind: bytes) -> bytes:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key = self._derive("content", create=False)
        try:
            return AESGCM(key).decrypt(data[:12], data[12:], bind)
        except (InvalidTag, ValueError):
            raise CuaError(LOST) from None

    def seal_text(self, text: str) -> str:
        return base64.b64encode(self.seal(text.encode(), b"credential")).decode()

    def unseal_text(self, text: str) -> str:
        return self.unseal(base64.b64decode(text), b"credential").decode()

    def name(self, digest: bytes) -> str:
        """加密内容的文件名：不能让存储商从文件名看出里面是什么。"""
        return hmac.new(self._derive("name"), digest, hashlib.sha256).hexdigest()
