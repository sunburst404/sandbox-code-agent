# agent_app

单机 Agent 项目，包含 Agent 循环、LiteLLM 模型适配和直连本机 Docker 的沙箱管理服务。Agent 主体来自 [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) 的 `04d809ceab9df28f9adaed044884180159172930`，见 [MIT 许可证](LICENSE.md)。

## 安装

在仓库根目录用 Python 3.10 或更新版本安装。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/agent-app --help
```

Agent 默认把模型的 Bash 调用交给本机 Docker 沙箱服务。`--allow-local-shell` 可显式切换到宿主机调试。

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

## 运行一次真实模型任务

让沙箱服务继续运行。在另一个 Bash 终端进入仓库根目录。下面以 DeepSeek 为例，把 API Key 输入到终端提示中，输入内容不会回显。

```bash
read -rs -p 'DeepSeek API Key: ' DEEPSEEK_API_KEY
echo
export DEEPSEEK_API_KEY
.venv/bin/agent-app --model deepseek/deepseek-flash \
  --task '在沙箱里将 hello 写入 note.txt，再用另一次 Bash 调用读取该文件，并报告工作目录和读到的内容。'
```

输出会先显示沙箱会话 ID，成功时显示 `状态：Submitted` 和模型提交的答案。这个示例应报告 `/workspace` 和 `hello`。模型请求从 Agent 进程发出，任务命令在容器中运行。服务端口改动时给 Agent 传入 `--sandbox-port`。

加 `--verbose` 或 `-v` 可在终端查看每轮模型请求的消息和工具定义、模型返回的内容和工具调用，以及实际执行的沙箱命令、输出和退出码。详细日志写到 stderr，最终状态和回答仍写到 stdout。日志隐藏认证字段与 API Key，但会包含任务和工具输出内容。

默认使用临时会话并在退出时释放容器。如果要在后续命令或下一次任务里访问同一个容器的工作区，传入 `--session-id demo`，容器保留至空闲回收或显式释放。复用会话 ID 会复用仍存活的容器，Agent 每次调用仍开启一次新对话。

## 测试

用同一安装环境运行测试。集成测试使用实际 Docker、临时数据库和独立的会话容器。

```bash
.venv/bin/python -m unittest discover -s tests -v
```
