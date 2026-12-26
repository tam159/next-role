import type { A2uiMessage } from "@/app/lib/a2ui";

/**
 * An intake form of the kind the career agent composes with `show_ui`, as the
 * backend wraps it: prefilled role, an interview date, chip choices taken from
 * the JD, free text, and a submit button that sends every answer back.
 */
export const INTAKE_SURFACE: A2uiMessage[] = [
  {
    version: "v0.9",
    createSurface: {
      surfaceId: "ui-call_7",
      catalogId: "https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json",
    },
  },
  {
    version: "v0.9",
    updateComponents: {
      surfaceId: "ui-call_7",
      components: [
        { id: "root", component: "Card", child: "body" },
        {
          id: "body",
          component: "Column",
          children: ["title", "role", "date", "rounds", "notes", "submit"],
        },
        { id: "title", component: "Text", variant: "h4", text: "A few details for Acme" },
        { id: "role", component: "TextField", label: "Role", value: { path: "/role" } },
        {
          id: "date",
          component: "DateTimeInput",
          label: "Interview date",
          enableDate: true,
          value: { path: "/date" },
        },
        {
          id: "rounds",
          component: "ChoicePicker",
          label: "Rounds you expect",
          variant: "multipleSelection",
          displayStyle: "chips",
          options: [
            { label: "System design", value: "System design" },
            { label: "Coding", value: "Coding" },
            { label: "Behavioral", value: "Behavioral" },
          ],
          value: { path: "/rounds" },
        },
        {
          id: "notes",
          component: "TextField",
          label: "Anything else?",
          variant: "longText",
          value: { path: "/notes" },
        },
        {
          id: "submit",
          component: "Button",
          variant: "primary",
          child: "submit_label",
          checks: [
            {
              condition: { call: "required", args: { value: { path: "/date" } } },
              message: "Add the interview date",
            },
          ],
          action: {
            event: {
              name: "submit_intake",
              context: {
                role: { path: "/role" },
                interview_date: { path: "/date" },
                rounds: { path: "/rounds" },
                notes: { path: "/notes" },
              },
            },
          },
        },
        { id: "submit_label", component: "Text", text: "Save details" },
      ],
    },
  },
  {
    version: "v0.9",
    updateDataModel: {
      surfaceId: "ui-call_7",
      path: "/",
      value: { role: "Senior Backend Engineer", date: "", rounds: [], notes: "" },
    },
  },
];
