import { useState } from 'react';
import type { CommandPreview, MountCheck } from '../api';
import { copyToClipboard } from '../utils/clipboard';

const KIND_LABEL: Record<MountCheck['kind'], string> = {
  model: '模型目录',
  key_dir: 'key 目录',
  extra: '额外挂载',
};

/** 启动命令 + 挂载文件存在性检查卡片。标准部署预览 / 方案矩阵详情共用。 */
export default function CommandPreviewCard({
  preview,
  loading,
}: {
  preview: CommandPreview | null;
  loading?: boolean;
}) {
  const [showYaml, setShowYaml] = useState(false);

  if (loading) {
    return (
      <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4 text-sm text-slate-400">
        正在生成启动命令并检查挂载文件…
      </div>
    );
  }
  if (!preview) return null;

  const missing = (preview.mounts || []).filter((m) => !m.exists);
  const warnings = preview.warnings || [];

  return (
    <div className="space-y-3">
      {/* 挂载检查 */}
      {(preview.mounts || []).length > 0 && (
        <div className="rounded-lg border border-slate-700 bg-slate-800/50 p-4">
          <div className="mb-2 flex items-center justify-between">
            <span className="text-sm font-medium text-slate-200">挂载文件检查</span>
            {missing.length === 0 ? (
              <span className="rounded bg-emerald-500/15 px-2 py-0.5 text-xs text-emerald-400">
                全部存在
              </span>
            ) : (
              <span className="rounded bg-amber-500/15 px-2 py-0.5 text-xs text-amber-400">
                {missing.length} 项缺失
              </span>
            )}
          </div>
          <ul className="space-y-1.5">
            {preview.mounts!.map((m, i) => (
              <li key={i} className="flex items-start gap-2 text-xs">
                <span className={m.exists ? 'text-emerald-400' : 'text-amber-400'}>
                  {m.exists ? '✓' : '✗'}
                </span>
                <span className="text-slate-400">[{KIND_LABEL[m.kind] || m.kind}]</span>
                <span className="flex-1 font-mono text-slate-300 break-all">
                  {m.source} → {m.target}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* 警告 */}
      {warnings.length > 0 && (
        <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-4">
          <div className="mb-1.5 text-sm font-medium text-amber-300">注意事项</div>
          <ul className="space-y-1">
            {warnings.map((w, i) => (
              <li key={i} className="text-xs leading-relaxed text-amber-200/90">
                • {w}
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* docker run 命令 */}
      {preview.docker_run && (
        <div className="rounded-lg border border-slate-700 bg-slate-900 p-4">
          <div className="mb-2 flex items-center justify-between">
            <span className="text-sm font-medium text-slate-200">启动命令</span>
            <div className="flex items-center gap-2">
              {preview.gpu_mode && (
                <span className="rounded bg-slate-700 px-2 py-0.5 text-xs text-slate-300">
                  GPU 注入: --{preview.gpu_mode}
                </span>
              )}
              <button
                onClick={() => {
                  // 内网 HTTP 下 navigator.clipboard 不存在，需降级方案
                  void copyToClipboard(preview.docker_run);
                }}
                className="rounded bg-slate-700 px-2 py-0.5 text-xs text-slate-300 hover:bg-slate-600"
              >
                复制
              </button>
            </div>
          </div>
          <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all font-mono text-xs leading-relaxed text-emerald-300">
            {preview.docker_run}
          </pre>
          <button
            onClick={() => setShowYaml(!showYaml)}
            className="mt-2 text-xs text-slate-400 hover:text-slate-200"
          >
            {showYaml ? '收起 YAML' : '展开部署 YAML'}
          </button>
          {showYaml && preview.yaml_content && (
            <pre className="mt-2 max-h-72 overflow-auto whitespace-pre-wrap break-all rounded bg-slate-800/80 p-3 font-mono text-xs leading-relaxed text-slate-300">
              {preview.yaml_content}
            </pre>
          )}
        </div>
      )}

      {preview.error && (
        <div className="rounded-lg border border-red-500/40 bg-red-500/10 p-3 text-xs text-red-300">
          {preview.error}
        </div>
      )}
    </div>
  );
}
