// @vitest-environment node
import tsParser from '@typescript-eslint/parser';
import { ESLint, Linter } from 'eslint';

import {
  buttonSelectors,
  verbImports,
  everywhereSelectors,
  pageSelectors,
  statusSelectors,
} from '../../eslint/design-rules.js';

const linter = new Linter({ configType: 'flat' });

const lintWith = (
  selectors: { selector: string; message: string }[],
  code: string,
): string[] =>
  linter
    .verify(
      code,
      [
        {
          files: ['**/*.tsx'],
          languageOptions: {
            parser: tsParser,
            parserOptions: {
              ecmaFeatures: { jsx: true },
              sourceType: 'module',
            },
          },
          rules: { 'no-restricted-syntax': ['error', ...selectors] },
        },
      ],
      'fixture.tsx',
    )
    .map((m) => m.message);

const lint = (code: string): number =>
  lintWith([...everywhereSelectors, ...pageSelectors], code).length;

describe('design rules lint', () => {
  it.each([
    ['break-all', `<p className="break-all" />`],
    ['bare rounded', `<div className="bg-muted rounded px-2" />`],
    ['bare rounded in cn()', `<div className={cn('p-2 rounded', a && 'x')} />`],
    ['custom breakpoint', `<div className="min-[500px]:flex" />`],
    ['media breakpoint', `<div className="[@media(hover:hover)]:block" />`],
    ['off-scale z', `<div className="absolute z-30" />`],
    ['arbitrary z', `<div className="z-[60]" />`],
    ['focus ring-2', `<div className="focus-within:ring-2" />`],
    ['md: focus ring-2', `<div className="md:focus-visible:ring-2" />`],
    ['dark: focus ring-2', `<div className="dark:focus-visible:ring-2" />`],
    ['peer focus ring-2', `<div className="peer-focus-visible:ring-2" />`],
    ['lucide loader', `import { Loader2 } from 'lucide-react';`],
    ['transition-all', `<div className="transition-all duration-200" />`],
    ['hover scale', `<div className="hover:scale-105" />`],
    ['md:hover scale', `<div className="md:hover:scale-105" />`],
    ['group-hover scale', `<div className="group-hover:scale-105" />`],
    ['bg-primary/10', `const tone = 'bg-primary/10 text-primary';`],
    ['native checkbox', `<input type="checkbox" />`],
    ['title on Button', `<Button title="Delete" />`],
    ['raw table', `<table><tbody /></table>`],
    ['link-styled a', `<a className="text-primary underline" href="#">x</a>`],
    ['hover: underline a', `<a className="hover:underline" href="#">x</a>`],
    [
      'dark: text-primary a',
      `<a className={\`dark:text-primary \${x}\`} href="#">x</a>`,
    ],
    ['drawer width', `<SheetContent side="right" className="sm:max-w-xl" />`],
    ['drawer w-', `<SheetContent className="w-80 p-0" />`],
  ])('rejects %s', (_name, code) => {
    expect(lint(code)).toBeGreaterThan(0);
  });

  it.each([
    [
      'rounded scale steps',
      `<div className="rounded-md rounded-t-2xl rounded-full" />`,
    ],
    [
      'layer z values',
      `<div className="z-10 lg:z-20 z-50 z-200 z-0 z-auto -z-10" />`,
    ],
    ['size and max-w', `<div className="size-4 max-w-[520px] min-h-dvh" />`],
    ['selection ring-2', `<div className="ring-2 ring-primary" />`],
    ['hover:scale-x underline wipe', `<span className="hover:scale-x-100" />`],
    ['md:hover:scale-x wipe', `<span className="md:hover:scale-x-100" />`],
    ['no-underline a', `<a className="no-underline" href="#">x</a>`],
    ['underline-offset a', `<a className="underline-offset-2" href="#">x</a>`],
    ['transition-colors', `<div className="transition-colors" />`],
    [
      'other lucide icons',
      `import { Loader as L } from './local'; import { Plus } from 'lucide-react';`,
    ],
    ['a without link styling', `<a className="flex items-center" href="#" />`],
    ['IconButton label', `<IconButton label="Delete" />`],
    ['secondary fill', `<span className="bg-secondary bg-primary/90" />`],
    [
      'drawer size and layout',
      `<SheetContent size="wide" className="min-w-0 p-0" />`,
    ],
  ])('allows %s', (_name, code) => {
    expect(lint(code)).toBe(0);
  });
});

