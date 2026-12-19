# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Stage 1: Deterministic entity extraction — no LLM required.

Extracts entities and relationships from document text using
regex patterns, heading structure, and metadata parsing.
Operates on FULL document text, not chunks.

Extracts:
- Document cross-references (NUREG, CFR, ORNL, IAEA, etc.)
- Persons (author lines in headers)
- Quantities with units, calendar dates, tagged equipment (generic; a consumer
  registers its own units with ``register_units``)
- Section boundaries (headings, regulatory sections)
- REFERENCES edges between documents
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from axiom.graph.schema import Edge, Entity
from axiom.rag.semantic_chunker import SemanticBoundary, detect_boundaries


@dataclass
class ExtractionResult:
    """Output of a deterministic extraction pass."""

    entities: list[Entity] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    boundaries: list[SemanticBoundary] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Cross-reference patterns
# ---------------------------------------------------------------------------

_CROSS_REF_PATTERNS = [
    # NRC documents
    (r"NUREG-CR-\d+", "Document"),
    (r"NUREG-\d+", "Document"),
    (r"Reg(?:ulatory\s+)?Guide[\s-]+\d+\.\d+", "Procedure"),
    # Code of Federal Regulations
    (r"10\s*CFR\s+\d+\.\d+", "Procedure"),
    (r"10\s*CFR\s+Part\s+\d+", "Procedure"),
    # ORNL reports
    (r"ORNL-TM-\d+", "Document"),
    (r"ORNL-CF-\d+-\d+-\d+", "Document"),
    (r"ORNL-\d+", "Document"),
    # ANL, BNL, INL reports
    (r"ANL-\d+", "Document"),
    (r"BNL-\d+", "Document"),
    (r"INL/EXT-\d+-\d+", "Document"),
    # IAEA
    (r"IAEA-SSR-\d+", "Procedure"),
    (r"IAEA-TECDOC-\d+", "Document"),
    # DOE
    (r"DOE-STD-\d+-\d+", "Procedure"),
    # EIR (Swiss)
    (r"EIR-\d+", "Document"),
    # PNL (Pacific Northwest)
    (r"PNL-\d+", "Document"),
]


def extract_cross_references(text: str) -> list[Entity]:
    """Extract document cross-references from text."""
    entities = []
    seen = set()

    for pattern, label in _CROSS_REF_PATTERNS:
        for match in re.finditer(pattern, text):
            name = match.group(0).strip()
            if name not in seen:
                seen.add(name)
                entities.append(
                    Entity(
                        label=label,
                        name=name,
                        provenance="extracted",
                        confidence=1.0,
                    )
                )

    return entities


# ---------------------------------------------------------------------------
# Person extraction (from document header)
# ---------------------------------------------------------------------------

_PERSON_PATTERNS = [
    # "M. W. Rosenthal, Program Director"
    r"([A-Z]\.\s*[A-Z]?\.\s*[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?),\s*([\w\s]+Director|[\w\s]+Associate)",
    # "John Smith, Author"
    r"([A-Z][a-z]+\s+[A-Z][a-z]+),\s*(Author|Editor|Reviewer|Contributor)",
]


def extract_persons(text: str) -> list[Entity]:
    """Extract person entities from document text."""
    entities = []
    seen = set()

    # Only search the first ~2000 chars (header area)
    header = text[:2000]

    for pattern in _PERSON_PATTERNS:
        for match in re.finditer(pattern, header):
            name = match.group(1).strip()
            role = match.group(2).strip() if match.lastindex >= 2 else ""
            if name not in seen:
                seen.add(name)
                entities.append(
                    Entity(
                        label="Person",
                        name=name,
                        properties={"role": role},
                        provenance="extracted",
                        confidence=0.9,
                    )
                )

    return entities


# ---------------------------------------------------------------------------
# Quantities, dates and tagged equipment (domain-agnostic)
# ---------------------------------------------------------------------------

