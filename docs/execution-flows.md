# Sandbox Agent 的五条执行链路

本文以当前 Docker 实现为准。**外部模式**由宿主机 Agent 驱动模型和工具调用。**内置模式**由 CLI 提交任务，容器内的 Agent 接手执行，宿主机的 Sandbox Server 管理容器、任务和受控网关。以下命令从项目根目录运行，安装和镜像构建见 [README](../README.md)。

| 模式 | 谁决定下一步 | Bash 在哪里执行 | 谁交付产物 |
| --- | --- | --- | --- |
| `--mode external`（默认） | 宿主机上的 `DefaultAgent` | 普通 Docker 沙箱，由服务端发起 `docker exec` | 宿主机 Agent 发布文件，CLI 写入本机目录 |
| `--mode internal` | Docker 容器内的 `InternalAgent` | Agent 直接启动容器内的 Shell 子进程 | Sandbox Server 收集并保存，CLI 按任务 ID 下载 |

~~~text
外部模式   CLI / 宿主机 Agent ── HTTP ──► Sandbox Server ── Docker CLI ──► 普通容器
                  │
                  └── LiteLLM ──► 模型

内置模式   CLI ── HTTP / SSE ── Sandbox Server ── Docker CLI ──► 内置 Agent 容器
                                    ▲                             │
                                    └──── HTTP over UDS ───────────┘
                                    │
                                    ├── LiteLLM ──► 模型
                                    ├── HTTPS ────► 阿里云 Token Plan 搜索与网页抓取
                                    ├── HTTPS ────► PyPI
                                    └── stdio ────► 本地 MCP Server
~~~

### 按顺序跑完五条流程

先按 README 构建分析镜像和内置镜像，配置项目根目录的 `agent.local.yaml`。在终端一运行以下命令，终端二执行各节的示例。两个终端都从项目根目录启动。

~~~bash
.venv/bin/agent-app-sandbox --config sandbox.internal.yaml
~~~

这一份配置可以同时处理两种模式。服务默认监听 `127.0.0.1:18089`。如果该端口已有仅支持外部模式的服务，先停止它。用下面的命令检查 `internal_agent` 是否为 `true`，并查看镜像能力、文件限制和命令超时。

~~~bash
curl -fsS http://127.0.0.1:18089/capabilities | python3 -m json.tool
~~~

