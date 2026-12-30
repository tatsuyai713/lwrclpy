"""Check the pinned Jazzy interfaces without requiring a native DDS build."""

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
COMMON = ROOT / "third_party/common_interfaces"
UPSTREAM = ROOT / "third_party/ros-data-types-for-fastdds/src"
EXTRA = ROOT / "idl"


class JazzyInterfaceTests(unittest.TestCase):
    def test_message_and_service_coverage(self):
        for kind in ("msg", "srv"):
            sources = list(COMMON.glob(f"*/{kind}/*.{kind}"))
            self.assertTrue(sources, f"Missing {kind} sources. Initialize common_interfaces.")
            for source in sources:
                with self.subTest(source=source.name):
                    relative = source.relative_to(COMMON).with_suffix(".idl")
                    candidates = [relative]
                    if kind == "srv":
                        candidates.extend(
                            relative.with_name(f"{source.stem}_{part}.idl")
                            for part in ("Request", "Response")
                        )
                    files = [
                        root / path for root in (UPSTREAM, EXTRA) for path in candidates
                        if (root / path).exists()
                    ]
                    self.assertTrue(files, f"Missing IDL for {relative}")
                    idl = re.sub(r"//.*", "", "\n".join(p.read_text() for p in files))
                    source_text = re.sub(r"#.*", "", source.read_text())
                    parts = source_text.split("---")
                    suffixes = ("_Request", "_Response") if kind == "srv" else ("",)
                    self.assertEqual(len(parts), len(suffixes))
                    for suffix, part in zip(suffixes, parts):
                        name = source.stem + suffix
                        struct = re.search(rf"\bstruct\s+{name}\s*\{{([^}}]*)\}}", idl)
                        self.assertIsNotNone(struct, name)
                        fields = [
                            line.split()[1] for line in part.splitlines()
                            if line.strip() and "=" not in line.replace("<=", "")
                        ]
                        members = re.findall(r"(\w+)\s*(?:\[\d+\])?\s*;", struct[1])
                        # IDL keywords may be escaped (e.g. _map or map_).
                        self.assertEqual(
                            [member.strip("_") for member in members],
                            fields or ["structure_needs_at_least_one_member"],
                            name,
                        )

    def test_extra_idl_dependencies(self):
        for path in EXTRA.rglob("*.idl"):
            relative = path.relative_to(EXTRA)
            self.assertFalse((UPSTREAM / relative).exists(), f"Redundant IDL {relative}")
            for include in re.findall(r'#include "([^"]+)"', path.read_text()):
                self.assertTrue(any((root / include).is_file() for root in (UPSTREAM, EXTRA)), include)
