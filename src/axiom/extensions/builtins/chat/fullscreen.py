# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Full-screen chat TUI — fixed bottom input with scrollable output.

Replaces the sequential print-based REPL with a prompt_toolkit Application
using a split layout:

    ┌─────────────────────────────────────┐
    │  Output (scrollable, styled)        │  Buffer + BufferControl + Lexer
    │  you> Hey there.                    │
    │  Hello! I'm neut...                 │
    │  · Thinking… (3s · esc to cancel)   │  ConditionalContainer
    │     claude-sonnet · 245in/1840out   │  FormattedTextControl (status, right)
    │  ─────────────────────────────────  │  FormattedTextControl (border)
    │  you> [cursor here]                 │  Buffer + BufferControl + BeforeInput
    │  ─────────────────────────────────  │  FormattedTextControl (border)
    │  >> ask mode  (shift+tab)  · ctrl+d │  FormattedTextControl (toolbar)
    └─────────────────────────────────────┘

Threading model:
    Main thread  — prompt_toolkit event loop (app.run())
    Agent thread — agent.turn() in daemon Thread
    Spinner      — animates FormattedText at 60ms, calls app.invalidate()
    Approval     — agent thread blocks on Event; main thread unblocks
"""

from __future__ import annotations

from axiom.llm.gateway import predicted_provider

import logging
import os
import random
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from bisect import bisect_left
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from prompt_toolkit import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.clipboard import ClipboardData
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import ConditionalKeyBindings, KeyBindings, merge_key_bindings
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    Float,
    FloatContainer,
    HSplit,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension as D
from prompt_toolkit.layout.layout import Layout
from prompt_toolkit.layout.margins import Margin
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import (
    AppendAutoSuggestion,
    BeforeInput,
    Processor,
    Transformation,
)
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.selection import SelectionState, SelectionType
from prompt_toolkit.styles import Style, merge_styles

from axiom.extensions.builtins.hygiene import acquire_dir
from axiom.infra.hash_utils import MEDIUM, fingerprint
from axiom.infra.time_utils import time_ago

from .clipboard import SystemClipboard
from .completion import accept_suggestion
from .permissions import APPROVAL_RETRY, approval_legend, parse_approval_choice
from .providers.base import RenderProvider, citation_entries
from .pulse_spinner import (
    _FRAME_INTERVAL,
    PULSE_FRAMES,
    _format_elapsed,
    _format_tokens,
)
from axiom.infra.paths import get_user_state_dir

if TYPE_CHECKING:
    from axiom.infra.gateway import StreamChunk
    from axiom.infra.orchestrator.actions import Action
    from axiom.infra.orchestrator.session import SessionStore

    from .agent import ChatAgent

from axiom.extensions.builtins.update.background import BackgroundUpdateChecker
from axiom.extensions.builtins.update.version_check import VersionInfo

#: The alert watcher's failures used to be silent, which is
#: indistinguishable from "no alerts" — the confusion that cost its
#: first live test.
_ALERT_LOG = logging.getLogger("axiom.chat.alerts")


# ---------------------------------------------------------------------------
# Color theme — matches Cherenkov blue brand from setup/renderer.py
# ---------------------------------------------------------------------------

_CHERENKOV = "#00cfff"

_CHERENKOV_DIM = "#009fcc"  # Slightly muted Cherenkov for secondary elements

_STYLE = Style.from_dict(
    {
        # Markdown in output
        "md.heading": f"{_CHERENKOV} bold",
        "md.bold": "bold",
        "md.code": _CHERENKOV_DIM,
        "md.list-bullet": _CHERENKOV_DIM,
        "md.blockquote": "#6c6c6c italic",
        # Semantic lines
        "dim": "#6c6c6c",
        "user-prefix": f"{_CHERENKOV} bold",
        "success": "#5faf5f",
        "error": "#d75f5f",
        "warning": "#d7af5f",
        # Alerts are lighter than `warning` on purpose: a warning is about
        # THIS conversation going wrong, an alert is the world reporting in.
        # They must not read as the same event.
        "alert": "#ffd787",
        "alert.gutter": "#d7af5f",
        "welcome": f"{_CHERENKOV} bold",
        "gateway.ok": "#5faf5f",
        "gateway.stub": "#d7af5f",
        "slash-cmd": _CHERENKOV_DIM,
        # UI chrome
        "border": "#6c6c6c",
        "prompt": f"{_CHERENKOV} bold",
        "toolbar.arrow": _CHERENKOV,
        "toolbar.mode": f"{_CHERENKOV} bold",
        "toolbar.dim": "#6c6c6c",
        "toolbar.approval": "#d7af5f",
        "status": "#6c6c6c",
        "spinner.detail": "#6c6c6c",
        "placeholder": "#585858 italic",
        "auto-suggestion": "#6c6c6c",  # the gray completion Tab / Right accepts
        # Tables
        "table.pipe": _CHERENKOV_DIM,
        "table.header": f"{_CHERENKOV_DIM} bold",
        "table.separator": "#6c6c6c",
        # A pre-rendered grid reads as a drawn object: the frame and the
        # column headings are structure and stay white, so the eye can find
        # the shape; the cell contents carry the colour, because they are what
        # is actually being reported. Colouring the frame instead put the
        # emphasis on the furniture.
        "grid.frame": "#d0d0d0",
        "grid.header": "#ffffff bold",
        "grid.cell": _CHERENKOV,
        # Mermaid / diagrams
        "diagram.label": f"{_CHERENKOV} bold",
        "diagram.code": "#7a9cc7",
        "diagram.keyword": "#7a9cc7 bold",
        "diagram.rendered": "#5faf5f italic",
        # Autocomplete menu
        "completion-menu": "bg:#1a1a2e #c0c0c0",
        "completion-menu.completion": "bg:#1a1a2e #c0c0c0",
        "completion-menu.completion.current": f"bg:{_CHERENKOV_DIM} #000000",
        # Text selection (prompt_toolkit uses "class:selected" for selection highlight)
        "selected": "bg:#264f78",
        # Scroll indicator
        "scrollbar.thumb": "bg:#444444",
        # Session picker
        "picker.header": f"{_CHERENKOV} bold",
        "picker.cursor": f"{_CHERENKOV} bold",
        "picker.check": "#5faf5f bold",
        "picker.uncheck": "#6c6c6c",
        "picker.sid": _CHERENKOV_DIM,
        "picker.meta": "#6c6c6c",
        "picker.detail": "#6c6c6c italic",
    }
)

# Sci Displays (ADR-039 D12) — Pygments-token styles for in-line code-block
# rendering. The Axiom dark theme is the source of truth; we merge it into
# the prompt_toolkit style sheet so the lexer can emit
# ``class:pygments.keyword`` etc. and have them styled with the brand palette.
try:
    from prompt_toolkit.styles.pygments import style_from_pygments_cls

    from axiom.extensions.builtins.scidisplay.themes import AxiomDarkTheme

    _STYLE = merge_styles([_STYLE, style_from_pygments_cls(AxiomDarkTheme)])
except Exception:
    # scidisplay not installed (unusual install) — fall back to dim code blocks.
    pass


# ---------------------------------------------------------------------------
# Output lexer — styles each line of the output buffer
# ---------------------------------------------------------------------------

_RE_HEADING = re.compile(r"^(\s*)(#{1,3})\s+(.+)$")
_RE_BOLD = re.compile(r"\*\*(.+?)\*\*")
_RE_CODE = re.compile(r"`([^`]+)`")
_RE_LIST = re.compile(r"^(\s*)[-*]\s+(.+)$")

# A wrapped line continues under the text it belongs to. `_RE_WRAP_MARKER`
# measures a list marker so the continuation hangs under the item's text
# rather than under its bullet, and `_RE_WRAP_QUOTE` carries a quote marker
# down every line so a quote does not silently end mid-sentence.
_RE_WRAP_QUOTE = re.compile(r"^(?:> ?)+")
_RE_WRAP_MARKER = re.compile(r"^(?:[-*+]|\d+[.)])\s+")


def _wrap_indents(line: str) -> tuple[str, str, str]:
    """Split ``line`` into (body, first-line indent, continuation indent).

    A paragraph keeps its own margin — adding a hanging indent to running
    prose is what made wrapped answers look ragged. A list item hangs under
    its own text, measured from the marker, because ``1. `` is three columns
    and ``10. `` is four; a flat two only ever looked right for ``- ``.
    """
    stripped = line.lstrip()
    indent = line[: len(line) - len(stripped)]

    quote = _RE_WRAP_QUOTE.match(stripped)
    if quote:
        prefix = quote.group(0)
        body, inner_init, inner_cont = _wrap_indents(stripped[len(prefix) :])
        return body, indent + prefix + inner_init, indent + prefix + inner_cont

    marker = _RE_WRAP_MARKER.match(stripped)
    if marker:
        return stripped[marker.end() :], indent + marker.group(0), indent + " " * marker.end()

    return stripped, indent, indent
_RE_ORDERED = re.compile(r"^(\s*)\d+\.\s+(.+)$")
_RE_STATUS = re.compile(r"^\s+\S.*\d+in/\d+out")
_RE_SLASH = re.compile(r"^(\s+)(/\w+)(\s+.*)$")
# Repaint throttle window for streamed output (seconds).
_INVALIDATE_WINDOW = 0.05

# Terminal cells between the text column and the right edge of the terminal:
#   2  scrollbar  ``scrollbar_column`` in ``root_split`` (FullScreenChat._build_app)
#   1  gutter     ``scrollbar_gutter``, blank, between the main column and the bar
#   1  margin     the last cell of the main column, left free by the wrap width:
#                 BufferControl keeps one cell after every line for the cursor,
#                 and with wrap_lines a line that fills the window pushes that
#                 cell onto a blank continuation row, so the text is wrapped one
#                 cell short of its window.
# Everything that has to line up horizontally (wrapped text, border rules, the
# status line) is sized from ``columns - _CHROME_WIDTH`` through
# ``FullScreenChat._content_width``. The rules used to skip the margin and so
# were one cell wider than the text they framed (D9).
#
# And on the LEFT there was nothing at all: text began in column 0, hard
# against the terminal's edge, while the right side kept three visible cells
# of chrome. Reading a paragraph that starts flush against the frame is the
# complaint that produced this constant. It is a gutter in the same VSplit
# rather than an indent added to each line, so wrapping, selection and the
# pre-rendered tables all keep working on a narrower column instead of
# having to know about a prefix.
_LEFT_PAD = 2  # blank cells between the terminal edge and the text column

_CHROME_WIDTH = _LEFT_PAD + 4  # left pad + 2 scrollbar + 1 gutter + 1 margin

#: Box-drawing characters only a pre-rendered table carries. A block holding
#: any of these was laid out by something that already knew the width — the
#: shared `cli_format.table` — so the markdown aligner must leave it alone.
#: Re-aligning it collapses padding that was computed on purpose, and the
#: rules (drawn with ─, not the markdown separator's ASCII -) fall through to
#: the generic wrapper and overflow onto their own line. That is the whole
#: reason bordered tables looked broken in this pane.
_BOX_DRAWING = frozenset("┌┐└┘├┤┬┴┼─│╭╮╰╯")

_RE_TABLE_ROW = re.compile(r"^(\s*)[|\u2502](.+)[|\u2502]\s*$")
_RE_TABLE_SEP = re.compile(r"^(\s*)[|\u2502][\s:]*-[-\s:|]*[|\u2502]\s*$")

# Sci Displays code-rendering bridge — Pygments tokenization → prompt_toolkit
# class names. The merged style sheet (above) maps these classes to brand
# colors, so the lexer just emits the right class strings here.
#
# Per-language lexer cache: get_lexer_by_name() is non-trivial cost, and we
# call it once per visible line during rendering.
_PYGMENTS_LEXER_CACHE: dict[str, Any] = {}


def _resolve_pygments_lexer(language: str):
    """Return a cached Pygments lexer for ``language``, or None on miss."""
    if language in _PYGMENTS_LEXER_CACHE:
        return _PYGMENTS_LEXER_CACHE[language]
    try:
        from pygments.lexers import get_lexer_by_name

        lexer = get_lexer_by_name(language, stripnl=False, ensurenl=False)
    except Exception:
        lexer = None
    _PYGMENTS_LEXER_CACHE[language] = lexer
    return lexer


def _pygments_token_to_class(token) -> str:
    """Map a Pygments Token to a prompt_toolkit class name.

    Format: ``class:pygments.keyword.constant`` for ``Token.Keyword.Constant``.
    The ``Token`` prefix is dropped (per prompt_toolkit's
    ``style_from_pygments_cls`` convention) and replaced with ``pygments``;
    rest is lowercased dotted path. The class root is ``pygments`` so the
    style sheet from ``style_from_pygments_cls`` matches.
    """
    parts = [p.lower() for p in str(token).split(".")]
    if parts and parts[0] == "token":
        parts = parts[1:]
    if not parts:
        return "class:pygments"
    return "class:pygments." + ".".join(parts)


def _style_code_line(line: str, language: str) -> list[tuple[str, str]]:
    """Tokenize one line via Pygments and return prompt_toolkit-styled tuples.

    Falls back to a single ``class:dim`` tuple if the language can't be
    resolved or tokenization raises — never breaks the lexer pipeline.
    """
    lexer = _resolve_pygments_lexer(language)
    if lexer is None:
        return [("class:dim", line)]
    try:
        tokens = list(lexer.get_tokens(line))
    except Exception:
        return [("class:dim", line)]
    return [
        (_pygments_token_to_class(tok), text)
        for tok, text in tokens
        if text  # skip empty fragments
    ]


# Mermaid keywords for syntax highlighting
_MERMAID_KEYWORDS = {
    "graph",
    "subgraph",
    "end",
    "flowchart",
    "sequenceDiagram",
    "classDiagram",
    "stateDiagram",
    "erDiagram",
    "gantt",
    "pie",
    "gitgraph",
    "mindmap",
    "timeline",
    "style",
    "class",
    "click",
    "participant",
    "actor",
    "note",
    "loop",
    "alt",
    "opt",
    "par",
    "LR",
    "RL",
    "TB",
    "BT",
    "TD",
}


_FENCE = "```"
_DOC_KEY_TAIL = 256  # trailing chars folded into the lexer's invalidation key


class _OutputLexer(Lexer):
    """Applies markdown-like styling to the output buffer line-by-line.

    Styling is lazy: ``lex_document`` does O(1) work and returns a
    ``get_line`` that styles each line the first time the renderer asks for
    it, so a repaint costs the visible window rather than the whole
    scrollback (D4).  The only cross-line state -- whether a line sits inside
    a fenced code block, and in which language -- comes from an incremental
    fence scan in ``_LexedDocument`` that never runs past the highest line
    requested so far.

    Also overlays ``class:selected`` on the active mouse-drag selection
    (read from ``_ScrollableBufferControl.sel_start / sel_end``).  This
    is done in the lexer instead of ``HighlightSelectionProcessor`` because
    focus stays on the input buffer during drag — the built-in processor
    only highlights the *focused* control.
    """

    def __init__(self, control: _ScrollableBufferControl | None = None):
        self._control = control
        self._doc_key: tuple[int, int] | None = None

    def invalidation_hash(self):
        # Bust the fragment cache when the selection changes (text unchanged,
        # styling not) and when the text changes.  prompt_toolkit already keys
        # its cache on the full text; the O(1) text component recorded by
        # ``lex_document`` covers any consumer that keys on this hash alone.
        ctrl = self._control
        if ctrl:
            return (id(self), self._doc_key, ctrl.sel_start, ctrl.sel_end)
        return (id(self), self._doc_key)

    def lex_document(self, document):  # type: ignore[override]
        text = document.text
        self._doc_key = (len(text), hash(text[-_DOC_KEY_TAIL:]))

        # Snapshot the selection range (may change between renders)
        ctrl = self._control
        sel_start = ctrl.sel_start if ctrl else None
        sel_end = ctrl.sel_end if ctrl else None

        return _LexedDocument(self, document, sel_start, sel_end).get_line

    # -- line-level dispatch ------------------------------------------------

    def _style_line(self, line: str) -> list[tuple[str, str]]:
        stripped = line.strip()

        # Rendered mermaid diagram placeholder
        if stripped.startswith("\u25b8 Diagram rendered"):
            return [("class:diagram.rendered", line)]

        # The reply stamp of a test-mode machine: invented sample data, in colour on every reply.
        if stripped.startswith("\u21b3 TEST MODE"):
            return [("class:warning", line)]

        # Picker lines
        if stripped.startswith("\u2514 "):
            return [("class:picker.detail", line)]
        if stripped.startswith(("Select a session", "Archive sessions")):
            return [("class:picker.header", line)]
        if line.startswith(" > "):
            return [("class:picker.cursor", line)]
        if stripped.startswith(("[x]", "[ ]")):
            # Multi-select row (not highlighted)
            idx = line.index("[")
            check = line[idx : idx + 3]
            rest = line[idx + 3 :]
            style = "class:picker.check" if check == "[x]" else "class:picker.uncheck"
            return [
                ("", line[:idx]),
                (style, check),
                ("class:picker.meta", rest),
            ]
        # Single-select non-cursor rows: "   <12-char-hex>  ..."
        if (
            len(stripped) > 12
            and re.match(r"^[0-9a-f]{12}\b", stripped)
            and not stripped.startswith("you> ")
        ):
            idx = line.index(stripped[:12])
            return [
                ("", line[:idx]),
                ("class:picker.sid", stripped[:12]),
                ("class:picker.meta", line[idx + 12 :]),
            ]

        # User message echo: "you> ..."
        if stripped.startswith("you> "):
            idx = line.index("you> ")
            return [
                ("", line[:idx]),
                ("class:user-prefix", "you> "),
                ("class:md.bold", line[idx + 5 :]),
            ]

        # Headings: ## ... — strip ** markers and leading emoji
        m = _RE_HEADING.match(line)
        if m:
            indent = m.group(1)  # leading whitespace
            text = m.group(3).replace("**", "")  # heading text
            # Strip leading emoji (Unicode emoji + variation selectors)
            text = re.sub(r"^[\U0001f300-\U0001f9ff\u2600-\u27bf\ufe0f\u200d]+\s*", "", text)
            return [("class:md.heading", f"{indent}{text}")]

        # Status line: model | 1234in/567out
        if _RE_STATUS.match(line):
            return [("class:dim", line)]

        # Tool results
        if stripped.startswith("v ") and "(" in stripped:
            return [("class:success", line)]
        if stripped.startswith("x ") and ("failed" in stripped or "(" in stripped):
            return [("class:error", line)]

        # System / thinking / status
        if (
            stripped.startswith("[system]")
            or stripped.startswith("[thinking]")
            or stripped.startswith("[tip]")
        ):
            return [("class:dim", line)]
        # Alerts arriving from a monitor. Both the header and the gutter-
        # prefixed body carry the style, so a wrapped alert does not end up
        # half-coloured.
        if stripped.startswith("⚠ alert ·"):
            return [("class:alert", line)]
        if stripped.startswith("│ ") and not stripped.startswith("│ |"):
            return [("class:alert.gutter", line[: line.index("│") + 1]),
                    ("class:alert", line[line.index("│") + 1 :])]

        if stripped.startswith("[skipped]"):
            return [("class:warning", line)]
        if stripped.startswith("[failed]") or stripped.startswith("[error]"):
            return [("class:error", line)]

        # Approval prompt
        if stripped.startswith("--- Write operation") or stripped == "-" * 30:
            return [("class:warning", line)]

        # Mascot / banner (box-drawing characters)
        if any(ch in stripped for ch in "\u256d\u256e\u2570\u256f\u25d5\u2550\u2518\u2514"):
            return [("class:welcome", line)]

        # Welcome version line: "  Neut v0.1.0 — ..."
        if stripped.startswith("Neut v") and "\u2014" in stripped:
            return [("class:welcome", line)]

        # Metadata lines: org line, path line
        if stripped.startswith("  ") and (
            stripped.endswith("Engineering") or stripped.startswith("/")
        ):
            return [("class:dim", line)]

        # Help hint line
        if stripped.startswith("Type /help"):
            return self._style_help_hint(line)

        # Slash command in help listing: "  /help   Show this help"
        m = _RE_SLASH.match(line)
        if m:
            return [
                ("", m.group(1)),
                ("class:slash-cmd", m.group(2)),
                ("", m.group(3)),
            ]

        # Bold section headers (e.g., "  Chat Commands:")
        if stripped.endswith(":") and not stripped.startswith("-"):
            if _RE_BOLD.search(stripped) is None and len(stripped) < 60:
                return [("class:md.bold", line)]

        # List items: - ...
        m = _RE_LIST.match(line)
        if m:
            return self._style_list_item(m.group(1), "-", m.group(2))

        m = _RE_ORDERED.match(line)
        if m:
            indent = m.group(1)
            rest = line[len(indent) :]
            dot_pos = rest.index(". ")
            num = rest[: dot_pos + 2]
            content = rest[dot_pos + 2 :]
            return [
                ("", indent),
                ("class:md.list-bullet", num),
                *self._parse_inline(content),
            ]

        # Blockquote: > ...
        if stripped.startswith(">"):
            return [("class:md.blockquote", line)]

        # Default: inline markdown
        return self._parse_inline(line)

    # -- helpers ------------------------------------------------------------

    def _style_list_item(
        self,
        indent: str,
        bullet: str,
        content: str,
    ) -> list[tuple[str, str]]:
        return [
            ("", indent),
            ("class:md.list-bullet", f"{bullet} "),
            *self._parse_inline(content),
        ]

    def _parse_inline(self, line: str) -> list[tuple[str, str]]:
        """Parse **bold** and `code` inline markers."""
        if not line:
            return [("", "")]

        # Collect matches
        matches: list[tuple[int, int, str, str]] = []
        for m in _RE_BOLD.finditer(line):
            matches.append((m.start(), m.end(), "class:md.bold", m.group(1)))
        for m in _RE_CODE.finditer(line):
            matches.append(
                (m.start(), m.end(), "class:md.code", f"`{m.group(1)}`"),
            )

        # Sort by position, drop overlaps
        matches.sort(key=lambda x: x[0])
        filtered: list[tuple[int, int, str, str]] = []
        last_end = 0
        for start, end, style, text in matches:
            if start >= last_end:
                filtered.append((start, end, style, text))
                last_end = end

        # Build fragments
        fragments: list[tuple[str, str]] = []
        pos = 0
        for start, end, style, text in filtered:
            if start > pos:
                fragments.append(("", line[pos:start]))
            fragments.append((style, text))
            pos = end

        if pos < len(line):
            fragments.append(("", line[pos:]))

        return fragments if fragments else [("", line)]

    def _style_mermaid_line(self, line: str) -> list[tuple[str, str]]:
        """Style a line inside a ```mermaid block with keyword highlighting."""
        stripped = line.strip()
        if not stripped:
            return [("class:diagram.code", line)]

        # Highlight keywords at the start of lines
        first_word = stripped.split()[0].rstrip(":")
        if first_word in _MERMAID_KEYWORDS:
            idx = line.index(first_word)
            return [
                ("class:diagram.code", line[:idx]),
                ("class:diagram.keyword", first_word),
                ("class:diagram.code", line[idx + len(first_word) :]),
            ]

        # Style directives (e.g., "style A fill:#ff5722,color:#fff")
        if stripped.startswith("style ") or stripped.startswith("class "):
            return [("class:dim", line)]

        return [("class:diagram.code", line)]

    def _style_table_row(
        self,
        line: str,
        is_header: bool,
    ) -> list[tuple[str, str]]:
        """Style a markdown table row with colored pipes and header bold."""
        # Normalise box-drawing │ to ASCII | before splitting
        normalised = line.replace("\u2502", "|")
        fragments: list[tuple[str, str]] = []
        parts = normalised.split("|")

        for i, part in enumerate(parts):
            if i > 0:
                fragments.append(("class:table.pipe", "\u2502"))  # │ instead of |
            if part:
                if is_header:
                    fragments.append(("class:table.header", part))
                else:
                    fragments.extend(self._parse_inline(part))

        return fragments if fragments else [("", line)]

    def _style_grid_row(self, line: str, is_header: bool) -> list[tuple[str, str]]:
        """Style a row of a pre-rendered box-drawing grid.

        The markdown styler beside this one colours the pipes and leaves
        everything it does not recognise alone — and it does not recognise a
        box-drawing rule, because those are ─ rather than the markdown
        separator's ASCII -. The result was a table half in colour and half
        not, with the coloured half being the frame.

        Here the frame is one colour throughout and the contents carry the
        emphasis.
        """
        fragments: list[tuple[str, str]] = []
        run: list[str] = []
        run_is_frame: bool | None = None

        def flush() -> None:
            if not run:
                return
            text = "".join(run)
            if run_is_frame:
                fragments.append(("class:grid.frame", text))
            elif is_header:
                fragments.append(("class:grid.header", text))
            else:
                fragments.append(("class:grid.cell", text))
            run.clear()

        for ch in line:
            frame = ch in _BOX_DRAWING
            if run_is_frame is None or frame == run_is_frame:
                run.append(ch)
                run_is_frame = frame
            else:
                flush()
                run.append(ch)
                run_is_frame = frame
        flush()
        return fragments or [("", line)]

    def _style_help_hint(self, line: str) -> list[tuple[str, str]]:
        parts: list[tuple[str, str]] = []
        pos = 0
        for cmd in ("/help", "/exit"):
            idx = line.find(cmd, pos)
            if idx >= 0:
                if idx > pos:
                    parts.append(("class:dim", line[pos:idx]))
                parts.append(("class:slash-cmd", cmd))
                pos = idx + len(cmd)
        if pos < len(line):
            parts.append(("class:dim", line[pos:]))
        return parts if parts else [("class:dim", line)]


# ---------------------------------------------------------------------------
# Table alignment — reformats markdown tables with padded columns
# ---------------------------------------------------------------------------


class _LexedDocument:
    """One document's lazily styled lines: the state behind ``get_line``.

    Nothing is styled until asked for, and each line is styled at most once.
    The code-fence scan that decides whether a line is inside a fenced block
    walks the raw text marker to marker with ``str.find`` (C speed, no
    per-line Python work) and stops at the highest line requested so far.
    Each instance belongs to the ``get_line`` closure prompt_toolkit caches
    per (text, invalidation_hash), so an older document keeps its own state.
    """

    def __init__(
        self,
        lexer: _OutputLexer,
        document: Document,
        sel_start: int | None,
        sel_end: int | None,
    ):
        self._lexer = lexer
        self._document = document
        self._text = document.text
        self._lines: list[str] | None = None  # document.lines, split on first use
        self._sel_start = sel_start
        self._sel_end = sel_end
        self._styled: dict[int, list[tuple[str, str]]] = {}
        # Fence scan state: every fence on lines < _scanned_through is known;
        # the scan resumes at char offset _scan_pos, which is on line _scan_line.
        self._fence_lines: list[int] = []
        self._fence_langs: list[str] = []  # language opened by each fence, "" on close
        self._scan_pos = 0
        self._scan_line = 0
        self._scanned_through = 0
        self._scan_done = False

    def get_line(self, lineno: int) -> list[tuple[str, str]]:
        try:
            return self._styled[lineno]
        except KeyError:
            pass
        lines = self._lines
        if lines is None:
            lines = self._lines = self._document.lines
        if not 0 <= lineno < len(lines):
            return [("", "")]
        fragments = self._style(lineno, lines)
        if self._sel_start is not None and self._sel_end is not None:
            line_start = self._document.translate_row_col_to_index(lineno, 0)
            fragments = _overlay_selection_on_line(
                fragments, line_start, len(lines[lineno]), self._sel_start, self._sel_end
            )
        self._styled[lineno] = fragments
        return fragments

    # -- per-line dispatch (mirrors the pre-D4 eager loop) ------------------

    def _style(self, lineno: int, lines: list[str]) -> list[tuple[str, str]]:
        line = lines[lineno]
        stripped = line.strip()
        in_code, code_lang = self._state_before(lineno)
        lexer = self._lexer

        # --- Code fences ---
        if stripped.startswith(_FENCE):
            if not in_code:
                if stripped[3:].strip().lower() == "mermaid":
                    return [
                        ("class:dim", line[: line.find(_FENCE)]),
                        ("class:diagram.label", "\u25b8 Mermaid Diagram"),
                    ]
                return [("class:dim", line)]
            if code_lang == "mermaid":
                return [
                    ("class:dim", line[: line.find(_FENCE)]),
                    ("class:diagram.label", "\u25c2 end diagram"),
                ]
            return [("class:dim", line)]

        if in_code:
            if code_lang == "mermaid":
                return lexer._style_mermaid_line(line)
            if code_lang:
                # Sci Displays code rendering: Pygments-tokenize the line
                # and emit class:pygments.<token> tuples so the merged
                # style sheet colors it with the Axiom brand palette.
                return _style_code_line(line, code_lang)
            return [("class:dim", line)]

        # --- Table rows ---
        if _RE_TABLE_SEP.match(line):
            return [("class:table.separator", line)]

        if _BOX_DRAWING & set(line):
            # A pre-rendered grid. The header is the row directly BELOW the
            # top edge — not "any row followed by a rule", which is also true
            # of the last wrapped line of every cell and painted each of them
            # as a heading.
            is_header = (
                lineno > 0
                and "┬" in lines[lineno - 1]
                and "┼" not in line
                and "┴" not in line
            )
            return lexer._style_grid_row(line, is_header)

        if _RE_TABLE_ROW.match(line):
            # A row followed by a separator line is the header row
            is_header = lineno + 1 < len(lines) and bool(_RE_TABLE_SEP.match(lines[lineno + 1]))
            return lexer._style_table_row(line, is_header)

        return lexer._style_line(line)

    # -- incremental fence scan -----------------------------------------------

    def _state_before(self, lineno: int) -> tuple[bool, str]:
        """``(in_code, language)`` in force at the start of *lineno*."""
        while not self._scan_done and self._scanned_through < lineno:
            self._scan_next_fence()
        above = bisect_left(self._fence_lines, lineno)  # fences strictly above
        if above % 2:  # an unmatched opening fence above -> inside its block
            return True, self._fence_langs[above - 1]
        return False, ""

    def _scan_next_fence(self) -> None:
        """Advance the scan to the next ``` marker, or mark the text exhausted."""
        text = self._text
        pos = text.find(_FENCE, self._scan_pos)
        if pos < 0:
            self._scan_done = True
            return
        line_no = self._scan_line + text.count("\n", self._scan_pos, pos)
        line_end = text.find("\n", pos)
        if line_end < 0:
            line_end = len(text)
        # A fence is a line whose first non-blank characters are ``` -- the
        # same test as ``line.strip().startswith("```")`` in ``_style``.
        before = text[text.rfind("\n", 0, pos) + 1 : pos]
        if not before or before.isspace():
            self._fence_lines.append(line_no)
            if len(self._fence_lines) % 2:  # opening fence: record its language
                self._fence_langs.append(text[pos + 3 : line_end].strip().lower())
            else:
                self._fence_langs.append("")
        # Either way nothing else on this line can open or close a block.
        self._scan_pos = line_end
        self._scan_line = line_no
        self._scanned_through = line_no + 1


def _align_table(lines: list[str], max_width: int) -> list[str]:
    """Reformat a markdown table block with aligned, padded columns."""
    if not lines:
        return lines

    # Parse each row into cells (normalise box-drawing │ to |)
    rows: list[tuple[str, list[str], bool]] = []  # (indent, cells, is_sep)
    for line in lines:
        normalised = line.replace("\u2502", "|")
        stripped = normalised.lstrip()
        indent = normalised[: len(normalised) - len(stripped)]
        is_sep = bool(_RE_TABLE_SEP.match(normalised))
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        rows.append((indent, cells, is_sep))

    if not rows:
        return lines

    # Calculate column widths (ignore separators for width calc)
    num_cols = max(len(cells) for _, cells, _ in rows)
    widths = [0] * num_cols
    for indent, cells, is_sep in rows:
        if is_sep:
            continue
        for j, cell in enumerate(cells):
            if j < num_cols:
                widths[j] = max(widths[j], len(cell))

    # Ensure minimum width of 3 per column
    widths = [max(w, 3) for w in widths]

    # Reformat rows
    result: list[str] = []
    for indent, cells, is_sep in rows:
        padded: list[str] = []
        for j in range(num_cols):
            cell = cells[j] if j < len(cells) else ""
            if is_sep:
                padded.append("-" * widths[j])
            else:
                padded.append(cell.ljust(widths[j]))
        result.append(f"{indent}| {' | '.join(padded)} |")

    return result


# ---------------------------------------------------------------------------
# ANSI stripper for slash command output
# ---------------------------------------------------------------------------

_ANSI_RE = re.compile(r"\x1b\[[^m]*m|\x1b\]8;;[^\x07]*\x07")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


# ---------------------------------------------------------------------------
# Mermaid diagram rendering — background SVG generation via mmdc
# ---------------------------------------------------------------------------

_MERMAID_BLOCK_RE = re.compile(
    r"```mermaid\s*\n(.*?)```",
    re.DOTALL,
)

_MMDC_PATH: str | None = shutil.which("mmdc")


def _render_mermaid_svg(code: str, diagram_dir: Path) -> str | None:
    """Render mermaid code to SVG via mmdc.

    Args:
        code: Mermaid diagram source.
        diagram_dir: Writable directory for input/output files.

    Returns:
        SVG file path, or None on failure (missing mmdc, permission error,
        render failure, timeout).
    """
    if not _MMDC_PATH:
        return None

    digest = fingerprint(code, length=MEDIUM)
    input_path = diagram_dir / f"input-{digest}.mmd"
    output_path = diagram_dir / f"diagram-{digest}.svg"

    # Skip re-render if SVG already exists for this exact code
    if output_path.exists():
        return str(output_path)

    try:
        input_path.write_text(code, encoding="utf-8")
        subprocess.run(
            [
                _MMDC_PATH,
                "-i",
                str(input_path),
                "-o",
                str(output_path),
                "-t",
                "dark",
                "-b",
                "transparent",
            ],
            capture_output=True,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError, PermissionError):
        return None

    if output_path.exists():
        return str(output_path)
    return None


def _open_file(path: str) -> None:
    """Open a file with the system viewer (non-blocking)."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform == "linux":
            subprocess.Popen(
                ["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
    except OSError:
        pass


def _make_mermaid_placeholder(svg_path: str) -> str:
    """Build a single-line placeholder for a rendered mermaid diagram."""
    return f"  \u25b8 Diagram rendered \u2192 {svg_path}"


# ---------------------------------------------------------------------------
# Math block processing \u2014 mirrors Mermaid; per Sci Displays spec \u00a76.4
# ---------------------------------------------------------------------------


_RE_MATH_BLOCK = re.compile(r"```math\n(.*?)```", re.DOTALL)


def _make_math_placeholder(receipt_id: str, image_path: str | None) -> str:
    """Single-line placeholder for a rendered equation."""
    if image_path:
        return f"  \u25b8 Equation rendered \u2192 {image_path}  ({receipt_id})"
    return f"  \u25b8 Equation receipt \u2192 {receipt_id}"


def _process_math_blocks(raw: str, rendered: dict[str, str | None]) -> str:
    """Find ```math fences in ``raw``, render each, replace with placeholders.

    ``rendered`` is a content-keyed cache (mutated in place) so re-runs
    over an unchanged buffer are free. Renderer never raises \u2014 failed
    blocks fall through with the source visible (better than a silent drop).
    """
    try:
        from axiom.extensions.builtins.scidisplay.math_render import (
            MathBlock,
            render_math,
        )
    except Exception:
        return raw

    def _replace(m: re.Match) -> str:
        latex = m.group(1).strip()
        if not latex:
            return m.group(0)
        if latex in rendered:
            placeholder = rendered[latex]
            if placeholder:
                return placeholder
            return m.group(0)
        try:
            result = render_math(MathBlock(latex=latex))
        except Exception:
            rendered[latex] = None
            return m.group(0)
        image_path = (
            str(result.svg_path) if result.svg_path
            else (str(result.png_path) if result.png_path else None)
        )
        placeholder = _make_math_placeholder(result.receipt_id, image_path)
        rendered[latex] = placeholder
        return placeholder

    return _RE_MATH_BLOCK.sub(_replace, raw)


def _process_mermaid_blocks(
    raw: str,
    rendered: dict[str, str | None],
    diagram_dir: Path,
) -> str:
    """Find complete mermaid blocks in raw text, render + replace with placeholders.

    Args:
        raw: The full raw output text.
        rendered: Cache mapping mermaid code -> svg_path (mutated in place).
        diagram_dir: Writable directory for rendered files.

    Returns:
        Updated raw text with rendered blocks replaced by placeholders.
    """
    if not _MMDC_PATH:
        return raw

    def _replace(m: re.Match) -> str:
        code = m.group(1).strip()
        if not code:
            return m.group(0)

        # Check cache first
        if code in rendered:
            svg_path = rendered[code]
            if svg_path:
                return _make_mermaid_placeholder(svg_path)
            # None means render failed — keep raw
            return m.group(0)

        # Render in-line (called from background thread already)
        svg_path = _render_mermaid_svg(code, diagram_dir)
        rendered[code] = svg_path  # cache even failures (as None)
        if svg_path:
            _open_file(svg_path)
            return _make_mermaid_placeholder(svg_path)
        return m.group(0)

    return _MERMAID_BLOCK_RE.sub(_replace, raw)


# ---------------------------------------------------------------------------
# Selection overlay — applies class:selected to lexer fragments
# ---------------------------------------------------------------------------


def _apply_selection_overlay(
    styled: list[list[tuple[str, str]]],
    lines: list[str],
    sel_start: int,
    sel_end: int,
) -> None:
    """Overlay ``class:selected`` on *styled* fragments for the range
    [sel_start, sel_end) in the buffer text.

    Operates in-place on *styled* (one entry per document line).
    *lines* are the raw text lines from the document (``document.lines``).
    """
    if sel_start >= sel_end:
        return

    char_pos = 0  # running cursor through the full buffer text
    for lineno, line in enumerate(lines):
        if char_pos >= sel_end:
            break
        if lineno < len(styled):
            styled[lineno] = _overlay_selection_on_line(
                styled[lineno], char_pos, len(line), sel_start, sel_end
            )
        char_pos += len(line) + 1  # +1 for the \n


def _overlay_selection_on_line(
    fragments: list[tuple[str, str]],
    line_start: int,
    line_len: int,
    sel_start: int,
    sel_end: int,
) -> list[tuple[str, str]]:
    """Return *fragments* with ``class:selected`` over the part of the line
    occupying buffer offsets [line_start, line_start + line_len) that falls
    inside [sel_start, sel_end); the same list back when nothing overlaps."""
    line_end = line_start + line_len  # exclusive (does not include the \n)
    if sel_start >= sel_end or line_start >= sel_end or line_end <= sel_start:
        return fragments
    from_col = max(0, sel_start - line_start)
    to_col = min(line_len, sel_end - line_start)
    if from_col >= to_col:
        return fragments
    return _highlight_fragments(fragments, from_col, to_col)


def _highlight_fragments(
    fragments: list[tuple[str, str]],
    from_col: int,
    to_col: int,
) -> list[tuple[str, str]]:
    """Return a new fragment list with ``class:selected`` applied from
    *from_col* to *to_col* (character offsets within the line)."""
    result: list[tuple[str, str]] = []
    col = 0
    for style, text in fragments:
        frag_end = col + len(text)
        if frag_end <= from_col or col >= to_col:
            # Entirely outside selection
            result.append((style, text))
        elif col >= from_col and frag_end <= to_col:
            # Entirely inside selection
            result.append((style + " class:selected", text))
        else:
            # Partial overlap — split the fragment
            before = text[: max(0, from_col - col)]
            middle = text[max(0, from_col - col) : min(len(text), to_col - col)]
            after = text[min(len(text), to_col - col) :]
            if before:
                result.append((style, before))
            if middle:
                result.append((style + " class:selected", middle))
            if after:
                result.append((style, after))
        col = frag_end
    return result


# ---------------------------------------------------------------------------
# Fast-scroll BufferControl — higher mouse wheel sensitivity
# ---------------------------------------------------------------------------


class _ScrollMetricsCapture(Margin):
    """Zero-width invisible margin that captures scroll metrics from window_render_info.

    The captured metrics (content_height, window_height, vertical_scroll) are
    stored on the TUI instance and read by the full-height scrollbar column.
    """

    def __init__(self, tui):
        self._tui = tui

    def get_width(self, get_ui_content):  # noqa: ARG002
        return 0

    def create_margin(self, window_render_info, width, height):  # noqa: ARG002
        if window_render_info is not None:
            self._tui._scroll_content_height = window_render_info.content_height
            self._tui._scroll_window_height = window_render_info.window_height
            self._tui._scroll_vertical_scroll = window_render_info.vertical_scroll
            self._tui._scroll_window_width = window_render_info.window_width
        return []


class _ScrollableBufferControl(BufferControl):
    """BufferControl with fast mouse scroll and click-drag text selection.

    Focus never leaves the input buffer — the cursor stays blinking in the
    input area at all times.  Selection is tracked internally via
    ``_sel_start`` / ``_sel_end`` (buffer cursor positions) and rendered by
    the ``_OutputLexer`` which reads these values.  On mouse-up, selected
    text is auto-copied to the system clipboard (terminal-style behaviour).
    """

    def __init__(self, tui: FullScreenChat, **kwargs):
        super().__init__(**kwargs)
        self._tui = tui
        self._drag_start: int | None = None  # selection anchor (persists for shift ops)
        self._dragging: bool = False  # True only while mouse button is held
        # Selection range (inclusive start, exclusive end) — read by _OutputLexer
        self.sel_start: int | None = None
        self.sel_end: int | None = None
        # Scroll velocity tracking
        self._last_scroll_time: float = 0.0

    # -- Position translation ------------------------------------------------

    def _mouse_pos_to_cursor(self, row: int, col: int) -> int:
        """Translate mouse (line_number, column) to a buffer cursor position.

        prompt_toolkit's ``Window`` mouse handler already translates screen
        coordinates into content coordinates — ``row`` is the **buffer line
        number** and ``col`` is the **character column** within that line.
        No scroll offset or wrapping math is needed here.
        """
        return self.buffer.document.translate_row_col_to_index(row, col)

    # -- Mouse handler -------------------------------------------------------

    def mouse_handler(self, mouse_event):
        from prompt_toolkit.mouse_events import MouseEventType

        try:
            from prompt_toolkit.mouse_events import MouseModifier
        except ImportError:
            MouseModifier = None

        def _has_shift() -> bool:
            if MouseModifier is None:
                return False
            mods = getattr(mouse_event, "modifiers", None)
            if mods is None:
                return False
            return MouseModifier.SHIFT in mods

        # --- Scroll ---
        if mouse_event.event_type in (
            MouseEventType.SCROLL_UP,
            MouseEventType.SCROLL_DOWN,
        ):
            window = self._tui._output_window

            # Velocity-based step: faster scrolling → bigger jumps
            now = time.monotonic()
            dt = now - self._last_scroll_time
            self._last_scroll_time = now
            if dt < 0.03:  # very fast flicking
                step = 12
            elif dt < 0.06:  # fast
                step = 7
            elif dt < 0.12:  # moderate
                step = 4
            else:  # slow / single tick
                step = 3

            # Capture cursor before moving — used as anchor for shift+scroll
            old_pos = self.buffer.cursor_position

            if mouse_event.event_type == MouseEventType.SCROLL_UP:
                new_scroll = max(0, window.vertical_scroll - step)
            else:
                new_scroll = min(self._tui._max_scroll_row(), window.vertical_scroll + step)

            window.vertical_scroll = new_scroll
            # Place cursor on the scroll target line so _scroll() won't override
            new_pos = self.buffer.document.translate_row_col_to_index(new_scroll, 0)
            self.buffer.cursor_position = new_pos

            # Shift+scroll: extend selection from anchor
            if _has_shift():
                if self._drag_start is None:
                    self._drag_start = old_pos  # anchor at pre-scroll position
                a, b = sorted((self._drag_start, new_pos))
                self.sel_start = a
                self.sel_end = b

            try:
                from prompt_toolkit.application import get_app

                get_app().invalidate()
            except Exception:
                pass
            return None

        # --- MOUSE_DOWN — begin drag, do NOT steal focus from input ---
        if mouse_event.event_type == MouseEventType.MOUSE_DOWN:
            pos = self._mouse_pos_to_cursor(
                mouse_event.position.y,
                mouse_event.position.x,
            )
            self._dragging = True

            if _has_shift() and self._drag_start is not None:
                # Shift+click: extend from existing anchor to click point
                a, b = sorted((self._drag_start, pos))
                self.sel_start = a
                self.sel_end = b
            else:
                # Normal click: set new anchor, clear selection
                self._drag_start = pos
                self.sel_start = None
                self.sel_end = None

            try:
                from prompt_toolkit.application import get_app

                get_app().invalidate()
            except Exception:
                pass
            return None

        # --- MOUSE_MOVE — extend selection only while button is held ---
        if mouse_event.event_type == MouseEventType.MOUSE_MOVE:
            if self._dragging and self._drag_start is not None:
                pos = self._mouse_pos_to_cursor(
                    mouse_event.position.y,
                    mouse_event.position.x,
                )
                if pos != self._drag_start:
                    a, b = sorted((self._drag_start, pos))
                    self.sel_start = a
                    self.sel_end = b
                try:
                    from prompt_toolkit.application import get_app

                    get_app().invalidate()
                except Exception:
                    pass
            return None

        # --- MOUSE_UP — auto-copy selection to clipboard ---
        if mouse_event.event_type == MouseEventType.MOUSE_UP:
            self._dragging = False

            if self._drag_start is not None:
                pos = self._mouse_pos_to_cursor(
                    mouse_event.position.y,
                    mouse_event.position.x,
                )
                # Fallback: if MOUSE_MOVE never fired, compute range now
                if pos != self._drag_start:
                    a, b = sorted((self._drag_start, pos))
                    self.sel_start = a
                    self.sel_end = b

                # Auto-copy through the app clipboard: one call reaches the OS
                # and the in-memory fallback ctrl+V reads on tool-less hosts.
                if self.sel_start is not None and self.sel_end is not None:
                    selected = self.buffer.text[self.sel_start : self.sel_end]
                    if selected:
                        self._tui._clipboard.set_text(selected)

                # _drag_start persists as anchor for shift+click/shift+scroll.
                # Only a non-shift MOUSE_DOWN resets it.

            try:
                from prompt_toolkit.application import get_app

                get_app().invalidate()
            except Exception:
                pass
            return None

        return None


# ---------------------------------------------------------------------------
# Session picker state
# ---------------------------------------------------------------------------


def _session_chooser(items, mode, source=""):
    """Build the chooser for the session picker.

    Sessions were the reason the picker existed, and its state held session
    metadata directly — which is why adding alerts wanted a third mode inside
    it. Sessions are now just another caller.
    """
    from axiom.extensions.builtins.chat.chooser import (
        Choice,
        ChooseMode,
        ChooserState,
    )

    multi = mode is PickerMode.MULTI
    choices = []
    has_via = False
    for item in items:
        sid = item.get("id", "?")
        if sid == "__new__":
            choices.append(
                Choice(
                    cells=("New session", "", "") if multi else ("", "", "New session", "", "", ""),
                    detail="Start a fresh conversation",
                    value=sid,
                )
            )
            continue
        title = item.get("title") or "(untitled)"
        updated = time_ago(item.get("updated_at", "")) + (
            " (archived)" if item.get("archived") else ""
        )
        # The checkbox lane costs width, so the id goes: when you are ticking
        # boxes you are choosing by title, not typing an identifier.
        via = _renew().via_label(item)
        has_via = has_via or bool(via)
        cells = (
            (title, f"{item.get('message_count', 0)} msgs", updated)
            if multi
            else (
                item.get("short") or sid[:12],
                item.get("source", "chat"),
                title,
                f"{item.get('message_count', 0)} msgs",
                updated,
                via,
            )
        )
        workspace = item.get("workspace") or ""
        choices.append(
            Choice(cells=cells, detail=f"{title}  ·  {workspace}" if workspace else title, value=sid)
        )
    return ChooserState(
        choices=choices,
        mode=ChooseMode.MANY if mode is PickerMode.MULTI else ChooseMode.ONE,
        headers=(
            ("title", "messages", "updated")
            if multi
            else ("id", "source", "title", "messages", "updated", "last used on" if has_via else "")
        ),
        title="Archive sessions"
        if mode is PickerMode.MULTI
        else "Select a session (type to filter)" + (f"  source: {source}" if source else ""),
    )


def _renew():
    """The /renew module: what the picker shows and which sessions it may show."""
    from .commands_ext import renew

    return renew


def _actor_column(row) -> str:
    """Who reported it, for the grid.

    An inbox row does not carry the actor — that lives on the delivery receipt
    — so this degrades to a dash rather than an empty cell. A blank column
    reads as missing data; a dash reads as "not recorded", which is the truth.
    """
    for attribute in ("actor", "source", "sender"):
        value = getattr(row, attribute, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "—"


class PickerMode(Enum):
    SELECT = "select"  # /sessions: pick one to resume
    MULTI = "multi"  # /archive: checkboxes to archive multiple
    ALERTS = "alerts"  # /alerts: arrow to one and acknowledge it


@dataclass
class PickerState:
    mode: PickerMode
    items: list[dict[str, Any]]  # session metadata from load_meta()
    cursor: int = 0
    checked: set[int] = field(default_factory=set)
    saved_output: str = ""  # output buffer to restore on dismiss
    include_archived: bool = False
    query: str = ""  # what has been typed to narrow the session list (SELECT mode)
    source: list[dict[str, Any]] = field(default_factory=list)  # the unfiltered list behind `items`
    source_filter: str = ""  # narrowed to one harness's sessions ("" = every source, "chat" = native)


# ---------------------------------------------------------------------------
# Placeholder processor — greyed-out suggestion text in the input bar
# ---------------------------------------------------------------------------


class _PlaceholderProcessor(Processor):
    """Shows greyed-out suggestion text when the input buffer is empty."""

    def __init__(self, get_text):
        self._get_text = get_text

    def apply_transformation(self, ti):  # type: ignore[override]
        if not ti.document.text and ti.lineno == 0:
            placeholder = self._get_text()
            if placeholder:
                return Transformation(
                    fragments=ti.fragments + [("class:placeholder", placeholder)],
                )
        return Transformation(ti.fragments)


# ---------------------------------------------------------------------------
# Suggestion intelligence — context-aware input hints
# ---------------------------------------------------------------------------

# Varied phrasing for "did you mean X?" when a fuzzy match is found.
_COMMAND_SUGGESTION_PHRASES = [
    "Did you mean {cmd}?",
    "Maybe you meant {cmd}?",
    "Perhaps you were looking for {cmd}?",
    "Looks like you might mean {cmd}.",
    "Close match: {cmd} — want to run it?",
    "Not sure about that one — did you mean {cmd}?",
]

# Affirmative responses that accept a pending command suggestion.
_AFFIRMATIVES = frozenset(
    {
        "y",
        "yes",
        "yeah",
        "yep",
        "yup",
        "sure",
        "ok",
        "okay",
        "do it",
        "go",
        "run it",
        "go ahead",
    }
)

# Suggestions keyed by conversation state.
# Each entry is a list to allow rotation on repeated visits.
_SUGGESTIONS: dict[str, list[str]] = {
    "welcome": [
        "Ask me anything, or /help for commands",
    ],
    "after_turn": [
        "Ask a follow-up question...",
        "Try /status, or ask something new",
        "What else would you like to know?",
    ],
    "after_error": [
        "Try rephrasing, or /new for a fresh session",
    ],
    "after_tool": [
        "What would you like to do next?",
    ],
    "after_slash": [
        "Ask me anything, or try another /command",
    ],
    "after_approval": [
        "Continue, or /status to review",
    ],
    "context": [
        "Ask about what you just saw, or /help for commands",
        "What would you like to know more about?",
        "Dig deeper, or try /signal brief for a new briefing",
    ],
}


# ---------------------------------------------------------------------------
# Approval bridge
# ---------------------------------------------------------------------------


@dataclass
class _ApprovalRequest:
    """Bridges the agent thread (which needs a choice) to the main thread."""

    action: Action
    event: threading.Event = field(default_factory=threading.Event)
    choice: str = "r"


# ---------------------------------------------------------------------------
# Interaction modes (mirroring InputProvider._MODES)
# ---------------------------------------------------------------------------

_MODES = ("ask", "plan", "agent")


# ---------------------------------------------------------------------------
# FullScreenChat
# ---------------------------------------------------------------------------


class FullScreenChat:
    """Full-screen TUI for neut chat with fixed input at the bottom."""

    #: The alert watcher, wired in `run()` once a principal is known.
    #:
    #: Class-level, not set in `__init__`: the turn path reads it, and a test
    #: (or any construction that does not run the full initialiser) would
    #: otherwise hit an AttributeError in the middle of a turn rather than
    #: simply having no alerts.
    _alerts = None

    def __init__(
        self,
        agent: ChatAgent,
        store: SessionStore,
        stream: bool = True,
        show_banner: bool = False,
        restart_ctx: dict | None = None,
        auto_picker: bool = False,
        picker_source: str | None = None,
    ):
        self._agent = agent
        self._store = store
        self._stream = stream
        self._show_banner = show_banner
        self._restart_ctx = restart_ctx
        self._auto_picker = auto_picker
        self._picker_source = picker_source

        # Update system state
        self._update_info: VersionInfo | None = None
        self._update_dismissed = False
        self._pending_update_notification: VersionInfo | None = None
        self._update_checker: BackgroundUpdateChecker | None = None

        # State
        self._busy = False
        self._interrupted = False
        # Default to "ask" mode (read-only, safest) per
        # `prd-axi-cli.md §AXI → Interaction Modes`: AXI always
        # starts in Ask and escalates only with the user's consent.
        # 2026-05-04: previously defaulted to agent which surprised
        # first-touch users — autopilot mode shouldn't be the on-ramp.
        self._mode_idx = _MODES.index("ask")
        self._mode_changed_at: float = 0.0  # monotonic timestamp of last Shift+Tab
        self._spinner_visible = False
        self._spinner_text: FormattedText = FormattedText([])
        self._approval_pending: _ApprovalRequest | None = None
        self._output_lock = threading.Lock()
        self._raw_output = ""  # Raw text without word-wrap breaks
        # Two-buffer tail-only rewrap (T2.2): committed lines never re-wrap.
        self._wrapped_committed = ""       # already-wrapped complete lines
        self._partial_tail = ""            # in-progress line (no trailing \n yet)
        self._table_pending: list[str] = []  # buffered table rows (flush as block)
        # Table-align cache: (content_hash, width) -> aligned lines
        self._align_table_cache: dict[tuple[str, int], list[str]] = {}
        # Width the output buffer is currently wrapped at; None until first wrap.
        # _rewrap_if_resized compares it with the live width on every render.
        self._wrapped_width: int | None = None
        # Invalidate throttle: at most one app.invalidate() per 50ms, with a
        # trailing-edge repaint so the last chunk of a burst is never left
        # unpainted (see _append_output / _schedule_trailing_invalidate).
        self._last_invalidate: float = 0.0
        self._pending_invalidate: bool = False
        self._last_model = ""
        self._last_tokens = ""
        self._last_cost = ""
        # T2.5 — inflight streaming token counters (live status line)
        self._inflight_tokens_in: int = 0
        self._inflight_tokens_out: int = 0
        self._inflight_started_at: float | None = None
        # T2.6 — separate thinking buffer + open/closed toggle
        self._thinking_buffer: str = ""
        self._thinking_open: bool = False
        self._picker: PickerState | None = None

        # Suggestion state — drives placeholder text in input bar
        self._suggestion_key = "welcome"
        self._suggestion_idx = 0

        # Pending command suggestion — set when a fuzzy match is offered
        self._pending_command: str | None = None

        # Input history (shell-style up/down cycling)
        self._input_history: list[str] = []
        self._history_idx: int = 0  # points past end when not browsing
        self._history_stash: str = ""  # saves in-progress text when browsing

        # Mermaid rendering — managed by KEEL, auto-cleaned on process exit
        self._mermaid_cache: dict[str, str | None] = {}
        self._mermaid_dir: Path | None = None
        if _MMDC_PATH:
            self._mermaid_dir = acquire_dir("chat.mermaid", purpose="diagram SVG renders")

        # Sci Displays math rendering — content-addressed cache per spec §6.4.
        # Cache key = original LaTeX source (the underlying math_render module
        # writes to a content-hashed file path under $AXI_STATE_DIR).
        self._math_cache: dict[str, str | None] = {}

        # Scroll metrics (captured by _ScrollMetricsCapture margin on output window)
        self._scroll_content_height = 0
        self._scroll_window_height = 0
        self._scroll_vertical_scroll = 0
        self._scroll_window_width = 0

        # T3.12B — new-content-below indicator
        self._user_scrolled_up: bool = False
        self._new_lines_below: int = 0

        # Spinner state (updated from spinner thread)
        self._spinner_label = "Thinking"
        self._spinner_sub_state = ""
        self._spinner_input_tokens = 0
        self._spinner_output_tokens = 0
        self._spinner_start: float = 0.0
        self._spinner_stop_event = threading.Event()
        self._spinner_thread: threading.Thread | None = None

        # Build UI
        self._output_buffer = Buffer(read_only=True, name="output")
        # One clipboard for ctrl+C/V/X and the mouse auto-copy: OS-backed with
        # an in-memory fallback, so paste sees text copied outside the TUI (D10).
        self._clipboard = SystemClipboard()

        # One engine for the dropdown and the gray ghost text (chat/completion.py), shared with the REPL.
        from .completion import make_autosuggest, make_completer

        self._input_buffer = Buffer(
            name="input",
            accept_handler=self._on_accept,
            multiline=True,
            completer=make_completer(lambda: getattr(self, "_agent", None), "tui"),
            auto_suggest=make_autosuggest(lambda: getattr(self, "_agent", None), "tui"),
            complete_while_typing=True,
        )
        self._app = self._build_app()

    # -- Layout & keybindings ------------------------------------------------

    def _build_app(self) -> Application:
        kb = KeyBindings()
        no_picker = Condition(lambda: self._picker is None)

        @kb.add("c-d")
        def _exit(event):
            event.app.exit()

        @kb.add("escape", "escape")
        def _double_escape(event):
            """Double-Esc: dismiss picker, interrupt, clear input, or exit."""
            if self._picker is not None:
                self._dismiss_picker()
                return
            if self._busy:
                self._interrupted = True
                self._agent.cancel()
            elif self._input_buffer.text:
                self._input_buffer.reset()
            else:
                event.app.exit()

        @kb.add("s-tab")
        def _cycle_mode(event):
            if self._picker is not None:
                # The picker owns the key while it is open: Shift-Tab cycles which source it lists.
                self._cycle_picker_source()
                return
            self._mode_idx = (self._mode_idx + 1) % len(_MODES)
            self._mode_changed_at = time.monotonic()
            # Propagate to the agent so the next turn actually behaves
            # differently — not just a relabeled toolbar.
            try:
                self._agent.set_interaction_mode(_MODES[self._mode_idx])
            except Exception:
                pass
            event.app.invalidate()
            # Schedule revert paint after 250ms flash window
            def _revert_flash():
                time.sleep(0.25)
                event.app.invalidate()
            threading.Thread(target=_revert_flash, daemon=True).start()

        # Multiline: Enter submits, Alt+Enter inserts newline
        @kb.add("enter", filter=no_picker)
        def _submit_input(event):
            event.current_buffer.validate_and_handle()

        @kb.add("escape", "enter", filter=no_picker)
        def _newline_input(event):
            event.current_buffer.insert_text("\n")

        # -- macOS text navigation --
        # Cmd+Left / Cmd+Right — line start/end
        # (Terminal sends escape sequences for Cmd+arrows)
        @kb.add("home")
        @kb.add("c-a")
        def _line_start(event):
            buf = event.current_buffer
            buf.selection_state = None
            doc = buf.document
            buf.cursor_position = doc.cursor_position - len(doc.current_line_before_cursor)

        @kb.add("end")
        @kb.add("c-e")
        def _line_end(event):
            buf = event.current_buffer
            buf.selection_state = None
            if accept_suggestion(buf):
                return
            doc = buf.document
            buf.cursor_position = doc.cursor_position + len(doc.current_line_after_cursor)

        # Option+Left / Option+Right — word jump
        # (Terminal sends escape+b / escape+f for Option+arrows)
        @kb.add("escape", "b")
        def _word_left(event):
            buf = event.current_buffer
            buf.selection_state = None
            pos = buf.document.find_previous_word_beginning() or 0
            buf.cursor_position += pos

        @kb.add("escape", "f")
        def _word_right(event):
            buf = event.current_buffer
            buf.selection_state = None
            pos = buf.document.find_next_word_ending() or 0
            buf.cursor_position += pos

        # Alt+T (escape, t) / Ctrl+T — toggle thinking-block expand (T2.6)
        @kb.add("escape", "t")
        @kb.add("c-t")
        def _toggle_thinking(event):
            self._thinking_open = not self._thinking_open
            event.app.invalidate()

        # Option+Backspace — delete word backward
        @kb.add("escape", "c-h")
        def _delete_word_back(event):
            buf = event.current_buffer
            pos = buf.document.find_previous_word_beginning() or 0
            if pos:
                buf.delete_before_cursor(count=-pos)

        # Cmd+Backspace — delete to line start
        @kb.add("c-u")
        def _delete_to_start(event):
            buf = event.current_buffer
            before = len(buf.document.current_line_before_cursor)
            if before:
                buf.delete_before_cursor(count=before)

        # Ctrl+K — delete to line end
        @kb.add("c-k")
        def _delete_to_end(event):
            buf = event.current_buffer
            after = len(buf.document.current_line_after_cursor)
            if after:
                buf.delete(count=after)

        # Option+D — delete word forward
        @kb.add("escape", "d")
        def _delete_word_forward(event):
            buf = event.current_buffer
            pos = buf.document.find_next_word_ending() or 0
            if pos:
                buf.delete(count=pos)

        # -- Selection (Shift+arrow, Shift+Option+arrow, Shift+Cmd) --

        def _start_or_extend_selection(buf, selection_type=SelectionType.CHARACTERS):
            if buf.selection_state is None:
                buf.selection_state = SelectionState(
                    original_cursor_position=buf.cursor_position,
                    type=selection_type,
                )

        # Shift+Left / Shift+Right — character selection
        @kb.add("s-left")
        def _sel_left(event):
            buf = event.current_buffer
            _start_or_extend_selection(buf)
            buf.cursor_position -= 1

        @kb.add("s-right")
        def _sel_right(event):
            buf = event.current_buffer
            _start_or_extend_selection(buf)
            buf.cursor_position += 1

        # Shift+Up / Shift+Down — extend selection one line at a time
        # On first line: select to start. On last line: select to end.
        @kb.add("s-up")
        def _sel_up(event):
            buf = event.current_buffer
            _start_or_extend_selection(buf)
            if buf.document.cursor_position_row == 0:
                buf.cursor_position = 0
            else:
                buf.cursor_up()

        @kb.add("s-down")
        def _sel_down(event):
            buf = event.current_buffer
            _start_or_extend_selection(buf)
            if buf.document.cursor_position_row >= buf.document.line_count - 1:
                buf.cursor_position = len(buf.text)
            else:
                buf.cursor_down()

        # Shift+Option+Left/Right — word selection
        # macOS Terminal sends \x1b[1;4D / \x1b[1;4C (Alt+Shift+arrow)
        # which prompt_toolkit parses as escape + s-left / s-right.
        # Also bind Esc+B/F for terminals that send those instead.
        @kb.add("escape", "s-left")
        @kb.add("escape", "B")
        def _sel_word_left(event):
            buf = event.current_buffer
            _start_or_extend_selection(buf)
            pos = buf.document.find_previous_word_beginning() or 0
            buf.cursor_position += pos

        @kb.add("escape", "s-right")
        @kb.add("escape", "F")
        def _sel_word_right(event):
            buf = event.current_buffer
            _start_or_extend_selection(buf)
            pos = buf.document.find_next_word_ending() or 0
            buf.cursor_position += pos

        # Shift+Home — select to line start
        @kb.add("s-home")
        def _sel_line_start(event):
            buf = event.current_buffer
            _start_or_extend_selection(buf)
            before = len(buf.document.current_line_before_cursor)
            buf.cursor_position -= before

        # Shift+End — select to line end
        @kb.add("s-end")
        def _sel_line_end(event):
            buf = event.current_buffer
            _start_or_extend_selection(buf)
            after = len(buf.document.current_line_after_cursor)
            buf.cursor_position += after

        # No select-all key: Cmd+A / Ctrl+Shift+A are consumed by the terminal
        # emulator and never reach the app, and a "c-a c-a" double tap would
        # make every single Ctrl+A wait timeoutlen before moving to line start
        # (D8). Shift+Up on the first line / Shift+Down on the last line reach
        # the start and end of the buffer, so the whole text is still selectable.

        # Plain movement clears selection (filtered out when picker is active)
        @kb.add("left", filter=no_picker)
        def _left(event):
            buf = event.current_buffer
            buf.selection_state = None
            buf.cursor_position -= 1

        @kb.add("right", filter=no_picker)
        def _right(event):
            buf = event.current_buffer
            buf.selection_state = None
            if accept_suggestion(buf):
                return
            buf.cursor_position += 1

        # Tab takes the gray completion; with none showing it opens / walks the dropdown. Only on a slash
        # line, so Tab in prose keeps whatever it did before.
        _slash_line = Condition(
            lambda: self._picker is None and self._input_buffer.text.startswith("/")
        )

        @kb.add("tab", filter=_slash_line)
        def _tab_complete(event):
            buf = event.current_buffer
            if buf.complete_state:
                buf.complete_next()
            elif not accept_suggestion(buf):
                buf.start_completion(select_first=False)

        @kb.add("up", filter=no_picker)
        def _up(event):
            buf = event.current_buffer
            buf.selection_state = None
            # History cycling: if on first line, go to previous history entry
            if buf.document.cursor_position_row == 0:
                if self._input_history and self._history_idx > 0:
                    # Stash current text on first browse
                    if self._history_idx == len(self._input_history):
                        self._history_stash = buf.text
                    self._history_idx -= 1
                    entry = self._input_history[self._history_idx]
                    buf.set_document(Document(entry, len(entry)), bypass_readonly=False)
                return
            buf.cursor_up()

        @kb.add("down", filter=no_picker)
        def _down(event):
            buf = event.current_buffer
            buf.selection_state = None
            # History cycling: if on last line, go to next history entry
            if buf.document.cursor_position_row >= buf.document.line_count - 1:
                if self._history_idx < len(self._input_history):
                    self._history_idx += 1
                    if self._history_idx == len(self._input_history):
                        # Restore stashed in-progress text
                        entry = self._history_stash
                    else:
                        entry = self._input_history[self._history_idx]
                    buf.set_document(Document(entry, len(entry)), bypass_readonly=False)
                return
            buf.cursor_down()

        # -- Clipboard (Ctrl+C/V/X map to system clipboard) --
        # event.app.clipboard is the SystemClipboard built in __init__: one
        # set_data reaches the OS and the in-memory fallback, and get_data
        # reads the OS first so ctrl+V sees text copied outside the TUI.
        # Ctrl+C precedence, top-most concern first:
        #   1. an open picker is dismissed;
        #   2. a running turn is interrupted, whatever is selected on screen
        #      (universal cancel: an output selection is already on the system
        #      clipboard from MOUSE_UP, so cancelling loses nothing);
        #   3. an idle TUI copies the output selection (mouse drag) or the
        #      input selection (shift+arrow);
        #   4. otherwise the input line is cleared.
        @kb.add("c-c", eager=True)
        def _copy_or_cancel(event):
            if self._picker is not None:
                self._dismiss_picker()
                return
            if self._busy:
                self._interrupted = True
                self._agent.cancel()
                return
            # Output area mouse selection
            ctrl = self._output_window.content
            if (
                hasattr(ctrl, "sel_start")
                and ctrl.sel_start is not None  # type: ignore[union-attr]
                and ctrl.sel_end is not None
            ):  # type: ignore[union-attr]
                selected_text = self._output_buffer.text[ctrl.sel_start : ctrl.sel_end]  # type: ignore[union-attr]
                if selected_text:
                    event.app.clipboard.set_data(ClipboardData(selected_text))
                ctrl.sel_start = None  # type: ignore[union-attr]
                ctrl.sel_end = None  # type: ignore[union-attr]
                event.app.invalidate()
                return
            # Input buffer selection (shift+arrow)
            buf = event.current_buffer
            if buf.selection_state is not None:
                start = buf.selection_state.original_cursor_position
                end = buf.cursor_position
                if start > end:
                    start, end = end, start
                if start != end:
                    selected_text = buf.text[start:end]
                    event.app.clipboard.set_data(ClipboardData(selected_text))
                buf.selection_state = None
                return
            self._input_buffer.reset()

        # Ctrl+V — paste
        @kb.add("c-v", eager=True)
        def _paste(event):
            data = event.app.clipboard.get_data()
            if data.text:
                event.current_buffer.insert_text(data.text)

        # Ctrl+X — cut
        @kb.add("c-x", eager=True)
        def _cut(event):
            buf = event.current_buffer
            if buf.selection_state is not None:
                start = buf.selection_state.original_cursor_position
                end = buf.cursor_position
                if start > end:
                    start, end = end, start
                if start != end:
                    selected_text = buf.text[start:end]
                    event.app.clipboard.set_data(ClipboardData(selected_text))
                    _delete_selection(buf)
                else:
                    buf.selection_state = None
            # No selection → no-op (don't exit or anything drastic)

        # Backspace/Delete with selection — delete selected text
        def _delete_selection(buf):
            """Remove selected text manually (more reliable than cut_selection)."""
            if buf.selection_state is None:
                return False
            start = buf.selection_state.original_cursor_position
            end = buf.cursor_position
            if start > end:
                start, end = end, start
            if start == end:
                buf.selection_state = None
                return False
            new_text = buf.text[:start] + buf.text[end:]
            buf.selection_state = None
            buf.set_document(Document(new_text, start), bypass_readonly=False)
            return True

        @kb.add("backspace", eager=True)
        def _backspace(event):
            if self._picker is not None:
                # With a session picker open, Backspace edits what was typed to filter it.
                if self._picker.mode is PickerMode.SELECT and self._picker.query:
                    self._picker_set_query(self._picker.query[:-1])
                return
            buf = event.current_buffer
            if not _delete_selection(buf):
                buf.delete_before_cursor(count=1)

        @kb.add("delete", eager=True)
        def _delete(event):
            buf = event.current_buffer
            if not _delete_selection(buf):
                buf.delete(count=1)

        # -- Output scrolling (focus stays on input) --
        # Page Up/Down: 20 lines. Ctrl+Up/Down and Option/Alt+Up/Down: 3 lines.
        # Shift+Up/Down stay reserved for input selection (D7). Both spellings
        # are bound because Ctrl+arrows are Mission Control on a stock macOS,
        # while Option+arrows arrive as escape+arrow from Terminal.app/iTerm2
        # (\x1b[1;3A, \x1b[1;9A, or ESC then \x1b[A with Option-as-Meta).

        def _scroll_output(lines: int) -> None:
            """Scroll the output pane by `lines` rows (negative=up).

            The cursor row is the scroll position. It is moved to the target
            row and the window's ``vertical_scroll`` is set to the same row,
            as the mouse-wheel path does, so the target row lands at the top
            of the pane instead of wherever prompt_toolkit's minimal
            cursor-follow would leave it. Both paths stop at
            :meth:`_max_scroll_row`, the last row that still fills the pane
            (D6). While following, the cursor sits past that row at the end
            of the text; the scroll position is then the bottom, so a Page
            Up from there moves a full page.
            """
            buf = self._output_buffer
            doc = buf.document
            max_row = self._max_scroll_row()
            current_row = min(doc.cursor_position_row, max_row)
            target_row = max(0, min(current_row + lines, max_row))
            new_pos = doc.translate_row_col_to_index(target_row, 0)
            buf.set_document(
                Document(doc.text, new_pos),
                bypass_readonly=True,
            )
            self._output_window.vertical_scroll = target_row

        @kb.add("pageup", filter=no_picker)
        def _page_up(event):
            _scroll_output(-20)

        @kb.add("pagedown", filter=no_picker)
        def _page_down(event):
            _scroll_output(20)

        @kb.add("c-up", filter=no_picker)
        @kb.add("escape", "up", filter=no_picker)
        def _scroll_up_line(event):
            _scroll_output(-3)

        @kb.add("c-down", filter=no_picker)
        @kb.add("escape", "down", filter=no_picker)
        def _scroll_down_line(event):
            _scroll_output(3)

        # -- Picker keybindings (active only when picker is open) --
        picker_kb = KeyBindings()

        @picker_kb.add("up")
        def _picker_up(event):
            p = self._picker
            if p and self._chooser is not None:
                from axiom.extensions.builtins.chat.chooser import move

                move(self._chooser, -1)
                p.cursor = self._chooser.cursor
                self._render_picker()

        @picker_kb.add("down")
        def _picker_down(event):
            p = self._picker
            if p and self._chooser is not None:
                from axiom.extensions.builtins.chat.chooser import move

                move(self._chooser, 1)
                p.cursor = self._chooser.cursor
                self._render_picker()

        @picker_kb.add("<any>")
        def _picker_type(event):
            p = self._picker
            data = event.data
            if p is not None and p.mode is PickerMode.SELECT and len(data) == 1 and data.isprintable():
                self._picker_set_query(p.query + data)

        @picker_kb.add(" ")
        def _picker_toggle(event):
            p = self._picker
            if p is not None and p.mode is PickerMode.SELECT:
                if p.query:
                    self._picker_set_query(p.query + " ")
                return
            if p and self._chooser is not None:
                from axiom.extensions.builtins.chat.chooser import toggle

                toggle(self._chooser)
                p.checked = set(self._chooser.checked)
                self._render_picker()

        @picker_kb.add("enter")
        def _picker_confirm(event):
            if self._picker is not None:
                self._confirm_picker()

        @picker_kb.add("tab")
        def _picker_toggle_archived(event):
            p = self._picker
            if p is not None and p.mode == PickerMode.ALERTS:
                # Same key as the session picker's include-archived, on
                # purpose: one gesture for "show me the rest of it".
                self._toggle_alert_history()
                return
            if p is not None:
                self._toggle_picker_archived()

        conditional_picker = ConditionalKeyBindings(
            picker_kb,
            filter=Condition(lambda: self._picker is not None),
        )
        # Picker bindings first so they take priority over main up/down/enter
        combined_kb = merge_key_bindings([conditional_picker, kb])

        # Output area — fills ALL remaining vertical space, pushing
        # the fixed-height bottom elements to the terminal floor.
        output_control = _ScrollableBufferControl(
            tui=self,
            buffer=self._output_buffer,
            focusable=True,
            lexer=_OutputLexer(),  # lexer wired to control below
        )
        # Wire lexer → control so it can read sel_start/sel_end
        output_control.lexer = _OutputLexer(control=output_control)
        output_window = Window(
            content=output_control,
            wrap_lines=True,
            height=D(min=1, weight=1),
            right_margins=[_ScrollMetricsCapture(self)],
        )
        self._output_window = output_window

        # Spinner bar — visible only when busy
        spinner_bar = ConditionalContainer(
            content=Window(
                content=FormattedTextControl(lambda: self._spinner_text),
                height=1,
            ),
            filter=Condition(lambda: self._spinner_visible),
        )

        # T2.6 — thinking placeholder (collapsed) shown when thinking content arrived
        thinking_placeholder = ConditionalContainer(
            content=Window(
                content=FormattedTextControl(self._get_thinking_placeholder_text),
                height=1,
            ),
            filter=Condition(
                lambda: bool(self._thinking_buffer) and not self._thinking_open
            ),
        )

        # T2.6 — thinking expanded view
        thinking_expanded = ConditionalContainer(
            content=Window(
                content=FormattedTextControl(self._get_thinking_expanded_text),
                height=D(min=1, max=10),
                wrap_lines=True,
            ),
            filter=Condition(
                lambda: bool(self._thinking_buffer) and self._thinking_open
            ),
        )

        # Horizontal border
        border = Window(
            content=FormattedTextControl(self._get_border_text),
            height=1,
        )

        # Input area with "you>" prompt and contextual placeholder
        input_window = Window(
            content=BufferControl(
                buffer=self._input_buffer,
                input_processors=[
                    BeforeInput(self._get_input_prefix),
                    AppendAutoSuggestion(),
                    _PlaceholderProcessor(self._get_suggestion),
                ],
            ),
            height=D(min=1, max=20),
            wrap_lines=True,
            dont_extend_height=True,
            get_line_prefix=self._get_input_line_prefix,
        )

        # Toolbar — mode switcher
        toolbar = Window(
            content=FormattedTextControl(self._get_toolbar_text),
            height=1,
        )

        # Persistent status line — model, tokens, cost
        status_line = Window(
            content=FormattedTextControl(self._get_status_text),
            height=1,
        )

        # Bottom border — closes the input frame
        bottom_border = Window(
            content=FormattedTextControl(self._get_border_text),
            height=1,
        )

        main_column = HSplit(
            [
                output_window,
                spinner_bar,
                thinking_placeholder,   # T2.6 — collapsed
                thinking_expanded,      # T2.6 — expanded
                status_line,
                border,
                input_window,
                bottom_border,
                toolbar,
                Window(height=1),  # padding below toolbar
            ]
        )

        # Full-height scrollbar column at the rightmost edge of the terminal.
        # Uses scroll metrics captured by _ScrollMetricsCapture on the output window.
        scrollbar_column = Window(
            content=FormattedTextControl(self._get_scrollbar_fragments),
            width=2,
        )

        scrollbar_gutter = Window(width=1)  # padding between content and scrollbar
        # Mirrors the right-hand chrome so the text is not flush against the
        # terminal edge. Counted in _CHROME_WIDTH, so the rules and the status
        # line stay exactly as wide as the text they frame (D9).
        left_gutter = Window(width=_LEFT_PAD)
        root_split = VSplit([left_gutter, main_column, scrollbar_gutter, scrollbar_column])

        self._picker_float = Float(
            content=ConditionalContainer(
                content=Window(
                    content=FormattedTextControl(self._picker_float_content),
                    dont_extend_height=False,
                ),
                filter=Condition(lambda: self._picker is not None),
            ),
            left=_LEFT_PAD,
            top=0,
            right=0,
            bottom=4,
        )
        root = FloatContainer(
            content=root_split,
            floats=[
                Float(
                    xcursor=True,
                    ycursor=True,
                    content=CompletionsMenu(max_height=8),
                ),
                self._picker_float,
            ],
        )

        layout = Layout(root, focused_element=input_window)

        app = Application(
            layout=layout,
            key_bindings=combined_kb,
            full_screen=True,
            mouse_support=True,
            clipboard=self._clipboard,
            style=_STYLE,
        )
        # Terminal resize: reflow before the first frame at the new width.
        app.before_render += self._rewrap_if_resized
        return app

    def _get_input_prefix(self) -> list[tuple[str, str]]:
        """Dynamic input prompt: changes during approval/picker mode."""
        if self._picker is not None:
            return [("", "")]
        if self._approval_pending:
            return [("class:warning", "  > ")]
        return [("class:prompt", "you> ")]

    def _get_input_line_prefix(self, lineno: int, wrap_count: int) -> list[tuple[str, str]]:
        """Continuation-line prefix for multi-line input (line 1+)."""
        if lineno == 0 or self._picker is not None or self._approval_pending:
            return [("", "")]
        return [("class:dim", "··· ")]

    def _get_border_text(self) -> FormattedText:
        return FormattedText([("class:border", "\u2500" * self._content_width())])

    def _get_toolbar_text(self) -> FormattedText:
        if self._picker is not None:
            if self._picker.mode == PickerMode.MULTI:
                return FormattedText(
                    [
                        (
                            "class:toolbar.dim",
                            " \u2191\u2193 navigate  \u00b7  Space toggle"
                            "  \u00b7  Tab archives"
                            "  \u00b7  Enter confirm  \u00b7  Esc\u00b7Esc back",
                        ),
                    ]
                )
            return FormattedText(
                [
                    (
                        "class:toolbar.dim",
                        " \u2191\u2193 navigate  \u00b7  Tab archives"
                        "  \u00b7  Shift-Tab source"
                        "  \u00b7  Enter to load"
                        "  \u00b7  Esc\u00b7Esc back",
                    ),
                ]
            )
        mode = _MODES[self._mode_idx]
        flash_active = time.monotonic() - self._mode_changed_at < 0.25
        mode_class = "class:warning" if flash_active else "class:toolbar.mode"
        parts: list[tuple[str, str]] = [
            ("class:toolbar.arrow", " \u23f5\u23f5 "),
            (mode_class, f"{mode} mode"),
            ("class:toolbar.dim", "  (shift+tab to switch)"),
            (
                "class:toolbar.dim",
                "  \u00b7  option+return for newline"
                if sys.platform == "darwin"
                else "  \u00b7  alt+enter for newline",
            ),
        ]
        if self._busy:
            parts.append(("class:toolbar.dim", "  \u00b7  esc to interrupt"))
        if self._approval_pending:
            parts.append(
                ("class:toolbar.approval", "  \u00b7  [a]pprove [A]lways [r]eject [s]kip"),
            )
        return FormattedText(parts)

    def _get_status_text(self) -> FormattedText:
        """Persistent status bar: scroll pos (left) · model · tokens · ctx% (right)."""
        from axiom.infra.text_utils import pluralize

        # Scroll position indicator (left side)
        buf = self._output_buffer
        total = buf.document.line_count
        at_end = self._output_at_bottom(buf.text, buf.cursor_position)

        # Track scrolled-up state
        self._user_scrolled_up = total > 1 and not at_end

        if total > 1 and not at_end:
            row = buf.document.cursor_position_row
            pct = int(row * 100 / max(total - 1, 1))
            new_below = getattr(self, "_new_lines_below", 0)
            if new_below > 0:
                scroll_hint = (
                    f" \u2193 {pluralize(new_below, 'new line')} below \u00b7 End to jump"
                )
            else:
                scroll_hint = f" \u2191 {pct}%"
        else:
            self._new_lines_below = 0
            scroll_hint = ""

        # Right-side pieces: update · model · tokens · cost · ctx%
        pieces: list[str] = []
        if self._update_info and self._update_info.is_newer and not self._update_dismissed:
            pieces.append("\u2191 update")
        if self._last_model:
            pieces.append(self._last_model)

        # T2.5 — show inflight counters while streaming, last-turn otherwise
        if self._busy and (self._inflight_tokens_in or self._inflight_tokens_out):
            pieces.append(
                f"{self._inflight_tokens_in}in/{self._inflight_tokens_out}out • streaming…"
            )
        elif self._last_tokens:
            pieces.append(self._last_tokens)
            if self._last_cost:
                pieces.append(self._last_cost)

        # T2.5 — context-window % always visible
        try:
            msgs = getattr(self._agent, "session", None)
            msgs = getattr(msgs, "messages", []) if msgs else []
            total_chars = sum(len(m.content or "") for m in msgs)
            ctx_pct = min(99, int(total_chars * 100 // (128_000 * 4)))
            pieces.append(f"{ctx_pct}% ctx")
        except Exception:
            pass

        right = " \u00b7 ".join(pieces) if pieces else ""
        width = self._content_width()

        gap = max(width - len(scroll_hint) - len(right), 1)
        return FormattedText(
            [
                ("class:toolbar.dim", scroll_hint),
                ("class:status", " " * gap + right),
            ]
        )

    # -- T2.6 Thinking-block helpers -------------------------------------------

    def _get_thinking_placeholder_text(self) -> FormattedText:
        """One-line placeholder shown when thinking content is collapsed."""
        n_chars = len(self._thinking_buffer)
        est_tokens = max(1, n_chars // 4)
        return FormattedText(
            [
                ("class:dim", f"  ▶ [thinking] {est_tokens} tokens · Alt+T to expand"),
            ]
        )

    def _get_thinking_expanded_text(self) -> FormattedText:
        """Expanded thinking content (max 10 lines, styled dim)."""
        lines = self._thinking_buffer.splitlines()
        parts: list[tuple[str, str]] = []
        for line in lines[:40]:
            parts.append(("class:dim", f"  {line}\n"))
        if len(lines) > 40:
            parts.append(("class:dim", f"  … ({len(lines) - 40} more lines) · Alt+T to collapse\n"))
        else:
            parts.append(("class:dim", "  Alt+T to collapse\n"))
        return FormattedText(parts)

    # -- Scrollbar column content -----------------------------------------------

    def _get_scrollbar_fragments(self) -> FormattedText:
        """Generate the full-height scrollbar column content.

        Reads scroll metrics captured by _ScrollMetricsCapture on the output
        window. Returns a 2-char-wide column: mostly empty (transparent) with
        a small solid thumb block when the output content overflows.
        """
        ch = self._scroll_content_height
        wh = self._scroll_window_height
        vs = self._scroll_vertical_scroll

        try:
            rows = self._app.output.get_size().rows
        except Exception:
            rows = 24

        # No scrollbar needed if content fits in the output window
        if ch <= wh or wh <= 0:
            parts: list[tuple[str, str]] = []
            for i in range(rows):
                parts.append(("", "  "))
                if i < rows - 1:
                    parts.append(("", "\n"))
            return FormattedText(parts)

        # Thumb size: small indicator (1/6 of proportional size, min 2 rows)
        ratio = wh / ch
        thumb_size = max(2, int(ratio * rows / 6))

        # Thumb position: proportional to scroll offset
        max_scroll = max(ch - wh, 1)
        scroll_ratio = vs / max_scroll
        max_pos = max(rows - thumb_size, 0)
        pos = int(scroll_ratio * max_pos)
        pos = max(0, min(pos, max_pos))

        parts = []
        for i in range(rows):
            if pos <= i < pos + thumb_size:
                parts.append(("class:scrollbar.thumb", "  "))
            else:
                parts.append(("", "  "))
            if i < rows - 1:
                parts.append(("", "\n"))
        return FormattedText(parts)

    # -- Suggestion intelligence ----------------------------------------------

    def _get_suggestion(self) -> str:
        """Return the current contextual suggestion for the input placeholder."""
        if self._picker is not None:
            return ""
        if self._approval_pending:
            return "Type a/A/r/s to respond to the approval prompt"
        if self._pending_command:
            return f'Type "yes" to run {self._pending_command}, or keep typing'
        if self._busy:
            return ""
        entries = _SUGGESTIONS.get(self._suggestion_key, [])
        if not entries:
            return ""
        return entries[self._suggestion_idx % len(entries)]

    def _set_suggestion(self, key: str) -> None:
        """Advance the suggestion state. Rotates within a category."""
        if key == self._suggestion_key:
            entries = _SUGGESTIONS.get(key, [])
            if len(entries) > 1:
                self._suggestion_idx = (self._suggestion_idx + 1) % len(entries)
        else:
            self._suggestion_key = key
            self._suggestion_idx = 0

    # -- Scroll geometry -------------------------------------------------------

    def _max_scroll_row(self) -> int:
        """Last output row that can sit at the top of the pane and still fill it.

        ``_scroll_window_height`` is captured on every render by
        ``_ScrollMetricsCapture``. Until the first render it is 0 and the only
        bound available is the last line. Page Up/Down and the mouse wheel
        both clamp to this, so the two paths cannot drift apart (D6).
        """
        line_count = self._output_buffer.document.line_count
        height = self._scroll_window_height
        if height > 0:
            return max(0, line_count - height)
        return max(0, line_count - 1)

    def _output_at_bottom(self, text: str, cursor: int) -> bool:
        """Whether the output pane is showing its last line.

        True at the end of the text, the state following leaves behind, and
        on any row at or past :meth:`_max_scroll_row`, where a scroll to the
        bottom now stops (D6). Scrolling to the bottom therefore resumes
        following and clears the scroll-position hint, as it did when the
        clamp was the last line. The newlines after the cursor are the rows
        below its row; counting them costs O(tail) per chunk and needs no
        line split of the whole buffer.
        """
        if cursor >= len(text) - 1:
            return True
        height = self._scroll_window_height
        return height > 0 and text.count("\n", cursor) < height

    # -- Thread-safe output --------------------------------------------------

    def _content_width(self) -> int:
        """Width of the text column: the terminal minus the right-hand chrome.

        The one number the wrapped text, the border rules and the status line
        are all sized from, so the frame is exactly as wide as what it frames
        (D9). ``_CHROME_WIDTH`` names each cell of the chrome, including the
        wrap margin the text needs at the end of its window.
        """
        try:
            columns = self._app.output.get_size().columns
        except Exception:
            columns = 80
        return max(1, columns - _CHROME_WIDTH)

    def _get_wrap_width(self) -> int:
        """Terminal width available for output text: the main column less the wrap margin."""
        return self._content_width()

    def _align_table_cached(self, table_lines: list[str], width: int) -> list[str]:
        """Call _align_table with an instance-level cache keyed on (content, width)."""
        key = ("\n".join(table_lines), width)
        if key not in self._align_table_cache:
            self._align_table_cache[key] = _align_table(table_lines, width)
        return self._align_table_cache[key]

    def _word_wrap(self, text: str, width: int) -> str:
        """Word-wrap complete lines, preserving tables and indentation."""
        lines = text.split("\n")
        result: list[str] = []
        i = 0
        while i < len(lines):
            line = lines[i]

            # --- Pre-rendered table: pass through untouched ---
            # Anything drawn with box characters already owns its width. The
            # markdown aligner below would re-lay it out and undo that.
            if _BOX_DRAWING & set(line):
                while i < len(lines) and (_BOX_DRAWING & set(lines[i])):
                    result.append(lines[i])
                    i += 1
                continue

            # --- Markdown table block: collect consecutive rows, align ---
            if _RE_TABLE_ROW.match(line) or _RE_TABLE_SEP.match(line):
                table_lines: list[str] = []
                while i < len(lines) and (
                    _RE_TABLE_ROW.match(lines[i]) or _RE_TABLE_SEP.match(lines[i])
                ):
                    table_lines.append(lines[i])
                    i += 1
                result.extend(self._align_table_cached(table_lines, width))
                continue

            # --- Regular line ---
            if len(line) <= width or not line.strip():
                result.append(line)
            else:
                body, first_indent, cont_indent = _wrap_indents(line)
                # width is the total line width; textwrap accounts for
                # the indent within that, so pass the full width.
                wrapped = textwrap.fill(
                    body,
                    width=max(width, 20),
                    initial_indent=first_indent,
                    subsequent_indent=cont_indent,
                    break_long_words=False,
                    break_on_hyphens=False,
                )
                result.append(wrapped)
            i += 1
        return "\n".join(result)

    def _append_output(self, text: str) -> None:
        """Append text to the output buffer, word-wrapped (thread-safe).

        Uses a two-buffer approach so already-committed lines are never
        re-wrapped: _wrapped_committed holds finished lines; _partial_tail
        accumulates the current in-flight line. Only the tail is re-wrapped
        per chunk, giving O(N) total work instead of O(N²).
        """
        with self._output_lock:
            width = self._get_wrap_width()
            self._wrapped_width = width
            old_cursor = self._output_buffer.cursor_position
            following = self._output_at_bottom(self._output_buffer.text, old_cursor)

            self._raw_output += text
            self._partial_tail += text

            # Flush complete lines from the tail into committed storage.
            # Table rows are buffered in _table_pending and flushed as a block
            # so _align_table_cached can cache the whole table, not individual rows.
            while "\n" in self._partial_tail:
                line, _, self._partial_tail = self._partial_tail.partition("\n")
                if _RE_TABLE_ROW.match(line) or _RE_TABLE_SEP.match(line):
                    self._table_pending.append(line)
                else:
                    if self._table_pending:
                        block = "\n".join(self._table_pending)
                        self._wrapped_committed += self._word_wrap(block, width) + "\n"
                        self._table_pending = []
                    self._wrapped_committed += self._word_wrap(line, width) + "\n"

            # Rows still pending are shown provisionally, aligned as the block
            # they have formed so far, without being committed: the table is
            # committed (and cached) as one block once a non-table line ends
            # it. Without this the rows are invisible until then (D2).
            pending = ""
            if self._table_pending:
                pending = self._word_wrap("\n".join(self._table_pending), width) + "\n"
            full_text = self._wrapped_committed + pending + self._partial_tail
            if following:
                cursor = len(full_text)
            else:
                cursor = min(old_cursor, len(full_text))
            self._output_buffer.set_document(
                Document(full_text, cursor),
                bypass_readonly=True,
            )

        # Throttle: at most one invalidate() per 50 ms. Leading edge paints
        # immediately; a chunk that lands inside the window arms exactly one
        # trailing-edge repaint for when the window closes, so a burst's tail
        # is painted within 50 ms of arriving instead of waiting for the next
        # chunk (D5). The spinner is the only other timer and it stops on
        # first text, so nothing else would paint it.
        now = time.monotonic()
        elapsed = now - self._last_invalidate
        if elapsed >= _INVALIDATE_WINDOW:
            self._last_invalidate = now
            self._app.invalidate()
        elif not self._pending_invalidate:
            self._pending_invalidate = True
            self._schedule_trailing_invalidate(_INVALIDATE_WINDOW - elapsed)

    def _schedule_trailing_invalidate(self, delay: float) -> None:
        """Fire one ``app.invalidate()`` after *delay* seconds on the app's loop.

        _append_output runs on the streaming worker thread, so the timer is
        posted with ``call_soon_threadsafe``. Without a running loop (the app
        has not started, or has exited) there is nothing to wait for and the
        repaint is issued directly.
        """
        loop = getattr(self._app, "loop", None)
        if loop is None or loop.is_closed():
            self._pending_invalidate = False
            self._app.invalidate()
            return

        def _fire() -> None:
            self._pending_invalidate = False
            self._last_invalidate = time.monotonic()
            self._app.invalidate()

        loop.call_soon_threadsafe(lambda: loop.call_later(delay, _fire))

    def _rewrap_buffer(self, *, invalidate: bool = True) -> None:
        """Re-word-wrap the entire output buffer from raw text.

        Called after streaming completes, after mermaid/math placeholders
        land, and on terminal resize via :meth:`_rewrap_if_resized`. Rebuilds
        _wrapped_committed and _partial_tail from scratch so column widths
        match the current terminal width. Also invalidates the align cache.

        ``invalidate=False`` skips the final ``app.invalidate()`` for callers
        that already run inside a render pass.
        """
        with self._output_lock:
            width = self._get_wrap_width()
            self._wrapped_width = width
            if not self._raw_output:
                return
            self._align_table_cache.clear()
            old_cursor = self._output_buffer.cursor_position
            following = self._output_at_bottom(self._output_buffer.text, old_cursor)
            # Rebuild from raw using table-block buffering (same logic as _append_output)
            self._wrapped_committed = ""
            self._partial_tail = self._raw_output
            self._table_pending = []
            while "\n" in self._partial_tail:
                line, _, self._partial_tail = self._partial_tail.partition("\n")
                if _RE_TABLE_ROW.match(line) or _RE_TABLE_SEP.match(line):
                    self._table_pending.append(line)
                else:
                    if self._table_pending:
                        block = "\n".join(self._table_pending)
                        self._wrapped_committed += self._word_wrap(block, width) + "\n"
                        self._table_pending = []
                    self._wrapped_committed += self._word_wrap(line, width) + "\n"
            if self._table_pending:
                block = "\n".join(self._table_pending)
                self._wrapped_committed += self._word_wrap(block, width) + "\n"
                self._table_pending = []
            full_text = self._wrapped_committed + self._partial_tail
            if full_text != self._output_buffer.text:
                cursor = len(full_text) if following else min(old_cursor, len(full_text))
                self._output_buffer.set_document(
                    Document(full_text, cursor),
                    bypass_readonly=True,
                )
        if invalidate:
            self._app.invalidate()

    def _rewrap_if_resized(self, _sender: object = None) -> None:
        """Reflow the output buffer if the terminal width changed since it was wrapped.

        Hooked on ``Application.before_render``. prompt_toolkit redraws on
        every resize (SIGWINCH and its own size check), so this runs exactly
        when the new size is known and before the frame is painted. It is a
        cheap comparison on the common path; the rewrap skips ``invalidate()``
        because a render is already in flight.
        """
        if self._wrapped_width is None:
            return
        if self._get_wrap_width() != self._wrapped_width:
            self._rewrap_buffer(invalidate=False)

    def _process_mermaid(self) -> None:
        """Scan raw output for mermaid blocks, render to SVG, replace with placeholders."""
        if not self._mermaid_dir:
            return
        with self._output_lock:
            updated = _process_mermaid_blocks(
                self._raw_output,
                self._mermaid_cache,
                self._mermaid_dir,
            )
            if updated != self._raw_output:
                self._raw_output = updated
        # Rewrap with the updated raw text (placeholder lines replace code blocks)
        self._rewrap_buffer()

    def _process_math(self) -> None:
        """Scan raw output for ```math blocks, render via Sci Displays,
        replace each with a single-line placeholder. Mirror of
        ``_process_mermaid`` for math equations."""
        with self._output_lock:
            updated = _process_math_blocks(self._raw_output, self._math_cache)
            if updated != self._raw_output:
                self._raw_output = updated
        self._rewrap_buffer()

    # -- Input accept handler ------------------------------------------------

    def _on_accept(self, buff: Buffer) -> bool:
        """Called when user presses Enter in the input buffer.

        Returns True to keep text in buffer, False to clear it.
        """
        # Picker handles Enter via its own keybinding
        if self._picker is not None:
            return True

        # Snap to bottom so new response auto-scrolls
        buf = self._output_buffer
        buf.set_document(Document(buf.text, len(buf.text)), bypass_readonly=True)
        text = buff.text.strip()
        if not text:
            return True  # no-op, keep empty buffer

        # Record in input history (avoid consecutive duplicates)
        if not self._input_history or self._input_history[-1] != text:
            self._input_history.append(text)
        self._history_idx = len(self._input_history)
        self._history_stash = ""

        # Support """ wrapping as alternative multiline delimiter
        if text.startswith('"""') and text.endswith('"""') and len(text) > 6:
            text = text[3:-3].strip()
            if not text:
                return True

        # If we're waiting for an approval response
        if self._approval_pending:
            self._handle_approval_input(text)
            return False

        # If we offered a command suggestion, check for affirmative
        if self._pending_command:
            if self._check_affirmative(text):
                return False  # executed the suggestion
            # Not affirmative — clear pending and fall through to normal flow
            self._pending_command = None

        # Don't allow input while agent is working
        if self._busy:
            return True  # keep text so user can send it later

        # Slash commands
        if text.startswith("/"):
            self._handle_slash_command(text)
            return False

        # Legacy exit
        if text.lower() in ("exit", "quit"):
            self._app.exit()
            return False

        # Normal chat — paint spinner in main thread, then spawn agent thread
        # An alert printed into a streaming response corrupts the display, so
        # the watcher queues while a turn is in flight and flushes after it.
        if self._alerts is not None:
            self._alerts.hold()
        self._busy = True
        self._interrupted = False
        self._append_output(f"you> {text}\n\n")
        # Start spinner synchronously so the first frame appears in the same
        # render tick as the prompt clearing — kills ~50ms dead-air.
        self._start_spinner("Thinking")

        t = threading.Thread(
            target=self._run_agent_turn,
            args=(text,),
            daemon=True,
        )
        t.start()
        return False

    # -- Slash commands ------------------------------------------------------

    def _handle_alerts_command(self, args: list[str]) -> None:
        """`/alerts` lists what is waiting; `/alerts <id>` acknowledges one."""
        principal = getattr(self._agent.session, "principal_id", "") or ""
        if not principal:
            self._append_output(
                "\n  This conversation has no owner, so it has no inbox.\n\n"
            )
            return
        try:
            from axiom.extensions.builtins.notifications.inbox import (
                InboxQuery,
            )
            from axiom.extensions.builtins.notifications.inbox_db import (
                DatabaseInboxStore,
            )
        except Exception:  # noqa: BLE001
            self._append_output("\n  Alerts are unavailable on this install.\n\n")
            return

        store = DatabaseInboxStore()

        if args:
            prefix = args[0]
            rows = store.query(InboxQuery(recipient=principal, limit=500))
            matches = [r for r in rows if r.id.startswith(prefix)]
            if not matches:
                self._append_output(
                    f"\n  No alert starting {prefix!r}. `/alerts` lists them.\n\n"
                )
                return
            if len(matches) > 1:
                self._append_output(
                    f"\n  {prefix!r} matches {len(matches)} alerts — "
                    "use more characters.\n\n"
                )
                return
            row = matches[0]
            try:
                took = store.acknowledge(row_id=row.id, by=principal)
            except PermissionError as exc:
                self._append_output(f"\n  {exc}\n\n")
                return
            self._append_output(
                f"\n  ⚠ alert · acknowledged · {row.id[:8]}\n"
                if took
                else f"\n  ⚠ alert · already acknowledged · {row.id[:8]}\n"
            )
            self._append_output("\n")
            return

        waiting = self._read_alert_rows()
        if not waiting:
            self._append_output(
                "\n  No alerts waiting.  (Tab in the picker shows acknowledged ones.)\n\n"
            )
            return
        # Arrow to one and press Enter. Telling someone to type an id is the
        # friction this feature exists to remove, and I built it anyway before
        # Ben pointed at it.
        self._open_alert_picker(waiting)

    def _handle_slash_command(self, text: str) -> None:
        parts = text.split()
        cmd = parts[0].lower()
        from .completion import record_use

        record_use(text)

        if cmd in ("/exit", "/quit"):
            self._app.exit()
            return

        # /alerts [id] — read what is waiting, or take one up.
        #
        # Acknowledging from ANOTHER terminal is the friction that stops people
        # doing it: the alert arrives while you are here, so the response
        # belongs here too.
        if cmd == "/alerts":
            self._handle_alerts_command(parts[1:])
            return

        # /renew and /resume: the picker with no argument, a direct resume with one.
        if cmd in ("/renew", "/resume"):
            self._handle_renew_command(parts[1:])
            return

        # /sessions with subcommands
        if cmd == "/sessions":
            if len(parts) == 1:
                self._open_picker(PickerMode.SELECT, source=_renew().SOURCE_NATIVE)
                return
            subcmd = parts[1].lower()
            if subcmd == "rename":
                from .commands import cmd_rename

                title = " ".join(parts[2:]).strip()
                result = cmd_rename(self._agent, self._store, title)
                self._append_output(_strip_ansi(result) + "\n")
                self._set_suggestion("after_slash")
                return
            if subcmd == "archive":
                if len(parts) == 2:
                    self._open_picker(PickerMode.MULTI)
                    return
                from .commands import cmd_archive

                arg = parts[2].strip()
                result = cmd_archive(arg, self._store, self._agent)
                self._append_output(_strip_ansi(result) + "\n")
                self._set_suggestion("after_slash")
                return
            # Unknown subcommand
            self._append_output(f"\n  Unknown: /sessions {subcmd}\n\n")
            self._set_suggestion("after_slash")
            return

        # Backward compat: bare /archive (no args) opens multi-picker
        if cmd == "/archive" and len(parts) == 1:
            self._open_picker(PickerMode.MULTI)
            return

        # Backward compat: /rename and /archive with args fall through
        # to cli._handle_slash_command below (skip unknown-command check)
        if cmd in ("/rename", "/archive"):
            from .cli import _handle_slash_command

            result = _handle_slash_command(text, self._agent, self._store)
            if result == "exit":
                self._app.exit()
                return
            if result:
                self._append_output(_strip_ansi(result) + "\n")
            self._set_suggestion("after_slash")
            return

        # Intercept unknown commands for fuzzy suggestion before
        # delegating to cli._handle_slash_command — so we can track
        # the pending state and accept "yes" on the next input.
        from .commands import find_close_command, get_slash_commands

        known_first_words = {c.split()[0] for c in get_slash_commands(self._agent, "tui")}
        if cmd not in known_first_words:
            suggestion = find_close_command(text)
            if suggestion:
                phrase = random.choice(_COMMAND_SUGGESTION_PHRASES).format(
                    cmd=suggestion,
                )
                self._append_output(f"\n  Unknown command: {cmd}. {phrase}\n\n")
                self._pending_command = suggestion
                self._set_suggestion("after_slash")
                return
            self._append_output(
                f"\n  Unknown command: {cmd}. Type /help for available commands.\n\n",
            )
            self._set_suggestion("after_slash")
            return

        # /update command — handled directly in TUI for restart support
        if cmd == "/update":
            self._handle_update_command(parts[1:] if len(parts) > 1 else [])
            return

        from .cli import _handle_slash_command
        from .user_commands import UserCommandPrompt

        result = _handle_slash_command(text, self._agent, self._store)
        try:  # /plan, /ask, /agent change the mode: the toolbar shows the agent's, not its own copy
            self._mode_idx = _MODES.index(self._agent._interaction_mode)
        except (ValueError, AttributeError):
            pass
        if result == "exit":
            self._app.exit()
            return
        if isinstance(result, UserCommandPrompt):
            # User-defined command — render to a prompt and spawn an
            # agent turn (same path as a regular message).
            self._busy = True
            self._interrupted = False
            self._append_output(f"you> /{result.command_name}\n\n")
            t = threading.Thread(
                target=self._run_agent_turn,
                args=(result.prompt,),
                daemon=True,
            )
            t.start()
            return
        if result:
            clean = _strip_ansi(result)
            self._append_output(clean + "\n")
        self._set_suggestion("after_slash")

    # -- Update system -------------------------------------------------------

    def _on_update_available(self, info: VersionInfo) -> None:
        """Callback from BackgroundUpdateChecker (runs on background thread)."""
        if self._update_dismissed:
            return
        self._update_info = info
        if self._busy:
            # Stash for later — show after current turn completes
            self._pending_update_notification = info
        else:
            self._show_update_notification(info)

    def _show_update_notification(self, info: VersionInfo) -> None:
        """Inject an inline update notification into the output buffer."""
        self._append_output(
            f"\n  [system] Update available: {info.current} \u2192 {info.available}\n"
            f"  Type /update to install, or /update later to defer.\n\n"
        )

    def _handle_update_command(self, args: list[str]) -> None:
        """Handle /update [now|later|check]."""
        subcmd = args[0].lower() if args else "now"

        if subcmd == "later":
            self._update_dismissed = True
            self._pending_update_notification = None
            self._append_output("\n  Update deferred for this session.\n\n")
            self._set_suggestion("after_slash")
            return

        if subcmd == "check":
            self._append_output("\n  Checking for updates...\n")
            t = threading.Thread(
                target=self._check_update_manual,
                daemon=True,
            )
            t.start()
            return

        # "now" (default) — save session, apply update, restart
        self._perform_update_and_restart()

    def _check_update_manual(self) -> None:
        """Manually triggered version check (runs in background thread)."""
        try:
            from axiom.extensions.builtins.update.version_check import VersionChecker

            checker = VersionChecker()
            info = checker.check_remote_version(timeout=10.0)
            self._update_info = info
            if info.is_newer:
                self._show_update_notification(info)
            else:
                self._append_output(f"  Already up to date ({info.current}).\n\n")
        except Exception as e:
            self._append_output(f"  Could not check: {e}\n\n")

    def _perform_update_and_restart(self) -> None:
        """Save session, run update, and exec into new process."""
        # Save session immediately
        self._store.save(self._agent.session)
        session_id = self._agent.session.session_id

        self._append_output("\n  Saving session and updating...\n")

        # Run update in a thread so the TUI stays responsive briefly
        def _do_update():
            try:
                from axiom.extensions.builtins.update.cli import Updater

                updater = Updater()
                # This calls os.execv and does not return on success
                updater.update_and_restart(session_id, pull=True)
            except Exception as e:
                # If os.execv fails or update fails, show error
                self._append_output(f"\n  [error] Update failed: {e}\n\n")
                self._busy = False

        self._busy = True
        t = threading.Thread(target=_do_update, daemon=True)
        t.start()

    def _inject_restart_message(self) -> None:
        """After resuming from an update restart, show a friendly summary."""
        ctx = self._restart_ctx
        if not ctx:
            return

        old_v = ctx.get("old_version", "?")
        new_v = ctx.get("new_version", "?")

        lines = [
            "\u2500" * 42,
            f"  Updated {old_v} \u2192 {new_v}.",
            "",
        ]

        # Show changelog summary if available
        try:
            from axiom.extensions.builtins.update.version_check import (
                clear_pending_changelog,
                read_pending_changelog,
            )

            changelog = read_pending_changelog()
            if changelog:
                categories = changelog.get("categories", {})
                _labels = {
                    "features": "New",
                    "fixes": "Fixed",
                    "improvements": "Improved",
                }
                for key, _label in _labels.items():
                    items = categories.get(key, [])
                    for item in items[:3]:
                        lines.append(f"    - {item}")
                if any(categories.values()):
                    lines.append("")
                clear_pending_changelog()
        except Exception:
            pass

        lines.extend(
            [
                "  Your conversation is right where you left it.",
                "\u2500" * 42,
                "",
            ]
        )

        self._append_output("\n".join(lines) + "\n")
        self._restart_ctx = None  # Only show once

    def _check_affirmative(self, text: str) -> bool:
        """Check if text is an affirmative response to a pending command.

        If affirmative, echo the command and execute it.
        Returns True if the suggestion was accepted and executed.
        """
        cmd = self._pending_command
        if cmd is None:
            return False

        if text.lower().strip() in _AFFIRMATIVES:
            self._pending_command = None
            self._append_output(f"you> {cmd}\n\n")
            self._handle_slash_command(cmd)
            return True
        return False

    # -- Session picker ------------------------------------------------------

    def _handle_renew_command(self, args: list[str]) -> None:
        renew = _renew()
        request = renew.parse_request(args)
        if request.bad_source or request.as_json or request.source or request.query:
            handled = self._renew_text_first(request, args)
            if handled:
                return
        if not request.query:
            self._open_picker(
                PickerMode.SELECT, include_archived=request.include_archived, source=request.source
            )
            return
        before = self._agent.session
        result = renew.renew(
            self._agent,
            self._store,
            request.query,
            include_archived=request.include_archived,
            source=request.source,
        )
        if self._agent.session is not before:
            # A different conversation is on screen now: start the output over with its history.
            with self._output_lock:
                self._raw_output = ""
                self._output_buffer.set_document(Document("", 0), bypass_readonly=True)
            self._append_output(_strip_ansi(result) + "\n")
            self._render_session_history()
        else:
            self._append_output(_strip_ansi(result) + "\n")
        self._set_suggestion("after_slash")

    def _renew_text_first(self, request, args: list[str]) -> bool:
        """The /renew forms that answer in text rather than open the picker: a bad harness name, --json, a
        harness with no session reader (said plainly), and ``confirm-tier``."""
        from .commands_ext import renew_sources as src

        text = ""
        if request.bad_source or request.as_json:
            from .command_registry import CommandContext

            text = _renew().renew_handler(
                CommandContext(agent=self._agent, store=self._store, surface="tui"), args
            )
        elif request.source and request.source != src.NATIVE and request.source not in src.readers():
            text = src.no_reader_message(request.source)
        elif request.query.lower() == "confirm-tier" and not request.source:
            text = src.confirm_tier(self._agent, self._store)
        if not text:
            return False
        self._append_output(_strip_ansi(text) + "\n")
        self._set_suggestion("after_slash")
        return True

    def _picker_set_query(self, query: str) -> None:
        """Narrow the session picker to the sessions matching what has been typed. A keystroke that would
        leave nothing to choose is ignored, so the picker never shows an empty box."""
        p = self._picker
        if p is None or p.mode is not PickerMode.SELECT:
            return
        if not p.source:
            p.source = list(p.items)
        source = p.source
        matched = _renew().filter_rows(source, query)
        if not matched:
            return
        p.query, p.items, p.cursor = query, matched, 0
        self._chooser = _session_chooser(matched, p.mode, p.source_filter)
        if query:
            self._chooser.title += f"  filter: {query}"
        self._render_picker()

    def _open_picker(
        self, mode: PickerMode, include_archived: bool = False, source: str | None = None
    ) -> None:
        """Open the interactive session picker overlay. ``source`` narrows it to one harness (``chat`` = this
        chat's own); None lists every source together."""
        if mode is PickerMode.MULTI:
            source = _renew().SOURCE_NATIVE  # archiving acts on this chat's own sessions only
        items = self._load_picker_items(include_archived=include_archived, source=source)
        if not items:
            self._append_output(
                f"\n  No {source} sessions to show.\n\n" if source else "\n  No saved sessions.\n\n"
            )
            return

        self._picker = PickerState(
            mode=mode,
            items=items,
            cursor=0,
            checked=set(),
            include_archived=include_archived,
            source=list(items),
            source_filter=source or "",
        )
        self._chooser = _session_chooser(items, mode, source or "")
        self._render_picker()

    #: The active chooser, when a picker is open. Class-level so the turn and
    #: render paths can read it however the object was constructed.
    _chooser = None

    #: Whether the alerts picker is showing acknowledged rows too. Off by
    #: default: the list exists to show what still needs doing, and history
    #: mixed into that is how a to-do list stops being one.
    _alerts_show_all = False

    def _toggle_alert_history(self) -> None:
        """Show or hide alerts that have already been acknowledged."""
        self._alerts_show_all = not self._alerts_show_all
        rows = self._read_alert_rows()
        if not rows:
            self._picker = None
            self._chooser = None
            self._append_output("\n  No alerts to show.\n\n")
            return
        self._open_alert_picker(rows)

    def _read_alert_rows(self):
        """The rows the picker should show, honouring the history toggle."""
        principal = getattr(self._agent.session, "principal_id", "") or ""
        if not principal:
            return []
        try:
            from axiom.extensions.builtins.notifications.inbox import (
                InboxQuery,
                list_unread,
            )
            from axiom.extensions.builtins.notifications.inbox_db import (
                DatabaseInboxStore,
            )
        except Exception:  # noqa: BLE001
            return []
        store = DatabaseInboxStore()
        if self._alerts_show_all:
            rows = store.query(InboxQuery(recipient=principal, limit=50))
        else:
            rows = list_unread(store, recipient=principal)
        return list(reversed(rows[:20]))

    def _open_alert_picker(self, rows) -> None:
        """Arrow to an alert and acknowledge it.

        Typing an id is the friction that stops people acknowledging — the
        thing this feature exists to remove — so the list that shows what is
        waiting is the same list you act on. Reuses the session picker rather
        than growing a second selection UI.
        """
        from axiom.extensions.builtins.chat.chooser import Choice, ChooserState

        self._chooser = ChooserState(
            choices=[
                Choice(
                    cells=(
                        # A tick, not a word: the column exists only to
                        # separate done from outstanding at a glance, and it
                        # is empty in the default view where nothing is done.
                        "✓" if getattr(r, "acknowledged_at", None) else "",
                        getattr(r, "priority", "") or "normal",
                        _actor_column(r),
                        r.summary,
                    ),
                    detail=getattr(r, "link", "") or "",
                    value=r.id,
                )
                for r in rows
            ],
            headers=("", "priority", "reported", "what happened"),
            title=(
                "Alerts — all (Tab for waiting only)"
                if self._alerts_show_all
                else "Alerts waiting (Tab to include acknowledged)"
            ),
        )
        self._picker = PickerState(
            mode=PickerMode.ALERTS, items=[], cursor=0, checked=set(),
            include_archived=False,
        )
        self._render_picker()

    def _load_picker_items(
        self, include_archived: bool, source: str | None = None
    ) -> list[dict[str, Any]]:
        """The sessions this principal may renew, as the picker's rows (owner scope applied): this chat's own
        and other harnesses', newest first, narrowed to ``source`` when given."""
        return _renew().aggregate_rows(
            self._store, self._agent.session, source=source, include_archived=include_archived, limit=30
        )

    def _cycle_picker_source(self) -> None:
        """Shift-Tab: all sources -> this chat's own -> each harness with a session reader -> all."""
        p = self._picker
        if p is None or p.mode is not PickerMode.SELECT:
            return
        from .commands_ext import renew_sources

        order: list[str | None] = [None, _renew().SOURCE_NATIVE, *renew_sources.reader_names()]
        current = p.source_filter or None
        nxt = order[(order.index(current) + 1) % len(order)] if current in order else None
        items = self._load_picker_items(p.include_archived, source=nxt)
        if not items:
            self._append_output(f"\n  No {nxt} sessions to show.\n\n")
            p.source_filter = nxt or ""
            return
        p.source_filter = nxt or ""
        p.source, p.items, p.cursor, p.query = list(items), items, 0, ""
        self._chooser = _session_chooser(items, p.mode, p.source_filter)
        self._render_picker()

    def _toggle_picker_archived(self) -> None:
        """Toggle the 'include archived' flag and reload picker items."""
        p = self._picker
        if p is None:
            return
        p.include_archived = not p.include_archived
        p.source = self._load_picker_items(
            include_archived=p.include_archived, source=p.source_filter or None
        )
        p.items = p.source
        p.cursor = 0
        p.checked.clear()
        if p.query and p.mode is PickerMode.SELECT:
            kept = _renew().filter_rows(p.source, p.query)
            p.items = kept or p.source
            p.query = p.query if kept else ""
        # Filtering is the CALLER's job: the chooser is handed a new list
        # rather than learning what "archived" means.
        self._chooser = _session_chooser(p.items, p.mode, p.source_filter)
        self._render_picker()

    def _picker_float_content(self) -> FormattedText:
        """Build picker UI as FormattedText for the Float overlay."""
        p = self._picker
        if p is None:
            return FormattedText([])

        lines: list[str] = []

        if self._chooser is not None:
            # ONE rendering path for every picker. A selection overlay is a
            # list of things, and this codebase has one way to draw a list of
            # things — sessions included, now.
            from axiom.extensions.builtins.chat.chooser import render_lines

            lines = render_lines(self._chooser, width=76)
            if p.mode is not PickerMode.ALERTS:
                toggle = "[x]" if p.include_archived else "[ ]"
                lines.append(f"  {toggle} include archived (Tab to toggle)")
            return FormattedText([("class:picker", "\n".join(lines))])

        archive_toggle = "[x]" if p.include_archived else "[ ]"
        archive_hint = f"  {archive_toggle} include archived (Tab to toggle)"

        if p.mode == PickerMode.MULTI:
            lines.append(
                "  Archive sessions"
                " (↑↓ navigate · Space toggle"
                " · Enter confirm · Esc cancel)"
            )
        else:
            lines.append(
                "  Select a session (↑↓ navigate · Enter to load · Esc cancel)"
            )
        lines.append(archive_hint)
        lines.append("")

        for i, item in enumerate(p.items):
            sid = item.get("id", "?")[:12]
            title = item.get("title") or "(untitled)"
            if len(title) > 30:
                title = title[:27] + "..."
            msg_count = item.get("message_count", 0)
            updated = time_ago(item.get("updated_at", ""))
            archived_tag = " (archived)" if item.get("archived") else ""
            pointer = " > " if i == p.cursor else "   "

            if p.mode == PickerMode.MULTI:
                check = "[x]" if i in p.checked else "[ ]"
                lines.append(
                    f"{pointer}{check} {sid}  {title:<30s}"
                    f"  {msg_count:>3d} msgs  {updated}{archived_tag}"
                )
            elif item.get("id") == "__new__":
                lines.append(f"{pointer}+  {'New session':<30s}")
            else:
                lines.append(
                    f"{pointer}{sid}  {title:<30s}  {msg_count:>3d} msgs  {updated}{archived_tag}"
                )

        lines.append("")
        if p.items:
            item = p.items[p.cursor]
            if item.get("id") == "__new__":
                lines.append("  └ Start a fresh conversation")
            else:
                full_title = item.get("title") or "(untitled)"
                lines.append(f"  └ {full_title}")
        lines.append("")

        return FormattedText([("class:picker", "\n".join(lines))])

    def _render_picker(self) -> None:
        """Invalidate the app so the picker Float re-renders from current state."""
        self._app.invalidate()

    def _render_session_history(self) -> None:
        """Render the loaded session's messages into the output buffer."""
        session = self._agent.session
        if not session.messages:
            return
        title = session.title or "(untitled)"
        header = f"  Session {session.session_id[:12]} — {title}\n\n"
        self._append_output(header)
        for msg in session.messages:
            if msg.role == "user":
                self._append_output(f"you> {msg.content}\n\n")
            elif msg.role == "assistant" and msg.content:
                self._append_output(msg.content + "\n\n")

    def _acknowledge_from_picker(self) -> None:
        """Acknowledge the highlighted alert and drop it from the list."""
        from axiom.extensions.builtins.chat.chooser import (
            is_empty,
            remove,
            selection,
        )

        chooser = self._chooser
        if chooser is None or is_empty(chooser):
            return
        row_id = selection(chooser)[0]
        label = chooser.choices[chooser.cursor].columns[-1]
        principal = getattr(self._agent.session, "principal_id", "") or ""
        try:
            from axiom.extensions.builtins.notifications.inbox_db import (
                DatabaseInboxStore,
            )

            took = DatabaseInboxStore().acknowledge(row_id=row_id, by=principal)
        except PermissionError as exc:
            self._picker = None
            self._chooser = None
            self._append_output(f"\n  {exc}\n\n")
            return
        except Exception:  # noqa: BLE001
            self._picker = None
            self._chooser = None
            self._append_output(
                "\n  Could not acknowledge — the inbox is unreachable.\n\n"
            )
            return

        # Honest either way: in the history view you can land on something you
        # already dealt with, and telling you it was "acknowledged" again would
        # be a small lie about what just happened.
        verb = "acknowledged" if took else "already acknowledged"
        self._append_output(f"\n  ⚠ alert · {verb} · {label[:52]}\n\n")
        # Drop the row rather than reloading: a reload would reset the cursor
        # to the top and make the next Enter land somewhere unexpected.
        remove(chooser, [row_id])
        if is_empty(chooser):
            # Close on the last one; a picker exists to act on something.
            self._picker = None
            self._chooser = None
        self._render_picker()

    def _confirm_picker(self) -> None:
        """Handle Enter in the picker — resume or archive selected sessions."""
        p = self._picker
        if p is None:
            return

        if p.mode == PickerMode.ALERTS:
            self._acknowledge_from_picker()
            return

        from .commands import cmd_resume

        if p.mode == PickerMode.SELECT:
            from axiom.extensions.builtins.chat.chooser import selection

            sid = selection(self._chooser)[0] if self._chooser else p.items[p.cursor]["id"]

            # "New session" sentinel — just dismiss and stay on blank session
            if sid == "__new__":
                self._dismiss_picker()
                self._set_suggestion("welcome")
                return

            # Close picker and clear output for the new session
            self._picker = None
            with self._output_lock:
                self._raw_output = ""
                self._output_buffer.set_document(
                    Document("", 0),
                    bypass_readonly=True,
                )
            result = cmd_resume(sid, self._store, self._agent)
            clean = _strip_ansi(result)
            self._append_output(clean + "\n")
            self._render_session_history()
        elif p.mode == PickerMode.MULTI:
            # `checked_selection`, NOT `selection`. Enter with nothing checked
            # must dismiss, not archive whichever row the cursor happens to
            # rest on — the permissive reading is right for acknowledging an
            # alert and destructive here.
            from axiom.extensions.builtins.chat.chooser import checked_selection

            chosen_ids = checked_selection(self._chooser) if self._chooser else []
            checked = sorted(p.checked)
            if not chosen_ids:
                # Nothing selected — dismiss silently
                self._dismiss_picker()
                return
            sids = [p.items[i]["id"] for i in checked]
            self._dismiss_picker()
            archived = []
            for sid in sids:
                if self._store.archive(sid):
                    archived.append(sid)
            if archived:
                n = len(archived)
                summary = f"  Archived {n} session{'s' if n != 1 else ''}."
                summary += "\n  Archived sessions are kept in sessions/archive/"
                summary += " and can be restored with /resume <id>.\n"
                self._append_output(summary)

        self._set_suggestion("after_slash")

    def _dismiss_picker(self) -> None:
        """Close picker and restore output buffer from canonical _raw_output."""
        if self._picker is None:
            return
        self._picker = None
        with self._output_lock:
            self._output_buffer.set_document(
                Document(self._raw_output, len(self._raw_output)),
                bypass_readonly=True,
            )
        self._app.invalidate()

    # -- Agent turn (background thread) --------------------------------------

    def _run_agent_turn(self, text: str) -> None:
        from .agent import ChatTurnCancelled

        # Clear thinking buffer from previous turn (T2.6)
        self._thinking_buffer = ""
        turn_started = time.monotonic()

        try:
            self._start_spinner("Thinking")

            if self._stream and self._agent.gateway.available:
                response = self._agent.turn(text, stream=True)
            else:
                response = self._agent.turn(text, stream=False)

            self._stop_spinner()
            self._append_output("\n")

            # Update persistent status bar (not output)
            _next = predicted_provider(self._agent.gateway)
            if _next:
                self._last_model = _next.model
            usage = self._agent.usage
            if usage.turns:
                last = usage.turns[-1]
                self._last_tokens = f"{last.input_tokens}in/{last.output_tokens}out"
                if last.cost is None:
                    self._last_cost = "unpriced"
                elif last.cost > 0:
                    self._last_cost = f"${last.cost:.4f}"

            self._store.save(self._agent.session)
            self._set_suggestion("after_turn")
            outcome = "ok" if (response or "").strip() else "empty"
            self._advise_after_turn(text, outcome, turn_started)
        except ChatTurnCancelled:
            self._stop_spinner()
            self._append_output("\n  [cancelled]\n\n")
            self._set_suggestion("after_turn")
        except Exception as e:
            self._stop_spinner()
            self._append_output(f"\n  [error] {e}\n\n")
            self._set_suggestion("after_error")
            self._advise_after_turn(text, "error", turn_started)
        finally:
            self._agent.reset_cancel()
            self._busy = False
            # Reset inflight token counters for next turn (T2.5)
            self._inflight_tokens_in = 0
            self._inflight_tokens_out = 0
            self._inflight_started_at = None
            # Flush any alert that fired mid-turn, same idea as the deferred
            # update notification below.
            if self._alerts is not None:
                self._alerts.release()
            # Show deferred update notification if one arrived mid-turn
            if self._pending_update_notification and not self._update_dismissed:
                self._show_update_notification(self._pending_update_notification)
                self._pending_update_notification = None
            self._app.invalidate()

    def _advise_after_turn(self, text: str, outcome: str, started: float) -> None:
        """Post-turn advisor: OFFERS at most one dim ``[tip]`` line through
        ``_append_output``; executes nothing; never raises. Same hook as the
        REPL (``advisor.advise_turn``)."""
        try:
            from .advisor import advise_turn

            self._advisor_turns = getattr(self, "_advisor_turns", 0) + 1
            advise_turn(
                self._agent,
                command=text,
                outcome=outcome,
                elapsed_ms=(time.monotonic() - started) * 1000,
                turn_index=self._advisor_turns,
                render=lambda tip: self._append_output(f"  [tip] {tip}\n\n"),
            )
        except Exception:
            pass

    # -- Spinner -------------------------------------------------------------

    def _start_spinner(self, label: str = "Thinking") -> None:
        if self._spinner_visible:
            return  # idempotent — already running
        self._spinner_label = label
        self._spinner_sub_state = ""
        self._spinner_input_tokens = 0
        self._spinner_output_tokens = 0
        self._spinner_start = time.monotonic()
        self._spinner_stop_event.clear()
        self._spinner_visible = True

        self._spinner_thread = threading.Thread(
            target=self._spinner_loop,
            daemon=True,
        )
        self._spinner_thread.start()

    def _stop_spinner(self) -> None:
        self._spinner_stop_event.set()
        # Set visible=False and clear text BEFORE join so no stale glyph
        # survives the final 60ms wait in _spinner_loop.
        self._spinner_visible = False
        self._spinner_text = FormattedText([])
        if self._spinner_thread is not None:
            self._spinner_thread.join(timeout=1.0)
            self._spinner_thread = None
        self._app.invalidate()

    def _spinner_loop(self) -> None:
        idx = 0
        while not self._spinner_stop_event.is_set():
            frame = PULSE_FRAMES[idx % len(PULSE_FRAMES)]
            elapsed = time.monotonic() - self._spinner_start

            label = self._spinner_label
            sub = self._spinner_sub_state
            in_tok = self._spinner_input_tokens
            out_tok = self._spinner_output_tokens

            # Build FormattedText with 24-bit color
            color = f"fg:#{frame.r:02x}{frame.g:02x}{frame.b:02x}"
            parts: list[tuple[str, str]] = [
                ("", "  "),
                (color, frame.symbol),
                ("", f" {label}\u2026 "),
            ]

            # Detail parts
            detail_items = [_format_elapsed(elapsed)]
            total_tok = in_tok + out_tok
            if total_tok > 0:
                detail_items.append(
                    f"\u2193 {_format_tokens(total_tok)} tokens",
                )
            if sub:
                detail_items.append(sub)
            detail_items.append("esc to interrupt")
            detail = " \u00b7 ".join(detail_items)
            parts.append(("class:spinner.detail", f"({detail})"))

            self._spinner_text = FormattedText(parts)
            self._app.invalidate()

            idx += 1
            self._spinner_stop_event.wait(_FRAME_INTERVAL)

    # -- Approval handling ---------------------------------------------------

    def _handle_approval_input(self, text: str) -> None:
        with self._output_lock:
            req = self._approval_pending
        if req is None:
            return

        choice = parse_approval_choice(text)
        if choice is None:
            self._append_output(f"  {APPROVAL_RETRY}\n")
            return
        req.choice = choice

        with self._output_lock:
            self._approval_pending = None
        self._set_suggestion("after_approval")
        req.event.set()

    # -- Run -----------------------------------------------------------------

    def _start_alert_watch(self) -> None:
        """Begin delivering this principal's alerts into the conversation.

        A monitor fires and it lands in the chat the operator is already having,
        rather than waiting to be asked for.

        Best-effort by construction: no principal, no notifications extension,
        or no inbox simply means no watcher. A chat that will not start because
        the alert inbox is unavailable is a worse product than one that is
        quiet.
        """
        # Breadcrumb to a file, unconditionally. The watcher runs on a
        # background thread inside a full-screen app: nothing it prints to
        # stdout survives, and a silent failure is indistinguishable from
        # "no alerts". This is how the first live test should have been
        # diagnosed instead of guessed at.
        def _trace(message: str) -> None:
            try:

                log = get_user_state_dir() / "logs" / "alerts.log"
                log.parent.mkdir(parents=True, exist_ok=True)
                with log.open("a", encoding="utf-8") as fh:
                    fh.write(f"{__import__('datetime').datetime.now():%H:%M:%S} {message}\n")
            except Exception:
                pass

        self._alert_trace = _trace
        principal = getattr(self._agent.session, "principal_id", "") or ""
        _trace(f"start: principal={principal!r}")
        if not principal:
            _ALERT_LOG.debug("alerts: no principal on the session; watcher not started")
            return
        try:
            from axiom.extensions.builtins.chat.alerts import (
                AlertWatcher,
                format_alert,
                render_alert,
            )
            from axiom.extensions.builtins.notifications.inbox import list_unread
            from axiom.extensions.builtins.notifications.inbox_db import (
                DatabaseInboxStore,
            )
        except Exception:
            _ALERT_LOG.warning("alerts: notifications extension unavailable", exc_info=True)
            return

        # The DATABASE-backed store, deliberately: a monitor writes the alert
        # in its own process, and an in-memory inbox would be empty here.
        store = DatabaseInboxStore()

        def _read(recipient: str):
            return list_unread(store, recipient=recipient)

        def _deliver(row) -> None:
            _trace(f"deliver: {row.summary[:48]!r}")
            # `_append_output` holds the output lock, so this is safe from the
            # watcher thread; the redraw has to be asked for explicitly.
            # What the OPERATOR reads: indented to the TUI's column, gutter-
            # prefixed, styled. What the MODEL reads is the fuller framing
            # below — the caveat exists for the model, not for the person.
            self._append_output("\n" + render_alert(row) + "\n\n")
            # The next turn should know what just arrived — otherwise the
            # operator sees the alert and the assistant does not, and "what
            # happened?" gets a blank look. Recorded with the same framing it
            # was displayed under: reported text, not an instruction.
            try:
                self._agent.session.add_message("system", format_alert(row))
            except Exception:  # noqa: BLE001
                pass
            # Repaint via the APP OBJECT on its own loop, not `get_app()`.
            #
            # `get_app()` reads a context variable. On a background thread that
            # variable is unset, so it hands back a DUMMY application whose
            # `invalidate()` does nothing — the alert lands in the buffer and
            # the screen never redraws. This file already knew that:
            # `_schedule_trailing_invalidate` says so in its own docstring, and
            # I did not read it before writing this.
            self._schedule_trailing_invalidate(0.0)

        def _overflow(count: int) -> None:
            _trace(f"overflow: {count}")
            self._append_output(
                f"\n  ⚠ alert · {count} further alerts not shown\n\n"
            )

        try:
            self._alerts = AlertWatcher(
                principal=principal,
                reader=_read,
                deliver=_deliver,
                on_overflow=_overflow,
            )
            self._alerts.start()
            _trace("watcher started")
            _ALERT_LOG.info("alerts: watching the inbox for %s", principal)
        except Exception:
            # Loud, not silent. A watcher that cannot start and says nothing
            # is indistinguishable from one with no alerts to deliver — which
            # is exactly the confusion this cost during its first live test.
            _ALERT_LOG.warning("alerts: watcher failed to start", exc_info=True)
            self._append_output(
                "\n  [alerts unavailable — see the log; chat is unaffected]\n\n"
            )
            self._alerts = None

    def run(self) -> None:
        """Start the full-screen TUI."""
        # Wire our TUI render provider into the agent
        provider = _TuiRenderProvider(self)
        self._agent.set_render_provider(provider)

        # Initialize status bar with gateway model before first turn
        gw = self._agent.gateway
        _next = predicted_provider(gw) if gw else None
        if _next:
            self._last_model = _next.model

        # Show welcome
        workspace_ctx = getattr(self._agent, "_workspace_context", "")
        provider.render_welcome(
            gateway=self._agent.gateway,
            show_banner=self._show_banner,
            workspace_context=workspace_ctx,
        )

        self._start_alert_watch()

        # If resuming from an update restart, inject the friendly message
        if self._restart_ctx:
            self._inject_restart_message()

        # Auto-open session picker if there are saved sessions to choose from
        if self._auto_picker:
            self._auto_picker = False
            items = self._load_picker_items(include_archived=False, source=self._picker_source)
            if items:
                new_item = {
                    "id": "__new__",
                    "title": "New session",
                    "message_count": 0,
                    "updated_at": "",
                }
                self._picker = PickerState(
                    mode=PickerMode.SELECT,
                    items=[new_item] + items,
                    cursor=min(1, len(items)),  # preselect latest session
                    checked=set(),
                    source_filter=self._picker_source or "",
                )
                self._chooser = _session_chooser(
                    self._picker.items, PickerMode.SELECT, self._picker_source or ""
                )
                self._chooser.cursor = self._picker.cursor
                self._render_picker()

        # Start background update checker
        self._update_checker = BackgroundUpdateChecker(
            on_update_available=self._on_update_available,
        )
        self._update_checker.start()

        # Suppress direnv noise when the fullscreen app exits and the
        # terminal restores (direnv re-evaluates .envrc on every cd/exec).
        old_log = os.environ.get("DIRENV_LOG_FORMAT")
        os.environ["DIRENV_LOG_FORMAT"] = ""
        try:
            # Clear terminal so shell scrollback doesn't show behind the TUI
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.flush()
            self._app.run()
        finally:
            if self._update_checker:
                self._update_checker.stop()
            if old_log is None:
                os.environ.pop("DIRENV_LOG_FORMAT", None)
            else:
                os.environ["DIRENV_LOG_FORMAT"] = old_log
            # Mermaid scratch cleanup handled by KEEL on process exit


# ---------------------------------------------------------------------------
# TUI Render Provider
# ---------------------------------------------------------------------------


class _TuiRenderProvider(RenderProvider):
    """Render provider that writes to the FullScreenChat output buffer.

    All output is plain text — the _OutputLexer handles styling at
    render time based on markdown patterns.
    """

    def __init__(self, tui: FullScreenChat):
        self._tui = tui
        self._current_tool_input: str = ""

    def stream_text(self, chunks: Iterator[StreamChunk]) -> str:
        accumulated = ""
        first_text = True

        for chunk in chunks:
            if chunk.type == "text":
                if first_text:
                    self._tui._stop_spinner()
                    first_text = False
                    # Record when streaming started for live status line (T2.5)
                    if self._tui._inflight_started_at is None:
                        import time as _time

                        self._tui._inflight_started_at = _time.monotonic()
                accumulated += chunk.text
                self._tui._append_output(chunk.text)

            elif chunk.type == "thinking_delta":
                # T2.6: accumulate in separate buffer, not main output
                self._tui._thinking_buffer += chunk.text

            elif chunk.type == "usage":
                # T2.5: track inflight tokens for live status line
                self._tui._inflight_tokens_in += chunk.input_tokens
                self._tui._inflight_tokens_out += chunk.output_tokens
                self._tui._spinner_input_tokens += chunk.input_tokens
                self._tui._spinner_output_tokens += chunk.output_tokens

            elif chunk.type == "tool_use_start":
                # T2.3: show tool header in output before approval prompt
                self._tui._stop_spinner()
                self._tui._append_output(f"\n┌ [tool] {chunk.tool_name}\n")
                self._current_tool_input = ""

            elif chunk.type == "tool_input_delta":
                # T2.3: stream tool input assembly to output buffer (dim)
                if chunk.tool_input_json:
                    self._current_tool_input += chunk.tool_input_json
                    self._tui._append_output(chunk.tool_input_json)

            elif chunk.type == "tool_use_end":
                # T2.3: close the box-drawing frame
                self._tui._append_output("\n└\n")
                self._current_tool_input = ""

            elif chunk.type == "done":
                self._tui._stop_spinner()
                if accumulated and not accumulated.endswith("\n"):
                    self._tui._append_output("\n")
                # Render any mermaid blocks to SVG and replace with placeholders
                self._tui._process_mermaid()
                # Render any ```math blocks via Sci Displays and replace
                # with placeholders (mirrors the Mermaid pattern).
                self._tui._process_math()
                # Re-wrap the full buffer now that streaming is complete —
                # partial lines accumulated during streaming only had
                # character-level wrapping from the Window.
                self._tui._rewrap_buffer()
                break

        return accumulated

    def render_welcome(
        self,
        gateway: Any = None,
        show_banner: bool = False,
        workspace_context: str = "",
    ) -> None:
        from importlib.metadata import version as pkg_version
        from pathlib import Path

        # NOTE: prompt-toolkit's renderer treats `│` and `|` as column
        # separators, so the multi-row AXI ASCII art (used by the
        # `axi --help` Rich banner) is shredded into detached vertical
        # bars when embedded here.  Use a tiny, vertical-bar-free
        # micro-mascot instead — eye binoculars + label, two lines.
        # Art in a fixed-width left column, text beside it — the shape a
        # terminal header wants. Stacking the art above the text left three
        # different indents on four consecutive lines and no column for the
        # eye to follow. _ART_COL is the visible width of the widest art row
        # plus the gutter; every text line starts there, including ones with
        # no art beside them.

        # Version
        try:
            from axiom.infra.branding import get_branding

            ver = pkg_version(get_branding().package_name)
        except Exception:
            ver = "dev"

        # Project path
        cwd = Path.cwd()

        # Brand-neutral banner line — a consumer layer overlays its own
        # branding via get_branding() when installed; vanilla Axiom
        # renders as the platform.
        # Read each field independently. Wrapping the whole block in one
        # `except` meant a single missing attribute — an older BrandingConfig,
        # a consumer registering a partial one — silently reverted EVERY field
        # to Axiom, so a branded product would introduce itself as the platform
        # and nothing would say why.
        try:
            _b = get_branding()
        except Exception:
            _b = None
        _prod = getattr(_b, "product_name", None) or "Axiom"
        _cli = getattr(_b, "cli_name", None) or "axi"
        _mascot = getattr(_b, "mascot_name", None) or "Axi"
        _art = getattr(_b, "mascot_art", None) or "(◉)─(◉)"

        # The placard names the agent the operator actually launched. It used
        # to read the platform's own name unconditionally, so a distribution
        # introduced itself with the platform's persona while the prompt said
        # otherwise — two robots on one screen and no way to tell which one
        # was answering. The branding registry has carried `mascot_name` all
        # along, and a consumer layer registers its own. Centred under the
        # eyes so the placard stays with the face whatever its length.
        # Title case, as the registry spells it: "Axi", "Neut". Not AXI —
        # the placard names a character, and the all-caps form is the agent
        # persona used in prose, which is a different thing wearing the same
        # letters.
        art_rows = [_art, _mascot.center(len(_art)).rstrip()]

        # The right-hand column. "· AXI" is gone from the version line: the
        # mascot is already sitting next to it saying so.
        text_rows = [f"{_cli} v{ver} · {_prod}", str(cwd)]
        # Where this session answers from, before anything else it says.
        from .start_context import sources_banner_line

        banner = sources_banner_line()
        if banner:
            text_rows.append(banner)
        # The welcome named no model at all. Say which one, where it runs,
        # what else the product says this session is connected to, and how
        # to change it — a default nobody is told about is never corrected.
        if gateway is not None:
            try:
                from .start_context import start_context_lines

                text_rows.extend(
                    start_context_lines(
                        predicted_provider(gateway),
                        model_override=getattr(gateway, "_model_override", None),
                    )
                )
            except Exception:  # noqa: BLE001 - the welcome must always draw
                pass
        if workspace_context:
            from .workspace import workspace_summary_line

            summary = workspace_summary_line(workspace_context)
            if summary:
                text_rows.append(summary)

        art_width = max(len(row) for row in art_rows)
        lines = []
        for index in range(max(len(art_rows), len(text_rows))):
            art = art_rows[index] if index < len(art_rows) else ""
            text = text_rows[index] if index < len(text_rows) else ""
            lines.append(f"  {art.ljust(art_width)}   {text}".rstrip() + "\n")

        lines.append("\n  Type /help for commands, ctrl+d to exit.\n\n")

        self._tui._append_output("".join(lines))

    def render_tool_start(self, name: str, params: dict[str, Any]) -> None:
        self._tui._start_spinner(f"Running {name}")

    def render_tool_result(
        self,
        name: str,
        result: dict[str, Any],
        elapsed: float,
    ) -> None:
        self._tui._stop_spinner()
        if "error" in result:
            self._tui._append_output(
                f"  x {name} failed ({elapsed:.1f}s): {result['error']}\n",
            )
        else:
            self._tui._append_output(f"  v {name} ({elapsed:.1f}s)\n")
            # A table is the answer, not evidence for one. Everything else
            # stays compact and the agent narrates it; a rendered view is
            # shown, because an agent re-describing twenty rows in prose is
            # strictly worse than the rows.
            from .providers.base import tool_result_view

            view = tool_result_view(result)
            if view:
                self._tui._append_output(view.rstrip("\n") + "\n")

    def render_approval_prompt(self, action: Action) -> str:
        verb = getattr(action.category, "value", str(action.category)).lower()
        title = f"Approve {verb}"
        fill = max(0, 30 - len(title) - 5)
        top = f"┌─ {title} {'─' * fill}┐"
        bot = f"└{'─' * 28}┘"
        text = (
            f"\n  {top}\n"
            f"  │ {action.name}: {_format_params(action.params)}\n"
            f"  {bot}\n"
            f"  {approval_legend()}\n\n"
        )
        self._tui._append_output(text)

        req = _ApprovalRequest(action=action)
        with self._tui._output_lock:  # T2.7 — protect _approval_pending write
            self._tui._approval_pending = req
        self._tui._app.invalidate()

        # Block agent thread until user responds (outside the lock to avoid deadlock)
        req.event.wait()
        return req.choice

    def render_action_result(self, action: Action) -> None:
        from axiom.infra.orchestrator.actions import ActionStatus

        if action.status == ActionStatus.COMPLETED:
            result = action.result or {}
            if "error" in result:
                self._tui._append_output(f"  x {result['error']}\n")
            else:
                for k, v in result.items():
                    self._tui._append_output(f"  {k}: {v}\n")
        elif action.status == ActionStatus.REJECTED:
            self._tui._append_output(f"  [skipped] {action.name}\n")
        elif action.status == ActionStatus.FAILED:
            self._tui._append_output(f"  [failed] {action.error}\n")

    def render_status(
        self,
        model: str,
        tokens_in: int,
        tokens_out: int,
        cost: float,
        tier: str | None = None,
        where: dict | None = None,
    ) -> None:
        # The model/token status is handled in _run_agent_turn (printing it here too would double it). The
        # origin stamp is new and lives only here: where the answer came from and where retrieval did.
        if where:
            from .where import stamp_from_dict

            self._tui._append_output(f"  ↳ {stamp_from_dict(where)}\n")

    def render_thinking(self, text: str, collapsed: bool = True) -> None:
        if not text:
            return
        lines = text.splitlines()
        if collapsed and len(lines) > 3:
            display = lines[:3] + [f"... ({len(lines) - 3} more lines)"]
        else:
            display = lines
        for line in display:
            self._tui._append_output(f"  [thinking] {line}\n")

    def render_message(self, role: str, content: str) -> None:
        if role == "assistant" and content:
            self._tui._append_output(f"{content}\n")
        elif role == "system" and content:
            self._tui._append_output(f"  [system] {content}\n")

    def render_citations(self, chunks: Sequence[Any]) -> None:
        """A Sources list under the answer; nothing when ungrounded."""
        entries = citation_entries(chunks)
        if not entries:
            return
        self._tui._append_output("\n  Sources:\n")
        for e in entries:
            self._tui._append_output(f"  [{e['key']}] {e['title']}  {e['path']}\n")
        self._tui._append_output("\n")

    def render_session_list(self, sessions: list[dict[str, Any]]) -> None:
        if not sessions:
            self._tui._append_output("  No saved sessions.\n")
            return
        self._tui._append_output("\n  Saved sessions:\n")
        for s in sessions:
            sid = s.get("id", "?")
            msgs = s.get("messages", 0)
            updated = s.get("updated", "")
            self._tui._append_output(
                f"  {sid}  {msgs} messages  {updated}\n",
            )
        self._tui._append_output("\n")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _format_params(params: dict[str, Any]) -> str:
    if not params:
        return "(no parameters)"
    return "  |  ".join(f"{k}={v}" for k, v in params.items())
