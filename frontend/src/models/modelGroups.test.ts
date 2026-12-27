import {
  groupModels,
  isCatalogModel,
  offeredModels,
  withHiddenModels,
} from './modelGroups';
import type { AvailableModel, ModelSource } from './types';

const model = (id: string, source?: ModelSource) => ({ id, source });

describe('groupModels', () => {
  it("puts a team's models in their own group, not the catalog's", () => {
    const groups = groupModels([
      model('gpt', 'builtin'),
      model('ops', 'team'),
      model('mine', 'user'),
      model('legacy'),
      model('ops-2', 'team'),
    ]);
    expect(groups.builtin.map((m) => m.id)).toEqual(['gpt', 'legacy']);
    expect(groups.team.map((m) => m.id)).toEqual(['ops', 'ops-2']);
    expect(groups.user.map((m) => m.id)).toEqual(['mine']);
  });
});

describe('isCatalogModel', () => {
  it('is false for any custom model', () => {
    expect(isCatalogModel(model('gpt', 'builtin'))).toBe(true);
    expect(isCatalogModel(model('legacy'))).toBe(true);
    expect(isCatalogModel(model('ops', 'team'))).toBe(false);
    expect(isCatalogModel(model('mine', 'user'))).toBe(false);
  });
});

describe('hidden models', () => {
  const visible = { id: 'acme-2' } as AvailableModel;
  const hidden = { id: 'acme-1', hidden: true } as AvailableModel;

  it('come after the ones on offer, and are optional in the answer', () => {
    expect(
      withHiddenModels({ models: [visible], hidden_models: [hidden] }),
    ).toEqual([visible, hidden]);
    expect(withHiddenModels({ models: [visible] })).toEqual([visible]);
    expect(withHiddenModels({})).toEqual([]);
  });

  it('are offered only where they are already saved', () => {
    const models = [visible, hidden];
    expect(offeredModels(models)).toEqual([visible]);
    expect(offeredModels(models, [null, undefined, 'acme-2'])).toEqual([
      visible,
    ]);
    expect(offeredModels(models, ['acme-1'])).toEqual(models);
  });
});
