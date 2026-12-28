# 接入分析工具（Adapters）

CodeKeel（龙骨）通过各语言自己的工具获取“定义在哪里、谁用到了谁”的事实，再在其上做分层、边界检查与影响面分析。接入一个新工具不需要修改龙骨代码，有两种方式。

## 在 `codekeel.yaml` 中选用工具

在 `tools:` 段为每种语言指定工具名（简写或带选项的映射）。未写 `tools:` 段时使用默认值：`rust: rust-analyzer`，`python / cpp / typescript: builtin`。已有的 `adapters:` 段（挂载预生成索引）保持不变。

```yaml
tools:
  rust: rust-analyzer
  python: pyright
  cpp: clang
  go:
    use: scip
    command: [scip-go, --output, "{output}"]
    extensions: [.go]
```

选型阶段发现工具名不存在时，龙骨会直接报错并列出当前全部可用工具（自带 + 第三方入口点）。未选用的适配器不会被导入。

---

## 方式一：通过 `use: scip` 零代码接入

如果目标语言已有 SCIP 索引器（如 `scip-go`、`scip-java`、`scip-ruby`），不需要写 Python 代码：

1. 安装该语言的 SCIP 索引器并确保命令在 `PATH` 中可用。
2. 在 `codekeel.yaml` 的 `tools:` 下写 4–5 行配置：
   ```yaml
   tools:
     go:
       use: scip
       command: [scip-go, --output, "{output}"]
       extensions: [.go]   # 龙骨不内置的语言需声明源文件后缀
   ```
   说明：命令在仓库根目录执行，参数中的 `{output}` 会替换为临时目录内的索引路径（推荐写法，不改动仓库目录）。若索引器只写仓库根下的固定文件名，可省略 `{output}` 并用 `output: index.scip` 指明相对路径，龙骨读完即删（前提是该文件此前不存在）。另支持可选键 `inputs: [go.mod, go.sum]`（缓存失效输入文件列表）与 `timeout: 600`（超时秒数，默认 `600`）。
3. 运行 `codekeel adapter-check go` 校验输出是否满足契约。

---

## 方式二：编写第三方 Python 适配器包

没有 SCIP 索引器、接入自研/领域语言，或想直连编译器与 LSP 时，写一个独立的 Python 包并通过入口点组 `codekeel.adapters` 注册。

### 第 1 步：声明入口点（`pyproject.toml`）

```toml
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "codekeel-toy"
version = "0.1.0"
requires-python = ">=3.11"

[project.entry-points."codekeel.adapters"]
toy-analyzer = "codekeel_toy:ToyAdapter"
```

入口点名称（`toy-analyzer`）即用户在 `tools:` 里写的工具名；目标必须是一个**适配器类**：
- 单语言适配器：在类上设置 `lang = "toy"`，由龙骨无参构造 `ToyAdapter()`；
- 多语言适配器：不在类上设置固定 `lang`（或设 `lang = "*"`），提供 `__init__(self, lang: str)`，由龙骨传入所选语言 `MyAdapter(lang)`。

### 第 2 步：实现适配器接口

无需继承基类，只需提供 `name`、`lang`、`extensions` 和三个方法（类型定义见 `codekeel.program.adapter` 与 `codekeel.program.program`）：

```python
from collections.abc import Iterable
from codekeel.program.adapter import Request, ToolError
from codekeel.program.program import Blind, Definition, Program, Reference


class ToyAdapter:
    name = "toy-analyzer"
    lang = "toy"
    extensions = (".toy",)  # 龙骨未知语言由此声明后缀；也可在 YAML 用 extensions 覆盖

    def version(self, request: Request) -> str:
        # 返回工具版本（写入报告与缓存键）；工具缺失时抛 ToolError
        return "0.1.0"

    def inputs(self, request: Request) -> Iterable[str]:
        # 除源文件外内容变了需重算的仓内相对路径（如构建清单）；没有则返回 ()
        return ()

    def analyze(self, request: Request) -> Program:
        # 只读 request.repo_root，临时文件只写 request.work_dir；禁止执行被分析项目代码
        # 选项来自 codekeel.yaml 中 tools.<lang> 除 use 外的键（request.options）
        return Program(files=list(request.files))
```

### 第 3 步：遵守 `Program` 契约

`codekeel adapter-check` 会严格检查以下 9 项，全部通过才算合格：

| 检查项 | 要求 |
| --- | --- |
| 相对路径 (`relative_path`) | `files`、`definitions`、`references`、`blind`、`uncovered`、`test_regions`、`inputs` 全用相对仓库根的 `/` 路径（无 `./`、`..`、盘符、末尾 `/`）；其中 `files`、`definitions`、`references`、`blind`、`test_regions` 的路径必须在仓库内真实存在 |
| 定义类型 (`kind`) | 仅限 `class`、`type`、`port`、`function`、`method`、`const` |
| 引用角色 (`role`) | 仅限 `call`、`import`、`import_type`、`use`、`inherit`、`implement` |
| 定义键唯一 (`unique_key`) | 每个 `Definition.key` 非空且在本次 `Program` 内唯一（只作内部关联） |
| 互斥目标 (`target_xor_external`) | 每条 `Reference` 的 `target` 与 `external` 必须恰好一个非空 |
| 目标与来源存在 (`target_exists`) | `target` 必须等于某个 `Definition.key`；`role` 为 `import`、`import_type` 或 `use` 引用整文件时可填该文件相对路径；若填写 `source`，也必须是某个 `Definition.key` |
| 位置范围 (`span_in_file`) | 行号从 1 起，列号是从 0 起的 **UTF-8 字节偏移**；`span = (起始行, 起始列, 结束行, 结束列)`（结束列不含）与 `test_regions`、`blind` 行号均在文件内且不切在多字节字符中间 |
| 名字与词元位置 (`name_at_place`) | `Definition.name` 非空、不含泛型参数（`operator...` 运算符名除外）或匿名描述（不以 `(` 开头），且按词边界出现在其 `span` 内（`span` 是一处宏调用时除外，如 `TEST(a, b)` 生成的类）；`Reference` 的 `(line, col)` 必须落在词元起点（不在空白字符上，也不切在标识符中间），允许别名导入、运算符与 `Self` |
| 仓库只读 (`repo_unchanged`) | 运行前后 `request.repo_root` 目录树（`.git` 除外）必须零新增、零删除、零修改 |

拿不准的调用不要猜测，记入 `Program.blind`（含路径、行号、名字与原因）；未分析的文件记入 `Program.uncovered[path] = reason`。

### 第 4 步：安装、配置并验证

1. 安装该包（如 `pip install -e .`）。
2. 在目标仓库的 `codekeel.yaml` 中选用它：
   ```yaml
   tools:
     toy: toy-analyzer
   ```
3. 运行契约检查：
   ```bash
   codekeel adapter-check toy --repo /path/to/repo
   # 需要结构化结果时加 --json
   codekeel adapter-check toy --repo /path/to/repo --json
   ```
   退出码：`0` 表示全部契约通过，`1` 表示发现契约问题（按类别附具体位置与示例），`2` 表示配置或工具运行错误（包括目标语言仍使用 `builtin`——`builtin` 不实现外部 `Adapter` 接口），`3` 表示输出超出 32 KiB 上限。
