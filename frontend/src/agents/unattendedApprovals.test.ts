import type { AgentConfig } from './types';
import { unattendedApprovalsConfigToSave } from './unattendedApprovals';

const askAdmins: AgentConfig = {
  unattended_approvals: {
    mode: 'ask',
    ask: { mode: 'roles', role: 'admin', people: [] },
    wait: '1d',
  },
};

const PERSONAL = { personal: true, teamId: null, teamName: '' };
const TEAM = { personal: false, teamId: 't1', teamName: 'Meridian' };

const askPeople = (
  people: string[],
  overrides: {
    mode?: 'deny' | 'ask';
    askMode?: 'starter' | 'roles' | 'people';
  } = {},
): AgentConfig => ({
  unattended_approvals: {
    mode: overrides.mode ?? 'ask',
    ask: { mode: overrides.askMode ?? 'people', role: 'admin', people },
    wait: '1d',
  },
});

describe('unattendedApprovalsConfigToSave', () => {
  it('saves a Personal agent as asking its owner', () => {
    const saved = unattendedApprovalsConfigToSave(
      askAdmins,
      'classic',
      PERSONAL,
    );
    expect(saved.unattended_approvals).toEqual({
      mode: 'ask',
      ask: { mode: 'starter', role: 'admin', people: [] },
      wait: '1d',
    });
    expect(askAdmins.unattended_approvals?.ask.mode).toBe('roles');
  });

  it('leaves a team agent, a starter setting and no setting as they are', () => {
    expect(unattendedApprovalsConfigToSave(askAdmins, 'classic', TEAM)).toBe(
      askAdmins,
    );
    const starter: AgentConfig = {
      unattended_approvals: {
        mode: 'deny',
        ask: { mode: 'starter', role: 'admin', people: [] },
        wait: '3d',
      },
    };
    expect(unattendedApprovalsConfigToSave(starter, 'classic', PERSONAL)).toBe(
      starter,
    );
    const none: AgentConfig = {};
    expect(unattendedApprovalsConfigToSave(none, 'classic', PERSONAL)).toBe(
      none,
    );
  });

  it('keeps the people of a team agent that asks them', () => {
    const config = askPeople(['u1', 'u2']);
    expect(unattendedApprovalsConfigToSave(config, 'agentic', TEAM)).toBe(
      config,
    );
  });

  it('forgets the people left over by a setting that does not ask them', () => {
    const many = Array.from({ length: 60 }, (_, i) => `u${i}`);
    const cases: [AgentConfig, string, typeof TEAM | typeof PERSONAL][] = [
      [askPeople(many, { askMode: 'roles' }), 'classic', TEAM],
      [askPeople(many, { askMode: 'starter' }), 'classic', TEAM],
      [askPeople(many, { mode: 'deny' }), 'classic', TEAM],
      [askPeople(many), 'workflow', TEAM],
      [askPeople(many), 'classic', PERSONAL],
    ];
    for (const [config, agentType, workspace] of cases) {
      const saved = unattendedApprovalsConfigToSave(
        config,
        agentType,
        workspace,
      );
      expect(saved.unattended_approvals?.ask.people).toEqual([]);
      expect(saved.unattended_approvals?.mode).toBe(
        config.unattended_approvals?.mode,
      );
      // The form's copy is left alone.
      expect(config.unattended_approvals?.ask.people).toHaveLength(60);
    }
  });
});
