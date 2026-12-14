// Class and markup rules from DESIGN.md that a `no-restricted-syntax`
// selector can check. `everywhereSelectors` apply to ui/ too; `pageSelectors`
// are about app code composing ui/ parts, so ui/ (which defines those parts)
// is exempt from them.

// A class token in a string: start of string, a space or a variant colon
// before it; a space or the end after it.
const cls = (body) => `/(^|[\\s:])${body}(\\s|$)/`;

const inStrings = (regex, message) =>
  [`Literal[value=${regex}]`, `TemplateElement[value.raw=${regex}]`].map(
    (selector) => ({ selector, message }),
  );

/** @type {{ selector: string, message: string }[]} */
export const everywhereSelectors = [
  ...inStrings(
    cls('break-all'),
    'break-all splits ordinary words mid-word. Use wrap-break-word for prose and wrap-anywhere for a long token (URL, id, email). See DESIGN.md "Typography roles".',
  ),
  ...inStrings(
    cls('rounded'),
    'Bare `rounded` is a fixed 4px, outside the radius scale. Use rounded-sm (6px, bars), rounded-md (8px) or the role radius in DESIGN.md "Radius by role".',
  ),
  ...inStrings(
    '/(^|[\\s:])(min|max)-\\[|\\[@media/',
    'No custom breakpoints (min-[…], max-[…], [@media…]). Phone / desktop is lg; sm and md only reflow content. See DESIGN.md "Breakpoints".',
  ),
  ...inStrings(
    '/(^|[\\s:])-?z-(?!(0|10|20|50|200|auto)(\\s|$))/',
    'z-index comes from the stacking layers: z-10 sticky headers, z-20 in-page floating chrome, z-50 overlays, z-200 portalled floating lists. See DESIGN.md "Stacking".',
  ),
  ...inStrings(
    '/(^|[\\s:-])(focus|focus-visible|focus-within):ring-2(\\s|$)/',
    'The focus ring is ring-3 ring-ring/50 on focus-visible (fields: focus-within on a frame the same way). ring-2 is only for selection rings. See DESIGN.md "Focus ring".',
  ),
  {
    selector:
      'ImportDeclaration[source.value="lucide-react"] > ImportSpecifier[imported.name=/^(Loader|Loader2|LoaderCircle)$/]',
    message:
      'A loader is <Spinner> (ui/spinner) or <LoadingState>, never a lucide loader icon. See DESIGN.md "Spinner and Skeleton".',
  },
];

/** @type {{ selector: string, message: string }[]} */
export const pageSelectors = [
  ...inStrings(
    cls('transition-all'),
    'Transition only the property that changes: transition-colors by default, transition-transform for chevrons, transition-shadow for a ring. See DESIGN.md "Motion".',
  ),
  ...inStrings(
    '/(^|[\\s:-])hover:scale-(?!x-|y-)/',
    'Hover is a fill, border or text-colour change, never a scale. See DESIGN.md "Motion".',
  ),
  ...inStrings(
    '/(^|[\\s:])bg-primary\\u002f10(\\s|$)/',
    'The brand soft fill is bg-secondary text-secondary-foreground, not bg-primary/10. See DESIGN.md "Colour tokens".',
  ),
  {
    selector:
      'JSXOpeningElement[name.name="input"] > JSXAttribute[name.name="type"][value.value="checkbox"]',
    message:
      'A checkbox is <Checkbox> (ui/checkbox); native boxes take the OS accent and ignore dark mode. See DESIGN.md "Checkbox".',
  },
  {
    selector:
      'JSXOpeningElement[name.name="Button"] > JSXAttribute[name.name="title"]',
    message:
      'An icon-only button is <IconButton label> (its tooltip is the label); a labelled Button needs no title. See DESIGN.md "Tooltip and IconButton".',
  },
  ...[
    'JSXOpeningElement[name.name="SheetContent"] > JSXAttribute[name.name="className"] Literal[value=/(^|[\\s:])(max-)?w-/]',
    'JSXOpeningElement[name.name="SheetContent"] > JSXAttribute[name.name="className"] TemplateElement[value.raw=/(^|[\\s:])(max-)?w-/]',
  ].map((selector) => ({
    selector,
    message:
      'A side panel\'s width comes from its size (default 480px, wide 800px), never a w-* or max-w-* class. See DESIGN.md "Side panels".',
  })),
  {
    selector: 'JSXOpeningElement[name.name="table"]',
    message:
      'Every table is ui/table (Table, TableHead, TableRow…), never a raw <table>. See DESIGN.md "Table".',
  },
  ...[
    'JSXOpeningElement[name.name="a"] > JSXAttribute[name.name="className"] Literal[value=/(^|[\\s:])(underline|text-primary)(\\s|$)/]',
    'JSXOpeningElement[name.name="a"] > JSXAttribute[name.name="className"] TemplateElement[value.raw=/(^|[\\s:])(underline|text-primary)(\\s|$)/]',
  ].map((selector) => ({
    selector,
    message:
      'A link is <Button variant="link" size="inline" asChild> around the <a>, never a raw <a> styled as a link. See DESIGN.md "Button".',
  })),
];

