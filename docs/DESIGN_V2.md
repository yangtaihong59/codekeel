# CodeKeel（龙骨）设计规范 v2：先做代码地图，再做架构检查

日期：2026-12-22。本文自包含，取代 v1。文中示例系统和示例输出均为示意；标明“实测”的数字见附录 A。

## 1. 要解决什么

AI 代理接手任务时，要先回答四个问题：改哪里、谁在用它、它用了谁、改了会影响什么。现在只能靠大量翻源码回答，既耗上下文，也容易漏。

CodeKeel 从代码中提取一张**从系统到单个函数、逐级展开的连接图**，让代理先看图，再只打开需要改的那几个文件。

### 1.1 相对 v1 的改变

| 项目 | v1 | v2 |
| --- | --- | --- |
| 主体 | 28 条检查规则 | 代码地图；第一版只留 8 条规则 |
| 最细粒度 | 单个文件 | 单个函数 |
| 连接 | 只有模块间的导入 | 每层都有连接，上层由下层汇总 |
| 函数含义 | 未定义 | 备注规范：一句话含义 + 4 个可选标签 |
| 主入口 | 逐层 `zoom` | `orient`，一次调用给出定位和影响面 |
| 骨架 YAML | 混有意图、指纹和自由文本 | 只写人的意图 |
| TypeScript | 标准库手写扫描器 | tree-sitter，仍不需要 Node.js |
| 是否有用 | 看压缩倍数 | 看代理完成真实任务的效果 |

### 1.2 四条设计原则

1. **事实靠提取，意图靠书写。** 调用关系、参数和类型由工具提取，人不重复写。
2. **不知道就明说。** 解析不了的调用必须列出数量，不能让“没查到”看起来像“没有”。
3. **没有备注也能用。** 备注提高质量，但不是使用前提。
4. **先证明有用，再加功能。** 第 9 节的对比试验不通过，就不继续加规则。

### 1.3 架构决定：语言解析交给官方工具，原有解析保留为 `builtin`

宏展开、类型推断、跨包解析这些事，每种语言的官方工具已经做对了，龙骨重写一遍既做不全也维护不起，因此**不再自行解析新语言**。语言层的“定义在哪里、谁用到了谁”交由各语言自己的官方工具（Rust 默认 `rust-analyzer`，Python 可选 `pyright`/`scip-python`，C/C++ 可选 `clang`/`libclang`，其他语言通过通用 `use: scip` 或 `codekeel.adapters` 第三方包接入），经由固定中间格式 `Program` 与 `Adapter` 协议接入；龙骨专注分层边界、影响面、五级地图与架构建议。原有基于 Python `ast` 与 `tree-sitter` 的解析作为名为 `builtin` 的工具保留，仍是 Python、TypeScript 与 C/C++ 的默认选项且结果不变；用户可在 `codekeel.yaml` 的 `tools:` 段按语言一行切换。

### 1.4 第一版不做

抽象度与主序列距离、修改热点、共变分析、盲审、多仓库界面、自动重构。工具不执行、不导入被分析的代码。

## 2. 五层地图

| 层 | 看到的节点 | 看到的连接 | 单次输出上限 |
| --- | --- | --- | --- |
| L0 | 系统、大区、主流程 | 大区之间的依赖 | 2.5 KiB |
| L1 | 一个大区里的子系统 | 子系统之间的依赖 | 4 KiB |
| L2 | 一个子系统里的文件和公开接口 | 外部用了哪些接口、内部文件怎么连 | 8 KiB |
| L3 | 一个文件里的全部函数和类 | 文件内调用、进出文件的调用 | 8 KiB |
| L4 | 一个函数或类 | 调用方、被调方、读写对象、实现的端口 | 4 KiB |

大区和子系统由 `codekeel.yaml` 定义；没有该文件时，按目录自动划分，并标明“自动划分”。

### 2.1 上层连接怎样得到

所有连接只在最底层存一份。上层的一条连接，是下层连接的汇总：

> 对同一层的两个节点 a、b（a ≠ b），连接 a→b 包含所有“起点在 a 内、终点在 b 内”的底层连接。

汇总时显示：

- **宽度**：不同的“起点函数、终点符号”对数。同一函数反复调用同一目标只算一次。
- **类型**：调用、读写等各有多少。
- **可信度**：各级可信度的数量，不合并成一个分数。

由此得到一条可测试的性质：任意一层的“跨节点连接 + 节点内连接”，去重前必须等于底层连接总数。汇总不允许丢边。

### 2.2 逐级展开的例子

```text
L0  ingest ──12──> persistence
L1  ingest.pipeline ──9──> persistence.storage
L2  ingest/run.py ──2──> persistence/storage/commit.py
L4  run_ingest:41 ──调用，确定──> commit_batch
```

每行都能用命令继续展开，最后落到可以直接打开的 `文件:行号`。

## 3. 数据模型

### 3.1 节点

函数 ID 为 `仓库相对路径::限定名`，例如 `src/app/storage/commit.py::Writer.commit`。它不含行号，因此插入代码不会改变 ID。移动或改名视为旧节点删除、新节点出现；第一版不猜测改名。

### 3.2 存储

索引存于 `.codekeel/cache/index.db`（SQLite），不提交到 Git，可随时重建。

