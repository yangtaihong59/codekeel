# M1 精度审计报告（M1b）

日期：2026-12-23。审计对象：M1a 基线提交 `9fdd30c`（9 个生产文件、4 个测试文件）。
结论：**M1 完成条件达成**——修复后人工标注 `确定` 186/186（100%），`推断` 136/136（100%）；
两个语料 L0–L3 汇总均 0 丢边、边端点 100% 有效；`pytest -q` 21 项全绿，`ruff check src tests` 0 错误。

## 1. 语料（只读）

| 语料 | 位置 | 规模 | 特点 |
| --- | --- | --- | --- |
| A | AFsim 后端 `backend/src`（`afsim_mcp`，worktree `backend-node-and-campaign` @ `819202a1`） | 398 个 `.py`，22.2 万行 | 类型注解较全、备注不一；抽样侧重 `application` + `core/contracts`（92 个文件）|
| B | `_pytest`（pytest 9.1.1，site-packages 的只读拷贝） | 78 个 `.py`，3.8 万行 | 插件 / pluggy 钩子 / 回调多，检查盲区提示 |

只读方式：`IndexBuilder(root, db_path="/tmp/codekeel_m1b_audit/<c>.db")`。`db_path` 覆盖在 M1a 已存在，
审计确认构建只写 `db_path`，被分析仓库内不产生 `.codekeel/`（新增测试断言此点）。这一能力也是 Marglot 插件
模式（宿主决定缓存位置）的前提。B 复制到 `/tmp` 仅为让 `_pytest/` 成为顶层包，使 `from _pytest.x import y`
能按仓内模块解析；源码与行号不变。

## 2. 第 1 步：代码审计（对照 DESIGN_V2）

| 检查项 | 结果 |
| --- | --- |
| 节点 ID `路径::限定名`、不含行号（3.1） | 符合；但**同一限定名多次定义**（`@property` + `.setter`、`@overload`、if/else 双定义）直接导致建库崩溃（`UNIQUE constraint failed: nodes.id`），两个语料都触发。已修复（缺陷 1）|
| SQLite 五张表（3.2） | `nodes/edges/unresolved/notes/files` 与规范一致；另有内部表 `meta`、`file_facts`（增量缓存）|
| 不执行、不导入被分析代码（1.3） | 符合：仅 `ast.parse` + 读文件，无 `import`/`exec` 目标代码 |
| 遮蔽（局部变量遮蔽导入/顶层名） | 仅识别 `x = 调用/名字/字面量` 形式；`x = d[k]`、`for x in`、解包、海象、`except as`、lambda 参数、闭包外层参数均漏掉，可能产生错误 `确定`。已修复（缺陷 4）|
| Protocol / ABC 方法调用 | 符合：`推断` 指向声明类型 `Port.m`，从不猜具体子类 |
| `self.m()` 继承方法 | 指向真实定义类，不捏造 `Sub.m`；但 MRO 用 DFS 而非 C3，菱形继承下指错（缺陷 2）|
| 引用完整性 / 汇总 | 所有 `edges.src/dst` 均在 `nodes` 中；`verify_edge_conservation` 逐层校验 |
| `TYPE_CHECKING` → `import_type`、`__init__` 重导出 `via`、回调字段 → `动态`、内置容器方法 → `常见名` | 符合；但"回调字段"判定先于"仓内同名方法"，把 `path.resolve()` 一类判成 `动态`，与 3.4 顺序不符（缺陷 6）|
| 增量更新（3.5） | 按 SHA 跳过、每次全仓解析、语法错误写入 `files.parse_error` 均符合；但提取器升级后旧缓存事实仍被复用（缺陷 7）|
| 汇总守恒（2.1） | `width` 为不同 `(src, dst)` 对数；各层 跨节点 + 节点内 = 底层总数 |

## 3. 第 2 步：真实调用人工标注

方法：分层随机抽样（按调用形态分层：名字调用、导入别名、构造、`self.m`、`super()`、类/模块属性、
`self.attr.m`、注解参数、返回类型链式调用；每文件最多 3 条），逐条打开 `path:line` 源码与目标定义判断
"`src` 在该行是否确实调用 `dst`"；`推断` 额外核对接收者的全部绑定点（参数注解、赋值、`self.x` 赋值）。
另用独立 AST 交叉检查全部调用边（目标名与该行调用名一致、导入别名、局部遮蔽）作为找缺陷的筛子（不作为判定依据）。

