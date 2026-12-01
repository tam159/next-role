"use client";

import React, { useEffect, useState } from "react";
import { Prism as SyntaxHighlighter } from "react-syntax-highlighter";
import { oneLight } from "react-syntax-highlighter/dist/esm/styles/prism";
import { MarkdownContent } from "@/app/components/MarkdownContent";
import { sanitizeDocxHtml } from "@/app/lib/docxHtml";
import {
  PRINT_FILE_STORAGE_KEY,
  type PrintPayload,
  basenameWithoutExtension,
  parsePayload,
} from "./printPayload";

const PRINT_STYLES = `
@page { margin: 0.75in; size: letter; }

.print-root {
  color-scheme: light;
  background: #ffffff;

  /* App-specific color variables — light theme, mirroring globals.css :root */
  --color-primary: #5b5bd6;
  --color-user-message: #211f1a;
  --color-user-message-bg: #ecebfb;
  --color-avatar-bg: #ecebfb;
  --color-secondary: #4a47c4;
  --color-success: #3f9d6b;
  --color-warning: #c47a16;
  --color-error: #d9534f;
  --color-background: #f3f0e9;
  --color-canvas: #f3f0e9;
  --color-subagent-hover: #f4f1ea;
  --color-surface: #ffffff;
  --color-surface-raised: #ffffff;
  --color-tool-surface: #fbfaf5;
  --color-tool-surface-hover: #f4f1ea;
  --color-border: #e7e1d4;
  --color-border-light: #efeadf;
  --color-text-primary: #211f1a;
  --color-text-secondary: #6e6a60;
  --color-text-tertiary: #9c968b;

  color: var(--color-text-primary);
}

@media print {
  body { background: #ffffff !important; }
  [data-sonner-toaster] { display: none !important; }
  a { color: inherit !important; text-decoration: underline; }
  pre, code { white-space: pre-wrap !important; word-break: break-word !important; }
  pre, blockquote, table { break-inside: avoid; }
  h1, h2, h3 { break-after: avoid; }
  img { max-width: 100% !important; page-break-inside: avoid; }
}
`;

export default function PrintFilePage(): React.JSX.Element {
  const [payload, setPayload] = useState<PrintPayload | null>(null);
  const [missing, setMissing] = useState(false);

  useEffect(() => {
    const raw = sessionStorage.getItem(PRINT_FILE_STORAGE_KEY);
    sessionStorage.removeItem(PRINT_FILE_STORAGE_KEY);
    const parsed = parsePayload(raw);
    if (parsed) {
      setPayload(parsed);
      document.title = basenameWithoutExtension(parsed.path);
    } else {
      setMissing(true);
    }
  }, []);

  useEffect(() => {
    if (!payload) return;
    let cancelled = false;
    const trigger = async () => {
      try {
        await document.fonts?.ready;
      } catch {
        // older browsers without fonts API — proceed anyway
      }
      if (cancelled) return;
      requestAnimationFrame(() => {
        if (!cancelled) window.print();
      });
    };
    const onAfterPrint = () => window.close();
    window.addEventListener("afterprint", onAfterPrint);
    void trigger();
    return () => {
      cancelled = true;
      window.removeEventListener("afterprint", onAfterPrint);
    };
  }, [payload]);

  return (
    <>
      <style>{PRINT_STYLES}</style>
      <div className="print-root mx-auto max-w-[7in] p-6">
        {/* A captured payload wins over `missing`: React Strict Mode (dev) runs the
            mount effect twice, and the first pass already consumed the one-shot
            sessionStorage entry, so the second pass sees nothing and flags `missing`. */}
        {payload ? (
          <PrintBody payload={payload} />
        ) : missing ? (
          <p className="text-sm text-(--color-text-secondary)">
            No file to print. Open a file from the Workspace and click <em>Save as PDF</em>.
          </p>
        ) : null}
      </div>
    </>
  );
}

function PrintBody({ payload }: { payload: PrintPayload }): React.JSX.Element {
  if (payload.kind === "markdown") {
    return <MarkdownContent content={payload.content} />;
  }
  if (payload.kind === "docx") {
    return (
      <div
        className="docx-preview prose prose-sm max-w-none text-black"
        // Untrusted: the .docx may come from a third party. The preview already
        // sanitized this HTML, but sessionStorage does not guarantee that, so
        // sanitize it again here.
        dangerouslySetInnerHTML={{ __html: sanitizeDocxHtml(payload.content) }}
      />
    );
  }
  return (
    <SyntaxHighlighter
      language={payload.language || "text"}
      style={oneLight}
      showLineNumbers
      wrapLongLines
      customStyle={{
        margin: 0,
        borderRadius: "0.5rem",
        fontSize: "0.875rem",
        background: "#ffffff",
      }}
      lineProps={{ style: { whiteSpace: "pre-wrap", wordBreak: "break-word" } }}
    >
      {payload.content}
    </SyntaxHighlighter>
  );
}
