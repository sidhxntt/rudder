import * as React from "react";

type ButtonVariant = "default" | "outline" | "ghost" | "destructive";
type ButtonSize = "default" | "sm" | "icon";

/*
 * The homepage's pills (DESIGN.md › Buttons): `default` is the white pill,
 * `outline` the smoked pill. `.rd-btn*` in globals.css carries the shape,
 * motion and focus; these add the colour.
 */
const variants: Record<ButtonVariant, string> = {
  default: "rd-btn-primary",
  outline: "rd-btn-secondary",
  ghost: "bg-transparent text-ink-mute hover:bg-surface-raised hover:text-ink",
  destructive: "border-status-failed/50 bg-transparent text-status-failed hover:border-status-failed hover:bg-status-failed/10",
};

const sizes: Record<ButtonSize, string> = {
  default: "h-9 px-lg",
  sm: "h-7 px-md text-micro",
  icon: "h-7 w-7 p-0 text-micro",
};

/** Shared shadcn-style action control for workspace actions. */
export const Button = React.forwardRef<
  HTMLButtonElement,
  React.ComponentProps<"button"> & { variant?: ButtonVariant; size?: ButtonSize }
>(({ className = "", variant = "default", size = "default", type = "button", ...props }, ref) => (
  <button
    ref={ref}
    type={type}
    className={`rd-btn ${variants[variant]} ${sizes[size]} ${className}`}
    {...props}
  />
));

Button.displayName = "Button";
