import type { AvailableModel } from '../../models/types';
import apiClient from '../client';
import modelService from './modelService';

vi.mock('i18next', () => ({
  t: (key: string, options?: { name?: string }) =>
    options?.name ? [key, options.name].join(' ') : key,
}));
vi.mock('../client', () => ({ default: { get: vi.fn() } }));

const model = (overrides: Partial<AvailableModel> = {}): AvailableModel => ({
  id: 'docsgpt-local',
  display_name: 'DocsGPT',
  provider: 'docsgpt',
  enabled: true,
  context_window: 1000,
  supported_attachment_types: [],
  supports_tools: true,
  supports_structured_output: false,
  supports_streaming: true,
  ...overrides,
});

it('labels hosted DocsGPT, including aliases, and leaves other product names intact', () => {
  const listed = modelService.transformModels([
    model(),
    model({
      id: 'alias',
      provider: 'openai',
      hosted_docsgpt: true,
      display_name: 'Alias',
    }),
    model({ id: 'local', provider: 'openai', display_name: 'Local' }),
  ]);
  expect(listed.map((m) => m.display_name)).toEqual([
    'conversation.models.hostedDocsGPT',
    'conversation.models.hostedAlias Alias',
    'Local',
  ]);
});

it('never offers a disabled model, even from an older catalogue response', () => {
  expect(modelService.transformModels([model({ enabled: false })])).toEqual([]);
});

it('keeps the mark on a hidden model', () => {
  const [hidden, visible] = modelService.transformModels([
    model({ id: 'acme-1', hidden: true }),
    model({ id: 'acme-2' }),
  ]);
  expect(hidden.hidden).toBe(true);
  expect(visible.hidden).toBeUndefined();
});

it('passes the abort signal on to the request', () => {
  const { signal } = new AbortController();
  void modelService.getModels('token', {}, signal);
  expect(apiClient.get).toHaveBeenCalledWith(
    '/api/models',
    'token',
    {},
    signal,
  );
});
