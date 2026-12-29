"""和沙盒里的小工具打交道：上传它、调用它、收发数据文件。"""

from __future__ import annotations

import gzip
import json
import shlex
import uuid
from pathlib import Path
from typing import Any

from .guest_agent import MARK
from .options import CuaError
from .systems import LINUX, System

AGENT = Path(__file__).with_name("guest_agent.py")
STEP_TIMEOUT = 600


class Channel:
    """执行命令和传文件的最小接口；各种沙盒和测试里各有一种实现。"""

    # 沙盒里是什么系统
    system: System = LINUX
    # 放临时文件的目录
    temp = "/tmp"
    # 要保存的目录，空为主目录
    root = ""
    # 这个目录里全是用户的文件；为假时，沙盒启动之前就有的算镜像自带的，不保存
    everything = False
    # 插件创建它的时间，早于它的才可能是镜像自带的；不知道时为空
    born: float | None = None

    async def prepare(self) -> None:
        """用之前先确定上面的目录。"""

    def guest(self, temp: Path) -> Guest:
        """开始一次保存或恢复。"""
        return Guest(self, temp)

    async def make(self, folder: str) -> None:
        """新建一个只有自己能进的目录。"""
        above = folder.rpartition("/")[0]
        if above != Channel.temp:
            await self.run(f"mkdir -p {above}", 20)
        await self.run(f"mkdir -m 700 {folder}", 20)

    async def drop(self, path: str) -> None:
        """删掉自己放的临时文件或目录。"""
        await self.run(f"rm -rf {path}", 20)

    async def install(self, folder: str) -> None:
        """把小工具放进去。"""
        await self.put(AGENT, f"{folder}/agent.py")

    async def call(self, folder: str, action: str, args: str, seconds: int) -> str:
        """运行小工具，args 是参数文件，返回它的输出。"""
        command = f"python3 {folder}/agent.py {action} {shlex.quote(args)}"
        return await self.run(command, seconds)

    async def run(self, command: str, timeout: int) -> str:
        """执行命令，返回标准输出；失败时抛出 CuaError。"""
        raise NotImplementedError

    async def put(self, local: Path, remote: str) -> None:
        raise NotImplementedError

    async def get(self, remote: str, local: Path) -> None:
        raise NotImplementedError

    async def settle(self) -> None:
        """最后一次保存之前，让还在运行的程序把内容写进文件。"""

    async def home(self) -> str:
        await self.prepare()
        return self.root or (await self.run('printf %s "$HOME"', 15)).strip()

    async def place(self, local: Path, remote: str) -> None:
        """放一个用户的文件，上级目录没有时新建。"""
        folder = shlex.quote(remote.rpartition("/")[0])
        await self.run(f"mkdir -p -- {folder}", 15)
        if self.temp == Channel.temp:
            return await self.put(local, remote)
        # 直接传的文件属于 root，沙盒里的用户改不了，所以先传到临时目录再复制
        part = f"{self.temp}/up-{uuid.uuid4().hex}"
        await self.run(f"mkdir -p {self.temp}", 15)
        try:
            await self.put(local, part)
            await self.run(f"cp -f -- {part} {shlex.quote(remote)}", 60)
        finally:
            await self.run(f"rm -f {part}", 15)


class Guest:
    """一次保存或恢复用的会话；临时文件都在自己的目录里，用完删除。"""

    def __init__(self, channel: Channel, temp: Path) -> None:
        self.channel = channel
        self.temp = Path(temp) / uuid.uuid4().hex
        self.remote = ""
        self._count = 0

    async def __aenter__(self) -> Guest:
        self.temp.mkdir(parents=True, mode=0o700)
        try:
            await self.channel.prepare()
            self.remote = f"{self.channel.temp}/.social-{uuid.uuid4().hex}"
            await self.channel.make(self.remote)
            await self.channel.install(self.remote)
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        import shutil

        shutil.rmtree(self.temp, ignore_errors=True)
        if not self.remote:
            return
        try:
            await self.channel.drop(self.remote)
        except CuaError:
            # 沙盒可能已经没了；留在 /tmp 里的不会被保存
            pass

    def path(self, name: str) -> str:
        return f"{self.remote}/{name}"

    async def send(self, name: str, content: Any) -> str:
        """把 JSON 或多行文字压缩后传进去，返回在沙盒里的路径。"""
        local = self.temp / name
        if isinstance(content, str):
            local.write_bytes(gzip.compress(content.encode(), 1))
        else:
            local.write_bytes(gzip.compress(json.dumps(content).encode(), 1))
        return await self.push(name)

    async def push(self, name: str) -> str:
        """把临时目录里的一个文件传进去，返回在沙盒里的路径。"""
        local = self.temp / name
        await self.channel.put(local, self.path(name))
        local.unlink()
        return self.path(name)

    async def discard(self, name: str) -> None:
        await self.channel.drop(self.path(name))

    async def fetch(self, name: str) -> Path:
        """取回一个文件，并删掉沙盒里的那份。"""
        local = self.temp / name
        await self.channel.get(self.path(name), local)
        await self.discard(name)
        return local

    async def call(self, action: str, **args: Any) -> dict[str, Any]:
        self._count += 1
        name = f"args-{self._count}.json"
        local = self.temp / name
        local.write_text(json.dumps(args), "utf-8")
        output = await self.channel.call(
            self.remote, action, await self.push(name), STEP_TIMEOUT
        )
        line = next(
            (x for x in reversed(output.splitlines()) if x.startswith(MARK)), ""
        )
        try:
            result = json.loads(line[len(MARK) :])
            if not isinstance(result, dict):
                raise ValueError
        except ValueError:
            text = "沙盒里的保存工具没有返回结果"
            if self.channel.system.python:
                text += "，镜像需要自带 python3"
            raise CuaError(text) from None
        if error := result.get("error"):
            raise CuaError(f"沙盒里的保存工具出错：{str(error)[:200]}")
        return result
