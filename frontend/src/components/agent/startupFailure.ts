export function splitStartupFailure(message: string): { advice: string; log: string } | null {
  const marker = '问题日志:';
  const index = message.indexOf(marker);
  if (index < 0 || !message.includes('修改建议:')) return null;
  const advice = message.slice(0, index).replace(/^修改建议:\s*/, '').trim();
  const log = message.slice(index + marker.length).trim();
  if (!advice) return null;
  return { advice, log };
}