```sql
CREATE TABLE nodes (
  id TEXT PRIMARY KEY, parent TEXT, level INTEGER, kind TEXT, lang TEXT,
  path TEXT, line_start INTEGER, line_end INTEGER,
  name TEXT, signature TEXT, is_public INTEGER, is_planned INTEGER,
  summary TEXT, summary_source TEXT          -- docstring | yaml | none
);
CREATE TABLE edges (
  src TEXT, dst TEXT, kind TEXT, confidence TEXT,
  path TEXT, line INTEGER, via TEXT          -- via：经过的重导出或端口
);
CREATE TABLE unresolved (
  src TEXT, called_name TEXT, path TEXT, line INTEGER,
  reason TEXT, candidates TEXT               -- 候选目标的 JSON 数组
);
CREATE TABLE notes (node_id TEXT, tag TEXT, text TEXT, line INTEGER);
CREATE TABLE files (path TEXT PRIMARY KEY, sha TEXT, parse_error TEXT);
```

### 3.3 连接类型

| 类型 | 含义 | 例子 |
| --- | --- | --- |
| `import` | 运行时导入 | `from a import f` |
| `import_type` | 只用于类型检查 | `import type`、`if TYPE_CHECKING` |
| `reexport` | 重导出 | `index.ts`、`__init__.py` |
| `call` | 调用函数或构造对象 | `f(x)` |
| `inherit` / `implement` | 继承类 / 实现端口 | `class A(Port)` |
| `use_type` | 签名中使用某类型，或外部工具记录的值引用（如函数当回调传入、常量引用） | `def f(b: Batch)`、`map(parse, xs)` |
| `read` / `write` | 读写已登记的存储对象 | 读写主库 |
| `register` | 通过注册表或回调连接 | `registry.add(f)` |
| `provide` / `consume` | 提供 / 使用跨语言接口 | 后端路由 / 前端请求 |

### 3.4 可信度

| 标记 | 判定条件 |
| --- | --- |
| `确定` | 本地定义、明确导入、`self` 上的本类方法，或官方分析工具（`rust-analyzer` / `pyright` / `clang` / `scip`）直接给出的符号引用 |
| `推断` | 由参数注解、构造赋值、字段类型或返回注解推得 |
| `声明` | 来自备注中的 `Dispatches`，代码无法直接证明 |

其他仓内可疑调用进入 `unresolved`，不生成连接：

- **候选**：仓内有同名方法，但不知道是哪一个。
- **常见名**：方法名同时是内置容器或字符串的方法，如 `get`、`append`。
- **动态**：调用变量、下标结果或 `getattr`。

名字按 Python 的作用域规则查找，**遇到可能被改绑的名字就降为“无法判定”，不标 `确定`**：

- 参数或局部赋值遮住了同名的函数、导入模块；内层函数定义后又被重新赋值或导入。
- 文件里先 `def f`、后面又 `from m import f`：两者都列为候选。
- `self` 只在把它作为首个参数的方法内代表本类实例；静态方法和自带 `self` 参数的嵌套函数除外。
- `self.m()` 在本类和仓内父类都找不到，且没有外部父类时，必须列出（多见于 mixin 调用宿主类的方法）。

若整个仓库都没有该方法名，则归为外部调用。例外是“把函数存进对象字段再调用”，提取器要先收集这类字段，命中的归为动态。

### 3.5 更新

1. 按文件内容哈希，只重新提取变化的文件。
2. 每次都重新执行全仓连接解析，因为改一个文件会影响其他文件的解析结果。
3. 查询前自动检查索引是否过期。更新失败时，输出首行写明过期的文件数。
4. 语法错误的文件记入 `files.parse_error`，并在相关输出中提示，不能静默跳过。

## 4. 函数备注规范

### 4.1 格式

Python 采用 Google 风格 docstring，TypeScript 采用 TSDoc。在标准内容之外，只增加四个可选标签：

| 标签 | 回答的问题 | 何时写 |
| --- | --- | --- |
| `Why` | 为什么必须这样做 | 做法不直观，容易被“顺手简化”时 |
| `Invariant` | 哪个条件不能破坏 | 有代码中看不出的约束时 |
| `Effects` | 改变了什么外部状态 | 写库、写文件、启动进程、发网络请求时 |
| `Dispatches` | 实际会转到哪里 | 经端口、回调或注册表调用时 |

```python
def commit_batch(batch: Batch, sink: AuditSinkPort) -> Receipt:
    """把一批结果原子写入主库，并追加审计记录。

    Args:
        batch: 已通过校验的结果；时间单位为秒。

    Raises:
        DuplicateBatch: 同一 batch_id 的内容不一致。

    Why: 先落盘再确认，崩溃后才能整批重试。
    Invariant: 同一 batch_id 重复提交，结果不变。
    Effects: write primary-state-db
    Dispatches: AuditSinkPort.append -> persistence.audit_ledger
    """
```

```ts
/**
 * 提交一批结果，并返回服务端回执。
 *
 * @param batch - 已通过校验的结果
 * @why 由服务端去重，前端才能安全重试。
 * @effects http POST /api/batches
 */
export async function commitBatch(batch: Batch): Promise<Receipt> { ... }
```

TypeScript 仓库在 `tsdoc.json` 中登记 `@why`、`@invariant`、`@effects`、`@dispatches` 四个块标签。

### 4.2 语法

- 首行写一句话，说明“对调用方意味着什么”，不复述函数名。
- 标签独占一行，后续缩进行属于同一标签；同一标签可重复。
- `Effects` 写作 `<动作> <目标>`，动作限 `read`、`write`、`file`、`process`、`http`。
- `read` / `write` 的目标必须是 `codekeel.yaml` 中登记的对象。
- `Dispatches` 写作 `<端口、注册表或参数> -> <子系统或函数 ID>`，多个目标用逗号分隔。
- 项目已有的其他标签原样保留，不报错。