当前[示例配置](../sandbox.internal.yaml)限制单文件 8 MiB、输入合计 32 MiB、单条命令 30 秒、内置任务 600 秒。工作区的 128 MiB 是软限制，服务在传输等操作时检查空间，容器内程序写文件时可能暂时超出。重跑示例时请使用新的输出目录和对话名，本机导出会拒绝覆盖同名文件。[空间检查](../src/sandbox_server/docker.py#L118) · [本地保存](../src/sandbox_agent/utils/task_files.py)

从 [CLI 入口](../src/sandbox_agent/__main__.py#L6) 跟到 [AgentRuntime.dispatch()](../src/sandbox_agent/runtime.py#L62) 就能看到两条路径分开。外部模式会构造宿主机 Agent。第 2 至 5 节均通过 `--mode internal` 直接提交给服务，跳过外层模型。第 3 至 5 节分别展开依赖安装、MCP 和联网查询三个工具调用分支。

## 1. 宿主机 Agent 申请沙箱，完成数据与文档分析

### 入口和文件授权

例子使用仓库自带的 [sales.csv](../examples/sales.csv)。指定文件名，下一步就能直接把生成的 Word 和 Excel 当作输入。

~~~bash
.venv/bin/agent-app --mode external --conversation sales-report \
  --input examples/sales.csv --output-dir examples/output/sales-report \
  --verbose --trace-file sales-report-trace.json \
  --task '明天要汇报销售情况。请交付含合计和平均值的明细表 sales.xlsx、中文柱状图 sales.png 和简短分析报告 sales.docx。'
~~~

1. `AgentRuntime.execute()` 解析显式输入路径并读取字节，`build_agent()` 组装 `LitellmModel`、`FileTools` 和 `Workspace`。模型调用在宿主机发出。此时已经可以预览输入，工作区对象会等到第一次需要使用它时才启动容器。[runtime.py](../src/sandbox_agent/runtime.py#L83) · [setup.py](../src/sandbox_agent/setup.py#L20)
2. 宿主机上的 `read_input` 调用 `preview()`。CSV、TSV、PSV 可以返回表头、行数和样本。UTF-8 文本可以分页，JSON 还会附带根类型和顶层元素数。PDF、Office 文档等二进制输入只返回文件名、大小和 `requires_sandbox=true`。[file_tools.py](../src/sandbox_agent/file_tools.py#L138) · [preview.py](../src/sandbox_agent/preview.py#L8)
3. 第一次需要工作区时（如调用 `bash` 或 `upload_input`），`Workspace.ensure_ready()` 调用 `SandboxEnvironment.start()`，通过 `POST /sandboxes` 创建或复用会话容器，并自动上传本轮所有显式 `--input`。`upload_file()` 用 `PUT /sandboxes/{session}/files?path=...` 发送原始字节，输入落到 `/workspace/input/`。使用 `--input-dir` 让模型挑文件时，`list_inputs` 枚举该目录下的直接子文件，`upload_input(file_id)` 上传选中的文件。[workspace.py](../src/sandbox_agent/workspace.py#L27) · [docker.py](../src/sandbox_client/docker.py#L28) · [file_tools.py](../src/sandbox_agent/file_tools.py#L95)
4. `SandboxEnvironment.execute()` 生成 `execution_id`，将 Bash 命令发给 `POST /sandboxes/{session}/commands`。服务端在会话锁内检查重复请求，记录执行意图，再用 `docker exec` 在容器里运行 Shell。stdout、stderr、退出状态和超时信息返回给外层 Agent，成为下一轮的工具结果。[docker.py](../src/sandbox_client/docker.py#L99) · [manager.py](../src/sandbox_server/manager.py#L186) · [execution.py](../src/sandbox_server/execution.py#L24)
5. 程序将报告写到 `/workspace/output/`。模型对每个要交付的文件调用 `publish_file(filename)`，宿主机下载字节并写入 `--output-dir`。绑定对话时，产物也会登记入本地对话数据库并获得 `artifact_id`。最后用独立的 `submit` 结束 Agent 循环。若显式选择 `--output PATH`，CLI 会在任务提交后将固定的 `/workspace/output/report.txt` 导出到该路径。[file_tools.py](../src/sandbox_agent/file_tools.py#L169) · [artifacts.py](../src/sandbox_agent/artifacts.py#L16) · [runtime.py](../src/sandbox_agent/runtime.py#L139)

### 实测与文档分析示例

之前的销售实测共 7 轮。下表从当次本地日志提取，示例命令使用了更短的文件名。用 `--verbose --trace-file sales-report-trace.json` 可以查看自己这一轮的具体模型请求和命令，工具顺序可能变化。

| 轮次 | 工具 | 当时实际执行的操作 |
| --- | --- | --- |
| 1、2 | `read_input` | 在宿主机预览销售数据 |
| 3 | `bash` | 申请沙箱，检查 Python 包版本、中文字体和工作区 |
| 4 | `bash` | 写入并执行 `/workspace/build.py`，生成 Excel、PNG 和 Word |
| 5 | `bash` | 用 `load_workbook` 和 `Document` 重新打开生成的文档进行检查 |
| 6 | 三次 `publish_file` | 分别交付销售明细表、柱状图、分析报告 |
| 7 | `submit` | 提交最终回答 |

### 把刚交付的 Word 和 Excel 当作输入

~~~bash
.venv/bin/agent-app --mode external --conversation sales-review \
  --input examples/output/sales-report/sales.docx \
  --input examples/output/sales-report/sales.xlsx \
  --output-dir examples/output/sales-review \
  --task '帮我交叉核对报告和明细表中的销售合计、平均值。列出证据和差异，交付 review.md。'
~~~

这是一个复现示例。新对话通过两次 `--input` 授权文件，宿主机预览只会给出二进制标记。模型在沙箱里可以用 `python-docx` 读取段落和表格，再通过 `openpyxl` 读取明细和公式。Excel 中的公式可能还没有缓存计算值，核对时应基于明细重新计算。打开本机的 `examples/output/sales-review/review.md`，核查是否引用了两条记录 `10` 和 `20`，以及合计 `30`、平均 `15`。

分析已有文档时，前后链路相同，区别在第 4 步的解析程序。比如把有文字层的 PDF 通过 `--input` 授权，模型可在容器内用 `pdfplumber` 按页提取文本，再将摘要写入 `/workspace/output/摘要.md` 并发布。Excel 可用 `openpyxl` 查工作表和公式，Word 可用 `python-docx` 读段落与表格。分析镜像预置了这些依赖。这里的 PDF 输入是源码所支持的示例，销售实测验证的是 Excel、图片和 Word 的生成与交付。扫描件需要 OCR，本流程只覆盖文字层。[分析镜像依赖](../images/analysis/requirements.txt)

> **我只在 prompt 里提到本机文件路径，模型能自己去找吗？**
>
> 默认 Docker 路线要通过 `--input` 授权文件，或通过 `--input-dir` 允许模型用文件工具枚举和选择。提示词里的宿主机路径不会自动上传。沙箱里的 `ls` 只能看到容器内的文件。
>
> **通用文件操作是靠 Docker CLI 吗？stdin 和 `head -c` 又是什么？**
>
> 宿主机通过 `files.operate()` 执行 `docker exec -i`，让文件字节从 Docker CLI 的标准输入（stdin）进入容器。容器里的 `cat` 将这些字节写入临时文件，校验长度后再重命名。读文件时，`head -c N` 将最多 N 个字节送到标准输出（stdout），宿主机捕获字节。同一套接口也支持目录列表和文件元数据，无需按 PDF、CSV 或图片切换传输方法。[files.py](../src/sandbox_server/files.py#L82)
>
> **环境检查和验证是谁决定的？**
>
> 系统提示词要求执行并验证。模型决定用哪些命令检查环境、怎么处理失败、验证哪些字段。路径、传输上限、隔离和发布规则由应用代码执行。[default.yaml](../src/sandbox_agent/default.yaml)

## 2. 委派给内置 Agent，从提交到产物交付

沿用开头启动的服务。服务端从 `internal_agent.model_file` 加载模型配置，容器凭当前任务的临时令牌调用宿主机网关。

~~~bash
.venv/bin/agent-app --mode internal --conversation internal-sales \
  --input examples/sales.csv --output-dir examples/output/internal-sales \
  --task '请核对这份销售数据，交付一份含记录数、总额和数据口径的 Markdown 简报。'
~~~

1. **提交和排队。** `internal.dispatch()` 根据显式 `--input` 读取文件，附上任务、会话 ID 和历史快照，通过 `JobClient.submit()` 发送 multipart `POST /jobs`。服务端把任务登记为 `queued`、保存输入和事件，再返回 HTTP 202 与 `job_id`。CLI 可以立即通过 `--detach` 返回，也可以跟随 `GET /jobs/{id}/events` 的 SSE 进度。[internal.py](../src/sandbox_agent/internal.py#L104) · [jobs.py 客户端](../src/sandbox_client/jobs.py#L41) · [job_http.py](../src/sandbox_server/job_http.py#L103)
2. **领取和准备容器。** `JobStore.claim()` 在 SQLite 写事务内选取最早的 `queued` 任务并改成 `running`。工作线程在事务提交后执行任务，在会话锁内创建或复用 Docker 容器，把上传文件放进 `/workspace/input/`。默认最多两个内置任务并发，同一会话只允许一个活动任务。[job_store.py](../src/sandbox_server/job_store.py#L87) · [jobs.py 服务端](../src/sandbox_server/jobs.py#L95) · [sandbox.internal.yaml](../sandbox.internal.yaml)
3. **启动内置 Agent。** `run_agent()` 为当前任务创建 `JobChannel` 和 Unix Socket 监听器，通过 `docker exec` 在容器中启动 `python -m internal_agent`。容器里的 `GatewayClient` 先走 `POST /task` 取得任务和临时令牌，再用 `POST /llm/chat` 请求模型。宿主机 `ModelProvider` 用 LiteLLM 转发给模型供应商。容器内 Agent 循环执行 Bash 或请求外部能力，并把结果加入下一轮消息。[runner.py](../src/sandbox_server/runner.py#L153) · [client.py](../src/internal_agent/client.py#L10) · [gateway.py](../src/sandbox_server/gateway.py#L42) · [agent_core.py](../src/sandbox_common/agent_core.py#L44)
4. **提交结果。** 内置 `submit` 接收文字回答和产物文件名，检查文件在 `/workspace/output/` 且为本轮新增或修改的文件。容器通过 `POST /result` 只上报回答与产物清单。Agent 退出后，Sandbox Server 确认工作区空闲，读取产物字节并保存到 SQLite。[内置 Agent 工具执行](../src/internal_agent/__main__.py#L129) · [收集产物](../src/sandbox_server/jobs.py#L31) · [JobStore.collect()](../src/sandbox_server/job_store.py#L106)
5. **取回与清理。** CLI 用 `GET /jobs/{id}` 查状态，用 `GET /jobs/{id}/artifacts/{name}` 下载产物。指定 `--output-dir` 时写入该目录。有对话时还会同步任务与产物到本地对话数据库。临时会话通常在任务结束时释放容器和卷，已保存的产物照样可以按任务 ID 下载。带对话的工作区通过空闲检查后可以保留，空闲到期则回收。[internal.py](../src/sandbox_agent/internal.py#L42) · [JobManager.execute()](../src/sandbox_server/jobs.py#L142)

### 怎么确认复用了同一工作区？

之前的两轮订单核对实测中，第一次上传 `orders.csv`，排除退款后得到 `17 + 29 = 46.00`。第二次只上传 `more.csv`，程序从同一工作区读取新旧两份文件，增加一笔有效订单 `8`，结果变成 `54.00`。两个任务各自保存一版 `report.md`。这组历史结果用于说明文件复用，当前通信方式见上面的 UDS 实现。

在上面的销售任务完成后，趁工作区仍保留，运行以下命令。观察终端的“复用”提示，再看第二次任务能否从输入目录读出原始数据。

~~~bash
.venv/bin/agent-app --mode internal --conversation internal-sales \
  --task '请重新打开上次上传的 sales.csv，告诉我最高单笔金额和对应的数据行号。'
~~~

对话历史和文件各有保存位置。CLI 的对话数据库保存历史和产物记录，服务端 SQLite 保存任务、事件和产物字节，Docker Volume 保存工作区原文件。空闲回收会删除卷，之后同名对话可以拥有历史消息和一个新工作区。查看 `sandbox.ready` 事件里的 `reused` 可以确认本轮是否复用。切换内外模式会使用不同的工作区绑定。[对话同步](../src/sandbox_agent/internal.py#L56) · [工作区记录](../src/sandbox_server/jobs.py#L142)

> **禁网容器怎么连上网关？UDS 是共享的日志文件吗？**
>
> 宿主机把沙箱专属目录只读挂载到容器的 `/run/agent`，双方能访问同一个 `gateway.sock`。这是 Unix 域套接字的连接端点，消息通过内核传输。容器里的 `GatewayClient` 用 `AF_UNIX` 连接它，每个请求结束就关闭连接。服务端监听器随本次任务创建和移除。[Docker 挂载](../src/sandbox_server/docker.py#L62) · [连接实现](../src/internal_agent/client.py#L10)
>
> **JobChannel.post() 是谁调用的？它是线程吗？**
>
> 容器端 `GatewayClient.post()` 发送请求。宿主机 UDS 服务线程里的 `Handler.do_POST()` 负责读取请求、验证令牌和消息格式，再用普通的 Python 对象方法 `job.post(path, body)` 分发给模型、能力网关或结果处理逻辑。[runner.py](../src/sandbox_server/runner.py#L111)
>
> **原子领取任务和获取 Docker 容器一样吗？**
>
> `claim()` 用 `BEGIN IMMEDIATE` 把查找队首、改状态和记录事件放在一次 SQLite 事务里，防止两个 Worker 取到同一任务。Docker 的 `get_or_create()` 靠会话锁避免同会话并发创建。若在 Docker 创建后、SQLite 更新前崩溃，需要根据 `creating` 记录和容器实际状态恢复，数据库事务只能回滚数据库里的修改。[job_store.py](../src/sandbox_server/job_store.py#L87) · [manager.py](../src/sandbox_server/manager.py#L130)
>
> **`sleep infinity` 会让内置 Agent 一直在跑吗？**
>
> 它保持容器主进程存活。每个任务用 `docker exec` 启动自己的 Agent 进程，结束后退出。复用的是容器和卷内文件，空闲回收会关闭容器并删除卷。任务记录和已收集产物保存在宿主机 SQLite。[容器启动参数](../src/sandbox_server/docker.py#L56) · [空闲回收](../src/sandbox_server/manager.py#L263)

## 3. 内置 Agent 遇到缺包，从 PyPI 安装依赖

之前的 Markdown 转 HTML 实验中，模型自行编写了转换脚本。即使结果里有 `<table>`，也无法从 HTML 推断是否安装过包。要观察安装分支，可以明确指定所需库，把命令和安装步骤留给模型。

~~~bash
.venv/bin/agent-app --mode internal --verbose --trace-file markdown-install-trace.json \
  --output-dir examples/output/markdown-install \
  --task '请用 Python 的 Markdown 库及 tables 扩展，把下面的表格转成 HTML，核实有 table 元素和苹果这一行，交付 table.html。

| 商品 | 价格 |
| --- | --- |
| 苹果 | 3 元 |'
~~~

核对两件事。先看日志里是否有 `capability.completed` 事件且 `tool=install`、`status=succeeded`，再查看 `examples/output/markdown-install/table.html` 的内容。环境已有依赖时，模型可能直接导入。事件记录工具名、状态和耗时，具体包名和完整命令需要结合任务及产物判断。[事件生成](../src/sandbox_server/runner.py#L81)

此前的培训笔记实测用 `humanize==4.17.0` 将 `1234567` 格式化为 `1,234,567`。下面沿用你问过的 `humanize` 路径解析请求，换成上面的 Markdown 示例时索引路径为 `/packages/simple/markdown/`。

~~~text
install(packages=["humanize"])
  → Agent 经 UDS 请求 /capability
  → 宿主机校验工具调用并开启本次安装
  → 容器启动 PackageRelay，再启动 pip
  → pip 经容器回环地址请求索引，PackageRelay 经 UDS 转发
  → 宿主机请求 PyPI，将内部索引和 wheel 字节送回 pip
  → pip 安装到 /workspace/.deps
  → Agent 上报 /install/finish，工具结果回到模型
~~~

1. 模型调用 `install`，容器只发送 `tool_call_id` 给 `/capability`。宿主机 `Exchange.capability()` 从模型的原始回复取回包名，`CapabilityGateway` 检查开关、次数和截止时间，`PackageProvider.execute()` 校验只使用包名或 `name==version`。当前示例配置为每任务 3 次、每次最多 60 秒，wheel 下载额度合计 32 MiB，缓存命中也计入。[agent_protocol.py](../src/sandbox_server/agent_protocol.py#L82) · [capabilities.py](../src/sandbox_server/capabilities.py#L127) · [packages.py](../src/sandbox_server/packages.py#L25)
2. 容器的 `package_relay.install()` 临时在 `127.0.0.1` 随机端口启动 HTTP 转发器。pip 走本地 `--index-url` 发出 `GET /packages/simple/humanize/`，转发器通过原来的 `GatewayClient` 和 UDS 发给宿主机。pip 看到的是普通软件源，容器仍处于 `--network none`。[package_relay.py](../src/internal_agent/package_relay.py#L12)
3. 宿主机用 `httpx` 请求 PyPI Simple 索引。它保留合规的 wheel 候选并重写下载链接，保留 `Requires-Python` 信息。pip 根据容器的 Python 版本、ABI 和平台标签选择兼容 wheel，必要时也为依赖发起索引查询。pip 再请求内部 wheel 路径，宿主机下载并校验字节和 SHA-256，按摘要写入缓存，经 UDS 和转发器返回。整个流程只安装 wheel。[packages.py](../src/sandbox_server/packages.py#L42)
4. pip 将包展开到 `/workspace/.deps`。后续 Bash 子进程设置了 `PYTHONPATH=/workspace/.deps`，所以可再次导入。安装结束时，容器关闭转发器并上报 `/install/finish`，宿主机关闭当前安装窗口。没有兼容 wheel、超过额度或宿主机访问 PyPI 超时时，模型会收到失败结果。[内置命令环境](../src/internal_agent/__main__.py#L19) · [安装收尾](../src/sandbox_server/runner.py#L30)

安装窗口内的两次 GET 分别取索引和包文件。第一条请求返回 HTML 候选列表，第二条请求返回 wheel 字节。下图省略了请求头和摘要片段。

~~~text
pip → PackageRelay → UDS → GET /packages/simple/humanize/
                          → 宿主机访问 https://pypi.org/simple/humanize/
pip → PackageRelay → UDS → GET /packages/files/{sha256}/{filename}.whl
                          → 宿主机命中缓存或从 files.pythonhosted.org 下载
~~~

宿主机只接受本次索引登记的 wheel 路径，安装窗口外的 GET 会被拒绝。默认缓存目录为 `~/.cache/agent-app/wheels`。摘要校验用来核对下载完整性，包代码在容器内运行时仍可读取当前工作区。[GET 路由](../src/sandbox_server/runner.py#L134) · [下载校验](../src/sandbox_server/packages.py#L71)

> **`GET /packages/simple/humanize/` 是谁发的？宿主机执行什么命令？**
>
> pip 先发给容器里的 `PackageRelay`，它转发给宿主机网关。宿主机用 Python 的 `httpx` 访问 PyPI。pip 进程运行在容器里。
>
> **UDS 怎么让 pip 选到正确的包？下载到哪？**
>
> UDS 负责承载 HTTP 请求和响应，pip 才负责按容器环境挑选 wheel。宿主机可以按摘要保留一份 wheel 缓存，实际安装文件在容器的 `/workspace/.deps`。会话卷保留时，同一工作区可以复用安装结果。
>
> **代码会捕获 `ModuleNotFoundError` 后自动安装吗？**
>
> 容器先把 Bash 的失败结果交给模型，由模型判断要用预装库、换实现，还是调用 `install`。网关负责校验并执行模型发出的安装请求。

## 4. 内置 Agent 通过 MCP 查宿主机知识库

销售简报实测同时用了两份不同来源的输入。显式上传的 [sales.csv](../examples/sales.csv) 走任务文件接口，最终出现在 `/workspace/input/sales.csv`。宿主机上的 [知识库 report.md](../examples/knowledge/report.md) 留在 `examples/knowledge/`，由授权的 MCP 工具读取。容器自己生成的 `/workspace/output/report.md` 又是第三个文件。

当前 CLI 的复现命令如下。从第 2 节启动的内置任务服务提交，模型的实际步骤可能不同。

~~~bash
.venv/bin/agent-app --mode internal --input examples/sales.csv \
  --output-dir examples/output/mcp-walkthrough \
  --task '请查阅本地知识库里的销售简报规范，按规范用上传的 sales.csv 整理一份简报，交付 report.md。'
~~~

1. **发现工具。** LLM 首先看到 `mcp_list` 和 `mcp_call` 两个通用工具。它调用 `mcp_list` 后，容器经 `POST /capability` 发送工具调用 ID。网关利用保存的模型回复恢复参数，`MCPProvider` 在宿主机按需启动配置中的 `knowledge` MCP 子进程，使用 SDK 经 stdio 初始化并发送 `tools/list`。返回给模型的是白名单内的工具名、描述和参数结构。[工具定义](../src/sandbox_server/gateway.py#L10) · [mcp_provider.py](../src/sandbox_server/mcp_provider.py#L71)
2. **调用工具。** 模型先调用 `knowledge.list_documents` 找到规范，再调用 `knowledge.read_document` 读取它。网关检查服务名和工具白名单，按 MCP 返回的 JSON Schema 校验参数，随后通过 SDK 发出 `tools/call`。宿主机知识库示例只读指定目录下的普通 UTF-8 文件，拒绝路径穿越和符号链接。每次调用结束后关闭 MCP 子进程。[参数校验](../src/sandbox_server/mcp_provider.py#L22) · [knowledge_mcp.py](../src/sandbox_server/knowledge_mcp.py#L19)
3. **回到模型上下文。** MCP 的结构化结果或文本经宿主机网关和 UDS 返回容器，被包装成带相同 `tool_call_id` 的 `role=tool` 消息。模型下一轮就能依据规范生成简报。知识库文件本身没有挂载到容器，返回的文本会进入模型上下文，也可能发送给配置的模型供应商。[JobChannel.post()](../src/sandbox_server/runner.py#L64) · [工具消息格式](../src/internal_agent/__main__.py#L83)
4. **生成与发布。** 模型用 Bash 处理上传的销售记录，在容器中生成报告，再用 `submit` 声明产物，后续沿第 2 节的交付路线走。

### 同一次读取，三处看到的请求有什么区别？

以读取规范为例，下表是按源码简化的参数示意。`call_42` 是示例 ID。

| 位置 | 请求内容 |
| --- | --- |
| 模型选择工具 | `mcp_call({"server":"knowledge","tool":"read_document","arguments":{"name":"report.md"}})` |
| 容器通过 UDS 请求网关 | `POST /capability`，请求体为 `{"tool_call_id":"call_42"}` |
| 宿主机 SDK 请求 MCP 服务 | `tools/call`，参数为 `{"name":"read_document","arguments":{"name":"report.md"}}` |

网关在返回模型回复前，已经用 `Exchange.reply()` 保存工具名、ID 和原始参数。收到 ID 时再验证执行顺序，取回原参数。这样容器不能把这次读取的目标改成另一个文件。当前知识库限制单文档 16 KiB。发现和调用共享每任务 8 次额度，每次最多 20 秒，网关限制单次结果 32 KiB。[协议校验](../src/sandbox_server/agent_protocol.py#L66) · [服务配置](../sandbox.internal.yaml)

这次实测共 9 轮。第 1 轮调用两次 Bash。第 2 轮一条 Bash 返回 127，同一轮还调用了 `mcp_list`。第 3 轮列出文档并调用一条 Bash，第 4 轮读取规范。第 5 至 8 轮执行 Bash，第 9 轮提交。两次工具调用在同一轮出现，无法据此判断模型是先看到 127 才选择 MCP。测试只保留完成事件和最终文件，具体 Bash 原文、模型回复和 MCP 调用参数没有完整留存。本地复现时，在 `examples/output/mcp-walkthrough/report.md` 中核对规范编号 `SALES-R1`、合计 `30.00`、平均 `15.00` 与异常数 `0`。

> **之前改成 UDS 了，为什么 MCP 又用了 stdio？**
>
> UDS 用于容器与宿主机网关之间的 HTTP。stdio 用于宿主机网关与本地 MCP 子进程之间的 MCP 消息。后者通过子进程的 stdin 和 stdout 收发，无需再开一个端口。
>
> **能接数据库 MCP 吗？**
>
> 当前适配器通过 `internal_agent.mcp.servers` 接入本地 stdio 服务。数据库 MCP 可从这里配置启动命令、必要的环境变量和工具白名单。数据库自己的账号权限负责约束读写，工具名白名单只约束可调用的入口。每次调用独立启动连接，跨次调用不能依靠 MCP 进程保留事务。

## 5. 内置 Agent 通过阿里云 Token Plan 搜索和读取网页

你可以让 Agent 查找公开资料，或指定一个 URL 让它读页面。当前接口提供的是检索和文本提取。点击按钮、登录、填写表单、截图和维持浏览器会话都超出了这两个工具的范围。[工具定义](../src/sandbox_server/gateway.py#L14) · [百炼网页抓取说明](https://help.aliyun.com/zh/model-studio/web-extractor)

| 需求 | 模型调用的工具 | 网关返回给 Agent 的内容 |
| --- | --- | --- |
| “查一下 PEP 427 的官方标题和链接” | `web_search(query)` | 云端生成的简短回答，提示词要求附上来源链接 |
| “打开 Python 的 CSV 文档，核对页面标题” | `web_fetch(url, goal)` | 目标 URL 和云端抓取工具实际返回的摘录，`goal` 可省略 |

### 复现与验收

沿用开头的服务。确认 [sandbox.internal.yaml](../sandbox.internal.yaml) 的 `internal_agent.web.enabled` 为 `true`。服务端 `agent.local.yaml` 需要配置 Token Plan 的 API Key、模型（例如 `openai/auto`）及 `base_url: https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`。修改后重启服务。查询词、网址和提取目标会发送给云端，请使用公开资料。

~~~bash
.venv/bin/agent-app --mode internal --verbose --trace-file web-trace.json \
  --output-dir examples/output/web-review \
  --task '我在整理 Python 培训资料。请联网搜索 PEP 427 的官方标题和链接，再打开 https://docs.python.org/3/library/csv.html 核对该页标题和源码位置。请附上两个来源，交付 note.md。'
~~~

此前培训笔记实测的交付文件中，PEP 427 的标题为 [The Wheel Binary Package Format 1.0](https://peps.python.org/pep-0427/)，[CSV 文档](https://docs.python.org/3/library/csv.html)标出的源码位置为 `Lib/csv.py`。复现时分别看以下两项。

- **工具是否真的执行过？** 在 `web-trace.json` 中找 `capability.completed`，检查 `web_search` 和 `web_fetch` 是否各有一次 `status=succeeded`。只看到搜索成功，不能据此确认指定页面也已抓取。
- **交付是否正确？** 查看 `examples/output/web-review/note.md` 中的标题、源码位置和两个来源。搜索分支只校验工具实际执行及回答非空，链接的准确性还需核对。

### 一次网页请求经过哪些进程？

~~~text
容器 InternalAgent → POST /llm/chat → 宿主机 ModelProvider → 模型选择 web_fetch
容器 GatewayClient → POST /capability，携带 tool_call_id
                  → 宿主机 JobChannel → CapabilityGateway → WebProvider
                  → HTTPS POST /responses → 阿里云调用网页工具
                  ← 目标 URL 与摘录 ← 校验抓取事件
容器 InternalAgent → role=tool 工具结果 → 下一轮模型请求 → 写文件 → submit
~~~

1. **模型决定查什么。** 常规模型请求经过 LiteLLM。模型选定工具后，网关保存原始参数，容器经 UDS 提交调用 ID。网关按 ID 还原参数，检查任务额度和截止时间。当前配置下，搜索与抓取合计每任务最多 5 次，每次最多 30 秒。[模型请求](../src/sandbox_server/gateway.py#L48) · [调用校验](../src/sandbox_server/agent_protocol.py#L82) · [共享额度](../src/sandbox_server/capabilities.py#L108)
2. **宿主机发起独立请求。** `WebProvider.execute()` 用 `httpx` 向上述 Base URL 下的 `/responses` 发送请求。它从配置取凭证，去掉模型名的 `openai/` 前缀。搜索请求声明 `web_search`，抓取请求同时声明 `web_search` 和 `web_extractor`，并启用流式响应。一次网关请求可能引发多次云端工具调用。[WebProvider](../src/sandbox_server/capabilities.py#L63)
3. **网关检查云端实际执行情况。** 搜索分支要求响应完成并包含完成的 `web_search_call`，再读取消息中的 `output_text`。抓取分支逐条读取云端 SSE，找到已完成的 `web_extractor_call`，确认请求的 URL 在返回列表中，取其非空 `output`。两个分支各自最多保留 12,000 个正文字符。[extract_page()](../src/sandbox_server/capabilities.py#L42)
4. **容器继续执行。** 网关将文本或错误码送回容器，Agent 将其加入下一轮模型上下文。模型可以据此修正查询、说明资料缺失，或写入报告并按第 2 节交付。[网关结果](../src/sandbox_server/runner.py#L81) · [工具消息](../src/internal_agent/__main__.py#L83)

> **容器能直接用 curl 打开互联网吗？**
>
> 容器仍以 `--network none` 启动。容器走 UDS 访问网关，宿主机请求阿里云，目标页面由云端工具访问。网页工具返回的文本应当作为外部资料处理。
>
> **这里的 SSE 和终端进度是同一条连接吗？**
>
> 网页抓取的 SSE 从阿里云流向宿主机，网关解析它来提取网页内容。终端订阅的 `GET /jobs/{id}/events` 从 Sandbox Server 流向 CLI，展示工具名称、状态和耗时。

## 通信与排查速查

| 通道 | 用途 | 源码 |
| --- | --- | --- |
| HTTP / TCP | CLI 申请沙箱、提交命令或任务、下载产物 | [server.py](../src/sandbox_server/server.py#L94) |
| SSE / HTTP | 内置任务事件流，断线后按 `Last-Event-ID` 接续 | [job_http.py](../src/sandbox_server/job_http.py#L68) |
| Docker CLI 的 stdin / stdout | 宿主机向工作区写入文件、读回文件字节 | [files.py](../src/sandbox_server/files.py#L82) |
| HTTP over UDS | 内置 Agent 获取任务、请求模型和能力、上报结果 | [runner.py](../src/sandbox_server/runner.py#L153) |
| HTTPS / Responses API | 宿主机请求阿里云执行公开搜索和网页抓取 | [WebProvider](../src/sandbox_server/capabilities.py#L63) |
| MCP over stdio | 宿主机网关发现并调用本地 MCP 工具 | [mcp_provider.py](../src/sandbox_server/mcp_provider.py#L71) |

| 现象 | 从哪里查 |
| --- | --- |
| 任务长时间排队 | 查看 `GET /health` 的 `workers` 和 `jobs`。HTTP 503 时检查数据库可读性、线程存活数和恢复中的线程数。[健康检查](../src/sandbox_server/server.py#L151) |
| 外部命令提交后连接断开 | 按原 `session_id` 和 `execution_id` 查询 `GET /sandboxes/{session}/executions/{execution_id}`。同 ID 和同一请求可取已有状态。新 ID 会被当作新执行。 |
| 内置任务客户端退出或 SSE 断线 | 用 `agent-app --show-job ID` 查最终状态，`--watch-job ID` 回放和跟随事件，`--download-job ID --output-dir 路径` 下载已收集产物。 |
| 重复提交内置任务 | 相同 `job_id`、请求和输入文件内容只登记一次。相同 ID 但指纹不同返回 409。同一会话另有未完成任务也会返回 409。 |
| 外部命令超时 | 工作区为 `retained` 时，模型收到返回码 `-1` 和已捕获输出。工作区被释放或无法确认状态时，客户端抛出执行异常。[超时分支](../src/sandbox_client/docker.py#L118) |
| 内置任务超时 | 单条 Bash 超时会返回工具结果。整个任务到达截止时间时，检查任务的 `timed_out` 和 `cleanup_status`。[任务处理](../src/sandbox_server/jobs.py#L142) |
| 服务重启 | 外部命令中断后可按执行 ID 查询记录。内置模式中，`queued` 任务仍可领取，原 `running` 任务标为 `interrupted`，已保存产物的 `collecting` 任务可恢复为 `completed`。 |
| 联网请求失败 | `TOKEN_PLAN_CONFIG_REQUIRED` 检查服务端密钥和 Base URL。`WEB_TOOL_NOT_USED` 表示未确认搜索完成。`URL_NOT_FETCHED` 表示未收到匹配目标 URL 的有效摘录。`QUOTA_EXCEEDED` 表示本任务共享额度已用完。 |
| 输出只在容器里可见 | 外部模式检查是否调用 `publish_file` 及本机输出目录。内置模式检查 `submit.artifacts` 是否包含文件名，再查下载。如果报告已发布但本机导出失败，可从对应的对话或任务重新下载。 |
