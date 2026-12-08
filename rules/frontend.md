---
paths:
  - "**/*.tsx"
  - "**/*.jsx"
  - "**/*.vue"
  - "**/*.svelte"
  - "**/*.css"
  - "**/*.scss"
  - "**/*.astro"
  - "**/components/**/*.{ts,js}"
  - "**/tailwind.config.{ts,js,mjs,cjs}"
---

# Frontend core rules

These are core rules, not suggestions. They load whenever a frontend file is
read, and are absent from context otherwise — see `~/.claude/CLAUDE.md`
§ Frontend rules. **If you are authoring a new UI surface without having read an
existing one, read this file first**: a rule that never loaded is not a rule you
were exempt from.

## Full CRUD in the UI, visible on the page

**Every page that shows a user's content lets them create, read, update and delete it from that
page, with a visible control.** A hub page (an event, a person, a project, a deal) is where the
content gets built up and then corrected, so a hub that only displays is unfinished. This rule
binds specs, tickets and driver runs: a ticket that adds an element to a page also adds its add,
edit and delete, or it names why one does not apply.

- **Visible, not hidden.** Each control is a labelled button or an obviously editable field on
  the page. A tiny text link, a disclosure that looks like a caption, a hint that says "edit X is
  under Y", or a flow that only exists in another screen does not count.
- **Every element, not just the record.** The header fields (name, date, cost), each list item
  (an action, a note, a tag) and each list (an "Add" at the list itself) all get their controls.
  A number the user can supply (a cost, a target) is editable where it is shown.
- **An empty state offers the add.** "Nothing yet" sits beside the button that adds the first one.
- **Delete is never the only way out.** It asks first (or offers undo) and says what stays.
- **What does not apply is said once, in the ticket.** Computed values (a funnel count) and
  imported records are read-only; say so in the spec, not by leaving the control out silently.
- **Check before calling a page done:** for each element on it, find the add, the edit and the
  delete without reading code. A missing one is a defect, not a follow-up.

## No left border as a UI effect

**Never use a left border, left bar or left-edge accent to mark state or emphasis** (selected,
active, focused, callout, card accent). This covers `border-l-*`, a `before:`/`after:` strip on
the left edge and an inset `box-shadow` on the left. Show the state another way: a fill, a full
ring or outline, an icon, or a text label. A left border that only divides two panes is layout,
not an effect, and is allowed. Only the user can override this rule, for a named case (2026-12-02,
a multi-select feature shipped a 3 px left bar on selected rows).

## Cursor affordance

**The cursor says what a click will do.** Pick from this table, and nothing else:

| Cursor | Where |
|---|---|
| `pointer` (finger) | Anything you click: buttons, `[role="button"]`, links, labels tied to a control, `summary`, `select`, custom clickable elements |
| `text` (I-beam) | Anywhere you type: text inputs, `textarea`, rich-text editors (`[contenteditable]`) |
| `help` (question mark) | Text that shows a hint or definition on hover: `abbr[title]`, `[data-hint]` |
| `not-allowed` | A disabled control, only where the reason is not obvious |
| `default` (arrow) | Everything else, including disabled controls, plain text and boxes |

Tailwind preflight resets `button` to the arrow, so none of this is automatic. Add one global base
rule per project, and fall back to per-element classes only if a global rule is impossible. Wrap
each group in `:where()`: it keeps the rules at zero specificity, so the text rule (written after)
wins on an element that matches both. A focusable rich-text editor carries `tabindex`, so without
`:where()` the pointer rule beats the text rule and the editor shows a finger.

    @layer base {
      :where(button:not(:disabled):not([aria-disabled='true']),
        [role='button']:not([aria-disabled='true']),
        a[href], label[for], summary, select:not(:disabled),
        [tabindex]:not([tabindex='-1']):not([aria-disabled='true'])) {
        cursor: pointer;
      }
      :where(input:not([type='checkbox'], [type='radio'], [type='button'], [type='submit'],
          [type='reset'], [type='range'], [type='color'], [type='file'], [type='hidden']):not(:disabled),
        textarea:not(:disabled), [contenteditable='true'], [contenteditable='']) {
        cursor: text;
      }
      :where(abbr[title], [data-hint]) {
        cursor: help;
      }
    }

**Check it in the browser before calling a UI change done:** hover each new field, button and
hint. A field that shows a finger is a defect.

## Tooltips

**Never the `title` attribute** — always a real element via the project's shared
tooltip primitive (if the project has the `tooltip` skill, use it; otherwise
build/reuse one primitive, don't sprinkle `title=`). Every tooltip must:

- Show on hover AND keyboard focus; `aria-hidden` on the bubble, trigger keeps
  its own `aria-label` (no double-read).
- Fit its text — `nowrap` for short labels, sensible `max-width` + wrap for
  long. Never truncate or clip mid-word.
- Never clip — not by viewport, not by an `overflow:hidden`/scroll ancestor. Use
  collision-aware placement (flip/shift to the open side) or portal to `body`.
  Manual per-instance placement is a last resort — it's fragile (caused the
  Labels-button clipped-tip bug).

## Admin-visible error detail

