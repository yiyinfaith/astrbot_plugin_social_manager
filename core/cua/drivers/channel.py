"""在 CUA 的沙盒里执行命令和传文件。"""

from __future__ import annotations

import hashlib
import importlib
import re
import uuid
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import Any

from astrbot.api import logger

from ..options import CuaError
from ..systems import MACOS, WINDOWS
from .base import ShellChannel, brief
from .plain import scratch

AGENT = Path(__file__).parent.parent / "guest_agent.cs"
POWERSHELL = ("-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command")
# 不显示进度条，输入和输出都用 UTF-8
BEFORE = (
    "$ProgressPreference = 'SilentlyContinue'; $OutputEncoding ="
    " [Console]::OutputEncoding = New-Object Text.UTF8Encoding $false\n"
)
# PowerShell 自己只会返回 0 和 1
AFTER = "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE } else { exit 1 } }"
# Windows 的命令行最多 32767 个字
COMMAND_MAX = 30000
# 搜索最多返回多少行，和 AstrBot 在 Linux 沙盒里的每行长度限制
SEARCH_LINES = 2000
SEARCH_COLUMNS = 1000
SEARCH_SECONDS = 40


class CuaChannel(ShellChannel):
    async def _client(self) -> Any:
        """CUA 自带的文件传输，比逐块写快很多；镜像不支持时为空。"""
        try:
            client = await self.booter._runtime.sandbox.spacesd()
        except Exception:
            return None
        return client if hasattr(client, "upload_file") else None

    async def put(self, local: Path, remote: str) -> None:
        if not (client := await self._client()):
            return await super().put(local, remote)
        try:
            await client.upload_file(str(local), remote, None)
        except Exception as exc:
            raise CuaError(f"往沙盒传文件失败：{brief(exc)}") from exc

    async def get(self, remote: str, local: Path) -> None:
        if not (client := await self._client()):
            return await super().get(remote, local)
        try:
            await client.download_file(remote, str(local))
        except Exception as exc:
            raise CuaError(f"从沙盒取文件失败：{brief(exc)}") from exc


class MacChannel(CuaChannel):
    system = MACOS


def quoted(text: str) -> str:
    """PowerShell 的单引号字符串。"""
    return "'" + text.replace("'", "''") + "'"


