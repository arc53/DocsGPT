import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

import type {
  GuardrailCatalog,
  GuardrailsConfig,
  GuardrailStage,
} from '../types';

const getGuardrailCatalog = vi.fn();
vi.mock('../../api/services/userService', () => ({
  default: {
    getGuardrailCatalog: (...args: unknown[]) => getGuardrailCatalog(...args),
  },
}));

// A stable `t`: the component refetches the catalog whenever `t` changes.
const t = (key: string) => key;
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t }),
}));

import GuardrailsSection, { GuardrailsEditor } from './GuardrailsSection';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const catalog: GuardrailCatalog = {
  enabled: false,
  checks: [
    {
      name: 'pii',
      label: 'PII',
      description: 'Detects personal data',
      stages: ['input', 'output'],
      supports_redaction: true,
      latency_hint_ms: 50,
      remote: false,
      available: false,
    },
    {
      name: 'policy',
      label: 'Policy',
      description: 'LLM judge',
      stages: ['input'],
      supports_redaction: false,
      latency_hint_ms: 1500,
      remote: true,
      available: true,
    },
  ],
  stages: ['input', 'output'],
  modes: ['monitor_only', 'scan_all'],
  actions_by_stage: {
    input: ['flag', 'block'],
    retrieval: ['flag'],
    tool_result: ['flag'],
    output: ['flag', 'redact', 'block'],
  },
  default_block_message: 'No',
  pii_entities: ['EMAIL', 'PHONE'],
  default_pii_entities: ['EMAIL'],
  floor: {
    enabled: true,
    mode: 'scan_all',
    fail_open: true,
    timeout_ms: 2000,
    block_message: '',
    controls: [
      {
        check: 'pii',
        stage: 'output',
        action: 'block',
        enabled: true,
        settings: {},
      },
    ],
  },
};

const config: GuardrailsConfig = {
  enabled: true,
  mode: 'monitor_only',
  fail_open: true,
  timeout_ms: 2000,
  block_message: 'Sorry',
  controls: [
    {
      check: 'pii',
      stage: 'input',
      action: 'flag',
      enabled: true,
      settings: { entities: ['EMAIL'] },
    },
    {
      check: 'policy',
      stage: 'input',
      action: 'flag',
      enabled: true,
      settings: { policy: '' },
    },
    {
      check: 'gone',
      stage: 'input',
      action: 'flag',
      enabled: true,
      settings: {},
    },
  ],
};

