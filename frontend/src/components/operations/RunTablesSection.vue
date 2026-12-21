<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { BarChart3, ChevronDown, GitCompareArrows, LineChart, SlidersHorizontal, X } from "@lucide/vue";
import RunPagination from "./RunPagination.vue";
import { onBeforeRouteLeave, useRoute, useRouter } from "vue-router";
import { createBacktestRunList, PAGE_SIZE, type BacktestRunListItem, type ListReturn } from "../../composables/backtestRunList";
import { stockBoardScopeText } from "../../factorSelectionApi";
import SensitivityPanel from "../../pages/components/SensitivityPanel.vue";

import type { BacktestRunSnapshot, OperationsOverview } from "../../types";
import { formatDate, formatDateTime, formatNumber, formatPercent, statusClass, statusLabel, strategyLabel } from "./formatters";
import { curvePolyline, normalizeEquity, sameEquityDates, type EquityObservation, type NormalizedEquity } from "./comparisonCurve";

const props = defineProps<{
  factors?: OperationsOverview["factors"];
  demo?: boolean;
}>();
const route = useRoute();
const router = useRouter();

type SelectedRun = { id: number; name: string; status: string };
type ComparisonPreviewItem = {
  run_id: number; name: string; strategy_name: string; start_date: string; end_date: string;
  data_version: string; run_code_version: string; initial_cash: string; validation_mode: string | null;
  fee_model_version: string | null; fee_parameters: Record<string, unknown>; adjust_type: string | null;
  strategy_contract: Record<string, unknown>; strategy_differences: string[];
  metric_source: "persisted" | "derived" | "missing_equity" | "invalid_equity";
  metric_code_version: string | null; total_return: string | null; annualized_return: string | null;
  maximum_drawdown: string | null; sharpe_ratio: string | null; turnover_rate: string | null;
  total_commission: string | null;
  delta_status: "baseline" | "available" | "unavailable"; delta_reasons: string[];
  total_return_delta: string | null; maximum_drawdown_delta: string | null;
  sharpe_ratio_delta: string | null;
};
type ComparisonCurve = NormalizedEquity & { runId: number; name: string; color: string };
type EquityPage = { items: Array<EquityObservation & { run_id: number }>; total: number };
const MAX_CURVE_EQUITY_ROWS = 10_000;
const CURVE_COLORS = ["#1d4ed8", "#b45309"];

const initial = route.meta?.runList as ListReturn | undefined;
const {
  runPage, runTotal, runOffset, runError, runLoading, loaded, draftFilters, activeFilters,
  filterError, filtersChanged, hasFilters, loadRuns, applyFilters, clearFilters,
  restoreList, retryRuns, listReturn, cancelList,
} = createBacktestRunList(initial);
defineExpose({ runLoading, refreshRuns });
const filtersOpen = ref(!!(initial?.filters.start_date || initial?.filters.end_date || initial?.filters.data_version));
const selectionOpen = ref(false);
const listHeading = ref<HTMLElement>();
const listError = ref<HTMLElement>();
const preview = ref<HTMLElement>();
const list = ref<HTMLElement>();
const pageNumber = computed(() => Math.floor(runOffset.value / PAGE_SIZE) + 1);
const pageCount = computed(() => Math.ceil(runTotal.value / PAGE_SIZE));
const selectedRuns = ref<SelectedRun[]>([]);
const comparison = ref<ComparisonPreviewItem[]>([]);
const comparisonError = ref("");
const restoreFailed = ref(false);
const comparisonLoading = ref(false);
const comparisonCurves = ref<ComparisonCurve[]>([]);
const curveNotes = ref<string[]>([]);
const curveLoading = ref(false);
const curveMode = ref<"return" | "drawdown">("return");
const curveCandidateId = ref<number | null>(null);
let comparisonRevision = 0;
let curveRequestRevision = 0;
let curveController: AbortController | null = null;
const curveCache = new Map<number, NormalizedEquity>();
let routeWriteQueue: Promise<void> = Promise.resolve();
let externalRouteRevision = 0;
let routeWriteInProgress = false;
let pendingRouteWrite: string | undefined;
const preserveLinkedRuns = ref(true);

