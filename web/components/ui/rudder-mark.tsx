/** The homepage's wordmark glyph (components/rudder-hero.tsx): a helm, drawn in currentColor. */
export function RudderMark({ className = "h-4 w-4" }: { className?: string }) {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true" className={className} fill="currentColor">
      <circle cx="10" cy="10" r="6.2" fill="none" stroke="currentColor" strokeWidth="2.2" />
      <circle cx="10" cy="10" r="2.3" />
      <path d="M10 1.2v3.4M10 15.4v3.4M1.2 10h3.4M15.4 10h3.4" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" />
    </svg>
  );
}
