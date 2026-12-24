import { describe, expect, it } from 'vitest';

import {
  categoryTone,
  eventLabel,
  eventTone,
  outcomeLabel,
  outcomeTone,
} from './AdminUI';

describe('eventLabel', () => {
  it('humanizes the events it knows', () => {
    expect(eventLabel('oidc_login_denied')).toBe('Login denied');
    expect(eventLabel('source.deleted')).toBe('Source deleted');
    expect(eventLabel('device.run_command')).toBe('Device command');
    expect(eventLabel('source_defaults_set')).toBe('Source defaults changed');
  });

  it('names the wiki page events', () => {
    expect(eventLabel('source.wiki_page_edited')).toBe('Wiki page edited');
    expect(eventLabel('source.wiki_page_restored')).toBe('Wiki page restored');
  });

  it('names the person request events', () => {
    expect(eventLabel('request.created')).toBe('Request made');
    expect(eventLabel('request.answered')).toBe('Request answered');
    expect(eventLabel('request.expired')).toBe('Request expired');
    expect(eventLabel('request.cancelled')).toBe('Request cancelled');
  });

  it('names the tool approval events', () => {
    expect(eventLabel('tool_call.approved')).toBe('Tool call approved');
    expect(eventLabel('tool_call.denied')).toBe('Tool call denied');
    expect(eventLabel('tool.action_permission_changed')).toBe(
      'Tool permission changed',
    );
  });

  it('names the prompt and tool change events', () => {
    expect(eventLabel('prompt.created')).toBe('Prompt created');
    expect(eventLabel('prompt.updated')).toBe('Prompt updated');
    expect(eventLabel('prompt.deleted')).toBe('Prompt deleted');
    expect(eventLabel('tool.created')).toBe('Tool added');
    expect(eventLabel('tool.updated')).toBe('Tool updated');
    expect(eventLabel('tool.config_changed')).toBe('Tool settings changed');
    expect(eventLabel('tool.actions_changed')).toBe('Tool actions changed');
    expect(eventLabel('tool.deleted')).toBe('Tool deleted');
  });

  it('says which way a tool was switched', () => {
    expect(eventLabel('tool.status_changed', { status: true })).toBe(
      'Tool switched on',
    );
    expect(eventLabel('tool.status_changed', { status: false })).toBe(
      'Tool switched off',
    );
    expect(eventLabel('tool.status_changed')).toBe('Tool switched on or off');
  });

  it('names the team workspace events', () => {
    expect(eventLabel('team.member_role_changed')).toBe('Member role changed');
    // Rows written before the rename keep their label.
    expect(eventLabel('team.member_role')).toBe('Member role changed');
    expect(eventLabel('team.item_moved_in')).toBe('Item moved into team');
    expect(eventLabel('team.item_moved_out')).toBe('Item moved out of team');
    expect(eventLabel('team.folder_moved_in')).toBe('Folder moved into team');
    expect(eventLabel('team.folder_moved_out')).toBe(
      'Folder moved out of team',
    );
  });

  it('names the payer events', () => {
    expect(eventLabel('team.schedule_taken_over')).toBe('Schedule taken over');
    expect(eventLabel('team.outside_access_taken_over')).toBe(
      'Outside access taken over',
    );
    expect(eventLabel('team.chats_exported')).toBe('Team chats exported');
  });

  it("names the events of taking a team's items outside", () => {
    expect(eventLabel('team.outside_policy_changed')).toBe(
      'Outside policy changed',
    );
    expect(eventLabel('team.item_shared_with_team')).toBe(
      'Item shared with another team',
    );
    expect(eventLabel('team.item_unshared_from_team')).toBe(
      'Item unshared from another team',
    );
  });

  it("names the events of a team's connections", () => {
    expect(eventLabel('team.connection_added')).toBe('Team account connected');
    expect(eventLabel('team.connection_reconnected')).toBe(
      'Team account reconnected',
    );
    expect(eventLabel('team.connection_disconnected')).toBe(
      'Team account disconnected',
    );
    expect(eventLabel('team.connection_removed')).toBe('Team account removed');
  });

  it("names the events of a team's custom models, a copy apart", () => {
    expect(eventLabel('team.model_added')).toBe('Team model added');
    expect(eventLabel('team.model_added', { copied: false })).toBe(
      'Team model added',
    );
    expect(eventLabel('team.model_added', { copied: true })).toBe(
      'Team model copied from Personal',
    );
    expect(eventLabel('team.model_updated')).toBe('Team model changed');
    expect(eventLabel('team.model_removed')).toBe('Team model removed');
  });

  it("names an agent webhook's reset and turn off", () => {
    expect(eventLabel('agent.webhook_regenerated')).toBe(
      'Agent webhook URL reset',
    );
    expect(eventLabel('agent.webhook_turned_off')).toBe(
      'Agent webhook turned off',
    );
  });

  it('stays legible for an event a newer release added', () => {
    expect(eventLabel('source.archived')).toBe('Source archived');
    expect(eventLabel('brand_new_event')).toBe('Brand new event');
  });
});

