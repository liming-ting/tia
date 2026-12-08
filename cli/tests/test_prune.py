#!/usr/bin/env python3
"""Self-tests of the pruning guard rails (standard library only):  python3 tia/cli/tests/test_prune.py"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from tia_cli import prune as P  # noqa: E402


def res(selected, changed, groups=(), granularity="files"):
    return {"status": "ok", "granularity": granularity, "selected": list(selected),
            "changed": [{"path": p, "class": c} for p, c in changed], "groups": list(groups)}


class Pins(unittest.TestCase):
    def test_changed_test_file(self):
        r = res(["a.test.ts", "b.test.ts"], [("a.test.ts", "test")])
        self.assertEqual(P.pinned_and_candidates(r), (["a.test.ts"], ["b.test.ts"]))

    def test_noncode_read(self):
        g = [{"reason": "evidence", "rule": "data-read", "path": "data/x.json", "tests": ["t1.test.ts"]}]
        r = res(["t1.test.ts", "t2.test.ts"], [("data/x.json", "noncode")], g)
        self.assertEqual(P.pin_reasons(r), {"t1.test.ts": "read-noncode"})

    def test_g1_config_read(self):
        g = [{"reason": "evidence", "rule": "data-read", "path": "pkg/tsconfig.test.json", "tests": ["h.test.ts"]},
             {"reason": "safety", "rule": "tsconfig-emit", "path": "pkg/tsconfig.test.json", "tests": ["o.test.ts"]}]
        r = res(["h.test.ts", "o.test.ts"], [("pkg/tsconfig.test.json", "config")], g)
        self.assertEqual(P.pin_reasons(r), {"h.test.ts": "read-config"})  # safety groups do not pin

    def test_g2_pytest_namesake(self):
        sel = ["tests/test_linegen.py::test_a", "tests/test_linegen.py::K::test_b[1]", "tests/test_other.py::test_c",
               "tests/linegen_test.py::test_d"]
        r = res(sel, [("src/black/linegen.py", "source")], granularity="tests")
        pins, cands = P.pinned_and_candidates(r)
        self.assertEqual(pins, sorted([sel[0], sel[1], sel[3]]))
        self.assertEqual(cands, ["tests/test_other.py::test_c"])

    def test_g2_vitest_affixes_case(self):
        sel = ["src/Foo.test.ts", "src/foo.spec.tsx", "src/foo.test-d.ts", "src/__tests__/foo.mts", "src/foobar.test.ts"]
        r = res(sel, [("src/foo.ts", "source")])
        self.assertEqual(sorted(P.pin_reasons(r)), sorted(sel[:4]))

    def test_g2_generic_stem_uses_directory(self):
        sel = ["src/middleware/cors/index.test.ts", "tests/cors.test.ts", "src/middleware/etag/index.test.ts",
               "src/index.test.ts"]
        r = res(sel, [("src/middleware/cors/index.ts", "source")])
        self.assertEqual(sorted(P.pin_reasons(r)), sorted(sel[:2]))

    def test_g2_python_init(self):
        r = res(["tests/test_brain.py::t", "tests/brain/test_init.py::u"], [("astroid/brain/__init__.py", "source")],
                granularity="tests")
        self.assertEqual(P.pin_reasons(r), {"tests/test_brain.py::t": "namesake"})

    def test_g2_only_code_classes_and_selected(self):
        r = res(["tests/test_x.py::t"], [("x.cfg", "config"), ("docs/x.md", "ignored")], granularity="tests")
        self.assertEqual(P.pin_reasons(r), {})
        r = res(["tests/test_y.py::t"], [("src/x.py", "source")], granularity="tests")
        self.assertEqual(P.pin_reasons(r), {})  # namesake not selected: nothing is added

    def test_answer_cannot_drop_pinned(self):
        r = res(["src/foo.test.ts", "src/bar.test.ts"], [("src/foo.ts", "source")])
        pins, cands = P.pinned_and_candidates(r)
        self.assertEqual((pins, cands), (["src/foo.test.ts"], ["src/bar.test.ts"]))
        kept, dropped, fb = P.apply_answer({"verdict": "prune", "files": {"src/foo.test.ts": "drop"}, "others": "keep"},
                                           cands)
        self.assertEqual(kept, ["src/bar.test.ts"])  # the pinned file is not a candidate: its "drop" is ignored


if __name__ == "__main__":
    unittest.main(verbosity=1)
