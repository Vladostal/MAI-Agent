"""Hermes ACP client: a pool of agent processes keyed by app session.

There are no user accounts in MAI-Agent: the unit of context is the app
session id (a UUID string). Each app session maps to one Hermes session
(``hermes_session_id``); the conversation transcript and agent memory live
in Hermes' own session store (``state.db``). A stored session is restored
with ACP ``session/load``, which per the ACP spec replays the prior
transcript back to the client as ``session_update`` notifications вЂ” the
backend captures that replay as its history source instead of duplicating
the transcript in its own database.
"""

import asyncio
import logging
import os
import shlex
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from math import ceil
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from acp import PROTOCOL_VERSION, Client, RequestError, connect_to_agent
from acp.schema import (
    AgentMessageChunk,
    ClientCapabilities,
    Implementation,
    HttpMcpServer,
    RequestPermissionResponse,
    ImageContentBlock,
    TextContentBlock,
    UserMessageChunk,
)

from app.config import get_settings
from app.events import Event, Reason, emit_event
from app.model_guard import ModelGuard, Turn, UNAVAILABLE
from app.token_budget import BudgetExceeded, TokenBudget

logger = logging.getLogger(__name__)

_HERMES_ENVIRONMENT = (
    "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
    "LANG", "LC_ALL", "OPENAI_API_KEY", "HERMES_MODEL", "HERMES_BASE_URL",
    "HERMES_REASONING_EFFORT", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
    "TIRITH_ENABLED",
)


class HermesUnavailableError(RuntimeError):
    """Raised when the configured Hermes ACP process cannot be used."""


class HermesBusyError(HermesUnavailableError):
    """Capacity or same-session concurrency limit was reached."""


class HermesSessionLoadError(HermesUnavailableError):
    """The agent explicitly rejected loading a stored session."""


#: Instruction prepended to the ACP prompt when an image is attached.
#: Without it, the model may try to locate tooling for opening the image
#: instead of analyzing the inline pixels it already received.
IMAGE_INLINE_INSTRUCTION = (
    "К сообщению прикреплено изображение; оно передано тебе inline — пиксели доступны. "
    "Проанализируй изображение непосредственно, не вызывая инструменты и не читая файлы. "
    "Ответь по его содержимому.\n\n"
)


def with_image_instruction(text: str) -> str:
    """Return the prompt text with the inline-image instruction prepended."""
    return IMAGE_INLINE_INSTRUCTION + text


class HermesCallbacks(Client):
    """ACP client callbacks.

    During a prompt turn, assistant text chunks of the current turn are
    collected into ``messages``. While a stored session is being loaded
    (``replaying`` flag), the spec-mandated history replay is collected into
    ``replay`` as merged user/assistant messages вЂ” that is the backend's
    history source (Hermes is the single owner of the transcript).
    """

    def __init__(self) -> None:
        self.messages: list[str] = []
        self.replay: list[dict[str, str]] = []
        self.replaying = False

    def _append_replay(self, role: str, delta: str) -> None:
        if self.replay and self.replay[-1]["role"] == role:
            self.replay[-1]["content"] += delta
        else:
            self.replay.append({"role": role, "content": delta})

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        if self.replaying:
            if isinstance(update, UserMessageChunk) and isinstance(update.content, TextContentBlock):
                self._append_replay("user", update.content.text)
            elif isinstance(update, AgentMessageChunk) and isinstance(update.content, TextContentBlock):
                self._append_replay("assistant", update.content.text)
            return
        if isinstance(update, AgentMessageChunk) and isinstance(update.content, TextContentBlock):
            self.messages.append(update.content.text)

    async def request_permission(self, session_id: str, tool_call: Any, options: Any, **kwargs: Any):
        return RequestPermissionResponse(outcome={"outcome": "cancelled"})

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        raise RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        raise RequestError.method_not_found(method)


@dataclass
class HermesProcess:
    process: asyncio.subprocess.Process
    connection: Any
    callbacks: HermesCallbacks
    session_id: str
    guard: ModelGuard | None = None
    acp_total: int | None = 0
    last_used: float = field(default_factory=monotonic)
    #: Transcript for UI history: seeded from the session/load replay and
    #: appended to after each prompt turn.
    history: list[dict[str, str]] = field(default_factory=list)


@dataclass
class SessionLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


