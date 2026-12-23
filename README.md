# CodeKeel（龙骨）

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/logo-dark.svg">
  <img src="docs/brand/logo.svg" alt="CodeKeel 龙骨" height="56">
</picture>

给 AI 编码代理用的代码地图：从整个系统一路展开到单个函数，说明**改哪里、谁在用它、改了会影响什么**，让代理先看图，再只读需要的那几段源码。

支持 Python、TypeScript 与 C/C++。只做静态分析，不执行、不导入被分析的代码，不需要 Node.js。

## 安装

需要 Python 3.11 或更高版本。

```bash
git clone https://github.com/yangtaihong59/codekeel
pip install -e "codekeel[all]"    # 只分析 Python 时可去掉 [all]
```

## 三分钟上手

在要分析的仓库根目录运行：

```bash
codekeel orient 函数名或关键词      # 主入口：定位目标，给出含义、调用方、影响面
codekeel zoom                      # 从系统总览开始，逐级往下看
codekeel trace 函数名 --in         # 展开完整的调用链
```

首次运行会建立索引，存放在 `.codekeel/cache/`；之后自动增量更新。请把这个目录加入 `.gitignore`。不想写入被分析的仓库时，用 `--db-path` 指定别的位置。

不写任何配置就能用。此时子系统按目录自动划分，层号和角色显示为“未指定”，依赖它们的规则不生效。

## 怎样读结果

每条连接都带可信度：

| 标记 | 含义 |
| --- | --- |
| 确定 | 由定义、导入或本类方法直接得到 |
| 推断 | 由类型注解、构造赋值等推得 |
| 声明 | 来自函数备注中的 `Dispatches`，代码本身无法证明 |
| 无法判定 | 可能有关，但不能确认；会列出位置，需要自己核对 |

**“没有调用方”不等于“没人调用”**：先看有没有“无法判定”，有就用文本搜索补查。

## 写下架构意图（可选）

```bash
codekeel init      # 按目录生成 codekeel.yaml 初稿
codekeel check     # 按 8 条规则检查，如依赖方向、循环导入、跨子系统使用私有函数
```

`codekeel.yaml` 只写人的意图：每个子系统负责什么、在哪一层、谁可以写哪个存储。调用关系由工具提取，不要手写。还没想清楚的层号和角色保留 `null`，不要随便填。

首次接入老项目时，运行 `codekeel check --write-baseline` 记下存量问题，之后只有新增问题才会失败。

函数备注沿用 Google docstring 或 TSDoc，另加四个可选标签：`Why`、`Invariant`、`Effects`、`Dispatches`。写法见[设计规范第 4 节](docs/DESIGN_V2.md)。

## 听听架构经典怎么说

```bash
codekeel advise                              # A1–A5 架构防腐建议（MFAS 破环、Code Maat 热点、Emerge LCOM4）
codekeel check --suggest-split <文件或子系统>  # rustworkx 最小割 / 连通分量高内聚拆分方案
codekeel check --with-external-gates         # 联合运行 Tach / dependency-cruiser 单语言边界门禁
codekeel --scip index.scip orient <符号>      # 挂载 SCIP / clangd 编译器级索引（confidence=确定）
```

列出五类值得留意的地方：模块太浅（A1）、子系统互相依赖（A2，由 `rustworkx` 精确计算最小反馈弧集 MFAS 定位真正破环切口）、总是一起改却分在两处（A3）、很多人依赖的逻辑热点经常变（A4，经 Code Maat 复杂度过滤纯数据表）、职责混杂（A5，Emerge LCOM4 内部孤岛检测）。每条都写明事实与位置、出自哪本书、什么情况下可以不听。它只是提醒，不会让检查失败；决定不改的，把理由写进 `codekeel.yaml` 的 `accepted_advice`，以后就不再重复。

## 两层定位与工具分工

CodeKeel 采用**上层核心价值 + 下层挂载成熟开源引擎**的两层架构：

- **上层（CodeKeel 核心）**：业务架构防腐与坏味道治理（K1–K8、`planned:true` 预检、A1–A5 建议）、跨语言与领域桥接（Frontend ↔ HTTP ↔ Backend ↔ AFSIM WSF/UtScript C++）、五层子系统蓝图与双视图网页 / Marglot 插件。
- **下层（`src/codekeel/adapters/` 挂载引擎）**：
  - `rustworkx`：强连通分量、最小反馈弧集（MFAS）、Lengauer–Tarjan 支配树封装绕过、个性化 PageRank 排序、Stoer–Wagner 最小割拆分；
  - `SCIP` / `clangd`：可选挂载编译器级精确索引（`adapters.scip` / `adapters.clangd` / `--scip` / `--compile-commands`）；
  - `Tach` / `dependency-cruiser`：可选挂载单语言导入墙门禁（`--with-external-gates`）；
  - `elkjs`：网页端离线分层正交图布局。
- **协作分工**：符号级精确跳转与重命名优先交给编译器 LSP / `Serena`；单语言导入墙可交给 `Tach` / `dependency-cruiser`；跨语言全局架构地图、业务边界守护与反腐建议交给 `CodeKeel`。

## 接入 AI 代理

- **技能文件**：把 `skills/codekeel/` 复制到代理的技能目录。
- **MCP**：`codekeel --repo <仓库> mcp`，通过标准输入输出通信。
- **网页**：`codekeel serve`，默认只监听 `127.0.0.1:8799`。
- **Marglot 插件**：先运行 `codekeel install-marglot-assets --marglot-root <目录>`，再在 Marglot 配置中启用 `codekeel`。

## 目前的效果与局限

- 用 Neon 做的对比试验（20 个历史任务，每组各 40 次）中，代理动手修改前读进的内容减少 28.7%，通过验收 33/40，对照组 34/40。**按预设目标仍未通过**：目标是减少 30% 且成功率不降，见[试验报告](docs/benchmarks/NEON_PAIRED_EVALUATION.md)。
- 它帮助定位，不能代替阅读将要修改的代码。
- 没有类型注解的对象、运行时拼出的名字，静态分析认不出来。

## 开发

```bash
pip install -e ".[all,dev]"
pytest -q
ruff check src tests
```

设计依据见 [docs/DESIGN_V2.md](docs/DESIGN_V2.md)。
