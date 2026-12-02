import { createContext } from 'react';

import type { AskPersonWorkspace } from './askPersonConfig';

/**
 * Where the workflow lives, provided by the builder so the Ask a Person
 * canvas node (rendered by React Flow, out of reach of props) can say who is
 * asked: in Personal, always whoever started the run.
 */
export const AskPersonWorkspaceContext = createContext<AskPersonWorkspace>({
  personal: false,
  teamId: null,
  teamName: '',
});
