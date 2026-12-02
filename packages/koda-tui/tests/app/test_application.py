from __future__ import annotations

import asyncio
from copy import replace
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

from prompt_toolkit.keys import Keys
from structlog.testing import capture_logs

from koda.agent import Turn
from koda.llm import (
    ApiKeyCredential,
    Catalog,
    CredentialsError,
    LLMConfigurationError,
    LLMOptions,
    LLMRateLimitError,
    Model,
    ProviderCredential,
    Thinking,
    ThinkingOption,
)
from koda.sessions import InMemorySessionStore
from koda_tui import strings
from koda_tui.app.application import KodaTuiApp
from koda_tui.app.keybindings import create_keybindings
from koda_tui.appearance import RGBColor
from koda_tui.settings import AgentSettings, Settings, TuiSettings
from koda_tui.state import PendingInput

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import pytest
    from pydantic import BaseModel

    from koda.llm.types import LLMEvent, LLMRequest, LLMResponse
    from koda.messages import AssistantMessage


class _Credentials(dict[str, ProviderCredential]):
    def get_credential(self, key: str) -> ProviderCredential | None:
        return self.get(key)

    def set_credential(self, key: str, credential: ProviderCredential) -> None:
        self[key] = credential


class _UnreadableCredentials(_Credentials):
    def get_credential(self, key: str) -> ProviderCredential | None:
        raise CredentialsError(Path("credentials.json"), PermissionError("denied"))


def _connected() -> _Credentials:
    """An OpenAI API key."""
    return _Credentials({"openai:api-key": ApiKeyCredential(type="api_key", value="key")})