#: Units recognised after a number, or alone in parentheses (an axis label). Generic SI and everyday
#: units only; a consumer layer adds its own with :func:`register_units`. Words that are also
#: common English after a number ("2 in", "3 t", "5 d") are left out on purpose.
_BASE_UNITS: tuple[str, ...] = (
    # power, energy, electrical
    "W", "kW", "MW", "GW", "mW", "Wh", "kWh", "MWh", "J", "kJ", "MJ", "eV", "keV", "MeV",
    "V", "kV", "mV", "A", "mA", "kA", "Ohm", "ohm", "Hz", "kHz", "MHz", "GHz",
    # temperature
    "K", "°C", "°F", "degC", "degF",
    # time
    "s", "ms", "us", "µs", "ns", "min", "h", "hr", "hrs",
    # length, area, volume
    "m", "cm", "mm", "µm", "um", "nm", "km", "ft", "m2", "m3", "cm3", "L", "mL",
    # mass, force, pressure
    "g", "kg", "mg", "N", "kN", "Pa", "kPa", "MPa", "bar", "mbar", "psi", "psig", "psia", "atm",
    # flow and rate
    "L/min", "L/s", "m3/h", "m3/s", "kg/s", "gpm", "rpm", "m/s",
    # money (a cost axis, a price) and ratio and data
    "cents", "cent", "$",
    "%", "ppm", "ppb", "dB", "B", "kB", "MB", "GB", "TB",
)
_extra_units: list[str] = []
_unit_res: tuple[re.Pattern[str], re.Pattern[str]] | None = None


def register_units(units: list[str] | tuple[str, ...]) -> None:
    """Add units a consumer layer writes (its own vocabulary stays in its repo)."""
    global _unit_res
    for u in units:
        if u and u not in _extra_units:
            _extra_units.append(u)
    _unit_res = None


def reset_units() -> None:
    """Back to the generic units only (tests)."""
    global _unit_res
    _extra_units.clear()
    _unit_res = None


def _unit_patterns() -> tuple[re.Pattern[str], re.Pattern[str]]:
    global _unit_res
    if _unit_res is None:
        units = sorted({*_BASE_UNITS, *_extra_units}, key=len, reverse=True)
        alt = "|".join(re.escape(u) for u in units)
        number = r"(?<![\w.\-])(-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+(?:\.\d+)?)"
        # The unit ends where a word would continue: "42.5 kW," is a quantity, "5 days" is not.
        # A compound unit is two known units over a slash (cents/kW, kg/s), kept as one unit.
        unit = r"((?:" + alt + r")(?:/(?:" + alt + r"))?)"
        valued = re.compile(number + r"\s?" + unit + r"(?![\w/])")
        alone = re.compile(r"\(" + unit + r"\)")
        _unit_res = (valued, alone)
    return _unit_res


def extract_quantities(text: str) -> list[Entity]:
    """Values with units (``42.5 kW``), and units named alone in parentheses (``Power (kW)``)."""
    valued, alone = _unit_patterns()
    out: list[Entity] = []
    seen: set[str] = set()
    for m in valued.finditer(text or ""):
        raw, unit = m.group(1), m.group(2)
        value = float(raw.replace(",", ""))
        name = f"{raw} {unit}"
        if name in seen:
            continue
        seen.add(name)
        out.append(Entity(label="Quantity", name=name, properties={"value": value, "unit": unit, "text": m.group(0)},
                          provenance="extracted", confidence=0.9))
    for m in alone.finditer(text or ""):
        unit = m.group(1)
        if unit in seen:
            continue
        seen.add(unit)
        out.append(Entity(label="Quantity", name=unit, properties={"value": None, "unit": unit, "text": m.group(0)},
                          provenance="extracted", confidence=0.7))
    return out


