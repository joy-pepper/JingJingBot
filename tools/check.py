"""离线检查 World 配置，可按需联网验证模型及 QQ 凭据。"""
from __future__ import annotations

import argparse
import asyncio

from config import ConfigError, load_app, load_secrets
from world.config import load_config
from world.llm import LLM
from world.prompt_store import get_store
from world.remote_access import load_remote
from world.voice_config import load as load_voice_config


def missing_model_fields(cfg):
    return [key for key, value in (("当前模型配置的 api_key", cfg.api_key),
                                  ("当前模型配置的 base_url", cfg.base_url),
                                  ("当前模型配置的 model", cfg.model)) if not value]


def check_local_features(cfg, app):
    # 只读配置与模板，离线自检不创建 World，也不会打开模型、音频设备或 QQ 连接。
    get_store(cfg)
    load_voice_config()
    if app.get("web.remote.enabled", False):
        load_remote(app, load_secrets())


async def check_model(cfg) -> bool:
    print(f"校验模型 {cfg.model}，接口 {cfg.base_url}，配置 {getattr(cfg, 'default_model_profile', '') or 'legacy'}")
    missing = missing_model_fields(cfg)
    if missing:
        print("[FAIL] 请补全配置字段 " + "、".join(missing))
        return False
    client = LLM(cfg)
    try:
        result = await client.turn(
            [{"role": "user", "content": "只回复两个字：可用"}], max_tokens=500)
        reply = result.get("content") or ""
        if not reply.strip():
            print("[FAIL] 模型未返回正文，请检查接口响应")
            return False
        print("[ OK ] 模型返回 " + reply[:60].replace("\n", " "))
        return True
    except Exception as exc:
        print(f"[FAIL] 模型调用失败，{exc}")
        return False
    finally:
        await client.close()


async def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--online", action="store_true", help="验证模型 API 和已启用的 QQ 开放平台凭据")
    parser.add_argument("--model-only", action="store_true", help="只检查 World 使用的模型")
    args = parser.parse_args(argv)
    try:
        cfg = load_config()
        app = load_app()
        enabled = app.get("channels.enabled", ["qq"])
        if not args.model_only:
            check_local_features(cfg, app)
            if "napcat" in enabled:
                from mod.napcat.config import load_config as load_napcat_config
                if not load_napcat_config().enabled:
                    raise ConfigError("已选择 NapCat 渠道，请在 config/mods/napcat.json 启用它")
                print("[ OK ] NapCat 本机配置有效")
    except ConfigError as exc:
        print(exc)
        return 2

    # 与 World 共用模型配置和调用实现，QQ 的检查交给其模组。
    if args.online:
        results = [await check_model(cfg)]
    else:
        results = [True]
        missing = missing_model_fields(cfg)
        if missing:
            print("[提示] 联网自检前，请填写 " + "、".join(missing))
        else:
            print("[ OK ] 模型配置已填写")
    if not args.model_only and "qq" in enabled:
        from mod.qq.config import load_config as load_qq_config
        from mod.qq.check import check_credentials
        try:
            settings = load_qq_config()
            problems = settings.problems()
            if problems:
                for message in problems:
                    print("[FAIL] " + message)
                results.append(False)
            elif args.online:
                results.append(await check_credentials(settings))
            else:
                print("[ OK ] QQ 开放平台配置已填写")
        except ConfigError as exc:
            print(f"[FAIL] QQ 配置无效，{exc}")
            results.append(False)
    elif not args.model_only:
        print("[SKIP] QQ 渠道未启用")

    if all(results):
        print("联网检查通过" if args.online else "离线检查通过，可用 --online 验证服务连接。")
    else:
        print("有检查项未通过")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