参数单位、坐标系和数组形状写在 `Args` / `Returns` 中，不另设标签。

### 4.3 哪些函数需要写

| 函数 | 首行 | 标签 |
| --- | --- | --- |
| 被其他子系统使用的公开函数 | 必须 | 有对应情况就写 |
| 只在子系统内使用的公开函数 | 建议 | 可选 |
| 私有函数 | 不要求 | 可选 |

实测三个代码库中，只有 **11%–25%** 的顶层公开函数和类被其他子系统直接调用，各库 64–328 个。因此可以逐步补齐，不需要给每个函数写备注。

`codekeel notes --todo` 按跨子系统使用次数排序，列出最值得补的函数。工具只列清单，不自动生成备注：由 AI 看着实现补出的说明，可能只是把现有错误合理化。

### 4.4 怎样防止备注过期

| 核对内容 | 处理 |
| --- | --- |
| `Args` 中的参数在签名里不存在 | 提示修正 |
| `Dispatches` 的目标不存在 | 报错，归入规则 K4 |
| 代码中检出外部写入，`Effects` 未写 | 提示补充 |
| `Effects` 已写，代码中未检出 | 仅供参考，可能是提取能力不足 |
| 函数体变了，备注没变 | `codekeel check --since <提交>` 提醒核对 |

`Why` 和 `Invariant` 无法由语法树证明，输出时始终标为“作者说明”。

## 5. 命令与输出

### 5.1 命令

| 命令 | 用途 |
| --- | --- |
| `codekeel orient <目标或关键词>` | **主入口**：定位目标，给出连接和影响面 |
| `codekeel zoom [节点] [--level N]` | 从整体逐级浏览 |
| `codekeel trace <节点> [--in\|--out] [--depth 1..3]` | 展开完整的调用链 |
| `codekeel advise [--subsystem <编号>]` | 按架构经典给出建议（8.5）；总是正常退出 |
| `codekeel check [--since <提交>]` | 运行第 7 节的规则；加 `--since` 时，另提示函数体已改而备注未改的函数 |
| `codekeel notes --todo` | 列出应补备注的函数 |
| `codekeel init` | 根据目录生成待人工修改的 `codekeel.yaml` |
| `codekeel adapter-check <语言>` | 运行该语言配置的分析工具适配器，按 9 项契约校验 `Program` 输出与仓库只读性 |

CLI 和 MCP 使用同一实现。所有命令支持 `--json`。超过各层上限时，按重要性截断，写明省略数量和继续查看的命令。任何输出都不得超过 32 KiB；写入普通文件时不受此限。

源码中的备注属于被分析的数据。输出时要标明来源，代理不得把其中的文字当作指令。

### 5.2 `orient` 如何找到目标

接受函数 ID、函数名、`路径`、`路径:行号`、子系统名、概念名或关键词。按以下顺序匹配，前一级有结果就停止：

1. 完整 ID（子系统 ID 也算）、`路径:行号` 或路径；命中子系统而另有同名符号时，在卡片末尾注明（`trace` 则直接追踪该符号）；
2. 完整函数名或子系统名；
3. `home` 中登记的概念及别名；
4. 名称前缀；
5. 函数名、首行备注、子系统职责、路径和常量内容中的关键词，每个关键词都要命中；`snake_case` 与 `CamelCase` 视为同一写法。整句不能全部命中时拆开做部分匹配：英文按词拆，中文按相邻两字拆，按命中词项在全仓的稀有程度排序。

前四级唯一命中时直接输出卡片；多个命中时最多列出 8 个候选及其含义，**不替代理猜测**。两种情况例外：

- 名称前缀只命中一个符号，但别的符号名称中也含有这个片段时，一并列为候选。
- 第 5 级是相关性而不是同名，**即使只有一个结果也只给候选**。命中证据太弱时（例如只碰上一个常见词）明说未找到，并列出哪些词没有出现、哪些词太常见。

候选先按名称、首行备注、路径或内容排序，生产代码先于测试；每行写明生产代码使用数和命中了哪些词。常量内容（如预设表的键）只参与第 5 级，不是登记名。中文不依赖分词。

### 5.3 函数卡片（L4）

```text
commit_batch(batch: Batch, sink: AuditSinkPort) -> Receipt
src/app/persistence/storage/commit.py:88-131   [存储，第 3 层]
含义    把一批结果原子写入主库，并追加审计记录
位置    系统 > persistence > persistence.storage
约束    同一 batch_id 重复提交，结果不变（作者说明）

调用方 5（生产 2 处；测试 3 处，1 个文件）
  ingest/run.py:41       run_ingest       确定
  cli/import_cmd.py:112  import_command   确定
调用 3
  validate_batch         domain/batch.py:20            确定
  Writer.write           storage/writer.py:55          推断
  AuditSinkPort.append   -> persistence.audit_ledger   声明
副作用  write primary-state-db

影响面
  只改内部  1 个文件；相关测试 1 个文件
  改签名    5 个调用点，3 个文件（生产 2，测试 1），2 个子系统；另有 1 处同名调用无法判定
  无法判定的同名调用 1 处（生产 1，测试 0）
    ingest/retry.py:27  retry_failed  sink.commit_batch
下一步  打开 commit.py:88-131 | codekeel trace commit_batch --in
```

