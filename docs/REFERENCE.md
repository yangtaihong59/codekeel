# CodeKeel 参考手册

本文记录 `codekeel.yaml` 与 `lessons.yaml` 配置结构、`K1-K8` 规则、`A1-A8` 诊断、命令行参数、MCP 服务、CI 接入与开发验证方法。完整设计规范见 [docs/DESIGN_V2.md](DESIGN_V2.md)。

## codekeel.yaml 配置参考

`codekeel.yaml` 只写人工架构意图。实际调用边、导出列表与文件哈希由工具从源码自动提取。未决定的 `layer` 或 `role` 可留为 `null`，对应规则会在输出中标为未生效。

```yaml
schema: codekeel.v2
thesis: 保持四层单向依赖边界，查询子系统禁止写入持久化仓储。

library_groups:
  web: [fastapi, starlette]
  db: [sqlite3, sqlalchemy]
  process: [subprocess]

layers:
  0: {name: 基础与契约, forbid: [web, process]}
  1: {name: 领域引擎, forbid: [web, db, process]}
  2: {name: 应用编排, forbid: [web]}
  3: {name: 交互接口, forbid: []}

objects:
  mission-store:
    kind: store
    owner: foundation.store
    aliases: [missions.db]

subsystems:
  foundation.contracts:
    layer: 0
    role: 契约
    paths: [src/app/contracts]
    claim: 跨层共享数据结构与协议定义。
    home: [核心模型]
  foundation.store:
    layer: 0
    role: 存储
    paths: [src/app/store]
    claim: 持久化仓储的唯一写入归属。
    home: [持久化仓储]
  app.query_facade:
    layer: 2
    role: 查询
    paths: [src/app/queries]
    claim: 面向接口层的只读聚合查询，K6 禁止写操作。
    home: [只读查询]
  interfaces.http_api:
    layer: 3
    role: 接口
    paths: [src/app/api]
    claim: HTTP 路由入口与请求校验。
  app.export_worker:
    layer: 2
    role: 用例
    planned: true
    paths: [src/app/export]
    may_use: [foundation.contracts, foundation.store]
    claim: 待建导出流水线，编码前参与 K1-K6 预检。

adapters:
  scip:
    - .scip/index.scip
  clangd:
    - .clangd/index.scip.json
  compile_commands: build/compile_commands.json
  tach: true
  dependency_cruiser: true

accepted_advice:
  - rule: A3
    about: [engine.cpp_core, foundation.contracts]
    why: Python 与 C++ 共享同一二进制帧协议，集成测试校验字段对齐。
```

函数备注支持可选的 `Why:`、`Invariant:`、`Effects:` 与 `Dispatches:` 标签，兼容 Python docstring、TSDoc 与 C++ 注释。

## lessons.yaml 模块化教训库

`lessons.yaml` 使用 `codekeel.lessons.v1` schema，默认放在仓库根目录。每条教训绑定一个或多个 `codekeel.yaml` 中已声明的子系统 ID。每个模块活跃教训上限为 5 条，超出时输出收敛警告。

```yaml
schema: codekeel.lessons.v1
lessons:
  - id: CK01-extract-stateless-single-file
    modules:
      - extract
    symptom: 在 extract 层引入跨文件查询或 sqlite3/subprocess 依赖。
    rule: extract 层只看单个源码文件并产出纯结构化事实，严禁读取其他文件、访问 SQLite 或启动子进程。
    verify: 运行 codekeel check 确认第 1 层零 K5 错误，并跑通增量提取单测。
```

常用命令如下：

```bash
codekeel lessons check                  # 校验 schema、必填字段与模块绑定
codekeel lessons list                   # 列出全部教训
codekeel lessons list --module extract  # 按模块前缀筛选教训
```

运行 `codekeel impact <目标>` 时，工具只投喂命中受影响模块或路径的教训，避免把无关历史规则塞进代理上下文。

## K1-K8 确定性边界规则

| 规则 | 检查范围 | 无 `codekeel.yaml` 时 | 说明 |
| --- | --- | --- | --- |
| `K1` | 配置格式与 schema 校验 | 未生效 | 校验 `codekeel.v2` 结构、字段类型与层号合法性；失败时停止后续规则 |
| `K2` | 路径归属完整性 | 未生效 | 报告不存在的路径、重复归属与未归属任何子系统的源码文件 |
| `K3` | `home` 概念唯一归属 | 未生效 | 防止同一领域概念在多个子系统中重复声明归属 |
| `K4` | 配置与备注引用核对 | 部分生效 | 校验 `flows`、`may_use`、`lessons.yaml` 模块绑定及 `Dispatches:` / `Effects:` 目标 |
| `K5` | 分层方向与禁用库 | 未生效 | 拦截低层反向依赖高层、违反 `forbid` 依赖组与越过 `may_use` 白名单 |
| `K6` | 读写权限隔离 | 未生效 | 拦截 `role: 查询` 子系统直接调用或声明写入存储对象 |
| `K7` | 文件级循环导入 | 生效 | 检出顶层运行时导入闭环，列出最短环路与导入行号 |
| `K8` | 跨子系统私有符号引用 | 生效 | 拦截跨子系统导入或调用下划线开头的内部私有符号 |

