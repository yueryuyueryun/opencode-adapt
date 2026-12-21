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

- 全部配置在 `code/config.json`（模型、代理、search/visit 工具、judge、端口）
- **密钥不入库**：`config.json` 只保留 `${EVAL_API_KEY:-}`、`${SERPER_API_KEY:-}`、`${JINA_API_KEY:-}` 占位符，运行前通过环境变量注入
- 详细说明见 `使用手册.md`、`安装手册.md`，设计说明见 `提示词.txt`
- `runtime/` 与 `output/` 不入库，由 setup.sh / 运行过程生成
