"""增量同步（目标节点一侧）：换运行时只收有变化的文件。

员工换走之后，原来那台节点上的工作目录原样留着；再换回来时它就是基准。平台把源节点的清单
（workspace-export 带 delta=True）交给目标节点：

- plan：跟本目录比，算出要传的（新增、内容或权限变了的）和要删的（源上已经没有的），记在暂存
  目录里。要传的文件由平台走现有的整包通道（workspace-pack / workspace-unpack）送进暂存目录。
- apply：核对收到的文件，先删后落，就地更新本目录。final=True 是隔离之后的那一遍：照常写标记、
  整理指令文件与技能链接，并修好 git worktree 记的绝对路径。

final 不为真的是预同步（员工还在源节点上干活）：只增不删——只落新增的、内容变了的文件，
要删的、要先删才落得下的（类型变了、上面有东西挡着）都留给最后一遍。

只动随同步走的东西：依赖目录、凭据目录、`.coreman-` 开头的平台文件（开发模式的 worktree 放行）
整棵不看，凭据名的文件（.env 等）只收不删。会话状态镜像（.coreman-state/）只随最后一遍走：
最后一遍做完，这里的镜像目录只剩这一遍带来的内容。

目录里是员工上次留下的东西，员工写得到它（包括上次换走之后还在跑的进程）：比对、删除、落位
都从工作目录起逐级打开目录描述符（不跟随链接），按描述符操作，不按路径先查后做。没有这套接口的
平台上不做增量同步。收尾的两步与整包复制、初始化共用代码，但都是按描述符做的版本：Workspace.init
经目录描述符读写标记、指令文件与技能链接；修 worktree 路径不调 git，只改写互相对得上的两头记录，
尽力而为（到点只记一行，不算这一遍失败）。
"""

from __future__ import annotations

import contextlib
import errno
import itertools
import json
import os
import re
import secrets
import shutil
import stat
import unicodedata
from pathlib import PurePosixPath

from .workspace import (
    DIRECT_MAX_FILES,
    EXCLUDED,
    LOG,
    MARKER,
    MARKER_LIMIT,
    MEMORY_DIR,
    STATE_DIR,
    VENV_NAMES,
    clear_stage_verified,
    delta_digest,
    flush_delta_digests,
    forbidden,
    load_delta_digests,
    parse_object,
    secret_name,
    sweep_stages,
    verify_staged,
)

# 逐级打开目录、按目录描述符操作所需的接口；没有（如 Windows）时不做增量同步，不退回按路径操作。
SUPPORTED = (
    hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
    and {os.open, os.mkdir, os.unlink, os.rmdir, os.rename, os.stat, os.symlink, os.readlink}
    <= os.supports_dir_fd
    and os.scandir in os.supports_fd
)
CLOEXEC = getattr(os, "O_CLOEXEC", 0)
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | NOFOLLOW | CLOEXEC
# 不在 FIFO、设备上等待：O_NONBLOCK 打开，再用 fstat 只认普通文件。
READ_FLAGS = os.O_RDONLY | NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | CLOEXEC
MAX_DEPTH = 100
NO_BASELINE = "目标目录里没有本员工的副本，不能增量同步"
SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
SKILL_KEY = re.compile(r"[A-Za-z0-9-]{1,64}")
MAX_SKILLS = 500
MCP_CONFIG_LIMIT = 1024 * 1024
# 删一个目录时每次列出这么多项删掉，再重新列。
REMOVE_BATCH = 1000
# 守护进程记着最近做完的最后一遍（暂存目录名），平台重发时据此答「做完了」；最多记这么多条。
APPLIED_LIMIT = 1000


def guard(ws):
    """助理专用实例不做（目录里的东西守护进程不碰），退出增量同步的节点、缺接口的平台也不做。"""
    if ws.assistant_only or not SUPPORTED or getattr(ws.agent, "delta_sync", True) is not True:
        raise ws.error("不支持的工作区操作")


def git_lock(parts):
    """.git 里的锁文件：正在运行或崩掉的 Git 进程留下的，源节点的清单从不带它。"""
    return ".git" in parts[:-1] and parts[-1].endswith(".lock")


