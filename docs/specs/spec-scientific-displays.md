# Spec — Scientific Displays

**Status:** Draft (design)
**Owner:** Ben Booth (B-Tree Labs)
**Created:** 2026-05-01
**Last updated:** 2026-12-16
**PRD:** `docs/prds/prd-scientific-displays.md`
**ADR:** `docs/adrs/adr-039-scientific-displays.md`, `docs/adrs/adr-184-scientific-displays-decide-equivalence-and-own-math-output.md`

**Related specs:** [spec-comments.md](spec-comments.md), `spec-aeos-0.1.md`, `spec-model-routing.md`, `spec-event-bus.md`, `spec-extension-layout.md`, `spec-brand-identity.md`, `spec-classification-boundary.md`.

**Amended 2026-10-31 (chart frame, proposed):** new §9c (frame, ChartContext, engine adapter contract, conformance tests). Requirements: [prd-chart-surface.md](../prds/prd-chart-surface.md) Part II.

**Amended 2026-10-06 (ADR-184):** §3.1 (API additions), §4.1 (manifest additions), §5.4 (LaTeX parse backend), §6c (math output formatting), §7.5 (equivalence).

---

## 1. Goals (recap)

Three pillars, one closed loop:

1. **Math rendering with character precision.** LaTeX/AsciiMath/Unicode-quick-codes → a typeset surface that adapts to terminal capability, never improvises.
2. **Deterministic computation.** SymPy + NumPy + SciPy + mpmath in a sandboxed subprocess; long jobs back-grounded; very long jobs federation-routed to capable peers.
3. **Auto-selected, themed charts.** Data-shape sniff + chat-context override; matplotlib + Axiom theme; SVG + PNG dual output; one-keystroke peer-shareable signed artifact.

The asymmetric edge is the *closed loop*: model proposes → SymPy verifies → result is provenance-tracked → figure is signed → package flows through federation. Section 11 anchors the spec around that loop.

## 2. Module Layout

Per AEOS §5.1.1 (built-in flat layout) and §5.4 (purpose-named, no type suffix):

```
src/axiom/extensions/builtins/scidisplay/
├── __init__.py                          # __all__ enumerates the public surface
├── axiom-extension.toml                 # AEOS manifest with builtin = true
├── agents/
│   └── (none in v0.1; future: SCI-E for chart-suggestion learned policy)
├── tools/
│   ├── render_math/                     # tool: latex/asciimath -> rendered output
│   ├── compute/                         # tool: deterministic SymPy/NumPy executor
│   └── render_chart/                    # tool: data + intent -> themed figure
├── commands/
│   ├── math/                            # axi sci math <subcommands>
│   ├── compute/                         # axi sci compute <subcommands>
│   └── chart/                           # axi sci chart <subcommands>
├── services/
│   └── share_resolver/                  # long-running: resolves short-URL -> artifact
├── adapters/
│   ├── share_local/                     # filesystem backend
│   ├── share_s3/                        # S3 backend (also SeaweedFS via S3 API)
│   └── share_federation/                # signed federation-hosted backend
├── hooks/
│   └── on_chat_message.py               # detects $...$ / ```math / ```chart blocks
├── skills/
│   └── (none in v0.1; charts intentionally rule-based, not skill-driven)
├── tests/
│   ├── unit_tests/test_standard.py
│   ├── unit_tests/test_render_math.py
│   ├── unit_tests/test_compute_kernel.py
│   ├── unit_tests/test_chart_selector.py
│   ├── integration_tests/test_chat_inline_render.py
│   ├── integration_tests/test_federation_share.py
│   └── fixtures/equations/, fixtures/datasets/, fixtures/snapshots/
└── docs/
    ├── overview.md
    └── decisions/adr-001-quick-code-table.md
```

A subset of rendering primitives that other capabilities will reuse (e.g. a future report-generation extension) lives one level up at `src/axiom/infra/sci_render/`:

```
src/axiom/infra/sci_render/
├── __init__.py
├── capability.py       # terminal-image-protocol probe, font availability
├── theme.py            # the canonical Axiom matplotlib theme
├── unicode_math.py     # quick-code expansion, supplemental-operator helpers
└── png_inline.py       # iTerm2/Kitty/WezTerm/Ghostty inline image protocols
```

The split rule: anything domain-neutral and reusable by non-`scidisplay` consumers (a future report generator, a future evals dashboard) lives in `infra/sci_render/`. Anything that is the user-facing scientific-display experience stays inside the extension. This mirrors the way `axiom.identity` is shared infra and `axiom.extensions.builtins.federation` is the user-facing extension.

## 3. Public API Surface

The extension's `__init__.py` declares `__all__` enumerating every symbol other extensions may import. Everything else is private.

```python
# scidisplay/__init__.py
from scidisplay.tools.render_math import render_math, MathRender
from scidisplay.tools.compute import compute, ComputationResult, ComputationError
from scidisplay.tools.render_chart import render_chart, ChartRender, ChartIntent
from scidisplay.adapters.share_federation import SharedArtifact, share

__all__ = [
    "render_math", "MathRender",
    "compute", "ComputationResult", "ComputationError",
    "render_chart", "ChartRender", "ChartIntent",
    "share", "SharedArtifact",
]
```

Type sketches (full pydantic models live in code; this spec is the contract):

```python
@dataclass(frozen=True)
class MathRender:
    source: str                          # original LaTeX or AsciiMath
    source_lang: Literal["latex", "asciimath", "unicode_quickcode"]
    sympy_ast: Optional[sympy.Expr]      # None if parse failed
    rendered_paths: dict[str, Path]      # {"png": ..., "svg": ..., "unicode": stringpath}
    capability: TerminalCapability
    provenance: ProvenanceReceipt        # (T, U, A, R) tuple, signed in Phase B+

@dataclass(frozen=True)
class ComputationResult:
    input_render: MathRender
    mode: Literal["symbolic", "numeric", "arbitrary"]
    result_ast: sympy.Expr
    result_render: MathRender            # the answer, also typeset
    latex_proof: str                     # the closed-form steps if symbolic
    elapsed_ms: int
    executed_on: NodeId                  # local node, or federation peer
    provenance: ProvenanceReceipt

@dataclass(frozen=True)
class ChartIntent:
    asked_for: Optional[str]             # "trend over time", "distribution", ...
    data_shape: DataShape                # output of the sniffer
    overrides: dict[str, Any]            # from per-domain policy file

@dataclass(frozen=True)
class ChartRender:
    chart_type: ChartType                # the selected type
    rule_fired: str                      # which selector rule chose it (for transparency)
    paths: dict[str, Path]               # {"svg": ..., "png": ...}
    capability: TerminalCapability
    reproduction_recipe: ReproductionRecipe
    provenance: ProvenanceReceipt

@dataclass(frozen=True)
class SharedArtifact:
    artifact_id: str                     # short ID, e.g. "k7q2x"
    axiom_uri: str                       # axiom://figure/<short-id>
    public_url: Optional[str]            # https://<peer>/sci/<short-id> when http surface up
    backend: Literal["local", "s3", "seaweedfs", "federation"]
    signature: bytes
    cohort_scope: list[CohortId]
    expires_at: Optional[datetime]
```

### 3.1 Additions (ADR-184)

```python
class Verdict(str, Enum):
    EQUIVALENT = "equivalent"
    NOT_EQUIVALENT = "not_equivalent"
    INDETERMINATE = "indeterminate"

@dataclass(frozen=True)
class EquivalenceVerdict:
    verdict: Verdict
    reason: Optional[str]                # required when INDETERMINATE; informative otherwise
    method: Literal["symbolic", "numeric", "units", "none"]   # the stage that decided
    witness: Optional[dict[str, float]]  # for NOT_EQUIVALENT: an assignment where the sides differ
    provenance: ProvenanceReceipt        # hash of (a, b, table, seed, verdict)

    def __bool__(self) -> bool:          # three values: refuse to be coerced into two
        raise TypeError("an EquivalenceVerdict has three values; compare .verdict explicitly")

@dataclass(frozen=True)
class SymbolTable:
    constants: Mapping[str, str]         # notation -> meaning, e.g. "e" -> Euler's constant
    symbols: Mapping[str, SymbolSpec]    # per-symbol assumptions (real, positive) and sampling domain
    units: Mapping[str, str]             # unit tokens, including markers written with a currency sign
    subscripts: Mapping[str, str]        # multi-letter subscripts, e.g. "eff"

@dataclass(frozen=True)
class LintFinding:
    kind: Literal["unbalanced", "unparseable", "unknown_symbol", "ambiguous_delimiter"]
    span: tuple[int, int]
    message: str
    snippet: str

@dataclass(frozen=True)
class FormattedMath:
    text: str                            # canonical delimiters, recognized spans rendered or marked
    plain: str                           # the plain-text twin
    spans: list[MathSpan]
    surface: str
    findings: list[LintFinding]

def equivalent(a: str, b: str, *, table: SymbolTable | None = None, tolerance: float = 1e-9,
               domain: Mapping[str, tuple[float, float]] | None = None, samples: int = 24,
               seed: int = 0, timeout_s: float = 5.0) -> EquivalenceVerdict: ...
def lint_math(text: str, *, table: SymbolTable | None = None) -> list[LintFinding]: ...
def format_math(text: str, *, surface: Literal["terminal", "image", "web", "pdf", "plain"]) -> FormattedMath: ...
```

`__all__` gains `Verdict`, `EquivalenceVerdict`, `SymbolTable`, `LintFinding`, `FormattedMath`, `equivalent`, `lint_math`, `format_math`. All three functions are skill functions (ADR-056); the CLI and MCP surfaces are projections of them.

## 4. Manifest

```toml
# src/axiom/extensions/builtins/scidisplay/axiom-extension.toml

[extension]
name = "scidisplay"
version = "0.1.0"
description = "Scientific Displays — math, deterministic computation, auto-charts, signed federation-shareable artifacts"
owner = "b-tree-labs"
license = "Apache-2.0"
aeos_version = "0.1.0"
classification_ceiling = "controlled"          # supports CUI; per-tenant policy may raise to restricted
trust_profile = "standard"
builtin = true

[extension.compatibility]
mcp = ">= 2025-11"
a2a = ">= 0.3"
python = ">= 3.11"
axiom = ">= 0.11, < 0.13"
platforms = ["linux", "darwin", "windows"]

[[extension.provides]]
kind = "tool"
name = "render_math"
entry = "axiom.extensions.builtins.scidisplay.tools.render_math:render_math"
description = "Typeset LaTeX/AsciiMath; capability-aware output (PNG/SVG/Unicode/MathJax)"
idempotent = true
side_effects = "none"

[[extension.provides]]
kind = "tool"
name = "compute"
entry = "axiom.extensions.builtins.scidisplay.tools.compute:compute"
description = "Deterministic symbolic/numeric/arbitrary-precision computation; sandboxed; backgroundable; federation-routable"
idempotent = true
side_effects = "subprocess"

[[extension.provides]]
kind = "tool"
name = "render_chart"
entry = "axiom.extensions.builtins.scidisplay.tools.render_chart:render_chart"
description = "Auto-select chart type from data shape + intent; render in Axiom theme"
idempotent = true
side_effects = "none"

[[extension.provides]]
kind = "cmd"
noun = "sci"
entry = "axiom.extensions.builtins.scidisplay.commands:cli"
description = "Scientific displays CLI"
subcommands = ["math", "compute", "chart", "share"]

[[extension.provides]]
kind = "service"
name = "share_resolver"
entry = "axiom.extensions.builtins.scidisplay.services.share_resolver:Service"
description = "Resolves axiom://figure/<id> to the underlying signed artifact"
ports = []
deployment_profile = "edge|workstation|server|platform"

[[extension.provides]]
kind = "adapter"
integration = "share_federation"
entry = "axiom.extensions.builtins.scidisplay.adapters.share_federation:FederationShareAdapter"
auth_methods = ["axiom_node_signature"]
capabilities = ["publish", "resolve", "revoke"]

[[extension.provides]]
kind = "hook"
events = ["chat.message.pre_render"]
entry = "axiom.extensions.builtins.scidisplay.hooks.on_chat_message:detect_scientific_blocks"
priority = 200
fail_mode = "warn"

[[extension.consumes]]
kind = "core"
package = "axiom"
version = ">= 0.11, < 0.13"

[extension.federation]
shareable = true
requires_attestation = false        # raised in Phase D for Gold conformance
quarantine_recoverable = true

[extension.signing]
required = true
methods = ["sigstore"]
publisher_identity = "b-tree-labs"

[extension.testing]
standard_tests = ["unit", "integration"]
test_base_class = "axiom_tests.unit_tests.ExtensionStandardTests"
minimum_coverage = 85
```

No new manifest schema fields are required; AEOS 0.1 is sufficient.

### 4.1 Manifest additions (ADR-184)

