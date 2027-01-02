# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0

"""A person's channel policy (ADR-074) and a site's notices file (prd-notices NT-CF-3).

Two kinds of communications configuration live here.

**Guided channel policy (ADR-074).**

The Axiom configuration assistant (AXI) uses these to help a user assemble a
``ChannelPolicy`` without hand-writing rules: it offers *generally useful
situation templates* given the channels the user actually has, and asks the
questions needed to fill them in. NL (typed or verbalized) maps a user's
words onto these answers; this module is the structured target + question set.

**A site's notices file (prd-notices NT-CF-3 to NT-CF-5, NT-SN-4).** One TOML file per
tenant, beside ``herald.toml`` (:func:`channel_config.site_file_path`), declares the
tenant's brand overlay, sender, people and recipients by role, on-call, watchers, schedule,
urgency thresholds per kind and opt-outs. It is validated against
``schemas/site.schema.json``: unknown keys are refused, every key is optional, and an empty
or missing file is the defaults of prd-notices section 10. It is read at send time, re-read
when it changes, and a file that does not validate serves the defaults (and says why once);
``axi notifications check`` reports it. The brand and sender resolve through the one message
brand resolver (:mod:`axiom.infra.message_brand`), as the site layer.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from .channel_policy import ChannelPolicy, ChannelRule, UserStatus


def _first_present(prefer: list[str], available: set[str]) -> tuple[str, ...]:
    return tuple(c for c in prefer if c in available)


def situation_templates(available: set[str]) -> dict[str, ChannelRule | None]:
    """Generally-useful scenario rules, parameterized by available channels.
    A template is None when the channels it needs aren't available."""
    mobile = _first_present(["imessage", "sms"], available)
    async_ = _first_present(["slack", "teams", "inbox"], available)
    quiet = _first_present(["inbox", "imessage"], available)
    return {
        # urgent always breaks through to mobile
        "critical_breakthrough": ChannelRule(channels=mobile or async_, min_priority="critical"),
        # presenting / focus → terse, mobile, low-interrupt
        "presenting": ChannelRule(
            channels=mobile or async_, status=(UserStatus.PRESENTING, UserStatus.FOCUS)
        ),
        # in a meeting → async, no phone buzz
        "in_meeting": ChannelRule(channels=async_, status=(UserStatus.IN_MEETING,)),
        # off-hours / vacation → defer to async/quiet
        "off_hours": ChannelRule(
            channels=quiet or async_, status=(UserStatus.OFF_HOURS, UserStatus.VACATION)
        ),
        # away from desk → mobile
        "away": ChannelRule(channels=mobile or async_, status=(UserStatus.AWAY,)),
    }


def config_questions(available: set[str]) -> list[str]:
    """The questions AXI asks to assemble a policy, grounded in real channels."""
    chans = ", ".join(sorted(available)) or "(none configured yet)"
    return [
        f"Your available channels are: {chans}. Which should be your default for routine updates?",
        "Which channel must always reach you for *critical* alerts (it'll break through any status)?",
        "When you're presenting or heads-down, should I hold non-urgent messages and only text the urgent ones?",
        "After hours or on vacation, should routine messages wait in an async inbox until you're back?",
        "Any topics or projects that should always route to a specific channel (e.g. incidents → Slack)?",
        "Anyone whose messages should reach you on a particular channel regardless of status?",
    ]


def policy_from_answers(answers: dict, available: set[str]) -> ChannelPolicy:
    """Assemble a ChannelPolicy from answered template choices.

    ``answers`` keys (all optional): default (channel), critical (channel),
    presenting (bool), defer_off_hours (bool), topic_routes ({topic: channel}).
    AXI/NL fills these; this turns them into ordered rules (breakthrough first).
    """
    tmpl = situation_templates(available)
    rules: list[ChannelRule] = []
    if answers.get("critical"):
        rules.append(ChannelRule(channels=(answers["critical"],), min_priority="critical"))
    elif tmpl["critical_breakthrough"] and tmpl["critical_breakthrough"].channels:
        rules.append(tmpl["critical_breakthrough"])
    if answers.get("presenting", True) and tmpl["presenting"] and tmpl["presenting"].channels:
        rules.append(tmpl["presenting"])
    if answers.get("defer_off_hours", True) and tmpl["off_hours"] and tmpl["off_hours"].channels:
        rules.append(tmpl["off_hours"])
    for topic, chan in (answers.get("topic_routes") or {}).items():
        rules.append(ChannelRule(channels=(chan,), topics=(topic,)))
    default = answers.get("default") or next(
        iter(_first_present(["slack", "teams", "inbox", "imessage"], available)), "inbox"
    )
    return ChannelPolicy(default_channels=(default,), rules=tuple(rules))


