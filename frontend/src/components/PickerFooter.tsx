import { ACTIONS } from '@/components/ui/actions';
import { ArrowRight } from 'lucide-react';
import type { MouseEvent } from 'react';
import { Link } from 'react-router-dom';

import { Button } from './ui/button';

type PickerFooterProps = {
  /** The settings page the link opens. */
  to: string;
  linkLabel: string;
  /**
   * Fires when the link is followed so the caller can close its popover; a
   * builder with unsaved changes prevents the event and asks first.
   */
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
  /**
   * The shortcut on the right (Upload new, Add tool). Left out where the
   * host can't use it, so the row is the link alone.
   */
  actionLabel?: string;
  actionIcon?: typeof ACTIONS.add.icon;
  onAction?: () => void;
};

/**
 * Shared footer for the pickers (knowledge, tools, prompts): a link to the
 * item's settings page on the left and, when given, a "new" action on the
 * right.
 */
export default function PickerFooter({
  to,
  linkLabel,
  onNavigate,
  actionLabel,
  actionIcon: ActionIcon = ACTIONS.add.icon,
  onAction,
}: PickerFooterProps) {
  return (
    // One row when it fits (link left, action right); on a narrow sheet or a
    // long locale the button wraps under the link.
    <div className="flex flex-wrap items-center justify-between gap-3">
      <Button variant="link" size="inline" asChild>
        <Link to={to} onClick={onNavigate}>
          {linkLabel}
          <ArrowRight aria-hidden="true" />
        </Link>
      </Button>
      {actionLabel && onAction ? (
        // A picker's footer is a footer: lg, as a modal's.
        <Button
          type="button"
          variant="outline"
          place="footer"
          onClick={onAction}
        >
          <ActionIcon />
          {actionLabel}
        </Button>
      ) : null}
    </div>
  );
}
