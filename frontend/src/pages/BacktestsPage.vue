<script setup lang="ts">
import { Plus } from "@lucide/vue";
import { onMounted, ref } from "vue";

import DashboardHeader from "../components/operations/DashboardHeader.vue";
import RunTablesSection from "../components/operations/RunTablesSection.vue";
import { useOperationsDashboard } from "../composables/operationsDashboard";

const {
  limit,
  source,
  errorMessage,
  isLoading,
  generatedAt,
  displayOverview,
  ensureLoaded,
  loadDashboard,
} = useOperationsDashboard();

const runList = ref<InstanceType<typeof RunTablesSection>>();
function refresh() {
  void loadDashboard();
  void runList.value?.refreshRuns();
}

onMounted(() => {
  void ensureLoaded();
});
</script>

<template>
  <DashboardHeader
    v-model:limit="limit"
    page="backtests"
    :error-message="errorMessage"
    :generated-at="generatedAt"
    :is-loading="isLoading || !!runList?.runLoading"
    :source="source"
    @refresh="refresh"
  >
    <template #actions>
      <RouterLink class="primary-action create-run" to="/factors"><Plus :size="16" />新建因子回测</RouterLink>
    </template>
  </DashboardHeader>

  <RunTablesSection ref="runList" :factors="displayOverview?.factors" :demo="source === 'demo'">
    <template #factorTools>
      <label>显示最近
        <select v-model.number="limit" aria-label="因子运行条数">
          <option v-for="size in [5, 10, 20]" :key="size" :value="size">{{ size }} 条</option>
        </select>
      </label>
    </template>
  </RunTablesSection>
</template>

<style scoped>
.create-run { text-decoration: none; font-size: 14px; }
label { font-size: 13px; color: #475467; }
select { border: 1px solid #d0d5dd; padding: 5px 8px; border-radius: 6px; background: white; }
</style>
