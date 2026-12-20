"""通用工作区文件传输。"""
import hashlib
import subprocess

from sandbox_common.contract import WORKSPACE_ROOT, input_path


class SandboxFileError(Exception):
    def __init__(self, status, message):
        """保存可以直接返回给调用方的文件操作错误。"""
        super().__init__(message)
        self.status = status


def relative_path(path, *, root=False):
    if path == WORKSPACE_ROOT and root:
        return "."
    path = path.removeprefix(WORKSPACE_ROOT + "/")
    try:
        if len(path.encode()) > 2048:
            raise ValueError
        for part in path.split("/"):
            input_path(part)
    except ValueError as error:
        raise SandboxFileError(400, "需要 /workspace 内的合法路径") from error
    return path


# 会话锁覆盖整个操作，调用前检查无活动用户进程。路径始终用位置参数传递。
FILE_COMMAND = r"""
set -eu
op=$1
path=$2
limit=$3
while [ "${path#*/}" != "$path" ]; do
    dir=./${path%%/*}
    path=${path#*/}
    [ ! -L "$dir" ] || exit 42
    if [ "$op" = write ] && [ ! -e "$dir" ]; then mkdir "$dir"; fi
    [ -d "$dir" ] || exit 41
    cd -P "$dir"
done
file=./$path
[ ! -L "$file" ] || exit 42
if [ "$op" = write ]; then
    [ ! -e "$file" ] || [ -f "$file" ] || exit 42
    tmp=$(mktemp .upload-XXXXXXXX)
    trap 'rm -f "$tmp"' EXIT
    cat > "$tmp"
    [ "$(stat -c %s "$tmp")" = "$4" ] || exit 43
    mv -f "$tmp" "$file"
    exit 0
fi
[ -e "$file" ] || exit 41
if [ "$op" = list ]; then
    [ -d "$file" ] || exit 42
    cd -P "$file"
    count=0
    for item in ./* ./.[!.]* ./..?*; do
        [ ! -L "$item" ] || continue
        if [ -d "$item" ]; then kind=directory
        elif [ -f "$item" ]; then kind=file
        else continue; fi
        count=$((count + 1))
        [ "$count" -le 256 ] || exit 43
        printf '%s\0%s\0%s\0' "${item#./}" "$kind" "$(stat -c %s "$item")"
    done
    exit 0
fi
[ -f "$file" ] || exit 42
size=$(stat -c %s "$file")
[ "$size" -le "$limit" ] || exit 43
if [ "$op" = stat ]; then
    stat -c '%s %i %y %z' "$file"
    sha256sum < "$file"
else
    head -c "$((limit + 1))" "$file"
fi
"""


def operate(sandbox, op, path, data=b""):
    path = relative_path(path, root=op == "list")
    limit = sandbox.config.files.max_file_size
    if len(data) > limit:
        raise SandboxFileError(413, "文件超过大小上限")
    if not sandbox.idle():
        raise SandboxFileError(409, "工作区仍有进程运行，暂时无法传输文件")
    if op == "write":
        sandbox.check_space(len(data))
    result = subprocess.run(
        ["docker", "exec", "-i", "-w", WORKSPACE_ROOT, sandbox.container_id, "/bin/sh", "-c",
         FILE_COMMAND, "files", op, path, str(limit), str(len(data))],
        input=data, capture_output=True, timeout=10,
    )
    if result.returncode == 41:
        raise SandboxFileError(404, "目录或文件不存在")
    if result.returncode == 42:
        raise SandboxFileError(400, "拒绝符号链接、特殊文件或错误的路径类型")
    if result.returncode == 43:
        raise SandboxFileError(413, "文件大小或目录条目数超过上限")
    if result.returncode:
        raise RuntimeError("容器文件操作失败：" + result.stderr.decode(errors="replace")[:500])
    raw = result.stdout
    if op == "read":
        if len(raw) > limit:
            raise SandboxFileError(413, "文件超过大小上限")
        return raw
    if op == "list":
        fields = raw.split(b"\0")[:-1]
        return [{"name": name.decode(errors="replace"), "type": kind.decode(), "size": int(size)}
                for name, kind, size in zip(*[iter(fields)] * 3)]
    info = {"path": WORKSPACE_ROOT + "/" + path, "size_bytes": len(data)}
    if op == "stat":
        info.update(size_bytes=int(raw.split()[0]), version=hashlib.sha256(raw).hexdigest(), type="file")
    return info
