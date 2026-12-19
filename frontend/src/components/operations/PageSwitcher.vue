<script setup lang="ts">
import { CornerDownLeft, Search, X } from "@lucide/vue";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import type { NavGroup } from "./AppSidebar.vue";

const props = defineProps<{ groups: NavGroup[] }>();
const route = useRoute();
const router = useRouter();
const dialog = ref<HTMLDialogElement>();
const input = ref<HTMLInputElement>();
const options = ref<HTMLUListElement>();
const keyword = ref("");
const active = ref(0);
const pages = computed(() => props.groups.flatMap(group =>
  group.items.map(item => ({ ...item, group: group.label })),
));
const results = computed(() => {
  const query = keyword.value.trim().toLowerCase();
  return pages.value.filter(item => [item.label, item.id, item.group].some(text => text.includes(query)));
});
const current = computed(() => route.name === "backtest-run" ? "backtests" : route.name);

function resetOptions() {
  active.value = 0;
  if (options.value) options.value.scrollTop = 0;
}
function open() {
  keyword.value = "";
  dialog.value?.showModal();
  resetOptions();
  input.value?.focus();
}
function shortcut(event: KeyboardEvent) {
  if (event.defaultPrevented || event.isComposing || event.altKey || event.shiftKey
    || !(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== "k") return;
  if (!dialog.value?.open && document.querySelector("dialog[open], [aria-modal='true']")) return;
  event.preventDefault();
  if (event.repeat) return;
  if (dialog.value?.open) dialog.value.close();
  else open();
}
function go(index: number) {
  const item = results.value[index];
  if (!item) return;
  dialog.value?.close();
  if (item.id === route.name) return;
  const backToList = item.id === "backtests" && route.name === "backtest-run";
  void router.push({ name: item.id, query: backToList ? route.query : undefined });
}
function navigate(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229 || !results.value.length) return;
  if (event.key === "Enter") {
    event.preventDefault();
    go(active.value);
  } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    const size = results.value.length;
    active.value = (active.value + (event.key === "ArrowDown" ? 1 : -1) + size) % size;
    void nextTick(() => dialog.value?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" }));
  }
}
watch(keyword, resetOptions, { flush: "sync" });
watch(() => route.name, () => dialog.value?.close());
onMounted(() => window.addEventListener("keydown", shortcut));
onBeforeUnmount(() => window.removeEventListener("keydown", shortcut));
</script>

<template>
  <button class="switch-trigger" type="button" aria-haspopup="dialog" aria-keyshortcuts="Control+k Meta+k" @click="open">
    <Search :size="16" aria-hidden="true" />快速导航 <kbd>Ctrl K</kbd>
  </button>
  <dialog ref="dialog" aria-label="快速导航" @click.self="dialog?.close()">
    <div class="switch-body">
      <div class="switch-search">
        <Search :size="20" aria-hidden="true" />
        <input ref="input" v-model="keyword" autofocus role="combobox" aria-label="搜索页面"
          aria-controls="page-options" aria-expanded="true" aria-autocomplete="list"
          :aria-activedescendant="results.length ? 'page-' + results[active]?.id : undefined"
          placeholder="搜索页面或分组" @keydown="navigate" />
        <button type="button" aria-label="关闭导航" @click="dialog?.close()"><X :size="18" /></button>
      </div>
      <ul id="page-options" ref="options" role="listbox" aria-label="工作台页面">
        <li v-for="(item, i) in results" :id="'page-' + item.id" :key="item.id"
          role="option" :aria-selected="active === i" @click="go(i)">
          <component :is="item.icon" :size="18" aria-hidden="true" />
          {{ item.label }} <small v-if="current === item.id">当前</small>
          <span>{{ item.group }}</span>
          <CornerDownLeft v-if="active === i" :size="15" aria-hidden="true" />
        </li>
      </ul>
      <p v-if="!results.length" role="status">没有匹配的页面，请换个关键词</p>
      <footer>↑ ↓ 选择　 Enter 打开　 Esc 关闭</footer>
    </div>
  </dialog>
</template>

<style scoped>
.switch-trigger, .switch-search, li { display: flex; align-items: center; gap: 10px; }
.switch-trigger {
  color: #e3ebfb; background: #ffffff0b; border: 1px solid #ffffff26; border-radius: 8px;
  font-size: 14px; cursor: pointer; padding: 8px 11px;
}
.switch-trigger:hover { background: #ffffff1a; }
kbd { margin-left: auto; color: #bbc9df; font: 12px system-ui; border: 1px solid #ffffff33; padding: 1px 5px; border-radius: 4px; }
dialog { width: min(500px, 94vw); max-width: none; margin: 10dvh auto auto; border: 0; border-radius: 14px; box-shadow: 0 20px 80px #10182838; padding: 0; color: #243149; }
dialog::backdrop { background: #10182870; }
.switch-search { padding: 10px 16px; border-bottom: 1px solid #e0e6ee; color: #52637a; }
.switch-search button { display: grid; place-items: center; background: transparent; border: 0; color: inherit; cursor: pointer; width: 36px; height: 36px; }
input { flex: 1; min-width: 0; border: none; outline: none; font: inherit; }
.switch-search:focus-within { border-color: #2563eb; }
ul { margin: 0; padding: 8px; max-height: min(54dvh, 440px); overflow-y: auto; overscroll-behavior: contain; }
li { cursor: pointer; padding: 11px 12px; border-radius: 8px; font-size: 15px; }
li:hover { background: #f1f5f9; }
li[aria-selected="true"] { background: #eaf1ff; color: #1d4ed8; }
li span, footer, p { font-size: 13px; color: #667085; }
li span { margin-left: auto; }
li small { font-size: 11px; border: 1px solid #c8d6ed; color: #2455b5; padding: 1px 5px; border-radius: 4px; }
p { padding: 16px 12px 32px; text-align: center; }
footer { border-top: 1px solid #e0e6ee; padding: 12px 18px; }
@media (max-width: 1040px) {
  .switch-trigger { margin-left: auto; font-size: 13px; gap: 6px; }
  kbd, footer { display: none; }
}
</style>
