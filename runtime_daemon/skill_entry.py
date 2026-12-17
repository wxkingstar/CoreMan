"""只在技能沙箱内启动；参数和变量由守护进程走标准输入一次性交付。"""

import json
import os
import resource
import runpy
import sys


def main() -> None:
    for kind, limit in (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_CPU, 15),
        (resource.RLIMIT_AS, 256 * 1024 * 1024),
        (resource.RLIMIT_FSIZE, 8 * 1024 * 1024),
        (resource.RLIMIT_NOFILE, 64),
        (resource.RLIMIT_NPROC, 0),
    ):
        resource.setrlimit(kind, (limit, limit))
    request = json.load(sys.stdin)
    sys.argv = ["/skill/" + request["entrypoint"], *request["args"]]
    os.environ.update(request["env"])
    runpy.run_path(sys.argv[0], run_name="__main__")


if __name__ == "__main__":
    main()
