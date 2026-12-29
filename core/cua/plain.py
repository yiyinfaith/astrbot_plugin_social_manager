"""没有 python3 的沙盒（Android）：在插件这边完成小工具的工作。

沙盒里只用系统自带的 find、stat 和 tar 列出、打包和解开文件。参数和结果的格式与
guest_agent.py 相同，保存和恢复的流程不用区分。
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import shlex
import shutil
import tarfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .guest import STEP_TIMEOUT, Channel, Guest
from .guest_agent import Rules
from .options import CuaError

# find 的输出最多多大
LISTING_MAX = 256 * 1024 * 1024
# 存储断开时的错误
BROKEN = "not connected\\|I/O error\\|input/output error\\|stale"
KINDS = {"directory": "d", "symbolic link": "l"}


def _nano(text: str) -> int:
    """「2026-12-29 20:17:01.123456789 +0800」-> 纳秒。"""
    day, clock, zone = text.split(" ")
    clock, _, rest = clock.partition(".")
    whole = datetime.strptime(f"{day} {clock} {zone}", "%Y-%m-%d %H:%M:%S %z")
    return int(whole.timestamp()) * 10**9 + int(rest.ljust(9, "0")[:9] or 0)


def _zip(path: Path, content: str) -> None:
    path.write_bytes(gzip.compress(content.encode("ascii"), 1))


class PlainGuest(Guest):
    """send、push、fetch 只在插件的临时目录里进行，真正传进传出的是 tar。"""

    def __init__(self, channel: Channel, temp: Path) -> None:
        super().__init__(channel, temp)
        # 已经取回来的文件：路径 -> 本机的位置和当时的状态
        self._taken: dict[str, tuple[Path, list[int]]] = {}
        # 上次列出来的状态：路径 -> [大小, 修改时间, 状态时间]
        self._stats: dict[str, list[int]] = {}
        # 正在写回的大文件
        self._parts: dict[str, Path] = {}

    def path(self, name: str) -> str:
        return str(self.temp / name)

    async def push(self, name: str) -> str:
        return self.path(name)

    async def discard(self, name: str) -> None:
        (self.temp / name).unlink(missing_ok=True)

    async def fetch(self, name: str) -> Path:
        return self.temp / name

    async def call(self, action: str, **args: Any) -> dict[str, Any]:
        return await getattr(self, f"_{action}")(args)

    async def _shell(self, command: str) -> str:
        return await self.channel.run(command, STEP_TIMEOUT)

    async def _exchange(self, name: str) -> tuple[Path, str]:
        """(本机的位置, 沙盒里的位置)"""
        self._count += 1
        name = f"{name}-{self._count}"
        return self.temp / name, f"{self.remote}/{name}"

    # ---------- 列出 ----------

    async def _list(self, find: str) -> list[list[Any]]:
        """[路径, 类型, 权限, 大小, 修改时间, 状态时间]，路径从根目录算起。"""
        local, remote = await self._exchange("list")
        root = self.channel.root
        # 共享存储里的文件名不会有换行
        shape = "%F|%a|%s|%y|%z|%n"
        failed = f"{remote}-errors"
        # 没有权限的目录会报错，不影响其他的；存储中途断开时，列出来的不全，不能用
        await self._shell(
            f"cd {shlex.quote(root)} || exit 1;"
            f" {find} -exec stat -c {shlex.quote(shape)} {{}} + > {remote} 2> {failed};"
            f" ! grep -iq {shlex.quote(BROKEN)} {failed} && ls . > /dev/null"
        )
        await self.channel.get(remote, local)
        await self.channel.drop(f"{remote} {failed}")
        if local.stat().st_size > LISTING_MAX:
            raise CuaError("沙盒里的文件太多")
        text = await asyncio.to_thread(local.read_text, "utf-8", "surrogateescape")
        local.unlink()
        rows = []
        for line in text.splitlines():
            kind, _, rest = line.partition("|")
            fields = rest.split("|", 4)
            if len(fields) != 5:
                continue
            mode, size, written, changed, path = fields
            kind = KINDS.get(kind) or ("f" if kind.startswith("regular") else "")
            path = path.removeprefix("./")
            if not kind or path in ("", "."):
                continue
            try:
                times = _nano(written), _nano(changed)
                rows.append([path, kind, int(mode, 8) & 0o7777, int(size), *times])
            except ValueError:
                raise CuaError("沙盒返回的文件信息格式错误") from None
        return rows

    async def _scan(self, args: dict[str, Any]) -> dict[str, Any]:
        rules = Rules(args["exclude"], args.get("only"))
        rows = await self._list("find . -mindepth 1")
        self._stats = {x[0]: x[3:] for x in rows if x[1] == "f"}
        skipped: set[str] = set()
        lines = []
        for path, kind, mode, size, written, changed in sorted(rows):
            folder = path.rpartition("/")[0]
            if folder in skipped or rules.match(path.split("/")):
                skipped.add(path)
                continue
            if kind == "l":
                continue
            size = size if kind == "f" else 0
            lines.append(json.dumps([path, kind, mode, written, changed, size, ""]))
        if len(lines) > args["limit"]:
            raise CuaError("沙盒里的文件太多")
        _zip(Path(args["out"]), "".join(f"{x}\n" for x in lines))
        return {"root": self.channel.root, "count": len(lines), "errors": []}

    # ---------- 取出 ----------

    async def _take(self, paths: list[str]) -> None:
        """把这些文件整个取回来；大文件分几批保存时只取一次。"""
        names, listed = await self._exchange("names")
        pack, packed = await self._exchange("pack")
        names.write_bytes(b"".join(x.encode() + b"\0" for x in paths))
        await self.channel.put(names, listed)
        names.unlink()
        root = shlex.quote(self.channel.root)
        try:
            # 有文件读不出来时 tar 会返回错误，其余的照样打包
            await self._shell(
                f"cd {root} || exit 1; tar -c --null -T {listed} -f {packed} 2>/dev/null;"
                f" [ -f {packed} ]"
            )
            await self.channel.get(packed, pack)
        finally:
            await self.channel.drop(f"{listed} {packed}")
        after = {
            x[0]: x[3:] for x in await self._list("find . -mindepth 1") if x[1] == "f"
        }

        def split() -> None:
            wanted = set(paths)
            with tarfile.open(pack) as tar:
                for item in tar:
                    path = item.name.removeprefix("./")
                    if path not in wanted or not item.isreg():
                        continue
                    wanted.discard(path)
                    local = self.temp / f"file-{len(self._taken)}"
                    with tar.extractfile(item) as source, local.open("wb") as out:
                        shutil.copyfileobj(source, out, 1024 * 1024)
                    # 前后两次列出来的不同，说明打包时正在变
                    stat = self._stats.get(path)
                    if stat is None or stat != after.get(path):
                        stat = [local.stat().st_size, 0, 0]
                    self._taken[path] = local, stat

        try:
            await asyncio.to_thread(split)
        except (tarfile.TarError, OSError) as exc:
            raise CuaError(f"沙盒里的文件打包失败：{exc}") from exc
        finally:
            pack.unlink(missing_ok=True)
        self._stats.update(after)

    async def _pack(self, args: dict[str, Any]) -> dict[str, Any]:
        items, chunk = args["items"], args["chunk"]
        if missing := list({x[0] for x in items if x[0] not in self._taken}):
            await self._take(missing)

        def work() -> int:
            known = set(
                gzip.decompress(Path(args["known"]).read_bytes()).decode().split()
            )
            files, blobs, offset = [], [], 0
            with open(args["out"], "wb") as out:
                for path, first, count in items:
                    row: dict[str, Any] = {"path": path, "first": first, "chunks": []}
                    files.append(row)
                    if path not in self._taken:
                        row["error"] = "无法读取"
                        continue
                    local, row["stat"] = self._taken[path]
                    with local.open("rb") as file:
                        file.seek(first * chunk)
                        for _ in range(count):
                            data = file.read(chunk)
                            if not data:
                                break
                            digest = hashlib.sha256(data).hexdigest()
                            row["chunks"].append([digest, len(data)])
                            if digest not in known:
                                known.add(digest)
                                out.write(data)
                                blobs.append([digest, offset, len(data)])
                                offset += len(data)
                        done = not file.read(1)
                    if done:
                        # 读完了；再要时重新取，内容可能已经变了
                        del self._taken[path]
                        local.unlink()
            _zip(Path(args["index"]), json.dumps({"files": files, "blobs": blobs}))
            return offset

        return {"size": await asyncio.to_thread(work)}

    # ---------- 写回 ----------

    async def _unpack(self, args: dict[str, Any]) -> dict[str, Any]:
        pack, packed = await self._exchange("pack")

        def build() -> tuple[list[str], list[str]]:
            items = json.loads(gzip.decompress(Path(args["index"]).read_bytes()))
            folders, files = [], []
            data = open(args["data"], "rb") if args["data"] else io.BytesIO()
            with data, tarfile.open(pack, "w", format=tarfile.PAX_FORMAT) as tar:
                for path, kind, mode, mtime, _, size, parts, last in items:
                    info = tarfile.TarInfo(f"./{path}")
                    info.mode, info.mtime = mode, mtime // 10**9
                    if kind == "d":
                        info.type = tarfile.DIRTYPE
                        folders.append(path)
                        tar.addfile(info)
                    if kind != "f":
                        continue
                    local = self._parts.setdefault(
                        path, self.temp / f"part-{len(self._parts)}"
                    )
                    with local.open("r+b" if local.exists() else "w+b") as out:
                        for where, offset, length in parts:
                            data.seek(offset)
                            out.seek(where)
                            out.write(data.read(length))
                        if last:
                            out.truncate(size)
                            out.seek(0)
                            info.size = size
                            files.append(path)
                            tar.addfile(info, out)
                    if last:
                        local.unlink()
            return folders, files

        folders, files = await asyncio.to_thread(build)
        names, listed = await self._exchange("names")
        above = {x[:i] for x in files + folders for i, c in enumerate(x) if c == "/"}
        # 该是目录的地方是文件，或者反过来时，先删掉
        lines = [f"d {x}" for x in sorted(above | set(folders))]
        lines += [f"f {x}" for x in files]
        names.write_text("".join(f"{x}\n" for x in lines), "utf-8", newline="\n")
        await self.channel.put(names, listed)
        await self.channel.put(pack, packed)
        names.unlink()
        pack.unlink()
        try:
            await self._shell(
                f"cd {shlex.quote(self.channel.root)} || exit 1; while IFS= read -r x; do"
                ' p="./${x#??}"; case "$x" in'
                ' d*) [ -e "$p" ] && [ ! -d "$p" ] && rm -f "$p";;'
                ' *) [ -d "$p" ] && rm -rf "$p";; esac; done'
                f" < {listed}; tar -xo -f {packed}"
            )
        finally:
            await self.channel.drop(f"{listed} {packed}")
        return {}

    async def _seal(self, args: dict[str, Any]) -> dict[str, Any]:
        """目录的时间在共享存储里改不了；只返回写回的文件现在的状态。"""
        items = json.loads(gzip.decompress(Path(args["index"]).read_bytes()))
        wanted = set(items["paths"])
        rows = [
            [x[0], x[5]]
            for x in await self._list("find . -mindepth 1")
            if x[0] in wanted
        ]
        _zip(Path(args["out"]), json.dumps(rows))
        return {}

    async def _quiesce(self, args: dict[str, Any]) -> dict[str, Any]:
        await self._shell("sync")
        return {"left": 0, "at": int(time.time())}
