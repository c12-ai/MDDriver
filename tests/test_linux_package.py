"""The Linux offline packager picks the right wheels from uv.lock."""

import importlib.util
import sys
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("linux_package", ROOT / "deploy/linux/package.py")
assert spec is not None and spec.loader is not None
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package  # dataclasses look the module up by name
spec.loader.exec_module(package)


class LockedWheelTests(unittest.TestCase):
    def setUp(self):
        self.lock = tomllib.loads((ROOT / "uv.lock").read_text())
        self.wheels = package.select_locked_wheels(self.lock, ("x86_64", "aarch64"))
        self.names = [wheel.filename for wheel in self.wheels]

    def test_every_runtime_dependency_is_bundled_with_a_hash(self):
        for prefix in (
            "pymodbus-", "fastapi-", "uvicorn-", "starlette-", "pydantic-", "anyio-", "h11-", "click-", "idna-",
            "typing_extensions-", "typing_inspection-", "annotated_types-", "annotated_doc-", "opentelemetry_api-",
        ):  # fmt: skip
            self.assertEqual(sum(name.startswith(prefix) for name in self.names), 1, prefix)
        self.assertTrue(all(wheel.sha256 and wheel.url for wheel in self.wheels))
        self.assertEqual(len(self.names), len(set(self.names)))

    def test_compiled_wheels_exist_for_both_architectures(self):
        for prefix in ("pydantic_core-", "numpy-", "opencv_python_headless-"):
            for arch in ("x86_64", "aarch64"):
                matches = [n for n in self.names if n.startswith(prefix) and n.endswith(f"_{arch}.whl")]
                self.assertTrue(matches, (prefix, arch))
        self.assertFalse([n for n in self.names if n.startswith("numpy-2.4.6")])  # that pin is for Python < 3.12
        self.assertTrue(any("numpy-2.5.5" in n for n in self.names))

    def test_oldest_glibc_build_is_preferred(self):
        opencv = [n for n in self.names if n.startswith("opencv_python_headless-")]
        self.assertEqual(len(opencv), 2)
        self.assertTrue(all("manylinux2014" in n for n in opencv), opencv)

    def test_one_architecture_selects_only_its_wheels(self):
        only = package.select_locked_wheels(self.lock, ("aarch64",))
        self.assertFalse([w.filename for w in only if w.filename.endswith("_x86_64.whl")])


if __name__ == "__main__":
    unittest.main()