生产调用方最多列 8 个，跨子系统的优先；测试调用方只写处数和文件数，用 `trace --in` 查看。无法判定的同名调用最多列 6 处位置，生产代码在前，并给出查全的命令。实测调用方数量中位数为 1，95 分位数为 4–6，最多 49，所以大多数函数无需截断。

没有备注时，“含义”显示 `无备注`，不临时编造。

### 5.4 子系统卡片（L2）

```text
persistence.storage   [存储，第 3 层]   6 个文件
职责    主状态库的唯一写入口
负责    primary-state-db, batch_commit

对外接口（按使用次数排序）
  commit_batch(batch, sink) -> Receipt   2 处使用   把一批结果原子写入主库……
  open_writer(path) -> Writer            1 处使用   无备注
连接
  被使用  ingest.pipeline 9 | cli.commands 1
  使用    domain.batch 6 | core.contracts 4
内部    commit.py -> writer.py -> schema.py
盲区    3 处调用无法判定；1 个文件解析失败：legacy.py
```

### 5.5 影响面

设目标为 `t`：

- **只改内部**：`t` 所在文件，加上直接引用 `t` 的测试文件。
- **改签名**：以下集合去重后，统计调用点、文件和子系统数：
  1. 直接调用、导入或继承 `t` 的位置；
  2. 若 `t` 是端口方法，加上所有实现和端口的调用方；
  3. 若 `t` 是类型，加上签名中使用它的函数；
  4. 若 `t` 是 HTTP 接口，加上全部前端使用位置。
- **无法判定**：`unresolved` 中候选目标包含 `t`，或被调用名与 `t` 相同的位置；同一行的相同写法只算一处。

| 等级 | 初始判据 | 建议 |
| --- | --- | --- |
| 小 | ≤3 个文件，1 个子系统，无法判定为 0 | 一次改完 |
| 中 | 不属于小或大 | 改前核对全部调用点 |
| 大 | >10 个文件或 ≥3 个子系统 | 先加兼容接口，再分批迁移 |

阈值需用第 9 节的任务校准。默认只算一跳：调用方改完后若自身签名不变，影响就不再外传。

“只改内部”假设行为约定不变；若改动会破坏 `Invariant`，按“改签名”处理。

## 6. `codekeel.yaml`：只写人的意图

调用数量、导出列表和哈希都不写进来。

```yaml
schema: codekeel.v2
thesis: 核心规则不依赖外部环境；主状态库只有一个写入口。

library_groups:
  web: [fastapi, starlette, flask]
  db: [sqlite3, sqlalchemy]
  process: [subprocess, docker]
  network: [httpx, requests]

layers:
  0: {name: contracts,   forbid: [web, db, process, network]}
  1: {name: domain,      forbid: [web, db, process, network]}
  2: {name: application, forbid: [web, db, process, network]}
  3: {name: adapters,    forbid: [web]}
  4: {name: interfaces,  forbid: []}

objects:
  primary-state-db:
    kind: store
    owner: persistence.storage
    aliases: [state.sqlite3]

subsystems:
  core.ports:
    layer: 0
    role: 端口
    paths: [src/app/core/ports]
    claim: 定义核心逻辑需要的外部能力。
    home: [audit_sink]
  persistence.storage:
    layer: 3
    role: 存储
    paths: [src/app/persistence/storage]
    claim: 主状态库的唯一写入口。
    home: [batch_commit]
    may_use: [core.contracts, core.ports, domain.batch]   # 可选

flows:
  F1:
    title: 导入并保存一批结果
    steps:
      - src/app/cli/import_cmd.py::import_command
      - src/app/ingest/run.py::run_ingest
      - src/app/persistence/storage/commit.py::commit_batch
```

- **`library_groups`**：每层引用同一份分组，避免 v1 中第 2 层漏掉 `subprocess`、`httpx` 等库。
- **`flows`**：把 L0 的主流程绑定到真实函数。工具检查相邻步骤之间是否存在调用路径，找不到就标“未证实”。
- **`may_use`**：替代自由文本 `takes` / `gives`。实际依赖由工具提取；只有写了该字段的子系统才核对差异，老项目可逐个启用。
- **`tools`**：可选，按语言一行指定分析工具（默认 `rust: rust-analyzer`，`python / cpp / typescript: builtin`），详见 [docs/ADAPTERS.md](ADAPTERS.md)。

### 6.1 角色

| 角色 | 含义 |
| --- | --- |
| `契约` | 只含数据结构、枚举和错误类型；只有字段的 TypeScript `interface` 也归此类 |
| `端口` | 只含抽象接口（`Protocol`、`ABC`、声明方法的 TypeScript `interface`） |
| `领域` | 纯业务规则和计算 |
| `用例` | 组织业务步骤，经端口使用外部能力 |
| `适配` | 对接外部引擎、SDK 或进程，包括代码生成器 |
| `存储` | 写入状态 |
| `查询` | 只读查询、统计和评估 |
| `接口` | HTTP、CLI、MCP 和前端入口 |
| `组合根` | 创建具体实现并完成装配 |
| `工具` | 离线脚本和测试辅助 |

v1 的 `评估` 并入 `查询`，`编译` 并入 `适配`，因为它们没有独立的检查规则。`契约` 不再包含 `Protocol`，与 `端口` 不再重叠。

### 6.2 人写的说明与自动生成的文件

