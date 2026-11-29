"""Exercise setup.sh with real uv and npm, entirely in temporary offline projects."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SETUP = Path(__file__).resolve().parents[1] / "setup.sh"


class SetupLockTests(unittest.TestCase):
    def setUp(self):
        for executable in ("uv", "node", "npm"):
            self.assertIsNotNone(shutil.which(executable), f"{executable} required for setup tests")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        shutil.copy2(SETUP, self.project / "setup.sh")
        self.frontend = self.project / "frontend"
        backend = self.project / "backend"
        backend.mkdir()
        (backend / "pyproject.toml").write_text(
            '[project]\nname = "setup-fixture"\nversion = "1.0.0"\nrequires-python = ">=3.12"\n'
        )
        self.env = {
            **os.environ,
            "UV_OFFLINE": "true",
            "UV_PYTHON": sys.executable,
            "UV_PYTHON_DOWNLOADS": "never",
            "UV_CACHE_DIR": str(self.project / "uv-cache"),
            "UV_PROJECT_ENVIRONMENT": str(backend / ".venv"),
            "npm_config_cache": str(self.project / "npm-cache"),
            "npm_config_offline": "true",
            "npm_config_audit": "false",
            "npm_config_fund": "false",
        }
        for name in ("first", "second"):
            package = self.frontend / "packages" / name
            package.mkdir(parents=True)
            (package / "package.json").write_text(json.dumps({"name": name, "version": "1.0.0"}))
            (package / "index.js").write_text(f'module.exports = "{name}";\n')
        self.manifest = {
            "name": "fixture", "version": "1.0.0", "dependencies": {"first": "file:packages/first"},
        }
        self.write_manifest()
        self.assert_succeeds(self.run_in(self.frontend, "npm", "install", "--package-lock-only"))
        self.lock = self.frontend / "package-lock.json"
        self.original = self.project / "original-lock.json"
        self.original.hardlink_to(self.lock)
        self.lock_bytes = self.lock.read_bytes()

    def write_manifest(self):
        (self.frontend / "package.json").write_text(json.dumps(self.manifest))

    def run_in(self, directory, *args):
        return subprocess.run(
            args, cwd=directory, env=self.env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, timeout=60, check=False,
        )

    def assert_succeeds(self, result):
        self.assertEqual(result.returncode, 0, result.stdout)

    def assert_lock_preserved(self):
        self.assertTrue(self.lock.samefile(self.original), "setup replaced the tracked lockfile")
        self.assertEqual(self.lock.read_bytes(), self.lock_bytes)

    def test_repeat_install_preserves_the_original_lock(self):
        self.assert_succeeds(self.run_in(self.project, "bash", "setup.sh"))
        self.assertTrue((self.frontend / "node_modules" / "first" / "index.js").is_file())
        self.assert_succeeds(self.run_in(self.project, "bash", "setup.sh"))
        self.assert_lock_preserved()

    def test_valid_local_dependency_missing_from_lock_fails_setup(self):
        self.assert_succeeds(self.run_in(self.project, "bash", "setup.sh"))
        self.manifest["dependencies"]["second"] = "file:packages/second"
        self.write_manifest()
        result = self.run_in(self.project, "bash", "setup.sh")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("second", result.stdout)
        self.assert_lock_preserved()


if __name__ == "__main__":
    unittest.main()
