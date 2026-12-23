import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const service = vi.hoisted(() => ({
  get: vi.fn(),
  answer: vi.fn(),
  cancel: vi.fn(),
}));
vi.mock('../api/services/personRequestsService', async (importOriginal) => {
  const actual =
    await importOriginal<
      typeof import('../api/services/personRequestsService')
    >();
  return { ...actual, default: service };
});
// Settling a request refetches the "Waiting for you" list.
vi.mock('../api/services/activityService', () => ({
  default: { waitingForYou: vi.fn().mockResolvedValue({ items: [] }) },
}));
vi.mock('./useRunArtifacts', () => ({
  useRunArtifacts: () => ({ items: [], failed: false, retry: () => {} }),
}));

import '../locale/i18n';

import { TooltipProvider } from '@/components/ui/tooltip';

import { PersonRequestError } from '../api/services/personRequestsService';
import notificationsReducer, {
  sseEventReceived,
} from '../notifications/notificationsSlice';
import {
  type ChatRequestView,
  readChatRequest,
} from '../personRequests/chatRequest';
import type { PersonRequest } from '../personRequests/types';
import ConversationBubble from './ConversationBubble';
import type { WorkflowProgress } from './conversationModels';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const NOW = new Date().toISOString();
const LATER = new Date(Date.now() + 3 * 86_400_000).toISOString();

/** The chat's card, as the stream and the stored message carry it. */
const CARD: ChatRequestView = {
  id: 'r1',
  status: 'open',
  title: 'Approve refund over €500',
  deadline: LATER,
  kind: 'step',
  message: 'Refund €640.00 to Halvorsen Logistics for invoice INV-20418.',
  answers: [
    { label: 'Approve', sourceHandle: 'approve' },
    { label: 'Reject', sourceHandle: 'reject' },
  ],
  fields: [
    {
      key: 'refund_amount',
      label: 'Refund amount',
      type: 'number',
      default: '640',
      options: [],
    },
  ],
  created_at: NOW,
  node_id: 'ask',
  workflow_run_id: 'run-1',
  ask: { mode: 'roles', role: 'admin', configured_mode: 'roles' },
  asked: [
    { user_id: 'dana', label: 'dana@meridian.test' },
    { user_id: 'lena', label: 'lena@meridian.test' },
  ],
  workspace: { id: 't1', name: 'Customer Support' },
  you_are_asked: true,
};

/** The request's detail (`GET /api/person_requests/r1`), as Dana reads it. */
const OPEN: PersonRequest = {
  id: 'r1',
  kind: 'step',
  status: 'open',
  title: CARD.title,
  message: CARD.message!,
  answers: CARD.answers!,
  fields: CARD.fields!,
  details: {},
  workspace: CARD.workspace!,
  source: {
    kind: 'workflow',
    name: 'Refund Desk',
    agent_id: 'a1',
    workflow_id: 'w1',
  },
  asked: CARD.asked!,
  ask: { mode: 'roles', role: 'admin' },
  starter: { user_id: 'dana', label: 'dana@meridian.test' },
  trigger: 'app',
  deadline: LATER,
  created_at: NOW,
  closed_at: null,
  answer: null,
  answered_by: null,
  answered_at: null,
  comment: null,
  field_values: null,
  you: { asked: true, is_starter: true, can_answer: true, can_cancel: true },
};

const ANSWERED_BY_LENA: PersonRequest = {
  ...OPEN,
  status: 'answered',
  answer: { id: 'approve', label: 'Approve', is_first: true },
  answered_by: { user_id: 'lena', label: 'lena@meridian.test' },
  answered_at: NOW,
  closed_at: NOW,
  comment: 'Duplicate confirmed.',
  you: { ...OPEN.you, can_answer: false, can_cancel: false },
};

// Julia started the run; the Admins (Dana, Lena) answer it.
const JULIA_SEES: PersonRequest = {
  ...OPEN,
  starter: { user_id: 'julia', label: 'julia@meridian.test' },
  you: { asked: false, is_starter: true, can_answer: false, can_cancel: true },
};

const tokenFor = (sub: string) => `x.${btoa(JSON.stringify({ sub }))}.y`;

let container: HTMLDivElement;
let root: Root;
let store: ReturnType<typeof makeStore>;

const makeStore = (sub: string | null = 'dana') =>
  configureStore({
    reducer: {
      preference: () => ({
        token: sub === null ? null : tokenFor(sub),
        selectedDocs: [],
        ttsAvailable: false,
      }),
      notifications: notificationsReducer,
    },
  });