_MONTHS = {
    m: i + 1 for i, names in enumerate((
        ("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"), ("may",), ("june", "jun"),
        ("july", "jul"), ("august", "aug"), ("september", "sep", "sept"), ("october", "oct"),
        ("november", "nov"), ("december", "dec"),
    )) for m in names
}
_MONTH_ALT = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE_RES = (
    ("ymd", re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")),
    ("dmy", re.compile(r"\b(\d{1,2})\s+(" + _MONTH_ALT + r")\.?,?\s+(\d{4})\b", re.IGNORECASE)),
    ("mdy", re.compile(r"\b(" + _MONTH_ALT + r")\.?\s+(\d{1,2}),?\s+(\d{4})\b", re.IGNORECASE)),
)


def extract_dates(text: str) -> list[Entity]:
    """Calendar dates as people write them, each with its ISO form; impossible dates are skipped."""
    from datetime import date

    found: list[tuple[int, Entity]] = []
    seen: set[str] = set()
    for form, rx in _DATE_RES:
        for m in rx.finditer(text or ""):
            g = m.groups()
            try:
                if form == "ymd":
                    d = date(int(g[0]), int(g[1]), int(g[2]))
                elif form == "dmy":
                    d = date(int(g[2]), _MONTHS[g[1].lower()], int(g[0]))
                else:
                    d = date(int(g[2]), _MONTHS[g[0].lower()], int(g[1]))
            except (ValueError, KeyError):
                continue
            iso = d.isoformat()
            if iso in seen:
                continue
            seen.add(iso)
            found.append((m.start(), Entity(label="Date", name=iso, properties={"iso": iso, "text": m.group(0)},
                                            provenance="extracted", confidence=0.95)))
    return [e for _, e in sorted(found, key=lambda p: p[0])]


#: An equipment tag as written on drawings and panels: letters, a dash, a number (FV-101, P-7, TC-14).
_TAG_RE = re.compile(r"(?<![\w\-])([A-Z]{1,4}-\d{1,5}[A-Z]?)(?![\w\-])")


def extract_tags(text: str) -> list[Entity]:
    """Tagged equipment (``FV-101``), as Components. Document numbers are left to the cross-references."""
    refs = {e.name for e in extract_cross_references(text or "")}
    out: list[Entity] = []
    seen: set[str] = set()
    for m in _TAG_RE.finditer(text or ""):
        name = m.group(1)
        if name in seen or name in refs:
            continue
        seen.add(name)
        out.append(Entity(label="Component", name=name, properties={"text": name}, provenance="extracted",
                          confidence=0.6))
    return out


# ---------------------------------------------------------------------------
# Section boundary extraction
# ---------------------------------------------------------------------------


def extract_section_boundaries(text: str) -> list[SemanticBoundary]:
    """Extract section boundaries from document text."""
    return detect_boundaries(text)


# ---------------------------------------------------------------------------
# Full extraction pipeline
# ---------------------------------------------------------------------------


def extract_from_document(
    text: str,
    source_path: str,
    source_type: str = "markdown",
) -> ExtractionResult:
    """Stage 1: deterministic extraction from full document text.

    Returns entities, edges, and semantic boundaries.
    """
    result = ExtractionResult()

    # Document entity for the source itself
    result.entities.append(
        Entity(
            label="Document",
            name=source_path,
            properties={"source_type": source_type},
            source_path=source_path,
            provenance="extracted",
            confidence=1.0,
        )
    )

    # Cross-references → Document/Procedure entities + REFERENCES edges
    refs = extract_cross_references(text)
    for ref in refs:
        result.entities.append(ref)
        result.edges.append(
            Edge(
                rel_type="REFERENCES",
                from_name=source_path,
                from_label="Document",
                to_name=ref.name,
                to_label=ref.label,
                confidence=1.0,
                provenance="extracted",
            )
        )

    # Persons
    persons = extract_persons(text)
    for person in persons:
        result.entities.append(person)
        result.edges.append(
            Edge(
                rel_type="AUTHORED_BY",
                from_name=source_path,
                from_label="Document",
                to_name=person.name,
                to_label="Person",
                confidence=0.9,
                provenance="extracted",
            )
        )

    # Quantities, dates and tagged equipment: what a figure or a reading names
    result.entities.extend(extract_quantities(text))
    result.entities.extend(extract_dates(text))
    result.entities.extend(extract_tags(text))

    # Section boundaries
    result.boundaries = extract_section_boundaries(text)

    return result
