import { describe, expect, it } from 'vitest';

import source from '../public/site.webmanifest?raw';

const manifest = JSON.parse(source);
const pngs = import.meta.glob('../public/*.png', { query: '?url' });

describe('web app manifest', () => {
  it('keeps the existing app identity and launches standalone', () => {
    expect(manifest).toMatchObject({ id: '/', display: 'standalone' });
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
