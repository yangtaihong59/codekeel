"""一个工具对一个仓库给出的事实，与语言、与工具都无关：定义在哪里、哪里用到了谁、哪些没有答案。

适配器只负责填写它，连图（`graph.py`）只读它，两边互不依赖。
行号从 1 起，列号是从 0 起的 UTF-8 字节数；路径都相对仓库根，用 `/` 分隔。
"""

from __future__ import annotations

from dataclasses import dataclass, field

Span = tuple[int, int, int, int]  # 起始行、起始列、结束行、结束列（不含）

KINDS = ("class", "type", "port", "function", "method", "const")
ROLES = ("call", "import", "import_type", "use", "inherit", "implement")  # import_type：只给类型检查用的导入


@dataclass(frozen=True, slots=True)
class Definition:
    """仓内的一个定义。

    `key` 由适配器自定，只在同一份结果里用来对应，不会显示给用户。龙骨的节点编号由连图层按
    路径、`owner` 和 `name` 统一生成，因此换工具后 `codekeel.yaml` 里写的名字仍然有效。
    """

    key: str
    path: str
    name: str  # 源码里的名字，不带参数和泛型
    kind: str  # 见 KINDS
    span: Span  # 整个定义，含函数体
    owner: str = ""  # 所属类型、模块或外层函数的写法，如 `Tab`、`tests.Fixture`；空表示直接属于文件
    signature: str = ""
    doc: str = ""
    is_public: bool = True
    is_test: bool = False


@dataclass(frozen=True, slots=True)
class Reference:
    """源码里一处用到某个名字的地方。`target` 与 `external` 恰好有一个非空。"""

    path: str
    line: int
    col: int
    role: str  # 见 ROLES
    target: str = ""  # 仓内定义的 key；导入整个文件时是该文件的路径
    external: str = ""  # 仓外名字，按该语言的习惯写，如 `std::process::Command::new`、`subprocess.run`
    source: str = ""  # 使用者的 key；只在它不是包住这个位置的定义时填写，如 Rust 写在类型外面的 `impl`


@dataclass(frozen=True, slots=True)
class Blind:
    """工具看到了一处调用，却说不出目标，如 C++ 模板里依赖类型参数的调用。"""

    path: str
    line: int
    name: str
    reason: str


@dataclass(slots=True)
class Program:
    """一种语言的全部事实。`uncovered` 里的文件没有被分析，不能当作“没人用”。"""

    files: list[str] = field(default_factory=list)
    definitions: list[Definition] = field(default_factory=list)
    references: list[Reference] = field(default_factory=list)
    blind: list[Blind] = field(default_factory=list)
    uncovered: dict[str, str] = field(default_factory=dict)  # 文件 -> 原因
    test_regions: dict[str, list[tuple[int, int]]] = field(default_factory=dict)  # 文件 -> 只在测试时编译的行区间
    warnings: list[str] = field(default_factory=list)
    tool: str = ""  # 由运行器填写，如 `rust-analyzer`