// DESIGN.md "Status marks": a status is said once, by the parts that draw
// the level's colour and glyph. Applies to application code alongside
// the page and button selectors in eslint.config.js.
const STATUS_TEXT =
  '/(^|[\\s:])text-(warning|destructive|success|info)(\\u002f\\d+)?(\\s|$)/';
const STATUS_VARIANT = '/^(success|warning|destructive|info)$/';

/** @type {{ selector: string, message: string }[]} */
export const statusSelectors = [
  // S1: a coloured sentence. Any string in a <p>, <span> or <div>'s
  // className, cn() and templates included; one report per element. Icons
  // and class maps are left alone on purpose: stat tiles, trend arrows and
  // thumbs are not statuses. `(\s|$)` after the token leaves
  // text-*-foreground and text-destructive-text (a red action label) out.
  {
    selector: `JSXOpeningElement[name.name=/^(p|span|div)$/] > JSXAttribute[name.name="className"]:has(Literal[value=${STATUS_TEXT}], TemplateElement[value.raw=${STATUS_TEXT}])`,
    message:
      'A status is said once. A message is an Alert, or `InlineMessage` where there is no room; a state is a `StatusTag`, `StatusMark` or `StatusGlyph`; a reason beside it is `text-muted-foreground`. See DESIGN.md "Status marks".',
  },
  // S2: a coloured Badge as a state. A literal variant, written as a string
  // attribute or anywhere in the expression (a ternary's branches); one
  // report per Badge.
  {
    selector: `JSXOpeningElement[name.name="Badge"] > JSXAttribute[name.name="variant"]:has(Literal[value=${STATUS_VARIANT}])`,
    message:
      'A state is `<StatusTag level>`. A kind takes its variant from its own table (`getMethodBadgeVariant`, `actionTone`). See DESIGN.md "Status marks".',
  },
];

const button = 'JSXOpeningElement[name.name="Button"]';
const control = 'JSXOpeningElement[name.name=/^(Button|IconButton)$/]';
const linkSize =
  'JSXAttribute[name.name="size"]:matches([value.value=/^(inline|text)$/],[value.expression.value=/^(inline|text)$/])';
const linkVariant =
  'JSXAttribute[name.name="variant"]:has(Literal[value="link"])';
const allowedVariants =
  '/^(default|outline|ghost|ghost-muted|ghost-on-accent|ghost-destructive|ghost-destructive-on-accent|link|destructive|destructive-outline)$/';
const tinted =
  'JSXElement:matches([openingElement.name.name="Alert"],[openingElement.name.name="Card"]:has(JSXOpeningElement[name.name="Card"] > JSXAttribute[name.name="tone"]:has(Literal[value="destructive"], TemplateElement[value.cooked="destructive"])))';

export const buttonSelectors = [
  {
    selector: `${control} > JSXAttribute[name.name="shape"]`,
    message:
      'The place sets the shape. Use place="chrome", "form", "footer" or "row".',
  },
  {
    selector: `:matches(${button} > JSXAttribute[name.name="size"]:not(${linkSize}), JSXOpeningElement[name.name="IconButton"] > JSXAttribute[name.name="size"])`,
    message: 'Use place for size. Only links take size="inline" or "text".',
  },
  {
    selector: `${button}:not(:has(JSXAttribute[name.name="place"],${linkSize}))`,
    message:
      'Name the place (chrome, row or form). Use ModalActions for footers.',
  },
  {
    selector: `${control} > JSXAttribute[name.name="variant"]:has(Literal:not([value=${allowedVariants}]), TemplateLiteral[expressions.length=0] > TemplateElement:not([value.cooked=${allowedVariants}]))`,
    message:
      'Choose Main (default), Secondary (outline), Quiet (ghost) or Link. See DESIGN.md for destructive variants.',
  },
  {
    selector: `:matches(${button}:has(${linkVariant}):not(:has(${linkSize})), ${button}:has(${linkSize}):not(:has(${linkVariant})))`,
    message: 'Links need size="inline" or size="text".',
  },
  {
    selector: `${tinted} ${button}:matches(:not(:has(JSXAttribute[name.name="variant"])),:has(JSXAttribute[name.name="variant"] Literal[value=/^(default|outline|destructive)$/]),:has(${linkVariant}):not(:has(JSXAttribute[name.name="tone"][value.value="current"])))`,
    message:
      'Use AlertAction or a link with tone="current" on tinted surfaces. A danger card uses destructive-outline.',
  },
];

// RefreshCw identifies calendar sync events. Wiki revision kinds use
// Pencil and RotateCcw. Actions still take those glyphs from ACTIONS.
export const verbImports = {
  name: 'lucide-react',
  importNames: [
    // Lucide exports each glyph by its name, NameIcon and LucideName.
    // Include the older names that still resolve to the same glyph.
    'Trash',
    'Trash2',
    'Pencil',
    'RotateCcw',
    'RefreshCw',
    'PlugZap',
    'PlugZap2',
    'Undo2',
    'CircleX',
    'XCircle',
    'CircleStop',
    'StopCircle',
    'FolderPlus',
    'UserPlus',
    'BookmarkPlus',
    'SearchCheck',
    'ArrowRightLeft',
    'MessageSquareReply',
  ].flatMap((name) => [name, `${name}Icon`, `Lucide${name}`]),
  message: 'Take action icons from ACTIONS in @/components/ui/actions.',
};
