"""Services of an unloaded plugin load, in the default in-process mode."""

import asyncio

import pytest

from agent.context_engine import ContextEngine
from gateway.config import PlatformConfig
from gateway.platform_registry import platform_registry
from hermes_cli import plugins
from hermes_cli.plugin_sdk.adapters import DISPOSED_ERROR

_PLUGIN = """
from hermes_sdk import Plugin
from hermes_sdk.platform import ChatInfo, Platform, Receipt
from hermes_sdk.providers import ContextEngine

plugin = Plugin()


def count(services):
    services.state.set("n", (services.state.get("n") or 0) + 1)
    return str(services.state.get("n"))


class Chat:
    def __init__(self, services):
        self.services = services

    async def connect(self, dispatch, *, report_failure, is_reconnect):
        return True

    async def disconnect(self):
        count(self.services)

    async def send(self, message):
        return Receipt(True, message_id=count(self.services))

    async def get_chat_info(self, chat_id):
        return ChatInfo(chat_id, "dm")


class Engine(ContextEngine):
    name = "counting"

    def __init__(self, services):
        self.services = services

    def clone_for_agent(self):
        return Engine(self.services)

    def update_from_response(self, usage):
        return count(self.services)

    def should_compress(self, prompt_tokens=None):
        return False

    def compress(self, messages, *args, **kwargs):
        return messages


plugin.platform(Platform(name="chat", label="Chat", available=lambda: True, create=Chat))
plugin.provider(Engine)
"""


@pytest.fixture
def reload(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(tmp_path / "empty"))
    folder = tmp_path / "plugins" / "counter"
    folder.mkdir(parents=True)
    (folder / "plugin.yaml").write_text("name: counter\nversion: 1.0.0\nkind: standalone\ndescription: Counts\n")
    (folder / "__init__.py").write_text(_PLUGIN)

    def discover(enabled="counter"):
        (tmp_path / "config.yaml").write_text(
            f"plugins:\n  enabled: [{enabled}]\n  isolation: in_process\ncontext:\n  engine: counting\n")
        plugins.discover_plugins(force=True)
        assert not plugins.get_plugin_manager().failed_loads()

    discover()
    yield discover
    plugins.get_plugin_manager().unload()


def test_a_connected_chat_keeps_its_services_until_it_disconnects(reload):
    adapter = platform_registry.create_adapter("chat", PlatformConfig(enabled=True))

    async def exercise() -> None:
        assert await adapter.connect()
        for enabled, sent in (("counter", "1"), ("counter", "2"), ("", "3")):
            reload(enabled)  # what installing, updating or toggling any plugin does
            assert (await adapter.send("room", "hi")).message_id == sent
        await adapter.disconnect()  # what disabling the plugin leads to; it may still save its state
        with pytest.raises(RuntimeError, match=DISPOSED_ERROR):
            await adapter.send("room", "late")

    asyncio.run(exercise())


def test_an_agents_context_engine_keeps_its_services_only_while_its_plugin_is_enabled(reload):
    from agent.agent_init import _select_context_engine

    engine = _select_context_engine({"context": {"engine": "counting"}})
    assert isinstance(engine, ContextEngine) and engine.name == "counting"
    reload()
    assert engine.update_from_response({}) == "1"
    reload("")
    with pytest.raises(RuntimeError, match=DISPOSED_ERROR):
        engine.update_from_response({})
