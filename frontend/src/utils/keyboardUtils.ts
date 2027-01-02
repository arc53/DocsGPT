import type { KeyboardEvent } from 'react';

/**
 * A key the input method is using, such as the Enter that picks an IME
 * candidate (Japanese, Chinese). Safari ends the composition before it reports
 * that Enter, so there only keyCode 229 still marks it.
 */
export const isComposingKey = (event: KeyboardEvent): boolean =>
  event.nativeEvent.isComposing || event.keyCode === 229;
