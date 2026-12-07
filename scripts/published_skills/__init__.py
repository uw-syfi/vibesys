"""The published skills surface: plugin manifests and skills.

Everything under ``skills/`` ships through the plugins of ``PLUGIN_SKILLS`` (Claude Code and
Codex) and the Antigravity plugin manifest, and nothing outside it does. Each plugin keeps the
one source root and differs only by its skill list, which is derived from the tree rather than
written by hand, and every listed skill is checked against the Agent Skills specification. The
search skills' named files must exist, and the oldest supported vibesys-cli version must parse.

Stdlib only apart from the frontmatter reader it shares with ``scripts.check_skills``, so CI's
always-on job can run it without installing the environment.

    python3 -m scripts.published_skills            # check; exit 1 on any finding
    python3 -m scripts.published_skills --write    # rewrite the manifests' skill lists
"""

from scripts.published_skills.findings import Finding
from scripts.published_skills.harness import HARNESS_HEADINGS
from scripts.published_skills.manifest import (
    ANTIGRAVITY_MANIFEST_PATH,
    MANIFEST_PATH,
    ManifestError,
    check_antigravity_manifest,
    check_manifest,
    render_antigravity_manifest,
    render_manifest,
)
from scripts.published_skills.named_files import (
    MIN_CLI_VERSION,
    check_min_cli_version,
    check_named_files,
)
from scripts.published_skills.plugins import PLUGIN_SKILLS
from scripts.published_skills.skills import (
    SPEC_FIELDS,
    VIBESYS_TOOL_NAMES,
    PublishedSkill,
    check_skills,
    discover,
)

__all__ = [
    "ANTIGRAVITY_MANIFEST_PATH",
    "HARNESS_HEADINGS",
    "MANIFEST_PATH",
    "MIN_CLI_VERSION",
    "PLUGIN_SKILLS",
    "SPEC_FIELDS",
    "VIBESYS_TOOL_NAMES",
    "Finding",
    "ManifestError",
    "PublishedSkill",
    "check_antigravity_manifest",
    "check_manifest",
    "check_min_cli_version",
    "check_named_files",
    "check_skills",
    "discover",
    "render_antigravity_manifest",
    "render_manifest",
]
