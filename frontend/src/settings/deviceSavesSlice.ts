import { createSlice, type PayloadAction } from '@reduxjs/toolkit';

import { principalOf } from '../hooks/useRequestScope';
import { setToken } from '../preferences/preferenceSlice';
import type { DeviceSave } from './saveDeviceChanges';

type Editor = { deviceId: string; owner: string };
type Queue = { owner: string; pending: number; failure?: DeviceSave };
type DeviceSaves = {
  principal: string | null;
  byDevice: Record<string, Queue>;
};
const initialState: DeviceSaves = { principal: null, byDevice: {} };

// Register at enqueue time, so there is no gap between an inline Save and
// the leave dialog's Save in which a new editor could load the old value.
const deviceSaves = createSlice({
  name: 'deviceSaves',
  initialState,
  reducers: {
    queueSave(
      state,
      action: PayloadAction<Editor & { principal: string | null }>,
    ) {
      const { deviceId, owner, principal } = action.payload;
      state.principal = principal;
      const queue = (state.byDevice[deviceId] ??= { owner, pending: 0 });
      if (queue.owner === owner) queue.pending += 1;
    },
    finishSave(state, action: PayloadAction<Editor>) {
      const { deviceId, owner } = action.payload;
      const queue = state.byDevice[deviceId];
      if (queue?.owner !== owner) return;
      queue.pending -= 1;
      if (!queue.pending && !queue.failure) delete state.byDevice[deviceId];
    },
    keepFailedSave(
      state,
      action: PayloadAction<Editor & { save: DeviceSave }>,
    ) {
      const { deviceId, owner, save } = action.payload;
      const queue = state.byDevice[deviceId];
      if (queue?.owner === owner) queue.failure = save;
    },
    dismissFailedSave(state, action: PayloadAction<Editor>) {
      const { deviceId, owner } = action.payload;
      const queue = state.byDevice[deviceId];
      if (queue?.owner !== owner) return;
      if (!queue.pending) delete state.byDevice[deviceId];
      else delete queue.failure;
    },
  },
  extraReducers: (builder) => {
    builder.addCase(setToken, (state, action) => {
      if (principalOf(action.payload) !== state.principal) return initialState;
    });
  },
});

export const { queueSave, finishSave, keepFailedSave, dismissFailedSave } =
  deviceSaves.actions;
export default deviceSaves.reducer;