# ── A site's notices file (prd-notices NT-CF-3 to NT-CF-5, NT-SN-4) ──────────────────────

_log = logging.getLogger(__name__)

SITE_SCHEMA_PATH = Path(__file__).parent / "schemas" / "site.schema.json"

#: prd-notices section 10: weekly, cold start Tuesday 9:30 in each person's own time zone.
DEFAULT_DIGEST = "weekly"
DEFAULT_COLD_START = "Tue 09:30"
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

#: The site file's names for the brand resolver's fields (:data:`message_brand.BRAND_FIELDS`).
_BRAND_KEYS = {
    "name": "name",
    "accent": "accent",
    "accent_dark": "accent_dark",
    "wordmark": "wordmark_url",
    "wordmark_alt": "wordmark_alt",
    "footer": "footer_text",
    "support_contact": "support_contact",
}
_SENDER_KEYS = {"address": "sender_address", "display": "sender_display", "reply_to": "reply_to"}

_DURATION = re.compile(r"^([1-9][0-9]*)(m|h|d)$")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


class SiteFileError(ValueError):
    """A notices file that does not validate. It serves the defaults, and ``check`` fails."""


def site_schema() -> dict:
    """The schema Axiom ships for a site's notices file (NT-CF-4)."""
    return json.loads(SITE_SCHEMA_PATH.read_text(encoding="utf-8"))


def parse_duration(text: str) -> timedelta:
    """``30m``, ``120h``, ``5d``."""
    m = _DURATION.match(str(text).strip())
    if not m:
        raise ValueError(f"not a duration like 30m, 120h or 5d: {text!r}")
    return timedelta(**{_UNITS[m.group(2)]: int(m.group(1))})


def _hhmm(text: str) -> time:
    hour, minute = (int(p) for p in text.split(":"))
    return time(hour, minute)


@dataclass(frozen=True)
class Person:
    """What belongs to a person, not their role (NT-TN-15)."""

    id: str
    timezone: str = "UTC"
    working_hours: tuple[time, time] | None = None
    quiet_days: tuple[int, ...] = ()  # Monday is 0


@dataclass(frozen=True)
class SiteConfig:
    """One tenant's notices file, parsed. ``SiteConfig()`` is the defaults (section 10)."""

    tenant: str = ""
    path: str = ""  # "" when no file was read
    brand: Mapping[str, str] = field(default_factory=dict)
    sender: Mapping[str, str] = field(default_factory=dict)
    people: Mapping[str, Person] = field(default_factory=dict)
    roles: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    on_call: tuple[dict, ...] = ()
    watchers: tuple[dict, ...] = ()
    digest: str = DEFAULT_DIGEST
    cold_start: str = DEFAULT_COLD_START
    thresholds: Mapping[str, timedelta] = field(default_factory=dict)
    opt_outs: tuple[tuple[str, date | None], ...] = ()

    def brand_layer(self) -> dict[str, str]:
        """The site's brand layer in the resolver's field names: brand and sender."""
        return {**self.brand, **self.sender}

    def person(self, pid: str) -> Person:
        return self.people.get(pid) or Person(id=pid)

    def cadence_for(self, pid: str):
        """When *pid*'s weekly digest comes: the cold start in their own time zone, moved
        off their quiet days and into their working hours (NT-SL-4), or off."""
        from .incidents.weekly import Cadence

        if self.digest == "off":
            return Cadence(off=True)
        person = self.person(pid)
        cadence = Cadence.parse(self.cold_start, timezone=person.timezone)
        weekday, at = cadence.weekday, cadence.at
        if person.quiet_days and len(person.quiet_days) < 7:
            while weekday in person.quiet_days:
                weekday = (weekday + 1) % 7
        if person.working_hours is not None:
            start, end = person.working_hours
            if not (start <= at < end):
                at = start
        return Cadence(timezone=person.timezone, weekday=weekday, at=at)

    def holders(self) -> list[str]:
        """Everyone who holds a role, in the order declared."""
        return list(dict.fromkeys(p for people in self.roles.values() for p in people))

    def digest_people(self) -> tuple[dict, dict[str, frozenset[str]]]:
        """Each role holder's cadence, and what each reads: what is addressed to them and to
        every role they hold. Empty when the file declares no recipients."""
        cadences, covers = {}, {}
        for pid in self.holders():
            cadences[pid] = self.cadence_for(pid)
            covers[pid] = frozenset(
                {pid} | {f"@{role}" for role, people in self.roles.items() if pid in people}
            )
        return cadences, covers

    def threshold(self, kind: str) -> timedelta | None:
        """The site's ``urgent_after`` for *kind* (``area.kind``), by full or bare name."""
        if kind in self.thresholds:
            return self.thresholds[kind]
        return self.thresholds.get(kind.rsplit(".", 1)[-1])

    def opted_out(self, kind: str, now: datetime) -> bool:
        """Whether *kind* is opted out at the UTC instant *now* (``until`` is a UTC date,
        inclusive)."""
        from .times import as_utc

        now = as_utc(now, "now")
        bare = kind.rsplit(".", 1)[-1]
        for name, until in self.opt_outs:
            if name in (kind, bare) and (until is None or now.date() <= until):
                return True
        return False


