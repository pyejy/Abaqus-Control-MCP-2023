"""Offline Python 2.7.15 compatibility verification suite.

Validates that all kernel-side and dual-version modules plus every embedded
kernel snippet emitted by ``server.py`` (and ``gui_plugin.py``) avoid Python 3
only syntax and APIs that break Abaqus/CAE 2023's embedded CPython 2.7.15.

Run with:
    python -m unittest discover -s tests -p "test_*.py"
"""

import ast
import asyncio
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from abaqus_mcp_bridge import server  # noqa: E402

PY27_MODULES = [
    ROOT / "abaqus_mcp_bridge" / "diagnostics.py",
    ROOT / "abaqus_mcp_bridge" / "gui_plugin.py",
    ROOT / "abaqus_mcp_bridge" / "agent.py",
    ROOT / "tests" / "smoke_diagnostics.py",
]

FORBIDDEN_NODE_TYPES = tuple(
    t
    for t in (
        getattr(ast, "JoinedStr", None),
        getattr(ast, "FormattedValue", None),
        getattr(ast, "AnnAssign", None),
        getattr(ast, "AsyncFunctionDef", None),
        getattr(ast, "Await", None),
        getattr(ast, "Nonlocal", None),
        getattr(ast, "NamedExpr", None),
    )
    if t is not None
)

PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z0-9_]*__")
# Allow standard Python dunders (__name__, __doc__, etc.) and known kernel globals.
ALLOWED_DUNDERS = {
    "__name__",
    "__doc__",
    "__file__",
    "__init__",
    "__getattr__",
    "__traceback__",
    "__module__",
    "__abaqus_mcp_exec__",
    "__truncated__",
}


def find_py3_violations(source: str, label: str) -> list[str]:
    """Return a list of Python 3-only syntax/API violations found in *source*."""
    violations: list[str] = []
    try:
        tree = ast.parse(source, filename=label)
    except SyntaxError as exc:
        return [f"{label}: SyntaxError at line {exc.lineno}: {exc.msg}"]

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", "?")

        if FORBIDDEN_NODE_TYPES and isinstance(node, FORBIDDEN_NODE_TYPES):
            violations.append(f"{label}:{lineno}: forbidden Py3 node {type(node).__name__}")

        if isinstance(node, ast.FunctionDef):
            if node.returns is not None:
                violations.append(f"{label}:{lineno}: return annotation on {node.name}")
            for arg in list(node.args.args) + list(node.args.kwonlyargs):
                if arg.annotation is not None:
                    violations.append(f"{label}:{lineno}: arg annotation '{arg.arg}' on {node.name}")
            if node.args.vararg and node.args.vararg.annotation is not None:
                violations.append(f"{label}:{lineno}: vararg annotation on {node.name}")
            if node.args.kwarg and node.args.kwarg.annotation is not None:
                violations.append(f"{label}:{lineno}: kwarg annotation on {node.name}")

        if isinstance(node, ast.Raise) and getattr(node, "cause", None) is not None:
            violations.append(f"{label}:{lineno}: exception chaining 'raise ... from ...'")

        if isinstance(node, ast.ImportFrom):
            if node.module == "__future__":
                for alias in node.names:
                    if alias.name == "annotations":
                        violations.append(f"{label}:{lineno}: from __future__ import annotations")
            if node.module == "pathlib" or (node.module and node.module.startswith("pathlib.")):
                violations.append(f"{label}:{lineno}: forbidden import from pathlib")
            for alias in node.names:
                if alias.name in ("redirect_stdout", "redirect_stderr"):
                    violations.append(f"{label}:{lineno}: forbidden import {alias.name}")

        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pathlib" or alias.name.startswith("pathlib."):
                    violations.append(f"{label}:{lineno}: forbidden import pathlib")

        if isinstance(node, ast.Attribute):
            if (
                node.attr == "cpu_count"
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
            ):
                violations.append(f"{label}:{lineno}: forbidden os.cpu_count()")
            if node.attr in ("redirect_stdout", "redirect_stderr"):
                violations.append(f"{label}:{lineno}: forbidden {node.attr}")

        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "super" and not node.args:
                violations.append(f"{label}:{lineno}: zero-arg super()")
            if isinstance(node.func, ast.Name) and node.func.id == "print":
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        if any(ord(ch) > 127 for ch in arg.value):
                            violations.append(f"{label}:{lineno}: non-ASCII literal in print()")

    return violations


