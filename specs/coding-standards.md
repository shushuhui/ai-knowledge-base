# 编码规范（coding-standards）

| 项 | 内容 |
| --- | --- |
| 版本 | v0.1 |
| 日期 | 2026-11-27 |
| 状态 | 生效（`AGENTS.md` §4 的规范化展开） |
| 关联 | `AGENTS.md`、`pyproject.toml`、`docs/design.md` |

> 本文是编码规范的**规范性说明**；与 `AGENTS.md` 冲突时，以更严格者为准，并同步修订两份文档。

## 1. 适用范围

`src/`、`tests/`、`.opencode/skills/**/scripts/` 下的 Python 代码，以及仓库内的配置与数据文件。

## 2. 语言与格式

- 运行时 Python 3.12（`pyproject.toml` 声明 `requires-python = ">=3.12"`）。
- 遵循 PEP 8，行宽 **88**，格式化与静态检查统一用 `ruff` / `black`。
- 提交前必须通过：`uv run ruff format .`、`uv run ruff check .`。

## 3. 命名

| 对象 | 规则 | 示例 |
| --- | --- | --- |
| 模块 / 包 / 变量 / 函数 | `snake_case` | `fetch_trending` |
| 类 | `PascalCase` | `SchemaValidationError` |
| 常量 | `UPPER_SNAKE_CASE` | `TRENDING_URL` |
| 测试文件 | `test_*.py`，置于 `tests/` | `test_validate.py` |

## 4. 类型与文档

- 函数签名必须带完整类型标注。
- 公开模块、类、函数写 **Google 风格 docstring**，含 `Args` / `Returns` / `Raises`（适用时）。
- 模块顶部写一句话职责说明。

## 5. 日志与输出

- 日志一律通过 `logging`，禁止裸 `print()`。
- 机器可读的 CLI 输出（如 JSON 写 stdout）属**接口**而非日志；进程日志必须走 **stderr**。
- Windows 下输出 UTF-8 内容时显式处理编码，避免 GBK 报错。

## 6. 异常处理

- 禁止裸 `except:`。
- 捕获具体异常，记录日志后按需向上抛出。
- 顶层 CLI 若为满足「失败不抛异常」的契约而兜底捕获 `Exception`，必须记录日志且不得吞掉关键信息。

## 7. 配置与密钥

- 非敏感配置来自 `config.toml`；密钥只来自环境变量（模板 `.env.example`）。
- 禁止硬编码密钥、令牌、Webhook、聊天 ID。
- 启动时校验必需变量，缺失即 fail-fast。

## 8. 测试

- 测试放 `tests/`，文件命名 `test_*.py`。
- 使用 `pytest`；覆盖率门槛 **≥ 80%**（`pyproject.toml` 已配 `--cov-fail-under=80`）。
- 技能自带脚本的独立测试可放技能目录，并在文档中给出显式运行命令。

## 9. 数据契约变更

修改 `schema/*.schema.json` 时，必须同步更新 `src/schema/validate.py`，并保证：

```bash
uv run python -m src.schema.validate knowledge/articles
uv run python -m src.schema.validate knowledge/raw --kind raw
```

- 不得绕过数据契约。
- 不得编造数据或写入无法追溯的字段。

## 10. 提交前检查

```bash
uv sync
uv run ruff format .
uv run ruff check .
uv run pytest
```

四项全绿才可提交；CI 至少执行 lint + 单测 + 密钥扫描。

## 11. 红线（摘要）

1. 不泄露任何密钥。
2. 不修改或删除 `knowledge/raw/`（只 byte-append）。
3. 不编造数据，`source_url` 指向真实页面。
4. 不绕过门禁分发。
5. 不留裸 `print()` 与调试残留。
6. 不绕过数据契约。
7. 不做破坏性 Git 操作。
8. 不滥用抓取，遵守 API / robots.txt 与限速。

完整红线以 `AGENTS.md` §9 为准。