| 文件 | 谁维护 | 是否提交 |
| --- | --- | --- |
| `KEEL_STORY.md`：主旨、边界、不变量 | 人；AI 只读 | 是，可选 |
| `codekeel.yaml` | 人审定，AI 可提修改建议 | 是 |
| `.codekeel/baseline.json`：存量问题 | 工具 | 是 |
| `.codekeel/lock.json`：公开接口指纹 | 工具，规则阶段再启用 | 是 |
| `.codekeel/cache/` | 工具 | 否 |

`lock.json` 按 ID 排序、每个符号一行。合并冲突时重新生成，不手工合并。

## 7. 第一版的 8 条规则

| 编号 | 代码 | 判定 |
| --- | --- | --- |
| K1 | `schema_invalid` | YAML 缺少必填字段、角色或层号未定义 |
| K2 | `unknown_path` | 非待建子系统的路径不存在，或同一文件归属两个子系统 |
| K3 | `duplicate_home` | 同一概念或别名有两个归属 |
| K4 | `dangling_ref` | `flows`、`may_use`、`owner` 或 `Dispatches` 指向不存在的目标 |
| K5 | `layer_violation` | 内层运行时依赖外层，或使用了本层禁用的库 |
| K6 | `write_in_read` | `查询` 子系统沿 `确定` 连接能到达 `存储` 的写操作 |
| K7 | `file_cycle` | 模块顶层的运行时导入形成循环 |
| K8 | `private_import` | 跨子系统导入以下划线开头的名称；导入方是测试文件或 `工具` 子系统时只作提示 |

- 层号小的是内层。`组合根` 可以依赖各层，不受 K5 的层方向限制。
- K5 遇到仅类型导入时降为警告；K7 不计仅类型导入和函数内导入。
- K7 按 Python 的实际导入顺序计边：导入 `a.b.c` 会先执行 `a/__init__.py` 和 `a/b/__init__.py`，导入方自己所在的各级包除外。报告给出一条完整的循环路径，并注明经过哪个 `__init__.py`。循环是否当场报错取决于先导入谁，规则只报告循环存在。
- K8 按导入语句里写的名称判断，并指到语句所写的模块：包用公开名称转出的私有定义不算越界；同一语句里的公开名称不受牵连。
- K8 的降级只看导入方：测试和工具脚本常需直接验证内部实现；生产代码导入工具子系统的私有符号仍是错误。
- 规则只依据 `确定` 连接报错。`推断` 和 `声明` 连接最多产生警告。
- 没有 `codekeel.yaml`，或层号、角色写成 `null`（未指定）时，部分规则无从判断。检查必须列出这些规则和原因，结论只写“已生效的规则未发现新增错误”；退出码不因此改变：
  - 没有 `codekeel.yaml`：K1、K2、K3、K5、K6 未生效；K4 只核对注释中的 `Dispatches` 与 `Effects`；K7、K8 照常运行。
  - 层号未指定：K5 不检查这些子系统。角色未指定：K6 无法认出查询子系统和写操作。
  - 不属于任何子系统的文件不受 K5、K6、K8 检查。
  - 配置已写全、只是没有查询子系统时，K6 没有可查的对象，不算未生效。
  - 由外部工具分析的语言：编译器本身允许包内互相引用并保证私有性的语言（如 Rust），K7 与 K8 不重复检查并标为未生效/部分生效；外部工具分析的 `存储` 代码，K6 只核对注释中声明的 `Effects: write`（标为部分生效）。
- 首次接入时，用 `--write-baseline` 把 K5–K8 的存量问题写入基线。之后新增即失败。
- 不带 `--write-baseline` 的检查不改动基线，只提示有几条已修复。边改边查时问题可能只是临时消失，自动移除会让它恢复后变成新增错误。
- `--write-baseline` 按当前结果重写基线：移除已修复的条目，也会记入现有的新增错误。没有运行的规则，其条目原样保留。
- 基线按“规则、起点、终点”识别问题，不使用行号。
- 退出码：`0` 通过，`1` 有新增错误，`2` 工具或配置失败，`3` 输出超限。

## 8. 专题设计

### 8.1 待建模块预检

待建节点也写出计划中的连接，与现有代码合成一张图后检查：

```yaml
subsystems:
  persistence.audit_ledger:
    planned: true
    layer: 3
    role: 存储
    paths: [src/app/persistence/audit_ledger.py]
    claim: 在命令完成后追加不可变的审计记录。
    home: [write_audit_ledger]
    implements: [core.ports::AuditSinkPort]
    wired_by: interfaces.bootstrap
  application.commands:
    planned_uses: [core.ports::AuditSinkPort]
```

端口尚未编写时，在 `core.ports` 下登记 `planned_symbols: [AuditSinkPort]`。

| 检查 | 能提前发现的问题 |
| --- | --- |
| 对计划连接运行 K5 | 第 2 层直接调用第 3 层，缺少内层端口 |
| 每个被使用的待建端口至少有一个实现 | 只有接口，没有实现 |
| 每个实现都有 `wired_by`，且指向 `组合根` | 实现写好了，但没有装配 |
| `home` 与现有概念或别名重名 | 重复实现已有职责 |
| 待建路径或符号已出现 | 应移除待建标记，转为正常检查 |

名称不同但含义相近时，工具只列出相似候选，由人判断。

### 8.2 TypeScript 与跨语言连接

