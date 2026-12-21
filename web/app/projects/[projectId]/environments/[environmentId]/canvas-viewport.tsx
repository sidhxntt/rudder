"use client";

import { useReactFlow, type Viewport } from "@xyflow/react";
import { useEffect, useRef, type RefObject } from "react";

export type FlowRect = { x: number; y: number; width: number; height: number };
export type PaneSize = { width: number; height: number };

/** A service node is 14rem wide; used until React Flow has measured it. */
const FALLBACK_NODE = { width: 224, height: 112 };
/** Room kept between a node and the pane edge, so it never sits flush against the panel. */
export const REVEAL_MARGIN = 48;
const PAN_DURATION_MS = 200;

/** Whether a node (flow coordinates) is fully on screen at this viewport, inset by `margin`. */
export function isRectVisible(rect: FlowRect, viewport: Viewport, pane: PaneSize, margin = 0): boolean {
  const left = rect.x * viewport.zoom + viewport.x;
  const top = rect.y * viewport.zoom + viewport.y;
  const right = (rect.x + rect.width) * viewport.zoom + viewport.x;
  const bottom = (rect.y + rect.height) * viewport.zoom + viewport.y;
  return left >= margin && top >= margin && right <= pane.width - margin && bottom <= pane.height - margin;
}

/**
 * The viewport that brings a hidden node back into view: the same zoom, panned
 * so the node is centred in the pane that is left beside the panel. `null`
 * when the node is already visible, so a view the operator arranged is kept.
 */
export function viewportRevealing(rect: FlowRect, viewport: Viewport, pane: PaneSize, margin = REVEAL_MARGIN): Viewport | null {
  if (isRectVisible(rect, viewport, pane, margin)) return null;
  return {
    x: pane.width / 2 - (rect.x + rect.width / 2) * viewport.zoom,
    y: pane.height / 2 - (rect.y + rect.height / 2) * viewport.zoom,
    zoom: viewport.zoom,
  };
}

/**
 * Opening a side panel narrows the canvas pane from the right, which can leave
 * the selected node behind the panel. When the panel opens or closes, or the
 * selection changes, pan the selected node back into view at the operator's
 * zoom; with nothing selected, re-fit only if a node ended up off screen. It
 * never runs on pan, zoom or a poll, so it does not fight a manual view.
 * Render it inside `<ReactFlow>`; `paneRef` is the element that holds it.
 */
export function KeepSelectionInView({
  selectedId,
  panelOpen,
  paneRef,
}: {
  selectedId: string | null;
  panelOpen: boolean;
  paneRef: RefObject<HTMLElement | null>;
}) {
  const flow = useReactFlow();
  const mounted = useRef(false);

  useEffect(() => {
    // The first render is React Flow's own initial `fitView`.
    if (!mounted.current) {
      mounted.current = true;
      return;
    }
    // One frame later the panel has taken its width and the node is measured.
    const frame = requestAnimationFrame(() => {
      const element = paneRef.current;
      if (!element) return;
      const { width, height } = element.getBoundingClientRect();
      if (!width || !height) return;
      const pane = { width, height };
      const viewport = flow.getViewport();
      if (selectedId) {
        const node = flow.getInternalNode(selectedId);
        if (!node) return;
        const next = viewportRevealing(
          {
            ...node.internals.positionAbsolute,
            width: node.measured.width ?? FALLBACK_NODE.width,
            height: node.measured.height ?? FALLBACK_NODE.height,
          },
          viewport,
          pane,
        );
        if (next) void flow.setViewport(next, { duration: PAN_DURATION_MS });
        return;
      }
      const hidden = flow.getNodes().some((node) => {
        const internal = flow.getInternalNode(node.id);
        if (!internal) return false;
        return !isRectVisible(
          {
            ...internal.internals.positionAbsolute,
            width: internal.measured.width ?? FALLBACK_NODE.width,
            height: internal.measured.height ?? FALLBACK_NODE.height,
          },
          viewport,
          pane,
        );
      });
      if (hidden) void flow.fitView({ padding: 0.25, maxZoom: 1, duration: PAN_DURATION_MS });
    });
    return () => cancelAnimationFrame(frame);
    // Only an open/close or a selection change re-centres; `flow` and the ref
    // are stable, so they are deliberately not dependencies.
  }, [selectedId, panelOpen]);

  return null;
}