### 3.1 基线（M1a + 缺陷 1 修复，使其能建库）

| | A | B | 合计 |
| --- | --- | --- | --- |
| `确定` 抽样 | 90/90 | 64/65 | **154/155 = 99.35%** |
| `推断` 抽样 | 45/45 | 30/30 | **75/75 = 100%** |
| `unresolved` 原因正确 | 17/20 | 19/20 | 36/40 |

随机抽样之外，针对性排查又找到同类错误边：`确定` C3 错误 2 条（B），`推断` `with` 重绑定 4 条（A）、
联合类型字段 10 条（B，在修复中期的新抽样里被抽中 2 条）。

### 3.2 修复后（最终索引）

标注集 = 基线样本中仍存在的边 + 修复中期新抽样（种子 99，A/B 各 21 `确定` + 25 `推断`）+ 修复新增边中逐条核对的 25 条。

| | A | B | 合计 |
| --- | --- | --- | --- |
| `确定` | 105/105 | 81/81 | **186/186 = 100%** |
| `推断` | 73/73 | 63/63 | **136/136 = 100%** |
| `unresolved`（基线 40 条复核） | 19 条原因正确；1 条（局部 `set[...]` 的 `.add`）改判外部 | 18 条原因正确；2 条升级为正确的 `推断` 边 | 40/40 |

样本中 3 条错误边（B：`Module.collect→Collector.collect`、`log_cli_handler.set_when` ×2）在最终索引中已消失。
抽样为等量分层，稀有形态（`super()`、链式调用）被有意多抽；总体中 `确定` 以名字调用为主（A 67%）。

### 3.3 规模与覆盖（最终）

| | A | B |
| --- | --- | --- |
| 节点 | 6508（文件 398、类 794、函数 3417、方法 1893） | 2303（文件 78、类 256、函数 645、方法 1316） |
| 边 | 27381：call 确定 17390 / 推断 2331，import 4049，reexport 550，import_type 2，use_type 2954，inherit 95，implement 9，register 1 | 4896：call 确定 1971 / 推断 819，import 613，reexport 55，import_type 39，use_type 1316，inherit 59，implement 22，register 2 |
| unresolved | 12108：常见名 9857 / 候选 1717 / 动态 534 | 1033：常见名 554 / 候选 296 / 动态 183 |
| 调用点占比 | 79086 处：确定 22.0%、推断 2.9%、无法判定 15.3%、外部 59.8% | 7964 处：确定 24.7%、推断 10.3%、无法判定 13.0%、外部 52.0% |
| 构建耗时 | 冷 4.0 s / 热（全缓存）0.9 s | 冷 0.6 s / 热 0.1 s |

基线对比：A `推断` 2352→2331，B 757→819（严格重绑定规则删掉不可靠边，泛型类注解补回可靠边）；`确定` 数量不变，内容有 2 条更正。

### 3.4 动态语料 B 的盲区（如实列出）

- pluggy 钩子调用 `config.hook.pytest_*()` / `self.ihook.*()` 共 70 处，全部记为 `候选`（候选为各插件的 hookimpl），不连线；实际派发应由 `Dispatches` 备注补充。
- 下标调用（如 `StashKey[...]()`）、`getattr` 结果调用 17 处，记为 `动态`；局部回调（`write = stream.write`、参数 `func()`）记为 `动态`。
- 外部基类（pluggy `PluginManager`）上的属性（如 `pluginmanager.hook`）类型未知，后续调用一律进入 `unresolved`/外部，不猜测。
- 流不敏感的保守代价：变量在循环、推导式、解包中被重新绑定时一律视为类型未知，部分本可确定的 `推断` 边（如 `for _, ref in ordered: ref.to_dict()`）会缺失。

## 4. 第 3 步：发现并修复的缺陷

