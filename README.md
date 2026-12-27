<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/logo-dark.svg">
  <img src="docs/brand/logo.svg" alt="CodeKeel 龙骨" width="372" height="76">
</picture>

<h3>面向开发者与编码代理的业务架构防腐与跨语言骨架引擎</h3>

<p><em>挂载成熟开源图计算与编译器底座 · 守护分层边界 · 缝合跨语言断头路 · 图论破环与最小割拆分</em></p>

<p>
  <img src="docs/assets/badges/python.svg" alt="Python 3.11+" height="22">&nbsp;
  <img src="docs/assets/badges/languages.svg" alt="Languages: Python, TypeScript, C/C++" height="22">&nbsp;
  <img src="docs/assets/badges/graph-kernel.svg" alt="Graph Kernel: rustworkx" height="22"><br>
  <img src="docs/assets/badges/compiler-index.svg" alt="Compiler Index: SCIP, clangd" height="22">&nbsp;
  <img src="docs/assets/badges/layout.svg" alt="Layout: ELK Orthogonal (Offline)" height="22">&nbsp;
  <img src="docs/assets/badges/tests.svg" alt="Tests: 208 Passing" height="22">
</p>

<p>
  <a href="#preview">界面预览</a> &nbsp;·&nbsp;
  <a href="#why-codekeel">为什么做龙骨</a> &nbsp;·&nbsp;
  <a href="#architecture">双层架构</a> &nbsp;·&nbsp;
  <a href="#quickstart">三分钟上手</a> &nbsp;·&nbsp;
  <a href="#diagnostics">五维防腐诊断</a> &nbsp;·&nbsp;
  <a href="#ecosystem">工具生态分工</a> &nbsp;·&nbsp;
  <a href="#integrations">代理与 CI 接入</a>
</p>

</div>

---

<a id="preview"></a>

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-ui-dark.png">
    <img src="docs/assets/hero-ui-light.png" alt="CodeKeel 网页双视图界面：ELK 分层正交连接图、MFAS 破环红线高亮、底部边下钻与右侧 A1-A5 防腐抽屉" width="100%">
  </picture>
  <p><sub><code>codekeel serve</code> 实机渲染（支持 Obsidian Dark / Graphite Dark / Orbital Light 主题）：左侧 4 层 ELK 正交导图高亮 <code>rustworkx MFAS</code> 唯一破环边，底部展开源码级边下钻，右侧列出 A1–A5 架构防腐诊断。</sub></p>
</div>

## 核心能力一览

<table>
  <tr>
    <td width="50%" valign="top">
      <h4>图论精确破环（rustworkx MFAS）</h4>
      <p>多子系统陷入循环依赖时，<code>rustworkx</code> 直接求解权重最小的反馈弧集，一键在导图上标红剪断即可解环的那条反向边，并下钻到具体源码行。</p>
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/bento-mfas-dark.png">
        <img src="docs/assets/bento-mfas-light.png" alt="ELK 正交导图高亮 MFAS 单边破环切口与底部下钻" width="100%">
      </picture>
    </td>
    <td width="50%" valign="top">
      <h4>大文件最小割自动拆分（Stoer-Wagner + LCOM4）</h4>
      <p>自动构建文件或类内部的调用与共享状态图，识别 <code>LCOM4</code> 职责孤岛，用 <code>Stoer-Wagner</code> 最小割给出跨区割边最少的分区符号清单与行号范围。</p>
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/bento-mincut-dark.png">
        <img src="docs/assets/bento-mincut-light.png" alt="A5 职责孤岛检测与 Stoer-Wagner 三分区最小割拆分建议" width="100%">
      </picture>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h4>跨语言穿透与依赖矩阵</h4>
      <p>在正交连接图、子系统依赖矩阵（DSM）与五级目录树间无缝切换，自动缝合前端 <code>fetch</code> 请求、后端 HTTP 路由与 C/C++ 注册宏或 <code>Dispatches</code> 声明边。</p>
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/bento-matrix-dark.png">
        <img src="docs/assets/bento-matrix-light.png" alt="子系统依赖结构矩阵，直观暴露跨语言连接与反向循环单元格" width="100%">
      </picture>
    </td>
    <td width="50%" valign="top">
      <h4>零代码执行、三分钟接入流水线</h4>
      <p>全程纯静态只读解析，不导入也不执行目标仓库代码，无需安装 Node.js。存量老项目运行 <code>--write-baseline</code> 一键锁死历史债务，CI 只拦截新增架构退化。</p>
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/terminal-advise-dark.svg">
        <img src="docs/assets/terminal-advise-light.svg" alt="codekeel advise 与 codekeel check --suggest-split 命令行真实输出" width="100%">
      </picture>
    </td>
  </tr>
