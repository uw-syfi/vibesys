#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
"""The tables, and the walk from a key to a row.

Every `index/*.jsonl` is a table: one self-contained row per line, so a
changed entry is a one-line diff and `grep` is a working query. Rows carry
ids, not text. `template` names a file and is left that way; `prompt`
names a record in `prompts/prompt_table.jsonl`, and resolving it to the
instructions it holds is the one lookup this file does.

A row may carry `scope`: what its content is about (kind, model family,
models, TPU generations, engines, workloads), so an evaluation can build a
knowledge base without it. `scope_errors` checks one against
`schemas/kb-scope.json`; nothing here filters on it. A scoped row may also
carry `generic`: the summary, note, keywords or verified_from that such a
build shows in place of its own (`generic_errors` checks it). Nothing here
reads it either: on `main` a row is served, ranked and matched by its own
fields.

Nothing in this file fetches or writes anything.
"""

import datetime
import functools
import json
import pathlib
import re

HERE = pathlib.Path(__file__).resolve().parent
PACKAGE_DIR = HERE.parent.parent
DATA_DIR = PACKAGE_DIR / "data" / "tpu-knowledge-base"
INDEX_DIR = DATA_DIR / "index"
PAGE_DIR = DATA_DIR / "pages"
SCOPE_SCHEMA = PACKAGE_DIR / "schemas" / "kb-scope.json"

# Rows that are not entries: a watchlist of repos, and a grouping table.
NOT_ENTRIES = {"pending.jsonl", "subjects.jsonl"}

# Where a row's evidence is. The field that is set is the kind.
SOURCES = ("url", "file", "page")

# `v6e-8` names a VM, `v6e` names the generation whose page answers for it.
ACCELERATOR_TYPE = re.compile(r"((?:tpu-?)?v?\d+[a-z]*)-\d+$")
# What a generation looks like, for the templated row: `v6e`, `tpu7x`.
GENERATION = re.compile(r"(?:tpu-?)?v?\d+[a-z]*")

# Tables whose pages the ranking reads as well as their rows. The wiki's
# are short, one subject each, and written to be found; the torch-tpu
# guides are long and range widely, and scored they took first place on
# questions they mention in passing. Measured in rank.py's PAGE_WEIGHT.
PAGE_TABLES = ("wiki.jsonl", )


@functools.cache
def _ids_in(names: tuple[str, ...]) -> frozenset[str]:
    found = set()
    for name in names:
        path = INDEX_DIR / name
        if path.is_file():
            found.update(
                json.loads(line)["id"]
                for line in path.read_text("utf-8").splitlines()
                if line.strip())
    return frozenset(found)


def page_scored(row: dict) -> bool:
    """Whether the ranking reads this row's page, and not just the row.

    Every `page` row, and every row in PAGE_TABLES.
    """
    return bool(row.get("page")) or row.get("id") in _ids_in(PAGE_TABLES)


def rows() -> list[dict]:
    """Every row of every table, in filename order."""
    found: list[dict] = []
    for path in sorted(INDEX_DIR.glob("*.jsonl")):
        if path.name in NOT_ENTRIES:
            continue
        for lineno, line in enumerate(path.read_text("utf-8").splitlines(), 1):
            if line.strip():
                try:
                    found.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise ValueError(f"{path.name}:{lineno}: {exc}") from exc
    return found


@functools.cache
def scope_schema() -> dict:
    """`schemas/kb-scope.json`, the shape of a `scope` tag."""
    return json.loads(SCOPE_SCHEMA.read_text("utf-8"))


_TYPES = {"object": dict, "array": list, "string": str}


def scope_errors(scope, where: str = "scope") -> list[str]:
    """What is wrong with a `scope` tag, against `schemas/kb-scope.json`.

    One tag shape for an index row, a golden config block and a page
    section marker. The schema is flat, so this checks the parts of JSON
    Schema it uses -- type, required, enum, pattern, minLength, minItems,
    `format: date` (a real calendar date), items and closed properties --
    rather than pulling in a validator.
    """
    return _schema_errors(scope, scope_schema(), where)


# The fields a row's `generic` may replace.
GENERIC_FIELDS = ("summary", "note", "keywords", "verified_from")


