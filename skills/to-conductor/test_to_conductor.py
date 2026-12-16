#!/usr/bin/env python3
"""Fast checks for /to-conductor: the stub, and a two-run dry run through programme.py."""
import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path

SK = Path(__file__).resolve().parent.parent
PROG = SK / "conductor" / "assets" / "programme.py"


def prog(root, *args):
    return subprocess.run([sys.executable, str(PROG), "--root", root, *args], capture_output=True, text=True)


class T(unittest.TestCase):
    def test_stub_loads_the_planner(self):
        stub = (SK / "to-driver" / "SKILL.md").read_text()
        self.assertIn("to-conductor/SKILL.md", stub)
        self.assertLess(len(stub), 1500)  # a stub, no steps of its own
        full = (SK / "to-conductor" / "SKILL.md").read_text()
        self.assertIn("### 7. Sequence", full)
        self.assertNotIn("This is a conductor, not", full)
        self.assertIn("/conductor <programme-id>", full)
        for gate in ("The grilling.", "The ticket breakdown.", "/merge all"):
            self.assertIn(gate, full)
        self.assertNotIn("/Users/", full)

    def test_two_run_plan_validates(self):
        with tempfile.TemporaryDirectory() as d:
            plan = {"label": "demo", "land_order": ["a", "b"], "gates": [],
                    "runs": [{"id": "a", "repo": "/x", "default_ref": "main", "tickets": ["1"], "touches": ["m.sql"]},
                             {"id": "b", "repo": "/x", "default_ref": "main", "tickets": ["2"],
                              "depends_on": ["a"], "touches": ["m.sql"]}]}
            pf = os.path.join(d, "plan.json")
            json.dump(plan, open(pf, "w"))
            r = prog(d, "init", "demo-1", "--from", pf)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(prog(d, "validate", "demo-1").returncode, 0)
            self.assertEqual(json.load(open(os.path.join(d, "demo-1", "programme.json")))["status"], "planned")
            plan["runs"][0]["repo"] = "x"  # a relative repo is refused: the loop has no cwd
            json.dump(plan, open(pf, "w"))
            self.assertNotEqual(prog(d, "init", "demo-r", "--from", pf).returncode, 0)
            plan["runs"][0]["repo"] = "/x"
            plan["gates"] = [{"id": "g", "after": ["a"], "before": ["b"], "brief": "/abs/g.md"}]
            json.dump(plan, open(pf, "w"))  # a gate brief that is not built .html is refused
            self.assertNotEqual(prog(d, "init", "demo-g", "--from", pf).returncode, 0)
            plan["gates"][0]["brief"] = "/abs/g.html"
            json.dump(plan, open(pf, "w"))
            self.assertEqual(prog(d, "init", "demo-h", "--from", pf).returncode, 0)
            plan["gates"] = []
            self.assertEqual(prog(d, "set", "demo-h", "programme", "stopped").returncode, 0)  # retire a planned one
            plan["land_order"] = ["b", "a"]  # a dependent landing first is refused
            json.dump(plan, open(pf, "w"))
            self.assertNotEqual(prog(d, "init", "demo-2", "--from", pf).returncode, 0)


if __name__ == "__main__":
    unittest.main()