const lintStatus = (code: string): string[] => lintWith(statusSelectors, code);

describe('status rules lint', () => {
  it.each([
    ['S1: a coloured sentence', `<p className="text-destructive text-xs" />`],
    [
      'S1: a coloured span in cn()',
      `<span className={cn('x', e && 'text-warning')} />`,
    ],
    [
      'S1: a coloured div in a template',
      `<div className={\`text-success \${x}\`} />`,
    ],
    ['S1: a variant prefix', `<p className="dark:text-info" />`],
    ['S1: an opacity step', `<p className="text-warning/80" />`],
    [
      'S1: two colours, one report',
      `<p className={cn('text-warning', e && \`text-destructive \${x}\`)} />`,
    ],
  ])('rejects %s', (_name, code) => {
    const messages = lintStatus(code);
    expect(messages).toHaveLength(1);
    expect(messages[0]).toMatch(/^A status is said once\./);
  });

  it.each([
    ['S2: a literal status variant', `<Badge variant="warning">Paused</Badge>`],
    ['S2: a literal in braces', `<Badge variant={'success'}>Done</Badge>`],
    [
      'S2: a literal in a ternary',
      `<Badge variant={ok ? 'success' : 'destructive'} />`,
    ],
    ['S2: info', `<Badge variant="info">Indexing</Badge>`],
  ])('rejects %s', (_name, code) => {
    const messages = lintStatus(code);
    expect(messages).toHaveLength(1);
    expect(messages[0]).toMatch(/^A state is `<StatusTag level>`\./);
  });

  it.each([
    ['a muted reason', `<p className="text-muted-foreground text-xs" />`],
    ['a foreground token', `<span className="text-destructive-foreground" />`],
    ['the red label token', `<span className="text-destructive-text" />`],
    ['a coloured icon', `<CircleAlert className="text-destructive size-4" />`],
    ['a coloured Badge child', `<Badge className="text-warning" />`],
    ['a class map', `const TONE = { danger: 'text-destructive' };`],
    ['a status colour outside className', `<p title="text-warning" />`],
    ['a kind Badge', `<Badge variant="neutral">Request</Badge>`],
    ['a Badge from its table', `<Badge variant={getMethodBadgeVariant(m)} />`],
    ['a StatusTag', `<StatusTag level="warning" label="Paused" />`],
    ['an Alert variant', `<Alert variant="warning" />`],
  ])('allows %s', (_name, code) => {
    expect(lintStatus(code)).toEqual([]);
  });
});

