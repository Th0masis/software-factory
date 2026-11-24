import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from factory.adapter import run_approved_adapter
from factory.job import ConfigurationError, FactoryError


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

ADAPTER_SOURCE = (
    "from pathlib import Path\n"
    "Path('adapter-ran.marker').write_text('ran', encoding='utf-8')\n"
)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class ProjectChecksTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self.temp_root = Path(self._temp.name)
        self.factory_root = self.temp_root / "factory-root"
        self.factory_root.mkdir()
        (self.factory_root / "config.json").write_text(
            json.dumps({"jobs_dir": "jobs", "worktrees_dir": "worktrees"}),
            encoding="utf-8",
        )
        self.env = os.environ.copy()
        existing = self.env.get("PYTHONPATH")
        self.env["PYTHONPATH"] = str(REPOSITORY_ROOT) + (
            os.pathsep + existing if existing else ""
        )
        self.project = self._make_project("target")
        self.run_dir = self.temp_root / "run"
        self.run_dir.mkdir()
        self.marker = self.run_dir / "adapter-ran.marker"

    def _make_project(self, directory, name="test-project"):
        project = self.temp_root / directory
        project.mkdir()
        subprocess.run(
            ["git", "init", "--quiet", "--initial-branch=main"],
            cwd=project,
            check=True,
        )
        (project / ".factory").mkdir()
        (project / ".factory" / "project.json").write_text(
            json.dumps({"project": name, "remote": "origin", "base_branch": "main"}),
            encoding="utf-8",
        )
        return project

    def _cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "factory", *args],
            cwd=self.factory_root,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def _propose(self, project=None):
        result = self._cli(
            "project", "checks", "propose", "--project", str(project or self.project)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return Path(json.loads(result.stdout)["proposal_path"])

    def _complete(self, proposal_path, adapter_source=ADAPTER_SOURCE, **config):
        proposal = json.loads(proposal_path.read_text(encoding="utf-8"))
        adapter_path = proposal_path.parent / proposal["adapter"]["file"]
        adapter_path.write_text(adapter_source, encoding="utf-8")
        proposal["adapter"]["sha256"] = hashlib.sha256(
            adapter_path.read_bytes()
        ).hexdigest()
        proposal["config"].update(
            {
                "checks": [
                    {
                        "id": "unit",
                        "kind": "test",
                        "argv": [sys.executable, "-m", "unittest"],
                        "required": True,
                        "timeout_seconds": 60,
                        "completed_exit_codes": [0, 1],
                    }
                ],
                "test_discovery": {"mechanism": "unittest discover"},
                "fast_regression_check_ids": ["unit"],
                "environment": {
                    "interpreter": sys.executable,
                    "tools": [],
                    "files": ["pyproject.toml"],
                },
            }
        )
        proposal["config"].update(config)
        proposal_path.write_text(json.dumps(proposal), encoding="utf-8")
        return proposal

    def _approve(self, proposal_path, project=None, approve=True):
        arguments = [
            "project",
            "checks",
            "approve",
            "--project",
            str(project or self.project),
            "--proposal",
            str(proposal_path),
        ]
        if approve:
            arguments.append("--approve")
        return self._cli(*arguments)

    def _approved_revision(self, project=None):
        proposal_path = self._propose(project)
        self._complete(proposal_path)
        result = self._approve(proposal_path, project)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def _run(self, project=None, revision_id=None):
        return run_approved_adapter(
            self.factory_root,
            project or self.project,
            ["--mode", "full"],
            self.run_dir,
            revision_id,
        )

    def _project_files(self, project=None):
        root = project or self.project
        return sorted(
            str(path.relative_to(root))
            for path in root.rglob("*")
            if ".git" not in path.relative_to(root).parts
        )

    def test_propose_never_runs_guessed_commands_or_touches_the_project(self):
        (self.project / "pyproject.toml").write_text("[tool.pytest]\n", encoding="utf-8")
        (self.project / "tests").mkdir()
        (self.project / "tests" / "conftest.py").write_text(
            "from pathlib import Path\n"
            f"Path({str(self.marker)!r}).write_text('ran')\n",
            encoding="utf-8",
        )
        before = self._project_files()

        proposal_path = self._propose()

        self.assertFalse(self.marker.exists())
        self.assertEqual(self._project_files(), before)
        self.assertTrue(self.factory_root in proposal_path.parents)
        proposal = json.loads(proposal_path.read_text(encoding="utf-8"))
        self.assertEqual(proposal["config"]["checks"], [])
        self.assertIn("pyproject.toml", proposal["detected"])
        self.assertIn("tests", proposal["detected"])
        result = self._approve(proposal_path)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(
            list((self.factory_root / "projects").glob("*/revisions/*")), []
        )
        with self.assertRaises(ConfigurationError):
            self._run()

    def test_approval_requires_explicit_flag_and_stores_nothing_otherwise(self):
        proposal_path = self._propose()
        self._complete(proposal_path)

        result = self._approve(proposal_path, approve=False)

        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(
            list((self.factory_root / "projects").glob("*/revisions/*")), []
        )

    def test_approval_pins_project_config_and_adapter_bytes_outside_target(self):
        before = self._project_files()
        proposal_path = self._propose()
        proposal = self._complete(proposal_path)
        adapter_bytes = (proposal_path.parent / "adapter.py").read_bytes()

        result = self._approve(proposal_path)

        self.assertEqual(result.returncode, 0, result.stderr)
        approved = json.loads(result.stdout)
        revision_dir = Path(approved["revision_path"])
        self.assertTrue(self.factory_root in revision_dir.parents)
        approval = json.loads((revision_dir / "approval.json").read_text("utf-8"))
        config_bytes = (revision_dir / "config.json").read_bytes()
        self.assertEqual((revision_dir / "adapter.py").read_bytes(), adapter_bytes)
        self.assertEqual(
            config_bytes, _canonical(proposal["config"]).encode("utf-8")
        )
        self.assertEqual(
            approval["adapter_sha256"], hashlib.sha256(adapter_bytes).hexdigest()
        )
        self.assertEqual(
            approval["config_sha256"], hashlib.sha256(config_bytes).hexdigest()
        )
        self.assertEqual(approval["project_root"], str(self.project.resolve()))
        self.assertEqual(approval["project_key"], approved["project_key"])
        self.assertEqual(approval["revision_id"], approved["revision_id"])
        self.assertTrue(approval["actor"])
        self.assertTrue(approval["approved_at"].endswith("Z"))
        self.assertEqual(self._project_files(), before)

        run = self._run(revision_id=approved["revision_id"])
        self.assertEqual(run.exit_code, 0)
        self.assertEqual(self.marker.read_text(encoding="utf-8"), "ran")

    def test_approval_rejects_unpinned_bytes_and_other_project_identity(self):
        proposal_path = self._propose()
        self._complete(proposal_path)
        (proposal_path.parent / "adapter.py").write_text(
            ADAPTER_SOURCE + "# changed after review\n", encoding="utf-8"
        )
        self.assertEqual(self._approve(proposal_path).returncode, 2)

        self._complete(proposal_path)
        other = self._make_project("other")
        self.assertEqual(self._approve(proposal_path, other).returncode, 2)
        self.assertEqual(
            list((self.factory_root / "projects").glob("*/revisions/*")), []
        )

    def test_approval_rejects_unsafe_configuration(self):
        unsafe = {
            "shell string": {"argv": "pytest -q"},
            "empty argv": {"argv": []},
            "absolute identity file": None,
            "parent identity file": None,
        }
        for label, override in unsafe.items():
            with self.subTest(label):
                proposal_path = self._propose()
                proposal = self._complete(proposal_path)
                config = proposal["config"]
                if override is not None:
                    config["checks"][0].update(override)
                else:
                    config["environment"]["files"] = [
                        str(self.temp_root / "x")
                        if label.startswith("absolute")
                        else "../x"
                    ]
                proposal_path.write_text(json.dumps(proposal), encoding="utf-8")
                self.assertEqual(self._approve(proposal_path).returncode, 2)

    def test_execution_blocks_tampered_and_unapproved_revisions(self):
        approved = self._approved_revision()
        revision_dir = Path(approved["revision_path"])
        adapter = revision_dir / "adapter.py"
        original = adapter.read_bytes()

        adapter.write_bytes(original + b"# tampered\n")
        with self.assertRaises(FactoryError):
            self._run()
        self.assertFalse(self.marker.exists())
        adapter.write_bytes(original)

        config = revision_dir / "config.json"
        config_original = config.read_bytes()
        config.write_bytes(config_original.replace(b"unittest", b"unittesx"))
        with self.assertRaises(FactoryError):
            self._run()
        self.assertFalse(self.marker.exists())
        config.write_bytes(config_original)

        with self.assertRaises(ConfigurationError):
            self._run(revision_id="0" * 64)
        self.assertFalse(self.marker.exists())

        self.assertEqual(self._run().exit_code, 0)
        self.assertTrue(self.marker.exists())

    def test_execution_detects_adapter_changed_while_running(self):
        proposal_path = self._propose()
        self._complete(
            proposal_path,
            "from pathlib import Path\n"
            "with open(Path(__file__), 'a') as stream:\n"
            "    stream.write('# self-modified\\n')\n",
        )
        self.assertEqual(self._approve(proposal_path).returncode, 0)

        with self.assertRaises(FactoryError):
            self._run()

    def test_same_named_projects_have_separate_identities(self):
        other = self._make_project("other")
        first = self._approved_revision()
        self.marker.unlink(missing_ok=True)

        with self.assertRaises(ConfigurationError):
            self._run(other)
        self.assertFalse(self.marker.exists())

        second = self._approved_revision(other)
        self.assertNotEqual(first["project_key"], second["project_key"])
        self.assertNotEqual(first["revision_path"], second["revision_path"])

        projects = self.factory_root / "projects"
        copied = projects / second["project_key"] / "project.json"
        copied.write_bytes((projects / first["project_key"] / "project.json").read_bytes())
        with self.assertRaises(FactoryError):
            self._run(other)
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
