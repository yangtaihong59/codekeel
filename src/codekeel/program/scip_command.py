"""接入任何能导出 SCIP 索引的工具：命令写在 `codekeel.yaml` 里，不需要写代码。"""

from __future__ import annotations

from codekeel.program.adapter import Request, ToolError
from codekeel.program.process import run_command
from codekeel.program.program import Program
from codekeel.program.pyright import PythonLanguage
from codekeel.program.rust_analyzer import RustLanguage
from codekeel.program.scip import read_scip
from codekeel.program.scip_languages import Language

_LANGUAGES = {"python": PythonLanguage, "rust": RustLanguage}  # 其余语言用通用规则


class ScipCommandAdapter:
    """`tools.<语言>: {use: scip, command: [...], output: index.scip, extensions: [...]}`。"""

    name, extensions = "scip", ()

    def __init__(self, lang: str) -> None:
        self.lang = lang

    def version(self, request: Request) -> str:
        return " ".join(self._cmd(request))

    def inputs(self, request: Request) -> tuple[str, ...]:
        return tuple(request.options.get("inputs", ()))

    def analyze(self, request: Request) -> Program:
        index = request.work_dir / "index.scip"
        cmd = [p.replace("{output}", str(index)) for p in self._cmd(request)]
        fixed = request.repo_root / str(request.options.get("output", "index.scip"))
        existed = fixed.exists()
        run_command(cmd, cwd=request.repo_root, tool_name=cmd[0],
                    timeout_s=float(request.options.get("timeout", 600)))
        if not index.is_file() and fixed.is_file() and not existed:
            index.write_bytes(fixed.read_bytes())
            fixed.unlink()
        if not index.is_file():
            raise ToolError(f"{cmd[0]} 未生成索引文件；请检查 tools.{self.lang} 的 command 和 output。")
        language = _LANGUAGES.get(self.lang, Language)(self.lang)
        return read_scip(index, request.repo_root, language, files=request.files)

    def _cmd(self, request: Request) -> list[str]:
        cmd = request.options.get("command")
        if not isinstance(cmd, list) or not cmd:
            raise ToolError(f"tools.{self.lang}.command 要写成列表，如 [scip-go, --output, \"{{output}}\"]。")
        return [str(p) for p in cmd]
