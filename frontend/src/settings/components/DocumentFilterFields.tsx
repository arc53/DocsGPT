import { CalendarIcon } from 'lucide-react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Button } from '../../components/ui/button';
import { Calendar } from '../../components/ui/calendar';
import { calendarLocale } from '../../components/ui/calendar-locale';
import { FormField, useFormFieldControl } from '../../components/ui/form-field';
import { Input } from '../../components/ui/input';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '../../components/ui/popover';
import { SectionHeader } from '../../components/ui/section-header';
import { formatDateOnly } from '../../utils/dateTimeUtils';
import type { StoreCapabilities } from './RetrievalOptions';

/**
 * A document filter as the form holds it (M08, D28): words of the document's
 * name (D41: title, file name or path), a path prefix and an origin-date
 * range, each `''` while unset. Dates are `YYYY-MM-DD`.
 */
export type DocumentFilterValue = {
  name_contains: string;
  path_prefix: string;
  date_from: string;
  date_to: string;
};

export const EMPTY_DOCUMENT_FILTER: DocumentFilterValue = {
  name_contains: '',
  path_prefix: '',
  date_from: '',
  date_to: '',
};

/** The `filter` a retrieval test sends: the fields that are set. */
export type DocumentFilterPayload = Partial<DocumentFilterValue>;

/**
 * The `filter` body for POST /api/sources/<id>/search, with only the fields
 * that are set, or null when none is (the test then runs unfiltered).
 *
 * @param value The form's filter.
 */
export function documentFilterPayload(
  value: DocumentFilterValue,
): DocumentFilterPayload | null {
  const payload: DocumentFilterPayload = {};
  const name = value.name_contains.trim();
  if (name) payload.name_contains = name;
  const path = value.path_prefix.trim();
  if (path) payload.path_prefix = path;
  if (value.date_from) payload.date_from = value.date_from;
  if (value.date_to) payload.date_to = value.date_to;
  return Object.keys(payload).length ? payload : null;
}

/**
 * Whether a filter runs after the search on this store: one without
 * `filtered_search` searches a wider pool and filters the hits afterwards.
 * False while the store is unknown.
 */
export function filterRunsAfterSearch(
  storeCapabilities: StoreCapabilities,
): boolean {
  return !!storeCapabilities && !storeCapabilities.includes('filtered_search');
}

/** `YYYY-MM-DD` as a local Date (no time-zone drift for the calendar). */
function parseDay(value: string): Date | undefined {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!m) return undefined;
  return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
}

/** A local Date as `YYYY-MM-DD`. */
function formatDay(day: Date): string {
  const m = String(day.getMonth() + 1).padStart(2, '0');
  const d = String(day.getDate()).padStart(2, '0');
  return `${day.getFullYear()}-${m}-${d}`;
}

type DayPickerProps = {
  value: string;
  onChange: (next: string) => void;
  placeholder: string;
  // Days before / after these are disabled (the other end of the range).
  min?: string;
  max?: string;
  id?: string;
};

/**
 * A combobox field that opens a Calendar. Picking the chosen day again
 * clears it, back to the placeholder. Takes its id and aria wiring from the
 * FormField around it.
 */
function DayPicker({
  value,
  onChange,
  placeholder,
  min,
  max,
  id,
}: DayPickerProps) {
  const { i18n } = useTranslation();
  const [open, setOpen] = useState(false);
  const control = useFormFieldControl<{
    id?: string;
    'aria-describedby'?: string;
  }>({ id });
  const selected = parseDay(value);
  const before = min ? parseDay(min) : undefined;
  const after = max ? parseDay(max) : undefined;
  return (
    // `modal`: it opens inside the Test retrieval Modal.
    <Popover open={open} onOpenChange={setOpen} modal>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="combobox"
          size="field"
          role="combobox"
          aria-expanded={open}
          data-placeholder={value ? undefined : ''}
          className="w-full justify-start"
          {...control}
        >
          <CalendarIcon className="opacity-70" />
          {value ? formatDateOnly(value) : placeholder}
        </Button>
      </PopoverTrigger>
      <PopoverContent className="w-auto p-0" align="start">
        <Calendar
          mode="single"
          locale={calendarLocale(i18n?.language)}
          selected={selected}
          defaultMonth={selected}
          disabled={[
            ...(before ? [{ before }] : []),
            ...(after ? [{ after }] : []),
          ]}
          onSelect={(day) => {
            onChange(day ? formatDay(day) : '');
            setOpen(false);
          }}
          captionLayout="dropdown"
        />
      </PopoverContent>
    </Popover>
  );
}

type DocumentFilterFieldsProps = {
  value: DocumentFilterValue;
  onChange: (next: DocumentFilterValue) => void;
  // The vector store's capabilities: without `filtered_search` a line says
  // the filter runs after the search.
  storeCapabilities?: StoreCapabilities;
};

/**
 * The Test retrieval "Filter" row (M08): words of the document's name, the
 * path a document's path starts with and its origin-date range. Every store can filter; one without
 * `filtered_search` does it after a wider search, which a muted line says.
 */
export default function DocumentFilterFields({
  value,
  onChange,
  storeCapabilities,
}: DocumentFilterFieldsProps) {
  const { t } = useTranslation();
  const tr = (key: string) => t(`settings.sources.testRetrieval.filter.${key}`);
  const set = (patch: Partial<DocumentFilterValue>) =>
    onChange({ ...value, ...patch });

  return (
    <div className="flex flex-col gap-3">
      <SectionHeader as="h3" size="sm" title={tr('title')} />
      <div className="grid gap-x-2 gap-y-5 pt-1 sm:grid-cols-2">
        <Input
          label={tr('name')}
          value={value.name_contains}
          onChange={(e) => set({ name_contains: e.target.value })}
        />
        <Input
          label={tr('path')}
          value={value.path_prefix}
          className="font-mono"
          onChange={(e) => set({ path_prefix: e.target.value })}
        />
        <FormField label={tr('from')}>
          <DayPicker
            value={value.date_from}
            max={value.date_to || undefined}
            placeholder={tr('anyDate')}
            onChange={(date_from) => set({ date_from })}
          />
        </FormField>
        <FormField label={tr('to')}>
          <DayPicker
            value={value.date_to}
            min={value.date_from || undefined}
            placeholder={tr('anyDate')}
            onChange={(date_to) => set({ date_to })}
          />
        </FormField>
      </div>
      {filterRunsAfterSearch(storeCapabilities) && (
        <p className="text-muted-foreground text-xs">{tr('afterSearch')}</p>
      )}
    </div>
  );
}
