"""在沙盒里运行的小工具：列出、打包和写回主目录里的文件。

由插件上传到沙盒的临时目录，用沙盒自带的 python3 执行，只能用标准库，并且要兼容
较旧的 Python 3。用法：python3 guest_agent.py <动作> <参数文件>，结果写成一行 JSON。
"""

import fnmatch
import gzip
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time

MARK = "@@SOCIAL@@"
# 镜像自带的文件，创建时间一定早于沙盒启动；留出余量，避免时钟误差漏掉用户的文件
MARGIN = 120 * 10**9
MAC_BROWSERS = (
    "Google Chrome",
    "Chromium",
    "Microsoft Edge",
    "Brave Browser",
    "firefox",
)
BROWSERS = ("chrome", "chromium", "firefox", "firefox-esr", "msedge", "brave")


def created():
    """沙盒创建的时间（纳秒）；读不到时为 0，表示所有文件都算用户的。

    容器重新启动过（Docker 或服务器重启）时，进程的启动时间会变晚，不能只看它；
    /.dockerenv 是创建容器时写的，之后不会变。
    """
    start = started()
    try:
        return min(start, os.lstat("/.dockerenv").st_ctime_ns)
    except OSError:
        return start


def started():
    """第一个进程启动的时间（纳秒）；读不到时为 0。"""
    try:
        with open("/proc/1/stat", "rb") as file:
            ticks = int(file.read().rpartition(b")")[2].split()[19])
        with open("/proc/stat") as file:
            boot = next(int(x.split()[1]) for x in file if x.startswith("btime"))
        return (boot * 10**9) + ticks * 10**9 // os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration, AttributeError):
        return 0


class Rules:
    """不保存的内容；写法见插件的「保存排除项」。only 是目录里只保存哪些。"""

    def __init__(self, rules, only=None):
        self.names, self.paths = [], []
        self.only = [(k, [f"{k}/{x}" for x in v]) for k, v in (only or {}).items()]
        for rule in rules:
            if rule.startswith("/"):
                self.paths.append(rule.strip("/").split("/"))
            else:
                self.names.append(rule)

    def match(self, parts):
        if any(fnmatch.fnmatchcase(parts[-1], x) for x in self.names):
            return True
        path = "/".join(parts)
        for folder, kept in self.only:
            if path.startswith(folder + "/") and not any(
                f"{path}/".startswith(x + "/") or x.startswith(path + "/") for x in kept
            ):
                return True
        return any(
            len(rule) == len(parts)
            and all(fnmatch.fnmatchcase(a, b) for a, b in zip(parts, rule))  # noqa: B905
            for rule in self.paths
        )


def scan(args):
    """列出要保存的内容，每行一条：[路径, 类型, 权限, 修改时间, 状态时间, 大小, 链接目标]。"""
    root = args["root"] or os.path.expanduser("~")
    rules = Rules(args["exclude"], args.get("only"))
    start = 0 if args.get("everything") else created()
    # age 是插件创建它以后过了几秒，没有 /.dockerenv 或 /proc 时靠它；
    # 虚拟机里的时钟可能不准，所以按这里现在的时间往回算
    if not args.get("everything") and args.get("age") is not None:
        known = time.time_ns() - int(args["age"]) * 10**9
        start = min(start, known) if start else known
    start = start - MARGIN if start else 0
    device = os.lstat(root).st_dev
    count, errors = 0, []
    with gzip.open(args["out"], "wt", encoding="ascii", compresslevel=1) as out:

        def emit(path, kind, info, target=""):
            row = [path, kind, stat.S_IMODE(info.st_mode), info.st_mtime_ns]
            row += [info.st_ctime_ns, info.st_size if kind == "f" else 0, target]
            out.write(json.dumps(row) + "\n")

        def walk(folder, parts):
            nonlocal count
            try:
                entries = sorted(os.scandir(folder), key=lambda x: x.name)
            except OSError as exc:
                errors.append(["/".join(parts), exc.strerror or "无法读取"])
                return
            for entry in entries:
                here = parts + [entry.name]
                if rules.match(here):
                    continue
                path = "/".join(here)
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if count >= args["limit"]:
                    raise SystemExit("文件太多")
                fresh = info.st_ctime_ns >= start
                if stat.S_ISDIR(info.st_mode):
                    if os.lstat(entry.path).st_dev != device:
                        # 挂载进来的目录不是用户的文件
                        continue
                    if fresh:
                        count += 1
                        emit(path, "d", info)
                    walk(entry.path, here)
                elif not fresh:
                    continue
                elif stat.S_ISLNK(info.st_mode):
                    count += 1
                    emit(path, "l", info, os.readlink(entry.path))
                elif stat.S_ISREG(info.st_mode):
                    count += 1
                    emit(path, "f", info)

        sys.setrecursionlimit(10000)
        walk(root, [])
    return {"root": root, "count": count, "errors": errors[:2000]}


def read_file(path):
    """不跟随链接地打开一个普通文件。"""
    fd = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0),
    )
    file = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        file.close()
        raise OSError("不是普通文件")
    return file


