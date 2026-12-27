---
name: orchestrate-tasks
description: Take one or more tasks through implementation, independent review, squash merge, and cleanup.
disable-model-invocation: true
---

# Orchestrate tasks

Dispatch two ordinary prompts per task, implementation first and review second. Observe the sessions, answer questions by delegation, and integrate the result. Let the invoked skills govern the work inside each session.

## 1. Inputs and authority

- **Tasks:** one or more task references or briefs, with their governing specs and dependencies where defined. Use the ticket ID or assign a stable ID to each brief.
- **Implementer:** primary model and optional self-review mirror model.
- **Reviewer:** primary model and optional review mirror model.
- **Multiplexer** (optional): `rex` or `herdr-core`, shared by the orchestrator and all pairs.

**Preflight:** Before starting any task, resolve the repository, remote, target branch, and exact model IDs, preserving requested reasoning effort. Verify the [multiplexer session](#multiplexer) and [harness capabilities](#harness). Ask for missing or ambiguous inputs together.

Invocation authorizes the implementer to create the feature branch, push it, and open its PR. You own worktree isolation, final publication of the reviewed tip, squash merge, cleanup, and local sync. The user delegates engineering decisions, including review waivers, to Section 4. Preserve unrelated work and repository protections.

### Multiplexer

An explicit choice wins. Otherwise use the sole nonempty marker in your environment: `REX_BLOCK` → `rex`, `HC_TERMINAL_ID` → `herdr-core`. If both or neither are set, ask which to use.

Use the selected skill for session discovery, launch, observation, input, and cleanup. Give each worker a unique terminal name and record its exact address. Retire only workers you started.

- **rex:** If the skill is unregistered, read `rex skill show`. Resolve the session and full block IDs using the guide. Launch without taking focus. Follow session events and inspect the corresponding block with `rex capture`; `rex wait` waits for termination, not a completed turn.
- **herdr-core:** If `HC_TERMINAL_ID` is absent, obtain permission before use. Launch in the background. Use `hc wait --children any` for the next event when running as the parent, then inspect the worker with `hc read`.

## 2. Schedule pairs

1. Read each task and its spec. Build the dependency graph, including prerequisites outside the batch. Flag cycles and unresolved prerequisites. A task is ready only when its prerequisites have landed on the target.
2. Estimate overlap in files, shared contracts, generated outputs, and exclusive test resources. Start **all ready, low-conflict tasks concurrently**. Serialize uncertain or overlapping pairs in input order. Reconsider the queue after each merge; a blocked task holds back only its dependents and conflicting work.
3. At each start, fetch the target and pin its SHA as `{base}`. Create a clean, detached worktree at that SHA beside the original checkout, with a unique name per task. Track the task, worktree, worker addresses, PR, decisions, and review ledger together.

## 3. Dispatch and observe

Render the [two prompts](#worker-prompts) for the selected harness. Give each worker a fresh interactive session on its primary model. Send only its task prompt. Keep the implementer available for the reviewer and both available until integration.

1. **Implement.** Start the implementer in the detached worktree. Let `implement` and `develop-and-submit-pr` own the full task through initial publication.
2. **Verify the handoff before spawning the reviewer.** Read the implementer's completion and verification summary. Confirm the retained feature worktree is clean and its HEAD matches the published head of the task's open PR against the intended repository and target. Record the branch and PR. Return any gap to the implementer.
3. **Review.** Start the reviewer in that feature worktree. Let `close-code-review` run the direct peer exchange. Read the final ledger and verified SHA from the reviewer's conclusion. If the conclusion is incomplete, ask for the missing evidence.

Throughout, monitor both sessions for questions and completed turns. A worker waiting for its peer needs no intervention. Handle [questions](#4-answer-questions-by-delegation) in the originating session. Inspect unexpected idle, blocked, error, or exit states before resuming; none proves completion.

## 4. Answer questions by delegation

For each new question, launch fresh, read-only subagents on the two primary models in parallel. If the model IDs resolve to the same model, launch **one**. Use neither the live workers nor their mirrors. Give each the same prompt:

```text
Answer this question for {scope}: {question}
Worktree: {worktree}. Context: {evidence_and_constraints}
Check the sources independently. Return a ready-to-send engineering decision and separate supporting evidence. You may waive a review finding; identify the finding and the risk accepted. Flag any required user action.
```

- **One model:** use its grounded answer.
- **Two models:** if the replies differ, exchange proposals and evidence between the same delegates. Use the reply both endorse. A failed call is not agreement.
- **No consensus:** once the delegates have no new evidence, use the asking worker's single explicit recommendation, including a recommended waiver. Otherwise pause that task and report the blocker.

Submit the answer in the originating session without deciding or breaking ties yourself. Record the question, answer, and source. Ensure waivers appear in the review ledger with the accepted risk. Neither consensus nor a recommendation substitutes for the user's physical presence, credentials, or permissions beyond the granted scope.

## 5. Integrate one PR at a time

1. Verify zero open findings, passing checks, and a clean worktree at the exact reviewed SHA. Require both peers' agreement unless the ledger was empty from the start. Reopen discrepancies with the same pair.
2. Push the reviewed tip to the PR source branch without force. Refresh the PR and target. Confirm the PR head matches the reviewed SHA, the target is correct, and mergeability, approvals, and required checks pass.
3. If the target moved, verify the combined result through CI or a temporary local merge in an isolated worktree. Return conflicts or failures to the implementer. If the feature tip changes at any point before merge, return to the same pair for review and closure.
4. Squash-merge conditional on the reviewed SHA, following repository commit conventions. Verify the squash commit landed on the remote target. Retire both workers and confirm they exited. Remove the clean task worktree and delete the local and remote source branches only if still at the reviewed SHA. Pull the local target fast-forward only. Verify cleanup and release dependents.

Inspect uncertain outcomes before retrying. Preserve unmerged work and report blockers rather than forcing a push or discarding changes.

## 6. Report

Return one row per task in input order. Link IDs when possible. For incomplete tasks, mark the blocker beside the task ID and use `—` for unknowns.

In the questions cell, list each `question → answer [source]`, or `—` if none. Use `[consensus]` for agreement between delegates, `[single]` for one delegate, `[recommended]` for the worker's fallback recommendation, and `[human]` for the user's decision.

| Task ID | PR ID | Questions answered on your behalf → answers | Proposed | Adopted | Refuted / waived |
|---|---|---|---:|---:|---:|

Count distinct actionable IDs in the independent review ledger across all rounds, including new regressions. Count a reopened ID once, by final disposition. Exclude self-review, duplicate reports, and non-actionable notes. Adopted = fixed; refuted = withdrawn by the reviewer. Show refuted and waived separately as `R / W`. For every closed review, proposed = adopted + refuted + waived. An empty ledger is `0 | 0 | 0 / 0`.

## Harness

Use the current harness unless the user specifies another. Required capabilities: model selection, named skills, interactive follow-ups, and independent delegation.

If either worker encounters a project-trust dialog, verify the canonical path matches the task worktree you created for this repository and approve trust for that worktree only. Leave parent directories and shared trust defaults unchanged.

Use the harness's native skill syntax for `[[name]]`. Where inline invocation is unavailable, explicitly request the same skills by name. Keep each rendered prompt a single message.

### Worker prompts

Use the task reference or brief for `{scope}`, prefixed by `spec {spec}'s task` when applicable. Omit a role's entire fanout line if it has no mirror. Render `[[mux]]` as the selected multiplexer skill, or `Rex (see rex skill show)` when unregistered.

**Implementer**

```text
[[implement]] implement {scope}
[[develop-and-submit-pr]] targeting {remote}/{target}
[[subagent-parity]]
[[subagent-fanout]] {implementer_mirror} for self-review only
```

**Reviewer**

```text
[[code-review]] review the changes on the current feature branch since {base} for {scope}
[[simplification-review]]
[[close-code-review]] with the implementer at {implementer_address} via [[mux]]
[[subagent-parity]]
[[subagent-fanout]] {reviewer_mirror}
```

### pi

- Launch `pi --model {primary_model} {prompt}` with the whole prompt as one literal argument.
- For an `ask_user_question` dialog, read each question, its options, and any recommendation. Delegate each question as in [Section 4](#4-answer-questions-by-delegation), then use the dialog controls to enter and submit the answers.
- Start with `/skill:implement` or `/skill:code-review`. Bare `/code-review` conflicts with a Pi command. With inline skills enabled, render subsequent tokens as `/name`, e.g. `/simplification-review` or `/rex`.
