---
name: Rudder
description: An evening-toned, self-hosted deployment workspace. The homepage sets the brand; the signed-in console carries it at operating density.
colors:
  dusk: "#140c12"
  dusk-raised: "#1d1519"
  dusk-ink: "#f6eff3"
  dusk-ink-secondary: "#d4c9d2"
  dusk-ink-mute: "#a99da7"
  dusk-ink-faint: "#8f838d"
  dusk-line: "#30252c"
  dusk-line-strong: "#44363f"
  petal: "#efe7ea"
  petal-ink: "#1d1519"
  petal-ink-secondary: "#4a3e45"
  petal-ink-mute: "#66595f"
  petal-line: "#d8cbd1"
  accent: "#3ecf8e"
  accent-deep: "#24b47e"
  accent-soft: "#4ade80"
  accent-ink: "#146f47"
  on-accent: "#140c12"
  action: "#f6eff3"
  action-hover: "#ffffff"
  on-action: "#140c12"
  focus: "#f6eff3"
  surface-inset: "#0f090d"
  surface: "#140c12"
  surface-soft: "#181015"
  surface-raised: "#1d1519"
  hairline-faint: "#241a20"
  hairline: "#30252c"
  hairline-strong: "#44363f"
  field-line: "#74646e"
  ink: "#f6eff3"
  ink-secondary: "#d4c9d2"
  ink-mute: "#a99da7"
  ink-faint: "#8f838d"
  status-live: "#3ecf8e"
  status-building: "#f5c400"
  status-failed: "#f06b7e"
  status-draining: "#a99da7"
  status-unknown: "#8f838d"
typography:
  display:
    fontFamily: 'Fraunces, "Times New Roman", serif'
    fontSize: "clamp(2.4rem, 5vw, 4.6rem)"
    fontWeight: 300
    lineHeight: 1.04
    letterSpacing: "-0.025em"
  page-title:
    fontFamily: 'Fraunces, "Times New Roman", serif'
    fontSize: "40px"
    fontWeight: 300
    lineHeight: 1.08
    letterSpacing: "-0.025em"
  section-title:
    fontFamily: 'Fraunces, "Times New Roman", serif'
    fontSize: "22px"
    fontWeight: 400
    lineHeight: 1.2
    letterSpacing: "-0.012em"
  body:
    fontFamily: '"Inter Tight", "Helvetica Neue", Arial, sans-serif'
    fontSize: "15px"
    fontWeight: 400
    lineHeight: 1.55
  console:
    fontFamily: '"Inter Tight", "Helvetica Neue", Arial, sans-serif'
    fontSize: "13px"
    fontWeight: 400
    lineHeight: 1.45
  label:
    fontFamily: '"Inter Tight", "Helvetica Neue", Arial, sans-serif'
    fontSize: "12px"
    lineHeight: 1.45
    letterSpacing: "0.08em"
  mono:
    fontFamily: 'ui-monospace, Menlo, Monaco, Consolas, "Liberation Mono", monospace'
    fontSize: "12px"
    lineHeight: 1.45
rounded:
  xs: "4px"
  sm: "7px"
  md: "10px"
  lg: "14px"
  xl: "18px"
  full: "9999px"
spacing:
  xxs: "2px"
  xs: "4px"
  sm: "8px"
  md: "12px"
  lg: "16px"
  xl: "24px"
  xxl: "32px"
  huge: "64px"
motion:
  ease-out: "cubic-bezier(0.16, 1, 0.3, 1)"
  fast: "140ms"
  base: "220ms"
  press-scale: 0.97
components:
  button-primary:
    backgroundColor: "{colors.action}"
    textColor: "{colors.on-action}"
    rounded: "{rounded.full}"
    padding: "0 16px"
    height: "36px"
  button-primary-hover:
    backgroundColor: "{colors.action-hover}"
  button-secondary:
    backgroundColor: "{colors.surface-raised}"
    borderColor: "{colors.hairline-strong}"
    textColor: "{colors.ink}"
    rounded: "{rounded.full}"
    padding: "0 16px"
    height: "36px"
  field:
    backgroundColor: "{colors.surface-inset}"
    borderColor: "{colors.field-line}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    height: "32px"
---

# Design System: Rudder

## Overview

**Creative North Star: "Push the code. Rudder leaves the trail."**

Rudder lives at dusk. The homepage (`web/app/landing-page.tsx`, `web/components/rudder-hero.tsx`) is the brand source of truth (owner decision, 2026-12-21): deep plum grounds, one pale petal ground, a light upright serif for headlines, a tight sans for everything read, white pill actions, and a green trail that marks where a release has been and where it is live. The signed-in console is the same evening at operating density: the shell, canvas and panels are dusk; the primary action is the white pill; green is reserved for the trail.