def _jsonable(value: Any) -> Any:
    """TOML dates and times as ISO strings, so the JSON schema can check them."""
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, (date, time)):
        return value.isoformat()
    return value


def _schema_errors(doc: dict) -> list[str]:
    from jsonschema import Draft202012Validator

    out = []
    validator = Draft202012Validator(site_schema())
    for err in sorted(validator.iter_errors(doc), key=lambda e: list(e.absolute_path)):
        where = ".".join(str(p) for p in err.absolute_path) or "(top level)"
        if err.validator == "additionalProperties":
            extra = sorted(set(err.instance) - set(err.schema.get("properties", {})))
            out.append(f"{where}: unknown key(s) {', '.join(extra)}")
        else:
            out.append(f"{where}: {err.message}")
    return out


def parse_site(text_or_doc: str | dict, *, tenant: str = "", where: str = "") -> SiteConfig:
    """A notices file's text (or parsed TOML), validated; raise :class:`SiteFileError`."""
    import tomllib

    label = where or "notices file"
    if isinstance(text_or_doc, str):
        try:
            doc = tomllib.loads(text_or_doc)
        except tomllib.TOMLDecodeError as exc:
            raise SiteFileError(f"{label}: not valid TOML: {exc}") from exc
    else:
        doc = text_or_doc
    doc = _jsonable(doc)
    errors = _schema_errors(doc)
    if errors:
        raise SiteFileError(f"{label}: " + "; ".join(errors))

    problems: list[str] = []
    people: dict[str, Person] = {}
    for row in doc.get("people", []):
        pid = row["id"]
        if pid in people:
            problems.append(f"people: {pid} is declared twice")
        tz = row.get("timezone", "UTC")
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(tz)
        except Exception:  # noqa: BLE001 - any unknown zone is the file's problem
            problems.append(f"people: {pid}: unknown time zone {tz!r}")
        hours = None
        if "working_hours" in row:
            try:
                start, end = (_hhmm(p) for p in row["working_hours"].split("-"))
                if not start < end:
                    raise ValueError
                hours = (start, end)
            except ValueError:
                problems.append(
                    f"people: {pid}: working_hours {row['working_hours']!r} is not a day's span"
                )
        quiet = tuple(sorted(WEEKDAYS.index(d) for d in row.get("quiet_days", [])))
        people[pid] = Person(id=pid, timezone=tz, working_hours=hours, quiet_days=quiet)

    roles: dict[str, tuple[str, ...]] = {}
    for row in doc.get("recipients", []):
        role = row["role"]
        roles[role] = tuple(dict.fromkeys((*roles.get(role, ()), *row["people"])))

    schedule = doc.get("schedule", {})
    cold_start = schedule.get("cold_start", DEFAULT_COLD_START)
    try:
        _hhmm(cold_start.split()[1])
    except ValueError:
        problems.append(f"schedule: cold_start {cold_start!r} is not a time of day")

    thresholds = {
        kind: parse_duration(block["urgent_after"])
        for kind, block in doc.get("urgency", {}).items()
        if "urgent_after" in block
    }
    opt_outs = []
    for row in doc.get("opt_out", []):
        until = row.get("until")
        try:
            opt_outs.append((row["kind"], date.fromisoformat(until) if until else None))
        except ValueError:
            problems.append(f"opt_out: {row['kind']}: until {until!r} is not a date")
    if problems:
        raise SiteFileError(f"{label}: " + "; ".join(problems))

    return SiteConfig(
        tenant=tenant,
        path=where,
        brand={_BRAND_KEYS[k]: v for k, v in doc.get("brand", {}).items()},
        sender={_SENDER_KEYS[k]: v for k, v in doc.get("sender", {}).items()},
        people=people,
        roles=roles,
        on_call=tuple(doc.get("on_call", [])),
        watchers=tuple(doc.get("watchers", [])),
        digest=schedule.get("digest", DEFAULT_DIGEST),
        cold_start=cold_start,
        thresholds=thresholds,
        opt_outs=tuple(opt_outs),
    )


