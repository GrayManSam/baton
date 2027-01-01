import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import hooks, offload  # noqa: E402


def cfg(host="box", **kw):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "offload.json"
        p.write_text(json.dumps({"host": host, **kw}))
        return offload.load_config(p)


class Isolated(unittest.TestCase):
    """Keep logs and caches out of the real home."""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self._tmp.name, "XDG_CACHE_HOME": self._tmp.name})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()


class Classify(Isolated):
    def test_heavy_commands(self):
        c = cfg()
        for cmd in ["npm run build", "npm test", "npm ci", "pnpm install", "cd apps/site && npx playwright test",
                    "pnpm run test:e2e", "npx tsc --noEmit", "vite build", "astro check", "npx lhci autorun",
                    "storybook build", "pytest -q", "pytest -n 8", "uv sync", "pip install -r requirements.txt",
                    "jupyter nbconvert --to html --execute a.ipynb", "cargo clippy", "go test ./...",
                    "cmake --build build", "make -j8", "ninja -C out", "west build -b x app", "west twister -T t",
                    "idf.py build", "kicad-cli sch erc main.kicad_sch", "kicad-cli pcb drc b.kicad_pcb",
                    "ngspice -b sim.cir", "blender -b -P r.py", "openscad -o a.stl a.scad",
                    "python3 cad/container.py 1CC", "freecadcmd x.py", "usdrecord s.usd o.png", "ffmpeg -i a b",
                    "magick montage a b c", "ccx job", "gmsh -3 m.geo", "python -m twin run",
                    "ogr2ogr -f GPKG o.gpkg i.shp", "tippecanoe -o t.mbtiles x.geojson", "docker build .",
                    "docker compose up -d", "git status && npm test",
                    "cat > a.txt <<EOF\nhello\nEOF\nnpm run build", "ls\nnpm test"]:
            self.assertTrue(offload.is_heavy(cmd, c), cmd)

    def test_light_commands(self):
        c = cfg()
        for cmd in ["git status", "ls", "rg foo", "npm --version", "pytest tests/test_a.py::test_one", "make -n",
                    "baton offload run -- npm test", "ssh box npm test", "remote-run -- npm test",
                    "cad-remote 1CC --look cad", "BATON_OFFLOAD=0 npm test", "cat package.json", "node --help",
                    "npx vitest run src/a.test.ts", "npx lighthouse http://localhost:4321",
                    "python3 - <<'E'\nprint('make -j8 && npm test')\nE\necho done",
                    "BATON_OFFLOAD=0 git status && npm test","eslint src/a.ts", "cswap list", "baton watch --once"]:
            self.assertFalse(offload.is_heavy(cmd, c), cmd)

    def test_config_adds_patterns(self):
        c = cfg(heavy=[r"\bmytool\b"], light=[r"\bnpm test\b"])
        self.assertTrue(offload.is_heavy("mytool go", c))
        self.assertFalse(offload.is_heavy("npm test", c))

    def test_missing_config_is_off(self):
        c = offload.load_config(Path("/nonexistent/offload.json"))
        self.assertEqual(c["host"], "")


class Hook(Isolated):
    def ev(self, cmd, tool="Bash"):
        return {"tool_name": tool, "tool_input": {"command": cmd}}

    def test_denies_heavy_with_exact_command(self):
        out = offload.hook_decision(self.ev("npm run build"), cfg(), reach=lambda h: True)
        h = out["hookSpecificOutput"]
        self.assertEqual(h["permissionDecision"], "deny")
        self.assertIn("baton offload run -- bash -c 'npm run build'", h["permissionDecisionReason"])
        self.assertNotIn("updatedInput", h, "never rewrites or auto-approves")

    def test_lets_through(self):
        up = lambda h: True
        self.assertIsNone(offload.hook_decision(self.ev("git status"), cfg(), reach=up))
        self.assertIsNone(offload.hook_decision(self.ev("npm test", tool="Read"), cfg(), reach=up))
        self.assertIsNone(offload.hook_decision(self.ev("npm test"), cfg(host=""), reach=up))
        self.assertIsNone(offload.hook_decision(self.ev("npm test"), cfg(), reach=lambda h: False),
                          "host down: run locally rather than block")
        self.assertIsNone(offload.hook_decision(self.ev("baton offload run -- npm test"), cfg(), reach=up))


