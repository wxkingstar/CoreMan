"""环境跟着走（节点一侧）：工作目录里的依赖目录。

换运行时默认不带依赖目录（node_modules、Python 虚拟环境）。两台节点的系统、CPU 架构、C 库、
工作目录路径都相同，（虚拟环境）解释器也是同一个时，平台让它们随增量同步原样带走（请求里的
carry，见 workspace.forbidden 与 delta.py）；带不走的由平台告诉员工，员工在自己的轮次里重装。
这里是平台做判断要用的两个只读命令（workspace-env）：

- scan（源节点）：工作目录里有哪些依赖目录、各有多大、旁边是哪种锁文件、虚拟环境用的是哪个
  解释器。名字不叫 .venv、venv 的虚拟环境也报（不量大小、不看解释器）：它们从不带走，报出来
  只为告诉员工要重建。
- probe（目标节点）：本目录的路径、这些依赖目录在不在、这些解释器在不在。

守护进程不执行任何包管理器：清单与锁文件是员工写的，以守护进程的身份、在没有哪一轮对话的时候
替它安装，等于让工作目录里的文件借守护进程的权限执行。

目录里的东西员工写得到：遍历从工作目录起逐级打开目录描述符（不跟随链接），不按路径先查后做；
读到的名字只当数据回给平台，不拿去拼成路径再打开别的东西。
"""

from __future__ import annotations

import errno
import os
import platform
import re
import stat
import time
from pathlib import PurePosixPath

from . import delta
from .workspace import forbidden

# 依赖目录的名字 → 种类。缓存类目录（__pycache__、.cache）不算。
DEPENDENCY_DIRS = {"node_modules": "node", ".venv": "python", "venv": "python"}
MAX_ENTRIES = 50
# 依赖目录离工作目录根最多隔这么多层目录。
SCAN_DEPTH = 6
# 一次扫描最多打开这么多个目录、一个目录里最多看这么多个名字、总共最多用这么久；到了就停，
# 回答里标 truncated（没看全）。
MAX_VISITED = 20000
MAX_NAMES = 20000
SCAN_SECONDS = 15.0
# 一个依赖目录里数到这么多项还没数完就不数了（标 capped：大小不明，平台不带它）。
COUNT_LIMIT = 200000
MAX_PATH = 400
# 回给平台的名字：不含控制字符、斜杠与反斜杠。
# 也不含 C1 控制字符与改变显示方向、行分隔的字符。
NAME = re.compile(r"[^\x00-\x1f\x7f-\x9f/\\\u2028\u2029\u202a-\u202e\u2066-\u2069]{1,255}")
REQUIREMENTS = re.compile(r"requirements[A-Za-z0-9._-]{0,60}\.txt")
INTERPRETER = re.compile(r"python[0-9.]{0,10}")
# 各包管理器的锁文件名（pip 的是 requirements*.txt，见 REQUIREMENTS）。只用来告诉员工旁边有
# 什么：守护进程不读它们的内容。
LOCKFILES = {"npm": "package-lock.json", "pnpm": "pnpm-lock.yaml", "uv": "uv.lock"}


# 虚拟环境的解释器只认这些位置下的（链接是员工写的：任何别的路径，守护进程都不去 stat、
# realpath，免得员工借它去碰自动挂载的网络路径、/proc 或探测别处的文件）。home 下的三处另算。
# 链接本身和解析之后的真实路径都要在里面（macOS 的 /usr/bin/python3 解析到命令行工具或 Xcode
# 里，/usr/local/bin 下的常解析到框架版 Python 或 Intel Homebrew 的 Cellar）。
INTERPRETER_ROOTS = (
    "/usr/bin",
    "/usr/local/bin",
    "/opt/homebrew",
    "/opt/local",
    "/usr/lib",
    "/usr/local/lib",
    "/Library/Developer/CommandLineTools",
    "/Applications/Xcode.app/Contents/Developer",
    "/Library/Frameworks/Python.framework",
    "/usr/local/opt",
    "/usr/local/Cellar",
    "/home/linuxbrew/.linuxbrew",
)
HOME_INTERPRETER_ROOTS = (".pyenv", ".local/share/uv/python", ".local/bin")


class _Stop(Exception):
    """扫描到了上限或时限。"""


def clock():
    """扫描的计时（time.monotonic()）：测试替换它就能拨钟，不动整个进程的时钟。"""
    return time.monotonic()


def platform_tag():
    """本机的平台标签：系统、CPU 架构、C 库。三样都相同的两台节点之间，依赖目录才可能原样带走。"""
    clean = re.compile(r"[^a-z0-9_.-]")
    libc = "-".join(part for part in platform.libc_ver() if part)
    return {
        "os": clean.sub("", platform.system().lower())[:40],
        "arch": clean.sub("", platform.machine().lower())[:40],
        "libc": clean.sub("", libc.lower())[:40],
    }


