"""反过度抽象上界诊断（A6–A8）与上下界防震荡守卫的回归测试。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from codekeel.cli import main
from codekeel.extract.typescript import HAS_TREE_SITTER
from codekeel.repos import RepoEntry, RepoRegistry, api_advise
from codekeel.service import CodeKeelQueryService

TWO_LAYER_YAML = """
schema: codekeel.v2
layers:
  0: {name: 领域}
  1: {name: 应用}
  2: {name: 外层}
subsystems:
  core: {layer: 0, role: %s, paths: [core]}
  app: {layer: 1, role: %s, paths: [app]}
  outer: {layer: 2, role: %s, paths: [outer]}
"""


class UpperBoundRepo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root.parent / f"{self.root.name}.db"

    def write(self, rel_path: str, text: str) -> None:
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def write_yaml(self, core_role: str = "领域", app_role: str = "用例", outer_role: str = "适配", extra: str = "") -> None:
        self.write("codekeel.yaml", TWO_LAYER_YAML % (core_role, app_role, outer_role) + extra)

    def git(self, *args: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "-C", str(self.root), *identity, *args], check=True, capture_output=True)

    def commit_all(self, msg: str = "change") -> None:
        self.git("add", "-A")
        self.git("commit", "-qm", msg)

    def advise(self, subsystem: str | None = None) -> dict:
        return CodeKeelQueryService(self.root, db_path=self.db_path, no_cache=True).advise(subsystem=subsystem).data

    def items(self, rule: str) -> list[dict]:
        return [a for a in self.advise()["advice"] if a["rule"] == rule]


@pytest.fixture
def ub_repo(tmp_path: Path) -> UpperBoundRepo:
    return UpperBoundRepo(tmp_path / "repo")


# ---------------------------------------------------------------------------
# A6: 单一实现的内部抽象
# ---------------------------------------------------------------------------


def test_a6_flags_single_impl_internal_abc_and_protocol(ub_repo: UpperBoundRepo) -> None:
    ub_repo.write_yaml()
    ub_repo.write(
        "app/worker.py",
        """
from abc import ABC, abstractmethod
from typing import Protocol


class JobRunner(ABC):
    @abstractmethod
    def run(self, job_id: str) -> int:
        ...


class DefaultJobRunner(JobRunner):
    def run(self, job_id: str) -> int:
        return len(job_id)


class ClockProto(Protocol):
    def now_ms(self) -> int:
        ...


class SystemClock(ClockProto):
    def now_ms(self) -> int:
        return 42
""",
    )
    a6 = ub_repo.items("A6")
    abouts = {item["about"][0] for item in a6}
    assert abouts == {"app/worker.py::JobRunner", "app/worker.py::ClockProto"}
    for item in a6:
        assert item["principle"]
        assert "YAGNI" in item["source"]
        assert "第二种实现" in item["ignore_when"]
        assert "直接使用具体类" in item["options"]


@pytest.mark.parametrize("role", ["端口", "契约", "适配", "接口", "组合根"])
def test_a6_exempts_thin_by_design_hexagonal_boundary_roles(ub_repo: UpperBoundRepo, role: str) -> None:
    """反例①：六边形边界角色（端口/契约/适配/接口/组合根）单实现零误报。"""
    ub_repo.write_yaml(app_role=role)
    ub_repo.write(
        "app/port.py",
        """
from abc import ABC, abstractmethod


class StoragePort(ABC):
    @abstractmethod
    def load(self, key: str) -> str:
        ...


class SqliteStorage(StoragePort):
    def load(self, key: str) -> str:
        return key
""",
    )
    assert ub_repo.items("A6") == []


def test_a6_exempts_k5_dependency_inversion_port_across_layers(ub_repo: UpperBoundRepo) -> None:
    """A6↔K5 联动防震荡：内层定义抽象、外层高分层/适配器提供唯一实现时零误报。"""
    ub_repo.write_yaml(core_role="领域", app_role="用例", outer_role="适配")
    ub_repo.write(
        "app/notifier.py",
        """
from abc import ABC, abstractmethod


