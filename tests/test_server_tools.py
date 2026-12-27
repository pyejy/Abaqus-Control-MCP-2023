"""Offline unit tests for FastMCP tool registration, Tier 2/3 tools, and diagnostics.

No live Abaqus/CAE session is required: ``_exec`` is mocked to inspect and
optionally execute generated kernel snippets against lightweight fake ODB/session
modules and realistic temporary solver log files.
"""

import asyncio
import base64
import inspect
import math
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from abaqus_mcp_bridge import diagnostics as dg  # noqa: E402
from abaqus_mcp_bridge import server  # noqa: E402

EXPECTED_TOOLS = {
    # Original 11
    "ping",
    "run_python",
    "set_workdir",
    "monitor_job_status",
    "get_model_info",
    "submit_job",
    "inspect_odb",
    "read_odb_field",
    "read_odb_history",
    "extract_kpis",
    "capture_viewport",
    # New 3 (Tier 2/3)
    "check_silent_failures",
    "diagnose_job",
    "capture_result_contours",
}


def _exec_snippet_locally(code: str, modules: dict[str, types.ModuleType] | None = None) -> dict:
    """Execute a generated kernel snippet in an isolated namespace with mock modules."""
    ns: dict = {"__name__": "__test_kernel__"}
    with mock.patch.dict(sys.modules, modules or {}):
        exec(compile(code, "<test-kernel>", "exec"), ns, ns)
    return ns.get("result", {})


class _FakeFieldValue:
    def __init__(self, data, mises=None, magnitude=None, node_label=None, element_label=None):
        self.data = data
        self.mises = mises
        self.magnitude = magnitude
        if node_label is not None:
            self.nodeLabel = node_label
        if element_label is not None:
            self.elementLabel = element_label


class _FakeFieldOutput:
    def __init__(self, values, position="INTEGRATION_POINT"):
        self.values = values
        self.position = position


class _FakeFrame:
    def __init__(self, frame_value, field_outputs):
        self.frameValue = frame_value
        self.fieldOutputs = field_outputs


class _FakeStep:
    def __init__(self, time_period, frames):
        self.timePeriod = time_period
        self.frames = frames


class _FakeNode:
    def __init__(self, coords):
        self.coordinates = coords


class _FakeInstance:
    def __init__(self, nodes):
        self.nodes = nodes


class _FakeRootAssembly:
    def __init__(self, instances):
        self.instances = instances


class _FakeOdb:
    def __init__(self, steps, nodes=None):
        self.steps = steps
        self.rootAssembly = _FakeRootAssembly(
            {"PART-1-1": _FakeInstance(nodes or [_FakeNode((0, 0, 0)), _FakeNode((100, 10, 10))])}
        )
        self.closed = False

    def close(self):
        self.closed = True


def _make_odb_access_module(odb_obj: _FakeOdb) -> types.ModuleType:
    mod = types.ModuleType("odbAccess")
    mod.openOdb = lambda path, readOnly=True: odb_obj  # noqa: N803
    return mod


class TestToolRegistration(unittest.TestCase):
    def test_all_14_tools_registered_in_fastmcp(self) -> None:
        tools = asyncio.run(server.mcp.list_tools())
        names = {t.name for t in tools}
        self.assertEqual(names, EXPECTED_TOOLS)
        self.assertEqual(len(tools), 14)

    def test_new_tool_signatures(self) -> None:
        sf_params = inspect.signature(server.check_silent_failures).parameters
        for name in (
            "odb_path",
            "job_name",
            "workdir",
            "max_mises_mpa",
            "max_peeq_fraction",
            "max_final_temp_c",
        ):
            self.assertIn(name, sf_params)
        self.assertEqual(sf_params["max_mises_mpa"].default, 2000.0)
        self.assertEqual(sf_params["max_peeq_fraction"].default, 0.5)
        self.assertEqual(sf_params["max_final_temp_c"].default, 40.0)

        dj_params = inspect.signature(server.diagnose_job).parameters
        self.assertIn("job_name", dj_params)
        self.assertIn("workdir", dj_params)

        cc_params = inspect.signature(server.capture_result_contours).parameters
        for name, default in (
            ("variable", "S"),
            ("invariant", "Mises"),
            ("component", None),
            ("step_index", -1),
            ("frame_index", -1),
            ("view", "Iso"),
            ("output_path", None),
            ("width", 1600),
            ("height", 1000),
        ):
            self.assertIn(name, cc_params)
            self.assertEqual(cc_params[name].default, default)


