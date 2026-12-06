import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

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
  });

  it('sends only the fields that are set, the path trimmed', () => {
    expect(
      documentFilterPayload({
        path_prefix: ' contracts/2026/ ',
        date_from: '2026-01-01',
        date_to: '',
      }),
    ).toEqual({ path_prefix: 'contracts/2026/', date_from: '2026-01-01' });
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
});
