import * as React from "react";

/**
 * Shared form control following the project's shadcn-style primitive pattern.
 * Keep visual defaults here so controls remain consistent wherever settings are
 * edited, while allowing narrow layout variants through `className`.
 */
export const Input = React.forwardRef<HTMLInputElement, React.ComponentProps<"input">>(
  ({ className = "", ...props }, ref) => (
    <input
      ref={ref}
      className={`rd-field h-8 px-sm py-xs font-mono text-micro ${className}`}
      {...props}
    />
  ),
);

Input.displayName = "Input";
