import { describe, expect, it } from 'vitest';
import { pickFreeGpuIds } from './pickFreeGpuIds';

describe('pickFreeGpuIds', () => {
  it('skips occupied card 0 and picks the next free cards', () => {
    const gpus = [
      { gpu: 0, free: false },
      { gpu: 1, free: true },
      { gpu: 2, free: true },
    ];
    expect(pickFreeGpuIds(gpus, 2)).toEqual([1, 2]);
  });

  it('returns empty when not enough free cards', () => {
    expect(pickFreeGpuIds([{ gpu: 0, free: false }], 1)).toEqual([]);
  });
});
