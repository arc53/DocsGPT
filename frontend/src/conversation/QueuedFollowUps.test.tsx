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
  expect(container.querySelectorAll('[role=status]')).toHaveLength(4);
  expect(container.textContent).toContain('Ask later');
  expect(container.textContent).not.toContain(
    'conversation.runControls.queue.sendNow',
  );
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