class Notifier(ABC):
    @abstractmethod
    def send(self, msg: str) -> None:
        ...
""",
    )
    ub_repo.write(
        "outer/email_notifier.py",
        """
from app.notifier import Notifier


class EmailNotifier(Notifier):
    def send(self, msg: str) -> None:
        return None
""",
    )
    assert ub_repo.items("A6") == []


def test_a6_exempts_when_tests_provide_fake_stub_or_mock_spec(ub_repo: UpperBoundRepo) -> None:
    """反例②：tests/ 中存在显式子类 Fake、鸭子类型 Fake 或 Mock(spec=...) 时零误报。"""
    ub_repo.write_yaml()
    ub_repo.write(
        "app/services.py",
        """
from abc import ABC, abstractmethod
from typing import Protocol


class Gateway(ABC):
    @abstractmethod
    def fetch(self, key: str) -> str:
        ...


class RealGateway(Gateway):
    def fetch(self, key: str) -> str:
        return key


class CacheProto(Protocol):
    def get(self, key: str) -> str:
        ...


class MemoryCache:
    def get(self, key: str) -> str:
        return key


class QueueBase(ABC):
    @abstractmethod
    def push(self, item: str) -> None:
        ...


class RealQueue(QueueBase):
    def push(self, item: str) -> None:
        return None
""",
    )
    ub_repo.write(
        "tests/test_services.py",
        """
from unittest.mock import MagicMock
from app.services import CacheProto, Gateway, QueueBase


class FakeGateway(Gateway):
    def fetch(self, key: str) -> str:
        return "fake:" + key


class StubCache:
    def get(self, key: str) -> str:
        return "stub:" + key


def test_doubles() -> None:
    q = MagicMock(spec=QueueBase)
    assert FakeGateway().fetch("a") == "fake:a"
    assert StubCache().get("a") == "stub:a"
    assert q is not None
""",
    )
    assert ub_repo.items("A6") == []


def test_a6_ignores_pure_data_dto_typeddict_enum_and_multi_impl(ub_repo: UpperBoundRepo) -> None:
    ub_repo.write_yaml()
    ub_repo.write(
        "app/models.py",
        """
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, TypedDict


class RecordDict(TypedDict):
    id: str


class AttrOnlyProto(Protocol):
    name: str


@dataclass
class DataBase(ABC):
    id: str


class ConcreteData(DataBase):
    pass


class Status(Enum):
    OK = 1


class MultiBase(ABC):
    @abstractmethod
    def execute(self) -> int:
        ...


class ImplOne(MultiBase):
    def execute(self) -> int:
        return 1


class ImplTwo(MultiBase):
    def execute(self) -> int:
        return 2
""",
    )
    assert ub_repo.items("A6") == []


@pytest.mark.skipif(not HAS_TREE_SITTER, reason="tree-sitter-typescript not installed")
def test_a6_detects_typescript_single_impl_abstract_and_behavior_interface(ub_repo: UpperBoundRepo) -> None:
    ub_repo.write_yaml()
    ub_repo.write(
        "app/runner.ts",
        """
export interface PureDto {
  id: string;
  count: number;
}

export interface TaskExecutor {
  execute(id: string): number;
}

export class LocalTaskExecutor implements TaskExecutor {
  execute(id: string): number {
    return id.length;
  }
}

export abstract class BasePlanner {
  abstract plan(seed: number): number;
}

export class SimplePlanner extends BasePlanner {
  plan(seed: number): number {
    return seed + 1;
  }
}
""",
    )
    a6 = ub_repo.items("A6")
    assert {item["about"][0] for item in a6} == {
        "app/runner.ts::TaskExecutor",
        "app/runner.ts::BasePlanner",
    }


# ---------------------------------------------------------------------------
# A7: 多层直线转交链
# ---------------------------------------------------------------------------


def test_a7_detects_cross_file_pass_through_chain_and_deduplicates_maximal_chain(ub_repo: UpperBoundRepo) -> None:
    ub_repo.write_yaml()
    ub_repo.write(
        "app/entry.py",
        """
from app.hop1 import step_one


