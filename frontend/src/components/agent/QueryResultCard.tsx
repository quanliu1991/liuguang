import { Tag } from 'antd';

export default function QueryResultCard({
  toolName,
  result,
}: {
  toolName: string;
  result: unknown;
}) {
  return (
    <div className="rounded-2xl border border-border bg-white/80 p-3">
      <div className="mb-2 flex items-center gap-2">
        <Tag color="blue">{toolName}</Tag>
        <span className="text-xs text-text-secondary">查询结果</span>
      </div>
      <pre className="max-h-48 overflow-auto text-xs text-text-secondary">
        {JSON.stringify(result, null, 2)}
      </pre>
    </div>
  );
}
