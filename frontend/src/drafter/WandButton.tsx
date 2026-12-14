import { WandSparkles } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { IconButton } from '@/components/ui/icon-button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';

/**
 * The drafter's entry button: "Draft" on an empty form, "Improve" on a filled
 * one ("Write" for an empty prompt), "Resume" while a guided build is
 * unfinished, with the WandSparkles icon, as a neutral outline pill in page
 * chrome. Its open panel shows only through aria-expanded.
 * With `compactOnPhone` it is an icon-only button below `sm`, so a toolbar
 * row with three other buttons still fits a phone.
 *
 * Args:
 *   mode: `draft` (empty form), `improve` (filled form), `write` (an empty
 *     prompt) or `resume` (a build left halfway).
 *   label: The accessible name and tooltip when they say more than the
 *     button's word ("Resume drafting: step 3 of 4").
 *   onClick: Opens the drafter.
 *   open: Whether the panel it opens is open (aria-expanded).
 *   compactOnPhone: Icon only below `sm`.
 */
export function WandButton({
  mode,
  label,
  onClick,
  open,
  compactOnPhone = false,
  compact = false,
  measuring = false,
}: {
  mode: 'draft' | 'improve' | 'write' | 'resume';
  label?: string;
  onClick: () => void;
  open?: boolean;
  compactOnPhone?: boolean;
  compact?: boolean;
  measuring?: boolean;
}) {
  const { t } = useTranslation();
  const word =
    mode === 'draft'
      ? t('drafter.build')
      : mode === 'write'
        ? t('drafter.prompt.write')
        : mode === 'resume'
          ? t('drafter.agent.build.resume')
          : t('drafter.improve');
  const button = (
    <Button
      place="chrome"
      type="button"
      variant="outline"

      className={compactOnPhone ? 'hidden sm:inline-flex' : undefined}
      aria-label={label ?? (compact ? word : undefined)}
      iconOnly={compact}
      aria-expanded={open}
      data-drafter-entry={measuring ? undefined : ''}
      onClick={onClick}
    >
      <WandSparkles className="text-primary" />
      {!compact && word}
    </Button>
  );
  if (measuring) return button;
  return (
    <>
      {compactOnPhone && (
        <IconButton
          place="chrome"
          variant="outline"

          className="sm:hidden"
          label={label ?? word}

          aria-expanded={open}
          data-drafter-entry=""
          onClick={onClick}
        >
          <WandSparkles className="text-primary" />
        </IconButton>
      )}
      {/* Always the same wrapper, only the tip comes and goes: Resume
          turning into Build must keep the button's node, or a docked panel
          closing can't give focus back to it. */}
      <Tooltip>
        <TooltipTrigger asChild>{button}</TooltipTrigger>
        {(label || compact) && (
          <TooltipContent side="bottom">{label ?? word}</TooltipContent>
        )}
      </Tooltip>
    </>
  );
}

/**
 * The page's wand, the one showing at this width (the phone's icon button or
 * the labelled pill): where focus goes when what opened the drafter leaves
 * the page, such as the agent's phone strip as its Next opens the sheet.
 */
export function wandEntry(): HTMLElement | undefined {
  return Array.from(
    document.querySelectorAll<HTMLElement>('[data-drafter-entry]'),
  ).find((el) => el.checkVisibility?.() !== false);
}