| # | 缺陷（影响） | 真实触发点 | 修复 |
| --- | --- | --- | --- |
| 1 | 同一限定名多次定义 → 建库崩溃 | A 6 处、B 38 处（property setter、overload、if/else def）| 提取器合并为一个节点：行范围取并、参数与绑定拼接（冲突类型因此降级为未知）|
| 2 | MRO 用 DFS，菱形继承下 `super()` / 继承方法指错（错误 `确定`）| B `Module(File, PyCollector).collect` 的 `super().collect()` 指向 `Collector.collect`，实际为 `PyCollector.collect`；`Function.__init__` 同理 | 改为 C3 线性化，不一致时退回 DFS |
| 3 | 局部类型推断流不敏感：任一绑定可推断即采用，忽略其他未知绑定；`with X() as v` 把 `v` 当成 `X` 而非 `X.__enter__()` 的返回；联合类型注解被丢弃后用某一分支的值定类型（错误 `推断`）| A `bookmark()`：`with closing(_connect_readonly()) as db` 与 `with connect_timed_sqlite() as db` → `db.execute` 被连到 `TimedSqliteConnection`（4 条）；B `self.log_cli_handler: Stream \| Null = ...` → 连到 `_LiveLoggingNullHandler.set_when`（10 条）| 显式注解（含联合类型）具权威；无注解时所有绑定点（含循环、解包、推导式、海象、except/match 捕获、未注解参数、不可推断调用）必须一致；`with` 取 `__enter__` 返回（`Self` → 本类，未注解 → 未知）；字段同理；泛型仓内类注解 `Registry[T]` 视为 `Registry` 实例 |
| 4 | 局部遮蔽识别不全 → 错误 `确定` | 构造用例（真实语料未命中）| 提取每个函数的全部局部名（减去 `global/nonlocal`），并沿外层函数作用域（闭包）检查；多段接收者 `a.b.m()` 也先检查遮蔽 |
| 5 | 外部基类排在仓内基类之前时，`Class.m()` 仍给 `确定` | 构造用例 | 统一走 `_emit_method_call`：有歧义时记 `候选` |
| 6 | `unresolved` 原因顺序与 3.4 不符 | A `db_path.resolve()`、`self._catalog.resolve()`；B `p.check()` 被记为 `动态` | 先看仓内同名方法（候选 / 常见名），无同名方法时才按回调字段记 `动态` |
| 7 | 提取器升级后，SHA 未变的文件继续使用旧事实 | 本次升级即会触发 | `meta.facts_version`（`FACTS_VERSION`）不一致时强制重新提取 |

另：`try/except*`（`ast.TryStar`）的语句体此前完全未遍历，已纳入。

回归测试：`tests/test_m1b_precision_regressions.py`，9 项，每项含正例与反例，全部为匿名自包含小仓；
在基线代码上 9 项全部失败，修复后全部通过。

## 5. L0–L3 汇总守恒证明

`verify_edge_conservation`（每条边端点必须在 `nodes` 中；每层 跨节点 + 节点内 = 底层总数）：

| 层 | A：跨节点 + 节点内 = 总数 | B：跨节点 + 节点内 = 总数 |
| --- | --- | --- |
| L0 | 0 + 27381 = 27381 | 0 + 4896 = 4896 |
| L1 | 5845 + 21536 = 27381 | 1263 + 3633 = 4896 |
| L2 | 15117 + 12264 = 27381 | 2687 + 2209 = 4896 |
| L3 | 24748 + 2633 = 27381 | 4000 + 896 = 4896 |

孤立端点：A 0、B 0。（L0 跨节点为 0，因为自动划分只有一个大区。）

## 6. 复现

```python
import sqlite3
from codekeel.index.builder import IndexBuilder
from codekeel.index.rollup import verify_edge_conservation

res = IndexBuilder("<只读仓库根>", db_path="/tmp/<name>.db").build(force=True)
print(res)
print(verify_edge_conservation(sqlite3.connect(res.db_path)))
```

抽样：`SELECT src, dst, confidence, path, line FROM edges WHERE kind='call'`，按调用形态分层随机抽取，
逐条打开 `path:line` 与 `dst` 定义人工判定；`推断` 须核对接收者在函数（或类）内的全部绑定点。
审计期间的临时库与脚本位于 `/tmp/codekeel_m1b_audit/`，已按要求清理。

## 7. 遗留与建议

- 流不敏感 + 保守规则会漏掉一部分正确 `推断` 边（见 3.4）；若 M3 证明召回不足，可考虑按语句顺序的局部数据流。
- 无 `__init__.py` 的命名空间包（`from pkg import mod`）目前按外部处理，属召回缺口，不影响精度。
- 模块级变量（非 `def`/`class`）被重新赋值后的调用仍可能解析到同名顶层定义；真实语料未见，暂不处理。
