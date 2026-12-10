# Sandbox Code Agent

Sandbox Code Agent 是一个单机代码执行 Agent。你可以用自然语言描述任务，并提供本地文件, Agent 会在沙箱中运行 Bash 或 Python，根据执行结果继续处理，最后把报告或生成的文件交付到本机。

项目支持持久对话和工作区复用，可以接着上一轮的文件继续做。已交付的产物保存在本地，沙箱释放后仍可按 ID 下载。终端会实时显示执行进度，JSON 日志可用于回看模型请求、工具调用和失败原因。

## 支持的沙箱

Agent 支持两种 Bash 执行后端，并可同时接入独立的 Capability Sandbox 来委托任务。

| 运行方式 | 如何启用 | 用途 |
| --- | --- | --- |
| OpenSandbox 托管（默认） | `--sandbox-backend opensandbox`，也可省略 | 由 OpenSandbox 服务管理容器。Agent 可连接本机启动或已有的服务，按需创建工作区，也可按对话复用未到期的工作区。 |
| 自建 Docker 沙箱 | 运行 `agent-app-sandbox`，再用 `--sandbox-backend docker` | 由项目自带的 HTTP 服务管理容器，支持会话复用、空闲回收，以及按执行 ID 查询结果。 |
| Capability Sandbox（可选委托） | 配置独立服务并启用 `delegate_job`，见下方示例 | 外层模型把任务和授权输入交给独立沙箱内的 Agent，收回指定产物。纯委托任务可以直接交付，无需启动 Bash 工作区。 |

## 安装

在仓库根目录用 Python 3.10 或更新版本安装。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/agent-app --help
```

`--allow-local-shell` 启用宿主机 Bash 调试。

## 本机配置

将 `agent.example.yaml` 复制为仓库根目录的 `agent.local.yaml`。填写模型侧的 `model`、`api_key`、`base_url`，以及 OpenSandbox 的 `opensandbox_url` 和 `opensandbox_api_key`。默认配置文件已被 Git 忽略，也可以用 `--config PATH` 指定。

`--model` 和 `--opensandbox-url` 可以覆盖对应配置。模型的 Key 和 Base URL 留空时可通过供应商环境变量提供。`opensandbox_api_key` 留空时读取 `OPEN_SANDBOX_API_KEY`。命令行切换到不同模型供应商时，Agent 使用新供应商的配置来源。

可在 `agent.local.yaml` 配置三个时限，单位均为秒。以下是默认值。

```yaml
command_timeout_seconds: 10
sandbox_ttl_seconds: 600
model_timeout_seconds: 90
```

`command_timeout_seconds` 限制 OpenSandbox 内单次 Bash 执行。`sandbox_ttl_seconds` 从沙箱创建起计算，最少 60 秒，且应大于命令时限。服务端也可能限制允许的 TTL 上限。`model_timeout_seconds` 独立传给单次模型 API 请求，模型请求超时会记录为 `ModelTimeout` 并结束本轮。自建 Docker 沙箱的 Bash 和空闲回收时限通过 `agent-app-sandbox --command-timeout` 和 `--idle-ttl` 设置。

## 使用 OpenSandbox 托管沙箱（默认）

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

Agent 在首次需要直接使用工作区时创建沙箱，在任务退出时请求销毁。指定 `--reuse-workspace` 可续用未到期的工作区。同轮命令从 `/workspace` 启动新的 Bash 进程，并共享文件。容器权限和网络隔离由 OpenSandbox 服务端配置决定。

模型用 `bash` 执行命令，完成任务后用 `submit` 提交给用户的最终答复。`submit` 由 Agent 在本机处理。指定 `--output` 时，CLI 在提交后导出固定报告。通过 `publish_file` 交付的其他文件在调用该工具时保存。

终端默认实时显示正在等待模型还是执行哪个工具，并显示轮次、耗时和结果。进度写到 stderr，`--no-progress` 可关闭。

`--verbose` 或 `-v` 在任务结束时将带时间戳的交互记录写入当前目录的 `agent-trace.json`，再次运行会覆盖。可用 `--trace-file PATH` 指定其他文件。日志保留原始退出码，区分普通非零退出、确认的超时、信号终止和结果未知。运行达到限额时，日志会记录具体的限制项。日志会清理认证字段与 API Key，并记录任务及工具输出。

## 使用自建 Docker 沙箱

需要可访问的本机 Docker 和 `python:3.12-slim` 镜像。在仓库根目录启动项目自带的沙箱服务。

```bash
.venv/bin/agent-app-sandbox
```

服务默认监听 `127.0.0.1:18089`，将容器状态和执行记录保存在 `~/.local/state/agent-app/sandboxes.sqlite3`。可以用 `--db` 或 `--port` 修改。Bash 默认超时 5 秒，容器默认空闲 300 秒后回收。

在另一终端运行 Agent。模型和凭据沿用 `agent.local.yaml`，可通过 `--sandbox-port` 或 `--sandbox-url` 指定服务地址。

```bash
.venv/bin/agent-app --sandbox-backend docker --session-id demo \
  --task '在工作区创建一份内容为 hello 的笔记，核对文件内容并报告工作目录。'
