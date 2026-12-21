import * as React from "react";

/**
 * Shared checkbox primitive with a native control for form semantics and a
 * shadcn-style visual indicator for consistent keyboard and checked states.
 */
export const Checkbox = React.forwardRef<
  HTMLInputElement,
  Omit<React.ComponentProps<"input">, "type">
>(({ className = "", ...props }, ref) => (
  <span className="relative inline-flex h-4 w-4 shrink-0 align-[-0.15em]">
    <input
      ref={ref}
      type="checkbox"
      className={`peer sr-only ${className}`}
      {...props}
    />
    <span
      aria-hidden="true"
      className="flex h-4 w-4 items-center justify-center rounded-xs border border-field bg-surface-inset text-on-action transition-[background-color,border-color] duration-150 ease-out peer-checked:border-action peer-checked:bg-action peer-focus-visible:outline peer-focus-visible:outline-2 peer-focus-visible:outline-offset-2 peer-focus-visible:outline-focus peer-disabled:cursor-not-allowed peer-disabled:opacity-50"
    />
    <svg viewBox="0 0 12 12" className="pointer-events-none absolute left-0.5 top-0.5 hidden h-3 w-3 text-on-action peer-checked:block" fill="none" aria-hidden="true">
      <path d="m2.25 6.1 2.2 2.2 5.1-5" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  </span>
));

Checkbox.displayName = "Checkbox";
