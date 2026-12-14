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
const activity = vi.hoisted(() => ({
  waitingForYou: vi.fn(),
}));
vi.mock('../api/services/activityService', () => ({ default: activity }));
vi.mock('../api/services/personRequestsService', async (importOriginal) => {
  const actual =
    await importOriginal<
      typeof import('../api/services/personRequestsService')
    >();
  return { ...actual, default: service };
});

import '../locale/i18n';

import { TooltipProvider } from '@/components/ui/tooltip';

import { PersonRequestError } from '../api/services/personRequestsService';
import notificationsReducer, {
  sseEventReceived,
} from '../notifications/notificationsSlice';
import waitingReducer, {
  waitingRequestAdded,
} from '../notifications/waitingSlice';
import RequestPanel from './RequestPanel';
import type { PersonRequest } from './types';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const LATER = new Date(Date.now() + 3 * 86_400_000).toISOString();

const OPEN: PersonRequest = {
  id: 'r1',
  kind: 'step',
  status: 'open',
  title: 'Approve refund over €500',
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
    {
      key: 'note',
      label: 'Note to the customer',
      type: 'long_text',
      default: '',
      options: [],
    },
  ],
  details: {},
  workspace: { id: 't1', name: 'Customer Support' },
  source: {
    kind: 'workflow',
    name: 'Refund Desk',
    agent_id: 'a1',
    workflow_id: 'w1',
  },
  asked: [
    { user_id: 'dana', label: 'dana@meridian.test' },
    { user_id: 'lena', label: 'lena@meridian.test' },
  ],
  ask: { mode: 'people', role: null },
  starter: { user_id: 'julia', label: 'julia@meridian.test' },
  trigger: 'app',
  deadline: LATER,
  created_at: new Date().toISOString(),
  closed_at: null,
  answer: null,
  answered_by: null,
  answered_at: null,
  comment: null,
  field_values: null,
  you: { asked: true, is_starter: false, can_answer: true, can_cancel: false },
};

const ANSWERED_BY_LENA: PersonRequest = {
  ...OPEN,
  status: 'answered',
  answer: { id: 'approve', label: 'Approve', is_first: true },
  answered_by: { user_id: 'lena', label: 'lena@meridian.test' },
  answered_at: new Date().toISOString(),
  closed_at: new Date().toISOString(),
  comment: 'Duplicate confirmed.',
  field_values: { refund_amount: 640, note: null },
  you: { ...OPEN.you, can_answer: false },
};

// A token whose subject is dana: the panel tells her own answer from others'.
const TOKEN = `x.${btoa(JSON.stringify({ sub: 'dana' }))}.y`;

const makeStore = (token: string | null = TOKEN) =>
  configureStore({
    reducer: {
      preference: () => ({ token }),
      notifications: notificationsReducer,
      waiting: waitingReducer,
    },
  });

let container: HTMLDivElement;
let root: Root;
let store: ReturnType<typeof makeStore>;