class HermesClientManager:
    def __init__(self) -> None:
        self._processes: dict[str, HermesProcess] = {}
        self._locks: dict[str, SessionLock] = {}
        self._starting = 0
        self._model_unavailable_until = 0.0

    @property
    def is_overloaded(self) -> bool:
        """Whether the Hermes process pool has reached 80% occupancy."""
        capacity = get_settings().hermes_max_processes
        occupied = len(self._processes) + self._starting
        return occupied >= max(1, ceil(capacity * 0.8))

    @property
    def model_available(self) -> bool:
        """Allow a probe after the short cooldown following an ACP failure."""
        return monotonic() >= self._model_unavailable_until

    @asynccontextmanager
    async def _session(self, session_id: str, reject_if_busy: bool = False):
        entry = self._locks.setdefault(session_id, SessionLock())
        entry.users += 1
        try:
            if reject_if_busy and entry.lock.locked():
                raise HermesBusyError("Another request is already running for this session")
            await entry.lock.acquire()
            try:
                yield
            finally:
                entry.lock.release()
        finally:
            entry.users -= 1
            if not entry.users:
                del self._locks[session_id]

    async def _stop_process(self, process: asyncio.subprocess.Process, connection: Any) -> None:
        if connection is not None:
            with suppress(Exception):
                await asyncio.wait_for(connection.close(), timeout=2)
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()

    async def _start(self, session_id: str, hermes_session_id: str | None) -> HermesProcess:
        settings = get_settings()
        if settings.acp_transport != "stdio":
            raise HermesUnavailableError("Only ACP stdio transport is supported")
        try:
            command = shlex.split(settings.hermes_command)
        except ValueError as exc:
            raise HermesUnavailableError("Invalid HERMES_COMMAND") from exc
        if not command:
            raise HermesUnavailableError("HERMES_COMMAND is empty")
        cwd = Path(settings.hermes_cwd).resolve()
        if not cwd.is_dir():
            raise HermesUnavailableError(f"Hermes working directory does not exist: {cwd}")

        environment = {key: os.environ[key] for key in _HERMES_ENVIRONMENT if key in os.environ}
        emit_event(Event.SECURITY_BOUNDARY, Reason.HERMES_ENV_FILTERED, service="hermes")
        if settings.llm_api_key:
            environment.setdefault("OPENAI_API_KEY", settings.llm_api_key)
        if settings.ai_api_ca_bundle:
            for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
                if not environment.get(name):
                    environment[name] = settings.ai_api_ca_bundle
        if settings.hermes_home:
            environment["HOME"] = settings.hermes_home
        identity = {}
        if settings.hermes_user:
            identity = {
                "user": settings.hermes_user, "group": settings.hermes_user,
                "extra_groups": (), "umask": 0o077,
            }
        upstream = settings.hermes_base_url or settings.llm_base_url
        guard = ModelGuard(upstream, environment.get("OPENAI_API_KEY") or settings.llm_api_key or "")
        try:
            await guard.start()
            # The local hop waits for up to two 25 s upstream attempts.
            environment.update(
                HERMES_BASE_URL=guard.base, OPENAI_API_KEY=guard.secret,
                MAI_MODEL_GUARD_URL=guard.base,
                HERMES_API_TIMEOUT="55", HERMES_DISABLE_LAZY_INSTALLS="1",
            )
            environment["NO_PROXY"] = environment.get("NO_PROXY", "") + ",127.0.0.1"
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=str(cwd),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                # ACP JSON lines can include long tool results and image data.
                limit=50 * 1024 * 1024,
                env=environment,
                **identity,
            )
        except (Exception, asyncio.CancelledError) as exc:
            await guard.close()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise HermesUnavailableError("Unable to start Hermes ACP") from exc

        connection = None
        try:
            if process.stdin is None or process.stdout is None:
                raise HermesUnavailableError("Hermes ACP process did not expose stdio pipes")
            callbacks = HermesCallbacks()
            connection = connect_to_agent(
                callbacks, process.stdin, process.stdout, use_unstable_protocol=True
            )
            timeout = settings.acp_startup_timeout_seconds
            await asyncio.wait_for(
                connection.initialize(
                    protocol_version=PROTOCOL_VERSION,
                    client_capabilities=ClientCapabilities(),
                    client_info=Implementation(name="mai-agent-backend", version="0.1.0"),
                ),
                timeout=timeout,
            )
            mcp_server = HttpMcpServer(
                name="mai-agent",
                url=settings.mcp_public_url,
                headers=[{
                    "name": "Authorization",
                    "value": f"Bearer {settings.mcp_api_key.get_secret_value()}",
                }],
                type="http",
            )
            if hermes_session_id is None:
                session = await asyncio.wait_for(
                    connection.new_session(cwd=str(cwd), mcp_servers=[mcp_server]),
                    timeout=timeout,
                )
                hermes_session_id = session.session_id
                history: list[dict[str, str]] = []
            else:
                try:
                    callbacks.replaying = True
                    try:
                        loaded = await asyncio.wait_for(
                            connection.load_session(
                                cwd=str(cwd),
                                session_id=hermes_session_id,
                                mcp_servers=[mcp_server],
                            ),
                            timeout=timeout,
                        )
                    finally:
                        callbacks.replaying = False
                except RequestError as exc:
                    raise HermesSessionLoadError("Hermes rejected the stored session") from exc
                # Hermes returns null for a missing session. ACP SDK 0.9
                # converts it into an empty LoadSessionResponse.
                if loaded is None or not loaded.model_fields_set:
                    raise HermesSessionLoadError("Hermes no longer has the stored session")
                history = list(callbacks.replay)
            return HermesProcess(
                process, connection, callbacks, hermes_session_id, guard=guard, history=history
            )
        except (HermesUnavailableError, asyncio.CancelledError):
            await self._stop_process(process, connection)
            await guard.close()
            raise
        except Exception as exc:
            await self._stop_process(process, connection)
            await guard.close()
            detail = (
                "Hermes ACP startup timed out"
                if isinstance(exc, TimeoutError) else "Hermes ACP startup failed"
            )
            raise HermesUnavailableError(detail) from exc

    async def _open(self, session_id: str, previous_id: str | None) -> HermesProcess:
        entry = self._processes.get(session_id)
        if entry is not None and entry.process.returncode is None:
            return entry
        await self._close_unlocked(session_id)
        await self.close_idle()
        if len(self._processes) + self._starting >= get_settings().hermes_max_processes:
            raise HermesBusyError("Hermes is busy. Please retry.")
        self._starting += 1
        try:
            try:
                entry = await self._start(session_id, previous_id)
            except HermesSessionLoadError:
                # Hermes lost the stored session (e.g. its state store was
                # reset): start fresh; long-term MEMORY.md survives in the
                # profile, the transcript does not.
                logger.info("Opening a fresh Hermes session for app session %s", session_id)
                entry = await self._start(session_id, None)
            self._processes[session_id] = entry
            return entry
        finally:
            self._starting -= 1

    async def start_session(self, session_id: str) -> str:
        async with self._session(session_id):
            return (await self._open(session_id, None)).session_id

    async def reset_session(self, session_id: str) -> str:
        """Create a brand-new Hermes session for the app session.

        Used by the Telegram ``/new`` command: the previous live process is
        terminated and a fresh ``new_session`` is opened, so the chat
        continues with a clean context. The old Hermes session itself is not
        deleted вЂ” it stays in Hermes' own store (``state.db``); only the
        live binding changes.
        """
        async with self._session(session_id):
            await self._close_unlocked(session_id)
            return (await self._open(session_id, None)).session_id

    async def prompt(
        self,
        session_id: str,
        hermes_session_id: str | None,
        text: str,
        content_blocks: dict[str, str] | None = None,
        *,
        user_key: str | None = None,
    ) -> tuple[str, str]:
        async with self._session(session_id, reject_if_busy=True):
            user_key = user_key or "session:" + session_id
            turn = Turn(TokenBudget(hermes_session_id or session_id, user_key))
            # Reloading a cancelled process takes time too. Leave a second
            # for ACP cancellation instead of starting a fresh 60 s timer.
            timeout = get_settings().acp_prompt_timeout_seconds
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout - min(1, timeout / 10)
            try:
                async with asyncio.timeout_at(deadline):
                    await asyncio.to_thread(turn.budget.check)
                    entry = await self._open(session_id, hermes_session_id)
            except TimeoutError:
                turn.stop("acp_timeout")
                return turn.fallback, hermes_session_id
            except BudgetExceeded as exc:
                turn.stop(exc.reason)
                return turn.fallback, hermes_session_id
            except SQLAlchemyError:
                turn.stop("budget_storage")
                return turn.fallback, hermes_session_id
            if entry.session_id != hermes_session_id:
                turn.budget = TokenBudget(entry.session_id, user_key)
            entry.callbacks.messages.clear()
            prompt_blocks: list[Any] = [TextContentBlock(type="text", text=text)]
            if content_blocks is not None:
                prompt_blocks.append(
                    ImageContentBlock(
                        type="image",
                        data=content_blocks["data"],
                        mime_type=content_blocks["mime_type"],
                    )
                )
            if entry.guard:
                entry.guard.turn = turn
            task = asyncio.create_task(entry.connection.prompt(
                session_id=entry.session_id, prompt=prompt_blocks
            ))
            stopped = asyncio.create_task(turn.stopped.wait())
            try:
                done, _ = await asyncio.wait(
                    [task, stopped], timeout=max(0, deadline - loop.time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    turn.stop("acp_timeout")
                if turn.stopped.is_set():
                    # Hermes 0.19 can carry an interrupted prompt into the next
                    # request. Reload the saved session in a clean process.
                    with suppress(Exception):
                        async with asyncio.timeout(1):
                            await entry.connection.cancel(session_id=entry.session_id)
                            await asyncio.shield(task)
                    await self._close_unlocked(session_id)
                    return turn.fallback, entry.session_id
                response = task.result()
                if entry.guard:
                    entry.guard.turn = None
                usage = getattr(response, "usage", None)
                # Hermes 0.19 reports cumulative usage for the live process.
                total = getattr(usage, "total_tokens", None)
                delta = None
                if type(total) is int and total >= 0:
                    if entry.acp_total is not None and total >= entry.acp_total:
                        delta = total - entry.acp_total
                    entry.acp_total = total
                else:
                    entry.acp_total = None
                async with turn.lock:
                    await turn.reconcile(delta)
                logger.info("model_turn steps=%s acp_delta=%s tokens=%s",
                            turn.steps, delta, turn.tokens if turn.usage_complete else None)
                if turn.stopped.is_set():
                    await self._close_unlocked(session_id)
                    return turn.fallback, entry.session_id
            except SQLAlchemyError:
                await self._close_unlocked(session_id)
                turn.stop("budget_storage")
                return turn.fallback, entry.session_id
            except asyncio.CancelledError:
                await self._close_unlocked(session_id)
                raise
            except Exception as exc:
                self._model_unavailable_until = monotonic() + 30
                await self._close_unlocked(session_id)
                detail = (
                    "Hermes ACP prompt timed out"
                    if isinstance(exc, TimeoutError) else "Hermes ACP prompt failed"
                )
                raise HermesUnavailableError(detail) from exc
            finally:
                if entry.guard:
                    entry.guard.turn = None
                for pending in (task, stopped):
                    pending.cancel()
                await asyncio.gather(task, stopped, return_exceptions=True)
                entry.last_used = monotonic()
            if response.stop_reason == "cancelled":
                raise HermesUnavailableError("Hermes ACP prompt was cancelled")
            if response.stop_reason not in ("end_turn", "max_tokens"):
                logger.warning("Hermes ACP prompt stop_reason=%s", response.stop_reason)
            answer = "".join(entry.callbacks.messages).strip()
            if answer.startswith(("API call failed", "Error:", "HTTP 5", "Invalid API response")):
                logger.warning("model_stop reason=hermes_error")
                answer = UNAVAILABLE
                self._model_unavailable_until = monotonic() + 30
            else:
                self._model_unavailable_until = 0.0
            if answer:
                entry.history.append({"role": "user", "content": text})
                entry.history.append({"role": "assistant", "content": answer})
            # An empty turn can still have invoked tools. Let the caller show
            # the failure instead of automatically repeating the action.
            return answer, entry.session_id

    async def history(self, session_id: str, hermes_session_id: str | None) -> list[dict[str, str]]:
        """Return the session transcript as captured from Hermes.

        Served from the warm process cache when one exists; otherwise the
        stored session is loaded (ACP replay) and the captured transcript
        returned.
        """
        if hermes_session_id is None:
            return []
        async with self._session(session_id, reject_if_busy=True):
            entry = await self._open(session_id, hermes_session_id)
            return [dict(item) for item in entry.history]

    async def close_session(self, session_id: str, reject_if_busy: bool = False) -> None:
        """Terminate the live Hermes process for a session (if any)."""
        async with self._session(session_id, reject_if_busy=reject_if_busy):
            await self._close_unlocked(session_id)

    async def _close_unlocked(self, session_id: str) -> None:
        entry = self._processes.pop(session_id, None)
        if entry is not None:
            await self._stop_process(entry.process, entry.connection)
            if entry.guard:
                await entry.guard.close()

    async def close_idle(self) -> None:
        deadline = monotonic() - get_settings().hermes_idle_timeout_seconds
        for session_id, entry in list(self._processes.items()):
            if session_id in self._locks or self._processes.get(session_id) is not entry:
                continue
            if entry.process.returncode is not None or entry.last_used <= deadline:
                async with self._session(session_id):
                    await self._close_unlocked(session_id)

    async def reap_idle(self) -> None:
        while True:
            await asyncio.sleep(30)
            await self.close_idle()

    async def close_all(self) -> None:
        for session_id in list(self._processes):
            async with self._session(session_id):
                await self._close_unlocked(session_id)


hermes_manager = HermesClientManager()
