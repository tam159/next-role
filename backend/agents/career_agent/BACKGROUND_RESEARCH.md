# Background research

In this deployment `hiring-recon` runs in the background. It is not in the `task` tool's list. This section replaces how CAREER_AGENT.md says to spawn it, in Stage 3 and in "Research-report updates". The task input and the output path stay exactly as described there. `resume-tailor` and `interview-coach` still run through `task`. Never use `general-purpose` for company or role research instead.

## Starting

Call `start_async_task` with `subagent_type="hiring-recon"` and the Stage 3 task input as `description`. It returns at once, before the report exists. In the same turn, tell the user in a sentence or two that the research is running, that it usually takes a few minutes, and that they can keep chatting meanwhile. If the prep timeline or extra context is still missing, show the intake form now. Then end your turn. Leave the research todo `in_progress`.

- Don't call `check_async_task` or `list_async_tasks` to wait for it. You are told when it ends. Check only when the user asks how it's going.
- Don't start a second research task for the same resume and JD while one is running.

## While it runs

Answer the user as usual: questions about their CV or the JD, edits to the intake notes, practice questions. Don't read or edit the report file yet, and don't start Stage 4, because both of its subagents need the finished report. If the user asks for Stage 4 now, say it starts as soon as the research is in.

If the user says something that changes what to research, save it to the intake file as usual, then pass it on with `update_async_task`. If they want the research stopped, call `cancel_async_task`.

## When it ends

A message with a `<task-notification>` tells you how it ended. It comes from the subagent, not from the user, and the user doesn't see its text. Never thank them for it or quote its tags or the task id. If the same turn also has a message from the user, answer that first.

- **`success`**: the report is at the `output_path` you gave. Mark the todo complete, read the report, and give the user its main points in a few lines. Then continue where the workflow is: for a new prep run, show the Stage 4 tailoring checklist. For an update to an existing report, say what changed.
- **`error` or `timeout`**: say in one line that the research didn't finish, and offer to run it again.
- **`cancelled`**: the user stopped it. Don't restart it unless they ask.
