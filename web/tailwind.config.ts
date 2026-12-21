import type { Config } from "tailwindcss";

/**
 * The theme is a *mapping*, not a copy. Every value below points at a custom
 * property declared in `styles/tokens.css`, which DESIGN.md documents. There is
 * deliberately not a single hex literal in this file — if a token changes, it
 * changes in one place.
 *
 * Colours go through `tone()` so opacity modifiers work: `bg-accent/5` or
 * `bg-surface/80` mix the token with transparent. A bare `var()` colour cannot
 * take Tailwind's alpha channel, and the modifier would silently emit nothing.
 */
const tone = (token: string) => `color-mix(in srgb, var(${token}) calc(<alpha-value> * 100%), transparent)`;

const config: Config = {
  content: ["./app/**/*.{ts,tsx}", "./components/**/*.{ts,tsx}", "./lib/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        accent: {
          DEFAULT: tone("--rd-accent"),
          deep: tone("--rd-accent-deep"),
          soft: tone("--rd-accent-soft"),
        },
        "on-accent": tone("--rd-on-accent"),
        "accent-ink": tone("--rd-accent-ink"),
        action: {
          DEFAULT: tone("--rd-action"),
          hover: tone("--rd-action-hover"),
        },
        "on-action": tone("--rd-on-action"),
        focus: tone("--rd-focus"),
        field: tone("--rd-field-line"),
        dusk: {
          DEFAULT: tone("--rd-dusk"),
          raised: tone("--rd-dusk-raised"),
          ink: tone("--rd-dusk-ink"),
          secondary: tone("--rd-dusk-ink-secondary"),
          mute: tone("--rd-dusk-ink-mute"),
          faint: tone("--rd-dusk-ink-faint"),
          line: tone("--rd-dusk-line"),
          "line-strong": tone("--rd-dusk-line-strong"),
        },
        petal: {
          DEFAULT: tone("--rd-petal"),
          ink: tone("--rd-petal-ink"),
          secondary: tone("--rd-petal-ink-secondary"),
          mute: tone("--rd-petal-ink-mute"),
          line: tone("--rd-petal-line"),
        },
        surface: {
          DEFAULT: tone("--rd-surface"),
          soft: tone("--rd-surface-soft"),
          raised: tone("--rd-surface-raised"),
          inset: tone("--rd-surface-inset"),
        },
        hairline: {
          DEFAULT: tone("--rd-hairline"),
          strong: tone("--rd-hairline-strong"),
          faint: tone("--rd-hairline-faint"),
        },
        ink: {
          DEFAULT: tone("--rd-text"),
          secondary: tone("--rd-text-secondary"),
          mute: tone("--rd-text-mute"),
          faint: tone("--rd-text-faint"),
        },
        status: {
          live: tone("--rd-status-live"),
          building: tone("--rd-status-building"),
          failed: tone("--rd-status-failed"),
          draining: tone("--rd-status-draining"),
          unknown: tone("--rd-status-unknown"),
        },
      },
      borderRadius: {
        xs: "var(--rd-radius-xs)",
        sm: "var(--rd-radius-sm)",
        md: "var(--rd-radius-md)",
        lg: "var(--rd-radius-lg)",
        xl: "var(--rd-radius-xl)",
        full: "var(--rd-radius-full)",
      },
      spacing: {
        xxs: "var(--rd-space-xxs)",
        xs: "var(--rd-space-xs)",
        sm: "var(--rd-space-sm)",
        md: "var(--rd-space-md)",
        lg: "var(--rd-space-lg)",
        xl: "var(--rd-space-xl)",
        xxl: "var(--rd-space-xxl)",
        huge: "var(--rd-space-huge)",
      },
      fontFamily: {
        sans: ["var(--rd-font-sans)"],
        mono: ["var(--rd-font-mono)"],
        display: ["var(--rd-font-display)"],
        serif: ["var(--rd-font-serif)"],
      },
      fontSize: {
        "display-lg": ["var(--rd-text-display-lg)", { lineHeight: "1.08", letterSpacing: "-0.025em" }],
        "display-md": ["var(--rd-text-display-md)", { lineHeight: "1.12", letterSpacing: "-0.02em" }],
        "heading-lg": ["var(--rd-text-heading-lg)", { lineHeight: "1.2", letterSpacing: "-0.012em" }],
        "heading-md": ["var(--rd-text-heading-md)", { lineHeight: "1.35", letterSpacing: "-0.01em" }],
        body: ["var(--rd-text-body)", { lineHeight: "1.55" }],
        button: ["var(--rd-text-button)", { lineHeight: "1", letterSpacing: "-0.005em" }],
        code: ["var(--rd-text-code)", { lineHeight: "1.55" }],
        caption: ["var(--rd-text-caption)", { lineHeight: "1.45" }],
        micro: ["var(--rd-text-micro)", { lineHeight: "1.45" }],
      },
      boxShadow: {
        "elev-1": "var(--rd-elev-1)",
        "elev-2": "var(--rd-elev-2)",
        "elev-3": "var(--rd-elev-3)",
      },
      transitionTimingFunction: {
        out: "var(--rd-ease-out)",
      },
    },
  },
  plugins: [],
};

export default config;
