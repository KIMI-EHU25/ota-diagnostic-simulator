import { describe, expect, it } from 'vitest';
import contractSource from '../../backend/ota_sim/api/contract_models.py?raw';
import { EVENT_TYPES, RUNNER_STATES } from '@/source/live';

function literal(source: string, name: string): string[] {
  const match = source.match(new RegExp(`^${name} = Literal\\[([\\s\\S]*?)\\]`, 'm'));
  if (match === null) throw new Error(`no ${name} literal in the contract`);
  return [...match[1].matchAll(/"([^"]+)"/g)].map((item) => item[1]);
}

describe('the TypeScript lists equal the Python contract', () => {
  it('runner states', () => {
    expect([...RUNNER_STATES]).toEqual(literal(contractSource, 'RunnerState'));
  });
  it('public event kinds', () => {
    expect([...EVENT_TYPES]).toEqual(literal(contractSource, 'EventType'));
  });
});
