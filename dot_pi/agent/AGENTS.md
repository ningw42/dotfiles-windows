# Subagent Turn Limits

On every subagent spawn or resume (`Agent`, `TaskExecute`), omit `max_turns` so turns stay unlimited. If a tool requires a finite number with no unlimited setting, pass a non-binding ceiling (e.g. `1000000`) and report an unavoidable cap only when it could truncate the task. Let already-running subagents with a non-binding ceiling continue unchanged.
