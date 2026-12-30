export type GpuFreeInfo = {
  gpu: number;
  free: boolean;
};

/** 从 GPU 状态里挑前 N 张空闲卡；不够则返回空数组。 */
export function pickFreeGpuIds(gpus: GpuFreeInfo[], count: number): number[] {
  const free = gpus.filter((g) => g.free).map((g) => g.gpu);
  if (free.length < count) return [];
  return free.slice(0, count);
}
