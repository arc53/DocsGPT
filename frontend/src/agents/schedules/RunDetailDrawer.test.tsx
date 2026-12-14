import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { MemoryRouter } from 'react-router-dom';

import '../../locale/i18n';
import type { ScheduleRun } from '../types/schedule';
import RunDetailDrawer from './RunDetailDrawer';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

const run: ScheduleRun = {
  id: 'r1',
  schedule_id: 's1',
  user_id: 'u1',
  agent_id: 'a1',
  status: 'failed',
  scheduled_for: '2026-09-25T09:00:00Z',
  trigger_source: 'cron',
  started_at: '2026-09-25T09:00:00Z',
  finished_at: '2026-09-25T09:01:00Z',
  output: null,
  output_truncated: false,
  error: 'brave_search returned 429',
  error_type: null,
  prompt_tokens: 1120,
  generated_tokens: 84,
  created_at: '2026-09-25T09:00:00Z',
  updated_at: '2026-09-25T09:01:00Z',
};

const content = () =>
  document.querySelector<HTMLElement>('[data-slot="sheet-content"]');

describe('RunDetailDrawer', () => {
  it('opens as a right Sheet with the standard X, not a hand-rolled aside', async () => {
    await act(async () =>
      root.render(<RunDetailDrawer run={run} onClose={vi.fn()} />),
    );
    const panel = content()!;
    expect(panel).not.toBeNull();
    expect(panel.dataset.side).toBe('right');
    expect(panel.getAttribute('role')).toBe('dialog');
    expect(panel.className.split(' ')).toEqual(
      expect.arrayContaining(['bg-background', 'w-full', 'lg:max-w-120']),
    );
    expect(panel.querySelector('[data-slot="sheet-title"]')!.textContent).toBe(
      'Run details',
    );
    expect(panel.querySelector('[aria-label="Close"]')).not.toBeNull();
    expect(document.querySelector('aside')).toBeNull();
    // The title sits in the fixed panel header, beside the X, not the body.
    const header = panel.querySelector('[data-slot="panel-header"]')!;
    expect(header.querySelector('[data-slot="sheet-title"]')).not.toBeNull();
    expect(header.querySelector('[aria-label="Close"]')).not.toBeNull();
  });

  it('labels come from the locale, trigger and status included', async () => {
    await act(async () =>
      root.render(<RunDetailDrawer run={run} onClose={vi.fn()} />),
    );
    const text = content()!.textContent!;
    expect(text).toContain('Scheduled for');
    expect(text).toContain('1120 prompt · 84 generated');
    expect(text).toContain('Scheduled');
    expect(text).toContain('Failed');
  });

  // L9: a code block on the sheet is a filled Card around the mono recipe.
  it('puts the error on a filled Card so it shows on the sheet', async () => {
    await act(async () =>
      root.render(<RunDetailDrawer run={run} onClose={vi.fn()} />),
    );
    const pre = content()!.querySelector('pre')!;
    // The scroll cap sits on an inner scroller inside the Card's padding,
    // so the scrollbar stays clear of the rounded corners.
    const scroller = pre.parentElement!;
    expect(scroller.className.split(' ')).toEqual(
      expect.arrayContaining([
        'scrollbar-overlay',
        'overflow-y-auto',
        'max-h-40',
      ]),
    );
    // ui/code-block CodeBlock maxHeight="sm" (160px).
    expect(pre.dataset.slot).toBe('code-block');
    const card = scroller.parentElement!;
    expect(card.getAttribute('data-slot')).toBe('card');
    expect(card.getAttribute('data-variant')).toBe('filled');
    expect(card.className.split(' ')).toContain('bg-muted');
    expect(card.className.split(' ')).not.toContain('bg-background');
    expect(pre.className.split(' ')).toEqual(
      expect.arrayContaining([
        'font-mono',
        'text-xs',
        'whitespace-pre-wrap',
        'wrap-break-word',
      ]),
    );
  });

  it('uses the default sheet title and a destructive alert', async () => {
    await act(async () =>
      root.render(<RunDetailDrawer run={run} onClose={vi.fn()} />),
    );
    const title = content()!.querySelector('[data-slot="sheet-title"]')!;
    expect(title.className.split(' ')).toEqual(
      expect.arrayContaining(['text-xl', 'leading-tight', 'font-semibold']),
    );
    expect(title.className).not.toContain('text-lg');
    const error = content()!.querySelector('[data-slot="alert"]')!;
    expect(error.textContent).toBe('Error');
    expect(error.getAttribute('data-variant')).toBe('destructive');
  });

  it('titles the error by its label and shows the reason', async () => {
    await act(async () =>
      root.render(
        <RunDetailDrawer
          run={{
            ...run,
            error_type: 'cannot_complete',
            error: 'Step 1 (open the site): no browser tool',
            output: 'Step 1 (open the site): no browser tool',
          }}
          onClose={vi.fn()}
        />,
      ),
    );
    const [error] = Array.from(
      content()!.querySelectorAll('[data-slot="alert"]'),
    );
    expect(error.textContent).toBe("Error (the agent can't do this task)");
    expect(content()!.querySelector('pre')!.textContent).toBe(
      'Step 1 (open the site): no browser tool',
    );
  });

  it('words a pause skip as a reason, not an error, with no detail block', async () => {
    await act(async () =>
      root.render(
        <RunDetailDrawer
          run={{
            ...run,
            status: 'skipped',
            error_type: 'payer_out_of_allowance',
            error: 'payer_out_of_allowance',
            prompt_tokens: 0,
            generated_tokens: 0,
          }}
          onClose={vi.fn()}
        />,
      ),
    );
    const [heading] = Array.from(
      content()!.querySelectorAll('[data-slot="alert"]'),
    );
    expect(heading.getAttribute('data-variant')).toBe('warning');
    expect(heading.textContent).toBe(
      'Skipped (its payer was out of allowance)',
    );
    expect(content()!.querySelector('pre')).toBeNull();
  });

  it('keeps the detail of a run stopped mid-way at the allowance', async () => {
    await act(async () =>
      root.render(
        <RunDetailDrawer
          run={{
            ...run,
            error_type: 'payer_out_of_allowance',
            error: 'Token quota exceeded for the payer',
          }}
          onClose={vi.fn()}
        />,
      ),
    );
    const [heading] = Array.from(
      content()!.querySelectorAll('[data-slot="alert"]'),
    );
    expect(heading.textContent).toBe('Error (its payer was out of allowance)');
    expect(content()!.querySelector('pre')!.textContent).toBe(
      'Token quota exceeded for the payer',
    );
  });

  it('keeps an overlap neutral without a failure alert', async () => {
    await act(async () =>
      root.render(
        <RunDetailDrawer
          run={{
            ...run,
            status: 'skipped',
            error_type: 'overlap',
            error: null,
          }}
          onClose={vi.fn()}
        />,
      ),
    );
    expect(
      content()!.querySelector('[data-status-level="neutral"]'),
    ).not.toBeNull();
    expect(content()!.querySelector('[data-slot="alert"]')).toBeNull();
  });

  it.each([
    'previous run still active',
    'previous run still waiting for an answer',
  ])('preserves why an overlap was skipped: %s', async (error) => {
    await act(async () =>
      root.render(
        <RunDetailDrawer
          run={{ ...run, status: 'skipped', error_type: 'overlap', error }}
          onClose={vi.fn()}
        />,
      ),
    );
    expect(content()!.querySelector('p')!.textContent).toBe(error);
    expect(content()!.querySelector('[data-slot="alert"]')).toBeNull();
  });

  it('keeps the reason for a denied request beside a neutral outcome', async () => {
    await act(async () =>
      root.render(
        <RunDetailDrawer
          run={{
            ...run,
            error_type: 'request_denied',
            error: 'Approval refused',
          }}
          onClose={vi.fn()}
        />,
      ),
    );
    expect(
      content()!.querySelector('[data-status-level="neutral"]')?.textContent,
    ).toBe('Denied');
    expect(content()!.textContent).toContain('Approval refused');
    expect(content()!.querySelector('[data-slot="alert"]')).toBeNull();
  });

  it('closes from the X', async () => {
    const onClose = vi.fn();
    await act(async () =>
      root.render(<RunDetailDrawer run={run} onClose={onClose} />),
    );
    await act(async () =>
      content()!
        .querySelector<HTMLButtonElement>('[aria-label="Close"]')!
        .click(),
    );
    expect(onClose).toHaveBeenCalled();
  });

  it('renders nothing without a run', async () => {
    await act(async () =>
      root.render(<RunDetailDrawer run={null} onClose={vi.fn()} />),
    );
    expect(content()).toBeNull();
  });

  it('links to the run conversation when the run has one', async () => {
    await act(async () =>
      root.render(
        <MemoryRouter>
          <RunDetailDrawer
            run={{ ...run, conversation_id: 'c-42' }}
            onClose={vi.fn()}
          />
        </MemoryRouter>,
      ),
    );
    const link =
      content()!.querySelector<HTMLAnchorElement>('a[href="/c/c-42"]');
    expect(link?.textContent).toContain('Open conversation');
  });

  it('shows no conversation link without one', async () => {
    await act(async () =>
      root.render(<RunDetailDrawer run={run} onClose={vi.fn()} />),
    );
    expect(content()!.querySelector('a[href^="/c/"]')).toBeNull();
  });
});
