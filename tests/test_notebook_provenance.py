"""Regression tests for notebook Git provenance."""

import ast
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace


NOTEBOOK = Path("notebooks/sisarasa_v4.ipynb")
ROOT = Path(__file__).resolve().parents[1]


class NotebookProvenanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        notebook = json.loads((ROOT / NOTEBOOK).read_bytes())
        cell = next(cell for cell in notebook["cells"] if cell["id"] == "037662b9")
        tree = ast.parse("".join(cell["source"]))
        definitions = [
            node for node in tree.body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef))
            and node.name in {"EnvironmentConfig", "notebook_input_commit"}
        ]
        cls.namespace = {
            "Path": Path, "json": json, "subprocess": subprocess,
            "os": SimpleNamespace(path=SimpleNamespace(exists=lambda _: False), environ={}),
        }
        exec(compile(ast.Module(definitions, []), str(NOTEBOOK), "exec"), cls.namespace)

    def test_local_environment_uses_project_root_when_notebooks_has_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            notebook_path = root / NOTEBOOK
            (root / "artifacts").mkdir()
            (notebook_path.parent / "artifacts").mkdir(parents=True)
            notebook_path.touch()
            original_cwd = Path.cwd()
            try:
                for cwd in (root, notebook_path.parent):
                    with self.subTest(cwd=cwd), redirect_stdout(StringIO()):
                        os.chdir(cwd)
                        config = self.namespace["EnvironmentConfig"]()
                        self.assertEqual(config.ROOT_DIR, root)
                        self.assertEqual(config.ARTIFACT_DIR, root / "artifacts")
                        self.assertEqual(config.LOCAL_RAW_DIR, root / "data" / "raw")
            finally:
                os.chdir(original_cwd)

    def test_checkpoint_accepts_output_changes_and_rejects_source_changes(self):
        checkpoint = self.namespace["notebook_input_commit"]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / NOTEBOOK
            path.parent.mkdir()
            subprocess.run(["git", "init", "--quiet", str(root)], check=True)
            sample = {"cells": [{"cell_type": "code", "id": "fixture", "source": ["x = 1\n"]}]}
            path.write_text(json.dumps(sample), encoding="utf-8")
            subprocess.run(["git", "add", "--", str(NOTEBOOK)], cwd=root, check=True)
            subprocess.run(
                ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Fixture"],
                cwd=root, check=True,
            )
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
            self.assertEqual(checkpoint(root), commit)
            self.assertEqual(checkpoint(root, ["x = 1"]), commit)
            for history in ([], ["x = 2"], ["previous_run()", "x = 1"]):
                with self.subTest(history=history), self.assertRaisesRegex(RuntimeError, "kernel"):
                    checkpoint(root, history)
            sample["cells"][0].update({"outputs": [], "execution_count": 3})
            path.write_text(json.dumps(sample), encoding="utf-8")
            self.assertEqual(checkpoint(root), commit)
            sample["cells"][0]["source"] = ["x = 2\n"]
            path.write_text(json.dumps(sample), encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "commit"):
                checkpoint(root)
            subprocess.run(["git", "add", "--", str(NOTEBOOK)], cwd=root, check=True)
            with self.assertRaisesRegex(RuntimeError, "commit"):
                checkpoint(root)
