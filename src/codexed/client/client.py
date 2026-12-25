"""Codex app-server client."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import inspect
import logging
from typing import TYPE_CHECKING, Any
import uuid
from warnings import deprecated

from pydantic import TypeAdapter, ValidationError

from codexed.client.account import CodexAccount
from codexed.client.dispatch import Dispatch
from codexed.client.fs import CodexFS
from codexed.client.marketplace import CodexMarketPlace
from codexed.client.plugin import CodexPlugin
from codexed.client.skills import CodexSkills
from codexed.exceptions import TurnFailedError
from codexed.helpers import merge_config
from codexed.models import (
    AccountRateLimitsUpdatedMessage,
    AppsListParams,
    AppsListResponse,
    CollaborationModeListResponse,
    CommandExecParams,
    CommandExecResponse,
    CommandExecTerminateParams,
    ConfigBatchWriteParams,
    ConfigReadParams,
    ConfigReadResponse,
    ConfigRequirementsReadResponse,
    ConfigValueWriteParams,
    ConfigWriteResponse,
    ExperimentalFeatureListParams,
    ExperimentalFeatureListResponse,
    ExternalAgentConfigDetectParams,
    ExternalAgentConfigDetectResponse,
    ExternalAgentConfigImportParams,
    FeedbackUploadParams,
    FeedbackUploadResponse,
    ListMcpServerStatusParams,
    ListMcpServerStatusResponse,
    McpResourceReadParams,
    McpResourceReadResponse,
    McpServerOauthLoginParams,
    McpServerOauthLoginResponse,
    ModelListParams,
    ModelListResponse,
    RealtimeVoicesList,
    ServerRequestResolvedMessage,
    ThreadDeleteParams,
    ThreadForkParams,
    ThreadListParams,
    ThreadListResponse,
    ThreadLoadedListParams,
    ThreadLoadedListResponse,
    ThreadMetadataListParams,
    ThreadMetadataListResponse,
    ThreadReadParams,
    ThreadReadResponse,
    ThreadRealtimeClosedMessage,
    ThreadRealtimeListVoicesResponse,
    ThreadResponse,
    ThreadResumeParams,
    ThreadStartParams,
    ThreadTurnsListParams,
    ThreadTurnsListResponse,
    TurnInterruptParams,
    WarningNotification,
    codex_event_adapter,
)
from codexed.models.mcp_server import ResourceContents
from codexed.models.v2_protocol import (
    ThreadArchivedMessage,
    ThreadClosedMessage,
    ThreadDeletedMessage,
)
from codexed.request_handlers import (
    SERVER_REQUEST_COMMAND_APPROVAL,
    SERVER_REQUEST_DYNAMIC_TOOL_CALL,
    SERVER_REQUEST_FILE_CHANGE_APPROVAL,
    SERVER_REQUEST_MCP_ELICITATION,
    SERVER_REQUEST_PERMISSIONS_APPROVAL,
    SERVER_REQUEST_SKILL_APPROVAL,
    SERVER_REQUEST_TYPES,
    SERVER_REQUEST_USER_INPUT,
    create_auto_approve_dict,
)
from codexed.transport import StdioTransport


if TYPE_CHECKING:
    from typing import Self

    from codexed.client.session import Session
    from codexed.models import (
        AppInfo,
        ApprovalsReviewer,
        AskForApproval,
        CodexEvent,
        CollaborationModeMask,
        ConfigEdit,
        ConfigRequirements,
        DynamicToolSpec,
        ExperimentalFeature,
        ExternalAgentConfigMigrationItem,
        McpServerConfig,
        McpServerStatusDetail,
        MergeStrategy,
        Personality,
        SandboxMode,
        SandboxPolicy,
        SortDirection,
        ThreadSortKey,
        ThreadSource,
        ThreadSourceKind,
        ThreadStartSource,
        ToolConfig,
        TurnEnvironmentParams,
        TurnItemsView,
    )
    from codexed.models.v2_protocol import ThreadListCwdFilter
    from codexed.request_handlers import (
        ApprovalHandler,
        DynamicToolCallHandler,
        HandlerMethod,
        McpElicitationHandler,
        ServerRequestHandler,
        UserInputHandler,
    )
    from codexed.transport import Transport

logger = logging.getLogger(__name__)

TERMINATE_COMMAND_TIMEOUT = 5.0
"""Seconds a cancelled ``command_exec`` waits for its ``command/exec/terminate``."""

type EventListener = Callable[[CodexEvent], Awaitable[None] | None]
"""Receives events that belong to no running turn."""


class CodexClient:
    """Client for the Codex app-server JSON-RPC protocol.

    Manages the subprocess lifecycle and provides async methods for:
    - Thread management (conversations)
    - Turn management (message exchanges)
    - Event streaming via notifications
    """

    def __init__(
        self,
        codex_command: str = "codex",
        profile: str | None = None,
        env_vars: dict[str, str] | None = None,
        mcp_servers: Mapping[str, McpServerConfig] | None = None,
        on_approval: ApprovalHandler | None = None,
        on_user_input: UserInputHandler | None = None,
        on_dynamic_tool_call: DynamicToolCallHandler | None = None,
        on_mcp_elicitation: McpElicitationHandler | None = None,
        mcp_elicitation_for_approvals: bool = False,
        transport: Transport | None = None,
    ) -> None:
        """Initialize the Codex app-server client.

        Args:
            codex_command: Path to the codex binary (default: "codex")
            profile: Optional Codex profile to use
            env_vars: Optional environment variables to set for the Codex process.
            mcp_servers: Optional MCP servers to inject programmatically.
                Keys are server names, values are server configurations. They are passed
                on the command line of the app-server, which other users of the machine can
                usually read: use ``bearer_token_env_var`` for secrets, or pass the servers
                per thread (``thread_start(mcp_servers=...)``).
            on_approval: Handler for all approval requests
                (command execution, file change, additional permissions).
            on_user_input: Handler for tool user input requests.
            on_dynamic_tool_call: Handler for dynamic tool call requests.
            on_mcp_elicitation: Handler for MCP elicitation requests.
            mcp_elicitation_for_approvals: If True, explicitly enables the Codex
                ``tool_call_mcp_elicitation`` feature flag so MCP tool approval prompts
                go through ``mcpServer/elicitation/request`` (empty schema; context is in
                ``_meta``). When False (the default), ``tool_call_mcp_elicitation`` is
                left at Codex's default whenever an elicitation handler is registered
                (via *on_mcp_elicitation*, ``register_handler``, or
                ``set_auto_approve()``), and turned off (unless ``config`` sets it) when
                no elicitation handler is registered so ``on_user_input`` receives MCP
                tool approvals instead.
            transport: Pre-configured transport instance. If provided,
                ``codex_command``, ``profile``, ``env_vars``, and ``mcp_servers``
                are ignored (they are only used to build the default
                ``StdioTransport``).  Pass a ``WebSocketTransport`` here to
                connect to a remote app-server.
        """
        tp = transport or StdioTransport(
            command=codex_command,
            profile=profile,
            env_vars=env_vars,
            mcp_servers=mcp_servers,
        )
        # On the command line of the app-server: `merge_config` needs them for the threads
        self._mcp_servers = tp._mcp_servers if isinstance(tp, StdioTransport) else {}
        self.dispatch = Dispatch(
            tp,
            on_notification=self._handle_notification,
            on_server_request=self._handle_server_request,
            on_close=self._handle_close,
        )
        self._turn_queues: dict[str, list[asyncio.Queue[CodexEvent | Exception | None]]] = {}
        # Turn events that arrive while a turn/start (or review/start) request is pending: the
        # response and the first events can come in one read, before the stream has its queue.
        # Also those of a turn with queues, as the pending request can join it. The flag says
        # whether a stream got the item.
        self._pending_turn_starts = 0
        self._turn_buffer: list[tuple[str, CodexEvent | Exception, bool]] = []
        self._realtime_queues: dict[str, asyncio.Queue[CodexEvent | None]] = {}
        self._event_listeners: list[EventListener] = []
        self._active_threads: set[str] = set()
        self._mcp_elicitation_enabled = on_mcp_elicitation is not None
        self._mcp_elicitation_for_approvals = mcp_elicitation_for_approvals
        self._server_request_handlers: dict[str, ServerRequestHandler] = {}
        # Notification methods that already failed validation once (logged at WARNING once).
        self._invalid_notification_methods: set[str] = set()
        self.account = CodexAccount(self)
        self.fs = CodexFS(self)
        self.plugins = CodexPlugin(self)
        self.marketplace = CodexMarketPlace(self)
        self.skills = CodexSkills(self)
        if on_approval:
            self.register_handler(SERVER_REQUEST_COMMAND_APPROVAL, on_approval)  # ty: ignore[invalid-argument-type]
            self.register_handler(SERVER_REQUEST_FILE_CHANGE_APPROVAL, on_approval)  # ty: ignore[invalid-argument-type]
            self.register_handler(SERVER_REQUEST_PERMISSIONS_APPROVAL, on_approval)  # ty: ignore[invalid-argument-type]
            self.register_handler(SERVER_REQUEST_SKILL_APPROVAL, on_approval)  # ty: ignore[invalid-argument-type]
        if on_user_input:
            self.register_handler(SERVER_REQUEST_USER_INPUT, on_user_input)  # ty: ignore[invalid-argument-type]
        if on_dynamic_tool_call:
            self.register_handler(SERVER_REQUEST_DYNAMIC_TOOL_CALL, on_dynamic_tool_call)  # ty: ignore[invalid-argument-type]
        if on_mcp_elicitation:
            self.register_handler(SERVER_REQUEST_MCP_ELICITATION, on_mcp_elicitation)  # ty: ignore[invalid-argument-type]

    async def __aenter__(self) -> Self:
        """Async context manager entry - starts the app-server."""
        import codexed
        from codexed.models import ClientInfo, InitializeCapabilities, InitializeParams

        # Entered twice, "initialize" fails, but the running connection stays with its user
        started = not self.dispatch.is_connected
        await self.dispatch.start()
        try:
            version = codexed.__version__
            init_params = InitializeParams(
                client_info=ClientInfo(name="codexed", version=version),
                capabilities=InitializeCapabilities(experimental_api=True),
            )
            await self.dispatch.send_request("initialize", init_params)
        except BaseException:  # Python does not call __aexit__ then
            if started:
                await self.dispatch.stop()
            raise
        return self

    async def __aexit__(self, *_args: object) -> None:
        """Async context manager exit - stops the app-server."""
        await self.dispatch.stop()

    def _effective_mcp_elicitation_for_approvals(self) -> bool | None:
        if self._mcp_elicitation_for_approvals:
            return True
        if SERVER_REQUEST_MCP_ELICITATION in self._server_request_handlers:
            return None
        return False

    # ========================================================================
    # Thread lifecycle methods
    # ========================================================================

    async def thread_start(
        self,
        *,
        cwd: str | None = None,
        model: str | None = None,
        model_provider: str | None = None,
        base_instructions: str | None = None,
        developer_instructions: str | None = None,
        approval_policy: AskForApproval | None = None,
        approvals_reviewer: ApprovalsReviewer | None = None,
        sandbox: SandboxMode | None = None,
        config: dict[str, Any] | None = None,
        tools: list[ToolConfig] | None = None,
        code_mode: bool | None = None,
        service_name: str | None = None,
        service_tier: str | None = None,
        personality: Personality | None = None,
        ephemeral: bool | None = None,
        dynamic_tools: list[DynamicToolSpec] | None = None,
        mcp_servers: Mapping[str, McpServerConfig] | None = None,
        experimental_raw_events: bool = False,
        session_start_source: ThreadStartSource | None = None,
        environments: list[TurnEnvironmentParams] | None = None,
        use_search_mcp: bool | None = None,
        isolated_dynamic_tools: bool | None = None,
    ) -> Session:
        """Start a new conversation thread.

        Args:
            cwd: Working directory for the thread
            model: Model to use (e.g., "gpt-5-codex")
            model_provider: Model provider (e.g., "openai", "anthropic")
            base_instructions: Base system instructions for the thread
            developer_instructions: Developer-provided instructions
            approval_policy: Tool approval policy
            approvals_reviewer: Where approval requests are routed for review
            sandbox: Sandbox mode for file operations
            config: Additional configuration overrides
            tools: The builtin tools the model may use. ``None`` uses server defaults, a list
                enables exactly those tools. Codex cannot turn off apply_patch and the MCP
                resource tools: a list without them raises a ``ValueError``. MCP servers, apps
                and plugins are not affected (see ``codexed.models.tool_config``). Applies
                until the thread is unloaded: pass it again to `thread_resume` and
                `thread_fork`. Merged into ``config``, whose entries win.
            code_mode: Enable experimental code mode feature flag
            service_name: Optional service name
            service_tier: Service tier
            personality: Personality preset (none, friendly, pragmatic)
            ephemeral: If true, thread is not persisted to disk
            dynamic_tools: Dynamic tool specifications
            mcp_servers: MCP servers of this thread, in addition to those of the client and of
                the user's Codex config. One with the name of another replaces it (with
                ``enabled=False`` to turn that one off). Merged into ``config`` under the
                ``mcp_servers`` key, whose entries win.
            experimental_raw_events: Emit raw Responses API items (internal)
            session_start_source: Source of the session start
            environments: List of environment variables to set for the thread
            use_search_mcp: Web search through MCP (True) or the native web search (False);
                omitted keeps the server's routing. Experimental upstream.
            isolated_dynamic_tools: A fresh thread with nothing but the functions in
                `dynamic_tools`: no local instructions, MCP or built-in tools. Codex requires
                `ephemeral=True`, `environments=[]`, `base_instructions` and
                `developer_instructions` with it. An older Codex ignores it: check
                `session.response.isolated_dynamic_tools` first. Experimental upstream.

        Returns:
            Session wrapping the new thread
        """
        from codexed.client.session import Session

        cfg = merge_config(
            config,
            tools,
            code_mode,
            mcp_servers,
            mcp_elicitation_for_approvals=self._effective_mcp_elicitation_for_approvals(),
            client_mcp_servers=self._mcp_servers,
        )
        params = ThreadStartParams(
            cwd=cwd,
            model=model,
            model_provider=model_provider,
            base_instructions=base_instructions,
            developer_instructions=developer_instructions,
            approval_policy=approval_policy,
            approvals_reviewer=approvals_reviewer,
            sandbox=sandbox,
            config=cfg,
            service_name=service_name,
            service_tier=service_tier,
            personality=personality,
            ephemeral=ephemeral,
            dynamic_tools=dynamic_tools,
            experimental_raw_events=experimental_raw_events,
            session_start_source=session_start_source,
            environments=environments,
            use_search_mcp=use_search_mcp,
            isolated_dynamic_tools=isolated_dynamic_tools,
        )
        result = await self.dispatch.send_request("thread/start", params)
        response = ThreadResponse.model_validate(result)
        self._active_threads.add(response.thread.id)
        return Session(self, response)

    async def thread_resume(
        self,
        thread_id: str,
        *,
        path: str | None = None,
        cwd: str | None = None,
        model: str | None = None,
        model_provider: str | None = None,
        base_instructions: str | None = None,
        developer_instructions: str | None = None,
        approval_policy: AskForApproval | None = None,
        approvals_reviewer: ApprovalsReviewer | None = None,
        sandbox: SandboxMode | None = None,
        config: dict[str, Any] | None = None,
        tools: list[ToolConfig] | None = None,
        code_mode: bool | None = None,
        service_tier: str | None = None,
        personality: Personality | None = None,
        mcp_servers: Mapping[str, McpServerConfig] | None = None,
        exclude_turns: bool | None = None,
        permissions: str | None = None,
        use_search_mcp: bool | None = None,
    ) -> Session:
        """Resume an existing thread by ID.

        Args:
            thread_id: ID of the thread to resume
            path: Path to thread storage
            cwd: Working directory override
            model: Model override
            model_provider: Model provider override
            base_instructions: Base system instructions override
            developer_instructions: Developer instructions override
            approval_policy: Tool approval policy override
            approvals_reviewer: Where approval requests are routed for review
            sandbox: Sandbox mode override
            config: Additional configuration overrides
            tools: The builtin tools the model may use, see `thread_start`. ``None`` uses
                server defaults, not the tools the thread was started with. Codex only applies
                it when it loads the thread: a ``ValueError`` if this client has it loaded,
                no effect if another client has.
            code_mode: Enable experimental code mode feature flag
            service_tier: Service tier
            personality: Personality override
            mcp_servers: Per-thread MCP server configurations, see `thread_start`
            exclude_turns: If true, exclude turns from the thread's history
            permissions: Named permissions profile ID (cannot be combined with sandbox)
            use_search_mcp: Web search through MCP (True) or the native web search (False);
                omitted keeps the server's routing. Experimental upstream.

        Returns:
            Session wrapping the resumed thread
        """
        from codexed.client.session import Session

        if tools is not None and thread_id in self._active_threads:
            raise ValueError(
                f"Codex ignores tools for thread {thread_id}, which is loaded already: "
                "unsubscribe its session first, or pass the tools to thread_start / thread_fork"
            )
        cfg = merge_config(
            config,
            tools,
            code_mode,
            mcp_servers,
            mcp_elicitation_for_approvals=self._effective_mcp_elicitation_for_approvals(),
            client_mcp_servers=self._mcp_servers,
        )
        params = ThreadResumeParams(
            thread_id=thread_id,
            path=path,
            cwd=cwd,
            model=model,
            model_provider=model_provider,
            base_instructions=base_instructions,
            developer_instructions=developer_instructions,
            approval_policy=approval_policy,
            approvals_reviewer=approvals_reviewer,
            sandbox=sandbox,
            config=cfg,
            service_tier=service_tier,
            personality=personality,
            exclude_turns=exclude_turns,
            permissions=permissions,
            use_search_mcp=use_search_mcp,
        )
        result = await self.dispatch.send_request("thread/resume", params)
        response = ThreadResponse.model_validate(result)
        self._active_threads.add(response.thread.id)
        return Session(self, response)

    async def thread_fork(
        self,
        thread_id: str,
        *,
        path: str | None = None,
        cwd: str | None = None,
        model: str | None = None,
        model_provider: str | None = None,
        base_instructions: str | None = None,
        developer_instructions: str | None = None,
        approval_policy: AskForApproval | None = None,
        approvals_reviewer: ApprovalsReviewer | None = None,
        sandbox: SandboxMode | None = None,
        config: dict[str, Any] | None = None,
        tools: list[ToolConfig] | None = None,
        code_mode: bool | None = None,
        service_tier: str | None = None,
        ephemeral: bool | None = None,
        mcp_servers: Mapping[str, McpServerConfig] | None = None,
        last_turn_id: str | None = None,
        before_turn_id: str | None = None,
        exclude_turns: bool | None = None,
        permissions: str | None = None,
        attach_to_source: bool | None = None,
        thread_source: ThreadSource | None = None,
        use_search_mcp: bool | None = None,
    ) -> Session:
        """Fork an existing thread into a new thread with copied history.

        Args:
            thread_id: ID of the thread to fork
            path: Path to thread storage
            cwd: Working directory for the forked thread
            model: Model override for forked thread
            model_provider: Model provider override
            base_instructions: Base system instructions for forked thread
            developer_instructions: Developer instructions for forked thread
            approval_policy: Tool approval policy for forked thread
            approvals_reviewer: Where approval requests are routed for review
            sandbox: Sandbox mode for forked thread
            config: Additional configuration overrides
            tools: The builtin tools the model may use, see `thread_start`. ``None`` uses
                server defaults, not the tools of the source thread.
            code_mode: Enable experimental code mode feature flag
            service_tier: Service tier
            ephemeral: If true, forked thread is not persisted
            mcp_servers: Per-thread MCP server configurations, see `thread_start`
            last_turn_id: Fork through this turn (inclusive), omitting later turns
            before_turn_id: Fork before this turn, excluding it and all later turns
            exclude_turns: When true, return only thread metadata and live fork state
                           without populating `thread.turns`. This is useful when
                           the client plans to call `thread/turns/list` immediately after forking.
            permissions: Named permissions profile ID (cannot be combined with sandbox)
            attach_to_source: Persist the fork as an attached thread of its source (e.g. a
                side chat), hidden from ordinary `thread/list` results and listed with
                `thread_list(attached_to_thread_id=...)`. The source cannot be deleted while
                attached threads exist (unless they are passed as `saved_side_chat_ids` to
                `thread_delete`). Requires a paginated source and local storage; incompatible
                with `ephemeral`. Experimental upstream.
            thread_source: Client-supplied source classification of the fork (the Codex TUI
                uses `"tui_side_chat"` for its side chats)
            use_search_mcp: Web search through MCP (True) or the native web search (False);
                omitted keeps the server's routing. Experimental upstream.

        Returns:
            Session wrapping the new forked thread
        """
        from codexed.client.session import Session

        cfg = merge_config(
            config,
            tools,
            code_mode,
            mcp_servers,
            mcp_elicitation_for_approvals=self._effective_mcp_elicitation_for_approvals(),
            client_mcp_servers=self._mcp_servers,
        )
        params = ThreadForkParams(
            thread_id=thread_id,
            path=path,
            cwd=cwd,
            model=model,
            model_provider=model_provider,
            base_instructions=base_instructions,
            developer_instructions=developer_instructions,
            approval_policy=approval_policy,
            approvals_reviewer=approvals_reviewer,
            sandbox=sandbox,
            config=cfg,
            service_tier=service_tier,
            ephemeral=ephemeral,
            last_turn_id=last_turn_id,
            before_turn_id=before_turn_id,
            exclude_turns=exclude_turns,
            permissions=permissions,
            attach_to_source=attach_to_source,
            thread_source=thread_source,
            use_search_mcp=use_search_mcp,
        )
        result = await self.dispatch.send_request("thread/fork", params)
        response = ThreadResponse.model_validate(result)
        self._active_threads.add(response.thread.id)
        return Session(self, response)

    async def thread_list(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        sort_key: ThreadSortKey | None = None,
        model_providers: list[str] | None = None,
        source_kinds: list[ThreadSourceKind] | None = None,
        archived: bool | None = None,
        cwd: ThreadListCwdFilter | None = None,
        search_term: str | None = None,
        sort_direction: SortDirection | None = None,
        use_state_db_only: bool | None = None,
        attached_to_thread_id: str | None = None,
    ) -> ThreadListResponse:
        """List stored threads with pagination.

        Args:
            cursor: Opaque pagination cursor from previous response
            limit: Maximum number of threads to return
            sort_key: Sort key (created_at or updated_at)
            model_providers: Filter by model providers
            source_kinds: Filter by source kinds
            archived: If true, only return archived threads
            cwd: Filter by working directory
            search_term: Substring filter for thread title
            sort_direction: Sort direction (asc or desc)
            use_state_db_only: If true, only return threads from the state DB
            attached_to_thread_id: Return only the persistent threads attached to this
                thread (e.g. its saved side chats, see `thread_fork(attach_to_source=True)`).
                Attached threads are hidden from ordinary listings. Experimental upstream.

        Returns:
            ThreadListResponse with data (list of threads) and next_cursor
        """
        params = ThreadListParams(
            cursor=cursor,
            limit=limit,
            sort_key=sort_key,
            model_providers=model_providers,
            source_kinds=source_kinds,
            archived=archived,
            cwd=cwd,
            search_term=search_term,
            sort_direction=sort_direction,
            use_state_db_only=use_state_db_only,
            attached_to_thread_id=attached_to_thread_id,
        )
        result = await self.dispatch.send_request("thread/list", params)
        return ThreadListResponse.model_validate(result)

    async def thread_read(
        self, thread_id: str, *, include_turns: bool = False
    ) -> ThreadReadResponse:
        """Read a stored thread without loading it (no resume, no subscription).

        Args:
            thread_id: ID of the thread
            include_turns: Also return its turns and their items. Deprecated upstream for
                paginated threads (``history_mode="paginated"``): read their turns with
                `thread_turns_list` instead.
        """
        params = ThreadReadParams(thread_id=thread_id, include_turns=include_turns)
        result = await self.dispatch.send_request("thread/read", params)
        return ThreadReadResponse.model_validate(result)

    async def thread_turns_list(
        self,
        thread_id: str,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        items_view: TurnItemsView | None = None,
        sort_direction: SortDirection | None = None,
    ) -> ThreadTurnsListResponse:
        """A page of a stored thread's turns, without loading the thread.

        Args:
            thread_id: ID of the thread
            cursor: ``next_cursor`` of the previous page
            limit: Turns per page
            items_view: Item detail per turn: ``"full"`` (every item), ``"summary"`` (the
                server's default) or ``"notLoaded"``
            sort_direction: ``"asc"`` (oldest first) or ``"desc"`` (the server's default)
        """
        params = ThreadTurnsListParams(
            thread_id=thread_id,
            cursor=cursor,
            limit=limit,
            items_view=items_view,
            sort_direction=sort_direction,
        )
        result = await self.dispatch.send_request("thread/turns/list", params)
        return ThreadTurnsListResponse.model_validate(result)

    async def thread_metadata_list(
        self,
        thread_id: str,
        *,
        turn_id: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> ThreadMetadataListResponse:
        """A page of a stored thread's saved turn metadata (experimental upstream).

        Compact facts (steers, attachments, web searches, file edits, commands, tool calls,
        sub-agents) of completed turns, newest turns first. Summary turns from
        `thread_turns_list` carry their first page in ``Turn.metadata``; continue it here with
        its turn ID and ``next_cursor``. Collect ``unavailable_turn_ids`` across pages: those
        turns need their full items. Needs local paginated history.

        Args:
            thread_id: ID of the thread
            turn_id: Only this turn's records (keep the same scope on later pages)
            cursor: ``next_cursor`` of the previous page (follow it even on an empty page)
            limit: Records per page (default and maximum 128)
        """
        params = ThreadMetadataListParams(
            thread_id=thread_id, turn_id=turn_id, cursor=cursor, limit=limit
        )
        result = await self.dispatch.send_request("thread/metadata/list", params)
        return ThreadMetadataListResponse.model_validate(result)

    async def thread_delete(
        self,
        thread_id: str,
        *,
        saved_side_chat_ids: list[str] | None = None,
    ) -> None:
        """Permanently delete a stored thread (it does not need to be loaded).

        The thread's spawned subagent threads are deleted with it; the server sends a
        `thread/deleted` notification per deleted thread. Ephemeral threads, live internal
        workers (e.g. a Guardian reviewer) and threads that still have attached threads are
        rejected (JSON-RPC error -32600).

        Args:
            thread_id: ID of the thread to delete
            saved_side_chat_ids: Saved side chats of this thread to delete in the same
                operation: threads forked from it with `attach_to_source=True` and
                `thread_source="tui_side_chat"`. Each one is verified by the server; anything
                else attached to the thread must be removed first. Requires a local thread
                store. Experimental upstream.
        """
        params = ThreadDeleteParams(thread_id=thread_id, saved_side_chat_ids=saved_side_chat_ids)
        await self.dispatch.send_request("thread/delete", params)
        self._active_threads.difference_update([thread_id, *(saved_side_chat_ids or [])])

    async def turn_interrupt(self, thread_id: str, turn_id: str) -> None:
        """Interrupt a running turn of any thread, e.g. of a subagent's.

        For a thread you hold a `Session` of: `Session.turn_interrupt`.
        """
        params = TurnInterruptParams(thread_id=thread_id, turn_id=turn_id)
        await self.dispatch.send_request("turn/interrupt", params)

    async def thread_loaded_list(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> ThreadLoadedListResponse:
        """List thread IDs currently loaded in memory.

        Args:
            cursor: Opaque pagination cursor from previous response
            limit: Maximum number of thread IDs to return

        Returns:
            ThreadLoadedListResponse with data (list of thread IDs) and next_cursor
        """
        params = ThreadLoadedListParams(cursor=cursor, limit=limit)
        result = await self.dispatch.send_request("thread/loaded/list", params)
        return ThreadLoadedListResponse.model_validate(result)

    # ========================================================================
    # Model methods
    # ========================================================================

    async def model_list(
        self,
        *,
        include_hidden: bool | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> ModelListResponse:
        """List available models with reasoning effort options.

        Args:
            include_hidden: When true, include hidden models
            cursor: Opaque pagination cursor from previous response
            limit: Maximum number of models to return

        Returns:
            ModelListResponse with data (list of models) and next_cursor
        """
        params = ModelListParams(include_hidden=include_hidden, cursor=cursor, limit=limit)
        result = await self.dispatch.send_request("model/list", params)
        return ModelListResponse.model_validate(result)

    async def realtime_list_voices(self) -> RealtimeVoicesList:
        """List the voices thread realtime supports, per protocol version.

        Returns:
            RealtimeVoicesList with the ``v1`` / ``v2`` / ``v3`` voices and defaults
        """
        result = await self.dispatch.send_request("thread/realtime/listVoices")
        return ThreadRealtimeListVoicesResponse.model_validate(result).voices

    async def collaboration_mode_list(self) -> list[CollaborationModeMask]:
        """List available collaboration mode presets (experimental).

        Returns:
            List of collaboration mode presets with name, mode, model, and effort
        """
        result = await self.dispatch.send_request("collaborationMode/list")
        response = CollaborationModeListResponse.model_validate(result)
        return response.data

    # ========================================================================
    # Command execution
    # ========================================================================

    async def command_exec(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        sandbox_policy: SandboxPolicy | None = None,
        output_bytes_cap: int | None = None,
        timeout_ms: int | None = None,
        permission_profile: str | None = None,
    ) -> CommandExecResponse:
        """Execute a command without creating a thread/turn.

        Args:
            command: Command and arguments as list (e.g., ["ls", "-la"])
            cwd: Working directory for command
            sandbox_policy: Sandbox policy override
            output_bytes_cap: Cap output based on bytes
            timeout_ms: Timeout in milliseconds
            permission_profile: Named permissions profile ID
                (cannot be combined with sandbox_policy)

        Returns:
            CommandExecResponse with exit_code, stdout, stderr

        Cancelling it ends the command (``command/exec/terminate``).
        """
        process_id = f"codexed-{uuid.uuid4()}"  # without one, it could not be terminated
        params = CommandExecParams(
            command=command,
            process_id=process_id,
            cwd=cwd,
            output_bytes_cap=output_bytes_cap,
            sandbox_policy=sandbox_policy,
            timeout_ms=timeout_ms,
            permission_profile=permission_profile,
        )
        try:
            result = await self.dispatch.send_request("command/exec", params)
        except asyncio.CancelledError:
            await self._terminate_command(process_id)
            raise
        return CommandExecResponse.model_validate(result)

    async def _terminate_command(self, process_id: str) -> None:
        """Stop a command whose caller was cancelled (best effort, bounded)."""
        params = CommandExecTerminateParams(process_id=process_id)
        try:
            async with asyncio.timeout(TERMINATE_COMMAND_TIMEOUT):
                await self.dispatch.send_request("command/exec/terminate", params)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Terminating command %s failed: %s", process_id, exc)

    # ========================================================================
    # MCP server methods
    # ========================================================================

    async def mcp_server_refresh(self) -> None:
        """Reload MCP server configurations from disk."""
        await self.dispatch.send_request("config/mcpServer/reload")

    async def mcp_server_status_list(
        self,
        *,
        detail: McpServerStatusDetail | None = None,
        connector_id: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> ListMcpServerStatusResponse:
        """List MCP server status with tool and resource information.

        Args:
            detail: Level of detail to include in the response
            connector_id: Only return tools whose ``_meta`` connector ID equals this
                (servers without a matching tool are still listed)
            cursor: Pagination cursor from previous call
            limit: Maximum number of servers to return

        Returns:
            Response with server status entries and optional next_cursor
        """
        params = ListMcpServerStatusParams(
            cursor=cursor, limit=limit, detail=detail, connector_id=connector_id
        )
        result = await self.dispatch.send_request("mcpServerStatus/list", params)
        return ListMcpServerStatusResponse.model_validate(result)

    async def mcp_server_oauth_login(
        self,
        name: str,
        *,
        scopes: list[str] | None = None,
        timeout_secs: int | None = None,
    ) -> str:
        """Start OAuth login for an MCP server.

        Args:
            name: Name of the MCP server
            scopes: Optional OAuth scopes to request
            timeout_secs: Optional timeout in seconds

        Returns:
            Authorization URL
        """
        params = McpServerOauthLoginParams(name=name, scopes=scopes, timeout_secs=timeout_secs)
        result = await self.dispatch.send_request("mcpServer/oauth/login", params)
        response = McpServerOauthLoginResponse.model_validate(result)
        return response.authorization_url

    async def read_resource(self, server: str, uri: str) -> list[ResourceContents]:
        """Read a resource from the MCP server."""
        params = McpResourceReadParams(server=server, uri=uri)
        result = await self.dispatch.send_request("mcpServer/resource/read", params)
        data = McpResourceReadResponse.model_validate(result)
        ta = TypeAdapter[ResourceContents](ResourceContents)

        return [ta.validate_python(i.model_dump(by_alias=True)) for i in data.contents]

    # ========================================================================
    # Config methods
    # ========================================================================

    async def config_read(
        self,
        *,
        include_layers: bool = False,
        cwd: str | None = None,
        exclude_origins: bool | None = None,
    ) -> ConfigReadResponse:
        """Read configuration.

        Args:
            include_layers: Whether to include config layer details
            cwd: Optional working directory for project config resolution
            exclude_origins: Leave `origins` empty (only the values are needed)

        Returns:
            ConfigReadResponse with config data
        """
        params = ConfigReadParams(
            include_layers=include_layers, cwd=cwd, exclude_origins=exclude_origins
        )
        result = await self.dispatch.send_request("config/read", params)
        return ConfigReadResponse.model_validate(result)

    async def config_value_write(
        self,
        key_path: str,
        value: Any,
        merge_strategy: MergeStrategy,
        *,
        file_path: str | None = None,
        expected_version: str | None = None,
    ) -> ConfigWriteResponse:
        """Write a config value.

        Args:
            key_path: Dotted key path (e.g., "model")
            value: Value to write (None removes the key)
            merge_strategy: How to merge (replace or upsert)
            file_path: Optional config file path
            expected_version: Optional expected version for optimistic locking

        Returns:
            ConfigWriteResponse with status
        """
        params = ConfigValueWriteParams(
            key_path=key_path,
            value=value,
            merge_strategy=merge_strategy,
            file_path=file_path,
            expected_version=expected_version,
        )
        result = await self.dispatch.send_request("config/value/write", params)
        return ConfigWriteResponse.model_validate(result)

    async def config_batch_write(
        self,
        edits: list[ConfigEdit],
        *,
        file_path: str | None = None,
        expected_version: str | None = None,
    ) -> ConfigWriteResponse:
        """Batch write config values.

        Args:
            edits: List of ConfigEdit objects (a value of None removes the key)
            file_path: Optional config file path
            expected_version: Optional expected version for optimistic locking

        Returns:
            ConfigWriteResponse with status
        """
        params = ConfigBatchWriteParams(
            edits=edits,
            file_path=file_path,
            expected_version=expected_version,
        )
        result = await self.dispatch.send_request("config/batchWrite", params)
        return ConfigWriteResponse.model_validate(result)

    async def config_requirements_read(self) -> ConfigRequirements | None:
        """Read config requirements."""
        result = await self.dispatch.send_request("configRequirements/read")
        response = ConfigRequirementsReadResponse.model_validate(result)
        return response.requirements

    # ========================================================================
    # Apps methods
    # ========================================================================

    async def apps_list(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        thread_id: str | None = None,
        force_refetch: bool | None = None,
    ) -> list[AppInfo]:
        """List available apps/connectors.

        Args:
            cursor: Pagination cursor
            limit: Maximum number of apps to return
            thread_id: Optional thread ID for feature gating
            force_refetch: Bypass caches and fetch latest

        Returns:
            List of AppInfo objects
        """
        params = AppsListParams(
            cursor=cursor,
            limit=limit,
            thread_id=thread_id,
            force_refetch=force_refetch,
        )
        result = await self.dispatch.send_request("app/list", params)
        response = AppsListResponse.model_validate(result)
        return response.data

    # ========================================================================
    # Experimental feature methods
    # ========================================================================

    async def experimental_feature_list(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        names: list[str] | None = None,
    ) -> list[ExperimentalFeature]:
        """List experimental features.

        Args:
            cursor: Pagination cursor
            limit: Maximum number of features to return
            names: Only these features (unknown names are ignored)

        Returns:
            List of ExperimentalFeature objects
        """
        params = ExperimentalFeatureListParams(cursor=cursor, limit=limit, names=names)
        result = await self.dispatch.send_request("experimentalFeature/list", params)
        response = ExperimentalFeatureListResponse.model_validate(result)
        return response.data

    # ========================================================================
    # Feedback methods
    # ========================================================================

    async def feedback_upload(
        self,
        classification: str,
        *,
        reason: str | None = None,
        thread_id: str | None = None,
        tags: dict[str, Any] | None = None,
        include_logs: bool = False,
        extra_log_files: list[str] | None = None,
    ) -> str:
        """Upload feedback.

        Args:
            classification: Feedback classification
            reason: Optional reason text
            thread_id: Optional thread ID to associate
            tags: Optional tags to associate with the feedback
            include_logs: Whether to include logs
            extra_log_files: Additional log files to include

        Returns:
            thread ID
        """
        params = FeedbackUploadParams(
            classification=classification,
            reason=reason,
            thread_id=thread_id,
            tags=tags,
            include_logs=include_logs,
            extra_log_files=extra_log_files,
        )
        result = await self.dispatch.send_request("feedback/upload", params)
        response = FeedbackUploadResponse.model_validate(result)
        return response.thread_id

    # ========================================================================
    # External agent config methods
    # ========================================================================

    async def external_agent_config_detect(
        self,
        *,
        include_home: bool | None = None,
        cwds: list[str] | None = None,
    ) -> list[ExternalAgentConfigMigrationItem]:
        """Detect external agent configurations.

        Args:
            include_home: Include detection under user's home directory
            cwds: Working directories for repo-scoped detection

        Returns:
            ExternalAgentConfigDetectResponse with migration items
        """
        params = ExternalAgentConfigDetectParams(include_home=include_home, cwds=cwds)
        result = await self.dispatch.send_request("externalAgentConfig/detect", params)
        response = ExternalAgentConfigDetectResponse.model_validate(result)
        return response.items

    async def external_agent_config_import(
        self,
        migration_items: list[ExternalAgentConfigMigrationItem],
    ) -> None:
        """Import external agent configurations.

        Args:
            migration_items: List of migration items to import
        """
        params = ExternalAgentConfigImportParams(migration_items=migration_items)
        await self.dispatch.send_request("externalAgentConfig/import", params)

    # ========================================================================
    # Internal: JSON-RPC dispatch callbacks
    # ========================================================================

    async def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        """Route a JSON-RPC notification to the appropriate event queue."""
        if method.startswith("codex/event/"):
            return

        event_data = {"method": method, "params": params}
        try:
            event = codex_event_adapter.validate_python(event_data)
        except ValidationError as exc:
            detail = self._log_invalid_notification(method, exc)
            await self._route_invalid_terminal_notification(method, params, detail, exc)
            return
        if isinstance(event, AccountRateLimitsUpdatedMessage):
            self.account.apply_rate_limits_update(event.params.rate_limits)
        elif isinstance(event, ServerRequestResolvedMessage):
            # Answered, or cleared by the server (turn started / completed / interrupted):
            # a handler still waiting (e.g. for the user) has nothing left to answer.
            request_id = event.params.request_id
            if self.dispatch.cancel_server_request(request_id):
                logger.debug("Server request %s was resolved: handler cancelled", request_id)
        elif isinstance(event, ThreadClosedMessage | ThreadArchivedMessage | ThreadDeletedMessage):
            self._active_threads.discard(event.params.thread_id)  # the server unloaded it

        thread_id = params.get("threadId")

        # Route realtime events to the realtime session queue
        if method.startswith("thread/realtime/") and thread_id:
            rt_key = f"realtime:{thread_id}"
            if (queue := self._realtime_queues.get(rt_key)) is not None:
                await queue.put(event)
                if (
                    isinstance(event, ThreadRealtimeClosedMessage)
                    and self._realtime_queues.get(rt_key) is queue
                ):
                    del self._realtime_queues[rt_key]
            else:
                await self._notify_listeners(event)
            return

        turn_id = params.get("turnId")
        if not turn_id and isinstance(turn := params.get("turn"), dict):
            turn_id = turn.get("id")

        turn_key = f"{thread_id}:{turn_id}" if thread_id and turn_id else None
        if turn_key is None or not self._put_turn_item(turn_key, event):
            await self._notify_listeners(event)

    def _put_turn_item(self, turn_key: str, item: CodexEvent | Exception) -> bool:
        """Pass an item to the turn's streams, also to those whose start is still pending."""
        queues = self._turn_queues.get(turn_key, [])
        for queue in queues:
            queue.put_nowait(item)
        if self._pending_turn_starts:
            self._turn_buffer.append((turn_key, item, bool(queues)))
        return bool(queues or self._pending_turn_starts)

    async def _route_invalid_terminal_notification(
        self,
        method: str,
        params: dict[str, Any],
        detail: str,
        exc: ValidationError,
    ) -> None:
        """Fail matching turn streams if a terminal notification failed validation."""
        is_terminal = method == "turn/completed" or (
            method == "error" and not params.get("willRetry", False)
        )
        if not is_terminal:
            return
        thread_id = params.get("threadId")
        turn_id = params.get("turnId")
        if not turn_id and isinstance(turn := params.get("turn"), dict):
            turn_id = turn.get("id")
        if not isinstance(thread_id, str) or not isinstance(turn_id, str):
            return
        if not thread_id or not turn_id:
            return
        error = TurnFailedError(
            f"Failed to parse {method} notification: {detail}",
            turn_id=turn_id,
        )
        error.__cause__ = exc
        self._put_turn_item(f"{thread_id}:{turn_id}", error)

    def _log_invalid_notification(self, method: str, exc: ValidationError) -> str:
        """Log a notification the models reject: WARNING once per method, then DEBUG.

        Typically a codex-cli newer than the generated models (a new notification or a
        changed field). The notification is dropped; the client keeps working.
        """
        first = exc.errors(include_url=False)[0]
        if first["type"] == "union_tag_invalid":
            detail = "unknown notification method"
        else:
            loc = first["loc"][1:] if first["loc"][:1] == (method,) else first["loc"]
            location = ".".join(str(part) for part in loc)
            detail = f"{location}: {first['msg']}" if location else first["msg"]
        if exc.error_count() > 1:
            detail = f"{detail} (+{exc.error_count() - 1} more)"
        if method in self._invalid_notification_methods:
            logger.debug("Dropping invalid %s notification: %s", method, detail)
            return detail
        self._invalid_notification_methods.add(method)
        logger.warning(
            "Dropping %s notification that does not match the codexed models (newer "
            "codex-cli?): %s. Further failures for this method are logged at DEBUG.",
            method,
            detail,
        )
        return detail

    def _begin_turn_start(self) -> None:
        """Buffer unrouted turn events until :meth:`_end_turn_start` (call before sending)."""
        self._pending_turn_starts += 1

    async def _end_turn_start(
        self, turn_key: str | None, queue: asyncio.Queue[CodexEvent | Exception | None]
    ) -> None:
        """Register the turn's queue (if the start succeeded) with its buffered events.

        Registering and claiming happen without a suspension point in between, so no
        event can slip past the queue. Once no start is pending, events no turn claimed
        go to the listeners.
        """
        if turn_key is not None:
            self._turn_queues.setdefault(turn_key, []).append(queue)
            for index, (key, item, _) in enumerate(self._turn_buffer):
                if key == turn_key:  # Kept in the buffer: another pending start can join the turn
                    queue.put_nowait(item)
                    self._turn_buffer[index] = (key, item, True)
            if self.dispatch.closed_error is not None:
                queue.put_nowait(None)  # the connection ended before the queue existed
        self._pending_turn_starts -= 1
        if not self._pending_turn_starts:
            leftovers, self._turn_buffer = self._turn_buffer, []
            for _, item, streamed in leftovers:
                if not streamed and not isinstance(item, Exception):
                    await self._notify_listeners(item)

    def _unregister_turn_queue(
        self, turn_key: str, queue: asyncio.Queue[CodexEvent | Exception | None]
    ) -> bool:
        """Remove ``queue`` from ``turn_key``; return whether other streams remain on it."""
        queues = self._turn_queues.get(turn_key)
        if not queues:
            return False
        if queue in queues:
            queues.remove(queue)
        if not queues:
            del self._turn_queues[turn_key]
            return False
        return True

    def _handle_close(self, error: Exception) -> None:
        """End every turn and realtime stream: no more events will come."""
        logger.debug("Ending open streams: %s", error)
        self._active_threads.clear()  # the next app-server has none of them loaded
        for queues in self._turn_queues.values():
            for queue in queues:
                queue.put_nowait(None)
        for queue in self._realtime_queues.values():
            queue.put_nowait(None)

    def add_event_listener(self, listener: EventListener) -> None:
        """Receive events that belong to no running turn (account, config, app updates, ...).

        Turn events go to the turn's stream; everything else is passed to the listeners
        (and otherwise dropped). Listeners run inside the read loop, in event order: they
        must return quickly and must not await client requests (that would deadlock).
        """
        self._event_listeners.append(listener)

    def remove_event_listener(self, listener: EventListener) -> None:
        """Stop passing events to a listener added with :meth:`add_event_listener`."""
        self._event_listeners.remove(listener)

    async def _notify_listeners(self, event: CodexEvent) -> None:
        for listener in list(self._event_listeners):
            try:
                result = listener(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("Codex event listener failed for %s", event.method)

    async def _handle_server_request(
        self, method: str, request_id: int | str, params: dict[str, Any]
    ) -> None:
        """Handle a server-initiated JSON-RPC request."""
        type_entry = SERVER_REQUEST_TYPES.get(method)
        if type_entry is None:
            logger.warning("Unhandled server request method: %s (id=%s)", method, request_id)
            await self.dispatch.send_error(request_id, -32601, f"Method not found: {method}")
            return

        handler = self._server_request_handlers.get(method)
        if handler is None:
            logger.warning("No handler registered for request: %s (id=%s)", method, request_id)
            await self.dispatch.send_error(request_id, -32603, f"No handler for: {method}")
            return

        params_type, response_type = type_entry
        try:
            if isinstance(params_type, TypeAdapter):
                parsed_params = params_type.validate_python(params)
            else:
                parsed_params = params_type.model_validate(params)
            response_model = await handler(parsed_params)
            if not isinstance(response_model, response_type):
                # E.g. a handler that doesn't know this kind of request: Codex couldn't
                # read the answer, and the caller would never learn why
                msg = (
                    f"{type(response_model).__name__} is no answer (want {response_type.__name__})"
                )
                raise TypeError(msg)  # noqa: TRY301
            result = response_model.model_dump(by_alias=True, exclude_none=True)
            await self.dispatch.send_response(request_id, result)
        except (Exception, asyncio.CancelledError) as exc:
            # A handler can end cancelled on its own (e.g. a closed dialog): Codex still waits
            # for an answer then. Only a cancellation of this task means it does not.
            task = asyncio.current_task()
            if isinstance(exc, asyncio.CancelledError) and task and task.cancelling():
                raise
            logger.exception("Error handling server request %s (id=%s)", method, request_id)
            await self.dispatch.send_error(request_id, -32603, f"Internal error handling {method}")

    # ========================================================================
    # Server request handler registration
    # ========================================================================

    def register_handler(self, method: HandlerMethod, handler: ServerRequestHandler) -> None:
        """Register a handler for a server request method.

        The handler receives the parsed params model and must return
        the appropriate response model.

        Args:
            method: Server request method name (use SERVER_REQUEST_* constants)
            handler: Async callback that processes the request and returns a response
        """
        if method not in SERVER_REQUEST_TYPES:
            msg = (
                f"Unknown server request method: {method}. "
                f"Valid methods: {list(SERVER_REQUEST_TYPES)}"
            )
            raise ValueError(msg)
        self._server_request_handlers[method] = handler

    def set_auto_approve(self) -> None:
        """Register default handlers that auto-approve all server requests.

        Convenience method for non-interactive use cases where all approvals
        should be automatically granted and tool calls return empty results.
        """
        self._server_request_handlers = create_auto_approve_dict()

    async def reset_memory(self) -> None:
        """Reset the app-server memory."""
        await self.dispatch.send_request("memory/reset")

    @deprecated(
        "CodexClient.warning() is deprecated: `warning` is a server->client notification, "
        "current app-servers reject it as a request. It will be removed in the next minor release."
    )
    async def warning(self, message: str) -> None:
        """Send a warning message to the app-server (deprecated)."""
        params = WarningNotification(message=message)
        await self.dispatch.send_request("warning", params)


if __name__ == "__main__":

    async def main() -> None:
        async with CodexClient() as client:
            session = await client.thread_start()
            async for e in session.turn_stream("Show available tools"):
                print(e)

    import asyncio

    asyncio.run(main())