def generic_errors(row: dict) -> list[str]:
    """What is wrong with a row's `generic`, if it has one.

    A mapping of some of GENERIC_FIELDS: strings, keywords a list of them
    that still holds the row's id. It replaces fields only where the row's
    scope says remove, so a row needs a scope that is not `kind: guide`
    (a guide is never removed).
    """
    if "generic" not in row:
        return []
    where = f"{row.get('id')}: generic"
    generic = row["generic"]
    if not isinstance(generic, dict) or not generic:
        return [f"{where}: expected a mapping of {list(GENERIC_FIELDS)}"]
    errs = [
        f"{where}: unknown key `{k}`" for k in generic
        if k not in GENERIC_FIELDS
    ]
    for key in ("summary", "note", "verified_from"):
        if key in generic and not (isinstance(generic[key], str)
                                   and generic[key].strip()):
            errs.append(f"{where}.{key}: expected a string")
    if "keywords" in generic:
        kws = generic["keywords"]
        if not (isinstance(kws, list) and kws
                and all(isinstance(k, str) and k.strip() for k in kws)):
            errs.append(f"{where}.keywords: expected a list of strings")
        elif row.get("id") not in kws:
            errs.append(f"{where}.keywords: keeps the row id")
    scope = row.get("scope")
    if not isinstance(scope, dict):
        errs.append(f"{where}: needs a `scope` saying when it applies")
    else:
        errs += scope_errors(scope, f"{row.get('id')}: scope")
        if scope.get("kind") == "guide":
            errs.append(f"{where}: never used on a `kind: guide` row, which "
                        "every blackout keeps")
    return errs


def generic_keyword_errors(table: list[dict]) -> list[str]:
    """Generic keywords that another row lists: a blacked-out build would
    resolve one key to two rows."""
    claimed: dict[str, list[str]] = {}
    for r in table:
        for k in r.get("keywords") or []:
            claimed.setdefault(normalize(k), []).append(r.get("id"))
    errs = []
    for row in table:
        generic = row.get("generic")
        kws = generic.get("keywords") if isinstance(generic, dict) else None
        for k in kws if isinstance(kws, list) else []:
            others = [
                i for i in claimed.get(normalize(str(k)), [])
                if i != row.get("id")
            ]
            if others:
                errs.append(f"{row.get('id')}: generic keyword {k!r} is a "
                            f"keyword of {others}")
    return errs


def _schema_errors(value, schema: dict, where: str) -> list[str]:
    kind = schema.get("type")
    if kind and not isinstance(value, _TYPES[kind]):
        return [f"{where}: expected {kind}, got {type(value).__name__}"]
    errs = []
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{where}: {value!r} is not one of {schema['enum']}")
    if "pattern" in schema and isinstance(
            value, str) and not re.search(schema["pattern"], value):
        errs.append(f"{where}: {value!r} does not match {schema['pattern']}")
    elif schema.get("format") == "date" and isinstance(value, str):
        try:
            datetime.date.fromisoformat(value)
        except ValueError:
            errs.append(f"{where}: {value!r} is not a date")
    if isinstance(value, str) and len(value.strip()) < schema.get(
            "minLength", 0):
        errs.append(f"{where}: is empty")
    if isinstance(value, list) and len(value) < schema.get("minItems", 0):
        errs.append(f"{where}: needs at least {schema['minItems']} item(s)")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            errs += _schema_errors(item, schema["items"], f"{where}[{i}]")
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        errs += [
            f"{where}: missing `{k}`" for k in schema.get("required") or []
            if k not in value
        ]
        if schema.get("additionalProperties") is False:
            errs += [
                f"{where}: unknown key `{k}`" for k in value if k not in props
            ]
        for k, sub in props.items():
            if k in value:
                errs += _schema_errors(value[k], sub, f"{where}.{k}")
    return errs


PROMPT_TABLE = DATA_DIR / "prompts" / "prompt_table.jsonl"


