import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

const ui = vi.hoisted(() => ({ language: 'en' }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
    i18n: { language: ui.language },
  }),
}));

import { calendarLocale } from '../../components/ui/calendar-locale';
import DocumentFilterFields, {
  type DocumentFilterValue,
  EMPTY_DOCUMENT_FILTER,
  documentFilterPayload,
  filterRunsAfterSearch,
} from './DocumentFilterFields';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('documentFilterPayload', () => {
  it('sends nothing for an empty filter', () => {
    expect(documentFilterPayload(EMPTY_DOCUMENT_FILTER)).toBeNull();
    expect(
      documentFilterPayload({ ...EMPTY_DOCUMENT_FILTER, path_prefix: '  ' }),
    ).toBeNull();
    expect(
      documentFilterPayload({ ...EMPTY_DOCUMENT_FILTER, name_contains: '  ' }),
    ).toBeNull();
  });

  it('sends only the fields that are set, the path trimmed', () => {
    expect(
      documentFilterPayload({
        name_contains: '',
        path_prefix: ' contracts/2026/ ',
        date_from: '2026-01-01',
        date_to: '',
      }),
    ).toEqual({ path_prefix: 'contracts/2026/', date_from: '2026-01-01' });
  });

  it('sends the name trimmed', () => {
    expect(
      documentFilterPayload({
        ...EMPTY_DOCUMENT_FILTER,
        name_contains: '  X-1241241 manual ',
      }),
    ).toEqual({ name_contains: 'X-1241241 manual' });
  });
});

describe('filterRunsAfterSearch', () => {
  it('is true only on a known store without filtered_search', () => {
    expect(filterRunsAfterSearch([])).toBe(true);
    expect(filterRunsAfterSearch(['score_threshold'])).toBe(true);
    expect(filterRunsAfterSearch(['filtered_search'])).toBe(false);
    expect(filterRunsAfterSearch(null)).toBe(false);
    expect(filterRunsAfterSearch(undefined)).toBe(false);
  });
});

describe('DocumentFilterFields', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    document.body.innerHTML = '';
    ui.language = 'en';
  });

  const render = (value: DocumentFilterValue, onChange = vi.fn()) => {
    act(() => {
      root.render(<DocumentFilterFields value={value} onChange={onChange} />);
    });
    return onChange;
  };

  const dateTriggers = () =>
    Array.from(
      container.querySelectorAll<HTMLButtonElement>('[role="combobox"]'),
    );

  it('puts the name field first in the row and edits name_contains', () => {
    const onChange = render(EMPTY_DOCUMENT_FILTER);
    const inputs = Array.from(
      container.querySelectorAll<HTMLInputElement>('input'),
    );
    const name = inputs[0];
    expect(name.labels?.[0]?.textContent).toBe(
      'settings.sources.testRetrieval.filter.name',
    );
    expect(inputs[1].labels?.[0]?.textContent).toBe(
      'settings.sources.testRetrieval.filter.path',
    );
    const setValue = Object.getOwnPropertyDescriptor(
      HTMLInputElement.prototype,
      'value',
    )?.set;
    act(() => {
      setValue?.call(name, 'X1241241');
      name.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(onChange).toHaveBeenLastCalledWith({
      ...EMPTY_DOCUMENT_FILTER,
      name_contains: 'X1241241',
    });
  });

  it('labels both date fields and shows "Any date" while unset', () => {
    render(EMPTY_DOCUMENT_FILTER);
    const [from, to] = dateTriggers();
    expect(from.textContent).toContain(
      'settings.sources.testRetrieval.filter.anyDate',
    );
    expect(from.hasAttribute('data-placeholder')).toBe(true);
    expect(from.getAttribute('data-size')).toBe('field');
    // The FormField label points at the trigger.
    expect(from.labels?.[0]?.textContent).toBe(
      'settings.sources.testRetrieval.filter.from',
    );
    expect(to.labels?.[0]?.textContent).toBe(
      'settings.sources.testRetrieval.filter.to',
    );
  });

  it('shows a set date and picks a day from the calendar', () => {
    const onChange = render({
      ...EMPTY_DOCUMENT_FILTER,
      date_from: '2026-03-10',
    });
    const [from] = dateTriggers();
    expect(from.textContent).toContain('10/03/2026');
    expect(from.hasAttribute('data-placeholder')).toBe(false);

    act(() => {
      from.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
      from.click();
    });
    const day = Array.from(
      document.body.querySelectorAll<HTMLButtonElement>('button[data-day]'),
    ).find((b) => b.textContent === '12');
    expect(day).toBeDefined();
    act(() => day!.click());
    expect(onChange).toHaveBeenLastCalledWith({
      ...EMPTY_DOCUMENT_FILTER,
      date_from: '2026-03-12',
    });
  });

  it("shows the calendar's months, weekdays and labels in the UI language", () => {
    ui.language = 'de';
    render({ ...EMPTY_DOCUMENT_FILTER, date_from: '2026-03-10' });
    const [from] = dateTriggers();
    act(() => {
      from.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
      from.click();
    });
    const month = document.body.querySelector<HTMLSelectElement>(
      'select[aria-label="Monat auswählen"]',
    );
    expect(month).not.toBeNull();
    // CLDR's short stand-alone German name, not the English "Mar".
    expect(month!.selectedOptions[0].textContent).toBe('Mär');
    const weekdays = Array.from(
      document.body.querySelectorAll('th[scope="col"]'),
    ).map((th) => th.textContent);
    // Monday first, as German weeks start.
    expect(weekdays[0]).toBe('Mo');
    expect(
      document.body.querySelector('button[aria-label="Zum nächsten Monat"]'),
    ).not.toBeNull();
  });
});

describe('calendarLocale', () => {
  it('maps each app language to its Calendar locale, en-GB otherwise', () => {
    expect(calendarLocale('de').code).toBe('de');
    expect(calendarLocale('fr').code).toBe('fr');
    expect(calendarLocale('ja').code).toBe('ja');
    expect(calendarLocale('jp').code).toBe('ja');
    expect(calendarLocale('zh').code).toBe('zh-CN');
    expect(calendarLocale('zh-TW').code).toBe('zh-TW');
    expect(calendarLocale('en').code).toBe('en-GB');
    expect(calendarLocale('pt-BR').code).toBe('en-GB');
    expect(calendarLocale(undefined).code).toBe('en-GB');
  });
});