def interpreter_roots():
    """认得的解释器目录：固定的几处，加上节点用户 home（取自守护进程的环境）下的三处。"""
    roots = list(INTERPRETER_ROOTS)
    home = os.path.normpath(os.environ.get("HOME", ""))
    if os.path.isabs(home) and home != "/":
        roots.extend(home + "/" + sub for sub in HOME_INTERPRETER_ROOTS)
    return tuple(roots)


def under_roots(text):
    """text（规范的绝对路径）是不是在认得的解释器目录里面。只比字符串，不碰文件系统。"""
    return any(text.startswith(root + "/") for root in interpreter_roots())


def disguised(name):
    """换个大小写、Unicode 写法指到 .git、平台保留或排除的名字上（在不分大小写的盘上就是同一个
    目录）：与增量同步一样，只认原样的写法，别的不进去。"""
    folded = delta.fold(name)
    return folded != name and (
        folded == ".git" or folded.startswith(".coreman-") or folded in delta.FOLDED_EXCLUDED
    )


def cancelled(ws):
    """平台给的时限到了、或守护进程取消了这条命令：停下，不报错（回答里标没看全）。"""
    try:
        ws.deadline.check()
    except ws.error:
        return True
    return False


def guard(ws):
    """助理专用实例不做（目录里的东西守护进程不碰），退出这项功能的节点（config.json 的
    workspace_env，或不参与增量同步）、缺少按目录描述符操作接口的平台也不做。"""
    if (
        ws.assistant_only
        or not delta.SUPPORTED
        or getattr(ws.agent, "delta_sync", True) is not True
        or getattr(ws.agent, "env_sync", True) is not True
    ):
        raise ws.error("不支持的工作区操作")


def usable(name):
    """这个名字能不能当数据回给平台：没有控制字符与分隔符，是合法的文字。"""
    if not NAME.fullmatch(name):
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def dependency_path(rel):
    """rel 是不是工作目录里一个依赖目录的规范相对路径；是就返回它的各段，不是返回 None。

    最后一段是依赖目录的名字；前面各段不是换机时排除的名字（开发模式的 worktree 目录放行），
    也不在 .git 里。
    """
    if not isinstance(rel, str) or not rel or len(rel) > MAX_PATH:
        return None
    parts = tuple(rel.split("/"))
    if (
        any(part in ("", ".", "..") or not usable(part) for part in parts)
        or parts[-1] not in DEPENDENCY_DIRS
        or ".git" in parts[:-1]
        or any(disguised(part) for part in parts[:-1])
        or (len(parts) > 1 and forbidden("/".join(parts[:-1]), True, False, True))
    ):
        return None
    return parts


def interpreter_path(text):
    """像一个解释器的绝对路径：规范、没有 ..，文件名是 python、python3、python3.12 这样的，
    并且在认得的解释器目录里面（见 INTERPRETER_ROOTS）。"""
    return (
        isinstance(text, str)
        and 0 < len(text) <= MAX_PATH
        and "\x00" not in text
        and os.path.isabs(text)
        and os.path.normpath(text) == text
        and bool(INTERPRETER.fullmatch(PurePosixPath(text).name))
        and under_roots(text)
    )


def plain(fd, name):
    """目录（描述符）里名叫 name 的是不是普通文件。不跟随链接。"""
    try:
        return stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


def lockfile(fd, name, names):
    """依赖目录 name 旁边（同在 fd 这个目录里，names 是这里的全部名字）的锁文件：
    (包管理器, 文件名)；没有认得的返回 (None, None)。"""
    if name == "node_modules":
        for manager in ("pnpm", "npm"):
            if LOCKFILES[manager] in names and plain(fd, LOCKFILES[manager]):
                return manager, LOCKFILES[manager]
        return None, None
    if name == ".venv" and "uv.lock" in names and plain(fd, "uv.lock"):
        return "uv", "uv.lock"
    if "requirements.txt" in names and plain(fd, "requirements.txt"):
        return "pip", "requirements.txt"
    found = sorted(n for n in names if REQUIREMENTS.fullmatch(n) and plain(fd, n))
    # 有好几个又没有 requirements.txt：不猜。
    return ("pip", found[0]) if len(found) == 1 else (None, None)


def interpreter(venv):
    """虚拟环境（目录描述符）的 bin/python 最终指向的解释器：链接里写的绝对路径和它的真实路径；
    认不出返回空字典。链接只在 bin/ 里跟：指向同目录里另一个 python* 名字的接着看。"""
    try:
        folder = os.open("bin", delta.DIR_FLAGS, dir_fd=venv)
    except OSError:
        return {}
    try:
        name = "python"
        for _ in range(5):
            try:
                text = os.readlink(name, dir_fd=folder)
            except OSError:
                return {}
            if interpreter_path(text):
                real = os.path.realpath(text)
                # 解析之后也得还在认得的目录里；不在就当没认出来。
                if under_roots(real):
                    return {"interpreter": text, "real": real}
                return {}
            if not INTERPRETER.fullmatch(text):
                return {}
            name = text
        return {}
    finally:
        os.close(folder)


