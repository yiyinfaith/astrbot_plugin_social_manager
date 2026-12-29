"""沙盒的文件保存：增量、去重、配额、恢复、加密、存储桶和垃圾回收。"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, unquote

import pytest
from aiohttp import web
from conftest import PACKAGE

blobs = importlib.import_module(f"{PACKAGE}.core.cua.blobs")
database = importlib.import_module(f"{PACKAGE}.core.cua.database")
guests = importlib.import_module(f"{PACKAGE}.core.cua.guest")
options = importlib.import_module(f"{PACKAGE}.core.cua.options")
persistence = importlib.import_module(f"{PACKAGE}.core.cua.persistence")
s3 = importlib.import_module(f"{PACKAGE}.core.cua.storage.s3")
base = importlib.import_module(f"{PACKAGE}.core.cua.storage.base")
providers = importlib.import_module(f"{PACKAGE}.core.cua.storage.providers")
vaults = importlib.import_module(f"{PACKAGE}.core.cua.vault")

GIB, CHUNK = options.GIB, options.CHUNK
CuaError = options.CuaError


class HostChannel(guests.Channel):
    """把本机的一个目录当成沙盒，用本机的 Python 跑沙盒里的小工具。"""

    def __init__(self, root: Path) -> None:
        self.home = root / "home"
        self.box = root / "box"
        self.home.mkdir(parents=True)
        self.box.mkdir()
        self.uploaded = self.downloaded = 0
        self.fail: str = ""
        self.hook = None

    def _map(self, remote: str) -> Path:
        return self.box / remote.lstrip("/").replace("/", os.sep)

    async def run(self, command: str, timeout: int) -> str:
        return await asyncio.to_thread(self._run, command)

    def _run(self, command: str) -> str:
        words = shlex.split(command)
        if words[0] == "mkdir":
            self._map(words[-1]).mkdir(parents=True)
        elif words[0] == "rm":
            path = self._map(words[-1])
            shutil.rmtree(path, ignore_errors=True)
            path.unlink(missing_ok=True) if path.is_file() else None
        else:
            assert words[0] == "python3"
            if self.fail and words[2] == self.fail:
                raise CuaError("沙盒没有响应")
            if self.hook:
                self.hook(words[2])
            args = self._map(words[3])
            text = args.read_text("utf-8")
            # 参数里的路径也换成本机的
            folder = str(self.box).replace("\\", "/")
            args.write_text(text.replace('"/tmp/', f'"{folder}/tmp/'), "utf-8")
            env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home)}
            tool = str(self._map(words[1]))
            start = [tool] if tool.endswith(".exe") else [sys.executable, tool]
            done = subprocess.run(
                [*start, words[2], str(args)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
            )
            assert not done.returncode, done.stderr
            return done.stdout
        return ""

    async def put(self, local: Path, remote: str) -> None:
        self.uploaded += local.stat().st_size
        self._map(remote).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, self._map(remote))

    async def get(self, remote: str, local: Path) -> None:
        shutil.copyfile(self._map(remote), local)
        self.downloaded += local.stat().st_size

    def write(self, name: str, data: bytes | str) -> Path:
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)
        return path

    def tree(self) -> dict[str, bytes]:
        return {
            x.relative_to(self.home).as_posix(): x.read_bytes()
            for x in self.home.rglob("*")
            if x.is_file()
        }


class Bench:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.db = database.Database(root / "cua" / "cua.db")
        self.vault = vaults.Vault(root / "cua" / "secret.key")
        self.blobs = blobs.BlobStore(self.db, root / "cua", self.vault)
        self.store = persistence.Persistence(self.db, self.blobs, root / "cua" / "tmp")
        self._boxes = 0
        self.tag = f"box{id(self)}-"

    async def open(self) -> Bench:
        await self.db.open()
        await self.blobs.open()
        return self

    async def close(self) -> None:
        await self.blobs.close()
        await self.db.close()

    def box(self) -> HostChannel:
        self._boxes += 1
        return HostChannel(self.root / f"{self.tag}{self._boxes}")

    def space(self, umo: str = "qq:GroupMessage:100"):
        return self.db.workspaces.get(umo) or database.Workspace(
            umo, "qq", umo.rpartition(":")[2]
        )

    async def save(self, box, umo="qq:GroupMessage:100", quota=GIB, exclude=None):
        rules = options.EXCLUDES if exclude is None else exclude
        return await self.store.save(self.space(umo), box, rules, quota)

    async def age(self) -> None:
        """让没有引用的块马上可以回收。"""
        await self.db.execute("UPDATE blobs SET touched = 0")

    async def refs(self) -> dict[bytes, int]:
        return dict(await self.db.rows("SELECT digest, refs FROM blobs"))


@pytest.fixture
async def bench(tmp_path):
    item = await Bench(tmp_path).open()
    yield item
    await item.close()


def sha(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


# ---------- 保存和恢复 ----------


async def test_files_survive_a_new_sandbox(bench):
    box = bench.box()
    big = os.urandom(CHUNK * 2 + 123)
    box.write("work/项目/main.py", "print('你好')\n" * 50)
    box.write("big.bin", big)
    box.write("empty.txt", "")
    (box.home / "空目录").mkdir()
    os.utime(box.home / "big.bin", ns=(10**18, 10**18))
    result = await bench.save(box)
    assert result.changed and not result.skipped and not result.over
    space = bench.space()
    assert space.files == 3 and space.logical == sum(map(len, box.tree().values()))

    fresh = bench.box()
    fresh.write("big.bin", "镜像自带的旧文件")
    assert await bench.store.restore(space, fresh) == []
    assert fresh.tree() == box.tree()
    assert (fresh.home / "空目录").is_dir()
    assert (fresh.home / "big.bin").stat().st_mtime_ns == 10**18
    # 恢复后没有改动时，再保存不用传任何内容
    again = await bench.save(fresh)
    assert again.received == 0


async def test_only_changes_are_transferred(bench):
    box = bench.box()
    head = os.urandom(CHUNK)
    box.write("a.bin", head + os.urandom(CHUNK))
    box.write("b.txt", "1")
    assert (await bench.save(box)).received == CHUNK * 2 + 1
    assert (await bench.save(box)).changed == 0
    box.write("a.bin", head + os.urandom(CHUNK))
    # 前一块没变，只传后一块
    result = await bench.save(box)
    assert (result.received, result.changed) == (CHUNK, 1)
    (box.home / "b.txt").unlink()
    await bench.save(box)
    assert set(await bench.db.files(bench.space().umo)) == {"a.bin"}
    # 旧的一块和删掉的文件没有引用了
    assert sorted((await bench.refs()).values()) == [0, 0, 1, 1]


async def test_same_content_is_stored_once(bench):
    data = os.urandom(CHUNK)
    first, second = bench.box(), bench.box()
    first.write("x.bin", data)
    second.write("y.bin", data)
    await bench.save(first)
    used = bench.blobs.physical
    # 另一个会话也要真的把内容传过来，不能靠报摘要拿到别人的文件
    result = await bench.save(second, "qq:GroupMessage:200")
    assert result.received == len(data) and bench.blobs.physical == used
    assert await bench.refs() == {sha(data): 2}
    await bench.store.clear(bench.space())
    assert await bench.refs() == {sha(data): 1}
    await bench.age()
    assert await bench.blobs.collect() == 0
    fresh = bench.box()
    await bench.store.restore(bench.space("qq:GroupMessage:200"), fresh)
    assert fresh.tree() == {"y.bin": data}
    await bench.store.clear(bench.space("qq:GroupMessage:200"))
    await bench.age()
    assert await bench.blobs.collect() == 1
    assert bench.blobs.physical == 0
    assert not [x for x in (bench.root / "cua" / "blobs").rglob("*") if x.is_file()]


async def test_default_excludes_keep_projects(bench):
    box = bench.box()
    kept = {
        ".config/chromium/Default/Cookies": b"login",
        ".mozilla/firefox/a.default/cookies.sqlite": b"login",
        "project/cache/data.json": b"{}",
        "web/Cache/x": b"1",
        "project/skills/note.md": b"1",
        "project/node_modules/a/index.js": b"1",
        ".bashrc": b"export A=1",
    }
    dropped = (
        ".cache/pip/x",
        ".config/chromium/Default/Cache/Cache_Data/1",
        ".config/chromium/SingletonLock",
        ".config/google-chrome/ShaderCache/1",
        "project/__pycache__/a.pyc",
        "skills/demo/SKILL.md",
    )
    for name, data in kept.items():
        box.write(name, data)
    for name in dropped:
        box.write(name, "x")
    await bench.save(box)
    rows = await bench.db.files(bench.space().umo)
    assert {k for k, v in rows.items() if v.kind == "f"} == set(kept)


async def test_quota_keeps_saved_files_first(bench):
    box = bench.box()
    box.write("old.bin", os.urandom(600_000))
    await bench.save(box, quota=10**6)
    box.write("huge.bin", os.urandom(900_000))
    box.write("small.txt", "1" * 100)
    result = await bench.save(box, quota=10**6)
    assert result.over and result.skipped == [
        ["huge.bin", 900_000, persistence.TOO_BIG]
    ]
    space = bench.space()
    assert space.over and space.seen == 1_500_100 and space.logical == 600_100
    (box.home / "old.bin").unlink()
    assert not (await bench.save(box, quota=10**6)).over
    assert not bench.space().over and bench.space().logical == 900_100


async def test_grown_file_keeps_the_saved_copy(bench):
    """以前存过的文件变大到放不下时，保留以前的那份，不能连它也删掉。"""
    box = bench.box()
    box.write("note.txt", "旧的内容")
    box.write("other.bin", os.urandom(500_000))
    await bench.save(box, quota=10**6)
    box.write("note.txt", os.urandom(700_000))
    result = await bench.save(box, quota=10**6)
    assert result.over and result.skipped == [["note.txt", 700_000, "超出容量"]]
    fresh = bench.box()
    await bench.store.restore(bench.space(), fresh)
    assert fresh.tree()["note.txt"] == "旧的内容".encode()
    # 用户删掉的不会留着
    (box.home / "note.txt").unlink()
    await bench.save(box, quota=10**6)
    assert set(await bench.db.files(bench.space().umo)) == {"other.bin"}


async def test_file_growing_after_the_scan(bench):
    """扫描之后才变大的也要按实际大小算容量。"""
    box = bench.box()
    path = box.write("log.bin", os.urandom(1000))

    def hook(action):
        if action == "pack":
            path.write_bytes(os.urandom(path.stat().st_size + 1_200_000))

    box.hook = hook
    result = await bench.save(box, quota=10**6)
    assert result.over and bench.space().over and not bench.space().logical


async def test_unreadable_folder_keeps_what_was_saved(bench, monkeypatch):
    box = bench.box()
    box.write("keep/a.txt", "1")
    box.write("keep/deep/b.txt", "2")
    box.write("keeper.txt", "3")
    await bench.save(box)
    real = guests.Guest.call

    async def call(self, action, **args):
        info = await real(self, action, **args)
        if action == "scan":
            info["errors"] = [["keep", "Permission denied"]]
        return info

    shutil.rmtree(box.home / "keep")
    (box.home / "keep").mkdir()
    (box.home / "keeper.txt").unlink()
    monkeypatch.setattr(guests.Guest, "call", call)
    result = await bench.save(box)
    assert result.skipped == [["keep", 0, persistence.UNREADABLE]]
    rows = await bench.db.files(bench.space().umo)
    assert set(rows) == {"keep", "keep/a.txt", "keep/deep", "keep/deep/b.txt"}


@pytest.mark.skipif(os.name == "nt", reason="ctime 在 Windows 上是创建时间")
@pytest.mark.parametrize("since", [True, False])
async def test_restarted_container_keeps_files(bench, monkeypatch, since):
    """容器重新启动后，启动之前写的仍然是用户的文件。"""
    box = bench.box()
    box.everything = False
    box.write("mine.txt", "1")
    text = guests.AGENT.read_text("utf-8")
    now = time.time_ns()
    # 假装十分钟以后重新启动过；没有 /.dockerenv 时靠插件记下的时间
    text = text.replace("def started():", "def _real():", 1)
    text = text.replace(
        "class Rules:",
        f"def started():\n    return {now + 600 * 10**9}\n\n\nclass Rules:",
    ).replace('"/.dockerenv"', repr("/nothing" if since else str(box.home)))
    agent = bench.root / "agent.py"
    agent.write_text(text, "utf-8")
    monkeypatch.setattr(guests, "AGENT", agent)
    if since:
        await bench.save(box)
        assert not await bench.db.files(bench.space().umo)
        box.born = now / 10**9
    await bench.save(box)
    assert set(await bench.db.files(bench.space().umo)) == {"mine.txt"}


async def test_global_budget_and_failures_keep_the_old_copy(bench):
    box = bench.box()
    box.write("a.bin", os.urandom(100_000))
    await bench.save(box)
    before = await bench.db.files(bench.space().umo)
    box.write("a.bin", os.urandom(200_000))
    bench.blobs.budget = 150_000
    with pytest.raises(CuaError, match="达到总容量"):
        await bench.save(box)
    assert await bench.db.files(bench.space().umo) == before
    bench.blobs.budget = 0
    for step in ("scan", "pack"):
        box.fail = step
        with pytest.raises(CuaError, match="没有响应"):
            await bench.save(box)
        assert await bench.db.files(bench.space().umo) == before
    box.fail = ""
    await bench.save(box)
    assert bench.space().logical == 200_000
    # 临时文件都清掉了
    assert not list((bench.root / "cua" / "tmp").iterdir())
    assert not [x for x in (box.box / "tmp").iterdir()]


async def test_retry_does_not_store_twice(bench, monkeypatch):
    """传到一半断开时，已经存好的块重试后直接用。"""
    monkeypatch.setattr(persistence, "BATCH_BYTES", CHUNK)
    box = bench.box()
    box.write("a.bin", os.urandom(CHUNK * 3))
    backend = bench.blobs._backends["local"]
    real, calls = backend.put, []

    async def put(name, data):
        calls.append(name)
        if len(calls) == 3:
            raise base.StorageError("断开了")
        await real(name, data)

    monkeypatch.setattr(backend, "put", put)
    with pytest.raises(CuaError, match="断开了"):
        await bench.save(box)
    assert len(await bench.refs()) == 2 and set((await bench.refs()).values()) == {0}
    await bench.save(box)
    assert len(calls) == 4
    assert list((await bench.refs()).values()) == [1, 1, 1]


async def test_file_changing_while_read_is_read_again(bench, monkeypatch):
    monkeypatch.setattr(persistence, "BATCH_BYTES", CHUNK)
    box = bench.box()
    path = box.write("log.bin", os.urandom(CHUNK * 2))
    packs = []

    def hook(action):
        if action == "pack":
            packs.append(action)
            if len(packs) == 2:
                path.write_bytes(os.urandom(CHUNK * 2))

    box.hook = hook
    await bench.save(box)
    fresh = bench.box()
    await bench.store.restore(bench.space(), fresh)
    assert fresh.tree() == box.tree() and len(packs) == 4


async def test_keep_mode_does_not_overwrite(bench):
    box = bench.box()
    box.write("a.txt", "旧")
    box.write("b.txt", "旧")
    await bench.save(box)
    busy = bench.box()
    busy.write("a.txt", "新")
    await bench.store.restore(bench.space(), busy, keep=True)
    assert busy.tree() == {"a.txt": "新".encode(), "b.txt": "旧".encode()}
    # 上级现在是文件的，不能为了放下面的内容把它删掉
    box.write("c/d/e.txt", "旧")
    await bench.save(box)
    busy.write("c", "新")
    await bench.store.restore(bench.space(), busy, keep=True)
    assert busy.tree()["c"] == "新".encode()


async def test_damaged_content_is_reported_not_restored(bench):
    box = bench.box()
    box.write("good.txt", "好的")
    bad = os.urandom(1000)
    box.write("bad.bin", bad)
    await bench.save(box)
    name = sha(bad).hex()
    path = bench.root / "cua" / "blobs" / name[:2] / name
    path.write_bytes(path.read_bytes()[:-1] + b"?")
    with pytest.raises(CuaError, match="损坏"):
        await bench.store.restore(bench.space(), bench.box())
    fresh = bench.box()
    lost = await bench.store.restore(bench.space(), fresh, skip_broken=True)
    assert lost == ["bad.bin"] and fresh.tree() == {"good.txt": "好的".encode()}


@pytest.mark.parametrize(
    "value",
    [
        "",
        "/etc/passwd",
        "../x",
        "a/../../x",
        "a//b",
        "a/./b",
        "a\0b",
        "\udcff",
        5,
        "a" * 5000,
    ],
)
def test_paths_from_the_sandbox_are_checked(value):
    assert persistence.clean_path(value) == ""


async def test_sandbox_cannot_claim_foreign_content(bench, monkeypatch):
    """沙盒里的程序被改过，谎称有某个内容时不能把别人的文件给它。"""
    secret = os.urandom(1000)
    owner = bench.box()
    owner.write("secret.bin", secret)
    await bench.save(owner)
    thief = bench.box()
    thief.write("mine.bin", os.urandom(1000))
    real = persistence._read_index

    def forged(path):
        text = real(path)
        if '"blobs"' in text:
            text = re.sub(r'"blobs": \[.*\]', '"blobs": []', text)
            text = re.sub(r'\["[0-9a-f]{64}"', f'["{sha(secret).hex()}"', text)
        return text

    monkeypatch.setattr(persistence, "_read_index", forged)
    with pytest.raises(CuaError, match="不完整"):
        await bench.save(thief, "qq:GroupMessage:666")
    assert not await bench.db.files("qq:GroupMessage:666")


async def test_sandbox_cannot_lie_about_sizes(bench, monkeypatch):
    """谎报大小可以躲过容量限制。"""
    box = bench.box()
    box.write("a.bin", os.urandom(5000))
    real = persistence._read_index

    def forged(path):
        text = real(path)
        return re.sub(r'(\["[0-9a-f]{64}"), 5000\]', r"\1, 1]", text)

    monkeypatch.setattr(persistence, "_read_index", forged)
    with pytest.raises(CuaError, match="不完整"):
        await bench.save(box)


async def test_state_is_kept_after_reopening(bench):
    box = bench.box()
    box.write("a.txt", "1")
    await bench.save(box)
    await bench.db.event("save", "保存", bench.space().umo, ("qq", "100"))
    await bench.close()
    again = await Bench(bench.root).open()
    assert again.space().files == 1 and again.blobs.physical > 0
    assert (await again.db.events(("qq", "100"), False, 1))[1] == 1
    assert (await again.db.events(None, True, 1))[1] == 0
    fresh = again.box()
    await again.store.restore(again.space(), fresh)
    assert fresh.tree() == {"a.txt": b"1"}
    await again.close()


async def test_browse_download_and_upload(bench, tmp_path):
    box = bench.box()
    box.write("docs/a.txt", "一")
    box.write("docs/sub/b.txt", "二二")
    box.write("c.txt", "三")
    await bench.save(box)
    space = bench.space()
    rows = await bench.store.listing(space.umo, "")
    assert [(x["name"], x["kind"], x["files"]) for x in rows] == [
        ("docs", "d", 2),
        ("c.txt", "f", 0),
    ]
    assert [x["name"] for x in await bench.store.listing(space.umo, "docs")] == [
        "sub",
        "a.txt",
    ]
    target = tmp_path / "out"
    await bench.store.export(space.umo, "docs/a.txt", target)
    assert target.read_text("utf-8") == "一"
    with pytest.raises(CuaError):
        await bench.store.export(space.umo, "docs", target)
    source = tmp_path / "in"
    source.write_bytes(b"new")
    await bench.store.add(space, "docs/new/n.txt", source, GIB)
    assert space.logical == 3 + 6 + 3 + 3
    for path in ("docs", "c.txt/x"):
        with pytest.raises(CuaError):
            await bench.store.add(space, path, source, GIB)
    with pytest.raises(CuaError, match="放不下"):
        await bench.store.add(space, "z", source, 16)
    fresh = bench.box()
    await bench.store.restore(space, fresh)
    assert fresh.tree()["docs/new/n.txt"] == b"new"


async def test_parallel_saves_of_different_sessions(bench):
    boxes = {}
    shared = os.urandom(300_000)
    for number in range(4):
        box = boxes[f"qq:GroupMessage:{number}"] = bench.box()
        box.write("shared.bin", shared)
        box.write("own.txt", str(number))
    await asyncio.gather(*(bench.save(box, umo) for umo, box in boxes.items()))
    assert (await bench.refs())[sha(shared)] == 4
    for umo, box in boxes.items():
        fresh = bench.box()
        await bench.store.restore(bench.space(umo), fresh)
        assert fresh.tree() == box.tree()
    rows = await bench.db.rows("SELECT SUM(stored) FROM blobs")
    assert rows[0][0] == bench.blobs.physical


def test_unpack_limits_output():
    codec, small = blobs.pack(b"0" * 10**6)
    assert codec != blobs.RAW and len(small) < 10**4
    assert blobs.unpack(codec, small, 10**6) == b"0" * 10**6
    noise = os.urandom(1000)
    assert blobs.pack(noise) == (blobs.RAW, noise)
    # 没装 zstandard 时用标准库
    assert (
        blobs.unpack(blobs.ZLIB, __import__("zlib").compress(b"1" * 99), 99)
        == b"1" * 99
    )


# ---------- 密钥 ----------


def test_vault(tmp_path):
    vault = vaults.Vault(tmp_path / "secret.key")
    sealed = vault.seal_text("密钥")
    assert "密钥" not in sealed and vault.seal_text("密钥") != sealed
    again = vaults.Vault(tmp_path / "secret.key")
    assert again.unseal_text(sealed) == "密钥"
    body = vault.seal(b"data", b"one")
    with pytest.raises(CuaError):
        vault.unseal(body, b"two")
    if os.name != "nt":
        assert (tmp_path / "secret.key").stat().st_mode & 0o077 == 0
    (tmp_path / "secret.key").unlink()
    with pytest.raises(CuaError, match="secret.key"):
        vaults.Vault(tmp_path / "secret.key").unseal_text(sealed)


# ---------- 存储桶 ----------


class FakeS3:
    """会核对签名的 S3 服务端。"""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.uploads: dict[str, dict[int, bytes]] = {}
        self.fail: list[int] = []
        self.requests: list[tuple[str, str]] = []
        self.secret = "secret-key-123456"

    async def start(self) -> str:
        app = web.Application(client_max_size=2**30)
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{self.port}"

    @staticmethod
    def error(status: int, code: str) -> web.Response:
        return web.Response(status=status, text=f"<Error><Code>{code}</Code></Error>")

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        self.requests.append((request.method, request.raw_path))
        if self.fail:
            status = self.fail.pop(0)
            if status:
                return self.error(status, "Oops")
        path, _, query = request.raw_path.partition("?")
        stamp = request.headers["x-amz-date"]
        expected = s3.sign(
            request.method,
            f"http://{request.host}{path}",
            query,
            hashlib.sha256(body).hexdigest(),
            region="us-east-1",
            access_key="access-key-123456",
            secret_key=self.secret,
            now=s3.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ"),
        )
        if expected["Authorization"] != request.headers["Authorization"]:
            return self.error(403, "SignatureDoesNotMatch")
        params = dict(parse_qsl(query, keep_blank_values=True))
        bucket, _, key = unquote(path).lstrip("/").partition("/")
        if bucket != "files":
            return self.error(404, "NoSuchBucket")
        if "list-type" in params:
            names = sorted(x for x in self.objects if x.startswith(params["prefix"]))
            start = int(params.get("continuation-token", "0 +/").split()[0])
            sizes = "".join(
                f"<Contents><Size>{len(self.objects[x])}</Size></Contents>"
                for x in names[start : start + 2]
            )
            more = start + 2 < len(names)
            token = f"<NextContinuationToken>{start + 2} +/</NextContinuationToken>"
            return web.Response(
                text=f"<R><IsTruncated>{str(more).lower()}</IsTruncated>{sizes}"
                f"{token if more else ''}</R>"
            )
        if request.method == "POST" and "uploads" in params:
            self.uploads["u/1 +"] = {}
            return web.Response(text="<R><UploadId>u/1 +</UploadId></R>")
        if "uploadId" in params:
            parts = self.uploads.get(params["uploadId"])
            if parts is None:
                return self.error(404, "NoSuchUpload")
            if request.method == "PUT":
                parts[int(params["partNumber"])] = body
                return web.Response(headers={"ETag": '"tag"'})
            del self.uploads[params["uploadId"]]
            if request.method == "POST":
                self.objects[key] = b"".join(parts[x] for x in sorted(parts))
            return web.Response(text="<R></R>")
        if request.method == "PUT":
            self.objects[key] = body
            return web.Response()
        if key not in self.objects:
            return self.error(404, "NoSuchKey")
        if request.method == "DELETE":
            del self.objects[key]
            return web.Response(status=204)
        return web.Response(body=self.objects[key])


@pytest.fixture
async def bucket(monkeypatch):
    monkeypatch.setattr(s3.asyncio, "sleep", lambda _s: _nothing())
    server = FakeS3()
    server.url = await server.start()
    yield server
    await server.runner.cleanup()


async def _nothing() -> None:
    return None


def conf(server, **extra):
    return s3.S3Settings.read(
        {
            "provider": "minio",
            "endpoint": server.url,
            "bucket": "files",
            "access_key": "access-key-123456",
            "secret_key": server.secret,
            "prefix": "/机器人/",
            "addressing": providers.PATH,
            **extra,
        }
    )


async def test_bucket_steps(bucket):
    backend = s3.S3Backend(conf(bucket))
    steps = await backend.test()
    assert [(x["label"], x["ok"]) for x in steps] == [
        ("连接", True),
        ("上传", True),
        ("下载", True),
        ("分段上传", True),
        ("删除", True),
    ], steps
    assert not bucket.objects and not bucket.uploads
    big = os.urandom(s3.MULTIPART + 5)
    await backend.put("big", big)
    assert await backend.get("big") == big and list(bucket.objects) == ["机器人/big"]
    for name in "abcd":
        await backend.put(name, b"12")
    assert await backend.usage() == (5, len(big) + 8, True)
    with pytest.raises(base.Missing):
        await backend.get("none")
    await backend.delete("none")
    await backend.close()


async def test_bucket_errors(bucket):
    wrong = s3.S3Backend(conf(bucket, secret_key="x" * 16))
    steps = await wrong.test()
    assert not any(x["ok"] for x in steps) and "Secret Key" in steps[0]["error"]
    await wrong.close()
    lost = s3.S3Backend(conf(bucket, bucket="other"))
    with pytest.raises(base.StorageError, match="找不到这个桶") as caught:
        await lost.get("a")
    assert not isinstance(caught.value, base.Missing)
    await lost.close()
    backend = s3.S3Backend(conf(bucket))
    # 临时故障会重试
    bucket.fail = [503, 500, 0]
    await backend.put("a", b"1")
    assert bucket.objects == {"机器人/a": b"1"}
    bucket.fail = [503] * 3
    with pytest.raises(base.StorageError, match="503"):
        await backend.get("a")
    # 分段传到一半失败时取消
    bucket.fail = [0, 0, 503, 503, 503]
    with pytest.raises(base.StorageError):
        await backend.put_parts("b", os.urandom(s3.PART * 2))
    assert not bucket.uploads and "机器人/b" not in bucket.objects
    await backend.close()
    await bucket.runner.cleanup()
    dead = s3.S3Backend(conf(bucket))
    with pytest.raises(base.StorageError, match="连不上"):
        await dead.get("a")
    await dead.close()


def test_signature_matches_the_official_example():
    """AWS 文档里带查询参数的例子（GET Bucket Lifecycle）。"""
    headers = s3.sign(
        "GET",
        "https://examplebucket.s3.amazonaws.com/",
        "lifecycle=",
        s3.EMPTY,
        region="us-east-1",
        access_key="AKIAIOSFODNN7EXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        now=s3.datetime(2013, 5, 24),
    )
    assert headers["Authorization"].endswith(
        "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"
    )


async def test_encrypted_bucket_and_switching(bench, bucket):
    text = b"plain text content " * 100
    box = bench.box()
    box.write("a.txt", text)
    await bench.save(box)
    await bench.blobs.use(conf(bucket))
    raw = (await bench.db.rows("SELECT config FROM stores"))[0][0]
    assert bucket.secret not in raw and "access-key" not in raw
    box.write("b.txt", b"new " + text)
    await bench.save(box)
    # 新的进了桶，旧的还在本地，两边都读得到
    assert len(bucket.objects) == 1 and len(await bench.blobs.places()) == 2
    fresh = bench.box()
    await bench.store.restore(bench.space(), fresh)
    assert fresh.tree() == box.tree()
    assert await bench.blobs.migrate() == 1 and await bench.blobs.migrate() == 0
    assert len(bucket.objects) == 2 and len(await bench.blobs.places()) == 1
    for name, body in bucket.objects.items():
        # 名字和内容都看不出原文
        assert sha(text).hex() not in name and sha(b"new " + text).hex() not in name
        assert b"plain" not in body
    again = bench.box()
    await bench.store.restore(bench.space(), again)
    assert again.tree() == box.tree()
    # 重新打开后仍然能用；换回本地后搬回来，桶的密钥一起删掉
    await bench.close()
    other = await Bench(bench.root).open()
    assert other.blobs.settings().secret_key == bucket.secret
    await other.blobs.use(None)
    assert await other.blobs.migrate() == 2 and await other.blobs.migrate() == 0
    assert not bucket.objects and not await other.db.rows("SELECT * FROM stores")
    last = other.box()
    await other.store.restore(other.space(), last)
    assert last.tree() == box.tree()
    assert (await other.db.rows("SELECT SUM(stored) FROM blobs"))[0][0] == (
        other.blobs.physical
    )
    await other.close()


async def test_one_lost_block_does_not_stop_the_move(bench, bucket):
    """有一块丢了时，其余的照常搬到新的位置。"""
    box = bench.box()
    lost = os.urandom(1000)
    box.write("a.bin", lost)
    box.write("b.txt", "b")
    box.write("c.txt", "c")
    await bench.save(box)
    name = sha(lost).hex()
    (bench.root / "cua" / "blobs" / name[:2] / name).unlink()
    await bench.blobs.use(conf(bucket))
    for _ in range(3):
        await bench.blobs.migrate(1)
    assert len(bucket.objects) == 2
    assert await bench.blobs.migrate() == 0
    # 能补上的不受影响：文件还在沙盒里，换个内容后照常保存
    box.write("a.bin", "new")
    await bench.save(box)
    assert len(bucket.objects) == 3


async def test_bucket_outage_is_not_damage(bench, bucket):
    await bench.blobs.use(conf(bucket))
    box = bench.box()
    box.write("a.txt", "1")
    await bench.save(box)
    bucket.fail = [503] * 3
    with pytest.raises(base.StorageError) as caught:
        await bench.store.restore(bench.space(), bench.box(), skip_broken=True)
    assert not isinstance(caught.value, base.Missing)


def test_settings_are_checked():
    good = {
        "provider": "aws",
        "endpoint": "s3.{region}.amazonaws.com/",
        "region": "us-west-2",
        "bucket": "files",
        "access_key": "AKIA1234567890",
        "secret_key": "s" * 20,
    }
    item = s3.S3Settings.read(good)
    assert item.endpoint == "https://s3.us-west-2.amazonaws.com"
    assert s3.S3Backend(item)._base == "https://files.s3.us-west-2.amazonaws.com"
    shown = item.public()
    assert shown["secret_key"] == "" and "123456" not in shown["access_key"]
    for bad in (
        {"endpoint": "ftp://x"},
        {"endpoint": "https://a:b@x.com"},
        {"bucket": ""},
        {"bucket": "../x"},
        {"secret_key": "密钥"},
        {"provider": "x"},
        {"prefix": "a/../b"},
        {"addressing": "x"},
    ):
        with pytest.raises(CuaError):
            s3.S3Settings.read({**good, **bad})
    # 不改密钥时可以留空；换了地址就要重新填
    kept = {**good, "access_key": shown["access_key"], "secret_key": ""}
    assert s3.merge(item, {**kept, "prefix": "x"}).secret_key == item.secret_key
    with pytest.raises(CuaError, match="重新填写"):
        s3.merge(item, {**kept, "endpoint": "https://evil.example.com"})
    with pytest.raises(CuaError):
        s3.merge(None, kept | {"access_key": ""})


@pytest.mark.parametrize("key", [x for x in providers.PROVIDERS if x != "custom"])
def test_provider_presets(key):
    item = providers.PROVIDERS[key]
    settings = s3.S3Settings.read(
        {
            "provider": key,
            "endpoint": item.endpoint.replace("账户ID", "abc"),
            "region": item.region,
            "bucket": "files",
            "access_key": "a" * 16,
            "secret_key": "b" * 16,
            "addressing": item.addressing,
        }
    )
    host = providers.urlsplit(settings.endpoint).hostname
    # 地域留空时也能从地址里认出来
    assert providers.region_of(host) == item.region
    inside = s3.S3Backend(settings)._base.split("://")[1].startswith("files.")
    assert inside == (item.addressing == providers.VIRTUAL)


async def test_local_disk_reserve(bench, monkeypatch):
    local = importlib.import_module(f"{PACKAGE}.core.cua.storage.local")
    usage = type("U", (), {"free": 100})
    monkeypatch.setattr(local.shutil, "disk_usage", lambda _p: usage)
    box = bench.box()
    box.write("a.txt", "1")
    with pytest.raises(CuaError, match="磁盘只剩"):
        await bench.save(box)
    assert bench.blobs.physical == 0 and time.time() > 0
