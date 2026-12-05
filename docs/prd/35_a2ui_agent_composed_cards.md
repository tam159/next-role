---
type: PRD
title: "Agent-Composed A2UI Cards — intake form and tailoring checklist"
description: "A show_ui tool lets the career agent compose interactive cards from the A2UI basic catalog per conversation — an intake form that asks only what the CV and JD don't answer, a tailoring checklist of this report's edits — validated server-side, rendered from the tool artifact with @a2ui/react, and answered as an ordinary chat message."
tags: [agent, frontend, ui, workflow]
timestamp: '2026-12-05T22:02:13+07:00'
status: "shipped"
scope: "career agent tools + playbook, chat message column"
version: v1
---

**Extends:** [Career-Agent Workflow Orchestration](08_agent_workflow.md), [Analytics Agent — natural-language questions over the warehouse](32_analytics_agent.md)

# Why

The agent server now speaks [A2UI](https://github.com/a2ui-project/a2ui), a declarative protocol where an agent sends a surface (a flat component list from a catalog plus a data model) and the client draws it with native components. The question was whether to enable it and what it could do for NextRole. Until now the career agent collected structured input in prose: Stage 1 asked for the prep timeline and extra context in a message, and Stage 4 tailored the resume with no say from the user over which edits were made or which missing skills they actually had.

Hand-built cards would cover the anticipated questions, but then A2UI adds nothing: a component we write and the agent fills is the existing `ChartCard` pattern. A2UI's value is the long tail — UI the agent composes for this CV and this JD, which differs every run. So the agent gets one generic tool and the playbook teaches it two cards to compose: an intake form and a tailoring checklist.

# What the user sees

- **Intake form** (end of Stage 2, when timeline or context is missing): the agent reads the processed CV and JD and asks only what they leave open — interview date (required), the rounds the JD names as multi-select chips, a work-mode choice only when the JD offers more than one, a notes field naming the gaps it found. Inferred answers come prefilled.
- **Tailoring checklist** (start of Stage 4, before `resume-tailor` and `interview-coach` spawn): one checkbox list per resume section with concrete edits from the research report, all ticked; a separate list of JD skills the CV doesn't show, unticked ("tick only what you've genuinely used"); a notes field for detail. Saying "just go ahead" skips it.
- **Practice quiz** (`present_quiz`): one multiple-choice question with a fixed layout, the contrast case where the agent sends only data.
- Pressing a card's button sends a readable message in the user's bubble (`Intake submitted` / `Interview date: …` / one line per answer, picked options by label). The card then locks (`inert`, 75% opacity) and keeps the sent answers, also after a reload. Cards follow the paper/espresso palette, the chosen accent and light/dark.
- `A2A_A2UI_ENABLED` stays off. It only affects `/a2a/{assistant_id}`, which the frontend never calls; it matters only for external A2A clients.

# How — the key architectural choices

**One tool where the model writes the components and the server owns everything else.** `show_ui(components, data)` takes the flat A2UI component list and the initial data model. The tool adds the `createSurface`/`updateComponents`/`updateDataModel` envelopes (surface id from the tool-call id), seeds empty values for unseeded inputs, and refuses the card with a precise, fixable error list when it fails the basic catalog's JSON schema (one validator per component type, so the error names the component and field), has duplicate ids, a missing root, dangling references or cycles, gives an input a literal `value` instead of a `{"path"}` binding, has a button context reading a path nothing writes, or has no button that can answer. The catalog schemas are vendored from `@a2ui/web_core` 0.17.0 — the package the frontend renders with — so server and client agree on the catalog.

**The card rides the tool message's artifact, not its content.** Both tools use `response_format="content_and_artifact"`: the model reads one line ("The card is shown. End your turn now…") while the A2UI messages go to the UI as `ToolMessage.artifact`, which survives checkpointing and streaming. The model already wrote the card in its call, so echoing it back would double its token cost. `A2uiToolCard` renders the artifact (falling back to a result that is itself A2UI JSON) from message history, never from live stream events, so a reopened thread redraws every card — the same reasoning as `ChartCard`.

**Answers come back as a normal chat message, not an A2UI action envelope or an interrupt resume.** A button press is formatted into readable text (event name, then `Key: value` per context entry) and sent through `sendMessage`, with the card's full data model in `additional_kwargs.a2ui_reply`. The agent needs no special handling and the thread reads the same without the UI; a reply typed by hand works just as well. On reload, the next human message's `a2ui_reply` is replayed into its card as one more `updateDataModel`, and its presence locks the card.

# Files of interest

| Concern | Path |
|---|---|
| `show_ui`: envelopes, seeding, schema + structure + binding checks, model-facing catalog guide | `backend/agents/career_agent/a2ui.py` (`check_components`, `_binding_problems` ~205, `seed_input_defaults` ~291, `show_ui` ~321) |
| Vendored basic catalog + common types, provenance | `backend/agents/career_agent/a2ui_catalog/` |
| Fixed-layout quiz card | `backend/agents/career_agent/quiz.py` (`build_quiz_messages`, `present_quiz`) |
| Tool registration | `backend/agents/career_agent/agents.py` |
| When/how to compose the intake form and checklist, Stage 1/4 hooks | `backend/agents/career_agent/CAREER_AGENT.md` ("Cards (`show_ui`)", Stage 4) |
| Parse, replay, reply formatting, choice labels | `frontend/src/app/lib/a2ui.ts` (`withReplyData`, `readA2uiReply`, `withChoiceLabels`, `formatActionReply`) |
| Renderer wrapper, token mapping, zod-split cast | `frontend/src/app/components/a2ui/A2uiSurfaceView.tsx` |
| Card states, lazy load, reply hand-off | `frontend/src/app/components/a2ui/A2uiToolCard.tsx` |
| Reply lookup + send with `a2ui_reply` | `frontend/src/app/components/ChatInterface.tsx` (`repliesAfter`, `sendCardReply`), `frontend/src/app/hooks/useChat.ts` (`sendMessage`) |
| Artifact on the tool call | `frontend/src/app/types/types.ts` (`ToolCall.artifact`) |
| Native radios/checkboxes inside cards | `frontend/src/app/globals.css` (`.a2ui-host`, ~563) |
| Tests (backend runs cards through the server's own A2UI validator; frontend drives the real renderer) | `backend/tests/career_agent/test_a2ui.py`, `test_quiz.py`, `frontend/src/app/components/a2ui/*.test.tsx`, `frontend/src/app/lib/a2ui.test.ts` |

# Decisions worth remembering

- **Dynamic composition over hand-built cards.** The first spike built the quiz card from a fixed layout in code. That works, but it is what any component-per-tool design already gives; the point of A2UI is UI nobody anticipated, so the intake form and checklist are composed by the agent and the quiz is kept only as the fixed-schema contrast. This knowingly trades against the rule of not making the model emit large tool args, which is why the card is never echoed back and why errors are specific enough to fix in one retry.
- **Reject unbound inputs instead of trusting the prompt.** In the first live run the model gave every input a literal `value` (`"value": ""`); nothing typed reached the data model and the required-date check kept Submit disabled forever. The tool description now says it explicitly, but the guarantee is `_binding_problems`. With the error, the model redrew a working form on its first retry.
- **Send option labels, not values.** The model names ChoicePicker values with short ids (`sum_ledger`). `withChoiceLabels` follows the pressed button's context paths to the pickers that write them and swaps values for the labels the user saw, so both the bubble and the agent read real text.
- **The checklist protects truthfulness.** Missing JD skills start unticked; the agent passes `resume-tailor` only `Approved changes` and `Confirmed skills` with an explicit do-not-apply list, and tells `interview-coach` which skills are gaps, not stories.
- **Theme by variables on a wrapper, not by restyling components.** The catalog draws with `--a2ui-*` variables; `A2uiSurfaceView` maps them to app tokens on `.a2ui-host`, so accent and light/dark follow with no per-theme code. The catalog's controls have no shadow root, so the Tailwind forms reset in the base layer stripped radios and checkboxes to invisible white discs; `.a2ui-host` restores `appearance: auto` with the accent.
- **zod 3/4 split handled with one cast.** `@a2ui/react` resolves the app's zod 4 as a peer while `@a2ui/web_core` carries zod 3, so their surface types disagree in the schema field only; the renderer never imports zod at runtime, so one cast at the hand-off is safe.
- **Renderer loaded lazily.** `A2uiSurfaceView` is a `next/dynamic` import with `ssr: false`: the renderer registers custom elements at import and most sessions never show a card.

# Deferred (intentional non-goals for v1)

- **Publishing cards to A2A clients.** The server's `A2A_A2UI_TOOL_CALL_RESULTS` publishes a tool's *content*; ours is a one-line note. Revisit if an external A2A host needs these cards — e.g. put the A2UI in content for A2A runs only.
- **A2UI v1.0.** The renderer supports it, but the server's A2A validator is v0.9 and v0.9 was enough; move both together.
- **Custom catalog components** (a skill-gap meter, a resume diff). Blocked on the zod split above and not needed for the two cards.
- **Progressive rendering while args stream.** The card appears when the tool returns; the args stream into the rail meanwhile.
- **Folding `present_quiz` into `show_ui`.** Kept separate as the cheap, fixed-schema case.
- **Production bundle size** of `@a2ui/web_core` was not measured.

# How to verify end-to-end

1. `docker compose up -d`, sign up a throwaway account (e.g. `alex.rivera+test@example.com`), and upload a demo CV in Workspace → Files.
2. In a new thread, paste a JD that names its interview rounds and two locations. The agent processes both and shows an intake form whose chips are those rounds and whose work-mode choice is those locations. Submit stays disabled until the date is set.
3. Submit. The user bubble shows `Intake submitted` and one line per answer; `/processed/<resume>-<jd>-intake.md` holds them. Reload: the form is locked and still shows the answers.
4. Let research run. A tailoring checklist appears; untick two edits, tick one missing skill, add detail, submit. Open the `task` call for `resume-tailor`: it lists only the ticked edits, a do-not-apply list, and the confirmed skill.
5. Ask "quiz me on PostgreSQL indexing" for the fixed-layout card.
6. Tests: `cd backend && uv run pytest tests/career_agent/test_a2ui.py tests/career_agent/test_quiz.py` and `cd frontend && pnpm exec vitest run src/app/components/a2ui src/app/lib/a2ui.test.ts`.