beforeEach(() => {
  for (const fn of Object.values(service)) fn.mockReset();
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  store = makeStore();
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

const render = async (
  props: Partial<Parameters<typeof ConversationBubble>[0]> = {},
) =>
  act(async () =>
    root.render(
      <Provider store={store}>
        <TooltipProvider>
          <ConversationBubble
            type="ANSWER"
            message=""
            workflowRunId="run-1"
            personRequest={CARD}
            {...props}
          />
        </TooltipProvider>
      </Provider>,
    ),
  );

const text = () => container.textContent ?? '';
const card = () =>
  container.querySelector<HTMLElement>('[data-testid="person-request-card"]');
const record = () =>
  container.querySelector<HTMLElement>('[data-testid="person-request-record"]');
const button = (label: string, scope: ParentNode = container) =>
  Array.from(scope.querySelectorAll<HTMLButtonElement>('button')).find(
    (b) =>
      b.textContent?.trim() === label || b.getAttribute('aria-label') === label,
  ) as HTMLButtonElement;
const type = async (
  el: HTMLInputElement | HTMLTextAreaElement,
  value: string,
) =>
  act(async () => {
    const proto =
      el instanceof HTMLTextAreaElement
        ? HTMLTextAreaElement.prototype
        : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value')!.set!.call(el, value);
    el.dispatchEvent(new Event('input', { bubbles: true }));
  });

describe('the request card: the person chatting is asked', () => {
  it('shows the message, one button per answer (all outlined) and who else is asked', async () => {
    service.get.mockResolvedValue(OPEN);
    await render();
    expect(service.get).toHaveBeenCalledWith('r1', tokenFor('dana'));
    expect(card()).not.toBeNull();
    expect(text()).toContain('Approve refund over €500');
    expect(text()).toContain('Needs your answer');
    expect(text()).toContain('Refund €640.00 to Halvorsen Logistics');
    expect(text()).toContain('Also asked: lena@meridian.test · answer by');
    const approve = button('Approve');
    const reject = button('Reject');
    expect(approve.dataset.variant).toBe('outline');
    expect(reject.dataset.variant).toBe('outline');
    expect(approve.dataset.size).toBe('sm');
    // Details holds the fields; closed at first.
    expect(card()!.querySelector('input')).toBeNull();
    expect(button('Details').getAttribute('aria-expanded')).toBe('false');
  });

  it('names at most three others asked and counts the rest', async () => {
    const asked = ['dana', 'julia', 'lena', 'omar', 'sven'].map((id) => ({
      user_id: id,
      label: `${id}@meridian.test`,
    }));
    service.get.mockResolvedValue({ ...OPEN, asked });
    await render({ personRequest: { ...CARD, asked } });
    expect(text()).toContain(
      'Also asked: julia@meridian.test, lena@meridian.test, omar@meridian.test, and 1 more · answer by',
    );
  });

  it('shows the state as a Badge from sm up and as a named warning mark on a phone', async () => {
    service.get.mockResolvedValue(OPEN);
    await render();
    const badge = card()!.querySelector('[data-slot="badge"]')!;
    expect(badge.textContent).toBe('Needs your answer');
    expect(badge.className).toMatch(/(^| )hidden( |$)/);
    expect(badge.className).toContain('sm:inline-flex');
    const mark = card()!.querySelector(
      '[data-slot=status-mark][data-level=warning]',
    )!;
    expect(mark.className).toContain('sm:hidden');
    expect(mark.getAttribute('aria-label')).toBe('Needs your answer');
  });

  it('the record takes focus and says what happened once answered here', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockResolvedValue({
      ...ANSWERED_BY_LENA,
      answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
    });
    await render();
    const approve = button('Approve');
    approve.focus();
    await act(async () => approve.click());
    expect(document.activeElement).toBe(record());
    expect(record()!.querySelector('[role="status"]')!.textContent).toContain(
      'You answered',
    );
  });

  it('folds into "Nobody answered in time" when the deadline passes', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
    try {
      const soon = new Date(Date.now() + 60_000).toISOString();
      service.get.mockResolvedValue({ ...OPEN, deadline: soon });
      await render({ personRequest: { ...CARD, deadline: soon } });
      expect(button('Approve')).toBeDefined();
      await act(async () => vi.advanceTimersByTime(61_000));
      expect(button('Approve')).toBeUndefined();
      expect(record()!.textContent).toContain('Nobody answered in time');
    } finally {
      vi.useRealTimers();
    }
  });

  it('answers with the fields from Details and the comment, then folds into "You answered"', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockResolvedValue({
      ...ANSWERED_BY_LENA,
      answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
      comment: 'Billed twice.',
    });
    await render();
    await act(async () => button('Details').click());
    const amount = card()!.querySelector('input') as HTMLInputElement;
    expect(amount.value).toBe('640');
    expect(text()).toContain('Comment (optional)');
    await type(amount, '600');
    await type(card()!.querySelector('textarea')!, 'Billed twice.');
    await act(async () => button('Approve').click());
    expect(service.answer).toHaveBeenCalledWith(
      'r1',
      {
        answer: 'approve',
        comment: 'Billed twice.',
        field_values: { refund_amount: '600' },
      },
      tokenFor('dana'),
    );
    expect(card()).toBeNull();
    expect(record()!.textContent).toContain('You answered “Approve” at');
    expect(record()!.textContent).toContain('“Billed twice.”');
  });

  it('does not send a number field that is not a number', async () => {
    service.get.mockResolvedValue(OPEN);
    await render();
    await act(async () => button('Details').click());
    await type(card()!.querySelector('input')!, 'six hundred');
    await act(async () => button('Approve').click());
    expect(service.answer).not.toHaveBeenCalled();
    expect(text()).toContain('Enter a number.');
  });

  it('says who was first when the answer comes too late (409 already_answered)', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockRejectedValue(
      new PersonRequestError(
        409,
        'Someone answered this request first.',
        'already_answered',
        { request: ANSWERED_BY_LENA },
      ),
    );
    await render();
    await act(async () => button('Reject').click());
    expect(card()).toBeNull();
    expect(record()!.textContent).toContain(
      'lena@meridian.test answered “Approve” at',
    );
    expect(record()!.textContent).toContain('“Duplicate confirmed.”');
    expect(record()!.textContent).toContain(
      'Someone answered this request first.',
    );
  });

  it('says it expired when the answer comes past the deadline', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockRejectedValue(
      new PersonRequestError(409, 'Expired.', 'expired', {
        request: { ...OPEN, status: 'expired', closed_at: NOW },
      }),
    );
    await render();
    await act(async () => button('Approve').click());
    expect(record()!.textContent).toContain('Nobody answered in time');
  });

  it('says it was cancelled, and that the run stopped there', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockRejectedValue(
      new PersonRequestError(409, 'Cancelled.', 'cancelled', {
        request: { ...OPEN, status: 'cancelled', closed_at: NOW },
      }),
    );
    await render();
    await act(async () => button('Approve').click());
    expect(record()!.textContent).toContain('Cancelled at');
    expect(record()!.textContent).toContain('The run stopped at this step.');
  });

  it('takes the buttons away when the person may no longer answer (not_allowed)', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockRejectedValue(
      new PersonRequestError(403, 'Not allowed.', 'not_allowed', {
        request: { ...OPEN, you: { ...OPEN.you, can_answer: false } },
      }),
    );
    await render();
    await act(async () => button('Approve').click());
    expect(card()!.querySelector('[role="alert"]')?.textContent).toContain(
      'You aren’t among the people who may answer this request.',
    );
    expect(button('Approve')).toBeUndefined();
  });

  it('marks the fields the server refused (bad_field_values)', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockRejectedValue(
      new PersonRequestError(400, 'Bad.', 'bad_field_values', {
        request: OPEN,
        errors: ['Refund amount must be at most 640.'],
      }),
    );
    await render();
    await act(async () => button('Approve').click());
    // Details opens on the field it names.
    expect(card()!.querySelector('input')).not.toBeNull();
    expect(text()).toContain('Check this value.');
    expect(text()).toContain(
      'Some details aren’t valid. Check the marked fields.',
    );
    expect(button('Approve').disabled).toBe(false);
  });

  it('gives the buttons back when the server could not be reached', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockRejectedValue(new TypeError('Failed to fetch'));
    await render();
    await act(async () => button('Approve').click());
    expect(text()).toContain('Couldn’t reach the server. Try again.');
    expect(button('Approve').disabled).toBe(false);
    expect(button('Reject').disabled).toBe(false);
  });

  it('offers the starter who is asked Cancel request in the meta line, apart from the answers', async () => {
    service.get.mockResolvedValue(OPEN);
    service.cancel.mockResolvedValue({
      ...OPEN,
      status: 'cancelled',
      closed_at: NOW,
      you: { ...OPEN.you, can_answer: false, can_cancel: false },
    });
    await render();
    expect(button('Approve')).toBeDefined();
    const cancel = button('Cancel request', card()!);
    expect(cancel.dataset.variant).toBe('link');
    // A link in the muted meta line, not a pill among the answers.
    expect(cancel.closest('p')?.textContent).toContain('answer by');
    expect(button('Approve').parentElement).not.toBe(cancel.parentElement);
    await act(async () => cancel.click());
    const dialog = document.querySelector<HTMLElement>('[role="dialog"]')!;
    expect(dialog.textContent).toContain('Cancel "Approve refund over €500"?');
    expect(service.cancel).not.toHaveBeenCalled();
    await act(async () => button('Cancel request', dialog).click());
    expect(service.cancel).toHaveBeenCalledWith('r1', tokenFor('dana'));
    expect(service.answer).not.toHaveBeenCalled();
    expect(card()).toBeNull();
    expect(record()!.textContent).toContain('Cancelled at');
  });

  it('holds Cancel while an answer is on its way', async () => {
    service.get.mockResolvedValue(OPEN);
    let settleAnswer: (value: PersonRequest) => void = () => {};
    service.answer.mockReturnValue(
      new Promise<PersonRequest>((resolve) => (settleAnswer = resolve)),
    );
    await render();
    await act(async () => button('Approve').click());
    expect(button('Cancel request', card()!).disabled).toBe(true);
    await act(async () => settleAnswer(ANSWERED_BY_LENA));
  });

  it('holds the answers while a cancel is on its way', async () => {
    service.get.mockResolvedValue(OPEN);
    let settleCancel: (value: PersonRequest) => void = () => {};
    service.cancel.mockReturnValue(
      new Promise<PersonRequest>((resolve) => (settleCancel = resolve)),
    );
    await render();
    await act(async () => button('Cancel request', card()!).click());
    const dialog = document.querySelector<HTMLElement>('[role="dialog"]')!;
    await act(async () => button('Cancel request', dialog).click());
    expect(button('Approve').disabled).toBe(true);
    expect(button('Reject').disabled).toBe(true);
    await act(async () =>
      settleCancel({ ...OPEN, status: 'cancelled', closed_at: NOW }),
    );
  });

  it('offers no Cancel request to someone asked who did not start the run', async () => {
    service.get.mockResolvedValue({
      ...OPEN,
      starter: { user_id: 'julia', label: 'julia@meridian.test' },
      you: { ...OPEN.you, is_starter: false, can_cancel: false },
    });
    await render();
    expect(button('Approve')).toBeDefined();
    expect(button('Cancel request')).toBeUndefined();
  });

  it('follows an answer given elsewhere while the chat is open', async () => {
    service.get
      .mockResolvedValueOnce(OPEN)
      .mockResolvedValueOnce(ANSWERED_BY_LENA);
    await render();
    expect(card()).not.toBeNull();
    await act(async () => {
      store.dispatch(
        sseEventReceived({
          id: 'e1',
          type: 'request.answered',
          payload: { request_id: 'r1', status: 'answered' },
        }),
      );
    });
    expect(service.get).toHaveBeenCalledTimes(2);
    expect(card()).toBeNull();
    expect(record()!.textContent).toContain(
      'lena@meridian.test answered “Approve” at',
    );
  });
});