使用 `tree-sitter` 和 `tree-sitter-typescript` 的 Python 预编译包，作为可选安装项 `codekeel[ts]`。实测 23 个 `.ts` / `.tsx` 文件均能解析，无语法错误节点；样本较小，更大的代码库仍需验证。

解析顺序：

1. 读取 `tsconfig.json` 的 `extends`、`baseUrl` 和 `paths`；
2. 解析相对路径、扩展名和 `index.ts`；
3. 沿重导出追到真正定义处，并在 `via` 中保留中间文件；
4. 展开 `export *`，若同名导出不唯一，记为无法判定。

tree-sitter 只给出语法，不提供类型推断，因此 TypeScript 的方法调用会比 Python 有更多盲区，输出中要如实显示。

HTTP 接口作为独立节点，例如 `http:POST /api/batches/{}`：

- **提供方**：识别 FastAPI 路由装饰器，并合并 `APIRouter` 和 `include_router` 的前缀。
- **使用方**：识别 `fetch` 和 YAML 中登记的请求封装函数。
- **匹配**：比较请求方法与规范化路径；`/${id}` 和 `/{id}` 都转为 `/{}`。
- **动态地址**：无法还原时记入 `unresolved`。
- **没有提供方的请求**：第一版只提示，因为它可能指向外部服务；若同时匹配多条仓内路由，则列出这些路由。

仓库中已有 OpenAPI 文件时，优先用它确定提供方。

### 8.3 模块深度与抽象度

不使用 `A = 抽象类数 / 类总数`。它在以数据类和函数为主的代码中没有稳定含义。需要时只报告三个可以直接核对的事实：

- **接口负担**：公开符号数、公开函数的必填参数总数。
- **透传率**：公开函数中，函数体只有一次仓内调用、且参数全部原样转交的占比。类型转换、错误处理、权限检查和日志都不算透传。
- **使用面**：有多少外部子系统使用、分别使用了哪些符号。

三项只显示，不设错误阈值，也不合成“深度分”。

### 8.4 防止机械拆碎

行数和复杂度只能提示“值得看”，不能单独作为拆分理由。拆分前必须同时满足：

1. 能分别说出每一部分隐藏的设计决定，以及它们各自因什么而改变；
2. 每一部分都有稳定、较窄的接口，不需要共享大量中间状态；
3. 预计拆分后，跨文件参数和透传函数不会增加；
4. 修改一个典型需求时，需要打开的文件不会变多。

| 情况 | 处理 |
| --- | --- |
| 单一状态机、单遍解析器、声明式注册表、静态数据表 | 默认不拆 |
| 同一文件承担多个独立变化的职责 | 按职责拆 |
| 同一流程很长，但各步骤共享大量状态 | 先在文件内整理，不拆文件 |
| 只因超过行数阈值 | 不拆 |

拆分后用 `codekeel` 比较前后的接口负担、透传率和跨文件连接。若三项都变差，应撤回拆分。

### 8.5 怎样使用架构经典

经典著作的原则分成两类。**能由连接图确定对错的做约束**，违反即失败；**需要判断的做建议**，从不让检查失败。

已有约束的出处：

| 规则 | 原则 | 出处 |
| --- | --- | --- |
| K5 内层不依赖外层 | 依赖规则 | Martin《Clean Architecture》 |
| K7 文件不成环 | 无环依赖原则；按层级组织物理依赖 | Martin《Clean Architecture》；Lakos《Large-Scale C++ Software Design》 |
| K8 不导入私有名称 | 信息隐藏 | Parnas（1972）关于模块划分准则的论文 |
| K6 查询不产生写入 | 命令与查询分离 | Meyer《Object-Oriented Software Construction》 |
| K3 一个概念只有一个归属 | 统一语言 | Evans《Domain-Driven Design》 |

第一批建议只做四条，由 `codekeel advise` 给出：

| 建议 | 触发条件 | 原则与出处 |
| --- | --- | --- |
| A1 模块太浅 | 一个文件里至少 3 个公开函数只把参数原样转交，且占 30% 以上 | 深模块；Ousterhout《A Philosophy of Software Design》 |
| A2 子系统互相依赖 | 子系统之间有环；给出一条最短的环和最窄的方向 | 无环依赖原则；Martin |
| A3 总是一起改却分在两处 | 不同子系统的两个文件一起改过至少 5 次，且占各自改动次数的一半以上 | 共同封闭原则，Martin；霰弹式修改，Fowler《Refactoring》 |
| A4 很多人依赖的部分经常变 | 至少 10 个生产文件依赖，且至少改过 10 次 | 稳定依赖原则；Martin |

每条建议固定写四项：看到的事实与位置、原则与出处、什么情况下可以不听、可选做法。不给分数。触发条件是经验值，不是书里的标准，所以直接写在输出里。

- **不看测试代码**。A1 不看角色为契约、端口、适配、接口、组合根的子系统，它们本来就该薄；也不检查 C/C++ 文件。
- **A3、A4 看最近 500 次非合并提交**，改名后的文件算同一个。一次改动超过 20 个文件的提交不计，它们多是格式化或批量改名。读不到 Git 历史时写明没有运行。
- **决定不改的要写下理由**。写进 `codekeel.yaml` 后不再提醒，只在末尾列出；情况变了会重新提醒，不再出现时提示删去：

```yaml
accepted_advice:
  - rule: A3
    about: [extract, graph.resolve]   # 与输出中列出的对象一致
    why: 两处是同一份事实格式的两端
```

