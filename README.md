# CodeKeel（龙骨）

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/logo-dark.svg">
  <img src="docs/brand/logo.svg" alt="CodeKeel 龙骨" height="56">
</picture>

CodeKeel（龙骨）是面向开发者与编码代理的业务架构防腐与跨语言骨架工具。

它不重复实现编译器语言服务、图算法库或框图排版引擎，而是通过轻量适配层把成熟开源工具组合在同一份本地 SQLite 架构索引之上：图计算使用 `rustworkx`（缺省环境自动退回纯 Python 实现），编译器级符号索引支持挂载 `SCIP` 与 `clangd`，单语言导入门禁支持联调 `Tach` 与 `dependency-cruiser`，网页端分层正交布线离线内置 `elkjs`。

在此基础上，CodeKeel 专注解决单语言静态工具管不到的三件事：

- **业务架构分层守护与防腐诊断**：校验人工写明的分层方向、模块职责与存储写权限契约；用确定性图算法与提交历史直接算出多子系统循环的精确最小破环切口、绕过门面文件的越权直连、没有代码调用却总是一起改的隐性双份契约、高复杂度变更热点，以及大文件内部的职责孤岛与最小割拆分方案。
- **跨语言与领域脚本链路缝合**：把单语言分析器看不见的跨界连接（如前端请求到后端 HTTP 路由、业务代码生成的领域脚本到 C/C++ 底层引擎注册宏）拼入同一张全局依赖图。
- **人机同源的五级架构蓝图**：基于同一份本地索引，既在内置网页与 Marglot 插件中渲染电路板式分层正交连接图、依赖矩阵与架构防腐建议抽屉，也按严格字节预算向编码代理输出五级缩放卡片与修改影响面。

支持 Python、TypeScript（`.ts`/`.tsx`/`.mts`/`.cts`）与 C/C++。所有分析均为静态只读，不执行也不导入被分析仓库的代码。

## 与现有开源工具的分工

CodeKeel 不替代成熟的语言服务与单语言导入墙，而是按能力边界协作：

| 场景 | 推荐工具 | 与 CodeKeel 的关系 |
| --- | --- | --- |
| 符号级精确跳转、查全部引用、安全重命名 | 编译器语言服务（LSP）或 `Serena` | 优先使用 LSP 或 `Serena`；也可导出 `SCIP` / `clangd` 索引供 CodeKeel 挂载 |
| 单语言包级导入白名单拦截 | `Tach`（Python）或 `dependency-cruiser`（JS/TS） | 可独立运行，也可通过 `codekeel check --with-external-gates` 汇总进同一份报告 |
| 跨语言全景拼接、业务分层防腐契约、图论破环与大文件最小割拆分、五级架构蓝图 | **CodeKeel（龙骨）** | 负责全局业务边界守护、跨界连接与架构腐化诊断 |

## 安装

需要 Python 3.11 或更高版本，无需安装 Node.js（网页端的 `elkjs` 布局引擎已离线打包）。

```bash
git clone https://github.com/yangtaihong59/codekeel.git
cd codekeel
pip install -e ".[all]"    # 完整安装：支持 Python、TypeScript 与 C/C++
```

只分析 Python 项目时可以做最小安装，也可按语言单独勾选：

```bash
pip install -e .           # 仅分析 Python
pip install -e ".[ts]"     # Python + TypeScript
pip install -e ".[cpp]"    # Python + C/C++
```

## 三分钟上手

以下所有命令默认分析当前目录，可用 `--repo <仓库路径>` 指定其他仓库。首次运行会在 `.codekeel/cache/` 下建立 SQLite 索引，之后按文件哈希增量更新。请把 `.codekeel/cache/` 加入 `.gitignore`；若不希望写入被分析目录，用 `--db-path <文件路径>` 把索引放在外部。

### 第一步：零配置打开交互式架构网页与防腐体检

无需编写配置文件，即可按目录自动划分大区与子系统，直接查看依赖结构与架构腐化信号：