describe('the request card: reading it again fails', () => {
  it('keeps the card, says it may be out of date and reads it again on Retry', async () => {
    service.get
      .mockResolvedValueOnce(OPEN)
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce(ANSWERED_BY_LENA);
    await render();
    await act(async () => {
      store.dispatch(
        sseEventReceived({
          id: 'e1',
          type: 'request.answered',
          payload: { request_id: 'r1', status: 'answered' },
        }),
      );
    });
    expect(card()).not.toBeNull();
    const alert = card()!.querySelector('[role="alert"]')!;
    expect(alert.textContent).toContain(
      'Couldn’t refresh the request, so it may be out of date.',
    );
    await act(async () => button('Retry', card()!).click());
    expect(service.get).toHaveBeenCalledTimes(3);
    expect(card()).toBeNull();
    expect(record()!.textContent).toContain(
      'lena@meridian.test answered “Approve” at',
    );
  });
});

describe('the request card: someone else is asked', () => {
  const asJulia = { ...CARD, you_are_asked: false };

  it('names who is asked, when it was asked and until when, with Cancel request', async () => {
    store = makeStore('julia');
    service.get.mockResolvedValue(JULIA_SEES);
    await render({ personRequest: asJulia });
    const quiet = container.querySelector(
      '[data-testid="person-request-waiting"]',
    )!;
    expect(quiet.textContent).toContain(
      'Waiting for Admins of Customer Support · asked',
    );
    expect(quiet.textContent).toContain('· answer by');
    // No answers to give.
    expect(button('Approve')).toBeUndefined();
    expect(button('Cancel request').dataset.variant).toBe('link');
  });

  it('cancels after a confirm, and the card becomes the record', async () => {
    store = makeStore('julia');
    service.get.mockResolvedValue(JULIA_SEES);
    service.cancel.mockResolvedValue({
      ...JULIA_SEES,
      status: 'cancelled',
      closed_at: NOW,
      you: { ...JULIA_SEES.you, can_cancel: false },
    });
    await render({ personRequest: asJulia });
    await act(async () => button('Cancel request').click());
    const dialog = document.querySelector<HTMLElement>('[role="dialog"]')!;
    expect(dialog.textContent).toContain('Cancel "Approve refund over €500"?');
    expect(dialog.textContent).toContain('Keep waiting');
    expect(service.cancel).not.toHaveBeenCalled();
    await act(async () => button('Cancel request', dialog).click());
    expect(service.cancel).toHaveBeenCalledWith('r1', tokenFor('julia'));
    expect(record()!.textContent).toContain('Cancelled at');
  });

  it('offers no Cancel request to someone who did not start the run', async () => {
    store = makeStore('omar');
    service.get.mockResolvedValue({
      ...JULIA_SEES,
      you: { ...JULIA_SEES.you, can_cancel: false },
    });
    await render({ personRequest: asJulia });
    expect(button('Cancel request')).toBeUndefined();
  });
});

