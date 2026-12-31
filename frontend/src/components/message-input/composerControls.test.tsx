import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import AttachFileButton from './AttachFileButton';
import SourcesTrigger from './SourcesTrigger';
import ToolsTrigger from './ToolsTrigger';

const iconClass = (html: string, icon: string): string => {
  const match = html.match(
    new RegExp(`<svg[^>]*class="([^"]*lucide-${icon}[^"]*)"`),
  );
  return match ? match[1] : '';
};

const noop = () => undefined;

describe('composer controls', () => {
  it('sizes every control icon size-4', () => {
    const cases: Array<[string, string]> = [
      [renderToStaticMarkup(<AttachFileButton onChange={noop} />), 'paperclip'],
      [
        renderToStaticMarkup(
          <ToolsTrigger
            open={false}
            onOpenChange={noop}
            items={[]}
            selectedIds={[]}
            onToggle={noop}
            loading={false}
            onAddTool={noop}
          />,
        ),
        'wrench',
      ],
      [
        renderToStaticMarkup(
          <SourcesTrigger
            open={false}
            onOpenChange={noop}
            items={[]}
            selectedIds={[]}
            onToggle={noop}
            selectedDocs={null}
            onUploadClick={noop}
          />,
        ),
        'database',
      ],
    ];
    for (const [html, icon] of cases) {
      const classes = iconClass(html, icon).split(' ');
      expect(classes, icon).toContain('size-4');
    }
  });

  it('shows how many tools are on beside the Tools label', () => {
    const render = (selectedIds: string[]) =>
      renderToStaticMarkup(
        <ToolsTrigger
          open={false}
          onOpenChange={noop}
          items={[]}
          selectedIds={selectedIds}
          onToggle={noop}
          loading={false}
          onAddTool={noop}
        />,
      );
    const badge = (html: string) =>
      html.match(/<span[^>]*data-slot="badge"[^>]*>([^<]*)<\/span>/);

    const none = render([]);
    expect(badge(none)).toBeNull();
    expect(none).toContain('aria-label="settings.tools.label"');

    const three = render(['a', 'b', 'c']);
    expect(badge(three)?.[1]).toBe('3');
    expect(badge(three)?.[0]).toContain('aria-hidden="true"');
    expect(three).toContain('aria-label="settings.tools.triggerLabel"');
  });

  it('names one source and counts several beside the Knowledge label', () => {
    const doc = (name: string) => ({ name, date: '', model: '' });
    const render = (selectedDocs: ReturnType<typeof doc>[]) =>
      renderToStaticMarkup(
        <SourcesTrigger
          open={false}
          onOpenChange={noop}
          items={[]}
          selectedIds={[]}
          onToggle={noop}
          selectedDocs={selectedDocs}
          onUploadClick={noop}
        />,
      );
    const badge = (html: string) =>
      html.match(/<span[^>]*data-slot="badge"[^>]*>([^<]*)<\/span>/);

    const none = render([]);
    expect(badge(none)).toBeNull();
    expect(none).toContain('conversation.sources.knowledge');

    const one = render([doc('Q3 contracts')]);
    expect(badge(one)).toBeNull();
    expect(one).toContain('Q3 contracts');
    expect(one).toContain('aria-label="Q3 contracts"');

    const two = render([doc('Q3 contracts'), doc('Rate cards')]);
    expect(badge(two)?.[1]).toBe('2');
    expect(badge(two)?.[0]).toContain('aria-hidden="true"');
    expect(two).toContain('conversation.sources.knowledge');
    expect(two).toContain('title="Q3 contracts, Rate cards"');
    expect(two).toContain('aria-label="conversation.sources.triggerLabel"');
  });

  it('names a lone folder with a folder icon and counts a folder once', () => {
    const render = (
      selectedFolders: { id: string; name: string }[],
      selectedDocs: { name: string; date: string; model: string }[] = [],
    ) =>
      renderToStaticMarkup(
        <SourcesTrigger
          open={false}
          onOpenChange={noop}
          items={[]}
          selectedIds={[]}
          onToggle={noop}
          selectedDocs={selectedDocs}
          selectedFolders={selectedFolders}
          onUploadClick={noop}
        />,
      );
    const one = render([{ id: 'c', name: 'Carriers' }]);
    expect(one).toContain('Carriers');
    expect(one).toContain('lucide-folder');
    expect(one).not.toContain('lucide-database');
    expect(one).not.toContain('data-slot="badge"');

    const mixed = render(
      [{ id: 'c', name: 'Carriers' }],
      [{ name: 'Q3 contracts', date: '', model: '' }],
    );
    expect(mixed).toContain('lucide-database');
    expect(mixed).toContain('title="Carriers, Q3 contracts"');
    expect(mixed.match(/data-slot="badge"[^>]*>([^<]*)</)?.[1]).toBe('2');
  });
});

describe('composer picker labels', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.useFakeTimers();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.useRealTimers();
  });

  const props = {
    open: false,
    onOpenChange: noop,
    items: [],
    selectedIds: [],
    onToggle: noop,
  };

  it.each([
    { label: 'settings.tools.label', count: 0, tools: true },
    { label: 'settings.tools.label', count: 2, tools: true },
    { label: 'Q3 contracts', count: 1, tools: false },
    { label: 'conversation.sources.knowledge', count: 2, tools: false },
  ])(
    'keeps the collapsed $label tooltip with $count selected',
    async ({ label, count, tools }) => {
      const selectedIds = ['alpha', 'beta'].slice(0, count);
      const docs = ['Q3 contracts', 'Rate cards']
        .slice(0, count)
        .map((name) => ({ name, date: '', model: '' }));
      await act(async () => {
        root.render(
          tools ? (
            <ToolsTrigger
              {...props}
              compact
              selectedIds={selectedIds}
              loading={false}
              onAddTool={noop}
            />
          ) : (
            <SourcesTrigger
              {...props}
              compact
              selectedIds={selectedIds}
              selectedDocs={docs}
              onUploadClick={noop}
            />
          ),
        );
      });
      const trigger = container.querySelector('button')!;
      expect(trigger.textContent).toBe(count === 2 ? '2' : '');
      expect(trigger.dataset.size).toBe(count === 2 ? 'sm' : 'icon-sm');
      await act(async () => {
        trigger.dispatchEvent(
          new PointerEvent('pointermove', {
            bubbles: true,
            pointerType: 'mouse',
          }),
        );
        vi.advanceTimersByTime(800);
      });
      expect(
        document.body.querySelector('[data-slot="tooltip-content"]')
          ?.textContent,
      ).toContain(label);
    },
  );

  it('measures the full label of each picker before collapsing it', () => {
    const html = renderToStaticMarkup(
      <>
        <ToolsTrigger {...props} measuring loading={false} onAddTool={noop} />
        <SourcesTrigger
          {...props}
          measuring
          selectedDocs={[{ name: 'Long source name', date: '', model: '' }]}
          onUploadClick={noop}
        />
      </>,
    );
    expect(html).toContain('Long source name');
    expect(html).not.toContain('max-w-');
    expect(html).not.toContain('truncate');
  });
});
