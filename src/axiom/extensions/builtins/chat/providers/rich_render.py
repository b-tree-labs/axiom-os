# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Rich render provider — enhanced terminal output using rich library.

Uses rich.Console, rich.Live, rich.Markdown, and rich.Syntax for
high-quality terminal rendering with syntax highlighting, tables,
diffs, and streaming markdown.
"""

from __future__ import annotations

from axiom.llm.gateway import predicted_provider

import re
from collections.abc import Iterator, Sequence
from typing import TYPE_CHECKING, Any

from ..permissions import APPROVAL_RETRY, approval_legend, parse_approval_choice
from .base import RenderProvider, citation_entries, tool_result_view


def _brand_cli() -> str:
    """The command the operator actually typed.

    These lines said "axi" unconditionally, so a consumer distribution's CLI
    told the operator to run a command that does not exist on their machine.
    """
    try:
        from axiom.infra.branding import get_branding

        return get_branding().cli_name
    except Exception:  # noqa: BLE001
        return "axi"

if TYPE_CHECKING:
    from axiom.infra.gateway import StreamChunk
    from axiom.infra.orchestrator.actions import Action

try:
    from rich.console import Console
    from rich.live import Live
    from rich.markdown import Markdown
    from rich.markup import escape
    from rich.panel import Panel
    from rich.text import Text
    from rich.theme import Theme

    _RICH_AVAILABLE = True
except ImportError:
    _RICH_AVAILABLE = False
    Console = None  # type: ignore[assignment,misc]
    Live = None  # type: ignore[assignment,misc]
    escape = None  # type: ignore[assignment]
    Markdown = None  # type: ignore[assignment,misc]
    Panel = None  # type: ignore[assignment,misc]
    Text = None  # type: ignore[assignment,misc]
    Theme = None  # type: ignore[assignment,misc]

_DIFF_RE = re.compile(r"^(---|\+\+\+|@@|[-+])\s", re.MULTILINE)


def _is_diff(text: str) -> bool:
    """Detect if text looks like unified diff format."""
    lines = text.splitlines()
    if len(lines) < 3:
        return False
    diff_markers = sum(1 for line in lines if line.startswith(("+", "-", "@@", "---", "+++")))
    return diff_markers / max(len(lines), 1) > 0.3


#: C0 controls except tab and newline, DEL, and the C1 block. A terminal may
#: draw a C1 control as a glyph (the Windows console does) while rich measures
#: it as zero cells, so one of them on a line is enough to put the live
#: renderer's line count out by one and leave a copy of the line per refresh.
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _displayable(text: str, encoding: str | None) -> str:
    """``text`` as this console can draw it, one cell per character.

    Strips control characters (see ``_CONTROL_CHARS``), and on a console whose
    encoding is not UTF — cp1252 on a stock Windows console that is not
    Python's own console writer — replaces what it cannot encode with ``?``
    instead of raising mid-answer. The transcript keeps the original text;
    only what is painted changes.
    """
    text = _CONTROL_CHARS.sub("", text)
    enc = (encoding or "utf-8").lower()
    if not enc.replace("-", "").replace("_", "").startswith("utf"):
        try:
            text = text.encode(enc, errors="replace").decode(enc)
        except LookupError:
            pass
    return text


def _max_width() -> int:
    """Terminal width capped at 120 for readability."""
    try:
        import shutil

        return min(shutil.get_terminal_size().columns, 120)
    except Exception:
        return 80


def _paint_approval_key(key: str) -> str:
    colour = "green" if key in "aA" else "red" if key in "rD" else "yellow"
    return f"[{colour}]{key}[/]"


class RichRenderProvider(RenderProvider):
    """Rich-powered render provider with syntax highlighting and streaming."""

    def __init__(self, *, file: Any = None, force_terminal: bool | None = None):
        """``file`` and ``force_terminal`` default to rich's own detection of
        stdout; they exist so a test can drive the real renderer into a stream
        it can read back."""
        if not _RICH_AVAILABLE:
            raise ImportError("rich is required for RichRenderProvider")

        assert Theme is not None
        assert Console is not None
        custom_theme = Theme(
            {
                "thinking": "dim italic",
                "tool.name": "bold cyan",
                "tool.ok": "green",
                "tool.fail": "red",
                "status": "dim",
            }
        )
        self.console = Console(
            file=file,
            force_terminal=force_terminal,
            width=_max_width(),
            theme=custom_theme,
            highlight=False,
        )
        self._active_spinner = None

    def stream_text(self, chunks: Iterator[StreamChunk]) -> str:
        assert Markdown is not None and Live is not None  # guarded by __init__
        import sys

        from ..pulse_spinner import PulseSpinner

        accumulated = ""
        is_tty = hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
        # Measure now, not when chat started: a window narrowed since then
        # wraps every long line, and the live renderer, believing the old
        # width, leaves a copy of the line on screen at every refresh.
        self.console.width = _max_width()
        encoding = self.console.encoding

        def view(text: str):
            return Markdown(_displayable(text, encoding))

        # Phase 1: Show pulse spinner BEFORE Rich Live context.
        # Rich's Live intercepts stdout, so the spinner must run outside it.
        spinner: PulseSpinner | None = None
        if is_tty:
            spinner = PulseSpinner("Thinking")
            spinner.start()

        # Consume chunks until first renderable content arrives
        got_done = False
        for chunk in chunks:
            if chunk.type == "text":
                if spinner:
                    spinner.stop()
                    spinner = None
                accumulated += chunk.text
                break
            elif chunk.type == "thinking_delta":
                if spinner:
                    spinner.set_sub_state("reasoning")
            elif chunk.type == "usage":
                if spinner:
                    spinner.update_tokens(
                        input_tokens=chunk.input_tokens,
                        output_tokens=chunk.output_tokens,
                    )
            elif chunk.type in ("tool_use_start", "done"):
                if spinner:
                    spinner.stop()
                    spinner = None
                if chunk.type == "done":
                    got_done = True
                break

        # Phase 2: Stream remaining chunks inside Rich Live (spinner is stopped)
        if got_done or not accumulated:
            # Nothing to stream — either done or no text yet
            if accumulated:
                self.console.print(view(accumulated))
            return accumulated

        try:
            with Live(
                view(accumulated),
                console=self.console,
                refresh_per_second=15,
                vertical_overflow="visible",
            ) as live:
                for chunk in chunks:
                    if chunk.type == "text":
                        accumulated += chunk.text
                        live.update(view(accumulated))

                    elif chunk.type == "tool_use_start":
                        live.update(view(accumulated))

                    elif chunk.type == "done":
                        live.update(view(accumulated))
                        break
        except Exception:
            if accumulated:
                self.console.print(view(accumulated))

        return accumulated

    def render_welcome(
        self,
        gateway=None,
        show_banner: bool = False,
        workspace_context: str = "",
    ) -> None:
        assert Text is not None  # guarded by __init__
        self.console.print()
        if show_banner:
            from axiom.setup.renderer import _BANNER

            banner_text = Text(_BANNER.strip("\n"), style="bold #00cfff")
            self.console.print(banner_text)
        else:
            title = Text(f"{_brand_cli()} chat", style="bold #00cfff")
            self.console.print("  ", title)

        from ..start_context import sources_banner_line

        banner = sources_banner_line()
        if banner:
            style = "bold yellow" if "TEST MODE" in banner else "bold"
            self.console.print(Text(f"  {banner}", style=style))

        if gateway is not None:
            from ..start_context import start_context_lines

            provider = predicted_provider(gateway)
            lines = start_context_lines(
                provider, model_override=getattr(gateway, "_model_override", None)
            )
            for index, line in enumerate(lines):
                style = "yellow" if provider is None and index == 0 else "dim"
                self.console.print(Text(f"  {line}", style=style))

        # Workspace context from model.yaml
        if workspace_context:
            from ..workspace import workspace_summary_line

            summary = workspace_summary_line(workspace_context)
            if summary:
                ws_text = Text(f"  {summary}", style="dim green")
                self.console.print(ws_text)
            # Show materials line if present
            for line in workspace_context.splitlines()[1:]:
                if line.startswith("Materials:"):
                    mat_text = Text(f"    {line}", style="dim")
                    self.console.print(mat_text)
                    break

        tips = Text("  ", style="dim")
        tips.append("/help", style="dim cyan")
        tips.append(" for commands  ", style="dim")
        tips.append("ctrl-c", style="dim cyan")
        tips.append(" to interrupt  ", style="dim")
        tips.append("/exit", style="dim cyan")
        tips.append(" to quit", style="dim")
        self.console.print(tips)
        self.console.print()

    def render_tool_start(self, name: str, params: dict[str, Any]) -> None:
        key_params = ""
        if params:
            items = list(params.items())[:2]
            key_params = " " + " ".join(f"{k}={v}" for k, v in items)
        self.console.print(f"  [tool.name]{name}[/]{key_params} ...", end="")
        self._active_spinner = True

    def render_tool_result(self, name: str, result: dict[str, Any], elapsed: float) -> None:
        # Clear previous line
        if self._active_spinner:
            self.console.print("\r" + " " * 60, end="\r")
            self._active_spinner = None

        if "error" in result:
            self.console.print(
                f"  [tool.fail]x[/] {name} failed ({elapsed:.1f}s): "
                f"{escape(_displayable(str(result['error']), self.console.encoding))}"
            )
        else:
            self.console.print(f"  [tool.ok]v[/] {name} ({elapsed:.1f}s)")
            view = tool_result_view(result)
            if view:
                # markup=False: a column header or a unit may contain square
                # brackets, and rich would read those as style tags and eat
                # them. highlight=False for the same reason in reverse — the
                # table is already laid out and does not want re-colouring.
                self.console.print(view.rstrip("\n"), markup=False, highlight=False)

    def render_approval_prompt(self, action: Action) -> str:
        self.console.print()
        self.console.print("  [yellow]--- Write operation ---[/]")
        params = _format_params(action.params)
        self.console.print(f"  [bold]{action.name}[/]: {params}")
        self.console.print("  [yellow]" + "-" * 30 + "[/]")
        self.console.print("  " + approval_legend(_paint_approval_key), markup=True)
        self.console.print()

        while True:
            try:
                raw = input("  > ")
            except (EOFError, KeyboardInterrupt):
                return "r"
            choice = parse_approval_choice(raw)
            if choice is not None:
                return choice
            self.console.print(f"  {APPROVAL_RETRY}", markup=False)

    def render_action_result(self, action: Action) -> None:
        from axiom.infra.orchestrator.actions import ActionStatus

        if action.status == ActionStatus.COMPLETED:
            result = action.result or {}
            if "error" in result:
                self.console.print(f"  [red]![/] {result['error']}")
            elif "url" in result:
                self.console.print(
                    f"  [green]Published:[/] {result['url']} ({result.get('version', '')})"
                )
            elif "output" in result:
                self.console.print(f"  [green]Generated:[/] {result['output']}")
            elif "documents" in result:
                docs = result["documents"]
                if not docs:
                    self.console.print("  No tracked documents.")
                else:
                    for d in docs:
                        self.console.print(
                            f"  {d['doc_id']}: {d['status']} ({d.get('version', '')})"
                        )
            elif "changed" in result:
                changed = result["changed"]
                if not changed:
                    self.console.print("  No changes since last publish.")
                else:
                    for c in changed:
                        self.console.print(f"  {c}")
            else:
                for k, v in result.items():
                    self.console.print(f"  {k}: {v}")
        elif action.status == ActionStatus.REJECTED:
            self.console.print(f"  [yellow]\\[skipped][/] {action.name}")
        elif action.status == ActionStatus.FAILED:
            self.console.print(f"  [red]\\[failed][/] {action.error}")

    def render_status(
        self,
        model: str,
        tokens_in: int,
        tokens_out: int,
        cost: float,
        tier: str | None = None,
        where: dict | None = None,
    ) -> None:
        parts = []
        if model:
            parts.append(model)
        parts.append(f"{tokens_in}in/{tokens_out}out")
        if cost is None:
            parts.append("unpriced")
        elif cost > 0:
            parts.append(f"${cost:.4f}")
        if tier:
            parts.append(f"[{tier}]")
        line = " | ".join(parts)
        self.console.print(f"  [status]{line}[/]", markup=True)
        if where:
            from rich.markup import escape

            from ..where import is_test_mode, stamp_from_dict

            # Invented sample data on every reply, in colour; then a remote placement.
            if is_test_mode(where):
                style = "bold yellow"
            else:
                style = "yellow" if where.get("placement") == "remote-node" else "status"
            self.console.print(f"  [{style}]{escape('↳ ' + stamp_from_dict(where))}[/]")

    def render_thinking(self, text: str, collapsed: bool = True) -> None:
        assert Panel is not None and Text is not None  # guarded by __init__
        if not text:
            return
        lines = text.splitlines()
        if collapsed and len(lines) > 2:
            display_text = "\n".join(lines[:2]) + f"\n... ({len(lines) - 2} more lines)"
        else:
            display_text = text

        panel = Panel(
            Text(display_text, style="thinking"),
            title="Thinking",
            border_style="dim",
            expand=False,
            padding=(0, 1),
        )
        self.console.print(panel)

    def render_message(self, role: str, content: str) -> None:
        assert Markdown is not None  # guarded by __init__
        if role == "assistant":
            self.console.print()
            self.console.print(Markdown(content))
            self.console.print()
        elif role == "user":
            pass
        elif role == "system":
            self.console.print(f"  [dim]\\[system] {content}[/]")
        elif role == "tool_result":
            self.console.print(f"  [dim]{content}[/]")

    def render_citations(self, chunks: Sequence[Any]) -> None:
        """A dim Sources list under the answer; nothing when ungrounded."""
        entries = citation_entries(chunks)
        if not entries:
            return
        self.console.print()
        self.console.print("  [dim]Sources:[/]")
        for e in entries:
            self.console.print(f"  [dim]\\[{e['key']}] {e['title']}  {e['path']}[/]")
        self.console.print()

    def render_session_list(self, sessions: list[dict[str, Any]]) -> None:
        if not sessions:
            self.console.print("  No saved sessions.")
            return

        self.console.print()
        self.console.print("  [bold]Saved sessions:[/]")
        for s in sessions:
            sid = s.get("id", "?")
            msgs = s.get("messages", 0)
            updated = s.get("updated", "")
            self.console.print(f"  [cyan]{sid}[/]  {msgs} messages  [dim]{updated}[/]")
        self.console.print()


def _format_params(params: dict[str, Any]) -> str:
    if not params:
        return "(no parameters)"
    parts = []
    for k, v in params.items():
        parts.append(f"{k}={v}")
    return "  |  ".join(parts)
