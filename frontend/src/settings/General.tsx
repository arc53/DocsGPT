import { Moon, Sun } from 'lucide-react';
import React from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import { Button } from '../components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import { SettingRow, SettingRows } from '../components/ui/setting-row';
import { ToggleGroup, ToggleGroupItem } from '../components/ui/toggle-group';
import PageToolbar from '../components/PageToolbar';
import { useDarkTheme } from '../hooks';
import { setModalStateDeleteConv } from '../preferences/preferenceSlice';
import { selectCurrentWorkspace } from '../workspace/workspaceSlice';
import GeneralSection from './GeneralSection';
import TaskModelSection from './TaskModelSection';

export default function General() {
  const {
    t,
    i18n: { changeLanguage },
  } = useTranslation();
  const languageOptions = [
    { label: 'English', value: 'en' },
    { label: 'Deutsch', value: 'de' },
    { label: 'Español', value: 'es' },
    { label: 'Français', value: 'fr' },
    { label: '日本語', value: 'ja' },
    { label: '普通话', value: 'zh' },
    { label: '繁體中文（臺灣）', value: 'zh-TW' },
    { label: 'Русский', value: 'ru' },
  ];
  const [isDarkTheme, toggleTheme] = useDarkTheme();
  const selectedTheme = isDarkTheme ? 'Dark' : 'Light';
  const themeLabel = t('settings.general.theme');
  const dispatch = useDispatch();
  // Delete all clears the chats of the workspace the app is in.
  const workspace = useSelector(selectCurrentWorkspace);
  const workspaceName =
    workspace.kind === 'team'
      ? workspace.name || t('workspace.chat.thisTeam')
      : t('workspace.switcher.personal');
  const themeDescriptionId = React.useId();
  const deleteWarningId = React.useId();
  const locale = localStorage.getItem('docsgpt-locale');
  // Fall back to English when the stored locale is not one we offer. Without
  // the fallback `find` returns undefined, the effect below writes the string
  // "undefined" into localStorage, and every subsequent load fails the same
  // lookup — the picker renders blank and can never recover.
  const [selectedLanguage, setSelectedLanguage] = React.useState(
    languageOptions.find((option) => option.value === locale) ??
      languageOptions[0],
  );

  React.useEffect(() => {
    if (!selectedLanguage?.value) return;
    localStorage.setItem('docsgpt-locale', selectedLanguage.value);
    changeLanguage(selectedLanguage.value);
  }, [selectedLanguage, changeLanguage]);
  return (
    <div>
      <PageToolbar intro={t('settings.general.subtitle')} divider />
      <div className="flex flex-col gap-8">
        <GeneralSection title={t('settings.general.sections.appearance')}>
          <SettingRows>
            <SettingRow
              as="h3"
              label={themeLabel}
              description={
                <span id={themeDescriptionId}>
                  {t('settings.general.themeDescription')}
                </span>
              }
              stack
            >
              <ToggleGroup
                type="single"
                fill
                className="sm:w-56"
                aria-label={themeLabel}
                aria-describedby={themeDescriptionId}
                value={selectedTheme}
                onValueChange={(value) => {
                  if (value && value !== selectedTheme) toggleTheme();
                }}
              >
                <ToggleGroupItem value="Light">
                  <Sun aria-hidden />
                  {t('settings.general.light')}
                </ToggleGroupItem>
                <ToggleGroupItem value="Dark">
                  <Moon aria-hidden />
                  {t('settings.general.dark')}
                </ToggleGroupItem>
              </ToggleGroup>
            </SettingRow>
            <SettingRow
              label={t('settings.general.language')}
              description={t('settings.general.languageDescription')}
              stack
            >
              <Select
                value={selectedLanguage?.value}
                onValueChange={(value) => {
                  const opt = languageOptions.find((o) => o.value === value);
                  if (opt) setSelectedLanguage(opt);
                }}
              >
                <SelectTrigger
                  className="w-full sm:w-56"
                  size="field"
                  shape="pill"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {languageOptions.map((opt) => (
                    <SelectItem key={opt.value} value={opt.value}>
                      {opt.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </SettingRow>
          </SettingRows>
        </GeneralSection>
        <TaskModelSection />
        <GeneralSection title={t('settings.general.sections.dangerZone')}>
          <SettingRow
            as="h3"
            label={t('settings.general.conversations')}
            description={
              <span id={deleteWarningId} className="wrap-anywhere">
                {t('settings.general.deleteAllInWorkspace', {
                  name: workspaceName,
                  interpolation: { escapeValue: false },
                })}
              </span>
            }
            stack
          >
            <Button
              place="chrome"
              type="button"
              variant="destructive-outline"
              aria-describedby={deleteWarningId}
              aria-haspopup="dialog"
              className="mt-1 h-auto min-h-9.5 w-full sm:mt-0 sm:w-auto sm:min-w-56"
              onClick={() => dispatch(setModalStateDeleteConv('ACTIVE'))}
            >
              <span className="py-2 text-balance whitespace-normal">
                {t('settings.general.deleteAllLabel')}
              </span>
            </Button>
          </SettingRow>
        </GeneralSection>
      </div>
    </div>
  );
}