This file replaces the older dark-grey and mint-green console system. `web/styles/tokens.css` holds every value below; `web/tailwind.config.ts` maps them to utilities; `web/app/globals.css` holds the shared component classes (`rd-btn`, `rd-field`, `rd-serif`, `rd-label`).

**Key characteristics:**
- Warm plum-black surfaces and warm ink. Never a neutral grey.
- Fraunces for page and dialog headlines; Inter Tight for interface text; a system mono for code, logs, IDs and numerals.
- Pills for actions and status chips; 7–14px radii for fields, nodes and windows.
- Green means live, verified, selected-on-canvas or "the release path". It is never a button fill.

## Colors

### Grounds
- **Dusk** (`#140c12`): the homepage's floor, the console shell and the canvas.
- **Dusk raised** (`#1d1519`): raised bands on the homepage; nodes, cards, dialogs and popovers in the console.
- **Surface soft** (`#181015`): the console's sidebar, top bar and panel headers, one step above the shell.
- **Surface inset** (`#0f090d`): wells for logs, code and form fields.
- **Petal** (`#efe7ea`): the one pale ground. Homepage only; the console has no light mode.

### Ink and lines
- **Ink** `#f6eff3`, **secondary** `#d4c9d2`, **mute** `#a99da7`, **faint** `#8f838d`. On petal: `#1d1519`, `#4a3e45`, `#66595f`.
- **Hairlines** `#241a20` (faint), `#30252c`, `#44363f` (strong). **Field line** `#74646e`: a form field's edge, at 3:1 or better against every surface so fields are findable (WCAG 1.4.11).

### Accent: the trail
- **Trail green** `#3ecf8e` (`accent-ink` `#146f47` as text on petal). The homepage's timeline dots, the "Verified" markers, the hero's running token and the selected step. In the console: live status, the selected canvas node, edge hover, the import progress trail, and the Advisor's proposals.

### Action
- **White pill** `#f6eff3` with dusk text, `#ffffff` on hover. The homepage's "Sign in with GitHub" button, and every primary control in the console (Import from GitHub, Deploy, Create project, Next).

### Status
| State | Colour | Why |
|---|---|---|
| live | `#3ecf8e` | the trail |
| building / stale | `#f5c400` | the hero's "In development" amber |
| failed | `#f06b7e` | the hero's stop-node rose, lifted for contrast |
| draining | `#a99da7` | ink mute |
| unknown | `#8f838d` | ink faint |

Status colour always travels with a word ("live", "build failed"); a dot alone is never the only signal.

### Contrast (WCAG 2.x, measured)
| Text | inset | surface | soft | raised |
|---|---|---|---|---|
| ink `#f6eff3` | 17.4 | 17.0 | 16.5 | 15.8 |
| ink-secondary `#d4c9d2` | 12.3 | 12.0 | 11.6 | 11.2 |
| ink-mute `#a99da7` | 7.6 | 7.4 | 7.2 | 6.9 |
| ink-faint `#8f838d` | 5.4 | 5.3 | 5.2 | 4.9 |
| status-live / accent `#3ecf8e` | 9.9 | 9.6 | 9.4 | 9.0 |
| status-building `#f5c400` | 12.0 | 11.7 | 11.4 | 10.9 |
| status-failed `#f06b7e` | 6.7 | 6.5 | 6.3 | 6.1 |

Primary pill text 17.0:1; focus ring against surface 17.0:1; field line against inset 3.6:1, against raised 3.2:1; `accent-ink` on petal 5.1:1; petal mute on petal 5.6:1.

### Named rules
**The Trail Rule.** Green marks state and path, never action. A primary button is the white pill; a selected form option is ink, not green.

**The Warm Ink Rule.** Every grey is tinted toward plum. A neutral `#9a9a9a` on dusk reads as a foreign element.

## Typography

