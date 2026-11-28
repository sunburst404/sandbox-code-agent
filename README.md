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

## 本机配置

将 `agent.example.yaml` 复制为仓库根目录的 `agent.local.yaml`，在里面填写 `model`、`api_key`、`base_url` 和 `sandbox_port`。默认配置文件已被 Git 忽略。Agent 和沙箱服务从各自的当前目录读取它，两边也都可以用 `--config PATH` 指向同一个文件。

`--model`、`--sandbox-port` 和服务端的 `--port` 可以覆盖对应配置。留空的 Key 和 Base URL 仍可通过模型供应商的环境变量提供。命令行切换到不同供应商时，Agent 使用新供应商的配置来源。

Agent 也可以设置 `sandbox_url: "http://127.0.0.1:18089"`，或传入 `--sandbox-url`。服务端仍用 `sandbox_port` 或 `--port` 选择监听端口，两者需要一致。命令行地址和端口不能同时指定；旧的 `--sandbox-port` 和配置文件保持可用。当前服务仅监听本机回环地址，因此 URL 只接受 `http://127.0.0.1:端口` 或 `http://localhost:端口`。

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

## 上传文件并导出报告

保持沙箱服务运行。升级到通用文件上传后，需要重启之前已启动的服务。示例使用仓库自带的 `examples/sales.csv`，Agent 会从本机配置读取模型和凭据。

```bash
.venv/bin/agent-app \
  --input examples/sales.csv --output examples/output/report.txt \
  --task '计算 CSV 中 value 列的合计，报告只写一行 total=数字。' && \
  cat examples/output/report.txt
```

`--input` 可以重复传入。文件按原名放到 `/workspace/input/`，例如上面的 CSV 在容器里是 `/workspace/input/sales.csv`。上传按字节传输，不限制扩展名，每个文件最多 1 MiB，同一次任务中的输入文件名要互不相同。能否读取某种格式取决于容器里可用的程序。

指定 `--output` 后，模型将报告写到 `/workspace/output/report.txt`。任务提交成功时，应用发布报告并将它下载到本机指定的路径，随后释放临时容器。报告上限为 1 MiB，且输出路径须为新路径。示例预期读到 `total=30`。

终端会显示报告的 `artifact_id`。只要沙箱服务的产物目录还在，即使容器已释放，也可以用同一个 `session_id` 和 `artifact_id` 请求 `GET /sandboxes/{session_id}/artifacts/{artifact_id}` 重新下载。

## Agent 与沙箱服务的 HTTP 接口

Agent 使用独立的 `sandbox_client.py` 调用服务。JSON 请求使用 `application/json`，文件上传使用 `application/octet-stream`。所有路径以配置的服务地址为前缀。

| 方法和路径 | 用途 |
| --- | --- |
| `POST /sandboxes` | 以 `{"session_id":"..."}` 创建或复用沙箱。 |
| `GET /sandboxes/{session_id}` | 查询绑定和容器状态。 |
| `DELETE /sandboxes/{session_id}` | 释放容器和会话绑定。 |
| `POST /sandboxes/{session_id}/commands` | 发送 `command` 和 `execution_id`，在容器内执行 Bash。 |
| `GET /sandboxes/{session_id}/executions/{execution_id}` | 查询已记录的执行，包括 `running`、`succeeded`、`failed`、`timed_out`、`infrastructure_error` 和 `interrupted`。 |
| `POST /sandboxes/{session_id}/input/{filename}` | 上传最多 1 MiB 的文件到 `/workspace/input/`。 |
| `POST /sandboxes/{session_id}/artifacts` | 发布 `/workspace/output/report.txt`，返回 `artifact_id`。 |
| `GET /sandboxes/{session_id}/artifacts/{artifact_id}` | 下载已发布的报告。 |
| `POST /sandboxes/{session_id}/artifacts/{artifact_id}/restore` | 将已发布报告导入当前容器。 |

命令正常结束时，退出码为零或非零都以 HTTP `200` 返回，分别对应 `succeeded` 和 `failed`。执行超时或基础设施故障返回 `502`，服务重启后结果未知的执行返回 `interrupted`，提交接口返回 `409`。客户端预先生成执行 ID，连接断开时查询同一 ID，不自动重跑；未找到或仍在运行时向调用者报告未完成。上传和发布也可能在响应丢失后结果未知。

## 持久对话和目录绑定

`--conversation` 创建或继续一个对话。首次运行时用 `--input-dir` 和 `--output-dir` 绑定本机目录，之后省略即可沿用。相对 `--input` 在输入目录下查找，相对 `--output` 写入输出目录。输入文件仍须通过 `--input` 指定。

```bash
.venv/bin/agent-app --conversation sales-demo --input-dir examples --output-dir examples/output \
  --input sales.csv --output first-report.txt --task '计算 CSV 的合计。'
.venv/bin/agent-app --conversation sales-demo --task '刚才的结果是多少？'
.venv/bin/agent-app --conversation sales-demo --list-artifacts
.venv/bin/agent-app --conversation sales-demo --download-artifact 产物ID
```

对话消息、目录路径和产物记录默认保存在 `~/.local/state/agent-app/conversations.sqlite3`。服务的产物文件保存在沙箱服务数据库旁。恢复对话需要使用同一个沙箱服务数据库。产物下载保存到绑定的输出目录，不覆盖已有文件；需要时可用 `--output-dir` 更换目录。

对话 ID 也是沙箱会话 ID，容器在空闲回收前可复用。容器回收后，之前传入的文件需要重新指定 `--input`。当前只保存成功完成的对话轮次，不自动恢复工作区草稿。SQLite 文件包含对话内容，应按本地数据妥善保存。

当前报告接口使用固定的 `/workspace/output/report.txt`。复用容器生成新报告时应明确要求模型覆盖该文件并验证内容，否则可能发布上一轮的报告。输入、输出目录是本机路径绑定，不会自动扫描或同步，也不会自动把目录内容提供给模型。

## 测试

用同一安装环境运行测试。集成测试使用实际 Docker、临时数据库和独立的会话容器。

```bash
.venv/bin/python -m unittest discover -s tests -v
```