def measure(fd, expired):
    """这个目录（描述符）里共有多少项、其中普通文件共多少字节：(项数, 字节数)。不跟随链接。
    数到 COUNT_LIMIT、层级过深、有读不开的目录或到了时限（expired() 为真）返回 None（大小不明）。"""
    total = [0, 0]

    def walk(current, depth):
        if expired():
            raise _Stop
        folders = []
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    total[0] += 1
                    if total[0] > COUNT_LIMIT:
                        raise _Stop
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        total[1] += info.st_size
                    elif stat.S_ISDIR(info.st_mode):
                        folders.append(entry.name)
        except OSError:
            # 读不开的目录：数出来的只是一部分，大小不明。
            raise _Stop from None
        if folders and depth >= delta.MAX_DEPTH:
            raise _Stop
        for name in folders:
            try:
                child = os.open(name, delta.DIR_FLAGS, dir_fd=current)
            except OSError:
                raise _Stop from None
            try:
                walk(child, depth + 1)
            finally:
                os.close(child)

    try:
        walk(fd, 0)
    except _Stop:
        return None
    return total[0], total[1]


def scan(ws):
    """工作目录里的依赖目录（源节点）。只读。不进依赖目录、`.git` 和换机时排除的目录里面找。"""
    guard(ws)
    entries = []
    result = {"root": str(ws.root), "entries": entries, "truncated": False}
    try:
        root = delta.open_root(ws)
    except ws.error:
        # 不是本员工的目录（没有它的标记）：没有可报的。
        return result
    deadline = clock() + SCAN_SECONDS
    visited = [0]

    def expired():
        return clock() > deadline or cancelled(ws)

    def visit(fd, prefix, depth):
        visited[0] += 1
        if visited[0] > MAX_VISITED or expired():
            raise _Stop
        folders, names = [], set()
        try:
            with os.scandir(fd) as found:
                for entry in found:
                    names.add(entry.name)
                    if len(names) > MAX_NAMES:
                        raise _Stop
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(entry.name)
        except OSError:
            # 读不开的目录：这一处没看，其余的接着看，回答里标没看全。
            result["truncated"] = True
            return
        for name in sorted(folders):
            rel = prefix + name
            if not usable(name) or len(rel) > MAX_PATH:
                continue
            dependency = name in DEPENDENCY_DIRS
            if not dependency and (
                name == ".git"
                or disguised(name)
                or forbidden(rel, True, False, True)
                or depth + 1 >= SCAN_DEPTH
            ):
                continue
            try:
                child = os.open(name, delta.DIR_FLAGS, dir_fd=fd)
            except OSError as error:
                # 没有权限读：没看，标没看全。别的（刚才还是目录、现在被换成了链接）：不看。
                if error.errno in (errno.EACCES, errno.EPERM):
                    result["truncated"] = True
                continue
            try:
                if not dependency and not delta.virtualenv_at(child):
                    visit(child, rel + "/", depth + 1)
                    continue
                kind = DEPENDENCY_DIRS.get(name, "python")
                if dependency and kind == "python" and not plain(child, "pyvenv.cfg"):
                    continue
                if len(entries) >= MAX_ENTRIES:
                    raise _Stop
                manager, lock = lockfile(fd, name, names)
                item = {"path": rel, "kind": kind, "manager": manager, "lock": lock}
                if dependency:
                    size = measure(child, expired)
                    if size is None:
                        item["capped"] = True
                    else:
                        item["files"], item["bytes"] = size
                    if kind == "python":
                        item.update(interpreter(child))
                entries.append(item)
            finally:
                os.close(child)

    try:
        visit(root, "", 0)
        if expired():
            raise _Stop
    except _Stop:
        result["truncated"] = True
    finally:
        os.close(root)
    return result


def probe(ws):
    """目标节点：本目录的路径、这些依赖目录在不在本目录里、这些解释器路径在本机指向哪个可执行
    文件（真实路径；不存在或不可执行的为 None）。只读，不执行任何东西。"""
    guard(ws)
    paths, wanted = ws.data.get("paths", []), ws.data.get("interpreters", [])
    if (
        not isinstance(paths, list)
        or not isinstance(wanted, list)
        or len(paths) > MAX_ENTRIES
        or len(wanted) > MAX_ENTRIES
    ):
        raise ws.error("迁移参数无效")
    asked = [dependency_path(rel) for rel in paths]
    if None in asked or not all(interpreter_path(text) for text in wanted):
        raise ws.error("迁移参数无效")
    found = {}
    for text in wanted:
        runnable = os.path.isfile(text) and os.access(text, os.X_OK)
        found[text] = os.path.realpath(text) if runnable else None
    present = []
    try:
        root = delta.open_root(ws)
    except ws.error:
        # 目录还不存在，或里面没有本员工的标记：哪个都不算在。
        root = None
    if root is not None:
        try:
            for parts in asked:
                try:
                    parent = delta.open_parent(root, parts)
                except OSError:
                    continue
                try:
                    info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        present.append("/".join(parts))
                except OSError:
                    pass
                finally:
                    os.close(parent)
        finally:
            os.close(root)
    return {"root": str(ws.root), "present": present, "interpreters": found}