```toml
[[extension.provides]]
kind = "tool"
name = "axiom_compute__equivalent"
entry = "axiom.extensions.builtins.scidisplay.equivalence:equivalent_tool"
description = "Decide whether two expressions are equivalent; a three-valued verdict with a named reason"
idempotent = true
side_effects = "none"

[[extension.provides]]
kind = "skill"
name = "scidisplay.lint_math"
entry = "axiom.extensions.builtins.scidisplay.skills.lint_math:lint_math"
description = "Find math problems in prose, with positions"

[[extension.provides]]
kind = "skill"
name = "scidisplay.format_math"
entry = "axiom.extensions.builtins.scidisplay.skills.format_math:format_math"
description = "Normalize math delimiters and render per surface; returns a plain-text twin"
```

and in `pyproject.toml` the optional extra that makes symbolic verification real:

```toml
[project.optional-dependencies]
math = ["sympy>=1.13", "antlr4-python3-runtime==4.11.*"]   # BSD-3 runtime; see §5.4
```

## 5. Math Input Pipeline

```mermaid
flowchart TB
    subgraph IN[Input modalities]
        A["LaTeX inline $...$ or block math fence"]
        B["AsciiMath block asciimath fence"]
        C["Unicode quick-codes inline \alpha"]
        D["/math slash command — multi-line editor with live preview"]
    end

    subgraph PARSE[Parse & normalize]
        E[Quick-code expander unicode_math.py]
        F[LaTeX parser sympy.parsing.latex.parse_latex]
        G[AsciiMath parser asciimath2tex shim]
        H[Common AST sympy.Expr]
    end

    subgraph CAP[Capability detection]
        I[Terminal probe — image protocol kitty iTerm WezTerm Ghostty Sixel]
        J[Font availability — STIX, Latin Modern Math]
        K[Surface — chat-tui browser plain-pty]
    end

    subgraph RENDER[Render path]
        L[Image-protocol-capable PNG/SVG via matplotlib mathtext + STIX]
        M[Plain-pty — sympy.printing.pretty Unicode multi-line]
        N[Browser — MathJax 4 inline]
    end

    subgraph PROV[Provenance]
        O[ProvenanceReceipt T,U,A,R signed Phase B+]
    end

    A --> E
    B --> G
    C --> E
    D --> E
    E --> F
    F --> H
    G --> H
    H --> CAP
    CAP --> I
    CAP --> J
    CAP --> K
    I --> L
    K --> M
    K --> N
    L --> O
    M --> O
    N --> O

    style IN fill:#2e2e2e,color:#f4f1ec
    style PARSE fill:#1a3b5c,color:#f4f1ec
    style CAP fill:#5c4a1a,color:#f4f1ec
    style RENDER fill:#1a5c3b,color:#f4f1ec
    style PROV fill:#BF5700,color:#f4f1ec
    style A fill:#3d3d3d,color:#f4f1ec
    style B fill:#3d3d3d,color:#f4f1ec
    style C fill:#3d3d3d,color:#f4f1ec
    style D fill:#3d3d3d,color:#f4f1ec
    style E fill:#2a4a6c,color:#f4f1ec
    style F fill:#2a4a6c,color:#f4f1ec
    style G fill:#2a4a6c,color:#f4f1ec
    style H fill:#2a4a6c,color:#f4f1ec
    style I fill:#6c5a2a,color:#f4f1ec
    style J fill:#6c5a2a,color:#f4f1ec
    style K fill:#6c5a2a,color:#f4f1ec
    style L fill:#2a6c4a,color:#f4f1ec
    style M fill:#2a6c4a,color:#f4f1ec
    style N fill:#2a6c4a,color:#f4f1ec
    style O fill:#d96a14,color:#f4f1ec
```

### 5.1 Quick-code expansion table (excerpt)

The full table ships as `unicode_math.py:QUICK_CODES`. It is deterministic, ordered, and matched left-to-right with longest-match-first to avoid `\alpha` shadowing `\al`. Excerpt:

| Code | Char | Code | Char | Code | Char |
|---|---|---|---|---|---|
| `\alpha` | α | `\Alpha` | Α | `\beta` | β |
| `\gamma` | γ | `\Gamma` | Γ | `\delta` | δ |
| `\epsilon` | ε | `\theta` | θ | `\lambda` | λ |
| `\mu` | μ | `\nu` | ν | `\pi` | π |
| `\sigma` | σ | `\Sigma` | Σ | `\phi` | φ |
| `\omega` | ω | `\Omega` | Ω | `\infty` | ∞ |
| `\sum` | ∑ | `\prod` | ∏ | `\int` | ∫ |
| `\partial` | ∂ | `\nabla` | ∇ | `\sqrt` | √ |
| `\le` | ≤ | `\ge` | ≥ | `\ne` | ≠ |
| `\approx` | ≈ | `\equiv` | ≡ | `\propto` | ∝ |
| `\to` | → | `\implies` | ⇒ | `\iff` | ⇔ |
| `\in` | ∈ | `\subset` | ⊂ | `\supset` | ⊃ |
| `\cup` | ∪ | `\cap` | ∩ | `\emptyset` | ∅ |
| `\R` | ℝ | `\Z` | ℤ | `\C` | ℂ |
| `\bbN` | ℕ | `\bbQ` | ℚ | `\bbH` | ℍ |

### 5.2 Unicode coverage by terminal

The plain-terminal fallback uses `sympy.printing.pretty` which leans on these Unicode blocks:

| Block | Range | Examples | Terminal/font support notes |
|---|---|---|---|
| Mathematical Operators | U+2200–U+22FF | ∀ ∃ ∈ ∇ ∂ ∑ ∏ ∫ ∮ | Universally rendered in any modern monospace font (Menlo, JetBrains Mono, Cascadia, DejaVu Sans Mono). |
| Supplemental Mathematical Operators | U+2A00–U+2AFF | ⨀ ⨁ ⨂ ⨄ ⨅ ⨆ ⨉ ⨊ | Hit-or-miss in default macOS/Linux monospace; STIX Two Math or Cambria Math fills gaps. Detect via fontconfig and warn. |
| Mathematical Alphanumeric Symbols | U+1D400–U+1D7FF | 𝐀 𝐚 𝓐 𝔄 𝕬 ℝ ℂ ℕ | Requires plane-1 font support; **fails on default Windows cmd.exe and tmux-over-ssh with stripped UTF-8.** Detect via codepage probe + control-sequence query; if absent, downgrade `\R → R` (ASCII proxy with a one-time advisory line). |
| Combining marks for accents | U+0300–U+036F | x̄ ẋ θ̂ | Most monospace fonts compose correctly; iTerm2 + WezTerm + Kitty + Ghostty all OK. xterm without antialiasing renders combining marks offset; we ship a snapshot test for this. |
| Arrows | U+2190–U+21FF, U+2900–U+297F | → ⇒ ⇔ ↦ ⟶ ⟹ | Universally good. |

The terminal capability probe records exactly which blocks render correctly and degrades the typesetter's character set per session.

### 5.3 `/math` slash command grammar

```
/math                         # opens multi-line editor; live preview every keystroke pause >= 200ms
/math <one-line LaTeX>        # immediate render (no editor)
/math --asciimath             # opens editor in AsciiMath mode
/math --pretty                # forces Unicode pretty-print path even on image-capable terminal
/math --no-compute            # render only, skip the compute pass
/math --mode=symbolic|numeric|arbitrary    # default symbolic
```

The editor surface re-uses the existing chat fullscreen TUI primitives (`chat/fullscreen.py`); it is a modal layer, not a separate program.

### 5.4 LaTeX parse backend and dependency (ADR-184 D2)

SymPy's LaTeX parser has two backends, and the default one needs a package SymPy does not install. Measured on six representative equations (a ratio, a rational expression with Greek symbols, a first-order differential equation, an exponential decay law, an indexed sum, a symbol subscripted with a currency sign):

| Environment | Parsed | Notes |
|---|---|---|
| Default (no `antlr4` runtime) | 0 of 6 | `parse_to_sympy` returned `None`; rendering still worked; nothing said verification was not happening |
| ANTLR backend, `antlr4-python3-runtime==4.11.*` | 5 of 6 | The currency-subscript symbol fails; Euler's constant `e` becomes an ordinary symbol |
| Lark backend | 2 of 6 | Rejected: fails on backslash-prefixed Greek letters and indexed sums |

The decision is the ANTLR backend with the runtime pinned, shipped as the `math` extra (which also declares SymPy itself, which was previously not declared anywhere). Parsing returns an explicit result:

```python
@dataclass(frozen=True)
class ParseResult:
    expr: Optional[sympy.Basic]
    status: Literal["ok", "unavailable", "unparseable"]
    reason: Optional[str]               # install hint when unavailable; the parser's message otherwise
    backend: str
```

`parse_to_sympy` stays for compatibility and still returns `Optional`, but logs a one-time warning with the install hint when the backend is unavailable. New callers use the checked form. The notation the parser mishandles (named constants, unit tokens, multi-letter subscripts) is resolved *before* parsing through the caller's `SymbolTable` (§7.5), never guessed.

**Enforcement.** The test job installs the `math` extra and runs a curated corpus through the parser (M17). A negative control removes the runtime from the environment and asserts the result is `unavailable`, not `None` and not an exception, so the silent failure cannot return unnoticed.

## 6. Math Rendering Pipeline

### 6.1 Capability detection

Implemented in `infra/sci_render/capability.py`:

```python
@dataclass(frozen=True)
class TerminalCapability:
    image_protocol: Literal["iterm2", "kitty", "wezterm", "ghostty", "sixel", "none"]
    plane1_unicode: bool             # U+1D400 range renders
    supplemental_ops: bool           # U+2A00 range renders
    combining_marks: bool
    width: int                       # columns
    height: int                      # rows
    pixel_width: Optional[int]
    pixel_height: Optional[int]
    over_ssh: bool
    in_tmux: bool
    color_depth: Literal["mono", "16", "256", "truecolor"]
    can_open_files: bool             # darwin `open`, linux `xdg-open` available
```

Probes are run once per chat session and cached. Results are observable via `axi sci diag`.

### 6.2 SVG/PNG generation

Path A (image-capable terminal):
1. SymPy AST → matplotlib mathtext via `matplotlib.mathtext.MathTextParser('agg')`.
2. Render to a tight-bbox PNG at 2× DPI, transparent background.
3. SVG fallback if vector inline is requested (`/math --svg`); rendered via matplotlib SVG backend, embedded as inline image in image-protocol-capable terminals that support it (Kitty does; iTerm2 prefers PNG).
4. Inline-display via the appropriate escape sequence (`infra/sci_render/png_inline.py`).
5. Cache by digest of normalized AST → identical equations re-displayed are zero-cost.

Path B (plain pty):
1. SymPy AST → `sympy.printing.pretty.pretty(expr, use_unicode=True, num_columns=cap.width)`.
2. Emit the multi-line block inline.
3. If `cap.plane1_unicode` is False, the printer pre-substitutes plane-1 chars to safe ASCII proxies (with a single-line advisory the first time it happens per session).

Path C (browser, post-Prague):
1. SymPy → LaTeX (`sympy.printing.latex.latex`).
2. Render via MathJax 4 (`tex-svg` build) on the client.
3. Chrome the figure with the same provenance footer as the terminal paths.

### 6.3 Fonts

- Primary: STIX Two Math (Apache 2.0; bundled).
- Fallback: matplotlib's default `dejavusans` mathtext (always available).
- Detection: matplotlib's font cache + a one-time bundled-STIX install at extension first-run.

### 6.4 Mirroring the Mermaid pattern

The on-disk rendering pattern follows `chat/fullscreen.py:615–730` exactly:

```
- Cache by content digest (digest = fingerprint(normalized_input, length=MEDIUM))
- Skip re-render if output exists (cache hit by file existence)
- subprocess.run with explicit timeout (15s; matches Mermaid)
- Capture stdout/stderr; never raise from the renderer
- Placeholder line for the chat surface: "  ▸ Equation rendered → <path>"
- Open-file helper: darwin `open`, linux `xdg-open`
```

This keeps two independently-evolving systems (math, Mermaid) on the same surface contract; chat compositor only needs one display protocol.

## 6b. Code Rendering Pipeline

Code rendering is a Pillar 1 capability alongside math: the harness should produce code displays better than any other terminal-based agentic harness. The pipeline is deliberately staged so Pygments-default ships in Phase A and the tree-sitter semantic upgrade lands in Phase B without breaking the surface contract.

### 6b.1 Detection + lexer selection

Implemented in `infra/sci_render/code.py`:

```python
@dataclass(frozen=True)
class CodeBlock:
    body: str
    language: str | None        # explicit hint from fence info-string or path
    path_hint: str | None       # filename hint when emitted as part of a write_file action
    diff_against: Path | None   # set by the chat surface when the block represents an edit
```

Lexer-selection priority:

1. Explicit fence info-string (` ```python `, ` ```ts `, etc.) — wins.
2. Path-hint extension when the block came from a `write_file` action — `agent.py` → Python.
3. Pygments built-in `guess_lexer` over the body — fallback.
4. Plain text — final fallback when guess confidence is below threshold (Pygments returns `TextLexer` and we keep it; no false-positive coloring).

### 6b.2 Render path: Pygments default (Phase A) → tree-sitter semantic (Phase B)

Phase A uses Rich's `Syntax` widget on top of Pygments lexers, with the Axiom-themed style class (see §6b.3). True-color terminals get the full palette; ANSI-256 terminals get a downsampled palette curated to keep the same visual identity (no surprise color-swap on degraded terminals).

