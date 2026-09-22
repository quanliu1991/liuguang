import { Progress } from 'antd';

function barStatus(status?: string): 'exception' | 'success' | 'active' {
  if (status === 'failed') return 'exception';
  if (status === 'done') return 'success';
  return 'active';
}

function progressText(message?: string, status?: string): string {
  if (message) return message;
  if (status === 'done') return '部署完成';
  if (status === 'failed') return '部署失败';
  return '部署进行中';
}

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
      <Progress percent={percent ?? 0} status={barStatus(status)} />
      <div className="mt-2 text-xs text-text-secondary">{progressText(message, status)}</div>
    </div>
  );
}
