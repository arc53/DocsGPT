import type { LucideIcon } from 'lucide-react';
import { useLayoutEffect, useRef, useState } from 'react';
import { Button } from '@/components/ui/button';
import {
  Tooltip,
  TooltipTrigger,
  TooltipContent,
} from '@/components/ui/tooltip';

/** The row keeps one focus target when a phone or a narrow panel hides its action label. */
export default function RowAction({
  label,
  icon: Icon,
  onClick,
  disabled,
}: {
  label: string;
  icon: LucideIcon;
  onClick: () => void;
  disabled?: boolean;
}) {
  const ref = useRef<HTMLButtonElement>(null);
  const [compact, setCompact] = useState(false);
  useLayoutEffect(() => {
    const row = ref.current?.closest('li,[data-schedule-id],[data-log-id]');
    if (!row || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(([entry]) => {
      const width =
        entry.borderBoxSize?.[0]?.inlineSize ?? entry.contentRect.width;
      setCompact(width > 0 && width < 640);
    });
    observer.observe(row);
    return () => observer.disconnect();
  }, []);
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          ref={ref}
          type="button"
          place="row"
          variant="outline"
          disabled={disabled}
          iconOnly={compact}
          aria-label={compact ? label : undefined}
          onClick={onClick}
        >
          <Icon aria-hidden />
          {!compact && label}
        </Button>
      </TooltipTrigger>
      {compact && <TooltipContent>{label}</TooltipContent>}
    </Tooltip>
  );
}