Phase B introduces a tree-sitter render path for the top-20 language list. Detection is per-block: if a tree-sitter grammar is installed for the detected language, the semantic path runs; otherwise the Pygments path renders the block. This means the surface contract never breaks — a user installing tree-sitter grammars sees an upgraded render with no API change.

The semantic improvements observable to a reader:

- **Variable-vs-definition distinction** — `x` on declaration colored differently from `x` on reference.
- **Scope-aware coloring** — module-level vs function-local highlighted distinctly when the language has lexical scope.
- **Type-annotation dimming** — `x: int` dims the `: int` to a secondary token color.
- **Decorator + magic-method slots** — `@dataclass`, `__init__` get their own visual slot; never accidentally collide with the keyword color.
- **Builtin-shadowing alert** — `id =`, `type =`, `list =` get a faint underline to flag builtin shadowing (deterministic; nothing to do with the LLM).

Tests assert that the upgrade-path is non-breaking: a fixture corpus of 100 code blocks renders identically in shape (same line count, same gutter width) under both render paths; only token colors differ.

### 6b.3 Themes

Three themes ship in Phase A as Pygments style classes registered via the `axiom-scidisplay` extension's `entry_points` group `pygments.styles`:

| Theme name | Background | Default text | Accent | Use case |
|---|---|---|---|---|
| `axiom-dark` (default) | `#2e2e2e` graphite | `#f4f1ec` off-white | `#BF5700` UT burnt-orange | Standard chat terminal |
| `axiom-light` | `#f4f1ec` off-white | `#2e2e2e` graphite | `#BF5700` UT burnt-orange | Bright environments / printable |
| `axiom-high-contrast` | `#000000` true black | `#ffffff` true white | `#FF6B1A` saturated orange | Accessibility / WCAG AAA |

Token-color mapping (excerpt — full table in `infra/sci_render/code_themes.py`):

| Pygments token | axiom-dark | Notes |
|---|---|---|
| `Keyword` | `#BF5700` (accent) | Brand orange — intentional brand-anchor on language structure |
| `Name.Function` | `#7fb3d5` light blue | Calm complement to accent |
| `Name.Class` | `#dfa86a` warm tan | Lower saturation than accent so classes don't compete |
| `Literal.String` | `#a0c89a` muted sage | Strings are highly frequent — deliberately calm |
| `Literal.Number` | `#dca3c2` pink-mauve | Distinguishes numbers from strings at a glance |
| `Comment` | `#7d7d7d` mid-grey, italic | De-emphasized but readable |
| `Operator` | `#f4f1ec` (default) | Operators use default text — never accent-color (would create visual noise on math-heavy code) |
| `Token.Error` | `#ff5555` red on `#3d2020` red-bg | High contrast error band |

The themes publish as standard Pygments styles so they're portable: a user can `pip install axiom-scidisplay` and reference `axiom-dark` from `bat`, GitHub Codespaces, or any other Pygments consumer.

### 6b.4 Layout: gutter, badge, ligature advisory

```
                                              ┌─────────────┐
                                              │ python · 18 │
┌─────────────────────────────────────────────┴─────────────┘
 1  from sci_render.code import render
 2
 3  def example(x: int) -> int:
 4      """Tiny demo."""
 5      result = x * 2
 6      return result
└────────────────────────────────────────────────────────────
```

- **Gutter** — line numbers when block > 10 lines. Aligned right; subtle separator. Hidden for ≤ 10 lines (avoids visual noise on snippets).
- **Language badge** — corner pill with `<lang> · <line-count>`. Renders only on terminals that support box-drawing (vanilla cmd.exe falls back to a header line).
- **Ligature-font advisory** — first time a code block renders in a session, append a one-line tip:
  ```
   Tip: install JetBrains Mono / Fira Code / Cascadia Code for ligatures (=> != == >=).
        Hide with: /hint suppress code-font
  ```
  Suppression state lives in `$AXI_STATE_DIR/scidisplay/hints.json`. The advisory is not enforcement; we never refuse to render because the font isn't ideal.

### 6b.5 Diff-aware integration with `write_file` actions

Code blocks emitted as part of a `write_file` action are detected (the action carries `file_path` + `content`) and routed to the existing `chat/diff_render.py` path (already shipped 2026-05-01). The user sees a typed diff, not a fresh paste. The diff path inherits all of §6b's theming + lexer selection.

### 6b.6 Code-share receipts (Phase B)

`/share <code-block-ref>` produces a federation-resolvable artifact whose receipt includes:

- `language` — declared or detected
- `language_version` — pinned for reproducibility (`python>=3.11`, `node>=20`, etc.)
- `formatter_pass` — output of running the language's canonical formatter (`black`/`ruff format`/`prettier`/`gofmt`/`rustfmt`/...): pass/diff
- `linter_pass` — output of `ruff check`/`eslint`/`clippy`/`golangci-lint`/...: pass/findings
- `typecheck_pass` — when applicable (`pyright`/`tsc`/`mypy`/`tsc -strict`/...): pass/findings

These attestations sign with the producing node's keypair and resolve through the federation directory using the same `SHARED_ARTIFACT` record type as figures (per ADR-037). A peer resolving a shared code block sees the code AND the attestation badges — "linted ✓ formatted ✓ typed ✓" — independent of trusting the producer's chat-side claims.

This is the asymmetric edge for code: peers don't share linted-then-pasted code, they share *attested* code, and the attestation travels with the artifact. No other agentic harness produces signed code provenance today.

## 6c. Math Output Formatting (ADR-184 D5)

One policy for how math in prose is recognized and written out, in one place. Models write `$...$`, `$$...$$`, `\(...\)` and `\[...\]`; a `$` is also a currency sign and, in some fields, a unit. A renderer that guesses mangles one or the other.

### 6c.1 Recognition

| Form | Rule |
|---|---|
| `$$...$$`, `\[...\]` | display math |
| `\(...\)` | inline math |
| `$...$` | inline math **only under Pandoc's rule**: the opening `$` has a non-space immediately to its right; the closing `$` has a non-space immediately to its left and is **not followed by a digit** |
| `\$` | always a literal dollar sign |

| Input | Result |
|---|---|
| `costs $20 and $30` | no math: the second `$` is followed by a digit, so no span closes |
| `a loss of -$0.92 and -$1.16` | no math: same rule |
| `let $x$ be real` | math: `x` |
| `a \$5 fee` | literal text |

### 6c.2 Behavior