function selectedIds(): number[] { return selectedRuns.value.map(run => run.id); }
function linkedDetailQuery() {
  const runs = selectedRuns.value.length ? selectedIds().join(",")
    : preserveLinkedRuns.value ? route.query?.runs : undefined;
  return { ...route.query, runs };
}
function writeSelectionToRoute() {
  preserveLinkedRuns.value = false;
  const ids = selectedIds().join(",");
  if (!ids) selectionOpen.value = false;
  const routeRevision = externalRouteRevision;
  routeWriteQueue = routeWriteQueue.then(async () => {
    if (routeRevision !== externalRouteRevision || ids !== selectedIds().join(",") || (route.path && route.path !== "/backtests")) return;
    if (route.query?.runs === ids || (!ids && !route.query?.runs)) return;
    routeWriteInProgress = true;
    pendingRouteWrite = ids || undefined;
    try { await router.replace({ query: { ...route.query, runs: pendingRouteWrite } }); }
    finally { routeWriteInProgress = false; pendingRouteWrite = undefined; }
  }).catch(() => {
    if (selectedIds().join(",") === ids) comparisonError.value = "比较链接未能保存到地址栏。";
  });
}
function resetComparison() {
  restoreFailed.value = false;
  comparisonRevision++;
  curveRequestRevision++;
  curveController?.abort();
  curveController = null;
  curveCache.clear();
  comparison.value = [];
  comparisonError.value = "";
  comparisonLoading.value = false;
  comparisonCurves.value = [];
  curveNotes.value = [];
  curveLoading.value = false;
  curveMode.value = "return";
  curveCandidateId.value = null;
}
function isSelected(runId: number): boolean { return selectedRuns.value.some(run => run.id === runId); }
function toggleSelection(run: SelectedRun) {
  if (!isSelected(run.id) && (run.status !== "success" || selectedRuns.value.length >= 20)) return;
  selectedRuns.value = isSelected(run.id)
    ? selectedRuns.value.filter(item => item.id !== run.id)
    : [...selectedRuns.value, { id: run.id, name: run.name, status: run.status }];
  resetComparison();
  writeSelectionToRoute();
}
function clearSelection() {
  selectionOpen.value = false;
  selectedRuns.value = [];
  resetComparison();
  writeSelectionToRoute();
}
function setBaseline(runId: number) {
  const baseline = selectedRuns.value.find(run => run.id === runId);
  if (!baseline || selectedRuns.value[0]?.id === runId) return;
  selectedRuns.value = [baseline, ...selectedRuns.value.filter(run => run.id !== runId)];
  resetComparison();
  writeSelectionToRoute();
}
async function readComparison(runIds: number[]): Promise<ComparisonPreviewItem[]> {
    const response = await fetch("/api/v1/backtests/runs/compare-preview", {
      method: "POST", headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ run_ids: runIds }),
    });
    if (!response.ok) {
      const body = await response.json().catch(() => null) as { detail?: string } | null;
      throw new Error(body?.detail || `HTTP ${response.status}`);
    }
    const result = await response.json() as ComparisonPreviewItem[];
    if (!Array.isArray(result) || result.length !== runIds.length
      || result.some((item, index) => item.run_id !== runIds[index])) {
      throw new Error("比较响应与所选运行不一致");
    }
    return result;
}
async function readEquityRows(runId: number, signal: AbortSignal): Promise<EquityObservation[]> {
  const rows: EquityObservation[] = [];
  let total: number | null = null;
  while (total === null || rows.length < total) {
    if (signal.aborted) throw new Error("净值读取已取消");
    const response = await fetch(`/api/v1/backtests/runs/${runId}/equity?limit=5000&offset=${rows.length}`, {
      headers: { Accept: "application/json" }, signal,
    });
    if (!response.ok) throw new Error(`净值读取失败（HTTP ${response.status}）`);
    const page = await response.json() as EquityPage;
    if (!Number.isSafeInteger(page.total) || page.total < 0 || !Array.isArray(page.items)
      || page.items.length > 5000 || page.items.some(row => row.run_id !== runId)
      || (total !== null && page.total !== total)) throw new Error("净值分页响应无效");
    total = page.total;
    if (total > MAX_CURVE_EQUITY_ROWS) throw new Error(`净值超过 ${MAX_CURVE_EQUITY_ROWS} 日展示上限`);
    if (!page.items.length && rows.length < total) throw new Error("净值分页缺失");
    rows.push(...page.items);
    if (rows.length > total) throw new Error("净值分页行数不一致");
  }
  return rows;
}
async function loadComparisonCurves(items: ComparisonPreviewItem[], revision: number) {
  const requestRevision = ++curveRequestRevision;
  curveController?.abort();
  const controller = new AbortController();
  curveController = controller;
  comparisonCurves.value = [];
  curveNotes.value = [];
  curveLoading.value = false;
  const candidate = items.slice(1).find(item => item.run_id === curveCandidateId.value);
  if (!candidate || candidate.delta_status !== "available") {
    curveNotes.value = [candidate
      ? `#${candidate.run_id}：${deltaStatusText(candidate)}，不能绘制同口径曲线。`
      : "请选择一项候选运行。"];
    curveController = null;
    return;
  }
  const pair = [items[0], candidate];
  curveLoading.value = true;
  const results = await Promise.all(pair.map(async item => {
    const cached = curveCache.get(item.run_id);
    if (cached) return cached;
    try {
      const rows = await readEquityRows(item.run_id, controller.signal);
      const normalized = normalizeEquity(item.initial_cash, rows);
      if (!controller.signal.aborted) curveCache.set(item.run_id, normalized);
      return normalized;
    } catch (cause) {
      return cause instanceof Error ? cause : new Error("净值读取失败");
    }
  }));
  if (revision !== comparisonRevision || requestRevision !== curveRequestRevision || controller.signal.aborted) return;
  const notes: string[] = [];
  const baseline = results[0];
  if (baseline instanceof Error) {
    notes.push(`基准 #${pair[0].run_id}：${baseline.message}；未绘制比较曲线。`);
  } else {
    const curves: ComparisonCurve[] = [];
    pair.forEach((item, index) => {
      const result = results[index];
      if (result instanceof Error) {
        notes.push(`#${item.run_id}：${result.message}，未纳入曲线。`);
      } else if (!sameEquityDates(baseline.dates, result.dates)) {
        notes.push(`#${item.run_id}：净值日期与基准不一致，未纳入曲线。`);
      } else {
        curves.push({ ...result, runId: item.run_id, name: item.name, color: CURVE_COLORS[index] });
      }
    });
    comparisonCurves.value = curves.length >= 2 ? curves : [];
    if (curves.length < 2) notes.push("完整且同日对齐的曲线不足两条。");
  }
  curveNotes.value = notes;
  curveLoading.value = false;
  if (curveController === controller) curveController = null;
}
function selectCurveCandidate() {
  if (comparison.value.length > 1) void loadComparisonCurves(comparison.value, comparisonRevision);
}
function setComparison(items: ComparisonPreviewItem[], revision: number) {
  comparison.value = items;
  curveCache.clear();
  curveCandidateId.value = items.slice(1).find(item => item.delta_status === "available")?.run_id
    ?? items[1]?.run_id ?? null;
  void loadComparisonCurves(items, revision);
}
const curveGeometry = computed(() => {
  if (comparisonCurves.value.length < 2) return null;
  const key = curveMode.value === "return" ? "returns" : "drawdowns";
  let minimum = 0;
  let maximum = 0;
  for (const curve of comparisonCurves.value) {
    for (const value of [0, ...curve[key]]) {
      minimum = Math.min(minimum, value);
      maximum = Math.max(maximum, value);
    }
  }
  const flat = minimum === maximum;
  if (flat) { minimum -= 0.01; maximum += 0.01; }
  const labelValue = (value: number) => curveMode.value === "return" ? 100 + value * 100 : value * 100;
  let axisDigits = 1;
  while (axisDigits < 8 && labelValue(minimum).toFixed(axisDigits) === labelValue(maximum).toFixed(axisDigits)) axisDigits++;
  return {
    minimum, maximum, flat, axisDigits,
    zeroY: 208 - ((0 - minimum) / (maximum - minimum)) * 196,
    lines: comparisonCurves.value.map(curve => ({
      runId: curve.runId, color: curve.color,
      points: curvePolyline([0, ...curve[key]], minimum, maximum),
    })),
  };
});
const curveDateTicks = computed(() => {
  const dates = comparisonCurves.value[0]?.dates ?? [];
  if (!dates.length) return [];
  return [0, 0.25, 0.5, 0.75, 1].map(fraction => dates[Math.round((dates.length - 1) * fraction)]);
});
function curvePercent(value: number): string { return `${(value * 100).toFixed(1)}%`; }
function curveAxisText(value: number): string {
  const digits = curveGeometry.value?.axisDigits ?? 1;
  const number = (curveMode.value === "return" ? 100 + value * 100 : value * 100).toFixed(digits);
  return curveMode.value === "return" ? number : `${number}%`;
}
function curveWorstDrawdown(curve: ComparisonCurve): string {
  return curvePercent(curve.drawdowns.reduce((worst, value) => Math.min(worst, value), 0));
}
async function compareSelected() {
  if (selectedRuns.value.length < 2 || comparisonLoading.value) return;
  const revision = ++comparisonRevision;
  comparisonLoading.value = true;
  comparisonError.value = "";
  comparison.value = [];
  try {
    const result = await readComparison(selectedIds());
    if (revision === comparisonRevision) {
      setComparison(result, revision);
      await nextTick();
      if (revision === comparisonRevision) showPreview();
    }
  } catch (cause) {
    if (revision === comparisonRevision) comparisonError.value = `比较预览失败：${cause instanceof Error ? cause.message : "未知错误"}`;
  } finally { if (revision === comparisonRevision) comparisonLoading.value = false; }
}
function parseLinkedRunIds(raw: unknown): number[] {
  if (raw === undefined || raw === null || raw === "") return [];
  if (typeof raw !== "string") throw new Error("runs 参数只能出现一次");
  const parts = raw.split(",");
  if (parts.length > 20 || parts.some(part => !/^[1-9]\d*$/.test(part))) {
    throw new Error("运行编号须为 1–20 个正整数");
  }
  const ids = parts.map(Number);
  if (ids.some(id => !Number.isSafeInteger(id)) || new Set(ids).size !== ids.length) {
    throw new Error("运行编号无效或重复");
  }
  return ids;
}
async function restoreSelectionFromRoute() {
  preserveLinkedRuns.value = true;
  let ids: number[];
  try { ids = parseLinkedRunIds(route.query?.runs); }
  catch (cause) {
    selectedRuns.value = [];
    resetComparison();
    comparisonError.value = `比较链接无效：${cause instanceof Error ? cause.message : "未知错误"}`;
    return;
  }
  if (ids.length && ids.join(",") === selectedIds().join(",")) {
    comparisonRevision++;
    curveRequestRevision++;
    curveController?.abort();
    curveController = null;
    comparisonLoading.value = false;
    curveLoading.value = false;
    return;
  }
  resetComparison();
  selectedRuns.value = [];
  if (!ids.length) return;
  const revision = comparisonRevision;
  comparisonLoading.value = true;
  try {
    if (ids.length === 1) {
      const response = await fetch(`/api/v1/backtests/runs/${ids[0]}`, { headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error(`运行 #${ids[0]} 读取失败（HTTP ${response.status}）`);
      const run = await response.json() as SelectedRun;
      if (run.id !== ids[0] || run.status !== "success") throw new Error(`运行 #${ids[0]} 不可用于比较`);
      if (revision === comparisonRevision) selectedRuns.value = [{ id: run.id, name: run.name, status: run.status }];
    } else {
      const result = await readComparison(ids);
      if (revision === comparisonRevision) {
        selectedRuns.value = result.map(item => ({ id: item.run_id, name: item.name, status: "success" }));
        setComparison(result, revision);
      }
    }
  } catch (cause) {
    if (revision === comparisonRevision) {
      restoreFailed.value = true;
      comparisonError.value = `比较链接恢复失败：${cause instanceof Error ? cause.message : "未知错误"}`;
    }
  } finally { if (revision === comparisonRevision) comparisonLoading.value = false; }
}
async function refreshRuns() {
  await Promise.all([retryRuns(), restoreFailed.value && restoreSelectionFromRoute()]);
}
function metricSourceText(source: ComparisonPreviewItem["metric_source"]): string {
  return ({ persisted: "已保存", derived: "净值推导", missing_equity: "缺净值", invalid_equity: "净值无效" })[source];
}
const deltaReasonLabels: Record<string, string> = {
  baseline_metrics_unavailable: "基准指标缺失", candidate_metrics_unavailable: "本项指标缺失",
  start_date: "起始日不同", end_date: "结束日不同", data_version: "数据版本不同",
  validation_mode: "验证模式不同", run_code_version: "运行代码版本不同",
  adjust_type: "复权口径不同", fee_model_version: "费用模型不同",
  fee_parameters: "费用参数不同", initial_cash: "初始资金不同",
  validation_mode_missing: "验证模式未记录", adjust_type_missing: "复权口径未记录",
  fee_contract_missing: "费用合同不完整", metric_code_version: "指标代码版本不同或缺失",
  equity_dates_missing: "净值日期缺失", equity_dates_differ: "净值日期不同",
};
function deltaStatusText(item: ComparisonPreviewItem): string {
  if (item.delta_status === "baseline") return "基准";
  if (item.delta_status === "available") return "基础字段对齐，策略与输入差异见下；不可归因";
  return (item.delta_reasons ?? []).map(reason => deltaReasonLabels[reason] || reason).join("；") || "差值不可用";
}
function percentagePointDelta(value: string | null): string {
  return value === null ? "—" : `${new Intl.NumberFormat("zh-CN", { signDisplay: "always", maximumFractionDigits: 2 }).format(Number(value) * 100)} 个百分点`;
}
function sharpeDeltaText(item: ComparisonPreviewItem): string {
  if (item.delta_status !== "available") return "—";
  if (item.sharpe_ratio_delta === null) return "不可计算";
  return new Intl.NumberFormat("zh-CN", { signDisplay: "always", maximumFractionDigits: 3 }).format(Number(item.sharpe_ratio_delta));
}
const strategyFieldLabels: Record<string, string> = {
  strategy_name: "策略", factor_specs: "因子配置", top_n: "选股数量",
  signal_lag: "信号滞后", rebalance_rule: "调仓规则", rebalance_interval: "调仓间隔",
  portfolio_constraints: "组合约束", holding_period: "持有期", benchmark: "基准证券",
  allowed_security_types: "允许证券类型", allowed_boards: "交易板块",
  symbols: "运行证券池", coverage_ratio: "覆盖比例",
  weighting_mode: "权重模式", minimum_score_policy: "最低评分政策",
  minimum_score: "最低评分", invested_weight: "投资权重", selection_policy: "选参政策",
  lot_size: "交易手数", training_start_date: "训练起始日",
  training_end_date: "训练结束日", validation_window_id: "验证窗口",
  training_artifact_verified: "训练产物核验", training_artifact_id: "训练产物编号",
  strategy_input_sha256: "策略输入摘要", data_snapshot_sha256: "市场输入摘要",
};
function strategyFieldLabel(field: string): string { return strategyFieldLabels[field] || field; }
function strategyContractText(value: unknown, field?: string): string {
  if (field === "allowed_boards") return stockBoardScopeText(value);
  if (value === null || value === undefined) return "未记录";
  if (field === "factor_specs" && Array.isArray(value)) {
    return value.map(spec => {
      if (!spec || typeof spec !== "object") return JSON.stringify(spec);
      const factor = spec as Record<string, unknown>;
      const direction = factor.higher_is_better === true ? "越高越好"
        : factor.higher_is_better === false ? "越低越好" : "方向未记录";
      return `${String(factor.factor_name ?? "未记录因子")} (${String(factor.factor_version ?? "版本未记录")}) · 权重 ${String(factor.weight ?? "未记录")} · ${direction}`;
    }).join("\n");
  }
  if (field === "symbols" && Array.isArray(value)) return `共 ${value.length} 只`;
  if (field === "training_artifact_verified" && typeof value === "boolean") return value ? "已核验" : "未核验";
  return typeof value === "string" ? value : JSON.stringify(value);
}
function strategyDifferenceText(item: ComparisonPreviewItem): string {
  if (item.delta_status === "baseline") return "基准";
  return item.strategy_differences.length ? `${item.strategy_differences.length} 项字段不同` : "已记录预览字段无差异";
}
function symbolChangeSummary(baseline: unknown, candidate: unknown): string {
  if (!Array.isArray(baseline) || !Array.isArray(candidate)
    || ![...baseline, ...candidate].every(value => typeof value === "string")) {
    return "证券池列表未完整记录";
  }
  const before = new Set(baseline as string[]);
  const after = new Set(candidate as string[]);
  const added = [...after].filter(symbol => !before.has(symbol)).sort();
  const removed = [...before].filter(symbol => !after.has(symbol)).sort();
  const shared = [...before].filter(symbol => after.has(symbol)).length;
  const sample = (symbols: string[]) => symbols.length
    ? `（如 ${symbols.slice(0, 5).join("、")}${symbols.length > 5 ? " 等" : ""}）` : "";
  return `交集 ${shared} 只；新增 ${added.length} 只${sample(added)}；移除 ${removed.length} 只${sample(removed)}`;
}
function fullSymbolList(value: unknown): string {
  return Array.isArray(value) ? value.join("、") : "未记录";
}

function focusSection(target?: HTMLElement) {
  target?.focus({ preventScroll: true });
  target?.scrollIntoView({ block: "start", behavior: "instant" });
}
async function changePage(offset: number) {
  const ok = await loadRuns(offset);
  if (!ok && !runError.value) return;
  await nextTick();
  focusSection(ok ? listHeading.value : listError.value);
}
function showPreview() {
  focusSection(preview.value);
}
onBeforeRouteLeave(to => {
  if (to.name === "backtest-run") {
    to.meta.runList = listReturn(Number(to.params.runId), !!preview.value?.contains(document.activeElement));
  }
});
onMounted(async () => {
  const restoring = restoreSelectionFromRoute();
  const ok = await restoreList();
  if (!initial || !ok) return;
  if (initial.fromPreview) await restoring;
  await nextTick();
  if (initial.fromPreview && preview.value) return showPreview();
  const link = list.value?.querySelector<HTMLElement>(`[data-run-id="${initial.runId}"]`);
  if (link) {
    link.focus({ preventScroll: true });
    link.scrollIntoView({ block: "center", behavior: "instant" });
  } else {
    focusSection(listHeading.value);
  }
});
onBeforeUnmount(() => {
  cancelList();
  comparisonRevision++;
  curveRequestRevision++;
  curveController?.abort();
});
watch(() => route.query?.runs, runs => {
  if (routeWriteInProgress && runs === pendingRouteWrite) return;
  externalRouteRevision++;
  void restoreSelectionFromRoute();
}, { flush: "sync" });

function sharpeText(run: BacktestRunSnapshot | BacktestRunListItem): string {
  if (run.status !== "success") return "—";
  if (!("performance_status" in run)) return "待读取";
  if (run.performance_status === "missing_equity") return "缺净值";
  if (run.performance_status === "invalid_equity") return "净值无效";
  if (run.performance_status !== "analyzed" && run.performance_status !== "derived") return "—";
  return run.sharpe_ratio === null ? "不可计算" : Number(run.sharpe_ratio).toLocaleString("zh-CN", { maximumFractionDigits: 3 });
}
function sharpeTitle(run: BacktestRunSnapshot | BacktestRunListItem): string | undefined {
  if (!("performance_status" in run) || !run.performance_code_version) return undefined;
  return `${run.performance_status === "derived" ? "净值推导" : "已保存绩效"}；计算版本：${run.performance_code_version}`;
}
function validationModeLabel(value: unknown): string {
  if (value === "none") return "探索性（未验证）";
  if (value === "rolling") return "滚动窗口";
  if (value === "out_of_sample") return "样本外区间";
  return typeof value === "string" && value ? value : "未记录";
}
const filterSummary = computed(() => {
  const f = activeFilters.value;
  return [
    f.strategy_name, f.status && statusLabel(f.status),
    f.validation_mode && validationModeLabel(f.validation_mode), f.data_version,
    f.start_date && `起始日 ≥ ${f.start_date}`, f.end_date && `结束日 ≤ ${f.end_date}`,
  ].filter(Boolean).join(" · ") || "全部运行";
});
function runContractText(run: BacktestRunSnapshot | BacktestRunListItem, field: "validation_mode" | "fee_model_version" | "data_version"): string {
  if (field === "data_version") return "data_version" in run ? String(run.data_version) : "待读取";
  if (!("parameters" in run)) return "待读取";
  const value = run.parameters[field];
  if (field === "validation_mode") return validationModeLabel(value);
  return typeof value === "string" && value ? value : "未记录";
}
</script>

<template>
  <section id="backtests" class="dashboard-section">
    <section ref="list" class="run-browser" aria-labelledby="run-heading">
      <div class="run-heading">
        <h2 id="run-heading" ref="listHeading" tabindex="-1">
          <LineChart :size="20" aria-hidden="true" />回测结果
          <small v-if="loaded" aria-live="polite">{{ runTotal }} 条</small>
        </h2>
        <RunPagination :page="pageNumber" :pages="pageCount" :loading="runLoading" @change="changePage(($event - 1) * PAGE_SIZE)" />
      </div>
      <form class="backtest-filters" @submit.prevent="applyFilters">
        <label>策略标识（精确）<input v-model="draftFilters.strategy_name" type="text" maxlength="100" placeholder="例如 factor_selection" /></label>
        <label>状态<select v-model="draftFilters.status"><option value="">全部</option><option value="success">成功</option><option value="failed">失败</option><option value="running">运行中</option></select></label>
        <label>验证模式<select v-model="draftFilters.validation_mode"><option value="">全部</option><option value="none">探索性（未验证）</option><option value="rolling">滚动窗口</option><option value="out_of_sample">样本外区间</option></select></label>
        <div class="backtest-filter-actions">
          <button type="button" class="secondary-action" :aria-expanded="filtersOpen" aria-controls="more-filters" @click="filtersOpen = !filtersOpen">
            <SlidersHorizontal :size="15" />{{ filtersOpen ? "收起" : "更多筛选" }}
          </button>
          <button type="submit" class="primary-action" :disabled="runLoading">筛选运行</button>
          <button type="button" class="text-button" :disabled="runLoading" @click="clearFilters">清除筛选</button>
        </div>
        <div v-show="filtersOpen" id="more-filters">
          <label>数据版本（精确）<input v-model="draftFilters.data_version" type="text" maxlength="100" placeholder="全部版本" /></label>
          <label>起始日不早于<input v-model="draftFilters.start_date" type="date" /></label>
          <label>结束日不晚于<input v-model="draftFilters.end_date" type="date" /></label>
        </div>
      </form>
      <p v-if="loaded && (filtersChanged || hasFilters || runError)" class="applied" role="status">
        当前结果 · {{ filterSummary }} <strong v-if="filtersChanged && !runLoading">有修改未应用</strong>
      </p>
      <p v-if="filterError" role="alert" class="run-alert">{{ filterError }}</p>
      <p v-if="runError" ref="listError" role="alert" class="run-alert" tabindex="-1">
        {{ runError }} <button type="button" class="secondary-action" :disabled="runLoading" @click="retryRuns">重试读取</button>
      </p>
      <div v-if="loaded || selectedRuns.length || comparisonError || comparisonLoading" class="comparison-controls">
        <div class="compare-actions">
          <button v-if="selectedRuns.length" class="text-button" type="button" :aria-expanded="selectionOpen"
            aria-controls="selection-list" @click="selectionOpen = !selectionOpen">
            已选 {{ selectedRuns.length }} / 20 <ChevronDown :size="16" aria-hidden="true" />
          </button>
          <span v-if="selectedRuns.length" class="baseline">基准 #{{ selectedRuns[0]?.id }}</span>
          <span v-else-if="!comparisonLoading" class="compare-hint">勾选至少两条成功记录进行比较，选择可跨页保留</span>
          <button type="button" class="compare-submit" :disabled="selectedRuns.length < 2 || comparisonLoading"
            @click="comparison.length ? showPreview() : compareSelected()">
            <GitCompareArrows :size="16" />{{ comparisonLoading ? "比较中…" : comparison.length ? "查看比较" : "比较所选回测" }}
          </button>
          <button v-if="selectedRuns.length || route.query?.runs" type="button" class="text-button" aria-label="清空选择与链接" @click="clearSelection">清空</button>
        </div>
        <div v-show="selectionOpen && selectedRuns.length" id="selection-list" class="comparison-selection">
          <div v-for="(item, index) in selectedRuns" :key="item.id">
            <span>#{{ item.id }} {{ item.name }}</span>
            <strong v-if="index === 0">基准</strong>
            <button v-else type="button" class="text-button" :aria-label="`设回测 ${item.name} 为基准`" @click="setBaseline(item.id)">设为基准</button>
            <button type="button" class="text-button" :aria-label="`移除回测 ${item.name}`" @click="toggleSelection(item)"><X :size="16" /></button>
          </div>
        </div>
        <p v-if="comparisonError" role="alert" class="run-alert">
          {{ comparisonError }}
          <button v-if="restoreFailed" type="button" class="secondary-action" @click="restoreSelectionFromRoute">重试恢复比较</button>
        </p>
      </div>
      <p v-if="runLoading" role="status" class="run-loading">正在读取历史运行…</p>
      <table v-if="loaded && runPage.length" class="run-table" aria-label="回测运行" :aria-busy="runLoading">
        <thead>
          <tr>
            <th scope="col">比较</th>
            <th scope="col">回测名称 / 策略</th>
            <th scope="col">状态 / 验证模式</th>
            <th scope="col">回测区间</th>
            <th scope="col">数据版本 / 费用模型</th>
            <th scope="col" class="number">最终权益</th>
            <th scope="col" class="number">收益</th>
            <th scope="col" class="number">年化夏普</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="run in runPage" :key="run.id" :class="{ picked: isSelected(run.id) }">
            <td class="run-check">
              <label v-if="run.status === 'success'">
                <input type="checkbox" :aria-label="`选择回测 ${run.name}`" :checked="isSelected(run.id)"
                  :disabled="!isSelected(run.id) && selectedRuns.length >= 20" @change="toggleSelection(run)" />
              </label>
              <span v-else title="仅成功的回测可比较">—</span>
            </td>
            <td class="run-name">
              <RouterLink :data-run-id="run.id" :to="{ path: `/backtests/runs/${run.id}`, query: linkedDetailQuery() }">
                #{{ run.id }} {{ run.name }}
              </RouterLink>
              <small>{{ strategyLabel(run.strategy_name) }}<template v-if="strategyLabel(run.strategy_name) !== run.strategy_name"> · {{ run.strategy_name }}</template></small>
            </td>
            <td class="run-status">
              <span :class="statusClass(run.status)">{{ statusLabel(run.status) }}</span>
              <small>{{ runContractText(run, 'validation_mode') }}</small>
            </td>
            <td class="run-dates">{{ run.start_date }} <span>至 </span>{{ run.end_date }}</td>
            <td class="run-contract">
              {{ runContractText(run, 'data_version') }}
              <small>{{ runContractText(run, 'fee_model_version') }}</small>
            </td>
            <td class="number equity"><small>最终权益</small>{{ formatNumber(run.final_equity) }}</td>
            <td class="number performance"><small>收益</small>{{ formatPercent(run.total_return) }}</td>
            <td class="number sharpe" :title="sharpeTitle(run)"><small>年化夏普</small>{{ sharpeText(run) }}</td>
          </tr>
        </tbody>
      </table>
      <div v-else-if="loaded && !runLoading" class="empty-runs">
        <strong>{{ hasFilters ? "没有符合筛选条件的回测" : "暂无回测记录" }}</strong>
        <button v-if="hasFilters" type="button" class="text-button" @click="clearFilters">清除筛选，查看全部运行</button>
        <RouterLink v-else to="/factors">前往因子页创建回测</RouterLink>
      </div>
      <div v-if="loaded && runPage.length" class="run-footer">
        <span>第 {{ runOffset + 1 }}–{{ runOffset + runPage.length }} 条，共 {{ runTotal }} 条</span>
        <RunPagination :page="pageNumber" :pages="pageCount" :loading="runLoading" @change="changePage(($event - 1) * PAGE_SIZE)" />
      </div>
    </section>
    <p v-if="loaded && runPage.length" class="table-note">夏普按日净值收益、252 个交易日年化，无风险利率取 0。净值推导仅用于只读浏览，完整绩效可在详情生成。不同区间和研究合同的结果不可直接排名。</p>
    <section v-if="comparison.length" ref="preview" class="comparison-preview" tabindex="-1">
      <div class="run-heading">
        <h2>研究比较预览</h2>
        <button type="button" class="secondary-action" @click="focusSection(listHeading)">返回运行列表</button>
      </div>
      <p class="table-note">以 #{{ comparison[0]?.run_id }} 为基准。只有基础合同、指标代码版本和净值日期一致时才显示差值。请核对股票池、调仓、约束与训练区间。预览不构成收益归因、样本外认证或实盘资格。</p>
      <section class="comparison-curve" aria-label="回测净值走势比较">
        <h4>同日净值与回撤走势</h4>
        <label>对比运行
          <select v-model.number="curveCandidateId" @change="selectCurveCandidate">
            <option v-for="item in comparison.slice(1)" :key="item.run_id" :value="item.run_id">#{{ item.run_id }} {{ item.name }}{{ item.delta_status === 'available' ? '' : '（基础口径未对齐）' }}</option>
          </select>
        </label>
        <details class="table-note">
          <summary>曲线、差值与费用口径</summary>
          <p>基准与当前候选的净值逐日对齐后，各自以初始资金为 100，计入首日变化。回撤以初始资金为首个峰值。曲线为近似展示，指标以服务端数值为准。</p>
          <p>差值为本项减基准，收益和回撤用百分点，夏普用原值。显式费用不含计入成交价的滑点，净值已反映费用和滑点。</p>
        </details>
        <div class="comparison-curve-modes">
          <button type="button" :aria-pressed="curveMode === 'return'" @click="curveMode = 'return'">归一化净值</button>
          <button type="button" :aria-pressed="curveMode === 'drawdown'" @click="curveMode = 'drawdown'">回撤</button>
          <button v-if="curveNotes.length && comparison.some(item => item.run_id === curveCandidateId && item.delta_status === 'available')"
            type="button" :disabled="curveLoading" @click="selectCurveCandidate">重试读取曲线</button>
        </div>
        <p v-if="curveLoading" role="status">正在读取完整净值…</p>
        <figure v-if="curveGeometry" class="comparison-curve-figure">
          <div class="curve-chart">
            <div class="curve-scale">
              <span v-if="curveGeometry.flat">{{ curveMode === 'return' ? '100' : '0%' }}</span>
              <template v-else>
                <span>{{ curveAxisText(curveGeometry.maximum) }}</span>
                <span>{{ curveAxisText(curveGeometry.minimum) }}</span>
              </template>
            </div>
            <svg viewBox="45 0 745 220" preserveAspectRatio="none" role="img"
              :aria-label="`${curveMode === 'return' ? '归一化净值' : '回撤'}：基准 #${comparisonCurves[0]?.runId} 与候选 #${comparisonCurves[1]?.runId}`">
              <line x1="45" x2="790" :y1="curveGeometry.zeroY" :y2="curveGeometry.zeroY" stroke="#94a3b8" stroke-dasharray="4 4" />
              <polyline v-for="(line, index) in curveGeometry.lines" :key="line.runId" :points="line.points"
                fill="none" :stroke="line.color" :stroke-dasharray="index ? '7 4' : undefined"
                stroke-width="2" vector-effect="non-scaling-stroke" />
            </svg>
          </div>
          <p v-if="curveGeometry.flat" class="table-note">全期无变化</p>
          <div class="comparison-curve-dates"><span v-for="(date, index) in curveDateTicks" :key="index">{{ index === 0 ? '期初 → ' : '' }}{{ date }}</span></div>
          <figcaption>
            <span v-for="(curve, index) in comparisonCurves" :key="curve.runId">
              <i :style="{ borderColor: curve.color, borderStyle: index ? 'dashed' : 'solid' }" aria-hidden="true"></i>
              {{ index ? '候选' : '基准' }} #{{ curve.runId }} {{ curve.name }} · 期末 {{ curvePercent(curve.returns[curve.returns.length - 1]) }} · 最深回撤 {{ curveWorstDrawdown(curve) }}
            </span>
          </figcaption>
        </figure>
        <p v-for="note in curveNotes" :key="note" class="table-note">{{ note }}</p>
      </section>
      <article v-for="item in comparison" :key="item.run_id" class="compare-result">
        <header>
          <RouterLink :to="{ path: `/backtests/runs/${item.run_id}`, query: linkedDetailQuery() }">
            #{{ item.run_id }} {{ item.name }}
          </RouterLink>
          <span>{{ item.start_date }} 至 {{ item.end_date }} · {{ validationModeLabel(item.validation_mode) }}</span>
        </header>
        <p :class="{ mismatch: item.delta_status === 'unavailable' }">
          <template v-if="item.delta_status === 'unavailable'">差值不可用 · </template>{{ deltaStatusText(item) }}
        </p>
        <dl class="compare-numbers">
          <div>
            <dt>收益</dt><dd>{{ formatPercent(item.total_return) }}</dd>
            <small v-if="item.delta_status === 'available'">差值 {{ percentagePointDelta(item.total_return_delta) }}</small>
          </div>
          <div>
            <dt>最大回撤</dt><dd>{{ formatPercent(item.maximum_drawdown) }}</dd>
            <small v-if="item.delta_status === 'available'">差值 {{ percentagePointDelta(item.maximum_drawdown_delta) }}</small>
          </div>
          <div>
            <dt>年化夏普</dt>
            <dd>{{ item.sharpe_ratio === null ? item.metric_source === 'persisted' || item.metric_source === 'derived' ? '不可计算' : '—' : Number(item.sharpe_ratio).toLocaleString('zh-CN', { maximumFractionDigits: 3 }) }}</dd>
            <small v-if="item.delta_status === 'available'">差值 {{ sharpeDeltaText(item) }}</small>
          </div>
          <div><dt>年化收益</dt><dd>{{ formatPercent(item.annualized_return) }}</dd></div>
          <div><dt>换手</dt><dd>{{ formatPercent(item.turnover_rate) }}</dd></div>
          <div><dt>显式费用</dt><dd>{{ formatNumber(item.total_commission) }}</dd></div>
        </dl>
        <details>
          <summary>{{ metricSourceText(item.metric_source) }} · {{ strategyDifferenceText(item) }} · 查看运行与费用口径</summary>
          <dl class="compare-terms">
            <dt>策略</dt><dd>{{ strategyLabel(item.strategy_name) }} · {{ item.strategy_name }}</dd>
            <dt>数据版本</dt><dd>{{ item.data_version }}</dd>
            <dt>运行代码</dt><dd>{{ item.run_code_version }}</dd>
            <dt>指标版本</dt><dd>{{ item.metric_code_version || '未记录' }}</dd>
            <dt>复权</dt><dd>{{ item.adjust_type || '未记录' }}</dd>
            <dt>初始资金</dt><dd>{{ formatNumber(item.initial_cash) }}</dd>
            <dt>费用合同</dt><dd>{{ item.fee_model_version || '未记录' }} <code>{{ JSON.stringify(item.fee_parameters) }}</code></dd>
          </dl>
        </details>
      </article>
      <div class="comparison-contract-review">
        <h4>相对基准的策略合同差异</h4>
        <p class="table-note">仅核对下列已记录字段；缺失显示“未记录”。差异帮助定位研究假设变化，不能单独用于收益归因。</p>
        <details v-for="item in comparison.slice(1)" :key="`contract-${item.run_id}`">
          <summary>#{{ item.run_id }} {{ item.name }} · {{ strategyDifferenceText(item) }}</summary>
          <p v-if="!item.strategy_differences.length">预览范围内的策略字段一致，仍需核对数据血缘、时点资格和其他研究假设。</p>
          <div v-else class="scroll"><table><thead><tr><th>字段</th><th>基准 #{{ comparison[0]?.run_id }}</th><th>本项 #{{ item.run_id }}</th></tr></thead><tbody>
            <tr v-for="field in item.strategy_differences" :key="field">
              <th>{{ strategyFieldLabel(field) }}<small>{{ field }}</small><small v-if="field === 'symbols'">{{ symbolChangeSummary(comparison[0]?.strategy_contract?.symbols, item.strategy_contract.symbols) }}</small></th>
              <td><code>{{ strategyContractText(comparison[0]?.strategy_contract?.[field], field) }}</code><details v-if="field === 'symbols'"><summary>查看基准完整代码</summary><code>{{ fullSymbolList(comparison[0]?.strategy_contract?.symbols) }}</code></details></td>
              <td><code>{{ strategyContractText(item.strategy_contract[field], field) }}</code><details v-if="field === 'symbols'"><summary>查看本项完整代码</summary><code>{{ fullSymbolList(item.strategy_contract.symbols) }}</code></details></td>
            </tr>
          </tbody></table></div>
        </details>
      </div>
    </section>
    <SensitivityPanel :selected-run-ids="selectedIds()" />
  </section>
  <details v-if="props.factors" id="factors" class="factor-history">
    <summary><BarChart3 :size="18" aria-hidden="true" />最近因子运行{{ demo ? "（演示数据）" : "" }}</summary>
    <slot name="factorTools" />
    <div class="table-panel full">
      <table>
        <thead>
          <tr>
            <th>因子</th>
            <th>版本</th>
            <th>状态</th>
            <th>输入区间</th>
            <th>写入行</th>
            <th>结束</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="run in props.factors?.latest_runs ?? []" :key="run.id">
            <td>{{ run.factor_name }}</td>
            <td>{{ run.factor_version }}</td>
            <td><span :class="statusClass(run.status)">{{ statusLabel(run.status) }}</span></td>
            <td>{{ formatDate(run.input_start_date) }} - {{ formatDate(run.input_end_date) }}</td>
            <td>{{ formatNumber(run.rows_written) }}</td>
            <td>{{ formatDateTime(run.finished_at) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </details>
</template>

<style scoped>
#backtests { container-type: inline-size; margin: 0; padding: 0; }
.run-browser, .factor-history {
  border: 1px solid #dce3ed;
  border-radius: 12px;
  background: white;
  font-size: 14px;
}
.run-heading, .run-footer, .run-heading h2, .backtest-filter-actions,
.compare-actions, .comparison-selection > div, .text-button, .compare-submit {
  display: flex;
  align-items: center;
  gap: 10px;
}
.run-heading, .run-footer { justify-content: space-between; flex-wrap: wrap; }
.run-browser .run-heading { padding: 16px 18px 12px; }
.run-heading h2 { font-size: 18px; outline: none; scroll-margin-top: calc(var(--sticky-nav, 0px) + 18px); }
.run-heading h2 svg, .factor-history summary svg { color: #2563eb; }
.run-heading small, .baseline {
  font-size: 12px;
  color: #1e54b5;
  background: #eaf1ff;
  padding: 3px 8px;
  border-radius: 5px;
  white-space: nowrap;
}
.backtest-filters, #more-filters {
  display: grid;
  align-items: end;
  grid-template-columns: 1.5fr 1fr 1.3fr auto;
  gap: 12px;
}
.backtest-filters { padding: 0 18px 16px; }
#more-filters { grid-column: 1 / -1; grid-template-columns: 1.5fr 1fr 1fr; }
.backtest-filters label { display: grid; gap: 6px; min-width: 0; font-size: 13px; color: #475467; }
.backtest-filters input, .backtest-filters select, .comparison-curve select {
  background: white;
  border: 1px solid #d0d5dd;
  border-radius: 7px;
  height: 36px;
  padding: 0 9px;
  min-width: 0;
  font: inherit;
  font-size: 14px;
  color: #243149;
}
.backtest-filters input, .backtest-filters select { width: 100%; }
.backtest-filter-actions { white-space: nowrap; font-size: 13px; }
.backtest-filter-actions [aria-expanded="true"] { background: #eef4ff; color: #1d4ed8; border-color: #b6cffd; }
.text-button { background: transparent; border: 0; color: #2259bc; cursor: pointer; font-weight: 600; padding: 4px; gap: 4px; min-height: 32px; }
.text-button:hover { color: #14398c; text-decoration: underline; }
button:disabled { cursor: not-allowed; }
.applied, .run-alert, .run-loading { padding: 10px 18px; font-size: 13px; overflow-wrap: anywhere; }
.applied { color: #275391; background: #f1f6ff; }
.applied strong { margin-left: 8px; color: #995000; }
.run-alert { color: #9a3412; background: #fff5eb; }
.run-alert[tabindex] { scroll-margin-top: var(--sticky-nav, 0px); }
.comparison-controls {
  position: sticky;
  top: var(--sticky-nav, 0px);
  z-index: 4;
  border-block: 1px solid #e2e8f0;
  background: #f8faff;
  font-size: 13px;
}
.compare-actions { padding: 8px 18px; flex-wrap: wrap; }
.compare-hint, .run-footer, .table-note, .run-loading { color: #5b687c; }
.compare-submit {
  margin-left: auto;
  min-height: 34px;
  background: #245bcc;
  color: white;
  border: 0;
  padding: 0 14px;
  font-weight: 600;
  border-radius: 7px;
  cursor: pointer;
  gap: 6px;
}
.compare-submit:disabled { background: #e5ebf5; color: #62708a; }
.compare-submit:enabled:hover, .primary-action:enabled:hover { background: #194cb7; }
.comparison-selection {
  overflow: auto;
  max-height: min(29dvh, 220px);
  padding-inline: 18px;
  background: white;
  border-top: 1px solid #dce3ed;
  box-shadow: 0 7px 16px #1720330a;
}
.comparison-selection > div { padding-block: 4px; border-bottom: 1px solid #e8eef6; }
.comparison-selection span { flex: 1; overflow-wrap: anywhere; }
.comparison-selection strong { color: #2156b7; }
.run-table {
  width: 100%;
  border-collapse: collapse;
  table-layout: fixed;
  text-align: left;
  font-size: 13px;
  color: #27364c;
  font-variant-numeric: tabular-nums;
}
.run-table th { font-size: 12px; color: #59667a; background: #fafbfc; font-weight: 600; }
.run-table th, .run-table td { padding: 11px 8px; overflow-wrap: anywhere; border-bottom: 1px solid #e8edf4; }
.run-table th:first-child, .run-check { width: 54px; text-align: center; }
.run-table th:nth-child(2) { width: 25%; }
.run-table th:nth-child(3) { width: 106px; }
.run-table th:nth-child(4) { width: 104px; }
.run-table th:nth-child(6) { width: 108px; }
.run-table th:nth-child(7), .run-table th:last-child { width: 84px; }
.run-table th:last-child, .run-table td:last-child { padding-right: 16px; }
.run-table tr:hover { background: #f7faff; }
.run-table tr.picked { background: #eef5ff; box-shadow: inset 3px 0 #2563eb; }
.run-check label { display: grid; place-items: center; min-height: 36px; cursor: pointer; }
.run-check input { width: 16px; height: 16px; cursor: pointer; accent-color: #2563eb; }
.run-check input:disabled { cursor: not-allowed; }
.run-name a, .empty-runs a, .comparison-preview a { color: #1e54b5; font-weight: 600; text-decoration: none; }
.run-name a { display: block; }
.run-table tr:focus-within { background: #edf4ff; }
.run-table :is(a, input) { scroll-margin-top: calc(var(--sticky-nav, 0px) + 76px); }
.run-name a:hover, .empty-runs a:hover, .comparison-preview a:hover { text-decoration: underline; }
.run-table small { display: block; margin-top: 4px; font-size: 12px; color: #627087; }
.run-dates { line-height: 1.65; }
.run-dates span, .number small { display: none; }
.run-contract { font-size: 12px; }
.number { text-align: right; }
.performance { font-weight: 700; }
.run-footer { font-size: 13px; padding: 12px 16px; }
.empty-runs { display: grid; justify-items: center; gap: 10px; padding: 40px 12px; }
.table-note { margin-top: 10px; font-size: 13px; line-height: 1.65; }
.comparison-preview { outline: none; scroll-margin-top: calc(var(--sticky-nav, 0px) + 16px); overflow-wrap: anywhere; }
.comparison-preview .scroll { background: white; border: 1px solid #dce3ed; border-radius: 10px; font-size: 13px; }
.compare-result { padding: 16px; background: #fff; border: 1px solid #dce3ed; border-radius: 10px; margin-block: 12px; font-size: 13px; color: #52637a; }
.compare-result header { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 16px; }
.compare-result header a { font-size: 15px; }
.compare-result p { margin: 8px 0 0; }
.compare-result .mismatch { color: #9a420c; }
.compare-numbers { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 12px; }
.compare-result dd { margin: 0; color: #172033; }
.compare-numbers dd { font-size: 18px; font-weight: 650; margin-block: 4px; font-variant-numeric: tabular-nums; }
.compare-numbers small { font-size: 12px; }
.compare-result summary { cursor: pointer; border-top: 1px solid #e4e9f0; padding-top: 10px; }
.compare-terms { display: grid; grid-template-columns: 72px 1fr; gap: 8px; margin-bottom: 0; }
.comparison-curve summary { cursor: pointer; color: #2259bc; }
.curve-chart {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 8px;
  height: clamp(148px, 26cqi, 260px);
  padding-inline: 6px;
  background: #f8fafc;
  border: 1px solid #e3e7ee;
}
.curve-chart svg { width: 100%; height: 100%; min-height: 0; }
.curve-scale { display: grid; align-content: space-between; text-align: right; color: #475467; font-size: 12px; }
.curve-scale span { line-height: clamp(16px, 2.84cqi, 28px); }
.curve-scale:has(:only-child) { align-content: center; }
.comparison-curve-figure figcaption i { flex: 0 0 20px; border-width: 3px 0 0; }
.comparison-curve-modes button { cursor: pointer; border: 1px solid #d0d5dd; border-radius: 7px; padding: 7px 12px; background: white; color: #344054; font-size: 14px; }
.comparison-curve-modes button[aria-pressed="true"] { background: #eaf1ff; border-color: #1d4ed8; color: #1d4ed8; font-weight: 650; }
.factor-history { padding: 18px; }
.factor-history summary { cursor: pointer; font-size: 17px; font-weight: 650; }
.factor-history summary svg { margin: 0 8px; vertical-align: middle; }
.factor-history[open] summary { margin-bottom: 14px; }
.factor-history .table-panel { margin-top: 12px; overflow-x: auto; padding: 0; }
.factor-history table { min-width: 760px; }
.factor-history td { white-space: normal; overflow-wrap: anywhere; }
@container (max-width: 865px) {
  .run-table, .run-table tbody { display: block; }
  .run-table thead { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
  .run-table tr {
    display: grid;
    grid-template-columns: 32px minmax(0, 1fr) minmax(0, 1fr) minmax(0, 1fr);
    grid-template-areas: "check name name status" ". dates dates dates" ". equity perf sharpe" ". version version version";
    gap: 6px;
    border-bottom: 1px solid #dfe6ef;
    padding: 14px 14px 14px 6px;
    align-items: start;
  }
  .run-table td, .run-table td:last-child { padding: 0; border: 0; }
  .run-check { grid-area: check; width: auto; }
  .run-check label { min-height: 24px; }
  .run-name { grid-area: name; }
  .run-status { grid-area: status; text-align: right; }
  .run-dates { grid-area: dates; }
  .run-dates span, .run-contract small { display: inline; }
  .run-contract { grid-area: version; color: #667085; }
  .run-contract small::before { content: " · "; }
  .number small { display: block; margin: 0 0 3px; font-weight: 400; }
  .equity { grid-area: equity; text-align: left; }
  .performance { grid-area: perf; }
  .sharpe { grid-area: sharpe; }
}
@container (max-width: 740px) {
  .compare-numbers { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .compare-numbers dd { font-size: 15px; }
  .comparison-curve-dates { display: flex; justify-content: space-between; }
  .comparison-curve-dates span:not(:first-child, :last-child) { display: none; }
  .backtest-filters, #more-filters { grid-template-columns: 1fr 1fr; gap: 10px; }
  .backtest-filters > label:first-child, #more-filters > label:first-child, .backtest-filter-actions { grid-column: 1 / -1; }
  .backtest-filter-actions { justify-content: space-between; }
  .compare-actions { padding: 8px; gap: 6px; }
  .compare-hint { flex: 1; }
  .compare-submit { padding: 0 8px; }
  .run-browser .run-heading, .backtest-filters, .run-footer { padding-inline: 12px; }
  .comparison-curve { padding: 12px; }
}
@container (max-width: 390px) {
  .run-heading, .backtest-filter-actions { gap: 5px; }
  .run-heading h2 { font-size: 16px; gap: 5px; }
  .run-heading svg, .backtest-filter-actions svg, .compare-submit svg { display: none; }
  .backtest-filter-actions button { padding: 0 6px; }
  .baseline { padding: 3px 4px; }
  .run-table tr { grid-template-columns: 25px minmax(0, 1.4fr) repeat(2, minmax(0, 1fr)); }
  .number { font-size: 12px; }
}
@container (max-width: 330px) {
  .compare-actions .baseline { display: none; }
  .compare-numbers { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
.comparison-contract-review { margin-top: 1.25rem; }
.comparison-contract-review h4 { margin: 0 0 .35rem; }
.comparison-contract-review details { border-top: 1px solid #dce3ed; padding: .65rem 0; }
.comparison-contract-review summary { cursor: pointer; font-weight: 600; }
.comparison-contract-review table { min-width: 680px; }
.comparison-contract-review th { max-width: 310px; vertical-align: top; }
.comparison-contract-review td { min-width: 240px; max-width: 450px; vertical-align: top; }
.comparison-contract-review code { white-space: pre-wrap; overflow-wrap: anywhere; }
</style>
