#!/bin/sh
# 从构建时使用的依赖清单提取直接依赖，不在沙箱启动时运行 pip。
set -eu
cd "$(dirname "$0")"
packages=$(awk -F '==' '/^[[:alnum:]]/ {printf "%s ", $1}' requirements.txt)
docker build --label "agent-app.packages=$packages" -t agent-sandbox:analysis "$@" .
