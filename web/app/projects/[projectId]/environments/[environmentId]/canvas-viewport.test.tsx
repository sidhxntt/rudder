import { render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const flow = vi.hoisted(() => ({
  viewport: { x: 0, y: 0, zoom: 1 },
  nodes: {} as Record<string, { x: number; y: number }>,
  getViewport: vi.fn(),
  getInternalNode: vi.fn(),
  getNodes: vi.fn(),
  setViewport: vi.fn(),
  fitView: vi.fn(),
}));

vi.mock("@xyflow/react", () => ({ useReactFlow: () => flow }));

import { KeepSelectionInView, isRectVisible, viewportRevealing } from "./canvas-viewport";

const node = { width: 224, height: 112 };

describe("viewportRevealing", () => {
  it("leaves a visible node where the operator put it", () => {
    expect(viewportRevealing({ x: 100, y: 100, ...node }, { x: 0, y: 0, zoom: 1 }, { width: 900, height: 600 })).toBeNull();
  });

  it("centres a node the panel now covers, keeping the zoom", () => {
    // The pane shrank to 400px wide; the node at x=600 is behind the panel.
    expect(viewportRevealing({ x: 600, y: 100, ...node }, { x: 0, y: 0, zoom: 1.2 }, { width: 400, height: 600 })).toEqual({
      x: 200 - (600 + 112) * 1.2,
      y: 300 - (100 + 56) * 1.2,
      zoom: 1.2,
    });
  });

  it("treats a node flush against the edge as hidden, so it is not left under the panel border", () => {
    expect(isRectVisible({ x: 0, y: 0, ...node }, { x: 0, y: 0, zoom: 1 }, { width: 224, height: 112 })).toBe(true);
    expect(isRectVisible({ x: 0, y: 0, ...node }, { x: 0, y: 0, zoom: 1 }, { width: 224, height: 112 }, 48)).toBe(false);
  });
});

describe("KeepSelectionInView", () => {
  let paneWidth = 1200;
  const pane = {
    current: { getBoundingClientRect: () => ({ width: paneWidth, height: 800 }) } as unknown as HTMLElement,
  };

  beforeEach(() => {
    paneWidth = 1200;
    flow.viewport = { x: 0, y: 0, zoom: 1 };
    flow.nodes = { api: { x: 900, y: 200 }, db: { x: 100, y: 200 } };
    flow.getViewport.mockImplementation(() => flow.viewport);
    flow.getInternalNode.mockImplementation((id: string) =>
      flow.nodes[id] ? { internals: { positionAbsolute: flow.nodes[id] }, measured: node } : undefined,
    );
    flow.getNodes.mockImplementation(() => Object.keys(flow.nodes).map((id) => ({ id })));
    vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
      callback(0);
      return 1;
    });
    vi.stubGlobal("cancelAnimationFrame", () => undefined);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it("pans the selected node out from behind the panel when the panel opens", () => {
    const view = render(<KeepSelectionInView selectedId={null} panelOpen={false} paneRef={pane} />);
    expect(flow.setViewport).not.toHaveBeenCalled();

    paneWidth = 624; // a 36rem panel took the right of a 1200px canvas
    view.rerender(<KeepSelectionInView selectedId="api" panelOpen paneRef={pane} />);

    expect(flow.setViewport).toHaveBeenCalledWith({ x: 312 - (900 + 112), y: 400 - (200 + 56), zoom: 1 }, { duration: 200 });
    expect(flow.fitView).not.toHaveBeenCalled();
  });

  it("does nothing when the selected node is still in view", () => {
    const view = render(<KeepSelectionInView selectedId={null} panelOpen={false} paneRef={pane} />);
    paneWidth = 624;
    view.rerender(<KeepSelectionInView selectedId="db" panelOpen paneRef={pane} />);

    expect(flow.setViewport).not.toHaveBeenCalled();
  });

  it("does not move the view again until the panel or the selection changes", () => {
    const view = render(<KeepSelectionInView selectedId={null} panelOpen={false} paneRef={pane} />);
    paneWidth = 624;
    view.rerender(<KeepSelectionInView selectedId="api" panelOpen paneRef={pane} />);
    flow.setViewport.mockClear();

    // The operator pans the node away again; a re-render (a poll) must not undo it.
    flow.viewport = { x: -2000, y: 0, zoom: 0.6 };
    view.rerender(<KeepSelectionInView selectedId="api" panelOpen paneRef={pane} />);

    expect(flow.setViewport).not.toHaveBeenCalled();
  });

  it("re-fits when a panel without a selection hides a node, and only then", () => {
    const view = render(<KeepSelectionInView selectedId={null} panelOpen={false} paneRef={pane} />);
    paneWidth = 624;
    view.rerender(<KeepSelectionInView selectedId={null} panelOpen paneRef={pane} />);
    expect(flow.fitView).toHaveBeenCalledWith({ padding: 0.25, maxZoom: 1, duration: 200 });

    flow.fitView.mockClear();
    paneWidth = 1200;
    view.rerender(<KeepSelectionInView selectedId={null} panelOpen={false} paneRef={pane} />);
    expect(flow.fitView).not.toHaveBeenCalled();
  });
});
