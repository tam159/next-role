import { render, screen } from "@testing-library/react";
import PrintFilePage from "./page";
import { PRINT_FILE_STORAGE_KEY, type PrintPayload } from "./printPayload";

vi.mock("@/app/components/MarkdownContent", () => ({ MarkdownContent: () => null }));
vi.mock("react-syntax-highlighter", () => ({ Prism: () => null }));
vi.mock("react-syntax-highlighter/dist/esm/styles/prism", () => ({ oneLight: {} }));

function renderDocx(content: string) {
  const payload: PrintPayload = { path: "upload/jd.docx", kind: "docx", content };
  sessionStorage.setItem(PRINT_FILE_STORAGE_KEY, JSON.stringify(payload));
  return render(<PrintFilePage />);
}

beforeEach(() => {
  // jsdom does not implement printing.
  vi.stubGlobal("print", vi.fn());
});

afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
  document.title = "";
});

describe("PrintFilePage docx", () => {
  it("sanitizes stored HTML, which may not have come from the preview", async () => {
    const { container } = renderDocx(
      '<p>Body</p><a href="javascript:void(0)">Bad link</a>' +
        '<img src="x" onerror="void(0)"><iframe srcdoc="framed"></iframe>' +
        '<div class="fixed inset-0" style="position:fixed">Overlay</div>'
    );

    expect(await screen.findByText("Bad link")).not.toHaveAttribute("href");
    expect(container.querySelector(".prose")?.innerHTML).not.toMatch(
      /javascript:|onerror|iframe|src=|class=|style=/i
    );
  });

  it("keeps normal document content", async () => {
    const html =
      "<h1>Title</h1><p><strong>bold</strong> <em>italic</em></p><ul><li>item</li></ul>" +
      "<table><tbody><tr><td>cell</td></tr></tbody></table>" +
      '<a href="https://example.com/">Web</a><a href="mailto:alex.rivera@example.com">Mail</a>' +
      '<img alt="Logo" src="data:image/png;base64,iVBORw0KGgo=">';
    const { container } = renderDocx(html);

    expect(await screen.findByRole("heading", { name: "Title" })).toBeInTheDocument();
    expect(container.querySelector(".prose")?.innerHTML).toBe(html);
  });
});
