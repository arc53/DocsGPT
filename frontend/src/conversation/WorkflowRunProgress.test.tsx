import i18n from 'i18next';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeAll, beforeEach, describe, expect, it } from 'vitest';

import en from '../locale/en.json';
import { WorkflowProgress, WorkflowStep } from './conversationModels';
import WorkflowRunProgress from './WorkflowRunProgress';

const testI18n = i18n.createInstance();

beforeAll(async () => {
  await testI18n.use(initReactI18next).init({
    lng: 'en',
    fallbackLng: 'en',
    resources: { en: { translation: en } },
  });
});

const step = (n: number, status: WorkflowStep['status']): WorkflowStep => ({
  nodeId: `n${n}`,
  nodeType: 'agent',
  title: `Step title ${n}`,
  status,
  startedAt: n * 1000,
  endedAt: status === 'running' ? undefined : n * 1000 + 3000,
  detail: status === 'completed' ? `result ${n}` : undefined,
});

// Six done, the seventh working, of 14.
const running: WorkflowProgress = {
  total: 14,
  steps: [
    ...Array.from({ length: 6 }, (_, i) => step(i + 1, 'completed')),
    step(7, 'running'),
  ],
};

const finished: WorkflowProgress = {
  total: 3,
  steps: [1, 2, 3].map((n) => step(n, 'completed')),
};

describe('WorkflowRunProgress', () => {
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
  });

  const render = (
    workflow: WorkflowProgress,
    props: { isStreaming?: boolean; hasAnswerText?: boolean } = {},
  ) =>
    act(() => {
      root.render(
        <I18nextProvider i18n={testI18n}>
          <WorkflowRunProgress workflow={workflow} {...props} />
        </I18nextProvider>,
      );
    });

  const header = () =>
    container.querySelector<HTMLButtonElement>('button[aria-expanded]')!;
  const liveTitles = () =>
    Array.from(
      container.querySelectorAll('[aria-live="polite"] span[title]'),
      (el) => el.textContent,
    );

  it('shows how far the run is and its latest four steps', () => {
    render(running, { isStreaming: true });
    expect(header().textContent).toContain('Step 7 of 14');
    expect(liveTitles()).toEqual([
      'Step title 4',
      'Step title 5',
      'Step title 6',
      'Step title 7',
    ]);
    expect(container.textContent).toContain('result 6');
    expect(
      container
        .querySelector('[data-level=progress]')
        ?.getAttribute('aria-label'),
    ).toBe('Running…');
  });

  it('says only the step number when a branch leaves the count open', () => {
    render({ ...running, total: undefined }, { isStreaming: true });
    expect(header().textContent).toContain('Step 7');
    expect(header().textContent).not.toContain('of');
  });

  it('keeps only the header once the answer streams', () => {
    render(running, { isStreaming: true, hasAnswerText: true });
    expect(container.querySelector('[aria-live="polite"]')).toBeNull();
    expect(header().getAttribute('aria-expanded')).toBe('false');
  });

  it('folds a loop once its items stream and opens to its item count mid-run', () => {
    const looping: WorkflowProgress = {
      total: 2,
      steps: [
        step(1, 'completed'),
        {
          ...step(2, 'running'),
          nodeType: 'loop',
          items: { total: 3, done: 1, failed: 0 },
        },
      ],
    };
    render(looping, { isStreaming: true });
    expect(liveTitles()).toEqual(['Step title 1', 'Step title 2']);

    render(looping, { isStreaming: true, hasAnswerText: true });
    expect(liveTitles()).toEqual([]);
    expect(header().getAttribute('aria-expanded')).toBe('false');

    act(() => header().click());
    const body = document.getElementById(
      header().getAttribute('aria-controls')!,
    )!;
    expect(body.textContent).toContain('Step title 2');
    expect(body.textContent).toContain('1 of 3 items');
  });

  it('sums the run up after it and opens to every step', () => {
    render(finished);
    expect(header().textContent).toContain('3 steps · 5s');
    act(() => header().click());
    expect(header().getAttribute('aria-expanded')).toBe('true');
    const body = document.getElementById(
      header().getAttribute('aria-controls')!,
    )!;
    expect(body.textContent).toContain('Step title 1');
    expect(body.textContent).toContain('result 3');
    expect(
      body.querySelectorAll('[data-level=success][aria-label="Done"]'),
    ).toHaveLength(3);
  });

  it('marks a failed run and shows the step’s error', () => {
    render({
      steps: [{ ...step(1, 'failed'), error: 'model timed out' }],
    });
    expect(header().textContent).toContain('failed');
    expect(container.textContent).toContain('model timed out');
    const body = document.getElementById(
      header().getAttribute('aria-controls')!,
    )!;
    expect(
      body.querySelector('[data-level="danger"]')?.hasAttribute('tabindex'),
    ).toBe(false);
  });

  it('names the failed step for keyboard users when the header is compact', () => {
    render({
      steps: [
        step(1, 'completed'),
        { ...step(2, 'failed'), title: 'Read Q1/Q2' },
      ],
    });
    const description = header().getAttribute('aria-describedby');
    expect(document.getElementById(description!)?.textContent).toBe(
      'Failed at Read Q1/Q2',
    );
    const mark = header().querySelector('[data-level="danger"]');
    expect(mark?.getAttribute('aria-label')).toBe('failed');
    expect(mark?.hasAttribute('tabindex')).toBe(false);
    render(finished);
    expect(header().hasAttribute('aria-describedby')).toBe(false);
  });

  // Stop ends the stream with a step still marked running.
  it('shows a step a stop cut short as unfinished, not working', () => {
    render(running);
    act(() => header().click());
    const body = document.getElementById(
      header().getAttribute('aria-controls')!,
    )!;
    expect(body.querySelector('[role="status"]')).toBeNull();
    expect(body.querySelector('.shimmer-text')).toBeNull();
    expect(body.textContent).not.toMatch(/Step title 7\d/);
  });

  it('says which attempt a retrying step is on', () => {
    render(
      {
        steps: [
          {
            ...step(1, 'running'),
            attempt: 2,
            maxAttempts: 3,
            retryError: 'upstream 503',
          },
        ],
      },
      { isStreaming: true },
    );
    expect(container.textContent).toContain(
      'Retrying · attempt 2 of 3 · upstream 503',
    );
  });

  it('counts the attempts of a step that ran more than once', () => {
    render({ steps: [{ ...step(1, 'completed'), attempts: 2 }] });
    act(() => header().click());
    expect(container.textContent).toContain('2 attempts');
    expect(container.textContent).not.toContain('Retrying');
  });

  it('renders nothing before the first step', () => {
    render({ steps: [] }, { isStreaming: true });
    expect(container.innerHTML).toBe('');
  });
});
