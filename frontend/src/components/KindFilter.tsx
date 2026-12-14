import { useLayoutEffect, useRef, useState } from 'react';
import FilterSelect, { type FilterSelectProps } from './FilterSelect';
import { ToggleGroup, ToggleGroupItem } from './ui/toggle-group';

/** Keep the whole track only when it fits beside the usage picker. */
export default function KindFilter<T extends string>(
  props: FilterSelectProps<T>,
) {
  const { value, values, counts, labelOf, onValueChange, ariaLabel } = props;
  const track = useRef<HTMLDivElement>(null);
  const [compact, setCompact] = useState(false);
  useLayoutEffect(() => {
    const node = track.current;
    const host = node?.parentElement;
    if (!host || !node || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() =>
      setCompact(node.scrollWidth > host.clientWidth),
    );
    observer.observe(node);
    observer.observe(host);
    return () => observer.disconnect();
  }, []);
  return (
    <div className="relative min-w-28 flex-1">
      <div
        ref={track}
        inert={compact}
        aria-hidden={compact}
        className={
          compact
            ? 'invisible absolute top-0 left-0 h-0 w-max overflow-hidden'
            : 'flex w-max'
        }
      >
        <ToggleGroup
          type="single"
          value={value}
          onValueChange={(next) => next && onValueChange(next as T)}
          aria-label={ariaLabel}
        >
          {values.map((key) => (
            <ToggleGroupItem key={key} value={key} count={counts[key]}>
              {labelOf(key)}
            </ToggleGroupItem>
          ))}
        </ToggleGroup>
      </div>
      {compact && <FilterSelect {...props} alwaysCount />}
    </div>
  );
}
