# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Settings store — reads and writes axi settings.toml at global and project scope.

Two scopes (mirrors Claude Code's .claude/ pattern):
  global   → ~/<state-dir>/settings.toml    user-wide preferences
  project  → .neut/settings.toml            repo-local overrides (gitignored)

Deliberately separate from runtime/config/ which is owned by `axi config`
(the facility setup wizard: API keys, facility config, model config).

  axi config   → runtime/config/     facility setup (admin, one-time onboarding)
  axi settings → .neut/ + ~/<state-dir>/   user preferences (runtime, per-user)

Project settings take precedence over global.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from axiom import REPO_ROOT as _REPO_ROOT
from axiom.infra.paths import get_project_state_dir, get_user_state_dir
from axiom.llm.local_models import QUICK as _QUICK_MODEL  # ADR-140


def _get_global_settings_path() -> Path:
    return get_user_state_dir() / "settings.toml"


_PROJECT_SETTINGS_PATH = get_project_state_dir(_REPO_ROOT) / "settings.toml"

_DEFAULTS: dict[str, Any] = {
    # Which agent-to-agent provider carries agents.send and the rest (ADR-276 amendment). Empty: none selected.
    "agents.a2a_provider": "",
    # User identity (captured during axi config)
    "user.name": "",
    "user.email": "",
    "user.org_tenant": "",  # Microsoft tenant for org SSO (e.g., "example.onmicrosoft.com")
    # RIVET's heartbeat reads and reports. False also lets it fast-forward local
    # branches, close stale issues, propose landings and call a model.
    "release.heartbeat_watch_only": True,
    # KEEL's Actions storage tick acts inside policy by default (RIVET-shaped
    # agency). True forces dry-run; hygiene.storage_enabled=false is the kill switch.
    "hygiene.storage_watch_only": False,
    # How eagerly KEEL clears finished worktrees and branches: cautious, balanced or tidy
    # (hygiene/tidiness.py). Only landed work is ever removed, at every level.
    "hygiene.tidiness": "balanced",
    "hygiene.storage_enabled": True,
    "hygiene.storage_max_items_per_run": 200,
    "hygiene.storage_max_gib_per_run": 2.0,
    "hygiene.storage_max_runs_per_hour": 4,
    "hygiene.storage_aggressive_max_items": 500,
    "hygiene.storage_aggressive_max_gib": 4.0,
    # Per-class Actions artifact retention (days). Env AXIOM_RETENTION_*_DAYS wins.
    # Main dist also keeps the newest N regardless of age.
    "hygiene.retention.main_dist_days": 3,
    "hygiene.retention.pr_dist_days": 3,
    "hygiene.retention.logs_days": 14,
    "hygiene.retention.coverage_days": 14,
    "hygiene.retention.release_dist_days": 14,
    "hygiene.retention.keep_main_dist": 2,
    "hygiene.retention.keep_latest_tag_dist": True,
    # Who holds a role on this node, as a @handle. Empty: the role handle itself.
    "notifications.roles.operator": "",
    # The site admin role (ADR-261): slot-switch outcomes reach it. Flag lifecycle notices never do.
    "notifications.roles.site-admin": "",
    # Who maintains this node's extensions, as @principals: they get the weekly flag lifecycle notice
    # (flags marked "@maintainers" are theirs to remove). Empty: no notice is sent.
    "flags.maintainers": [],
    # Where the site is (flag attributes site_timezone, site_country, site_region; LOOP-F15).
    # Empty is "not configured": a rule reads it as unknown, never as a guess.
    # site.timezone is an IANA zone (AXIOM_SITE_TZ wins); country ISO 3166-1, region ISO 3166-2.
    "site.timezone": "",
    "site.country": "",
    "site.region": "",
    # This node's install posture. "formal": the package must come from a release
    # (wheel or index), so node health reports any editable install. Empty: an
    # editable install is allowed but must sit exactly at the newest release tag.
    "node.install_path": "",
    # Routing. Every key here has a consumer; a key nobody reads is removed, not kept for show
    # (RS-B8, tests/routing_acceptance/test_p0.py P0.5-A1).
    "routing.prefer_provider": [],
    "routing.prefer_when": "reachable",
    # A VPN-gated provider that cannot be reached: "warn" says so and refuses the turn, "block"
    # refuses it and looks at no other provider, "silent" refuses it without the message on stderr.
    # "fail" is the older name of "block".
    "routing.on_vpn_unavailable": "warn",
    "routing.ollama_model": _QUICK_MODEL,
    # How long the model server keeps the classifier's model loaded after each call (Ollama
    # keep_alive; "-1" = until the server stops). An unloaded model made every question
    # "classifier unavailable", routed by the fallback without being read.
    "routing.classifier_keep_alive": "24h",
    "routing.ollama_base": "http://localhost:11434",
    "routing.audit_log": True,
    # Sensitivity governs how aggressively the router flags content as
    # export-controlled. "balanced" is the right default for most deployments
    # (research, teaching, internal tooling). Operators with a hard EC
    # obligation explicitly opt into "strict". "permissive" is for offline
    # / cost-sensitive paths where every keyword match still triggers EC
    # but Ollama isn't consulted.
    "routing.sensitivity": "balanced",
    # Local-only (ADR-293): true declares this workspace local-only, so every model call
    # goes to a local placement and the classifier is not asked. Set it at project scope for a
    # workspace; a session cannot leave a workspace declaration. `/local-only on` covers one session.
    "routing.local_only": False,
    # Prove-public (ADR-304): true puts this node in the export-control tier without an enclave config.
    "routing.prove_public": False,
    # Reasoning effort per question (spec-routing-strategies C10, C12). On: a chat turn's effort is
    # decided from the kind of work (small talk and data lookups none, an everyday question low,
    # analysis and code medium, hard reasoning high) and mapped to the model's own control. Off: only
    # a request's own choice or the provider's static `reasoning_effort` is sent, as before.
    "routing.effort.decide": True,
    # Differences from the shipped kinds-of-work table: {kind: level} or {kind: {effort, model_class,
    # max_reasoning_tokens}}. An unknown kind, level or class is refused and the shipped table is used.
    "routing.effort.kinds": {},
    # The most effort any turn gets, "" for the strategy's own ceiling. It only lowers.
    "routing.effort.ceiling": "",
    # The model by kind of work (spec-routing-strategies C10 ``model-fit``). On: among the providers a chat
    # turn's tier, tags and task leave, the one whose class the kind's row asks for takes the turn (nearest
    # class when none has it). It acts only once a provider's config declares ``model_class``, ``good_for``
    # or ``not_for``; an install that declares nothing selects as before. Off: the existing priority.
    "routing.model.by_kind": True,
    # On: a conversation stays on the provider that served it while that provider's class is at or above the
    # class the new turn asks for, and moves only up, so its prompt cache is not re-paid for an easier turn.
    "routing.model.sticky": True,
    # Each model keeps its own append-only lane (spec-routing-strategies C22). On: a turn whose work asks for
    # a class above the conversation's model is answered by the stronger model from a rule-built brief, on its
    # own thread, and the conversation stays on its model, so both prompt caches stay warm; moving the
    # conversation instead is chosen only when the priced estimate says so. Off: exactly the rule above.
    # Ships OFF: run the comparison harness (axiom.evals.lane_comparison) on the site's questions first.
    "routing.lanes": False,
    # The brief's bounds (earlier turns, and their tokens), how many hard turns one lane may take in a
    # conversation, and the weights of cost, quality and speed when a switch is priced ({} = equal).
    "routing.lanes.brief_turns": 6,
    "routing.lanes.brief_tokens": 2000,
    "routing.lanes.max_uses": 8,
    "routing.lanes.balance": {},
    # How many minutes a question the export-control check held waits for the person's choice
    # (answer on site, or send to the cloud) before it is dropped unsent. Read by chat.held_question.
    "chat.held_question.expires_minutes": 30,
    # Chat advisor: the post-turn hook that OFFERS one dim tip (never executes).
    # `chat.advisor.slm` opts a session into asking the LOCAL small model
    # (the router's Ollama path) for a next step; ships OFF so no session
    # makes a model call it did not ask for.
    "chat.advisor.enabled": True,
    "chat.advisor.slm": False,
    # Cache-stable request layout (RS-P8, ADR-272 D2): what changes per request (retrieved block,
    # clock, screen) rides as a labelled tail on the newest user turn instead of in the system
    # prompt. Ships OFF until the grounding evals have run on both layouts (RS-P8-A4).
    "chat.prompt.stable_layout": False,
    # Prompt-cache markers placed from the entry's cache facts (#2210). Turn on with the stable layout:
    # a marker on a system part that changes every turn buys a write nothing reads.
    "llm.cache.place_markers": False,
    # Interface. The terminal chat streams answers as they are written unless this is false
    # (`--no-stream` also turns it off for one run).
    "interface.stream": True,
    # RACI trust level (1-5): 1=locked_down, 2=cautious, 3=balanced, 4=autonomous, 5=full_trust
    "raci.trust": 2,
    # Review preset for the shadow risk tier. autonomous is trust 4-5 and
    # is the shipped default. The tier is computed and logged; the lander
    # does not merge or hold from it. autonomy.enabled still ships off.
    # Opt out with `settings set raci.preset strict`.
    "raci.preset": "autonomous",
    # Master autonomy switch. Ships OFF: a fresh install runs NO heartbeat /
    # background agents until an operator opts in (`axi settings set
    # autonomy.enabled true`, or the onboarding interview). This is the "big
    # off switch" beneath the graduated autonomy dial — see the autonomy-dial
    # ADR. `raci.trust` (above) governs how eagerly actions auto-approve
    # *within* what autonomy unlocks; this governs whether anything runs
    # autonomously at all.
    "autonomy.enabled": False,
    # Publisher
    "publisher.cooldown_seconds": 300,  # 5 min debounce — skip republish during active editing
    # RAG
    "rag.database_url": "",  # empty = RAG disabled; set to postgresql:// to enable
    # A knowledge-pack server for `axi install` pack steps; `rag.pack_server_url.<name>` names one
    # of several. Empty: no pack server.
    "rag.pack_server_url": "",
    "rag.pack_server_key": "",
    # `axi data embedding-model verify`: the cosine every re-embedded sample must reach before a
    # corpus generation's embedding model is recorded (P0.2). Below it, the corpus needs a re-embed.
    "rag.embedding_verify_cosine": 0.999,
    # The RAG writers' store (#2100): ingest, reindex, relabel and schema upgrades open it. Set it to
    # the role that owns the tables when rag.database_url is a read-only serving role. Empty: writers
    # use rag.database_url. DATABASE_URL in the environment overrides both.
    "rag.write_database_url": "",
    # The NAME of a vault entry whose secret is the writers' whole postgresql:// URL, so the owner
    # role's password stays out of settings. Read when a writer connects; takes precedence over
    # rag.write_database_url. An entry that cannot be read stops writers (never a fall-back).
    "rag.write_database_vault": "",
    # Memory — pinned default principal_id used by axi memory CLI + MCP server
    # when caller omits an explicit principal. Eliminates the cross-identity
    # footgun (e.g. UT email vs Anthropic-account email). See
    # `feedback_axi_memory_principal.md` for canonical-principal guidance.
    "memory.default_principal": "",
    # Charts: glob patterns over `feed:channel` naming test-fixture channels (a
    # simulator's, a test producer's). A figure hides them by default and says so;
    # `fixtures=include` or `only` shows them. Empty: nothing is a fixture.
    "charts.fixture_patterns": [],
    # State snapshots (axiom.infra.state_snapshots; `axi state`). Retention is
    # GFS-style: everything for 24h, then 1/day x14, 1/week x8, 1/month x6, the
    # newest 24 regardless of age, hard caps of 100 snapshots / 2 GiB, and the
    # newest 3 + any pinned + the newest verified are never pruned. Reasoning:
    # spec-state-snapshots.md.
    "state.snapshots.enabled": True,
    "state.snapshots.interval_hours": 6,
    "state.snapshots.auto_prune": True,
    "state.snapshots.keep_last": 24,
    "state.snapshots.keep_recent_hours": 24,
    "state.snapshots.keep_daily": 14,
    "state.snapshots.keep_weekly": 8,
    "state.snapshots.keep_monthly": 6,
    "state.snapshots.protect_newest": 3,
    "state.snapshots.max_count": 100,
    "state.snapshots.max_bytes": 2 * 1024**3,
    "state.snapshots.min_free_bytes": 1024**3,
    "state.snapshots.max_file_bytes": 64 * 1024 * 1024,
    "state.snapshots.exclude": [],
    # Vault backup (axiom.infra.vault_backup; `axi vault backup`). Encrypted copies of the credential
    # VALUES the harness holds, which state snapshots never copy. Daily; a change schedules one after a
    # 5 minute debounce; retention is shorter-dense / longer-monthly than snapshots. Reasoning:
    # spec-vault-backup.md.
    "vault.backup.enabled": True,
    "vault.backup.interval_hours": 24,
    "vault.backup.debounce_seconds": 300,
    "vault.backup.auto_prune": True,
    "vault.backup.second_copy": "",
    "vault.backup.extra_files": [],
    "vault.backup.keep_last": 10,
    "vault.backup.keep_recent_hours": 6,
    "vault.backup.keep_daily": 14,
    "vault.backup.keep_weekly": 8,
    "vault.backup.keep_monthly": 24,
    "vault.backup.protect_newest": 3,
    "vault.backup.max_count": 60,
    "vault.backup.max_bytes": 256 * 1024**2,
}


def _load_toml(path: Path) -> dict[str, Any]:
    """Lenient read for callers that only want values: damage reads as empty."""
    data, _problem = _load_toml_checked(path)
    return data


def _settings_fix(path: Path) -> str:
    return (
        f"repair {path} by hand (the unreadable content is still there), restore a good copy, "
        f"or start from defaults with `mv '{path}' '{path}.bad'`"
    )


def _load_toml_checked(path: Path) -> tuple[dict[str, Any], str | None]:
    """Read a settings file. Returns ``(data, problem)``; ``problem`` is None when sound.

    A missing file is not a problem (defaults apply). A file that exists but is
    unreadable, not TOML, or the wrong shape is reported, never silently read
    as empty: settings carry the trust dial, the autonomy switch and the export
    control sensitivity, and "empty" means the permissive defaults.
    """
    import tomllib

    from axiom.infra.state_integrity import StateDamaged, read_state_text

    try:
        text = read_state_text(path, fix=_settings_fix(path))
    except StateDamaged as exc:
        return {}, str(exc)
    if text is None:
        return {}, None
    if not text.strip():
        if text == "":
            return (
                {},
                f"{path} is empty (zero bytes), which is what a cut-short write leaves. Fix: {_settings_fix(path)}",
            )
        return {}, None
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return {}, f"{path} is not valid TOML ({exc}). Fix: {_settings_fix(path)}"
    for key, value in data.items():
        if not isinstance(value, dict) and any(d.startswith(key + ".") for d in _DEFAULTS):
            return {}, (
                f"{path} has the wrong shape: [{key}] must be a table, found "
                f"{type(value).__name__}. Fix: {_settings_fix(path)}"
            )
    return data, None


#: What a setting reads as while its file is damaged. The most restrictive value
#: of each dial that gates what the platform may do on its own. Damage must not
#: be a way to a looser posture than the operator last chose.
_SAFE_ON_DAMAGE: dict[str, Any] = {
    "raci.trust": 1,
    "raci.preset": "strict",
    "autonomy.enabled": False,
    "routing.sensitivity": "strict",
    "routing.local_only": True,
}


def _save_toml(path: Path, data: dict[str, Any]) -> None:
    from axiom.infra.state_integrity import atomic_write_text

    try:
        import tomli_w  # type: ignore[import]
    except ImportError:
        atomic_write_text(path, "\n".join(_dict_to_toml(data)) + "\n")
        return
    atomic_write_text(path, tomli_w.dumps(data))


def _dict_to_toml(data: dict[str, Any], prefix: str = "") -> list[str]:
    """Minimal TOML serializer for nested string/bool/int dicts."""
    lines: list[str] = []
    scalars = {k: v for k, v in data.items() if not isinstance(v, dict)}
    nested = {k: v for k, v in data.items() if isinstance(v, dict)}

    if prefix:
        lines.append(f"\n[{prefix}]")
    for k, v in scalars.items():
        if isinstance(v, bool):
            lines.append(f"{k} = {'true' if v else 'false'}")
        elif isinstance(v, str):
            lines.append(f'{k} = "{v}"')
        else:
            lines.append(f"{k} = {v}")
    for k, v in nested.items():
        section = f"{prefix}.{k}" if prefix else k
        lines += _dict_to_toml(v, prefix=section)
    return lines


def _flatten(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {}
    for k, v in data.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            result.update(_flatten(v, prefix=key))
        else:
            result[key] = v
    return result


def _unflatten(flat: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for dotted_key, value in flat.items():
        parts = dotted_key.split(".")
        d = result
        for part in parts[:-1]:
            d = d.setdefault(part, {})
        d[parts[-1]] = value
    return result


def coerce(key: str, raw: Any) -> Any:
    """A typed value from what a person (or a transport) wrote.

    The CLI's rules, in one place so every surface parses identically:
    true/yes and false/no are booleans, ``[a, b]`` is a list, a key whose
    default is a list takes a comma-separated list, an integer is an
    integer, anything else is the text. A non-string passes through.
    """
    if not isinstance(raw, str):
        return raw
    if raw.lower() in ("true", "yes"):
        return True
    if raw.lower() in ("false", "no"):
        return False
    if raw.startswith("[") and raw.endswith("]"):
        return [v.strip().strip("'\"") for v in raw[1:-1].split(",") if v.strip()]
    if isinstance(_DEFAULTS.get(key), list):
        return [v.strip() for v in raw.split(",") if v.strip()]
    try:
        return int(raw)
    except ValueError:
        return raw


class SettingsStore:
    """Merged view of global + project settings with read/write support."""

    def __init__(self) -> None:
        import logging

        log = logging.getLogger(__name__)
        self._problems: dict[str, str] = {}
        gpath = _get_global_settings_path()
        gdata, gproblem = _load_toml_checked(gpath)
        ppath = _PROJECT_SETTINGS_PATH
        pdata, pproblem = _load_toml_checked(ppath)
        self._global = _flatten(gdata)
        self._project = _flatten(pdata)
        for scope, problem in (("global", gproblem), ("project", pproblem)):
            if problem:
                self._problems[scope] = problem
                log.error(
                    "settings are damaged, so the restrictive values %s apply until it is "
                    "fixed: %s",
                    sorted(_SAFE_ON_DAMAGE),
                    problem,
                )
        # Applied in get()/all(), never merged into _global: _global is what gets
        # written back, and a safe override must not be persisted as a choice.
        self._safe: dict[str, Any] = dict(_SAFE_ON_DAMAGE) if self._problems else {}

    def _refuse_if_damaged(self, scope: str) -> None:
        if scope in self._problems:
            from axiom.infra.state_integrity import StateDamaged

            path = _get_global_settings_path() if scope == "global" else _PROJECT_SETTINGS_PATH
            raise StateDamaged(path, "is damaged, so it was not overwritten", _settings_fix(path))

    def get(self, key: str, default: Any = None) -> Any:
        if key in self._project:
            return self._project[key]
        if key in self._global:
            return self._global[key]
        if key in self._safe:
            return self._safe[key]
        return _DEFAULTS.get(key, default)

    def all(self) -> dict[str, Any]:
        merged = dict(_DEFAULTS)
        merged.update(self._safe)
        merged.update(self._global)
        merged.update(self._project)
        return merged

    def set(self, key: str, value: Any, scope: str = "project") -> None:
        self._refuse_if_damaged("global" if scope == "global" else "project")
        if scope == "global":
            self._global[key] = value
            _save_toml(_get_global_settings_path(), _unflatten(self._global))
        else:
            self._project[key] = value
            _save_toml(_PROJECT_SETTINGS_PATH, _unflatten(self._project))

    def reset(self, key: str, scope: str = "project") -> bool:
        self._refuse_if_damaged("global" if scope != "project" else "project")
        target = self._project if scope == "project" else self._global
        path = _PROJECT_SETTINGS_PATH if scope == "project" else _get_global_settings_path()
        if key in target:
            del target[key]
            _save_toml(path, _unflatten(target))
            return True
        return False


def autonomy_enabled() -> bool:
    """Master autonomy gate for heartbeat / background agents.

    Ships OFF: ``autonomy.enabled`` defaults to ``False`` (see ``_DEFAULTS``)
    so a fresh install runs NO autonomous heartbeats until an operator opts in
    — via ``axi settings set autonomy.enabled true`` or the onboarding
    interview. Checked at both the install choke point
    (``register_all_daemon_agents``) and the runtime one
    (``background_service_main``). See the autonomy-dial ADR.

    Accepts a bool or a truthy string (``"true"``/``"on"``/``"1"``/``"yes"``)
    since a hand-edited settings.toml may carry either.
    """
    # The site's agent policy (ADR-164 node file) outranks this switch: a node
    # whose site declared no agents runs none, whatever autonomy says.
    try:
        from axiom.infra import node_functions as _nf

        if _nf.load().agent_policy != "local":
            return False
    except Exception:  # noqa: BLE001 - an unreadable node file reads as a general install
        pass
    val = SettingsStore().get("autonomy.enabled", False)
    if isinstance(val, str):
        return val.strip().lower() in {"1", "true", "yes", "on"}
    return bool(val)
