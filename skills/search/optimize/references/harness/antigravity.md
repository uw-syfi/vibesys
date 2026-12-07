# Antigravity

## Dispatch a subagent with a fresh context

Call `invoke_subagent` with `TypeName: "self"`, a distinct 2-5 word `Role`, and the brief as
`Prompt`. Leave `Model` and `Workspace` at their defaults (`"inherit"`): the subagent starts
with a fresh context and no history from the lead, inherits the lead's tools and skills, and
shares the filesystem where the lead already created its git worktree (do not pass `Workspace:
"branch"` or `"share"`). The call returns immediately with a `conversationId`; when the subagent
finishes or is blocked, its message arrives automatically and starts a new turn of yours.
`send_message` (with `Recipient` set to that `conversationId`) continues or messages a subagent,
`manage_subagents` with `Action: "list"` lists active direct subagents and their live state, and
`Action: "kill"` with `ConversationIds` stops one. Keep the `conversationId`, plan, and role of
each running subagent and count active ones against `--fanout`.

## Run a long command as a tracked background task

Use `run_command` with a short `WaitMsBeforeAsync` (such as `500` ms) and `IsDaemon: false`
(default) so `vibesys-cli wait ...` backgrounds promptly as a tracked task; set
`NotificationTimeoutSeconds` if you want a reminder while it is still running. A completion
notification arrives automatically when the command exits. `manage_task` (`Action: "list"`,
`"status"`, `"kill"`, `"send_input"`) inspects or stops background tasks. Never use `nohup`,
`setsid` or a shell `&`: Antigravity then cannot track the command and no notification arrives.
Each `run_command` starts a fresh shell session (working directory and environment variables do
not persist across calls), so export `VIBESYS_CLI` and `cd` into the target worktree in every
command. `run_command` executes inside the terminal sandbox by default (no network access,
workspace-only writes); commands that need network access or write to a sibling worktree outside
the workspace root require `BypassSandbox: true` (or passing the worktree root via `--add-dir`).

## Schedule periodic work

Use `schedule` with a standard 5-field `CronExpression` (such as `'0 * * * *'` for hourly
reports) and `Prompt`, leaving `IsDaemon: false` and `ExactTiming: false` (defaults). Schedules
last for the conversation, so re-arm them after a resume if none is listed in `manage_task`.
Cancel active schedules with `manage_task` (`Action: "kill"`) before finishing so they stop
firing. There is no report tool: a report is a message to the user. Give the final report as
your last message, start it with the words "Final report", and end the turn.

## Wait for work without polling

Rely on Antigravity's reactive wakeup for background subagents (`invoke_subagent`), background
commands (`run_command`), and schedules (`schedule`): end the turn (call no more tools) to
yield, but only while a subagent, background command, or schedule is running, since only they
wake the session. Never use a shell `sleep` command as a timer or poll `manage_task`,
`manage_subagents`, or `vibesys-cli jobs` in a loop.

## Packaging

Install VibeSys as an Antigravity plugin directly from the repository's `skills/` directory
(`skills/.antigravity-plugin/plugin.json`), which bundles both `search/` and all `domains/`
skills:

```bash
agy plugin install https://github.com/uw-syfi/vibesys/tree/main/skills
```

From a local checkout, run `agy plugin install ./skills`. Installed plugins live under
`~/.gemini/config/plugins/vibesys/`. Antigravity also reads bare Agent Skills from
`.agents/skills/` (and `.agent/skills/`) in the project or `~/.gemini/config/skills/` globally
(for example via `npx skills`). Skills carry no plugin prefix: read `vibesys:measure` as the
skill `measure`. Start the loop with `/optimize <task> [--fanout N]` or by asking for the
`optimize` skill with its arguments. Run the lead in an interactive session (`agy` CLI,
Antigravity App, or Antigravity IDE) so reactive wakeups continue across turns.
