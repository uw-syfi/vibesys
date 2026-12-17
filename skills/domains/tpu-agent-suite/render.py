#!/usr/bin/env python3
"""Render tpu-agent-suite source skills into standalone Agent Skills.

Upstream authors its skills as templates for its own compiler: frontmatter
lists the ``scripts:`` and ``references:`` a skill ships, and prose names
package files, sibling skills, subagents and the suite's runtime through
``{{...}}`` tokens. A copy of the source would leave every token unresolved,
so ``update.sh`` runs this script on a pinned upstream checkout instead. For
each selected skill it:

* copies ``SKILL.md`` and every file it reaches, transitively, through the
  frontmatter lists and ``{{reference:X}}`` / ``{{script:X}}`` /
  ``{{schema:X}}`` tokens into the skill as ``references/X``, ``scripts/X``
  and ``schemas/X``, and rewrites each token to that file's path relative to
  the file naming it;
* renames reference documents upstream calls ``SKILL.md`` to ``GUIDE.md``, so
  skill discovery does not take them for skills;
* rewrites ``{{skill:X}}`` to the skill's name, ``{{agent:X}}`` to the name of
  the suite subagent (which VibeSys does not ship), and ``{{runtime}}`` and the
  suite's install-path tokens to placeholders that the first-party
  ``tpu-safeguards`` skill maps onto a VibeSys run;
* keeps only the Agent Skills ``name`` and ``description`` frontmatter, and
  shortens a description over the specification's 1,024 characters by dropping
  middle sentences while keeping the first and the "Use when" / "Not for" ones.

Nothing here changes what upstream prose says beyond those substitutions.

Usage: render.py <upstream-package-dir> <output-skills-dir> <skill>...
"""

from __future__ import annotations

import posixpath
import re
import shutil
import sys
from pathlib import Path, PurePosixPath

RESOURCE = re.compile(r"\{\{(reference|script|schema|data):([A-Za-z0-9_][A-Za-z0-9_./-]*)}}")
ROOTS = {"reference": "references", "script": "scripts", "schema": "schemas", "data": "data"}
SKILL = re.compile(r"\{\{skill:([a-z0-9]+(?:-[a-z0-9]+)*)}}")
AGENT = re.compile(r"\{\{agent:([a-z0-9]+(?:-[a-z0-9]+)*)}}")
# The suite injects `--package <tag>` into these calls when it compiles; the
# placeholder runtime takes no package, so the flag is never added here.
PLAIN_TOKENS = {
    "{{runtime}}": "<suite-runtime>",
    "{{package}}": "<suite-package>",
    "{{package_tag}}": "<suite-package-tag>",
    "{{runs}}": "<suite-runs>",
}
LEFTOVER = re.compile(r"\{\{[a-z_]+(?::[^}]*)?}}")
TEXT_SUFFIXES = (".md", ".py", ".sh", ".json", ".yaml", ".yml", ".txt", ".toml")
MAX_DESCRIPTION = 1024
FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.S)
NESTED_SKILL_RENAME = "GUIDE.md"
NESTED_SKILL_PATH = re.compile(r"(?:references|scripts)/[A-Za-z0-9_./-]*SKILL\.md")


def frontmatter(text: str) -> tuple[dict[str, str], dict[str, list[str]], str]:
    """Scalar keys, list keys and body of a SKILL.md with simple YAML frontmatter."""
    match = FRONTMATTER.match(text)
    if match is None:
        sys.exit("SKILL.md has no frontmatter")
    scalars: dict[str, str] = {}
    lists: dict[str, list[str]] = {}
    key = None
    folded: list[str] | None = None
    for line in match.group(1).splitlines():
        head = re.match(r"^([a-z_]+):\s*(.*)$", line)
        if head:
            key, value = head.groups()
            folded = None
            if value in (">-", ">", "|", "|-"):
                folded = []
                scalars[key] = ""
            elif value:
                scalars[key] = value
            else:
                lists[key] = []
        elif folded is not None and key is not None:
            folded.append(line.strip())
            scalars[key] = " ".join(folded)
        elif key is not None and line.strip().startswith("- "):
            lists.setdefault(key, []).append(line.strip()[2:])
    return scalars, lists, text[match.end() :]