**Display / headline:** Fraunces, upright, never italic. 300 at display sizes (homepage sections, the console's page title, the empty canvas); 400 at 22px and below (section titles, dialog titles, the selected service), where 300 thins out on dark grounds. Optical sizing is automatic.
**Interface:** Inter Tight 400/500/600. The console body is 13px; the homepage body is 15.5–17px.
**Mono:** the system mono for commits, image tags, ports, commands, log lines, IDs, timestamps and the `01 / 02 / 03` numerals.

The console loads both faces through `next/font/google` in `web/app/layout.tsx` (self-hosted at build, no runtime request to Google). The hero still imports them from Google Fonts in its own CSS, as designed.

### Hierarchy (console)
- **Page title** — Fraunces 300, 40px (`rd-serif text-display-lg`).
- **Section / dialog title** — Fraunces 400, 22px (`rd-serif-sm text-heading-lg`).
- **Panel heading** — Inter Tight 500, 17px (`text-heading-md`).
- **Body** — Inter Tight 400, 13px (`text-caption`).
- **Label** — Inter Tight 12px, uppercase, 0.08em tracking (`rd-label`): sidebar "Projects", overview terms, panel captions. Never as a kicker above a headline.
- **Mono detail** — 12px (`font-mono text-micro`); 11px only for the compact commit/port labels already in use.

### Named rules
**The Evidence Rule.** Mono appears only where the interface names code, a commit, a port, a command, a log line, or a measured number.

## Layout

The homepage uses a `max-w-7xl` frame, 20–40px gutters and 96–144px vertical breaks. The console keeps its own density: a 224px sidebar, a 44px top bar, a 576px detail panel, a 4px spacing base (`xxs` 2 … `huge` 64), and the workspace page in a `max-w-6xl` column. Lists are divided by hairlines rather than boxed into cards.

## Elevation & Depth

Depth comes from the dusk ladder first (inset → surface → soft → raised), hairlines second, and plum-black shadows with a soft fall last:
- **elev-1** `0 1px 2px rgba(8,2,10,.45), 0 4px 12px -6px rgba(8,2,10,.6)` — nodes, the primary pill.
- **elev-2** `0 16px 40px -18px rgba(8,2,10,.85)` — floating canvas chrome, menus.
- **elev-3** `0 40px 90px -30px rgba(8,2,10,.8)` — dialogs and the assistant, the hero window's own shadow.

Dialog scrims are `surface-inset` at 80%; no glass blur on console surfaces.

## Shapes

From the hero's window: 7px for fields and small controls (`rounded-sm`), 10px for nodes, cards and menus (`rounded-md`), 14px for dialogs and framed windows (`rounded-lg`). Pills (`rounded-full`) for every button, status chip and environment chip.

## Motion

One curve: exponential ease-out `cubic-bezier(0.16, 1, 0.3, 1)`, 140ms for colour and 220ms for movement. Buttons press to `scale(.97)`, as the homepage CTA does. No overshoot or bounce anywhere, the hero included. `prefers-reduced-motion` removes transitions and the press scale.

## Components

### Buttons (`rd-btn`, `components/ui/button.tsx`)
- **Primary** (`rd-btn-primary`, `variant="default"`): the white pill. One per view.
- **Secondary** (`rd-btn-secondary`, `variant="outline"`): the smoked pill — raised dusk, strong hairline, ink text; hover lifts the fill and brightens the edge.
- **Ghost**: no fill until hover. **Destructive**: rose text and edge, rose wash on hover.
- Heights 28px (`sm`) and 36px (default); 44px for the sign-in action.

### Fields (`rd-field`, `components/ui/input.tsx`)
Inset well, `field-line` edge, 7px radius, mono for configuration values. Hover brightens the edge to ink-mute; focus to ink-secondary with a soft white ring.

### Focus
The homepage's: a 2px `focus` (petal-white) outline, offset 2px, on every focusable element.

### Navigation
Sidebar on surface-soft with the helm mark and the `rudder` wordmark (Inter Tight 600, -0.02em). Active project and environment rows take a raised fill, never a side bar.

### Service graph
Nodes are raised dusk with a hairline; the selected node's edge turns trail green. Edges are quiet hairlines that turn green on hover or focus. The import progress meter is the homepage's timeline: ringed dots that fill green as the release moves forward.

### Logs
An inset well in mono at 12px/20px. INFO lines in ink-secondary, WARN amber, ERROR rose, SUCCESS green.

## Do's and Don'ts

### Do:
- **Do** start every new console surface from the dusk ladder and the white pill.
- **Do** use Fraunces for the one headline that names a page or a dialog, and nowhere smaller than 17px.
- **Do** show the system doing real work: topology, release state, commands, logs and routes are Rudder's strongest proof.
- **Do** respect `prefers-reduced-motion`.

### Don't:
- **Don't** fill a button with green, or use green as decoration.
- **Don't** introduce neutral greys, blue info colours, or a second accent.
- **Don't** put kickers or eyebrows above headlines, or a coloured bar down the side of a box.
- **Don't** use invented benchmarks, customer logos, price comparisons, or claims of AWS/Azure availability.
- **Don't** add decorative imagery to the console; the photograph belongs to the homepage.