## A1-A8 架构防腐诊断与支配树分析

`codekeel advise` 退出码恒为 `0`，不阻断 `codekeel check`，遵循不对称上下界原则：下界（`K1-K8` 硬门禁与 `A2-A5` 解耦拆分诊断）守住防跨层耦合与防巨石底线；上界（`A1` 与 `A6-A8` 反过度抽象诊断）只做非阻断提醒，自动豁免六边形边界角色（`契约`、`端口`、`适配`、`接口`、`组合根`）与拥有单测替身的抽象，并通过 `A6/K5` 依赖倒置守卫与 `A8/A5` 合并上限缓冲带（`<= 320` 行，低于 `A5` 的 `400` 行）避免上下界左右互搏。除下表八类建议外，工具还会通过 `rustworkx` 运行 Lengauer-Tarjan 支配树分析，报告绕过子系统门面文件直连内部实现的封装绕过。确认属于有意设计的条目可写入 `codekeel.yaml` 的 `accepted_advice` 字段豁免。

| 编号 | 分工 | 名称 | 原则出处 | 底层指标 | 适合豁免的情况 |
| --- | --- | --- | --- | --- | --- |
| `A1` | 上界 | 模块太浅 | Ousterhout《A Philosophy of Software Design》 | 文件内原样转交参数的公开函数数量与占比，自动跳过契约、端口、适配、接口与组合根 | 有意隔离外部库或提供统一门面 |
| `A2` | 下界 | 子系统互相依赖 | Martin《Clean Architecture》无环依赖原则 | `rustworkx` 强连通分量与最小反馈弧集（MFAS），给出解除循环的最小破环边集 | 一侧只集中登记另一侧实现，或两者应合并 |
| `A3` | 下界 | 总是一起改却分在两处 | Martin 共同封闭原则；Fowler《Refactoring》 | Git 历史共变次数与占比，过滤单次超 20 文件的大批量提交 | 两处属于同一协议的两端，或巧合同期开发 |
| `A4` | 下界 | 高复杂度基础模块常变 | Martin 稳定依赖原则；Tornhill《Code Maat》 | 生产依赖文件数与近期提交次数，结合分支复杂度过滤纯常量与类型表 | 项目早期演进，或只做向后兼容追加 |
| `A5` | 下界 | 职责混杂与内部孤岛 | Hitz & Montazeri LCOM4 | `rustworkx` 内部调用与共享状态图连通分量（LCOM4）与 Stoer-Wagner 最小割 | 独立纯函数工具集，或集中式处理器注册表 |
| `A6` | 上界 | 单一实现的内部抽象 | Martin YAGNI；Fowler《Refactoring》Speculative Generality | 非边界子系统内行为抽象（`ABC`/`Protocol`/`abstract class`/方法接口）全仓仅 1 个生产实现且无测试替身，自动豁免 `K5` 跨层依赖倒置端口与纯数据载体 | 近期即将接入第二种实现，或用于隔离外部慢依赖以便离线打桩测试 |
| `A7` | 上界 | 多层直线转交链 | Ousterhout Pass-Through Chain；Fowler Middle Man | 生产调用图上连续 `>= 3` 跳（含 `>= 2` 个非边界单进单出、零实质分支的中间跳板），极大链去重归并 | 中间节点承担跨线程调度、权限拦截或协议边界转换 |
| `A8` | 上界 | 只服务一处的碎片文件 | Ousterhout Classitis / Over-Fragmentation | 非边界非入口超小逻辑文件（有效代码 `<= 40` 行、公开符号 `<= 2` 个）仅被同子系统唯一上游依赖，且合并后 `<= 320` 行（低于 `A5` 阈值 `400` 行防震荡） | 承载独立演进概念、隔离重依赖，或即将被同子系统其他文件复用 |

## 连接可信度四档标记

| 标记 | 来源 | 复核方式 |
| --- | --- | --- |
| `确定` | 定义、导入、本类直接调用、明确跨界注册或挂载的 `SCIP` / `clangd` 索引 | 可直接作为边界裁决依据 |
| `推断` | 类型注解、成员字段类型或构造赋值 | 重构前抽查关键分支 |
| `声明` | 函数备注中的 `Dispatches:` 标签 | 依赖 `K4` 校验目标存在性 |
| `无法判定` | 多态分派、无类型接收者或运行期动态拼接名称 | 看到无调用方时先查盲区列表，再结合 LSP 或文本搜索复核 |

## 开源引擎挂载槽

CodeKeel 通过 `src/codekeel/adapters/` 挂载成熟开源底座：

