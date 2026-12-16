import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import QueuedFollowUps from './QueuedFollowUps';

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

it('shows waiting and applied steering separately from queued follow-ups', async () => {
  await act(async () => {
    root.render(
      <QueuedFollowUps
        queued={[{ id: 'q1', text: 'Ask later', scope: 'chat' }]}
        steering={[
          { id: 's1', text: 'Use blue', applied: false },
          { id: 's2', text: 'Add a table', applied: true },
          {
            id: 's3',
            text: 'Blocked instruction',
            applied: false,
            outcome: 'not_applied',
          },
          {
            id: 's4',
            text: 'Unconfirmed instruction',
            applied: false,
            outcome: 'unconfirmed',
          },
        ]}
        running
        onEdit={vi.fn()}
        onRemove={vi.fn()}
        onSendNow={vi.fn()}
      />,
    );
  });
  expect(container.textContent).toContain(
    'conversation.runControls.steering.waiting',
  );
  expect(container.textContent).toContain(
    'conversation.runControls.steering.applied',
  );
  expect(container.textContent).toContain(
    'conversation.runControls.steering.notApplied',
  );
  expect(container.textContent).toContain(
    'conversation.runControls.steering.unconfirmed',
  );
  expect(container.querySelectorAll('[role=status]')).toHaveLength(1);
  expect(container.textContent).toContain('Ask later');
  expect(container.textContent).not.toContain(
    'conversation.runControls.queue.sendNow',
  );
});

it('announces steering outcomes in one polite live region', async () => {
  await act(async () => {
    root.render(
      <QueuedFollowUps
        queued={[]}
        steering={[
          { id: 's1', text: 'Use blue', applied: false },
          {
            id: 's2',
            text: 'Add a table',
            applied: false,
            outcome: 'not_applied',
          },
        ]}
        running={false}
        onEdit={vi.fn()}
        onRemove={vi.fn()}
        onSendNow={vi.fn()}
      />,
    );
  });
  const regions = container.querySelectorAll('[role=status]');
  expect(regions).toHaveLength(1);
  const region = regions[0];
  expect(region.getAttribute('aria-live')).toBe('polite');
  // The region carries the outcome text and nothing else: edit/remove
  // controls must stay outside so a re-announce does not read them out.
  expect(region.textContent).toContain('Use blue');
  expect(region.textContent).toContain(
    'conversation.runControls.steering.waiting',
  );
  expect(region.textContent).toContain('Add a table');
  expect(region.textContent).toContain(
    'conversation.runControls.steering.notApplied',
  );
  expect(region.querySelector('button')).toBeNull();
});

it('edits, removes, and sends a queued message when idle', async () => {
  const onEdit = vi.fn();
  const onEditingChange = vi.fn();
  const onRemove = vi.fn();
  const onSendNow = vi.fn();
  await act(async () => {
    root.render(
      <QueuedFollowUps
        queued={[{ id: 'q1', text: 'Old text', scope: 'chat' }]}
        steering={[]}
        running={false}
        onEdit={onEdit}
        onEditingChange={onEditingChange}
        onRemove={onRemove}
        onSendNow={onSendNow}
      />,
    );
  });
  await act(async () => {
    container
      .querySelector<HTMLButtonElement>(
        'button[aria-label="conversation.runControls.queue.edit"]',
      )!
      .click();
  });
  expect(onEditingChange).toHaveBeenLastCalledWith('q1', true);
  const input = container.querySelector<HTMLTextAreaElement>('textarea')!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(
      HTMLTextAreaElement.prototype,
      'value',
    )!.set!.call(input, 'New text');
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await act(async () => {
    container
      .querySelector<HTMLButtonElement>('button[type="submit"]')!
      .click();
  });
  expect(onEdit).toHaveBeenCalledWith('q1', 'New text');
  expect(onEditingChange).toHaveBeenLastCalledWith('q1', false);
  await act(async () => {
    container
      .querySelector<HTMLButtonElement>(
        'button[aria-label="conversation.runControls.queue.remove"]',
      )!
      .click();
    container.querySelectorAll<HTMLButtonElement>('button')[0].click();
  });
  expect(onRemove).toHaveBeenCalledWith('q1');
  expect(onSendNow).toHaveBeenCalledWith('q1');
});

