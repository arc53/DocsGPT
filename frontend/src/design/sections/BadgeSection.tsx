import {
  Bot,
  Check,
  CodeXml,
  Database,
  FileText,
  Globe,
  Send,
  UserCheck,
} from 'lucide-react';
import { Fragment, useState } from 'react';
import { MultiSelectPopover } from '@/components/MultiSelectPopover';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Badge, badgeVariantNames } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { CodeBlock } from '@/components/ui/code-block';
import {
  InlineMessage,
  type InlineMessageLevel,
} from '@/components/ui/inline-message';
import { ListRow, ListRows } from '@/components/ui/list-row';
import { OptionCard } from '@/components/ui/option-card';
import { SectionHeader } from '@/components/ui/section-header';
import {
  STATUS_LEVEL_ORDER,
  type StatusLevel,
} from '@/components/ui/status-level';
import {
  StatusGlyph,
  StatusMark,
  StatusTag,
} from '@/components/ui/status-mark';

import { Example, Section } from '../shared';
import ToastStackDemo from './recipes/ToastStackDemo';

/** A real word per level, as a row or an opened object would say it. */
const STATUS_WORDS: Record<StatusLevel, string> = {
  danger: 'Indexing failed',
  warning: "Couldn't fetch",
  progress: 'Indexing…',
  info: 'Retrying',
  success: 'Connected',
  neutral: 'Paused',
};

/**
 * One labelled form in the Status forms example: the label above its demo on
 * a phone, in its own column from `sm`.
 */
function FormRow({
  form,
  children,
}: {
  form: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex min-w-0 flex-col gap-2 sm:contents">
      <span className="text-muted-foreground pt-0.5 font-mono text-xs">
        {form}
      </span>
      <div className="min-w-0">{children}</div>
    </div>
  );
}

/** A one-row list on a place surface, the way a drawer lists its rows. */
function RowList({ children }: { children: React.ReactNode }) {
  return (
    <Card variant="subtle" padding="none" className="max-w-sm overflow-hidden">
      <ListRows>{children}</ListRows>
    </Card>
  );
}

/** A named thing with its state on the line under the name (row 8a). */
function NamedRow({
  name,
  tag,
  meta,
  reason,
}: {
  name: string;
  tag?: React.ReactNode;
  meta: string;
  reason?: string;
}) {
  return (
    <RowList>
      <ListRow
        title={name}
        description={
          <span className="flex min-w-0 flex-col gap-1">
            <span className="flex min-w-0 items-center gap-1.5">
              {tag}
              <span className="truncate">{meta}</span>
            </span>
            {reason ? (
              <span className="whitespace-normal">{reason}</span>
            ) : null}
          </span>
        }
      />
    </RowList>
  );
}

type TimelineStep = {
  level: StatusLevel;
  word: string;
  /** The detail behind the glyph: the step then takes a StatusMark. */
  hint?: string;
  icon: React.ComponentType<{ className?: string }>;
  title: string;
  meta?: string;
  /**
   * A plain line under the step (its error, who it waits for); the column
   * carries the colour.
   */
  detail?: string;
};

/** A workflow run's steps (row 2a): every slot filled, the ring for neutral. */
const TIMELINE: TimelineStep[] = [
  {
    level: 'success',
    word: 'Done',
    icon: Bot,
    title: 'Extract the terms',
    meta: '9s',
  },
  {
    level: 'danger',
    word: 'Failed',
    hint: 'Failed · The CRM tool returned 503 Service Unavailable.',
    icon: Bot,
    title: 'Draft the quote',
    meta: '31s · 2 attempts',
    detail: 'The CRM tool returned 503 Service Unavailable.',
  },
  {
    level: 'progress',
    word: 'Running…',
    icon: CodeXml,
    title: 'Score deviations',
    meta: '4s',
  },
  {
    level: 'warning',
    word: 'Needs your answer',
    icon: UserCheck,
    title: 'Ask the deal desk',
    detail: 'Waiting for an answer until 18:00',
  },
  {
    level: 'neutral',
    word: 'Not started',
    icon: Send,
    title: 'Send the quote',
  },
];

/** The secret messages of row 19c, one per level. */
const INLINE_MESSAGES: { level: InlineMessageLevel; text: string }[] = [
  { level: 'danger', text: "Couldn't load the secret. Try again." },
  { level: 'warning', text: 'Too many requests. Try again in a minute.' },
  {
    level: 'info',
    text: "This link has no secret: it ended, was cancelled, or its secret hasn't been set yet.",
  },
];

