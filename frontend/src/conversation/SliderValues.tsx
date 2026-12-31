import { SlidersHorizontal, X } from 'lucide-react';
import { Fragment } from 'react';
import { useTranslation } from 'react-i18next';

import { IconButton } from '../components/ui/icon-button';
import type { SliderValue } from './conversationModels';
import { cn } from '@/lib/utils';

/**
 * The sliders that go with a question and the results they gave: all of what
 * the model is told, a line for each visual. A label is a stranger's text and
 * may run from right to left, so each keeps its direction to itself.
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
  const list = (items: SliderValue[]) =>
    items.map(({ label, value }, index) => (
      <Fragment key={index}>
        {index > 0 && ' · '}
        <span className="inline-block max-w-full">
          <bdi>{label}</bdi> <bdi>{value}</bdi>
        </span>
      </Fragment>
    ));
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
      <div
        className={cn(
          'min-w-0 wrap-anywhere tabular-nums',
          // The message box below it stays on the screen.
          onRemove && 'scrollbar-overlay max-h-[30dvh] overflow-y-auto',
        )}
      >
        {visuals.map((visual) => {
          const own = values.filter((value) => value.visual === visual);
          const results = own.filter(({ result }) => result);
          return (
            <p key={visual}>
              <span className="text-muted-foreground">
                <bdi>{visual}</bdi>:
              </span>{' '}
              {list(own.filter(({ result }) => !result))}
              {results.length > 0 && (
                <>
                  <span aria-hidden="true"> → </span>
                  <span className="sr-only">
                    {t('conversation.sliderValues.results')}:{' '}
                  </span>
                  {list(results)}
                </>
              )}
            </p>
          );
        })}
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