describe('button contract', () => {
  it.each([
    [1, '<Button place="row" shape="pill"/>', '<Button place="row"/>'],
    [2, '<IconButton size="icon-sm"/>', '<IconButton place="row"/>'],
    [2, '<Button place="chrome" size="sm"/>', '<Button place="chrome"/>'],
    [3, '<Button/>', '<Button place="form"/>'],
    [5, '<Button size="text"/>', '<Button variant="link" size={"text"}/>'],
    [
      2,
      '<Button place="row" size={small ? "sm" : "text"}/>',
      '<Button place="row"/>',
    ],
    [
      4,
      '<Button place="row" variant={ok ? "secondary" : "outline"}/>',
      '<Button place="row" variant="outline"/>',
    ],
    [
      4,
      '<Button place="row" variant={`combobox`}/>',
      '<Button place="row" variant={`outline`}/>',
    ],
    [
      5,
      '<Button variant="link" place="row"/>',
      '<Button variant="link" size="text"/>',
    ],
    [
      6,
      '<Alert><Button variant="link" size="inline"/></Alert>',
      '<Alert><Button variant="link" tone="current" size="inline"/></Alert>',
    ],
    [
      6,
      '<Card tone="destructive"><Button place="row"/></Card>',
      '<Card tone="destructive"><Button variant="destructive-outline" place="row"/></Card>',
    ],
    [
      6,
      '<Card tone={broken ? "destructive" : "default"}><Button place="row"/></Card>',
      '<Card tone={broken ? "destructive" : "default"}><Button variant="destructive-outline" place="row"/></Card>',
    ],
  ] as const)('L%i rejects %s and accepts %s', (rule, bad, good) => {
    expect(lintWith(buttonSelectors, bad)).toEqual([
      buttonSelectors[rule - 1].message,
    ]);
    expect(lintWith(buttonSelectors, good)).toEqual([]);
  });

  const check = (icon: string) =>
    linter.verify(`import { ${icon} } from 'lucide-react';`, {
      rules: { 'no-restricted-imports': ['error', { paths: [verbImports] }] },
    });

  it.each([
    'Trash2',
    'RefreshCw',
    'Trash2Icon',
    'LucideTrash2',
    'PencilIcon',
    'RefreshCwIcon',
    'XCircle',
    'StopCircle',
    'LucideXCircle',
    'StopCircleIcon',
    'Trash',
    'PlugZap2',
  ])('L7 reserves %s for actions', (name) => {
    expect(check(name)).toMatchObject([
      {
        ruleId: 'no-restricted-imports',
        message: expect.stringContaining(verbImports.message),
      },
    ]);
  });
  it('L7 allows unrelated icons', () => {
    expect(check('CalendarIcon')).toEqual([]);
  });
});

// The two rules these tests read, as design-rules.js configures them.
type ResolvedDesignRules = {
  'no-restricted-syntax': [number, ...{ selector: string; message: string }[]];
  'no-restricted-imports': [
    number,
    { paths: { name: string; importNames: string[]; message: string }[] },
  ];
};

const resolvedRules = async (
  eslint: ESLint,
  path: string,
): Promise<ResolvedDesignRules> => {
  const config = await eslint.calculateConfigForFile(path);
  if (!config?.rules) throw new Error(`no ESLint config for ${path}`);
  return config.rules as unknown as ResolvedDesignRules;
};

it('keeps app guards together and out of internal components, gallery and tests', async () => {
  const eslint = new ESLint();
  for (const [path, app] of [
    ['src/components/folders/folderWorkspace.ts', true],
    ['src/components/ui/button.tsx', false],
    ['src/design/sections/ButtonSection.tsx', false],
    ['src/settings/Tools.workspace.test.tsx', false],
  ] as const) {
    const rules = await resolvedRules(eslint, path);
    const [severity, ...selectors] = rules['no-restricted-syntax'];
    expect(severity).toBe(2);
    for (const rule of [...buttonSelectors, ...statusSelectors]) {
      expect(selectors.some((entry) => entry.selector === rule.selector)).toBe(
        app,
      );
    }
    if (app) {
      expect(selectors).toEqual(
        expect.arrayContaining([...everywhereSelectors, ...pageSelectors]),
      );
      expect(rules['no-restricted-imports'][1].paths).toContainEqual(
        verbImports,
      );
    }
  }
});

it('restricts the non-action sync exemption to kind renderers and preserves other verb guards', async () => {
  const lint = new ESLint();
  for (const path of [
    'src/activity/calendar/WeekGrid.tsx',
    'src/settings/Tools.tsx',
  ]) {
    const rules = await resolvedRules(lint, path);
    const names = rules['no-restricted-imports'][1].paths[0].importNames;
    expect(names.includes('RefreshCw')).toBe(path.endsWith('Tools.tsx'));
    expect(names).toContain('Trash2');
  }
});
