"""兼容 S3 的对象存储。签名自己算，用 AstrBot 已有的 aiohttp，不用装额外的 SDK。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape

import aiohttp
from yarl import URL

from ..options import MIB, CuaError
from .base import Missing, StorageError
from .providers import ADDRESSING, AUTO, PROVIDERS, in_path, region_of

TIMEOUT = aiohttp.ClientTimeout(total=300, sock_connect=15, sock_read=60)
RETRIES = 3
# 大于它的分段上传；S3 要求除最后一段外每段至少 5 MiB
MULTIPART = 8 * MIB
PART = 5 * MIB
LIST_PAGES = 200
EMPTY = hashlib.sha256(b"").hexdigest()
HINTS = {
    "SignatureDoesNotMatch": "签名错误，请检查 Secret Key 和地域",
    "InvalidAccessKeyId": "Access Key 不存在",
    "AccessDenied": "没有权限，请检查密钥能否读、写、删除和列出这个桶",
    "NoSuchBucket": "找不到这个桶，请检查桶名和接口地址",
    "RequestTimeTooSkewed": "服务器时间不准，请先校准",
    "QuotaExceeded": "存储桶的容量已用完",
}
# 过一会儿重试可能就好了
RETRY_STATUS = (408, 429, 500, 502, 503, 504)
_BUCKET = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,62}")


@dataclass(frozen=True)
class S3Settings:
    provider: str = "custom"
    endpoint: str = ""
    region: str = ""
    bucket: str = ""
    access_key: str = ""
    secret_key: str = ""
    prefix: str = ""
    addressing: str = AUTO
    encrypt: bool = True

    @classmethod
    def read(cls, values: Mapping[str, Any]) -> S3Settings:
        """检查并整理填写的内容。"""
        data: dict[str, Any] = {
            key: str(values.get(key) or "").strip()
            for key in cls.__dataclass_fields__
            if key != "encrypt"
        }
        data["encrypt"] = values.get("encrypt", True) is not False
        if data["provider"] not in PROVIDERS:
            raise CuaError("未知的存储厂商")
        data["addressing"] = data["addressing"] or AUTO
        if data["addressing"] not in ADDRESSING:
            raise CuaError("桶名位置的选项无效")
        endpoint = data["endpoint"].rstrip("/")
        if endpoint and "://" not in endpoint:
            endpoint = f"https://{endpoint}"
        data["endpoint"] = endpoint.replace("{region}", data["region"])
        prefix = data["prefix"].strip("/")
        if ".." in prefix or len(prefix) > 200:
            raise CuaError("目录前缀无效")
        data["prefix"] = f"{prefix}/" if prefix else ""
        names = {
            "endpoint": "接口地址",
            "bucket": "桶名",
            "access_key": "Access Key",
            "secret_key": "Secret Key",
        }
        if missing := [name for key, name in names.items() if not data[key]]:
            raise CuaError(f"请填写{'、'.join(missing)}")
        try:
            parts = urlsplit(data["endpoint"])
            valid = parts.scheme in ("http", "https") and parts.hostname
            valid = valid and parts.port != 0 and not parts.query and not parts.username
            (parts.hostname or "").encode("ascii")
        except ValueError:
            valid = False
        if not valid:
            raise CuaError(
                "接口地址格式错误，应类似 https://s3.us-east-1.amazonaws.com"
            )
        if not _BUCKET.fullmatch(data["bucket"]):
            raise CuaError("桶名格式错误")
        if any(not x.isascii() for x in (data["access_key"], data["secret_key"])):
            raise CuaError("密钥里有无法识别的字符，请重新复制")
        return cls(**data)

    @property
    def id(self) -> str:
        """同一个桶的同一个目录；换了密钥仍然是同一个。"""
        text = f"{self.endpoint}\n{self.bucket}\n{self.prefix}"
        return "s3-" + hashlib.sha256(text.encode()).hexdigest()[:16]

    @property
    def label(self) -> str:
        return f"{PROVIDERS[self.provider].label} · {self.bucket}"

    def public(self) -> dict[str, Any]:
        """给页面看的；密钥只说有没有填。"""
        data = {k: getattr(self, k) for k in self.__dataclass_fields__}
        data["access_key"] = mask(self.access_key)
        data["secret_key"] = ""
        data["prefix"] = self.prefix.rstrip("/")
        return data


def mask(text: str) -> str:
    return f"{text[:4]}…{text[-4:]}" if len(text) >= 12 else "已填写"


class S3Backend:
    def __init__(self, settings: S3Settings) -> None:
        self.settings = settings
        self._session: aiohttp.ClientSession | None = None
        parts = urlsplit(settings.endpoint)
        host = parts.hostname or ""
        self._region = settings.region or region_of(host)
        self._base = settings.endpoint
        self._path = f"/{settings.bucket}"
        if not in_path(settings.endpoint, settings.bucket, settings.addressing):
            self._path = ""
            # 有的控制台给出的地址已经带了桶名
            if not host.startswith(f"{settings.bucket}."):
                self._base = (
                    f"{parts.scheme}://{settings.bucket}.{parts.netloc}{parts.path}"
                )

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    # ---------- 存取 ----------

    async def put(self, name: str, data: bytes) -> None:
        if len(data) > MULTIPART:
            await self.put_parts(name, data)
        else:
            await self._call("PUT", self._key(name), data=data)

    async def put_parts(self, name: str, data: bytes) -> None:
        """分段上传；中途失败时取消，不留下收费的碎片。"""
        key = self._key(name)
        _, _, body = await self._call("POST", key, {"uploads": ""})
        upload = _tag(body.decode(errors="replace"), "UploadId")
        if not upload:
            raise StorageError("存储桶没有返回分段上传的编号")
        try:
            tags = []
            for number, start in enumerate(range(0, len(data), PART), 1):
                _, headers, _ = await self._call(
                    "PUT",
                    key,
                    {"partNumber": str(number), "uploadId": upload},
                    data[start : start + PART],
                )
                tags.append((number, headers.get("ETag", "")))
            parts = "".join(
                f"<Part><PartNumber>{n}</PartNumber><ETag>{escape(t)}</ETag></Part>"
                for n, t in tags
            )
            xml = f"<CompleteMultipartUpload>{parts}</CompleteMultipartUpload>"
            _, _, body = await self._call(
                "POST", key, {"uploadId": upload}, xml.encode()
            )
            # 合并失败时可能仍然返回 200，错误写在内容里
            if code := _tag(body.decode(errors="replace"), "Code"):
                raise StorageError(HINTS.get(code) or f"合并分段失败：{code}")
        except BaseException:
            abort = self._call("DELETE", key, {"uploadId": upload}, missing_ok=True)
            await asyncio.gather(asyncio.shield(abort), return_exceptions=True)
            raise

    async def get(self, name: str) -> bytes:
        _, _, body = await self._call("GET", self._key(name))
        return body

    async def delete(self, name: str) -> None:
        await self._call("DELETE", self._key(name), missing_ok=True)

    async def usage(self) -> tuple[int, int, bool]:
        """列出目录里的文件，返回 (个数, 总大小, 是否列完)。"""
        count = size = 0
        query = {"list-type": "2", "prefix": self.settings.prefix, "max-keys": "1000"}
        for _ in range(LIST_PAGES):
            _, _, body = await self._call("GET", "", query)
            text = body.decode(errors="replace")
            sizes = re.findall(r"<Size>(\d+)</Size>", text)
            count += len(sizes)
            size += sum(map(int, sizes))
            token = _tag(text, "NextContinuationToken")
            if _tag(text, "IsTruncated") != "true" or not token:
                return count, size, True
            query["continuation-token"] = _unescape(token)
        return count, size, False

    async def test(self) -> list[dict[str, Any]]:
        """依次试连接、上传、下载、分段上传和删除，返回每一步的结果。"""
        name = f"test-{uuid.uuid4().hex}"
        small, big = b"social-manager", bytes(range(256)) * (PART // 256) + b"end"
        steps: list[dict[str, Any]] = []

        async def compare(target: str, data: bytes) -> None:
            if await self.get(target) != data:
                raise StorageError("读回来的内容和上传的不一致")

        async def big_file() -> None:
            await self.put_parts(f"{name}-parts", big)
            await compare(f"{name}-parts", big)

        async def clean() -> None:
            for target in (name, f"{name}-parts"):
                await self.delete(target)
            try:
                await self.get(name)
            except Missing:
                return
            raise StorageError("删除后仍然能读到文件")

        broken = False
        for label, task in (
            ("连接", self.usage),
            ("上传", lambda: self.put(name, small)),
            ("下载", lambda: compare(name, small)),
            ("分段上传", big_file),
            ("删除", clean),
        ):
            if broken and label != "删除":
                steps.append({"label": label, "ok": False, "error": "前面的步骤失败"})
                continue
            try:
                await task()
                steps.append({"label": label, "ok": True, "error": ""})
            except CuaError as exc:
                steps.append({"label": label, "ok": False, "error": str(exc)})
                # 分段上传不行不影响删除和平时使用
                broken = broken or label != "分段上传"
        return steps

    # ---------- 请求 ----------

    def _key(self, name: str) -> str:
        return quote(self.settings.prefix + name, safe="/~")

    async def _call(
        self,
        method: str,
        key: str,
        query: Mapping[str, str] | None = None,
        data: bytes = b"",
        missing_ok: bool = False,
    ) -> tuple[int, Mapping[str, str], bytes]:
        """发请求并检查结果，临时的网络问题会重试。"""
        problem: StorageError | None = None
        for attempt in range(RETRIES):
            if attempt:
                await asyncio.sleep(attempt * 1.5)
            try:
                status, headers, body = await self._send(method, key, query, data)
            except (aiohttp.ClientError, TimeoutError, OSError) as exc:
                reason = "超时" if isinstance(exc, TimeoutError) else str(exc)
                problem = StorageError(
                    f"连不上存储桶：{(reason or type(exc).__name__)[:200]}"
                )
                continue
            if status in (200, 201, 202, 204):
                return status, headers, body
            problem = self._problem(status, headers, body)
            if isinstance(problem, Missing) and missing_ok:
                return status, headers, body
            if status not in RETRY_STATUS:
                break
        assert problem is not None
        raise problem

    @staticmethod
    def _problem(status: int, headers: Mapping[str, str], body: bytes) -> StorageError:
        text = body[:4096].decode(errors="replace")
        code = _tag(text, "Code")
        region = headers.get("x-amz-bucket-region") or _tag(text, "Region")
        if region and status in (301, 307, 400):
            return StorageError(f"地域错误，应填写 {region}")
        if 300 <= status < 400:
            return StorageError("接口地址或地域错误，服务器要求换一个地址")
        if status == 404 and code != "NoSuchBucket":
            # 反向代理临时回的 404 没有错误代码，不能当成文件丢了
            if code:
                return Missing("存储桶里没有这个文件")
            return StorageError("存储桶返回 404，请检查接口地址")
        return StorageError(HINTS.get(code) or f"存储桶返回 {status} {code}".strip())

    async def _send(
        self, method: str, key: str, query: Mapping[str, str] | None, data: bytes
    ) -> tuple[int, Mapping[str, str], bytes]:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=TIMEOUT,
                auto_decompress=False,
                trust_env=True,
                skip_auto_headers=["Content-Type"],
            )
        pairs = sorted(
            (quote(k, safe="~"), quote(v, safe="~")) for k, v in (query or {}).items()
        )
        line = "&".join(f"{k}={v}" for k, v in pairs)
        url = f"{self._base}{self._path}/{key}"
        digest = hashlib.sha256(data).hexdigest() if data else EMPTY
        headers = sign(
            method,
            url,
            line,
            digest,
            region=self._region,
            access_key=self.settings.access_key,
            secret_key=self.settings.secret_key,
            now=datetime.now(UTC),
        )
        if data or method in ("PUT", "POST"):
            headers["Content-Length"] = str(len(data))
        async with self._session.request(
            method,
            URL(f"{url}?{line}" if line else url, encoded=True),
            headers={"Accept-Encoding": "identity", **headers},
            data=data or None,
            allow_redirects=False,
        ) as response:
            return response.status, response.headers, await response.read()


def sign(
    method: str,
    url: str,
    query: str,
    digest: str,
    *,
    region: str,
    access_key: str,
    secret_key: str,
    now: datetime,
) -> dict[str, str]:
    """AWS Signature V4。url 和 query 必须已经转义好，query 按名称排过序。"""
    parts = urlsplit(url)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    port = {"http": 80, "https": 443}[parts.scheme]
    host = parts.netloc
    if parts.port == port:
        host = host.removesuffix(f":{port}")
    sent = {"Host": host, "x-amz-content-sha256": digest, "x-amz-date": stamp}
    lowered = {key.lower(): value for key, value in sent.items()}
    names = ";".join(sorted(lowered))
    lines = "".join(f"{key}:{lowered[key]}\n" for key in sorted(lowered))
    request = "\n".join([method, parts.path or "/", query, lines, names, digest])
    scope = f"{stamp[:8]}/{region}/s3/aws4_request"
    text = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            stamp,
            scope,
            hashlib.sha256(request.encode()).hexdigest(),
        ]
    )
    key = f"AWS4{secret_key}".encode()
    for part in scope.split("/"):
        key = hmac.digest(key, part.encode(), "sha256")
    signature = hmac.digest(key, text.encode(), "sha256").hex()
    credential = f"Credential={access_key}/{scope}"
    return {
        **sent,
        "Authorization": f"AWS4-HMAC-SHA256 {credential},"
        f"SignedHeaders={names},Signature={signature}",
    }


def _tag(text: str, name: str) -> str:
    match = re.search(rf"<{name}>([^<]+)</{name}>", text)
    return match[1].strip() if match else ""


def _unescape(text: str) -> str:
    from xml.sax.saxutils import unescape

    return unescape(text)


def merge(old: S3Settings | None, values: Mapping[str, Any]) -> S3Settings:
    """页面提交的内容；密钥留空或没有改过时沿用已保存的，但只限同一个接口地址。"""
    data = dict(values)
    kept = [
        key
        for key in ("access_key", "secret_key")
        if not str(data.get(key) or "").strip()
        or (old and key == "access_key" and data[key] == mask(old.access_key))
    ]
    if kept and old:
        fresh = S3Settings.read({**data, **{k: getattr(old, k) for k in kept}})
        same = urlsplit(fresh.endpoint).netloc == urlsplit(old.endpoint).netloc
        if not same:
            # 否则改个地址就能把已保存的密钥发到别处
            raise CuaError("更换接口地址后，请重新填写 Access Key 和 Secret Key")
        return fresh
    return S3Settings.read(data)