it('keeps an edit reserved when its callback changes during completion', async () => {
  const first = vi.fn();
  const second = vi.fn();
  const render = (running: boolean, onEditingChange: typeof first) => (
    <QueuedFollowUps
      queued={[{ id: 'q1', text: 'original', scope: 'chat' }]}
      steering={[]}
      running={running}
      onEditingChange={onEditingChange}
      onEdit={vi.fn()}
      onRemove={vi.fn()}
      onSendNow={vi.fn()}
    />
  );
  await act(async () => root.render(render(true, first)));
  await act(async () => {
    container
      .querySelector<HTMLButtonElement>(
        '[aria-label="conversation.runControls.queue.edit"]',
      )!
      .click();
  });
  expect(first).toHaveBeenCalledWith('q1', true);
  await act(async () => root.render(render(false, second)));
  expect(first).not.toHaveBeenCalledWith('q1', false);
  expect(second).not.toHaveBeenCalled();
  await act(async () => {
    Array.from(container.querySelectorAll('button'))
      .find(
        (button) =>
          button.textContent === 'conversation.runControls.queue.cancel',
      )!
      .click();
  });
  expect(second).toHaveBeenCalledWith('q1', false);
});

it('disables every control while the chat is being switched', async () => {
  const onEdit = vi.fn();
  const onEditingChange = vi.fn();
  const onRemove = vi.fn();
  const onSendNow = vi.fn();
  await act(async () => {
    root.render(
      <QueuedFollowUps
        queued={[{ id: 'q1', text: 'Ask later', scope: 'chat' }]}
        steering={[]}
        running={false}
        disabled
        onEdit={onEdit}
        onEditingChange={onEditingChange}
        onRemove={onRemove}
        onSendNow={onSendNow}
      />,
    );
  });
  const buttons = Array.from(
    container.querySelectorAll<HTMLButtonElement>('button'),
  );
  expect(buttons.length).toBeGreaterThan(0);
  buttons.forEach((button) => expect(button.disabled).toBe(true));
  await act(async () => {
    buttons.forEach((button) => button.click());
  });
  expect(onEdit).not.toHaveBeenCalled();
  expect(onEditingChange).not.toHaveBeenCalled();
  expect(onRemove).not.toHaveBeenCalled();
  expect(onSendNow).not.toHaveBeenCalled();
});

it('shows the original refusal on the restored queue row', async () => {
  await act(async () =>
    root.render(
      <QueuedFollowUps
        queued={[
          {
            id: 'q1',
            text: 'prompt',
            scope: 'chat',
            error: 'Context limit exceeded',
          },
        ]}
        steering={[]}
        running={false}
        onEdit={vi.fn()}
        onRemove={vi.fn()}
        onSendNow={vi.fn()}
      />,
    ),
  );
  expect(container.querySelector('[role="alert"]')?.textContent).toBe(
    'Context limit exceeded',
  );
});

it('offers Ask Next only for unapplied instructions with text', async () => {
  const onAskNext = vi.fn();
  await act(async () => {
    root.render(
      <QueuedFollowUps
        queued={[]}
        steering={[
          {
            id: 'late',
            text: 'Use blue',
            applied: false,
            outcome: 'not_applied',
          },
          { id: 'applied', text: 'Use red', applied: true },
          { id: 'other-tab', text: '', applied: false, outcome: 'not_applied' },
        ]}
        running={false}
        onEdit={vi.fn()}
        onRemove={vi.fn()}
        onSendNow={vi.fn()}
        onAskNext={onAskNext}
      />,
    );
  });
  const buttons = container.querySelectorAll('button');
  expect(buttons).toHaveLength(1);
  expect(buttons[0].textContent).toBe('conversation.runControls.askNext');
  await act(async () => buttons[0].click());
  expect(onAskNext).toHaveBeenCalledWith('late');
});
