import type { CommandResult, ComparisonSource } from '@/source';

/** A source command's answer is a CommandResult when it has one result per vehicle. */
export function commandResultOf(value: unknown): CommandResult | null {
  return Array.isArray(value) ? (value as CommandResult) : null;
}

/** "Repeat" asks the same source to retry only what was not confirmed. */
export function repeatCommand(source: ComparisonSource): ReturnType<ComparisonSource['retry']> {
  return source.retry();
}
