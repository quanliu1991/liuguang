import { Progress } from 'antd';
import { splitStartupFailure } from './startupFailure';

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

function FailureText({ message, failed }: { message: string; failed: boolean }) {
  const failure = failed ? splitStartupFailure(message) : null;
  if (!failure) {
    return <div className="mt-2 whitespace-pre-wrap text-xs text-text-secondary">{message}</div>;
  }
  return (
    <div className="mt-2">
      <div className="whitespace-pre-wrap text-sm text-red-500">{failure.advice}</div>
      {failure.log && (
        <pre
          className="mt-2 max-h-40 overflow-auto whitespace-pre-wrap rounded-xl p-3 text-xs"
          style={{ background: 'var(--bg)', color: 'var(--text-secondary)' }}
        >
          {failure.log}
        </pre>
      )}
    </div>
  );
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
    <div className="rounded-2xl border border-border bg-bg-card p-4">
      <div className="mb-2 text-sm font-medium text-text-primary">部署进度</div>
      <Progress percent={percent ?? 0} status={barStatus(status)} />
      <FailureText message={progressText(message, status)} failed={status === 'failed'} />
    </div>
  );
}
