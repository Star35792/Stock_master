<script setup lang="ts">
import { DatabaseZap } from "@lucide/vue";
import { onBeforeUnmount, onMounted, ref, watch, type Component } from "vue";
import { RouterLink, useRoute } from "vue-router";
import PageSwitcher from "./PageSwitcher.vue";

const route = useRoute();
const navList = ref<HTMLElement | null>(null);

function revealActive() {
  const list = navList.value;
  const link = list?.querySelector<HTMLElement>(".nav-link.is-active");
  if (!list || !link) return;
  const box = list.getBoundingClientRect();
  const item = link.getBoundingClientRect();
  // Scroll only the navigation, never the document behind it.
  if (item.left < box.left || item.right > box.right) {
    list.scrollLeft += item.left - box.left - (box.width - item.width) / 2;
  }
  if (item.top < box.top) list.scrollTop += item.top - box.top;
  if (item.bottom > box.bottom) list.scrollTop += item.bottom - box.bottom;
}
watch(() => route.name, revealActive, { flush: "post" });
let observer: ResizeObserver | undefined;
onMounted(() => {
  observer = new ResizeObserver(revealActive);
  if (navList.value) observer.observe(navList.value);
});
onBeforeUnmount(() => observer?.disconnect());

export type NavGroup = {
  label: string;
  items: Array<{
    id: string;
    label: string;
    icon: Component;
  }>;
};

defineProps<{
  groups: NavGroup[];
}>();
</script>

<template>
  <aside class="sidebar">
    <div class="brand">
      <DatabaseZap :size="28" aria-hidden="true" />
      <div>
        <strong>Stock Master</strong>
        <span>Quant Ops</span>
      </div>
    </div>
    <PageSwitcher :groups="groups" />

    <nav ref="navList" class="nav-list" aria-label="量化工作台页面">
      <section v-for="group in groups" :key="group.label" class="nav-group">
        <span class="nav-group-label">{{ group.label }}</span>
        <RouterLink
          v-for="item in group.items"
          :key="item.id"
          :to="item.id === 'backtests' && (route.name === 'backtest-run' || route.name === 'backtests')
            ? { name: item.id, query: route.query } : { name: item.id }"
          class="nav-link"
          :class="{ 'is-active': item.id === 'backtests' && route.name === 'backtest-run' }"
          active-class="is-active"
        >
          <component :is="item.icon" :size="18" aria-hidden="true" />
          <span>{{ item.label }}</span>
        </RouterLink>
      </section>
    </nav>
  </aside>
</template>
