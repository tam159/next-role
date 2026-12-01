import { DOCX_ID_PREFIX, convertDocxToSafeHtml, sanitizeDocxHtml } from "./docxHtml";

const convertToHtml = vi.hoisted(() => vi.fn());
vi.mock("mammoth", () => ({ convertToHtml }));

const PNG = "data:image/png;base64,iVBORw0KGgo=";

function sanitizeToDom(html: string): HTMLElement {
  const root = document.createElement("div");
  root.innerHTML = sanitizeDocxHtml(html);
  return root;
}

describe("sanitizeDocxHtml", () => {
  it.each([
    ["headings", "<h1>One</h1><h2>Two</h2><h6>Six</h6>"],
    [
      "inline formatting",
      "<p><strong>b</strong><em>i</em><s>s</s>H<sub>2</sub>O<sup>2</sup><br>x</p>",
    ],
    ["nested lists", "<ul><li>a<ol><li>b</li></ol></li></ul>"],
    [
      "tables with merged cells",
      '<table><thead><tr><th colspan="2"><p>H</p></th></tr></thead>' +
        '<tbody><tr><td rowspan="2">a</td><td>b</td></tr></tbody></table>',
    ],
    ["comments", "<dl><dt>Comment</dt><dd>Text</dd></dl>"],
    ["https links", '<a href="https://example.com/a?b=1&amp;c=2#d">x</a>'],
    ["http links", '<a href="http://example.com/">x</a>'],
    ["mailto links", '<a href="mailto:alex.rivera@example.com">x</a>'],
    ["bookmarks", '<a id="docx-top"></a><a href="#docx-top">x</a>'],
    ["embedded png images", `<img alt="Logo" src="${PNG}">`],
    ["embedded svg images", '<img alt="Logo" src="data:image/svg+xml;base64,PHN2Zy8+">'],
  ])("keeps %s unchanged", (_name, html) => {
    expect(sanitizeDocxHtml(html)).toBe(html);
  });

  it.each([
    "javascript:void(0)",
    "JaVaScRiPt:void(0)",
    " javascript:void(0)",
    "java\tscript:void(0)",
    "java&#10;script:void(0)",
    "&#1;javascript:void(0)",
    "javascript&colon;void(0)",
    "vbscript:x",
    "data:text/html,hello",
    "blob:https://example.com/x",
    "file:///tmp/x",
    "ftp://example.com/x",
    "//example.com/x",
    "/settings",
    "settings",
  ])("drops the link target %j but keeps the text", (href) => {
    const link = sanitizeToDom(`<p><a href="${href}">Example link</a></p>`).querySelector("a");
    expect(link).toHaveTextContent("Example link");
    expect(link).not.toHaveAttribute("href");
  });

  it.each([
    "https://example.com/beacon.png",
    "//example.com/beacon.png",
    "/beacon.png",
    "x",
    "javascript:void(0)",
    "data:text/html;base64,aGVsbG8=",
  ])("drops the image source %j", (src) => {
    const img = sanitizeToDom(`<img alt="Logo" src="${src}">`).querySelector("img");
    expect(img).toHaveAttribute("alt", "Logo");
    expect(img).not.toHaveAttribute("src");
  });

  it.each(["onclick", "onerror", "style", "class", "srcset", "name", "data-x", "aria-label"])(
    "drops the %s attribute",
    (attr) => {
      const root = sanitizeToDom(`<p ${attr}="x">Text</p><img ${attr}="x" src="${PNG}">`);
      expect(root.querySelector("p")).not.toHaveAttribute(attr);
      expect(root.querySelector("img")).not.toHaveAttribute(attr);
    }
  );

  it("handles attribute names that match object prototype keys", () => {
    expect(sanitizeDocxHtml('<p __proto__="x" constructor="x">Text</p>')).toBe("<p>Text</p>");
  });

  it.each([
    "<script>void(0)</script>",
    "<style>p{color:red}</style>",
    '<iframe srcdoc="framed"></iframe>',
    '<object data="x"></object>',
    '<embed src="x">',
    '<form action="https://example.com/"><button>Go</button></form>',
    '<meta http-equiv="refresh" content="0;url=https://example.com/">',
    '<base href="https://example.com/">',
    '<link rel="stylesheet" href="https://example.com/x.css">',
    '<svg><a xlink:href="javascript:void(0)"><text>x</text></a></svg>',
    '<math><mtext><img src="x" onerror="void(0)"></mtext></math>',
  ])("removes the disallowed markup in %s", (html) => {
    const root = sanitizeToDom(`<p>Before</p>${html}`);
    expect(root.querySelector("p")).toHaveTextContent("Before");
    expect(root.innerHTML).not.toMatch(
      /<(?:script|style|iframe|object|embed|form|button|meta|base|link|svg|math)|javascript:|onerror|https:/i
    );
  });

  it("keeps only _blank targets and protects the opener", () => {
    const root = sanitizeToDom(
      '<a href="https://example.com/" target="_blank">new</a>' +
        '<a href="https://example.com/" target="_top">top</a>'
    );
    const [blank, top] = root.querySelectorAll("a");
    expect(blank).toHaveAttribute("target", "_blank");
    expect(blank).toHaveAttribute("rel", "noopener noreferrer");
    expect(top).not.toHaveAttribute("target");
  });

  it("drops ids that could collide with the app's own", () => {
    const root = sanitizeToDom('<a id="currentScript"></a><a id="docx-footnote-1"></a>');
    expect([...root.querySelectorAll("a")].map((a) => a.id)).toEqual(["", "docx-footnote-1"]);
  });

  it("keeps checkboxes and turns any other input into one", () => {
    const root = sanitizeToDom('<input type="checkbox" checked="checked"><input type="password">');
    const [checkbox, password] = root.querySelectorAll("input");
    expect(checkbox.type).toBe("checkbox");
    expect(checkbox).toBeChecked();
    expect(password.type).toBe("checkbox");
  });

  it("gives the same result when run on its own output", () => {
    const once = sanitizeDocxHtml(
      '<h1>T</h1><a href="https://example.com/" target="_blank">x</a>' +
        `<a id="docx-a"></a><input type="checkbox"><img src="${PNG}"><a href="javascript:void(0)">y</a>`
    );
    expect(sanitizeDocxHtml(once)).toBe(once);
  });

  it("returns nothing when DOMPurify cannot run", async () => {
    vi.resetModules();
    vi.doMock("dompurify", () => ({
      default: () => ({ isSupported: false, sanitize: (html: string) => html }),
    }));
    try {
      const fresh = await import("./docxHtml");
      expect(fresh.sanitizeDocxHtml("<p>Text</p>")).toBe("");
    } finally {
      vi.doUnmock("dompurify");
      vi.resetModules();
    }
  });
});

describe("convertDocxToSafeHtml", () => {
  it("ignores the document's own style map, prefixes ids, and sanitizes the result", async () => {
    convertToHtml.mockResolvedValueOnce({
      value: '<p><a id="docx-a"></a><a href="javascript:void(0)">Example link</a></p>',
    });
    const arrayBuffer = new ArrayBuffer(4);

    await expect(convertDocxToSafeHtml(arrayBuffer)).resolves.toBe(
      '<p><a id="docx-a"></a><a>Example link</a></p>'
    );
    expect(convertToHtml).toHaveBeenCalledWith(
      { arrayBuffer },
      { idPrefix: DOCX_ID_PREFIX, includeEmbeddedStyleMap: false }
    );
  });
});
