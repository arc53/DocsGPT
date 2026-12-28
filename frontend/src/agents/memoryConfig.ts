// An agent's memory switches (`config.memory`), as the server reads them
// (`docsgpt.guardrails.config.MemoryConfig`).
import type { MemoryConfig } from './types';

/** The server's defaults: search on, and nothing saved unless asked for. */
export const DEFAULT_MEMORY: MemoryConfig = {
  update_after_conversation: false,
  save_before_compression: false,
  search: true,
};

/**
 * The agent's switches, each with its default when it was never saved.
 *
 * Args:
 *   value: The stored block; only its known switches are read.
 */
export function memoryOf(value?: Partial<MemoryConfig> | null): MemoryConfig {
  const read = (key: keyof MemoryConfig) =>
    typeof value?.[key] === 'boolean' ? value[key] : DEFAULT_MEMORY[key];
  return {
    update_after_conversation: read('update_after_conversation'),
    save_before_compression: read('save_before_compression'),
    search: read('search'),
  };
}
