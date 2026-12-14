import FittingTrack from './FittingTrack';
import FilterSelect, { type FilterSelectProps } from './FilterSelect';
import { ToggleGroup, ToggleGroupItem } from './ui/toggle-group';

/** Keep the whole track only when it fits beside the usage picker. */
export default function KindFilter<T extends string>(
  props: FilterSelectProps<T>,
) {
  const { value, values, counts, labelOf, onValueChange, ariaLabel } = props;
  return (
    <div className="min-w-28 flex-1">
      <FittingTrack picker={<FilterSelect {...props} alwaysCount />}>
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
      </FittingTrack>
    </div>
  );
}
