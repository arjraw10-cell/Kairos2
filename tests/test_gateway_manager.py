from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from kairos.gateway.manager import GatewayManager
from kairos.gateway.repository import GatewayRepository


class FakeAgent:
    created = 0

    def __init__(self, workspace: str):
        type(self).created += 1
        self.workspace = workspace
        self.conversation_history = [{"role": "system", "content": "system"}]
        self.browser_manager = SimpleNamespace(is_open=False)
        self.terminal_manager = SimpleNamespace(terminals={})
        self.subagent_tool = None
        self.on_stream_start = None
        self.on_stream_token = None
        self.on_stream_end = None
        self.on_tool_call = None
        self.on_tool_result = None
        self.on_token_update = None
        self.on_compact = None
        self.interrupted = False

    def get_history(self):
        return list(self.conversation_history)

    def run(self, content: str, image_url=None):
        self.conversation_history.append({"role": "user", "content": content})
        self.conversation_history.append({"role": "assistant", "content": f"done: {content}"})
        return f"done: {content}"

    def interrupt(self):
        self.interrupted = True
        return None

    def compact(self):
        return "nothing to compact"


def test_manager_runs_and_persists_with_fake_agent(tmp_path: Path):
    async def scenario():
        manager = GatewayManager(
            GatewayRepository(tmp_path / "data"),
            max_concurrent_runs=1,
            agent_factory=FakeAgent,
        )
        conversation = manager.create_conversation(str(tmp_path / "workspace"))
        run = await manager.submit_message(conversation.id, "hello")
        for _ in range(100):
            if manager.repository.get_run(run.id).status == "completed":
                break
            await asyncio.sleep(0.01)
        assert manager.repository.get_run(run.id).status == "completed"
        history = manager.repository.load_history(conversation.id)
        assert history[-1]["content"] == "done: hello"
        await manager.shutdown()

    asyncio.run(scenario())


def test_non_forced_unload_rejection_does_not_poison_runtime(tmp_path: Path):
    async def scenario():
        manager = GatewayManager(
            GatewayRepository(tmp_path / "data"),
            max_concurrent_runs=1,
            agent_factory=FakeAgent,
        )
        conversation = manager.create_conversation(str(tmp_path / "workspace"))
        await manager.load_runtime(conversation.id)
        run = await manager.submit_message(conversation.id, "hello")
        try:
            await manager.unload_runtime(conversation.id)
        except RuntimeError:
            pass
        else:
            raise AssertionError("unload should reject an active or queued run")
        assert manager.get_runtime(conversation.id) is not None
        for _ in range(100):
            if manager.repository.get_run(run.id).status == "completed":
                break
            await asyncio.sleep(0.01)
        await manager.shutdown()

    asyncio.run(scenario())


def test_concurrent_loads_create_one_runtime(tmp_path: Path):
    async def scenario():
        FakeAgent.created = 0
        manager = GatewayManager(
            GatewayRepository(tmp_path / "data"),
            max_concurrent_runs=1,
            agent_factory=FakeAgent,
        )
        conversation = manager.create_conversation(str(tmp_path / "workspace"))
        runtimes = await asyncio.gather(
            *(manager.load_runtime(conversation.id) for _ in range(10))
        )
        assert len({id(runtime) for runtime in runtimes}) == 1
        assert FakeAgent.created == 1
        await manager.shutdown()

    asyncio.run(scenario())


class FakeBrowser:
    def __init__(self):
        self.is_open = True
        self.closes = 0

    def close(self):
        self.closes += 1
        self.is_open = False
        return "Browser closed."


async def _no_op(_event):
    return None


async def _wait_for(predicate, timeout=2.0):
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


def test_browser_closes_when_the_last_client_leaves(tmp_path: Path):
    async def scenario():
        manager = GatewayManager(GatewayRepository(tmp_path / "data"), max_concurrent_runs=1, agent_factory=FakeAgent)
        conversation = manager.create_conversation(str(tmp_path / "workspace"))
        runtime = await manager.load_runtime(conversation.id)
        browser = runtime.agent.browser_manager = FakeBrowser()
        loop = asyncio.get_running_loop()
        manager.subscribe(conversation.id, "cli", loop, _no_op)
        manager.subscribe(conversation.id, "phone", loop, _no_op)

        manager.unsubscribe(conversation.id, "phone")  # another client is still there
        await asyncio.sleep(0.1)
        assert browser.closes == 0

        manager.unsubscribe(conversation.id, "cli")
        assert await _wait_for(lambda: browser.closes == 1)

        # A client that comes back keeps the next browser open, even after a run.
        browser.is_open = True
        manager.subscribe(conversation.id, "cli", loop, _no_op)
        run = await manager.submit_message(conversation.id, "hello")
        assert await _wait_for(lambda: manager.repository.get_run(run.id).status == "completed")
        await asyncio.sleep(0.1)
        assert browser.closes == 1
        await manager.shutdown()

    asyncio.run(scenario())


def test_browser_is_not_closed_under_a_run_and_closes_when_it_ends(tmp_path: Path):
    import threading

    release = threading.Event()

    class SlowAgent(FakeAgent):
        def run(self, content, image_url=None):
            release.wait(5)
            return super().run(content, image_url)

    async def scenario():
        manager = GatewayManager(GatewayRepository(tmp_path / "data"), max_concurrent_runs=1, agent_factory=SlowAgent)
        conversation = manager.create_conversation(str(tmp_path / "workspace"))
        runtime = await manager.load_runtime(conversation.id)
        browser = runtime.agent.browser_manager = FakeBrowser()
        manager.subscribe(conversation.id, "cli", asyncio.get_running_loop(), _no_op)
        run = await manager.submit_message(conversation.id, "browse")
        assert await _wait_for(lambda: runtime.is_running)

        manager.unsubscribe(conversation.id, "cli")  # CLI closed mid-run
        await asyncio.sleep(0.2)
        assert browser.closes == 0

        release.set()
        assert await _wait_for(lambda: manager.repository.get_run(run.id).status == "completed")
        assert await _wait_for(lambda: browser.closes == 1)
        await manager.shutdown()

    asyncio.run(scenario())
