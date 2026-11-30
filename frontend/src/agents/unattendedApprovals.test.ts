import type { AgentConfig } from './types';
import { unattendedApprovalsConfigToSave } from './unattendedApprovals';

const askAdmins: AgentConfig = {
  unattended_approvals: {
    mode: 'ask',
    ask: { mode: 'roles', role: 'admin', people: [] },
    wait: '1d',
  },
};

describe('unattendedApprovalsConfigToSave', () => {
  it('saves a Personal agent as asking its owner', () => {
    const saved = unattendedApprovalsConfigToSave(askAdmins, true);
    expect(saved.unattended_approvals).toEqual({
      mode: 'ask',
      ask: { mode: 'starter', role: 'admin', people: [] },
      wait: '1d',
    });
    expect(askAdmins.unattended_approvals?.ask.mode).toBe('roles');
  });

  it('leaves a team agent, a starter setting and no setting as they are', () => {
    expect(unattendedApprovalsConfigToSave(askAdmins, false)).toBe(askAdmins);
    const starter: AgentConfig = {
      unattended_approvals: {
        mode: 'deny',
        ask: { mode: 'starter', role: 'admin', people: [] },
        wait: '3d',
      },
    };
    expect(unattendedApprovalsConfigToSave(starter, true)).toBe(starter);
    const none: AgentConfig = {};
    expect(unattendedApprovalsConfigToSave(none, true)).toBe(none);
  });
});
