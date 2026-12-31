"""Offline multi-turn acceptance corpus for PA explicit notes, on both real ASGI entries."""

import json
from pathlib import Path

import pytest
import respx
from pa_model_fixture import add, read, script
from test_workbench_assistant import MAIN, TURN, browser
from workbench import auth, workbench

CLOSE = ("memory", dict(op="close", target="n1"))
ACTIONS = {
    "notes-01": (*add("车停在 B2 的 365 号"), *read("n1"), *CLOSE, *read()),
    "notes-02": (*add("家里的备用钥匙放在鞋柜第二层"), *read("n1"), *read("n1")),
    "notes-03": (
        *add("技术思路，分别记录请求和回答"),
        *add("备用钥匙放在抽屉"),
        *read("n1"),
        *read(),
    ),
    "notes-04": (*add("书店在北门旁边"), *read(), *read("n1")),
    "notes-05": (*add("门禁卡放在帆布包"), *read("n1")),
    "notes-06": (
        *add("白车停在 101 号"),
        *add("黑车停在 205 号"),
        "memory",
        dict(op="ask", question="有多条停车记录，请选择。"),
        *read("n1", "n2"),
    ),
    "notes-07": ("memory", dict(op="skip"), *read()),
    "notes-08": (*add("今天的餐厅叫青禾食堂"), *read("n1")),
    "notes-09": (
        *add("白车停在 B2 的 228 号"),
        *add("黑车停在 B1 的 116 号"),
        *read("n1"),
        *CLOSE,
        *read("n1"),
    ),
}

DATA = Path(__file__).resolve().parents[2] / "evals/personal_notes.jsonl"
CASES = [json.loads(line) for line in DATA.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
@pytest.mark.parametrize("start_at", [TURN, MAIN], ids=["glasses", "app"])
async def test_personal_notes_eval(tmp_path, case, start_at):
    app = workbench(tmp_path, AEGIS_PERSONAL_MEMORY_MODE="direct")
    entries = (TURN, MAIN) if start_at == TURN else (MAIN, TURN)
    async with app.router.lifespan_context(app), browser(app) as client:
        headers = auth(app, case["id"])
        script(app.state, *ACTIONS[case["id"]])
        with respx.mock(assert_all_mocked=True) as external:
            for i, turn in enumerate(case["turns"]):
                endpoint = entries[i % 2]
                origin = f"{case['id']}-{i}"
                payload = (
                    {"message_id": origin, "content": turn["text"]}
                    if endpoint == MAIN
                    else {"turn_id": origin, "text": turn["text"], "source": "glasses"}
                )
                for _ in range(2 if turn.get("repeat") else 1):
                    res = await client.post(endpoint, headers=headers, json=payload)
                    assert res.status_code == 200, (case["id"], i, res.text)
                    body = res.json()
                    assert (
                        body.get("tokens", 0) > 0 or body.get("idempotent_replay")
                    ) and not body.get("error_code"), (
                        case["id"],
                        i,
                        body,
                    )
                    text = body["content" if endpoint == MAIN else "text"]
                    assert all(t in text for t in turn["expect"]), (case["id"], turn, text)
                    assert not any(t in text for t in turn.get("exclude", [])), (
                        case["id"],
                        turn,
                        text,
                    )
                active = await client.get("/api/memory/notes", headers=headers)
                assert active.json()["total"] == turn["active"], (case["id"], i, active.json())
            assert not external.calls
            assert app.state.llm_router.stream_chat.await_count == len(ACTIONS[case["id"]])
