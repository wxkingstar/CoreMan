"""cli-bin 里的 `pkill`：匹配范围大到会结束运行时守护进程本身的，拒绝执行。

一台节点上所有 AI 员工共用一个系统用户，写错的 pkill 会把别的员工、容器和虚拟机一起结束。最常见的是
macOS 上把选项写在匹配词后面（`pkill -f "next dev" -u $USER`）：BSD 的 getopt 到第一个匹配词就停，
后面的 `-u`、用户名全成了匹配词，命令行里带用户名的进程都会被结束。

判断办法：先用同样的参数跑一次 pgrep，结果里有守护进程就不执行。pgrep 出错或守护进程已换，照常执行。
只拦按名字调用的 pkill，不是安全边界。
"""

from __future__ import annotations

import os
import shutil


def command_script(daemon_pid: int, path: str | None = None) -> str | None:
    """守护进程写进 cli-bin 的 pkill；`path` 是不含 cli-bin 的 PATH。

    系统里没有 pkill 或 pgrep 时返回 None。
    """
    import shlex

    path = path if path is not None else os.environ.get("PATH", "")
    pkill, pgrep = shutil.which("pkill", path=path), shutil.which("pgrep", path=path)
    if not pkill or not pgrep:
        return None
    # pgrep 不认信号参数，去掉再查。-a：macOS 上连祖先进程一起列（否则漏掉守护进程），
    # Linux 上多打印命令行；两边第一列都是进程号。
    return f"""#!/bin/sh
# CoreMan 的 pkill 防误伤检查，由守护进程生成，请勿手工修改。
wide() (
  case "$1" in
    --signal) shift 2 ;;
    --signal=* | -[0-9]* | -[A-Z][A-Z]*) shift ;;
  esac
  {shlex.quote(pgrep)} -a "$@" 2>/dev/null | grep -q -E '^{daemon_pid}( |$)'
)
if wide "$@"; then
  cat >&2 <<'TIP'
已拦截，没有结束任何进程：这条 pkill 会匹配到本机的 CoreMan 运行时，也会误伤其他员工的进程。
选项要全部写在匹配词前面，匹配词只写一个，
并且只匹配你自己启动的进程，例如 pkill -f 'next dev.*3833'。
记得进程号时直接用 kill；拿不准就先用 pgrep -fl 看看会命中哪些。
TIP
  exit 2
fi
exec {shlex.quote(pkill)} "$@"
"""
