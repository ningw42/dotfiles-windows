---
name: subagent-parity
description: Match subagents to the main conversation's model and reasoning effort.
disable-model-invocation: true
---

# Subagent Parity

On every subagent spawn or resume, use the main conversation's model and reasoning effort—except on a spawn whose model or effort is explicitly assigned by the user or another active skill.

- Pass both model and reasoning effort explicitly when the tool exposes them; otherwise rely on inheritance.
- If the chosen agent type pins a different model that outranks call-time arguments, use an unpinned agent type (preserving any read-only or role constraints in the prompt) or report the pin if none fits.