def capture_all_server_snippets() -> dict[str, str]:
    """Invoke every MCP tool wrapper with a mock _exec to collect exact kernel code."""
    captured: dict[str, str] = {}
    current_label = {"name": ""}

    async def fake_exec(code: str, timeout: float | None = None) -> dict:
        captured[current_label["name"]] = code
        return {"ok": True, "return_value": {}}

    calls = [
        ("ping", lambda: server.ping()),
        ("run_python", lambda: server.run_python("result = 1 + 1")),
        ("set_workdir", lambda: server.set_workdir("D:/work")),
        ("monitor_job_status_list", lambda: server.monitor_job_status("")),
        ("monitor_job_status_job", lambda: server.monitor_job_status("Job-1")),
        ("get_model_info_summary", lambda: server.get_model_info("Model-1", "summary")),
        ("get_model_info_full", lambda: server.get_model_info("Model-1", "full")),
        ("submit_job", lambda: server.submit_job("Job-1", "Model-1", cpus=4, domains=4, double_precision=True, blocking=True)),
        ("inspect_odb", lambda: server.inspect_odb("D:/work/Job-1.odb")),
        (
            "read_odb_field",
            lambda: server.read_odb_field(
                "D:/work/Job-1.odb",
                field="S",
                step="Step-1",
                frame_index=-1,
                component=None,
                invariant="Mises",
                region_type="el_set",
                region_name="ALL_ELS",
                instance="PART-1-1",
                offset=0,
                limit=50,
                export_csv="D:/work/out.csv",
            ),
        ),
        (
            "read_odb_history",
            lambda: server.read_odb_history(
                "D:/work/Job-1.odb",
                series="U2: Node PART-1-1.1",
                step="Step-1",
                limit_points=100,
            ),
        ),
        (
            "extract_kpis",
            lambda: server.extract_kpis(
                "D:/work/Job-1.odb",
                queries=[{"label": "maxMises", "source": "field", "field": "S", "invariant": "Mises", "reducer": "max"}],
            ),
        ),
        ("capture_viewport", lambda: server.capture_viewport("Viewport: 1", "PNG")),
        (
            "check_silent_failures",
            lambda: server.check_silent_failures(
                "D:/work/Job-1.odb",
                job_name="Job-1",
                workdir="D:/work",
                max_mises_mpa=2000.0,
                max_peeq_fraction=0.5,
                max_final_temp_c=40.0,
            ),
        ),
        ("diagnose_job", lambda: server.diagnose_job("Job-1", workdir="D:/work")),
        (
            "capture_result_contours",
            lambda: server.capture_result_contours(
                "D:/work/Job-1.odb",
                variable="S",
                invariant="Mises",
                component=None,
                step_index=-1,
                frame_index=-1,
                view="Iso",
                output_path="D:/work/contour.png",
                width=1600,
                height=1000,
            ),
        ),
        (
            "capture_result_contours_unicode_path",
            lambda: server.capture_result_contours(
                "D:/work/Job-1.odb",
                output_path="D:/work/结果云图.png",
            ),
        ),
    ]

    async def _run_all() -> None:
        with mock.patch.object(server, "_exec", side_effect=fake_exec):
            for name, fn in calls:
                current_label["name"] = name
                await fn()

    asyncio.run(_run_all())
    return captured


