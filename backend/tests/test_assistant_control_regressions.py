"""Offline regressions through real task storage, execution and gateway policy."""

import pytest
import respx
from workbench import workbench

from aegis_pa.api.assistant import SpeechTurn, answer
from aegis_pa.infra.worker_pool import DistributedTaskBroker
from aegis_pa.intent import decide, local_decision
from aegis_pa.runtime.deadline import Deadline
from aegis_pa.runtime.interruptions import classify_interruption
from aegis_pa.runtime.task_dialog import review_interruption
from aegis_pa.tenancy import TenantContext, tenant_scope

PROGRESS = "我刚才那个后台任务现在进度怎么样了？"
STOP = "把刚才的后台任务取消掉"
TASK = {"id": "one", "title": "北京天气、股票和酒店", "task_status": "RUNNING", "created_at": 1}


@pytest.mark.parametrize(
    "text",
    [
        "不要把刚才的后台任务取消掉",
        "你能把刚才的后台任务取消掉吗？",
        "把刚才的后台任务取消掉这句话怎么翻译",
        "把刚才的后台任务取消掉，帮我付款",
        "如果把刚才的后台任务取消掉会怎样？",
        "他说“把刚才的后台任务取消掉”。",
        "把刚才的酒店订单取消掉",
        "把刚才的后台任务取消掉的例子",
    ],
)
def test_other_speech_cannot_authorize_cancellation(text):
    assert local_decision(text, {"active_tasks": [TASK]}) is None


@pytest.mark.parametrize("text", [PROGRESS, "刚才的后台任务跑到哪了？", STOP])
async def test_shared_controls_use_the_actual_task_count_without_a_model(text):
    single = await decide(text, context={"active_tasks": [TASK]})
    legacy = classify_interruption(text, [TASK])
    if text == STOP:
        assert single["action"] == "cancel" and legacy["kind"] == "cancel_task"
    else:
        assert single["action"] == "status" and "正在执行" in legacy["status_reply"]
    assert single["target_task_id"] == TASK["id"]
    empty = await decide(text, context={})
    assert empty["missing_task"] and not empty["background"]
    assert "没有" in classify_interruption(text, [])["status_reply"]
    active = [TASK, dict(TASK, id="two", title="后台任务研究报告")]
    multiple = await decide(text, context={"active_tasks": active})
    assert multiple["action"] == "clarify" and "target_task_id" not in multiple
    assert multiple["interruption"]["ambiguous"]
    if text == STOP:
        assert classify_interruption(text, active)["ambiguous"]


async def test_progress_cancel_and_replay_never_dispatch_a_second_job(tmp_path):
    app = workbench(tmp_path)
    owner = TenantContext("test-voice", "owner")
    with tenant_scope(owner), respx.mock(assert_all_mocked=True) as network:
        async with app.router.lifespan_context(app):
            state = app.state
            broker = DistributedTaskBroker(redis_cp=state.redis_cp, queue_name="guards")
            state.runtime.task_broker = broker
            main = (await state.tree_store.get_or_create_main_session())["id"]
            active = await state.tree_store.create_session(
                session_kind="task",
                title=TASK["title"],
                root_session_id=main,
                parent_session_id=main,
                task_status="RUNNING",
            )

            async def ask(turn_id, text):
                return await answer(
                    state, owner, SpeechTurn(turn_id=turn_id, text=text), Deadline.start(3000)
                )

            status = await ask("status", PROGRESS)
            assert "正在执行" in status["text"] and status["route"] == "task_control"
            assert (await state.tree_store.get_session(active["id"]))["task_status"] == "RUNNING"
            assert status == await ask("status", PROGRESS)
            cancelled = await ask("cancel", STOP)
            assert "已取消" in cancelled["text"] and cancelled["route"] == "task_control"
            assert (await state.tree_store.get_session(active["id"]))["task_status"] == "CANCELLED"
            assert await ask("cancel", STOP) == cancelled
            assert "没有" in (await ask("repeat", STOP))["text"]
            assert not await state.orchestrator.list_active_tasks(main)
            assert not await broker.dequeue_fair("guard-worker")
            assert not network.calls


async def test_fast_500_reaches_main_and_total_failure_does_not_replay_initial_guess(tmp_path):
    # Only error statuses are injected. No successful model output is synthesized.
    fast = "https://fast.invalid/v1"
    main = "https://main.invalid/v1"
    app = workbench(
        tmp_path,
        MODEL_MAIN_POOL_JSON="",
        MODEL_FAST_BASE_URL=fast,
        MODEL_MAIN_BASE_URL=main,
        MODEL_FAST_NAME="fast-test",
        MODEL_MAIN_NAME="main-test",
        MODEL_FAST_API_KEY="",
        MODEL_MAIN_API_KEY="",
        MODEL_MAIN_PROVIDER="openai",
        MODEL_FAST_PROVIDER="openai",
    )
    with tenant_scope(TenantContext("test-voice", "owner")), respx.mock as network:
        network.post(fast + "/chat/completions").respond(status_code=500)
        network.post(main + "/chat/completions").respond(status_code=500)
        async with app.router.lifespan_context(app):
            router = app.state.llm_router
            router.settings.harness_max_tokens_per_run = 100_000
            for text in ("之前拜托你的那件事还在处理吗", "取消北京的航班"):
                initial = classify_interruption(text, [TASK])
                result = await review_interruption(router, "main", [TASK], [], text, initial)
                assert result["status_reply"] and "未启动或更改" in result["status_reply"]
                assert not result.get("target_task")
            # A cooled fast deployment is skipped while a main endpoint exists.
            assert [c.request.url.host for c in network.calls] == [
                "fast.invalid",
                "main.invalid",
                "main.invalid",
            ]
