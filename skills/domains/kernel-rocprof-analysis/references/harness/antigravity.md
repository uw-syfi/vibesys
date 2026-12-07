# Antigravity

## Locate a skill's own scripts

Antigravity lists each available skill in the `<skills>` block of the system prompt with the
absolute path to its `SKILL.md`, as `- <name> (<directory>/SKILL.md): ...`. Take `<directory>`
as the parent directory of that `SKILL.md`. Analyze a copied-back capture with
`python3 "<directory>/scripts/analyze.py" <group> ...`. Copy the capture wrapper into the
candidate repository with `cp "<directory>/scripts/capture.py" tools/capture.py`, then commit it.
