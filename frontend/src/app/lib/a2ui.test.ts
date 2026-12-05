import {
  A2UI_REPLY_KEY,
  QUIZ_SUBMIT_ACTION,
  QUIZ_TOOL_NAME,
  UI_TOOL_NAME,
  formatActionReply,
  humanize,
  parseA2uiResult,
  quizAnswerText,
  readA2uiReply,
  replyTextFor,
  withChoiceLabels,
  withReplyData,
  type A2uiMessage,
} from "@/app/lib/a2ui";

const SURFACE: A2uiMessage[] = [
  { version: "v0.9", createSurface: { surfaceId: "ui-1", catalogId: "basic" } },
  {
    version: "v0.9",
    updateComponents: {
      surfaceId: "ui-1",
      components: [{ id: "root", component: "Text", text: "Hi" }],
    },
  },
];

describe("parseA2uiResult", () => {
  it("reads an artifact, which arrives already parsed", () => {
    expect(parseA2uiResult(SURFACE)).toEqual(SURFACE);
  });

  it("reads JSON text", () => {
    expect(parseA2uiResult(JSON.stringify(SURFACE))).toEqual(SURFACE);
  });

  it.each([
    ["the tools' error prose", "Error: the card was not shown.\n- no Button"],
    ["no artifact", undefined],
    ["an empty list", []],
    ["a non-list", SURFACE[0]],
    ["another protocol version", [{ version: "1.0", createSurface: {} }]],
    ["an unknown message kind", [{ version: "v0.9", beginRendering: {} }]],
    ["two kinds in one message", [{ version: "v0.9", createSurface: {}, deleteSurface: {} }]],
  ])("rejects %s", (_label, result) => {
    expect(parseA2uiResult(result)).toBeNull();
  });
});

describe("withReplyData", () => {
  it("replays the submitted data model into the card it came from", () => {
    const messages = withReplyData(SURFACE, { surfaceId: "ui-1", data: { role: "Staff" } });

    expect(messages.slice(0, SURFACE.length)).toEqual(SURFACE);
    expect(messages.at(-1)).toEqual({
      version: "v0.9",
      updateDataModel: { surfaceId: "ui-1", path: "/", value: { role: "Staff" } },
    });
  });

  it("ignores a reply from another card, or none", () => {
    expect(withReplyData(SURFACE, { surfaceId: "ui-2", data: {} })).toBe(SURFACE);
    expect(withReplyData(SURFACE, undefined)).toBe(SURFACE);
  });
});

describe("readA2uiReply", () => {
  it("reads the answers a card left on its message", () => {
    const reply = { surfaceId: "ui-1", data: { role: "Staff" } };

    expect(readA2uiReply({ [A2UI_REPLY_KEY]: reply })).toEqual(reply);
  });

  it.each([
    ["a typed message", {}],
    ["no kwargs", undefined],
    ["a malformed reply", { [A2UI_REPLY_KEY]: { surfaceId: 3 } }],
  ])("is undefined for %s", (_label, kwargs) => {
    expect(readA2uiReply(kwargs)).toBeUndefined();
  });
});

describe("humanize", () => {
  it.each([
    ["submit_intake", "Submit intake"],
    ["approveChanges", "Approve changes"],
    ["target-role", "Target role"],
  ])("%s → %s", (key, expected) => {
    expect(humanize(key)).toBe(expected);
  });
});

describe("formatActionReply", () => {
  it("lists each context entry under the button's event", () => {
    const text = formatActionReply({
      name: "submit_intake",
      context: {
        target_role: "Staff Engineer",
        interview_date: "2026-12-20",
        focus_areas: ["System design", "Kafka"],
        relocate: false,
        notes: "",
      },
    });

    expect(text).toBe(
      [
        "Submit intake",
        "Target role: Staff Engineer",
        "Interview date: 2026-12-20",
        "Focus areas: System design, Kafka",
        "Relocate: no",
        "Notes: (blank)",
      ].join("\n")
    );
  });

  it("puts long list items on their own lines", () => {
    const text = formatActionReply({
      name: "approve_changes",
      context: {
        approved: [
          "Lead the summary with the payments platform migration",
          "Move Kafka into the first skills line",
        ],
        declined: [],
      },
    });

    expect(text).toBe(
      [
        "Approve changes",
        "Approved:",
        "  - Lead the summary with the payments platform migration",
        "  - Move Kafka into the first skills line",
        "Declined: (none)",
      ].join("\n")
    );
  });

  it("is just the event when the button sends no context", () => {
    expect(formatActionReply({ name: "skip", context: {} })).toBe("Skip");
  });
});

describe("quizAnswerText", () => {
  it("is the picked options, one per line", () => {
    const action = { name: QUIZ_SUBMIT_ACTION, context: { question: "Q?", answer: ["a", "b"] } };

    expect(quizAnswerText(action)).toBe("a\nb");
  });

  it.each([
    ["another action", { name: "something_else", context: { answer: ["a"] } }],
    ["no selection", { name: QUIZ_SUBMIT_ACTION, context: { answer: [] } }],
    ["a malformed answer", { name: QUIZ_SUBMIT_ACTION, context: { answer: "a" } }],
  ])("ignores %s", (_label, action) => {
    expect(quizAnswerText(action)).toBeNull();
  });
});

describe("replyTextFor", () => {
  const action = {
    name: QUIZ_SUBMIT_ACTION,
    context: { question: "Q?", answer: ["a"] },
    surfaceId: "s",
    data: {},
  };

  it("keeps the quiz's own short answer", () => {
    expect(replyTextFor(QUIZ_TOOL_NAME, action)).toBe("a");
  });

  it("uses the generic format for agent-composed cards", () => {
    expect(replyTextFor(UI_TOOL_NAME, action)).toBe("Submit quiz answer\nQuestion: Q?\nAnswer: a");
  });
});

describe("withChoiceLabels", () => {
  const CHECKLIST: A2uiMessage[] = [
    { version: "v0.9", createSurface: { surfaceId: "ui-2", catalogId: "basic" } },
    {
      version: "v0.9",
      updateComponents: {
        surfaceId: "ui-2",
        components: [
          {
            id: "summary",
            component: "ChoicePicker",
            options: [
              { label: "Lead with ledger work", value: "sum_ledger" },
              { label: "Mention PostgreSQL at scale", value: "sum_pg" },
            ],
            value: { path: "/summary" },
          },
          { id: "notes", component: "TextField", label: "Notes", value: { path: "/notes" } },
          {
            id: "submit",
            component: "Button",
            child: "label",
            action: {
              event: {
                name: "approve",
                context: { summary: { path: "/summary" }, notes: { path: "/notes" } },
              },
            },
          },
        ],
      },
    },
  ];

  it("shows picked options by the labels the user saw", () => {
    const action = withChoiceLabels(CHECKLIST, {
      surfaceId: "ui-2",
      sourceComponentId: "submit",
      context: { summary: ["sum_ledger", "sum_pg"], notes: "sum_ledger" },
    });

    expect(action.context).toEqual({
      summary: ["Lead with ledger work", "Mention PostgreSQL at scale"],
      // Only entries that read a picker's path are relabelled.
      notes: "sum_ledger",
    });
  });

  it("leaves the action alone when the button can't be found", () => {
    const action = { surfaceId: "ui-2", context: { summary: ["sum_ledger"] } };

    expect(withChoiceLabels(CHECKLIST, action)).toBe(action);
  });
});