def managed(name, state, carry=()):
    """这个相对路径归增量同步管（会被比对，可能被删、被换）。state 为真时含顶层的镜像目录；
    carry 是这一遍原样带走的依赖目录（见 workspace.forbidden），不在其中的依赖目录仍然整棵不看。

    目标这边 .git 里留着的锁文件也归这里管：源清单里没有它，所以只会被删掉。
    """
    parts = PurePosixPath(name).parts
    if git_lock(parts):
        return not forbidden("/".join(parts[:-1]), True, state, True, carry)
    return not forbidden(name, True, state, True, carry)


def member(ws, name, state):
    """就地删、落一项用的路径，拆成逐级的名字。不许越界、不许碰不归这里管的名字；不看凭据名——
    带不带由源节点按 Git 跟踪情况定。只查名字本身，链接由逐级打开时拒绝。"""
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ws.error("文件路径无效")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts) or not managed(name, state, ws.carry):
        raise ws.error("该文件路径不允许访问")
    return parts


def read_at(parent, name, limit):
    """parent 下的一个小文件（不跟随链接、只认普通文件、不超过 limit）；读不了返回 None。"""
    try:
        fd = os.open(name, READ_FLAGS, dir_fd=parent)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        chunks, total = [], 0
        while total <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            total += len(chunk)
        return None
    except OSError:
        return None
    finally:
        os.close(fd)


def open_root(ws):
    """本员工的工作目录（描述符）：必须是真实目录、里面有本员工的标记。此后目录里的每一步都从它
    逐级打开。"""
    try:
        root = os.open(ws.root, DIR_FLAGS)
    except OSError:
        raise ws.error(NO_BASELINE) from None
    if parse_object(read_at(root, MARKER, MARKER_LIMIT)).get("bot_id") != ws.bot:
        os.close(root)
        raise ws.error(NO_BASELINE)
    return root


def folding(root):
    """本目录所在的盘是不是不分大小写（macOS 默认的 APFS、HFS+）：在目录里建一个随机名字的空文件，
    换个大小写去找，找得到就是（不用员工删得掉的所有权标记来探）。建不了就当作不分大小写（校验
    更严，不合格的改走整包复制）。这样的盘也当作不区分 Unicode 的写法（NFC / NFD），不去猜。"""
    name = f".coreman-case-{secrets.token_hex(8)}"
    try:
        os.close(
            os.open(
                name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | CLOEXEC, 0o600, dir_fd=root
            )
        )
    except OSError:
        return True
    try:
        os.stat(name.swapcase(), dir_fd=root, follow_symlinks=False)
    except OSError:
        return False
    else:
        return True
    finally:
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=root)


def fold(name):
    """在不分大小写的盘上，一个相对路径实际指到的名字：逐级 NFC 再 casefold。"""
    return "/".join(unicodedata.normalize("NFC", part).casefold() for part in name.split("/"))


FOLDED_EXCLUDED = {fold(name) for name in EXCLUDED}


def check_folded(ws, names, state, *, distinct):
    """不分大小写的盘：每个名字按折叠后的写法再过一遍同样的规则（归不归这里管、平台保留的
    `.coreman-*`、凭据名、排除的目录），distinct 时折叠后还不能与另一个名字撞上（含一个是另一个
    的上级目录）。有一个不合格整遍不做，平台改走整包复制。"""
    seen = set()
    # 带走的依赖目录（见 managed）也按折叠后的写法比。
    carry = tuple(tuple(fold(part) for part in root) for root in ws.carry)
    for name in names:
        folded = fold(name)
        if not managed(folded, state, carry) or secret_name(folded) != secret_name(name):
            raise ws.error("该文件路径不允许访问")
        for part, folded_part in zip(name.split("/"), folded.split("/"), strict=True):
            # 换个写法指到平台保留、排除的名字上（如 `.COREMAN-STATE/…` 就是 `.coreman-state/`）：
            # 只认原样的写法。
            if part != folded_part and (
                folded_part.startswith(".coreman-") or folded_part in FOLDED_EXCLUDED
            ):
                raise ws.error("该文件路径不允许访问")
        if distinct and folded in seen:
            raise ws.error("迁移清单路径冲突")
        seen.add(folded)
    if distinct:
        for folded in seen:
            if any(str(p) in seen for p in PurePosixPath(folded).parents if str(p) != "."):
                raise ws.error("迁移清单目录冲突")


