import { SlidersHorizontal, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { IconButton } from '../components/ui/icon-button';
import type { SliderValue } from './conversationModels';
import { cn } from '@/lib/utils';

/**
 * The sliders that go with a question: all of what the model is told, a line
 * for each visual. A label is a stranger's text and may run from right to left,
 * so each keeps its direction to itself.
 */
export default function SliderValues({
  values,
  onRemove,
  className,
}: {
  values: SliderValue[];
  /** Before the question is sent. */
  onRemove?: () => void;
  className?: string;
}) {
  const { t } = useTranslation();
  const visuals = [...new Set(values.map(({ visual }) => visual))];
  return (
    <div
      data-slot="slider-values"
      className={cn(
        'bg-answer-surface text-foreground flex items-center gap-2 rounded-xl p-2 text-sm',
        className,
      )}
    >
      <div className="bg-primary rounded-lg p-1.5">
        <SlidersHorizontal
          aria-label={t('conversation.sliderValues.label')}
          className="text-primary-foreground size-3.75"
        />
      </div>
      <div className="min-w-0 wrap-anywhere tabular-nums">
        {visuals.map((visual) => (
          <p key={visual}>
            <span className="text-muted-foreground">
              <bdi>{visual}</bdi>:
            </span>
            {values
              .filter((value) => value.visual === visual)
              .map(({ label, value }, index) => (
                <span key={index}>
                  {index ? ' · ' : ' '}
                  <bdi>{label}</bdi> <bdi>{value}</bdi>
                </span>
              ))}
          </p>
        ))}
      </div>
      {onRemove && (
        <IconButton
          place="row"
          variant="ghost-muted"
          label={t('conversation.sliderValues.remove')}
          icon={X}
          onClick={onRemove}
        />
      )}
    </div>
  );
}