def read_site(tenant: str = "", *, path: Path | None = None) -> SiteConfig:
    """*tenant*'s notices file (or the file at *path*), raising :class:`SiteFileError` when
    it does not validate. No file is the defaults."""
    import tomllib

    from .channel_config import read_toml, site_file_path

    target = path if path is not None else site_file_path(tenant)
    try:
        doc = read_toml(target)
    except tomllib.TOMLDecodeError as exc:
        raise SiteFileError(f"{target}: not valid TOML: {exc}") from exc
    except OSError as exc:
        raise SiteFileError(f"{target}: cannot be read: {exc}") from exc
    if doc is None:
        return SiteConfig(tenant=tenant)
    return parse_site(doc, tenant=tenant, where=str(target))


_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple, SiteConfig]] = {}


def load_site(tenant: str = "") -> SiteConfig:
    """*tenant*'s notices file at send time, re-read when it changes. Never raises: a file
    that does not validate serves the defaults and says why once per state of the file."""
    from .channel_config import site_file_path

    try:
        path = site_file_path(tenant)
        st = path.stat()
        sig: tuple = (st.st_mtime_ns, st.st_ino, st.st_size)
    except FileNotFoundError:
        return SiteConfig(tenant=tenant)
    except (OSError, ValueError) as exc:
        _log.warning("notices file for tenant %r unreadable; defaults: %s", tenant, exc)
        return SiteConfig(tenant=tenant)
    key = str(path)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None and hit[0] == sig:
            return hit[1]
    try:
        site = read_site(tenant)
    except SiteFileError as exc:
        _log.warning("notices file serves the defaults: %s", exc)
        site = SiteConfig(tenant=tenant, path=key)
    with _LOCK:
        _CACHE[key] = (sig, site)
    return site


def thresholds_for(tenant: str = "") -> Mapping[str, timedelta]:
    """The tenant's urgency thresholds, the stage's ``thresholds`` seam (NT-CF-5)."""
    return load_site(tenant).thresholds


def brand_for(tenant: str = "", *, site: SiteConfig | None = None):
    """The tenant's message brand: Axiom, the domain product, then the site, whose layer is
    the tenants registry's ``[tenant.brand]`` under this file's brand and sender."""
    from axiom.infra.message_brand import message_brand_for

    site = site if site is not None else load_site(tenant)
    return message_brand_for(tenant, overlay=site.brand_layer())


def sender_for(tenant: str = "", *, site: SiteConfig | None = None) -> dict[str, str]:
    """Who *tenant*'s messages come from (NT-SN-4): the tenant's layer, else the Axiom base.

    Never the node's own sender (``herald.toml`` ``[sender]``, the email channel's From and
    Reply-To) and never another tenant's. ``address`` empty means no tenant sender is
    declared; ``source`` names the layer the address came from."""
    brand = brand_for(tenant, site=site)
    return {
        "address": brand.sender_address,
        "display": brand.sender_display,
        "reply_to": brand.reply_to,
        "source": brand.sources.get("sender_address", "axiom"),
    }


def _tenants_to_check() -> list[str]:
    from axiom.infra import tenants

    from .channel_config import site_file_tenants

    return ["", *sorted(set(site_file_tenants()) | set(tenants.ids()))]


