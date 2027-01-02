import assert from 'node:assert/strict';
import test from 'node:test';

import { isComposingKey } from '../src/utils/helper.ts';

const key = (isComposing, keyCode) => ({
  keyCode,
  nativeEvent: { isComposing },
});

test('the Enter that picks an IME candidate is told from the one that sends', () => {
  assert.equal(isComposingKey(key(false, 13)), false);
  assert.equal(isComposingKey(key(true, 229)), true, 'Chrome');
  // Safari has already ended the composition; only the key code is left.
  assert.equal(isComposingKey(key(false, 229)), true, 'Safari');
  assert.equal(isComposingKey(key(true, 13)), true);
});
