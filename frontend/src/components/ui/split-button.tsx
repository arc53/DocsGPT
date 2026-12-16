import { ChevronDown } from 'lucide-react';

import { Button, type ButtonPlace } from '@/components/ui/button';
import { ActionMenu, type MenuOption } from '@/components/ui/dropdown-menu';

type SplitButtonProps = {
  /** The Main's label, text-only (Approve). */
  label: string;
  onClick: () => void;
  /** The chevron half's accessible name. */
  menuLabel: string;
  /** The other ways to do it (Approve, don't ask again). */
  options: MenuOption[];
  /** Where it sits; a footer's buttons come from ModalActions. */
  place: Exclude<ButtonPlace, 'footer'>;
  loading?: boolean;
  disabled?: boolean;
};

/**
 * A Main with a chevron half that opens a menu of its variants (DESIGN.md ›
 * Button › Split button): one filled pill, square where the halves meet,
 * a 1px gap between them that shows the surface. It stands on its own: an answer's row never goes
 * through ActionBar, so it never drops its label.
 */
function SplitButton({
  label,
  onClick,
  menuLabel,
  options,
  place,
  loading = false,
  disabled = false,
}: SplitButtonProps) {
  // No other ways to offer: a plain Main, whole pill and no empty menu.
  if (options.length === 0)
    return (
      <Button
        type="button"
        place={place}
        loading={loading}
        disabled={disabled}
        onClick={onClick}
      >
        {label}
      </Button>
    );
  return (
    <div data-slot="split-button" className="inline-flex shrink-0 gap-px">
      <Button
        type="button"
        place={place}
        loading={loading}
        disabled={disabled}
        onClick={onClick}
        className="rounded-r-none pr-2"
      >
        {label}
      </Button>
      <ActionMenu
        options={options}
        // Icon-only, so its name is its tooltip too (DESIGN.md).
        tooltip={menuLabel}
        trigger={
          <Button
            type="button"
            place={place}
            aria-label={menuLabel}
            disabled={disabled || loading}
            className="rounded-l-none has-[>svg,>[data-slot=button-label]>svg]:pr-2 has-[>svg,>[data-slot=button-label]>svg]:pl-1.5"
          >
            <ChevronDown aria-hidden="true" />
          </Button>
        }
      />
    </div>
  );
}

export { SplitButton };
export type { SplitButtonProps };
