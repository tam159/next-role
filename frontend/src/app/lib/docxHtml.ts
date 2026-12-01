import DOMPurify from "dompurify";

// A .docx is untrusted input: job descriptions and other uploads often come from
// third parties. Mammoth does not sanitize its output, and the file controls more
// than link targets: an embedded style map can emit any tag and attribute (an
// `onerror` would run as soon as the preview opens). Anything that renders
// mammoth HTML must use this module.

/** Keeps document ids (bookmarks, footnotes, comments) apart from the app's own. */
export const DOCX_ID_PREFIX = "docx-";

// What mammoth emits with its default style map. Classes and inline styles are
// left out on purpose, so a document cannot draw over the app.
const ALLOWED_TAGS = [
  ...["h1", "h2", "h3", "h4", "h5", "h6", "p", "br"],
  ...["strong", "em", "s", "sub", "sup", "a", "img", "input"],
  ...["ul", "ol", "li", "dl", "dt", "dd"],
  ...["table", "thead", "tbody", "tr", "th", "td"],
];
const ALLOWED_ATTR = ["href", "target", "id", "src", "alt", "colspan", "rowspan", "checked"];

// Extra checks on top of DOMPurify's own URL filtering, which also accepts
// relative links, more schemes, and remote images (which would reveal that the
// file was opened). Attributes not listed here have no extra check. This is a Map
// because the document picks the names, and `__proto__` would match on an object.
const ATTR_CHECKS = new Map<string, (value: string) => boolean>([
  ["href", (value) => /^(?:https?:|mailto:|#)/i.test(value)],
  ["src", (value) => /^data:image\/[a-z0-9.+-]+;base64,/i.test(value)],
  ["target", (value) => value === "_blank"],
  ["id", (value) => value.startsWith(DOCX_ID_PREFIX)],
]);

type Purifier = ReturnType<typeof DOMPurify>;
let purifier: Purifier | null = null;

// Created on first use: this module is also loaded during server rendering, where
// there is no window. A separate instance keeps these hooks out of any other use.
function getPurifier(): Purifier {
  if (purifier) return purifier;
  const instance = DOMPurify(window);
  if (!instance.isSupported) return instance;
  instance.addHook("uponSanitizeAttribute", (_node, data) => {
    const isAllowed = ATTR_CHECKS.get(data.attrName);
    if (isAllowed && !isAllowed(data.attrValue)) data.keepAttr = false;
  });
  instance.addHook("afterSanitizeAttributes", (node) => {
    if (node.hasAttribute("target")) node.setAttribute("rel", "noopener noreferrer");
    // Mammoth only emits checkboxes; never let one become a text or password field.
    if (node.nodeName === "INPUT") node.setAttribute("type", "checkbox");
  });
  purifier = instance;
  return instance;
}

/** Sanitizes mammoth HTML. Browser only; safe to run on its own output. */
export function sanitizeDocxHtml(html: string): string {
  const instance = getPurifier();
  // DOMPurify returns its input unchanged when unsupported, so show nothing instead.
  if (!instance.isSupported) return "";
  return instance.sanitize(html, {
    ALLOWED_TAGS,
    ALLOWED_ATTR,
    ALLOW_ARIA_ATTR: false,
    ALLOW_DATA_ATTR: false,
  });
}

/** Converts .docx bytes to HTML that is safe to put in the page. */
export async function convertDocxToSafeHtml(arrayBuffer: ArrayBuffer): Promise<string> {
  const mammoth = await import("mammoth");
  const result = await mammoth.convertToHtml(
    { arrayBuffer },
    { idPrefix: DOCX_ID_PREFIX, includeEmbeddedStyleMap: false }
  );
  return sanitizeDocxHtml(result.value);
}
