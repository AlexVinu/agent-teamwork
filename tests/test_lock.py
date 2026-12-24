import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

CHECK = runpy.run_path(str(Path(__file__).with_name("check_lock.py")))
REQUIREMENTS = CHECK["requirements"]
VERIFY = CHECK["verify"]
INTEL = CHECK["INTEL"]
ARM = "aarch64-apple-darwin"


def wheel(abi, digest):
    return {"url": f"https://example.invalid/lib-1.0-{abi}-abi3-macosx_11_0_arm64.whl",
            "hashes": {"sha256": digest}}


def lock(*packages):
    return {"lock-version": "1.0", "created-by": "fixture", "packages": list(packages)}


class Resolution(unittest.TestCase):
    def setUp(self):
        self.approved, self.other = "a" * 64, "b" * 64
        self.pins = REQUIREMENTS(f"lib==1.0 --hash=sha256:{self.approved}", locked=True)
        self.row = {"name": "lib", "version": "1.0",
                    "wheels": [wheel("cp39", self.other), wheel("cp311", self.approved)]}

    def test_selected_file_must_be_reviewed_even_when_an_alternative_matches(self):
        self.assertEqual(VERIFY(lock(self.row), self.pins, ARM, 11, {}), {"lib": self.approved})
        self.row["wheels"] = [wheel("cp39", self.approved), wheel("cp311", self.other)]
        with self.assertRaisesRegex(ValueError, "Unreviewed artifact"):
            VERIFY(lock(self.row), self.pins, ARM, 11, {})

    def test_platform_markers_missing_and_replaced_version(self):
        self.pins.update(REQUIREMENTS(
            f"extra==2.0 ; sys_platform == 'win32' --hash=sha256:{self.other}", locked=True))
        self.assertEqual(set(VERIFY(lock(self.row), self.pins, ARM, 13, {})), {"lib"})
        with self.assertRaisesRegex(ValueError, "missing pins"):
            VERIFY(lock(), self.pins, ARM, 13, {})
        self.row.update(version="1.1")
        for item in self.row["wheels"]:
            item["url"] = item["url"].replace("lib-1.0", "lib-1.1")
        with self.assertRaisesRegex(ValueError, "Unexpected resolution"):
            VERIFY(lock(self.row), self.pins, ARM, 13, {})

    def test_intel_source_needs_its_own_hash(self):
        pins = REQUIREMENTS(
            f"lib==1.0 ; sys_platform != 'darwin' --hash=sha256:{self.approved}", locked=True)
        archive = {"url": "https://example.invalid/lib-1.0.tar.gz", "hashes": {"sha256": self.other}}
        data = lock({"name": "lib", "version": "1.0", "archive": archive})
        result = VERIFY(data, pins, INTEL, 12, {"lib": self.other})
        self.assertEqual(result, {"lib": self.other})
        for sources in ({}, {"lib": self.approved}):
            with self.subTest(sources=bool(sources)), self.assertRaises(ValueError):
                VERIFY(data, pins, INTEL, 12, sources)

    def test_direct_inputs_are_pins_only(self):
        for line in ("lib", "lib>=1", "lib==1\nlib==2", "lib @ https://example.invalid/x.whl",
                     "lib[optional]==1", "--index-url https://example.invalid"):
            with self.subTest(spec=line), self.assertRaises(ValueError):
                REQUIREMENTS(line, locked=False)
        with self.assertRaises(ValueError):
            REQUIREMENTS("lib==1", locked=True)

    def test_second_pass_cannot_change_even_to_another_approved_file(self):
        pins = {**self.pins}
        pins["lib"][1].add(self.other)
        results = [{"lib": self.approved}, {"lib": self.other}]
        resolve = CHECK["resolve"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "requirements.in").write_text("lib==1.0\n")
            for name in ("caio", "cryptography"):
                pins.update(REQUIREMENTS(f"{name}==1 --hash=sha256:{self.approved}", locked=True))
            with (
                patch.dict(resolve.__globals__, {
                    "ROOT": root, "PLATFORMS": {ARM: ("darwin", "arm64", 14)},
                    "AUDIT": {"pinned": lambda *_: self.approved},
                    "verify": Mock(side_effect=results),
                }),
                patch("subprocess.check_output", return_value=b"") as uv,
            ):
                with self.assertRaisesRegex(ValueError, "second pass"):
                    resolve(Path("uv"), root, root, "", pins)
                self.assertIn("--no-build", uv.call_args.args[0])
                self.assertIn("--offline", uv.call_args.args[0])
