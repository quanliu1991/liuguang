import { describe, expect, it } from 'vitest';
import { splitStartupFailure } from './startupFailure';

describe('splitStartupFailure', () => {
  it('separates the advice from the problem log', () => {
    const parsed = splitStartupFailure(
      '修改建议:\n当前端口是 42002。请换一个端口后重新部署。\n\n问题日志:\nOSError: [Errno 98] Address already in use',
    );
    expect(parsed?.advice).toContain('换一个端口');
    expect(parsed?.log).toContain('Address already in use');
  });

  it('leaves ordinary failures unchanged', () => {
    expect(splitStartupFailure('das-start 执行失败')).toBeNull();
  });
});
