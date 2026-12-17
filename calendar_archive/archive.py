"""Stateful feed synchronization and append-only history."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .ical import (
    CalendarComponent,
    add_archive_metadata,
    component_identity,
    parse_calendar,
    serialize_calendar,
)


STATE_VERSION = 1
DEFAULT_MAX_FEED_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    url: str
    enabled: bool = True


@dataclass(frozen=True)
class FetchResult:
    status: int
    text: str | None
    etag: str | None = None
    last_modified: str | None = None


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent, text=True
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    atomic_write_text(
        path,
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )


def resolve_sources(config: dict[str, Any], environment: dict[str, str]) -> list[Source]:
    secret_mapping: dict[str, str] = {}
    raw_mapping = environment.get("CALENDAR_SOURCE_URLS", "").strip()
    if raw_mapping:
        parsed = json.loads(raw_mapping)
        if not isinstance(parsed, dict):
            raise ValueError("CALENDAR_SOURCE_URLS must be a JSON object")
        secret_mapping = {str(key): str(value) for key, value in parsed.items()}

    result: list[Source] = []
    seen_ids: set[str] = set()
    for item in config.get("sources", []):
        if not isinstance(item, dict):
            raise ValueError("every source entry must be an object")
        source_id = str(item.get("id", "")).strip()
        if not source_id or not all(ch.isalnum() or ch in "-_" for ch in source_id):
            raise ValueError(f"invalid source id: {source_id!r}")
        if source_id in seen_ids:
            raise ValueError(f"duplicate source id: {source_id}")
        seen_ids.add(source_id)

        enabled = bool(item.get("enabled", True))
        url = str(item.get("url", "")).strip()
        url_env = str(item.get("url_env", "")).strip()
        if not url and url_env:
            url = environment.get(url_env, "").strip()
        if not url:
            url = secret_mapping.get(source_id, "").strip()
        if enabled and not url:
            raise ValueError(
                f"source {source_id!r} has no URL; set url, url_env, or "
                "CALENDAR_SOURCE_URLS"
            )
        if url and not url.lower().startswith(("https://", "http://")):
            raise ValueError(f"source {source_id!r} URL must use HTTP or HTTPS")
        result.append(
            Source(
                id=source_id,
                name=str(item.get("name") or source_id),
                url=url,
                enabled=enabled,
            )
        )
    return result


def fetch_source(
    source: Source,
    cache: dict[str, Any],
    *,
    timeout: int = 30,
    max_bytes: int = DEFAULT_MAX_FEED_BYTES,
) -> FetchResult:
    headers = {
        "Accept": "text/calendar, text/plain;q=0.9, */*;q=0.1",
        "User-Agent": "conference-calendar-archive/0.1",
    }
    if cache.get("etag"):
        headers["If-None-Match"] = str(cache["etag"])
    if cache.get("last_modified"):
        headers["If-Modified-Since"] = str(cache["last_modified"])

    request = Request(source.url, headers=headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            declared_length = response.headers.get("Content-Length")
            if declared_length and int(declared_length) > max_bytes:
                raise ValueError(f"feed exceeds {max_bytes} bytes")
            payload = response.read(max_bytes + 1)
            if len(payload) > max_bytes:
                raise ValueError(f"feed exceeds {max_bytes} bytes")
            return FetchResult(
                status=int(response.status),
                text=payload.decode("utf-8-sig"),
                etag=response.headers.get("ETag"),
                last_modified=response.headers.get("Last-Modified"),
            )
    except HTTPError as error:
        if error.code == 304:
            return FetchResult(status=304, text=None)
        raise RuntimeError(f"HTTP {error.code}") from error
    except URLError as error:
        raise RuntimeError(str(error.reason)) from error


def initial_state(calendar_name: str) -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "calendar_name": calendar_name,
        "source_cache": {},
        "components": {},
    }


def ensure_state(state: dict[str, Any], calendar_name: str) -> dict[str, Any]:
    if not state:
        return initial_state(calendar_name)
    if state.get("version") != STATE_VERSION:
        raise ValueError(f"unsupported state version: {state.get('version')!r}")
    state.setdefault("source_cache", {})
    state.setdefault("components", {})
    state["calendar_name"] = calendar_name
    return state


def merge_component(
    state: dict[str, Any],
    source: Source,
    component: CalendarComponent,
    observed_at: str,
) -> bool:
    key = component_identity(source.id, component)
    digest = component.digest
    components = state["components"]
    existing = components.get(key)

    if existing and existing.get("current_sha256") == digest:
        return False

    version = {
        "observed_at": observed_at,
        "sha256": digest,
        "raw": component.raw,
    }
    if existing:
        existing.setdefault("versions", []).append(version)
        existing["current_sha256"] = digest
        existing["updated_at"] = observed_at
        existing["original_uid"] = component.uid
        existing["recurrence_id"] = component.recurrence_id
        existing["tzid"] = component.tzid
        return True

    components[key] = {
        "source_id": source.id,
        "source_name": source.name,
        "kind": component.kind,
        "original_uid": component.uid,
        "recurrence_id": component.recurrence_id,
        "tzid": component.tzid,
        "first_seen_at": observed_at,
        "updated_at": observed_at,
        "current_sha256": digest,
        "versions": [version],
    }
    return True


def merge_feed(
    state: dict[str, Any],
    source: Source,
    feed_text: str,
    observed_at: str,
) -> int:
    changes = 0
    for component in parse_calendar(feed_text):
        if merge_component(state, source, component, observed_at):
            changes += 1
    return changes


def current_raw(record: dict[str, Any]) -> str:
    versions = record.get("versions", [])
    if not versions:
        raise ValueError("component record has no versions")
    return str(versions[-1]["raw"])


def render_archive(state: dict[str, Any]) -> str:
    records: list[tuple[str, dict[str, Any]]] = sorted(
        state["components"].items(),
        key=lambda item: (
            0 if item[1].get("kind") == "VTIMEZONE" else 1,
            item[1].get("source_id", ""),
            item[1].get("kind", ""),
            item[0],
        ),
    )

    # A VCALENDAR should not publish conflicting VTIMEZONE definitions with the
    # same TZID. Preserve every version in archive.json, but emit the newest
    # observed definition for each TZID.
    latest_timezone: dict[str, tuple[str, dict[str, Any]]] = {}
    normal: list[tuple[str, dict[str, Any]]] = []
    for key, record in records:
        if record.get("kind") == "VTIMEZONE" and record.get("tzid"):
            tzid = str(record["tzid"])
            candidate = latest_timezone.get(tzid)
            if candidate is None or str(record.get("updated_at", "")) > str(
                candidate[1].get("updated_at", "")
            ):
                latest_timezone[tzid] = (key, record)
        else:
            normal.append((key, record))

    output_components: list[str] = []
    seen_timezone_hashes: set[str] = set()
    for key, record in sorted(latest_timezone.values(), key=lambda item: item[0]):
        raw = current_raw(record)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        if digest not in seen_timezone_hashes:
            output_components.append(raw)
            seen_timezone_hashes.add(digest)

    for key, record in normal:
        raw = current_raw(record)
        output_components.append(
            add_archive_metadata(
                raw,
                source_id=str(record["source_id"]),
                source_name=str(record["source_name"]),
                archive_key=key,
                original_uid=record.get("original_uid"),
            )
        )

    return serialize_calendar(
        output_components,
        calendar_name=str(state.get("calendar_name") or "Conference Calendar Archive"),
    )


def synchronize(
    *,
    config_path: Path,
    state_path: Path,
    output_path: Path,
    environment: dict[str, str] | None = None,
    observed_at: str | None = None,
    timeout: int = 30,
    fetcher=fetch_source,
) -> tuple[int, list[str]]:
    environment = environment if environment is not None else dict(os.environ)
    config = load_json(config_path)
    calendar_name = str(config.get("calendar_name") or "Conference Calendar Archive")
    state = ensure_state(load_json(state_path), calendar_name)
    sources = resolve_sources(config, environment)
    observed_at = observed_at or utc_now()
    total_changes = 0
    errors: list[str] = []

    for source in sources:
        if not source.enabled:
            continue
        for record in state["components"].values():
            if record.get("source_id") == source.id and record.get("source_name") != source.name:
                record["source_name"] = source.name
                total_changes += 1
        cache = state["source_cache"].get(source.id, {})
        try:
            result = fetcher(source, cache, timeout=timeout)
            if result.status == 304:
                continue
            if result.status != 200 or result.text is None:
                raise RuntimeError(f"unexpected HTTP status {result.status}")
            total_changes += merge_feed(state, source, result.text, observed_at)
            new_cache = {
                key: value
                for key, value in {
                    "etag": result.etag,
                    "last_modified": result.last_modified,
                }.items()
                if value
            }
            if new_cache != cache:
                state["source_cache"][source.id] = new_cache
                total_changes += 1
        except Exception as error:  # Keep other sources and all archived data.
            errors.append(f"{source.id}: {error}")

    rendered = render_archive(state)
    previous_state = load_json(state_path)
    if state != previous_state:
        atomic_write_json(state_path, state)
    previous_output = (
        output_path.read_bytes().decode("utf-8") if output_path.exists() else None
    )
    if rendered != previous_output:
        atomic_write_text(output_path, rendered)
    return total_changes, errors