def handle_request(user_id: str) -> str:
    if not user_id:
        return ""
    return step_one(user_id)
""",
    )
    ub_repo.write(
        "app/hop1.py",
        """
from app.hop2 import step_two


def step_one(uid: str) -> str:
    return step_two(target_id=uid)
""",
    )
    ub_repo.write(
        "app/hop2.py",
        """
from app.hop3 import step_three


def step_two(target_id: str) -> str:
    return step_three(target_id)
""",
    )
    ub_repo.write(
        "app/hop3.py",
        """
from app.leaf import compute_result


def step_three(item_id: str) -> str:
    return compute_result(item_id)
""",
    )
    ub_repo.write(
        "app/leaf.py",
        """
def compute_result(item_id: str) -> str:
    parts = [ch.upper() for ch in item_id]
    return "-".join(parts)
""",
    )
    a7 = ub_repo.items("A7")
    # 4 跳链（3 个中间跳板）必须归并为唯一 1 条极大链，不拆成多条子链重复刷屏
    assert len(a7) == 1
    assert a7[0]["about"] == [
        "app/hop1.py::step_one",
        "app/hop2.py::step_two",
        "app/hop3.py::step_three",
    ]
    assert a7[0]["metadata"]["hops"] == 4
    assert a7[0]["metadata"]["chain"] == [
        "app/entry.py::handle_request",
        "app/hop1.py::step_one",
        "app/hop2.py::step_two",
        "app/hop3.py::step_three",
        "app/leaf.py::compute_result",
    ]
    assert "跨线程调度" in a7[0]["ignore_when"]


def test_a7_does_not_flag_when_middleman_has_branching_fanin_fanout_or_boundary_role(ub_repo: UpperBoundRepo) -> None:
    """反例④：中间节点存在真实条件分支、扇入复用、扇出聚合或属于边界角色时不报 A7。"""
    ub_repo.write_yaml(core_role="领域", app_role="用例", outer_role="接口")
    # 1. 中间节点有真实 if 条件分支决策 -> 不报 A7
    ub_repo.write(
        "app/branched.py",
        """
def entry_a(x: int) -> int:
    return mid_branch(x)


def mid_branch(x: int) -> int:
    if x < 0:
        return 0
    return mid_plain(x)


def mid_plain(x: int) -> int:
    return leaf_a(x)


def leaf_a(x: int) -> int:
    return x * 2
""",
    )
    # 2. 中间节点被多处复用（in_degree == 2）-> 不报 A7
    ub_repo.write(
        "app/reused.py",
        """
def caller_one(x: int) -> int:
    return shared_mid(x)


def caller_two(x: int) -> int:
    return shared_mid(x)


def shared_mid(x: int) -> int:
    return next_mid(x)


def next_mid(x: int) -> int:
    return leaf_b(x)


def leaf_b(x: int) -> int:
    return x + 1
""",
    )
    # 3. 中间节点处于 THIN_BY_DESIGN（接口）-> 不报 A7
    ub_repo.write(
        "outer/thin_chain.py",
        """
def outer_entry(x: int) -> int:
    return outer_mid1(x)


def outer_mid1(x: int) -> int:
    return outer_mid2(x)


def outer_mid2(x: int) -> int:
    return outer_leaf(x)


def outer_leaf(x: int) -> int:
    return x + 5
""",
    )
    assert ub_repo.items("A7") == []


@pytest.mark.skipif(not HAS_TREE_SITTER, reason="tree-sitter-typescript not installed")
def test_a7_detects_typescript_pass_through_chain(ub_repo: UpperBoundRepo) -> None:
    ub_repo.write_yaml()
    ub_repo.write(
        "app/ts_chain.ts",
        """
export function startFlow(x: number): number {
  if (x <= 0) {
    return 0;
  }
  return hopOne(x);
}

function hopOne(x: number): number {
  return hopTwo(x);
}

function hopTwo(x: number): number {
  return finishFlow(x);
}