describe('eventTone', () => {
  it('flags removals and refusals', () => {
    expect(eventTone('oidc_login_denied')).toBe('destructive');
    expect(eventTone('agent.deleted')).toBe('destructive');
  });

  it('flags revocations as a warning, not a failure', () => {
    expect(eventTone('role_revoked')).toBe('warning');
    expect(eventTone('agent.key_regenerated')).toBe('warning');
    expect(eventTone('agent.webhook_regenerated')).toBe('warning');
    expect(eventTone('agent.webhook_turned_off')).toBe('warning');
    expect(eventTone('team.item_unshared_from_team')).toBe('warning');
  });

  it("flags a team account's removal and its disconnect", () => {
    expect(eventTone('team.connection_removed')).toBe('warning');
    expect(eventTone('team.connection_disconnected')).toBe('warning');
    expect(eventTone('team.connection_added')).toBe('neutral');
  });

  it('flags a deleted prompt or tool, not its other changes', () => {
    expect(eventTone('prompt.deleted')).toBe('destructive');
    expect(eventTone('tool.deleted')).toBe('destructive');
    expect(eventTone('prompt.updated')).toBe('neutral');
    expect(eventTone('tool.config_changed')).toBe('neutral');
  });

  it("flags a team model's removal", () => {
    expect(eventTone('team.model_removed')).toBe('warning');
    expect(eventTone('team.model_added')).toBe('neutral');
  });

  it('marks an admin grant with the brand (default) variant', () => {
    expect(eventTone('role_granted')).toBe('default');
  });

  it('leaves routine events muted', () => {
    expect(eventTone('oidc_login')).toBe('neutral');
    expect(eventTone('anything_else')).toBe('neutral');
  });
});

describe('categoryTone', () => {
  it('has a variant for every category the API declares', () => {
    expect(categoryTone('identity')).toBe('outline');
    expect(categoryTone('access')).toBe('default');
    expect(categoryTone('safety')).toBe('destructive');
    expect(categoryTone('other')).toBe('neutral');
    for (const category of [
      'identity',
      'access',
      'config',
      'data',
      'device',
      'safety',
      'other',
    ]) {
      expect(categoryTone(category)).toBeTruthy();
    }
  });

  it('falls back for an unknown category', () => {
    expect(categoryTone('invented')).toBe('neutral');
  });
});

describe('outcomeTone', () => {
  // The values below are the only ones the writers produce: guardrails emit
  // triggered/not_evaluated, the device feed emits dispatched until the
  // device answers accepted, denied or auto_approved.
  it('flags a guardrail that fired', () => {
    expect(outcomeTone('triggered')).toBe('destructive');
  });

  // Activity.test covers Not evaluated, the sole status among these events.
  it('gives each device answer its own tone', () => {
    expect(outcomeTone('accepted')).toBe('success');
    expect(outcomeTone('denied')).toBe('destructive');
    expect(outcomeTone('auto_approved')).toBe('info');
  });

  it('keeps an unanswered device command from reading as an approval', () => {
    expect(outcomeTone('dispatched')).toBe('neutral');
  });

  it('leaves an unfamiliar outcome muted', () => {
    expect(outcomeTone('something-new')).toBe('neutral');
  });
});

describe('outcomeLabel', () => {
  it('humanizes the values the journals write', () => {
    expect(outcomeLabel('not_evaluated')).toBe('Not evaluated');
    expect(outcomeLabel('dispatched')).toBe('Dispatched');
    expect(outcomeLabel('accepted')).toBe('Approved');
    expect(outcomeLabel('denied')).toBe('Denied');
    expect(outcomeLabel('auto_approved')).toBe('Auto-approved');
  });

  it('stays legible for an unknown value', () => {
    expect(outcomeLabel('rate_limited')).toBe('Rate limited');
  });
});
