# Antigravity

## Run a long command as a tracked background task

Use `run_command` with a short `WaitMsBeforeAsync` (such as `500` ms) and `IsDaemon: false`
(default) for `vibesys-cli wait ...`. A completion notification arrives automatically when the
command exits. `manage_task` inspects or stops background tasks. Never use `nohup`, `setsid` or
a shell `&`: Antigravity then cannot track the command and no notification arrives. Each
`run_command` starts a fresh shell session, so export `VIBESYS_CLI` in every call; commands that
need network access or reach outside the workspace sandbox require `BypassSandbox: true`.

## Wait for work without polling

Rely on Antigravity's background-task and subagent completion notifications; end the turn (call
no more tools) to yield while a background task or subagent is running. Never use a shell
`sleep` command as a timer.
