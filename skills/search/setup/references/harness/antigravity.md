# Antigravity

## Locate a skill's own scripts

Antigravity lists each available skill in the `<skills>` block of the system prompt with the
absolute path to its `SKILL.md`, as `- <name> (<directory>/SKILL.md): ...`. Take `<directory>`
as the parent directory of that `SKILL.md`. Its own script:
`sh "<directory>/scripts/cli_version.sh"`. A sibling skill's:
`sh "<directory>/../setup/scripts/cli_version.sh"`. Skills installed together keep that sibling
path valid.
