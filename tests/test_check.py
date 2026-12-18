"""自检与 World 共用模型配置，QQ 检查按渠道启用情况运行。"""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from tools import check
from mod.qq.config import QQConfig


class CheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_probe_uses_world_client_and_closes_it(self):
        cfg = SimpleNamespace(model="actual-world-model", api_key="custom-key", base_url="https://model.test")
        client = SimpleNamespace(turn=AsyncMock(return_value={"content": "可用"}), close=AsyncMock())
        with patch.object(check, "LLM", return_value=client) as factory, patch("builtins.print"):
            self.assertTrue(await check.check_model(cfg))
        factory.assert_called_once_with(cfg)
        client.turn.assert_awaited_once()
        client.close.assert_awaited_once()

    async def test_disabled_qq_does_not_require_its_credentials(self):
        cfg = SimpleNamespace(model="model")
        app = SimpleNamespace(get=lambda key, default: [])
        with patch.object(check, "load_config", return_value=cfg), \
                patch.object(check, "load_app", return_value=app), \
                patch.object(check, "check_local_features"), \
                patch.object(check, "check_model", new=AsyncMock(return_value=True)), \
                patch("mod.qq.check.check_credentials", new=AsyncMock()) as qq, patch("builtins.print"):
            self.assertEqual(await check.main(["--online"]), 0)
        qq.assert_not_awaited()

    async def test_model_only_skips_qq_even_when_enabled_and_reports_failure(self):
        app = SimpleNamespace(get=lambda key, default: ["qq"])
        with patch.object(check, "load_config", return_value=object()), \
                patch.object(check, "load_app", return_value=app), \
                patch.object(check, "check_model", new=AsyncMock(return_value=False)), \
                patch("mod.qq.check.check_credentials", new=AsyncMock()) as qq, patch("builtins.print"):
            self.assertEqual(await check.main(["--online", "--model-only"]), 1)
        qq.assert_not_awaited()

    async def test_enabled_qq_is_checked_by_its_mod(self):
        app = SimpleNamespace(get=lambda key, default: ["qq"])
        settings = QQConfig(appid="123456", appsecret="x" * 32)
        with patch.object(check, "load_config", return_value=object()), \
                patch.object(check, "load_app", return_value=app), \
                patch.object(check, "check_local_features"), \
                patch.object(check, "check_model", new=AsyncMock(return_value=True)), \
                patch("mod.qq.config.load_config", return_value=settings), \
                patch("mod.qq.check.check_credentials", new=AsyncMock(return_value=True)) as qq, \
                patch("builtins.print"):
            self.assertEqual(await check.main(["--online"]), 0)
        qq.assert_awaited_once_with(settings)

    async def test_offline_check_never_contacts_model_or_qq(self):
        app = SimpleNamespace(get=lambda key, default: ["qq"])
        cfg = SimpleNamespace(model="world-model", api_key="", base_url="https://model.test")
        settings = QQConfig(appid="123456", appsecret="x" * 32)
        with patch.object(check, "load_config", return_value=cfg), \
                patch.object(check, "load_app", return_value=app), \
                patch.object(check, "check_local_features"), \
                patch.object(check, "check_model", new=AsyncMock()) as model, \
                patch("mod.qq.config.load_config", return_value=settings), \
                patch("mod.qq.check.check_credentials", new=AsyncMock()) as qq, patch("builtins.print"):
            self.assertEqual(await check.main([]), 0)
        model.assert_not_awaited()
        qq.assert_not_awaited()