class Run(Isolated):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = Path(self.tmp.name) / "proj"
        self.cwd.mkdir()
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()
        super().tearDown()

    def runner(self, rcs):
        it = iter(rcs)
        def r(cmd, cwd=None):
            self.calls.append(cmd)
            return next(it, 0)
        return r

    def test_plan_order_and_results_back_even_on_failure(self):
        with mock.patch.object(offload, "reachable", return_value=True):
            rc = offload.run(["npm", "test"], back=["out"], cfg=cfg(), cwd=self.cwd, runner=self.runner([0, 0, 3, 0]))
        self.assertEqual(rc, 3)
        self.assertEqual([c[0] for c in self.calls], ["ssh", "rsync", "ssh", "rsync"])
        self.assertIn("--exclude", self.calls[1])
        self.assertIn("npm ci", self.calls[2][2])
        self.assertIn("'npm test'", self.calls[2][2])
        self.assertTrue(self.calls[3][2].endswith("/out/"))

    def test_unreachable_runs_locally(self):
        with mock.patch.object(offload, "reachable", return_value=False):
            rc = offload.run(["npm", "test"], cfg=cfg(), cwd=self.cwd, runner=self.runner([0]))
        self.assertEqual((rc, self.calls), (0, [["npm", "test"]]))

    def test_sync_failure_runs_locally(self):
        with mock.patch.object(offload, "reachable", return_value=True):
            offload.run(["npm", "test"], cfg=cfg(), cwd=self.cwd, runner=self.runner([0, 23, 0]))
        self.assertEqual(self.calls[-1], ["npm", "test"])

    def test_reachability_is_cached(self):
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": self.tmp.name}), \
             mock.patch.object(offload.subprocess, "run") as sp:
            sp.return_value.returncode = 0
            self.assertTrue(offload.reachable("box", now=1000))
            self.assertTrue(offload.reachable("box", now=1030))
            self.assertEqual(sp.call_count, 1)
            offload.reachable("box", now=1100)
            self.assertEqual(sp.call_count, 2)


class RepoAndLog(Isolated):
    def test_repo_file_overrides(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            (repo / ".git").mkdir(parents=True)
            (repo / "sub").mkdir()
            (repo / ".baton-offload.json").write_text(json.dumps({"light": [r"\bnpm test\b"], "heavy": [r"\bsimrun\b"]}))
            user = Path(d) / "user.json"
            user.write_text(json.dumps({"host": "box"}))
            c = offload.load_config(user, cwd=repo / "sub")
            self.assertFalse(offload.is_heavy("npm test", c))
            self.assertTrue(offload.is_heavy("simrun x", c))
            self.assertTrue(c["repo_file"].endswith(".baton-offload.json"))
            off = offload.load_config(user, cwd=Path(d))   # outside the repo: defaults
            self.assertTrue(offload.is_heavy("npm test", off))

    def test_repo_can_disable(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".git").mkdir()
            (Path(d) / ".baton-offload.json").write_text('{"enabled": false}')
            user = Path(d) / "user.json"
            user.write_text('{"host": "box"}')
            c = offload.load_config(user, cwd=Path(d))
            ev = {"tool_name": "Bash", "tool_input": {"command": "npm test"}}
            self.assertIsNone(offload.hook_decision(ev, c, reach=lambda h: True))

    def test_decisions_are_logged(self):
        ev = {"tool_name": "Bash", "tool_input": {"command": "npm run build"}, "cwd": "/w"}
        offload.hook_decision(ev, cfg(), reach=lambda h: True)
        offload.hook_decision(ev, cfg(), reach=lambda h: False)
        offload.hook_decision({"tool_name": "Bash", "tool_input": {"command": "git log"}}, cfg(), reach=lambda h: True)
        recs = [json.loads(x) for x in offload.log_path().read_text().splitlines()]
        self.assertEqual([r["decision"] for r in recs], ["offload", "local"], "light commands are not logged")
        self.assertEqual(recs[1]["reason"], "host unreachable")

    def test_split_run_args(self):
        self.assertEqual(offload.split_run_args(["--back", "out", "--host", "h", "--", "bash", "-c", "x"]),
                         ("h", ["out"], ["bash", "-c", "x"]))
        self.assertEqual(offload.split_run_args(["npm", "test", "--back", "x"]), (None, [], ["npm", "test", "--back", "x"]))


class Install(unittest.TestCase):
    def test_offload_hook_merges_once(self):
        s = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard.sh"}]}]}}
        s, n = hooks.merge(s, hooks.offload_snippet())
        s, n2 = hooks.merge(s, hooks.offload_snippet())
        self.assertEqual((n, n2), (1, 0))
        cmds = [h["command"] for g in s["hooks"]["PreToolUse"] for h in g["hooks"]]
        self.assertEqual(cmds, ["guard.sh", "baton offload hook 2>/dev/null || true"])


if __name__ == "__main__":
    unittest.main()
