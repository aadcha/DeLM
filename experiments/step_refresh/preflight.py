"""Zero-cost preflight: drive SWEBenchImplementerAgent.step() with a stub LLM
in all three refresh modes against a live SharedLessons board, and check that
(1) dispatch snapshot freezes, (2) deltas appear only in every_step and only
from peer threads, (3) prefix is stable, (4) call-meta lands in events.jsonl.
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from base.engine import async_llm as al
from base.agent.memory import Memory
from src.shared_lessons import SharedLessons
from src.step_refresh import set_sink
from src.agents.swebench_implementer_agent import SWEBenchImplementerAgent
from benchmark.common.env import BasicInfo


class StubLLM(al.AsyncLLM):
    def __init__(self):
        super().__init__(al.LLMConfig({
            "model": "stub", "key": "x", "base_url": "http://localhost:1",
            "temperature": 1, "top_p": 1,
        }))
        self.prompts = []

    async def __call__(self, prompt, **kw):
        self.prompts.append(prompt)
        # emit a fake event the way AsyncLLM would, including call meta
        from src.step_refresh import current_call_meta
        ev = {"role": "ImplementerAgent", "prompt_tokens": 1, "completion_tokens": 1}
        meta = current_call_meta.get()
        if meta:
            ev["meta"] = meta
        al._emit_event_sync(ev)
        return "DISCUSSION\nthinking\nNOTE\n(none)\nCOMMAND\nls"

    def get_usage_summary(self):
        return {}


async def run_mode(mode, board, tmp):
    llm = StubLLM()
    agent = SWEBenchImplementerAgent(
        llm=llm,
        task_instruction="fix the bug",
        context="ctx",
        thread_id=0,
        delegation_id=1,
        shared_lessons=board,
        refresh_mode=mode,
        memory=Memory(llm=llm, max_memory=8, max_obs_chars=2000),
    )
    agent.reset(BasicInfo(env_id="t", instruction="fix", action_space="",
                          max_steps=50, meta_data={"command_docs": "docs"}))
    await agent.step({"output": "obs step 1"}, [], current_step=1, max_steps=50)
    # peer + self write between steps
    await board.note(thread_id=1, type="FACT", content="peer found bug in bar.py:12", delegation_id=1)
    await board.note(thread_id=0, type="FACT", content="own note should not delta", delegation_id=1)
    await agent.step({"output": "obs step 2"}, [], current_step=2, max_steps=50)
    await agent.step({"output": "obs step 3"}, [], current_step=3, max_steps=50)
    return llm.prompts


async def main():
    tmp = Path(tempfile.mkdtemp())
    events = tmp / "events.jsonl"
    al.set_events_path(events)
    set_sink("deltas", tmp / "deltas.jsonl")

    marker = "\n==== Runtime State ====\n"
    for mode in ("legacy_full", "dispatch_only", "every_step"):
        board = SharedLessons(task_id="preflight", file_path=tmp / f"lessons_{mode}.jsonl",
                              feature_flags={"claims_enabled": False})
        await board.note(thread_id=1, type="FACT", content="pre-dispatch fact", delegation_id=1)
        prompts = await run_mode(mode, board, tmp)
        assert len(prompts) == 3
        has_delta = ["==== BOARD UPDATE" in p for p in prompts]
        if mode == "every_step":
            assert has_delta == [False, True, True], f"{mode}: {has_delta}"
            assert "peer found bug" in prompts[1]
            assert "own note should not delta" not in prompts[1]
            assert "BOARD UPDATES: While you work" in prompts[0]
        else:
            assert not any(has_delta), f"{mode}: unexpected delta section"
        if mode in ("dispatch_only", "every_step"):
            prefixes = {p[:p.find(marker)] for p in prompts}
            assert all(marker in p for p in prompts)
            assert len(prefixes) == 1, f"{mode}: prefix changed across steps"
            assert "pre-dispatch fact" in prompts[0]
            # post-dispatch peer fact must NOT be in the frozen snapshot section
            snap = prompts[2][:prompts[2].find(marker)]
            assert "peer found bug" not in snap, f"{mode}: snapshot not frozen"
        print(f"{mode}: OK")

    evs = [json.loads(l) for l in events.read_text().splitlines()]
    metas = [e.get("meta") for e in evs if e.get("meta")]
    assert any(m.get("refresh_mode") == "every_step" and m.get("board_len_seen") is not None
               for m in metas), "call meta missing board_len_seen"
    assert any(m.get("prefix_sha") for m in metas), "call meta missing prefix_sha"
    deltas = (tmp / "deltas.jsonl")
    assert deltas.exists() and deltas.read_text().strip(), "deltas.jsonl empty"
    d0 = json.loads(deltas.read_text().splitlines()[0])
    assert d0["n_new"] == 1 and d0["entries"][0]["writer_thread"] == 1
    print("events meta + deltas.jsonl: OK")
    print("PREFLIGHT PASSED")


if __name__ == "__main__":
    asyncio.run(main())