describe('GuardrailsSection', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    getGuardrailCatalog.mockReset();
    getGuardrailCatalog.mockResolvedValue({
      json: async () => ({ success: true, ...catalog }),
    });
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const q = (testId: string) =>
    container.querySelector<HTMLElement>(`[data-testid="${testId}"]`);

  const render = async (
    props: Partial<Parameters<typeof GuardrailsSection>[0]> = {},
  ) => {
    await act(async () => {
      root.render(
        <GuardrailsSection
          value={config}
          onChange={() => undefined}
          token="tok"
          {...props}
        />,
      );
    });
    await act(async () => {
      q('guardrails-toggle')?.click();
    });
  };

  it('opens itself when drafted and marks the on/off row', async () => {
    const onUndo = vi.fn();
    await act(async () => {
      root.render(
        <GuardrailsSection
          value={config}
          onChange={() => undefined}
          token="tok"
          drafted
          onUndo={onUndo}
        />,
      );
    });
    expect(q('guardrails-toggle')?.getAttribute('aria-expanded')).toBe('true');
    const row = q('guardrails-enabled')!.closest('[data-slot="setting-row"]')!;
    expect(row.getAttribute('data-drafted')).toBe('true');
    await act(async () =>
      row
        .querySelector<HTMLButtonElement>('[data-slot="drafted-badge"] button')!
        .click(),
    );
    expect(onUndo).toHaveBeenCalledTimes(1);
  });

  it('announces whether the section is open with aria-expanded', async () => {
    await render();
    expect(q('guardrails-toggle')?.getAttribute('aria-expanded')).toBe('true');
    await act(async () => {
      q('guardrails-toggle')?.click();
    });
    expect(q('guardrails-toggle')?.getAttribute('aria-expanded')).toBe('false');
  });

  // The header is a section-toggle with a leading lucide chevron; the badges
  // sit beside it and the panel draws the focus ring.
  it('renders the header as a section-toggle with the badges beside it', async () => {
    await render();
    const toggle = q('guardrails-toggle')!;
    expect(toggle.dataset.variant).toBe('section-toggle');
    expect(toggle.dataset.size).toBe('sm');
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    const chevron = toggle.firstElementChild!;
    expect(chevron.matches('svg.lucide-chevron-right')).toBe(true);
    expect(chevron.getAttribute('class')).toContain('rotate-90');
    expect(toggle.querySelectorAll('svg')).toHaveLength(1);
    // The heading wraps the button (a button's children are presentational,
    // so a heading inside it would be lost to screen readers).
    expect(toggle.querySelector('h2')).toBeNull();
    const heading = toggle.closest('h2')!;
    expect(heading.textContent).toBe('agents.form.sections.guardrails');

    const active = q('guardrails-active-badge')!;
    const incomplete = q('guardrails-incomplete-badge')!;
    expect(toggle.contains(active)).toBe(false);
    expect(toggle.contains(incomplete)).toBe(false);
    expect(active.parentElement).toBe(heading.parentElement);
    expect(heading.parentElement?.firstElementChild).toBe(heading);

    // A place, not a thing: the section is a subtle panel on the page, and
    // Card draws the ring for the section-toggle inside it.
    const panel = q('guardrails-section')!;
    expect(panel.contains(toggle)).toBe(true);
    expect(panel.dataset.slot).toBe('card');
    expect(panel.dataset.variant).toBe('subtle');
    expect(panel.dataset.padding).toBe('lg');
    expect(panel.className).toContain(
      'has-[[data-variant=section-toggle]:focus-visible]:ring-3',
    );

    await act(async () => toggle.click());
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(chevron.getAttribute('class')).not.toContain('rotate-90');
  });

  // The panel spaces header and body with gap-5 like the other form
  // sections, and the body stacks its rows with a gap-5 flex column rather
  // than per-child margins.
  it('spaces the panel and its body with gap-5, not margins', async () => {
    await render({ disabled: true });
    const panel = q('guardrails-section')!;
    expect(panel.className.split(' ')).toContain('gap-5');
    expect(panel.className.split(' ')).not.toContain('gap-3');
    // Header and Collapsible share one wrapper; the body carries the
    // panel's gap-5 as padding, so it folds away with it.
    const toggle = q('guardrails-toggle')!;
    const body = document.getElementById(toggle.getAttribute('aria-controls')!)!
      .firstElementChild!.firstElementChild as HTMLElement;
    expect(body.className.split(' ')).toContain('pt-5');
    expect(body.className.split(' ')).toEqual(
      expect.arrayContaining(['flex', 'flex-col', 'gap-5']),
    );
    // Notices, Enable row, mode, checks, block message, fail-open, timeout.
    expect(body.children.length).toBeGreaterThanOrEqual(9);
    for (const child of Array.from(body.children)) {
      expect(child.getAttribute('class') ?? '').not.toMatch(/(^|\s)mt-\d/);
    }
    // The checks list keeps its own tighter gap.
    const checks = q('guardrail-orphan-gone')!.parentElement!;
    expect(checks.className.split(' ')).toContain('gap-3');
  });

  it('renders the header pills as badges in their status roles', async () => {
    await render();
    expect(
      q('guardrails-active-badge')?.querySelector(
        '[data-status-level="success"]',
      ),
    ).not.toBeNull();
    expect(
      q('guardrails-incomplete-badge')?.querySelector(
        '[data-status-level="danger"]',
      ),
    ).not.toBeNull();
    expect(q('guardrail-latency-pii')?.dataset.variant).toBe('neutral');
    expect(q('guardrail-latency-pii')?.title).toBe(
      'agents.form.guardrails.latencyHint',
    );
  });

  it('shows the section notices as polite or warning alerts', async () => {
    await render({ disabled: true });
    // View-only: the shared info note, not an announced status.
    const readOnly = q('guardrails-read-only');
    expect(readOnly?.getAttribute('role')).toBe('note');
    expect(readOnly?.dataset.variant).toBe('info');
    expect(readOnly?.textContent).toBe('common.viewOnlyNotice');
    const instance = q('guardrails-instance-disabled');
    expect(instance?.getAttribute('role')).toBe('alert');
    expect(instance?.className).toContain('text-warning');
    const floor = Array.from(
      container.querySelectorAll<HTMLElement>('[role]'),
    ).find((el) =>
      el.textContent?.includes('agents.form.guardrails.floorNotice'),
    );
    expect(floor?.getAttribute('role')).toBe('status');
    expect(floor?.className).toContain('text-info');
  });

  // Item 38: the instance-policy line is an info Alert announced as a note.
  it('renders an instance-enforced control as an info note', async () => {
    await render();
    const note = q('guardrail-floor-pii:output')!;
    expect(note.dataset.slot).toBe('alert');
    expect(note.getAttribute('role')).toBe('note');
    expect(note.className).toContain('text-info');
    expect(note.querySelector('svg.lucide-info')).not.toBeNull();
    expect(note.textContent).toContain('agents.form.guardrails.floorControl');
  });

  // Item 38: a control's setup error is its FormField error, tied to the
  // action select.
  it('announces the setup error under the control row', async () => {
    await render();
    const error = q('guardrail-needs-setup-policy-input')!;
    expect(error.getAttribute('role')).toBe('alert');
    expect(error.textContent).toBe('agents.form.guardrails.setupRequired');
    expect(q('guardrail-needs-setup-pii-input')).toBeNull();
  });

  it('announces an empty PII entity list', async () => {
    await render({
      value: {
        ...config,
        controls: [{ ...config.controls[0], settings: { entities: [] } }],
      },
    });
    await act(async () => {
      q('guardrail-configure-pii-input')?.click();
    });
    const errors = Array.from(container.querySelectorAll('[role="alert"]')).map(
      (el) => el.textContent,
    );
    expect(errors).toContain('agents.form.guardrails.pickAtLeastOne');
  });

  it('uses the pressed-toggle variants for stage chips', async () => {
    await render();
    expect(q('guardrail-stage-pii-input')?.dataset.variant).toBe('secondary');
    const locked = q('guardrail-stage-pii-output');
    expect(locked?.dataset.variant).toBe('secondary');
    // Locked by the floor: on at full colour (aria-disabled, not disabled)
    // with a trailing lucide Lock instead of an emoji, hint on the chip.
    expect(locked?.dataset.slot).toBe('toggle-chip');
    expect((locked as HTMLButtonElement).disabled).toBe(false);
    expect(locked?.getAttribute('aria-disabled')).toBe('true');
    expect(locked?.getAttribute('aria-pressed')).toBe('true');
    expect(locked?.textContent).not.toContain('🔒');
    expect(locked?.querySelector('svg.lucide-lock')).not.toBeNull();
    expect(locked?.title).toBe('agents.form.guardrails.lockedByFloor');
    expect(locked?.parentElement?.hasAttribute('title')).toBe(false);
    expect(q('guardrail-stage-policy-input')?.dataset.variant).toBe(
      'secondary',
    );
  });

  it('marks each stage chip pressed while it is on', async () => {
    await render();
    const chips = Array.from(
      container.querySelectorAll<HTMLElement>(
        '[data-testid^="guardrail-stage-"]',
      ),
    );
    expect(chips.length).toBeGreaterThan(0);
    for (const chip of chips) {
      expect(chip.getAttribute('aria-pressed')).toBe(
        String(chip.dataset.variant === 'secondary'),
      );
    }
  });

  it('toggles stage and PII chips, but never a locked one', async () => {
    const onChange = vi.fn();
    await render({ onChange });
    await act(async () => q('guardrail-stage-pii-output')?.click());
    expect(onChange).not.toHaveBeenCalled();
    await act(async () => q('guardrail-stage-pii-input')?.click());
    expect(onChange).toHaveBeenCalledTimes(1);
    const next = onChange.mock.calls[0][0] as GuardrailsConfig;
    expect(
      next.controls.some((c) => c.check === 'pii' && c.stage === 'input'),
    ).toBe(false);
    onChange.mockClear();
    await act(async () => {
      q('guardrail-configure-pii-input')?.click();
    });
    await act(async () => q('guardrail-pii-PHONE')?.click());
    const pii = (onChange.mock.calls[0][0] as GuardrailsConfig).controls.find(
      (c) => c.check === 'pii' && c.stage === 'input',
    );
    expect(pii?.settings.entities).toEqual(['EMAIL', 'PHONE']);
  });

  it('frames the destructive Remove action only on the tinted card', async () => {
    await render();
    const remove = q('guardrail-remove-pii-input');
    expect(remove?.dataset.variant).toBe('ghost-destructive');
    expect(remove?.dataset.size).toBe('sm');
    const orphan = q('guardrail-orphan-gone')?.querySelector('button');
    expect(orphan?.dataset.variant).toBe('destructive-outline');
    expect(orphan?.dataset.size).toBe('sm');
  });

  it('draws the orphan-guardrail row as a small destructive Card', async () => {
    await render();
    const row = q('guardrail-orphan-gone');
    expect(row?.dataset.slot).toBe('card');
    expect(row?.dataset.tone).toBe('destructive');
    expect(row?.dataset.padding).toBe('sm');
  });

  // S8: form fields and selects are square; only page chrome is pill.
  it('sizes the fields through Input and Textarea props', async () => {
    await render();
    const block = q('guardrails-block-message');
    expect(block?.dataset.size).toBe('default');
    expect(block?.dataset.shape).toBe('default');
    expect(block?.className).not.toContain('bg-card');
    const timeout = q('guardrails-timeout');
    expect(timeout?.dataset.variant).toBe('filled');
    expect(timeout?.dataset.size).toBe('default');
    expect(timeout?.dataset.shape).toBe('default');
    const mode = q('guardrails-mode');
    expect(mode?.dataset.size).toBe('field');
    expect(mode?.dataset.shape).toBe('default');
    const action = q('guardrail-action-pii-input');
    expect(action?.dataset.size).toBe('sm');
    expect(action?.dataset.shape).toBe('default');

    await act(async () => {
      q('guardrail-configure-policy-input')?.click();
    });
    expect(q('guardrail-policy-text')?.dataset.slot).toBe('textarea');
  });

  // The monitor-only line is advice, so the field's muted hint.
  it('explains monitor-only mode in the mode field hint', async () => {
    await render();
    const hint = Array.from(container.querySelectorAll('p')).find(
      (p) => p.textContent === 'agents.form.guardrails.monitorHint',
    )!;
    expect(hint.className.split(' ')).toEqual(
      expect.arrayContaining(['text-muted-foreground', 'text-xs']),
    );
    expect(hint.className).not.toContain('text-warning');
    expect(q('guardrails-mode')?.getAttribute('aria-describedby')).toContain(
      hint.id,
    );
  });

  // Each control's name is a 14px semibold sub-heading.
  it('titles each check card with an xs section header', async () => {
    await render();
    const title = q('guardrail-check-pii')?.querySelector('h4');
    expect(title?.textContent).toBe('PII');
    expect(title?.className.split(' ')).toEqual(
      expect.arrayContaining(['text-foreground', 'text-sm', 'font-semibold']),
    );
  });

  it('renders each check as a small-padded Card', async () => {
    await render();
    const card = q('guardrail-check-pii');
    expect(card?.dataset.slot).toBe('card');
    expect(card?.dataset.variant).toBe('subtle');
    expect(card?.dataset.padding).toBe('sm');
  });

  // O5: a stage panel is a small subtle Card inside the check Card, not a
  // bg-muted box; needs-setup is the destructive tone.
  it('draws each stage panel as a small subtle Card', async () => {
    await render();
    const panel = q('guardrail-remove-pii-input')!.closest<HTMLElement>(
      '[data-slot="card"]',
    )!;
    expect(panel.dataset.testid).not.toBe('guardrail-check-pii');
    expect(panel.dataset.variant).toBe('subtle');
    expect(panel.dataset.padding).toBe('sm');
    expect(panel.dataset.tone).toBeUndefined();
    expect(panel.className).not.toContain('bg-muted');
    const setup = q('guardrail-remove-policy-input')!.closest<HTMLElement>(
      '[data-slot="card"]',
    )!;
    expect(setup.dataset.variant).toBe('subtle');
    expect(setup.dataset.tone).toBe('destructive');
  });

  // Audit 8: on the red needs-setup panel Remove takes the tinted surface's
  // own look (destructive-outline), not red text on the red tint; a
  // configured panel keeps the labelled ghost-destructive.
  it('draws Remove as destructive-outline on a needs-setup panel', async () => {
    await render();
    const setup = q('guardrail-remove-policy-input')!;
    expect(setup.dataset.variant).toBe('destructive-outline');
    expect(setup.dataset.size).toBe('sm');
    const ready = q('guardrail-remove-pii-input')!;
    for (const control of [setup, ready]) {
      expect(control.querySelector('svg.lucide-x')).toBeTruthy();
      expect(control.parentElement?.classList.contains('flex-wrap')).toBe(true);
    }
    expect(ready.dataset.variant).toBe('ghost-destructive');
    expect(ready.dataset.size).toBe('sm');
  });

  it('puts the stage settings fields on the background surface', async () => {
    await render({
      value: {
        ...config,
        controls: config.controls.map((c) =>
          c.check === 'policy'
            ? { ...c, settings: { policy: 'No pricing talk.' } }
            : c,
        ),
      },
    });
    await act(async () => {
      q('guardrail-configure-policy-input')?.click();
    });
    const text = q('guardrail-policy-text')!;
    expect(text.dataset.variant).toBe('default');
    const panel = text.closest<HTMLElement>('[data-slot="card"]')!;
    expect(panel.dataset.tone).toBeUndefined();
    const labels = Array.from(
      panel.querySelectorAll<HTMLElement>('[data-slot="form-field-label"]'),
    );
    expect(labels.length).toBeGreaterThan(1);
    for (const label of labels) {
      expect(label.className).toContain('bg-background');
      expect(label.className).not.toContain('bg-muted');
    }
    const numbers = Array.from(
      panel.querySelectorAll<HTMLInputElement>('input[type="number"]'),
    );
    expect(numbers.length).toBeGreaterThan(0);
    for (const input of numbers) expect(input.dataset.variant).toBe('default');
  });

  // No label surface matches the red soft fill, so a floating label's notch
  // would show as a box; on a needs-setup panel the labels sit above.
  it('sets the labels above the fields on a needs-setup panel', async () => {
    await render();
    await act(async () => {
      q('guardrail-configure-policy-input')?.click();
    });
    const panel = q('guardrail-policy-text')!.closest<HTMLElement>(
      '[data-slot="card"]',
    )!;
    expect(panel.dataset.tone).toBe('destructive');
    expect(panel.querySelector('[data-slot="form-field-label"]')).toBeNull();
    expect(panel.querySelectorAll('label').length).toBeGreaterThan(1);
  });

  it('shows PII entities as toggle chips', async () => {
    await render();
    await act(async () => {
      q('guardrail-configure-pii-input')?.click();
    });
    expect(q('guardrail-pii-EMAIL')?.dataset.variant).toBe('secondary');
    expect(q('guardrail-pii-PHONE')?.dataset.variant).toBe('ghost-muted');
    expect(q('guardrail-pii-EMAIL')?.getAttribute('aria-pressed')).toBe('true');
    expect(q('guardrail-pii-PHONE')?.getAttribute('aria-pressed')).toBe(
      'false',
    );
    expect(q('guardrail-pii-EMAIL')?.dataset.slot).toBe('toggle-chip');
    expect(q('guardrail-pii-EMAIL')?.dataset.size).toBe('xs');
  });

  it('says block withholds only the file for a pattern check on attached files', async () => {
    getGuardrailCatalog.mockResolvedValue({
      json: async () => ({
        success: true,
        ...catalog,
        checks: [
          {
            ...catalog.checks[0],
            stages: ['attachment', 'input', 'retrieval'],
            item_level: false,
            available: true,
          },
        ],
        floor: null,
      }),
    });
    const control = (stage: GuardrailStage) => ({
      ...config.controls[0],
      stage,
      action: 'block' as const,
    });
    await render({
      value: {
        ...config,
        controls: [control('attachment'), control('retrieval')],
      },
    });
    expect(q('guardrail-item-level-pii-attachment')?.textContent).toBe(
      'agents.form.guardrails.itemLevelHint',
    );
    expect(q('guardrail-item-level-pii-retrieval')).toBeNull();
  });

  it('shows a failed catalog load as a destructive empty state with Retry', async () => {
    getGuardrailCatalog.mockReset();
    getGuardrailCatalog.mockRejectedValueOnce(new Error('network'));
    getGuardrailCatalog.mockResolvedValue({
      json: async () => ({ success: true, ...catalog }),
    });
    await render();

    const errorState = () =>
      container.querySelector<HTMLElement>(
        '[data-slot="empty-state"][data-tone="destructive"]',
      );
    expect(errorState()?.textContent).toContain(
      'agents.form.guardrails.loadError',
    );
    expect(errorState()?.dataset.size).toBe('sm');
    const retry = Array.from(errorState()!.querySelectorAll('button')).find(
      (b) => b.textContent === 'retry',
    );
    // S7: EmptyState's own Retry, an outline sm pill.
    expect(retry?.dataset.variant).toBe('outline');
    expect(retry?.dataset.shape).toBe('pill');

    await act(async () => retry!.click());

    expect(getGuardrailCatalog).toHaveBeenCalledTimes(2);
    expect(errorState()).toBeNull();
  });
});