class WindowsShell:
    """代替官方的：它在 Windows 里仍然用 /bin/sh，什么都执行不了。

    AstrBot 告诉大模型 Windows 里用的是 PowerShell，所以交给 PowerShell 执行。
    """

    def __init__(self, channel: WindowsChannel) -> None:
        self._channel = channel

    async def run(
        self,
        command: str,
        timeout: int = 30,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> Any:
        if len(command) > COMMAND_MAX:
            raise CuaError("命令太长，请先写成文件再执行")
        if re.fullmatch(r"echo [\w-]+", command):
            # AstrBot 检查沙盒有没有响应时用的；PowerShell 启动慢，会超时
            program, args = "cmd.exe", ("/d", "/c", command)
        else:
            program, args = "powershell.exe", (*POWERSHELL, BEFORE + command + AFTER)
        return await self._channel.execute(
            program, *args, seconds=timeout, cwd=cwd, env=env
        )


class WindowsPython:
    """官方的用 python3 这个名称，Windows 里没有。"""

    def __init__(self, channel: WindowsChannel) -> None:
        self._channel = channel

    async def exec(
        self,
        code: str,
        kernel_id: str | None = None,
        timeout: int = 30,
        silent: bool = False,
    ) -> dict[str, Any]:
        channel = self._channel
        await channel.prepare()
        remote = f"{channel.temp}/social-{uuid.uuid4().hex}.py"
        async with scratch() as folder:
            (local := folder / "code").write_text(code, "utf-8", newline="\n")
            await channel.put(local, remote)
        try:
            # 从标准输入读代码的话，代码里就不能再读输入了
            start = f"p={remote!r}; c=open(p, encoding='utf-8').read(); exec(compile(c"
            result = await channel.execute(
                *("python.exe", "-X", "utf8", "-c", f"{start}, 'code', 'exec'))"),
                seconds=timeout,
            )
        finally:
            await channel.drop(remote)
        text, error = "" if silent else result.stdout, result.stderr
        return {
            "success": not (error if silent else result.returncode),
            "data": {"output": {"text": text, "images": []}, "error": error},
            "output": text,
            "error": error,
        }


class WindowsChannel(CuaChannel):
    """命令和文件都直接交给 CUA 在沙盒里的服务；路径在插件里都用正斜杠。"""

    system = WINDOWS
    windows = "C:/Windows"
    tool = ""

    async def _need(self) -> Any:
        if client := await self._client():
            return client
        raise CuaError("沙盒没有响应")

    async def execute(
        self,
        program: str,
        *args: str,
        seconds: float,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        encoding: str = "utf-8",
    ) -> Any:
        """直接运行一个程序，不经过命令行；返回的格式和官方的命令组件相同。"""
        client = await self._need()
        command = importlib.import_module("cua").SpacesdCommand(
            program=program,
            args=list(args),
            cwd=cwd,
            env=dict(env or {}),
            timeout_ms=int(seconds * 1000),
        )
        done = await client.run(command)
        code = done.exit.code
        if code is None:
            code = 0 if done.exit.success else -1
        error = bytes(done.stderr or b"").decode(encoding, "replace")
        if done.exit.timed_out:
            error += f"\n命令超过 {int(seconds)} 秒，已经结束"
        return SimpleNamespace(
            stdout=bytes(done.stdout or b"").decode(encoding, "replace"),
            stderr=(error or done.exit.error or "").lstrip("\n"),
            returncode=code,
        )

    async def _tool(self, program: str, *args: str, seconds: float, **options) -> str:
        try:
            done = await self.execute(program, *args, seconds=seconds, **options)
        except CuaError:
            raise
        except Exception as exc:
            raise CuaError(f"沙盒没有响应：{brief(exc)}") from exc
        if done.returncode:
            detail = (done.stderr or done.stdout).strip()[:200]
            raise CuaError(f"沙盒里的命令失败（{done.returncode}）：{detail}")
        return done.stdout

    async def prepare(self) -> None:
        if self.root:
            return
        # 加上 /u，用户名是中文时也不会乱码
        text = await self._tool(
            *("cmd.exe", "/u", "/d", "/c", "echo %USERPROFILE%&echo %SystemRoot%"),
            seconds=30,
            encoding="utf-16-le",
        )
        found = [x.strip().replace("\\", "/") for x in text.split("\n") if x.strip()]
        if len(found) != 2 or not all(PureWindowsPath(x).is_absolute() for x in found):
            raise CuaError("找不到沙盒里的用户目录")
        self.root, self.windows = found
        # 不在保存的范围里
        self.temp = f"{self.root}/AppData/Local/Temp"

    def full(self, path: str) -> str:
        path = path.replace("\\", "/")
        return path if PureWindowsPath(path).drive else f"{self.root}/{path}"

    async def make(self, folder: str) -> None:
        try:
            await (await self._need()).make_dir(folder)
        except CuaError:
            raise
        except Exception as exc:
            raise CuaError(f"沙盒里不能新建目录：{brief(exc)}") from exc

    async def drop(self, path: str) -> None:
        try:
            await (await self._need()).remove(path, True)
        except CuaError:
            raise
        except Exception as exc:
            if "not found" not in str(exc).lower():
                raise CuaError(f"沙盒里的临时文件删不掉：{brief(exc)}") from exc

    async def install(self, folder: str) -> None:
        """用系统自带的 .NET Framework 编译小工具；每个沙盒只编译一次。"""
        mark = hashlib.sha256(AGENT.read_bytes()).hexdigest()[:12]
        self.tool = f"{self.temp}/social-agent-{mark}.exe"
        client = await self._need()
        try:
            await client.stat(self.tool)
            return
        except Exception as exc:
            logger.debug("[社交] 还没有编译保存工具：%s", brief(exc))
        await self.put(AGENT, f"{folder}/agent.cs")
        # 斜杠开头的会当成选项
        folder = folder.replace("/", "\\")
        await self._tool(
            f"{self.windows}/Microsoft.NET/Framework64/v4.0.30319/csc.exe",
            *("/nologo", "/codepage:65001", "/optimize"),
            "/r:System.Web.Extensions.dll",
            f"/out:{folder}\\agent.exe",
            f"{folder}\\agent.cs",
            seconds=180,
        )
        # 编译好了再放过去，同时有两个在编译也没有关系
        source, target = f"{folder}\\agent.exe", self.tool.replace("/", "\\")
        await self._tool(
            "cmd.exe", "/d", "/c", "move", "/y", source, target, seconds=30
        )

    async def call(self, folder: str, action: str, args: str, seconds: int) -> str:
        return await self._tool(self.tool, action, args, seconds=seconds)

    async def wipe(self) -> None:
        """虚拟机删掉以后什么都不会留下。"""

    async def place(self, local: Path, remote: str) -> None:
        remote = self.full(remote)
        await self.make(remote.rpartition("/")[0])
        await self.put(local, remote)

    async def names(self, folder: str) -> list[str]:
        try:
            found = await (await self._need()).list_dir(folder, 1)
        except CuaError:
            raise
        except Exception as exc:
            raise CuaError(f"打不开 {folder}：{brief(exc)}") from exc
        paths = [x.path.replace("\\", "/").rstrip("/") for x in found]
        # 结果里有的包括文件夹自己
        inner = [x for x in paths if x.casefold() != folder.casefold()]
        return sorted(x.rpartition("/")[2] for x in inner)

    async def size(self, path: str) -> int:
        await self.prepare()
        try:
            found = await (await self._need()).stat(self.full(path))
        except CuaError:
            raise
        except Exception as exc:
            raise CuaError(f"没有文件 {path}") from exc
        if found.kind == "directory":
            raise CuaError(f"{path} 是文件夹")
        return int(found.size)

    async def fetch(self, remote: str, local: str) -> None:
        await self.prepare()
        await super().fetch(self.full(remote), local)

    async def console(self, command: str, cwd: str, mark: str, limit: int) -> str:
        await self.prepare()
        return (
            f"Set-Location -LiteralPath {quoted(self.root)}\n"
            f"Set-Location -LiteralPath {quoted(cwd)} -ErrorAction SilentlyContinue\n"
            f"{command}\n"
            "$code = if ($?) { 0 } elseif ($LASTEXITCODE) { $LASTEXITCODE } else { 1 }\n"
            f'[Console]::Out.Write("`n{mark}" + (Get-Location).Path + "`n")\n'
            "exit $code"
        )


class WindowsFiles:
    """传文件和列出、删除；没有写盘符的路径从用户目录算起。"""

    def __init__(self, channel: WindowsChannel) -> None:
        self._channel = channel

    async def upload(self, local: str, remote: str) -> None:
        await self._channel.prepare()
        await self._channel.place(Path(local), remote)

    async def write_text(self, path: str, content: str) -> None:
        async with scratch() as folder:
            (local := folder / "file").write_bytes(content.encode())
            await self.upload(str(local), path)

    async def read_text(self, path: str) -> str:
        async with scratch() as folder:
            await self._channel.fetch(path, str(local := folder / "file"))
            return local.read_bytes().decode("utf-8")

    async def list_dir(self, path: str) -> list[str]:
        await self._channel.prepare()
        path = self._channel.full(path).rstrip("/")
        return await self._channel.names(path)

    async def delete(self, path: str) -> None:
        await self._channel.prepare()
        await self._channel.drop(self._channel.full(path))


class WindowsKeyboard:
    """官方的按下大写字母和符号时，打出来的是没有按 Shift 的。"""

    def __init__(self, original: Any) -> None:
        self._original = original

    def __getattr__(self, name: str) -> Any:
        return getattr(self._original, name)

    async def keypress(self, keys: list[str] | str) -> None:
        keys = [keys] if isinstance(keys, str) else list(keys)
        if len(keys) == 1 and re.fullmatch(r"[^a-z0-9]", keys[0]):
            return await self._original.type(keys[0])
        await self._original.keypress(keys)


class WindowsSearch:
    """代替官方文件组件里靠 grep 完成的搜索。"""

    def __init__(self, channel: WindowsChannel, original: Any) -> None:
        self._channel = channel
        self._original = original

    def __getattr__(self, name: str) -> Any:
        return getattr(self._original, name)

    async def search_files(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        after_context: int | None = None,
        before_context: int | None = None,
    ) -> dict[str, Any]:
        channel = self._channel
        try:
            await channel.prepare()
            async with scratch() as folder, channel.guest(folder) as guest:
                done = await guest.call(
                    "search",
                    root=channel.full(path) if path else channel.root,
                    pattern=pattern,
                    glob=glob or "*",
                    before=int(before_context or 0),
                    after=int(after_context or 0),
                    limit=SEARCH_LINES,
                    columns=SEARCH_COLUMNS,
                    wait=SEARCH_SECONDS,
                    out=guest.path("found"),
                )
                found = await guest.fetch("found")
                text = found.read_text("utf-8", "replace")
        except CuaError as exc:
            return {"success": False, "content": "", "error": str(exc)}
        if done["late"]:
            text += "（文件太多，只搜索了一部分，请换成更小的范围）\n"
        return {"success": True, "content": text}