class TestDiagnoseJob(unittest.TestCase):
    def _run_diagnose(self, job_name: str, workdir: str) -> dict:
        captured = {}

        async def fake_exec(code: str, timeout: float | None = None) -> dict:
            captured["code"] = code
            return {"ok": True, "return_value": _exec_snippet_locally(code)}

        with mock.patch.object(server, "_exec", side_effect=fake_exec):
            resp = asyncio.run(server.diagnose_job(job_name, workdir=workdir))
        self.assertTrue(resp["ok"])
        return resp["return_value"]

    def test_empty_job_name_raises(self) -> None:
        with self.assertRaises(ValueError):
            asyncio.run(server.diagnose_job("   "))

    def test_completed_clean_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Beam.sta").write_text(
                "Abaqus/Standard 2023\n"
                " 1   1  1  0  1  1  1.0  1.0  1.0\n"
                " THE ANALYSIS HAS COMPLETED SUCCESSFULLY\n",
                encoding="utf-8",
            )
            res = self._run_diagnose("Beam", tmp)
            self.assertTrue(res["success"])
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["sta_status"], "completed")
            self.assertEqual(res["findings"], [])
            self.assertIn("Beam.sta", res["files_found"])

    def test_detects_all_failure_categories_and_stale_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "FailJob.lck").write_text("locked\n", encoding="utf-8")
            (p / "FailJob.sta").write_text(
                " 1  1  1  0  5  5  0.1  0.1  0.01\n"
                " THE ANALYSIS HAS NOT BEEN COMPLETED\n",
                encoding="utf-8",
            )
            (p / "FailJob.msg").write_text(
                "***WARNING: NEGATIVE EIGENVALUE DETECTED 1 TIMES\n"
                "***WARNING: ZERO PIVOT AT NODE 42 DOF 3\n"
                "***WARNING: ELEMENT 7 INSTANCE PART-1-1 IS EXCESSIVELY DISTORTED\n"
                "***ERROR: TIME INCREMENT REQUIRED IS LESS THAN THE MINIMUM SPECIFIED\n"
                "***ERROR: TOO MANY ATTEMPTS MADE FOR THIS INCREMENT\n"
                "***ERROR: SOME UNCLASSIFIED SOLVER FAILURE\n",
                encoding="utf-8",
            )
            (p / "FailJob.dat").write_text(
                "***ERROR: USER SUBROUTINE UMAT IS MISSING\n"
                "***ERROR: OUT OF MEMORY DURING FACTORIZATION\n",
                encoding="utf-8",
            )
            (p / "FailJob.log").write_text(
                "FLEXnet Licensing error: -15,570\n"
                "Problem during compilation - ifort error #5082\n"
                "LINK : fatal error LNK1104: cannot open file\n",
                encoding="utf-8",
            )

            res = self._run_diagnose("FailJob", tmp)
            self.assertTrue(res["success"])
            self.assertEqual(res["status"], "fail")
            self.assertEqual(res["sta_status"], "failed")
            cats = {f["category"]: f for f in res["findings"]}
            expected = {
                "stale_lock",
                "negative_eigenvalues",
                "zero_pivot_singularity",
                "excessive_distortion",
                "convergence_cutbacks",
                "missing_user_subroutine",
                "memory_disk_error",
                "license_error",
                "fortran_compile_error",
                "generic_error",
            }
            self.assertTrue(expected.issubset(set(cats.keys())), f"Missing: {expected - set(cats.keys())}")
            for cat in expected:
                self.assertTrue(cats[cat]["hint"], f"Empty hint for {cat}")
                self.assertGreaterEqual(cats[cat]["count"], 1)