- **图计算内核**：`rustworkx` 执行 MFAS、Lengauer-Tarjan 支配树、个性化 PageRank、LCOM4 与 Stoer-Wagner 最小割；未安装时退回纯 Python 实现。
- **编译器索引**：按需导入 `.scip`、`.scip.json` 或 `compile_commands.json` 配套索引，把跨文件边升级为 `确定`；默认零配置使用 Python `ast` 与 `tree-sitter`。
- **单语言门禁**：`codekeel check --with-external-gates` 自动探测并汇总 `Tach` 与 `dependency-cruiser` 结果。
- **分层排版**：网页端内置离线 `elk.bundled.js`，执行分层正交布线，不依赖 Node.js。

## 命令行与共享缓存参考

所有查询命令支持 `--repo <路径>`、`--config <路径>`、`--db-path <路径>`、`--readonly-index`、`--no-cache`、`--cache-stats` 与 `--json`。

```bash
codekeel orient <符号、路径或关键词>                # 输出定位卡片、连接、相关测试与影响面
codekeel zoom --level 1                           # 逐级展开 L0 系统到 L4 符号地图
codekeel trace <函数或类> --in --depth 2          # 展开入向（--in）或出向（--out）调用链
codekeel impact <路径或符号> --depth 2            # 改码前影响面、必跑测试与 lessons 投喂
codekeel impact --base main                       # 按相对基线的变更文件聚合计算影响面
codekeel diff --base main --fail-on new           # 原生对比 Git 基线，四分类归因
codekeel check --write-baseline                   # 锁死存量 K5-K8 问题，只拦新增退化
codekeel check --suggest-split <文件或子系统>     # 生成最小割高内聚拆分方案
codekeel check --with-external-gates              # 联合运行 Tach 与 dependency-cruiser
codekeel --scip index.scip orient <目标>          # 挂载 SCIP 索引查询
codekeel --compile-commands build/compile_commands.json check
codekeel notes --todo --limit 20                  # 按跨子系统调用方列出待补备注符号
codekeel cache status                             # 查看跨工作树共享缓存命中与体积
codekeel cache clean                              # 清理共享缓存
```

跨 Git 工作树默认在公共 `.git/codekeel-cache/` 复用按文件 SHA-256 与分析器版本键控的单文件事实与整库快照。通过 `CODEKEEL_CACHE_DIR` 可自定义缓存目录，传入 `--no-cache` 可绕过缓存做全量验证。

## 编码代理与 Marglot 集成

### MCP 服务配置

`codekeel mcp` 启动 stdio JSON-RPC 2.0 只读服务，与 CLI 共享 `CodeKeelQueryService` 和 32 KiB 输出预算，暴露 7 个只读工具：`codekeel_orient`、`codekeel_zoom`、`codekeel_trace`、`codekeel_impact`、`codekeel_notes_todo`、`codekeel_check`、`codekeel_advise`。

在 Claude Code、Cursor、Antigravity 或 PI 中添加如下配置：

```json
{
  "mcpServers": {
    "codekeel": {
      "command": "codekeel",
      "args": ["--repo", "/path/to/your/repo", "mcp"]
    }
  }
}
```

### 代理技能文件

将 [skills/codekeel/SKILL.md](../skills/codekeel/SKILL.md) 复制到编码代理的技能目录，引导代理先用 `orient`、`impact` 与 `trace` 定位代码和边界，再打开目标行段。

### Marglot 原生插件

部署前端静态资源到 Marglot 后，在 Marglot 配置中启用 `[plugins.codekeel]` 并登记仓库路径：

```bash
codekeel install-marglot-assets --marglot-root /path/to/marglot
```

## GitHub Actions CI 配置示例

```yaml
name: architecture-gate

on:
  push:
    branches: [main]
  pull_request:

jobs:
  codekeel:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install -e ".[all]"
      - name: Run baseline diff gate
        run: codekeel diff --base origin/main --fail-on new --with-external-gates
      - name: Validate lessons registry
        run: codekeel lessons check
```

## 仓库目录与本地开发验证

```text
src/codekeel/
├── adapters/        # 开源引擎适配层（rustworkx、SCIP/clangd、Tach/dependency-cruiser）
├── extract/         # 单文件只读静态提取（Python AST、TypeScript、C/C++、HTTP 桥、备注标签）
├── resolve/         # 全仓跨文件边解析、可信度分级与无法判定盲区记录
├── index/           # SQLite 增量索引、跨工作树共享缓存、五级折叠与模块深度统计
├── check/           # K1-K8 规则、待建预检、原生基线 diff、基线锁与 A1-A8 诊断
├── view/            # L0-L4 卡片、PageRank 定位、调用链追踪与 impact 影响面
├── web/             # 零构建双视图前端（离线 elkjs 正交导图、DSM 矩阵、诊断抽屉）
├── marglot_plugin/  # Marglot 宿主薄适配层
├── lessons.py       # lessons.yaml 解析、校验与按模块筛选
├── cli.py           # 命令行入口
├── mcp_server.py    # stdio JSON-RPC 2.0 MCP 服务
└── serve.py         # 只读本地 HTTP 服务
```

本地回归验证命令如下：

```bash
pip install -e ".[all,dev]"
pytest -q             # 当前 224 项回归测试
ruff check src tests  # 静态 lint 检查
codekeel check        # 自检本仓库分层边界
codekeel lessons check
```
