# Sandbox Code Agent

用自然语言让 Agent 在本机 Docker 沙箱里运行代码，分析数据、处理文档，并把生成的 Excel、图表或报告保存到本地。

默认由宿主机上的 Agent 调用沙箱。也可以用 `--mode internal` 把整个任务交给容器内的 Agent。两种模式共用一个沙箱服务。

## 快速开始

准备 Python 3.10+ 和 Docker。在项目根目录安装并创建本地配置。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
cp -n agent.example.yaml agent.local.yaml
```

在 `agent.local.yaml` 中填写模型名 `model`、密钥 `api_key` 和服务商提供的 `base_url`。该文件已被 Git 忽略。

**终端一**　首次使用时构建两个镜像，然后启动沙箱服务。以后只需运行最后一行。

```bash
sh images/analysis/build.sh
docker build -f images/internal/Dockerfile -t agent-sandbox:internal .
.venv/bin/agent-app-sandbox --config sandbox.internal.yaml
```

**终端二**　在项目根目录用示例数据生成报表。

```bash
.venv/bin/agent-app --conversation sales-demo \
  --input examples/sales.csv --output-dir examples/output \
  --task '把销售记录整理成带合计的 Excel 明细表，再画一张中文柱状图。把两个文件都保存到本地。'
```

完成后在 `examples/output/` 查看文件。再次使用 `--conversation sales-demo` 可以继续这次对话。

要体验内置 Agent，可在同一个服务上运行以下命令。

```bash
.venv/bin/agent-app --mode internal \
  --input examples/sales.csv --output-dir examples/output \
  --task '根据销售记录写一份简短的对账摘要，列出记录数、合计和平均值，交付 report.md。'
```

服务默认监听 `127.0.0.1:18089`，仅供本机单用户使用，请勿暴露到公网。

基于 [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) 开发，采用 [MIT 许可证](LICENSE.md)。
