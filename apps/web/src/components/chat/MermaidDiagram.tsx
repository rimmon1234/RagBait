"use client";

import React, { useEffect, useId, useState } from "react";

export interface MermaidDiagramProps {
  code: string;
  isProvisional?: boolean;
}

/**
 * Safely renders ```mermaid``` fenced blocks into inline SVGs using `securityLevel: "strict"`.
 * Gracefully falls back to formatted Mermaid source while streaming or if syntax is invalid.
 */
export const MermaidDiagram = React.memo(function MermaidDiagram({
  code,
  isProvisional = false,
}: MermaidDiagramProps) {
  const rawId = useId();
  const safeId = `ragbait-mermaid-${rawId.replace(/[^a-zA-Z0-9_-]/g, "")}`;
  const [svgMarkup, setSvgMarkup] = useState<string | null>(null);
  const [renderFailed, setRenderFailed] = useState(false);
  const [showSource, setShowSource] = useState(false);

  const trimmedCode = code.trim();

  useEffect(() => {
    let cancelled = false;
    if (!trimmedCode || isProvisional) {
      setSvgMarkup(null);
      return;
    }

    const renderDiagram = async () => {
      try {
        const mermaidModule = await import("mermaid");
        const mermaid = mermaidModule.default;
        mermaid.initialize({
          startOnLoad: false,
          securityLevel: "strict",
          theme: "default",
        });

        await mermaid.parse(trimmedCode);
        const { svg } = await mermaid.render(safeId, trimmedCode);
        if (!cancelled) {
          setSvgMarkup(svg);
          setRenderFailed(false);
        }
      } catch {
        if (!cancelled) {
          setSvgMarkup(null);
          setRenderFailed(true);
        }
      }
    };

    renderDiagram();
    return () => {
      cancelled = true;
    };
  }, [trimmedCode, safeId, isProvisional]);

  return (
    <div
      className="my-2 overflow-hidden rounded-xl border border-slate-200 bg-white shadow-sm"
      data-testid="mermaid-diagram-block"
    >
      <div className="flex items-center justify-between border-b border-slate-200 bg-slate-50 px-3 py-1.5 text-[11px] font-medium text-slate-600">
        <span className="font-mono uppercase tracking-wide text-slate-500">
          Mermaid Diagram
        </span>
        <button
          type="button"
          onClick={() => setShowSource((prev) => !prev)}
          className="rounded border border-slate-200 bg-white px-2 py-0.5 text-[11px] font-medium text-slate-700 hover:bg-slate-100"
        >
          {showSource ? "View Diagram" : "View Source"}
        </button>
      </div>

      {!showSource && svgMarkup ? (
        <div
          className="flex justify-center overflow-x-auto bg-white p-4 [&>svg]:max-w-full [&>svg]:h-auto"
          dangerouslySetInnerHTML={{ __html: svgMarkup }}
        />
      ) : (
        <div className="bg-slate-900 p-3 text-slate-100">
          {isProvisional && (
            <p className="mb-1.5 text-[11px] text-slate-400">
              Rendering diagram once streaming completes...
            </p>
          )}
          {renderFailed && !isProvisional && (
            <p className="mb-1.5 text-[11px] text-amber-300">
              Diagram syntax could not be parsed cleanly; showing source instead.
            </p>
          )}
          <pre className="overflow-x-auto font-mono text-xs leading-relaxed">
            <code>{trimmedCode}</code>
          </pre>
        </div>
      )}
    </div>
  );
});
