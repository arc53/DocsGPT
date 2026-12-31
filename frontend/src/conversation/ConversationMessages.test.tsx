import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock('./ConversationBubble', () => ({
  default: ({
    message,
    error,
    retryBtn,
    errorCode,
    errorAction,
    conversationArtifacts,
    onOpenArtifact,
    toolCalls,
    research,
    workflow,
    type,
    canEdit,
    personRequest,
    personRequestMode,
  }: {
    type?: string;
    canEdit?: boolean;
    personRequest?: { title: string };
    personRequestMode?: string;
    message?: string;
    error?: string;
    retryBtn?: React.ReactNode;
    errorCode?: string;
    errorAction?: React.ReactNode;
    toolCalls?: { call_id: string }[];
    research?: { plan?: { query: string }[] };
    workflow?: { steps: { nodeId: string; title: string }[] };
    conversationArtifacts?: { id: string }[];
    onOpenArtifact?: (artifact: { id: string; toolName: string }) => void;
  }) => (
    <div
      data-error-code={errorCode}
      data-type={type}
      data-can-edit={type === 'QUESTION' ? String(canEdit ?? true) : undefined}
      data-request-mode={personRequest ? personRequestMode : undefined}
    >
      {personRequest && <span>{personRequest.title}</span>}
      {message}
      {error}
      {retryBtn}
      {errorAction}
      {research?.plan?.map((step) => (
        <span key={step.query}>{step.query}</span>
      ))}
      {workflow?.steps.map((step) => (
        <span key={step.nodeId}>{step.title}</span>
      ))}
      {toolCalls?.map((call) => (
        <span key={call.call_id}>{call.call_id}</span>
      ))}
      {conversationArtifacts?.length && onOpenArtifact ? (
        <button
          data-testid="open-artifact"
          onClick={() =>
            onOpenArtifact({ id: 'a1', toolName: 'code_executor' })
          }
        >
          Open artifact
        </button>
      ) : null}
    </div>
  ),
}));

vi.mock('./AddToKnowledgeAction', () => ({
  default: ({
    files,
    onAdded,
  }: {
    files: { id: string }[];
    onAdded?: () => void;
  }) => (
    <button type="button" data-testid="add-to-knowledge" onClick={onAdded}>
      {files.map((f) => f.id).join(',')}
    </button>
  ),
}));

// The scroller's own props, to read whether it may follow the bottom.
const scroller = vi.hoisted(() => ({
  autoScroll: [] as (boolean | undefined)[],
  scrolls: [] as [string, unknown][],
}));
vi.mock('../components/ui/message-scroller', async (importOriginal) => {
  const actual =
    await importOriginal<typeof import('../components/ui/message-scroller')>();
  return {
    ...actual,
    useMessageScroller: () => {
      const api = actual.useMessageScroller();
      return {
        ...api,
        scrollToMessage: (
          messageId: string,
          options?: Parameters<typeof api.scrollToMessage>[1],
        ) => {
          scroller.scrolls.push([messageId, options]);
          return api.scrollToMessage(messageId, options);
        },
      };
    },
    MessageScrollerProvider: (
      props: React.ComponentProps<typeof actual.MessageScrollerProvider>,
    ) => {
      scroller.autoScroll.push(props.autoScroll);
      return <actual.MessageScrollerProvider {...props} />;
    },
  };
});

vi.mock('../Hero', () => ({ default: () => <div data-testid="hero" /> }));

vi.mock('./StreamingStatusLine', () => ({ default: () => null }));