def prompts() -> dict[str, dict]:
    """The prompt table, keyed by the id a row's `prompt` names.

    Fails as `rows()` does, naming the line: a lookup resolves a kind
    before it serves a cached page, and a table that cannot be read must
    reach the caller as a ValueError, which the lookup degrades on, not
    a KeyError, which it does not.
    """
    if not PROMPT_TABLE.is_file():
        return {}
    found = {}
    for lineno, line in enumerate(
            PROMPT_TABLE.read_text("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            found[row["id"]] = row
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise ValueError(f"{PROMPT_TABLE.name}:{lineno}: {exc!r}") from exc
    return found


def instructions_template(prompt_id: str | None) -> str:
    """The instructions for reading this kind of source, `{keyword}` and
    all, or nothing.

    A row's `prompt` is an id in `prompts/prompt_table.jsonl`, not prose:
    `concept`, `tpu-spec`, `howto`. Handing the id to the model put the
    bare word "concept" at the end of the prompt, which is not an
    instruction -- it reads as a stray token, and every url row had one.

    What the record holds is worth the lookup: `tpu-spec` is where it says
    a figure must carry its denominator, because a vendor page quotes
    compute per chip and a roofline wants it per TensorCore.

    This is the text a cached page's identity is taken from. Every alias
    of a row shares one page, so what is fingerprinted must not vary with
    the alias the caller used; the keyword goes in only for the model.
    """
    found = prompts().get(prompt_id or "")
    if not found:
        return ""
    to_report = found.get("extract") or []
    parts = [
        found.get("lead", ""),
        ("Report:\n" + "\n".join(f"- {one}"
                                 for one in to_report)) if to_report else "",
        f"{found.get('trap_title', 'The trap')}: {found['trap']}"
        if found.get("trap") else "",
        f"How this fails: {found['fails_by']}"
        if found.get("fails_by") else "",
    ]
    # Sections on their own lines, bullets as bullets: joined with spaces the
    # four ran together into one paragraph and the last read as prose.
    return "\n\n".join(p for p in parts if p)


def with_keyword(template: str, keyword: str) -> str:
    """The template as the model reads it, for this keyword.

    `{keyword}` is substituted, not formatted -- the records are full of
    braces that are not fields.
    """
    return template.replace("{keyword}", keyword)


def instructions_for(prompt_id: str | None, keyword: str) -> str:
    """The instructions as the model reads them, for this keyword."""
    return with_keyword(instructions_template(prompt_id), keyword)


@functools.lru_cache(maxsize=None)
def normalize(key: str) -> str:
    """The form every spelling of one key shares.

    Case, spaces, underscores and leading dashes carry nothing, so they fold
    and nothing else does. This is spelling, not similarity: a key either
    normalizes onto one the table lists or it does not.

    Cached: `find` scans every keyword of every row per call, and a blackout
    plan calls it for each link it checks, so the same few thousand keys are
    normalized millions of times.
    """
    return re.sub(r"[\s_-]+", "-", key.strip().lower()).strip("-")


# Single-entry identity cache of normalized-keyword -> first row, matching
# rank.py's `_LAST` pattern so repeated lookups against one table are O(1).
_LAST_INDEX: list = []


def _keyword_index(table: list[dict]) -> tuple[dict[str, dict], dict | None]:
    if _LAST_INDEX and _LAST_INDEX[0] is table and _LAST_INDEX[1] == len(
            table):
        return _LAST_INDEX[2], _LAST_INDEX[3]
    by_key: dict[str, dict] = {}
    templated: dict | None = None
    for row in table:
        for k in row.get("keywords") or []:
            by_key.setdefault(normalize(k), row)
        if templated is None and "{keyword}" in row.get("url", ""):
            templated = row
    _LAST_INDEX[:] = [table, len(table), by_key, templated]
    return by_key, templated


def spellings(written: str, generation: str) -> list[str]:
    """The ways one generation gets written, in the order to try them.

    `tpu-v5e`, `tpuv5e` and `v5e` are one chip, and which of them a row
    happens to list must not decide the answer. Trying only the bare form
    sent `v5e-4` past `hw-tpu-v5e`, which lists `tpu-v5e`, to the
    templated vendor url -- a page we ship, skipped for one we fetch.
    """
    found = [written, generation]
    if generation.startswith("v"):
        found.append(f"tpu-{generation}")
    return list(dict.fromkeys(found))


def find(table: list[dict], key: str) -> tuple[dict, str] | None:
    """The row a key names, and the keyword it is listed under.

    A caller asks for what it wants, not for the row that answers; a row
    lists every keyword that should reach it. Two things happen before a
    miss: an accelerator drops its chip count, and a generation no row
    lists falls to the row whose url is templated on it -- so a chip
    released tomorrow still resolves, and every key still names a row.
    """
    by_key, templated = _keyword_index(table)
    wanted = normalize(key)
    hit = by_key.get(wanted)
    if hit is not None:
        return hit, wanted
    accelerator = ACCELERATOR_TYPE.match(wanted)
    written = accelerator.group(1) if accelerator else wanted
    generation = re.sub(r"^tpu-?(?=v\d)", "", written)
    if not GENERATION.fullmatch(generation):
        return None
    for spelling in spellings(written, generation):
        hit = by_key.get(spelling)
        if hit is not None:
            return hit, spelling
    return (templated, generation) if templated else None


def source_kind(row: dict) -> str:
    """Which of the three a row's evidence is. The field name is the tag."""
    for kind in SOURCES:
        if row.get(kind):
            return kind
    raise KeyError(f"{row.get('id')} has no source")


def contained(root: pathlib.Path, value: str, what: str) -> pathlib.Path:
    """`root/value`, or a refusal if it points outside `root`.

    One helper for both source kinds: when only `file` was checked, a
    `page` of `../../etc/passwd` resolved happily.
    """
    resolved = (root / value).resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError(f"{what} escapes {root.name}: {value}")
    return resolved


def page_of(row: dict) -> pathlib.Path | None:
    """The shipped page a row points at, or None for a fetched one.

    `page` and `file` are both packaged content; they differ only in which
    root holds them.
    """
    if row.get("page"):
        return contained(PAGE_DIR, row["page"], f"{row.get('id')}: page")
    if row.get("file"):
        return contained(PACKAGE_DIR, row["file"], f"{row.get('id')}: file")
    return None


def front_field(text: str, name: str) -> str | None:
    """A value out of a page's header. Trailing comments are dropped."""
    for line in text.splitlines()[:20]:
        if line.startswith(f"{name}:"):
            return re.split(r"\s+#", line.split(":", 1)[1],
                            maxsplit=1)[0].strip()
    return None