def pack(args):
    """读出指定文件的指定几块，对方没有的内容写进一个包里。"""
    chunk, root = args["chunk"], args["root"]
    with gzip.open(args["known"], "rt") as file:
        known = {line.strip() for line in file}
    files, blobs, offset = [], [], 0
    with open(args["out"], "wb") as out:
        for path, first, count in args["items"]:
            row = {"path": path, "first": first, "chunks": []}
            files.append(row)
            try:
                with read_file(os.path.join(root, path)) as file:
                    info = os.fstat(file.fileno())
                    row["stat"] = [info.st_size, info.st_mtime_ns, info.st_ctime_ns]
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
            except OSError as exc:
                row["error"] = exc.strerror or str(exc)
    with gzip.open(args["index"], "wt", encoding="ascii", compresslevel=1) as out:
        json.dump({"files": files, "blobs": blobs}, out)
    return {"size": offset}


def clear(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.unlink(path)


def folder_of(root, path):
    """确保上级目录都是真的目录。"""
    here = root
    for part in path.split("/")[:-1]:
        here = os.path.join(here, part)
        if os.path.islink(here) or (os.path.lexists(here) and not os.path.isdir(here)):
            os.unlink(here)
        if not os.path.isdir(here):
            os.mkdir(here)


def part_of(full):
    """还没写完的内容先放在这里，写到一半退出时不会留下残缺的文件。"""
    folder, name = os.path.split(full)
    digest = hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()
    return os.path.join(folder, ".social-part-" + digest[:16])


def unpack(args):
    """把包里的内容写回主目录；大文件分几次写。"""
    root = args["root"] or os.path.expanduser("~")
    with gzip.open(args["index"], "rt") as file:
        items = json.load(file)
    data = open(args["data"], "rb") if args["data"] else None
    for path, kind, mode, mtime, target, size, parts, last in items:
        full = os.path.join(root, path)
        folder_of(root, path)
        if kind == "d":
            if os.path.islink(full) or not os.path.isdir(full):
                clear(full)
                os.mkdir(full)
            continue
        if kind == "l":
            clear(full)
            os.symlink(target, full)
            continue
        part = part_of(full)
        if not parts or parts[0][0] == 0:
            clear(part)
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        with os.fdopen(os.open(part, flags, 0o600), "wb") as out:
            for where, offset, length in parts:
                data.seek(offset)
                out.seek(where)
                out.write(data.read(length))
            if last:
                out.truncate(size)
        if last:
            os.chmod(part, mode)
            os.utime(part, ns=(mtime, mtime))
            if os.path.isdir(full) and not os.path.islink(full):
                clear(full)
            os.replace(part, full)
    if data:
        data.close()
    return {}


def seal(args):
    """最后还原目录的权限和时间，并告诉对方写回的文件现在的状态。"""
    root = args["root"] or os.path.expanduser("~")
    with gzip.open(args["index"], "rt") as file:
        items = json.load(file)
    # 先处理里层的目录，外层可能会变成只读
    for path, mode, mtime in sorted(items["dirs"], reverse=True):
        full = os.path.join(root, path)
        os.chmod(full, mode)
        os.utime(full, ns=(mtime, mtime))
    with gzip.open(args["out"], "wt", encoding="ascii", compresslevel=1) as out:
        rows = []
        for path in items["paths"]:
            info = os.lstat(os.path.join(root, path))
            rows.append([path, info.st_ctime_ns])
        json.dump(rows, out)
    return {}


def quiesce(args):
    """最后一次保存前正常关闭浏览器，让它把登录状态写到文件里。"""
    if sys.platform == "darwin":
        return quiesce_mac(args)
    found = []
    for pid in os.listdir("/proc") if os.path.isdir("/proc") else ():
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/comm") as file:
                name = file.read().strip()
            if name in BROWSERS:
                os.kill(int(pid), signal.SIGTERM)
                found.append(pid)
        except OSError:
            continue
    end = time.time() + args["wait"]
    while found and time.time() < end:
        found = [x for x in found if os.path.exists("/proc/" + x)]
        time.sleep(0.1)
    return {"left": len(found)}


def quiesce_mac(args):
    def signal_all(*options):
        return [
            x
            for x in MAC_BROWSERS
            if not subprocess.call(
                ["/usr/bin/pkill", *options, "-x", x], stderr=subprocess.DEVNULL
            )
        ]

    left, end = signal_all("-TERM"), time.time() + args["wait"]
    while left and time.time() < end:
        time.sleep(0.1)
        left = signal_all("-0")
    return {"left": len(left)}


def main():
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass
    with open(sys.argv[2]) as file:
        args = json.load(file)
    actions = {
        "scan": scan,
        "pack": pack,
        "unpack": unpack,
        "seal": seal,
        "quiesce": quiesce,
    }
    try:
        result = actions[sys.argv[1]](args)
    except SystemExit as exc:
        result = {"error": str(exc)}
    except Exception as exc:
        result = {"error": f"{type(exc).__name__}: {exc}"}
    print(MARK + json.dumps(result))


if __name__ == "__main__":
    main()