</table>

---

<a id="why-codekeel"></a>

## 为什么做龙骨

代码库在多轮迭代和编码代理批量修改后，通常会遇到单语言静态工具管不到的三类问题：

- **业务分层与写权限悄悄腐化**：目录越建越深，只读查询模块开始偷偷写库，底层领域包反向引入上层常量形成多子系统死环，单文件膨胀到几百上千行混入互不通信的职责。
- **跨语言边界出现断头路**：前端 TypeScript 发出的 HTTP 请求在后端 Python 路由处断链，高层编排与底层 C/C++ 插件之间缺乏统一依赖视图，修改一端协议时容易漏改另一端。
- **人与编码代理看的不是同一张图**：人看的手绘架构图很快过期，代理靠全文搜索读入大量无关代码。CodeKeel 基于同一份本地 SQLite 增量索引，既在网页和 Marglot 插件里渲染交互蓝图，又按严格字节预算给代理输出五级缩放卡片与修改影响面。

支持 **Python**、**TypeScript**（`.ts` / `.tsx` / `.mts` / `.cts`）、**C/C++** 与 **Rust**（`.rs`，范围与限制见 [Rust 分析](#rust)）。所有分析均为静态只读。

<a id="ecosystem"></a>

### 与现有开源工具的分工

CodeKeel 不重复造编译器语言服务或单语言导入墙，而是按能力边界协作：

| 场景 | 推荐工具 | 与 CodeKeel 的协作方式 |
| --- | --- | --- |
| 符号级精确跳转、查找全部引用、安全重命名 | 编译器 LSP 或 `Serena` | 优先使用 LSP / `Serena`；也可导出 `SCIP` 或 `clangd` 索引供 CodeKeel 挂载 |
| 单语言包级导入白名单拦截 | `Tach`（Python）或 `dependency-cruiser`（JS/TS） | 可独立运行，也可通过 `codekeel check --with-external-gates` 汇总进同一份报告 |
| 跨语言全景缝合、业务分层防腐契约、图论破环与最小割拆分、五级架构地图 | **CodeKeel（龙骨）** | 负责全局业务边界守护、跨界连接与架构腐化诊断 |

---

<a id="architecture"></a>

## 双层架构与开源引擎挂载槽

CodeKeel 把成熟开源底座通过 `src/codekeel/adapters/` 挂载在同一份本地 SQLite 增量索引之下，自身聚焦于架构意图契约、跨语言缝合、五级边权守恒折叠与防腐诊断：

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
    <img src="docs/assets/architecture-light.svg" alt="CodeKeel 双层架构图：顶部人机同源输出面、中部龙骨核心、底部 rustworkx/SCIP/Tach/elkjs 挂载槽" width="100%">
  </picture>
</div>

| 挂载槽 | 底层引擎 | 承担职责与降级策略 |
| --- | --- | --- |
| 图计算内核 | `rustworkx` | 精确/启发式最小反馈弧集（MFAS）、Lengauer-Tarjan 支配树、个性化 PageRank、LCOM4 与 Stoer-Wagner 最小割；未安装时自动退回纯 Python 实现 |
| 编译器索引 | `SCIP` / `clangd` | 按需导入 `.scip`、`.scip.json` 或 `compile_commands.json` 关联索引，把跨文件边升级为 `确定`；默认零配置使用 Python `ast` 与 `tree-sitter` |
| 单语言门禁 | `Tach` / `dependency-cruiser` | `codekeel check --with-external-gates` 自动探测并汇总外部边界检查结果 |
| 分层框图排版 | `elkjs`（离线内置） | 网页端内置离线 `elk.bundled.js` 执行杉山分层正交布线，不依赖本机 Node.js 环境 |

---

<a id="quickstart"></a>

## 安装与三分钟上手

需要 **Python 3.11** 或更高版本，无需安装 Node.js。

```bash
git clone https://github.com/yangtaihong59/codekeel.git
cd codekeel
pip install -e ".[all]"    # 完整安装：支持 Python、TypeScript、C/C++ 与 Rust
```

只需分析部分语言时可按需安装可选依赖：

```bash
pip install -e .           # 仅分析 Python
pip install -e ".[ts]"     # Python + TypeScript
pip install -e ".[cpp]"    # Python + C/C++
pip install -e ".[rust]"   # Python + Rust
```

以下命令默认分析当前目录，可用 `--repo <路径>` 指定其他仓库。首次运行在 `.codekeel/cache/` 建立 SQLite 索引并按文件哈希增量更新；请把 `.codekeel/cache/` 加入 `.gitignore`，或用 `--db-path <文件路径>` 把索引放在仓库外部。

### 1. 零配置打开交互式导图与架构体检

不写任何配置文件即可按目录自动划分大区与子系统，直接查看正交导图、依赖矩阵与防腐建议：

```bash
codekeel serve                                 # 启动只读本地网页（默认 127.0.0.1:8799）
codekeel advise                                # 输出 A1–A5 架构防腐建议与支配树封装绕过
codekeel advise --subsystem <子系统编号>        # 仅查看涉及指定子系统的建议
codekeel check --suggest-split <文件或子系统>   # 用最小割与连通分量生成高内聚拆分方案
```

### 2. 写下业务架构意图并锁住增量退化

用 `codekeel init` 生成 `codekeel.yaml` 初稿，只需填写人工架构意图（层号 `layer`、角色 `role`、职责 `claim`、存储归属 `objects` 与核心主链路 `flows`）。实际调用边与导出列表由工具自动提取，无需手写；暂未决定的层号与角色留为 `null`，对应规则会诚实标为未生效而不会误报。

```bash
codekeel init                         # 根据目录结构生成 codekeel.yaml 初稿
codekeel check                        # 运行 K1–K8 边界规则与 planned: true 新模块预检
codekeel check --write-baseline       # 老项目接入：锁死存量 K5–K8 问题，后续只拦新增退化
codekeel check --with-external-gates  # 联合运行 Tach / dependency-cruiser 并汇总报告
```

### 3. 按需挂载编译器索引与多级代码导航

需要编译器级精确符号边时，通过命令行或 `codekeel.yaml` 的 `adapters` 段挂载 `SCIP` / `clangd` 索引；日常定位与影响面分析支持五级缩放与深度调用追踪（Rust 索引的生成方法见 [Rust 分析](#rust)）：

```bash
codekeel --scip index.scip orient <目标>                    # 挂载 SCIP 索引并融合 PageRank 定位
codekeel --compile-commands build/compile_commands.json check
codekeel orient <符号、路径或关键词>                         # 输出定位卡片、连接、相关测试与影响面
codekeel zoom --level 1                                    # 逐级展开 L0 系统 -> L4 符号地图
codekeel trace <函数或类> --in --depth 2                    # 展开入向（--in）或出向（--out）调用链
codekeel notes --todo --limit 20                           # 按跨子系统调用方排序列出缺备注符号
```

---

<a id="diagnostics"></a>

## 五维架构防腐诊断（A1–A5）与连接可信度

`codekeel advise` 专注架构退化诊断，退出码恒为 `0`，不阻断 `codekeel check`。除下表五类建议外，还会通过 `rustworkx` 运行 Lengauer-Tarjan 支配树分析，定位绕过子系统门面文件直连内部实现的封装绕过。对确认属于有意设计的条目，可写入 `codekeel.yaml` 的 `accepted_advice`（含 `rule`、`about`、`why`）予以豁免。

| 编号与名称 | 经典原则与出处 | 底层图论或历史指标 | 适合写入 `accepted_advice` 的情况 |
| --- | --- | --- | --- |
| **A1 模块太浅** | Ousterhout《A Philosophy of Software Design》：深模块、透传方法 | 统计文件内原样转交参数的公开函数数量与占比（自动跳过契约、端口、适配、接口、组合根）；不检查 Rust 文件 | 该层有意隔离外部库，或为多个入口提供统一稳定门面 |
| **A2 子系统互相依赖** | Martin《Clean Architecture》：无环依赖原则 | `rustworkx` 强连通分量与最小反馈弧集（MFAS），算出解除整片循环的精确最小破环边集 | 一侧只集中登记另一侧实现，或两个子系统本属同一概念应合并 |
| **A3 总是一起改却分在两处** | Martin 共同封闭原则；Fowler《Refactoring》：霰弹式修改 | Git 提交历史共变次数与占比（过滤大批量提交），并标出无直接静态连接的隐性双份契约 | 两处属于同一协议的两端（如前端与后端），或某阶段巧合同期开发 |
| **A4 高复杂度基础模块频繁变动** | Martin 稳定依赖原则；Tornhill《Code Maat》：复杂度 × 变更热点 | 生产依赖文件数与近期提交次数乘积排序，结合分支复杂度过滤纯常量表与类型表 | 项目处于早期快速演进阶段，或改动仅限向后兼容的条目追加 |
| **A5 职责混杂与内部孤岛** | Hitz & Montazeri LCOM4 / Emerge 内聚度分析 | `rustworkx` 文件/类内部调用与共享状态图连通分量（LCOM4）与 Stoer-Wagner 最小割 | 文件是有意汇集独立纯函数的工具集，或集中式处理器注册表 |

### 连接可信度四档标记

每条依赖边都附带可信度标记，静态解析无法唯一判定的地方直接列出源码行号与候选目标，不做静默猜测：

| 可信度标记 | 来源与含义 | 核对建议 |
| --- | --- | --- |
| `确定` | 来自定义、导入、本类直接调用、明确跨界注册或挂载的 `SCIP` / `clangd` 编译器索引 | 可直接作为边界裁决依据 |
| `推断` | 由类型注解、成员字段类型或构造赋值推得 | 高概率准确，重构前可抽查关键分支 |
| `声明` | 来自函数备注中的 `Dispatches:` 标签，源码静态结构本身无法证明 | 依赖 `K4` 规则校验目标存在性 |
| `无法判定` | 存在多态分派、无类型接收者或运行期动态拼接名称 | 看到“无调用方”时先查盲区列表，再配合 LSP 或文本搜索复核 |

---

<a id="rust"></a>

## Rust 分析

需要安装 `codekeel[rust]`（已包含在 `all` 中）。只做静态分析：不运行 `cargo`、`build.rs` 或过程宏。

**识别范围**：Cargo 包与工作区、模块树、`use` / `pub use`、类型、函数（含函数体内的嵌套函数）、`macro_rules!`、`impl` 和调用点。带 `CACHEDIR.TAG` 标记的目录（如 Cargo 的 `target/`）下的 `.rs` 文件不扫描；`build/`、`dist/` 只在是模块目录时扫描 `.rs`。

**可信度**：

- `确定`：写明的路径（含 `use` 与 `pub use` 链）唯一指到一个仓内条目，或挂载的 `SCIP` 索引给出了目标。
- `推断`：接收者的类型能从写明的签名、字段、构造方式和常见标准库包装（`Option`、`Result`、`Arc`、`Mutex` 等）推出来；写在宏实参里的调用；指到 trait 实现里函数的路径。
- `无法判定`：指向不唯一、接收者类型不明或 trait 动态分发。接收者类型不明的调用，只在仓内有同名方法时记录。
- 指向标准库和外部 crate 的引用不记连接，用于禁用库检查和识别文件、进程副作用。

**测试代码**：`#[cfg(test)]` 的代码和模块，以及 Cargo 的测试、bench、example 目标，触发 K4 的 `may_use` 或 K5 时只记为提示；其他规则不降级。按模块树认定，不看文件名；没有 crate 走得到的文件只认 `tests/`、`benches/`、`examples/` 目录。

**挂载 rust-analyzer 索引**（可选）：补上靠签名推不出来的调用。CodeKeel 不会自己运行它，因为它默认会执行项目里的构建脚本；下面的配置把构建脚本和过程宏都关掉（只写 `"enable": false` 关不掉构建脚本）：

```bash
rustup component add rust-analyzer rust-src   # 缺 rust-src 时，经标准库的调用补不上
echo '{"cargo":{"buildScripts":{"enable":false,"overrideCommand":["true"]}},"procMacro":{"enable":false}}' > ra.json
rust-analyzer scip . --config-path ra.json
codekeel --scip index.scip check
```

- 索引只回答“这个位置上的名字指向谁”，不新增节点。两边一致记 `确定`，不一致记 `无法判定`；指到 trait 声明的调用记 `推断`，并保留动态分发的记录。
- 结果只对应生成索引时的平台和 feature。
- 改过的文件会退回自身分析并给出警告，提示重新生成索引。索引里没有源码哈希，第一次挂载前就改过的文件只能靠位置核对，不一定都能发现，所以生成后请尽快挂载。

**已知限制**：

- 没有可读的 `Cargo.toml` 时，跨文件路径不解析。
- 宏不展开，`#[cfg]` 不求值：`#[cfg]` 造成的重复定义记 `无法判定`；宏生成的定义看不见，个别情况下会连到别处的同名条目。过程宏属性和派生对任何规则都不可见，如 `#[derive(serde::Serialize)]`。
- 不推导闭包参数、泛型实参和 trait 约束。`Deref` 目标、未导入的 trait 与自身方法同名时，`推断` 可能指错。
- 运算符、`?` 的隐式转换和 `Default::default()` 这类经标准库 trait 的路径不记连接。
- 经门面 crate 用到的依赖记在定义该条目的 crate 上，`may_use` 要把它也列出来。
- 禁止启动进程要在依赖组里写 `std::process`；经仓内路径依赖引入的 crate 算仓内代码，不按外部库匹配。
- K6 只认 `std` / `tokio::fs` 的直接写调用和链式 `OpenOptions`，不认经文件句柄的写入。
- 不识别 Rust 的 HTTP 路由，前端请求不会缝合到 Rust 处理函数。
- `advise` 对 Rust 的精度较低，例如经 `pub use` 门面的调用可能被列为封装绕过。

---

<a id="integrations"></a>

## 完整参考与集成指南

<details>
<summary>📄 <strong>codekeel.yaml 完整配置示例（分层、写权限、外部引擎挂载与建议豁免）</strong></summary>

```yaml
schema: codekeel.v2
thesis: 保持四层单向依赖边界（基础与契约 -> 领域引擎 -> 应用编排 -> 交互接口），查询子系统禁止写入持久化仓储。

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
    claim: 面向界面层的只读聚合查询（K6 禁止写操作）。
    home: [只读查询]
  interfaces.http_api:
    layer: 3
    role: 接口
    paths: [src/app/api]
    claim: HTTP 路由入口与请求校验。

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
    why: Python 与 C++ 共享同一二进制帧协议，已由集成测试锁死字段对齐。
```

函数备注支持可选的 `Why:`、`Invariant:`、`Effects:` 与 `Dispatches:` 标签，兼容 Google docstring、TSDoc、C++ 注释与 Rust 的 `///` 文档注释，完整语法见 [docs/DESIGN_V2.md](docs/DESIGN_V2.md)。

</details>

<details>
<summary>🛡️ <strong>K1–K8 八条确定性边界规则一览</strong></summary>

| 规则编号 | 检查范围 | 无 `codekeel.yaml` 时 | 说明 |
| --- | --- | --- | --- |
| **K1** | 配置格式与 schema 校验 | 未生效 | 校验 `codekeel.v2` 结构、字段类型与层号合法性；失败时停止后续规则 |
| **K2** | 路径归属完整性 | 未生效 | 报告配置中不存在的路径、重复归属与未被任何子系统认领的源码文件 |
| **K3** | `home` 概念唯一归属 | 未生效 | 防止同一核心领域概念在多个子系统中重复声明归属 |
| **K4** | 配置与备注引用核对 | 部分生效 | 校验 `flows`、`may_use` 及函数备注中的 `Dispatches:` / `Effects:` 目标是否存在 |
| **K5** | 分层方向与禁入库 | 未生效 | 拦截低层反向依赖高层、违反 `forbid` 依赖组及越过 `may_use` 白名单；Rust 可按路径只禁某个 crate 的一部分，如 `std::process` |
| **K6** | 读写权限隔离 | 未生效 | 拦截 `role: 查询` 子系统直接调用或声明写入存储对象（`objects`）；Rust 代码中只自动识别 `std` / `tokio` 的文件写入 |
| **K7** | 文件级循环导入 | **生效** | 检出顶层运行时导入闭环，列出完整最短环路与导入行号；不检查 `.rs`，同一 crate 的模块可以合法地互相引用 |
| **K8** | 跨子系统私有符号引用 | **生效** | 拦截跨子系统直接导入或调用以下划线开头的内部私有符号；不检查 `.rs`，Rust 的私有性由编译器保证 |

此外，在 `codekeel.yaml` 中为待开发模块写入 `planned: true` 后运行 `codekeel check`，可在落笔编码前提前检出越层依赖、未实现端口与重复归属。

</details>

<details>
<summary>🤖 <strong>接入编码代理（MCP 配置示例：Claude Code / Cursor / PI / Antigravity）与 Marglot 插件</strong></summary>

CodeKeel 提供标准 stdio JSON-RPC 2.0 MCP 服务，暴露 `codekeel_orient`、`codekeel_zoom`、`codekeel_trace`、`codekeel_notes_todo`、`codekeel_check`、`codekeel_advise` 六个只读工具，与 CLI 和网页端共享同一查询内核及字节预算上限。

#### MCP 客户端配置示例（Claude Code / Cursor / Antigravity / PI）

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

#### 代理技能文件

将 [skills/codekeel/SKILL.md](skills/codekeel/SKILL.md) 复制到编码代理的技能目录，引导代理优先用 `orient`、`zoom`、`trace`、`check`、`advise` 理解架构边界与修改影响面。

#### Marglot 原生插件

```bash
codekeel install-marglot-assets --marglot-root /path/to/marglot
```

部署静态资源后，在 Marglot 配置文件中启用 `[plugins.codekeel]` 并登记仓库路径即可在工作台内直接使用双视图导图。

</details>

<details>
<summary>⚙️ <strong>GitHub Actions CI 架构防腐门禁配置示例</strong></summary>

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
          fetch-depth: 0   # 供 A3/A4 提交历史分析与 --since 备注陈旧检查使用
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install -e ".[all]"
      - name: Run K1–K8 architecture gate (with baseline)
        run: codekeel check --with-external-gates
      - name: Print non-blocking anti-corruption advice (A1–A5)
        run: codekeel advise
```

首次接入存量仓库时，先在本地执行 `codekeel check --write-baseline` 并提交 `.codekeel/baseline.json`，CI 即会在不打断现有开发节奏的前提下拦截所有新增越层、循环导入与私有符号穿透。

</details>

---

## 实测边界、目录结构与开发验证

### 实测边界

在 20 个真实历史提交任务的配对评估中（每组各跑 40 次，详见 [docs/benchmarks/NEON_PAIRED_EVALUATION.md](docs/benchmarks/NEON_PAIRED_EVALUATION.md)），接入 CodeKeel 后代理在首次修改前读入的内容中位数减少 **28.7%**（20 题中 19 题更少，配对检验 `p < 0.001`），验收通过率为 **33/40**（对照组 **34/40**），未达到预设的“减少 30% 且通过率不降”门槛。

这组数据明确了工具分工：单语言符号精确跳转与引用查找交给编译器 LSP 或 `Serena`，CodeKeel 聚焦跨语言依赖缝合、业务分层防腐契约、图论破环与大文件最小割拆分，以及五级架构影响面地图。在未挂载 `SCIP` / `clangd` 时，无类型接收者与动态拼接名称仍会如实归入 `无法判定`。

### 仓库目录结构

```text
src/codekeel/
├── adapters/        # 可插拔开源引擎适配层（rustworkx、SCIP/clangd、Tach/dep-cruiser）
├── extract/         # 单文件只读静态提取（Python AST、TypeScript、C/C++、Rust、HTTP 桥、备注标签）
├── resolve/         # 全仓跨文件边解析、可信度分级与无法判定盲区记录
├── index/           # SQLite 增量索引构建、五级边权守恒折叠与模块深度统计
├── check/           # K1–K8 确定性规则、待建预检、基线锁、A1–A5 架构防腐诊断
├── view/            # L0–L4 卡片渲染、个性化 PageRank 定位、调用链追踪与影响面
├── web/             # 零构建双视图前端（离线 elkjs 正交导图、DSM 矩阵、防腐建议抽屉）
├── marglot_plugin/  # Marglot 宿主薄适配层
├── cli.py           # 命令行入口
├── mcp_server.py    # stdio JSON-RPC 2.0 MCP 服务
└── serve.py         # 只读本地 HTTP 服务
```

### 本地开发与回归测试

```bash
pip install -e ".[all,dev]"
pytest -q             # 当前 440 项回归测试全通过
ruff check src tests  # 静态代码风格与 lint 检查
codekeel check        # 用 CodeKeel 自检自身仓库的分层边界
```

完整架构规范见 [docs/DESIGN_V2.md](docs/DESIGN_V2.md)，品牌标志与色彩规范见 [docs/brand/README.md](docs/brand/README.md)。