```bash
codekeel serve                                 # 启动只读本地网页（默认监听 127.0.0.1:8799）
codekeel advise                                # 输出 A1-A5 架构防腐建议与支配树封装绕过
codekeel advise --subsystem <子系统编号>        # 只看涉及指定子系统的建议
codekeel check --suggest-split <文件或子系统>   # 用最小割与连通分量生成高内聚拆分方案
```

网页端提供 **连接图**（ELK 分层正交布线）、**依赖矩阵** 与 **目录树** 三种视图。点击右上角 **架构防腐建议** 抽屉后，可一键高亮环路中的最小破环边，并展开大文件或大子系统的最小割拆分建议。

### 第二步：写下业务架构意图并锁住增量退化

用 `codekeel init` 生成 `codekeel.yaml` 初稿，只填写人的架构意图：每个子系统的职责（`claim`）、层号（`layer`）、角色（`role`）、存储归属（`objects`）与核心主链路（`flows`）。调用边与符号列表由工具自动提取，不要手写；尚未拿定主意的层号与角色保留 `null`，对应规则会自动标记为未生效而不是误报。

```bash
codekeel init                         # 根据目录结构生成 codekeel.yaml 初稿
codekeel check                        # 运行 K1-K8 边界规则与 planned: true 新模块预检
codekeel check --write-baseline       # 老项目接入：记下存量 K5-K8 问题，后续只拦新增退化
codekeel check --with-external-gates  # 联合运行 Tach / dependency-cruiser 并汇总报告
```

规则说明：

- **K1-K8 确定性边界检查**：覆盖配置格式与路径归属（K1-K3）、声明与备注引用核对（K4）、分层方向与禁入库（K5）、只读查询子系统禁止写入存储（K6）、文件级循环依赖（K7）、跨子系统引用私有符号（K8）。
- **`planned: true` 落位预检**：在动笔写新模块前，先把计划中的子系统、层号、预期依赖与端口写进 `codekeel.yaml`，运行 `codekeel check` 即可提前发现越层、未接端口或重复归属。
- **函数备注标签（可选）**：沿用 Google docstring、TSDoc 或 C++ 注释，支持 `Why`、`Invariant`、`Effects`、`Dispatches` 四个标签，完整格式见 [docs/DESIGN_V2.md](docs/DESIGN_V2.md)。
- **忽略已评估的建议**：对 `codekeel advise` 中确认无需改动的条目，把 `rule`、`about` 与 `why` 写入 `codekeel.yaml` 的 `accepted_advice`，之后不再重复提醒。

### 第三步：按需挂载编译器级精确索引与读懂连接可信度

默认零配置模式使用 Python `ast` 与 `tree-sitter` 做快速静态解析。需要编译器级精确引用时，可通过命令行参数或在 `codekeel.yaml` 的 `adapters` 段挂载 `SCIP` 与 `clangd` 索引，将匹配到的跨文件边升级为 `确定` 可信度：

```bash
codekeel --scip index.scip orient <目标>
codekeel --compile-commands build/compile_commands.json check
```

也可在 `codekeel.yaml` 中持久化配置：

```yaml
adapters:
  scip:
    - .scip/index.scip
  clangd:
    - .clangd/index.scip.json
  compile_commands: build/compile_commands.json
  tach: true
  dependency_cruiser: true
```

每条连接都标注可信度，静态分析判断不了的地方直接暴露，不做静默猜测：

| 可信度标记 | 含义 |
| --- | --- |
| `确定` | 来自定义、导入、本类直接调用、明确跨界注册或挂载的 `SCIP`/`clangd` 编译器索引 |
| `推断` | 由类型注解、成员字段类型或构造赋值推得 |
| `声明` | 来自函数备注中的 `Dispatches`，源码本身无法静态证明 |
| `无法判定` | 存在多态分派、无类型接收者或动态名字；结果会列出源码行号与候选目标，需人工核对 |

看到“没有调用方”时，先检查卡片里的 `无法判定` 列表；若非空，再配合文本搜索或编译器 LSP 复核。

### 第四步：接入编码代理与 Marglot

命令行、MCP 与网页共用同一查询服务与字节预算控制：

