# Antigravity

## Locate a skill's own scripts

Antigravity lists each available skill in the `<skills>` block of the system prompt with the
absolute path to its `SKILL.md`, as `- <name> (<directory>/SKILL.md): ...`. Take `<directory>`
as the parent directory of that `SKILL.md`. Its own script:
`python3 "<directory>/scripts/commit_schema.py"`. A sibling skill's:
`python3 "<directory>/../commit/scripts/commit_schema.py"`. Skills installed together keep that
sibling path valid.