class _FakeLLM:
    """Ends every response without output, or fails with ``error``, and remembers the
    last request."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.last_request: LLMRequest | None = None

    async def generate_stream(self, request: LLMRequest) -> AsyncIterator[LLMEvent]:
        self.last_request = request
        if self.error is not None:
            raise self.error
        return
        yield

    async def generate(self, request: LLMRequest) -> LLMResponse[AssistantMessage]:
        raise NotImplementedError

    async def generate_structured(
        self,
        request: LLMRequest,
        schema: type[BaseModel],
    ) -> LLMResponse[BaseModel]:
        raise NotImplementedError


class _Connect:
    """Connects every model to the same fake ``llm``, counting the connections."""

    def __init__(self, llm: _FakeLLM) -> None:
        self.llm = llm
        self.calls = 0
        self.options: LLMOptions | None = None

    async def __call__(self, model: Model, options: LLMOptions) -> _FakeLLM:
        self.calls += 1
        self.options = options
        await asyncio.sleep(0)
        return self.llm


_SETTINGS = Settings(
    agent_settings=AgentSettings(provider="openai", model="gpt-5.2"),
    tui_settings=TuiSettings(theme="terminal-dark"),
)


def _make_app(
    workspace: Path = Path("/workspace"),
    settings: Settings = _SETTINGS,
    credentials: _Credentials | None = None,
    llm: _FakeLLM | None = None,
) -> tuple[KodaTuiApp, _Connect]:
    connect = _Connect(llm or _FakeLLM())
    credentials = _connected() if credentials is None else credentials
    catalog, _warnings = Catalog.load(credentials)
    app = KodaTuiApp(
        settings,
        workspace,
        catalog=catalog,
        credentials=credentials,
        store=InMemorySessionStore(),
        connect=connect,
    )
    return app, connect


def test_new_settings_are_saved_and_shown() -> None:
    credentials = _connected()
    credentials["bergetai:api-key"] = ApiKeyCredential(type="api_key", value="key")
    app, _ = _make_app(credentials=credentials)
    agent_settings = replace(
        app.state.settings.agent_settings,
        provider="bergetai",
        model="zai-org/GLM-4.7-FP8",
    )
    app.update_settings(replace(app.state.settings, agent_settings=agent_settings))

    assert app.state.active_model is not None
    assert app.state.active_model.id == "zai-org/GLM-4.7-FP8"
    assert Settings.load() == app.state.settings


def test_a_new_theme_redraws_without_asking_the_terminal_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _make_app()
    ask_background = Mock()
    invalidate = Mock()
    monkeypatch.setattr(app._terminal, "ask_background", ask_background)  # noqa: SLF001
    monkeypatch.setattr(app, "invalidate", invalidate)

    tui_settings = replace(app.state.settings.tui_settings, theme="auto")
    app.update_settings(replace(app.state.settings, tui_settings=tui_settings))

    assert app.appearance.theme == "auto"
    ask_background.assert_not_called()
    invalidate.assert_called_once_with()


def test_terminal_background_response_is_stored_for_any_theme(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = _make_app()
    invalidate = Mock()
    monkeypatch.setattr(app, "invalidate", invalidate)

    app.on_terminal_background(RGBColor(0, 0, 128))

    assert app.appearance.terminal_background == (0, 0, 128)
    invalidate.assert_called_once_with()


def _thinking_model() -> Model:
    return Model(
        id="gpt-5.2",
        name="GPT 5.2",
        provider="openai",
        thinking=Thinking(
            (
                ThinkingOption(id="none", label="None"),
                ThinkingOption(id="low", label="Low"),
                ThinkingOption(id="high", label="High"),
            ),
        ),
    )


def test_cycle_thinking_moves_to_the_next_level_and_wraps_around() -> None:
    app, _ = _make_app()
    app.update_settings = Mock()
    model = _thinking_model()
    app.state.active_model = model

    agent_settings = replace(app.state.settings.agent_settings, thinking="none")
    app.state.settings = replace(app.state.settings, agent_settings=agent_settings)
    app.cycle_thinking()
    assert app.update_settings.call_args.args[0].agent_settings.thinking == "low"

    agent_settings = replace(app.state.settings.agent_settings, thinking="high")
    app.state.settings = replace(app.state.settings, agent_settings=agent_settings)
    app.cycle_thinking()
    assert app.update_settings.call_args.args[0].agent_settings.thinking == "none"


def test_cycle_thinking_does_nothing_without_a_model() -> None:
    app, _ = _make_app()
    app.update_settings = Mock()
    app.state.active_model = None
    app.cycle_thinking()
    app.update_settings.assert_not_called()


def _escape(app: KodaTuiApp):
    (binding,) = create_keybindings(app).get_bindings_for_keys((Keys.Escape,))
    return binding


def test_escape_sends_whats_queued_now() -> None:
    app, _ = _make_app()
    app.outbox = Mock()
    app.state.turn = Turn(running=True)
    app.state.pending_inputs = [PendingInput("next")]
    escape = _escape(app)
    assert escape.filter()
    escape.handler(Mock())
    app.outbox.send_now.assert_called_once_with()
    app.outbox.cancel.assert_not_called()


def test_escape_with_nothing_queued_interrupts_the_response() -> None:
    app, _ = _make_app()
    app.outbox = Mock()
    app.state.turn = Turn(running=True)
    escape = _escape(app)
    assert escape.filter()
    escape.handler(Mock())
    app.outbox.cancel.assert_called_once_with()
    app.outbox.send_now.assert_not_called()


def test_escape_is_free_for_others_while_idle() -> None:
    app, _ = _make_app()
    assert not _escape(app).filter()


async def test_a_settings_change_that_changes_how_the_model_is_asked_connects_anew() -> None:
    app, connect = _make_app()
    await _respond(app)
    app.invalidate = Mock()

    agent_settings = replace(app.state.settings.agent_settings, web_search=True)
    app.update_settings(replace(app.state.settings, agent_settings=agent_settings))

    app.invalidate.assert_called_once_with()
    await _respond(app)
    assert connect.calls == 2


def test_writing_a_message_takes_back_a_press_of_ctrl_c() -> None:
    app, _ = _make_app()
    app.outbox = Mock()
    app.exit_prompt.confirm()

    app.submit("hello", alternate=False)

    assert not app.state.exit_requested
    app.outbox.submit.assert_called_once_with("hello", steer=False)


async def _respond(app: KodaTuiApp, text: str = "hello") -> list[object]:
    return [event async for event in app.respond(text)]


class TestAgent:
    """The agent the app builds for the current session, from the settings."""

    async def test_responding_saves_the_session(self) -> None:
        app, _ = _make_app()

        await _respond(app)

        [saved] = app._store.list_sessions()  # noqa: SLF001
        assert saved.session_id == app.state.session.session_id

    async def test_the_llm_is_kept_while_the_model_and_options_stay(self) -> None:
        app, connect = _make_app()

        await _respond(app)
        await _respond(app)

        assert connect.calls == 1

    async def test_each_turn_reads_the_workspace_instructions_anew(self, tmp_path: Path) -> None:
        (tmp_path / "AGENTS.md").write_text("First instructions.", encoding="utf-8")
        app, connect = _make_app(tmp_path)
        await _respond(app)

        (tmp_path / "AGENTS.md").write_text("Second instructions.", encoding="utf-8")
        await _respond(app)

        assert connect.llm.last_request is not None
        assert "Second instructions." in (connect.llm.last_request.instructions or "")

    async def test_thinking_resolves_to_the_models_first_mode(self) -> None:
        credentials = _connected()
        credentials["anthropic:api-key"] = ApiKeyCredential(type="api_key", value="key")
        agent_settings = replace(
            _SETTINGS.agent_settings,
            provider="anthropic",
            model="claude-fable-5",
        )
        app, connect = _make_app(
            settings=replace(_SETTINGS, agent_settings=agent_settings),
            credentials=credentials,
        )

        await _respond(app)

        assert connect.options is not None
        assert connect.options.thinking == "low"

    async def test_responding_without_a_selected_model_fails_where_the_turn_failed(self) -> None:
        agent_settings = replace(_SETTINGS.agent_settings, model=None)
        app, _ = _make_app(settings=replace(_SETTINGS, agent_settings=agent_settings))

        await _respond(app)

        [failed] = app.state.errors
        assert isinstance(failed.error, LLMConfigurationError)
        assert failed.at == len(app.state.session.messages)

    async def test_an_unexpected_failure_is_shown_and_logged(self) -> None:
        app, _ = _make_app(llm=_FakeLLM(KeyError("max")))

        with capture_logs() as logs:
            await _respond(app)

        [failed] = app.state.errors
        assert isinstance(failed.error, KeyError)
        assert [log["event"] for log in logs if log["log_level"] == "error"] == [
            "turn_failed_unexpectedly",
        ]

    async def test_an_expected_failure_is_shown_and_logged_as_a_warning(self) -> None:
        error = LLMRateLimitError("openai", RuntimeError("quota hit"))
        app, _ = _make_app(llm=_FakeLLM(error))

        with capture_logs() as logs:
            await _respond(app)

        [failed] = app.state.errors
        assert isinstance(failed.error, LLMRateLimitError)
        assert [(log["event"], log["log_level"]) for log in logs] == [("turn_failed", "warning")]


class TestStatus:
    """What stops Koda from responding, and the model it responds with."""

    def test_the_selected_connected_model_is_active(self) -> None:
        app, _ = _make_app()

        assert app.state.issue is None
        assert app.state.active_model is not None
        assert app.state.active_model.id == "gpt-5.2"
        assert [provider.id for provider in app.state.connected_providers] == ["openai"]

    def test_setup_is_required_without_credentials(self) -> None:
        app, _ = _make_app(credentials=_Credentials())
        assert app.state.issue == strings.Screen.Status.SETUP_REQUIRED

    def test_selection_is_required_without_a_model(self) -> None:
        agent_settings = replace(_SETTINGS.agent_settings, model=None)
        app, _ = _make_app(settings=replace(_SETTINGS, agent_settings=agent_settings))

        assert app.state.issue == strings.Screen.Status.SELECTION_REQUIRED
        assert app.state.active_model is None

    def test_an_unknown_model_is_not_found(self) -> None:
        agent_settings = replace(_SETTINGS.agent_settings, model="missing")
        app, _ = _make_app(settings=replace(_SETTINGS, agent_settings=agent_settings))
        assert app.state.issue == strings.Screen.Status.MODEL_NOT_FOUND

    def test_a_model_of_an_unconnected_provider_is_not_connected(self) -> None:
        agent_settings = replace(
            _SETTINGS.agent_settings,
            provider="bergetai",
            model="google/gemma-4-31B-it",
        )
        app, _ = _make_app(settings=replace(_SETTINGS, agent_settings=agent_settings))
        assert app.state.issue == strings.Screen.Status.MODEL_NOT_CONNECTED

    def test_an_unreadable_credentials_file_is_reported(self) -> None:
        app, _ = _make_app(credentials=_UnreadableCredentials())

        assert app.state.issue == strings.Screen.Status.CREDENTIALS_UNREADABLE
        assert app.state.connected_providers == []


class TestUnexpectedErrors:
    """A bug outside a turn stops Koda, for main to report."""

    async def test_a_bug_stops_koda_with_it(self) -> None:
        app, _ = _make_app()
        app._app = Mock(is_done=False)  # noqa: SLF001 - as if running
        error = RuntimeError("boom")

        app._stop(asyncio.get_running_loop(), {"exception": error})  # noqa: SLF001

        app._app.exit.assert_called_once_with(exception=error)  # noqa: SLF001

    async def test_anything_else_goes_to_asyncios_own_handler(self) -> None:
        app, _ = _make_app()
        app._app = Mock(is_done=True)  # noqa: SLF001 - already stopping
        loop = Mock()
        context = {"message": "at exit", "exception": RuntimeError("boom")}

        app._stop(loop, context)  # noqa: SLF001

        app._app.exit.assert_not_called()  # noqa: SLF001
        loop.default_exception_handler.assert_called_once_with(context)
