import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';

import de from '@/locale/de.json';
import en from '@/locale/en.json';
import es from '@/locale/es.json';
import fr from '@/locale/fr.json';
import jp from '@/locale/jp.json';
import ru from '@/locale/ru.json';
import zhTW from '@/locale/zh-TW.json';
import zh from '@/locale/zh.json';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import {
  ACTIONS,
  ActionButton,
  actionVariant,
  type ActionVerb,
} from './actions';

type Tree = { [key: string]: string | Tree };

const lookup = (locale: object, path: string): unknown =>
  path
    .split('.')
    .reduce<unknown>(
      (node, key) => (node as Tree | undefined)?.[key],
      locale as Tree,
    );

const LOCALES = { de, en, es, fr, jp, ru, zh, zhTW };

const VERBS = Object.keys(ACTIONS) as ActionVerb[];

// The Cancel of a Cancel / Save pair and a lone Done are never drawn with a
// glyph (Rule 5); every other verb has one, Mains included, for its
// icon-only form and its menu row.
const TEXT_ONLY = ['cancel', 'done'];

describe('the verb table', () => {
  it('gives every verb a look, and an icon unless it is text-only', () => {
    for (const verb of VERBS) {
      const entry = ACTIONS[verb];
      expect(['main', 'secondary', 'quiet']).toContain(entry.look);
      if (TEXT_ONLY.includes(verb)) {
        expect('icon' in entry, verb).toBe(false);
      } else {
        expect('icon' in entry && entry.icon, verb).toBeTruthy();
      }
    }
  });

  it('tints only with destructive', () => {
    for (const entry of Object.values(ACTIONS)) {
      if ('tint' in entry) expect(entry.tint).toBe('destructive');
    }
  });

  it('names a shared label only for the bare-verb roles', () => {
    const labelled = VERBS.filter((verb) => 'labelKey' in ACTIONS[verb]);
    expect(labelled.sort()).toEqual(
      [
        'cancel',
        'close',
        'copy',
        'discard',
        'done',
        'download',
        'edit',
        'reconnect',
        'remove',
        'retry',
        'syncNow',
        'takeOver',
      ].sort(),
    );
  });

  it("draws Download, Copy and the composer's Stop icon-only, as the role table says", () => {
    const iconOnly = VERBS.filter((verb) => 'iconOnly' in ACTIONS[verb]);
    expect(iconOnly.sort()).toEqual(['copy', 'download', 'stop']);
    // Icon-only is Quiet; Stop is the one icon-only Main.
    expect(ACTIONS.download.look).toBe('quiet');
    expect(ACTIONS.copy.look).toBe('quiet');
    expect(ACTIONS.stop.look).toBe('main');
  });

  it.each(Object.entries(LOCALES))(
    'has every labelKey in %s',
    (_name, locale) => {
      for (const entry of Object.values(ACTIONS)) {
        if (!('labelKey' in entry)) continue;
        expect(entry.labelKey).toMatch(/^actions\./);
        const value = lookup(locale, entry.labelKey);
        expect(typeof value, entry.labelKey).toBe('string');
        expect((value as string).trim()).not.toBe('');
      }
    },
  );
});

describe('actionVariant', () => {
  it('maps each look and tint to a Button variant', () => {
    expect(actionVariant({ look: 'main' })).toBe('default');
    expect(actionVariant({ look: 'secondary' })).toBe('outline');
    expect(actionVariant({ look: 'quiet' })).toBe('ghost');
    expect(actionVariant({ look: 'main', tint: 'destructive' })).toBe(
      'destructive',
    );
    expect(actionVariant({ look: 'secondary', tint: 'destructive' })).toBe(
      'destructive-outline',
    );
    expect(actionVariant({ look: 'quiet', tint: 'destructive' })).toBe(
      'ghost-destructive',
    );
  });
});

// Icon-only verbs are IconButtons, never ActionButtons.
const BUTTON_VERBS = VERBS.filter((verb) => !('iconOnly' in ACTIONS[verb]));

describe('ActionButton', () => {
  it.each(BUTTON_VERBS)(
    'draws %s with its variant, glyph and label',
    (verb) => {
      const entry = ACTIONS[verb];
      const html = renderToStaticMarkup(
        // createElement: the label prop is required for some verbs, and the
        // loop can't narrow the union.
        createElement(ActionButton, {
          verb,
          place: 'row',
          label: 'labelKey' in entry ? undefined : 'Label',
        } as React.ComponentProps<typeof ActionButton>),
      );
      expect(html).toContain(`data-variant="${actionVariant(entry)}"`);
      expect(html).toContain('data-place="row"');
      expect(html).toContain('labelKey' in entry ? entry.labelKey : 'Label');
      if (entry.look === 'main' || !('icon' in entry)) {
        expect(html, verb).not.toContain('<svg');
      } else {
        const glyph = renderToStaticMarkup(
          createElement(entry.icon, { 'aria-hidden': 'true' }),
        );
        expect(html, verb).toContain(glyph);
      }
    },
  );

  it('draws a destructive quiet verb red at rest, with its glyph', () => {
    const html = renderToStaticMarkup(
      <ActionButton verb="discard" place="chrome" />,
    );
    expect(html).toContain('data-variant="ghost-destructive"');
    expect(html).toContain('text-destructive');
    expect(html).toContain('lucide-undo-2');
    expect(html).toContain('actions.discard');
  });

  it('draws a main verb text-only, though the entry has a glyph', () => {
    expect('icon' in ACTIONS.close).toBe(true);
    const html = renderToStaticMarkup(
      <ActionButton verb="close" place="row" />,
    );
    expect(html).toContain('data-variant="default"');
    expect(html).not.toContain('<svg');
  });

  it('takes a label override', () => {
    const html = renderToStaticMarkup(
      <ActionButton verb="retry" place="row" label="Try again" />,
    );
    expect(html).toContain('Try again');
    expect(html).not.toContain('actions.retry');
  });

  it('passes button props through', () => {
    const html = renderToStaticMarkup(
      <ActionButton
        verb="saveDraft"
        place="chrome"
        label="Save draft"
        disabled
      />,
    );
    expect(html).toContain('disabled');
    expect(html).toContain('type="button"');
    expect(html).toContain('data-size="field"');
  });

  it('is typed: an unknown verb, or a missing label, does not compile', () => {
    // @ts-expect-error not a verb
    const unknown = <ActionButton verb="frobnicate" place="row" />;
    // @ts-expect-error saveDraft has no shared label, so it needs one
    const unlabelled = <ActionButton verb="saveDraft" place="row" />;
    // @ts-expect-error footers go through ModalActions
    const footer = <ActionButton verb="retry" place="footer" />;
    // @ts-expect-error Download is icon-only: an IconButton
    const download = <ActionButton verb="download" place="row" />;
    expect([unknown, unlabelled, footer, download]).toHaveLength(4);
  });
});
