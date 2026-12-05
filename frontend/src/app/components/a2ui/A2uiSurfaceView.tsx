"use client";

import {
  useEffect,
  useMemo,
  type ComponentProps,
  type ComponentType,
  type CSSProperties,
} from "react";
import { A2uiSurface, MarkdownComponentContext, type MarkdownComponentProps } from "@a2ui/react";
import { MessageProcessor, type SurfaceModel } from "@a2ui/web_core";
import { basicCatalog } from "@a2ui/web_core/v0_9/basic_catalog";
import type { A2uiAction, A2uiMessage } from "@/app/lib/a2ui";

/**
 * The A2UI basic catalog draws with its own `--a2ui-*` variables. Pointing
 * them at the app's tokens makes agent-built UI follow the paper palette, the
 * chosen accent and light/dark with no per-theme work — the tokens already
 * switch. Set on the wrapper (not `:root`) so nothing outside a card changes.
 */
const THEME = {
  "--a2ui-color-background": "var(--color-background)",
  "--a2ui-color-on-background": "var(--color-text-primary)",
  "--a2ui-color-surface": "var(--color-surface-raised)",
  "--a2ui-color-on-surface": "var(--color-text-primary)",
  "--a2ui-color-primary": "var(--brand-accent)",
  "--a2ui-color-primary-hover": "var(--brand-accent-hover)",
  "--a2ui-color-on-primary": "#ffffff",
  "--a2ui-color-secondary": "var(--color-surface)",
  "--a2ui-color-secondary-hover": "var(--color-tool-surface-hover)",
  "--a2ui-color-on-secondary": "var(--color-text-primary)",
  "--a2ui-color-input": "var(--color-surface-raised)",
  "--a2ui-color-on-input": "var(--color-text-primary)",
  "--a2ui-color-border": "var(--color-border)",
  "--a2ui-border": "1px solid var(--color-border)",
  "--a2ui-border-radius": "14px",
  "--a2ui-font-size": "15px",
  "--a2ui-font-scale": "1.1",
  "--a2ui-card-margin": "0",
  "--a2ui-card-padding": "16px",
  "--a2ui-card-box-shadow": "none",
  "--a2ui-button-margin": "0",
  "--a2ui-button-border-radius": "8px",
  "--a2ui-button-font-weight": "500",
  "--a2ui-choicepicker-gap": "10px",
  "--a2ui-choicepicker-label-font-weight": "400",
  "--a2ui-line-height-headings": "1.4",
} as CSSProperties;

type Processor = MessageProcessor;
type Surface = SurfaceModel;

/**
 * `@a2ui/react` declares zod as a peer, so its types resolve the app's zod 4,
 * while `@a2ui/web_core` carries its own zod 3. The two packages therefore
 * disagree about a surface's component type, in the schema field only. The
 * renderer never imports zod at runtime, so the mismatch is purely in types
 * and one cast at the hand-off is safe.
 */
type RenderableSurface = ComponentProps<typeof A2uiSurface>["surface"];

interface A2uiSurfaceViewProps {
  messages: A2uiMessage[];
  onAction?: (action: A2uiAction) => void;
  /**
   * Renders the Markdown in `Text` components. Without it text shows as
   * written. The catalog reads one renderer for the whole page, so every card
   * on a page should pass the same component, or none.
   */
  markdown?: ComponentType<MarkdownComponentProps>;
}

/** Build the surfaces a message list describes, or null when it is malformed. */
function buildSurfaces(messages: A2uiMessage[]): Surface[] | null {
  const processor: Processor = new MessageProcessor([basicCatalog]);
  try {
    // The messages are agent output: a malformed tree throws here rather than
    // half-rendering.
    processor.processMessages(messages as Parameters<Processor["processMessages"]>[0]);
  } catch (error) {
    console.error("A2UI surface could not be rendered", error);
    return null;
  }
  return Array.from(processor.model.surfacesMap.values());
}

/**
 * Draws the surfaces a list of A2UI messages describes.
 *
 * The whole list is processed at once: a tool result is complete when it
 * arrives, so there is no stream to follow and no surface appears later.
 *
 * Loaded lazily by its callers: the renderer and the catalog's custom elements
 * are sizeable and touch the DOM at import, and most sessions never see one.
 */
export function A2uiSurfaceView({ messages, onAction, markdown }: A2uiSurfaceViewProps) {
  const surfaces = useMemo(() => buildSurfaces(messages), [messages]);

  useEffect(() => {
    if (!surfaces || !onAction) return;
    const subscriptions = surfaces.map((surface) =>
      surface.onAction.subscribe((action) =>
        onAction({
          name: action.name,
          context: action.context ?? {},
          surfaceId: surface.id,
          sourceComponentId: action.sourceComponentId,
          data: (surface.dataModel.get("/") as Record<string, unknown> | undefined) ?? {},
        })
      )
    );
    return () => subscriptions.forEach((subscription) => subscription.unsubscribe());
  }, [surfaces, onAction]);

  if (!surfaces) {
    return <p className="text-[13px] text-secondary">This card could not be displayed.</p>;
  }

  return (
    <div style={THEME} className="a2ui-host text-primary">
      <MarkdownComponentContext.Provider value={markdown}>
        {surfaces.map((surface) => (
          <A2uiSurface key={surface.id} surface={surface as unknown as RenderableSurface} />
        ))}
      </MarkdownComponentContext.Provider>
    </div>
  );
}