def shorten(description: str) -> str:
    """Drop middle sentences until the description fits the specification."""
    if len(description) <= MAX_DESCRIPTION:
        return description
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", description)
    keep = [s for s in sentences if s.startswith(("Use when", "Use for", "Not for"))]
    middle = [s for s in sentences[1:] if s not in keep]
    while middle and len(" ".join([sentences[0], *middle, *keep])) > MAX_DESCRIPTION:
        middle.pop()
    shortened = " ".join([sentences[0], *middle, *keep])
    if len(shortened) > MAX_DESCRIPTION:
        sys.exit(f"description cannot be shortened under {MAX_DESCRIPTION}: {description[:80]}")
    return shortened


def destination(relative: str) -> str:
    """Skill-relative path a package file is copied to.

    A reference document upstream names ``SKILL.md`` is renamed ``GUIDE.md``:
    skill discovery treats every ``SKILL.md`` below a skill root as a skill of
    its own, and these are documents, not skills.
    """
    path = PurePosixPath(relative)
    return str(path.with_name(NESTED_SKILL_RENAME)) if path.name == "SKILL.md" else relative


def render_text(text: str, here: str) -> str:
    """Rewrite every suite token to its standalone spelling, for a file at skill path *here*.

    Upstream renders a resource token to an absolute install path; the
    equivalent inside one skill is the path relative to the file that names it.
    """
    base = posixpath.dirname(here) or "."

    def resource(match: re.Match[str]) -> str:
        target = destination(f"{ROOTS[match.group(1)]}/{match.group(2)}")
        return posixpath.relpath(target, base)

    text = RESOURCE.sub(resource, text)
    # Frontmatter of renamed reference documents lists package paths literally.
    text = NESTED_SKILL_PATH.sub(lambda m: destination(m.group(0)), text)
    text = SKILL.sub(lambda m: f"`{m.group(1)}`", text)
    text = AGENT.sub(lambda m: f"the suite's `{m.group(1)}` subagent", text)
    for token, value in PLAIN_TOKENS.items():
        text = text.replace(token, value)
    return text


def closure(package: Path, skill_md: Path, lists: dict[str, list[str]]) -> set[str]:
    """Package-relative files a skill reaches through its lists and tokens."""
    todo = [p for key in ("references", "scripts") for p in lists.get(key, [])]
    todo += [f"{ROOTS[k]}/{x}" for k, x in RESOURCE.findall(skill_md.read_text())]
    seen: set[str] = set()
    while todo:
        relative = todo.pop().rstrip("/")
        if relative in seen:
            continue
        seen.add(relative)
        path = package / relative
        if path.is_dir():
            todo += [str(p.relative_to(package)) for p in path.rglob("*") if p.is_file()]
        elif not path.is_file():
            sys.exit(f"{skill_md}: names a missing package file {relative}")
        elif path.suffix in TEXT_SUFFIXES:
            text = path.read_text(errors="ignore")
            todo += [f"{ROOTS[k]}/{x}" for k, x in RESOURCE.findall(text)]
    return {p for p in seen if (package / p).is_file()}


def render_skill(package: Path, out: Path, name: str) -> None:
    """Write one standalone skill under ``out/name``."""
    source = package / "skills" / name / "SKILL.md"
    scalars, lists, body = frontmatter(source.read_text())
    if scalars.get("name") != name:
        sys.exit(f"{source}: frontmatter name is not {name!r}")
    target = out / name
    for relative in sorted(closure(package, source, lists)):
        copied = destination(relative)
        written = target / copied
        written.parent.mkdir(parents=True, exist_ok=True)
        origin = package / relative
        if origin.suffix in TEXT_SUFFIXES:
            written.write_text(render_text(origin.read_text(), copied))
            shutil.copymode(origin, written)
        else:
            shutil.copy2(origin, written)
    description = shorten(render_text(scalars["description"], "SKILL.md"))
    head = f"---\nname: {name}\ndescription: {description}\n---\n"
    (target / "SKILL.md").write_text(head + render_text(body, "SKILL.md"))
    for path in target.rglob("*"):
        if path.is_file() and path.suffix in TEXT_SUFFIXES:
            leftover = LEFTOVER.findall(path.read_text(errors="ignore"))
            if leftover:
                sys.exit(f"{path}: unrendered suite tokens {sorted(set(leftover))}")


def main(argv: list[str]) -> None:
    """Render the named skills from an upstream package into a skills directory."""
    if len(argv) < 3:
        sys.exit(__doc__)
    package, out, *names = argv
    for name in names:
        render_skill(Path(package), Path(out), name)


if __name__ == "__main__":
    main(sys.argv[1:])
