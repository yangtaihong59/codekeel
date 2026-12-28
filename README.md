<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/logo-dark.svg">
  <img src="docs/brand/logo.svg" alt="CodeKeel 龙骨" width="320" height="65">
</picture>

<p>面向多代理并行工程的跨语言代码骨架、分层门禁与影响面索引。</p>

<p>
  <img src="docs/assets/badges/python.svg" alt="Python 3.11+" height="22">&nbsp;
  <img src="docs/assets/badges/tests.svg" alt="224 tests" height="22">&nbsp;
  <a href="LICENSE"><img src="docs/assets/badges/license.svg" alt="Apache-2.0" height="22"></a>
</p>

</div>

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/focal-ui-dark.png">
    <img src="docs/assets/focal-ui-light.png" alt="CodeKeel 局部导图：ELK 分层正交节点、rustworkx MFAS 破环红边与 A2 循环依赖诊断" width="100%">
  </picture>
  <p><sub><code>codekeel serve</code> 局部视图：分层正交连接、<code>rustworkx</code> MFAS 唯一破环红边与 A2 循环依赖诊断。</sub></p>
</div>

## 解决什么问题

代码库扩大到多语言规模，多个编码代理在独立工作树并行改码时，单语言 Linter 与编辑器 LSP 管不住三类失控。

- **局部功能能跑，整体架构持续退化。**
  代理习惯往现成大文件继续追加逻辑，也容易写出跨层反向依赖或跨模块直调私有实现。等人工审查介入时，多个子系统已经形成循环依赖。
- **跨语言调用链彼此断开。**
  前端 `fetch` 请求、后端 HTTP 路由与底层 C/C++ 注册宏在单语言工具里各自孤立。动手前代理算不清波及哪些上下游模块，也不知道该跑哪几份回归测试。
- **多分支并行验收噪音大，同类踩坑反复重演。**
  多工作树重复全量扫库耗时高，历史滚动提交窗口滑动引起的旧债波动会误拦无关新功能。前一个代理刚排查过的运行期陷阱，新开会话的代理并不知情，会在同一处重复返工。

## 用什么手段解决

CodeKeel 不替代单语言编译器，依靠四项具体机制逐一处理上述问题。

- **待建合图预检与图论解耦。**
  静态只读提取源码事实，并支持挂载 `SCIP`、`clangd` 与 `Tach`。新模块编码前先标记 `planned: true` 做 `K1-K8` 合图预检。出现循环依赖或大文件职责混杂时，调用 `rustworkx` 求解最小反馈弧集（MFAS）定位剪断即可解环的破环边，并用 Stoer-Wagner 最小割给出跨区割边最少的拆分方案。
- **跨语言桥接缝合与改前影响面查询。**
  跨语言提取器自动连接 Python、TypeScript 与 C/C++ 间的路由与声明宏，汇总为五级边权守恒地图。改码前执行 `codekeel impact`，一次返回所属分层边界、上下游调用链与必跑回归测试命令。
- **原生 Git 基线四分类与公共内容寻址缓存。**
  公共 `.git/codekeel-cache/` 按文件内容 SHA-256 跨工作树共享单文件提取结果。`codekeel diff --base` 直接读取 Git 树对象对比基线，自动把差异归为本次新增（`new`）、滚动窗口漂移（`window_shift`）、历史继承（`inherited`）与本次消除（`resolved`），门禁只拦截本次新增退化。
- **按命中模块投喂历史教训。**
  仓库维护精简教训账本 `lessons.yaml`（含 `modules`、`symptom`、`rule` 与 `verify` 四项核心字段），随 `codekeel impact` 仅输出受影响模块绑定的防踩坑禁令与必验动作，避免全文通读长文档稀释代理注意力。

## 安装与启动

需要 Python 3.11 或更高版本，不依赖 Node.js。所有分析均为静态只读，不导入也不执行目标仓库代码。

```bash
git clone https://github.com/yangtaihong59/codekeel.git
cd codekeel
uv pip install -e ".[all]"   # 或 pip install -e ".[all]"，可选 extras：ts、cpp、all
```

在目标仓库根目录初始化配置、运行边界检查并打开本地交互导图：