class TestCheckSilentFailures(unittest.TestCase):
    def _run_audit(self, odb: _FakeOdb, odb_path: str, **kwargs) -> dict:
        fake_mod = _make_odb_access_module(odb)

        async def fake_exec(code: str, timeout: float | None = None) -> dict:
            return {"ok": True, "return_value": _exec_snippet_locally(code, {"odbAccess": fake_mod})}

        with mock.patch.object(server, "_exec", side_effect=fake_exec):
            resp = asyncio.run(server.check_silent_failures(odb_path, **kwargs))
        self.assertTrue(resp["ok"])
        return resp["return_value"]

    def test_healthy_run_returns_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Good.sta").write_text(
                "THE ANALYSIS HAS COMPLETED SUCCESSFULLY\n", encoding="utf-8"
            )
            odb = _FakeOdb(
                {
                    "Step-1": _FakeStep(
                        1.0,
                        [
                            _FakeFrame(
                                1.0,
                                {
                                    "S": _FakeFieldOutput([_FakeFieldValue((100.0, 20.0, 0.0), mises=120.0)]),
                                    "U": _FakeFieldOutput([_FakeFieldValue((0.1, -0.2, 0.0), magnitude=0.2236)], "NODAL"),
                                    "PEEQ": _FakeFieldOutput([_FakeFieldValue(0.0), _FakeFieldValue(0.0)]),
                                    "NT11": _FakeFieldOutput([_FakeFieldValue(25.0)], "NODAL"),
                                },
                            )
                        ],
                    )
                }
            )
            res = self._run_audit(odb, os.path.join(tmp, "Good.odb"), job_name="Good", workdir=tmp)
            self.assertTrue(odb.closed)
            self.assertTrue(res["success"])
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["counts"]["fail"], 0)
            self.assertEqual(res["counts"]["warn"], 0)

    def test_warns_on_extreme_mises_peeq_temp_zero_u_and_cutbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            msg_lines = ["***WARNING: minor issue\n"] * 25 + ["INCREMENT 1 ATTEMPT 2\n"] * 6
            (Path(tmp) / "Warn.msg").write_text("".join(msg_lines), encoding="utf-8")
            odb = _FakeOdb(
                {
                    "Step-1": _FakeStep(
                        1.0,
                        [
                            _FakeFrame(
                                1.0,
                                {
                                    "S": _FakeFieldOutput([_FakeFieldValue((3000.0,), mises=3000.0)]),
                                    "U": _FakeFieldOutput([_FakeFieldValue((0.0, 0.0, 0.0), magnitude=0.0)], "NODAL"),
                                    "PEEQ": _FakeFieldOutput([_FakeFieldValue(0.01), _FakeFieldValue(0.02)]),
                                    "NT11": _FakeFieldOutput([_FakeFieldValue(180.0)], "NODAL"),
                                },
                            )
                        ],
                    )
                }
            )
            res = self._run_audit(odb, os.path.join(tmp, "Warn.odb"), job_name="Warn", workdir=tmp)
            self.assertEqual(res["status"], "warn")
            by_name = {c["name"]: c for c in res["checks"]}
            self.assertEqual(by_name["zero_fields"]["status"], "warn")
            self.assertEqual(by_name["extreme_mises"]["status"], "warn")
            self.assertEqual(by_name["peeq_yield_fraction"]["status"], "warn")
            self.assertEqual(by_name["thermal_residual_temp"]["status"], "warn")
            self.assertEqual(by_name["solver_cutbacks_warnings"]["status"], "warn")

    def test_fails_on_nan_and_incomplete_step(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Bad.dat").write_text("***ERROR: BAD ELEMENT\n", encoding="utf-8")
            odb = _FakeOdb(
                {
                    "Step-1": _FakeStep(
                        1.0,
                        [
                            _FakeFrame(
                                0.4,
                                {
                                    "S": _FakeFieldOutput([_FakeFieldValue((math.nan,), mises=math.nan)]),
                                    "U": _FakeFieldOutput([_FakeFieldValue((math.inf, 0.0, 0.0))], "NODAL"),
                                },
                            )
                        ],
                    )
                }
            )
            res = self._run_audit(odb, os.path.join(tmp, "Bad.odb"), job_name="Bad", workdir=tmp)
            self.assertEqual(res["status"], "fail")
            by_name = {c["name"]: c for c in res["checks"]}
            self.assertEqual(by_name["step_completion"]["status"], "fail")
            self.assertEqual(by_name["nan_or_inf_fields"]["status"], "fail")
            self.assertEqual(by_name["dat_diagnostics"]["status"], "fail")


class TestCaptureResultContours(unittest.TestCase):
    def _make_fake_abaqus(self, png_bytes: bytes = b"\x89PNG\r\n\x1a\nFAKE"):
        calls = {"setFrame": [], "setPrimaryVariable": [], "restore": 0, "printToFile": []}

        class _FakeDisplay:
            def setValues(self, **kwargs):
                calls["plotState"] = kwargs

        class _FakeOdbDisplay:
            def __init__(self):
                self.display = _FakeDisplay()

            def setFrame(self, **kwargs):
                calls["setFrame"].append(kwargs)

            def setPrimaryVariable(self, **kwargs):
                calls["setPrimaryVariable"].append(kwargs)

        class _FakeView:
            def setValues(self, v):
                calls["view"] = v

            def fitView(self):
                calls["fitView"] = True

        class _FakeViewport:
            def __init__(self):
                self.odbDisplay = _FakeOdbDisplay()
                self.view = _FakeView()

            def setValues(self, **kwargs):
                calls["displayedObject"] = kwargs.get("displayedObject")

            def restore(self):
                calls["restore"] += 1

        class _FakePngOpts:
            def setValues(self, **kwargs):
                calls["pngOptions"] = kwargs

        fake_odb = _FakeOdb(
            {
                "Step-1": _FakeStep(
                    1.0,
                    [
                        _FakeFrame(0.0, {"S": _FakeFieldOutput([], "INTEGRATION_POINT")}),
                        _FakeFrame(1.0, {"S": _FakeFieldOutput([], "INTEGRATION_POINT")}),
                    ],
                )
            }
        )

        class _FakeSession:
            currentViewportName = "Viewport: 1"
            viewports = {"Viewport: 1": _FakeViewport()}
            views = {"Iso": "ISO_VIEW", "Front": "FRONT_VIEW"}
            odbs = {}
            pngOptions = _FakePngOpts()

            @staticmethod
            def openOdb(name, readOnly=True):  # noqa: N803
                return fake_odb

            @staticmethod
            def printToFile(fileName, format, canvasObjects):  # noqa: N803
                calls["printToFile"].append(fileName)
                Path(fileName + ".png").write_bytes(png_bytes)

        abaqus_mod = types.ModuleType("abaqus")
        abaqus_mod.session = _FakeSession()
        const_mod = types.ModuleType("abaqusConstants")
        const_mod.CONTOURS_ON_DEF = "CONTOURS_ON_DEF"
        const_mod.INVARIANT = "INVARIANT"
        const_mod.COMPONENT = "COMPONENT"
        const_mod.INTEGRATION_POINT = "INTEGRATION_POINT"
        const_mod.NODAL = "NODAL"
        const_mod.PNG = "PNG"
        return {"abaqus": abaqus_mod, "abaqusConstants": const_mod}, calls

    def test_contour_export_sets_frame_variable_restore_and_base64(self) -> None:
        png = b"\x89PNG\r\n\x1a\nCONTOUR"
        mods, calls = self._make_fake_abaqus(png)
        with tempfile.TemporaryDirectory() as tmp:
            out_file = os.path.join(tmp, "mises.png")

            async def fake_exec(code: str, timeout: float | None = None) -> dict:
                return {"ok": True, "return_value": _exec_snippet_locally(code, mods)}

            with mock.patch.object(server, "_exec", side_effect=fake_exec):
                resp = asyncio.run(
                    server.capture_result_contours(
                        "D:/work/Job-1.odb",
                        variable="S",
                        invariant="Mises",
                        step_index=-1,
                        frame_index=-1,
                        view="Iso",
                        output_path=out_file,
                        width=1280,
                        height=720,
                    )
                )
            res = resp["return_value"]
            self.assertTrue(res["success"])
            self.assertEqual(res["step_index"], 0)
            self.assertEqual(res["frame_index"], 1)
            self.assertEqual(calls["setFrame"], [{"step": 0, "frame": 1}])
            self.assertEqual(calls["setPrimaryVariable"][0]["refinement"], ("INVARIANT", "Mises"))
            self.assertEqual(calls["restore"], 1)
            # Trailing .png stripped before printToFile so Abaqus does not write .png.png
            self.assertEqual(calls["printToFile"], [out_file[:-4]])
            self.assertEqual(res["output_path"], out_file)
            self.assertFalse(res["ascii_safe_fallback"])
            self.assertEqual(base64.b64decode(res["image_base64"]), png)

    def test_unicode_output_path_falls_back_to_ascii_temp(self) -> None:
        mods, calls = self._make_fake_abaqus()

        async def fake_exec(code: str, timeout: float | None = None) -> dict:
            return {"ok": True, "return_value": _exec_snippet_locally(code, mods)}

        with mock.patch.object(server, "_exec", side_effect=fake_exec):
            resp = asyncio.run(
                server.capture_result_contours(
                    "D:/work/Job-1.odb",
                    output_path="D:/输出/应力云图.png",
                )
            )
        res = resp["return_value"]
        try:
            self.assertTrue(res["success"])
            self.assertTrue(res["ascii_safe_fallback"])
            self.assertTrue(all(ord(ch) < 128 for ch in res["output_path"]))
            self.assertTrue(os.path.exists(res["output_path"]))
        finally:
            if os.path.exists(res.get("output_path", "")):
                os.unlink(res["output_path"])


class TestDiagnosticsSafeReturnValue(unittest.TestCase):
    def test_small_scalar_and_list_pass_through(self) -> None:
        self.assertEqual(dg.safe_return_value(42), 42)
        small = [1, 2, 3]
        self.assertEqual(dg.safe_return_value(small), small)

    def test_large_list_and_tuple_are_truncated(self) -> None:
        big_list = list(range(25000))
        out = dg.safe_return_value(big_list)
        self.assertTrue(out["__truncated__"])
        self.assertEqual(out["kind"], "list")
        self.assertEqual(out["total"], 25000)
        self.assertLessEqual(out["returned"], 200)
        self.assertEqual(out["returned"] + out["dropped"], 25000)

        big_tuple = tuple(range(25000))
        out_t = dg.safe_return_value(big_tuple)
        self.assertTrue(out_t["__truncated__"])
        self.assertEqual(out_t["kind"], "tuple")

    def test_large_dict_is_flagged_with_preview(self) -> None:
        big_dict = {f"k{i}": "x" * 20 for i in range(3000)}
        out = dg.safe_return_value(big_dict)
        self.assertTrue(out["__truncated__"])
        self.assertEqual(out["kind"], "dict")
        self.assertIn("preview", out)

    def test_unserializable_object_uses_repr_type_envelope(self) -> None:
        class _Opaque:
            pass

        out = dg.safe_return_value(_Opaque())
        self.assertIn("repr", out)
        self.assertIn("type", out)
        self.assertEqual(len(out), 2)


if __name__ == "__main__":
    unittest.main()
