import { describe, expect, it } from 'vitest';
import i18n from '../locale/i18n';
import {
  ocrLanguageMessage,
  readOcrLanguageWarning,
} from './ocrLanguageWarning';

describe('Tesseract pack notices', () => {
  const warning = {
    unavailable: ['chi_sim', 'deu'],
    unverified: ['fra'],
    files: ['Q&A <draft>.pdf', 'dir/scan.png'],
  };

  it.each(['de', 'en', 'es', 'fr', 'ja', 'ru', 'zh', 'zh-TW'])(
    'names both kinds of problem and the original files in %s',
    (language) => {
      const t = i18n.getFixedT(language);
      const message = ocrLanguageMessage(t, warning, 'source');
      for (const value of [
        ...warning.unavailable,
        ...warning.unverified,
        ...warning.files,
        'INSTALL_TESSERACT=true',
        'TESSERACT_LANGS',
        t('ocrLanguageWarning.retrySource'),
      ]) {
        expect(message).toContain(value);
      }
      expect(message).not.toMatch(/ocrLanguageWarning\.|{{|&amp;/);
    },
  );

  it('drops empty, arbitrary and malformed event data', () => {
    expect(readOcrLanguageWarning({ files: ['x'] })).toBeUndefined();
    expect(readOcrLanguageWarning({ unavailable: 'eng' })).toBeUndefined();
    expect(
      readOcrLanguageWarning({
        unverified: ['fra', null, 2, ''],
        stderr: 'private error',
      }),
    ).toEqual({ unverified: ['fra'] });
  });
});
