# agent_app

单机 Agent 项目，包含 Agent 循环、LiteLLM 模型适配和直连本机 Docker 的沙箱管理服务。Agent 主体来自 [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) 的 `04d809ceab9df28f9adaed044884180159172930`，见 [MIT 许可证](LICENSE.md)。

## 安装

在仓库根目录用 Python 3.10 或更新版本安装。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/agent-app --help
```

当前 Agent 的任务入口通过 `--allow-local-shell` 显式启用宿主机命令。下面的 Docker 沙箱服务已经可以独立使用，Agent 转发命令的适配器待接入。

## 启动 Docker 沙箱服务

需要支持 `fcntl` 的 Python 环境、可访问的本机 Docker，以及已准备好的 `python:3.12-slim` 镜像。镜像需要包含 `python3` 和 `/bin/bash`。

```bash
.venv/bin/agent-app-sandbox
```

服务默认监听 `127.0.0.1:18089`，把沙箱状态和执行记录存到 `~/.local/state/agent-app/sandboxes.sqlite3`。可以用 `--db` 指定实验数据库，或用 `--port` 避开已运行的服务。Bash 默认超时 5 秒，可用 `--command-timeout` 调整。

在另一终端创建沙箱，执行命令，查询结果并释放容器。

```bash
base=http://127.0.0.1:18089
curl -fsS "$base/sandboxes" -H 'Content-Type: application/json' \
  -d '{"session_id":"demo"}'
curl -fsS "$base/sandboxes/demo/commands" -H 'Content-Type: application/json' \
  -d '{"execution_id":"demo-1","command":"pwd; echo hello"}'
curl -fsS "$base/sandboxes/demo/executions/demo-1"
curl -fsS -X DELETE "$base/sandboxes/demo"
```

执行结果包含退出码以及各自最多保留 16 KiB 原始字节的 stdout 和 stderr。容器释放后，SQLite 仍保留执行记录。Python 执行、CSV 上传和报告产物接口也在服务中。

## 测试

用同一安装环境运行测试。集成测试使用实际 Docker、临时数据库和独立的会话容器。

```bash
.venv/bin/python -m unittest discover -s tests -v
```