def check_site(
    tenant: str = "",
    *,
    path: Path | None = None,
    kinds: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """What ``notifications check`` reports for one tenant's notices file (NT-CF-4).

    ``errors`` fail the check: the file does not validate, a declared brand value cannot be
    used, or a threshold is outside its kind's bounds. ``warnings`` and ``notes`` do not."""
    from .channel_config import site_file_path
    from .incidents.urgency import declared_kinds, with_threshold
    from .times import say_duration, say_instant

    target = path if path is not None else site_file_path(tenant)
    report: dict[str, Any] = {
        "tenant": tenant or "(this node)",
        "file": str(target),
        "exists": target.exists(),
        "errors": [],
        "warnings": [],
        "notes": [],
    }
    try:
        site = read_site(tenant, path=path)
    except SiteFileError as exc:
        text = str(exc).split(": ", 1)[-1]
        report["errors"] = [e for e in text.split("; ") if e]
        report["ok"] = False
        return report
    if not report["exists"]:
        report["notes"].append("no notices file: the defaults apply (prd-notices section 10)")

    brand = brand_for(tenant, site=site)
    report["errors"] += [n.split(": ", 1)[1] for n in brand.notes if n.startswith("site: ")]

    known = dict(kinds) if kinds is not None else dict(declared_kinds())
    for name, after in site.thresholds.items():
        matches = [k for k in known if k == name or k.rsplit(".", 1)[-1] == name]
        if not matches:
            report["warnings"].append(
                f"urgency.{name}: no kind by that name is declared on this node; "
                "the threshold applies once one is"
            )
        for k in matches:
            _, refused = with_threshold(known[k], after)
            if refused:
                report["errors"].append(f"urgency.{name}: {refused}")

    for role, people in site.roles.items():
        for pid in people:
            if pid not in site.people:
                report["warnings"].append(
                    f"recipients.{role}: {pid} is not in [[people]]; their digest uses UTC "
                    "and no working hours or quiet days"
                )
    now = datetime.now(UTC)
    for pid in site.holders():
        cadence = site.cadence_for(pid)
        if not cadence.off:
            said = f"{WEEKDAYS[cadence.weekday]} {cadence.at:%H:%M}"
            if said != site.cold_start:
                report["notes"].append(
                    f"{pid}: the cold start {site.cold_start} falls outside their working "
                    f"hours or on a quiet day; their next digest comes "
                    f"{say_instant(cadence.next_slot(now), cadence.zone)}"
                )
    if site.sender and not site.sender.get("sender_address"):
        report["warnings"].append(
            "sender: no address; messages are sent from the Axiom base, not the site"
        )
    if site.sender.get("sender_address") and not site.sender.get("reply_to"):
        report["warnings"].append("sender: no reply_to; replies have no inbox HERALD reads")
    for key, declared in (("on_call", site.on_call), ("watchers", site.watchers)):
        if declared:
            report["notes"].append(f"{key}: validated; not acted on yet (prd-notices P6.12, P6.13)")
    if site.opt_outs:
        report["notes"].append("opt_out: validated; not acted on yet (prd-notices P6.15)")

    report["resolved"] = {
        "sender": sender_for(tenant, site=site),
        "brand": {"name": brand.name, "accent": brand.accent, "layers": list(brand.layers)},
        "digest": site.digest,
        "cold_start": site.cold_start,
        "roles": {role: list(people) for role, people in site.roles.items()},
        "urgency": {k: say_duration(v) for k, v in site.thresholds.items()},
    }
    report["ok"] = not report["errors"]
    return report


def check_sites(tenant: str | None = None, *, path: Path | None = None) -> list[dict[str, Any]]:
    """``check_site`` for one tenant, one file, or every tenant this node knows."""
    if path is not None:
        return [check_site(tenant or "", path=path)]
    if tenant is not None:
        return [check_site(tenant)]
    from axiom.infra import tenants

    registered = tenants.ids()
    out = []
    for tid in _tenants_to_check():
        report = check_site(tid)
        if tid and registered and tid not in registered:
            report["warnings"].append(f"{tid} is not a tenant this node serves")
        out.append(report)
    return out


__all__ = [
    "DEFAULT_COLD_START",
    "DEFAULT_DIGEST",
    "SITE_SCHEMA_PATH",
    "Person",
    "SiteConfig",
    "SiteFileError",
    "brand_for",
    "check_site",
    "check_sites",
    "config_questions",
    "load_site",
    "parse_duration",
    "parse_site",
    "policy_from_answers",
    "read_site",
    "sender_for",
    "site_schema",
    "situation_templates",
    "thresholds_for",
]
