import type * as React from 'react';
import {
  Activity,
  ArrowRightLeft,
  BookmarkPlus,
  CircleStop,
  CircleX,
  Copy,
  Download,
  Eye,
  FolderPlus,
  MessageSquareReply,
  Pencil,
  Play,
  PlugZap,
  Plus,
  PowerOff,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  SearchCheck,
  Settings2,
  Square,
  Trash2,
  Undo2,
  Upload,
  UserPlus,
  Wallet,
  X,
  type LucideIcon,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button, type ButtonPlace } from '@/components/ui/button';

type ActionLook = 'main' | 'secondary' | 'quiet';
type ActionTint = 'destructive';

type ActionEntry = {
  /** Absent only for a verb that is never drawn with a glyph (Cancel, Done). */
  icon?: LucideIcon;
  /** The look of the labelled button; an icon-only one is Quiet. */
  look: ActionLook;
  tint?: ActionTint;
  /** Only where the label is the bare verb everywhere. */
  labelKey?: `actions.${string}`;
  /**
   * Drawn icon-only by its role (DESIGN.md › One look per role): an
   * `IconButton`, never an `ActionButton`.
   */
  iconOnly?: true;
};

/**
 * One entry per verb: its glyph, look and red tint (DESIGN.md › Button ›
 * Which icon). Menu rows, icon buttons and ActionButton take the glyph from
 * here, so a verb never has two. Answers (Approve, Deny, Skip), links and
 * pickers are not verbs; the drafter's Improve is WandButton's.
 */
const ACTIONS = {
  add: { icon: Plus, look: 'secondary' },
  addMember: { icon: UserPlus, look: 'secondary' },
  cancel: { look: 'quiet', labelKey: 'actions.cancel' },
  cancelJob: { icon: CircleX, look: 'quiet', tint: 'destructive' },
  cancelMonitor: { icon: CircleStop, look: 'quiet', tint: 'destructive' },
  close: { icon: X, look: 'main', labelKey: 'actions.close' },
  // CopyButton; Copy link as a dialog's point is CopyButton's Main.
  copy: { icon: Copy, look: 'quiet', labelKey: 'actions.copy', iconOnly: true },
  delete: { icon: Trash2, look: 'quiet', tint: 'destructive' },
  discard: {
    icon: Undo2,
    look: 'quiet',
    tint: 'destructive',
    labelKey: 'actions.discard',
  },
  done: { look: 'main', labelKey: 'actions.done' },
  dontSave: { icon: Undo2, look: 'quiet', tint: 'destructive' },
  // An export in page chrome is `export`, a Secondary with its formats.
  download: {
    icon: Download,
    look: 'quiet',
    labelKey: 'actions.download',
    iconOnly: true,
  },
  edit: { icon: Pencil, look: 'secondary', labelKey: 'actions.edit' },
  export: { icon: Download, look: 'secondary' },
  generate: { icon: Plus, look: 'secondary' },
  import: { icon: Upload, look: 'secondary' },
  newFolder: { icon: FolderPlus, look: 'secondary' },
  preview: { icon: Eye, look: 'secondary' },
  reconnect: {
    icon: PlugZap,
    look: 'secondary',
    labelKey: 'actions.reconnect',
  },
  remove: {
    icon: X,
    look: 'quiet',
    tint: 'destructive',
    labelKey: 'actions.remove',
  },
  reset: { icon: Undo2, look: 'quiet', tint: 'destructive' },
  retry: { icon: RotateCcw, look: 'secondary', labelKey: 'actions.retry' },
  review: { icon: MessageSquareReply, look: 'secondary' },
  run: { icon: Play, look: 'secondary' },
  saveAsPrompt: { icon: BookmarkPlus, look: 'secondary' },
  saveDraft: { icon: Save, look: 'secondary' },
  search: { icon: Search, look: 'secondary' },
  settings: { icon: Settings2, look: 'secondary' },
  // The composer's Stop: the one icon-only Main.
  stop: { icon: Square, look: 'main', iconOnly: true },
  syncNow: { icon: RefreshCw, look: 'secondary', labelKey: 'actions.syncNow' },
  takeOver: { icon: Wallet, look: 'secondary', labelKey: 'actions.takeOver' },
  test: { icon: PlugZap, look: 'secondary' },
  testRetrieval: { icon: SearchCheck, look: 'secondary' },
  transfer: { icon: ArrowRightLeft, look: 'secondary' },
  turnOff: { icon: PowerOff, look: 'quiet', tint: 'destructive' },
  undo: { icon: Undo2, look: 'quiet' },
  viewTrace: { icon: Activity, look: 'secondary' },
} as const satisfies Record<string, ActionEntry>;

type ActionVerb = keyof typeof ACTIONS;

/** The verbs drawn icon-only (Download, Copy, Stop): IconButtons only. */
type IconOnlyVerb = {
  [V in ActionVerb]: (typeof ACTIONS)[V] extends { iconOnly: true } ? V : never;
}[ActionVerb];

type ButtonVerb = Exclude<ActionVerb, IconOnlyVerb>;

type LabelledVerb = {
  [V in ButtonVerb]: (typeof ACTIONS)[V] extends { labelKey: string }
    ? V
    : never;
}[ButtonVerb];

const variants = {
  main: { plain: 'default', destructive: 'destructive' },
  secondary: { plain: 'outline', destructive: 'destructive-outline' },
  quiet: { plain: 'ghost', destructive: 'ghost-destructive' },
} as const;

/** The Button variant a labelled verb draws with (DESIGN.md › Which look). */
function actionVariant(entry: Pick<ActionEntry, 'look' | 'tint'>) {
  return variants[entry.look][entry.tint ?? 'plain'];
}

type ActionButtonProps = Omit<
  React.ComponentProps<typeof Button>,
  'variant' | 'size' | 'shape' | 'tone' | 'asChild' | 'children' | 'place'
> & {
  /** Where it sits; a footer's buttons come from ModalActions. */
  place: Exclude<ButtonPlace, 'footer'>;
} & (
    | { verb: LabelledVerb; label?: string }
    | { verb: Exclude<ButtonVerb, LabelledVerb>; label: string }
  );

/**
 * A labelled button for a verb in ACTIONS: the entry's look, tint and
 * glyph, sized by its place. A Main draws no glyph. For the icon-only form
 * use `IconButton icon={ACTIONS.verb.icon}`; an `iconOnly` verb has no other.
 */
function ActionButton({
  verb,
  label,
  type = 'button',
  ...props
}: ActionButtonProps) {
  const { t } = useTranslation();
  const entry: ActionEntry = ACTIONS[verb];
  const Icon = entry.look === 'main' ? undefined : entry.icon;
  return (
    <Button variant={actionVariant(entry)} type={type} {...props}>
      {Icon ? <Icon aria-hidden="true" /> : null}
      {label ?? (entry.labelKey ? t(entry.labelKey) : null)}
    </Button>
  );
}

export { ACTIONS, ActionButton, actionVariant };
export type { ActionEntry, ActionLook, ActionTint, ActionVerb };