function finishFlow(x: number): number {
  let acc = 0;
  for (let i = 0; i < x; i++) {
    acc += i;
  }
  return acc;
}
""",
    )
    a7 = ub_repo.items("A7")
    assert len(a7) == 1
    assert a7[0]["about"] == ["app/ts_chain.ts::hopOne", "app/ts_chain.ts::hopTwo"]


# ---------------------------------------------------------------------------
# A8: 只服务一处的碎片文件 + 与 A5 联动的防震荡守卫（Hysteresis Guard）
# ---------------------------------------------------------------------------


def test_a8_flags_tiny_single_use_same_subsystem_fragment_within_hysteresis(ub_repo: UpperBoundRepo) -> None:
    ub_repo.write_yaml()
    ub_repo.write(
        "app/tiny_helper.py",
        """
def format_badge(name: str) -> str:
    return f"[{name.strip().upper()}]"
""",
    )
    ub_repo.write(
        "app/consumer.py",
        """
from app.tiny_helper import format_badge


def render_title(raw: str) -> str:
    return format_badge(raw)
""",
    )
    a8 = ub_repo.items("A8")
    assert len(a8) == 1
    assert a8[0]["about"] == ["app/tiny_helper.py"]
    meta = a8[0]["metadata"]
    assert meta["sole_caller"] == "app/consumer.py"
    assert meta["combined_loc"] <= meta["hysteresis_max_loc"] < meta["lcom4_min_loc"]


def test_a8_hysteresis_guard_suppresses_fragment_when_upstream_is_large(ub_repo: UpperBoundRepo) -> None:
    """反例③：上游大文件拆出的小辅助文件（caller_loc + frag_loc > 320）因防震荡守卫零误报。"""
    ub_repo.write_yaml()
    ub_repo.write(
        "app/small_extract.py",
        """
def compute_checksum(text: str) -> int:
    return sum(ord(ch) for ch in text)
""",
    )
    # 构造 320 行上游文件，加上 3 行碎片文件后合计 323 > 320，触发 A8↔A5 防震荡守卫
    padding = "\n".join(f"STEP_{i} = {i}" for i in range(315))
    ub_repo.write(
        "app/large_caller.py",
        f"""from app.small_extract import compute_checksum

{padding}

def run_large(text: str) -> int:
    return compute_checksum(text) + STEP_0
""",
    )
    assert ub_repo.items("A8") == []


def test_a8_skips_boundary_roles_barrels_errors_enums_and_cross_subsystem_callers(ub_repo: UpperBoundRepo) -> None:
    ub_repo.write_yaml(core_role="领域", app_role="用例", outer_role="适配")
    # 1. 纯异常文件 -> 豁免
    ub_repo.write("app/errors.py", "class DomainError(Exception):\n    pass\n")
    # 2. 纯枚举文件 -> 豁免
    ub_repo.write("app/enums.py", "from enum import Enum\nclass Mode(Enum):\n    FAST = 1\n")
    # 3. 入口桶文件 -> 豁免
    ub_repo.write("app/__init__.py", "from app.barrel_target import exported_fn\n__all__ = ['exported_fn']\n")
    # 4. 仅被 __init__.py 导出的子模块 -> 豁免
    ub_repo.write("app/barrel_target.py", "def exported_fn(x: int) -> int:\n    return x + 1\n")
    # 5. 跨子系统唯一调用（core -> app）-> 豁免
    ub_repo.write("core/cross_target.py", "def shared_rule(x: int) -> int:\n    return x + 2\n")
    # 6. THIN_BY_DESIGN 边界角色内的极小文件 -> 豁免
    ub_repo.write("outer/tiny_adapter.py", "def adapt_item(x: int) -> int:\n    return x + 3\n")
    ub_repo.write(
        "outer/outer_caller.py",
        "from outer.tiny_adapter import adapt_item\ndef go(x: int) -> int:\n    return adapt_item(x)\n",
    )
    ub_repo.write(
        "app/main_usecase.py",
        """
from app.errors import DomainError
from app.enums import Mode
from core.cross_target import shared_rule


def run(x: int) -> int:
    if x < 0:
        raise DomainError(Mode.FAST.name)
    return shared_rule(x)
