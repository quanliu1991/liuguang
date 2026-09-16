import { useCallback, useRef } from 'react';
import {
  AGENT_PANEL_MAX_WIDTH_RATIO,
  clampAgentPanelWidth,
  useAgentPanelStore,
} from '../../stores/agentPanelStore';

type PanelResizeHandleProps = {
  side?: 'left' | 'right';
};

export default function PanelResizeHandle({ side = 'left' }: PanelResizeHandleProps) {
  const setPanelWidth = useAgentPanelStore((state) => state.setPanelWidth);
  const setPanelResizing = useAgentPanelStore((state) => state.setPanelResizing);
  const draggingRef = useRef(false);

  const onPointerDown = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      event.preventDefault();
      draggingRef.current = true;
      setPanelResizing(true);
      event.currentTarget.setPointerCapture(event.pointerId);

      const startX = event.clientX;
      const startWidth = useAgentPanelStore.getState().panelWidth;
      document.body.style.cursor = 'col-resize';
      document.body.style.userSelect = 'none';

      const onPointerMove = (moveEvent: PointerEvent) => {
        if (!draggingRef.current) return;
        const delta = side === 'left' ? startX - moveEvent.clientX : moveEvent.clientX - startX;
        const maxWidth = window.innerWidth * AGENT_PANEL_MAX_WIDTH_RATIO;
        setPanelWidth(clampAgentPanelWidth(startWidth + delta, maxWidth));
      };

      const onPointerUp = () => {
        draggingRef.current = false;
        setPanelResizing(false);
        document.body.style.cursor = '';
        document.body.style.userSelect = '';
        window.removeEventListener('pointermove', onPointerMove);
        window.removeEventListener('pointerup', onPointerUp);
      };

      window.addEventListener('pointermove', onPointerMove);
      window.addEventListener('pointerup', onPointerUp);
    },
    [setPanelResizing, setPanelWidth, side],
  );

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label="调整智能体面板宽度"
      onPointerDown={onPointerDown}
      className={`group absolute top-0 z-10 h-full w-2 cursor-col-resize touch-none ${
        side === 'left' ? '-left-1' : '-right-1'
      }`}
    >
      <div className="absolute inset-y-0 left-1/2 w-px -translate-x-1/2 bg-transparent transition-colors group-hover:bg-primary/40 group-active:bg-primary/60" />
    </div>
  );
}