describe('the request card: settled, from the stored record', () => {
  it('reads who answered and the comment without asking the server', async () => {
    await render({
      personRequest: {
        ...CARD,
        status: 'answered',
        answer: { id: 'approve', label: 'Approve' },
        answered_by: { user_id: 'lena', label: 'lena@meridian.test' },
        answered_at: NOW,
        closed_at: NOW,
        comment: 'Checked against the March statement.',
        continued_in: 'm-2',
      },
    });
    expect(service.get).not.toHaveBeenCalled();
    expect(record()!.textContent).toContain('Approve refund over €500');
    expect(record()!.textContent).toContain(
      'lena@meridian.test answered “Approve” at',
    );
    expect(record()!.textContent).toContain(
      '“Checked against the March statement.”',
    );
  });

  it('says why the run stopped after the answer', async () => {
    await render({
      personRequest: {
        ...CARD,
        status: 'answered',
        answer: { id: 'approve', label: 'Approve' },
        answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
        answered_at: NOW,
        run_ended: {
          failed_reason: 'payer_left',
          error: 'The person who pays…',
        },
      },
    });
    expect(record()!.textContent).toContain('You answered “Approve”');
    const failure = record()!.querySelector('[data-slot="alert"]')!;
    expect(failure.getAttribute('role')).toBe('status');
    expect(failure.textContent).toBe(
      'The person who pays for this run can no longer pay for it, so the run stopped after the answer.',
    );
  });

  it.each([
    [
      'model_unavailable',
      'No usable model is selected. Choose an available model or ask an administrator to check the agent and default model settings.',
    ],
    ['unknown', 'The run couldn’t go on after the answer.'],
  ])(
    'shows the safe resume failure for %s on the settled card',
    async (code, expected) => {
      await render({
        personRequest: readChatRequest({
          ...CARD,
          status: 'answered',
          answer: { id: 'approve', label: 'Approve' },
          answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
          answered_at: NOW,
          run_ended: {
            failed_reason: 'resume_failed',
            error_code: code,
            error: 'Private model information',
          },
        })!,
      });
      expect(record()!.textContent).toContain('You answered “Approve”');
      expect(record()!.querySelector('[data-slot="alert"]')!.textContent).toBe(
        expected,
      );
      expect(service.get).not.toHaveBeenCalled();
    },
  );

  it('reads an open request past its deadline as expired', async () => {
    service.get.mockResolvedValue({
      ...OPEN,
      deadline: new Date(Date.now() - 60_000).toISOString(),
    });
    await render({
      personRequest: {
        ...CARD,
        deadline: new Date(Date.now() - 60_000).toISOString(),
      },
    });
    expect(card()).toBeNull();
    expect(record()!.textContent).toContain('Nobody answered in time');
  });
});