def open_parent(root, parts, *, create=False, private=False):
    """从 root 起逐级打开 parts[:-1]（不跟随链接），返回最后一级的描述符。create 时缺的目录建出来；
    private（镜像目录）时建成 0700，已有的也收紧。哪一级是链接或不是目录都抛 OSError。"""
    fd = os.dup(root)
    try:
        for part in parts[:-1]:
            try:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700 if private else 0o777, dir_fd=fd)
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            if private:
                os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def hash_at(ws, parent, name, rel):
    """parent 下一个普通文件的哈希，按 inode、大小、修改时间与 ctime 缓存（与导出清单共用增量
    同步自己的那份缓存）。打不开、不是普通文件、读的途中变长变短都返回 None。"""
    try:
        fd = os.open(name, READ_FLAGS, dir_fd=parent)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        return delta_digest(
            ws.agent.delta_digests,
            ws.root / rel,
            info,
            fd,
            ws.deadline,
            dirty=getattr(ws.agent, "_delta_digests_dirty", None),
            lock=getattr(ws.agent, "cache_lock", None),
        )
    except OSError:
        return None
    finally:
        os.close(fd)


def names_in(fd):
    """逐项列目录（不一次性全读进来）。"""
    with os.scandir(fd) as entries:
        for entry in entries:
            yield entry.name


def virtualenv_at(fd):
    """这个目录（描述符）是不是一个 Python 虚拟环境（见 workspace.virtualenv）。不跟随链接。"""
    try:
        if not stat.S_ISREG(os.stat("pyvenv.cfg", dir_fd=fd, follow_symlinks=False).st_mode):
            return False
        return all(name in VENV_NAMES for name in names_in(fd))
    except OSError:
        return False


class Walk:
    """一次遍历的总量与时限：见到的每一项（文件、目录、不归这里管而跳过的名字）都算数，
    过了上限或平台给的时限就以固定提示停下。"""

    def __init__(self, ws):
        self.ws, self.left = ws, 2 * DIRECT_MAX_FILES

    def tick(self):
        self.left -= 1
        if self.left < 0:
            raise self.ws.error("目标目录里的文件过多，不能增量同步")
        self.ws.deadline.check()


def tree(ws, root, wanted, state):
    """本目录里归增量同步管的东西：{相对路径: ("file", 大小, 权限, 哈希或 None) | ("link", 指向) |
    ("other",)}，以及其中的目录（相对路径的集合）。

    不归这里管的名字整棵不进来，也就永远不会被删。哈希只给清单里有、大小与权限又都对得上的文件算。
    管道、设备之类记成 other：源上没有就删，挡了路也删。
    """
    found, folders = {}, set()
    walk = Walk(ws)

    def visit(fd, prefix, depth):
        if depth > MAX_DEPTH:
            raise ws.error("目标目录层级过深，不能增量同步")
        for name in names_in(fd):
            walk.tick()
            rel = prefix + name
            if not managed(rel, state, ws.carry):
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                try:
                    child = os.open(name, DIR_FLAGS, dir_fd=fd)
                except OSError:
                    # 刚才还是目录、现在打不开（被换掉了）：不往里走，当成挡路的东西。
                    found[rel] = ("other",)
                    continue
                try:
                    if virtualenv_at(child) and not ws.carried(rel):
                        # 名字不叫 .venv、venv 的虚拟环境：源节点不带它，这里留着的那份（员工在
                        # 这台机器上建的）也不看、不删。
                        continue
                    folders.add(rel)
                    visit(child, rel + "/", depth + 1)
                finally:
                    os.close(child)
            elif stat.S_ISLNK(info.st_mode):
                found[rel] = ("link", os.readlink(name, dir_fd=fd))
            elif stat.S_ISREG(info.st_mode):
                mode = stat.S_IMODE(info.st_mode) & 0o777
                entry = wanted.get(rel)
                same = (
                    entry is not None
                    and "link" not in entry
                    and entry["size"] == info.st_size
                    and int(entry.get("mode", 0o644)) & 0o777 == mode
                )
                found[rel] = (
                    "file",
                    info.st_size,
                    mode,
                    hash_at(ws, fd, name, rel) if same else None,
                )
            else:
                found[rel] = ("other",)

    visit(root, "", 0)
    return found, folders