const injectionCheck = (available = true) => ({
  name: 'injection_model',
  label: 'Prompt injection (model)',
  description: 'Scores text with the decision model',
  // The catalog sorts stages alphabetically.
  stages: [
    'attachment',
    'input',
    'retrieval',
    'tool_result',
  ] as GuardrailStage[],
  supports_redaction: false,
  latency_hint_ms: 300,
  remote: true,
  item_level: true,
  available,
});

const injectionCatalog = (available = true): GuardrailCatalog => ({
  ...catalog,
  checks: [injectionCheck(available)],
  actions_by_stage: {
    ...catalog.actions_by_stage,
    retrieval: ['flag', 'block'],
    attachment: ['flag', 'block'],
  },
  floor: null,
});

const injectionConfig = (
  controls: GuardrailsConfig['controls'] = [],
): GuardrailsConfig => ({ ...config, controls });

describe('GuardrailsSection: the prompt-injection model', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    getGuardrailCatalog.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const q = (testId: string) =>
    container.querySelector<HTMLElement>(`[data-testid="${testId}"]`);

  const render = async (
    value: GuardrailsConfig,
    onChange: (next: GuardrailsConfig) => void = () => undefined,
    available = true,
  ) => {
    getGuardrailCatalog.mockResolvedValue({
      json: async () => ({ success: true, ...injectionCatalog(available) }),
    });
    await act(async () => {
      root.render(
        <GuardrailsSection value={value} onChange={onChange} token="tok" />,
      );
    });
    await act(async () => q('guardrails-toggle')?.click());
  };

  const setNumber = async (input: HTMLInputElement, value: string) => {
    await act(async () => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => {
      input.dispatchEvent(new FocusEvent('focusout', { bubbles: true }));
    });
  };

  it('lists its stages in the turn order, attachment included', async () => {
    await render(injectionConfig());
    const chips = Array.from(
      q('guardrail-check-injection_model')!.querySelectorAll<HTMLElement>(
        '[data-slot="toggle-chip"]',
      ),
    ).map((chip) => chip.textContent);
    expect(chips).toEqual([
      'agents.form.guardrails.stages.input',
      'agents.form.guardrails.stages.retrieval',
      'agents.form.guardrails.stages.toolResult',
      'agents.form.guardrails.stages.attachment',
    ]);
  });

  it('starts a new control at the default thresholds', async () => {
    const onChange = vi.fn();
    await render(injectionConfig(), onChange);
    await act(async () =>
      q('guardrail-stage-injection_model-attachment')?.click(),
    );
    const next = onChange.mock.calls[0][0] as GuardrailsConfig;
    expect(next.controls).toEqual([
      {
        check: 'injection_model',
        stage: 'attachment',
        action: 'flag',
        enabled: true,
        settings: { threshold: 0.9, flag_threshold: 0.5 },
      },
    ]);
  });

  it('says block withholds only the item at item-level stages', async () => {
    const control = (stage: 'input' | 'retrieval') => ({
      check: 'injection_model',
      stage,
      action: 'block' as const,
      enabled: true,
      settings: { threshold: 0.9, flag_threshold: 0.5 },
    });
    await render(injectionConfig([control('input'), control('retrieval')]));
    expect(
      q('guardrail-item-level-injection_model-retrieval')?.textContent,
    ).toBe('agents.form.guardrails.itemLevelHint');
    expect(q('guardrail-item-level-injection_model-input')).toBeNull();
    const actions = q('guardrail-action-injection_model-retrieval');
    expect(actions).not.toBeNull();
  });

  it('keeps the thresholds under Advanced, the flag one never above the action one', async () => {
    const onChange = vi.fn();
    await render(
      injectionConfig([
        {
          check: 'injection_model',
          stage: 'input',
          action: 'flag',
          enabled: true,
          settings: { threshold: 0.9, flag_threshold: 0.5 },
        },
      ]),
      onChange,
    );
    const base = 'guardrail-thresholds-injection_model-input';
    const toggle = q(`${base}-toggle`)!;
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(toggle.textContent).toBe('agents.form.guardrails.advanced');
    await act(async () => toggle.click());
    expect(toggle.getAttribute('aria-expanded')).toBe('true');

    await setNumber(q(`${base}-threshold`) as HTMLInputElement, '0.4');
    expect(onChange.mock.calls.at(-1)?.[0].controls[0].settings).toEqual({
      threshold: 0.4,
      flag_threshold: 0.4,
    });
    onChange.mockClear();
    await setNumber(q(`${base}-flag`) as HTMLInputElement, '0.95');
    expect(onChange.mock.calls.at(-1)?.[0].controls[0].settings).toEqual({
      threshold: 0.9,
      flag_threshold: 0.9,
    });
  });

  it('is not offered while the operator has the model off', async () => {
    await render(injectionConfig(), () => undefined, false);
    expect(q('guardrail-check-injection_model')).toBeNull();
  });

  it('stays, marked, while a control still uses it, so it can be removed', async () => {
    await render(
      injectionConfig([
        {
          check: 'injection_model',
          stage: 'input',
          action: 'flag',
          enabled: true,
          settings: { threshold: 0.9, flag_threshold: 0.5 },
        },
      ]),
      () => undefined,
      false,
    );
    const card = q('guardrail-check-injection_model')!;
    expect(card.textContent).toContain('agents.form.guardrails.notConfigured');
    expect(q('guardrail-remove-injection_model-input')).not.toBeNull();
  });
});

describe('GuardrailsEditor', () => {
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

  // Admin › Guardrails edits the floor itself, so its controls are not
  // shown as locked by it there.
  it('leaves the floor out where the floor is edited', async () => {
    await act(async () => {
      root.render(
        <GuardrailsEditor
          value={config}
          onChange={() => undefined}
          catalog={catalog}
          showFloor={false}
          enableLabel="Apply these rules to every agent"
        />,
      );
    });
    const locked = container.querySelector<HTMLElement>(
      '[data-testid="guardrail-stage-pii-output"]',
    )!;
    expect(locked.getAttribute('aria-disabled')).toBeNull();
    expect(locked.getAttribute('aria-pressed')).toBe('false');
    expect(container.textContent).not.toContain(
      'agents.form.guardrails.floorNotice',
    );
    expect(container.textContent).toContain('Apply these rules to every agent');
  });
});
