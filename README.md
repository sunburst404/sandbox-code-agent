# Sandbox Code Agent

Sandbox Code Agent 是一个单机代码执行 Agent。它可以读取用户授权的文件，在隔离工作区运行代码，按对话复用工作区，并把选定的产物交付到本机。外层模型通过 LiteLLM 调用。Agent 主体基于 [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) 的 `04d809ceab9df28f9adaed044884180159172930`，见 [MIT 许可证](LICENSE.md)。

## 两种执行模式

同一个 Sandbox Server 管理容器、工作卷、文件和空闲回收。

| 模式 | 模型和工具循环 | 适用场景 |
| --- | --- | --- |
| `--mode external`（默认） | 宿主 Agent 调用模型，通过 HTTP 执行容器命令 | 本机文件预览、交互式分析 |
| [`--mode internal`](#内置-agent-与后台任务) | 容器内 Agent 自主执行，通过宿主机网关调用模型 | 任务委托、后台执行、断线后取回结果 |

[五条执行链路详解](docs/execution-flows.md)涵盖宿主机分析、内置任务交付、依赖安装、MCP 和联网查询。

## 源码导览

默认运行两个进程。Agent 调用本机 HTTP 接口，沙箱服务负责操作 Docker。关闭 Agent 后，服务仍能管理会话和回收容器。

| 目录 | 先读这些文件 | 职责 |
| --- | --- | --- |
| [sandbox_agent](src/sandbox_agent/) | [入口](src/sandbox_agent/__main__.py) → [任务流程](src/sandbox_agent/runtime.py) → [工具组装](src/sandbox_agent/setup.py) → [模型循环](src/sandbox_agent/agent.py) | 读取授权输入，管理对话和产物，按需打开工作区 |
| [sandbox_client](src/sandbox_client/) | [docker.py](src/sandbox_client/docker.py)、[http.py](src/sandbox_client/http.py) | 命令和文件传输，后台任务见 [jobs.py](src/sandbox_client/jobs.py) |
| [sandbox_server](src/sandbox_server/) | [server.py](src/sandbox_server/server.py) → [manager.py](src/sandbox_server/manager.py) → [execution.py](src/sandbox_server/execution.py) | 解析 HTTP 请求，维护会话绑定，执行容器命令。SQLite 存储见 [store.py](src/sandbox_server/store.py) |
| [sandbox_common](src/sandbox_common/) | [settings.py](src/sandbox_common/settings.py)、[contract.py](src/sandbox_common/contract.py) | 共用配置、文件名约定和 [Agent 循环](src/sandbox_common/agent_core.py) |
| [internal_agent](src/internal_agent/) | [容器入口](src/internal_agent/__main__.py) | 使用 Bash、提交回答和产物 |
| 内置任务 | [调度](src/sandbox_server/jobs.py)、[UDS 任务通道](src/sandbox_server/runner.py)、[模型工具](src/sandbox_server/gateway.py)、[任务存储](src/sandbox_server/job_store.py) | 任务调度、模型请求和进度持久化 |

例如，模型第一次调用 `bash` 时，[Workspace.ensure_ready()](src/sandbox_agent/workspace.py) 先创建或复用容器，再上传显式输入。客户端随后发送命令。自建服务按执行 ID 保存结果，连接中断时客户端可以按原 ID 查询。

## 安装

在仓库根目录用 Python 3.10 或更新版本安装。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/agent-app --help
```

`--allow-local-shell` 启用宿主机 Bash 调试。

## 本机配置

将 `agent.example.yaml` 复制为仓库根目录的 `agent.local.yaml`。填写模型侧的 `model`、`api_key`、`base_url`。默认配置文件已被 Git 忽略，也可以用 `--config PATH` 指定。

`--model` 和 `--sandbox-url` 可以覆盖对应配置。模型的 Key 和 Base URL 留空时可通过供应商环境变量提供。命令行切换到不同模型供应商时，Agent 使用新供应商的配置来源。

`agent.local.yaml` 中的 `model_timeout_seconds` 限制单次模型请求，默认 90 秒。请求超时会记录为 `ModelTimeout` 并结束本轮。

沙箱服务通过 `--command-timeout` 限制单次命令时长，通过 `--idle-ttl` 设置从最后活动时间起算的空闲回收时限。命令超时且工作区成功保留时，Agent 会将超时信息、已捕获的输出和返回码 `-1` 交给模型，由模型决定下一步。

## 使用自建 Docker 沙箱（默认）

需要可访问的本机 Docker 和本地镜像，默认使用 `python:3.12-slim`。在仓库根目录启动项目自带的沙箱服务。

```bash
.venv/bin/agent-app-sandbox
```

服务默认监听 `127.0.0.1:18089`，将容器状态和执行记录保存在 `~/.local/state/agent-app/sandboxes.sqlite3`。可以用 `--db` 或 `--port` 修改。Bash 默认超时 5 秒，容器默认空闲 300 秒后回收。

在另一终端运行 Agent。模型和凭据沿用 `agent.local.yaml`，可通过 `--sandbox-port` 或 `--sandbox-url` 指定服务地址。

```bash
.venv/bin/agent-app --session-id demo \
  --task '在工作区创建一份内容为 hello 的笔记，核对文件内容并报告工作目录。'
```

再次使用 `--session-id demo` 可在空闲回收前复用容器中的文件。需要同时延续模型历史时，用 `--conversation` 代替 `--session-id`。执行结果可按执行 ID 查询，容器回收后执行记录仍保存在 SQLite 中。

Docker 工作区禁网，以非 root 用户运行，根文件系统只读，并限制 CPU、内存和进程数。服务进程重启后可找回仍在运行的容器。容器回收后，工作区里的临时文件随之消失，已发布的产物留在宿主机。

### 服务配置与镜像

服务读取当前目录的 `sandbox.yaml`，缺省值见 [sandbox.example.yaml](sandbox.example.yaml)。可用 `--config` 指定其他文件，命令行的端口、数据库、命令超时和空闲 TTL 覆盖文件中的值。服务只监听本机回环地址。模型配置仍由 Agent 从 `agent.local.yaml` 读取。两个进程的端口需要一致。

例如，在已有 `redis:7.0-alpine` 镜像的机器上，可以用下面的配置验证无 Python 的执行环境。服务覆盖镜像原入口，只运行 init 和 sleep，不启动 Redis。

```yaml
sandbox:
  image: redis:7.0-alpine
  shell: /bin/sh
  execution:
    timeout: 10
    kill_grace: 2
```

镜像必须已经在本机。容器需要支持非 root 执行、只读根目录、可写的 `/workspace` 命名卷、`sleep infinity`、`/bin/sh`、所选 Shell 及常见工具（timeout、cat、mkdir、mv、rm、stat、head、mktemp、sha256sum、du、df、chmod）。启动时检查工作目录和工具，记录能找到的 python3、node、java、go。模型沿用 `bash` 工具名，使用服务配置的 Shell。优先写可移植的 sh 语法。普通 Docker Volume 不继承原 tmpfs 的 noexec 挂载选项。

每个持久对话按服务地址绑定随机沙箱 UUID。不同数据库中新建的同名对话互相独立。可用 `--show-conversation` 查看绑定 ID，实际容器可能已被回收。旧版按名称绑定的临时容器不会自动接管。更换镜像、Shell、工作目录或资源配置并重启服务后，旧配置的容器需先释放或等待回收。先交付重要文件，再执行以下命令。

```bash
.venv/bin/agent-app --conversation demo --release-workspace
```

### 数据分析和文档处理镜像（可选）

在项目根目录构建一次，使用独立的 [sandbox.analysis.yaml](sandbox.analysis.yaml) 启动服务。原来的轻量镜像仍是默认值。切换前先停掉占用同一端口的服务，使用新对话验证。

```bash
images/analysis/build.sh
.venv/bin/agent-app-sandbox --config sandbox.analysis.yaml
```

构建需要下载字体和 [Python 依赖](images/analysis/requirements.txt)。可在构建时指定软件源，例如 `--build-arg DEBIAN_MIRROR=https://mirrors.aliyun.com/debian --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple`。运行时仍然禁网、非 root、根目录只读。分析配置使用 1 核 CPU、768 MiB 内存、128 MiB 卷软限制、30 秒单次命令超时和 600 秒空闲回收。构建脚本将直接依赖名写入镜像标签，重建后请重启服务。

| 任务 | 预装工具 |
|---|---|
| 数据汇总、Excel 报表 | pandas、NumPy、openpyxl |
| 中文图表和图片 | Matplotlib（Agg）、文泉驿正黑、Pillow |
| PDF 文字和表格提取 | pdfplumber，扫描件需另配 OCR |
| Word 文档读写 | python-docx（.docx） |

另开终端，配置好模型后执行以下示例。

```bash
.venv/bin/agent-app --conversation sales-analysis \
  --input examples/sales.csv --output-dir examples/output \
  --task '帮我整理这份销售数据，做一份带合计的 Excel 明细表和一张中文柱状图，两个文件都保存到本地。'
```

### 命令、文件与恢复

在服务启动后，以下命令可以独立测试 Docker 执行，不需要模型密钥。测试创建随机会话，并在结束后释放。

```bash
.venv/bin/python - <<'PY'
from sandbox_client.docker import SandboxEnvironment

env = SandboxEnvironment(18089, None)
try:
    env.start()
    print(env.environment)
    env.write_file("input/note.txt", b"hello")
    print(env.execute({"command": "cat /workspace/input/note.txt"}))
    print(env.list_files("input"))
finally:
    env.close()
PY
```

服务启动时从本地镜像元数据读取 Python 版本和可选的依赖标签。能力接口只读取内存，不创建会话、卷或容器。Agent 每次运行缓存一次成功的查询，将有效配置和可用的镜像信息提供给模型。服务离线时仍可本地预览，开始传输时必须能获取策略。

```bash
curl -sS http://127.0.0.1:18089/capabilities | python3 -m json.tool
```

Docker 服务的 `sandbox.files.max_file_size` 默认 8 MiB，限制单文件上传和下载。`sandbox.files.max_input_total` 默认 32 MiB，由 Agent 按单次任务累计检查，含通过目录上传和恢复的文件。独立 HTTP 调用不携带任务 ID，仅检查单文件和卷空间。宿主机另外保留 128 MiB 显式输入保护上限。

每次创建工作区时，服务使用 SQLite 中随机生成的容器名创建同名卷，初始化目录权限后以 UID 65534 运行任务。上传前按临时文件所需空间检查卷占用和磁盘可用空间，超限返回 507。命令结束后按 du 统计已分配空间，超限返回 workspace_warning，仍允许下载和执行清理命令。软限制不能阻止单条命令写满磁盘。没有全局并发数量上限。

显式释放、空闲回收和临时任务收尾都会删除容器和对应的卷。清理失败保留 deleting 记录供后台重试。再次申请将得到空工作区。已发布至持久对话的文件由 Agent 保存在本地 SQLite，独立于容器的生命周期。

`POST /sandboxes` 创建或连接工作区，`GET /sandboxes/{session_id}` 查询状态，`DELETE /sandboxes/{session_id}` 释放资源。以下接口均在 `/sandboxes/{session_id}` 下。

| 请求 | 约定 |
| --- | --- |
| POST `/commands` | JSON 包含 command、可选 execution_id、cwd 和 timeout。cwd 使用 /workspace 下现有的绝对路径，超时只能缩短。同一执行 ID 对应的内容、路径和时限必须一致。 |
| GET `/executions/{execution_id}` | 查询已提交请求，不重新执行。 |
| PUT / GET `/files?path=...` | 传输二进制原文，上传使用 application/octet-stream。相对路径从 /workspace 开始，支持嵌套目录。 |
| HEAD `/files?path=...` | 读取普通文件的 Content-Length 和 ETag。 |
| GET `/directories?path=...` | 最多列出一层 256 项，省略链接和特殊文件。 |

容器内 timeout 先终止命令。宿主机同时排空并截断两个流，默认每个保留 16 KiB。超时响应保留 HTTP 502 和 timed_out 状态。如果 workspace_state 为 retained，Agent 会收到超时前的输出并可继续执行。宿主机等待额外的宽限期和 5 秒，无法确认清理时尝试删除容器。异常中断的会话禁止复用，最早在空闲 TTL 与 150 秒两者较长的期限后回收。

文件传输与命令共用会话锁。服务只在 Docker 进程检查确认仅剩 init 和 sleep 时操作文件，因此长驻后台进程会阻止文件传输。写入使用同目录临时文件再替换。请使用可信的本机镜像，避免其他程序同时直接操作受管理的容器。服务没有多租户认证。

## 上传文件并导出报告

保持所选沙箱服务运行。示例使用仓库自带的 `examples/sales.csv`，Agent 会从本机配置读取模型和凭据。

```bash
.venv/bin/agent-app \
  --input examples/sales.csv --output examples/output/report.txt \
  --task '计算 CSV 中 value 列的合计，报告只写一行 total=数字。' && \
  cat examples/output/report.txt
```

每个 `--input` 授权一个文件。Agent 启动任务时读取原始字节，首次使用工作区时自动上传全部显式输入。只想上传模型选中的文件时，使用 `--input-dir` 配合 `list_inputs` 和 `upload_input`。

`read_input` 在宿主机预览文件，本身不会启动容器。默认 `view=auto`，实现见 [preview.py](src/sandbox_agent/preview.py)。

| 输入 | 预览行为 |
|---|---|
| UTF-8 文本、源码、Markdown | 每次最多 4000 字符，按 `next_offset` 继续 |
| JSON 对象或数组 | 按内容识别，附带根类型和顶层元素数，保留分页原文 |
| CSV、TSV、PSV | 首条记录作为列名，返回数据行数和最多 5 行、12 列样本，每格最多 80 字符 |
| 二进制或非 UTF-8 内容 | 返回文件名、大小和 `requires_sandbox=true`，模型可通过 Bash 在沙箱中解析 |

可用 `view=text` 查看原文，或用 `view=table` 预览其他以逗号、制表符、分号或竖线分隔的文本。格式识别采用启发式规则。宿主机不会打开 Office 文档或运行输入代码。复杂文档需要对应的镜像依赖，见上面的分析镜像。预览和命令结果会进入模型上下文，使用 `--verbose` 时也会写入日志。


首次需要直接使用工作区时，`--input` 的文件按原名上传到 `/workspace/input/`。上传按字节传输，单文件大小由沙箱服务限制，同一次任务中的输入文件名要互不相同。

指定 `--output` 后，模型将报告写到 `/workspace/output/report.txt`。任务提交成功时，应用发布报告并将它下载到本机指定的路径，随后释放临时容器。输出路径须为新路径。示例预期读到 `total=30`。

搭配 `--conversation` 时，报告会登记为产物并显示 `artifact_id`。单次任务可用 `--output` 直接保存到本机。

## 持久对话和目录绑定

`--conversation` 创建或继续一个对话。首次运行时用 `--input-dir` 和 `--output-dir` 绑定本机目录，之后省略即可沿用。相对 `--input` 在输入目录下查找，相对 `--output` 写入输出目录。也可以让模型通过文件工具选择输入和产物。

```bash
.venv/bin/agent-app --conversation sales-demo --input-dir examples --output-dir examples/output \
  --input sales.csv --output first-report.txt --task '计算 CSV 的合计。'
.venv/bin/agent-app --conversation sales-demo --task '刚才的结果是多少？'
.venv/bin/agent-app --conversation sales-demo --list-artifacts
.venv/bin/agent-app --conversation sales-demo --download-artifact 产物ID
```

对话消息、目录路径及已发布产物的字节和索引默认保存在 `~/.local/state/agent-app/conversations.sqlite3`。沙箱销毁后，列出和下载产物只需要该数据库。产物下载写入绑定的输出目录，并保留已存在的文件；可用 `--output-dir` 指定新的目录。

同一对话会延续已提交的历史、目录绑定和已发布产物。模型可按 ID 调用 `restore_artifact` 将当前对话中已保存的本地产物复制到本轮 `/workspace/input/`。输入目录中的其他文件仍可按需上传。

当对话历史超过 `--history-chars`（默认 16000 字符）时，Agent 发给模型的请求会把旧轮次压成任务及结果摘要，最近两轮保留完整消息和工具调用。此预算作用于旧历史，最近两轮自身可能超过它。SQLite 保留完整的成功轮次，`--history-chars 0` 可关闭压缩。

`--last-attempt` 显示最近一次运行的任务结果 `status`、产物交付 `delivery` 和沙箱清理 `cleanup`，以及最后一个工具的结果。模型提交后，即使导出或清理失败，任务结果仍是 `Submitted`，CLI 以非零退出码报告失败的环节。若产物已有 ID，可指定新的 `--output-dir` 并用 `--download-artifact ID` 重新下载。清理失败且记录了沙箱 ID 时，可单独执行 `--retry-cleanup`。

每次任务会打印一个运行 ID，`--verbose` 的日志也包含该 ID。持久对话在 SQLite 中保留每次运行的开始和结束时间、工作区信息、最近工具、交付和清理状态。升级时会把已有的最近一次记录迁入历史，其时间字段为空。JSON 交互日志仍按指定路径覆盖。

```bash
.venv/bin/agent-app --conversation sales-demo --list-runs
.venv/bin/agent-app --conversation sales-demo --show-run RUN_ID
```

最近一次任务在提交前失败或中断时，`--resume` 可继续该任务，并沿用上次的 `--input` 和 `--output` 参数，命令行可以覆盖这些参数。若最后一个工具已经发出且结果未知，只有显式传入 `--resume --retry-unknown` 才能继续。

同一对话连接相同的 Docker 服务时会自动复用工作区。空闲回收会删除容器和对应的数据卷，下次使用时创建空工作区。需要长期保存的文件请先发布。

```bash
.venv/bin/agent-app --conversation sales-demo --last-attempt
.venv/bin/agent-app --conversation sales-demo --resume
.venv/bin/agent-app --conversation drafts --task '在 /workspace 创建一份草稿。'
.venv/bin/agent-app --conversation drafts --task '继续修改刚才的草稿。'
```

用以下命令列出对话，查看绑定目录和 Docker 会话 ID，再释放工作区。释放后仍可继续对话和下载已发布的产物。

```bash
.venv/bin/agent-app --list-conversations
.venv/bin/agent-app --conversation drafts --show-conversation
.venv/bin/agent-app --conversation drafts --release-workspace
```

Docker 对话可以在空闲回收前复用容器。已移除旧版 /exec、/input、/output 和 /artifacts 路由，仅存在旧服务的产物不会自动迁移。生成新报告时确保本轮重写 `/workspace/output/report.txt`。

## 让模型选择文件

启动沙箱服务后，用示例目录中的 `sales.csv` 和 `inventory.csv` 运行任务。模型可以调用 `list_inputs` 查看文件名与大小，再通过 `upload_input` 按文件 ID 上传。文件上传到沙箱后，模型可用 Bash 在 `/workspace/output/` 生成文件，并调用 `publish_file` 选择需要交付的单个文件。已发布文件会保存到绑定的输出目录，且不会覆盖已有文件。

```bash
.venv/bin/agent-app --verbose --conversation file-choice-demo \
  --input-dir examples --output-dir examples/output \
  --task '只上传 sales.csv，计算 value 列合计。生成 summary.txt 和 debug.txt，只交付 summary.txt。'

.venv/bin/agent-app --conversation file-choice-demo --list-artifacts
```

`--verbose` 将文件工具调用、沙箱上传和发布记录写入 `agent-trace.json`。`--list-artifacts` 显示产物 ID、文件名、大小（字节）和发布时间。重复运行示例时可选择新的 `--output-dir`，避免与现有文件同名。

文件选择和发布支持绑定目录下一层的普通文件，传输大小遵循沙箱服务配置。`read_input` 可以读取用 `list_inputs` 选中的文件，`upload_input` 可以将它带入沙箱。也可以用 `--input` 显式指定授权文件，用 `--output` 在提交后自动导出固定报告。

## 内置 Agent 与后台任务

### 启动

从项目根目录操作。先按上面的步骤配置 `agent.local.yaml`。模型配置由服务进程读取，默认路径相对于服务启动目录，可在 [sandbox.internal.yaml](sandbox.internal.yaml) 的 `internal_agent.model_file` 指定其他路径。密钥也可由服务进程的供应商环境变量提供。

```bash
# 已有 agent-sandbox:analysis 时跳过第一行
sh images/analysis/build.sh
docker build -f images/internal/Dockerfile -t agent-sandbox:internal .
.venv/bin/agent-app-sandbox --config sandbox.internal.yaml
```

同一个服务接收外部命令和内置任务。默认端口为 18089，如果该端口上已有旧版本服务，先停止旧服务。只做外部执行时可继续使用 `sandbox.analysis.yaml`，无需配置服务端模型。修改容器内代码后要重新构建镜像并释放旧工作区，已有容器仍运行创建时使用的镜像。

### 同步任务和多轮文件复用

在另一个终端进入项目根目录。第一轮可以重复指定 `--input` 传入多份文件，原名保留。第二轮沿用对话和文件。

```bash
.venv/bin/agent-app --mode internal --conversation orders \
  --input examples/sales.csv --output-dir examples/output/orders --verbose \
  --task '帮我核对销售金额，交付一份列出明细和总额的 report.md。'

.venv/bin/agent-app --mode internal --conversation orders \
  --task '请打开刚才的 report.md，核实最高的单笔金额。只需要文字回答。'
```

CLI 通过 `POST /jobs` 提交任务、历史快照和文件，通过 SSE 查看进度。Sandbox Server 把输入放进 `/workspace/input/`，用 `docker exec` 在禁网容器里启动一次 Python 进程，检查进程退出码和任务结果。模型服务可能收到文件内容和工具输出，请只提供允许传给模型的文件。

`internal_agent.max_concurrent_jobs` 控制同时执行的内置任务数，默认 2，设为 1 可串行执行。修改后重启服务。不同会话的任务按入队顺序领取，超出并发数时留在 SQLite 等待。同一会话已有排队或执行中的任务时，提交新任务返回 HTTP 409。此配置不限制保留的空闲容器数量。

### 调度与健康检查

```bash
curl -sS -i http://127.0.0.1:18089/health
```

接口检查 SQLite 可读性和内置任务线程状态。正常时返回 HTTP 200，数据库读取失败、工作线程缺失、正在恢复或调度器正在停止时返回 HTTP 503。它不探测 Docker 守护进程和模型供应商。

- `workers` 给出配置数、存活数和恢复中的线程数。恢复中的线程也计入存活数。仅启用外部模式时该字段为 `null`。
- `jobs` 在启用内置模式时列出排队、运行和收集中的任务数。`sandboxes.registered` 是本机数据库中的会话记录数。
- 领取异常时，工作线程从 0.1 秒开始退避，间隔最多 5 秒。已执行任务的终态写入失败时只补写终态。意外中断后，已提交产物的任务可恢复为完成，其余已领取任务标记为中断。
- 同一会话共用可重入锁，不同会话独立加锁。最后一个持有者和等待者离开后，锁可被回收。

### 内置任务通信

需要同机 Linux Docker 支持 Unix 域套接字目录挂载。升级时重建内置镜像并重启服务。旧工作区缺少挂载，会被保留。请先使用新的对话名，或在备份所需文件后显式释放旧工作区。

- 每个内置容器单独只读挂载宿主机 `~/.cache/agent-app/uds/<容器名>/` 到 `/run/agent/`。外部执行容器不挂载。每次任务开启一个临时 HTTP 监听器，任务结束移除 `gateway.sock`，回收容器时移除目录。
- [容器客户端](src/internal_agent/client.py) 通过 UDS 调用 `POST /task` 一次性领取任务和临时令牌。后续请求携带令牌。只有宿主机持有真实模型密钥。
- `/llm/chat` 请求模型，`/event` 上报工具进度，`/capability` 用调用 ID 引用宿主机保存的原始工具参数，`/result` 提交结果。此通道不提供创建、删除容器等管理接口。

`submit` 可以只返回文字，也可声明 `/workspace/output/` 下的普通文件名。服务先把产物存入 SQLite，再按策略保留或释放工作区。CLI 指定 `--output-dir` 后导出文件，同名文件不会覆盖。内置模式只接收显式 `--input` 指定的文件，`--input-dir` 仅用来解析相对文件名。

复用工作区时，服务会在任务开始前为输出目录内可传输的普通文件计算 SHA-256 摘要（最多 256 个）。同名且内容未变的文件不能作为本轮新产物提交，Agent 会收到错误并可继续处理。需要原样取回历史文件时，请使用旧任务 ID 和 `--download-job`。同名报告更新后请选用新的本地输出目录，避免覆盖前一版。

- **带对话**时按对话、服务和模式复用工作区。前一轮脚本和草稿可用，Python 变量随进程退出而消失。切换模式会保留对话，但使用不同容器。要跨模式共享文件，先下载产物再通过 `--input` 传入。
- **不带对话**时任务结束即释放容器和卷。任务回答和已发布产物仍可按 ID 查询。
- **空闲回收**会删除容器和卷，下次新建空工作区。运行期间会话锁保护工作区。单条命令超时会把已捕获输出和错误交给模型。整个任务超时或无法确认进程已退出时会清理工作区，未发布文件可能丢失。

### 内置 Agent 的受控联网和依赖安装

容器保持 `--network none`。内置模式固定提供七个工具，`bash` 和 `submit` 在容器内处理，其余五个由 [宿主机网关](src/sandbox_server/capabilities.py) 处理。服务配置省略 `internal_agent` 下的 `web`、`packages` 或 `mcp` 时，对应能力默认关闭。[sandbox.internal.yaml](sandbox.internal.yaml) 已开启这三项，作用于该服务上的所有内置任务。修改配置后重启服务。

| 工具 | 调用方式 | 示例配置的每任务限制 |
| --- | --- | --- |
| `web_search` | 传入公开查询词，由 Token Plan 搜索并返回带来源的摘要 | 与抓取合计 5 次，每次 30 秒 |
| `web_fetch` | 传入公开 URL 和可选提取目标，返回阿里云抓取工具的页面摘录 | 与搜索共享配额 |
| `install` | 传入 PyPI 包名数组，可指定 `名称==版本` | 3 次，每次 60 秒，累计 32 MiB wheel，含缓存命中 |

联网需要在服务端 `agent.local.yaml` 配置 Token Plan 的专属 Key、`model: openai/auto` 和 `base_url: https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`。每次联网单独调用阿里云 Responses API，会消耗套餐额度。按[百炼网页抓取说明](https://help.aliyun.com/zh/model-studio/web-extractor)，抓取请求同时启用搜索和网页提取。配额统计网关请求次数，一次请求可能触发多个云端工具。未实际执行工具、URL 不匹配或超时时返回错误，宿主机不会自行访问目标网页。

调用 `install` 时，[容器转发器](src/internal_agent/package_relay.py) 临时监听容器的随机回环端口。pip 通过本地索引请求 `/packages/simple/{name}/`，由转发器经 UDS 访问[宿主机 PyPI 代理](src/sandbox_server/packages.py)。网关仅返回 wheel 候选，将链接重写为内部文件地址，校验摘要并缓存。pip 根据容器环境选择版本、解析依赖、安装到 `/workspace/.deps`。安装后关闭转发器并上报 `/install/finish`，其余时间拒绝软件源请求。

Bash 子进程通过 `PYTHONPATH` 复用工作区的动态依赖。回收时依赖随卷删除，宿主机缓存保留。再次显式执行 `install` 会重新查询索引。没有兼容 wheel、版本冲突或超过额度时安装可能失败。校验摘要只能验证文件与索引一致，第三方包仍可能执行不可信代码并读取当前工作区。搜索词、网页地址和包名会发送给外部服务，请避免处理含敏感信息的任务。SSE 和 SQLite 记录工具名、状态和耗时，不记录网关请求正文。

```bash
.venv/bin/agent-app --mode internal --conversation gateway-demo \
  --output-dir examples/output/gateway-demo --verbose \
  --task '我在整理 Python 培训笔记。请查找 PEP 427 的官方标题和链接，打开 https://docs.python.org/3/library/csv.html 核对页面标题，再用 humanize 演示 1234567 的千分位显示。整理成 note.md 交付。'
```

### 调用宿主机上的 MCP 工具

从项目目录使用 `sandbox.internal.yaml` 启动服务，默认的 [knowledge 示例](src/sandbox_server/knowledge_mcp.py) 只列出和读取 `examples/knowledge` 直接下属的 Markdown、TXT、CSV 和 JSON 普通文件。读取限 UTF-8 和 16 KiB，拒绝符号链接。

```bash
.venv/bin/agent-app --mode internal --input examples/sales.csv \
  --output-dir examples/output/mcp-demo --verbose \
  --task '请查阅本地知识库里的销售简报规范，按规范用上传的 sales.csv 整理一份简报，交付 report.md。'
```

1. 容器沿用 UDS 的 `POST /capability`，仅传模型工具调用 ID。宿主机从已记录的模型回复取回参数。
2. `mcp_list({})` 列出已授权工具和参数 JSON Schema，可选传入 `server` 筛选。调用示例为 `mcp_call({"server":"knowledge","tool":"read_document","arguments":{"name":"report.md"}})`。
3. [MCPProvider](src/sandbox_server/mcp_provider.py) 使用官方 SDK 在宿主机按次启动本地 stdio 服务，校验服务名、工具白名单和参数，返回结构化结果或文本，调用完成关闭子进程。每次调用相互独立，无法跨调用维护数据库事务。示例配置下，发现和执行共用每任务 8 次额度，每次 20 秒，结果最多 32 KiB。

接入其他本地 MCP 服务时，在 `internal_agent.mcp.servers` 下新增配置并重启。下面的路径、环境变量名和工具名需要匹配实际安装的服务。省略 `command` 时使用 Sandbox Server 的 Python 解释器。

```yaml
inventory:
  command: /opt/inventory/bin/stock-mcp
  args: []
  pass_env: [STOCK_READONLY_DSN]
  allowed_tools: [inventory]
```

只有可信的本地程序可以加入配置，它们以宿主机服务用户的身份运行。数据库请使用只读账号和受限查询工具，工具名白名单无法限制通用 SQL 工具的查询权限。仅在宿主机设置凭据，避免在工具结果中返回凭据或敏感数据。工具结果会进入模型上下文。当前不支持远程 MCP URL。

### 后台提交、进度与下载

```bash
.venv/bin/agent-app --mode internal --conversation monthly --detach \
  --input examples/sales.csv --task '把销售数据整理成 Excel，交付带合计的明细表。'
.venv/bin/agent-app --list-jobs

# 将 JOB_ID 换成终端打印的任务 ID
.venv/bin/agent-app --show-job JOB_ID
.venv/bin/agent-app --conversation monthly --watch-job JOB_ID
.venv/bin/agent-app --conversation monthly --download-job JOB_ID --output-dir examples/output/monthly
.venv/bin/agent-app --mode internal --conversation monthly --release-workspace
```

默认同步等待和 `--watch-job` 都用 SSE 显示模型轮次、工具起止和交付事件。`--verbose` 保存进度和结果，不记录完整的内置模型请求。断线后客户端通过 `Last-Event-ID` 重连。重新执行 `--watch-job` 会从头回放。关闭终端只停止等待。后台任务完成后，带原对话查询、下载或继续对话会把回答和产物同步回本地对话数据库。单独用任务 ID 也能查询服务端结果。

| HTTP 接口 | 用途 |
| --- | --- |
| `POST /jobs` | 提交时携带 `X-Agent-Job: 1`。multipart 表单包含 JSON 字段 `request` 和重复的文件字段 `files`，参见 [JobClient](src/sandbox_client/jobs.py) |
| `GET /jobs` | 最近 100 项任务 |
| `GET /jobs/{id}` | 状态、回答、模型调用次数、错误、清理结果和产物清单 |
| `GET /jobs/{id}/events` | 可回放的 SSE 进度流 |
| `GET /jobs/{id}/artifacts/{name}` | 下载已发布文件 |
| `DELETE /job-workspaces/{session_id}` | 释放内置工作区 |

服务通过可配置的工作线程并发调度任务，同一工作区同时只能有一个未完成任务。任务 ID 也是请求去重键，相同 ID 和相同输入不会重新运行。重启后排队任务继续执行，运行中任务标为中断，已经原子保存产物的任务保留结果。服务不自动重试未知执行，也没有自动清理历史任务和产物的策略。

本项目面向可信单用户本机。服务只监听回环地址，任务接口未实现多用户鉴权，请勿直接暴露到公网。每次任务最多 64 个输入、64 个产物。单文件和各方向累计大小分别受服务端 `max_file_size`、`max_input_total` 限制。

### 可选的外部 Agent 委托

在 `agent.local.yaml` 中启用 `allow_delegation: true`，启动支持内置 Agent 的服务。外部模式同时使用 `--conversation` 和 `--output-dir`，且未指定固定报告 `--output` 时，模型可选择 `delegate_job`。该工具把独立任务和最多一个授权输入提交到同一服务的匿名工作区，只收取指定产物。等待超过 `delegation_wait_seconds` 后可以用同一任务 ID 继续收取。旧版独立委托服务的 URL 和管理令牌不再需要。
