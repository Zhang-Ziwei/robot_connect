#!/usr/bin/env bash
# 把本目录下 robot_connect/ 里的内容覆盖进一个已经停止的容器。
#
# 用法:
#   tools/docker_overlay/docker_overlay.sh <容器名> [容器内目录]
#
# 先把要更新的文件放进 tools/docker_overlay/robot_connect/，目录结构按容器内 /app 来放。
# 容器内目录默认 /app。只复制 robot_connect 里面的内容，不把 robot_connect 这个名字再套一层。
# 同名文件会被覆盖；容器里多出来、源目录没有的文件会留下来。
# 容器必须是停止状态。正在运行时拒绝执行。
#
# 示例:
#   tools/docker_overlay/docker_overlay.sh robot_connect2.1_arm
#   tools/docker_overlay/docker_overlay.sh robot_connect2.1_arm /app

set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 ]]; then
    echo "用法: $0 <容器名> [容器内目录]" >&2
    exit 2
fi

name=$1
dest=${2:-/app}
src=$(cd "$(dirname "$0")" && pwd)/robot_connect

if ! command -v docker >/dev/null 2>&1; then
    echo "未找到 docker 命令" >&2
    exit 1
fi

if [[ ! -d $src ]]; then
    echo "待复制目录不存在: $src" >&2
    exit 1
fi

shopt -s dotglob nullglob
items=()
for item in "$src"/*; do
    base=$(basename "$item")
    if [[ $base == .gitkeep ]]; then
        continue
    fi
    items+=("$item")
done

if [[ ${#items[@]} -eq 0 ]]; then
    echo "还没有要复制的内容。请把文件放进: $src" >&2
    exit 1
fi

if ! docker container inspect "$name" >/dev/null 2>&1; then
    echo "容器不存在: $name" >&2
    echo "现有容器:" >&2
    docker ps -a --format '  {{.Names}}  {{.Status}}' >&2
    exit 1
fi

state=$(docker inspect -f '{{.State.Status}}' "$name")
if [[ $state != "exited" && $state != "created" ]]; then
    echo "容器 $name 当前是 $state，不是停止状态。先执行: docker stop $name" >&2
    exit 1
fi

echo "源目录: $src"
echo "目标:   $name:$dest"
echo "状态:   $state"
echo "开始覆盖..."

for item in "${items[@]}"; do
    echo "  $(basename "$item")"
    docker cp "$item" "$name:$dest/"
done

echo "覆盖完成。容器仍保持停止。"
echo "启动: docker start $name"