import ConversationMessages from './ConversationMessages';
import type { Query } from './conversationModels';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('ConversationMessages', () => {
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

  const onKnowledgeAdded = vi.fn();
  const render = (
    queries: Query[],
    canAddToKnowledge = false,
    onOpenArtifact?: (artifact: { id: string; toolName: string }) => void,
  ) =>
    act(() => {
      root.render(
        <ConversationMessages
          handleQuestion={() => undefined}
          handleQuestionSubmission={() => undefined}
          queries={queries}
          onOpenArtifact={onOpenArtifact}
          status="idle"
          canAddToKnowledge={canAddToKnowledge}
          onKnowledgeAdded={onKnowledgeAdded}
        />,
      );
    });

  const overflow: Query = {
    prompt: 'summarise these',
    error: 'This message and its attached files are too large.',
    errorCode: 'context_length_exceeded',
    attachments: [
      { id: 'a1', fileName: 'one.pdf' },
      { id: 'a2', fileName: 'two.pdf' },
    ],
  };

  const action = () =>
    container.querySelector('[data-testid="add-to-knowledge"]');

  describe('a turn whose workflow run waits for a person', () => {
    const waiting: Query = {
      prompt: 'Refund INV-20418',
      response: '',
      personRequest: {
        id: 'r1',
        status: 'open',
        title: 'Approve refund over €500',
        deadline: null,
        you_are_asked: true,
      },
    };
    const question = () =>
      container.querySelector<HTMLElement>('[data-type="QUESTION"]')!;

    it('shows the request though the run said nothing yet', () => {
      render([waiting]);
      const answer = container.querySelector<HTMLElement>(
        '[data-type="ANSWER"]',
      );
      expect(answer?.textContent).toContain('Approve refund over €500');
      expect(answer?.dataset.requestMode).toBe('chat');
    });

    it('is not edited while the request is open: it would start a second run', () => {
      render([waiting]);
      expect(question().dataset.canEdit).toBe('false');
    });

    it('keeps the questions before it from being edited: an edit would delete its turn', () => {
      render([
        { prompt: 'Hello', response: 'Hi' },
        waiting,
        { prompt: 'Meanwhile', response: 'Sure' },
      ]);
      const canEdit = Array.from(
        container.querySelectorAll<HTMLElement>('[data-type="QUESTION"]'),
      ).map((el) => el.dataset.canEdit);
      expect(canEdit).toEqual(['false', 'false', 'true']);
    });

    it('offers no retry on a failed turn before it: a retry would delete its turn', () => {
      const failed: Query = { prompt: 'Hello', error: 'Something broke.' };
      const retry = () =>
        container.querySelector('[aria-label="conversation.retry"]');
      render([failed, waiting]);
      expect(retry()).toBeNull();
      render([waiting, failed]);
      expect(retry()).not.toBeNull();
    });

    it('is edited again once the request is settled', () => {
      render([
        {
          ...waiting,
          personRequest: { ...waiting.personRequest!, status: 'answered' },
        },
      ]);
      expect(question().dataset.canEdit).toBe('true');
    });

    it('passes how the request shows to the bubble', () => {
      act(() => {
        root.render(
          <ConversationMessages
            handleQuestion={() => undefined}
            handleQuestionSubmission={() => undefined}
            queries={[waiting]}
            status="idle"
            personRequestMode="outside"
          />,
        );
      });
      expect(
        container.querySelector<HTMLElement>('[data-type="ANSWER"]')?.dataset
          .requestMode,
      ).toBe('outside');
    });
  });

  it('offers Add to Knowledge under an overflow error of a turn with files', () => {
    render([overflow], true);
    expect(container.textContent).toContain(
      'conversation.errors.contextLengthKnowledge',
    );
    expect(
      container.querySelector('[data-error-code="context_length_exceeded"]'),
    ).not.toBeNull();
    expect(action()?.textContent).toBe('a1,a2');
  });

  it('reports which turn its files went to Knowledge from', () => {
    onKnowledgeAdded.mockReset();
    render([{ prompt: 'q', response: 'a' }, overflow], true);
    act(() => (action() as HTMLButtonElement).click());
    expect(onKnowledgeAdded).toHaveBeenCalledWith(1);
  });

  it('does not offer it for a turn without files or another error', () => {
    render(
      [
        { ...overflow, attachments: undefined },
        { ...overflow, errorCode: 'server_error' },
      ],
      true,
    );
    expect(action()).toBeNull();
  });

  it('does not offer it where the chat cannot change Knowledge', () => {
    render([overflow], false);
    expect(action()).toBeNull();
    // Nor does the error point at an action that is not there.
    expect(container.textContent).toContain(
      'conversation.errors.contextLength',
    );
    expect(container.textContent).not.toContain('Knowledge');
  });

  it('hides a stored compression summary but keeps the turns after it in place', () => {
    onKnowledgeAdded.mockReset();
    render(
      [
        { prompt: 'first question', response: 'first answer' },
        {
          prompt: '[Context Compression Summary]',
          response: 'summary text',
          compressionSummary: true,
        },
        overflow,
      ],
      true,
    );
    expect(container.textContent).not.toContain('Context Compression Summary');
    expect(container.textContent).not.toContain('summary text');
    expect(container.textContent).toContain('first answer');
    // The overflow turn keeps its stored index for actions on it.
    act(() => (action() as HTMLButtonElement).click());
    expect(onKnowledgeAdded).toHaveBeenCalledWith(2);
  });

  it("shows the server's text for an error it has no wording for", () => {
    render([
      { prompt: 'q', error: 'Blocked by policy.', errorCode: 'guardrail' },
      { prompt: 'q', error: 'raw provider error' },
    ]);
    expect(container.textContent).toContain('Blocked by policy.');
    expect(container.textContent).toContain('raw provider error');
  });

  it('shows a non-fatal notice as a polite warning alert with an icon', () => {
    render([
      { prompt: 'hi', response: 'hello', notice: 'Some tools were skipped.' },
    ]);

    const notice = container.querySelector('[role="status"]');
    expect(notice?.textContent).toBe('Some tools were skipped.');
    expect(notice?.className).toContain('bg-warning/10');
    expect(notice?.querySelector('svg')).not.toBeNull();
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it('draws a chat that is still loading as one, not as the new-chat hero', () => {
    const renderEmpty = (isLoading: boolean) =>
      act(() => {
        root.render(
          <ConversationMessages
            handleQuestion={() => undefined}
            handleQuestionSubmission={() => undefined}
            queries={[]}
            status="idle"
            isLoading={isLoading}
            headerContent={<div data-testid="agent-card" />}
          />,
        );
      });
    renderEmpty(true);
    expect(container.querySelector('[data-testid="hero"]')).toBeNull();
    expect(container.querySelector('[role="status"]')).not.toBeNull();
    expect(container.querySelector('[data-slot="skeleton"]')).not.toBeNull();
    expect(
      container.querySelector('[data-testid="agent-card"]'),
    ).not.toBeNull();
    renderEmpty(false);
    expect(container.querySelector('[data-testid="hero"]')).not.toBeNull();
    expect(container.querySelector('[data-slot="skeleton"]')).toBeNull();
  });

  it('jumps to a prompt through the message scroller', () => {
    scroller.scrolls.length = 0;
    const register = vi.fn();
    act(() => {
      root.render(
        <ConversationMessages
          handleQuestion={() => undefined}
          handleQuestionSubmission={() => undefined}
          queries={[{ prompt: 'first' }, { prompt: 'second' }]}
          status="idle"
          registerPromptJump={register}
        />,
      );
    });

    const jump = register.mock.calls.at(-1)?.[0] as (index: number) => void;
    act(() => jump(0));

    expect(scroller.scrolls).toHaveLength(1);
    expect(scroller.scrolls[0][0]).toBe('q-0');
    expect(scroller.scrolls[0][1]).toMatchObject({ align: 'start' });
  });

  it('keeps a jumped-to prompt in view when the viewport resizes', () => {
    scroller.scrolls.length = 0;
    const observers: { cb: ResizeObserverCallback; el?: Element }[] = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        cb: ResizeObserverCallback;
        el?: Element;
        constructor(cb: ResizeObserverCallback) {
          this.cb = cb;
          observers.push(this);
        }
        observe(el: Element) {
          this.el = el;
        }
        unobserve() {}
        disconnect() {
          this.el = undefined;
        }
      },
    );
    try {
      const register = vi.fn();
      act(() => {
        root.render(
          <ConversationMessages
            handleQuestion={() => undefined}
            handleQuestionSubmission={() => undefined}
            queries={[{ prompt: 'first' }, { prompt: 'second' }]}
            status="idle"
            registerPromptJump={register}
          />,
        );
      });

      const jump = register.mock.calls.at(-1)?.[0] as (index: number) => void;
      act(() => jump(0));
      expect(scroller.scrolls).toHaveLength(1);

      const viewport = container.querySelector<HTMLElement>(
        '[data-slot="message-scroller-viewport"]',
      )!;
      const resized = () =>
        act(() => {
          for (const observer of observers.filter((o) => o.el === viewport))
            observer.cb([], observer as unknown as ResizeObserver);
        });

      resized();
      // The narrower layout moved the prompt, so it is measured again.
      expect(scroller.scrolls).toHaveLength(2);
      expect(scroller.scrolls[1][0]).toBe('q-0');
      expect(scroller.scrolls[1][1]).toMatchObject({
        align: 'start',
        behavior: 'auto',
      });

      // A scroll gesture hands the view back to the reader.
      act(() => {
        viewport.dispatchEvent(
          new WheelEvent('wheel', { deltaY: 40, bubbles: true }),
        );
      });
      resized();
      expect(scroller.scrolls).toHaveLength(2);

      // A native scrollbar drag starts with a pointer down on the viewport,
      // which must release the target too.
      act(() => jump(0));
      expect(scroller.scrolls).toHaveLength(3);
      act(() => {
        viewport.dispatchEvent(
          new PointerEvent('pointerdown', { bubbles: true }),
        );
      });
      resized();
      expect(scroller.scrolls).toHaveLength(3);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('a new turn releases the pinned prompt', () => {
    scroller.scrolls.length = 0;
    const observers: { cb: ResizeObserverCallback; el?: Element }[] = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        cb: ResizeObserverCallback;
        el?: Element;
        constructor(cb: ResizeObserverCallback) {
          this.cb = cb;
          observers.push(this);
        }
        observe(el: Element) {
          this.el = el;
        }
        unobserve() {}
        disconnect() {
          this.el = undefined;
        }
      },
    );
    try {
      const register = vi.fn();
      const render = (queries: { prompt: string }[]) =>
        act(() => {
          root.render(
            <ConversationMessages
              handleQuestion={() => undefined}
              handleQuestionSubmission={() => undefined}
              queries={queries}
              status="idle"
              registerPromptJump={register}
            />,
          );
        });
      render([{ prompt: 'first' }, { prompt: 'second' }]);
      const jump = register.mock.calls.at(-1)?.[0] as (index: number) => void;
      act(() => jump(0));
      expect(scroller.scrolls).toHaveLength(1);

      // Sending the next question pins its own turn; the older target must
      // not pull the view back when the panel resizes after sending.
      render([{ prompt: 'first' }, { prompt: 'second' }, { prompt: 'third' }]);
      const viewport = container.querySelector<HTMLElement>(
        '[data-slot="message-scroller-viewport"]',
      )!;
      act(() => {
        for (const observer of observers.filter((o) => o.el === viewport))
          observer.cb([], observer as unknown as ResizeObserver);
      });
      expect(scroller.scrolls).toHaveLength(1);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('holds a jump that starts at the end until the reader scrolls back to it', () => {
    scroller.scrolls.length = 0;
    const observers: { cb: ResizeObserverCallback; el?: Element }[] = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        cb: ResizeObserverCallback;
        el?: Element;
        constructor(cb: ResizeObserverCallback) {
          this.cb = cb;
          observers.push(this);
        }
        observe(el: Element) {
          this.el = el;
        }
        unobserve() {}
        disconnect() {
          this.el = undefined;
        }
      },
    );
    try {
      const register = vi.fn();
      act(() => {
        root.render(
          <ConversationMessages
            handleQuestion={() => undefined}
            handleQuestionSubmission={() => undefined}
            queries={[{ prompt: 'first' }, { prompt: 'second' }]}
            status="idle"
            registerPromptJump={register}
          />,
        );
      });
      const viewport = container.querySelector<HTMLElement>(
        '[data-slot="message-scroller-viewport"]',
      )!;
      Object.defineProperty(viewport, 'scrollHeight', { value: 1000 });
      Object.defineProperty(viewport, 'clientHeight', { value: 500 });
      const scrollTo = (top: number) => {
        viewport.scrollTop = top;
        act(() => viewport.dispatchEvent(new Event('scroll')));
      };
      const resize = () =>
        act(() => {
          for (const observer of observers.filter((o) => o.el === viewport))
            observer.cb([], observer as unknown as ResizeObserver);
        });

      // The jump starts at the end, so its first frames are still near it.
      scrollTo(500);
      const jump = register.mock.calls.at(-1)?.[0] as (index: number) => void;
      act(() => jump(0));
      expect(scroller.scrolls).toHaveLength(1);
      scrollTo(490);
      scrollTo(200);
      resize();
      expect(scroller.scrolls).toHaveLength(2);

      // The scroll-to-end button lands on the content's end: the latest turn
      // is what the reader chose, so there is no earlier prompt to hold.
      scrollTo(500);
      resize();
      expect(scroller.scrolls).toHaveLength(2);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('releases the streaming follow before jumping to a prompt', () => {
    scroller.scrolls.length = 0;
    const observers: { cb: ResizeObserverCallback; el?: Element }[] = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        cb: ResizeObserverCallback;
        el?: Element;
        constructor(cb: ResizeObserverCallback) {
          this.cb = cb;
          observers.push(this);
        }
        observe(el: Element) {
          this.el = el;
        }
        unobserve() {}
        disconnect() {
          this.el = undefined;
        }
      },
    );
    try {
      const register = vi.fn();
      const render = (response: string) =>
        act(() => {
          root.render(
            <ConversationMessages
              handleQuestion={() => undefined}
              handleQuestionSubmission={() => undefined}
              queries={[{ prompt: 'first', response }]}
              status="loading"
              registerPromptJump={register}
            />,
          );
        });
      render('partial');
      const viewport = container.querySelector<HTMLElement>(
        '[data-slot="message-scroller-viewport"]',
      )!;
      Object.defineProperty(viewport, 'scrollHeight', {
        value: 1000,
        configurable: true,
      });
      Object.defineProperty(viewport, 'clientHeight', { value: 500 });
      viewport.scrollTop = 500;
      const wheels: Event[] = [];
      viewport.addEventListener('wheel', (event) => wheels.push(event));
      const resize = () =>
        act(() => {
          for (const observer of observers.filter((o) => o.el === viewport))
            observer.cb([], observer as unknown as ResizeObserver);
        });

      const jump = register.mock.calls.at(-1)?.[0] as (index: number) => void;
      act(() => jump(0));
      expect(wheels).toHaveLength(1);
      expect(scroller.scrolls).toHaveLength(1);
      expect(scroller.scrolls[0][1]).toMatchObject({
        align: 'start',
        behavior: 'auto',
      });

      resize();
      expect(scroller.scrolls).toHaveLength(2);
      expect(scroller.scrolls[1][0]).toBe('q-0');
      expect(scroller.scrolls[1][1]).toMatchObject({
        align: 'start',
        behavior: 'auto',
      });

      // A real user scroll still releases the hold.
      act(() => {
        viewport.dispatchEvent(
          new WheelEvent('wheel', { deltaY: 40, bubbles: true }),
        );
      });
      resize();
      expect(scroller.scrolls).toHaveLength(2);

      act(() => jump(0));
      expect(scroller.scrolls).toHaveLength(3);
      // The jumped-to prompt stays in view while the answer keeps growing.
      act(() => {
        viewport.scrollTop = 100;
      });
      Object.defineProperty(viewport, 'scrollHeight', {
        value: 1400,
        configurable: true,
      });
      render('partial answer that grew');
      expect(viewport.scrollTop).toBe(100);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('keeps the jumped-to prompt at the top after the chat reflows', async () => {
    const observers: { cb: ResizeObserverCallback; el?: Element }[] = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        cb: ResizeObserverCallback;
        el?: Element;
        constructor(cb: ResizeObserverCallback) {
          this.cb = cb;
          observers.push(this);
        }
        observe(el: Element) {
          this.el = el;
        }
        unobserve() {}
        disconnect() {
          this.el = undefined;
        }
      },
    );
    vi.stubGlobal(
      'matchMedia',
      vi.fn(() => ({ matches: true })),
    );
    const frames: FrameRequestCallback[] = [];
    vi.stubGlobal('requestAnimationFrame', (frame: FrameRequestCallback) => {
      frames.push(frame);
      return frames.length;
    });
    vi.stubGlobal('cancelAnimationFrame', () => undefined);
    const flush = () =>
      act(async () => {
        await Promise.resolve();
        for (let pass = 0; pass < 10 && frames.length > 0; pass += 1)
          for (const frame of frames.splice(0)) frame(0);
      });
    let viewport: HTMLElement | null = null;
    const layout = (
      offset: number,
    ): Record<string, { top: number; height: number }> => ({
      'q-0': { top: 1000 + offset, height: 120 },
      'q-1': { top: 1300 + offset, height: 120 },
      'q-2': { top: 1500 + offset, height: 120 },
    });
    let positions = layout(0);
    const box = (top: number, height: number) =>
      ({ top, bottom: top + height, height }) as DOMRect;
    const geometry = vi
      .spyOn(HTMLElement.prototype, 'getBoundingClientRect')
      .mockImplementation(function (this: HTMLElement) {
        const position = positions[this.dataset.messageId ?? ''];
        if (position) {
          const scrollTop = viewport?.scrollTop ?? 0;
          return box(position.top - scrollTop, position.height);
        }
        if (this.dataset.slot === 'message-scroller-viewport')
          return box(0, 400);
        if (this.dataset.slot === 'message-scroller-content')
          return box(-(viewport?.scrollTop ?? 0), 2000);
        return box(0, 0);
      });
    try {
      const register = vi.fn();
      const render = (queries: { prompt: string }[]) =>
        act(() => {
          root.render(
            <ConversationMessages
              handleQuestion={() => undefined}
              handleQuestionSubmission={() => undefined}
              queries={queries}
              status="idle"
              registerPromptJump={register}
            />,
          );
        });
      render([{ prompt: 'first' }, { prompt: 'second' }]);
      viewport = container.querySelector<HTMLElement>(
        '[data-slot="message-scroller-viewport"]',
      )!;
      await flush();

      render([{ prompt: 'first' }, { prompt: 'second' }, { prompt: 'third' }]);
      await flush();
      expect(positions['q-2'].top - viewport.scrollTop).toBe(64);

      const jump = register.mock.calls.at(-1)?.[0] as (index: number) => void;
      act(() => jump(0));
      await flush();
      expect(viewport.scrollTop).toBe(1000);

      // A narrower panel wraps the text, so the prompt sits lower than before.
      positions = layout(200);
      act(() => {
        for (const observer of observers.filter((o) => o.el === viewport))
          observer.cb([], observer as unknown as ResizeObserver);
      });
      await flush();
      expect(viewport.scrollTop).toBe(1200);
    } finally {
      geometry.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it('collapses the pin spacer once it has scrolled below the fold', () => {
    render([{ prompt: 'hi', response: 'hello' }]);

    const viewport = container.querySelector<HTMLElement>(
      '[data-slot="message-scroller-viewport"]',
    )!;
    const spacer = container.querySelector<HTMLElement>(
      '[data-message-scroller-spacer]',
    )!;
    expect(spacer.className).not.toContain('max-h-0');

    spacer.style.height = '200px';
    Object.defineProperty(viewport, 'scrollHeight', { value: 1000 });
    Object.defineProperty(viewport, 'clientHeight', { value: 500 });
    act(() => {
      viewport.dispatchEvent(new Event('scroll'));
    });

    expect(spacer.className).toContain('max-h-0');
  });

  describe('following a streaming answer', () => {
    const stream = (response: string, next?: string) =>
      act(() => {
        root.render(
          <ConversationMessages
            handleQuestion={() => undefined}
            handleQuestionSubmission={() => undefined}
            queries={[
              { prompt: 'first', response: 'done' },
              { prompt: 'second', response },
              ...(next ? [{ prompt: next, response: 'b' }] : []),
            ]}
            status="loading"
          />,
        );
      });

    // jsdom has no layout: fake a viewport at the bottom whose content then
    // grows by one 23px row, with the pin spacer at `spacerHeight`. A
    // `gesture` is dispatched on the viewport (or on `onTarget` inside it)
    // before the growth.
    const growByOneRow = (
      spacerHeight: number,
      gesture?: Event | Event[],
      onTarget?: HTMLElement,
    ) => {
      stream('a');
      const viewport = container.querySelector<HTMLElement>(
        '[data-slot="message-scroller-viewport"]',
      )!;
      const spacer = container.querySelector<HTMLElement>(
        '[data-message-scroller-spacer]',
      )!;
      Object.defineProperty(spacer, 'offsetHeight', { value: spacerHeight });
      Object.defineProperty(viewport, 'clientHeight', { value: 500 });
      let scrollHeight = 1000;
      Object.defineProperty(viewport, 'scrollHeight', {
        get: () => scrollHeight,
        configurable: true,
      });
      viewport.scrollTop = 500;
      act(() => {
        viewport.dispatchEvent(new Event('scroll'));
        if (onTarget) viewport.firstElementChild!.appendChild(onTarget);
        for (const event of [gesture ?? []].flat())
          (onTarget ?? viewport).dispatchEvent(event);
      });
      scrollHeight = 1023;
      stream('a longer answer');
      return viewport;
    };

    it('leaves the scroll to the primitive while the question is pinned', () => {
      expect(growByOneRow(300).scrollTop).toBe(500);
    });

    // The bottom of a 1023px content in a 500px viewport.
    it('keeps the answer’s end in view once nothing is pinned', () => {
      expect(growByOneRow(0).scrollTop).toBe(523);
    });

    // A scroll gesture releases the primitive's pin but leaves its spacer;
    // the spacer's height alone must not stop the answer being followed. Its
    // end is followed, not the spacer's: 3px short of the bottom.
    it.each([
      ['a wheel', new WheelEvent('wheel', { deltaY: 40, bubbles: true })],
      ['a touch drag', new Event('touchmove', { bubbles: true })],
      [
        'a scroll key',
        new KeyboardEvent('keydown', { key: 'PageDown', bubbles: true }),
      ],
    ])('follows the answer again once %s releases the pin', (_, gesture) => {
      expect(growByOneRow(3, gesture).scrollTop).toBe(520);
    });

    // A released pin's spacer still showing under the answer: its end has
    // not reached the bottom, so following would scroll into the spacer.
    it('does not follow into a released spacer the answer has not reached', () => {
      const wheel = new WheelEvent('wheel', { deltaY: -40, bubbles: true });
      expect(growByOneRow(200, wheel).scrollTop).toBe(500);
    });

    // Opening a step resizes the answer; following would scroll the step
    // away from the pointer that just clicked it.
    it('stops following when a step is opened or closed', () => {
      const toggle = document.createElement('button');
      toggle.setAttribute('aria-expanded', 'false');
      const click = new MouseEvent('click', { bubbles: true });
      expect(growByOneRow(0, click, toggle).scrollTop).toBe(500);
    });

    // A wheel released the pin but left its spacer; that spacer holds
    // nothing, so a toggle stops the follow as it would without one.
    it('stops following on a toggle after a gesture released the pin', () => {
      const toggle = document.createElement('button');
      toggle.setAttribute('aria-expanded', 'false');
      const wheel = new WheelEvent('wheel', { deltaY: 40, bubbles: true });
      const click = new MouseEvent('click', { bubbles: true });
      expect(growByOneRow(3, [wheel, click], toggle).scrollTop).toBe(500);
    });

    it('keeps following after a click that toggles nothing', () => {
      const click = new MouseEvent('click', { bubbles: true });
      const plain = document.createElement('span');
      expect(growByOneRow(0, click, plain).scrollTop).toBe(523);
    });

    it('ignores keys that do not scroll', () => {
      const typing = new KeyboardEvent('keydown', { key: 'a', bubbles: true });
      expect(growByOneRow(3, typing).scrollTop).toBe(500);
    });

    const autoScroll = () =>
      scroller.autoScroll[scroller.autoScroll.length - 1];

    // The primitive measures its follow without the spacer; following the
    // bottom from here would scroll the spacer away under the reader.
    it('stops the primitive following the bottom while a released spacer shows', () => {
      const wheel = new WheelEvent('wheel', { deltaY: -40, bubbles: true });
      growByOneRow(200, wheel);
      expect(autoScroll()).toBe(false);
      stream('a longer answer', 'third');
      expect(autoScroll()).toBe(true);
    });

    it('keeps the question pinned when the answer ends under it', () => {
      growByOneRow(300);
      expect(autoScroll()).toBe(true);
      act(() => {
        root.render(
          <ConversationMessages
            handleQuestion={() => undefined}
            handleQuestionSubmission={() => undefined}
            queries={[
              { prompt: 'first', response: 'done' },
              { prompt: 'second', response: 'a longer answer' },
            ]}
            status="idle"
          />,
        );
      });
      expect(autoScroll()).toBe(false);
    });

    // A swipe over a frame reaches this page only as a scroll.
    describe('a scroll with the focus in a frame', () => {
      const scrollInFrame = (place: string, questionTop = 0) => {
        const holder = document.createElement('div');
        holder.innerHTML = `<div ${place}><iframe></iframe></div>`;
        vi.spyOn(document, 'activeElement', 'get').mockReturnValue(
          holder.querySelector('iframe'),
        );
        vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(
          function (this: Element) {
            const top =
              this.getAttribute('data-scroll-anchor') === 'true'
                ? questionTop
                : 0;
            return { top, bottom: top, height: 0 } as DOMRect;
          },
        );
        stream('a');
        container.querySelector<HTMLElement>(
          '[data-message-scroller-spacer]',
        )!.style.height = '200px';
        growByOneRow(200, new Event('scroll', { bubbles: true }), holder);
      };
      afterEach(() => {
        vi.restoreAllMocks();
      });

      it('releases the pin when the frame is a visual', () => {
        scrollInFrame('data-visual');
        expect(autoScroll()).toBe(false);
      });

      it('is the app’s own when it ends where the question is pinned', () => {
        scrollInFrame('data-visual', 64);
        expect(autoScroll()).toBe(true);
      });

      it('changes nothing in a chat without visuals', () => {
        scrollInFrame('data-app');
        expect(autoScroll()).toBe(true);
      });
    });

    it('stops following when a visual is pressed', () => {
      const visual = document.createElement('div');
      visual.setAttribute('data-visual', '');
      const click = new MouseEvent('click', { bubbles: true });
      expect(growByOneRow(0, click, visual).scrollTop).toBe(500);
    });

    it('pins the next question again after a release', () => {
      const viewport = growByOneRow(
        3,
        new WheelEvent('wheel', { deltaY: 40, bubbles: true }),
      );
      viewport.scrollTop = 500;
      Object.defineProperty(viewport, 'scrollHeight', {
        get: () => 1046,
        configurable: true,
      });
      stream('a longer answer', 'third');
      expect(viewport.scrollTop).toBe(500);
    });
  });

  // Firefox stops anchoring for good after a few corrections in a row, as when
  // the visuals of a chat that opens get their heights.
  describe('scroll anchoring as a chat opens', () => {
    const open = (toolCalls?: Query['tool_calls']) => {
      render([{ prompt: 'hi', response: 'hello', tool_calls: toolCalls }]);
      return container.querySelector<HTMLElement>(
        '[data-slot="message-scroller-viewport"]',
      )!;
    };
    const visual: Query['tool_calls'] = [
      {
        tool_name: 'show_visual',
        action_name: 'show_visual',
        call_id: 'v',
        arguments: {},
        visual: { id: 'v1', title: 'Fees' },
      },
    ];

    it('waits for the first gesture in a chat with visuals', () => {
      const viewport = open(visual);
      expect(viewport.style.overflowAnchor).toBe('none');
      viewport.dispatchEvent(new WheelEvent('wheel', { bubbles: true }));
      expect(viewport.style.overflowAnchor).toBe('');
    });

    it('is left alone in any other chat', () => {
      expect(open().style.overflowAnchor ?? '').toBe('');
    });
  });

  describe('holding the streaming answer’s height', () => {
    type FakeObserver = { cb: ResizeObserverCallback; el?: Element };
    let observers: FakeObserver[];

    beforeEach(() => {
      observers = [];
      vi.stubGlobal(
        'ResizeObserver',
        class {
          cb: ResizeObserverCallback;
          el?: Element;
          constructor(cb: ResizeObserverCallback) {
            this.cb = cb;
            observers.push(this);
          }
          observe(el: Element) {
            this.el = el;
          }
          unobserve() {}
          disconnect() {}
        },
      );
    });

    afterEach(() => {
      vi.unstubAllGlobals();
    });

    const renderTurn = (
      status: 'loading' | 'idle' | 'awaiting_tool_actions',
      next?: Query,
    ) =>
      act(() => {
        root.render(
          <ConversationMessages
            handleQuestion={() => undefined}
            handleQuestionSubmission={() => undefined}
            queries={[
              { prompt: 'first', response: 'done' },
              { prompt: 'second', response: 'streaming' },
              ...(next ? [next] : []),
            ]}
            status={status}
          />,
        );
      });

    const answer = (index: number) =>
      container.querySelector<HTMLElement>(`[data-message-id="a-${index}"]`)!;

    // jsdom has no layout: report a size for the item as the browser would.
    const resize = (el: HTMLElement, blockSize: number) =>
      act(() => {
        const observer = observers.find((o) => o.el === el)!;
        observer.cb(
          [
            {
              target: el,
              borderBoxSize: [{ blockSize, inlineSize: 600 }],
            } as unknown as ResizeObserverEntry,
          ],
          observer as unknown as ResizeObserver,
        );
      });

    it('lets the streaming answer grow but not shrink', () => {
      renderTurn('loading');
      const item = answer(1);
      resize(item, 300);
      expect(item.style.minHeight).toBe('300px');
      resize(item, 260);
      expect(item.style.minHeight).toBe('300px');
      resize(item, 340);
      expect(item.style.minHeight).toBe('340px');
      expect(answer(0).style.minHeight).toBe('');
    });

    // The end of a stream shrinks the turn too (a step window folding, the
    // status line going); releasing then dropped the pinned question.
    it('keeps the hold after the stream ends', () => {
      renderTurn('loading');
      const item = answer(1);
      resize(item, 300);
      renderTurn('idle');
      expect(item.style.minHeight).toBe('300px');
    });

    it('releases the hold when the next question arrives', () => {
      renderTurn('loading');
      const item = answer(1);
      resize(item, 300);
      renderTurn('idle');
      renderTurn('loading', { prompt: 'third' });
      expect(item.style.minHeight).toBe('');
    });

    it('keeps the hold across an approval, not into a retry', () => {
      renderTurn('loading');
      const item = answer(1);
      resize(item, 300);
      renderTurn('awaiting_tool_actions');
      renderTurn('loading');
      expect(item.style.minHeight).toBe('300px');
      renderTurn('idle');
      renderTurn('loading');
      expect(item.style.minHeight).toBe('');
    });
  });

  describe('a resize while the chat sits at its end', () => {
    let observers: { cb: ResizeObserverCallback; el?: Element }[];

    beforeEach(() => {
      observers = [];
      vi.stubGlobal(
        'ResizeObserver',
        class {
          cb: ResizeObserverCallback;
          el?: Element;
          constructor(cb: ResizeObserverCallback) {
            this.cb = cb;
            observers.push(this);
          }
          observe(el: Element) {
            this.el = el;
          }
          unobserve() {}
          disconnect() {}
        },
      );
    });

    afterEach(() => {
      vi.unstubAllGlobals();
    });

    // jsdom has no layout: a viewport at the bottom whose content then grows
    // by 300px (an image loading), reported as the browser would.
    const growContent = (spacerHeight: number) => {
      render([{ prompt: 'hi', response: 'hello ![chart](chart.png)' }]);
      const viewport = container.querySelector<HTMLElement>(
        '[data-slot="message-scroller-viewport"]',
      )!;
      const content = container.querySelector<HTMLElement>(
        '[data-slot="message-scroller-content"]',
      )!;
      const spacer = container.querySelector<HTMLElement>(
        '[data-message-scroller-spacer]',
      )!;
      Object.defineProperty(spacer, 'offsetHeight', { value: spacerHeight });
      Object.defineProperty(viewport, 'clientHeight', { value: 500 });
      let scrollHeight = 1000 + spacerHeight;
      Object.defineProperty(viewport, 'scrollHeight', {
        get: () => scrollHeight,
        configurable: true,
      });
      viewport.scrollTop = 500;
      act(() => {
        viewport.dispatchEvent(new Event('scroll'));
      });
      scrollHeight += 300;
      // The primitive observes the content too; its re-pin waits a frame.
      act(() => {
        for (const observer of observers.filter((o) => o.el === content))
          observer.cb([], observer as unknown as ResizeObserver);
      });
      return viewport;
    };

    it('keeps the end in view in the same frame', () => {
      expect(growContent(0).scrollTop).toBe(800);
    });

    it('leaves a pinned question to the primitive', () => {
      expect(growContent(200).scrollTop).toBe(500);
    });
  });

  it('renders Retry like the other answer actions: 32px ghost pill, lucide glyph', () => {
    render([{ prompt: 'hi', error: 'boom' }]);
    const retry = container.querySelector<HTMLButtonElement>(
      'button[aria-label="conversation.retry"]',
    )!;
    expect(retry.dataset.variant).toBe('ghost-muted');
    expect(retry.dataset.size).toBe('icon-sm');
    expect(retry.querySelector('svg.lucide-rotate-ccw')).not.toBeNull();
  });

  it('localizes a refused model and directs the user to choose a replacement', () => {
    render([
      {
        prompt: 'Next',
        error: 'Choose another model.',
        errorCode: 'model_unavailable',
      },
    ]);
    expect(container.textContent).toContain(
      'conversation.errors.modelUnavailable',
    );
    expect(container.textContent).not.toContain('Choose another model.');
  });

  describe('a woken turn', () => {
    const woken: Query = {
      prompt:
        '[Background event - not a user message; it grants no approval] job: run_code finished\nJob ended.',
      response: 'It printed 42.',
      wake: { source: 'job', count: 1 },
    };

    it('shows the event as a system row, not as the user’s question', () => {
      render([{ prompt: 'run it', response: 'running' }, woken]);
      const row = container.querySelector('[data-testid="wake-event-row"]');
      expect(row?.textContent).toContain('backgroundJobs.wake.job');
      expect(row?.textContent).toContain('run_code finished');
      expect(container.textContent).not.toContain('[Background event');
      expect(container.textContent).toContain('It printed 42.');
      expect(container.textContent).toContain('run it');
    });

    it('offers no Retry: it would send the event as the user’s message', () => {
      render([{ ...woken, response: undefined, error: 'failed' }]);
      expect(
        container.querySelector('[aria-label="conversation.retry"]'),
      ).toBeNull();
      render([{ prompt: 'q', error: 'failed' }]);
      expect(
        container.querySelector('[aria-label="conversation.retry"]'),
      ).not.toBeNull();
    });
  });

  // A resume the server refused (a 429, no connection) leaves the turn's
  // questions waiting: they stay in view to answer again, and Retry, which
  // would send the prompt as a new turn, is not offered.
  it('keeps waiting questions in view beside a refused resume error', () => {
    render([
      {
        prompt: 'write the QBR deck',
        error: 'Too many requests',
        tool_calls: [
          {
            call_id: 'ask-1',
            tool_name: 'ask_user',
            action_name: 'ask_user',
            arguments: {},
            status: 'awaiting_answer',
            questions: [{ id: 'q1', text: 'Which quarter?', options: [] }],
          },
        ],
      },
    ]);
    expect(container.textContent).toContain('ask-1');
    expect(container.textContent).toContain('Too many requests');
    expect(
      container.querySelector('[aria-label="conversation.retry"]'),
    ).toBeNull();
  });

  // The same for approvals: deciding the cards again is the retry.
  it('keeps waiting approvals in view beside a refused resume error', () => {
    render([
      {
        prompt: 'create two issues',
        error: 'Too many requests',
        tool_calls: [
          {
            call_id: 'approve-1',
            tool_name: 'github',
            action_name: 'create_issue',
            arguments: {},
            status: 'awaiting_approval',
          },
        ],
      },
    ]);
    expect(container.textContent).toContain('approve-1');
    expect(container.textContent).toContain('Too many requests');
    expect(
      container.querySelector('[aria-label="conversation.retry"]'),
    ).toBeNull();
  });

  it('keeps a timed-out message partial answer visible beside its error', () => {
    render([
      {
        prompt: 'q',
        response: 'Saved progress',
        error: 'Stopped: time limit.',
        errorCode: 'time_limit',
      },
    ]);
    expect(document.body.textContent).toContain('Saved progress');
    expect(document.body.textContent).toContain(
      'conversation.errors.timeLimit',
    );
  });

  describe('a turn that failed after part of its answer', () => {
    const cut = (over: Partial<Query> = {}): Query => ({
      prompt: 'q',
      response: 'Half an ans',
      error: 'Broken.',
      ...over,
    });

    it('keeps the part when the connection was lost, with Retry', () => {
      render([cut({ errorCode: 'connection_lost' })]);
      expect(container.textContent).toContain('Half an ans');
      expect(container.textContent).toContain('Broken.');
      expect(
        container.querySelector('[aria-label="conversation.retry"]'),
      ).not.toBeNull();
    });

    const drawn = {
      call_id: 'v',
      tool_name: 'show_visual',
      action_name: 'show_visual',
      arguments: {},
      status: 'completed',
      visual: { id: 'v1', title: 'Fees' },
    } as const;
    const waitingStep: Partial<Query> = {
      tool_calls: [
        { ...drawn, visual: undefined, status: 'awaiting_approval' },
      ],
    };
    const bubbles = () =>
      [...container.querySelectorAll<HTMLElement>('[data-type]')]
        .map((bubble) => bubble.dataset.type)
        .slice(1);

    it.each([
      ['connection_lost', cut({ errorCode: 'connection_lost' })],
      ['time_limit', cut({ errorCode: 'time_limit' })],
      ['a failed workflow', cut({ workflow_run_id: 'run-1' })],
      ['model_limit', cut({ errorCode: 'model_limit' })],
      ['an error without a code', cut()],
      [
        'model_limit, with only a chart',
        cut({ response: '', errorCode: 'model_limit', tool_calls: [drawn] }),
      ],
    ])('shows the part and what stopped it as one answer: %s', (_, query) => {
      render([query]);
      expect(bubbles()).toEqual(['ANSWER']);
      expect(
        container.querySelectorAll('[aria-label="conversation.retry"]'),
      ).toHaveLength(1);
    });

    // A visual starts again when its place in the page is new.
    it.each([
      ['its text', { response: 'Half an ans' }],
      ['its visual', { response: '', tool_calls: [drawn] }],
      ['a step that waits', { ...waitingStep, response: '' }],
    ])('leaves %s where it is when the error comes', (_, part) => {
      const { error, ...answer } = cut(part);
      render([answer]);
      const bubble = container.querySelector('[data-type="ANSWER"]');
      expect(bubble).not.toBeNull();
      render([{ ...answer, error }]);
      expect(container.querySelector('[data-type="ANSWER"]')).toBe(bubble);
    });

    it('is a failed answer while only its steps are there', () => {
      render([
        cut({
          response: '',
          errorCode: 'time_limit',
          tool_calls: [{ ...drawn, tool_name: 'search', visual: undefined }],
        }),
      ]);
      expect(bubbles()).toEqual(['ANSWER', 'ERROR']);
    });

    it.each([
      ['stopped', 'conversation.errors.stoppedPart'],
      ['client_disconnect', 'conversation.errors.clientDisconnectPart'],
    ])('does not say that nothing was written: %s', (errorCode, text) => {
      render([cut({ response: '', errorCode, tool_calls: [drawn] })]);
      expect(bubbles()).toEqual(['ANSWER']);
      expect(container.textContent).toContain(text);
    });

    it('takes an answer of blank lines for none', () => {
      render([cut({ response: '\n\n' })]);
      expect(bubbles()).toEqual(['ERROR']);
    });

    it('shows no empty bubble when nothing had arrived', () => {
      render([cut({ response: '', errorCode: 'connection_lost' })]);
      expect(container.textContent).toBe('qBroken.');
    });
  });

  it('keeps the partial answer on a resumed workflow after reload', () => {
    render([
      {
        prompt: 'Review orders',
        response: 'First item',
        workflow_run_id: 'run-1',
        error: 'Choose another model for Review.',
        errorCode: 'workflow_model_unavailable',
        errorParams: { step: 'Review' },
      },
    ]);
    expect(container.textContent).toContain('First item');
    expect(container.textContent).toContain(
      'conversation.errors.workflowModelUnavailable',
    );
  });

  it('does not render the termination placeholder as a partial answer', () => {
    render([
      {
        prompt: 'q',
        response:
          'Response was terminated prior to completion, try regenerating.',
        error: 'Stopped: time limit.',
        errorCode: 'time_limit',
      },
    ]);
    expect(container.textContent).not.toContain('Response was terminated');
    expect(container.textContent).toContain('conversation.errors.timeLimit');
  });

  it('keeps an earlier artifact usable from a timed-out partial answer', () => {
    const open = vi.fn();
    render(
      [
        {
          prompt: 'create',
          response: 'Created it.',
          tool_calls: [
            {
              call_id: 'done',
              tool_name: 'code_executor',
              action_name: 'run_code',
              arguments: {},
              status: 'completed',
              artifacts: [{ id: 'a1', ref: 'A1', filename: 'result.txt' }],
            },
          ],
        },
        {
          prompt: 'describe',
          response: 'See [the result](artifact:A1).',
          error: 'Stopped: time limit.',
          errorCode: 'time_limit',
        },
      ],
      false,
      open,
    );
    const buttons = container.querySelectorAll<HTMLButtonElement>(
      '[data-testid="open-artifact"]',
    );
    expect(buttons).toHaveLength(2);
    act(() => buttons[1].click());
    expect(open).toHaveBeenCalledWith({ id: 'a1', toolName: 'code_executor' });
  });

  it.each([
    '',
    'Response was terminated prior to completion, try regenerating.',
  ])(
    'shows saved calls when a time-limited turn has no answer text: %s',
    (response) => {
      render([
        {
          prompt: 'q',
          response,
          error: 'Stopped: time limit.',
          errorCode: 'time_limit',
          tool_calls: [
            {
              call_id: 'saved-call',
              tool_name: 'code_executor',
              action_name: 'run_code',
              arguments: {},
              status: 'completed',
            },
          ],
        },
      ]);
      expect(container.textContent).toContain('saved-call');
      expect(container.textContent).not.toContain('Response was terminated');
      expect(container.textContent).toContain('conversation.errors.timeLimit');
    },
  );

  it.each(['Here is the chart.', undefined])(
    'keeps the visual the reader saw above an error that came after it: %s',
    (response) => {
      render([
        {
          prompt: 'q',
          response,
          error: 'x',
          errorCode: 'server_error',
          tool_calls: [
            {
              call_id: 'drawn',
              tool_name: 'show_visual',
              action_name: 'show_visual',
              arguments: { title: 'Fees' },
              status: 'completed',
              visual: { id: 'v1', title: 'Fees' },
            },
          ],
        },
      ]);
      expect(container.textContent).toContain('drawn');
      expect(container.textContent).toContain(response ?? 'drawn');
      expect(container.textContent).toContain(
        'conversation.errors.serverError',
      );
    },
  );

  it('keeps a failed workflow’s steps above its error', () => {
    render([
      {
        prompt: 'plan a trip',
        error: 'The run stopped.',
        workflow_run_id: 'run-1',
        workflow: {
          steps: [
            {
              nodeId: 'w',
              nodeType: 'agent',
              title: 'Check the weather',
              status: 'failed',
              error: 'model timed out',
            },
          ],
        },
      },
    ]);
    expect(container.textContent).toContain('Check the weather');
  });

  it('keeps research-only progress visible after a time limit', () => {
    render([
      {
        prompt: 'Research the question',
        error: 'Stopped: time limit.',
        errorCode: 'time_limit',
        research: {
          status: 'researching',
          plan: [{ query: 'Saved research step', status: 'complete' }],
        },
      },
    ]);
    expect(container.textContent).toContain('Saved research step');
    expect(container.textContent).toContain('conversation.errors.timeLimit');
  });
});
