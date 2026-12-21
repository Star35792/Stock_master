import { computed, ref } from "vue";
import type { BacktestRunSnapshot } from "../types";

export type BacktestRunListItem = BacktestRunSnapshot & {
  data_version: string;
  code_version: string;
  parameters: Record<string, unknown>;
  sharpe_ratio: string | null;
  performance_status: "analyzed" | "derived" | "missing_equity" | "invalid_equity" | "not_applicable";
  performance_code_version: string | null;
};

const emptyFilters = () => ({
  strategy_name: "", status: "", validation_mode: "", data_version: "",
  start_date: "", end_date: "",
});
type RunFilters = ReturnType<typeof emptyFilters>;
type ListRequest = { filters: RunFilters; offset: number };
export type ListReturn = ListRequest & { runId: number; fromPreview: boolean };
export const PAGE_SIZE = 20;

export function createBacktestRunList(initial?: ListReturn) {
  const runPage = ref<BacktestRunListItem[]>([]);
  const runTotal = ref(0);
  const runOffset = ref(0);
  const runError = ref("");
  const runLoading = ref(false);
  const loaded = ref(false);
  const draftFilters = ref<RunFilters>({ ...(initial?.filters ?? emptyFilters()) });
  const activeFilters = ref<RunFilters>(emptyFilters());
  const filterError = ref("");
  const failed = ref<ListRequest>();
  const filtersChanged = computed(() => Object.entries(draftFilters.value)
    .some(([key, value]) => value.trim() !== activeFilters.value[key as keyof RunFilters]));
  const hasFilters = computed(() => Object.values(activeFilters.value).some(Boolean));
  let request: AbortController | undefined;

  async function loadRuns(offset = 0, filters = activeFilters.value): Promise<boolean> {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    runLoading.value = true;
    runError.value = "";
    try {
      const query = new URLSearchParams({ limit: String(PAGE_SIZE), offset: String(offset) });
      for (const [key, value] of Object.entries(filters)) {
        if (value) query.set(key, value);
      }
      const response = await fetch(`/api/v1/backtests/runs?${query}`, { signal: controller.signal });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const page = await response.json() as { items: BacktestRunListItem[]; total: number };
      if (controller.signal.aborted) return false;
      if (offset && offset >= page.total && !page.items.length) {
        return loadRuns(Math.floor(Math.max(0, page.total - 1) / PAGE_SIZE) * PAGE_SIZE, filters);
      }
      // Results, applied filters and pagination describe the same successful request.
      runPage.value = page.items;
      runTotal.value = page.total;
      runOffset.value = offset;
      activeFilters.value = { ...filters };
      failed.value = undefined;
      loaded.value = true;
      return true;
    } catch (cause) {
      if (controller.signal.aborted) return false;
      failed.value = { offset, filters: { ...filters } };
      const reason = cause instanceof Error ? cause.message : "网络异常";
      runError.value = `历史运行读取失败（${reason}）。${loaded.value ? "仍显示上次成功读取的结果。" : "暂无历史运行可显示。"}`;
      return false;
    } finally {
      if (!controller.signal.aborted) runLoading.value = false;
    }
  }

  function applyFilters() {
    const filters = draftFilters.value;
    if (filters.start_date && filters.end_date && filters.start_date > filters.end_date) {
      filterError.value = "起始日不能晚于结束日。";
      return;
    }
    filterError.value = "";
    return loadRuns(0, {
      ...filters, strategy_name: filters.strategy_name.trim(), data_version: filters.data_version.trim(),
    });
  }
  function clearFilters() {
    draftFilters.value = emptyFilters();
    return applyFilters();
  }
  function retryRuns() {
    const last = failed.value;
    return last ? loadRuns(last.offset, last.filters) : loadRuns(runOffset.value);
  }
  function restoreList() {
    return loadRuns(initial?.offset ?? 0, initial?.filters);
  }
  function listReturn(runId: number, fromPreview: boolean): ListReturn {
    return { runId, fromPreview, offset: runOffset.value, filters: { ...activeFilters.value } };
  }
  return {
    runPage, runTotal, runOffset, runError, runLoading, loaded, draftFilters, activeFilters,
    filterError, filtersChanged, hasFilters, loadRuns, applyFilters, clearFilters, retryRuns,
    restoreList, listReturn, cancelList: () => request?.abort(),
  };
}