```bash
codekeel orient <符号、路径或关键词>     # 融合个性化 PageRank 定位目标、调用方、相关测试与影响面
codekeel zoom                           # 从 L0 系统总览开始，可用 --level 0..4 逐级展开到符号
codekeel trace <函数或类> --in --depth 2 # 展开入向调用链（或用 --out 查出向调用链，支持深度 1..3）
```

代理与外部工作台集成方式：

- **MCP 服务**：运行 `codekeel --repo <仓库路径> mcp`，通过标准输入输出提供 JSON-RPC 2.0 工具接口。
- **代理技能文件**：将 [skills/codekeel/](skills/codekeel/SKILL.md) 复制到编码代理的技能目录。
- **Marglot 插件**：运行 `codekeel install-marglot-assets --marglot-root <目录>` 部署静态资源，再在 Marglot 配置中启用 `codekeel`。

## 五类架构防腐建议与底层算法（A1-A5）

`codekeel advise` 只作诊断提醒，不会让 `codekeel check` 失败（退出码恒为 `0`）。除下表五类建议外，还会通过 `rustworkx` 运行 Lengauer-Tarjan 支配树分析，报告绕过子系统门面文件直连内部实现的封装绕过。

| 编号与名称 | 经典原则与出处 | 底层图论或历史指标 | 何时可以写入 `accepted_advice` 忽略 |
| --- | --- | --- | --- |
| **A1 模块太浅** | Ousterhout《A Philosophy of Software Design》：深模块、透传方法 | 统计文件内原样转交参数的公开函数数量与占比（自动跳过契约、端口、适配、接口、组合根角色） | 该层有意隔开外部库，或为多个调用方提供统一稳定接口 |
| **A2 子系统互相依赖** | Martin《Clean Architecture》：无环依赖原则 | `rustworkx` 强连通分量与最小反馈弧集（MFAS），算出解除整片循环的精确最小破环边集 | 一侧只集中登记另一侧实现，或两个子系统本属同一概念应直接合并 |
| **A3 总是一起改却分在两处** | Martin 共同封闭原则；Fowler《Refactoring》：霰弹式修改 | Git 提交历史共变次数与占比（过滤超大批量提交），并标出无直接代码连接的隐性双份契约 | 两处属于同一协议的两端（如前端与后端），或只是某阶段碰巧同步开发 |
| **A4 高复杂度基础模块频繁变动** | Martin 稳定依赖原则；Tornhill《Code Maat》：复杂度×变更热点 | 生产依赖文件数与近期变更次数乘积排序，结合分支复杂度过滤纯常量表与类型定义表 | 项目仍在早期演进期，或变更均为向后兼容的新增条目 |
| **A5 职责混杂与内部孤岛** | Hitz & Montazeri LCOM4 / Emerge 内聚度分析 | `rustworkx` 文件/类内部调用与共享状态图的连通分量（LCOM4）及 Stoer-Wagner 最小割 | 文件是有意集中存放独立纯函数的工具集，或集中注册表 |

## 实测边界与开发验证

在 20 个真实历史提交任务的配对评估中（每组各跑 40 次，详见 [docs/benchmarks/NEON_PAIRED_EVALUATION.md](docs/benchmarks/NEON_PAIRED_EVALUATION.md)），接入 CodeKeel 后代理在首次修改前读入的内容中位数减少 `28.7%`，验收通过率为 `33/40`（对照组 `34/40`），未达到预设的“减少 `30%` 且通过率不降”门槛。

这组实测结果直接确立了上文的工具分工：纯符号跳转与引用查找交给编译器 LSP 或 `Serena`，CodeKeel 聚焦跨语言依赖拼接、业务分层防腐契约、图论破环与拆分诊断，以及五级架构与影响面地图。同时，在未挂载编译器索引时，无类型接收者与运行时拼接名称仍无法由静态解析唯一确认，结果中会如实列为 `无法判定`。

开发与本地验证命令：

```bash
pip install -e ".[all,dev]"
pytest -q
ruff check src tests
codekeel check
```

完整架构规范、规则编号与索引表结构见 [docs/DESIGN_V2.md](docs/DESIGN_V2.md)。
