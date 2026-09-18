import { afterEach, describe, expect, it, vi } from 'vitest';
import { isInteractiveTarget } from './rowClick';

// vitest 跑在 node 环境（无 DOM）：通过 stub 全局 Element 驱动真实分支。
// FakeEl.closest 模拟浏览器 closest：matched 表示自身/祖先是否命中交互控件选择器。
class FakeEl {
  constructor(public matched: Element | null) {}
  closest(): Element | null {
    return this.matched;
  }
}

describe('isInteractiveTarget', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('returns true when closest hits an interactive control', () => {
    vi.stubGlobal('Element', FakeEl);
    const buttonLike = new FakeEl({} as Element);
    expect(isInteractiveTarget(buttonLike as unknown as EventTarget)).toBe(true);
  });

  it('returns false when closest misses (plain cell click)', () => {
    vi.stubGlobal('Element', FakeEl);
    const cellLike = new FakeEl(null);
    expect(isInteractiveTarget(cellLike as unknown as EventTarget)).toBe(false);
  });

  it('returns false for null or non-Element targets', () => {
    expect(isInteractiveTarget(null)).toBe(false);
    expect(isInteractiveTarget({} as EventTarget)).toBe(false);
  });
});
