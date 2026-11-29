import { Plus, Trash2 } from 'lucide-react';
import { useEffect, useId, useMemo, useState } from 'react';
import { Trans, useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { type Edge, type Node } from 'reactflow';

import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { FormField } from '@/components/ui/form-field';
import { IconButton } from '@/components/ui/icon-button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { MultiSelect } from '@/components/ui/multi-select';
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group';
import { SectionHeader } from '@/components/ui/section-header';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';

import teamsService, {
  type TeamMember,
} from '../../../api/services/teamsService';
import { selectToken } from '../../../preferences/preferenceSlice';
import { truncateSub } from '../../../teams/page/teamGrants';
import { personLabel } from '../../../utils/personLabel';
import type {
  AskPersonAnswer,
  AskPersonAsk,
  AskPersonField,
  AskPersonFieldType,
  AskPersonNodeConfig,
} from '../../types/workflow';
import {
  type AskPersonWorkspace,
  FIELD_TYPES,
  MAX_ANSWERS,
  nextAnswerHandle,
  normalizeAskPersonConfig,
  parseChoiceOptions,
  WAIT_OPTIONS,
  waitLabel,
  withFieldKeys,
} from '../askPersonConfig';
import PromptTextArea from '../components/PromptTextArea';
import { NO_ESCAPE } from '../workflowHelpers';
import { type NodePanelBodyProps } from './types';

interface AskPersonPanelProps extends NodePanelBodyProps {
  nodes: Node[];
  edges: Edge[];
  /** Where the workflow lives: Personal asks only its starter. */
  workspace: AskPersonWorkspace;
  /** Drop the edges leaving the node from a removed answer's handle. */
  onRemoveBranch: (sourceHandle: string) => void;
}

const ASK_MODES: AskPersonAsk['mode'][] = ['starter', 'roles', 'people'];

const ASK_MODE_KEYS: Record<AskPersonAsk['mode'], string> = {
  starter: 'agents.workflow.askPerson.who.starter',
  roles: 'agents.workflow.askPerson.who.roles',
  people: 'agents.workflow.askPerson.who.people',
};

const mono = <span className="font-mono whitespace-nowrap" />;

/**
 * A choice field's options as one comma-separated line. The typed text is
 * kept while it parses to the saved options, so a trailing comma stays put.
 */
function ChoiceOptionsField({
  options,
  onChange,
}: {
  options: string[];
  onChange: (options: string[]) => void;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState(options.join(', '));
  const shown =
    parseChoiceOptions(draft).join('\u0000') === options.join('\u0000')
      ? draft
      : options.join(', ');
  return (
    <FormField
      label={t('agents.workflow.askPerson.fieldOptions')}
      labelSurface="background"
      hint={t('agents.workflow.askPerson.fieldOptionsHint')}
    >
      <Input
        type="text"
        value={shown}
        onChange={(e) => {
          setDraft(e.target.value);
          onChange(parseChoiceOptions(e.target.value));
        }}
      />
    </FormField>
  );
}

/**
 * Settings for an Ask a Person step: the message, the answers (each its own
 * way out), the details to ask for, who is asked, how long to wait and where
 * the answer is saved.
 */
export default function AskPersonPanel({
  node,
  onUpdate,
  nodes,
  edges,
  workspace,
  onRemoveBranch,
}: AskPersonPanelProps) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const whoId = useId();
  const config = normalizeAskPersonConfig(node.data.config);
  const { answers, fields, ask } = config;

  const updateConfig = (patch: Partial<AskPersonNodeConfig>) =>
    onUpdate({ config: { ...config, ...patch } });

  const updateAnswer = (index: number, label: string) =>
    updateConfig({
      // The handle stays: edges leave from it, whatever the label says.
      answers: answers.map((answer, i) =>
        i === index ? { ...answer, label } : answer,
      ),
    });
  const removeAnswer = (index: number) => {
    const removed = answers[index];
    updateConfig({ answers: answers.filter((_, i) => i !== index) });
    if (removed?.sourceHandle) onRemoveBranch(removed.sourceHandle);
  };
  const addAnswer = () => {
    const answer: AskPersonAnswer = {
      label: '',
      sourceHandle: nextAnswerHandle(answers),
    };
    updateConfig({ answers: [...answers, answer] });
  };

  const updateFields = (next: AskPersonField[]) =>
    updateConfig({ fields: withFieldKeys(next) });
  const updateField = (index: number, patch: Partial<AskPersonField>) =>
    updateFields(
      fields.map((field, i) => (i === index ? { ...field, ...patch } : field)),
    );
  const addField = () =>
    updateFields([
      ...fields,
      { key: '', label: '', type: 'text', default: '', options: [] },
    ]);

  const updateAsk = (patch: Partial<AskPersonAsk>) =>
    updateConfig({ ask: { ...ask, ...patch } });

  // The team's members, for Specific people.
  const [members, setMembers] = useState<TeamMember[]>([]);
  const teamId = workspace.personal ? null : workspace.teamId;
  const wantsMembers = Boolean(teamId) && ask.mode === 'people';
  useEffect(() => {
    if (!wantsMembers || !teamId) return;
    let cancelled = false;
    teamsService
      .listMembers(teamId, token)
      .then((response) => {
        if (cancelled) return;
        const rows = (response?.members ?? []) as TeamMember[];
        // One entry per person: the list may repeat one per role source.
        setMembers(
          Array.from(new Map(rows.map((m) => [m.user_id, m])).values()),
        );
      })
      .catch(() => {
        // The picker stays empty; the picked people still show by id.
        if (!cancelled) setMembers([]);
      });
    return () => {
      cancelled = true;
    };
  }, [wantsMembers, teamId, token]);

  const peopleOptions = useMemo(() => {
    const options = members.map((member) => ({
      value: member.user_id,
      label: personLabel(member) ?? truncateSub(member.user_id),
    }));
    const listed = new Set(options.map((option) => option.value));
    ask.people
      .filter((id) => !listed.has(id))
      .forEach((id) => options.push({ value: id, label: truncateSub(id) }));
    return options;
  }, [members, ask.people]);

  const team = workspace.teamName;
  const savedAs = config.output_variable.trim() || `node_${node.id}_output`;

  return (
    <div className="flex flex-col gap-6">
      <p className="text-muted-foreground text-sm">
        {t('agents.workflow.askPerson.intro')}
      </p>

      <PromptTextArea
        label={t('agents.workflow.askPerson.message')}
        labelSurface="background"
        value={config.message}
        onChange={(message) => updateConfig({ message })}
        nodes={nodes}
        edges={edges}
        selectedNodeId={node.id}
        hint={
          <Trans
            i18nKey="agents.workflow.askPerson.messageHint"
            values={{ example: '{{ agent.amount }}' }}
            components={{ code: mono }}
            tOptions={NO_ESCAPE}
          />
        }
      />

      <section className="flex flex-col gap-5">
        <SectionHeader
          as="h3"
          size="xs"
          title={t('agents.workflow.askPerson.answers')}
          description={t('agents.workflow.askPerson.answersDescription')}
        />
        <div className="flex flex-col gap-3">
          {answers.map((answer, index) => (
            <Card
              key={answer.sourceHandle || index}
              variant="subtle"
              padding="sm"
            >
              <div className="flex items-center gap-2">
                <span
                  aria-hidden="true"
                  className="bg-warning size-2 shrink-0 rounded-full"
                />
                <FormField
                  label={t('agents.workflow.askPerson.answerRow', {
                    index: index + 1,
                  })}
                  labelSurface="background"
                  className="min-w-0 flex-1"
                >
                  <Input
                    type="text"
                    value={answer.label}
                    onChange={(e) => updateAnswer(index, e.target.value)}
                  />
                </FormField>
                {answers.length > 1 && (
                  <IconButton
                    variant="ghost-destructive"
                    size="icon-xs"
                    label={t('agents.workflow.askPerson.removeAnswer', {
                      index: index + 1,
                    })}
                    icon={Trash2}
                    onClick={() => removeAnswer(index)}
                  />
                )}
              </div>
            </Card>
          ))}
          <Card variant="subtle" padding="sm">
            <div className="flex items-center gap-2 py-2">
              <span
                aria-hidden="true"
                className="bg-muted-foreground size-2 shrink-0 rounded-full"
              />
              <span className="text-foreground text-sm font-medium">
                {t('agents.workflow.askPerson.noAnswer')}
              </span>
              <span className="text-muted-foreground text-sm">
                {t('agents.workflow.askPerson.noAnswerWhen')}
              </span>
            </div>
          </Card>
        </div>
        {answers.length < MAX_ANSWERS && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            shape="pill"
            onClick={addAnswer}
            className="self-start"
          >
            <Plus />
            {t('agents.workflow.askPerson.addAnswer')}
          </Button>
        )}
        <p className="text-muted-foreground -mt-2 text-xs">
          {t('agents.workflow.askPerson.answersHint', { max: MAX_ANSWERS })}
        </p>
      </section>

      <section className="flex flex-col gap-5">
        <SectionHeader
          as="h3"
          size="xs"
          title={t('agents.workflow.askPerson.details')}
          description={t('agents.workflow.askPerson.detailsDescription')}
        />
        {fields.map((field, index) => (
          <Card key={index} variant="subtle" padding="sm" className="gap-4">
            <div className="flex items-center gap-2">
              <SectionHeader
                as="h4"
                size="xs"
                className="flex-1"
                title={t('agents.workflow.askPerson.fieldRow', {
                  index: index + 1,
                })}
              />
              <IconButton
                variant="ghost-destructive"
                size="icon-xs"
                label={t('agents.workflow.askPerson.removeField', {
                  index: index + 1,
                })}
                icon={Trash2}
                onClick={() =>
                  updateFields(fields.filter((_, i) => i !== index))
                }
              />
            </div>
            <FormField
              label={t('agents.workflow.askPerson.fieldName')}
              labelSurface="background"
            >
              <Input
                type="text"
                value={field.label}
                onChange={(e) => updateField(index, { label: e.target.value })}
              />
            </FormField>
            <div className="flex gap-2">
              <FormField
                label={t('agents.workflow.askPerson.fieldType')}
                labelSurface="background"
                className="w-32 shrink-0"
              >
                <Select
                  value={field.type}
                  onValueChange={(type) =>
                    updateField(index, {
                      type: type as AskPersonFieldType,
                      // Choices belong to a choice field only.
                      options: type === 'choice' ? field.options : [],
                    })
                  }
                >
                  <SelectTrigger size="field" className="w-full">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {FIELD_TYPES.map((type) => (
                      <SelectItem key={type} value={type}>
                        {t(`agents.workflow.askPerson.fieldTypes.${type}`)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </FormField>
              <FormField
                label={t('agents.workflow.askPerson.fieldDefault')}
                labelSurface="background"
                className="min-w-0 flex-1"
              >
                <Input
                  type="text"
                  className="font-mono"
                  value={field.default}
                  onChange={(e) =>
                    updateField(index, { default: e.target.value })
                  }
                />
              </FormField>
            </div>
            {field.type === 'choice' && (
              <ChoiceOptionsField
                options={field.options}
                onChange={(options) => updateField(index, { options })}
              />
            )}
          </Card>
        ))}
        <Button
          type="button"
          variant="outline"
          size="sm"
          shape="pill"
          onClick={addField}
          className="self-start"
        >
          <Plus />
          {t('agents.workflow.askPerson.addField')}
        </Button>
      </section>

      <section className="flex flex-col gap-5">
        <SectionHeader
          as="h3"
          size="xs"
          id={`${whoId}-title`}
          title={t('agents.workflow.askPerson.whoTitle')}
        />
        {workspace.personal ? (
          <p className="text-foreground -mt-2 text-sm">
            {t('agents.workflow.askPerson.who.personal')}
          </p>
        ) : (
          <>
            <RadioGroup
              value={ask.mode}
              onValueChange={(mode) =>
                updateAsk({ mode: mode as AskPersonAsk['mode'] })
              }
              aria-labelledby={`${whoId}-title`}
            >
              {ASK_MODES.map((mode) => {
                const id = `${whoId}-${mode}`;
                return (
                  <div key={mode} className="flex items-start gap-3">
                    <RadioGroupItem
                      id={id}
                      value={mode}
                      aria-describedby={`${id}-hint`}
                      className="mt-0.5"
                    />
                    <div className="flex min-w-0 flex-1 flex-col gap-1">
                      <Label htmlFor={id}>{t(ASK_MODE_KEYS[mode])}</Label>
                      <p
                        id={`${id}-hint`}
                        className="text-muted-foreground text-sm"
                      >
                        {mode === 'starter'
                          ? t('agents.workflow.askPerson.who.starterHint')
                          : mode === 'roles'
                            ? team
                              ? t('agents.workflow.askPerson.who.rolesHint', {
                                  ...NO_ESCAPE,
                                  team,
                                })
                              : t('agents.workflow.askPerson.who.rolesHintTeam')
                            : team
                              ? t('agents.workflow.askPerson.who.peopleHint', {
                                  ...NO_ESCAPE,
                                  team,
                                })
                              : t(
                                  'agents.workflow.askPerson.who.peopleHintTeam',
                                )}
                      </p>
                      {mode === 'roles' && ask.mode === 'roles' && (
                        <div className="pt-1">
                          <ToggleGroup
                            type="single"
                            size="xs"
                            value={ask.role}
                            onValueChange={(role) =>
                              role &&
                              updateAsk({ role: role as AskPersonAsk['role'] })
                            }
                            aria-label={t(
                              'agents.workflow.askPerson.who.roleLabel',
                            )}
                          >
                            <ToggleGroupItem value="admin">
                              {t('agents.workflow.askPerson.who.admins')}
                            </ToggleGroupItem>
                            <ToggleGroupItem value="editor">
                              {t('agents.workflow.askPerson.who.editors')}
                            </ToggleGroupItem>
                          </ToggleGroup>
                        </div>
                      )}
                      {mode === 'people' && ask.mode === 'people' && (
                        <div className="pt-1">
                          <MultiSelect
                            options={peopleOptions}
                            selected={ask.people}
                            onChange={(people) => updateAsk({ people })}
                            placeholder={t(
                              'agents.workflow.askPerson.who.peoplePlaceholder',
                            )}
                            searchPlaceholder={t(
                              'agents.workflow.askPerson.who.peopleSearch',
                            )}
                            emptyText={t(
                              'agents.workflow.askPerson.who.peopleEmpty',
                            )}
                          />
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </RadioGroup>
            <p className="text-muted-foreground text-xs">
              {t('agents.workflow.askPerson.who.hint')}
            </p>
          </>
        )}
      </section>

      <section className="flex flex-col gap-5">
        <SectionHeader
          as="h3"
          size="xs"
          title={t('agents.workflow.askPerson.ifNobody')}
        />
        <FormField
          label={t('agents.workflow.askPerson.waitLabel')}
          labelSurface="background"
          hint={t('agents.workflow.askPerson.waitHint')}
        >
          <Select
            value={config.wait}
            onValueChange={(wait) =>
              updateConfig({ wait: wait as AskPersonNodeConfig['wait'] })
            }
          >
            <SelectTrigger size="field" className="w-full">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {WAIT_OPTIONS.map((wait) => (
                <SelectItem key={wait} value={wait}>
                  {waitLabel(t, wait)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </FormField>
      </section>

      <section className="flex flex-col gap-5">
        <SectionHeader
          as="h3"
          size="xs"
          title={t('agents.workflow.builder.output')}
        />
        <FormField
          label={t('agents.workflow.askPerson.savedAs')}
          labelSurface="background"
          hint={
            <Trans
              i18nKey="agents.workflow.askPerson.savedAsHint"
              values={{ example: `{{ agent.${savedAs}.answer }}` }}
              components={{ code: mono }}
              tOptions={NO_ESCAPE}
            />
          }
        >
          <Input
            type="text"
            className="font-mono"
            value={config.output_variable}
            onChange={(e) => updateConfig({ output_variable: e.target.value })}
            placeholder={t('agents.workflow.builder.outputVariablePlaceholder')}
          />
        </FormField>
      </section>
    </div>
  );
}
