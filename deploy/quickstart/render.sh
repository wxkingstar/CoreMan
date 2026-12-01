#!/usr/bin/env bash
# 渲染快速体验版 compose.yaml：render.sh <镜像前缀> <标签>
# 前缀为空得到本地镜像名（coreman-api:<标签>）；发布时为 ghcr.io/<owner>/。
set -euo pipefail
if [[ $# -ne 2 ]]; then
  echo "用法：render.sh <镜像前缀> <标签>" >&2
  exit 2
fi
prefix="$1"
tag="$2"
if [[ ! "$tag" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]]; then
  echo "标签不合法：${tag}" >&2
  exit 2
fi
if [[ -n "$prefix" && ! "$prefix" =~ ^[a-z0-9._/-]+/$ ]]; then
  echo "镜像前缀须以 / 结尾：${prefix}" >&2
  exit 2
fi
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sed -e "s|__IMAGE_PREFIX__|${prefix}|g" -e "s|__IMAGE_TAG__|${tag}|g" "$here/compose.yaml"