在三个真实仓库上试跑（2026-12-23，触发条件即由此定下）：

| 仓库 | A1 | A2 | A3 | A4 |
| --- | --- | --- | --- | --- |
| CodeKeel | 0 | 0 | 1 | 1 |
| 地形规划，828 个文件 | 0 | 5 | 1 | 3 |
| Marglot，254 个文件 | 0 | 1 | 0 | 4 |

A1 在三个仓库里都没有触发：原样转交的公开函数确实很少（Marglot 1323 个中有 4 个），所以它的触发条件还没有经过真实案例检验。

各书并不总是一致。例如《Clean Code》提倡很小的函数，而 Ousterhout 反对为缩短函数制造浅接口。遇到冲突时由项目在 `codekeel.yaml` 中选定立场，工具不替人选，也不同时给出两条相反的建议。

### 8.6 代理使用方式

只提供一个短技能文件，核心流程为：

1. 用任务中的函数名、路径或关键词运行 `orient`；
2. 打开卡片指出的代码段；
3. 影响面为“中”或“大”时，再运行 `trace`；
4. 新增概念前，用 `orient <概念>` 查是否已有归属；
5. 修改后运行 `check`，并核对相关备注。

地图用于定位，**不能代替阅读将要修改的代码**。结果含“无法判定”时，再用文本搜索补查同名调用。

## 9. 怎样证明有用

压缩倍数只能说明输出短，不能说明信息够用。M3 必须做以下对比，再决定是否继续。

### 9.1 试验

- **任务**：从 2–3 个仓库的历史提交中选 24 个，覆盖修缺陷、加功能和改接口。先用 8 个试跑。
- **起点**：检出该提交的父版本；索引、备注和 YAML 也只能来自父版本。
- **题目**：根据提交内容重写成需求描述，不出现答案中的文件名和新函数名。
- **三组条件**：
  1. 只用文本搜索和读文件；
  2. 提供同等 token 的静态目录与签名清单；
  3. 使用 CodeKeel。
- **控制**：模型、提示词、预算一致；每题每组重复 3 次；按题配对比较。

### 9.2 指标

| 指标 | 定义 |
| --- | --- |
| 文件命中率 | 首次修改前打开的文件，覆盖真实改动文件的比例 |
| 定位开销 | 首次修改前读入的 token 和工具调用次数 |
| 任务成功率 | 指定测试通过，且人工确认满足需求 |
| 漏改率 | 应同步修改的调用点中，没有修改的比例 |

**继续开发的条件**：与第 1 组相比，定位 token 的中位数至少下降 30%，且文件命中率和任务成功率均不下降；同时，文件命中率或定位 token 至少一项优于第 2 组。30% 是预设目标，不是已有结果。24 题只能发现较大的差异，报告时须给出每题结果和不确定性。

未达到时先分析失败任务并改地图，不进入规则阶段。

## 10. 工程结构与实施顺序

```text
codekeel/
├── pyproject.toml            # Python >= 3.11；PyYAML、rustworkx；可选 [ts] [cpp] [clang]
├── src/codekeel/
│   ├── program/              # Program 事实、Adapter 协议、通用 SCIP、官方工具适配器、校验与连图
│   ├── index/                # 存储、增量更新、逐层汇总
│   ├── extract/              # builtin 单文件提取：python.py、typescript.py、cpp.py、notes.py、http.py
│   ├── resolve/              # builtin 导入、调用、重导出解析
│   ├── view/                 # 五层输出、orient、trace、影响面
│   ├── check/                # 8 条规则与基线、A1-A8 架构建议
│   ├── cli.py
│   ├── mcp_server.py
│   └── marglot_plugin/       # 最后实现
├── skills/codekeel/
└── tests/fixtures/           # 小型 Python / TypeScript 示例仓
```

| 阶段 | 内容 | 完成条件 |
| --- | --- | --- |
| M1 | Python 提取、索引、逐层汇总 | 人工标注 200 个调用：`确定` 连接准确率 ≥99%，`推断` ≥90%；汇总不丢边 |
| M2 | `zoom`、`orient`、`trace`，MCP | 各层不超限；歧义目标不误选；过期和盲区有提示 |
| M3 | 对比试验 | 达到第 9 节条件 |
| M4 | 备注规范、`notes --todo`、TypeScript、HTTP 连接 | 标签解析测试通过；另行标注并报告 TypeScript 准确率 |
| M5 | 8 条规则、基线、待建预检 | 每条规则都有正例、反例和边界测试 |
| M6 | Marglot 插件与导图 | 通过插件预检及真实页面测试 |

M1 从备注较少但类型注解较全的中型 Python 库开始，再用动态调用较多的库检查盲区提示。

## 11. Marglot 插件（M6）

### 11.1 按现有源码修正的接口

以下内容已对照 Marglot 提交 `b3fa3064`。v1 的插件示例不能直接运行。

| v1 写法 | 实际接口 |
| --- | --- |
| `Plugin(sdk_version=1, ...)` | 没有该字段；`summary` 是必填字段 |
| `ctx.check_readonly()` | 不存在；HTTP 写操作继承宿主守卫 |
| `ctx.add_routes(router)` | 接受登记函数 `register(app, services)` |
| `ctx.add_command(name, handler, ...)` | 需要 `add_parser` 和 `run` 两个函数 |
| `ctx.add_search_source(name, searcher)` | 使用关键字参数 `scan=` |
| `ctx.add_link(name, resolver)` | 还需要 `title`、`path`，并用关键字参数 `resolve=` |
| `host.onTitleClick(fn)` | 不存在；仓库选择器放在窗口的 `host.tools` 区域 |
| 安装 Python 包后静态资源可用 | 需另行部署到宿主允许的 `static/` 子目录 |

