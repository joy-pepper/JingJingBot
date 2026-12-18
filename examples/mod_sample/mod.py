"""可复制到 mod/sample/ 的开发示例：一个任务、两个场景、两个模型工具。"""
from datetime import datetime

from world.prompt import build_messages
from world.stack import Session

NAME = "sample"
DESCRIPTION = "模组扩展示例"
ACTIVE = True


def is_active():
    return ACTIVE


def count_words(ctx, args):
    # 本次任务的状态跟随 Session，不保存在模块全局或 Engine 中。
    count = 0
    if ctx.session is not None:
        state = ctx.session.mod_state.setdefault(NAME, {"count_calls": 0})
        state["count_calls"] += 1
        count = state["count_calls"]
    return {"words": len(args["text"].split()), "calls_in_session": count}


async def status(ctx, args):
    return {"scene": ctx.scene, "has_session": ctx.session is not None}


TOOLS = {
    "sample_count": {
        "description": {"file": "tools/count.md"},
        "parameters": {
            "type": "object", "properties": {"text": {"type": "string", "maxLength": 2000}},
            "required": ["text"], "additionalProperties": False,
        },
        "handler": count_words,
        "scenes": ["sample_review"],
    },
    "sample_status": {
        "description": {"file": "tools/status.md"},
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": status,
    },
}


def _build(world, payload, scene):
    now = datetime.now().astimezone()
    text = str((payload or {}).get("text") or "查看示例状态。")
    messages = build_messages(
        world.cfg, world.persona, world.state, world.relations, world.memory, world.room, now,
        scene=scene, conversation="sample:console", incoming=text, groups=world.groups, ids=world.ids,
        extra_sections=lambda: world.mod_prompt_sections(scene), mod_status=world.mod_status_lines(), rounds=3,
    )
    return {"messages": messages, "now": now, "conversation": "sample:console",
            "ctx": {"scene": scene, "conversation": "sample:console"},
            "rounds": 3, "max_tokens": 1000, "effort": "low"}


def build_review(world, payload):
    return _build(world, payload, "sample_review")


def build_summary(world, payload):
    return _build(world, payload, "sample_summary")


JOB_SPECS = {"sample_review": build_review, "sample_summary": build_summary}
SCENE_FLAGS = {"sample_review": {"skip_relationship": True}}
CONVERSATION_SCENES = {"sample": "sample_review"}
PROMPT_SECTIONS = [{"scene": "sample_review", "file": "scene.md"}]


async def run_task(world, session):
    # 任务类型与模型场景是两个概念：同一种任务可以选择不同的场景 builder。
    payload = session.job.payload or {}
    scene = "sample_summary" if payload.get("summary") else "sample_review"
    return await world.run_scene_job(scene, payload, session=session)


SESSION_HANDLERS = {"sample_task": run_task}
SESSION_KINDS = {"sample_task"}


def create_session(world, job, scheduler, job_id="", round_id="", conv=""):
    session = Session(job=job, scheduler=scheduler, job_id=job_id,
                      round_id=round_id, scene="sample_review", conv=conv or "sample:console")
    session.mod_state[NAME] = {"count_calls": 0}
    return session


def command(router, ctx):
    queued = router.world.scheduler.schedule(
        "sample_task", {"text": ctx.get("args") or "请查看示例状态。"}, coalesce="sample:review")
    return "示例任务已提交。" if queued else "示例任务正在执行。"


COMMANDS = {"sample": {"permission": "all", "description": "运行示例：%sample [文字]", "handler": command}}
