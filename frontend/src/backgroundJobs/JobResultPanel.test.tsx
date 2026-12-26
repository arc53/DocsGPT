import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';

import { TooltipProvider } from '@/components/ui/tooltip';

import type { HistoryRun } from '../activity/historyTypes';
import apiClient from '../api/client';
import JobResultPanel from './JobResultPanel';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const run: HistoryRun = {
  kind: 'job',
  id: 'j1',
  title: 'Run code',
  agent_id: null,
  agent_name: null,
  conversation_id: 'c1',
  conversation_name: 'Reports',
  trigger: null,
  status: 'success',
  at: '2026-10-06T10:00:00Z',
  duration_ms: null,
  tokens: null,
  schedule_id: null,
  trace_id: null,
  workflow_run_id: null,
  error_type: null,
  error: null,
};

describe('JobResultPanel', () => {
  let root: Root;

  const render = async () => {
    const store = configureStore({
      reducer: { preference: () => ({ token: 'tok' }) },
    });
    root = createRoot(document.createElement('div'));
    await act(async () => {
      root.render(
        <Provider store={store}>
          <TooltipProvider>
            <MemoryRouter>
              <JobResultPanel run={run} onClose={vi.fn()} />
            </MemoryRouter>
          </TooltipProvider>
        </Provider>,
      );
    });
    return document.querySelector('[role="dialog"]')!;
  };

  afterEach(() => {
    act(() => root.unmount());
    vi.restoreAllMocks();
  });

  it('shows a missing job without an alert or Retry on 404', async () => {
    vi.spyOn(apiClient, 'get').mockResolvedValue(
      new Response(null, { status: 404 }),
    );
    const panel = await render();
    expect(panel.textContent).toContain('backgroundJobs.result.notFound');
    expect(panel.querySelector('[role="alert"]')).toBeNull();
    expect(panel.textContent).not.toContain('retry');
  });

  it('lets the reader retry a server error and see the result', async () => {
    vi.spyOn(apiClient, 'get')
      .mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockResolvedValueOnce(
        Response.json({ job_id: 'j1', status: 'completed', result: '42' }),
      );
    const panel = await render();
    const alert = panel.querySelector('[role="alert"]')!;
    expect(alert.textContent).toContain('backgroundJobs.result.loadError');
    await act(async () => alert.querySelector('button')!.click());
    expect(panel.textContent).toContain('42');
    expect(panel.querySelector('[role="alert"]')).toBeNull();
  });
});
