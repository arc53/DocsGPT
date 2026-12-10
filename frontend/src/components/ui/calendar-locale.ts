import {
  type DayPickerLocale,
  de,
  enGB,
  es,
  fr,
  ja,
  ru,
  zhCN,
  zhTW,
} from 'react-day-picker/locale';

const LOCALES: Record<string, DayPickerLocale> = {
  de,
  es,
  fr,
  ja,
  // The code older builds stored for Japanese.
  jp: ja,
  ru,
  zh: zhCN,
};

/**
 * The Calendar locale for an app language: month and weekday names, the
 * first day of the week and the labels screen readers hear. English, and any
 * language the app does not ship, reads en-GB, as the app's dates do.
 *
 * @param language An app language code (`i18n.language`).
 * @returns A locale for the Calendar's `locale` prop.
 */
export function calendarLocale(language: string | undefined): DayPickerLocale {
  const tag = (language ?? '').toLowerCase();
  if (/^zh-(tw|hant|hk|mo)\b/.test(tag) || tag === 'zhtw') return zhTW;
  return LOCALES[tag.split('-')[0]] ?? enGB;
}
