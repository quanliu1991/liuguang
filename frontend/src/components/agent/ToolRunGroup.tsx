import { useState } from 'react';
import { ChevronRight } from 'lucide-react';
import type { ToolRun } from './groupToolRuns';

export default function ToolRunGroup({ runs }: { runs: ToolRun[] }) {
  const [open, setOpen] = useState(false);
  const [openKey, setOpenKey] = useState<string | null>(null);
  const label = runs.length === 1 ? runs[0].toolName : `调用了 ${runs.length} 个工具`;

  return (
    <div className="text-xs text-text-muted">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
        className="inline-flex items-center gap-1 py-0.5 text-left hover:text-text-secondary"
      >
        <ChevronRight
          size={12}
          className={`shrink-0 transition-transform ${open ? 'rotate-90' : ''}`}
        />
        <span>{label}</span>
      </button>
      {open && runs.length === 1 && (
        <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap text-text-secondary">
          {runs[0].done ? JSON.stringify(runs[0].result, null, 2) : '进行中'}
        </pre>
      )}
      {open && runs.length > 1 && (
        <div className="mt-1 ml-4 flex flex-col">
          {runs.map((run) => {
            const expanded = openKey === run.key;
            return (
              <div key={run.key}>
                <button
                  type="button"
                  aria-expanded={expanded}
                  onClick={() => setOpenKey((current) => (current === run.key ? null : run.key))}
                  className="inline-flex items-center gap-1 py-0.5 text-left hover:text-text-secondary"
                >
                  <ChevronRight
                    size={12}
                    className={`shrink-0 transition-transform ${expanded ? 'rotate-90' : ''}`}
                  />
                  <span>{run.toolName}{run.done ? '' : ' · 进行中'}</span>
                </button>
                {expanded && (
                  <pre className="mb-1 max-h-48 overflow-auto whitespace-pre-wrap text-text-secondary">
                    {run.done ? JSON.stringify(run.result, null, 2) : '进行中'}
                  </pre>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