```python
PLUGIN = Plugin(
    name="codekeel",
    version="0.1.0",
    summary="从系统到函数逐级查看代码结构",
    setup=setup,
    default=False,
    display_name="龙骨",
    category="架构质量",
)
```

插件第一版只读，不执行外部命令，因此不声明写入或 `exec:` 能力。静态 MCP 指引不超过 256 字节。

### 11.2 多仓库

```toml
[plugins.codekeel]
default_repo = "example"

[plugins.codekeel.repos.example]
root = "/absolute/path/to/example"
```

- 请求只接受登记过的仓库名，不接受任意根路径。仓库名须匹配 `^[a-z][a-z0-9-]{0,39}$`。
- 文件路径先求真实路径，再确认位于仓库根目录内；拒绝绝对路径、`..` 越界和指向仓外的符号链接。
- CLI 用 `--repo`，HTTP 用 `?repo=`。未指定时使用 `default_repo`；没有默认值且登记多个仓库时，返回候选列表。
- 每个窗口保存自己的仓库名，不共享全局“当前仓库”。
- 链接采用 `marglot:codekeel/<repo>/<subsystem>?symbol=<编码后的函数 ID>`。目标已消失时返回明确状态，不跳到相似目标。

### 11.3 界面

提供三种视图：**连接图**（默认）、**依赖矩阵**和**目录树**。选中节点后，右侧显示与 CLI 相同的卡片；不一次画出全仓函数。

- 连接图中使用方在上、被使用方在下，声明了层号就按层分条带。因此向上的线只有两种：内层依赖外层，或互相依赖，用醒目颜色标出。
- 两端已有间接路径的连接默认收起，图下方写明条数；选中节点时，它的全部连接都会显示。
- 进入某个子系统或文件后，上方列出谁在使用它，下方列出它使用了谁。
- 依赖矩阵的行使用列。节点按层排好后，正常依赖都在对角线右上方；适合节点很多、连线难以看清的仓库。
- 测试与工具默认隐藏，图下方写明隐藏了多少。

## 12. v1 七个问题的结论

| 问题 | 结论 | 位置 |
| --- | --- | --- |
| 1 抽象度与模块深度 | 取消合成分数，只报告三个可核对事实 | 8.3 |
| 2 TypeScript 与跨语言 | tree-sitter + HTTP 接口节点 | 8.2 |
| 3 `takes` / `gives` | 实际依赖自动提取，意图用可选 `may_use` | 6 |
| 4 待建模块 | 计划连接与真实代码合图检查 | 8.1 |
| 5 多仓库 | 登记仓库名，窗口独立选择 | 11.2 |
| 6 单次定位与影响面 | `orient` 作为主入口 | 5.2–5.5 |
| 7 防止拆碎 | 先说明独立变化原因，再比较拆分前后 | 8.4 |

## 13. 主要风险

| 风险 | 应对 |
| --- | --- |
| 动态调用多，地图漏边 | 显示盲区；用 `Dispatches` 补充；代理用文本搜索复核 |
| 代理不使用工具，仍直接搜索 | 减少到一个主入口；M3 记录实际使用率 |
| 备注变成套话 | 只要求边界函数写首行；不自动批量生成 |
| YAML 与代码脱节 | YAML 只写意图；引用由 K2、K4 核对 |
| 同名方法造成错误连接 | 不能唯一确定时不连线，只列候选 |

## 附录 A：实测数据与局限

2026-12-22 用原型脚本扫描四个 Python 代码库：A 为科研规划库，B 为由 MATLAB 翻译的算法库，C 为滤波执行库，D 为 Web 工具。

**备注现状**

| 库 | 公开函数和方法 | 有备注 | 含参数或返回说明 |
| --- | --- | --- | --- |
| A | 1407 | 51% | 7% |
| B | 1417 | 96% | 76% |
| C | 452 | 40% | 3% |
| D | 1227 | 36% | 7% |

**调用解析**（占全部调用的比例）

| 库 | 外部 | 确定 | 推断 | 仍无法判定 |
| --- | --- | --- | --- | --- |
| A | 74.1% | 16.9% | 0.6% | 8.4% |
| B | 80.0% | 18.1% | 0.0% | 1.9% |
| C | 69.1% | 17.3% | 6.3% | 7.3% |
| D | 54.9% | 23.8% | 2.8% | 18.5% |

**连接规模**（顶层公开函数和类）

| 库 | 数量 | 被其他子系统直接调用 | 调用方中位数 / 95 分位数 / 最大 |
| --- | --- | --- | --- |
| A | 1289 | 328（25%） | 1 / 5 / 31 |
| C | 280 | 64（23%） | 1 / 4 / 13 |
| D | 903 | 101（11%） | 1 / 6 / 49 |

局限：

- 原型未经人工标注核对，这些数字表示覆盖情况，不表示准确率。
- “外部”包含按“仓内没有同名方法”推定的调用，可能漏掉存放在对象字段中的函数。
- “无法判定”中有许多 `dict.get` 一类的内置方法，真正漏掉的仓内连接应少于表中比例。
- 连接规模按目录划分子系统，只统计直接按名称调用，不含方法调用，因此偏低。