const PICKER_ITEMS = [
  {
    id: 'deploying',
    label: 'DocsGPT Deploying section (website test)',
    description: 'docs.docsgpt.cloud · 10 pages · Weekly',
    icon: <Globe className="text-muted-foreground size-4" />,
    status: (
      <StatusTag
        level="danger"
        label="Indexing failed"
        hint="Indexing failed. The site returned 403 for every page."
        focusable={false}
      />
    ),
  },
  {
    id: 'service-guide',
    label: 'Meridian service guide',
    description: 'meridianfreight.com · 14 pages · Weekly',
    icon: <Globe className="text-muted-foreground size-4" />,
    status: <StatusTag level="progress" label="Indexing…" />,
  },
  {
    id: 'customs',
    label: 'Customs rules 2026',
    description: '30/10/2026, 19:13 · 8.41k tokens',
    icon: <FileText className="text-muted-foreground size-4" />,
  },
];

export default function BadgeSection() {
  const [noticeOpen, setNoticeOpen] = useState(true);
  const [filters, setFilters] = useState(['Carrier contracts', 'Failed runs']);
  const [service, setService] = useState('connected');
  const [picked, setPicked] = useState<string[]>(['customs']);
  return (
    <Section
      id="badges"
      title="Badges, toasts & notices"
      intro="A status is said once: a site names a level and a word, and StatusTag, StatusMark, StatusGlyph, InlineMessage and Alert draw the colour and the glyph. A coloured Badge is a kind, never a state. A field error is FormField error; a result inside an open modal, or a notice to read before acting, is an Alert; anything else the user did is a toast in the bottom-right corner."
    >
      <Example title="Badge variants" code='<Badge variant="success">'>
        <div className="flex flex-wrap items-center gap-2">
          {badgeVariantNames.map((variant) => (
            <Badge key={variant} variant={variant}>
              {variant}
            </Badge>
          ))}
          <Badge variant="success">
            <Check />
            With icon
          </Badge>
        </div>
      </Example>
      <Example
        title="Status marks"
        code="<StatusGlyph level label /> in a status column · <StatusMark level label hint? /> after a name where there is no room for a tag · <StatusTag level label hint? /> · neutral: a ring, no mark, a grey tag"
      >
        {/* One level per line, each form in its labelled column: not one
            object saying its status three times. */}
        <div className="grid grid-cols-[auto_minmax(0,max-content)_auto] items-center justify-start gap-x-4 gap-y-2 sm:gap-x-6">
          {['Glyph', 'Mark', 'Tag'].map((form) => (
            <span
              key={form}
              data-column=""
              className="text-muted-foreground pb-1 font-mono text-xs"
            >
              {form}
            </span>
          ))}
          {STATUS_LEVEL_ORDER.map((level) => (
            <Fragment key={level}>
              <StatusGlyph level={level} label={STATUS_WORDS[level]} />
              <span className="flex min-w-0 items-center gap-2 text-sm">
                <span className="truncate">Claims policy.pdf</span>
                <StatusMark level={level} label={STATUS_WORDS[level]} />
              </span>
              <StatusTag
                level={level}
                label={STATUS_WORDS[level]}
                className="justify-self-start"
              />
            </Fragment>
          ))}
        </div>
      </Example>
      <Example
        title="Status forms"
        code="Three questions: is there a thing it is the state of (no: a message) · is the word on screen (yes: the icon alone) · would the reason change what the reader does (yes: visible and muted; no: the hint)"
      >
        <div className="grid grid-cols-1 items-start gap-x-6 gap-y-5 sm:grid-cols-[7rem_1fr]">
          <FormRow form="nothing">
            <NamedRow
              name="Port congestion feed"
              meta="Daily · synced 3 hours ago"
            />
          </FormRow>
          <FormRow form="icon only">
            <span className="flex w-full max-w-64 min-w-0 items-center gap-2 text-sm">
              <FileText className="text-muted-foreground size-4 shrink-0" />
              <span className="truncate">Carrier contracts 2026.pdf</span>
              <StatusMark
                level="warning"
                label="Couldn't fetch"
                hint="Couldn't fetch since 10/12/2026, 08:00 · 404 Not Found"
              />
            </span>
          </FormRow>
          <FormRow form="tag">
            <NamedRow
              name="Meridian docs bucket"
              tag={<StatusTag level="success" label="Connected" />}
              meta="Key …1c26"
            />
          </FormRow>
          <FormRow form="tag + reason">
            <NamedRow
              name="Rate cards bucket"
              tag={<StatusTag level="warning" label="Paused" />}
              meta="Key …41bd"
              reason="Lena Fischer left the team. A team Admin can reconnect it."
            />
          </FormRow>
          <FormRow form="hint">
            <NamedRow
              name="Ops archive"
              tag={
                <StatusTag
                  level="warning"
                  label="Needs reconnecting"
                  hint="AccessDenied: the key was revoked."
                />
              }
              meta="Key …9f2a"
            />
          </FormRow>
          <FormRow form="hint in a row">
            <RowList>
              <ListRow
                interactive
                asChild
                leading={<Send className="text-muted-foreground size-4" />}
                title="Tester"
                description={
                  <span className="flex min-w-0 items-center gap-1.5">
                    <StatusTag
                      level="warning"
                      label="Needs reconnecting"
                      hint="401 Unauthorized from api.telegram.org"
                      focusable={false}
                    />
                    <span className="truncate">Key …p43M</span>
                  </span>
                }
              >
                <button type="button" />
              </ListRow>
            </RowList>
          </FormRow>
          <FormRow form="long word">
            <StatusTag
              level="danger"
              label="Paused after 3 failures"
              hint="Paused after 3 failures"
              className="max-w-36"
            />
          </FormRow>
          <FormRow form="Alert">
            <div className="flex max-w-md flex-col gap-3">
              <Alert variant="destructive">
                <AlertDescription>
                  The file is password-protected. Upload an unlocked copy to
                  index it.
                </AlertDescription>
              </Alert>
              <div className="flex flex-wrap items-center gap-2">
                <SectionHeader
                  as="h4"
                  size="title"
                  title="Customs rules 2026"
                />
                <StatusTag level="danger" label="Indexing failed" />
              </div>
            </div>
          </FormRow>
          <FormRow form="InlineMessage">
            <div className="flex max-w-md flex-col gap-4">
              {INLINE_MESSAGES.map(({ level, text }) => (
                <div key={level} className="flex flex-col gap-1">
                  <span className="text-muted-foreground font-mono text-xs">
                    {level}
                  </span>
                  <InlineMessage level={level} role="note">
                    {text}
                  </InlineMessage>
                </div>
              ))}
            </div>
          </FormRow>
        </div>
      </Example>
      <Example
        title="Status column: a step timeline"
        code="a size-4 leading slot before the kind icon: <StatusMark focusable={false}> when the step has a hint, else <StatusGlyph> · every slot filled, the ring for neutral · errors and detail lines muted"
      >
        <ol className="flex max-w-md flex-col">
          {TIMELINE.map((step, index) => {
            const Icon = step.icon;
            return (
              <li key={step.title + step.word} className="flex gap-3">
                <div className="flex flex-col items-center pt-0.5">
                  {step.hint ? (
                    <StatusMark
                      level={step.level}
                      label={step.word}
                      hint={step.hint}
                      focusable={false}
                    />
                  ) : (
                    <StatusGlyph level={step.level} label={step.word} />
                  )}
                  {index < TIMELINE.length - 1 ? (
                    <span className="bg-border mt-1 w-px flex-1" />
                  ) : null}
                </div>
                <div className="min-w-0 flex-1 pb-3">
                  <div className="flex min-w-0 items-center gap-1.5 text-sm">
                    <Icon className="text-muted-foreground size-3.5 shrink-0" />
                    <span className="truncate">{step.title}</span>
                    {step.meta ? (
                      <span className="text-muted-foreground shrink-0 text-xs tabular-nums">
                        {step.meta}
                      </span>
                    ) : null}
                  </div>
                  {step.detail ? (
                    <p className="text-muted-foreground mt-0.5 text-xs wrap-break-word">
                      {step.detail}
                    </p>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ol>
      </Example>
      <Example
        title="A tag in a picker"
        code="<OptionCard status={<StatusTag … />}> under the title · MultiSelectPopoverItem.status leads the meta line (focusable={false} on a hint: the row is the control)"
      >
        <div className="flex flex-col gap-4">
          <div
            className="grid max-w-xl gap-3 sm:grid-cols-2"
            role="radiogroup"
            aria-label="Storage service"
          >
            <OptionCard
              icon={<Database />}
              title="Amazon S3"
              status={<StatusTag level="success" label="Connected" />}
              selected={service === 'connected'}
              onClick={() => setService('connected')}
            />
            <OptionCard
              icon={<Database />}
              title="Amazon S3 (archive)"
              status={<StatusTag level="warning" label="Needs reconnecting" />}
              selected={service === 'reconnect'}
              onClick={() => setService('reconnect')}
            />
          </div>
          <MultiSelectPopover
            trigger={
              <Button variant="outline" size="sm" className="w-fit">
                Sources ({picked.length})
              </Button>
            }
            items={PICKER_ITEMS}
            selectedIds={picked}
            onToggle={(id) =>
              setPicked((current) =>
                current.includes(id)
                  ? current.filter((item) => item !== id)
                  : [...current, id],
              )
            }
            searchPlaceholder="Search sources"
          />
        </div>
      </Example>
      <Example
        title="Removable chip"
        code='<Badge onRemove removeLabel="Remove filter: …"> (a named 24px X button; never inside another button, so not in a MultiSelect trigger)'
      >
        <div className="flex flex-wrap items-center gap-2">
          {filters.map((filter) => (
            <Badge
              key={filter}
              onRemove={() =>
                setFilters((current) => current.filter((f) => f !== filter))
              }
              removeLabel={`Remove filter: ${filter}`}
            >
              {filter}
            </Badge>
          ))}
          {filters.length < 2 && (
            <Button
              variant="link"
              size="inline"
              onClick={() => setFilters(['Carrier contracts', 'Failed runs'])}
            >
              Reset filters
            </Button>
          )}
        </div>
      </Example>
      <Example
        title="Toasts"
        code='<ToastViewport> (one, in App.tsx) > <Toast><ToastHeader variant="default | success | warning | destructive | info"><ToastTitle wrap?> · <ToastItem icon? label meta><ToastStatus status/> · <ToastMessage variant="default | destructive" size>'
      >
        <ToastStackDemo />
      </Example>
      <Example
        title="Inline notices (forms and modals only)"
        code='<Alert variant="success | warning | info | destructive"> draws its own icon · variant is required · never pass an icon child · icon={null} drops it'
      >
        <div className="flex flex-col gap-3">
          <Alert variant="success">
            <AlertTitle>Connector synced</AlertTitle>
            <AlertDescription>
              SharePoint finished 12 minutes ago with no changes.
            </AlertDescription>
          </Alert>
          <Alert variant="warning">
            <AlertTitle>Token expires in 3 days</AlertTitle>
            <AlertDescription>
              Reconnect before Friday to keep the nightly sync running.
            </AlertDescription>
          </Alert>
          <Alert variant="info">
            <AlertTitle>Couldn&apos;t fetch 2 pages</AlertTitle>
            <AlertDescription>
              They will be tried again on the next sync, in 6 hours. Answers use
              yesterday&apos;s copies until then.
            </AlertDescription>
          </Alert>
          <Alert variant="destructive">
            <AlertTitle>Connector unreachable</AlertTitle>
            <AlertDescription>
              The SharePoint token expired. Reconnect to resume syncing.
            </AlertDescription>
          </Alert>
          <Alert variant="destructive">
            <AlertDescription>
              Failed to regenerate the token. Please try again.
            </AlertDescription>
          </Alert>
          <Alert variant="warning" className="max-w-md">
            <AlertDescription>
              Copy the token now and store it somewhere safe. For security
              reasons it won&apos;t be shown again.
            </AlertDescription>
          </Alert>
          <Alert variant="destructive" icon={null}>
            <CodeBlock surface="bare" tone="destructive" maxHeight="sm">
              {
                'TimeoutError: carrier-rates MCP server did not answer in 30s\n  at callTool (lookup_lane_rates)'
              }
            </CodeBlock>
          </Alert>
        </div>
      </Example>
      <Example
        title="Static note"
        code='<Alert variant="info" role="note"> (not announced; a bg-muted well is for assets, not notes)'
      >
        <Alert variant="info" role="note" className="max-w-md">
          <AlertDescription>
            Schedules run in the agent owner&apos;s timezone, Europe/Berlin.
          </AlertDescription>
        </Alert>
      </Example>
      <Example
        title="Dismissible notice"
        code='<Alert variant="info" onClose> (a notice floating over a canvas; the X is labelled t("close"))'
      >
        {noticeOpen ? (
          <Alert
            variant="info"
            className="max-w-md"
            onClose={() => setNoticeOpen(false)}
          >
            <AlertDescription>
              Drag a node from the palette to add a step to this workflow.
            </AlertDescription>
          </Alert>
        ) : (
          <Button
            variant="link"
            size="inline"
            onClick={() => setNoticeOpen(true)}
          >
            Show the notice again
          </Button>
        )}
      </Example>
    </Section>
  );
}
