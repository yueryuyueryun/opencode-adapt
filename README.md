# opencode 适配

opencode 单框架的检索问答（search / visit MCP 工具）评测系统。

仓库顶层只有 `README.md` 和 `evaluate/` 目录。`evaluate/` 自包含：Python / Node / opencode 全部装在它下面的 `runtime/`，代码和配置里的路径都相对 `evaluate/` 解析，**克隆到任意目录、文件夹改成任意名字都能直接用**。

## 克隆与目录结构

```bash
git clone https://github.com/yueryuyueryun/opencode-adapt.git
cd opencode-adapt/evaluate
```

```
opencode-adapt/
├── README.md
└── evaluate/
    ├── code/         13 个文件，全部逻辑（setup.sh / check.py / runner.py / ...）
    ├── input/        数据集 .jsonl
    ├── runtime/      占位 README；实际内容由 setup.sh 或 Release 附件生成
    └── output/       占位 README；运行产物
```

`runtime/`（约 1.0G）和 `output/` 不入库（已 `.gitignore`）：`runtime/` 由 `setup.sh` 生成，也可直接解压 Release 附件；`output/` 运行时生成。

## 快速开始（在 evaluate/ 目录内执行）

**第一步：编辑 `code/config.json`，把 key 与代理直接填进去**（仓库里这些字段是空的或默认值，本地填成你自己的明文，例如 `"api_key": "sk-xxx"`）：

| 字段 | 填什么 |
|---|---|
| `model.api_key` | 被测模型 key（OpenAI 兼容服务，如 DeepSeek） |
| `model.base_url` | 被测模型地址，默认 `https://api.deepseek.com` |
| `tools.search.api_key` | Serper 搜索 key |
| `tools.visit.jina.api_key` | Jina Reader 网页读取 key |
| `network.proxy` | 你的 HTTP 代理（如 `http://172.19.135.130:5000`），直连填 `""` |
| `tools.visit.jina.proxy` | 访问 Jina 用的代理 |
| `judge.api_key` | 裁判模型 key，留空 = 跟随 `model.api_key` |

**第二步：执行**

```bash
./code/setup.sh                          # 装环境（便携 Python + Node + opencode，约 1.0G，生成 runtime/）
./runtime/python/bin/python3 code/check.py       # 自检
./runtime/python/bin/python3 code/runner.py --run-id demo --limit 2
./runtime/python/bin/python3 code/score.py --run-id demo
```

## 运行命令说明

```bash
./runtime/python/bin/python3 code/runner.py --run-id demo --limit 2
```

| 部分 | 含义 |
|---|---|
| `./runtime/python/bin/python3` | 用 `runtime/` 里的便携 Python 3.11.18 执行（不依赖系统 python，依赖都装在这个 runtime 里） |
| `code/runner.py` | 评测主程序：读数据集 → opencode 逐条答题（经本地网关调模型、走 MCP 的 search/visit 工具）→ 裁判打分 → 逐条追加写结果 |
| `--run-id demo` | 本次运行的名字：输出写到 `output/demo/`，同时是断点续跑的键（同一个 run-id 再跑会跳过已成功且 prompt/model 没变的条目，只补没跑的）。**必填，不能为空**（名字随意，如 `r1`、`exp50`） |
| `--limit 2` | 只跑数据集前 2 条；**可省略**，省略即全量（`--dataset` 默认 `input/example.jsonl`） |

其它可选参数（省略都有默认值）：`--dataset <路径>` 换数据集、`--offset N` 跳过前 N 条、`--only <item_id>` 只跑某一条、`--dry-run` 只列执行计划不实际跑、`--config <路径>` 换配置文件、`--set k=v` 临时覆盖配置项。

跑完在 `output/demo/opencode/` 生成：`all.jsonl`（所有跑完的条目，含 pred、裁判结果、耗时、token、工具调用数，权威记录）、`correct.jsonl`、`error.jsonl`、`traces/<item>.jsonl`（每条的原始事件流）、`config_snapshot.json`（脱敏配置快照）。再执行 `./runtime/python/bin/python3 code/score.py --run-id demo` 生成 `report.md` 汇总报表。

> `code/check.py` 是环境自检（配置、模型、工具、opencode 探针题）；`runner.py` 才是按数据集正式评测。

## 或者：直接用打包好的 runtime（Release）

不想跑 `setup.sh`（需联网下载安装，约 3–4 分钟）可以直接下 Release 附件 **runtime-slim.tar.gz**（212.7 MB，解压后 `runtime/` 711 MB）：

https://github.com/yueryuyueryun/opencode-adapt/releases/tag/v1.0-runtime

```bash
cd evaluate        # 已在 evaluate/ 目录内则跳过
curl -LO https://github.com/yueryuyueryun/opencode-adapt/releases/download/v1.0-runtime/runtime-slim.tar.gz
sha256sum runtime-slim.tar.gz   # 8049b9fc4f6d182f23efbee7b054e3700cb955476a74cbeb2c4cbf9e7a13b20e
tar -xzf runtime-slim.tar.gz    # 得到 evaluate/runtime/，解压即用
./runtime/python/bin/python3 code/check.py
```

精简包是在线安装产物的完整可运行版本，只去掉了 `opencode-linux-x64-baseline`（老 CPU 兜底二进制）和 npm 安装缓存；已实测解压后 `check.py` 五段全绿。换机器时仍需在 `code/config.json` 里填好 key 和代理（见上）。

- 全部配置在 `code/config.json`（模型、代理、search/visit 工具、judge、端口）
- **密钥不入库**：仓库里的 `code/config.json` 只有占位符；运行前在本地 `code/config.json` 中填入自己的 key 和代理（**填完不要把带 key 的配置文件提交回仓库**）