```bash
codekeel init    # 按目录结构生成 codekeel.yaml 初稿
codekeel check   # 运行 K1-K8 分层门禁与待建预检
codekeel serve   # 启动只读本地网页（默认 127.0.0.1:8799）
```

## 核心工作流

### 1. 声明架构边界与待建预检

`codekeel.yaml` 只声明分层号 `layer`、依赖白名单 `may_use` 与读写权限。实际调用边与导出符号由工具从源码自动提取。新模块动工前标记 `planned: true`，`codekeel check` 会在编码前合图预检越层依赖与重复归属：

```yaml
schema: codekeel.v2
layers:
  0: {name: 基础, forbid: [web, process]}
  1: {name: 领域, forbid: [web, db, process]}
  2: {name: 用例, forbid: [web]}
subsystems:
  base.store:   {layer: 0, role: 存储, paths: [src/app/store]}
  domain.core:  {layer: 1, role: 领域, paths: [src/app/domain], may_use: [base.store]}
  app.exporter:
    layer: 2
    planned: true
    paths: [src/app/export]
    may_use: [domain.core]
```

模块成环、职责膨胀或出现同层过度抽象时，`codekeel advise` 结合防耦合下界（`A2-A5`：MFAS 破环边、Code Maat 热点、LCOM4 与 Stoer-Wagner 最小割）与反过度抽象上界（`A1`、`A6-A8`：单实现内部抽象、多层直线转交链、防震荡碎片文件）输出非阻断建议：

```bash
codekeel advise                                                       # A1-A8 上下界诊断与 MFAS 破环边
codekeel check --suggest-split src/codekeel/check/dependency_rules.py # 最小割拆分建议
```

### 2. 原生基线差异与滚动窗口归因

`codekeel diff` 直接读取 Git 树对象与指定基线（如 `dev` 或 `main`）对比，不修改工作区也不新建 Git worktree。工具把差异分为四类，只拦截当前改动直接引入的新增退化：

- `new`：当前变更直接引入的新增违规或新建议。
- `window_shift`：仅因滚动提交窗口推进出现的历史漂移，不阻断无关变更。
- `inherited` 与 `resolved`：基线已存在的历史债务，以及本次顺手消除的问题。

```bash
codekeel diff --base main --fail-on new --cache-stats
```

```text
CodeKeel 基线对比通过  base=main(787862e6) -> head=WORKTREE@55588ca4  [fail-on=new]
变更范围  触碰 30 个文件、10 个子系统（merge-base=787862e6）
门禁归因  new=0(error=0) | window_shift=0 | inherited=1 | resolved=0
建议归因  new=0 | window_shift=0 | inherited=4 | resolved=0
结论  无新增阻塞项（inherited 与 window_shift 已清晰归因，不阻断无关验收）
缓存统计  mode=git_common_dir | hits=90 (shared=90, local=0) | misses=0 | total=90
```

多工作树并行开发时，工具默认在公共 `.git/codekeel-cache/` 按文件内容 SHA-256 与分析器版本共享单文件事实与整库快照，免去每个工作树重复全扫。运行 `codekeel cache status` 可查看缓存命中与磁盘占用。

### 3. 改码前影响面、必跑测试与模块化教训投喂

修改文件前运行 `codekeel impact`，一次列出所属分层与禁用库、直接与传递上下游调用链、Python、TypeScript 与 C/C++ 跨语言桥接、必跑回归测试命令，以及 `lessons.yaml` 按命中模块精准附带的防踩坑禁令：

```bash
codekeel impact src/codekeel/extract/python.py
```

```text
修改前影响面查询  src/codekeel/extract/python.py   [深度 2 | 影响级别：大]
所属模块与边界 1
  extract   [领域，第 1 层]   仅允许显式声明依赖：base.config, base.store | 禁用库: fastapi, ...
上游调用方（直接 2，传递 3）
  [直接] src/codekeel/index/builder.py   [graph.build]   (call, import, read, use_type)
  [传递 d2] src/codekeel/check/diff.py   [query.check]   via src/codekeel/index/builder.py
推荐回归命令 1
  $ pytest tests/test_concurrent_queries.py tests/test_incremental_and_parse_error.py ...
关联模块踩坑教训 (lessons.yaml) 1
  [CK01-extract-stateless-single-file] 命中模块：extract
      禁令：extract 层只看单个源码文件并产出纯结构化事实，严禁读取其他文件、访问 SQLite 或启动子进程。
```