describe('the request, for an outside caller', () => {
  it('only says the run waits: no names, no buttons, no read', async () => {
    await render({
      personRequest: {
        id: 'r1',
        status: 'open',
        title: 'Approve refund over €500',
        deadline: LATER,
      },
    });
    expect(service.get).not.toHaveBeenCalled();
    expect(
      container.querySelector('[data-testid="person-request-outside"]')
        ?.textContent,
    ).toBe('This run is waiting for a person’s answer.');
    expect(container.querySelectorAll('button')).toHaveLength(0);
  });

  it('says the same where the card would not go anywhere (a share, a preview)', async () => {
    await render({ personRequestMode: 'outside' });
    expect(service.get).not.toHaveBeenCalled();
    expect(card()).toBeNull();
    expect(text()).toContain('This run is waiting for a person’s answer.');
  });
});

describe('the run’s steps end at the request', () => {
  const workflow: WorkflowProgress = {
    steps: [
      {
        nodeId: 'read',
        nodeType: 'agent',
        title: 'Read the request',
        status: 'completed',
        startedAt: 1_000,
        endedAt: 6_000,
      },
      {
        nodeId: 'ask',
        nodeType: 'ask_person',
        title: 'Approve refund over €500',
        status: 'waiting',
        startedAt: 6_000,
        endedAt: 6_100,
      },
    ],
  };
  const open = async () => {
    const header = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Workflow'),
    )!;
    await act(async () => header.click());
  };

  it('shows the step waiting, with who is asked, while the request is open', async () => {
    service.get.mockResolvedValue(OPEN);
    await render({ workflow });
    await open();
    const steps = container.querySelector('[data-slot="collapsible"]')!;
    expect(steps.textContent).toContain('Approve refund over €500');
    expect(steps.textContent).toContain('Needs your answer · answer by');
    expect(steps.querySelector('[data-level=warning]')).not.toBeNull();
    expect(steps.querySelector('svg.lucide-circle-x')).toBeNull();
    expect(text()).not.toContain('failed');
  });

  it('shows the step done once it is answered', async () => {
    await render({
      workflow,
      personRequest: {
        ...CARD,
        status: 'answered',
        answer: { id: 'approve', label: 'Approve' },
        answered_by: { user_id: 'lena', label: 'lena@meridian.test' },
        answered_at: NOW,
      },
    });
    await open();
    const steps = container.querySelector('[data-slot="collapsible"]')!;
    expect(steps.querySelector('[data-level=warning]')).toBeNull();
    expect(steps.querySelectorAll('svg.lucide-circle-check')).toHaveLength(2);
    expect(steps.textContent).toContain(
      'lena@meridian.test answered “Approve” at',
    );
  });

  it('says "You answered" in the step as in the record, with no reader id to tell', async () => {
    // Auth off: no token, so only answering here says it was the reader.
    store = makeStore(null);
    service.get.mockResolvedValue(OPEN);
    service.answer.mockResolvedValue({
      ...ANSWERED_BY_LENA,
      answered_by: { user_id: 'local', label: 'local' },
    });
    await render({ workflow });
    await act(async () => button('Approve').click());
    await open();
    const steps = container.querySelector('[data-slot="collapsible"]')!;
    expect(record()!.textContent).toContain('You answered “Approve”');
    expect(steps.textContent).toContain('You answered “Approve”');
    expect(steps.textContent).not.toContain('local answered');
  });

  it('shows the step expired or cancelled as the record says', async () => {
    await render({
      workflow,
      personRequest: { ...CARD, status: 'cancelled', closed_at: NOW },
    });
    await open();
    let steps = container.querySelector('[data-slot="collapsible"]')!;
    expect(steps.querySelector('[data-level=neutral]')).not.toBeNull();
    await render({
      workflow,
      personRequest: { ...CARD, status: 'expired', closed_at: NOW },
    });
    steps = container.querySelector('[data-slot="collapsible"]')!;
    expect(steps.querySelector('[data-level=warning]')).not.toBeNull();
  });
});