def worktree_records(manifest):
    """清单里与 git worktree 有关的路径：工作树里的 .git 文件，和主仓库里记着工作树位置的
    <主仓库>/.git/worktrees/<名字>/gitdir。最后一遍据此让主仓库把两头的绝对路径改成这里的。"""
    found = []
    for entry in manifest:
        if "link" in entry:
            continue
        parts = PurePosixPath(entry["path"]).parts
        if parts[0] == STATE_DIR:
            # 会话状态镜像里的东西不是工作树（名字碰巧叫 .git 也不算）。
            continue
        if parts[-1] == ".git" or (
            len(parts) >= 4 and parts[-1] == "gitdir" and parts[-4:-2] == (".git", "worktrees")
        ):
            found.append(entry["path"])
    return found


def delta_manifest(ws, manifest):
    """这份清单是不是源节点按增量同步列的：请求带 delta，镜像以外的每个文件都带着 mtime
    （只有增量同步的清单才记）。"""
    return ws.delta_mode and all(
        "link" in entry
        or PurePosixPath(entry["path"]).parts[:1] == (STATE_DIR,)
        or type(entry.get("mtime")) is int
        for entry in manifest
    )


def plan(ws):
    guard(ws)
    final = ws.data.get("final") is True
    manifest = ws.data.get("manifest")
    stage = ws.stage()
    files, meta = stage / "files", stage / "transfer.json"
    ws.validate_manifest(manifest, files)
    listed = {entry["path"] for entry in manifest}
    for entry in manifest:
        link = entry.get("link")
        # 清单校验只放行一种绝对链接：带走的虚拟环境指向解释器的那个。本机没有这个解释器就整遍
        # 不做（平台改为不带依赖目录），不留下一个用不了的虚拟环境。
        if link and os.path.isabs(link) and not (os.path.isfile(link) and os.access(link, os.X_OK)):
            raise ws.error("目标节点上没有这个虚拟环境用的解释器")
        # 同目录的相对解释器链接（python3 -> python）：它指向的名字不在清单里（源上因解释器不认得
        # 被丢掉了），带过去就是悬空的，同样整遍不做。
        if (
            link
            and not os.path.isabs(link)
            and ws.interpreter_link(entry["path"], link)
            and str(PurePosixPath(entry["path"]).with_name(link)) not in listed
        ):
            raise ws.error("目标节点上没有这个虚拟环境用的解释器")
    if not delta_manifest(ws, manifest):
        # 整包复制的清单不带开发模式的 worktree、可克隆仓库里的文件也不在里面：拿它比对，
        # 最后一遍会把这些都当成源上没有的删掉。
        raise ws.error("迁移清单无效")
    wanted = {entry["path"]: entry for entry in manifest}
    if not final and any(PurePosixPath(name).parts[:1] == (STATE_DIR,) for name in wanted):
        # 会话状态镜像只随最后一遍走（那时没有哪一轮还能改它）。
        raise ws.error("迁移参数无效")
    parents = {str(p) for name in wanted for p in PurePosixPath(name).parents if str(p) != "."}
    load_delta_digests(ws.agent)
    root = open_root(ws)
    try:
        folds = folding(root)
        if folds:
            check_folded(ws, wanted, final, distinct=True)
        have, folders = tree(ws, root, wanted, final)
    finally:
        os.close(root)
        flush_delta_digests(ws.agent)
    need, remove, unchanged, size = [], [], 0, 0
    # 这里是文件、链接或管道，源上却是目录：挡着它下面的东西。
    blocking = {name for name in have if name in parents}
    for entry in manifest:
        name = entry["path"]
        current = have.get(name)
        if "link" in entry:
            kind = "link"
            if current == ("link", entry["link"]):
                unchanged += 1
                continue
        else:
            kind = "file"
            if current is not None and current[0] == "file" and current[3] == entry["hash"]:
                unchanged += 1
                continue
        if (current is not None and current[0] != kind) or name in folders:
            # 类型变了（文件 ↔ 链接，或这里原来是个目录、管道）：先删旧的，再落新的。
            # 预同步只增不删，这一项留给最后一遍。
            if not final:
                continue
            remove.append(name)
        elif not final and any(str(p) in blocking for p in PurePosixPath(name).parents):
            # 上面有东西挡着，要先删它才落得下去：也留给最后一遍。
            continue
        if kind == "file":
            size += entry["size"]
        need.append(entry)
    for name in have if final else ():
        if name in wanted:
            continue
        # 源上要的是目录、这里却是个文件或链接：挡路，必须删。其余源上没有的也删，只有凭据名的
        # 文件留着（它们本来就不随同步走，是这台节点自己的）；镜像目录里的不论叫什么都删。
        if (
            name in parents
            or PurePosixPath(name).parts[:1] == (STATE_DIR,)
            or not secret_name(name)
        ):
            remove.append(name)
    if folds:
        check_folded(ws, remove, final, distinct=False)
    if not stage.exists():
        sweep_stages(ws.root.parent)
    # 同一个暂存目录重新比对：之前记的「最后一遍做完了」和内联校验凭据不再算数。
    ws.agent.delta_applied.discard(str(stage))
    clear_stage_verified(ws.agent, stage)
    # 同一个迁移标识重来一遍：上一次的半截不要。
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(mode=0o700, parents=True)
    files.mkdir()
    meta.write_text(
        json.dumps(
            {
                "bot_id": ws.bot,
                "target": str(ws.root),
                "manifest": need,
                "direct": ws.direct_limits(),
                "delta": {
                    "remove": remove,
                    "final": final,
                    "worktrees": worktree_records(manifest),
                },
            }
        )
    )
    return {
        "need": [entry["path"] for entry in need],
        "bytes": size,
        "remove": len(remove),
        "unchanged": unchanged,
    }


