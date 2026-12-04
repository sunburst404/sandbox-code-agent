# Sandbox Code Agent

Sandbox Code Agent 是一个单机代码执行 Agent。你可以用自然语言描述任务，并提供本地文件, Agent 会在沙箱中运行 Bash 或 Python，根据执行结果继续处理，最后把报告或生成的文件交付到本机。
例如，你可以让它汇总销售 CSV、把数据整理成 Markdown 表格，或生成带合计公式的 Excel 报告。

项目支持持久对话和工作区复用，可以接着上一轮的文件继续做。已交付的产物保存在本地，沙箱释放后仍可按 ID 下载。终端会实时显示执行进度，JSON 日志可用于回看模型请求、工具调用和失败原因。

## 安装

在仓库根目录用 Python 3.10 或更新版本安装。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/agent-app --help
```

`--sandbox-backend docker` 选用项目自带的 Docker 沙箱服务。`--allow-local-shell` 启用宿主机 Bash 调试。

## 本机配置

将 `agent.example.yaml` 复制为仓库根目录的 `agent.local.yaml`。填写模型侧的 `model`、`api_key`、`base_url`，以及 OpenSandbox 的 `opensandbox_url` 和 `opensandbox_api_key`。默认配置文件已被 Git 忽略，也可以用 `--config PATH` 指定。

`--model` 和 `--opensandbox-url` 可以覆盖对应配置。模型的 Key 和 Base URL 留空时可通过供应商环境变量提供。`opensandbox_api_key` 留空时读取 `OPEN_SANDBOX_API_KEY`。命令行切换到不同模型供应商时，Agent 使用新供应商的配置来源。

可在 `agent.local.yaml` 配置三个时限，单位均为秒。以下是默认值。

```yaml
command_timeout_seconds: 10
sandbox_ttl_seconds: 600
model_timeout_seconds: 90
```

`command_timeout_seconds` 限制 OpenSandbox 内单次 Bash 执行。`sandbox_ttl_seconds` 从沙箱创建起计算，最少 60 秒，且应大于命令时限。服务端也可能限制允许的 TTL 上限。`model_timeout_seconds` 独立传给单次模型 API 请求，模型请求超时会记录为 `ModelTimeout` 并结束本轮。旧 Docker 后端的 Bash 和空闲回收时限通过 `agent-app-sandbox --command-timeout` 和 `--idle-ttl` 设置。

## 启动 OpenSandbox 并运行任务

在同一台机器上准备 Docker 和 `uv`，然后在仓库根目录生成 OpenSandbox 的 Docker 配置。已有 OpenSandbox 服务时，可以直接在 `agent.local.yaml` 填写该服务的地址和密钥。 [OpenSandbox 快速开始](https://github.com/opensandbox-group/OpenSandbox#getting-started)

```bash
uvx opensandbox-server init-config ./opensandbox.local.toml --example docker
```

在生成的配置里将 `[server]` 的 `host` 设置为 `127.0.0.1`，`port` 设置为 `18088`，并给 `api_key` 设置一个自选密钥。在 `agent.local.yaml` 中将 `opensandbox_api_key` 设为同一个值。默认地址为 `http://127.0.0.1:18088`。自定义镜像需要 `/bin/bash` 和 `python3`。

在一个终端启动服务。

```bash
uvx opensandbox-server --config ./opensandbox.local.toml
```

在另一个终端进入仓库根目录，运行 Agent。

```bash
.venv/bin/agent-app --verbose \
  --task '在工作区创建一份内容为 hello 的笔记，核对文件内容并报告工作目录。'
```

Agent 默认每轮创建一个沙箱，在任务退出时请求销毁。指定 `--reuse-workspace` 可续用未到期的工作区。同轮命令从 `/workspace` 启动新的 Bash 进程，并共享文件。容器权限和网络隔离由 OpenSandbox 服务端配置决定。

模型用 `bash` 执行命令，完成任务后用 `submit` 提交给用户的最终答复。`submit` 由 Agent 在本机处理。指定 `--output` 时，CLI 在提交后导出固定报告。通过 `publish_file` 交付的其他文件在调用该工具时保存。

终端默认实时显示正在等待模型还是执行哪个工具，并显示轮次、耗时和结果。进度写到 stderr，`--no-progress` 可关闭。

`--verbose` 或 `-v` 在任务结束时将带时间戳的交互记录写入当前目录的 `agent-trace.json`，再次运行会覆盖。可用 `--trace-file PATH` 指定其他文件。日志保留原始退出码，区分普通非零退出、确认的超时、信号终止和结果未知。运行达到限额时，日志会记录具体的限制项。日志会清理认证字段与 API Key，并记录任务及工具输出。

## 启动 Docker 沙箱服务

使用旧的 Docker 后端时，需要可访问的本机 Docker 以及已准备好的 `python:3.12-slim` 镜像。镜像需要包含 `python3` 和 `/bin/bash`。

