# opencode 适配

opencode 单框架的检索问答（search / visit MCP 工具）评测系统。

## 快速开始

```bash
export EVAL_API_KEY=<你的模型 key>       # 被测模型 key（OpenAI 兼容服务，如 DeepSeek）
export SERPER_API_KEY=<你的 Serper key>  # Serper 搜索 key
export JINA_API_KEY=<你的 Jina key>      # Jina Reader 网页读取 key

./code/setup.sh                          # 装环境（便携 Python + Node + opencode，约 1.0G，生成 runtime/）
./runtime/python/bin/python3 code/check.py       # 自检
./runtime/python/bin/python3 code/runner.py --run-id demo --limit 2
./runtime/python/bin/python3 code/score.py --run-id demo
```

## 或者：直接用打包好的 runtime（Release）

不想跑 `setup.sh`（需联网下载安装，约 3–4 分钟）可以直接下 Release 附件 **runtime-slim.tar.gz**（212.7 MB，解压后 `runtime/` 711 MB）：

https://github.com/yueryuyueryun/opencode-adapt/releases/tag/v1.0-runtime

```bash
cd evaluate
curl -LO https://github.com/yueryuyueryun/opencode-adapt/releases/download/v1.0-runtime/runtime-slim.tar.gz
sha256sum runtime-slim.tar.gz   # 8049b9fc4f6d182f23efbee7b054e3700cb955476a74cbeb2c4cbf9e7a13b20e
tar -xzf runtime-slim.tar.gz    # 得到 evaluate/runtime/，解压即用
./runtime/python/bin/python3 code/check.py
```

精简包是在线安装产物的完整可运行版本，只去掉了 `opencode-linux-x64-baseline`（老 CPU 兜底二进制）和 npm 安装缓存；已实测解压后 `check.py` 五段全绿。换机器仍需用环境变量注入 key 和代理（见上）。

- 全部配置在 `code/config.json`（模型、代理、search/visit 工具、judge、端口）
- **密钥不入库**：`config.json` 只保留 `${EVAL_API_KEY:-}`、`${SERPER_API_KEY:-}`、`${JINA_API_KEY:-}` 占位符，运行前通过环境变量注入
- 详细说明见 `使用手册.md`、`安装手册.md`，设计说明见 `提示词.txt`
- `runtime/` 与 `output/` 不入库：`runtime/` 由 setup.sh 生成，也可直接解压 Release 附件；`output/` 由运行过程生成
