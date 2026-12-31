import { describe, expect, it } from 'vitest';

import source from '../public/site.webmanifest?raw';
import { pwa } from './locale/en.json';

const manifest = JSON.parse(source);
const pngs = import.meta.glob('../public/*.png', { query: '?url' });

describe('web app manifest', () => {
  it('keeps the existing app identity and launches standalone', () => {
    expect(manifest).toMatchObject({ id: '/', display: 'standalone' });
  });

  it('keeps the default install sheet in sync with the English locale', () => {
    expect(manifest).toMatchObject({
      lang: 'en',
      description: pwa.description,
      screenshots: expect.arrayContaining([
        expect.objectContaining({
          src: '/install-chat.png',
          label: pwa.chatScreenshot,
        }),
        expect.objectContaining({
          src: '/install-source.png',
          label: pwa.sourceScreenshot,
        }),
      ]),
    });
  });

  it('ships phone screenshots for the richer install dialog', () => {
    const mobile = manifest.screenshots.filter(
      (shot: { form_factor: string }) => shot.form_factor === 'narrow',
    );
    expect(mobile.length).toBeGreaterThan(0);
    for (const shot of mobile) {
      expect(shot.type).toBe('image/png');
      expect(shot.label).toBeTruthy();
      expect(pngs[`../public${shot.src}`]).toBeDefined();
    }
  });

  it.each(['any', 'maskable'])(
    'ships both PNG sizes for %s icons',
    (purpose) => {
      for (const size of [192, 512]) {
        const icon = manifest.icons.find(
          (entry: { purpose: string; sizes: string; type: string }) =>
            entry.purpose === purpose &&
            entry.sizes === `${size}x${size}` &&
            entry.type === 'image/png',
        );
        expect(icon).toBeDefined();
        expect(pngs[`../public${icon.src}`]).toBeDefined();
      }
    },
  );
});