""",
    )
    assert ub_repo.items("A8") == []


# ---------------------------------------------------------------------------
# 联动验收：退出码恒 0、accepted_advice 豁免、diff --base 归因与 Web/JSON 接口
# ---------------------------------------------------------------------------


def test_upper_bound_cli_exit_zero_accepted_advice_diff_and_web_api(
    ub_repo: UpperBoundRepo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ub_repo.git("init", "-q")
    ub_repo.write_yaml()
    ub_repo.write("app/base.py", "def keep(x: int) -> int:\n    return x + 1\n")
    ub_repo.commit_all("base")

    # 在工作区同时引入 A6、A7、A8
    ub_repo.write(
        "app/abs_single.py",
        """
from abc import ABC, abstractmethod


class SinglePolicy(ABC):
    @abstractmethod
    def score(self, x: int) -> int:
        ...


class OnlyPolicy(SinglePolicy):
    def score(self, x: int) -> int:
        return x
""",
    )
    ub_repo.write(
        "app/chain.py",
        """
def f0(x: int) -> int:
    if x < 0:
        return 0
    return f1(x)


def f1(x: int) -> int:
    return f2(x)


def f2(x: int) -> int:
    return f3(x)


def f3(x: int) -> int:
    return x * 3
""",
    )
    ub_repo.write("app/frag.py", "def tiny_tag(s: str) -> str:\n    return s.upper()\n")
    ub_repo.write(
        "app/frag_user.py",
        "from app.frag import tiny_tag\ndef use_tag(s: str) -> str:\n    return tiny_tag(s)\n",
    )

    # 1. `codekeel advise` 退出码恒为 0，且输出完整 A6/A7/A8
    rc = main(["--repo", str(ub_repo.root), "--db-path", str(ub_repo.db_path), "--no-cache", "--json", "advise"])
    assert rc == 0
    adv_json = json.loads(capsys.readouterr().out)
    rules_seen = {a["rule"] for a in adv_json["advice"]}
    assert {"A6", "A7", "A8"} <= rules_seen

    # 2. `codekeel diff --base HEAD --scope advise` 正确将 A6/A7/A8 归因为 new
    rc_diff = main(
        [
            "--repo",
            str(ub_repo.root),
            "--db-path",
            str(ub_repo.db_path),
            "--no-cache",
            "--json",
            "diff",
            "--base",
            "HEAD",
            "--scope",
            "advise",
        ]
    )
    assert rc_diff == 0
    diff_json = json.loads(capsys.readouterr().out)
    new_rules = {item["rule"] for item in diff_json["advice"]["new"]}
    assert {"A6", "A7", "A8"} <= new_rules

    # 3. Web 抽屉后端接口 `api_advise` 完整返回 A6/A7/A8，且前端脚本支持 A1–A8 标题展示
    reg = RepoRegistry({"demo": RepoEntry(name="demo", root=ub_repo.root, db_path=ub_repo.db_path)})
    web_payload = api_advise(reg, "demo")
    assert web_payload["ok"] is True
    assert {"A6", "A7", "A8"} <= {a["rule"] for a in web_payload["advice"]}
    core_js = (Path(__file__).resolve().parent.parent / "src/codekeel/web/codekeel-core.js").read_text(encoding="utf-8")
    assert "A1–A8" in core_js

    # 4. `accepted_advice` 支持对 A6、A7（乱序 about 同样生效）、A8 豁免
    ub_repo.write_yaml(
        extra="""
accepted_advice:
  - rule: A6
    about: [app/abs_single.py::SinglePolicy]
    why: 即将接入第二种评分策略
  - rule: A7
    about: [app/chain.py::f2, app/chain.py::f1]
    why: 中间跳板将用于权限拦截
  - rule: A8
    about: [app/frag.py]
    why: 即将复用到第二个用例
"""
    )
    after_accept = ub_repo.advise()
    assert not ({"A6", "A7", "A8"} & {a["rule"] for a in after_accept["advice"]})
    assert {a["rule"] for a in after_accept["accepted"]} == {"A6", "A7", "A8"}
