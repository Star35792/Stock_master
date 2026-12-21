<script setup lang="ts">
import { ChevronLeft, ChevronRight } from "@lucide/vue";

const props = defineProps<{ page: number; pages: number; loading: boolean }>();
const emit = defineEmits<{ change: [page: number] }>();
function jump(event: Event) {
  const select = event.target as HTMLSelectElement;
  const target = Number(select.value);
  select.value = String(props.page);
  emit("change", target);
}
</script>

<template>
  <div v-if="pages > 1" class="pagination">
    <button type="button" aria-label="上一页" :disabled="page <= 1 || loading" @click="emit('change', page - 1)">
      <ChevronLeft :size="16" />
    </button>
    <select aria-label="跳转到页" :value="page" :disabled="loading"
      @change="jump">
      <option v-for="n in pages" :key="n" :value="n">第 {{ n }} / {{ pages }} 页</option>
    </select>
    <button type="button" aria-label="下一页" :disabled="page >= pages || loading" @click="emit('change', page + 1)">
      <ChevronRight :size="16" />
    </button>
  </div>
</template>

<style scoped>
.pagination { display: flex; align-items: center; gap: 6px; }
button, select {
  height: 34px; border: 1px solid #d7dfea; border-radius: 7px; color: #344054;
  background: white; font-size: 13px; cursor: pointer; padding: 0 7px;
}
button { display: grid; place-items: center; width: 34px; }
:disabled { cursor: not-allowed; color: #aab6c8; background: #f9fafb; }
:enabled:hover { border-color: #8fa7cc; }
</style>
