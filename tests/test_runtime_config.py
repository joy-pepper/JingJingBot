"""运行锁端口兼容旧配置，并在启动前拒绝无效值。"""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from config import Config, ConfigError
from world.config import load_config


class RuntimeConfigTests(unittest.TestCase):
    def test_default_custom_and_invalid_lock_ports(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "app.json"
            secrets = Config(Path(temporary) / "secrets.local.json")
            with patch("world.config.load_secrets", return_value=secrets):
                for world, expected in (({}, 47831), ({"lock_port": 47832}, 47832)):
                    with self.subTest(world=world):
                        path.write_text(json.dumps({"world": world}), encoding="utf-8")
                        self.assertEqual(load_config(path).lock_port, expected)
                for port in (-1, 0, 65536, True, "47831", 47831.0):
                    with self.subTest(port=port):
                        path.write_text(json.dumps({"world": {"lock_port": port}}), encoding="utf-8")
                        with self.assertRaisesRegex(ConfigError, "world.lock_port"):
                            load_config(path)