**When building app error handling: generic message for normal users, full
detail for admins.** If the signed-in user is an admin (the app's own admin
flag, e.g. `is_platform_admin`), every user-facing error surface additionally
renders an expandable section (`<details>` or equivalent) containing the full
underlying error as pretty-printed JSON (message, code, hint, stack where
available, plus request context), with a **copy button** that copies that JSON —
so the admin can paste it straight back to Claude for troubleshooting. Never
show internals to non-admins; never swallow the detail before it reaches the
admin path (thread the raw error through, don't pre-flatten to "Unexpected
error").

## Designing a new look and feel

**Before inventing a visual language for a new app, surface or redesign, pull a
reference and pick a tool. Do not freehand it.**

- **Reference library: [Refero Styles](https://styles.refero.design/).** Design
  systems extracted from 2,000+ real product sites (colour, type, spacing,
  components), published as `DESIGN.md` files built to be read by an AI coding
  tool. Browse for a style close to the target feel, take the `DESIGN.md`, and
  adapt it into the project's own tokens. Real products beat a palette invented
  on the spot, which is the usual reason generated UI looks generic.
- **`/impeccable`** is the design and critique skill: use it for the whole loop,
  from information architecture and visual hierarchy through to polish, motion
  and accessibility. It is the default for any non-trivial UI surface.
- **Claude Design** (the `claude-design` MCP server) is the other half: it holds
  named design systems (`list_design_systems`, `read_design_skill`), renders a
  live preview (`render_preview`) and carries review comments. Use it when the
  work is a new look and feel, a multi-screen layout, or anything a person will
  comment on before it is built.
- **`/frontend-design:frontend-design`** is the plugin skill for general frontend
  design work, and it is a versioned plugin cache, so it cannot be patched with
  project rules. Bring the references above to it, rather than expecting it to
  know them.

Both `/impeccable` and Claude Design are installed and available. Complex UI, a
new look and feel, or a new layout means using one of the two, never neither.

## Axis and ruler labels adapt to the space

A timeline, ruler or chart axis picks its tick step from the width it actually has, never a fixed
interval. Measure the element (a ResizeObserver), then take the first "nice" step (1, 2, 5, 10, 15,
30, 60 … seconds, or the unit's equivalent) that leaves at least about 56 px between labels.
Format time as m:ss. A fixed two-second ruler on a three-minute film printed labels on top of each
other, and a "0:" prefix turned 100 s into "0:100".

## Every page has a unique document title

**Every route sets its own `<title>`: the specific thing first, then the section, then the app
name, joined with ` | `.** For example `Hashtax | Contact | Peak State Books`, `Inbox | Peak State
Books`. Browser history, the back-button menu and tab strips show only the title, so eight entries
that all read "Peak State Books" make history useless.

- **Specific first.** A record page leads with the record's own name (a contact, an invoice
  number, an item). Add a date or number when two records can share a name.
- **The section is the nav label** the user clicked to get there, word for word.
- **Set the app name once.** In Next.js, the root layout sets
  `title: { default: '<App>', template: '%s | <App>' }`, and each page exports `metadata` or
  `generateMetadata`. A dynamic page reads the record through a `cache()`-wrapped loader shared
  with the page, so the title adds no second query.
- **Check before calling a route done:** open it and read the tab title. A title equal to another
  page's title, or to the bare app name, is a defect.

## Every page prints as a document

**Every app ships print styles from its first page, and every print (⌘P, Save as PDF) reads as a
document, never as a picture of the screen.** (2026-12-09: an action printed as a cut-off lightbox
in grey text, without its metadata, saved as `Action _ <App>.pdf`.)

- **No UI.** No sidebar, toolbar, toast, floating button, backdrop, card border, shadow or edit
  control. Leave buttons out by default, and keep one only when its label is content (a chosen
  priority, a due date, a file name).
- **Only what the URL names.** With a lightbox or drawer open, print the topmost one and nothing
  behind it.
- **Say what it is.** Out of context a bare title means nothing: prefix the heading with its type
  (`Action: …`, `Invoice: …`) and keep a status mark such as the checkbox.
- **All of it.** Every field of the record prints, metadata included, wherever the screen was
  scrolled to. Truncated text, "Show more" and `<details>` print in full. Empty sections and
  "Add a…" prompts do not print.
- **It runs on from page to page.** Every scroller and every box around one loses its fixed height,
  `max-height` and `overflow`. Keep a heading with the text under it, and do not split a row or an
  image. No blank last page, and nothing past the right edge.
- **Ink on white in both themes.** Re-declare the colour tokens in `@media print` and switch
  `dark:` utilities off (Tailwind 4: wrap the `dark` variant in `@media not print`). Browsers drop
  backgrounds, so a meaning carried by a colour (a priority dot) prints as text.
- **The file name names the thing.** The browser suggests `document.title`. An open record sets the
  title (see the rule above). On `beforeprint`, swap it for `<Type>_<Short-name>_<App-Name>`, with
  hyphens inside each part, filler words dropped and the name cut at about 60 characters. On
  `afterprint`, put it back.

Do it once, globally: one unlayered `@media print` block, one small client component that listens
for `beforeprint` and `afterprint`, and a `data-print` attribute for the exceptions. Not a print
stylesheet per page. Paper is about 670 to 790 px wide, so a heading that is hidden below a
breakpoint must come back in print.

**Check before calling a page or a lightbox done:** make the PDF in the dark theme with content
longer than one page (Playwright `page.pdf()` fires `beforeprint`), and look at every page of it.