class TestPy27Compatibility(unittest.TestCase):
    def test_py27_modules_have_no_py3_syntax_or_apis(self) -> None:
        for path in PY27_MODULES:
            with self.subTest(module=path.name):
                src = path.read_text(encoding="utf-8")
                violations = find_py3_violations(src, str(path))
                self.assertEqual(violations, [], "\n".join(violations))

    def test_odb_helpers_py27_compatible_and_no_triple_double_quotes(self) -> None:
        helpers = server._ODB_HELPERS
        self.assertNotIn('"""', helpers)
        violations = find_py3_violations(helpers, "server._ODB_HELPERS")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_all_server_embedded_snippets_py27_compatible(self) -> None:
        snippets = capture_all_server_snippets()
        self.assertGreaterEqual(len(snippets), 16)
        for name, code in snippets.items():
            with self.subTest(snippet=name):
                violations = find_py3_violations(code, f"server.{name}")
                self.assertEqual(violations, [], "\n".join(violations))
                # Ensure no template placeholder slipped through unsubstituted.
                if name != "run_python":
                    leftover = [
                        tok for tok in PLACEHOLDER_RE.findall(code) if tok not in ALLOWED_DUNDERS
                    ]
                    self.assertEqual(leftover, [], f"{name} has unsubstituted placeholders: {leftover}")

    def test_gui_plugin_kernel_wrapper_py27_compatible(self) -> None:
        gui_path = ROOT / "abaqus_mcp_bridge" / "gui_plugin.py"
        tree = ast.parse(gui_path.read_text(encoding="utf-8"), filename=str(gui_path))
        wrapper_fn = None
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "_kernel_wrapper":
                wrapper_fn = node
                break
        self.assertIsNotNone(wrapper_fn, "_kernel_wrapper not found in gui_plugin.py")

        # Extract header + core string literals statically (gui_plugin imports abaqusGui).
        templates: dict[str, str] = {}
        for node in ast.walk(wrapper_fn):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in ("header", "core"):
                        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                            templates.setdefault(target.id, "")
                            templates[target.id] += "\n" + node.value.value

        self.assertIn("header", templates)
        self.assertIn("core", templates)
        for label, src in templates.items():
            with self.subTest(template=label):
                substituted = (
                    src.replace("__ABAQUS_MCP_CODE__", "cmVzdWx0ID0gNiAqIDc=")
                    .replace("__ABAQUS_MCP_RESPONSE__", "L3RtcC9yZXNwLmpzb24=")
                    .replace("__ABAQUS_MCP_DIAG__", "")
                )
                violations = find_py3_violations(substituted, f"gui_plugin._kernel_wrapper.{label}")
                self.assertEqual(violations, [], "\n".join(violations))

    def test_protocol_py_parses_and_is_not_imported_by_py27_modules(self) -> None:
        # protocol.py is intentionally server-side Python 3 (read-only wire helper
        # used by client.py). Agent/GUI/diagnostics implement Py2.7 equivalents.
        protocol_path = ROOT / "abaqus_mcp_bridge" / "protocol.py"
        src = protocol_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(protocol_path))
        self.assertIsInstance(tree, ast.Module)

        for path in PY27_MODULES:
            with self.subTest(module=path.name):
                mod_tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for node in ast.walk(mod_tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertNotIn("protocol", alias.name)
                    if isinstance(node, ast.ImportFrom):
                        self.assertNotIn("protocol", node.module or "")
                        for alias in node.names:
                            self.assertNotEqual(alias.name, "protocol")

    def test_no_silent_except_exception_pass_in_core_modules(self) -> None:
        for name in ("server.py", "diagnostics.py", "agent.py", "gui_plugin.py"):
            path = ROOT / "abaqus_mcp_bridge" / name
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            hits = []
            for node in ast.walk(tree):
                if isinstance(node, ast.ExceptHandler):
                    if isinstance(node.type, ast.Name) and node.type.id == "Exception":
                        if [type(s).__name__ for s in node.body] in (["Pass"], ["Continue"]):
                            hits.append(node.lineno)
            with self.subTest(module=name):
                self.assertEqual(hits, [], f"{name} still has silent except Exception: pass at lines {hits}")


if __name__ == "__main__":
    unittest.main()
