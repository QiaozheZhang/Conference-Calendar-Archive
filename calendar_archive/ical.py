"""Small, dependency-free iCalendar component reader and writer.

The archive deliberately preserves component bodies instead of mapping them to a
lossy event model. Only top-level component boundaries and identifying
properties are interpreted.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from typing import Iterable


@dataclass(frozen=True)
class CalendarComponent:
    kind: str
    raw: str
    uid: str | None
    recurrence_id: str | None
    tzid: str | None

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.raw.encode("utf-8")).hexdigest()


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def unfold_lines(lines: Iterable[str]) -> list[str]:
    unfolded: list[str] = []
    for line in lines:
        if line.startswith((" ", "\t")) and unfolded:
            unfolded[-1] += line[1:]
        else:
            unfolded.append(line)
    return unfolded


def _property_name(line: str) -> str:
    head = line.split(":", 1)[0]
    return head.split(";", 1)[0].upper()


def _property_value(line: str) -> str | None:
    if ":" not in line:
        return None
    return line.split(":", 1)[1]


def direct_properties(raw_component: str) -> dict[str, list[str]]:
    """Return unfolded properties directly owned by a component.

    Nested VALARM/STANDARD/DAYLIGHT properties are intentionally excluded.
    """

    lines = unfold_lines(normalize_newlines(raw_component).split("\n"))
    result: dict[str, list[str]] = {}
    depth = 0
    for line in lines:
        upper = line.upper()
        if upper.startswith("BEGIN:"):
            depth += 1
            continue
        if upper.startswith("END:"):
            depth -= 1
            continue
        if depth != 1 or not line:
            continue
        name = _property_name(line)
        value = _property_value(line)
        if value is not None:
            result.setdefault(name, []).append(value)
    return result


def parse_calendar(text: str) -> list[CalendarComponent]:
    """Extract all top-level components from a VCALENDAR document.

    VEVENT, VTODO, VJOURNAL, VFREEBUSY, VTIMEZONE and unknown top-level
    components are all retained. Nested components remain inside their parent.
    """

    lines = normalize_newlines(text.lstrip("\ufeff")).split("\n")
    components: list[CalendarComponent] = []
    calendar_depth = 0
    saw_calendar = False
    closed_calendar = False
    capture: list[str] | None = None
    capture_depth = 0

    for line in lines:
        upper = line.upper()
        if capture is not None:
            capture.append(line)
            if upper.startswith("BEGIN:"):
                capture_depth += 1
            elif upper.startswith("END:"):
                capture_depth -= 1
                if capture_depth == 0:
                    raw = "\n".join(capture).rstrip("\n")
                    kind = capture[0].split(":", 1)[1].strip().upper()
                    props = direct_properties(raw)
                    components.append(
                        CalendarComponent(
                            kind=kind,
                            raw=raw,
                            uid=_first(props, "UID"),
                            recurrence_id=_first(props, "RECURRENCE-ID"),
                            tzid=_first(props, "TZID"),
                        )
                    )
                    capture = None
            continue

        if upper == "BEGIN:VCALENDAR":
            saw_calendar = True
            calendar_depth += 1
            continue
        if upper == "END:VCALENDAR":
            calendar_depth -= 1
            closed_calendar = calendar_depth == 0
            continue
        if calendar_depth == 1 and upper.startswith("BEGIN:"):
            capture = [line]
            capture_depth = 1

    if capture is not None:
        raise ValueError("unterminated iCalendar component")
    if not saw_calendar:
        raise ValueError("input is not a VCALENDAR document")
    if not closed_calendar or calendar_depth != 0:
        raise ValueError("unterminated VCALENDAR document")
    return components


def _first(properties: dict[str, list[str]], name: str) -> str | None:
    values = properties.get(name)
    return values[0] if values else None


def component_identity(source_id: str, component: CalendarComponent) -> str:
    """Build a stable archive key without semantically deduplicating sources."""

    if component.kind == "VTIMEZONE" and component.tzid:
        identity = f"TZID:{component.tzid}"
    elif component.uid:
        identity = f"UID:{component.uid}"
        if component.recurrence_id:
            identity += f"|RECURRENCE-ID:{component.recurrence_id}"
    else:
        identity = f"SHA256:{component.digest}"
    return f"{source_id}|{component.kind}|{identity}"


def public_uid(source_id: str, original_uid: str | None, archive_key: str) -> str:
    seed = f"{source_id}\0{original_uid or archive_key}".encode("utf-8")
    return f"cca-{hashlib.sha256(seed).hexdigest()}@conference-calendar-archive"


def _escape_text(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )


def fold_content_line(line: str) -> list[str]:
    """Fold a generated RFC 5545 content line at 75 UTF-8 octets."""

    if len(line.encode("utf-8")) <= 75:
        return [line]
    result: list[str] = []
    current = ""
    limit = 75
    for character in line:
        candidate = current + character
        if current and len(candidate.encode("utf-8")) > limit:
            result.append(current if not result else f" {current}")
            current = character
            limit = 74
        else:
            current = candidate
    if current:
        result.append(current if not result else f" {current}")
    return result


def add_archive_metadata(
    raw_component: str,
    *,
    source_id: str,
    source_name: str,
    archive_key: str,
    original_uid: str | None,
) -> str:
    """Give UID-bearing components a globally stable UID and provenance.

    The original body remains in archive.json. The published copy only changes
    UID to prevent collisions between feeds and adds X- properties.
    """

    lines = normalize_newlines(raw_component).split("\n")
    result: list[str] = []
    depth = 0
    index = 0
    inserted = False
    new_uid = public_uid(source_id, original_uid, archive_key)

    while index < len(lines):
        line = lines[index]
        upper = line.upper()
        if upper.startswith("BEGIN:"):
            depth += 1
            result.append(line)
            if depth == 1 and not original_uid:
                result.extend(
                    _metadata_lines(new_uid, source_id, source_name, original_uid)
                )
                inserted = True
            index += 1
            continue
        if upper.startswith("END:"):
            depth -= 1
            result.append(line)
            index += 1
            continue
        if depth == 1 and _property_name(line) == "UID":
            result.extend(_metadata_lines(new_uid, source_id, source_name, original_uid))
            inserted = True
            index += 1
            while index < len(lines) and lines[index].startswith((" ", "\t")):
                index += 1
            continue
        result.append(line)
        index += 1

    if not inserted:
        raise ValueError("could not add archive metadata to component")
    return "\r\n".join(result)


def _metadata_lines(
    new_uid: str,
    source_id: str,
    source_name: str,
    original_uid: str | None,
) -> list[str]:
    logical_lines = [
        f"UID:{new_uid}",
        f"X-ARCHIVE-SOURCE-ID:{_escape_text(source_id)}",
        f"X-ARCHIVE-SOURCE-NAME:{_escape_text(source_name)}",
    ]
    if original_uid:
        logical_lines.append(f"X-ORIGINAL-UID:{_escape_text(original_uid)}")
    lines: list[str] = []
    for line in logical_lines:
        lines.extend(fold_content_line(line))
    return lines


def serialize_calendar(
    components: Iterable[str],
    *,
    calendar_name: str,
    product_id: str = "-//Conference Calendar Archive//EN",
) -> str:
    logical_header = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"PRODID:{product_id}",
        f"X-WR-CALNAME:{_escape_text(calendar_name)}",
    ]
    body: list[str] = []
    for line in logical_header:
        body.extend(fold_content_line(line))
    for component in components:
        body.extend(normalize_newlines(component).strip("\n").split("\n"))
    body.append("END:VCALENDAR")
    return "\r\n".join(body) + "\r\n"
