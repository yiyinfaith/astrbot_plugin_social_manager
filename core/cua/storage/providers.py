"""对象存储厂商的预设：接口地址的写法、地域示例和桶名放在哪里。"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

AUTO, VIRTUAL, PATH = "自动", "桶名在域名里", "桶名在路径里"
ADDRESSING = (AUTO, VIRTUAL, PATH)


@dataclass(frozen=True)
class Provider:
    label: str
    # {region} 会换成地域；没有 {region} 的要照着填写
    endpoint: str
    region: str
    addressing: str = VIRTUAL
    note: str = ""


PROVIDERS: dict[str, Provider] = {
    "aws": Provider("AWS S3", "https://s3.{region}.amazonaws.com", "us-east-1"),
    "r2": Provider(
        "Cloudflare R2",
        "https://账户ID.r2.cloudflarestorage.com",
        "auto",
        PATH,
        "把「账户ID」换成 R2 概览页上的 Account ID",
    ),
    "b2": Provider(
        "Backblaze B2", "https://s3.{region}.backblazeb2.com", "us-west-004"
    ),
    "wasabi": Provider("Wasabi", "https://s3.{region}.wasabisys.com", "us-east-1"),
    "spaces": Provider(
        "DigitalOcean Spaces", "https://{region}.digitaloceanspaces.com", "nyc3"
    ),
    "minio": Provider(
        "MinIO",
        "http://127.0.0.1:9000",
        "us-east-1",
        PATH,
        "填自己部署的地址；没有改过地域时用 us-east-1",
    ),
    "oss": Provider(
        "阿里云 OSS", "https://s3.oss-{region}.aliyuncs.com", "cn-hangzhou"
    ),
    "cos": Provider(
        "腾讯云 COS",
        "https://cos.{region}.myqcloud.com",
        "ap-guangzhou",
        note="桶名要带上 APPID，如 files-1250000000",
    ),
    "obs": Provider(
        "华为云 OBS", "https://obs.{region}.myhuaweicloud.com", "cn-north-4"
    ),
    "bos": Provider("百度云 BOS", "https://s3.{region}.bcebos.com", "bj"),
    "kodo": Provider(
        "七牛云 Kodo",
        "https://s3.{region}.qiniucs.com",
        "cn-east-1",
        note="桶名填空间详情里的「S3 空间名」",
    ),
    "tos": Provider("火山引擎 TOS", "https://tos-s3-{region}.volces.com", "cn-beijing"),
    "jd": Provider("京东云 OSS", "https://s3.{region}.jdcloud-oss.com", "cn-north-1"),
    "us3": Provider("UCloud US3", "https://s3-{region}.ufileos.com", "cn-bj"),
    "custom": Provider(
        "其他（自定义）",
        "https://",
        "",
        AUTO,
        "填写兼容 S3 的接口地址；地域留空时从地址里识别",
    ),
}

# 从接口地址里认出地域；认不出时用 us-east-1，多数自建服务都接受
_REGIONS = (
    r"oss-([a-z0-9-]+?)(?:-internal)?\.aliyuncs\.com",
    r"cos\.([a-z0-9-]+)\.(?:myqcloud|tencentcos)\.",
    r"obs\.([a-z0-9-]+)\.myhuaweicloud\.",
    r"tos-s3-([a-z0-9-]+)\.",
    r"s3-([a-z0-9-]+)\.ufileos\.com",
    r"s3\.([a-z]+)\.bcebos\.com",
    r"(?:^|\.)([a-z0-9]+)\.digitaloceanspaces\.com",
    r"(?:^|\.)s3[.-](?:dualstack\.)?([a-z]+-[a-z0-9-]+)\.[a-z0-9-]+\.[a-z]",
)
_AUTO_REGION = ("r2.cloudflarestorage.com", "storage.googleapis.com")


def region_of(host: str) -> str:
    for pattern in _REGIONS:
        if match := re.search(pattern, host):
            return match[1]
    return "auto" if host.endswith(_AUTO_REGION) else "us-east-1"


def in_path(endpoint: str, bucket: str, addressing: str) -> bool:
    """桶名要不要放在路径里；自建服务一般没有配置泛域名，带点的桶名过不了证书检查。"""
    if addressing != AUTO:
        return addressing == PATH
    parts = urlsplit(endpoint)
    host = parts.hostname or ""
    if parts.path.strip("/") or "." in bucket:
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return "." not in host or parts.port not in (None, 80, 443)
