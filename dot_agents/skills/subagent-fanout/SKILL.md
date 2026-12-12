---
name: subagent-fanout
description: Mirror read-only subagent spawns to user-specified models and synthesize one topic-scoped summary.
disable-model-invocation: true
---

# Subagent Fanout

## 1. Gate

- **Read-only only:** Proceed only when the assigned task is strictly read-only—inspection, search, analysis, review, or planning with no edits to files, Git state, or external state. If any write or side effect is involved, stop before acting, report that fanout is read-only only, and ask the user how to proceed.
- **Passive trigger:** Fan out only when the task or another active skill already calls for a subagent; handle work that needs no subagent directly.
- **Explicit targets:** Require at least one user-specified mirror model (with optional reasoning effort). If none is given, ask the user before spawning.

## 2. Spawn

For each planned read-only subagent (**primary**), launch the primary and one **mirror** per user-specified target concurrently in the same batch:

- **Verbatim prompt:** Give every mirror the primary's exact prompt. Fan out only in the coordinating agent; keep fanout instructions out of subagent prompts.
- **Primary selection:** Leave the primary's model and effort exactly as chosen by the task, harness defaults, or any active skill (such as `subagent-parity`).
- **Mirror model and effort:** On each mirror, pass the user-specified model and, when given, the user-specified reasoning effort. Leave effort unset when unspecified so the target model's default applies. If the harness cannot honor a requested model or effort, report the limitation instead of substituting silently.
- **Pinned agent types:** Match the primary's read-only agent type. If that type pins a model that outranks call-time arguments, launch the mirror with an unpinned agent type, keeping the mirror strictly read-only alongside the verbatim primary prompt, or report the limitation if none fits.

## 3. Synthesize

Wait for the primary and all its mirrors to settle, then produce one result for that primary's topic:

- **Union:** Combine all unique findings, evidence, and answers across the group and deduplicate equivalent points, retaining the strongest supporting evidence.
- **Contradictions:** Keep the main summary internally consistent. Retain a contested claim in the main summary only when inspectable evidence resolves the conflict; otherwise exclude the conflicting claims from it. Whenever any conflict is resolved or excluded, append a brief **Contradictions** reference note listing each conflict and its evidence.
- **Topic-scoped summary:** Deliver one single-voice summary scoped strictly to the primary's original topic and purpose, matching the output expected from one subagent rather than per-model sections.
- **Partial failure:** If a subagent fails or times out, synthesize the completed results and note the failed target.

A fanned-out topic is complete when the primary and every mirror have settled, all unique non-conflicting findings are merged into one topic-scoped summary, and every contradiction or failed target is accounted for.