beforeEach(() => {
  for (const fn of Object.values(service)) fn.mockReset();
  activity.waitingForYou.mockReset().mockResolvedValue({ items: [] });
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
  props: Partial<Parameters<typeof RequestPanel>[0]> = {},
) =>
  act(async () =>
    root.render(
      <Provider store={store}>
        <TooltipProvider>
          <RequestPanel requestId="r1" onClose={vi.fn()} {...props} />
        </TooltipProvider>
      </Provider>,
    ),
  );

const panel = () =>
  document.querySelector<HTMLElement>('[data-slot="sheet-content"]')!;
const text = () => panel().textContent ?? '';
const buttons = () =>
  Array.from(
    panel().querySelectorAll<HTMLButtonElement>(
      '[data-slot="panel-footer"] button',
    ),
  );
const button = (label: string) =>
  Array.from(panel().querySelectorAll<HTMLButtonElement>('button')).find(
    (b) => b.textContent === label,
  ) as HTMLButtonElement;

describe('RequestPanel', () => {
  it('asks for the answer: the message, the fields with their defaults, a comment and one button per answer', async () => {
    service.get.mockResolvedValue(OPEN);
    await render();
    expect(service.get).toHaveBeenCalledWith('r1', TOKEN);
    expect(text()).toContain('Approve refund over €500');
    expect(text()).toContain('Refund Desk · started by julia@meridian.test');
    expect(text()).toContain('Refund €640.00 to Halvorsen Logistics');
    const amount = panel().querySelector('input') as HTMLInputElement;
    expect(amount.value).toBe('640');
    expect(text()).toContain('Comment (optional)');
    expect(text()).toContain('julia@meridian.test sees it with your answer.');
    // Dana is asked: the others asked are Lena only.
    expect(text()).toContain(
      'Also asked: lena@meridian.test. The first answer counts.',
    );
    expect(text()).toContain('Answer by');
    // A step request has no details list.
    expect(panel().querySelector('dl')).toBeNull();
    // The first answer is the primary one, placed last.
    expect(buttons().map((b) => b.textContent)).toEqual(['Reject', 'Approve']);
    expect(buttons()[1].dataset.variant).toBe('outline');
    expect(buttons()[0].dataset.variant).toBe('outline');
  });

  it('lists everyone asked under "Also asked" only when it knows who is reading', async () => {
    // Auth off: no token, so no reader id to leave out.
    store = makeStore(null);
    service.get.mockResolvedValue(OPEN);
    await render();
    expect(text()).not.toContain('Also asked');
    expect(text()).not.toContain('lena@meridian.test');
  });

  it('sends the answer with the details and the comment, then says it was yours', async () => {
    service.get.mockResolvedValue(OPEN);
    const onSettled = vi.fn();
    service.answer.mockResolvedValue({
      ...ANSWERED_BY_LENA,
      answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
    });
    await render({ onSettled });
    const comment = panel().querySelectorAll('textarea')[1];
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        HTMLTextAreaElement.prototype,
        'value',
      )!.set!;
      setter.call(comment, 'Checked against the March statement.');
      comment.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => button('Approve').click());
    expect(service.answer).toHaveBeenCalledWith(
      'r1',
      {
        answer: 'approve',
        comment: 'Checked against the March statement.',
        field_values: { refund_amount: '640', note: '' },
      },
      TOKEN,
    );
    expect(panel().querySelector('[role="status"]')?.textContent).toContain(
      'You answered “Approve”',
    );
    expect(buttons()).toHaveLength(0);
    expect(onSettled).toHaveBeenCalled();
  });

  it('records every answer in the quiet info tone, whoever gave it and whichever answer it is', async () => {
    const cases: PersonRequest[] = [
      // Yours, the first answer.
      {
        ...ANSWERED_BY_LENA,
        answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
      },
      // Yours, another answer.
      {
        ...ANSWERED_BY_LENA,
        answer: { id: 'reject', label: 'Reject', is_first: false },
        answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
      },
      // Someone else's.
      ANSWERED_BY_LENA,
    ];
    for (const request of cases) {
      service.get.mockResolvedValue(request);
      await render({ requestId: `r-${cases.indexOf(request)}` });
      const outcome = panel().querySelector('[role="status"]')!;
      expect(outcome.getAttribute('data-variant')).toBe('info');
      expect(panel().querySelector('[data-variant="success"]')).toBeNull();
    }
  });

  it('clears its "Waiting for you" row once answered or found closed, and refetches the list', async () => {
    const row = {
      kind: 'request' as const,
      id: 'request:r1',
      request_id: 'r1',
      request_kind: 'step' as const,
      title: OPEN.title,
      workspace: { id: 't1', name: 'Customer Support' },
    };
    const waitingIds = () => store.getState().waiting.items.map((i) => i.id);

    // Answered here.
    store.dispatch(waitingRequestAdded(row));
    service.get.mockResolvedValue(OPEN);
    service.answer.mockResolvedValue({
      ...ANSWERED_BY_LENA,
      answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
    });
    await render();
    await act(async () => button('Approve').click());
    expect(waitingIds()).toEqual([]);
    expect(activity.waitingForYou).toHaveBeenCalledTimes(1);
    await act(async () => root.unmount());

    // Someone answered first: the 409 says it is closed.
    root = createRoot(container);
    store = makeStore();
    store.dispatch(waitingRequestAdded(row));
    service.answer.mockRejectedValue(
      new PersonRequestError(409, 'first', 'already_answered', {
        request: ANSWERED_BY_LENA,
      }),
    );
    await render();
    await act(async () => button('Reject').click());
    expect(waitingIds()).toEqual([]);
    expect(activity.waitingForYou).toHaveBeenCalledTimes(2);
    await act(async () => root.unmount());

    // A refusal that leaves it open keeps the row.
    root = createRoot(container);
    store = makeStore();
    store.dispatch(waitingRequestAdded(row));
    service.answer.mockRejectedValue(
      new PersonRequestError(400, 'bad', 'bad_field_values', {
        request: OPEN,
        errors: ['Refund amount must be a number'],
      }),
    );
    await render();
    await act(async () => button('Approve').click());
    expect(waitingIds()).toEqual(['request:r1']);
    expect(activity.waitingForYou).toHaveBeenCalledTimes(2);
  });

  it('moves to who answered first when the answer comes too late (409)', async () => {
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
    const status = panel().querySelector('[role="status"]')!;
    expect(status.textContent).toContain(
      'lena@meridian.test answered “Approve”',
    );
    expect(status.textContent).toContain('“Duplicate confirmed.”');
    expect(status.textContent).toContain('Nothing is left for you to do.');
    expect(buttons()).toHaveLength(0);
    // The state says it; no error on top.
    expect(panel().querySelector('[role="alert"]')).toBeNull();
    // What was filled in shows.
    expect(text()).toContain('Refund amount');
  });

  it('follows an answer someone else gives while it is open', async () => {
    service.get
      .mockResolvedValueOnce(OPEN)
      .mockResolvedValueOnce(ANSWERED_BY_LENA);
    await render();
    expect(buttons()).toHaveLength(2);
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
    expect(text()).toContain('lena@meridian.test answered “Approve”');
    expect(buttons()).toHaveLength(0);
    // Another request's event changes nothing.
    await act(async () => {
      store.dispatch(
        sseEventReceived({
          id: 'e2',
          type: 'request.expired',
          payload: { request_id: 'r2' },
        }),
      );
    });
    expect(service.get).toHaveBeenCalledTimes(2);
  });

  it('does not read it again when the event only says what its own answer did', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockResolvedValue({
      ...ANSWERED_BY_LENA,
      answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
    });
    await render();
    await act(async () => button('Approve').click());
    await act(async () => {
      store.dispatch(
        sseEventReceived({
          id: 'e1',
          type: 'request.answered',
          payload: { request_id: 'r1', status: 'answered' },
        }),
      );
    });
    expect(service.get).toHaveBeenCalledTimes(1);
    expect(text()).toContain('You answered “Approve”');
  });

  it('reads it again on its request.created event, a retry after a failed first read', async () => {
    service.get
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(OPEN);
    await render();
    expect(text()).toContain('Couldn’t load the request');
    await act(async () => {
      store.dispatch(
        sseEventReceived({
          id: 'e1',
          type: 'request.created',
          payload: { request_id: 'r1', status: 'open' },
        }),
      );
    });
    expect(service.get).toHaveBeenCalledTimes(2);
    expect(buttons()).toHaveLength(2);
  });

  it('marks the fields the server refused', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockRejectedValue(
      new PersonRequestError(400, 'bad', 'bad_field_values', {
        request: OPEN,
        errors: ['Refund amount must be a number'],
      }),
    );
    await render();
    await act(async () => button('Approve').click());
    expect(panel().querySelector('[role="alert"]')?.textContent).toContain(
      'Some details aren’t valid.',
    );
    expect(text()).toContain('Check this value.');
  });

  it('checks a number before sending it', async () => {
    service.get.mockResolvedValue(OPEN);
    await render();
    const amount = panel().querySelector('input') as HTMLInputElement;
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!;
      setter.call(amount, 'lots');
      amount.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => button('Approve').click());
    expect(service.answer).not.toHaveBeenCalled();
    expect(text()).toContain('Enter a number.');
  });

  it('shows what a number is read as under the field when it differs from what was typed', async () => {
    service.get.mockResolvedValue(OPEN);
    await render();
    const amount = panel().querySelector('input') as HTMLInputElement;
    const type = (value: string) =>
      act(async () => {
        const setter = Object.getOwnPropertyDescriptor(
          HTMLInputElement.prototype,
          'value',
        )!.set!;
        setter.call(amount, value);
        amount.dispatchEvent(new Event('input', { bubbles: true }));
      });
    const hint = () => {
      const id = amount.getAttribute('aria-describedby');
      return id ? document.getElementById(id)?.textContent : undefined;
    };
    await type('1,5');
    expect(hint()).toBe('= 1.5');
    await type('1000');
    expect(hint()).toBeUndefined();
  });

  it("lists a tool request's tool, action and arguments", async () => {
    service.get.mockResolvedValue({
      ...OPEN,
      kind: 'tool',
      fields: [],
      details: {
        tool: 'Gmail',
        action: 'send_message',
        arguments: { to: 'ap@halvorsen-logistics.no' },
        call_id: 'c1',
      },
    });
    await render();
    const list = panel().querySelector('dl')!;
    expect(list.textContent).toContain('Gmail');
    expect(list.textContent).toContain('send_message');
    expect(list.textContent).toContain('ap@halvorsen-logistics.no');
    expect(list.textContent).not.toContain('c1');
  });

  it('says when a tool request withholds its arguments', async () => {
    service.get.mockResolvedValue({
      ...OPEN,
      kind: 'tool',
      fields: [],
      details: {
        tool: 'Gmail',
        action: 'send_message',
        arguments: {},
        arguments_withheld: true,
        call_id: 'c1',
      },
    });
    await render();
    const list = panel().querySelector('dl')!;
    expect(list.textContent).toContain('Arguments');
    expect(list.textContent).toContain(
      'Not shown: they could not be checked for secrets.',
    );
    expect(list.textContent).not.toContain('{}');
  });

  it('stacks four outlined answers in their authored order', async () => {
    service.get.mockResolvedValue({
      ...OPEN,
      answers: [
        { label: 'Refund in full', sourceHandle: 'full' },
        { label: 'Refund half', sourceHandle: 'half' },
        { label: 'Offer a voucher', sourceHandle: 'voucher' },
        { label: 'Reject', sourceHandle: 'reject' },
      ],
    });
    await render();
    expect(buttons().map((b) => b.textContent)).toEqual([
      'Refund in full',
      'Refund half',
      'Offer a voucher',
      'Reject',
    ]);
    expect(
      panel().querySelector('[data-slot="panel-footer"]')?.className.split(' '),
    ).toContain('flex-col');
    expect(buttons()[3].dataset.variant).toBe('outline');
  });

  it('says a request expired or was cancelled, with no buttons', async () => {
    service.get.mockResolvedValue({
      ...OPEN,
      status: 'expired',
      closed_at: new Date().toISOString(),
      you: { ...OPEN.you, can_answer: false },
    });
    await render();
    expect(
      panel().querySelector(
        '[data-slot="panel-header"] [data-status-level="warning"]',
      )?.textContent,
    ).toBe('Expired');
    expect(
      panel()
        .querySelector('[data-slot="alert"]')
        ?.getAttribute('data-variant'),
    ).toBe('warning');

    expect(text()).toContain('Nobody answered in time');
    expect(buttons()).toHaveLength(0);

    service.get.mockResolvedValue({
      ...OPEN,
      id: 'r3',
      status: 'cancelled',
      closed_at: new Date().toISOString(),
      you: { ...OPEN.you, can_answer: false },
    });
    await render({ requestId: 'r3' });
    expect(text()).toContain('This request was cancelled at');
    expect(buttons()).toHaveLength(0);
  });

  it('shows the starter who is not asked who is, until when, and lets them cancel', async () => {
    service.get.mockResolvedValue({
      ...OPEN,
      you: {
        asked: false,
        is_starter: true,
        can_answer: false,
        can_cancel: true,
      },
    });
    service.cancel.mockResolvedValue({
      ...OPEN,
      status: 'cancelled',
      closed_at: new Date().toISOString(),
      you: {
        asked: false,
        is_starter: true,
        can_answer: false,
        can_cancel: false,
      },
    });
    const onSettled = vi.fn();
    await render({ onSettled });
    expect(text()).toContain(
      'Asked: dana@meridian.test and lena@meridian.test. The first answer counts.',
    );
    expect(text()).toContain('Waiting for an answer until');
    expect(text()).not.toContain('Comment (optional)');
    expect(buttons().map((b) => b.textContent)).toEqual(['Cancel request']);
    await act(async () => button('Cancel request').click());
    // The same confirmation as the chat card's.
    const dialog = Array.from(
      document.querySelectorAll<HTMLElement>('[role="dialog"]'),
    ).find((d) => d.textContent?.includes('Keep waiting'))!;
    expect(dialog.textContent).toContain('Cancel "Approve refund over €500"?');
    expect(service.cancel).not.toHaveBeenCalled();
    await act(async () =>
      Array.from(dialog.querySelectorAll('button'))
        .find((b) => b.textContent === 'Cancel request')!
        .click(),
    );
    expect(service.cancel).toHaveBeenCalledWith('r1', TOKEN);
    expect(text()).toContain('This request was cancelled at');
    expect(onSettled).toHaveBeenCalled();
    // Lists showing it refetch, as after an answer.
    expect(activity.waitingForYou).toHaveBeenCalledTimes(1);
  });

  it('says the first-answer rule to the starter only when several are asked, and names a role', async () => {
    const starter = {
      asked: false,
      is_starter: true,
      can_answer: false,
      can_cancel: true,
    };
    const asked = (count: number) =>
      ['dana', 'julia', 'lena', 'omar', 'sven'].slice(0, count).map((id) => ({
        user_id: id,
        label: `${id}@meridian.test`,
      }));
    const askedLine = () =>
      panel().querySelector('svg.lucide-users')?.parentElement?.textContent;
    const cases: [Partial<PersonRequest>, string][] = [
      [{ asked: asked(1) }, 'Asked: dana@meridian.test'],
      [
        { asked: asked(2), ask: { mode: 'roles', role: 'admin' } },
        'Asked: Admins of Customer Support (dana@meridian.test and julia@meridian.test). The first answer counts.',
      ],
      // At most three names; the rest are counted.
      [
        { asked: asked(5) },
        'Asked: dana@meridian.test, julia@meridian.test, lena@meridian.test, and 2 more. The first answer counts.',
      ],
    ];
    for (const [change, line] of cases) {
      service.get.mockResolvedValue({ ...OPEN, ...change, you: starter });
      await render({
        requestId: `r-${cases.findIndex(([c]) => c === change)}`,
      });
      expect(askedLine()).toBe(line);
    }
  });

  it('names the other members of a role to someone asked, at most three', async () => {
    service.get.mockResolvedValue({
      ...OPEN,
      ask: { mode: 'roles', role: 'admin' },
      asked: ['dana', 'julia', 'lena', 'omar', 'sven'].map((id) => ({
        user_id: id,
        label: `${id}@meridian.test`,
      })),
    });
    await render();
    expect(text()).toContain(
      'Also asked: the other Admins of Customer Support (julia@meridian.test, lena@meridian.test, omar@meridian.test, and 1 more). The first answer counts.',
    );
  });

  it('lets the starter who is asked answer or cancel, Cancel a destructive button apart from the answers', async () => {
    const asStarter = {
      ...OPEN,
      starter: { user_id: 'dana', label: 'dana@meridian.test' },
      you: {
        asked: true,
        is_starter: true,
        can_answer: true,
        can_cancel: true,
      },
    };
    service.get.mockResolvedValue(asStarter);
    service.cancel.mockResolvedValue({
      ...asStarter,
      status: 'cancelled',
      closed_at: new Date().toISOString(),
      you: { ...asStarter.you, can_answer: false, can_cancel: false },
    });
    const onSettled = vi.fn();
    await render({ onSettled });
    // Cancel first, at the footer's start; the answers keep their order.
    expect(buttons().map((b) => b.textContent)).toEqual([
      'Cancel request',
      'Reject',
      'Approve',
    ]);
    const cancel = button('Cancel request');
    expect(cancel.dataset.variant).toBe('ghost-destructive');
    expect(button('Approve').dataset.variant).toBe('outline');
    await act(async () => cancel.click());
    const dialog = Array.from(
      document.querySelectorAll<HTMLElement>('[role="dialog"]'),
    ).find((d) => d.textContent?.includes('Keep waiting'))!;
    expect(dialog.textContent).toContain('Cancel "Approve refund over €500"?');
    expect(service.cancel).not.toHaveBeenCalled();
    await act(async () =>
      Array.from(dialog.querySelectorAll('button'))
        .find((b) => b.textContent === 'Cancel request')!
        .click(),
    );
    expect(service.cancel).toHaveBeenCalledWith('r1', TOKEN);
    expect(service.answer).not.toHaveBeenCalled();
    expect(text()).toContain('This request was cancelled at');
    expect(buttons()).toHaveLength(0);
    expect(onSettled).toHaveBeenCalled();
  });

  it('holds Cancel while an answer is on its way', async () => {
    const asStarter = {
      ...OPEN,
      you: {
        asked: true,
        is_starter: true,
        can_answer: true,
        can_cancel: true,
      },
    };
    service.get.mockResolvedValue(asStarter);
    let settleAnswer: (value: PersonRequest) => void = () => {};
    service.answer.mockReturnValue(
      new Promise<PersonRequest>((resolve) => (settleAnswer = resolve)),
    );
    await render();
    await act(async () => button('Approve').click());
    expect(button('Cancel request').disabled).toBe(true);
    await act(async () => settleAnswer(ANSWERED_BY_LENA));
  });

  it('holds the answers while a cancel is on its way', async () => {
    const asStarter = {
      ...OPEN,
      you: {
        asked: true,
        is_starter: true,
        can_answer: true,
        can_cancel: true,
      },
    };
    service.get.mockResolvedValue(asStarter);
    let settleCancel: (value: PersonRequest) => void = () => {};
    service.cancel.mockReturnValue(
      new Promise<PersonRequest>((resolve) => (settleCancel = resolve)),
    );
    await render();
    await act(async () => button('Cancel request').click());
    const dialog = Array.from(
      document.querySelectorAll<HTMLElement>('[role="dialog"]'),
    ).find((d) => d.textContent?.includes('Keep waiting'))!;
    await act(async () =>
      Array.from(dialog.querySelectorAll('button'))
        .find((b) => b.textContent === 'Cancel request')!
        .click(),
    );
    expect(button('Approve').disabled).toBe(true);
    expect(button('Reject').disabled).toBe(true);
    await act(async () =>
      settleCancel({
        ...asStarter,
        status: 'cancelled',
        closed_at: new Date().toISOString(),
      }),
    );
  });

  it('offers no Cancel to someone asked who did not start the run', async () => {
    service.get.mockResolvedValue(OPEN);
    await render();
    expect(button('Approve')).toBeDefined();
    expect(button('Cancel request')).toBeUndefined();
  });

  it('moves focus to the outcome once answered, and announces it', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockResolvedValue({
      ...ANSWERED_BY_LENA,
      answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
    });
    await render();
    const approve = button('Approve');
    approve.focus();
    await act(async () => approve.click());
    const outcome = panel().querySelector('[data-slot="alert"]')!;
    expect(outcome.getAttribute('role')).toBe('status');
    expect(document.activeElement).toBe(outcome.parentElement);
  });

  it('gives focus to the request’s row on close when its opener has gone', async () => {
    service.get.mockResolvedValue(OPEN);
    const row = document.createElement('div');
    row.dataset.requestId = 'r1';
    row.innerHTML = '<button type="button">Review</button>';
    document.body.appendChild(row);
    const onClose = vi.fn();
    try {
      await render({ onClose });
      // Closed by the page (the toast row that opened it is gone).
      await act(async () =>
        root.render(
          <Provider store={store}>
            <TooltipProvider>
              <RequestPanel requestId={null} onClose={onClose} />
            </TooltipProvider>
          </Provider>,
        ),
      );
      await act(async () => new Promise((r) => setTimeout(r, 0)));
      expect(document.activeElement).toBe(row.querySelector('button'));
    } finally {
      row.remove();
    }
  });

  it('turns to expired when the deadline passes, without a click', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
    try {
      service.get.mockResolvedValue({
        ...OPEN,
        deadline: new Date(Date.now() + 60_000).toISOString(),
      });
      await render();
      expect(buttons().map((b) => b.textContent)).toEqual([
        'Reject',
        'Approve',
      ]);
      await act(async () => vi.advanceTimersByTime(61_000));
      expect(text()).toContain('Nobody answered in time');
      expect(buttons()).toHaveLength(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it("says when a request isn't there or isn't the caller's", async () => {
    service.get.mockRejectedValue(
      new PersonRequestError(404, 'Request not found.', 'not_found', {}),
    );
    await render();
    expect(text()).toContain(
      'This request isn’t there, or isn’t yours to see.',
    );
    expect(buttons()).toHaveLength(0);
  });

  it('offers a retry when the request could not be loaded', async () => {
    service.get.mockRejectedValueOnce(new Error('offline'));
    service.get.mockResolvedValueOnce(OPEN);
    await render();
    expect(text()).toContain('Couldn’t load the request');
    await act(async () => button('Retry').click());
    expect(text()).toContain('Approve refund over €500');
  });

  it('keeps the request shown when reading it again fails, says so and offers a retry', async () => {
    service.get
      .mockResolvedValueOnce(OPEN)
      .mockRejectedValueOnce(new Error('offline'))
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
    expect(service.get).toHaveBeenCalledTimes(2);
    expect(text()).toContain('Refund €640.00 to Halvorsen Logistics');
    const alert = panel().querySelector('[role="alert"]')!;
    expect(alert.textContent).toContain(
      'Couldn’t refresh the request, so it may be out of date.',
    );
    await act(async () => button('Retry').click());
    expect(service.get).toHaveBeenCalledTimes(3);
    expect(text()).toContain('lena@meridian.test answered “Approve”');
    expect(text()).not.toContain('Couldn’t refresh the request');
  });

  it('shows an answer given here though a read started while it was on its way', async () => {
    let answered: (value: PersonRequest) => void = () => {};
    let readAgain: (value: PersonRequest) => void = () => {};
    service.get.mockResolvedValueOnce(OPEN).mockReturnValueOnce(
      new Promise((resolve) => {
        readAgain = resolve;
      }),
    );
    service.answer.mockReturnValue(
      new Promise((resolve) => {
        answered = resolve;
      }),
    );
    await render();
    await act(async () => button('Approve').click());
    // The answer's own event lands first and reads the request again.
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
    await act(async () =>
      answered({
        ...ANSWERED_BY_LENA,
        answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
      }),
    );
    expect(text()).toContain('You answered “Approve”');
    // The read went out before the answer was saved: it can't undo it.
    await act(async () => readAgain(OPEN));
    expect(text()).toContain('You answered “Approve”');
    expect(buttons()).toHaveLength(0);
  });

  it('keeps an answer given here when a read that overlapped it fails', async () => {
    let answered: (value: PersonRequest) => void = () => {};
    let failRead: (error: Error) => void = () => {};
    service.get.mockResolvedValueOnce(OPEN).mockReturnValueOnce(
      new Promise((_, reject) => {
        failRead = reject;
      }),
    );
    service.answer.mockReturnValue(
      new Promise((resolve) => {
        answered = resolve;
      }),
    );
    await render();
    await act(async () => button('Approve').click());
    await act(async () => {
      store.dispatch(
        sseEventReceived({
          id: 'e1',
          type: 'request.answered',
          payload: { request_id: 'r1', status: 'answered' },
        }),
      );
    });
    await act(async () =>
      answered({
        ...ANSWERED_BY_LENA,
        answered_by: { user_id: 'dana', label: 'dana@meridian.test' },
      }),
    );
    await act(async () => failRead(new Error('offline')));
    expect(text()).toContain('You answered “Approve”');
    expect(buttons()).toHaveLength(0);
    expect(text()).not.toContain('Couldn’t refresh the request');
  });

  it('says a comment that is too long once, under the comment', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockRejectedValue(
      new PersonRequestError(400, 'long', 'comment_too_long', {
        request: OPEN,
      }),
    );
    await render();
    await act(async () => button('Approve').click());
    expect(text().split('The comment is too long.')).toHaveLength(2);
    expect(panel().querySelector('[data-variant="destructive"]')).toBeNull();
  });

  it('maps a refusal to a readable line', async () => {
    service.get.mockResolvedValue(OPEN);
    service.answer.mockRejectedValue(
      new PersonRequestError(403, 'no', 'not_allowed', {
        request: { ...OPEN, you: { ...OPEN.you, can_answer: false } },
      }),
    );
    await render();
    await act(async () => button('Approve').click());
    const alerts = panel().querySelectorAll('[role="alert"]');
    expect(alerts).toHaveLength(1);
    expect(alerts[0].textContent).toContain(
      'You aren’t among the people who may answer this request.',
    );
    expect(buttons()).toHaveLength(0);
  });
});
