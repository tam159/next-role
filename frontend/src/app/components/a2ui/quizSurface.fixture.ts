import type { A2uiMessage } from "@/app/lib/a2ui";

/**
 * What `present_quiz` returns for one question — the output of
 * `build_quiz_messages` in `backend/agents/career_agent/quiz.py`, verbatim.
 * Refresh it from there when the card's layout changes.
 */
export const QUIZ_SURFACE: A2uiMessage[] = [
  {
    version: "v0.9",
    createSurface: {
      surfaceId: "quiz-call_1",
      catalogId: "https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json",
    },
  },
  {
    version: "v0.9",
    updateComponents: {
      surfaceId: "quiz-call_1",
      components: [
        { id: "root", component: "Card", child: "body" },
        {
          id: "body",
          component: "Column",
          children: ["topic", "question", "options", "actions"],
        },
        { id: "question", component: "Text", text: "What makes a commit durable?" },
        {
          id: "options",
          component: "ChoicePicker",
          variant: "mutuallyExclusive",
          options: [
            { label: "A write-ahead log", value: "A write-ahead log" },
            { label: "Two-phase commit", value: "Two-phase commit" },
            { label: "A bloom filter", value: "A bloom filter" },
          ],
          value: { path: "/answer" },
        },
        { id: "actions", component: "Row", justify: "end", children: ["submit"] },
        {
          id: "submit",
          component: "Button",
          variant: "primary",
          child: "submit_label",
          checks: [
            {
              condition: { call: "required", args: { value: { path: "/answer" } } },
              message: "Pick an answer first",
            },
          ],
          action: {
            event: {
              name: "submit_quiz_answer",
              context: {
                question: "What makes a commit durable?",
                answer: { path: "/answer" },
              },
            },
          },
        },
        { id: "submit_label", component: "Text", text: "Submit answer" },
        { id: "topic", component: "Text", variant: "caption", text: "Storage" },
      ],
    },
  },
  {
    version: "v0.9",
    updateDataModel: { surfaceId: "quiz-call_1", path: "/answer", value: [] },
  },
];
