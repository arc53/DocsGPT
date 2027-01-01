# DocsGPT frontend design system

The UI is Tailwind v4 plus the shadcn-style components in
`src/components/ui/`. `@shadcn/lint` and the `no-restricted-syntax`
selectors in `eslint/` enforce the rules below through `npm run lint`; their
messages point here. Everything in this file is either a
token in `src/index.css` or a variant in a `ui/` component, so an agent or a
contributor can always find the concrete thing to use.

Per-area specs (page chrome, the agent pages, app chrome, the chat, source views, the workflow
builder, connectors) live in [PATTERNS.md](PATTERNS.md): this file is the system, that one is how
each area applies it.

## Rules in one paragraph

Pages compose `ui/` components and choose their look through props
(`variant`, `size`, `shape`). `className` on a component is for placement
only: margin, width, flex and grid, positioning. Colours come from the theme
tokens, never from the raw Tailwind palette. Spacing, type and radii come
from the Tailwind scale, never from arbitrary `[...]` values. Runtime values
go in CSS custom properties or, when unavoidable, an inline style with a
disable comment. Conditional classes go through `cn(...)`, never a template
literal (prettier sorts the classes inside `cn`, and `cn` merges conflicts).
What a role may do is gated with `can(item, action)` and a refused action is
not rendered (see Access and roles). Every user-visible string, attributes included (`aria-label`, IconButton
`label`, `placeholder`, `title`, `alt`, `hint`), is a `t()` key in all eight
locales (`de en es fr jp ru zh zh-TW`); admin pages are English by design.
Interpolated user text (a name, a timezone, a date) passes `interpolation: {
escapeValue: false }`, or `/` renders as `&#x2F;`.

## Colour tokens

Defined in `src/index.css` (`:root` for light, `.dark` for dark; the class
`light` gives a part of a dark page the light values) and exposed
through `@theme inline`, so `bg-`, `text-`, `border-`, `ring-`, `fill-` and
`stroke-` all accept them, including opacity modifiers such as
`bg-success/10`. One token class replaces a light + dark pair.

| Token                                   | Use for                                                                                                                                                      | Replaces                                                            |
| --------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------- |
| `background`, `foreground`              | page surface and primary text                                                                                                                                | `bg-white`, `text-gray-700/800/900`, `dark:text-gray-200/300`       |
| `card`, `card-foreground`               | raised surfaces (cards, dialogs, dropdowns)                                                                                                                  | `bg-white dark:bg-[#2b2c31]`                                        |
| `popover`, `popover-foreground`         | floating menus and popovers                                                                                                                                  | same as card                                                        |
| `muted`, `muted-foreground`             | quiet fills and secondary text, icons, placeholders, timestamps                                                                                              | `bg-gray-100/200`, `text-gray-400/500/600`, `dark:text-gray-400`    |
| `accent`, `accent-foreground`           | hover and selected fills                                                                                                                                     | `hover:bg-gray-100`, `dark:hover:bg-gray-700`                       |
| `border`, `input`, `ring`               | dividers, field borders (fields use `border-input`, `fieldFrame`), focus rings                                                                               | `border-gray-200/300`, `dark:border-gray-600/700`                   |
| `primary`, `primary-foreground`         | brand purple: primary actions, selected states                                                                                                               | `bg-purple-*`, `text-purple-*`, `#7D54D1`, `#A076F6`                |
| `link`                                  | text links: the Button `link` variant, `text-link`                                                                                                           | `text-primary` on a link                                            |
| `secondary`, `secondary-foreground`     | pressed and active toggles (a brand tint), the question bubble                                                                            | `bg-accent` on an active icon button                                |
| `destructive`, `destructive-foreground` | errors, failed states, dangerous actions                                                                                                                     | `text-red-*`, `bg-red-50/100`, `#B42318`, `#E60000`                 |
| `destructive-text`                      | red as text, a label at 14px: a labelled `ghost-destructive`, a destructive menu item. `destructive` is the fill                                             | `text-destructive` on a red label                                   |
| `success`, `success-foreground`         | completed, active, healthy                                                                                                                                   | `text-green-*`, `text-emerald-*`, `bg-green-50/100`                 |
| `warning`, `warning-foreground`         | paused, pending review, degraded                                                                                                                             | `text-amber-*`, `text-yellow-*`, `text-orange-*`, `bg-amber-50/100` |
| `info`, `info-foreground`               | running, informational                                                                                                                                       | `text-blue-*`, `bg-blue-50/100`                                     |
| `sidebar`, `sidebar-accent`             | the navigation rail and its hover / current-row fill                                                                                                         |                                                                     |
| `chart-1` to `chart-8`                  | data series only, never UI chrome (see below)                                                                                                                |                                                                     |
| `chart-other`, `chart-quiet`            | the "Other" series; the bars beside the one that matters (see below)                                                                                         |                                                                     |
| `answer-surface`                        | every panel under an answer: source cards, View more, the wiki path chip, the code-block headers (`CodeFrame`), the attachment chip, `CodePanel`             |                                                                     |

The shadcn twins are aliases in `src/index.css`, not values of their own:
`card-foreground`, `popover-foreground` and `accent-foreground` are
`var(--foreground)`, `popover` is `var(--card)` and `input` is
`var(--border)` (re-declared under `.dark` so they resolve to the dark
values). Change the base token; the twin follows.

Status colours are tuned to stay vivid rather than turning brown or olive,
so their contrast is low. Against white in light mode, `destructive` and
`success` are about 3.8:1, `warning` is 2.9:1 and `info` is 5.2:1. On the
dark card, `destructive` is 2.9:1 and the others are 5.5:1 or more. Do not
use them for long body text; they are for badges, icons, short labels and
fills. A red label a person acts on (a labelled `ghost-destructive`, a
destructive menu item, `destructive-outline` at rest) is
`text-destructive-text` instead: #dc2626 in light (4.83:1 on white), #f87171
in dark (5.04:1 on the card, 4.61:1 on its hover tint). It is a text colour only; fills, borders and tints stay `destructive`.

`muted-foreground` is #6b6b6b in light: 5.33:1 on white, 4.93:1 on `muted`,
4.51:1 on `accent` and 4.67:1 on `secondary`, so muted text passes AA on a
hovered or open row too. Dark keeps #a1a1a1; its one known exception is a
dark hover (4.06:1 on `accent`). JS fallbacks for the token (chart and graph
colours read at runtime) use the same #6b6b6b.

