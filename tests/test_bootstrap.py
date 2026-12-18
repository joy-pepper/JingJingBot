"""初始化和重复安装时，已有本机配置的字节必须原样保留。"""

import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tools.bootstrap import ROOT, TEMPLATES, initialize_config, install_dependencies


class BootstrapTests(unittest.TestCase):
    def test_creates_missing_files_without_rewriting_existing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_dir = Path(tmp)
            for template in TEMPLATES:
                target = config_dir / template
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / "config" / template, target)
            existing = config_dir / "secrets.local.json"
            content = b'{ "synthetic": true }\r\n'
            existing.write_bytes(content)

            self.assertEqual(set(initialize_config(config_dir)), set(TEMPLATES.values()) - {existing.name})
            self.assertEqual(existing.read_bytes(), content)
            app = json.loads((config_dir / "app.json").read_text(encoding="utf-8"))
            self.assertEqual(app["channels"]["enabled"], [])
            self.assertFalse(app["web"]["remote"]["enabled"])
            vector_config = config_dir / "memory_vectors.json"
            vectors = json.loads(vector_config.read_text(encoding="utf-8"))
            self.assertFalse(vectors["enabled"])
            enabled_vectors = b'{ "enabled": true }\r\n'
            vector_config.write_bytes(enabled_vectors)
            self.assertEqual(initialize_config(config_dir), [])
            self.assertEqual(existing.read_bytes(), content)
            self.assertEqual(vector_config.read_bytes(), enabled_vectors)

    @patch("tools.bootstrap.subprocess.run")
    @patch("tools.bootstrap.shutil.which", return_value="uv")
    def test_uv_installs_requested_extras_without_removing_existing_packages(self, _, run):
        install_dependencies(("voice", "vectors"), mirror=None, use_pip=False)
        self.assertEqual(run.call_args.args[0][:5], ["uv", "sync", "--locked", "--inexact", "--no-dev"])
        self.assertEqual(run.call_args.args[0][-4:], ["--extra", "voice", "--extra", "vectors"])
        self.assertEqual(run.call_args.kwargs["env"]["UV_PROJECT_ENVIRONMENT"], str(ROOT / ".venv"))

    @patch("tools.bootstrap.subprocess.run")
    @patch("tools.bootstrap.shutil.which", return_value="uv")
    def test_pip_override_uses_exported_requirements_and_keeps_the_mirror(self, which, run):
        mirror = "https://pypi.example/simple/"
        install_dependencies(("qq",), mirror=mirror, use_pip=True)
        which.assert_not_called()
        self.assertEqual(run.call_args.args[0][1:], [
            "-m", "pip", "install", "-r", "requirements.txt", "-r", "requirements-qq.txt",
            "--index-url", mirror,
        ])