```bash
.venv/bin/agent-app-sandbox
```

服务默认监听 `127.0.0.1:18089`，把沙箱状态和执行记录存到 `~/.local/state/agent-app/sandboxes.sqlite3`。可用 `--db` 指定数据库，或用 `--port` 修改端口。Bash 默认超时 5 秒，可用 `--command-timeout` 调整。Agent 用 `--sandbox-backend docker`，可用 `--sandbox-port` 或 `--sandbox-url` 指定服务地址。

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

## 用 Docker 后端运行模型任务

让沙箱服务继续运行。在另一个 Bash 终端进入仓库根目录。下面以 DeepSeek 为例，把 API Key 输入到终端提示中，输入内容不会回显。

```bash
read -rs -p 'DeepSeek API Key: ' DEEPSEEK_API_KEY
echo
export DEEPSEEK_API_KEY
.venv/bin/agent-app --sandbox-backend docker --model deepseek/deepseek-flash \
  --task '在沙箱里将 hello 写入 note.txt，再用另一次 Bash 调用读取该文件，并报告工作目录和读到的内容。'
```

输出会先显示沙箱会话 ID，成功时显示 `状态：Submitted` 和模型提交的答案。这个示例应报告 `/workspace` 和 `hello`。模型请求从 Agent 进程发出，任务命令在容器中运行。服务端口改动时给 Agent 传入 `--sandbox-port`。

Docker 可用 `--session-id demo` 在空闲回收前复用容器中的工作区。延续模型历史用 `--conversation`。

## 上传文件并导出报告

保持 OpenSandbox 服务运行。示例使用仓库自带的 `examples/sales.csv`，Agent 会从本机配置读取模型和凭据。

```bash
.venv/bin/agent-app \
  --input examples/sales.csv --output examples/output/report.txt \
  --task '计算 CSV 中 value 列的合计，报告只写一行 total=数字。' && \
  cat examples/output/report.txt
```

`--input` 可以重复传入。文件按原名放到 `/workspace/input/`，例如上面的 CSV 在容器里是 `/workspace/input/sales.csv`。上传按字节传输，不限制扩展名，每个文件最多 1 MiB，同一次任务中的输入文件名要互不相同。能否读取某种格式取决于容器里可用的程序。

指定 `--output` 后，模型将报告写到 `/workspace/output/report.txt`。任务提交成功时，应用发布报告并将它下载到本机指定的路径，随后释放临时容器。报告上限为 1 MiB，且输出路径须为新路径。示例预期读到 `total=30`。

搭配 `--conversation` 时，OpenSandbox 报告会登记为产物并显示 `artifact_id`。单次任务可用 `--output` 直接保存到本机。

## 旧 Docker 沙箱服务的 HTTP 接口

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
| `POST /sandboxes/{session_id}/artifacts/files` | 使用 `{"filename":"summary.txt"}` 发布 `/workspace/output/` 里指定的单个文件。 |
| `GET /sandboxes/{session_id}/artifacts` | 按会话列出已登记的产物，包含文件名、大小和发布时间。 |
| `GET /sandboxes/{session_id}/artifacts/{artifact_id}` | 下载已发布的报告。 |
| `POST /sandboxes/{session_id}/artifacts/{artifact_id}/restore` | 将已发布报告导入当前容器。 |

命令正常结束时，退出码为零或非零都以 HTTP `200` 返回，分别对应 `succeeded` 和 `failed`。执行超时或基础设施故障返回 `502`，服务重启后结果未知的执行返回 `interrupted`，提交接口返回 `409`。客户端预先生成执行 ID，连接断开时查询同一 ID，不自动重跑；未找到或仍在运行时向调用者报告未完成。上传和发布也可能在响应丢失后结果未知。

## 持久对话和目录绑定

`--conversation` 创建或继续一个对话。首次运行时用 `--input-dir` 和 `--output-dir` 绑定本机目录，之后省略即可沿用。相对 `--input` 在输入目录下查找，相对 `--output` 写入输出目录。也可以让模型通过文件工具选择输入和产物。

```bash
.venv/bin/agent-app --conversation sales-demo --input-dir examples --output-dir examples/output \
  --input sales.csv --output first-report.txt --task '计算 CSV 的合计。'
.venv/bin/agent-app --conversation sales-demo --task '刚才的结果是多少？'
.venv/bin/agent-app --conversation sales-demo --list-artifacts
.venv/bin/agent-app --conversation sales-demo --download-artifact 产物ID
```

对话消息、目录路径及 OpenSandbox 产物的字节和索引默认保存在 `~/.local/state/agent-app/conversations.sqlite3`。沙箱销毁后，列出和下载产物只需要该数据库。产物下载写入绑定的输出目录，并保留已存在的文件；可用 `--output-dir` 指定新的目录。

