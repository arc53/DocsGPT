import type { Agent } from '../types';
import type { Model } from '../../models/types';
import {
  agentSourceIds,
  canStartFrom,
  isBlankAgentStep,
  stepConfigFromAgent,
} from './copyFromAgent';

const agent = (fields: Partial<Agent> = {}): Agent => ({
  id: 'a1',
  name: 'Support Assistant',
  description: '',
  image: '',
  source: 's1',
  sources: ['s2'],
  folders: ['f1'],
  chunks: '6',
  retriever: '',
  prompt_id: 'p1',
  tools: ['t1', 't2'],
  agent_type: 'research',
  status: 'published',
  default_model_id: 'm2',
  json_schema: { type: 'object' },
  ...fields,
});

const MODELS = [
  { id: 'm1', provider: 'openai', display_name: 'One' },
  { id: 'm2', provider: 'anthropic', display_name: 'Two' },
] as Model[];

const lists = {
  promptIds: new Set(['p1']),
  sourceIds: new Set(['s1', 's2']),
  folderIds: new Set(['f1']),
  toolIds: new Set(['t1', 't2']),
  models: MODELS,
};

describe('stepConfigFromAgent', () => {
  it("copies the agent's prompt by reference, knowledge, tools, type, model and schema", () => {
    const copy = stepConfigFromAgent(agent(), lists);
    expect(copy.patch).toEqual({
      prompt_id: 'p1',
      sources: ['s1', 's2'],
      folders: ['f1'],
      tools: ['t1', 't2'],
      agent_type: 'research',
      model_id: 'm2',
      llm_name: 'anthropic',
      json_schema: { type: 'object' },
    });
    expect(copy.schemaText).toBe('{\n  "type": "object"\n}');
    expect(copy.promptKept).toBe(false);
    expect(copy.leftOut).toBe(0);
  });

  it('maps the default prompt to its preset and keeps a preset by name', () => {
    expect(
      stepConfigFromAgent(agent({ prompt_id: '' }), lists).patch.prompt_id,
    ).toBe('default');
    expect(
      stepConfigFromAgent(agent({ prompt_id: 'strict' }), lists).patch
        .prompt_id,
    ).toBe('strict');
  });

  it("keeps the step's own prompt when the agent's is one the caller can't attach", () => {
    const copy = stepConfigFromAgent(agent({ prompt_id: 'p9' }), lists);
    expect('prompt_id' in copy.patch).toBe(false);
    expect('system_prompt' in copy.patch).toBe(false);
    expect(copy.promptKept).toBe(true);
  });

  it("leaves out knowledge and tools the caller can't pick, and counts them", () => {
    const copy = stepConfigFromAgent(
      agent({ source: 's9', tools: ['t1', 't9'], folders: ['f1', 'f9'] }),
      lists,
    );
    expect(copy.patch.sources).toEqual(['s2']);
    expect(copy.patch.tools).toEqual(['t1']);
    expect(copy.patch.folders).toEqual(['f1']);
    expect(copy.leftOut).toBe(3);
  });

  it("clears the schema for an agent without one and keeps the step's model when the agent's isn't offered", () => {
    const copy = stepConfigFromAgent(
      agent({ json_schema: undefined, default_model_id: 'mine-only' }),
      lists,
    );
    expect(copy.patch.json_schema).toBeUndefined();
    expect('json_schema' in copy.patch).toBe(true);
    expect(copy.schemaText).toBe('');
    expect('model_id' in copy.patch).toBe(false);
  });

  // An agent can hold its first source in `sources` too.
  it('copies a source the agent lists twice once', () => {
    const copy = stepConfigFromAgent(
      agent({ source: 's1', sources: ['s1', 's2'] }),
      lists,
    );
    expect(copy.patch.sources).toEqual(['s1', 's2']);
    expect(copy.leftOut).toBe(0);
  });

  it('runs a type the step has no option for as Classic', () => {
    expect(
      stepConfigFromAgent(agent({ agent_type: 'react' }), lists).patch
        .agent_type,
    ).toBe('classic');
  });
});

describe('isBlankAgentStep', () => {
  it('is blank with no prompt, knowledge, tools or schema', () => {
    expect(
      isBlankAgentStep({
        agent_type: 'classic',
        model_id: 'm1',
        system_prompt: '  ',
        prompt_id: null,
        sources: [],
        tools: [],
      }),
    ).toBe(true);
  });

  it.each([
    [{ system_prompt: 'Route it.' }],
    [{ prompt_id: 'default', system_prompt: '' }],
    [{ system_prompt: '', sources: ['s1'] }],
    [{ system_prompt: '', folders: ['f1'] }],
    [{ system_prompt: '', tools: ['t1'] }],
    [{ system_prompt: '', json_schema: { type: 'object' } }],
    // A graph saved without the key runs the backend's default text.
    [{}],
  ])('is not blank once it has something to replace: %j', (config) => {
    expect(isBlankAgentStep(config)).toBe(false);
  });
});

describe('agentSourceIds', () => {
  it("lists the agent's sources once each, without the default", () => {
    expect(
      agentSourceIds(agent({ source: 's1', sources: ['s1', 's2', 's2'] })),
    ).toEqual(['s1', 's2']);
    expect(agentSourceIds(agent({ source: '', sources: ['default'] }))).toEqual(
      [],
    );
  });
});

describe('canStartFrom', () => {
  it('offers classic agents, not workflow agents', () => {
    expect(canStartFrom(agent())).toBe(true);
    expect(canStartFrom(agent({ agent_type: 'workflow' }))).toBe(false);
    expect(canStartFrom(agent({ workflow: 'w1' }))).toBe(false);
    expect(canStartFrom(agent({ id: undefined }))).toBe(false);
  });
});