def remove_entry(parent, name, walk, depth=0):
    """删掉 parent 下的一项：文件、链接、管道删它本身，目录沿着描述符往下删干净（不跟随链接）。
    每删一项都记在 walk 上（总量与时限）。不在了返回 False。"""
    walk.tick()
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        os.unlink(name, dir_fd=parent)
        return True
    if depth > MAX_DEPTH:
        raise OSError(errno.ELOOP, "directory too deep")
    fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        while True:
            # 边列边删时有的系统会漏项：每次列出一批删掉，再从头列，直到列空。
            batch = list(itertools.islice(names_in(fd), REMOVE_BATCH))
            if not batch:
                break
            for child in batch:
                remove_entry(fd, child, walk, depth + 1)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent)
    return True


def discard(root, parts, walk):
    """删掉本目录里的一项（文件、链接，或挡路的整个目录）。不在了、或它上面哪一级已经不是目录
    （那一级自己会被删掉），都算没有东西可删。返回是否删了东西。"""
    try:
        parent = open_parent(root, parts)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return False
        raise
    try:
        return remove_entry(parent, parts[-1], walk)
    finally:
        os.close(parent)


def prune(root, names, walk):
    """删完文件之后，把因此变空的目录也收掉（清单不记空目录）；非空的不动。"""
    seen = {
        str(parent)
        for name in names
        for parent in PurePosixPath(name).parents
        if str(parent) != "."
    }
    for rel in sorted(seen, key=lambda item: -item.count("/")):
        walk.tick()
        parts = rel.split("/")
        try:
            parent = open_parent(root, parts)
        except OSError:
            continue
        try:
            os.rmdir(parts[-1], dir_fd=parent)
        except OSError:
            pass
        finally:
            os.close(parent)