- **Canonical dialect.** Recognized math is normalized to `\(...\)` (inline) and `\[...\]` (display), which cannot collide with currency, before any surface renders it.
- **Text outside spans is never altered**, and the function is **idempotent**: formatting its own output changes nothing.
- **Per surface.** `terminal` renders Unicode (`sympy.printing.pretty` when parsed, the capability ladder of §6.1 otherwise); `image` produces SVG or PNG (§6.2); `web` emits the canonical delimiters for the page's typesetting library; `pdf` hands spans to the LaTeX provider (ADR-101); `plain` is the twin alone.
- **The plain-text twin is always returned.** Each span is replaced by its verified plain form (the parsed expression's string form when it parses, the source without delimiters when it does not), so text-level checks (number extraction, provenance gates, search) read stable text and never see delimiters or markup.
- **Findings, not exceptions.** Ambiguous or broken spans become `LintFinding`s (§7.5); formatting always returns text.

## 7. Deterministic Computation

### 7.1 Sandbox model

Computation runs in a subprocess (not in the chat process). The wrapper:

```python
def compute(
    input_render: MathRender,
    mode: Literal["symbolic", "numeric", "arbitrary"] = "symbolic",
    timeout_s: float = 5.0,
    memory_mb: int = 512,
    precision_dps: int = 50,             # mpmath digits when mode="arbitrary"
) -> ComputationResult: ...
```

Subprocess characteristics:

- New process group; `prctl(PR_SET_PDEATHSIG, SIGKILL)` on Linux to ensure death with parent.
- `RLIMIT_AS` and `RLIMIT_CPU` set; `RLIMIT_NOFILE` minimized.
- No inherited file descriptors; no inherited environment beyond a curated allow-list (`PATH`, `PYTHONPATH`, `LANG`).
- No network: `unshare --net` on Linux when available; on macOS, deny via `sandbox-exec` profile (Apple Seatbelt) with a deny-all `network*` rule.
- `PYTHONHASHSEED=0` for determinism.
- Input/output via pickle on a single-use pipe; never `eval` or `exec` of user-supplied code.

The kernel imports SymPy, NumPy, SciPy, mpmath at startup. Workload is one of:

- `symbolic`: `sympy.simplify`, `sympy.solve`, `sympy.integrate`, `sympy.diff`, `sympy.series`, `sympy.dsolve`, `sympy.Matrix.diagonalize`.
- `numeric`: SymPy `lambdify` → NumPy/SciPy.
- `arbitrary`: SymPy `evalf(precision_dps)` or direct mpmath.

Mode is chosen by the caller; the LLM never picks the mode autonomously without a deterministic confirm step. (See ADR-039 D2.)

### 7.2 Protocol: render → compute → re-render

```mermaid
flowchart TB
    UI[Chat input — LaTeX or AsciiMath]
    PR[Parse + render input MathRender]
    CK[Compute kernel — sandboxed subprocess]
    RR[Render result MathRender — typeset]
    PROV[ProvenanceReceipt — signed]
    OUT[Inline display: input ⊢ result + receipt]

    UI --> PR
    PR --> CK
    CK --> RR
    RR --> PROV
    PR --> PROV
    PROV --> OUT
    RR --> OUT
    PR --> OUT

    style UI fill:#2e2e2e,color:#f4f1ec
    style PR fill:#1a3b5c,color:#f4f1ec
    style CK fill:#5c1a3b,color:#f4f1ec
    style RR fill:#1a5c3b,color:#f4f1ec
    style PROV fill:#BF5700,color:#f4f1ec
    style OUT fill:#3d3d3d,color:#f4f1ec
```

The closed loop: every numerical result is keyed back to the input via the provenance receipt, so the user can always re-derive it from the displayed input alone.

### 7.3 Background-job protocol

For `mode in {numeric, arbitrary}` or when a pre-flight estimator (a cheap heuristic on input shape: matrix dimension, expression node count, dsolve order) flags `expected_runtime > 2s`:

1. Compute is dispatched to the existing background-tasks primitive coordinated through `axiom.agents.background_service` (per the Coordinator pattern in `background_service.py`). A new heartbeat-style entry `scidisplay.compute` is registered when the extension is installed.
2. The chat surface receives a `job_started` event on the event bus (subject `scidisplay.compute.job.started.<job_id>`).
3. Inline placeholder shows "[computing… cancellable with /cancel <short-id>]" with a spinner.
4. Progress events (`scidisplay.compute.job.progress.<job_id>`) update the placeholder; the kernel emits these from inside the subprocess on a 250ms cadence (or per SymPy's `progress_callback` where available).
5. On completion, a `job_completed` event carries the `ComputationResult`; the chat surface re-renders the placeholder in place with the typeset result.
6. `/cancel` sends `SIGTERM` then `SIGKILL` to the subprocess; the placeholder is replaced with a "cancelled" line.

Event subjects use NATS-shape (`scidisplay.compute.job.>`) per `spec-event-bus.md` §5.

### 7.4 Federation routing of long compute

For jobs flagged `expected_runtime > 30s`:

1. Pre-flight estimator runs (cheap heuristic; not LLM).
2. Routing layer queries the federation directory (ADR-037 `CAPABILITY` records) for visible peers within the current cohort that declare `scidisplay.compute` capability AND meet-or-exceed the data's `classification_ceiling`.
3. Peers are scored by (a) advertised compute, (b) current `LIVENESS` claim, (c) recent successful job rate, (d) network distance.
4. The user is offered the top peer by default; one keystroke confirms (or `--auto-route` skips).
5. The job submits over the existing federation A2A protocol; the result returns over the same channel signed by the executing peer.
6. Local provenance receipt records `executed_on=<peer-node-id>` with the peer's signature attached.

Routing trigger choice (pre-emptive vs post-fail-fallback) is decided in ADR-039 D4.

### 7.5 Equivalence (ADR-184 D1, D3, D4)

![From an expression pair to a verdict](../assets/scidisplay-equivalence-flow.png)

`equivalent(a, b, ...)` answers "are these the same?" with a three-valued verdict. It runs in the §7.1 sandbox subprocess, with the same limits and no `eval` of caller text.

**Procedure.**

1. **Resolve notation** through the caller's `SymbolTable`: named constants, unit tokens, multi-letter subscripts, per-symbol assumptions. Axiom's default table knows only π, Euler's constant and the standard functions.
2. **Parse** both sides (§5.4). Either side failing returns `indeterminate` naming that side. Equations (`lhs = rhs`) and expressions are compared in kind; a mixed pair is `not_equivalent` with that reason.
3. **Symbolic.** For expressions, `simplify(a - b) == 0` after canonicalization. For equations, `simplify((l1 - r1) / (l2 - r2))` is a nonzero constant (so `y = 2x` and `2x - y = 0` are equivalent, and a sign flip is accepted).
4. **Numeric spot-check**, only when the symbolic stage cannot decide. `samples` points are drawn from the stated `domain` (default: a bounded real interval per symbol, honoring each symbol's assumptions) with a fixed `seed` and `PYTHONHASHSEED=0`, avoiding points where any denominator vanishes. Fewer valid points than a floor (default 8) returns `indeterminate`. All sampled points agreeing within `tolerance` returns `equivalent` with `method="numeric"`; any disagreement returns `not_equivalent` with the point as `witness`.
5. **Units.** When both sides carry units, their dimensions are compared through the extension's units module; a dimension mismatch is `not_equivalent`, and a unit token the table does not define is `indeterminate`.

**`indeterminate` reasons** are a closed set, so a consumer can branch on them: `parser_unavailable`, `unparseable_a`, `unparseable_b`, `free_symbols_differ`, `too_few_valid_samples`, `timeout`, `unsupported_construct`, `unit_undefined`.

**Examples.**

| a | b | verdict |
|---|---|---|
| `\frac{k-1}{k}` | `1 - \frac{1}{k}` | equivalent (symbolic) |
| `N_0 e^{-\lambda t}` | `\frac{N_0}{e^{\lambda t}}` | equivalent (symbolic; needs Euler's constant from the table) |
| `\sin^2 x + \cos^2 x` | `1` | equivalent (symbolic) |
| `x` | `\lvert x \rvert` | not_equivalent, witness `x = -1` |
| `x^2 - 1` | `(x-1)(x+1)` | equivalent (symbolic) |
| a candidate that fails to parse | anything | indeterminate, `unparseable_a` |

**Receipt.** The provenance receipt hashes `(a, b, table, seed, verdict)`, so a verdict can be re-derived from its inputs. `lint_math` (ADR-184 D4) shares the parse and the table and reports positioned findings of the four kinds in §3.1, so content can be checked when it is authored.

**What the verdict is not.** SymPy cannot decide equivalence for every expression, so `indeterminate` is a normal outcome and not an error. It is also not evidence of difference: a consumer that needs a decision hands it to another grader and says so.

**Tests.** A curated pair set (M15) with a negative control that corrupts one side and must flip the verdict; an invariant test that no `equivalent` or `not_equivalent` is returned when either side failed to parse (M16); a determinism test (same inputs and seed, same verdict and witness).

## 8. Auto-Chart Selector

### 8.1 Data-shape sniffer

Input: any of `pd.DataFrame`, `pl.DataFrame`, `np.ndarray`, `list[dict]`, file path to CSV/Parquet/JSONL.

Output:

```python
@dataclass(frozen=True)
class DataShape:
    n_rows: int
    n_cols: int
    column_kinds: dict[str, Literal["numeric", "categorical", "temporal", "boolean", "ordinal", "text"]]
    series_count: int                # 1 for one column; N for wide; long-form detected separately
    long_form: bool                  # melted shape detected
    has_temporal_axis: bool
    has_grouping: bool
    cardinality_per_col: dict[str, int]
    monotonic_per_col: dict[str, bool]
```

Inference rules are deterministic. No LLM in the sniffer.

### 8.2 Decision rule table

The selector is a **rule table evaluated in declared order**. The first rule whose precondition matches wins. The fired rule is recorded in `ChartRender.rule_fired` and surfaced in the chat output (per M10 transparency requirement).

| # | Precondition | Chart type | Notes |
|---|---|---|---|
| 1 | `data_shape.has_temporal_axis AND series_count >= 1 AND all-numeric` | `line` (time-axis) | Multi-series → grouped line. |
| 2 | `intent contains {"trend over time", "evolution", "vs epoch", "vs step", "over time"}` | `line` (time-axis) | Forces line even if temporal axis isn't pure. |
| 3 | `intent contains {"distribution", "histogram", "density"}` | `histogram` | KDE overlay if `n_rows >= 200`. |
| 4 | `intent contains {"correlation", "scatter", "vs"} AND 2 numeric cols` | `scatter` | Hex-bin if `n_rows >= 5000`. |
| 5 | `2 numeric cols AND no temporal AND no obvious intent` | `scatter` | Default for numeric pairs. |
| 6 | `1 categorical AND 1 numeric, low cardinality (<= 30)` | `bar` | Sorted descending unless `intent contains "ordered"`. |
| 7 | `1 categorical AND 1 numeric, cardinality > 30` | `bar` (top-K) + `--full` flag | Avoid unreadable bar charts. |
| 8 | `2D grid (2D ndarray, no clear column kinds)` | `heatmap` | Diverging colormap if values straddle zero. |
| 9 | `intent contains {"compare", "comparison"} AND >= 2 numeric series` | `bar` (grouped) or `box` (if intent includes "spread") | Tiebreak goes to `bar`. |
| 10 | `n_cols >= 6, all numeric, no clear primary axis` | `pca → scatter` (2D) or `parallel coords` if `intent contains "across dimensions"` | High-D fallback. |
| 11 | `boolean column + numeric` | `box` per-class | Two-sample comparison shape. |
| 12 | _no rule matches_ | `table` (rendered figure of the data) | Honest non-decision; never guess. |

### 8.3 Per-domain policy override

A domain extension may ship a TOML policy file at `<extension>/scidisplay-policy.toml`:

```toml
# Example: a hypothetical materials-science domain extension's policy
[scidisplay.policy]
priority = 100              # higher overrides lower; 0 is the built-in default

[[scidisplay.policy.rule]]
match.intent = ["phase diagram"]
match.column_kinds = ["numeric", "numeric", "categorical"]
chart = "ternary"
notes = "domain convention: 3-component phase diagrams render as ternary plots"

[[scidisplay.policy.rule]]
match.intent = ["spectrum"]
match.column_kinds = ["numeric", "numeric"]
match.column_names_regex = ["wavelength|energy|wavenumber", ".*"]
chart = "line"
options.invert_x = true
options.log_y = false
```

At chart-selection time, the selector concatenates [domain policies sorted by priority desc] + [built-in rules] and walks the combined list top-to-bottom.

### 8.4 LLM tiebreak hook

When (a) no rule matches AND (b) the user provided no explicit intent string AND (c) `LLM_TIEBREAK_ENABLED` is true (default true on Workstation+; false on Edge to keep Edge fully deterministic), a `simple` tier LLM call (per ADR-035 LLM-tier policy) suggests one of the rule-table chart types from the candidate list. The selector does **not** ask the LLM to invent a chart type; only to choose from the closed set. The LLM call is logged as the rule_fired value (`"llm_tiebreak:line"`) so transparency holds.

## 9. Chart Rendering Pipeline

### 9.1 Theme

The canonical Axiom matplotlib theme (`infra/sci_render/theme.py`):

| Element | Color | Note |
|---|---|---|
| `figure.facecolor` | `#2e2e2e` | graphite |
| `axes.facecolor` | `#2e2e2e` | graphite |
| `axes.edgecolor` | `#f4f1ec` | off-white |
| `axes.labelcolor` | `#f4f1ec` | off-white |
| `axes.titlecolor` | `#f4f1ec` | off-white |
| `xtick.color` | `#f4f1ec` | |
| `ytick.color` | `#f4f1ec` | |
| `text.color` | `#f4f1ec` | |
| `grid.color` | `#4a4a4a` | subtle |
| `axes.prop_cycle` (data accent) | `["#BF5700", "#7ec4cf", "#e5c07b", "#a3be8c", "#c678dd", "#e06c75", "#5c6370"]` | UT burnt orange leads; rest are accessible-contrast accents |
| `font.family` | `["STIX Two Text", "STIX Two Math", "DejaVu Sans"]` | math co-typeset |
| `figure.dpi` | `144` | 2× standard for retina |
| `savefig.dpi` | `200` | publication-quality PNG |
| `savefig.bbox` | `tight` | |
| `savefig.transparent` | `False` (opaque graphite) | predictable on any background |
| `legend.facecolor` | `#2e2e2e` | matches |
| `legend.edgecolor` | `#f4f1ec` | |

A light-on-light variant (`theme_light()`) is provided for export to docs/papers expected on white backgrounds.

### 9.2 Render path

1. Selector picks chart type + populates an internal `RenderRequest` dataclass.
2. matplotlib draws to a `Figure` with the theme applied via `with theme.applied(): ...` context manager.
3. SVG saved first (vector, durable). PNG saved second (preview at `savefig.dpi`).
4. Reproduction recipe attached: `(data_pointer, code_snippet, mermaid_lineage)`.
5. ProvenanceReceipt issued; figure is now eligible for `/share`.

### 9.3 Inline display

Same capability detection as math (§6.1). Image protocol selection:

| Terminal | Protocol | Implementation |
|---|---|---|
| iTerm2 | `OSC 1337` (ImgCat-style) | base64-encode PNG, emit escape sequence |
| Kitty | `kitty graphics protocol` | chunked base64; png or rgba |
| WezTerm | iTerm2 OSC 1337 (compatible) | reuse iTerm2 path |
| Ghostty | iTerm2 OSC 1337 (compatible) | reuse iTerm2 path |
| Sixel-capable (e.g. mlterm, xterm-with-sixel) | Sixel | matplotlib `--backend module://matplotlib-sixel` or write directly |
| None | "Saved to <path>" line | path is clickable on terminals that link paths |

### 9.4 Reproduction recipe

Every chart carries a `reproduction_recipe.json` sidecar (and an embedded PNG metadata block):

```json
{
  "data_pointer": "axiom://memory/fragment/<fragment_id>",
  "code_snippet": "from scidisplay import render_chart\nrender_chart(data, intent='trend over time')\n",
  "mermaid_lineage": "flowchart TB\n  A[raw csv]-->B[parse]\n  B-->C[render_chart]\n",
  "axiom_version": "0.11.0",
  "scidisplay_version": "0.1.0",
  "rule_fired": "1: temporal-axis grouped line",
  "issued_at": "2026-05-01T12:00:00Z",
  "issuer_node_id": "node:axiom:..."
}
```

This is what makes shared figures reproducible by design.

## 9a. ChartSpec 2.0: every kind, native and imported (ADR-214)

One document for every chart (`unified_spec.py`), one renderer for every kind
(`chart_kinds.render_spec`), one importer for Plotly and Trame
(`plotly_import.py`), one palette registry (`palettes.py`), one marks layer
(`chart_marks.py`, used by `chart_svg.render_svg` too), and converters for the
older vocabularies (`unified_migrate.py`).

| Module | Role |
|---|---|
| `unified_spec` | schema 2.0: `validate` (every problem), `parse` (canonical), `json_schema`, `spec_id` (excludes `source`), `resolve_state`, `select_data` |
| `chart_kinds` | `render_spec(doc, state, width, height, resolve)` -> `Rendered{svg, notes, state, controls, spec_id, readout, bounds}`; a time line delegates to `render_svg` |
| `chart_marks` | bands, rules, annotations; under the data, tones as `--axk-plot-band-*` tokens |
| `palettes` | categorical (Okabe-Ito default), sequential (Cividis default; rainbows refused), diverging |
| `plotly_import` | `import_figure`, `reimport`, `import_trame`, `walk_trame_layout`, `trame_controls`, `sanitize_figure`, `theme_figure` |
| `unified_migrate` | `from_v1`, `from_catalog`, `from_saved_graph`, `migrate_saved_view` |

**Kinds.** line (time via `render_svg`; numeric or log x otherwise), area
(stacked, 100%, step curve), step, sparkline, bar (grouped, stacked, 100%,
horizontal, value labels), bullet, pie, donut, progress (one row per series),
gauge, kpi (one tile per series, with trend and delta), histogram, box,
scatter (least-squares fit), heatmap (sequential scale, colour bar, equal
aspect, cell value labels), state (held spans). `layout.panels` draws any
cartesian kind as subplots; a series on `axis: "y2"` gets a second labelled
axis.

**Controls.** Declared in the spec, bound to `frame`, `group`, `layer`,
`window` or `param`. Controls on one target share one value. A value a control
cannot take is reported in `notes`, never clamped.

**Accessibility.** Root `role="img"` with `<title>` and `<desc>`; data marks
carry `data-axk-mark`, an `aria-label` with value and unit, and a `<title>`;
up to `FOCUSABLE_MAX` (240) are focusable, beyond that one summary mark is.

**Flame graphs** (`flame_data.py`, kind `flame`). `data.tree` is a nested
`root`, `folded` stacks, or parent-id `rows`; `flame_data` reads all three into
one tree and provides `invert`, `subtree`, `search` and `layout` (sub-pixel
frames folded per parent into `(other)`). Controls: `path` bound to `zoom`
(frames and breadcrumb items carry `data-axk-control`/`data-axk-value`), `text`
bound to `search`, and `encoding`-bound `invert`/`direction`.

**3D** (`scene_data.py`; kinds `mesh3d`, `surface`, `scatter3d`, `volume`).
`data.scene` holds a `mesh`, `points`, a `grid` or a `ref`, with `scalars`,
`elements` and `length_unit`. `render_spec` returns the chrome SVG with
`data-axk-scene="x y w h"`, a static projection in `.axk-scene-fallback`, and
`Rendered.scene`: the resolved points, polygons, cell values, range, colormap
stops and camera that appkit's vtk.js view draws into the box. Encoding fields
(camera, slice_at, scalar, opacity, explode, cutaway, pick) are control
targets. Importers: Plotly 3D traces, and `import_vtk_scene` for trame-vtk
polydata.

**Colour in both themes.** `palettes.series_colour` writes a colour too dark
for the dark panel as `light-dark(#light,#dark)`; `flatten_theme` exports the
light one.

**The seamlessness test** renders an imported figure and its native twin for
every supported Plotly type and requires identical SVG and `spec_id`.

**Data by reference.** Every kind may name `data.verb` (a served verb) instead of
inline data; the renderer asks its figure source and draws whatever shape comes
back. A figure source may also answer `marks` (the data's own quality verdicts,
drawn as the neutral `hatch` mark: an x span with "—", MVP-03-A4) and `notes`
(which moment of a replay is drawn). A source that cannot answer is said in the
figure, quietly, never raised at the page. A `playback` control may declare
`loop: true` to start over at the end.

### 9a.1 The chart-kinds group (`charts.kinds_group`)

One chart of every registered kind, drawn from a site's own gold and offered to
every account as a **prebuilt group** (MVP-03-A5). Four surfaces call one skill:
`axi charts kinds-group --site <site> [--replay <day>] [--config <toml>] [--account <who>]`,
the MCP tool, chat ("show me every chart kind"), and `POST /api/v1/charts/kinds-group`.

- **Prebuilt groups are the node's, not an account's.** Registering the config is
  the whole act: `GET /api/v1/charts/groups` (`charts.prebuilt_groups`, for any
  signed-in account) answers `{"prebuilt": [group, ...]}`, the same for everyone
  who reads the same sites, and the Charts page lists them under Groups, Prebuilt, opened like any group
  (`open=<name>` or `open=<id>`). Nothing is written to any account's saved view;
  `--account` / `copy` saves a personal copy on purpose. Another registry joins
  by appending a provider to `charts.prebuilt.PROVIDERS`. Every listed group
  says `drawn`, how many charts it draws: its `graphs` less those that only keep
  a chart's place (`placeholder: true`, below). A count shown for a group (the
  Groups menu, `axi charts groups`) is `drawn`, never the length of `graphs`.

- **A group belongs to a site, and a caller is listed and drawn the groups of
  the sites they may read.** Every registry asks the one site scope
  (`charts.site_bound.reads`, over `infra.site_scope.resolve`): a signed-in
  person held to a site gets that site's groups, then the node's demo group,
  which is no site's data. A site the caller may not read has, to that caller,
  registered nothing: its groups are left out of the listing, a chart of one
  answers in the words of a site that is not registered here, and its event
  layers answer as a site with no events. The owner's grant and a caller with no
  credential (the terminal, a scheduled job) read every site. Anything kept
  across requests is kept for the node and asks the scope on each read.

- **The site supplies the choices** in a TOML document (`[kinds_group]`,
  `[sources.day|history]`, one `[kinds.<kind>]` table each: channels as
  `feed:channel` with labels, units, thresholds, states, a modelled counterpart
  and its sigma). The builder names no domain; registering the config copies it,
  with absolute paths, under `<state>/charts/kinds/<site>.json`.
- **Nothing is copied into the saved view.** Each graph's spec names
  `data.verb = charts.kinds_data {site, kind, replay}`; `charts.render` resolves it
  from gold on every draw. The group is about 15 KB whatever it draws, so it fits
  a saved view's 64 KB.
- **Gold only, three forms** (`charts/kinds_sources.py`): a gold export (window
  manifests beside Parquet gold rows, full rate with verdicts), a bucketed gold
  snapshot (no verdicts; a chart that counts them says so), or a node's data door.
  Bucketing never averages a withheld reading in; a bucket that dropped some is
  `suspect`, one with none left is held.
- **Replay.** Kinds that read one day carry a looping playback over `frames`
  steps; each step draws the day up to that moment and says which. A day is
  replayed only once `delay_hours` old (24 h for public use).
- **Honest lineage.** `catalog.origin` names the gold each chart read; a modelled
  series pairs with its measurement (MVP-03-A3); a kind with no real source is
  generated only when the config says `sample = true`, and is noted and
  originated `SAMPLE`; the renderer draws a neutral SAMPLE tag in the corner of
  any chart whose `catalog.notes` is `SAMPLE`, so the title names the chart once.
  The flame graph is the platform's own capability latency
  (`telemetry/capabilities.jsonl`).

### 9a.2 Group kind and visibility; the demo gallery

- **Every group says what it is and whether the navigation lists it:**
  `kind` is `demo`, `site` or `personal`, and `visibility` is `shown` or
  `hidden`. A hidden group is not secret: `charts.prebuilt_groups` still lists
  it, the node search (`search.engine`, chart provider) finds it by name with a
  link `#/chart?open=<id>`, and that link opens it. Only the Groups menu leaves
  it out, until a search names it. The menu has one section per kind (Mine,
  Shared, Demo) and a search box first from eight groups.
- **Written where each group lives** by `charts.group_visibility {id,
  visibility}` (CLI `axi charts group-visibility`, MCP, `POST
  /api/v1/charts/groups/visibility`): a personal group in the account's saved
  view, a site's group in its registered config (`kinds_group.visibility`).
  `axi charts groups` lists the node's groups with both fields.
- **The demo gallery** (`charts/demo.py`) is the chart-kinds group built from
  the shipped `charts/demo_gallery.toml`, kind `demo`, on every node, so a bare
  node with no site config and no gold shows every kind. It reads the `sample`
  source (`kinds_sources.SampleSource`): generated, deterministic, domain-free
  values (a level and its model, two temperatures, two positions, a flow, a
  pressure) with quality verdicts, never a store and never gold, and every chart
  carries the SAMPLE tag. It draws through the same `charts.kinds_data` verb a
  site's group does. Its one switch is the flag `charts_demo_gallery`
  (operational, default on): a product or a site turns it off and the group is
  hidden from the navigation; `charts.group_visibility` refuses the demo group
  and names the flag. A page with nothing on it opens the node's first shown
  group.
- **Colour (one system with appkit's tokens):** a single-series chart of any kind is drawn in
  `palettes.DEFAULT_SERIES`; several series take `palettes.AXIOM` in order (blue, aqua, amber,
  magenta, violet = appkit `--axk-series-1..5`, each with its selected dark step in
  `AXIOM_DARK`; validated for colour-vision separation and 3:1 in both themes; no brand orange).
  A declared or a person's preferred colour wins; an undeclared unit keeps the finding grey. A
  part-of-whole whose categories are statuses (`encoding.colour_by = "status"`) wears the status
  tones with a glyph and a word (✓ good, ? suspect, ✕ bad, — otherwise). The accent is never used
  for data. Wide kinds (heatmap, flame, 3D) carry `span = "full"` on their graph, placed after
  the others so the grid's rows fill; a heatmap hatches cells with no data; a 3D scene names its
  axes (`axes.x|y|z.title`).
- **Layout check:** `scripts/charts_demo_sheet.py` writes every demo chart on
  one page, and appkit's `tools/visual/chart-layout.mjs` measures it in light
  and dark (clipped text, overlapping labels, the tag over a label, a chart wider
  than its card).

### 9a.3 Role groups: a product's template, a site's role map (`charts.role_group`)

A **template** names roles, never channels; a product ships it in one of its
extensions at `charts/templates/<id>.toml` (`[template]` id, name, `day_picker`,
layout, `day_role`, `[template.roles]` with what each role means, and one
`[[chart]]` each: id, title, kind, `roles`, optional `estimates` and `y` axis type,
and a `recipe`). A **site config** (`[role_group]` template, site, label,
`timezone`, `kind`, `visibility`, `delay_hours`, `days_back`; `[sources.day]`;
`[roles]` mapping each role to its channels as `feed:channel` with labels, units,
`scale`, `valid_above`, `sigma`, and `short`: the name a narrow chart draws at the
end of the line, where the label does not fit; absent, one is derived that no other
series of the chart shares, and the label stays in the readout and the tooltip) fills it. `axi charts role-group --config <toml>
[--dry-run]` registers it under `<state>/charts/roles/`, and the pair becomes a
prebuilt group (the second provider in `charts.prebuilt.PROVIDERS`).
`--config-dir <folder>` registers every role-group TOML in a folder in one call
(a deploy step's form); a file that is wrong is named and fails the call, and the
others are still registered.

- **Registering reads nothing.** It checks the template and the role map
  (`role_groups.outline`) and writes the registration: no reading of the site's
  gold and no secret store, so it runs in a process that holds no credential.
  The days with readings are read when the page asks, by the node that serves
  it. `--check-source` also reads them now and says plainly when the source
  cannot be read from that process (a data door whose key the secret store will
  not give says which key and the store's own words for what it lacks); the
  registration is written either way.
- **A replay.** A chart with a time axis (`series`, `state`) declares the same
  playback control the every-kind group declares (`kinds_group.playback_control`,
  id `replay`, bound to the param `at`, 48 steps of the day, labelled with the
  site's clock): the chart is drawn up to that moment on the whole day's axis, and
  opens on the last step, the whole day. A chart that is one figure for the day
  (`total`, `peak`, `at_peak`, `median_where`) declares none.

- **A day picker.** The group carries `day_picker`, `day` (the latest day with
  readings, or the config's) and `days` (`[{date, rows}]`: the site's days with
  readings on `day_role`, counted in 10-minute buckets, each at least
  `delay_hours` old). Every chart's spec names the day in
  `data.verb.params.day` (`charts.role_data {site, template, chart, day}`); the
  page re-scopes the group by changing that one parameter in every chart.
- **The day it opens on.** A template (`[template.active_day]`) or a site
  (`[role_group.active_day]`, which wins) may state what an active day is:
  `role`, `above` (in the unit the role is drawn in) and an optional
  `for_at_least` (`"30m"`, `"2h"`, or seconds). A day is active when a channel
  of that role reads above the threshold, for that long without a break when a
  duration is given. Each of `days` then carries `active` (`[{date, rows,
  active}]`), and the group carries `default_day`: the config's day, else the
  latest active day, else the latest day with readings (also when no rule is
  stated, or the site does not map the role; `days` then carries no `active`).
  `day` is `default_day` unless a day was asked for. Activity is judged on the
  day list's own 10-minute means, in the same read of gold when the role is
  `day_role`, and kept with the list for the hour.
- **The window a day opens on.** An active day carries `span: {from, to}`: the
  start of the first to the end of the last 10-minute bucket in which the rule
  holds (two separate runs are one span), widened by `margin` each side (a
  duration in the same table; default one bucket, `"0"` for none), rounded
  outward to 5 minutes and kept inside the day. The group carries the shown
  day's span as `window` (`null` on an idle day, with no rule, or for a range)
  and the whole day as `extent: {from, to}`; all four are instants in the
  site's offset. A site table that states only `margin` widens it and keeps the
  template's rule. No read is added: it is the day list's kept read.
- **A placeholder.** `[template] unmapped = "placeholder"` keeps the place of a
  chart whose roles the site does not map (the default, `"omit"`, leaves it out
  and names it in `omitted`). Its group entry carries `placeholder: true` at its
  position in the template's order, its spec declares no control, and
  `charts.role_data` answers `{placeholder: "<sentence>"}`: the chart's `needs`,
  or "No source is mapped for: <the roles' descriptions>". `render_spec` draws
  such an answer as the title over an empty dashed frame with the sentence
  centred, and the picture says `data-placeholder="true"`; no marks, no readout.
  A chart whose `recipe` is `placeholder` is one no recipe draws yet: any
  registered `kind`, always a placeholder (or omitted). A `series` chart whose
  `estimates` role is unmapped draws the measurement with the note "<role
  description>: no source mapped".
- **A chart's size.** A template chart may state `span` (an integer from 1, or
  `"full"`) and `rows` (1 or 2); they are checked and carried as written on the
  chart's group entry for the page's grid.
- **The site's day.** A day is the site's calendar day in its `timezone`, not
  UTC's, so a run in the site's afternoon is not split at UTC midnight; series
  instants carry the site's offset, so a time axis reads the site's clock. Each
  time chart also answers `x_range` (the day's two edges): a figure source may
  name the span its time axis covers, and `render_spec` uses it when the document
  fixes no `axes.x.range`, so a day whose readings begin late still reads 00:00
  to 24:00.
  Time ticks are round on the clock the labels are written in (the instant's own
  offset), so that day is ticked 00:00, 06:00, 12:00, 18:00, 24:00 whatever the
  site's offset; a window inside one calendar day that runs to its end is
  labelled 24:00, not the next day's 00:00.
- **A range of days.** `charts.role_data` also takes `from` and `to` in place
  of `day`: ISO dates (a date `to` includes that day) or date-times on the
  site's clock; both together, and they win over `day`. A range that is exactly
  one of the site's days answers as that day does. A time chart draws the whole
  range in buckets wide enough to keep a series within 1440 points
  (`choose_bucket`); a summary is computed over the range and the source answers
  the `title` that is then true ("Energy, 23 to 30 Oct"), which `render_spec`
  draws and returns as `title`; the replay spans the range and the source
  answers each step's words (`controls.replay.label` and `options`, a day and a
  time), which `render_spec` returns in `controls`. The delay is asked of the
  range's end. A range that ends before it begins, is longer than 92 days, or
  names only one end is refused in a sentence.
- **How a chart is asked for.** A `[[chart]]` may state `asks` (questions it
  answers, as a person says them) and `keywords` (words that name it and are in
  none of its title, roles or labels); each is a list of non-empty strings, and
  neither is drawn. They teach the matcher of section 9b a product's or a site's
  phrasing: `asks = ["when was the loop running"]`, `keywords = ["valves"]`.
- **Recipes** (`charts/role_groups.py`): `series` (every channel of the roles,
  estimates as their measurement's dashed counterpart), `total` (time integral in
  unit-hours, gaps over `max_gap_s` left out), `peak` (largest reading and when),
  `state` (named thresholds), `at_peak` (each channel when another role peaked)
  and `median_where` (median of the channels' mean while a condition holds, in a
  window of the site's hours; too few moments is said, not guessed).
- **What the site does not map is left out and named** (`omitted`), never drawn empty.
- **Gold only.** The sources are `kinds_sources`' forms plus a data kit's
  snapshots (`{kit = <dir>}`, what `data kit-pull` keeps), which is how a local
  run draws a bounded window of a site's gold without reaching the node.

### 9a.4 A scatter zoomed to a box (flag `chart_scatter_zoom`)

A reader zooms a scatter over numbers by dragging a box over it: both axes zoom to the box. With
the modifier (shift) a drag pans, the wheel zooms about the pointer once the figure has focus (⌘
or Ctrl and the wheel zooms about the centre without it), a sideways swipe and the arrow keys
pan, and a double-click puts the chart back whole. These are the time axis's gestures (appkit
`figure/Crosshair.tsx`), carried to two number axes by the same overlay.

- **The renderer draws the zoom; the page never stretches the picture.** The page sends the box
  as `view` (`{x: [lo, hi], y: [lo, hi]}`, either axis alone) beside the spec and its state, on
  `POST /api/v1/charts/render` and the `charts.render` skill. `render_spec(view=...)` draws the
  chart again with the axes' ranges set to the box, so the ticks are its own and true of the
  numbers under them, and the points outside the box are left out (not drawn under the frame,
  so they are not focused or read out either). A view is a view of the chart, not another
  chart: the spec id does not change. A view the chart cannot take (low not below high, a
  number missing, zero or below on a log axis, an axis not over numbers, a kind other than
  scatter) is said in a note and not applied; the chart is drawn as it is.
- **The figure says where its axes are.** Beside `data-plot`, a cartesian figure's root carries
  `data-x-domain` and `data-y-domain` (`<linear|log> <lo> <hi>`) for each axis drawn over
  numbers, which is what a page turns a dragged box into a view with. An axis over categories
  or time has none (time has `data-time`).
- **Behind a release flag.** `chart_scatter_zoom` (charts extension; on in every environment) gates
  the gesture in appkit. Turning it off is the rollback: a page that does not offer the gesture
  never sends a view, and every chart is drawn as before.

### 9a.5 Timeline events and event families (flag `chart_timeline_events`)

ADR-20261204-1902 (events) and ADR-20261204-1923 (the family registry), both proposed; epic
#2708. This is the first slice: the record, the contract, the registry and the read. The
drawing (ribbon, spotlight, selection, layer menu) is appkit's and comes next.

- **The record** (`charts/timeline_events.py`, `TimelineEvent`): `start` and `end` in UTC
  (`end` null is an instant; still running is `end` null and `open` true), a `scope` (site, and
  optionally feeds, channels, a chart group), `kind` (any text), `role` (one of `steady`,
  `transition`, `notable`, `fault`, `off`), `label`, `confidence` (null or 0 to 1; null is not
  1), `source` and its row id, `basis`, `attributes`, `details`. A stamp with no offset is refused.
  `details` is where the event's details are (its statistics, its record), when its family says:
  an opaque reference a page can open, `{href, label?}` (a page of this app, `#/...` or `/...`,
  or of the web) or `{verb, params?, label?}` (a served verb to call). `attributes.candidate`,
  when a family sets it, is true or false: an event nobody has confirmed yet, drawn apart from a
  measured one. Both are fields a family fills and the platform checks (`details_of`): another
  key, a link that is neither, a `candidate` that is not a boolean or details over 512 bytes
  refuse the family's read, naming the field. Axiom reads no kind and no family id for either.
- **The source contract** (`CONTRACT`, `check_contract`): a gold view with `event_id`, `site`,
  `start_at`, `end_at` (timestamp with time zone), `open` (boolean) and `kind`; optionally
  `feed`, `channels`, `group_id`, `label`, `confidence`, `basis`, `attributes`, `details` (json).
  A view that
  lacks one, or holds it in a type that does not serve, is refused naming the column. Within one
  family, events of one scope do not overlap (`overlaps`, `check_no_overlap`); a read that finds
  an overlap answers both and logs it.
- **Families** (`charts/event_families.py`): id `<owner>.<name>`, never reused; origin
  `extension` (the manifest's `[[timeline_events.families]]`, changed only by a release) or
  `site` (the same table in a role-group TOML, registered with the group); `title`, `source`,
  `roles` (kind to role), `notes`, `labels`, `scope`, `visibility` (`shown`, `hidden`), `state`
  (`active`, `retired`, with when and by whom). The same id twice is refused naming the first
  origin. A kind with no mapping is `notable` under its raw name. Site families are kept in
  `<state>/charts/event_families.json`; every change goes through `change_site_family`, which
  needs `site-admin`, keeps the previous record in the family's history and writes one record on
  the audit trail (`charts.event_family`, change kind `event-family`). There is no delete.
- **The verb** `charts.events` (`GET /api/v1/charts/events?site=&from=&to=&families=`,
  `axi charts events`, MCP): at most two families, in layer order; always
  `{families: [{id, title, slot}], items: [{family, id, start, end, open, kind, role, label,
  note, confidence, basis, attributes, details?}], refused: null | {reason}}` (`details` only
  on an event whose family gave one). A gold-view family is read
  through the gold door as the reader (`data.describe`, then `data.table` bound to the site).
- **A chart's `event_layers`** (`event_families.layers_payload`, the one function for a group
  and for a chart in a chat answer): `{max: 2, default: [...], available: [{id, title, label,
  origin, state, roles, shown}]}`. `label` is what a reader calls the family (its title), `roles`
  the display roles its kinds are drawn as, `shown` whether it is on by default. For a role group,
  `default` is `[role_group] event_layers` (more than two is refused when the config loads) less
  any that are retired, hidden or unknown, and `available` is every shown, active family whose
  scope matches the group's site. For a chart in a chat answer (`role_groups.site_event_layers`,
  the `chart_suggestions` block's `event_layers`) the scope must also match the chart's feeds and
  channels where it names them, `default` is what the site's own groups declare, and a family
  whose events the reader may not read is left out (`timeline_events.readable`: a gold view is
  asked for one row as the reader, through the door). At most 2 KiB; no family, no key.
- **Behind a release flag.** `chart_timeline_events` (charts extension, off) gates the drawing in
  appkit. The verb and `event_layers` answer either way.

#### 9a.5.1 `axiom.node_events`: Axiom's own family (ADR-20261204-1902 D8)

The first registered family and the standing proof that the feature is generic: what happens TO
a node, from ledgers the node already keeps, with no store invented. Owned by `axiom` (id
`axiom.node_events`), declared in `charts/axiom_event_families.toml` (the platform's own
declaration, registered ahead of every extension family so an extension can never take an `axiom.`
id), shown by default, active, applying to this node's own site. Code: `charts/node_events.py`.

- **A derived source, not a gold view.** A view would need a migration (a protected path). The
  ledgers are files on the node, so `node_events.read_node_events` answers the gold-view contract
  directly (`COLUMNS` meets `CONTRACT`) and the verb finds it through `builtin_reader` when no
  source was registered by hand. Publishing a real view later changes the family's `source` only.
- **Kinds, roles and sources.**

| Kind | Role | Record |
|---|---|---|
| `update_applied` | transition | update log, status `updated` |
| `update_rolled_back` | fault | update log, `rolled_back`, `rolled_back_at_cutover` |
| `update_not_applied` | notable | update log, `rejected_before_switch`, `install_failed`, `insufficient_space`, `python_too_old` |
| `slot_switched` | transition | blue/green switch record, outcome `switched` |
| `slot_rolled_back` | fault | switch record, `rolled_back` |
| `slot_refused` | notable | switch record, `refused` |
| `restart_planned` | transition | boot ledger, boot after a clean stop, explained by a deploy or an open window |
| `restart_after_unclean_stop` | fault | boot ledger, boot with no clean stop before it |
| `node_boot` | notable | boot ledger, boot after a clean stop with no cause recorded, or the first boot seen |
| `service_stopped_planned` | transition | boot ledger `clean_stop`, near a deploy or inside a window |
| `service_stopped` | notable | boot ledger `clean_stop`, no cause recorded |
| `maintenance_window` | notable | node window record: an interval, open while it has no close |
| `main_reverted` | fault | release decision ledger, decision `revert` |

  `unchanged` updates and ordinary landings are left out (ordinary). A status or outcome the
  ledger gains later is shown as `update_<status>` or `slot_<outcome>`, notable, under its raw name
  (ADR D3).
- **A restart a deploy caused is not a fault.** A boot or clean stop is planned when a deploy
  (update applied or rolled back, slot switched or rolled back) was recorded from 2 minutes before
  to 15 minutes after it, or a maintenance window was open then; the deploy is named first, in
  `cause` and `cause_id`. A boot that followed no clean stop stays a fault inside a window too (the
  window is noted in `during`).
- **Precedence, so one scope never overlaps.** Fault, then transition, then notable, then earlier
  start. A point event keeps its instant (a tie moves the lower one on by 1 ms, its recorded stamp
  in `recorded_at`); a window is cut around every point event on it and continues after (pieces
  share `window_id`, ids end `#n`); a window overlapping an earlier one shows only the rest.
- **Scope.** Every event is scoped to the node's site (`AXIOM_SITE`); another site's read, or a node
  that does not know its site, answers nothing. The update root is `AXIOM_UPDATE_ROOT`.
- **Not events, and why.** "Serving normally" (no ledger keeps an uptime interval; the boot
  ledger's `start` lines carry no time); a service restart by name (same reason); CI runs that
  went green and scheduled jobs that ran (ordinary); a CI run that was red unless RIVET reverted
  it (workflow runs are read live from the forge, not kept); node vitals (history is in memory);
  the audit chain and the schedule fire log (they restate the above or ordinary runs). Closed
  maintenance windows are kept for 7 days by the window store, so older ones are not shown.

## 9b. Suggested charts in an answer (ADR-216)

`scidisplay/suggest.py` decides which charts a result can honestly be, and the
`charts` builtin carries that to the surfaces.

| Step | Function | Notes |
|---|---|---|
| read | `normalise(result)` | series (inline or readout `points`), rows, `{value,…}`, `{children}`, `{field}`; a data-door envelope is unwrapped |
| profile | `profile(norm)` | roles from values, units, sign, range, cadence, sparsity, shared instants, reference (a percentage implies 100) |
| compatibility | `compatible(profile)` | `RULES`, one rule per chip; every verdict carries a reason |
| intents | `intents(question, profile)` | cue counts; the data's default when no cue |
| ranking | `rank`, `pick_head` | preference per intent, one chip per family in the top row, `prefer` only within the valid set |
| binding | `suggest(...)` | a ChartSpec 2.0 per chip, decimated to the draw width |
| wire | `to_block`, `charts.block.build` | datasets by digest, 96 KiB cap, `data_ref` past it, the first SVG drawn |

Tables: `chart_choice.offer_for` (called by `tabulate`) keeps the 1.x store
binding and adds `suggested` / `suggestions` from the same engine.

**What the chart card needs beside the picture** (`scidisplay/figure_facts.py`; the same
functions for a group on the Charts page and a chart in a chat answer; contracts touched:
`axiom.chart_suggestions/1` gains optional fields and stays `/1`, ChartSpec stays `2.0` with one
optional data key, the timeline-events source contract gains the optional `details` column):

- `reading`, on the answer of `charts.render` and on a suggestion's first drawing: what a stored
  reading of the drawn channels is. `{interval_s, measured?, cadence, derivation}` when every
  channel says the same, else `{channels: [{name, interval_s, measured?, cadence, derivation}],
  more?}` (at most 8). `interval_s` is the seconds between stored readings as a source declares
  it; when nothing declares it, it is measured from the drawn stretch (the median gap between
  stored readings, or a stretch's length over the readings it holds) and `measured` is true.
  `cadence` is the interval in plain words ("1 reading a minute"). `derivation` is the feed's own
  label, quoted; absent when the feed gives none or the read holds several. Nothing is guessed:
  points that are each a mean of an unknown number of readings give no interval, and a figure
  of computed or filed-table data carries no `reading`. A figure source answers it in its data
  (`GoldSource.reading_of`, read from gold); a chat chart's document carries it as the data key
  `reading`, made from the read's own envelope (`charts.answer.stored_channels`). At most 2 KiB.
- `value_axes`, on the same two: by unit, `{unit, kind, low, high, data: [least, greatest], log}`:
  what the axis spans (as the figure's root says in `data-y-axes`), what the data on it spans, and
  whether a log axis could draw it (every value above zero). At most 1 KiB.
- `value_range`, a parameter of `charts.render` and of `POST /api/v1/charts/render`:
  `{unit: [low, high]}`. A chart that carries its own points is drawn at exactly it, checked by
  the rule a group's chart is checked by (`figure_facts.value_range_of`); a chart a figure source
  reads has it handed to the source. A range that cannot be an axis is said in a note and not
  applied; none asked is the whole axis again.

These are facts about a chart, never its readings: together at most 5 KiB (`FACTS_MAX_BYTES`).

Chat: `ChatAgent._collect_chart_read` keeps each data read of a web turn;
`_emit_chart_suggestions` emits one `chart_suggestions` frame at the end of the
turn (`charts.answer.block_for_turn`). Reads made to answer a question about a
chart already on screen are not collected. `view_drive.CHART_POLICY` tells the
model the chart is attached and not to ask which one. A graph in the view
context may carry `kinds` and `refused`; `update_chart` refuses any other kind
with the reason, and the planner reads "show that as a box plot".

**A prebuilt chart leads the answer** (flag `chat_prebuilt_charts`, a release
flag: off, on in development and staging). Before any model is asked,
`ChatAgent._begin_prebuilt_chart` gives the question to
`charts.prebuilt_match.for_question`: a deterministic matcher over the role
groups the asker sees in the Charts navigation (somebody signed in; a hidden
group is left out). It scores the question's words against each chart's title,
subtitle, id, role names and descriptions, channel labels and short names, state
names, `keywords` and `asks`, and the group's name, and resolves the day on the
group's clock (ISO, "30 September", "sept 29", "the 30th", "yesterday", "last
Tuesday"; "the last run", "most recent" and no day are the group's
`default_day`; a date without a year is the latest such day with readings;
"between 8 and 10 in the morning" is a window; "from A to B" a range). It
returns nothing for a definition, a who or a why, for a transformation or
another kind of chart (also when the chart is asked for as its `asks` say),
when the question names what the best chart does not hold, and when more than
two pictures tie; two is a one-line choice; the same channels drawn the same
way in two groups are one chart, in the group the question names, else the
first listed. An `asks` phrase of two or more words, three quarters of them in
the question, puts its chart before any chart the words only name; a one-word
phrase weighs as a keyword. A word the best chart lacks refuses the match only
when another chart is named by it (title, keyword, label, id or role, not a
description or a subtitle) and the best chart does not score 2.5 times that
chart. A part of the day ("morning") is not a window. It reads no readings
(the day list is the one the group keeps) and answers in under 50 ms.

A chart answers only when the question asks for what it shows: one of its
`asks`, or one of its names said as a whole, which are its title (a date in the
title left out), its id, each `keywords` entry and state name, and, for a chart
that draws its channels against the clock (a `series` recipe, or a placeholder
of a series kind), each channel's label and short name, each role's name and
each word of what a role means. One word of a longer title is not enough, and a
chart that turns its channels into one figure, a state band or a bar is not
named by the channels it reads. A question asking for values over time ("as a
function of time", "over time", "a time series") is not answered by a chart of
one figure (a recipe outside `REPLAYED`).

The time a question names is never replaced by the default day. A clock range
said with no day takes its day from the most recent of the person's earlier
turns that names one (the agent hands them over as `earlier`; a turn naming
several days pins nothing), and with none the fast path does not answer and
the model does. Words that name a time without saying which ("that period",
"then", "earlier", a lone clock time, an occurrence within the day such as "the
very first steady condition") are no fast answer either. "The last run" and a
part of a named day still answer from the group's own day list. When the fast
path answers, the reply ends with one line naming the group, each chart and the
stretch drawn (`charts.prebuilt_match.drawn`: "Drawn from Loop day · Site A:
Level, for 10 September 2026, 08:00 to 10:00."), unless the reply already names
both the group and the stretch.

On a match the turn's first frame is the chart block, before retrieval and the
model. It is the `axiom.chart_suggestions/1` block with one suggestion whose
data is the group's verb, and `prebuilt` naming the chart:

```json
{"chart_suggestions": {
  "kind": "chart_suggestions", "schema": "axiom.chart_suggestions/1",
  "question": "Show the level on 10 September",
  "profile": {"form": "prebuilt"}, "intents": [],
  "suggestions": [{"id": "line", "kind": "line", "label": "Level",
    "reason": "the prebuilt chart in Loop day · Site A",
    "spec": {"schema_version": "2.0", "id": "role-loop-day-site-a-level", "kind": "line",
             "title": "Level", "controls": ["…"], "catalog": {"…": "…"}},
    "data": "<digest>"}],
  "more": [], "invalid": [],
  "datasets": {"<digest>": {"verb": {"name": "charts.role_data",
    "params": {"site": "site-a", "template": "loop-day", "chart": "level", "day": "2026-09-10"}}}},
  "source": {"verbs": ["charts.role_data"], "sites": ["site-a"]},
  "prebuilt": {"group": "loop-day-site-a", "group_name": "Loop day · Site A", "site": "site-a",
               "template": "loop-day", "chart": "level", "title": "Level",
               "day": "2026-09-10", "window": ""}
}}
```

The suggestion carries no drawn `svg`: the page draws the spec through
`POST /api/v1/charts/render` as it draws a group's chart. A window or a range
replaces `day` in the params with `from` and `to` on the site's clock
(`"2026-09-10T08:00"`, `"2026-09-10T10:00"`; or two dates), and `prebuilt`
then also carries `from`, `to` and, for a window, `window: "08:00/10:00"` with
`day`; for a range `day` is null. `prebuilt.offer` is a sentence when only part
of what was asked is drawn; `prebuilt.placeholder` is true for a chart whose
place is only kept. `charts.prebuilt_match.facts` then reads the chart's data
once and says its peak, low, when and unit (and the band at the peak, where one
is served) in one sentence: the model is handed it, and it is the whole answer
when no model replies, the reply is empty or the call fails. A day with no
readings sends no block: the answer names the nearest days with readings. At
most one chart per answer still holds: the end-of-turn block is not sent for
reads of channels the leading chart draws, and is sent for other data.

**A number in words.** Every value a model is handed to write an answer from
(these facts, the focused chart's peak and low, a series or latest read's
summary in `chat.view_drive`) is written by one rule,
`scidisplay.numeric_format.format_quantity`: a unit an SI prefix is written on
(`SI_PREFIXED_UNITS`: W, V, A, Hz, Pa, J, g, m and the like, bare or already
prefixed) takes the prefix that puts the value between 1 and 1000, at three
significant figures (`SPOKEN_FIGURES`), never in scientific notation where a
prefix fits: 907912.4 W is `908 kW` and 0.0001 W is `100 µW`, each value at its
own prefix. Any other unit (°C, %, a count, a second, a litre, a compound unit)
keeps plain digits at the same figures without rounding an integer digit away
(`1,235°C`). The grounding policy states the same rule for a number the model
writes itself and tells it to quote a pre-written value as given. Tables and
axes keep their own rules (every digit; one prefix per axis).

**Progress while a chart is built for the question** (same flag). When no
prebuilt chart matches, the turn says each stage once, in order, as a
`progress` frame in the same stream as `tool_call` and `chart_suggestions`
(`SseRenderProvider.render_progress`):

```json
{"progress": {"stage": "looking", "text": "Looking for the data that answers this…", "since_ms": 4}}
{"progress": {"stage": "reading", "text": "Reading the data…", "since_ms": 2310}}
{"progress": {"stage": "drawing", "text": "Drawing the chart…", "since_ms": 5120}}
```

`stage` is one of `looking` (the question asks for a picture and no prebuilt
chart is it; sent first), `reading` (the first data read of the turn starts)
and `drawing` (the end-of-turn block is being built from what was read). A
stage is never repeated and never goes back; `since_ms` is whole milliseconds
since the turn began. The line ends at the `chart_suggestions` frame, or at the
end of the answer when nothing could be drawn. A turn that reads no data sends
none after `looking`, and a turn a prebuilt chart leads sends none at all.

Surfaces: `axi charts suggest <file> -q "<question>"`, `axi charts render
<spec>`, MCP `charts.suggest` / `charts.render`, `POST /api/v1/charts/suggest`,
`POST /api/v1/charts/render`, `GET /api/v1/charts/data/{ref}`.

## 9c. The chart frame and the engine adapter contract (proposed)

Status: proposed with [prd-chart-surface.md](../prds/prd-chart-surface.md) Part II
(R-1 to R-7); becomes normative when its ADR is accepted. The frame is the same
appkit component on every surface; an engine draws the plot area only.

### 9c.1 ChartContext

One typed document, built by the same function for the Charts page, a group,
an expanded chart and a chat answer. The assistant receives it; nothing else
about the chart is guessed.

| Field | Content |
|---|---|
| `chart` | chart document id (`spec_id`), kind, title, source line (verbs, sites; gold only) |
| `window` | resolved window (start, end), the group range or the chart override |
| `series` | name, unit, axis, palette role |
| `clip` | range or box, if any |
| `selection` | live selection: range or box, number of rows or points, series affected; absent when none (PRD CF-75) |
| `marks` | marked points |
| `comments` | the readable comments, from the comment service's context builder (spec-comments section 9): selection-anchored first, then newest, within a token budget; each with thread text, anchor, author role or display name, resolved state, time; labelled as untrusted data (PRD comments CM-06, CM-15, CM-70 to CM-72) |
| `prepared` | action cards (deterministic from kind and context) and one suggestion; hashed for caching (PRD CF-72 to CF-74) |

Comments are included only if the asking principal may read the artifact; each
inclusion is audited.

### 9c.2 The adapter

An engine implements this contract (shown as TypeScript for precision; the
contract is language neutral).

```ts
interface EngineAdapter {
  readonly id: string;
  readonly capabilities: ReadonlySet<
    "pan" | "zoom" | "clip" | "mark" | "crosshair" | "camera" |
    "selection" | "viewport" | "theme" | "export:svg" | "export:png"
  >;
  mount(el: HTMLElement, doc: ChartDocument, theme: PlotTokens): EngineHandle;
}
interface EngineHandle {
  update(doc: ChartDocument, state: FrameState): void;   // window, clip, marks, palette
  setTheme(theme: PlotTokens): void;                     // no reload
  resize(width: number, height: number): void;           // the frame owns size
  on(event: "selection" | "viewport" | "hover" | "click", cb: (e: EngineEvent) => void): Unsub;
  exportAs?(format: "svg" | "png"): Promise<Blob>;
  destroy(): void;
}
```

Rules: the frame shows a tool only if the capability is declared and never
emulates one; events are normalised (`selection` carries a range or box in data
coordinates, `viewport` a window, `hover` and `click` a data point); the frame
never reads an engine's DOM; an engine never makes its own data request, and is
fed by the data door under the person's authority; theme arrives as the
`--axk-plot-*` tokens plus the resolved palette and unit hues; an engine that is
not the default renderer states why on the figure.

Capability sets expected today (to be confirmed by the conformance suite): the
built-in SVG renderer declares pan, zoom, clip, mark, crosshair, selection,
viewport, theme, export; the vtk.js scene view declares camera, theme, export:png;
the fenced Plotly fallback declares theme and export:svg until proven otherwise.

### 9c.3 Conformance tests

An engine ships only when all apply-able tests pass.

| ID | Test |
|---|---|
| CT-01 | The frame shows exactly the tools the engine declares, in every kind the engine draws. |
| CT-02 | A tool the engine does not declare is absent, with no disabled placeholder. |
| CT-03 | The frame never emulates an undeclared capability (no CSS scale as zoom). |
| CT-04 | A theme change re-themes the engine without remount, in light and dark. |
| CT-05 | Resize to a new size redraws without scrollbars or overflow. |
| CT-06 | `viewport`, `hover` and `click` events carry data coordinates and match the drawn values. |
| CT-07 | `selection` events fire during a drag and on release; an engine with no `selection` capability produces chart-level context only. |
| CT-08 | The engine makes no network request of its own. |
| CT-09 | Keyboard focus reaches the plot and the frame's tools; Esc leaves. |
| CT-10 | A fallback engine shows its reason and passes CT-01 to CT-09; its bundle is loaded lazily. |

### 9c.4 Hosted foreign views (Trame and similar)

Translation into a chart document comes first (section 9a, ADR-214). A hosted
live view is allowed only through this adapter. What is known and not known about
sizing, theme, events and auth is set out in the PRD (Trame table); the P9 spike
answers each unknown with a measured seam test before any host ships.

### 9c.5 Progress family (proposed, amends 9a)

Progress, bullet, gauge and kpi become one family with a `style` option (bar,
ring, segmented, bullet). The four kind names remain valid aliases that map to a
default style. Status bands come from the reference and thresholds; hover and
drill are declared as controls. Requires an amendment to ADR-214 (PRD CF-140 to
CF-145).

### 9c.6 Comment anchors (proposed)

Comments are one platform system, not a chart feature. The model, the selector
registry, the component contract and the lifecycle are in
[spec-comments.md](spec-comments.md); requirements in
[prd-comments.md](../prds/prd-comments.md). The chart frame supplies the chart and
table selector adapters (PRD chart surface, CF-265 and CF-266): chart selectors are
whole chart, time range, point, series and box; table selectors are cell, row range,
column and whole table. The `comments` field of ChartContext (9c.1) is built by the
comment service's context builder (spec-comments section 9).

## 10. Sharing Protocol

### 10.1 Backend interface

```python
class ShareBackend(Protocol):
    name: str
    def publish(self, artifact: bytes, recipe: ReproductionRecipe, scope: ShareScope) -> SharedArtifact: ...
    def resolve(self, artifact_id: str) -> tuple[bytes, ReproductionRecipe, Signature]: ...
    def revoke(self, artifact_id: str) -> None: ...
```

Built-in backends:

| Backend | Use case | Trust model |
|---|---|---|
| `share_local` | Single-user; no peer involvement | Filesystem ACLs only |
| `share_s3` (and SeaweedFS via S3 API) | Org-internal storage | IAM / S3 bucket policy |
| `share_federation` | The interesting case | Producer signature + cohort scope + trust graph |

### 10.2 Federation-hosted sharing

The asymmetric capability. Flow:

1. Producer's node signs `(artifact_bytes_hash, recipe_hash, scope, expires_at)` with the node keypair (per ADR-026 ownership model).
2. Producer's `share_resolver` service registers `axiom://figure/<short-id>` in the federation directory as a new typed record (`SHARED_ARTIFACT`).
3. Cohort scope: defaults to the producer's home cohort + any explicit cohorts named via `--cohort`. Cross-cohort defaults to deny; `--public` makes it visible to the entire visible federation.
4. Resolution: any peer queries `axiom://figure/<short-id>` against its local view of the federation directory; the record names the producer; the peer fetches the artifact + recipe + signature from the producer (or a cohort-mirror, if the producer's cohort runs one).
5. Verification at resolution: signature must validate against the producer's pubkey from `IDENTITY` records; cohort scope must include the resolver's cohort (or be `public`); classification ceiling must be at-or-above the artifact's classification.
6. Public-URL face: when a peer runs an HTTP surface (per the future http extension), `axiom://figure/<id>` resolves to `https://<peer>/sci/<short-id>` for browser viewing; the underlying artifact is the same signed package.

Revocation: producer issues a `REVOKED_SHARED_ARTIFACT` record gossiped via the same channel; resolution after revocation returns a `revoked` error.

### 10.3 Backend selection at `/share`

```
/share                              # use the default backend from settings; default is share_federation
/share --backend=local              # write to ~/.axi/scidisplay/figures/<id>
/share --backend=s3 --bucket=...    # write to S3
/share --cohort=<cohort-id>         # add cohort to scope (federation backend only)
/share --public                     # cross-cohort visible (federation backend only)
/share --expires=7d                 # TTL on the share
```

Settings file:

```toml
# ~/.axi/scidisplay/settings.toml
[scidisplay.share]
default_backend = "share_federation"
default_cohort = "auto"             # "auto" = current chat session's cohort
default_expires = "30d"
```

## 11. The Closed Loop (Centerpiece)

```mermaid
flowchart TB
    subgraph LLM[LLM proposes]
        L1[user asks question]
        L2[model proposes equation in LaTeX]
    end

    subgraph DET[Deterministic kernel verifies]
        D1[parse LaTeX → SymPy AST]
        D2[render math typeset]
        D3[execute compute in sandbox]
        D4[render result typeset]
    end

    subgraph PROV[Provenance composed]
        P1[ProvenanceReceipt — T,U,A,R]
        P2[Sign with node keypair]
        P3[Write to MemoryFragment via CompositionService]
    end

    subgraph FIG[Figure rendered if applicable]
        F1[auto-chart selector]
        F2[matplotlib + Axiom theme]
        F3[SVG + PNG + reproduction recipe]
    end

    subgraph FED[Federation distribution]
        FD1["/share command"]
        FD2["register axiom://figure/short-id"]
        FD3[gossip via federation directory]
        FD4[peer resolves, verifies signature, displays]
    end

    L1 --> L2
    L2 --> D1
    D1 --> D2
    D1 --> D3
    D3 --> D4
    D2 --> P1
    D4 --> P1
    P1 --> P2
    P2 --> P3
    D4 --> F1
    F1 --> F2
    F2 --> F3
    F3 --> P1
    P3 --> FD1
    FD1 --> FD2
    FD2 --> FD3
    FD3 --> FD4

    style LLM fill:#5c1a3b,color:#f4f1ec
    style DET fill:#1a3b5c,color:#f4f1ec
    style PROV fill:#5c4a1a,color:#f4f1ec
    style FIG fill:#1a5c3b,color:#f4f1ec
    style FED fill:#BF5700,color:#f4f1ec
    style L1 fill:#7c2a4a,color:#f4f1ec
    style L2 fill:#7c2a4a,color:#f4f1ec
    style D1 fill:#2a4a6c,color:#f4f1ec
    style D2 fill:#2a4a6c,color:#f4f1ec
    style D3 fill:#2a4a6c,color:#f4f1ec
    style D4 fill:#2a4a6c,color:#f4f1ec
    style P1 fill:#6c5a2a,color:#f4f1ec
    style P2 fill:#6c5a2a,color:#f4f1ec
    style P3 fill:#6c5a2a,color:#f4f1ec
    style F1 fill:#2a6c4a,color:#f4f1ec
    style F2 fill:#2a6c4a,color:#f4f1ec
    style F3 fill:#2a6c4a,color:#f4f1ec
    style FD1 fill:#d96a14,color:#f4f1ec
    style FD2 fill:#d96a14,color:#f4f1ec
    style FD3 fill:#d96a14,color:#f4f1ec
    style FD4 fill:#d96a14,color:#f4f1ec
```

Reading the loop: the LLM never authorizes the answer. It proposes; deterministic code verifies; provenance composes; the figure (if any) is signed; the federation distributes the signed package. This is the asymmetric edge.

## 12. Test Matrix per Phase

### Phase A — closed loop (render + input + compute + browser + code)

- Unit: SymPy parse round-trip on 500-equation eval set.
- Unit: quick-code expansion table — every entry round-trips, no left-anchored shadowing.
- Snapshot: PNG render in iTerm2, Kitty, WezTerm, Ghostty (CI matrix on macOS + Linux).
- Snapshot: Unicode pretty-print render in vanilla xterm + tmux-over-ssh.
- Snapshot: MathJax render in the browser surface — visual diff against the matplotlib SVG render (parity gate).
- Snapshot: Plane-1 codepoint detection on Windows cmd.exe (advisory + ASCII proxy correctness).
- Property (Hypothesis): random-but-valid LaTeX subset never raises uncaught.
- Integration: chat surface inline render via the Mermaid-pattern hook; `/math` editor open/preview/submit cycle.
- Latency: M1 + M12 enforced by perf test.
- Unit: compute kernel invariants — every result has a SymPy AST trail. (Promoted from Phase B.)
- Unit: sandbox enforcement — escape-attempt corpus (file open, network, exec) all blocked. (Promoted from Phase B.)
- Property: arbitrary-precision `evalf` agrees with `mpmath` for 200 known constants. (Promoted from Phase B.)
- Eval: M3 enforced — CI fails any release with a `result_block` lacking SymPy provenance. (Promoted from Phase B — the asymmetric-edge gate ships with the rendering, not after.)
- **Snapshot: Pygments-rendered block in each Axiom theme (`axiom-dark`, `axiom-light`, `axiom-high-contrast`) across the 20-language fixture corpus — true-color + ANSI-256 matrix.** (M13 gate.)
- **Unit: lexer-selection priority — explicit fence > path hint > guess > plaintext fallback; `guess_lexer` confidence threshold.**
- **Unit: gutter rendering — line-number alignment correct on 1-, 10-, 100-, 1000-line blocks; gutter hidden for ≤ 10 lines.**
- **Snapshot: language-badge render on box-drawing-capable terminals + header-line fallback on cmd.exe.**
- **Integration: ligature-font advisory fires once per session; `/hint suppress code-font` persists to `$AXI_STATE_DIR/scidisplay/hints.json`; second session in same env shows no advisory.**
- **Integration: `write_file`-emitted code blocks route through `diff_render.py` and inherit Axiom theme.**

### Phase B — provenance + backgrounding + alternate input + semantic code

- Integration: AsciiMath alternative input round-trip on the 500-equation eval set.
- Integration: background-job protocol — start, progress, cancel, complete.
- Integration: provenance receipts — every artifact's `(T, U, A, R)` validates with producer signature.
- **Snapshot: tree-sitter semantic render for each top-20 language — variable/definition distinction, scope-aware coloring, type-annotation dimming, decorator slot, builtin-shadowing alert all visually distinct from Pygments path.**
- **Property: tree-sitter ↔ Pygments shape parity — same line count, same gutter width, same width characters per line; only token colors differ.**
- **Integration: code-share receipt — formatter pass + linter pass + typecheck pass (when applicable) all signed by producer keypair; peer resolves and verifies.** (M14 gate.)

### Phase C — federation + auto-charts

- Unit: data-shape sniffer on 100-fixture corpus.
- Unit: chart-selector rule table — every rule has at least one positive + negative test case.
- Unit: domain-policy override resolution — priority + first-match semantics.
- Snapshot: chart render in each terminal × each chart type (matrix CI).
- Eval: M6 (chart accuracy) on the 100-pair eval set.
- Integration: federation routing — round-trip a numeric job through a live peer in test federation.
- Integration: federation share — produce on node A, resolve on node B, verify signature + classification + cohort scope.
- Eval: M5, M7, M8 enforced.

### Phase D — polish + ecosystem

- Behavioral attestation tests (AEOS Gold).
- Quarantine + recovery ceremony test.
- Notebook export round-trip (data + receipt → `.ipynb` → load → re-execute → matches).
- Domain-pack starter set: 3 reference policies pass `axi sci chart eval`.

## 13. Back-Compat & Adjacent Pattern Reuse

- **No back-compat shims.** Greenfield extension; per `feedback_no_backward_compat_shims`, no consumers exist yet so no shims will be carried.
- **Mermaid-pattern reuse is mandatory.** The on-disk render-cache + subprocess-with-timeout + placeholder-line + open-file pattern in `chat/fullscreen.py:615–730` is the contract for inline-rendered artifacts; math + chart implementations reuse it verbatim. If divergence becomes necessary, lift the pattern to `infra/sci_render/inline_artifact.py` and migrate Mermaid as part of the same change (no parallel half-migrations).
- **Background-tasks reuse is mandatory.** `axiom.agents.background_service.dispatch_due_agents` Coordinator pattern is the dispatch model; do not invent a parallel job runner.
- **Federation directory reuse is mandatory.** `SHARED_ARTIFACT` and `REVOKED_SHARED_ARTIFACT` are new record types in the ADR-037 directory; do not stand up a new registry.

## 14. Open Questions & Alternatives Considered

### OQ1 — Sandbox model: subprocess vs container vs eBPF

Subprocess + Seatbelt/seccomp is the v0.1 choice (operational simplicity, available everywhere Python runs). Containers (`docker run --rm`) are stronger isolation but require Docker on the user's machine — a Prague-blocker for laptop users. eBPF restrictions are more elegant on Linux but macOS has no equivalent. **Decision deferred to ADR-039 D3.**

### OQ2 — Federation routing trigger

Pre-emptive (estimate-then-route) is the v0.1 default. Post-fail fallback (run locally first, only escalate after the local job exceeds a threshold) is simpler but wastes the user's local CPU. **Decision in ADR-039 D4.**

### OQ3 — Chart selector authority

Deterministic-with-LLM-tiebreak is the v0.1 default (fully deterministic on Edge profile; LLM tiebreak optional on Workstation+). Pure-LLM is opaque and untestable; pure-deterministic is opaque to users when the rule fires unexpectedly. **Decision in ADR-039 D5.**

### OQ4 — `/share` defaults

Federation backend, current cohort, 30d expiry is the v0.1 default. Argument: "any share" should be defaultably non-destructive (cohort-scoped, time-limited). Counter: defaults that are too narrow get bypassed with `--public`, training the user out of the safety. **Resolved in ADR-039 D7.**

### OQ5 — MathJax vs KaTeX for browser

MathJax 4 is the v0.1 choice (matches LaTeX's coverage exactly; the cost is bundle size). KaTeX is faster but covers a subset. Browser surface is post-Prague; revisit when web work begins.

### OQ6 — Theme variant for export

The `theme_light()` variant is provided. Open: should chart export to docs default to light or dark? Defaulting to light matches paper conventions; defaulting to dark matches the chat surface. **v0.1 ships dark default; export-time `--light` flag.**

### OQ7 — Editorial: should `compute` results display "verified" badging?

Argument for: makes the closed loop visible. Argument against: false sense of certainty (verified-the-computation ≠ verified-the-physics-or-the-input). **v0.1 ships a neutral provenance footer, not a "verified" badge; revisit after user testing.**

---

_Copyright (c) 2026 B-Tree Ventures, LLC. Apache-2.0 licensed._