The dark `primary` (#8855f1) is set so white text on it reaches 4.55:1 on
every default Button. As text on the dark surfaces it is below 4.5:1 (3.45:1
on background, 3.06:1 on card), so `text-primary` in dark passes only as large
or UI text. Links use `link` instead (`text-link`, the Button `link` variant):
an alias of `primary` in light and of `secondary-foreground` (#b89cf8) in dark,
6.84:1 on background and 6.07:1 on card. It is the citation pill's colour, and
close to the white text in lightness, so a link is told from the text by hue
and its hover underline. `ring` and `secondary` keep the lighter #976af3.

Chart colours are not a separate palette. `chart-1` to `chart-5` alias
`primary`, `info`, `success`, `warning` and `destructive`, in that order,
so the charts use the same colours as the rest of the app in both themes.
`chart-6`, `chart-7` and `chart-8` are shades of `chart-1`, `chart-3` and
`chart-2`, for the sixth to eighth name.
A single series uses `chart-1`, the brand colour. When one bar of it is the
point, that bar keeps `chart-1` and the rest take `chart-quiet`, a pale
purple. When a series has a
meaning, use the token for that meaning, not the next one in order:
failed tool calls use `destructive`, succeeded ones `success`, pending
ones `warning`. A series that is neither good nor bad is `muted-foreground`,
not a status hue: Neutral sentiment, a reply that Moved on and Answer status'
"Said it didn't know" (declining when the docs have nothing is no failure). Series with no meaning (models, agents, sources) take
`chart-1` to `chart-8` in order. When there are more than eight, the eight
largest keep a colour and the rest are summed into one "Other" series, last,
in `chart-other` (`settings/foldSeries.ts`): the grey of `muted-foreground`,
never red, which would read as "these failed".
`secondary` is never a chart colour. The knowledge graph gives only its four
largest types a colour, `chart-1` to `chart-4`, because any two of its dots
can meet and the shades are too close for that; the rest is the same grey
(`foldGraphTypes`, `readGraphPalette` in `components/graphViewUtils.ts`).
The trace waterfall colours its steps by kind with the same tokens, but not
`chart-5`: red there is a failed step.

Every bar chart is `settings/AnalyticsChart` (Admin usage through
`admin/UsageChart`, for its short axis numbers), so they all look the same:

- Square bars as wide as their slot allows, with a 2px gap between the parts
  of a stack. The gap is cut out, so it is the colour of the surface. A part
  up to 3px high and columns narrower than 4px have none.
- Lines across only, 1px, `border` at 60%; the zero line is the full
  `border`. At most six numbers on the axis, in the app font, 12px
  `muted-foreground`, written with `formatCount`. Dates on the x axis stay
  level and are thinned out; names (Tool usage) may turn first.
- The highest column (the highest bar, side by side) has its number above it,
  12px medium in `foreground`. No other bar has one.
- The legend is under the title, on the left: 8px dots, `text-xs`
  `muted-foreground`, each name a toggle for its series. One series has no
  legend, the title names it.
- The tooltip lists the whole column, on `popover` with a `border`: the
  column's name, then a dot, the name and the value at the right for each
  series that isn't zero. It stands beside the column, not on it.

The status set is `success | warning | destructive | info`. `default` is the
component's own base tone (brand on a Badge or Button, quiet on a Toast).
`neutral` is the grey pill. Alert has neither: it is always one of the four
statuses (see Alert).

One tint scale, by purpose:

- Wash `/5`: a whole surface that is selected or receiving a drop (OptionCard
  `selected`, Dropzone drag-active and drag-reject, a chosen checkbox row; see
  Row states below). The border carries the state; the wash only warms the
  surface. Never on a chip or a text fill.
- Brand soft fill: `bg-secondary text-secondary-foreground` (Badge `default`,
  Avatar `primary`, the OptionCard icon square), never `bg-primary/10`
  (enforced).
- Status soft fill: `bg-<role>/10` in both themes (Badge, Alert, ToastHeader);
  no `dark:` twin. `Card tone="destructive"` (a danger zone, a red stat tile)
  is lighter, `bg-destructive/5`, so red text on it (a `destructive-outline`
  label) reaches AA: 4.51:1 in light, 4.23 at `/10`.
- Status border: `border-<role>/50`. A calendar event's state stripe is the
  one full-strength border (see PATTERNS.md › Activity).
- Tinted hover on a row that is already accent: `/15` light, `/20` dark
  (`ghost-on-accent`, `ghost-destructive-on-accent`).
- Red hover behind a red label: `bg-destructive/5` light, `/15` dark
  (`ghost-destructive`, a destructive menu item); light `/15` puts the label
  under AA.
- Neutral hover: solid `bg-accent` in both themes (ghost buttons, combobox,
  SelectTrigger, Card `interactive`, Dropzone, every list-row highlight).
- Quiet panel inside a page or card: `bg-muted`, not `bg-muted/40` or `/60`.
  It is a small well inside a panel that holds an asset (code, a file, a value
  to copy; see Code blocks), never a note (a static note is `Alert
variant="info" role="note"`, see Alert) and never a page-sized panel around
  cards (see Card surfaces). Other grey boxes are Cards: a grouped sub-panel
  inside a `subtle` panel is a `subtle` Card (`padding="sm"`), a search result
  or a summary with its field in a modal is an `outline` Card, and a token or
  record tile is a `filled` Card.
- Dividers: `border-border`, not `border-border/60`.

Patterns:

- Status pill: `<Badge variant="success">`. Status box: `<Alert variant="warning">`.
  Reach for `bg-success/10 text-success` directly only on dots and borders.
- Solid status fill: `bg-warning text-warning-foreground`.
- Block, Flag and Redact name kinds. Give Not evaluated a danger tag.
- De-emphasised text: `text-muted-foreground`; go lighter with an opacity
  modifier (`text-muted-foreground/70`) rather than a lighter grey.
- Text on the brand colour is `text-primary-foreground`, not `text-white`.
- `secondary` is a brand tint, not a grey: primary at 10% (light) or the
  lighter #976af3 at 15% (dark) over whatever sits behind it, with `primary` text in light and a
  lighter purple (#b89cf8) in dark. A pressed `IconButton` uses the same tint through
  `pressed`. Use `ToggleChip` for a choice in a wrapping row. That is for one thing
  switched on or off. Picking one value of several (a 7d / 30d / 90d range,
  a schedule's weekday, a filter row) is a `ToggleGroup`, whose on item has
  the `outline` look with no hue (see ToggleGroup).
- Row states: an open or selected list row is `bg-secondary` (ListRow and
  TableRow `selected`, CommandItem `checked`, Logs' open row); hover is
  `bg-accent`. Framed rows (Logs, ToolActions) have no fill at rest,
  `hover:bg-accent` while closed and `bg-secondary` while open, with no hover
  fill under an open row; a trash on the header is
  `ghost-destructive-on-accent`. A chosen checkbox row (ImportSpec's endpoints) is
  `has-[[data-state=checked]]:border-primary
has-[[data-state=checked]]:bg-primary/5`; its wash beats the hover by
  design, so a chosen row never turns grey under the pointer.
- A citation opens the source from the line that cites it. Use a button
  with `badgeVariants()` and `focusRing` for the brand tint, 12px text and
  8px side padding. Keep it `h-5 min-w-5 border-0` so it fits inline.
  Artifacts use `components/ArtifactCard` (PATTERNS.md › Chat answer column).
- The user's question bubble uses `bg-secondary text-foreground` for body
  text contrast of 15.7:1 in light mode and 12.4:1 in dark mode. Copy, Edit
  and the collapse chevron use `IconButton place="row" variant="ghost-muted"`.
- `white`, `black`, `transparent`, `current` and `inherit` are allowed; use
  them only for overlays and imagery, not for text or surfaces.
- Swapping a state's colour for its same-hue token (amber to `warning`, red
  to `destructive`) is fine without review; changing the hue of a state the
  user sees (an error, a recording state, a selected tab) is a design
  decision. Non-state UI follows the token even when its hue shifts.

## Components and their variants

### Button (`ui/button.tsx`)

Three tests pick a button, in this order: **which look** (its job), **which
place** (which sets its size, shape and order) and **which icon**. Ask them
of the job, not of how it looks best on this screen: the same job is drawn
one way everywhere. PATTERNS.md has how each area applies them.

#### Which look: the job

| Look          | Variant                                         | Job                                                     | Examples                                            |
| ------------- | ----------------------------------------------- | ------------------------------------------------------- | --------------------------------------------------- |
| **Main**      | `default` (filled)                              | The one thing this group exists for                     | Save, Publish, Add tool, Create, Approve            |
| **Secondary** | `outline`                                       | Any other action that does something here               | Preview, Test retrieval, Import, Run now, Reconnect |
| **Quiet**     | `ghost` with a label, `ghost-muted` icon-only   | A way out, and every button that is icon-only by design | Cancel, Close, Skip, Not now; Copy, Expand, ⋯       |
| **Link**      | `link` at `inline` or `text` (see Links, below) | Takes you somewhere else                                | Go to Tools, Open schedule, Show all 9, Learn more  |

Ask in order: does it take you somewhere else? Link. Is it the one thing
this group is for? Main. Is it a way out, or icon-only by design? Quiet.
Otherwise Secondary. Does it lose work or access? Add the red tint.

- **At most one Main per view region** (a page header, a dialog, a card). A
  child list's add (Add chunk under a header that already has Add file) is
  Secondary. Navigation is never Main, except a dead-end page's way back
  (the 404's Go home).
- **Red is a tint, not a look.** Anything that loses work or access keeps its
  look and turns red: filled `destructive` only as a confirm dialog's submit
  (`ModalActions destructive`, `ConfirmationModal variant="destructive"`),
  `destructive-outline` only on the danger-zone card (see Card › Danger
  zone), and `ghost-destructive` everywhere else, always with its glyph so it
  differs from its neighbours at rest. A labelled `ghost-destructive` is red
  at rest (`text-destructive-text`), because grey-until-hover is never red on
  touch, and hovers with a red tint (`destructive/5` light, `/15` dark), not
  grey, as a destructive menu item does; an icon-only one (a row's trash)
  stays muted until hover, then takes the same red and tint. The same act
  may be Quiet red in a dialog that also offers Save, and a filled red submit
  in a dialog where leaving is the only answer.
- **Two looks per group:** Main plus one other, Quiet in a footer and
  Secondary in page chrome and rows. Icon-only Quiet buttons, the ⋯ and one
  red Quiet extra (Don't save, Discard, Cancel request) don't count. So a
  footer's third action (Test, Sync now, New folder, Don't save) is Quiet
  with its leading icon at the footer's start, set apart; never `outline`.
  A person request's answers are exempt: all `outline`, text-only, with no
  Main, in the chat card and the Request panel alike.
- Quiet is every button that is icon-only by design. A Secondary that has
  dropped its label to fit (see When a row runs out of room) keeps its
  frame, and Send / Stop in the composer is the one icon-only Main.
- Icon buttons on a row that is already `bg-accent` or `bg-sidebar-accent`
  while you point at it (a highlighted Command item, a card or tile with
  `hover:bg-accent`, a hovered sidebar row) are `variant="ghost-on-accent"`
  (delete: `ghost-destructive-on-accent`). They hover with a
  `foreground/15` (`destructive/15`) tint, which shows on accent where
  ghost's accent square would not.
- Use `inline` or `text` for a link. The smallest button has a 32px target.
  Use `SidebarButton` for 36px navigation rows and `PickerButton` for a
  custom field that opens a picker. Both keep their own treatment.

**One look per role.** Each role is drawn one way, sized by its place:

| Role                                                 | Look                                                                                                            |
| ---------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| Add to a list (one more item, not the page's create) | Secondary with `Plus`, in every place, a picker's footer included                                               |
| Remove from a row (nothing stored is lost)           | Icon-only `ghost-destructive`, `X`                                                                              |
| Retry                                                | Secondary with `RotateCcw`; a dialog's Try again is its Main                                                    |
| Cancel that dismisses                                | Quiet, text-only                                                                                                |
| Discard (unsaved edits)                              | Labelled `ghost-destructive` with `Undo2`, red at rest; it resets in place and never navigates                  |
| Cancel or Stop something running                     | Labelled `ghost-destructive` with its glyph, last in its row; a list row puts it in its ⋯                       |
| Done                                                 | Main, the footer's last button                                                                                  |
| Reconnect                                            | Secondary with `PlugZap`; its own wizard's submit is Main                                                       |
| Take over                                            | Secondary with `Wallet`; Main in its confirm                                                                    |
| Sync now                                             | Main and text-only in a synced source's header; with `RefreshCw` as a footer's Quiet extra or a row's Secondary |
| Edit                                                 | Secondary with `Pencil`; a reader's lone footer Edit is its Main                                                |
| Download                                             | Icon-only Quiet; Secondary with its label under the reason a file has no preview; an export in page chrome is one Secondary Export, its formats in a menu |
| Copy                                                 | `CopyButton`; Copy link is a footer's Main where copying is the dialog's point                                  |
| Open / Go to                                         | A Link; a list row that opens something is the link itself, with no Open button                                 |
| Delete an object                                     | Its ⋯'s last item, red, after a rule (see ActionMenu); filled `destructive` only as its confirm's submit        |

Leaving with unsaved work is one dialog. Where saving is possible: "Save
changes before leaving?" · Don't save (the red Quiet extra, `Undo2`) ·
Cancel · Save (Main). Where it is not: "Leave without saving?" · Cancel ·
Leave (filled red). On a phone it stays a centred dialog (see Modal).

#### On a tinted surface

A status `Alert` (`info`, `warning`, `success`, `destructive`) or a `Card
tone="destructive"`: its actions take the surface's colour, never purple. A
link is `link text tone="current"`, underlined at rest, since in the text's
own colour the underline is all that marks it (`AlertAction` draws this; see
Alert). A button is the tone's own look: `destructive-outline` on the danger
card, `ghost-destructive-on-accent` for an icon on a destructive row. No
`text-link`, and no filled or `outline` Button on the tinted box: a purple
or framed control there reads as a second surface stacked on the notice. A
way past the problem that isn't a fix goes under the box, in its own row.
Any other link that takes the colour of what it sits in adds
`tone="current"` too.

#### Which place: size, shape and order

The place sets a button's size and shape; the job never does.

| Place                                                                                   | Size                 | Shape  | Order                                                                                                               |
| --------------------------------------------------------------------------------------- | -------------------- | ------ | ------------------------------------------------------------------------------------------------------------------- |
| Page chrome: toolbar, crumb row, page and section headers                               | `field` (38)         | pill   | Right-aligned: Secondary … Main, then the ⋯                                                                         |
| Modal and panel footer (`ModalActions`, see Modal)                                      | `lg` (40)            | pill   | The extra at the start; Cancel, then Main at the end. Phone: stacked, Main on top, Cancel at the bottom             |
| Rows and cards: list and table rows, tiles, chat cards, toasts, panel and frame headers | `sm` (32), `icon-sm` | pill   | Main at the end of a right-aligned row, first in a left-aligned one; one labelled action, the others in the row's ⋯ |
| Inside a form: beside a field, in a form table, in a sheet's or modal's body            | `field` (38)         | square | Cancel, then Save                                                                                                   |
| Inside text                                                                             | `link text`          |        |                                                                                                                     |

In code the place is a prop: `<Button place="chrome" | "footer" | "row" |
"form">` resolves to the table's size and shape and sets `data-place`
(`data-size` and `data-shape` carry the resolved values). `IconButton` takes
`chrome`, `row` or `form` (a footer has no icon-only button) and resolves
by its frame: a borderless one is a 36 pill (`icon`) in chrome and forms; a
filled or `outline` one is 38 (`icon-field`), a pill in chrome and square
in a form; both are `icon-sm` pills in a row. Without a place an
`IconButton` is a pill too. An explicit `size` or `shape` still wins, for
`ui/` parts; app code names the place. `footer` is for `ModalActions`, not
for a call site.

- **One row, one height** for framed controls (filled, outlined, fields).
  `Input` and `SelectTrigger` are 38px too (Input `default`, SelectTrigger's
  default `field`, Combobox and MultiSelect always `field`), so a form
  column has one height. A borderless icon button at 36 beside 38px fields
  reads level and stays; an icon-only `outline` button in a form row is 38.
  Icon-only buttons are pills, except a framed one in a form, which is square
  like the fields beside it. Fields follow the same places: `SearchInput`
  and a page's filters are pills in page chrome; Input, SelectTrigger, a
  combobox and Textarea are square in forms, modals and sheets.
- Page actions beside a page's search field (Add knowledge, Add tool, Test
  retrieval, Sync now) take the chrome place, with no min-width or hand
  height. A pill's text starts 21px in, like the Input and Select pills
  beside it.
- A footer's lone button is its Main, text-only (Done, Close, a reader's
  Edit). A picker's footer is a footer: `lg`, since there is no 36px place.
  The footer's extra (see Two looks per group) is Quiet with its icon.
- Where a role's look and a place's default disagree, the role wins: an
  empty state's Retry is `outline sm` even on a page with no Main.
- A button sets its own font family; it never inherits `font-mono` from a
  log row or a code block around it. The exception is `link text`: it is
  part of the sentence, so it takes the sentence's family too.
- The answers to a question (Approve / Deny, a person request's options) are
  plain row buttons: a card too narrow for them stacks them, and they never
  drop their labels.
- **The ⋯ is last in its row.** A destructive item is its last, after a rule.
  A list row with two or more actions puts them in its ⋯, and the row itself
  is the Open link; a detail page ends its crumb row with the object's ⋯
  (see ActionMenu, and PATTERNS.md › Page chrome).

**When a row runs out of room.** Any row of actions (a toolbar, a header, a
card's or chat card's action row, the composer) shrinks by steps, measured
on the row's own width, never the viewport, until it fits:

1. Status text moves into the Main's tooltip (Unsaved changes on Save). The
   Main draws no mark for it: a Main has no icon, and a choice of the
   person's, like a draft, has no status mark.
2. A segmented group or a set of tabs becomes one picker: its current value
   and `ChevronDown`. Tabs that don't fit become this picker, never a
   sideways scroll that hides the last tab.
3. Secondary actions drop their labels, lowest priority first; the label
   moves to the tooltip, and the frame stays.
4. Icon-only actions move into the ⋯ (or a `»` overflow when the row has no
   ⋯). An item may skip step 3 and go straight in (the workflow builder's
   Save draft).
5. The title truncates, down to about 12 characters.
6. The row stacks: the lead (crumbs, title, views) on row 1, where the name
   truncates with an ellipsis, and the actions on row 2 at the end. Views
   that don't fit row 1 beside the title at its 12 characters start row 2.
   Row 2 then takes steps 3 and 4 again on its own, from the labels, so
   the items it has room for come back out of the ⋯ (a `»` with nothing
   left in it goes). The status stays in the tooltip, and the views keep
   the place and form row 1 gave them.
7. Never three rows: where step 6 would need one (Übersicht, Veröffentlichen
   and ⋯ on a 390 phone), the lead collapses instead. The crumbs become one
   back `ChevronLeft` (a ghost pill named by the parent crumb, its tooltip
   too, going where it goes) and the views picker its icon and
   `ChevronDown`, named by the current value. The picker stays on row 1 when
   it fits there, else it starts row 2, and row 2 retakes steps 3 and 4 as
   at step 6.

Main keeps its label. A row of actions never splits its buttons over two
rows (step 6 moves them all under the lead) and never truncates a button's
label; it never clips the lead under the actions. Filters (pickers, a kind
track) may take their own row under the actions on a phone, buttons may
not. Never hide a Button's label span, which leaves an icon-only Button
with no name: the collapsed form is an `IconButton` named by the label. A
lone action beside a name that doesn't fit on a phone (the shared agent
card's Edit, in a long locale) is two elements, an `IconButton` with
`sm:hidden` and the labelled `Button` with `hidden sm:inline-flex`.

In code the row is one `ActionBar` (`ui/action-bar.tsx`); never hand-build
it. `<ActionBar place start views status items menu menuLabel />`:

- `place` is `chrome` or `row`, and sizes every button in it.
- `crumbs` are the parent crumbs as data, `{ label, to?, onClick? }` (`to`
  a route, else a button), drawn as a trail before `start`; step 7 makes the
  last one the ‹.
- `start` is the title (the current crumb) and what goes with it, a status
  badge. The part that truncates is an `ActionBarTitle` (an object's name,
  32ch at most): step 5 takes it down to 12ch, and no further while the row
  can stack; a start without one never truncates.
- `views` is tabs or a segmented group as data: `{ label, value, options,
  onValueChange?, onNavigate? }`, each option `{ value, label, icon?,
  group?, to? }`. Options with `to` are route tabs (`NavTab` links, through
  `onNavigate`), without it a `ToggleGroup`. Step 2 makes them one picker,
  the current value and `ChevronDown`; the option's `icon` shows in the
  picker and its menu only, under each `group` heading.
- `status` is the state's words ("Unsaved changes"). Step 1 takes them off
  the row into the Main's tooltip and description, with no mark; a
  disabled or loading Main carries that tooltip on a focusable wrapper. With
  no Main it keeps its words.
- `items` are `{ look: 'main', label }` (at most one: a second throws in
  development and tests), `{ look: 'secondary' | 'quiet', label, icon,
  priority?, tint?, firstInto? }` (the icon is required: it is what the
  button turns into), or `{ render: (form, { measuring }) => element,
  priority? }` for a popover trigger, which drops its label but never
  moves. All take `onClick`, `loading` and `disabled`. Higher `priority`
  stays longer (equal ones go in row order); `firstInto: 'menu'` skips the
  icon step. The bar draws the items in order, then the Main, then the ⋯.
- `menu` is the object's `MenuOption[]` and `menuLabel` the ⋯'s name. Items
  that don't fit go in above the object's own, after a rule; a row with no
  `menu` grows a `»` (`ChevronsRight`) for them.

It reads the row's own width (a `ResizeObserver`, never the viewport) and
each part's width in both forms from a hidden `inert` copy, so labels,
language and fonts count. That copy mounts every item twice more, and
`inert` stops neither effects nor a portal, so a `render` item is called
with `measuring` true there: it returns a static trigger of the same width,
with no popover root and no effects, that never opens.
`fitActionBar(available, measure)` decides, in a layout effect, so nothing
flickers. Where nothing has a width (a test DOM, a hidden row) every part
is drawn in full. The gaps are the builder's: 8px between buttons, 24px
between the start and the views, 16px between the halves, 12px between the
stacked rows. The step is on the row as `data-step`. Nothing is clipped,
so focus never scrolls the lead. A row still too wide at step 7, or at step
4 with no lead (`overflows`), drops the title's floor and lets the actions
wrap rather than clip them.

**Split button** (`ui/split-button.tsx`): a Main with a chevron half that
opens a menu of its variants, one filled pill split by a 1px gap that
shows the surface (no colour of its own). `<SplitButton place label onClick menuLabel options />`: Approve,
with "Approve, don't ask again" in the menu. It is an answer, so it is never
in an `ActionBar` and never drops its label.

#### Which icon

An icon is what a button turns into when there is no room. Ask in order:

1. Main, a Cancel / Save pair (footers, inline editors, confirms), or an
   answer to a question? **No icon.**
2. A link? A trailing `ArrowRight` (in the app) or `ExternalLink` (a new
   tab) only. A picker? A trailing `ChevronDown` only; a leading icon only
   when it replaced tabs that had icons, or its value has no words for what
   it filters ("All 16", "v2").
3. Any other labelled button, in chrome, rows, cards, forms or modal bodies,
   and a footer's start extra: **a leading icon from the list below,
   always.** No glyph for the verb: add one to the list, don't ship it
   text-only.

So these are text-only on purpose: Main everywhere (a busy Sync now keeps its
spinner and "42%" in the icon's place), footer verbs (Cancel, Save, Move,
Done, Close, Leave, Delete), answers (Approve, Deny, Skip, a person
request's own labels), pickers and view controls (the Calendar's Today ‹ ›),
tabs and segmented items, and the danger-zone button. An empty state's call
to action follows its look: an `outline` one has its glyph, a Main one has
none. Menu items always have an icon, and an icon-only button is always an
`IconButton` with a tooltip.

One glyph per verb:

| Verb             | Glyph        | Verb                             | Glyph                             |
| ---------------- | ------------ | -------------------------------- | --------------------------------- |
| Add, Generate    | `Plus`       | Save as prompt                   | `BookmarkPlus`                    |
| New folder       | `FolderPlus` | Discard, Don't save, Reset, Undo | `Undo2`                           |
| Add member       | `UserPlus`   | Search, Test retrieval           | `Search`, `SearchCheck`           |
| Import           | `Upload`     | Review                           | `MessageSquareReply`              |
| Export, Download | `Download`   | View trace                       | `Activity`                        |
| Sync now         | `RefreshCw`  | Take over                        | `Wallet`                          |
| Reconnect, Test  | `PlugZap`    | Transfer                         | `ArrowRightLeft`                  |
| Retry            | `RotateCcw`  | Version picker                   | `History`                         |
| Edit             | `Pencil`     | Filter picker                    | `ListFilter`                      |
| Preview, Show    | `Eye`        | Settings, Configure              | `Settings2`                       |
| Run              | `Play`       | Improve (the drafter)            | `WandSparkles`, in `text-primary` |
| Stop a chat      | `Square`     | Delete something stored          | `Trash2`                          |
| Save draft       | `Save`       | Remove from a row                | `X`                               |
| Cancel a job     | `CircleX`    | Cancel a monitor                 | `CircleStop`                      |
| Turn off         | `PowerOff`   |                                  |                                   |

The list lives in code as `ACTIONS` (`ui/actions.tsx`): one entry per verb
with its `icon`, its `look` (`main`, `secondary` or `quiet`), a `tint` of
`destructive` for the red ones, and a `labelKey` (`actions.*`) only where
the label is the bare verb everywhere (Retry, Edit, Download, Copy,
Reconnect, Remove, Discard, Done, Close, Cancel, Take over, Sync now). Take
a verb's glyph from it, never from `lucide-react`:
`IconButton icon={ACTIONS.remove.icon}`, a menu row's `icon`. A labelled verb is
`<ActionButton verb="retry" place="row" onClick={…} />`, with `label` to
override the word (required for a verb with no `labelKey`); it draws the
look as `default`, `outline` or `ghost`, red as `destructive`,
`destructive-outline` or `ghost-destructive`, with the glyph first, and a
Main draws no glyph. Cancel and Done have none at all. An icon-only verb is
Quiet: an `IconButton`, not an `ActionButton`. The entries marked
`iconOnly` (Download and Copy, both `quiet`, and the composer's Stop, the
one icon-only Main) have no labelled form, so `ActionButton` doesn't take
them; see One look per role for Export and Copy link. Answers, links and pickers
are not verbs; the drafter's Improve is `WandButton`. /design › Verbs draws
the whole table.

**Labels:** one verb, at most two words, sentence case. Add the object only
when two buttons in the group would otherwise read the same (Save / Save
draft, Save / Save as prompt); the title or the row carries the rest. New
for a thing made from scratch (agent, schedule, team, folder, token), Add
for a thing brought in or attached (tool, knowledge, model, member, chunk),
Create only as a form's submit.

- Icons are `lucide-react` at the default stroke (2). Don't pass
  `strokeWidth`, and don't use an `<img>` for a glyph lucide has. The one
  exception is a tiny glyph inside a status circle or chip (the custom-model
  test result and capability chips, the artifact and research step ticks,
  `ToastStatus`'s four status icons), drawn at 2.5 to 3 so it stays legible
  at 10 to 12px; raw progress-ring `<svg>`s are not icons.
- Icon size is one `size-N` class (never `h-N w-N`, never lucide's `size`
  prop); colour goes on the icon (`text-muted-foreground`), spacing on the
  parent (`gap-*`, not `mr-2` on the icon). Use current lucide names
  (`TriangleAlert`, `CircleAlert`, `CircleCheck`, `CircleX`, `Trash2`,
  `CodeXml`, `Search`), no `as` aliases. Inside a Button the size comes from
  the Button: 16px, 20px at `size="icon"`; write a `size-N`
  only to differ from it, since any `size-` class switches the default off.

#### Props and recipes

| Prop      | Values                                                                                                                                                                                                                                          |
| --------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `place`   | `chrome`, `footer`, `row`, `form`: sets `size` and `shape` (see Which place)                                                                                                                                                                    |
| `variant` | `default`, `outline`, `ghost`, `ghost-muted`, `ghost-destructive`, `ghost-on-accent`, `ghost-destructive-on-accent`, `link`, `destructive`, `destructive-outline`, `combobox`, `sidebar-item`, `section-toggle` |
| `size`    | `default`, `sm`, `lg`, `field`, `icon`, `icon-sm`, `icon-field`, `inline`, `text`; the type (size and weight) lives on the size, and `text` has none, so it inherits                                                           |
| `shape`   | `default` (rounded-md), `pill` (rounded-full, wider padding at `default`, `lg` and `field`)                                                                                                                                                     |
| `tone`    | unset (the variant's colour) or `current` (the text colour of what it sits in, hover included)                                                                                                                                                  |

- **Links.** A link inside running text (an artifact link in an answer, a
  link in markdown, a hint's "Learn more", a Cancel in a status line) is
  `variant="link" size="text"`, with `asChild` around the `<a>`: no height
  or padding and no type of its own, so it takes the sentence's size, weight
  and line-height and keeps `link`; underlined on hover, the shared focus
  ring. A bare label is inline text, so a long one breaks across lines with
  the sentence; with an icon it stays an inline-flex row. A web link in a
  chat answer opens a new tab with no icon; `aria-describedby` points at one
  hidden "Opens in a new tab" per answer (`conversation.opensInNewTab`). A
  standalone link ("Learn more" with `ExternalLink`, "Go to Tools" with
  `ArrowRight`, the icon a child) is `size="inline"`: the same, but 14px
  medium, so it reads as a control. On a tinted surface it adds
  `tone="current"` (see On a tinted surface). A trailing link icon
  (`ArrowRight`, `ExternalLink`) is 12px, and `inline` and `text` set it, so
  don't add `size-3`. Toggles and crumbs keep a normal size. Never style a raw `<a>` as a link (enforced).
- Icon-only buttons: see IconButton below. A `title` on a `Button` is
  rejected (enforced).
- A Button that holds a user-supplied name (a chat, agent or source) in a
  flex row: Button's base is `shrink-0 whitespace-nowrap`, so `min-w-0` alone
  does nothing. Pass `min-w-0 shrink` (or `flex-1` when it should fill the
  row) and put the name in the `truncate` span; its icons stay `shrink-0`.
  `w-full` doesn't count: a `w-full shrink-0` Button takes the whole row and
  pushes its neighbour out, under the next control (an `outline` Button's
  fill is translucent in dark, so it shows through there and hides in
  light). `variant="combobox"` already carries `min-w-0 shrink`, like the
  fields it sits among. The phone top bar's title is the worked example
  (PATTERNS.md › App chrome).
- A button that is busy (saving, creating, testing) takes `loading`: it
  disables itself, sets `aria-busy`, and draws a 16px spinner over the label,
  which stays in the layout (invisible) so the width doesn't jump. Keep the
  idle label; never hand-place a `Spinner` in a button, swap the label for
  "Saving…", or pin a fixed width to stop the jump. A busy link (`size="text"`
  or `inline`) has no frame to hold that empty space, so `loading` keeps its
  label readable in place, faded, with the spinner after it. The one
  exception is a button whose busy state says something the user needs: a
  progress figure (a synced source's Sync now shows "42%") or a mode (the
  composer's Voice button shows "Transcribing"). It keeps its busy label with
  a `Spinner size="xs"` (the 16px icon step, with a `label` so it doesn't
  announce "Loading") where its icon was.
- Drop `text-white` on default and destructive buttons; the foreground token
  already provides it. Drop `disabled:cursor-not-allowed` on buttons; the
  base disables pointer events. Fields are the other way round (see Focus,
  elevation and stacking: "Disabled"). A disabled primary button just fades
  (`disabled:opacity-50`); never hand-roll a grey disabled state.
- The composer controls under the chat field: see PATTERNS.md › Chat
  composer. Buttons on the agent pages (Overview, Schedules, Analytics,
  Insights, Logs, the workflow builder's toolbar): see PATTERNS.md › Agent
  pages.
- `variant="combobox"` is the trigger of a popover picker and matches
  `SelectTrigger`: card fill, normal weight, muted text while
  `data-placeholder` is set, a ChevronDown that turns while open. App code
  doesn't draw it by hand: a single-select picker is `ui/combobox` and a
  multi-pick is `MultiSelect`, which both draw it (see Combobox).
- Rows in the navigation sidebar (`hover:bg-sidebar-accent … pl-3 gap-2.5
rounded-3xl`) are `variant="sidebar-item"`: left-aligned, full-radius, normal
  weight, `bg-sidebar-accent` on hover and while `aria-current="page"`. Use it
  with `asChild` around a `<Link>` for navigation rows, the label in a
  `truncate` span. A row that also holds buttons (an agent's pin, a
  conversation's menu, rename's Save / Cancel) puts the link and the buttons
  side by side in a `group relative` wrapper, never buttons inside the link;
  the link keeps its fill while the pointer is on a sibling with
  `group-hover:bg-sidebar-accent`. The section sidebar's "Back to app" row is
  the same variant.
- Inline disclosure toggles ("Advanced settings", "Show advanced options",
  a device's audit log, the connect wizard's tool count): use
  `CollapsibleTrigger` (see Disclosure). A section panel's disclosure header
  (NewAgent's Advanced and Guardrails panels, `variant="section-toggle"`):
  use `CollapsibleTrigger look="section"` (see Disclosure).
- Tabs are `ui/tabs`, and the underline is their only look (no `variant`
  prop): muted text on a transparent 2px bottom border, square corners, no
  hover fill; the active tab gets `foreground` text and a `primary`
  underline, on a 1px baseline the list draws. Tabs that switch a panel in
  place are `TabsList` + `TabsTrigger`, with `role="tablist"`/`"tab"`,
  `aria-selected` and arrow-key focus; wrap the panel in `TabsContent`
  (FilePicker's My files / Shared with me, Schedules' Recurring / One-time in
  `agents/schedules/SchedulesView.tsx`, the graph source view, the source
  edit drawer). Each trigger is 36px with `px-4`, so the first label sits
  16px in from the content edge and the underline runs past the label on
  both sides. That inset is deliberate: the tab row reads
  as its own strip, with a wider target per tab, so don't pull it flush with
  `-ml-4` or strip the padding. Tabs that navigate are `NavTab` (`asChild`
  around a router `<Link>`, or a `<span>` for the page on screen, `current`
  setting `aria-current="page"`), in a `<nav>`: the same recipe and 36px,
  edge to edge, `-mb-px` laying the underline over the row's baseline. Never
  Radix Tabs for routes. Its one use is `agents/AgentPageHeader.tsx`, the
  workflow builder's fixed toolbar: the agent sidebar's items from
  `buildAgentSection`, flat and in its order (Overview / Schedules / Analytics /
  Insights / Logs, each as the role and the server's flags allow), no tabs until
  the workflow has an id; the agent section pages switch with the section
  sidebar (the phone menu below `lg`) and the agent tile's ⋯ also opens Logs.
  Panels unmount when hidden, except one whose state is costly to rebuild
  (the graph source view's laid-out canvas and zoom): that `TabsContent`
  takes `forceMount` plus `data-[state=inactive]:hidden`. Tabs that don't fit
  their row become a picker (see When a row runs out of room). A workbook's
  sheets are the one exception (see File previews).

### Card (`ui/card.tsx`)

| Prop          | Values                                                                                                                                                                                                                                                 |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `variant`     | `outline` (border + card surface, the default), `filled` (muted fill, no border), `subtle` (border on the page background); which one is decided by role, below                                                                                        |
| `tone`        | `default`, `destructive` (the status border on a lighter red tint, `border-destructive/50 bg-destructive/5`, so red text on it reaches AA; over any variant)                                                                                           |
| `padding`     | `none`, `sm` (p-3, row boxes; code wells are `CodeBlock` / `CopyField`, which draw it), `default` (p-4), `lg` (p-6, tiles, panels, stat tiles, a danger zone)                                                                                          |
| `interactive` | `true`: whole card is the target: hover and focus ring; pair with `asChild` around a `<button>` or `<Link>`. `within`: a stretched child `<button>` is the target and the card draws its hover and focus ring (see A clickable card that holds a link) |

Parts: `CardHeader` (title left, `CardAction` top-right), `CardTitle`,
`CardDescription`, `CardContent`, `CardFooter` (meta row, sticks to the
bottom). One radius for every card (`rounded-2xl`); pass only layout and
`gap-*` on `Card`. Children are spaced by Card's `gap-3`, so they carry no
`mt-*`. Replaces every hand-rolled
`rounded-(md|lg|xl|2xl|3xl|4xl) border bg-(card|muted) p-*` box.

#### Card surfaces: a thing or a place

The variant follows what the card is, not where it looks nice. Ask one
question: is it a **thing** you open, move, share or delete as a whole, or a
**place** where you read or edit content? The fill marks objects; the border
marks structure.

| Role                 | Variant                                                                           | Examples                                                                                      |
| -------------------- | --------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| Thing (a tile)       | `filled`, on a page or in a modal                                                 | agents, folders, sources, tools, prompts, custom models, teams, chunks, the shared agent card |
| Place (a panel)      | `subtle` on the page or a right drawer, `outline` on a card (modal, bottom sheet) | the agent form's sections, chart panels, stat tiles, log tables, schedule rows                |
| Choice (picker tile) | `outline interactive`, or `OptionCard`                                            | the Add tool tiles; a chosen tile is an `OptionCard` `selected`, drawn by the border          |
| Well                 | `CodeBlock` / `CopyField` (a `filled sm` Card they draw)                          | code, a token to copy, run output, inside a panel (see Code blocks below)                     |

- Layers go page → panel (border) → well (fill), or page → tile (fill).
  `subtle` and `outline` are one role on two surfaces; in light mode they
  look the same.
- An item that you read inside, rather than open elsewhere, is a place: a
  schedule is an item, but its row (`agents/schedules/ScheduleRow`) expands
  into a run table, so it is a `subtle` panel. The tile look is for a summary you open.
- **No fill on a fill.** Nothing on a `filled` tile repeats its muted fill,
  or it disappears: no `bg-muted` strip or box, no filled Card inside it, and
  Skeleton bars take `surface="muted"`. Put a meta line such as a token count
  in `CardFooter` instead of a muted header strip. The neutral Badge and the
  muted Avatar are `bg-muted-foreground/15`, a tint that shows on the fill,
  so they are fine on a tile. `no-restricted-syntax` enforces this for
  children written in the same JSX as the `<Card variant="filled">`
  (`eslint/card-surfaces.js`).
- **Muted text on a fill.** `text-muted-foreground` fails AA on the muted
  fill, so inside a `filled` Card (a tile, and also a well, since `CodeBlock`
  and `CopyField` draw one) every `text-muted-foreground` element that isn't
  an svg or a button reads as `foreground`, the same mechanism
  `tone="destructive"` uses. Icons and ⋯ buttons stay muted (3:1 is enough
  for them). A tile's hierarchy comes from size and weight, not a lighter
  grey; don't pass one back.
- Never a page-sized `bg-muted` panel around a page's cards: panels sit on
  the page background, as on Logs and Analytics.
- A field in a `subtle` panel passes `labelSurface="background"` (see
  FormField).

Recipes by role:

- Tiles are `filled`, `lg` (a folder tile `default`, see Folders), `interactive` only when a
  click navigates (a draft agent is not). The Add tool picker tiles are
  choices: `outline interactive lg` with `asChild` around a `<button>`.
- Chart panels are `subtle lg`; a chart panel inside a modal is `outline`
  (the modal is already `bg-card`). On Analytics, Insights and Admin usage
  every one is `settings/insights/ChartPanel` (title, `actions`, `loading`,
  `error` with `onRetry`, `empty`; see PATTERNS.md › Monitoring pages).
- Form sections (the agent form's panels): see PATTERNS.md › Agent pages.
- Row boxes inside a form or panel (a guardrail check, the schedule's
  timezone box) are `padding="sm"`, in the panel
  variant of the surface they sit on (`subtle` in a page panel, `outline` in
  a modal). A list of named items in one (the custom MCP modal's discovered
  tools) is a `SectionHeader size="xs"` over `Card padding="none"
overflow-hidden` holding `ListRows`.
- A schedule row: see PATTERNS.md › Agent pages.
- **Settings → General › Danger zone** uses the same neutral `GeneralSection`
  as Appearance and Models. A `SettingRow as="h3" stack` names Conversations
  and explains which workspace loses its chats. The `destructive-outline`
  Button opens the confirmation dialog. Below `sm` it spans the row under
  the warning. Objects with their own page, such as an agent, a source, a
  tool or a device, keep Delete or Revoke in their ⋯ menu.
- **Tinted cards** use `tone="destructive"` for a failing stat or a dedicated
  warning panel. Their actions follow Button › On a tinted surface.
  Muted text fails AA on the red fill, so the tone turns
  every `text-muted-foreground` inside it to `foreground`, except a hovered
  Button, which keeps its hover colour (a `ghost-destructive` Remove still
  turns red); don't pass a lighter colour back. Icon buttons inside a destructive-tone row are
  `ghost-destructive-on-accent`, whose red tint shows on the fill where
  ghost's grey square would not.
- The shared agent card (its page and a new agent chat) is a thing:
  `filled lg`. Cards never take a shadow.
- The shared agent card's description is `line-clamp-3` with no inner
  scroller (`max-h-* overflow-y-auto`) and no hover hint for the cut text.

Stat tiles are `components/StatCard.tsx`, never a hand-rolled Card: `label`,
`value` (24px bold `tabular-nums`), `sub` (a 12px muted line or link),
`hint` (a native `title` with the help cursor), `variant` (`subtle` on a
page, `outline` inside a modal), `tone="destructive"` for a failing figure,
`valueTone` (`destructive | warning | info | muted`) to colour the figure by
meaning, and `loading` for a figure-sized Skeleton.

Tile text: the name is `CardTitle` (14px semibold from Card's `text-sm`; pass
`as="h2"` on a page that goes from its title straight to a tile grid, but
never a heading inside a clickable tile, whose children a button flattens; it
sets its own `title` from a string child when its className truncates or
clamps, see Typography roles › Truncation), the
description `CardDescription size="xs"` (12px muted, `leading-relaxed`, no `title`), and
meta lines (a date, a token count, a model id or host) go in `CardFooter` at
regular weight. `font-medium` is for list rows (`ListRow`), not tiles.
A tile's title wraps to two lines (`line-clamp-2 wrap-anywhere`) rather than
cutting at one: the end of a name ("Remote device — Lena's laptop") is often
what tells two tiles apart.

A tile's facts are one `MetaLine` (`ui/meta-line.tsx`) in its `CardFooter`:
`MetaItem`s (a 14px icon and a short text) joined by a hidden "·", wrapping
as a row: tokens and agents on a source, the account and capabilities on a
connector, the role on anything shared. The usage item is
`settings/UsedByAgents` (`Bot` and "2 agents"): a `link` Button with
`tone="current"`, so it keeps the line's colour, opening a popover headed
"Used by 2 agents" whose agent names are links, each truncating to the
popover's width (`min-w-0 shrink`, the name in a `truncate` span, its `title`
the full name). The item's own control (a
tool's in-chats Switch, a prompt's Radio, a source's Reconnect) ends the
footer row (`ml-auto`), with no visible label: its tooltip says what it does.
MetaLine drops null children, but an element that renders nothing still
counts, so test (`isOwner`, `agentUseCount`) before passing one.

### Code blocks (`ui/code-block.tsx`)

App output, a value to copy, a labelled block and a markdown fence are one
family; never hand-build a `<pre>` in a Card. Text is `font-mono text-xs`
(one 16px line), `whitespace-pre-wrap`, and never `break-all` (enforced).

- **`CodeBlock`**: app output (a run's output, an error trace, a JSON
  payload). `surface` follows what is underneath: `filled` (a muted well) on a
  card or background, `subtle` on a muted surface (the tool-approval card, an
  expanded log row), `bare` (no box, so boxes don't nest) inside an Alert or a
  `CodePanel`, `pane` for a full-pane file viewer (the pane's `p-4`, scrolling
  inside its height). `maxHeight` `sm | md | lg` (160 / 240 / 320px) or
  `parent` (scrolls inside a height the caller sets); the cap is the
  component's, on an inner div so the scrollbar never runs into the Card's
  corners, so never cap it yourself. `wrap="anywhere"` for URLs and tokens,
  `tone` `muted | destructive` (`muted` reads as foreground on a `filled`
  well; see Card surfaces), `font="sans"` for recorded prose (a trace's
  query).
- **`CopyField`**: a value to copy (a URL, a token, a command): a filled row
  with the value (`select-all`) and the copy button, its first line on the
  button's centre whether it runs one line or several. `wrap="anywhere"` for
  URLs and tokens; `size="display"` for a short code read aloud (a pairing
  code: 30px, centred).
- **`CodePanel`**: a labelled block under an answer or in a trace (a tool
  call's arguments and result): the `answer-surface` strip with the label and
  the copy button, a `bare` CodeBlock under it.
- **Markdown fences** go through `markdownCode` (`lib/markdown.tsx`; see
  Typography roles › Markdown), which draws a `CodeFrame`: the bordered frame
  with the language and copy button in a header (the `answer` or `muted`
  surface) over the highlighted source, which keeps its
  lines (`white-space: pre`) and scrolls sideways inside the frame. A
  Mermaid fence in an answer is drawn instead, without a frame (see Visuals).
- **Mermaid drawings** get their look from `mermaidTheme`
  (`components/mermaidTheme.ts`), which reads the theme tokens: Inter, soft
  fills with a 1px line, the series colours in the order of the charts, on
  `background`. A drawing can't set its own theme, font or CSS. A colour it
  brings becomes the nearest series colour (red stays red, in our red) and the
  text on it stays `foreground`. Its 14px text never gets smaller than 12px: a
  wide drawing scrolls sideways. Saved files and the saved-diagram preview are
  always the light look on white. After a Mermaid update, look at every kind:
  the CSS in that file names Mermaid's own classes.

Every copy button in the family is the icon-only `CopyButton` at `sm`, drawn
by the component; never `showText` there.

### Visuals (`components/VisualCard.tsx`)

A visual the model draws (`show_visual`, `conversation/VisualView.tsx`) or a
Mermaid diagram (`components/MermaidRenderer.tsx`) is part of the answer's
text: no card, border, header or title of ours, and its text lines up with the
answer's. `VisualCard` gives both the same place, buttons and large view. A
visual's look comes from `docsgpt/visuals/frame_src/visual.css`, which gets our
tokens; a diagram's from `mermaidTheme` (see Code blocks). A diagram that is
shown as a file (the artifact panel) keeps that panel's frame.
A drawing wider than its place shrinks until its 14px text is about 10px, if
all of it fits then. Otherwise it stops at 12px and scrolls, and the side that
has more fades, as at a visual's wide table. The scrolling box is then a named
Tab stop for the arrow keys (in the large view always), with its focus ring
outside the fade.

- **Distance**: no margin above or below. A drawing keeps 8px free around it,
  which with the text's own `my-2` is the 16px between the answer's parts.
- **Buttons**: ⋯ and Expand in one bordered pill over the top right corner of
  the visual (`top-1 right-2`: its end on the text's right edge, its middle on
  the first line), on hover and on their own `focus-visible`, always on touch.
  A slider's value stands in that corner, so the pill fades once the reader
  presses in the visual or moves a slider. It comes back when the pointer goes
  to the corner or enters the visual again, or after a press outside it (then
  for at least 3 seconds, whatever the visual says of its sliders); while
  it is gone a finger reaches what is under it. In a diagram's code view it
  stands beside the copy button. The menu starts with the other view (Show as
  table, or Show as code for a diagram), then the downloads.
- **Expand in place** opens the same running frame or drawing over the page.
  Below `lg` it is a bottom sheet (see Bottom sheets) as high as the drawing,
  with the other view as an outline footer button and no X. A strip 44px high
  across its top moves it, since a frame keeps the touches on it. From `lg` it
  has a Modal's surface and motion, up to 1176px wide, with the other view and
  the X in the title's row. The title is `text-xl font-semibold`, and there is
  none when the drawing has its own: a chart, or a diagram with a title. It is
  a native `<dialog>`, not a `Modal`: a frame that moves to a portal starts
  again and loses its state. It takes the focus on itself and closes through
  `collapse` in `VisualCard`, whatever asked for it.
- **A diagram in the large view** grows up to twice its size while it fits,
  and shrinks to fit the height by the same rule as the width in the answer.
  One that is still taller scrolls, and the bottom edge fades until its end. A
  wide one keeps the part in its middle when its place changes width. Its
  labels are filled with the colour under them: `--diagram-ground`, `card` in
  the large view and `background` in the answer.
- **While it is written**: "Drawing a visual…" in the answer's waiting line. A
  diagram appears when its fence is closed, never half drawn or as code. A
  fence inside a list or a quote stays a code block.
- **Slider**: only in a visual, `<input type="range">` with the label on its
  left and the value on its right above a 4px track, `primary` up to the 16px
  thumb. The app's own numbers stay fields.
- **The search opened from a visual** gives the focus back beside it: to the
  dialog around it, one Tab from the visual's buttons.
- **When something is wrong**: one muted `text-sm` line in plain words, Retry
  or Show again beside it, then what the visual says as text and tables (a
  diagram's code in its `CodeFrame`), then Details with the error. No Alert:
  the answer itself is fine.

### File previews (`filePreview/FilePreview.tsx`)

A Word, Excel, PowerPoint or PDF file in the artifact panel fills it edge to
edge: no padding, no border, and `muted` around its pages. Everything else in
that panel keeps the body's padding.

- **One bar under the file** (`FilePreviewBar`): 44px on `background` with a
  top border. At its left is the place in the file ("Page 1 of 2", "Slide 1 of
  8", muted `text-xs`) or a workbook's sheets, at its right the graph canvas's
  zoom: out, the percentage, in, then Fit to width. A workbook has nothing to
  fit. When the preview shows only part of a file, the bar grows to fit a
  warning (`InlineMessage`) above the controls with the counts and how to
  read the rest. Nothing floats over the file, and the toasts keep off the bar.
- **Sheets are tabs** in the look of `ui/tabs`, without the baseline: the bar's
  border is above them. Many sheets scroll sideways, as in every spreadsheet
  program, and don't become a picker. The current one scrolls into view with a
  piece of the next.
- **On a phone** Word and PDF open with their text fitted to the screen, and the
  last button switches between Fit the text and Show the whole page.
- **It can look different** from the file: an info mark after the kind says so
  (see Status marks).
- **While it loads**: the ring. **Without a preview**: the download card with
  the reason in one muted line and Download with its label, and Retry before it
  only when trying again can help.
- **A web or email link in a file** brings up "Open this link?" with the whole
  address as the browser will open it, and Cancel has the focus. The same
  dialog serves Markdown, HTML and SVG. Section links stay in the document.
- **What a file opens gives the focus back beside it**: after that question, or
  the search opened from the file, the focus is on the box around the file, one
  Tab away from it.

### SectionHeader (`ui/section-header.tsx`)

`<SectionHeader as title count description actions size tone>`. `size`:
`title` (20px `text-xl leading-tight font-semibold`, the Title role for a
detail page or panel with a standalone heading), `default` (18px
`text-lg font-semibold`, a section title on a page or panel), `sm` (the eyebrow, `text-muted-foreground text-xs
font-semibold uppercase tracking-wider`, a label set in caps above a group or
a table head), `xs` (14px `text-sm font-semibold`, a sub-heading inside a
panel, drawer or modal). A title that truncates with its full value in a
`title` attribute (a team's detail page) stays a plain heading.
`tone="destructive"` for a danger zone only. `count` is the tally beside the
title (see Counts). `as` is the level in the outline
(`h2` default, down to `h6`): nested panel sections keep the outline (the
connection drawer: service `h3`, Knowledge / Tools `h4`, a tool `h5`, its
action groups `h6`). The spacing below belongs to the parent's `gap-*`, never an
`mb-*` on the heading. Not for dialog and sheet titles (their own title) or a
page byline (a muted `text-sm` paragraph).

A title with controls beside it (Add, a filter Select, Import spec) passes
them as `actions`, never a hand-rolled `flex justify-between` row around the
header: the row centres the title on the buttons and wraps them under it on
a phone (`flex-wrap items-center gap-x-4 gap-y-2`); the actions wrap among
themselves too when they don't fit side by side (Add topic and Suggest from
conversations in a phone's Insights sheet), so no label is cut. Panel and chart titles
are `size="xs"`, `as="h3"` under a section heading and `as="h2"` for a panel
straight under the page's title (`ChartPanel` on Analytics and Insights, and
Insights' share-bar panels); a title row that also holds a legend or a
"Resets" line keeps its wrapper and swaps only the heading. Disclosure
headers (`CollapsibleTrigger look="section"`) and a folder's crumb row are not
SectionHeaders.

### OptionCard (`ui/option-card.tsx`)

The picker tile: a whole-card `<button>` with an icon in a tinted square, a
title and an optional description; `selected` fills the icon square and
outlines the card. Use it wherever the user picks one of several ways to
proceed (agent type, source type, a custom connector's kind). A page's
"Add" is one primary Button; when it starts more than one way, it opens a
`Modal` of OptionCards (New agent, Add custom connector), never a dropdown
menu. Title-only tiles keep the same layout.
Pass `selected` (true or false) only in a
single-select picker inside a `role="radiogroup"`; the tile is then a radio.
Tiles that advance a step or navigate (Upload's source types, the agent-type
modal) leave it out and stay plain buttons. Only layout classes on it.
Icons take the square's colour, lucide glyphs and service logos alike: a
service tile (Add knowledge's "From a service", three to a row from `md`)
draws its logo in `text-current` so it matches the source-type tiles above
it, and it has no description: its state is a `StatusTag` in the card's
`status` slot, under the title (Connected, Needs reconnecting), never an
account name. "From a service" shows at most six tiles: every service with
an account, then the rest up to the cap, and always a "Browse all
connectors" link under them.

### Badge (`ui/badge.tsx`)

`variant`: `default` (brand), `neutral`, `success`, `warning`, `destructive`,
`info`, `outline`. Replaces every hand-rolled
`rounded-full bg-<colour>-100 px-2 py-0.5 text-xs text-<colour>-700 dark:...`
pill: trace chips, token scope chips, tool chips and kinds. A state is not a
Badge: it is a `StatusTag` (see Status marks), and its level comes from its
family's one map (schedule and run statuses in
`agents/schedules/scheduleStatusLevel.ts`, read by `ScheduleStatusBadge`), never
from a variant picked at the site. A grey chip is `neutral`, never
a `bg-muted` pill: `neutral` is `bg-muted-foreground/15 text-foreground`
(muted text fails on its own tint; the same pair as Avatar `muted`). The admin role is `default` wherever it shows (Teams, Admin
→ Users); every other role is `neutral`. A shared asset's tile (agent,
source, tool, prompt) shows the caller's role as a fact in its meta line,
`components/RoleMeta` (`Users` and Editor or Viewer, from `roleOf()`), never a
Badge; your own assets show none.

**On a tile, a state is a `StatusTag`.** A tag says something that may need the
reader: Needs reconnecting, Indexing…, Indexing failed, Building graph, Disabled by
admin, and Connected where a list mixes states (a section already titled
Connected doesn't repeat it on every tile). Its sentence, when it has one, is the
tag's `hint`. Kinds keep Badge: a source's provider, Graph, Wiki, Preset and
Custom, HTTP methods, guardrail Block, Redact and Flag. Facts about the item (its role,
what a connector can do, the account, tokens, the agents that use it, Graph)
are `MetaItem`s in the tile's `MetaLine` (see Card › Tile text). The pills
sit in one `flex flex-wrap gap-1` row after the description, state first,
the card's `gap-3` above and below; never a column of pills inside the meta
lines. The agent tile is the exception: its height is fixed (`h-44`), so its
one state, a `neutral` Draft tag, sits in the avatar row instead of taking a
description line. Badge's contract allows `font-mono` (chips that show
identifiers: token scopes, workflow state keys) and `tabular-nums` (stat
chips: durations, counts); no disable needed. HTTP method pills take their variant from
`getMethodBadgeVariant` (`utils/httpMethodColors.ts`): GET `success`, POST
`info`, PUT `warning`, DELETE `destructive`, PATCH `default`, anything else
`neutral`. Logs' label chips (`settings/LabelChips`) are outcome badges, so text
only, by meaning: `warning` where the answer needs attention (Docs gap, Not
fully answered, Asked for a person), `destructive` where the user is upset
(Asked again or pushed back, Negative sentiment, Frustrated), `neutral` for the
agent's topics that can overlap and the "+N" overflow (see PATTERNS.md ›
Monitoring pages).

A removable chip (a filter chip, a picked source) is `<Badge onRemove
removeLabel>`: a named X button (12px X in a 16px round hover well, a 24px
hit area) at the chip's end. Never a hand-placed X beside a Badge, and never
a remove button inside another button.

`MultiSelect` (`ui/multi-select.tsx`) shows its first two picks as `default`
Badges (one on a `pill` trigger, so a toolbar stays one row), then "+N more",
on a `combobox field` trigger (`shape` passes through: `pill` in a page
toolbar) that grows past 38px when the chips wrap, with the turning chevron.
The chips have no X, since the trigger is a button: unselect in the list. Each
row in its list shows a `Checkbox size="sm"`. An option's `description` is a muted `text-xs` line
under its label in the list only ("Added by Lena"); the chips show the label. Inside a Modal
or Sheet pass `modal` (see Modal, not Dialog). The trigger is `MultiSelectTrigger`, exported from
the same file: a picker that draws its own list (`MultiSelectPopover` in the
workflow agent node) passes it as `trigger`, so a multi-pick field looks the
same whichever list opens.

In a picker list, mark the item that is currently chosen with
`CommandItem checked` (a `secondary` brand tint through `data-checked`), not
with `bg-accent`: cmdk's own `data-selected` highlight is `bg-accent` and
follows the pointer and arrow keys, so an accent fill would look like hover.
While a checked item is also highlighted it keeps its tint and text and gains
a 1px inset `primary` ring, so the chosen row never turns plain grey. A
multi-pick row ends in the shared `Checkbox`, visual only (`tabIndex={-1}`,
`aria-hidden`, `pointer-events-none`; the row is the control). The search
matches a row's line as well as its label (`description`, or `keywords` for
a `descriptionNode`), so a host, an account or a sharer can be searched.

`MultiSelectPopover` searches with the stock `CommandInput` strip, full
bleed, over an unframed `CommandList`, and caps itself at the height Radix
says is free (`--radix-popover-content-available-height`, at most 600px).
A picker's footer (`MultiSelectPopover footer`, `Combobox footer`) links to the
page that manages the list, as a `link inline` Button with a 12px `ArrowRight`
(Go to Knowledge, Go to Tools, Go to Prompts). A shortcut action such as Add tool uses its leading icon on a 40px outline pill. It
sits at the right end of the same row: `flex flex-wrap items-center
justify-between gap-3`, so on a narrow sheet or in a long locale it wraps under
the link rather than taking a row of its own everywhere. A picker whose host can't use the shortcut shows only the Go to …
link; every picker today has one (the workflow agent node's Add tool reloads the builder's tool list and puts the new
tool on the node, as the agent builder does). A tool picker's device Online / Offline comes from `useDeviceOnline`,
asked each time the picker opens. In a builder (the agent form, a workflow), the Go to link and Upload's Browse connectors
go through `useLeaveGuard`: with unsaved changes they ask "Leave without saving?" first. Every
picker uses `PickerFooter` for this row (`SourcesPopoverFooter` wraps it for sources); a
notice (connections to sign in again) goes above it. Both footers sit in their
own `border-t px-4 py-4` strip after the `Command`, outside cmdk, whose Enter
would toggle the highlighted row instead of pressing a footer button. The
pickers share one chrome: the title "Tools" or "Knowledge", a "Search …"
placeholder and that footer.

`MultiSelectPopover selectedFirst` lists what was chosen when the picker
opened in a Selected group on top, and keeps that set until it closes, so a
toggle only changes the tick and no row moves under the pointer; reopening
sorts again. With nothing chosen there is no Selected group. An item's
`groupHeading` draws a richer heading (an icon and a name) than its `group`
key; `loneGroupHeading={false}` drops the heading of a group that is alone in
the list, and every tool and knowledge picker passes it: knowledge rows are
always grouped Yours / Shared with team, so beside Selected the rest still
has a heading. A search that finds nothing says "No tools found" or "No
knowledge found" (`emptyMessage`).

Tools group the same way in the chat picker, the agent builder's picker and
the Tools page, and the pickers' kind track (`settings/useToolKindFilter`)
uses the same split (`groupTools`, `settings/toolGroups.ts`; headings from
`toolGroupTitle`): Included (default and builtin tools, so no "Default"
badge), Added (catalog tools the user added), one group per connected service
(its icon and name), then Custom (API and MCP tools the user made). A picker
row (`components/toolPickerItems`) has one line that tells it apart: who
shared it, else the account it uses, else the catalog text. Its state is one
tag leading that line (`MultiSelectPopoverItem.status`, the worst first: Needs
reconnecting, a device's Offline), and the line truncates beside it; an online
device draws nothing. The row keeps its own icon, and the account is never in
the heading.

### Input (`ui/input.tsx`)

| Prop      | Values                                                                               |
| --------- | ------------------------------------------------------------------------------------ |
| `size`    | `sm` (h-8), `default` (h-9.5, 38px, the form-row height)                             |
| `shape`   | `default`, `pill`                                                                    |
| `variant` | `default`, `bare` (no border, padding, radius, shadow or ring), `filled` (card fill) |

Text alignment classes (`text-right`) and `font-mono` (code fields) are
allowed on Input and Textarea. `<Input label>` is the shorthand for a
one-field `FormField`: the same floating label on the border and the same
`labelSurface` (see FormField). A
default-size pill (38px, the form-row height) pads `px-5`, so its text
lines up with the Select pills. Compact table
filters (`h-auto px-2 py-1 text-sm`) are `size="sm"`. An inset icon (a
search glass) is `leftIcon`, with or without a `label`; it pads the field
`pl-10`, so never hand-place an icon over an Input. A field inside a host
that already draws the frame (the renaming sidebar row, a search strip in a
bordered panel) is `variant="bare"`; the host shows focus, and any inset
padding goes on the host, not the field. A field on a muted panel (the
tool-approval card's deny reason) is `variant="filled"`, so it keeps the card fill
instead of showing the panel through; never pass `bg-card` for it. A floating
label rests at the field's own text size (16px, 14px from `md`), so a
labelled search and a placeholder-only one read the same, and with a
`leftIcon` it rests where the text starts (40px in).

### SelectTrigger (`ui/select.tsx`)

`size`: `sm` (32px) or `field` (38px, the form-row height, the default);
`shape`: `default`, `pill` (page filters: Logs, Analytics, GuardrailEvents).
There is no ghost trigger. A `field` pill pads `px-5` (an `sm` one `px-3`), so
its text starts 21px in like the Input and Button field pills. A select in a
form is labelled by `FormField`. SelectTrigger is `w-fit`; pass `w-full` in a
form column. Fields that take typing or sit beside one are 16px
below `md` (iOS zooms on focus under 16px) and 14px from `md`: Input,
Textarea, SelectTrigger `field`, Button `combobox` `default | field | lg` and
CommandInput. The `sm` sizes stay 14px. A highlighted list row is
`bg-accent` in Select, Command and DropdownMenu alike. A select list stops at
the window edge and scrolls; one that can grow long (the landing page's model
picker, the task model row) passes `SelectContent capped`, which also stops it
at CommandList's `max-h-75`. A `max-h-*` in `className` replaces the window limit rather than
adding to it. A list is as wide as its trigger; a page filter pill whose
options run longer than its value (Logs' level, event and label filters,
Guardrail activity, the analytics window, Token usage's Group by) passes
`SelectContent fit`, which sizes the list to its longest option (never
narrower than the trigger, never wider than the window) so each option stays
on one line. Its trigger takes a `min-w-[…]`, not a fixed `w-[…]`, so a long
value or a longer language grows it instead of cutting it.

### Textarea (`ui/textarea.tsx`)

`size`: `sm`, `default`, `lg` (rounded-2xl, for prompt editors); `resize`:
`none`, `vertical` (default), `both`. Same border, ring and invalid styling
as Input. `variant`: `default` (transparent), `filled` (card fill), with
the same rule as Input: a textarea on a muted panel is `variant="filled"`,
never `bg-card`. Two raw `<textarea>` elements stay, because each sits
under an overlay it must line up with: the chat composer and PromptTextArea's
variable highlighter.

### Command (`ui/command.tsx`)

`Command` is the list primitive (cmdk) behind comboboxes, pickers, the
search palette and the source navigator; its `variant` is `default` or
`palette` (the search palette's spacing, see Modal, not Dialog).
`CommandInput`'s `variant` is `default`, the `h-9` row with a bottom border
at the top of a popover or palette list, or `field`, the 38px pill of a
list that sits on the page (a source view's navigator filter, see PATTERNS.md ›
Page chrome and Source views); nothing else hand-frames it. `CommandList` caps
itself at `max-h-75` and scrolls; a list that already scrolls inside its
host (a Modal's phone sheet body) passes `max-h-none` so there is
one scroller. `CommandItem` rows are `cursor-default` like Select and menu
items, highlight `bg-accent` and mark the open item `checked`
(`bg-secondary`); don't add `cursor-pointer`. cmdk highlights the first row
by default, which reads as hover. A list used as navigation, where a current
item exists (the source navigator), starts the highlight on that item, or on
a value that matches no row while nothing is open
(`tree/SourceNavigator`'s `NO_HIGHLIGHT`); a search-then-pick list keeps
cmdk's first-row highlight. A list whose focus stays elsewhere (PromptTextArea's
`{{` variable menu under its textarea) forwards ArrowUp / ArrowDown / Home /
End / Enter from that element to the `Command` root, so the keys drive the
list while the caret stays put.

### Combobox (`ui/combobox.tsx`)

A single-select picker is `Combobox`; never hand-build a Popover + Command
picker. Its trigger is `combobox field` (`shape="pill"` in a page toolbar)
with the turning ChevronDown, the picked label truncating with a `title`, and
its option's `hint` muted at the end; the list is a Command in a popover at
least the trigger's width (18rem by default), the picked row `checked`. It is
`modal` by default, so it works inside a Modal or Sheet, and a `FormField`
labels and wires it (see FormField).

- Options are `options` or headed `groups`; an option's `leading` (an
  Avatar) and `hint` (muted trailing text: a UTC offset) show in the row.
- A server-searched list passes `shouldFilter={false}` with `search` /
  `onSearchChange`, and `valueOption` when the picked option isn't in the
  current results.
- A row's only action opens the item (`rowAction`: the Prompt picker,
  `prompts/PromptPicker`, has Edit, `Pencil`, or View, `Eye`, for a prompt
  the role can't change). It is a `ghost` `IconButton place="row"` (a 32
  pill named by its tooltip) at the row's end, shown while the row is
  hovered or highlighted and always on touch (`pointer-coarse:`, as
  SuggestionRows), follows a `renderItem` body too, closes the picker and
  doesn't pick the row. Only the
  highlighted row's button is a tab stop (cmdk's `useCommandState`), so Tab
  from the search reaches it in one step, and its Enter stops before cmdk's
  root, which would pick the row. What else you do to an item (Duplicate,
  Share, Delete) is on its page, and the picker's footer links there. In a
  knowledge picker, a folder row's chevron opens the folder in the picker
  instead (see Folders › Pickers).
- `mode="add"` is a picker that adds something (Share's "Add people or
  teams"): the trigger always shows the placeholder and no row is marked.
- `footer` pins a row under the list, the same `PickerFooter` row as the
  other pickers (see Badge): a Go to … link and an Add … action. It sits in
  its own `border-t px-4 py-4` strip outside the scrolling list, so it stays
  put while the rows scroll, and outside cmdk, whose Enter picks the
  highlighted row: Tab reaches its controls after the search box and Enter
  presses them. Pass a function, `footer={({ close }) => …}`, and call
  `close` from the link's `onNavigate` and before the action opens a modal,
  as the other pickers do.
- `title` draws the picker's title over the search, the multi-pick pickers'
  `SectionHeader size="xs"` ("Prompt"); a titled picker grows to their height
  (up to 600px, the list scrolling inside).
- `filters` is a strip under the search for the kind track
  (`usePickerKindFilter`, see ToggleGroup); its keys stop there, so Enter and
  the arrows work the track rather than the list.
- `mobileSheet` opens it on a phone as a bottom `Sheet` with the handle and
  the title, like the multi-pick pickers, with the search unfocused; picking a
  row closes it. The agent form's Prompt picker passes it.
- An option's `description` is a muted `text-xs` line under its label in the
  row only (a preset's purpose, the start of a prompt), searched like the
  label. In a list with lines every label is `font-medium` and the picked row
  ends in a 16px `Check` as well as its `checked` tint.

A multi-pick is `MultiSelect` (see Badge).

### FormField (`ui/form-field.tsx`)

Every boxed form control is labelled by a floating label:
`<FormField label required hint error disabled labelSurface>` with the field
as its only child. The label sits on the field's border (12px muted), and
`labelSurface` matches the surface behind the field so the notch hides the
line: `card` (the default: forms in cards, modals and `outline` panels),
`background` (fields straight on a page or in a `subtle` panel), `muted`
(fields on a muted panel). Never pass a background class for it. It rests inside an empty, unfocused
`Input` or `Textarea` at the field's own text size (16px, 14px from `md`;
14px on an `sm` Input), where the text starts (40px in beside a `leftIcon`),
and moves up to the 12px border label on focus; on a `SelectTrigger`, combobox,
`MultiSelect`, number field or `Dropzone` it stays on the border. It turns
red (`text-destructive`) with an `error`, and dims while `disabled`. Under
the field come a muted `text-xs` hint and a red `text-xs` error
(`role="alert"`), 6px apart. The required star follows the label
(`aria-hidden`; the field gets `aria-required`, not native `required`). `Input`
and `Textarea` turn a `required` prop into `aria-required` themselves, so no browser "Please fill in this
field" tooltip shows on a field with no `<form>` around it. A
placeholder is an example: hidden while the label rests, shown on focus.
Stack floating fields with `gap-5` so each label clears the field above.

`Input`, `Textarea`, `SelectTrigger` (even nested in `Select`), `Combobox`,
`MultiSelect`, `Dropzone`, `Checkbox` and `Switch` read their `id`, `aria-invalid`, `aria-describedby`,
`aria-required` and `disabled` from it, so don't set those by hand; an id
the field already has wins. Any other control: pass `id` to FormField and
the same id to the control. One FormField holds one control: a second field
inside it needs its own `id`, or it takes the field's. Popovers reset the
wiring (`FormFieldBoundary`), so a picker's search box is safe.
`className` is layout only. `<Input label>` is the one-field shorthand; never
put it inside a FormField (two labels).

`float={false}` puts the label above instead (14px medium, 6px up), for a
FormField with no single box to sit on: a list of checkboxes, several
controls in a row, a loading or error line in place of the field. On a
`tone="destructive"` fill no `labelSurface` matches, so fields there use
`float={false}` too. Controls
whose label sits beside them (Switch, Checkbox, radio) use `SettingRow` or
an inline `Label`, not FormField. An editing surface that fills its area
(the chat composer, the source edit drawer's field, editing a sent question) and
bare repeated rows in a list have no visible label and must have an
`aria-label`. A row box that is a small form (a workflow condition case or
state assignment) is not a bare row: each of its fields has a floating
label. Never hand-build a label above a field, a
hand-positioned floating label, or a `div.flex-col` + `Label` + `<p>` stack.

A saved secret (an API key, a tool's credential, a custom header value) never
comes back from the API, for any role. Its field is empty and `type="password"`;
in a FormField the saved state is the `hint` ("Saved. Leave empty to keep
it."), because a placeholder is hidden while the label rests. Only a
label-less table cell carries it as the placeholder
(`settings.tools.savedSecretPlaceholder`). Never a `••••` placeholder.

### SettingRow (`ui/setting-row.tsx`)

A setting with a control on the right (a Switch, a short Input) is
`<SettingRow label description htmlFor alignStart stack as after>{control}</SettingRow>`,
grouped in `<SettingRows>`, which splits rows with `divide-border/50` and pads
each 12px (none at the group's ends). It wires its control like FormField:
the title is a `Label` for the control's id (`htmlFor`, or a generated one),
and the control's `aria-describedby` is the description, so every switch has
a name and a description and clicking the title toggles it. A `Switch`,
`Input`, `SelectTrigger` or `Checkbox` takes the id from the row and needs
none of its own; any other control takes `htmlFor`. `as="h2" | "h3"` keeps a
heading tag, and the control then needs its own `aria-label`. `alignStart` top-aligns the control for wrapping
descriptions. `stack` puts a control too wide for a phone row (a 224px
picker) under the title below `sm` at full width; give the picker
`w-full sm:w-56`. `after` holds a field that belongs to the row, 8px under it
(the agent form's limit Inputs); it isn't wired, so it names itself
(`aria-label`, or a FormField of its own). `titleAddon` puts a badge after
the title, on its line. A row whose control the drafter set is a
`DraftedSettingRow` (`drafter/DraftedBadge`): `drafted` + `onUndo` (+
`fieldLabel` when the title isn't plain text) put the `DraftedBadge` there,
since `DraftedField` frames only inputs, textareas and pickers; a field in
its `after` keeps its own `DraftedField`. Settings → General uses the full
`SectionShell` column below the `PageToolbar` intro and rule. Each
`GeneralSection` places a `SectionHeader size="sm"` 12px above a
`Card variant="subtle"` with default padding. Groups are 32px apart.
Inline "switch + label" pairs (a filter
toggle) are not SettingRows.

### Checkbox (`ui/checkbox.tsx`)

`<Checkbox checked onCheckedChange>` (Radix), never `<input type="checkbox">`
(enforced): native boxes take the OS accent and ignore dark mode. `size`: `default`
(16px, option rows), `sm` (14px, table cells). Unchecked it is an
`border-input` box; checked, `primary` with a `primary-foreground` check;
`checked="indeterminate"` (a folder partly picked) the same fill with a minus.
Name it with a `Label htmlFor` or `aria-label`. For an on/off setting with a
description use a Switch in a SettingRow instead.

### RadioGroup (`ui/radio-group.tsx`)

`<RadioGroup value onValueChange aria-label>` + `<RadioGroupItem value
aria-label size>` (Radix) is one-of-N where each option is a card or row that
carries its own content: the chat prompt on the Prompts cards, in the spot
where a tool card has its "In my chats" Switch. The items can sit in
different cards; the group still has one Tab stop and arrow keys. Name the
group (`aria-label` or `aria-labelledby`) and each item (a `Label htmlFor` or
`aria-label`, "Use strict in chats"). The group owns its spacing (`grid
gap-3`, a list of rows); its `className` is layout only, never a gap. Cards
in a grid or in sections go in a layout element inside the group
(`<RadioGroup><div className="grid gap-4 …">`), and their radios still form
one group. On a `Card interactive="within"`, put the
item in a `relative z-10` element so it sits above the card's stretched
button (see A clickable card that holds a link).

`size` is the Checkbox's: `default` (16px, cards and option rows) or `sm`
(14px, table cells). Empty it is a `border-muted-foreground` ring, not
shadcn's `border-input`, which is about 1.3:1 on a filled card and
disappears; muted-foreground is 4.67:1 or more on background, card and muted
in both themes. Checked, the ring and its dot are `secondary-foreground`,
the primary in light and the lighter purple in dark, because `primary` is
only 2.65:1 on `bg-muted` in dark (this is 5.25:1). It has the shared focus
ring, a 24px hit area (`after:-inset-1`) and fades while `disabled`.

Which one-of-N control:

- **RadioGroup**: each option is a card or row with its own content (a
  title, a description, its own menu), and picking one is a setting that
  lasts.
- **ToggleGroup**: a short segmented choice of labels (a range, a kind
  filter, a mode). Never radios in a row for this.
- **Switch**: on/off for one thing, where several can be on at once (a
  tool's In my chats).
- **Select or Combobox**: one of a long list, or where only the picked
  value needs the room.

### Switch, TimePicker and Calendar (`ui/switch.tsx`, `ui/time-picker.tsx`, `ui/calendar.tsx`)

`Switch` (Radix) is an on/off setting, placed inside a `SettingRow` that names
it. A tool's own "In my chats" on/off is the one exception. On a Tools page
tile it is a bare `Switch` at the tile's bottom-right, named by its
`aria-label` with no visible label and no "In chats" text in the meta line
(the switch shows the state); a `Tooltip` says it on hover and focus ("On in
my chats" / "Off in my chats"). The Prompts card's radio follows the same
rule: no "In chats" badge, a tooltip ("Used in chats without an agent"); in a connection's drawer, a tool row ends in
a `Label text-muted-foreground text-xs font-normal` + `Switch` pair. Either way
it is the caller's own preference, never a switch that turns the tool off for
everyone. The track is `primary` when on and `bg-input` when off, with a white
thumb in both themes (see Elevation).

`TimePicker` picks a time of day as two `SelectTrigger`s, hours and minutes,
with a `value`/`onChange` pair in 24-hour `"HH:MM"`. `minuteStep` sets the
minute list's step (default 1), `ariaLabel` names the group and each select,
and `showIcon={false}` drops the leading clock. `minutesOnly` keeps only the
minutes select, after the ":", for a minute past every hour (the schedule
form's Hourly). Never a native
`<input type="time">`, which ignores dark mode.

`Calendar` is react-day-picker styled with the theme tokens, its days `ghost`
Buttons; open it in a `Popover` from a field (ScheduleFormModal's date). Give
it `locale={calendarLocale(i18n.language)}` (`ui/calendar-locale.ts`) so its
month and weekday names, first weekday and screen-reader labels follow the UI
language, English reading en-GB as `headingLocale()` does. Its
day button carries the one approved lint exception in the file (see Approved
exceptions).

### Tooltip (`ui/tooltip.tsx`) and IconButton (`ui/icon-button.tsx`)

Every icon-only button is an `IconButton`: `<IconButton label icon hint?
side? variant place />` (`place` as in Button › Which place). `label` is the accessible name and the tooltip text;
`hint` replaces the tooltip text when it says more than the name ("Undo
(Ctrl+Z)"); `icon` is a lucide icon, rendered `aria-hidden`, or pass
`children` for a swapping or custom glyph. It never sets `title`. Tooltip
side: `bottom` for buttons in a header or toolbar at the top of a page, panel
or dialog; `right` on the collapsed sidebar rail, where a top tooltip would
cover the button above; the default `top` everywhere else (under an answer,
in the composer, in rows). Toast close and collapse buttons are plain `Button`s with
an `aria-label` and no tooltip.

An icon that turns a view on and off (the code frame's Code) is an
`IconButton` with `pressed`: it sets `aria-pressed`, and it is `ghost-muted`
while off and the `secondary` tint while on, like a `ToggleChip`.

An open tooltip is its own layer above the dialog, so Escape closes only the
tooltip. The close X of a Modal, a DialogContent and a dialog side panel's
`PanelHeader` passes `closesOnEscape`: Escape while its tooltip is open also
clicks the X, so one press closes both. No other IconButton sets it, and a
docked panel's X doesn't (Escape doesn't close a docked panel).

Tooltip text is 12px in a box at most 320px wide (`max-w-xs`) that wraps
with `text-pretty`, so a two-line tooltip fills its box; `text-balance` would
even the lines out and leave half the box empty. A tooltip keeps 8px from the
screen edge (`collisionPadding`, default 8). Tooltips open after 400ms. One `TooltipProvider` is mounted in `main.tsx`,
so moving along a row of icon buttons opens each at once after the first
(Radix's skip-delay); a `Tooltip` outside it (tests, a portal root) adds its
own provider. For a hint on something that is not an icon button, compose
`Tooltip` + `TooltipTrigger asChild` + `TooltipContent`; an icon-only link
(the collapsed rail's) is `TooltipTrigger asChild` around it, never `title`.
`title=` is not a tooltip: it only carries a cut-off value in full (see
Typography roles › Truncation).

A tooltip opens on hover and on keyboard focus, never on a tap: focus handed
back after a tap does not open it. A status hint must also open on a phone, so
`Tooltip openOnTap` adds a tap: a tap with a touch or pen pointer opens it, and
a second tap, a tap outside, Escape or a scroll closes it; mouse and keyboard
behave as before. Only the status parts set it: `StatusMark` when it is
focusable, and `StatusTag` when it has a `hint` and is not `focusable={false}`
(see Status marks). A status hint is never a `title`, which never opens on a
tap.

### ToggleGroup (`ui/toggle-group.tsx`)

The segmented control for picking one value of several (`type="single"`) or
several of several (`type="multiple"`).
It has one look: the group draws its own muted pill track (`bg-muted
rounded-full`), and its items are pills, the on item the `outline` look
(`bg-background`, `shadow-xs`) with a `muted-foreground` border, which stands
out from the track at 3:1 or more in both themes, the others `ghost-muted`.
Off-item text is `muted-foreground`, 4.93:1 on the track in light. Never
hand-build a track: no `bg-muted rounded-full p-1` wrapper around a group,
and its className takes layout only (`shrink-0`, `self-start`, a margin).
An item's tally is its `count` prop (see Counts).

- **Width.** Pass `fill` when the group is the only control on its row, a
  form field (a schedule's weekday, the connect wizard's
  sign-in method, keep/delete in Remove, a workflow panel's mode): the track
  is `w-full flex-nowrap` and each item `flex-1 min-w-0 px-1`, so the row
  ends where the field under it ends. Everywhere else (toolbars, header
  actions, beside other controls) leave it off and the track hugs its items
  (`w-fit max-w-full`). A pill track never wraps: one that outgrows its row
  (a long kind filter on a phone) scrolls sideways (`overflow-x-auto
no-scrollbar`; the track's padding keeps the focus ring unclipped).
  `fill="grow"` is the two together, for a track alone on a row whose items
  must keep their labels (a picker's kind track): the items share the row
  while they fit and scroll sideways once they don't, never squeezed.
- **Size is density.** `sm` (the default: 32px items in a 38px track) is
  level with `field` controls: forms and page toolbars. `xs` (28px items in
  a 36px track) is for dense panels: the graph toolbar, workflow panels,
  permission and parameter rows.

A single group is a `radiogroup` with one Tab
stop and arrow keys; it sends `""` when the on item is clicked again, so
ignore that in `onValueChange` (`(v) => v && setRange(v)`). Route links in a
row (the Agents filter pills) are not a ToggleGroup: they are `Button asChild
variant={active ? 'outline' : 'ghost-muted'} size="sm" shape="pill"` around
each `Link`, with `aria-current="page"` on the current one.

Filtering a list by kind (a team's shared resources, Share's People) is a
ToggleGroup that hugs (`sm` on a page, beside a 38px `SearchInput`; `xs` in
Share's dense list step), each item its label with the kind's `count`,
beside a `SearchInput` (`w-full sm:w-56`); no match is `EmptyState size="xs"
illustration="none"`.

A list page's filters (a kind track, a usage or status `FilterSelect`) follow
the same rules, plus these, all in `hooks/useUrlFilter.ts`:

- **The address holds it.** `const [filter, setFilter] =
useUrlFilter(FILTERS)` reads and writes `?filter=`, leaves the default
  (`all`, the first value) out, replaces the history entry and keeps the
  other params, so Back and a reload keep the filter. `{ name }` picks
  another param; `{ clears: ['page'] }` drops a paged list's page when the
  filter changes.
- **No item leads to an empty list, or changes nothing.** `shownFilters(FILTERS,
filter, counts)` hides an item whose count is 0 unless it is the selected
  one, and while All is picked returns nothing when only All would remain or
  when no item would narrow the list: then the page draws no group at all.
- **One recipe per page.** A Workspace list page's ToggleGroup is the
  _kind_, what the item is, the same split as its sections and its picker:
  Tools (Included · Added · Services · Custom), Knowledge (Files · Websites
  · Synced · Wikis), Prompts (Included · Yours · Shared),
  Connectors (Knowledge · Tools, by capability; `?capability=sync` is how
  Add knowledge links to it), sectioned Needs sign-in · Connected ·
  Available, with the status (Any status · Needs sign-in · Connected · Not
  connected) in the FilterSelect. How the items are used or
  their state is the one `components/FilterSelect` beside it, a pill Select
  whose default reads "Any use" or "Any status" without a count (so it never
  echoes the track's All), each option with its count, and with the same
  `shownFilters` rules. Never a second ToggleGroup. Each filter counts with
  the other applied. Both live in the address (`?kind=` and `?usage=`, or
  `?capability=` and `?status=` on Connectors). The
  page's sections (`SectionHeader size="sm"`) carry their whole count across pages.
- **Shared with you is a section.** In Personal, every Workspace list page
  (Agents, Knowledge, Tools, Prompts) ends with a "Shared with you" section
  (`workspace.page.sharedWithYou`): the rows whose `origin` is `shared`
  (`splitByOrigin`, never `ownership` or `type`), each tile naming its owner
  (`CreatorMeta`) and the caller's role (`RoleMeta`). Knowledge has no Shared
  kind: a shared source counts in its content kind. On Agents it is also a nav
  item. A team has none, and hides Shared with you and Discovered in its nav
  (`personalOnly` items): nothing is shared into a team.

A picker filters by the same kinds: `usePickerKindFilter`
(`hooks/usePickerKindFilter.tsx`) gives the xs track to pass as the picker's
`filters`, spanning the picker (`fill="grow"`). It opens on All each time the picker opens and shows only past
`PICKER_FILTER_MIN_ITEMS` (10) rows, about one screen in a 600px picker, and
only when a kind would narrow the list; below that the list fits and a
track would only take room. A page keeps its track at any size.

### ToggleChip (`ui/toggle-chip.tsx`)

A pressed chip in a wrapping "any of N" row (guardrail stages, PII entities,
a custom model's capabilities) is `ToggleChip`: Radix
Toggle, so it sets `aria-pressed`; the tint means on (`secondary`), off is
`ghost-muted`, both pills. `size` `xs` (28px, the default, dense panels) or
`sm` (32px, forms; a leading `Check` on the on chip). Never hand-build it as
`variant={on ? 'secondary' : 'ghost-muted'} shape="pill"`, and never
`role="switch"`. A `locked` chip is on and can't be turned off (an
instance-enforced guardrail floor): full colour, a trailing `Lock`,
`aria-disabled` (not `disabled`, so it stays readable) and the reason in
`title`; never an emoji. `disabled` is for a chip that is really unavailable
(a view-only form) and fades. Picking one of N is a ToggleGroup.

### Separator (`ui/separator.tsx`)

A 1px `bg-border` rule, horizontal or `orientation="vertical"`, decorative
(`role="none"`) unless `decorative={false}`. Pass margins and width only.
Replaces every `<hr>` and every `border-b` or `h-px` div that is only a line.

### Spinner and Skeleton (`ui/spinner.tsx`, `ui/skeleton.tsx`)

`Spinner size="xs | sm | default | lg"` (16, 20, 28, 40px) draws in
`currentColor`, so colour it with a `text-*` token on it or its parent. `xs`
is the icon-sized step: a busy Button, a step's status in a Preview or
research row. Never shrink a larger size with `className="size-*"`, and don't
use lucide `LoaderCircle`/`Loader2` or a hand-drawn SVG as a loader (the
`Loader`, `Loader2` and `LoaderCircle` imports are enforced). `Skeleton` is a pulsing
muted block sized with layout classes; its default radius (`rounded-sm`, 6px)
is the bar radius, so pass none (`rounded-full` for an avatar or switch
stand-in). Bars inside a muted surface (a `Card variant="filled"` tile) take
`surface="muted"` (`bg-muted-foreground/20`), since `bg-muted` would vanish
there. A tile's loading mirror is the same `Card` as the tile (variant,
padding, height) with Skeleton bars laid out like its content; the Card
itself never pulses, only the bars do. A loader inside a panel that is
already on screen (a chart panel whose title shows while its data loads) is
bars only, shaped like the content; the panel is the Card. A loader for an
`Alert` or row box is an `outline sm` Card in a modal with bars inside. Never
put a Skeleton inside an element that pulses itself; the two animations
multiply.

### LoadingState and EmptyState (`ui/loading-state.tsx`, `ui/empty-state.tsx`)

A page, panel or dialog that is still loading shows `LoadingState`, never a
hand-centred `Spinner`. `fill`: `parent` (`h-full`, needs a parent with a
height: the artifact panel, a drawer body), `screen` (`h-dvh`, the app and
admin guards) or `block` (`py-10`, a page section or dialog body with no
height of its own). `label` puts a muted caption under the ring (a long job:
Convert to wiki, Enable GraphRAG); it is also the ring's name. `size` takes
the Spinner sizes (`default` unless set): `sm` inside a picker (the
MultiSelect popover's list), `lg` for a full panel (a remote device's
config). A role guard shows it while it resolves, then redirects
silently: `AdminRoute` at `fill="screen"`, `AgentRouteGuard` at
`fill="parent"` (it renders inside the app shell's scroll column) (see Access and roles). Spinners
inside a control (a busy Button, a picker's `sm` ring) stay `Spinner`.

Nothing to show is `EmptyState`: `size` `default | sm | xs` (128 / 96 / 64px
art, page / panel / popover), `illustration` `no-files | none`, `title`,
`description` (plain `muted-foreground`), `action`. `icon` takes a lucide icon
and draws it muted at 32px in place of the art, for a page the drawing doesn't
fit: the workflow builder's MobileBlocker (`Monitor`) and the 404
(`MapPinOff`). `titleAs` (`p` by default, `h1`, `h2`) changes only the title's
element: a page whose only content is the empty state titles it with `h1`. An empty inline or inside
a card or panel (no runs yet, no members) is `size="sm" illustration="none"`,
and a "no results" line in a picker, popover or dense list `size="xs"
illustration="none"`; never a hand-built muted `<p>`. A page or panel whose fetch failed (see
Where a message lives › Load errors) is
`EmptyState tone="destructive" illustration="none" onRetry`: a red
`CircleAlert`, a red title, `role="alert"`, and `onRetry` draws the Retry
(`t('retry')`, an `outline sm pill` Button at every size, after `action` when
both are set). A failed first load inside a device's activity disclosure
uses a destructive `Alert` with a Try again `AlertAction`. Admin's `LoadError`
is the same EmptyState, so its Retry follows the locale too. Never a bare `text-destructive` paragraph.

### Progress (`ui/progress.tsx`)

`value` 0 to 100, `variant`: `default`, `success`, `warning`,
`destructive`, `info`, `muted` (a share that is neither good nor bad);
`size`: `sm`, `default`. Replaces the
width-percent divs in quota, indexing and guardrail views, and is the track
of Insights' share bars (`settings/insights/ShareBars`: label, Progress, whole
percent, one `sr-only` run per row) and of its Analyzing state.

### Avatar (`ui/avatar.tsx`)

`size`: `none` (image decides, the default), `xs` (28px), `sm` (32px),
`default` (36px), `lg` (40px): Button's names at Button's heights; `xl`
(48px, `rounded-xl` when square) for a connector logo leading a drawer or
wizard header. `shape`: `none`, `circle`, `square`; `variant`: `default`,
`primary` (brand initials on `secondary`), `muted` (a grey
`bg-muted-foreground/15` box with `foreground` initials), `icon` (the icon
tile: `bg-muted` with muted text), `warning` and `destructive` (the icon
tile of a row that waits on the person or failed, in Badge's status tints).
Initials boxes pass the letters as children.

The icon tile leading a row is `<Avatar size="sm" shape="square"
variant="icon"><Icon className="size-4" /></Avatar>` (32px; `xs`, 28px, in
the team switcher), with `variant="warning"` or `"destructive"` for a
status-tinted one (`personRequests/RequestTile` for a request or an
approval). A warning tile keeps the kind's glyph, so it can sit beside a
warning tag; a danger tile shows `CircleAlert` (`TONE_ICONS.destructive`) in
place of the kind's glyph, so its object takes no danger tag (one glyph per
object, see Status marks). Never a hand-built `bg-muted … size-8 rounded-md`
span, nor a tinted one.

### Dropzone (`ui/dropzone.tsx`)

`size`: `default` (tall target, for a step whose whole job is the file: Upload
from device, Import agent, Import API specification), `compact` (one row, a
file field among other fields),
`tile` (a square beside a form's fields, the agent's avatar: 64px and
icon-only on a phone beside the Name field, 88px with a one-word title from
`sm` beside Name and Description; no description). `tileSize="fixed"` keeps
it 64px and icon-only at every width, for a tile in a narrow drawer (the
workflow details sheet), where the breakpoint follows the window rather than
the drawer. `FileUpload size="tile"` fills the tile
with the picked image, or with `currentImage` (the saved one) until then.
Props: `onDrop`, `accept`, `multiple`, `maxFiles`, `maxSize`, `disabled`,
`title`, `description`, `icon`, `error`, `validator` (react-dropzone's
per-file check) and `children`, which replaces the icon, title and
description block. Border and fill follow the drag
state through `data-drag-active` and `data-drag-reject` (the `/5` wash);
it hovers to solid `accent`. Every drop
target renders it, including `components/FileUpload.tsx` (which keeps its
preview and validation logic) and the Import agent / Import API
specification dialogs; don't hand-roll a `border-2 border-dashed` target
around `useDropzone`. Picked files show under it as `ListRows` (name and
size) in an `outline` Card, and rejected files (too large, wrong type) as the
Dropzone's `error`, never dropped silently. A new pick adds to the list (one row
per path), and each row ends with a remove `IconButton variant="ghost-destructive"
size="icon-sm"` (`X`, "Remove {name}"). Upload from device takes folders by drop
(react-dropzone reads them); clicking the target picks files, so the folder
picker is a `link inline` Button "Or choose a whole folder" right under the
target, never a second outline button. The chat composer is the one other
`useDropzone` host: the whole composer is the drop area, with its own
overlay, whose prompt is a Title (see Typography roles).

### Toast (`ui/toast.tsx`)

Feedback the screen itself can't show (uploads, runs, approvals, team
events, a page action's failure) is a toast in the bottom-right stack; a
result inside an open modal is an `Alert` there, since the toast stack
paints under the modal's overlay (see "Where a message lives"). The app has one
`ToastViewport`, mounted in `App.tsx`; it is the live region
(`role="status"`, `aria-live="polite"`) and the fixed stack, so `Toast`
cards carry no role and no toast renders its own rail or positioning. Top
to bottom it holds `TeamNotificationToast`, `PushPermissionToast` (the
"Get notified when it's done?" Web Push prompt) and
`ConversationNotificationToast` (a chat reporting back, with Open), both
from `BackgroundNotifications`, `ConnectionHealthToast` (a
connection that needs reconnecting, with a Reconnect action),
`WaitingToast` (one "Waiting for you" card for everything that waits for
the person in any workspace: requests, tool approvals, questions; each row
names its workspace, and Review switches there), `UploadToast` and
`ActionToast`, and it moves to the
bottom-left while any agent preview drawer is open (workflow or classic).
The stack never covers a composer: `MessageInput` registers its box with
`useAvoidToasts` (`ui/toast-layout.ts`), and when a composer reaches under
the stack's column the stack sits just above it; with room beside the
composer it stays in the corner. It stops short of the header, scrolling
only once its cards would overflow (so their shadow is not clipped
otherwise), and its own box lets clicks through to the page. Below `sm` it
spans the screen and shows only its newest card, the others behind an
"N more" button. A card that closes itself after a while puts the ref from
`useToastShown` (`ui/toast-layout.ts`) on its `Toast` and runs its timer
only while shown, so a folded card never times out unseen. A new toast
component returns only its `Toast` cards and is added to that viewport. A result the screen can't show
dispatches `showActionToast({ variant: 'success' | 'destructive' | 'info' | 'warning', message })`
from `notifications/actionToastSlice.ts`: a chunk saved from the graph
reader's edit drawer, which closes as it saves ("Chunk saved"); a copy from a
reader's ⋯ menu; an admin Force logout; a page action's failure that happens
after its confirm closed (a source file delete). Background work that is
neither is `info` (a website page change still running when the view stops
waiting) or `warning` (one that didn't run and can be tried again). `ActionToast` shows it and
dismisses it after 4.5s, and a new result replaces the previous one. A result
the row shows gets no toast: Admin › Users' grant, revoke, activate and
deactivate show their success in the row's badge. Work that finishes after
the user has moved on has its own card: `UploadToast` follows an upload
through ingest to "Upload completed".

Compose `Toast` > `ToastHeader variant` (`default`, `success`, `warning`,
`destructive`, `info`) with `ToastTitle` and `ToastActions` (collapse and
close as `Button variant="ghost-muted" size="icon-sm"`), then
`ToastContent` (add `scrollable` for long lists) with `ToastItem label meta`
rows (optional `icon` before the label), a `ToastStatus status` circle per
row (`pending`, `success`, `warning`, `destructive`, `info`),
`ToastMessage variant` (`default`, or `destructive` for a failure) for an explanation and `ToastFooter` for action
buttons. `ToastTitle` and the `ToastItem` label truncate to one line; `wrap`
lets a long title (a localised string, a team name) or label (a request's
title) wrap instead. `ToastMessage size` is `xs`
(default, the note under a row) or `sm` (`text-sm leading-4.5`, the whole
body of a notice). A message that is the only content under the header
gets its top padding on its own, and a message right after a `ToastItem`
shares that row's divider. Toasts own their width, radius and shadow; pass
no width or colour to them.

### A clickable card that holds a link

A card that opens something and also holds a link or other controls (a
source card under an answer, with its URL; a tile with a ⋯) is a plain
`relative` container:

- The target is a `<button type="button">` that is a **direct child** of the
  card and covers it with `after:absolute after:inset-0` (the card's radius
  on `after:`). The container draws its focus ring
  (`has-[>button:focus-visible]:ring-3 …ring-ring/50`); a `Card` does it with
  `interactive="within"` (Knowledge's source cards, the agent tiles).
- It comes first in DOM order, so Tab reaches the item before its menu.
- It is named by the title alone: the title is its content (or its
  `aria-label`), and the description stays outside it. A decorative avatar
  beside the title is `alt=""`.
- Every other control, the `ActionMenu` included, sits in a `relative z-10`
  (or `absolute … z-10`) element, so all are real controls, one tab stop each,
  and none sits inside another.

Never put a link inside a `role="button"` or a `<button>`.

### Where a message lives: FormField, Alert or Toast

- A message about one control is `FormField error` (it also turns the
  floating label red).
- A result the user must read before closing the modal (a failed share, a
  failed import, a Test connection result) is an `Alert` in the modal body.
- **Success** shows in the screen itself: the new row, the saved value, the
  closed modal or drawer, "Unsaved changes" going away. It doesn't also
  toast. A success toast is only for a result the screen can't show:
  background work that started, a copy from a menu, a save from a surface
  that has closed or navigated away.
- A failure on a page rather than in a modal, or a fire-and-forget result,
  is a toast (`showActionToast`). A failed confirm is the exception: its
  message stays in the open ConfirmationModal, never also a toast or a page
  Alert (see Modal › Async submits).
- **Load errors.** Every fetch that fills a page or panel has three states:
  loading, error and data. Its `catch` sets an error that renders
  `EmptyState tone="destructive" illustration="none" onRetry` in place of the
  content, never the empty message; resetting a list to `[]` in a `catch` is
  a bug. A 404 on a single item is "not found"; any other failure is the
  error. A failed later page of a feed is the `LoadMoreStatus` error strip
  (see Pagination › Feeds).
- A notice the user must read before acting (an expiring token, a policy that
  forces a setting, models without a price) is an `Alert`. A static note that
  is only informative and should not be announced (a view-only form, an
  explainer) is `Alert variant="info" role="note"`, never a `bg-muted` box.
- Status text of a sentence or more is an `Alert` (its variant draws the
  icon), never a coloured paragraph, with two exceptions. A reason beside a tag is plain muted text
  (`text-muted-foreground text-xs`, no glyph, no `role`), right after the tag or on the line under the name. A
  message in a place too small for an Alert (under the button that failed, in a narrow row or a popover) is
  `InlineMessage` (see Status marks). A long notice about an old run inside a collapsed panel
  is `Alert role="status"`, not `alert`.
- An action's error on a full-page form (saving an agent) is an `Alert
variant="destructive"` above the form, not text in or beside the button.
- A list of errors the user must read on a canvas or page (the workflow's
  publish validation) is a destructive `Alert` floating at `z-20` on an opaque
  `bg-card rounded-xl shadow-md` wrapper that stays until closed; a toast
  would truncate each error to one line and dismiss itself. The workflow's
  stopped-resources warning is the same recipe (`FloatingResourceNotice`): it
  floats only while something is stopped, its X sits inside the Alert (`Alert onClose`), a long
  list scrolls in an inner `scrollbar-overlay max-h-* overflow-y-auto` div,
  and it steps aside while the publish errors show; once closed a chip
  reopens it.
- A switch moves at once and flips back when the server refuses, with a
  destructive toast (an Alert inside a modal). A delete removes its row only
  after the server confirms; a 403 shows `errors.forbidden`.

### Access and roles

Agents, sources, tools and prompts come to the UI with `access` and
`allowed_actions`. Gate every control with `can(item, action)`
(`utils/accessUtils`; `canAgent` in `agents/agentAccess.ts` for agents, which
also refuses the Monitoring pages (`view_logs`: Analytics, Insights, Logs),
Schedules and Pin on a draft), never on `ownership`,
`team_access` or the user id.

- An action the role doesn't allow is not rendered. A menu builds its
  options from `can()`, and a ⋯ with no options is not drawn; a footer or
  row left empty goes, with its `Separator`. Never a disabled Save or a
  disabled menu item for a role. One exception: the share dialog keeps its
  Create, `disabled`, under the info note that says who may share, because
  the rest of the dialog (the chat's links, Revoke) still works for its owner.
- A control stays visible but `disabled` only when it shows state the caller
  should still see (a switch's on/off, a policy's value). Then the reason is
  on screen (an Alert or a FormField `hint`), never a bare grey control. A
  control that can't apply to the caller at all (a tool's "In my chats" when
  the grant doesn't allow it in their chats) is hidden, not disabled.
- A view-only form opens with the same fields and `ViewOnlyNotice`
  (`components/ViewOnlyNotice`: an info note, `Alert variant="info"
role="note"`, with `common.viewOnlyNotice`) as its first child. Where only part of an editable
  form is locked (a tool's credentials when the owner turned off "Editors can
  change credentials", or when the tool runs on the owner's connection, whose
  secret only the owner changes), the same notice passes its own `message`. There is no Save; Cancel becomes a lone Close.
  Fields are `disabled` (a group: `<fieldset disabled className="min-w-0">`);
  long text the user reads or copies (a prompt, a chunk) is `readOnly`, so it
  keeps full contrast and scrolls. Titles and menu items swap Edit and
  `Pencil` for View and `Eye`.
- Source views follow the same rule: every write (Add file, Add pages, Sync now,
  Add chunk, Edit, Delete) shows only with `can(source, 'edit')`; reading, copying and
  paging stay.
- A page the role can't open is refused twice: its tabs and section items
  are filtered by the same action (`AgentPageHeader`, `navigation/sections`),
  and its route is wrapped in a guard (`AgentRouteGuard`) that redirects to
  the list as a deep-link fallback, with `LoadingState` while it resolves.

### Alert (`ui/alert.tsx`)

Inline notice inside a form, modal or panel (see above). It is never a
hand-rolled `rounded-lg bg-<role>/10` box.
`variant` is required: `success`, `warning`, `info`, `destructive`. There is
no quiet default; a note is `info` with `role="note"`. 14px
corners (`rounded-xl`), like a popover. Every variant is the same
shape: `border-<role>/50 bg-<role>/10 text-<role>`. Children are
`AlertTitle` and `AlertDescription`; `AlertAction` is the fix link at the
end of the description (below).

The variant draws its icon: destructive `CircleAlert`, warning
`TriangleAlert`, success `CircleCheck`, info `Info`. Never pass an icon child, and no per-site overrides: a lock, a
shield or a mail glyph on one notice is not a reason. `icon={null}` drops it
where the body is itself the message (a `CodeBlock` error body:
TraceSpanDetails). The icon has its own 16px column in the text colour and
sits centred on the text block, beside a single line, a wrapped paragraph or
a title with its description.

A static note is `variant="info" role="note"` (see Where a message lives);
`bg-muted` wells are for assets, not notes.

An action that fixes what the Alert says (Try again, Reconnect, Start over,
Open Access details, Add to Knowledge) is a link in the Alert's own colour
at the end of its text: `AlertAction` (a `Button variant="link" size="text"
tone="current"`, `type="button"`) after the last sentence in the
description's `<p>` ("… Nothing in the form changed. Try again"), with
`asChild` around a router `<Link>` or an `<a>` when it navigates and
`loading` while it runs. `AlertDescription` underlines
it at rest, not only on hover: in the text's own colour, the underline is all
that marks it as a link. Never a framed Button inside an Alert: actions on a
status box follow Button › On a tinted surface.
A way past the problem that isn't a fix (the drafter's "Continue: <step>"
during a guided build) goes under the Alert, as its own `flex flex-wrap
gap-2` row with its own variant.

Every variant is `role="alert"` except `success`, which is `role="status"` so a confirmation
is announced politely; pass `role` only to override that. `onClose` adds a
ghost `icon-sm` X in the top-right corner (named `close`) and pads the text
`pr-10` clear of it: the floating canvas notices (publish errors, stopped
resources); never hand-place a close button in an Alert. Replaces the hand-rolled
`rounded-lg border bg-amber-50 text-amber-800` boxes.

A failed chat answer and the rows in an answer's step column are chat recipes:
see PATTERNS.md › Chat answer column.

### Status marks (`ui/status-mark.tsx`, `ui/status-level.ts`, `ui/inline-message.tsx`)

**A status is said once per object.** It has three parts, and each sits in one place:

- **Signal:** the level's colour and glyph. It sits in one place: the leading icon or tile, or the tag.
- **Word:** the state's name, one to three words (Paused, Indexing failed).
- **Reason:** the sentence: why, since when, what to do. Next to a signal it is plain muted text
  (`text-muted-foreground text-xs`): no colour, no glyph of its own, no `role`.

A site names a level and a word; the parts draw the colour and the glyph. `StatusTag`, `StatusMark` and
`StatusGlyph` (`ui/status-mark.tsx`), `InlineMessage`, Alert and Avatar's `warning` and `destructive` tiles all
read `ui/status-level.ts` (`STATUS_LEVELS`, `TONE_ICONS`, `TONE_TEXT`), so a row's icon, its tag and its page
Alert always match. No site writes `text-warning` or imports `TriangleAlert` for a status.

#### Which form: three questions

1. **Is there a thing on screen that this is the state of?** No (an action failed, a call returned an error,
   something is true of the whole surface): it is a message, so an Alert (see Where a message lives). Yes: the
   thing carries it; go on.
2. **Is the word already on screen** (the group heading, the column header, the row's own title)? Yes: the icon
   alone (a tinted tile, a status glyph, a mark). No: a tag. No room for a tag (a tree item, a chip): the icon,
   with the word in the hint.
3. **Would the reader do something different after reading the reason** (reconnect, switch model, ask an
   admin, expect a different answer)? Yes: it is visible, as plain muted text right after the tag or on the line
   under the name. No (a raw error, an id, since when, a count, or nothing can be done): it goes in the hint.
   One exception: that a file's preview can differ from the file. It is true of every Word, Excel and PowerPoint
   file and rarely matters, so a sentence on each would only be read once. It is an info `StatusMark` after the
   kind in the panel's header, with the sentence and what to do (download the file) in its hint.

Never:

- A tag and a coloured sentence for the same fact in one row, tile or card.
- The level's glyph twice in one row, tile or card.
- A boxed Alert inside a row or card that already carries a tag.
- A hint as the only place for a reason that passes question 3.
- A stack of messages. Several on one surface are one Alert with a list.

On an object's own page or drawer, its status tag and an Alert of the same level both carry the glyph. The tag
names the state; the Alert explains why or what to do next.

| Form            | Says                              | When                                                                                                                                                      |
| --------------- | --------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Nothing         |                                   | the normal state of a list that exists for something else (a tool call that worked, a fetched file, a device online in a tool picker)                     |
| Icon only       | signal                            | the word is on screen already, or there is no room for a tag (a tree item, a chip)                                                                        |
| Tag             | signal + word                     | the default for a named thing: a table's Status column, a tile's pill row, after an opened object's title, the line under a row's name                    |
| Tag + reason    | + a plain sentence                | the reason passes question 3                                                                                                                              |
| Hint            | detail                            | the reason fails question 3. Opens on hover, focus and tap                                                                                                |
| Alert           | signal + sentence + fix link      | a message (question 1 is no), and the top of a thing's own opened page or drawer                                                                          |
| `InlineMessage` | glyph + coloured sentence, no box | a message in a place too small for an Alert: under the button that failed, in a row or a popover. Only where no tag or tinted icon sits on the same thing |

#### Levels

One level gives one colour and one glyph.

| Level      | Icon (glyph, mark, tile)                                                                                         | Tag                     | Sentence                                                               | For                                                                                                                                                                                                                                                                                 |
| ---------- | ---------------------------------------------------------------------------------------------------------------- | ----------------------- | ---------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `danger`   | `CircleAlert`, destructive; a tile is `Avatar variant="destructive"` with `CircleAlert`                          | `destructive` tag       | `Alert variant="destructive"`, or `InlineMessage`                      | failed, timed out, couldn't index, paused itself after failures, blocked from use (a deactivated user, a control that is on but can't run), not evaluated                                                                                                                           |
| `warning`  | `TriangleAlert`, warning; a tile is `Avatar variant="warning"` and keeps the kind's glyph                        | `warning` tag           | `Alert variant="warning"`, or `InlineMessage`                          | needs you (an approval, a question, reconnect, waiting for sign-in), degraded (couldn't fetch 5+ times, partly indexed, OCR skipped), missed (a skipped run, an expired request, overdue), paused for an account or payer reason, an unknown outcome (`lost`, shown as Interrupted) |
| `progress` | `Spinner size="xs"`, muted                                                                                       | `info` tag, pulsing dot | none: progress is not a notice (`LoadingState label`)                  | running, indexing, building graph, pending, waiting on someone else                                                                                                                                                                                                                 |
| `info`     | `Info`, info                                                                                                     | `info` tag              | `Alert variant="info"` (`role="note"` when static), or `InlineMessage` | worth knowing, nothing to do yet: a fetch that failed 1–4 times                                                                                                                                                                                                                     |
| `success`  | `CircleCheck`, success                                                                                           | `success` tag           | `Alert variant="success"`                                              | done, healthy: only where a list mixes states and success is not the default (run steps, a test result, connections)                                                                                                                                                                |
| `neutral`  | a grey tag, a muted tile or a muted word; the muted `Circle` ring in a status column. `StatusMark` draws nothing | `neutral` tag, no icon  | `Alert variant="info" role="note"`                                     | a person's choice, no problem: paused by you, cancelled, skipped by choice, draft, disconnected, offline                                                                                                                                                                            |

Level calls:

- **Who acts decides.** Waiting for you is warning; waiting on someone else is progress. "Waiting for sign-in" on
  a connection waits for you, so it is warning.
- **A known failure is danger; an unknown outcome is warning.** A background job's `lost` status, shown as
  Interrupted, may or may not have finished, so it is warning.
- **Blocked from use is danger:** a deactivated user, a guardrail control that is on but can't run.
- **The system working is not a status.** Guardrail Block, Redact and Flag, and the audit's Triggered and
  Dispatched, are kinds: plain coloured Badges with no glyph. Only Not evaluated is a status, and it is danger.
- **Paused:** by a person is neutral; paused itself after failures is danger ("Paused after 3 failures"); paused
  for an account or payer reason is warning. A monitor paused by its own budget is warning, and any other pause the
  monitor made itself is danger.
- **Skipped:** neutral when chosen (an overlap, paused by you); warning when missed or when the payer can't pay.
- **An expired request is warning**, in every place it shows: its tag, its Alert and its History row.
- **Indexing, Building graph, Pending and Running are progress.**
- **Success is drawn only where a list mixes states** and success is not the default: run steps yes, chat tool
  calls no.

#### The parts

- **`<StatusTag level label hint? focusable? />`**: the tag. A Badge of the level's variant with the level's glyph
  and the word; progress is an info tag with a pulsing dot, neutral a grey tag with no glyph. It carries
  `data-status-level`, which tests select on. With a `hint` it is a Tooltip trigger holding the detail (a raw
  provider error, a tile's pause sentence): a tab stop with the focus ring that opens on hover, focus and tap.
  Without a `hint` it is not a trigger and has no tab stop. Inside a picker item or a row that is itself a button,
  pass `focusable={false}`: the hint then opens on hover only and a tap belongs to the row. That is fine only
  because such a hint fails question 3 and the opened object says the same; never add a second tap target. The
  word truncates inside the tag instead of pushing the row; the site may cap it with a `max-w-*` (Now keeps
  `max-w-56`).
- **`<StatusMark level label hint? focusable? side? />`**: the icon form. A 16px glyph in a Tooltip trigger, named by its
  word (`label`); the tooltip is `hint`, the word plus the detail (since when, the last error). Use it where there
  is no room for a tag (a tree item, a chip, a navigator item: after the name, `shrink-0`, so a cut-off name never
  hides it) and in a status column for a step that has a hint. Focusable by default, and its click stays on it, so
  it never opens the row it sits in. Inside a list that is one tab stop itself (a cmdk navigator) or a row that is
  a button, pass `focusable={false}`. In a header, `side="bottom"`. It draws nothing for neutral. One mark per row: a row in several states shows
  the worst (`worstStatus`: danger, warning, progress, info), and its hint names the others.
- **`<StatusGlyph level label />`**: the glyph alone, with no tooltip and no tab stop: a 16px box, `role="img"`,
  named by `label`. Danger, warning, info and success draw their `TONE_ICONS` glyph in its colour, progress the
  muted xs `Spinner`, neutral a muted lucide `Circle` ring (a status column can't have a hole).
- **`<InlineMessage level>`** (`danger`, `warning` or `info`; `ui/inline-message.tsx`): a message in a place too
  small for an Alert, such as under the button that failed, in a narrow row or in a popover. The level's glyph,
  then the sentence in the level's colour, `text-xs`, no box, `role="alert"` (each one appears after a click).
  `className` is for layout only (`basis-full`). Only where no tag and no tinted icon sits on the same thing: it is
  the one coloured sentence in the app. A field's own error stays `FormField error`; a field error is not a status.
- **A tile** takes the level through `Avatar variant="warning"` or `"destructive"` (see Avatar).
- **One map per family of states.** Schedule and run statuses (`agents/schedules/scheduleStatusLevel.ts`),
  connection states, ingest states (`IngestBadge`) and monitor statuses each have one function from state to level
  and word, and its component is the only place that turns the state into a tag, so a state can't be grey on one
  screen and amber on the next. A new site reads its family's map. A state with no family takes its level as a
  literal at the site.

#### Where it goes: position and tint

- **Colour at the leading edge, the word in text, each said once.** The word can be read without hovering: in a
  tag, a column, the detail line or the group heading. A hint only adds detail; it holds the only word just where
  there is no room for a tag (a tree item, a chip).
- **The leading icon takes the level, by kind of item.** A tile takes the tint: warning keeps the kind's glyph,
  danger shows `CircleAlert` (`TONE_ICONS.destructive`, never imported at the site), progress the xs `Spinner`. So
  a warning tile can sit beside a warning tag, but an object whose tile or leading glyph is danger takes no danger
  tag. An event row (a tool call, a run step, a log line) swaps its icon for the level glyph. A named thing in a list or a
  picker keeps its own icon, which is how you find it, and takes a tag. A kind icon in a card header stays the
  kind; the card's tag carries the level.
- **Where the tag goes.** A table: in its Status column. A tile: in its pill row, which wraps, so the tag never
  spills out or cuts the name. An opened object (a header, a drawer, a chat card): after the title, and it always
  names its state, both sides of a pair (Published and Draft; Active and Inactive). A narrow row or a row with no
  icon: leading the line under the name (`MultiSelectPopoverItem.status` in a picker, `OptionCard.status` on a
  picker tile). A tag never hides on a phone: where it doesn't fit beside the title, it drops under the meta line.
- **The opened object says the rest.** A tile or a row says the state as a tag, with its sentence as the tag's
  hint; the object's own page or drawer puts the same tag in its header and the sentence in an Alert of the same
  level at the top.
- **Groups say the count; grouped lists don't repeat it.** A group (a run's header, a turn's Tools header) shows
  its worst child's glyph (`worstStatus`) and the count in words, muted ("2 failed"); where there is no room (a
  folder in the file tree) the count is the mark's hint. In a list grouped by state (Needs you, Running, Paused) a
  row takes its state from the heading; only a row that differs gets a tag.
- **Tint the whole object only for danger.** A bounded object that is itself broken (an attachment chip, a step
  card, a guardrail control card) takes Alert's destructive classes, and the text inside is plain. Success,
  progress, neutral and warning never tint a whole object.
- **Neutral is drawn:** a grey tag, a muted tile or a muted word. A list may leave out its normal state only when
  it exists for something else (a tool call that worked, a fetched file, a device that is online in a tool
  picker). Where the state is why the list exists (connections, devices, schedules, monitors), every state is
  drawn, the good one included.
- **Keep what already passes.** A site that meets these rules keeps its form, and a wrong level is fixed in the
  form the site already has. A site that fails a rule moves to it.

#### Status columns: step timelines and logs

A list where every step has a state (a workflow run's steps, the research plan, the workflow Preview, an
imported agent's plan) gets an aligned leading status column: a `size-4` slot before the kind icon, holding
`StatusMark focusable={false}` when the step has a hint (its error, the retry line) and `StatusGlyph` otherwise. A
neutral step always takes `StatusGlyph`, hint or not, since `StatusMark` draws nothing for neutral: its reason
("Stopped by you") goes in the step's detail line. A step timeline fills every slot, with the muted ring for neutral
(not started, stopped, cancelled). The column carries the colour, so any word in the line is muted. Every slot's
glyph is named by its state word, so the line needs no status word, and a failed step's error is a plain line. Only
the failed step's card or row is tinted.

Logs are scanned the same way, top to bottom for what went wrong, so a log line gets the same column right after
its chevron. A log is not a timeline: a normal line leaves its slot empty. The row is a button, so its mark is
`focusable={false}`, and it is named by the status word in its line.

Chat tool calls are events, not a timeline: a failed call's kind icon becomes the danger glyph and a running one
the muted xs `Spinner`; a call that worked keeps its kind icon. A tool step keeps its lower-case word ("failed",
"not run") muted after the label: a call that was not run keeps its kind icon, so the word is its only signal.

#### Not statuses

- **Kinds.** Added by hand, Graph, a source's provider: a leading icon, a `MetaItem` or a Badge (see Badge), never
  a status glyph. Request, Approval and Question pills are `neutral`: the tile beside them is the signal.
- **Nav dots stay.** A dot means "something in here needs you" and points elsewhere: sidebar chats
  (`ConversationMark`), the Activity row, the Connectors nav, the team switcher. Their colours follow the levels.
  Unread (primary) and watching (a ring) are not statuses and keep their own marks.
- **Metrics.** Stat tiles (`StatCard valueTone`, the Activity "Failed" tile, Next run) colour a figure; they are
  not status sites. Calendar events take their look from `activity/calendar/layout.ts`.

The file tree (`components/tree/FetchMarks.tsx`) is the reference for the icon form: couldn't fetch is a
`warning` mark, retrying an `info` one.

### Breadcrumb (`ui/breadcrumb.tsx`)

Pages pass nothing to the breadcrumb parts; the primitive does the layout.
`BreadcrumbList` stays on one line (`flex-nowrap`), every crumb gives way
(`min-w-0`) except the first, which stays whole (`shrink-0`), a
`BreadcrumbLink` truncates at `16ch`, and `BreadcrumbPage`, the current crumb,
at `32ch`, with a `title` set from string children. No trail wraps, a
folder's included (see Folders). `BreadcrumbPage`
carries the link's focus ring: after a crumb step, PathHeader moves focus to
the new current crumb (`tabIndex={-1}`) so keyboard focus never drops to the
page. A crumb that runs a handler instead of navigating is `BreadcrumbLink
asChild` around a `<button type="button">`; the link carries the focus ring
and the cap. A parent with no handler is a plain `<span>` with `max-w-[16ch]
truncate` and a `title` (PathHeader's; it isn't a BreadcrumbLink, so it sets
the cap by hand), never a disabled button, and the current crumb is never a
disabled button either. The header of every source view is
`components/tree/PathHeader` (see PATTERNS.md › Source views); don't hand-roll a
`/`-separated path.

### Folders (`components/folders/`)

Agents, Knowledge, Tools and Prompts share one folder tree per workspace (the
caller's own in Personal, the team's in a team), three levels deep, one set of
parts. A folder holds every kind (`ItemKind`); each page lists the folders whose
subtree holds its kind plus empty ones (`folderShowsOn`), and the Move dialogs
show the whole tree. A page never hand-draws a folder.

- **Tile**: `FolderTile` (`folder`, `kind` `agent | source | tool | prompt`,
  `onOpen`, `menuOptions`, `alsoLinks`), a compact `filled` Card at `default`
  padding: the 24px muted `Folder` icon, the name on one line (`truncate`, its
  `title`), and a count line in `CardFooter` counted on the server, so a search
  doesn't change it: the page's kind first, then what else the folder holds
  ("6 prompts · also 2 agents, 3 tools", "3 sources · 1 folder", "Empty";
  `folderCountLine`). Each "also" kind is a text-coloured link to the same
  folder on its page (`folderPagePath`). A source folder agents read adds
  `UsedByAgents` to that line. The name is a stretched
  button that is the Card's direct child (see A clickable card that holds a
  link); the ⋯ is `ActionMenu size="row"`. Folder tiles lead the item tiles,
  in their own grid with the same columns. A search that lists folders from
  several levels passes `parentName`, which leads the line ("In Carriers ·
  4 sources").
- **Menu**: `useFolderMenu(kind)` gives every folder's ⋯ (Rename, Move to
  folder, Move to team… / Move to Personal…, then Delete after a rule) and
  draws its dialogs once per page. The tile and the crumb row use the same
  items. Below Editor in a team the folder edits are left out, and New folder
  (`NewFolderButton`) isn't drawn. A delete that renamed child folders says so
  in a success toast.
- **Inside a folder**: `FolderCrumbRow` (`kind`) replaces the section heading:
  `My agents › Customer-facing` (`Knowledge › Carriers`, `Prompts › Intake`;
  `Agents` in a team) on one line (parents truncate, the root stays whole),
  the count line under it as the byline, "Also in this folder" with an
  `outline sm pill` link per other kind it holds (the same folder on that
  page), the page's buttons on the right and the folder's ⋯
  (`ActionMenu size="toolbar"`) last on the row. On a phone the ⋯ stays at the
  end of the crumb line and the buttons take their own row under the count
  line. Nothing from outside the
  folder renders (no other sections), the page search says "Search in
  <folder>…" and covers the folder and its subfolders, and an empty folder is
  `EmptyState size="sm" icon={FolderOpen}` ("This folder is empty", a hint that
  names the item's ⋯, and the page's create action, which files into the
  folder).
- **Knowledge** (`settings/Sources.tsx`): the root is Needs attention (every
  folder's sources), then Folders (the top level, page 1 only, never paged),
  then Sources, the sources in no folder; with no folders it keeps the one
  "All knowledge" grid. Inside a folder the crumb row stands where the intro
  was, above the toolbar, which keeps New folder · Add knowledge beside the
  search (Add knowledge files into the folder); then Folders and Sources. The
  kind track and usage count what the place holds (the root: everything). A
  source opened in a folder reads `Knowledge › Carriers › source` through
  `SourceFolderTrail` (PathHeader puts it after the root crumb): a folder
  crumb returns to the folder, Knowledge to the root. Inside a folder,
  nothing found offers "Search all knowledge", the same search at the root.
- **URL**: `useFolderParam(kind)` keeps the open folder in `?folder=`; the trail
  comes from the folder list's `parent_id` chain, so a link to a nested folder
  shows every parent. An unknown id returns to the root with a destructive
  toast; a folder deleted here steps up to its parent silently.
- **Search** at the root is flat: folders whose name matches first (any
  depth), then every matching item wherever it is filed, each tile naming its
  folder trail in a `Folder` `MetaItem`. Inside a folder the trail starts
  below the open folder, and an item right in it names none. On Knowledge a
  kind or usage filter is flat the same way, and a Needs attention tile
  names its folder too.
- **Create and rename**: `FolderNameModal` (`Modal sm`, one labelled field,
  pending submit, closes only once the server saved it; `folder_name_taken`,
  `folder_too_deep` and a failed request stay under the field). New folder is
  `NewFolderButton`, an outline button with `FolderPlus`. It keeps its
  accessible name and tooltip when only the icon fits. At the third level
  it is disabled and the tooltip explains the depth limit.
- **Move**: `MoveToFolderModal` (`kind`, `subject` items or a folder) is the
  one Move to folder dialog: `Move "<name>"`, a `CommandInput variant="field"`
  search over every level of the whole tree (a match shows its trail), the
  root ("My agents" / "Knowledge" / "Tools" / "Prompts", no folder) as the
  first row, folder rows with their count and
  a chevron into subfolders, the current place a disabled row with a neutral
  Current Badge, targets a folder move would push past three levels disabled
  as Too deep (a folder's own subtree isn't listed), New folder (ghost, with
  `FolderPlus`) first in the footer, and a failure as an Alert in the body.
  Move to folder sits in an item's ⋯ for anything the caller can see
  (`move_folder`), before the rule and Delete.
- **Delete** confirms with what moves where, never a loss: `Delete
"<name>"?` / "Its 2 agents and 1 folder move to My agents. Nothing is
  deleted.", submit "Delete folder"; for a source folder agents read, a warning
  Alert names them ("2 agents use this folder and will lose its sources: A, B.").
- **Pickers** (`useKnowledgeFolderPicker`, the chat composer, the agent
  builder, a workflow agent node): a folder picks whole and stays live (what
  is filed in it later reaches the agent). Its row is the control like any
  row (folder icon, count line, a tri-state box: none, some "1 of 2 picked",
  all "7 sources · new sources included"); its chevron, an `IconButton`
  after the box off the tab order (ArrowRight opens the highlighted row,
  ArrowLeft with an empty search goes back), opens it. The root groups
  Selected · Folders · Sources · Shared with team (a picked source filed
  deeper shows only in Selected, `pinnedOnly`, its line led by its trail).
  Inside a folder `PickerFolderCrumb` (back, `Knowledge › Carriers`) sits
  under the search, "All of <folder>" leads, then In this folder; inside a
  picked folder every row is checked and fixed, "Included with <folder>"
  (`CommandItem muted`: disabled but not faded). A search or a kind filter is
  flat (matching folders first, no chevrons; the picker filters, cmdk
  doesn't). Picking a folder replaces the picks inside it. A builder field
  counts a folder once ("2 selected"), reads a lone folder as its icon and
  name (the composer pill too), and says what the folders bring in its hint;
  a stopped or deleted folder says so there and keeps a remove-only row.
- **State**: one Redux copy of the workspace's tree (`folders.tree`,
  `loadFolders`, `useFolderTree`), reset on a workspace switch, an answer from
  the old workspace dropped; every change reloads it, so counts stay the
  server's. A failed load is `EmptyState tone="destructive"` with Retry where
  the folders would be, never an empty list. Requests go through
  `useFolderActions(kind)`, whose errors carry the server's code
  (`folderErrorMessage` maps it, the team filing refusals included). Move to
  folder shows in an item's ⋯ only when `canMoveToFolder(item, isTeam)`: a
  team's folders hold only its own items, a personal one never a team's.

### ListRow and DescriptionList (`ui/list-row.tsx`, `ui/description-list.tsx`)

An identity row (avatar or icon square, a truncating title, one muted meta
line, a trailing control) is `ListRow` inside `ListRows` (`divide-y
divide-border`, no box of its own; wrap it in `Card padding="none"` or a
bordered list for one). Rows are `px-4 py-3`, the title `text-sm
font-medium`. A string `title` or `description` sets its own `title=` for the cut-off
value; for a node, put `title` on the node. `interactive` (with `asChild`
around a `<Link>` or `<button>`) hovers to `bg-accent` and draws an inset
focus ring. `selected` marks the row whose detail is open in a drawer beside
the list (a team's shared resources) and the chosen row in a single-pick list
(a repository in the connect wizard): the `bg-secondary` fill of a selected
TableRow (see Table), kept on hover, with `aria-current`, but the row's text
keeps its own colours (a foreground title, a muted meta line). A row you select that
also holds a ⋯ (a connection's accounts) can't be one `<button>`: it is
`ListRow interactive selected asChild` around a `relative` box whose title is
a stretched `<button data-account-select>` (`after:absolute after:inset-0`),
the box drawing that button's inset focus ring
(`has-[[data-account-select]:focus-visible]:ring-3 …ring-ring/50 ring-inset`),
and the ⋯ in a `relative z-10` trailing group. An icon square in
`leading` is the Avatar icon tile (see Avatar).
In a narrow side panel (the graph node panel's relationships) rows are
`size="sm"`: `px-2 py-1.5`, `gap-2.5`, `rounded-md` and top-aligned so a small
leading mark (a `GraphTypeDot` with `mt-1.5`) sits on the title line. They go
in a plain `<ul className="-mx-2">`, not `ListRows` (no divide rules), and
are `interactive asChild` around a `<button>` like the others.
Rows that sit straight on the page with no box around them (the empty chat's
suggestions, `HeroSuggestions`) are `size="md"`: `px-3 py-2.5`, `gap-3` and
`rounded-xl`, so the hover fill reads as a rounded row rather than a strip. They
go in a plain `<ul>` too, with no divide rules. Their text is the point of
the row (a question to send), so they are `wrap`: the title and its
description wrap instead of truncating, top-aligned, with no `title` tooltip, and the icons take `mt-0.5`
to sit on the first line. Each ends in a muted arrow shown on hover and focus
(`group/row`, as StepGroup does) and always on a touch screen
(`pointer-coarse:opacity-100`): `ArrowUp` (the composer's send glyph) on a row
that sends, `ArrowRight` on one that opens a page. Both keep the foreground
title: `text-link` is for text links, not for a row that navigates. The hero
holds room for its most rows (`min-h-40`, four rows, filled from the bottom),
so the logo and model picker above don't move as rows come and go.

Key/value rows are `DescriptionList` + `DescriptionItem`, never a hand-rolled
`flex` of label and value. `layout="columns"` (default) is an 8rem label
column beside the values (drawers, detail panels); `layout="justified"`
right-aligns the values (a phone card; `columns={2}` for a stats dialog).
`size` `sm | xs`; `mono` on an item for ids and URLs. Values wrap
(`break-words`), they never run past the column.

### Pagination (`ui/pagination.tsx`)

The pager under a table, tile grid or list. It takes `page`, `pageSize` and
`total` and derives the rest: a range summary on the left ("1–12 of 86
sources": pass `rangeLabel` with the list's plural key and `pageRangeParams`,
else the noun-free `pagination.range`), then Previous, five numbered slots
(`pageSlots`: first, last and current page, an ellipsis always hiding two
pages or more: `1 2 3 … 8`, `1 … 4 … 8`, `1 … 6 7 8`) and Next, all 32
pills. The current page is the `outline` button, the others `ghost`.
`onPageSizeChange` adds the "Per page" select (`pageSizeLabel` renames it,
e.g. "Rows per page" on a real table); tile grids keep multiples of 12
(`[12, 24, 48]`, the default) so a
full page fills 1, 2, 3 or 4 columns. The pager is an `@container`: under
36rem of its own width (a phone, a side panel) it shows the short range and
`‹ 2 / 8 ›` instead, without the size select. Render it unconditionally once
the list has loaded; it draws nothing while every item fits on the smallest
page. With a size select it stays while the total exceeds the smallest
option, not the current page size, so picking a bigger size never hides the
way back (page buttons off). Keep a routed list's page in the URL
(`usePageParam`, replaces the history entry) and a chosen size on the device
(`usePageSize`, `DocsGPTPageSize:<list>`); a new search or filter starts on
page 1, and a page the server clamped is followed. Don't hand-roll a
Previous / Next row.

Pick the pattern by the list: a grid or table you browse or search pages;
a newest-first feed (logs, run history, guardrail decisions, a device's
audit, the conversations sidebar) loads older items as it scrolls, never
page numbers (see Feeds below); a usually short
list that is loaded in full (tools, custom models, teams, a team's shared
resources) pages client-side at `SHORT_LIST_PAGE_SIZE` (48, no size select,
`useClientPage`), a safety net that never splits a normal list; a fixed
catalog (connectors) and a table of a few rows (access tokens) have no pager;
a sectioned gallery caps each section at two full rows (`useGridColumns`)
and links "Show all N" (a `link inline` Button) beside the title to the section's own page, which
shows everything at 48 per page. Sources opens at 24 per page on desktop and
12 below it.

**Feeds.** `useLoadMore` (items in the component) or `useScrollSentinel`
(items in Redux, where SSE merges new rows) watches a 1px sentinel after the
last item, so loading follows whatever already scrolls and never adds a
scroller: in a Modal, Sheet or SidePanel the body is still the one scroller,
and the sidebar's chats load inside the sidebar column. Only a feed on a page
gets its own cap: an inner `scrollbar-overlay max-h-[45svh] overflow-y-auto`
div inside the frame (the run log's schedule card, the guardrail table's
frame, a device's audit list), never on the Card. Under it, outside the
scroller, `LoadMoreStatus` (`divider` under a flush table) says "Loading
older…", "Nothing older" or offers Retry (an `outline sm` pill; `loadingLabel` / `doneLabel` for a
list that isn't newest-first: "Loading more…"); it keeps one row's height and so
keeps the scrollbar clear of the rounded corner. A feed shorter than one page
draws no strip. The end is a page shorter than requested, so no count is
needed. A first load shows `LoadingState`, and a failed one follows Where a
message lives › Load errors.

Counts and numbers in the UI format on the app language: `formatCount` (`utils/dateTimeUtils`, `Intl` on `intlLocale()`), never
`toLocaleString()` or a raw `{{count}}`; plural keys get the number as `count`
and the formatted text as `formatted` (`{{formatted}} members`), a key with no
plural passes only `formatted`, and a count is never baked into the key name
(`memberCountOne`). `jp` and `zhTW` aren't language tags i18next knows, so it
plurals them by English rules: every plural key there has an `_one` form too
(the same text as `_other`), or a count of 1 falls back to English. Two exceptions may use
`abbreviateCount` (`components/chunkUtils`, `Intl` compact notation: "12K",
"12 тыс.", "1.2万"; grouped digits where the language has no short form): a
headline total that can reach tens of thousands (the chunk count in the Chunks
byline and embedded toolbar), and a token total or token limit of a source in
its status, pause and size-refusal lines ("about 22M tokens, limit 20M"),
which run to millions and are worded as the server words the same message.
Every other count in tables, pagers and inline text uses `formatCount`, the
file counts in those same lines included. Lists of names join with
`Intl.ListFormat`, never a hard-coded `', '`.

**Counts.** A count beside a label is the `count` prop of `SectionHeader` or
`ToggleGroupItem`: muted, normal weight, `tabular-nums`, never set in caps
(on an eyebrow too) and muted on the selected item too. A number is
formatted by the component; text is allowed ("2 of 5 allowed"). Never bake
`· N` or a number into a title string.

Dates and missing values go through the same file. Absolute dates are
`formatDate`, `formatDateOnly` or `formatDateTime`, en-GB (DD/MM/YYYY,
24-hour) in every language by decision; "a date or nothing" is
`formatTimestamp`, never a local wrapper. A time of day on its own ("09:30")
is `formatClock`, 24-hour, never a local copy. A heading that spells out a
month or a weekday ("Monday 12 October", a calendar's "12 – 18 October 2026")
is in the reader's language through `headingLocale()`, which is `intlLocale()`
except English, which stays en-GB (day before month); never pass
`intlLocale('en')` to such a heading, it gives US order. The one exception to
en-GB is `formatDeadline`: an expiry someone has to act before (an approval
link, a monitor's end) is in the browser's own locale and clock with the zone
named, so it may read "9:44 AM GMT+2" beside 24-hour times. "Last …" and "next run" are
`formatRelative` (in the app language; `dateAfterDays` switches to the date
past a cut-off, `future` words a coming time as "in …"), never a hand-rolled
"5m / 3h". A missing value (a date, a count, an id) is `EMPTY_VALUE` (`—`),
never `-` or blank. A formatted date passed into `t()` is interpolated user
text (see Rules in one paragraph).

### Grids

Three recipes, no component. Tiles (sources, tools, custom models, agents):
`grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4`; tiles
take the column width, never a fixed `w-[300px]`. Team cards stop at three
columns (`lg:grid-cols-3`): their header row holds an initial, the name, a
role badge and a chevron. Stat rows: `grid grid-cols-2 gap-4 md:grid-cols-4`
(five tiles: `md:grid-cols-3 lg:grid-cols-5`; a dialog: `grid-cols-3`). Text
tiles whose body is the content (chunks) follow their container, since the
same list renders beside the source navigator: `grid grid-cols-1 gap-4
sm:grid-cols-[repeat(auto-fit,minmax(min(400px,100%),1fr))]`. A
grid inside a Modal keeps its own column counts, because breakpoints follow
the window, not the dialog.
Skeleton mirrors follow the grid they stand in for.

### Disclosure (`ui/collapsible.tsx`)

A body that opens and closes in place is `<Collapsible open id>`: a grid that
goes from `0fr` to `1fr` rows and fades over 300ms (`motion-reduce` turns the
transition off), its content clipped in one track and kept mounted while
closed but `inert`, so its fields leave the tab order. The body clips only
while closed or moving, so focus rings inside it show once it is open. There
is no Accordion. A disclosure never sits inside another: a group that would
hide behind a second toggle is a flat group with its own eyebrow instead.

The trigger is `CollapsibleTrigger` (same file): `open`, `onOpenChange` and
`controls` (the Collapsible's `id`). It sets `aria-expanded` and
`aria-controls` and draws a lucide `ChevronRight` first that turns while
open; pass layout only. Never hand-roll the Button.

- `look="inline"` (the default) is the `link sm` toggle for a group in a
  form, modal or drawer (Upload's Advanced settings, a device's audit log,
  the connect wizard's tools, Share's Access settings). `chevron="sm"` draws
  a 12px chevron.
- `look="section"` is a section panel's header (NewAgent's Advanced,
  Guardrails): `variant="section-toggle"`, an 18px semibold title, a
  primary underline on hover. It only goes inside a Card: the toggle draws no
  focus ring, and every Card draws one round itself instead
  (`has-[[data-variant=section-toggle]:focus-visible]:ring-3 … ring-inset`).
  The caller wraps it in the `<h2>` (a button flattens heading children), and
  status badges go beside it, not inside, or the underline runs under them.
- Layout: a closed Collapsible is still a flex item, so a parent's `gap-*`
  would leave space under a closed toggle. Wrap the trigger and the
  Collapsible in a plain `<div>` and give the body the gap as top padding
  (`pt-3`, `pt-5` in a `gap-5` panel).
- Framed rows (ToolActions, Logs' rows) keep their own header: a
  real `<button type="button" aria-expanded aria-controls>` holding the
  chevron and the title, with any control (a `PermissionSelect`) as its
  sibling, never inside it, and never a `div role="button"` with hand-written
  key handlers. Their fills follow Row states: `bg-secondary` while open,
  never `bg-muted`.
- WorkflowPreview's step rows and UploadToast's rows use the Collapsible
  too; don't hand-roll a grid-rows wrapper.

### Modal, not Dialog

`ui/dialog.tsx` is the Radix primitive and is private to `ui/`; ESLint
rejects imports of it elsewhere. App code uses `Modal` (sizes `sm` to
`xl`) or `CommandDialog`.

On phones (below `lg`) a Modal is a bottom sheet by default (see Side panels
for the shape). `mobileVariant="dialog"` keeps the centred dialog, and only
for a yes/no confirmation: `ConfirmationModal` passes it, and so do the few
named opt-outs (sponsor confirm, Disconnect and Remove connection, Export
failed, Convert to wiki, Enable GraphRAG). A sheet never autofocuses a field
on a phone, where it would pop the keyboard up: the phone sheet skips Radix's
open autofocus, and a field's own `autoFocus` would bypass that, so a field
shown when a Modal opens doesn't take it there (Move to folder focuses its
search on desktop only).

The width comes from `size` only: `sm` 384, `md` 512 (the default), `lg` 672
(a form or a one-column list: Move to folder), `xl` 896 (a grid of
tiles or a wide editor: Add tool, Test retrieval, the prompt editor). Don't
pass the default `size="md"`. Never add a width or height class. The dialog caps itself at `85dvh` and
its body is the one scroller, so the header and footer stay put; don't cap
the body with `contentClassName`. `contentClassName="overflow-visible"`
(`cn` drops the body's `overflow-y-auto` for it) is only for a body whose popover must escape it (Share
conversation). A Select's list is portaled and needs no escape. `className` is placement
only.

A modal's body is `flex flex-col gap-5` when it stacks floating fields,
with `gap-6` between labelled groups (a `SectionHeader size="xs"` and its
fields); FormField supplies the 6px to its hint. The body carries no padding:
Modal's scroll area already insets it (`px-1 pt-3 pb-0.5`) so focus rings
aren't clipped. Never `space-y-*` on a body.

A modal's heading is its `title` (20px, `text-xl leading-tight
font-semibold`) and `description` (muted `text-sm`, 8px under the title).
`leading` puts a node before that pair, as `PanelHeader leading` does: the
connect wizard's connector icon tile, on every step.

**Steps.** A second step inside a modal (Upload's source form, Share's full
list) passes `onBack`: an icon Back arrow beside the step's real `title` and
`description`, as PanelHeader's. Never hide the title and draw a Back
button and an `<h2>` in the body. `hideTitle` is only for dialogs whose top
line is not a title (ScheduleFormModal's editable name, the search palette).

A list in a modal that can grow long (Share's People) shows the first three
once it passes five, a `link inline` "Show all N" (its 12px `ArrowRight`
drawn by the size) in its SectionHeader's `actions` and a muted `text-xs`
"and N more" line, counts through `formatCount`. The full list is the second
step (`onBack`, the list's title and a summary as `description`), then the
search and kind filter (see ToggleGroup).

Buttons go in `footer`, never in `children`. The footer stacks full width on
phones and sits in a right-aligned row from `sm` up. The standard pair is
`footer={<ModalActions cancelLabel onCancel submitLabel onSubmit pending
disabled destructive />}`: a ghost Cancel and a primary (or `destructive`)
submit, both `place="footer"` (`lg` pills); `pending` shows the submit's
`loading` spinner. `submitProps` / `cancelProps` carry `type="submit"`,
`form` or a test id. Without `submitLabel` the one button left (`cancelLabel`:
Close, Done) is the Main. A picker whose tiles do the work (Add a tool, a
team's service tool, Pair device while it waits) has no footer: the X (or
Esc) closes it, never a lone Cancel. Which look each footer button takes is
Button › Which look and Which place.

A footer's third choice is `extra`, drawn at the footer's start from `sm`
up; a call site names its kind and never draws the button:

- `{ kind: 'action', label, icon, onClick, destructive?, loading?,
  disabled?, disabledReason? }`: Quiet (`ghost`) with its leading glyph from
  `ACTIONS` (Test `PlugZap`, Sync now `RefreshCw`, New folder `FolderPlus`).
  `destructive` makes it the red Quiet `ghost-destructive` (Don't save).
  `disabledReason` is its tooltip while `disabled`, on a focusable wrapper.
- `{ kind: 'link', label, to }`: a `link inline` with its `ArrowRight`, for
  the next place (Open in Knowledge beside Done).
- `{ kind: 'note', text }`: a muted status line, not a button (Test
  retrieval's "Run the test to save these settings").

On a phone the stack reads Main on top, the extra second and Cancel last,
so the dismiss closes the stack; a lone Main (no `submitLabel`, Done) stays
on top of its extra. Below 640px (`useSmallScreen`, not
`useMediaQuery().isMobile`, which is below 1024px) `ModalActions` renders
its DOM in that order and Modal's footer is a plain `flex-col`, so Tab and a
screen reader follow the stack; from `sm` up the DOM is the extra, Cancel,
Main. A footer that isn't `ModalActions` stays `flex-col-reverse` and lists
its primary last. `ConfirmationModal` takes the same `extra` and turns its action off
while the submit is pending.

**Async submits.** A submit whose handler awaits the server passes `pending`
while it runs and closes only when it resolves; a failure stays in the dialog
as a destructive `Alert`. A yes/no confirm is `ConfirmationModal`: return the
request's promise from `handleSubmit` and let a failure reject (rethrow
after setting any message); it shows `pending`, closes on success and on a
rejection stays open and shows `error` (default `common.actionFailed`,
"Something went wrong. Please try again."). Prefer a domain key for `error`
over a transport message. Don't also toast or put an Alert on the page
underneath: one message, where the user is looking. Clear the confirm's
subject only on success. The exception is work that runs after the dialog has
closed (FileTree's queued file or folder delete): its failure is a destructive
`showActionToast`. `message` is the title, `description` the muted line
under it and `children` the body. A sync handler closes it at once, which is
right only for work that reports its own progress (a sync fires and closes).
It opens with focus on Cancel, the safe choice, even when an `extra` (Don't
save) comes first; Modal's `onOpenAutoFocus` does that.

#### Confirm dialogs

`src/modals/confirmCopy.test.ts` guards this copy.

- **Title** (`message`): the verb and the quoted name as a question,
  `Delete "{{name}}"?`, in each locale's quotes: `"…"` en / de / es, `「…」`
  jp / zh-TW, `« … »` fr (no-break spaces inside), `«…»` ru, `“…”` zh. Never "Are you sure…".
- **`description`**: the consequence: what else goes with it, then "This
  can't be undone." (`common.cantUndo`) only when that is true.
- **Submit**: the bare verb from the domain's own key, never another
  domain's (`convTile.delete` is for conversations only). Every destructive
  confirm sets `variant="destructive"`.
- Names interpolate with `escapeValue: false` (see Rules in one paragraph).
- **When to confirm**: a remove that loses data or someone else's access
  confirms, unsharing from a team included; a remove the user can redo in
  one click (unpin, their own chip) doesn't.

Leaving with unsaved work has its own wording (see Button › Which look).

`components/UnsavedChangesDialog` is that dialog, on `ConfirmationModal`
(a centred dialog on phones too). Render it while asking: `onClose` closes
it (Cancel, and before leaving), `onLeave` leaves. Pass `onSave` where
saving is possible: it saves and leaves, and a rejection keeps the dialog
open with `error` (a string, or a function of the rejection); while it
runs, Don't save and Cancel are off. `submitLabel` renames Save (Save as
copy after a conflict), and `name`, the saved name, goes in the
description. A page whose exits go through `useLeaveGuard` passes the same
Save as its second argument (`{ onSave, name, error }`) while the form can
be saved (team Settings; Leave only while the name is blank). Never build a
leave dialog by hand, nor give it an `outline` "Leave without saving".

A Popover, date picker or picker opened inside a Modal or Sheet takes
`modal` (Radix's, or `MultiSelect`'s; Combobox is modal by default), or its
list can't scroll and doesn't close on an outside click.

A search palette is `CommandDialog` on desktop. Pass cmdk options to its
inner `Command` through `commandProps` (`shouldFilter={false}` when results
come from a server search, a controlled `value`). On phones the same palette
goes in a `Modal` (its phone sheet) as `<Command variant="palette">`, which
gives it the dialog's 48px input row and row spacing, so both widths look
the same (`modals/SearchConversationsModal.tsx`). `CommandDialog` sits on
`DialogContent`, which has Modal's surface (`bg-card rounded-2xl
shadow-modal`, no border, `p-8`, a 20px title, a `gap-3` footer, a left-aligned
header, and the `flex-col max-h-[85dvh]` column whose body the caller makes the
scroller) and the same blurred overlay. Modal, DialogContent, every Sheet and
the phone sidebar's backdrop (`Navigation.tsx`, at `z-20` so an open sidebar
dims the top bar, with SheetOverlay's `animate-in fade-in-0`) share one scrim,
`overlayScrim` in `lib/utils.ts` (`bg-black/25 backdrop-blur-xs
dark:bg-black/50`).

#### Side panels

**Bottom for a step, right for a place.** Below `lg` (1024px), use the
bottom edge for a task the user completes and returns from. A `Modal`,
`MultiSelectPopover` or `Combobox mobileSheet` opens there. Use a
`SidePanel` for something the user opens to read, inspect or work on.
Both panel variants slide in from the right and fill the screen. Both
bottom sheets and right drawers use the full width in landscape and on
tablets, with fluid content inside the safe insets. The left edge is for
navigation. Confirmations keep their centred dialog.

Every right-side panel is a `SidePanel` from `ui/side-panel` with one
`PanelHeader`, one `PanelBody` and an optional `PanelFooter`. The right
sheet takes focus on the panel itself, keeping the first control's tooltip
closed. Use the X to close or Back for a nested view. A right sheet has no
resize edge or swipe gesture.

At `lg` and above, choose the variant by whether the page stays interactive.

- **`variant="modal"`** opens a full-height right sheet over `overlayScrim`
  and keeps focus inside. Use it for a form, a single record, editing or
  a preview. The default width is 480px. Reserve `size="wide"` (800px) for
  a trace, agent preview or source editor. Only modal panels take `size`.
- **`variant="docked"`** places an `<aside>` beside the live page. A
  `relative flex overflow-hidden` host contains the `min-w-0 flex-1` page
  followed by the panel. Keep fixed columns such as the workflow palette
  outside that host. The panel fills the host's height and uses
  `bg-background`, `border-l` and `z-20` above the app's floating buttons.
  Each docked panel needs a stable `surface` key to remember its width.
  It opens at 480px. `startWidth="half"` opens it at half the host, at least
  480px, for content that needs a page's width.

One docked slot per page holds the current panel. In the chat and on a shared
agent's page the slot is `conversation/ChatCompanionPanel`, and it has two
widths, each remembered on its own:

- **`surface="file"`, `startWidth="half"`**: a file (HTML, PDF, slides,
  documents, spreadsheets, images, data) and the list of an answer's files,
  so opening a file from its list moves nothing.
- **`surface="artifact"`, 480px**: notes, todo lists, memories and sources.

Going from one to the other in an open panel changes the width once, with the
panel's own 300ms. So the panel must know what it opens before it is fetched:
whatever opens an artifact passes its `kind` (`openRequest` in
`conversation/artifactCards`). The slot closes when the chat changes.

The read-only page of a shared chat and an agent preview have no slot: sources
open modal there. In an agent preview, an artifact or its list takes over the
drawer with Back to the run (`PreviewArtifactsContext` in `AgentPreviewSheet`).

**Docked resizing.** Drag the left edge from 360px up to the host width
minus 400px for the page. A dragged width is remembered in pixels. Without one
the panel keeps its start width, and half stays half as the host changes.
Double-click to go back to the start width. The 1px border
becomes a 2px accent on hover and drag. The focused separator accepts
Left and Right in 16px steps (64px with Shift), Home and End for the limits,
and Enter to expand. The header's Expand button covers the host. Collapse
restores the last free width. The covered page keeps its scroll and is inert.

- Pull 96px beyond the upper limit to snap to full. Pull back 32px before
  release to reverse the snap. Under 760px of host space the panel fills the
  host automatically, with no separator or Expand button. A smaller host
  clamps the displayed width and preserves the saved preference. The panel
  follows a host that changes size (the window, the sidebar) at once, without
  a transition of its own.
- A subview can use `atLeast="half"` to raise its minimum temporarily
  while preserving 400px for the page. The graph and workflow canvases defer
  measuring or panning until the host's `panelresizeend` event during a drag.
- Opening and closing take 300ms. The content keeps its width, pinned right,
  while the panel grows or shrinks. The closing panel keeps its last content
  and becomes inert. Use `onClosed` to restore the page layout once the
  panel has shrunk out. A snap takes 200ms. A free drag follows the pointer
  directly. Reduced motion skips these transitions.

The panel is itself a place: it paints no card of its own, panels in it are
`subtle` and tiles `filled` (see Card surfaces). The anatomy never changes:

- **`PanelHeader`**: fixed at `px-6 pt-6 pb-4`, then a `Separator`. The
  title is the 20px Title role and wraps (`wrap-break-word`), it doesn't
  truncate; `description` is one muted line (a span inside carries its own
  typography: `font-mono text-xs` for a path). `leading` takes a node tile or
  a connector icon; `actions` (a badge, a ⋯ menu), Expand and the X share the
  title row, so nothing is placed absolutely and no `pr-12` is needed.
  Use `metadata` for labels such as the citation number and relevance.
  They move together below the title and controls in a narrow panel.
  `onBack` adds a Back arrow for a second level inside the panel (a graph
  entity's chunk); `children` sit under the title row, still fixed (a team
  resource's Open and Manage sharing).
- **`PanelBody`**: the one scroller (`scrollbar-overlay`), its sections
  `gap-6` apart at `px-6 py-6`; `scroll={false}` when the content owns its
  scroller (an artifact's iframe or code view).
- **`PanelFooter`** keeps actions right-aligned under a `Separator`, with
  `gap-3 px-6 py-4` (Cancel `ghost lg pill`, Save `default lg pill`). Actions
  wrap onto another line when their labels need more room.

The row whose panel is open is `selected` (ListRow or TableRow). An agent is
previewed in one shared panel, `agents/components/AgentPreviewSheet`, for
workflow and classic agents alike: `size="wide"`, the agent's name as the
one-line description, a progress Running tag in `actions` while it answers,
then the preview, which owns its scroller. The workflow preview's Execution
details row is the answer's step-row recipe (see PATTERNS.md › Chat answer column), each
step a `subtle sm` panel with its output in a `filled sm` well; a run's
artifacts are the answer's artifact cards, as in chat. Never
hand-build a right panel (an `<aside border-l>` column or a `SheetContent
side="right"`); compose SidePanel.

#### Bottom sheets

`SheetContent side="bottom" handle`, the mobile branch of `Modal` and the
large view of a visual (`VisualCard`) share `useBottomSheet`, `SheetHandle`,
`bg-card`, 18px top corners (`rounded-t-2xl`), `shadow-lg` and no top border
or X. `max-h-sheet` leaves 48px of tappable scrim below the top safe area. Use `pb-safe-0` for
a picker with its own spacing and `pb-safe` for a modal with a footer. Keep
the safe-area calculations in `index.css`.

- Short content fits. Tall content opens at 66% of the visible height and
  expands to its content height up to the cap. If the stops are less than
  96px apart, use only the higher one. Filtering a picker keeps its height.
- Set `longForm` on a Modal to open at the cap from the start. This applies
  to MCP servers, custom models, schedules, uploads, access token creation
  and the mapping step of agent import.
- `fitContent` is for a drawing (`VisualCard`): one stop, as high as the
  content, which the sheet follows as it grows. Zoomed in, a finger moves the
  view and not the sheet.
- Drag the header or handle. When two stops exist the 44px handle is a
  button that toggles them. The list scrolls normally. A downward pull
  starting at its top moves the sheet. A flick moves one stop. A slow
  release settles at the nearer stop or dismisses past 40% of the lowest
  stop. A scrim tap or Escape also closes the sheet. `isPerformingTask`
  blocks the scrim and resists a downward drag.
- Focusing a text field expands the sheet. While the on-screen keyboard is
  visible, the bottom edge follows the visual viewport and the footer
  scrolls with the fields. Otherwise it stays pinned at the visible bottom.
- Entry, exit and settling take 360ms with
  `cubic-bezier(0.32, 0.72, 0, 1)`. Reduced motion skips the slide.

Closing a bottom sheet resets iOS Safari's bottom bar. Safari 26 takes the bar's
colour from a fixed element that appears on the bottom edge, so an open sheet
turns it `bg-card`, and it never changes back when the sheet goes away or the
page changes colour. `SheetContent side="bottom"`, `Modal`'s phone sheet and
`VisualCard`'s mount `BottomTintReset` (`ui/bar-tint-reset.ts`), which shows
a 6px `bg-background` strip on the edge for one painted frame after the sheet
unmounts, and Safari samples the page colour again. `useDarkTheme` calls
`resetBottomTint()` and `resetTopTint()` (a 16px strip on the top edge) when the
theme changes. Anything else fixed to the bottom edge that can go away (a
drawer, a bottom banner) calls `resetBottomTint()` when it is removed. Keep the
strip at 6px (bottom) and 16px (top) for one frame, in front of the content and
opaque: a strip behind the content, transparent or at `opacity-0` isn't
sampled, so don't shrink or hide the strip (the measurements are in
`ui/bar-tint-reset.ts`).

Content read alongside the chat (notes, todos, files, `components/ArtifactPanel`),
an answer's artifact list (`conversation/ArtifactsPanel`, with an artifact as
its second level) and an answer's sources (`conversation/SourcesPanel`, with a
cited source's `CitationReader` as its second level) share the docked side
panel of the chat and of a shared agent's page (see Side panels). Don't add
another pattern.

### ActionMenu (`ui/dropdown-menu.tsx`)

The three-dots menu on a card, tile or row. Pass `options: MenuOption[]`
(`label`, `onClick`, optional lucide `icon`, `variant: 'destructive'`,
`disabled`; `icon` also takes an element, such as a `ConnectorIcon`) and a
`triggerLabel`. It renders an `EllipsisVertical` trigger, and stops clicks
and keys on the trigger and the menu from reaching the host, so it can sit
inside a clickable card.
`align` (default `end`) places the menu, `disabled` greys the trigger, and
`triggerTestId` puts a `data-testid` on it. `className` takes layout only (position, margin) and lands on the trigger.
`menuWidth` sets the panel: `default` (at least 144px, growing with its
labels), `sm` (128px), `lg` (192px) or `fixed` (160px). `open`/`onOpenChange` make it controlled.
Where the ⋯ goes in its row: Button › Which place.
`confirmed` shows a full-contrast tick in place of the dots after a menu action with nothing else to show for it
(Copy link in the share dialog): the host sets it for 2 seconds with an `sr-only` polite line, as `CopyButton` does.

**The rule is the menu's.** The destructive options at the end get one rule
above the first of them (Revoke admin and Deactivate share one), drawn by
`ActionMenu`; a menu whose options are all destructive, an only one
included, gets none, so a host that drops the rows above needn't care.
There is no prop for a rule: put the destructive options last (Rule 7) and
the rule follows.

**The trigger is a pill at every size**, and `size` names its host:

| `size`          | Host                                                                                                                                                   | Trigger                                      |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------- |
| `row` (default) | A card, tile, list or sidebar row that turns `accent` under the pointer                                                                                | 32px `icon-sm`, `ghost-on-accent`            |
| `panel`         | A panel or reader header (the node panel's `PanelHeader` actions, the chunk and wiki readers)                                                          | 32px `icon-sm`, `ghost-muted`, tooltip below |
| `toolbar`       | A page header or toolbar on a plain surface (`AgentPageToolbar menu`, `PathHeader menu`, the workflow builder's toolbar), last after the row's buttons | 36px `icon`, `ghost-muted`, tooltip below    |

`row` and `panel` are the same size and stay two values: `row`'s darker hover
is for a host that turns `accent` itself, which a panel header doesn't.

A menu behind a labelled button ("Actions" as an `outline` pill with a
`ChevronDown`, "Download", a title button) passes that Button as `trigger`
instead of `triggerLabel`; its clicks propagate as usual and it has no
tooltip. An icon-only `trigger` (`SplitButton`'s chevron) passes `tooltip`
too, and its tooltip, like the ⋯'s, doesn't reopen on the focus a closing
menu hands back. `overflow` takes the rows an `ActionBar` moved in (drawn first,
a rule after them) and `icon` swaps the trigger's glyph (the bar's `»`);
both are the bar's, not a call site's. Don't hand-build this menu from `DropdownMenu`, and don't declare a
local option type. A raw `DropdownMenu` is only for custom content (Help, the
team switcher, and the account menu: `ProfileButton`, whose header is a
`DropdownMenuLabel` (avatar, name and email) over a separator and Sign
out).

### Table, Label, dialog text

Every table is `ui/table`, markdown tables included (`markdownTables` renders
its parts); never a raw `<table>` (enforced) or a table utility class. The header row is dense by
default (`px-2 py-1 lg:px-3 text-sm font-normal text-foreground`, 28px, on
`TableHead`'s sticky `bg-muted` strip). A framed list that is not a table
(Logs' rows) has no header strip; the heading above names it. A `TableRow` hovers (`bg-accent`,
pointer) only when it has an `onClick`; a read-only row does not. `selected`
marks the row whose detail is open beside the table (the graph's Entities):
`bg-secondary text-secondary-foreground`, the brand tint of an open navigator
item, kept on hover, with `aria-current`. A number column (sizes, tokens,
counts) is `align="right"` with `tabular-nums` on its cells, header included
in the alignment, whatever the column order (the file table, the graph's
Entities). Use `TableContainer` for the bordered, scrolling frame; a table that already sits
in a frame renders `Table` alone. `Table` keeps a 600px minimum so wide
tables scroll sideways; a narrow one inside a panel passes
`minWidth="min-w-0"`. A fixed column is `TableHeader width` (an icon column
`width="40px" align="center"`, a Name column `width="14rem"`), never a
`min-w-[…]` pin on the cells or the fields inside them.
`TableCell` and `TableHeader` accept typography and alignment classes and
`text-muted-foreground`. `Label`, `DialogTitle`, `DialogDescription` and
`SheetTitle` accept typography plus
`text-foreground` and `text-muted-foreground`. `DialogContent`,
`PopoverContent`, `SheetContent`,
`DropdownMenuContent`, `DropdownMenuSubContent`, `SelectContent`,
`TooltipContent` and `Modal` accept `p-0` for edge-to-edge content; Modal
merges it after its own `p-8`, so no `!` is needed. A modal that needs a
full-bleed band under its title keeps the padding and bleeds the band out
with negative margin. Everything else on these components is layout only.
`MessageScrollerViewport` and `MessageScrollerContent` accept layout and
spacing: the primitive measures Content's padding-block for its scroll and
spacer math, and the Viewport's top gap must scroll with the messages, so
padding there cannot move to a margin or a wrapper.

## Spacing, type and radii

Use the Tailwind scale. Tailwind v4 accepts fractional steps, so
`h-10.5` is 42px and `ring-3` is a 3px ring; neither needs brackets. Layout
values (`h-[calc(100dvh-64px)]`, `max-w-[520px]`) and motion values
(`transition-[color,box-shadow]`, custom easings) are allowed. Font sizes,
padding, colours and radii in brackets are not; pick the nearest scale step
or add a token.

### Viewport heights

Never size anything with `vh` or the `h-screen` family (`h-`, `min-h-`,
`max-h-screen`, which are `100vh`). On iOS Safari `vh` is the viewport with the
toolbars hidden, so while the URL bar and tab bar show, a `vh` height is about
140px taller than the screen: a centred message sits low, a panel or dropdown
runs under the tab bar, and the app shell can be dragged and bounce. ESLint
(`no-restricted-syntax`) rejects both. Pick by what the height does:

- **`dvh`** (the visible viewport, follows the toolbars): the app shell
  and the `screen` `LoadingState` (`h-dvh`), full-screen states outside the
  app shell (`min-h-dvh`: 404, the connector callback, the approval page), and
  caps on things that pop up over the page (a search dropdown's
  `max-h-[calc(100dvh-200px)]`, `Modal`'s `85dvh`). A state inside the shell
  is `h-full`: below `lg` the shell's scroll column is 56px shorter than the
  screen (the top bar), so a `dvh` height there always scrolls
  (MobileBlocker).
- **`svh`** (the smallest viewport, steady): a fixed-size panel inside a page
  that scrolls (the Logs panel's `h-[55svh]`, a list's `max-h-[45svh]`, the
  graph surface's `h-[70svh]`, the source edit drawer's `min-h`), so it doesn't resize while Safari's bars slide in
  and out.
- **`max-h-sheet`**: every bottom sheet (see Modal, not Dialog).
- A row or control has a fixed height (`h-12`), never a share of the viewport.

`w-screen` is `vw`, which the toolbars don't change, so it stays allowed.

### Typography roles

- **Page title**: `SectionPageHeader` (24px bold; the phone section index,
  `SectionIndexPage`, draws the same `h1`); the only other text at that size
  is a stat figure (`StatCard`).
- **Title** of a dialog, sheet, drawer header or detail page: `text-xl
leading-tight font-semibold`. `DialogTitle`, `SheetTitle` and `PanelHeader`
  draw it, and a detail page or panel title is `SectionHeader size="title"`;
  don't hand-write the classes, except on a title that truncates with a
  `title` attribute (a team's detail page). `font-bold` is never a title
  weight. A picker popover's header is a
  sub-heading, not a title. The composer's drag-and-drop prompt is a Title
  in `foreground`. Every side panel's title, the artifact's included, is this
  role (`PanelHeader`), and wraps.
- **Section title**: `SectionHeader` (18px). **Sub-heading** inside a panel,
  drawer or modal: `SectionHeader size="xs"` (14px semibold). **Eyebrow**
  (anything set in caps): `SectionHeader size="sm"`; never `uppercase` on a
  value (a variable name, a mode, an agent type).
- **Tile text**: `CardTitle` + `CardDescription size="xs"` (see Card).
- **Hint** under a control: FormField's `hint` (12px muted, 6px under the
  field); a control with no FormField writes the same line as
  `text-muted-foreground mt-1.5 text-xs`. Hints are muted, never a status
  colour; a warning that needs attention is an `Alert`. **Description** under
  a heading: `text-sm text-muted-foreground`.
- **Markdown**: every renderer spreads `markdownHeadings` from
  `lib/markdown.tsx` (h1 20px, h2 18px, h3 16px, semibold, `mt-4|3 mb-2`);
  don't declare a local heading map. Tables are `markdownTables` from the same
  file: the `ui/table` parts in a `TableContainer` (the frame scrolls
  sideways, `minWidth="min-w-0"` so a narrow table shrinks), so a table in a
  chat answer, a wiki page, a chunk, a note or a preview looks like every
  other table. Every markdown renderer spreads it. Code is `markdownCode`
  from the same file: one inline-code chip in every markdown surface, and
  fences in a `CodeFrame` (`surface` `answer` in a chat answer, `muted` in an
  artifact or preview; `SourceMarkdown` passes none and keeps its plain
  bordered `pre`; see Code blocks).
- **Mono**: ids, keys and code snippets are `font-mono text-xs`; code fields
  (textareas) follow the field size; code blocks are `ui/code-block` (see
  Code blocks). A preview of text a person or a model wrote (a trace's query
  or output) stays proportional at the same size; only what the app
  serialised (arguments, results, attributes) is mono. Every stat figure is
  `tabular-nums`.
- **Wrapping**: prose that can run long (a name, a description) wraps with
  `wrap-break-word` in a column that can shrink (`min-w-0` in a flex row).
  A single long token (a URL, a key, an id, an email, a filename, a command)
  is `wrap-anywhere`, which also lets a table cell or flex item shrink below
  the token instead of widening the table. Both break at spaces first and
  split a token only when it would overflow. Never `break-all`: it splits
  ordinary words mid-word ("notif / ications"); the lint rejects it.
- **Truncation**: text the user or the server supplied (a name, title, path,
  URL, email, id or file name) that truncates or clamps carries its full
  value as `title`. Fixed UI labels don't, nor do clamps that expand in place
  or excerpts that open in full (a tile's description). The primitives do it
  for plain text: ListRow for a string title or description, CardTitle for a
  string child whose className truncates or clamps, BreadcrumbPage for a
  plain-text crumb; for a node, put `title` on the node. `title` is never a
  tooltip (see Tooltip).

### Rhythm

32px between the page title and the content (`SectionShell`); 24px (`gap-6`)
between sections inside a panel or drawer; 20px (`gap-5`) between floating
fields; 8px (`gap-2`) in a button row, 12px (`gap-3`) in a modal footer. A
two-up field grid is `grid grid-cols-1 gap-x-4 gap-y-5 sm:grid-cols-2`. Stack
with `flex flex-col gap-*`, not `space-y-*` (a child's own margin adds to a
gap, so drop it).

### Radius by role

`rounded-xs` 2px, `rounded-sm` 6px, `rounded-md` 8px, `rounded-lg` 10px,
`rounded-xl` 14px, `rounded-2xl` 18px, `rounded-3xl` 22px, `rounded-4xl`
26px (from `--radius`); bare `rounded` is a fixed 4px, so don't use it
(enforced). `3xl` is the chat's own shapes (the composer, the question
bubble) and `4xl` the answer's source cards; app chrome stops at `2xl`. Skeleton bars: the default. Tinted icon squares:
`rounded-md` at `size-7|8`, `rounded-xl` at `size-12|14`, `rounded-2xl` at
`size-20`. `rounded-full` only for pills (`shape="pill"` controls and
fields), avatars, status dots, the workflow palette pills (not their icon
squares) and the canvas nodes' icon circles.

## Motion

Transition only the property that changes: `transition-colors` by default,
`transition-transform duration-200` for chevrons,
`transition-[grid-template-rows,opacity] duration-300 ease-out` for
collapsibles (`ui/collapsible` carries it), `duration-300 ease-in-out` on the named property for the shell
(sidebar, main column, top buttons); a shadow or ring change is
`transition-shadow`, several at once a bare `transition`. No `transition-all`
(the floating labels in `form-field.tsx` and `input.tsx`, which move and
resize, are the exception) and no `hover:scale-*`, both enforced: hover is a
fill, border or text-colour change.

New entrances are `animate-in fade-in duration-200 motion-reduce:animate-none`
(`SectionRail`). Two chat timings are decided exceptions: the disclosure fade
`animate-in fade-in duration-160 ease-out` and the answer bubble `animate-in
fade-in slide-in-from-bottom-1.5 duration-260 ease-out`, both with
`motion-reduce:animate-none`. `ui/` overlays keep their own enter and exit.

## Breakpoints

Phone / desktop is `lg` (1024px) in classes and `isDesktop` in JS
(`useMediaQuery`); `sm` and `md` only reflow content. Wide two-column layouts
that need more room (the Analytics and Insights chart rows) go two-up at `xl`. No custom
breakpoints (`min-[…]`, `max-[…]`, `[@media(…)]`; enforced). The workflow builder needs `lg`; below it `MobileBlocker`
shows.

## Focus, elevation and stacking

- **Focus ring**: `focus-visible:ring-3 focus-visible:ring-ring/50` plus
  `focus-visible:border-ring` on fields. Never `focus:` (mouse users see it)
  and never `ring-2` or `ring-[3px]` (a `focus:` or `focus-within:` ring
  with `ring-2` is enforced); the `ui/` components already carry it. So
  every interactive element in app code is a `ui/` component or `asChild`
  under one. A raw `<button>`, `<a>` or `<Link>` is only a stretched target
  (see A clickable card that holds a link), or it carries `focusRing` plus
  `outline-none`. Spell the ring with the `focusRing` constant from
  `lib/utils.ts` (with `invalidState` and `fieldFrame` for fields) rather
  than retyping it.
- **Focus return**: Modal, Sheet and DialogContent give focus back on close
  only to the element that had it when they opened (`ui/use-focus-return.ts`).
  A tap on iOS, and a click in Safari, doesn't focus the trigger, so Radix's
  default `trigger.focus()` lit it with a ring nobody asked for; after a
  keyboard open the trigger did have focus and still gets it back. One opened
  from a menu row (Preview in a ⋯) gives it to the button that opened the
  menu, since the row leaves with the menu. Don't pass
  `onCloseAutoFocus` from app code to remember focus yourself (ESLint rejects
  it); the primitive already does. `onOpenAutoFocus` with `preventDefault()`
  is still how a phone picker keeps the keyboard down (`MultiSelectPopover`),
  and how every side panel (a modal one, and a docked one's phone sheet)
  opens on the panel itself, without a focus ring or a tooltip on its first
  control, so one Escape closes it (`SidePanel` does it).
  A dialog panel is a `tabIndex=-1` focus target that Radix can focus, so it
  carries `outline-none`: Safari draws its own blue `outline: auto` there and
  ignores our `outline-color`. Any new focusable container needs the same.
- **Close buttons**: every Modal and DialogContent uses its built-in close
  (a phone sheet closes by a downward drag or scrim tap), a `ghost-muted`
  `size="icon-sm"` IconButton (a 32 pill with a "Close" tooltip, like the
  Back beside it) at `top-2 right-2`, labelled `t('close')`; a side panel's
  is the same IconButton in `PanelHeader`'s title row, labelled
  `t('sidePanel.close')`, and `VisualCard`'s large view has one like Modal's in
  its title row. Never hand-place another X.
- **Disabled**: buttons (Button, Tabs) use
  `disabled:pointer-events-none disabled:opacity-50`, so the pointer passes
  through, and so do targets that act like one: the Dropzone and the Command,
  menu and Select items (`data-[disabled]:pointer-events-none`). Fields
  (Input, SelectTrigger, Switch, Checkbox, Textarea, CommandInput, Label) use
  `disabled:cursor-not-allowed disabled:opacity-50` and never
  `pointer-events-none`, which would hide the cursor.
- **Elevation**: cards have no shadow; fields and outline buttons
  `shadow-xs`; popovers, menus and select lists `shadow-md`; sheets
  `shadow-lg`; modals (Modal, DialogContent and a visual's large view)
  `shadow-modal`; toasts `shadow-toast`. The one exception in `ui/` is the Switch thumb, `bg-white
shadow-lg` in both themes: the knob is white on any track, and a white knob
  on a white card needs the lift to read as raised. The off track is
  `bg-input`. Outside `ui/` the only shadows are: the workflow
  canvas nodes (`shadow-md`, `hover:shadow-lg`: a node lifts off the canvas
  while you drag it); the workflow builder's publish-error panel, which
  floats over the canvas at popover elevation (`shadow-md`, `z-20`); and the sliding panel in `navigation/SidebarLevel.tsx`,
  which casts a horizontal shadow while it slides (an Approved exception). Don't add new ones: a floating panel is a `Popover`,
  `DropdownMenu` or `Modal`, which carry their own shadow and stacking; never
  an `absolute` div with a shadow and a hand-picked `z-*`.
- **Stacking**: `z-10` sticky headers and table heads inside a page, a real
  control lifted over a stretched target (see A clickable card that holds a
  link) and a corner control pinned inside a card; `z-20` in-page floating
  chrome (banners, scroll-to-bottom, drag handles); `z-50` overlays, modals,
  sheets, toasts, the one-frame bar-tint strips and full-screen takeovers
  (the workflow builder's shell, the composer's drop overlay),
  where DOM order decides between them; `z-200` every portalled floating list (popover, menu,
  select, tooltip), so it opens above a Modal without an override. Do not
  invent values in between: a `z-*` outside 0, 10, 20, 50, 200 and `auto` is
  rejected (enforced). The app
  shell uses the low layers too: the phone top bar is `z-10`, and the
  sidebar and its phone backdrop are `z-20`, so an open sidebar dims the bar.

## Inline styles

Allowed without comment in `src/agents/workflow/nodes/**` (canvas
positions). Elsewhere, prefer a CSS custom property
(`style={{ '--progress': pct }}` with `w-(--progress)`), written as an object
literal at the call site (`style={{ '--top': top } as CSSProperties}`): a
helper that returns the style object fails the rule as a dynamic style. When a value
truly is computed at runtime, keep the inline style and add
`// eslint-disable-next-line shadcn/no-inline-styles -- <reason>`.

## Approved exceptions

Places where a rule is knowingly disabled. Each one carries the same reason
as a comment at the call site; add a row here when you add a disable so the
list stays reviewable.

| Where                                                 | Rule                                     | Why                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| ----------------------------------------------------- | ---------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `components/Notification.tsx`                         | `shadcn/no-restyle`                      | The promo banner's close X (a 32px ghost IconButton) sits on the purple gradient. Any fill would be a grey square on it, so hover dims the icon instead (`hover:bg-transparent hover:opacity-70`, plus `dark:hover:bg-transparent` to beat ghost's dark hover), and `text-primary-foreground` keeps it white, because the button inherits the page colour. One user, so it isn't a variant.                                                                                                             |
| `components/ui/calendar.tsx`                          | `shadcn/require-static-classes`          | The day button merges `defaultClassNames.day`, which react-day-picker returns from `getDefaultClassNames()` at runtime; no static form exists.                                                                                                                                                                                                                                                                                                                                                  |
| `navigation/SidebarLevel.tsx`                         | `shadcn/no-arbitrary-values`             | The incoming sidebar panel casts a strong shadow off its left edge while it slides (`shadow-[-12px_0_24px_-6px_rgba(0,0,0,0.45)]`); no scale shadow is horizontal, and the container clips it once the panel comes to rest.                                                                                                                                                                                                                                                                     |
| `components/MessageInput.tsx`                         | `shadcn/no-restyle`                      | The empty composer's send button is a grey circle (`bg-muted`, `dark:bg-accent`), not a faded brand one; no variant is neutral while disabled, and `secondary` is the brand-tinted pressed state.                                                                                                                                                                                                                                                                                               |
| `lib/markdown.tsx`                                    | `shadcn/no-inline-styles`                | SyntaxHighlighter's `style` prop is its Prism theme object (`oneLight` / `vscDarkPlus`), picked by theme at runtime. It is not CSS, so no class or custom property can replace it. One disable, in `CodeFence`, which every markdown fence goes through.                                                                                                                                                                                                                                         |
| `agents/workflow/WorkflowPreview.tsx`                 | `shadcn/no-restyle`                      | The selected row has a ring. Only a failed step has a danger tint. Keep disabled nodes legible and use a named status glyph before the kind icon. |
| `agents/schedules/ScheduleFormModal.tsx`              | `shadcn/no-restyle`                      | The schedule's name is the dialog's editable title: a `bare` Input with title type (`text-xl font-semibold`), so the dialog passes `hideTitle` (see Modal › Steps). One disable.                                                                                                                                                                                                                                                                                                                |
| `Navigation.tsx`, `conversation/ConversationTile.tsx` | `shadcn/no-restyle`                      | A sidebar row whose link has sibling buttons (an agent's pin, a conversation's menu and rename Save / Cancel) keeps its fill while the pointer is on a sibling or the menu is open (`group-hover:bg-sidebar-accent`, `bg-sidebar-accent`), and `pr-10` keeps the label clear of the buttons. ConversationTile's `cn(...)` needs a `/* eslint-disable */` … `/* eslint-enable */` pair.                                                                                                          |
| `admin/Usage.tsx`                                     | `shadcn/no-restyle`                      | The Top users name is a `link inline` Button inside a table cell; it wraps like the cell's text (`font-normal whitespace-normal text-left`), and a user with no email on file keeps the id's mono type (`font-mono text-xs`). One disable.                                                                                                                                                                                                                                                      |
| `conversation/ConversationBubble.tsx`                 | `shadcn/no-restyle`                      | A source card's URL row is a `link inline` around an `<a>`: foreground at rest, primary on hover, regular weight, truncating (`text-current font-normal hover:text-primary underline-offset-2 max-w-full justify-start`). One disable.                                                                                                                                                                                                                                                          |
| `admin/Overview.tsx`                                  | `shadcn/no-restyle`                      | "View in Audit" under the denied-sign-ins tile keeps the tile's destructive tone at hint size (`text-destructive text-xs font-normal`). One disable.                                                                                                                                                                                                                                                                                                                                            |
| `activity/AllSchedules.tsx`                           | `shadcn/no-restyle`                      | A chat-made schedule's "Open chat" is a `link text` Button in the row's meta line. It keeps the line's 4px icon gap (`gap-1`), like Next run and Last run beside it, and a long chat name wraps beside its icon (`min-w-0 shrink whitespace-normal`); a `truncate` span would clip the hover underline. One disable.                                                                                                                                                                            |
| `components/QuestionCards.tsx`                        | className is placement only (not linted) | A question's option labels are `Label` with `font-normal leading-normal`: an answer reads as a sentence under the medium question, not as a field name, and Label's `leading-none` would crowd an option that wraps. The drafter and the chat's clarifying questions share this one component. One comment at the call site.                                                                                                                                                                                        |

Note that a multi-line reason has to be a `/* ... */` block comment;
consecutive `//` lines only disable the next comment line, not the code.

## Removed classes

`no-unknown-classes` is at `error`. Before deleting a class the lint calls
unknown, grep for it in `querySelector`, `classList` and `data-` lookups; a
class can be a hook for code rather than a style.

## Live style guide

`npm run dev`, then open `/design`. The page (`src/design/DesignSystem.tsx`)
is a shell: the nav and the list of sections. Each section lives in
`src/design/sections/<Name>Section.tsx`, built from `Section` and `Example`
in `src/design/shared.tsx`; app recipes (the toast stack, the connect modal,
populated side panels) are in `src/design/sections/recipes/`. It renders every
`ui/` component with the variants above, shows the resolved value of each
colour token and has a theme toggle. It is registered only when Vite runs in
development mode, so it never ships. The Button, Badge and Avatar matrices are
built from the exported cva keys (`buttonVariantNames`, `buttonSizeNames`,
`badgeVariantNames`, `avatarSizeNames`), so a new variant shows up there by
itself; any other new variant or token goes into its section file.

## Cleanup playbook

Every `shadcn/*` rule is at `error`, and on commit `lint-staged` runs
`npm run lint-fix` and `npm run format` (both over the whole `src`), so a
violation blocks the commit. Work one file at a time and
keep every step green.

1. **See the state.** `npm run lint:design` prints violations (`shadcn/*`
   and the design `no-restricted-syntax` selectors) by rule and the worst
   files. `npm run lint:design -- --file src/settings/Teams.tsx`
   lists every violation in one file with the fix the message proposes;
   `-- --rule no-raw-colors` lists files for one rule.
2. **Pick a file, read it whole**, then fix all of its design violations in
   one pass. Map raw colours to tokens (table above), replace hand-rolled
   boxes, pills, tiles, spinners and dropzones with the `ui/` components,
   and move Button/Input/Select overrides onto `variant`, `size`, `shape`.
   Delete the `dark:` twin of every class you tokenise.
3. **Do not restyle `ui/` components from a page.** If a treatment is used
   in more than one place and no variant fits, add the variant in the
   component file, add it to its section in `src/design/sections/`, and document it
   here. A one-off gets `// eslint-disable-next-line shadcn/<rule> -- reason`.
4. **Keep behaviour identical.** Same DOM order, same handlers, same
   translations (`t(...)` keys stay). Only classes and component choice
   change. Prettier with the Tailwind plugin reorders classes; run
   `npm run lint-fix` rather than fighting it.
5. **Verify per file**: `npx eslint <file>` (zero errors),
   `npx tsc --noEmit -p tsconfig.json`, `npm test`, and look at the screen
   in the running app (`npm run dev`, then the page that renders the file)
   in both themes.

Known traps:

- `npm run lint` reports 0 errors and about 325 `@typescript-eslint`
  warnings (mostly `no-explicit-any`) unrelated to design; `tsc` is clean.
- Port 5173 may be held by another checkout; check the Vite banner shows
  this repo's path before trusting what you see.
- `components/SkeletonLoader.tsx`: the chunk, source, tool, add-tool and
  agent layouts are Card mirrors with `Skeleton` bars, and the file table,
  logs, default and analysis layouts use `Skeleton`; none pulses its own
  surface.

## Working with the lint

```bash
cd frontend && npm run lint
```

All `shadcn/*` rules are `error`, and so are the DESIGN.md selectors under
`no-restricted-syntax`: `eslint/design-rules.js` (class and markup rules,
tested in `src/design/designRules.lint.test.ts`), `eslint/card-surfaces.js`
(tested in `src/design/cardSurfaces.lint.test.ts`) and the viewport-height
and focus-return entries in `eslint.config.js`. The `shadcn/no-restyle`
component contracts (what each `ui/` part allows in `className`, and their
messages) are tested against the real config in
`src/design/noRestyle.lint.test.ts`. Add a new checkable rule as
a selector there, with a test and a line here. Add a variant or token only when a treatment
is used in more than one place and none of the existing ones fits; a single
special case gets a disable comment with a reason.

The button and status checks apply together across application code.
The components in `components/ui/`, design gallery and tests keep their own
boundaries in `eslint.config.js`. Application examples and lint regression
tests cover the shared contracts.

- **L1–L3** keep shape and size on the placement. Set `place` on buttons and icon
  buttons. Only links take an explicit `inline` or `text` size.
- **L4–L5** restrict variants to public application looks and match link
  sizes to links.
- **L6** checks actions on alerts and destructive cards. Use the action
  provided by the alert or a link in the surface colour. Frame a destructive
  action on a tinted destructive card.
- **L7** routes verb-only icons through `ACTIONS`. Calendar sync kinds, a connector
  capability and Wiki edit history use their own narrowly scoped imports.
  Keep an action on those screens in the dictionary too.

- **S1, a coloured sentence:** a `<p>`, `<span>` or `<div>` with `text-warning`, `text-destructive`,
  `text-success` or `text-info` anywhere in its `className` (`cn()` and templates too). A message is an Alert,
  or `InlineMessage` where there is no room; a state is a `StatusTag`, `StatusMark` or `StatusGlyph`; a reason
  beside it is `text-muted-foreground`. Icons and class maps are not checked: stat tiles, trend arrows and
  thumbs are not statuses.
- **S2, a coloured Badge as a state:** a `<Badge>` whose `variant` holds a literal `success`, `warning`,
  `destructive` or `info` (a ternary's branch too). A state is `<StatusTag level>`; a kind takes its variant
  from its own table (`getMethodBadgeVariant`, `actionTone`).