def mark_syncing(ws, root):
    """动手之前在标记里记下「正同步到一半」（workspace-info 报成 partial）。最后一遍收尾的
    Workspace.init 去掉；整包复制把目录整个换掉，也就没有了。

    记的是 true，不是迁移标识：标记员工写得到，重发的最后一遍做没做完不看它（见 apply）。
    经描述符重读的标记读不了、或记着别的员工，就不动手。"""
    try:
        fd = os.open(MARKER, READ_FLAGS, dir_fd=root)
    except OSError:
        raise ws.error(NO_BASELINE) from None
    try:
        info = os.fstat(fd)
        raw = None
        if stat.S_ISREG(info.st_mode) and info.st_size <= MARKER_LIMIT:
            raw = os.read(fd, MARKER_LIMIT + 1)
    finally:
        os.close(fd)
    current = parse_object(raw)
    if raw is None or len(raw) > MARKER_LIMIT or current.get("bot_id") != ws.bot:
        raise ws.error(NO_BASELINE)
    data = {**current, "syncing": True}
    # 标记可能与别的实例用户共用（见 workspace.replace_file），权限照原来的。
    mode = stat.S_IMODE(info.st_mode)
    temporary = f".coreman-tmp-{os.urandom(8).hex()}"
    fd = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | CLOEXEC, 0o666, dir_fd=root
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(json.dumps(data).encode())
            os.fchmod(f.fileno(), mode)
        os.replace(temporary, MARKER, src_dir_fd=root, dst_dir_fd=root)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=root)
        except OSError:
            pass
        raise


def clear_memory(root, walk):
    """记忆以平台上的快照为准（随后由 deploy-memory 部署）：这里留着的旧记忆先清掉，与整目录
    替换的结果一致。"""
    try:
        fd = os.open(MEMORY_DIR, DIR_FLAGS, dir_fd=root)
    except OSError:
        return
    try:
        names = []
        for name in names_in(fd):
            walk.tick()
            if name.endswith(".md"):
                names.append(name)
        for name in names:
            try:
                if stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    os.unlink(name, dir_fd=fd)
            except OSError:
                continue
    finally:
        os.close(fd)


def apply(ws):
    guard(ws)
    final = ws.data.get("final") is True
    tolerant = ws.data.get("tolerant") is True
    stage = ws.stage()
    if final and str(stage) in ws.agent.delta_applied:
        # 平台重发：这一遍守护进程自己记着已经做完了（不看员工写得到的标记）。
        return {"applied": 0, "removed": 0, "skipped": 0}
    if final and tolerant:
        raise ws.error("迁移参数无效")
    files, meta = stage / "files", stage / "transfer.json"
    if not meta.is_file():
        raise ws.error("迁移清单尚未建立")
    record = json.loads(meta.read_text())
    plan_record = record.get("delta")
    if (
        record["bot_id"] != ws.bot
        or record["target"] != str(ws.root)
        or not isinstance(plan_record, dict)
        or not isinstance(plan_record.get("remove"), list)
        or plan_record.get("final") is not final
        # 预同步只增不删：记着要删东西的不是预同步比对出来的。
        or (plan_record["remove"] and not final)
    ):
        raise ws.error("迁移清单或归属发生变化")
    entries = record["manifest"]
    ws.validate_manifest(entries, files, direct=record.get("direct") is True)
    # 名字先全部查完再动手：有一个不合格，整遍不做。
    doomed = [member(ws, name, final) for name in plan_record["remove"]]
    placed = {entry["path"]: member(ws, entry["path"], final) for entry in entries}
    worktrees = plan_record.get("worktrees") or []
    if not isinstance(worktrees, list):
        raise ws.error("迁移清单或归属发生变化")
    for name in worktrees:
        member(ws, name, False)
    ready, skipped = [], 0
    for entry in entries:
        ws.deadline.check()
        if "link" in entry:
            continue
        # 暂存目录在工作目录之外，是守护进程自己建的：unpack 已内联验过的免重读。
        staged = ws.path(entry["path"], files, transfer=True)
        if not verify_staged(ws, stage, entry["path"], staged, entry):
            if tolerant:
                # 预同步：源文件在打包途中变了或没了，这一份不要，留着旧的等第二遍。
                skipped += 1
                continue
            raise ws.error("迁移文件不完整或校验失败")
        staged.chmod(int(entry.get("mode", 0o644)) & 0o777)
        ready.append((entry, staged))
    links = [entry for entry in entries if "link" in entry]
    root = open_root(ws)
    try:
        if folding(root):
            # 动手之前：落的、删的名字按折叠后的写法再查一遍。
            check_folded(ws, placed, final, distinct=True)
            check_folded(ws, plan_record["remove"], final, distinct=False)
        if doomed or ready or links:
            mark_syncing(ws, root)
        walk = Walk(ws)
        removed = sum(1 for parts in doomed if discard(root, parts, walk))
        # 删空了的目录先收掉再落新的：不分大小写的盘上，只改了大小写的目录、换成同名（折叠后）
        # 文件的目录，不先收掉就落进旧目录里或落不下。
        prune(root, plan_record["remove"], walk)
        for entry, staged in ready:
            ws.deadline.check()
            parts = placed[entry["path"]]
            private = parts[0] == STATE_DIR
            parent = open_parent(root, parts, create=True, private=private)
            try:
                os.replace(staged, parts[-1], dst_dir_fd=parent)
            finally:
                os.close(parent)
        for entry in links:
            ws.deadline.check()
            parts = placed[entry["path"]]
            parent = open_parent(root, parts, create=True)
            try:
                try:
                    if os.readlink(parts[-1], dir_fd=parent) == entry["link"]:
                        continue
                    # 换掉一个指向别处的链接。
                    os.unlink(parts[-1], dir_fd=parent)
                except FileNotFoundError:
                    pass
                except OSError:
                    # 这里不是链接（比对之后被换成了别的）：最后一遍删掉它，预同步不删、跳过。
                    if not final:
                        skipped += 1
                        continue
                    remove_entry(parent, parts[-1], walk)
                os.symlink(entry["link"], parts[-1], dir_fd=parent)
            finally:
                os.close(parent)
        if final:
            clear_memory(root, walk)
    finally:
        os.close(root)
    if final:
        ws.deadline.check()
        ws.init(clear_syncing=True)
        # git worktree 两头记的都是源节点的绝对路径：与整包复制一样让主仓库改成这里的
        # （开发模式的 .coreman-worktrees/ 和员工自己建的都算）。尽力而为，修不了不影响同步结果：
        # 文件都落好、目录也初始化好了，这时到点（或平台不等了）只记一行，不算这一遍失败。
        try:
            ws.repair_worktrees([{"path": name} for name in worktrees])
        except ws.error:
            LOG.info("worktree repair stopped: out of time")
    if final:
        if len(ws.agent.delta_applied) >= APPLIED_LIMIT:
            ws.agent.delta_applied.clear()
        ws.agent.delta_applied.add(str(stage))
    clear_stage_verified(ws.agent, stage)
    shutil.rmtree(stage, ignore_errors=True)
    return {"applied": len(ready), "removed": removed, "skipped": skipped}


