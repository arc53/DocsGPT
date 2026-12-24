import { ACTIONS } from '@/components/ui/actions';
import { Button } from '@/components/ui/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { useSmallScreen } from '@/hooks/useSmallScreen';

/** Keep room for the reason on phone rows, with the same named trigger. */
export default function TeamRowAction({
  action,
  text,
  label,
  onClick,
}: {
  action: 'takeOver' | 'remove';
  text: string;
  label: string;
  onClick: () => void;
}) {
  const Icon = ACTIONS[action].icon;
  const compact = useSmallScreen();
  const destructive = action === 'remove';
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          place="row"
          type="button"
          variant={destructive ? 'ghost-destructive' : 'outline'}
          iconOnly={compact}
          aria-label={label}
          onClick={onClick}
        >
          <Icon aria-hidden />
          {!compact && text}
        </Button>
      </TooltipTrigger>
      {compact && <TooltipContent>{label}</TooltipContent>}
    </Tooltip>
  );
}