运行 `codekeel lessons check` 校验 `lessons.yaml` 的字段完整性与模块绑定，防止过时规则漂移。

### 4. 编码代理与 CI 接入

MCP 服务通过 stdio 暴露 `codekeel_orient`、`codekeel_zoom`、`codekeel_trace`、`codekeel_impact`、`codekeel_notes_todo`、`codekeel_check`、`codekeel_advise` 七个只读工具，并与 CLI 共享 32 KiB 输出预算：

```bash
codekeel --repo /path/to/repo mcp
cp skills/codekeel/SKILL.md ~/.agents/skills/codekeel/SKILL.md
```

CI 流水线用原生基线差异只拦新增违规，同时校验教训库：

```bash
codekeel diff --base origin/main --fail-on new --with-external-gates
codekeel lessons check
```

完整 MCP JSON 配置、GitHub Actions YAML 与 Marglot 插件部署步骤见 [docs/REFERENCE.md](docs/REFERENCE.md)。

## 工具分工与实测边界

CodeKeel 聚焦跨语言依赖缝合（Python、TypeScript、C/C++）、Rust 分析、业务分层门禁、图论破环拆分与改码前影响面，不替代编译器语言服务或单语言导入墙：

- **每种语言用哪个分析工具可以自己选**：Rust 由官方 `rust-analyzer` 分析（需先运行 `rustup component add rust-analyzer rust-src`）；Python 可改用 `Pyright`，C/C++ 可改用 `Clang`，在 `codekeel.yaml` 的 `tools:` 段改一行即可，也能接入自己的工具，见[分析工具](docs/REFERENCE.md#分析工具)。
- **符号级精确跳转与重命名**：优先使用编译器 LSP 或 `Serena`，也可通过 `--scip` 或 `--compile-commands` 将 `SCIP` 与 `clangd` 索引挂载进 CodeKeel，把跨文件边升级为 `确定`。
- **单语言包级导入白名单**：已有 `Tach`（Python）或 `dependency-cruiser`（JS/TS）配置时，运行 `codekeel check --with-external-gates` 汇总到同一份检查报告。
- **配对评测与动态盲区**：在 20 个真实历史提交任务的配对评测中（每组 40 次，详见 [docs/benchmarks/NEON_PAIRED_EVALUATION.md](docs/benchmarks/NEON_PAIRED_EVALUATION.md)），接入 CodeKeel 后首次修改前读入量中位数下降 28.7%（20 题中 19 题更少，配对检验 `p < 0.001`），验收通过率为 33/40（对照组 34/40），未达预设 30% 门槛。未挂载 `SCIP` 或 `clangd` 时，无类型接收者与动态拼接调用会如实列入 `无法判定` 盲区，不做静默猜测。

## 文档导航

- [docs/REFERENCE.md](docs/REFERENCE.md)：`codekeel.yaml` 与 `lessons.yaml` 完整配置、`K1-K8` 规则、`A1-A8` 上下界诊断、MCP、CI 与 Marglot 接入及本地开发验证。
- [docs/ADAPTERS.md](docs/ADAPTERS.md)：接入其他语言或其他分析工具的步骤与接口。
- [docs/DESIGN_V2.md](docs/DESIGN_V2.md)：五层地图数据模型、边权守恒折叠与备注标签规范。
- [docs/benchmarks/NEON_PAIRED_EVALUATION.md](docs/benchmarks/NEON_PAIRED_EVALUATION.md)：20 题真实提交配对评测方法、原始结果与局限说明。
- [skills/codekeel/SKILL.md](skills/codekeel/SKILL.md)：面向编码代理的默认工作流技能文件。
- [docs/brand/README.md](docs/brand/README.md)：品牌标志与深浅主题配色规范。

## 许可协议

CodeKeel 源码采用 [Apache License 2.0](LICENSE) 开源许可，版权声明见 [NOTICE](NOTICE)。
内置离线排版引擎与第三方依赖许可详情见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
