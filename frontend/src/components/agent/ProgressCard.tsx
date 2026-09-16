import { Progress } from 'antd';

export default function ProgressCard({
  percent,
  message,
  status,
}: {
  percent?: number;
  message?: string;
  status?: string;
}) {
  return (
    <div className="rounded-2xl border border-border bg-white p-4">
      <div className="mb-2 text-sm font-medium text-text-primary">部署进度</div>
      <Progress percent={percent ?? 0} status={status === 'failed' ? 'exception' : 'active'} />
      <div className="mt-2 text-xs text-text-secondary">{message || status || '进行中'}</div>
    </div>
  );
}
