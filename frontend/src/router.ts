import { createRouter, createWebHistory, type RouteRecordRaw } from "vue-router";

const routes: RouteRecordRaw[] = [
  { path: "/agent", name: "agent", component: () => import("./pages/AgentPage.vue") },
  { path: "/", redirect: "/overview" },
  { path: "/overview", name: "overview", component: () => import("./pages/OverviewPage.vue") },
  { path: "/research", name: "research", component: () => import("./pages/ResearchPage.vue") },
  { path: "/market", name: "market", component: () => import("./pages/MarketPage.vue") },
  { path: "/factors", name: "factors", component: () => import("./pages/FactorPage.vue") },
  { path: "/price-value", name: "price-value", component: () => import("./pages/PriceValuePage.vue") },
  { path: "/backtests", name: "backtests", component: () => import("./pages/BacktestsPage.vue") },
  { path: "/positions", name: "positions", component: () => import("./pages/PositionsPage.vue") },
  { path: "/portfolio", name: "portfolio", component: () => import("./components/operations/PortfolioPlanSection.vue") },
  { path: "/paper", name: "paper", component: () => import("./pages/PaperTradingPage.vue") },
  { path: "/quality", name: "quality", component: () => import("./pages/QualityPage.vue") },
  { path: "/operations", name: "operations", component: () => import("./pages/OperationsPage.vue") },
  { path: "/alerts", redirect: "/overview" },
  { path: "/failures", redirect: "/operations" },
  { path: "/backtests/runs/:runId", name: "backtest-run", component: () => import("./pages/BacktestRunPage.vue") },
  { path: "/:pathMatch(.*)*", redirect: "/overview" },
];

export const router = createRouter({
  history: createWebHistory("/"),
  routes,
  scrollBehavior(to, from, saved) {
    // Selecting runs only updates the shareable query. Keep the current row in view.
    if (to.path === from.path && to.name === "backtests") return false;
    return saved ?? { top: 0 };
  },
});

router.beforeEach((to, from) => {
  // Route metadata lives for this round trip only. Shared URLs still contain IDs only.
  if (from.name === "backtest-run" && to.name === "backtests"
    && from.query.runs === to.query.runs && from.meta.runList) {
    to.meta.runList = from.meta.runList;
  }
});
