"""群文件的查看、上传和删除。目前只有 OneBot 协议端提供这类接口。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import TYPE_CHECKING, Any

from astrbot.api.message_components import File, Image, Record, Video

from ..platforms.base import OpError, ensure_public, is_http, to_int

if TYPE_CHECKING:
    from ..app import App, Call

_EXT = {Image: ".jpg", Video: ".mp4", Record: ".wav"}


def folder_name(row: dict[str, Any]) -> str:
    return str(row.get("folder_name") or row.get("name") or "")


def file_name(row: dict[str, Any]) -> str:
    return str(row.get("file_name") or row.get("name") or "")


def pick(rows: list[dict], name: str, label: Any) -> dict | None:
    return next((r for r in rows if label(r) == name), None)


class FileService:
    def __init__(self, app: App) -> None:
        self.app = app

    def handlers(self) -> dict[str, Any]:
        return {
            "file_view": self.cmd_view,
            "file_upload": self.cmd_upload,
            "file_delete": self.cmd_delete,
        }

    @staticmethod
    def _by_index(
        folders: list[dict], files: list[dict], text: str
    ) -> tuple[dict | None, dict | None]:
        """按列表里显示的序号查找：文件夹在前，文件在后。"""
        if not text.isdigit() or int(text) < 1:
            return None, None
        index = int(text) - 1
        if index < len(folders):
            return folders[index], None
        index -= len(folders)
        return None, files[index] if index < len(files) else None

    async def locate(self, call: Call, path: str) -> tuple[dict | None, dict | None]:
        """解析「名称或序号」「文件夹/文件」，返回 (文件夹, 文件)。

        名称优先于序号，这样名字本身是数字的文件也能用名字找到。
        """
        folders, files = await call.ops.list_files(call.ctx)
        head, _, tail = path.partition("/")
        head, tail = head.strip(), tail.strip()
        folder = pick(folders, head, folder_name)
        if not tail:
            if folder:
                return folder, None
            if file := pick(files, head, file_name):
                return None, file
            return self._by_index(folders, files, head)
        folder = folder or self._by_index(folders, [], head)[0]
        if folder is None:
            return None, None
        subs, files = await call.ops.list_files(call.ctx, str(folder["folder_id"]))
        file = pick(files, tail, file_name) or self._by_index(subs, files, tail)[1]
        return folder, file

    @staticmethod
    def listing(title: str, folders: list[dict], files: list[dict]) -> str:
        lines = [title]
        for index, row in enumerate(folders, 1):
            lines.append(f"{index}. 📁 {folder_name(row)}")
        for index, row in enumerate(files, len(folders) + 1):
            lines.append(f"{index}. 📄 {file_name(row)}")
        if len(lines) == 1:
            lines.append("（空）")
        return "\n".join(lines)

    @staticmethod
    def detail(row: dict[str, Any]) -> str:
        def moment(value: Any) -> str:
            return datetime.fromtimestamp(to_int(value)).strftime("%Y-%m-%d %H:%M")

        size = to_int(row.get("file_size") or row.get("size"))
        if size < 1 << 20:
            shown = f"{size / 1024:.1f} KB"
        else:
            shown = f"{size / (1 << 20):.1f} MB"
        uploader = row.get("uploader_name") or "未知"
        lines = [
            f"📄 {file_name(row)}",
            f"大小：{shown}",
            f"上传者：{uploader}（{row.get('uploader', '未知')}）",
            f"下载次数：{row.get('download_times', '未知')}",
        ]
        if row.get("upload_time"):
            lines.append(f"上传时间：{moment(row['upload_time'])}")
        dead = row.get("dead_time")
        lines.append(f"过期时间：{moment(dead) if dead else '永久有效'}")
        return "\n".join(lines)

    async def view(self, call: Call, path: str) -> str:
        path = path.strip().strip("/")
        if not path:
            return self.listing("【群文件】", *await call.ops.list_files(call.ctx))
        folder, file = await self.locate(call, path)
        if file:
            return self.detail(file)
        if folder and "/" not in path:
            rows = await call.ops.list_files(call.ctx, str(folder["folder_id"]))
            return self.listing(f"【{folder_name(folder)}】", *rows)
        return f"没有找到「{path}」"

    async def delete(self, call: Call, path: str) -> str:
        path = path.strip().strip("/")
        if not path:
            return f"用法：删除群文件 {call.command.usage}"
        folder, file = await self.locate(call, path)
        if file:
            await call.ops.delete_file(call.ctx, file)
            return f"已删除文件「{file_name(file)}」"
        if folder and "/" not in path:
            await call.ops.delete_folder(call.ctx, str(folder["folder_id"]))
            return f"已删除文件夹「{folder_name(folder)}」"
        return f"没有找到「{path}」"

    async def _folder_id(self, call: Call, name: str) -> str:
        """取文件夹 ID，不存在时先创建。"""
        for attempt in range(2):
            folders, _ = await call.ops.list_files(call.ctx)
            if folder := pick(folders, name, folder_name):
                return str(folder["folder_id"])
            if attempt == 0:
                await call.ops.make_folder(call.ctx, name)
        raise OpError(f"创建文件夹「{name}」失败")

    async def upload(self, call: Call, path: str, source: str, name: str) -> str:
        """上传到群文件；path 为「文件夹/文件名」「文件名」或「文件夹/」。"""
        head, _, tail = path.strip().rpartition("/")
        target = (tail or name).strip()
        if not target:
            return f"用法：上传群文件 {call.command.usage}"
        if "." not in target and "." in name:
            target += name[name.rindex(".") :]
        folder = re.sub(r'[\\/:*?"<>|]', "", head)[:30]
        folder_id = await self._folder_id(call, folder) if folder else ""
        await call.ops.upload_file(call.ctx, source, target, folder_id)
        return f"已上传「{f'{folder}/' if folder else ''}{target}」"

    @staticmethod
    async def _attachment(call: Call) -> tuple[str, str]:
        """取引用消息（优先）或本条消息里的文件，返回 (来源, 文件名)。"""
        chain = list(call.quote.chain) if call.quote else []
        chain += call.event.get_messages()
        for seg in chain:
            if isinstance(seg, File):
                return str(seg.url or await seg.get_file() or ""), str(seg.name or "")
            for kind, ext in _EXT.items():
                if not isinstance(seg, kind):
                    continue
                source = str(getattr(seg, "url", "") or seg.file or "")
                if not is_http(source):
                    source = await seg.convert_to_file_path()
                return source, f"{datetime.now():%Y%m%d_%H%M%S}{ext}"
        return "", ""

    # ---------- 指令与工具 ----------

    async def cmd_view(self, call: Call) -> str:
        return await self.view(call, call.args)

    async def cmd_delete(self, call: Call) -> str:
        return await self.delete(call, call.args)

    async def cmd_upload(self, call: Call) -> str:
        source, name = await self._attachment(call)
        if not source:
            return "请引用要上传的文件、图片或视频"
        return await self.upload(call, call.args, source, name)

    async def tool_upload(self, call: Call, url: str, path: str) -> str:
        """供大模型调用：只接受公网链接，不能读取服务器上的文件。"""
        if not is_http(url):
            return "只支持 http(s) 链接"
        await ensure_public(url)
        name = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1][:80]
        return await self.upload(call, path, url, name)