OpenSandbox 默认每轮分配新的沙箱 ID。同一对话会延续已提交的历史、目录绑定和已发布产物。模型可按 ID 调用 `restore_artifact` 将当前对话中的 OpenSandbox 产物复制到本轮 `/workspace/input/`。输入目录中的其他文件仍可按需上传。

当对话历史超过 `--history-chars`（默认 16000 字符）时，Agent 发给模型的请求会把旧轮次压成任务及结果摘要，最近两轮保留完整消息和工具调用。此预算作用于旧历史，最近两轮自身可能超过它。SQLite 保留完整的成功轮次，`--history-chars 0` 可关闭压缩。

`--last-attempt` 显示最近一次运行的任务结果 `status`、产物交付 `delivery` 和沙箱清理 `cleanup`，以及最后一个工具的结果。模型提交后，即使导出或清理失败，任务结果仍是 `Submitted`，CLI 以非零退出码报告失败的环节。若产物已有 ID，可指定新的 `--output-dir` 并用 `--download-artifact ID` 重新下载。清理失败且记录了沙箱 ID 时，可单独执行 `--retry-cleanup`。

每次任务会打印一个运行 ID，`--verbose` 的日志也包含该 ID。持久对话在 SQLite 中保留每次运行的开始和结束时间、工作区决策、最近工具、交付和清理状态。升级时会把已有的最近一次记录迁入历史，其时间字段为空。JSON 交互日志仍按指定路径覆盖。

```bash
.venv/bin/agent-app --conversation sales-demo --list-runs
.venv/bin/agent-app --conversation sales-demo --show-run RUN_ID
```

最近一次任务在提交前失败或中断时，`--resume` 可继续该任务，并沿用上次的 `--input` 和 `--output` 参数，命令行可以覆盖这些参数。若最后一个工具已经发出且结果未知，只有显式传入 `--resume --retry-unknown` 才能继续。

想同时保留草稿和中间文件时，在需要共享工作区的每一轮使用 `--reuse-workspace`。Agent 按对话和 OpenSandbox 服务配置记录工作区。复用时沿用创建时确定的到期时间。沙箱过期或服务确认已删除时，本轮创建新的工作区。

终端和交互日志会记录 OpenSandbox 的决策原因，例如已重连、没有匹配绑定、旧工作区到期或服务返回 HTTP 404。找到旧绑定时，决策带有旧沙箱 ID。运行记录也会保存本轮最终使用的沙箱 ID。

```bash
.venv/bin/agent-app --conversation sales-demo --last-attempt
.venv/bin/agent-app --conversation sales-demo --resume
.venv/bin/agent-app --conversation drafts --reuse-workspace --task '在 /workspace 创建一份草稿。'
.venv/bin/agent-app --conversation drafts --reuse-workspace --task '继续修改刚才的草稿。'
```

用以下命令列出对话，查看绑定目录和工作区到期时间，再释放保留的 OpenSandbox 工作区。释放后仍可继续对话和下载已发布的产物。

```bash
.venv/bin/agent-app --list-conversations
.venv/bin/agent-app --conversation drafts --show-conversation
.venv/bin/agent-app --conversation drafts --release-workspace
```

Docker 对话可以在空闲回收前复用容器。Docker 产物保存在原沙箱服务数据库旁，查询时使用 `--sandbox-backend docker` 和原服务。生成新报告时确保本轮重写 `/workspace/output/report.txt`。

## 让模型选择文件

启动沙箱服务后，用示例目录中的 `sales.csv` 和 `inventory.csv` 运行任务。模型可以调用 `list_inputs` 查看文件名与大小，再通过 `upload_input` 按文件 ID 上传。文件上传到沙箱后，模型可用 Bash 在 `/workspace/output/` 生成文件，并调用 `publish_file` 选择需要交付的单个文件。已发布文件会保存到绑定的输出目录，且不会覆盖已有文件。

```bash
.venv/bin/agent-app --verbose --conversation file-choice-demo \
  --input-dir examples --output-dir examples/output \
  --task '只上传 sales.csv，计算 value 列合计。生成 summary.txt 和 debug.txt，只交付 summary.txt。'

.venv/bin/agent-app --conversation file-choice-demo --list-artifacts
```

`--verbose` 将文件工具调用、沙箱上传和发布记录写入 `agent-trace.json`。`--list-artifacts` 显示产物 ID、文件名、大小（字节）和发布时间。重复运行示例时可选择新的 `--output-dir`，避免与现有文件同名。

文件选择和发布支持绑定目录下一层的普通文件，每个文件最多 1 MiB。模型选定文件后才会从目录上传。也可以用 `--input` 显式指定预上传文件，用 `--output` 在提交后自动导出固定报告。

## 测试

用同一安装环境运行测试。集成测试使用实际 Docker、临时数据库和独立的会话容器。

```bash
.venv/bin/python -m unittest discover -s tests -v
```
