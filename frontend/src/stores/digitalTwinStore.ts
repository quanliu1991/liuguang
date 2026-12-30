import { create } from 'zustand';
import type { DigitalTwinData, ResourceSummary, FragmentAlert, ScheduleSuggestion } from '../types';

interface DigitalTwinState {
  twinData: DigitalTwinData | null;
  summary: ResourceSummary | null;
  selectedServerIndex: number | null;
  selectedGpuIndex: number | null;
  // 选中项的稳定锚定键：10s 轮询刷新后 servers/gpus 数组顺序可能变化，
  // 仅存数组下标会让选中态错位指向另一台服务器/另一张卡。
  // server 锚定 server_id（缺省用 name），gpu 锚定物理 index。
  selectedServerKey: number | string | null;
  selectedGpuKey: number | null;
  selectedService: { service_name: string; model: string } | null;
  fragmentAlerts: FragmentAlert[];
  scheduleSuggestions: ScheduleSuggestion[];
  loading: boolean;
  showFragmentPanel: boolean;
  showSuggestionsPanel: boolean;
  hoveredServerIndex: number | null;
  hoveredGpuInfo: { serverIdx: number; gpuIdx: number } | null;
  setTwinData: (data: DigitalTwinData) => void;
  setSummary: (summary: ResourceSummary) => void;
  setSelectedServer: (index: number | null) => void;
  setSelectedGpu: (index: number | null) => void;
  setSelectedService: (service: { service_name: string; model: string } | null) => void;
  setLoading: (loading: boolean) => void;
  setShowFragmentPanel: (show: boolean) => void;
  setShowSuggestionsPanel: (show: boolean) => void;
  setHoveredServer: (index: number | null) => void;
  setHoveredGpu: (info: { serverIdx: number; gpuIdx: number } | null) => void;
}

export const useDigitalTwinStore = create<DigitalTwinState>((set) => ({
  twinData: null,
  summary: null,
  selectedServerIndex: null,
  selectedGpuIndex: null,
  selectedServerKey: null,
  selectedGpuKey: null,
  selectedService: null,
  fragmentAlerts: [],
  scheduleSuggestions: [],
  loading: true,
  showFragmentPanel: false,
  showSuggestionsPanel: false,
  hoveredServerIndex: null,
  hoveredGpuInfo: null,
  // 刷新数据时按锚定键重定位选中项：锚失效（服务器被删）则清空选中，
  // GPU 锚失效同样清空。悬停态是瞬态的，保持下标即可。
  setTwinData: (data) => set((s) => {
    let serverIndex: number | null = null;
    if (s.selectedServerKey !== null) {
      serverIndex = data.servers.findIndex(
        (srv) => (srv.server_id ?? srv.name) === s.selectedServerKey,
      );
      if (serverIndex < 0) serverIndex = null;
    }
    let gpuIndex: number | null = null;
    if (serverIndex !== null && s.selectedGpuKey !== null) {
      const gpus = data.servers[serverIndex].gpus;
      const found = gpus.findIndex((g) => g.index === s.selectedGpuKey);
      gpuIndex = found >= 0 ? found : null;
    }
    return {
      twinData: data,
      selectedServerIndex: serverIndex,
      selectedGpuIndex: serverIndex === null ? null : gpuIndex,
      selectedService: serverIndex === null ? null : s.selectedService,
    };
  }),
  setSummary: (summary) => set({ summary }),
  setSelectedServer: (index) => set((s) => {
    if (index === null) {
      return { selectedServerIndex: null, selectedServerKey: null, selectedGpuIndex: null, selectedGpuKey: null, selectedService: null };
    }
    const srv = s.twinData?.servers[index];
    return {
      selectedServerIndex: index,
      selectedServerKey: srv ? (srv.server_id ?? srv.name) : null,
      selectedGpuIndex: null,
      selectedGpuKey: null,
      selectedService: null,
    };
  }),
  setSelectedGpu: (index) => set((s) => {
    if (index === null) {
      return { selectedGpuIndex: null, selectedGpuKey: null, selectedService: null };
    }
    const gpu = s.selectedServerIndex !== null ? s.twinData?.servers[s.selectedServerIndex]?.gpus[index] : undefined;
    return {
      selectedGpuIndex: index,
      selectedGpuKey: gpu ? gpu.index : null,
      selectedService: null,
    };
  }),
  setSelectedService: (service) => set({ selectedService: service }),
  setLoading: (loading) => set({ loading }),
  setShowFragmentPanel: (show) => set({ showFragmentPanel: show, showSuggestionsPanel: false }),
  setShowSuggestionsPanel: (show) => set({ showSuggestionsPanel: show, showFragmentPanel: false }),
  setHoveredServer: (index) => set({ hoveredServerIndex: index }),
  setHoveredGpu: (info) => set({ hoveredGpuInfo: info }),
}));