```

再次使用 `--session-id demo` 可在空闲回收前复用容器中的文件。需要同时延续模型历史时，用 `--conversation` 代替 `--session-id`。执行结果可按执行 ID 查询，容器回收后执行记录仍保存在 SQLite 中。

## 上传文件并导出报告

保持 OpenSandbox 服务运行。示例使用仓库自带的 `examples/sales.csv`，Agent 会从本机配置读取模型和凭据。

```bash
.venv/bin/agent-app \
  --input examples/sales.csv --output examples/output/report.txt \
  --task '计算 CSV 中 value 列的合计，报告只写一行 total=数字。' && \
  cat examples/output/report.txt
```

`--input` 可以重复传入。Agent 能在宿主直接读取这些授权输入。`read_input` 支持分页读取 UTF-8 文本，以及用 `view=table` 获取 CSV 列名、数据记录数和样本行。读取和预览可以在 OpenSandbox 服务未启动时完成。

首次需要直接使用工作区时，`--input` 的文件按原名上传到 `/workspace/input/`。上传按字节传输，每个文件最多 1 MiB，同一次任务中的输入文件名要互不相同。

指定 `--output` 后，模型将报告写到 `/workspace/output/report.txt`。任务提交成功时，应用发布报告并将它下载到本机指定的路径，随后释放临时容器。报告上限为 1 MiB，且输出路径须为新路径。示例预期读到 `total=30`。

搭配 `--conversation` 时，OpenSandbox 报告会登记为产物并显示 `artifact_id`。单次任务可用 `--output` 直接保存到本机。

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

文件选择和发布支持绑定目录下一层的普通文件，每个文件最多 1 MiB。`read_input` 可以读取用 `list_inputs` 选中的文件，`upload_input` 可以将它带入沙箱。也可以用 `--input` 显式指定授权文件，用 `--output` 在提交后自动导出固定报告。

## 委托给 Capability Sandbox 内置 Agent

有独立启动的 Capability Sandbox 服务时，可在 `agent.local.yaml` 设置 `capability_sandbox_url: "http://127.0.0.1:8787"`。在宿主 Agent 进程中设置 `CAPABILITY_SANDBOX_ADMIN_TOKEN` 为该网关的 `ADMIN_TOKEN`。真实委托使用 Capability Sandbox 的 `live` 模式。`mock` 模式只运行其固定销售报告流程。

带上 `--conversation` 和 `--output-dir` 后，Agent 可以通过 `delegate_job` 委托执行并接收产物。

```bash
.venv/bin/agent-app --conversation sales-delegation \
  --input examples/sales.csv --output-dir examples/output/delegation \
  --task '请统计销售数据，交付一份名为 summary.json 的汇总。' --verbose
```

模型可以用 `bash` 在常用工作区亲自执行，也可以用 `delegate_job` 把目标、所需文件名和最多一个输入交给内置 Agent。委托直接从宿主传递输入，网关在委托工作目录中将它保存为 `input.csv`。Agent 下载任务声明的产物并保存到当前对话，模型收到任务状态和产物元数据。纯委托任务可以直接交付，恢复产物到 OpenSandbox 核验时才需要启动 OpenSandbox。固定报告模式 `--output` 使用原有的工作区导出流程。

`delegation_wait_seconds` 默认是 120，含排队时间。等候结束时任务可能仍在运行，可以在同一对话用已有 `job_id` 继续收取。提交响应丢失时，CLI 会停下并提示到网关核对，避免重复提交。委托产物仍可通过 `--list-artifacts` 和 `--download-artifact` 管理。

## 测试

用同一安装环境运行测试。集成测试使用实际 Docker、临时数据库和独立的会话容器。

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## 项目来源

Agent 主体基于 [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) 的 `04d809ceab9df28f9adaed044884180159172930`，通过 LiteLLM 调用模型。见 [MIT 许可证](LICENSE.md)。