def skills(ws):
    """这些技能的文件在不在本目录里。Git 型看 .agents/skills/<名字>/SKILL.md，MCP 型看 .mcp.json
    里有没有这个服务。只读；逐级打开，路径上有链接的一律算不在（让平台照旧重装）。"""
    guard(ws)
    wanted = ws.data.get("skills")
    if not isinstance(wanted, list) or len(wanted) > MAX_SKILLS:
        raise ws.error("技能列表无效")
    asked = []
    for item in wanted:
        if not isinstance(item, dict):
            raise ws.error("技能列表无效")
        key, name, kind = item.get("id"), item.get("name"), item.get("kind")
        server = item.get("server", name)
        if (
            not isinstance(key, str)
            or not SKILL_KEY.fullmatch(key)
            or kind not in ("git", "mcp")
            or not all(isinstance(v, str) and SKILL_NAME.fullmatch(v) for v in (name, server))
        ):
            raise ws.error("技能列表无效")
        asked.append((key, name, kind, server))
    try:
        root = open_root(ws)
    except ws.error:
        # 不是本员工的目录：一个都不报，平台照旧全部重装。
        return {"present": []}
    servers, present = None, []
    try:
        for key, name, kind, server in asked:
            if kind == "git":
                found = False
                try:
                    parent = open_parent(root, (".agents", "skills", name, "SKILL.md"))
                except OSError:
                    parent = None
                if parent is not None:
                    try:
                        info = os.stat("SKILL.md", dir_fd=parent, follow_symlinks=False)
                        found = stat.S_ISREG(info.st_mode)
                    except OSError:
                        pass
                    finally:
                        os.close(parent)
            else:
                if servers is None:
                    config = parse_object(read_at(root, ".mcp.json", MCP_CONFIG_LIMIT))
                    servers = config.get("mcpServers")
                    servers = servers if isinstance(servers, dict) else {}
                found = isinstance(servers.get(server), dict)
            if found:
                present.append(key)
    finally:
        os.close(root)
    return {"present": present}
