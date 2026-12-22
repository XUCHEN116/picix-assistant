<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { api } from "../api";
import TelegramCard from "./TelegramCard.vue";
import LoginCard from "./LoginCard.vue";

const props = defineProps({
  active: { type: Boolean, default: false },
  status: { type: Object, default: null },
  config: { type: Object, default: null },
  tgStatus: { type: Object, default: () => ({ linked: false }) },
  loadingStatus: { type: Boolean, default: false },
});
const emit = defineEmits(["changed"]);

const taskMeta = ref({});
const tasksSource = ref("");
watch(
  () => props.status,
  (st) => {
    if (!st) return;
    const raw = Array.isArray(st.tasks) ? st.tasks : [];
    const map = {};
    for (const t of raw) if (t.code) map[t.code] = t;
    taskMeta.value = map;
    tasksSource.value = st.logged_in
      ? raw.length
        ? "已解析"
        : "已登录但站点未返回任务"
      : "登录并总解析后拉取站点任务列表";
  },
  { immediate: true }
);

async function loadTasks(force = false) {
  try {
    const st = await api(force ? "/status?refresh=1" : "/status");
    const raw = Array.isArray(st.tasks) ? st.tasks : [];
    const map = {};
    for (const t of raw) if (t.code) map[t.code] = t;
    taskMeta.value = map;
    tasksSource.value = st.logged_in
      ? raw.length
        ? "已解析"
        : "已登录但站点未返回任务"
      : "登录并总解析后拉取站点任务列表";
  } catch (e) {
    tasksSource.value = "刷新失败：" + e.message;
  }
}

function describeCode(code) {
  const monthly = code.startsWith("M_");
  const ml = code.includes("_ML_");
  const n = (code.match(/(\d+)$/) || [])[1];
  return `${monthly ? "每月" : "每日"}${ml ? "片单" : ""}解锁${n ? ` ${n} 部` : "影片"}`;
}

function taskLabel(code) {
  const t = taskMeta.value?.[code];
  if (t?.name) return t.name;
  return describeCode(code);
}

const availableCodes = computed(() => Object.keys(taskMeta.value || {}));
const form = ref({
  schedule_time: "09:00",
  timezone: "Asia/Shanghai",
  max_unlocks_per_run: 2,
  monthly_unlocks_per_day: 1,
  mall_enabled: false,
  mall_good_id: 0,
  proxy: "",
});
const goods = ref([]);
const acceptCodes = ref([]);
const unlockListIds = ref([]);
const parsing = ref(false);
const lastParseAt = ref(0);
let catalogLoaded = false;

let lastSyncedSnap = null;

function curConfigSnap() {
  return JSON.stringify({
    schedule_time: form.value.schedule_time,
    timezone: form.value.timezone,
    max_unlocks_per_run: Number(form.value.max_unlocks_per_run),
    monthly_unlocks_per_day: Number(form.value.monthly_unlocks_per_day),
    mall_enabled: !!form.value.mall_enabled,
    mall_good_id: Number(form.value.mall_good_id) || 0,
    proxy: form.value.proxy || "",
    accept_task_codes: acceptCodes.value,
    unlock_list_ids: unlockListIds.value.map(Number),
  });
}

watch(
  () => props.config,
  (cfg) => {
    if (!cfg) return;
    if (lastSyncedSnap !== null && curConfigSnap() !== lastSyncedSnap) return;
    form.value = {
      schedule_time: cfg.schedule_time,
      timezone: cfg.timezone,
      max_unlocks_per_run: cfg.max_unlocks_per_run,
      monthly_unlocks_per_day: cfg.monthly_unlocks_per_day,
      mall_enabled: !!cfg.mall_enabled,
      mall_good_id: cfg.mall_good_id || 0,
      proxy: cfg.proxy || "",
    };
    acceptCodes.value = [...(cfg.accept_task_codes || [])];
    unlockListIds.value = [...(cfg.unlock_list_ids || [])];
    lastSyncedSnap = curConfigSnap();
  },
  { immediate: true }
);

async function parseAll() {
  parsing.value = true;
  try {
    await Promise.allSettled([loadTasks(true), loadLists(false, true), loadGoods(true)]);
    lastParseAt.value = Date.now();
    try {
      localStorage.setItem("picix_last_parse", String(lastParseAt.value));
    } catch {
      /* 忽略存储限制 */
    }
    emit("changed");
  } finally {
    parsing.value = false;
  }
}

const template = ref("custom");
const lists = ref([]);
const loadingLists = ref(false);
const saving = ref(false);
const error = ref("");
const saved = ref(false);
const testingProxy = ref(false);
const proxyTestResult = ref(null);
let savedTimer = null;
let sectionObserver = null;

async function testProxy() {
  testingProxy.value = true;
  proxyTestResult.value = null;
  const raw = (form.value.proxy || "").trim();
  try {
    proxyTestResult.value = await api("/proxy/test", {
      method: "POST",
      body: raw ? { proxy: raw } : props.config?.proxy ? { proxy: "" } : {},
    });
  } catch (e) {
    proxyTestResult.value = { ok: false, error: e.message, proxy: raw || "(当前生效代理/直连)" };
  } finally {
    testingProxy.value = false;
  }
}

async function loadGoods(force = false) {
  try {
    const resp = await api(force ? "/mall/goods?refresh=1" : "/mall/goods");
    goods.value = Array.isArray(resp?.items) ? resp.items : [];
  } catch {
    goods.value = [];
  }
}

const LISTS_CACHE = "picix_lists_cache";
function cacheLists() {
  try {
    localStorage.setItem(LISTS_CACHE, JSON.stringify(lists.value));
  } catch {
    /* 忽略 */
  }
}
function hydrateLists() {
  try {
    const cached = JSON.parse(localStorage.getItem(LISTS_CACHE) || "[]");
    if (Array.isArray(cached) && cached.length) lists.value = cached;
  } catch {
    /* 忽略 */
  }
}

async function loadLists(silent = false, force = false) {
  loadingLists.value = true;
  if (!silent) error.value = "";
  try {
    const resp = await api(force ? "/lists?refresh=1" : "/lists");
    const mine = Array.isArray(resp?.mine) ? resp.mine : [];
    const subs = Array.isArray(resp?.subscriptions) ? resp.subscriptions : [];
    lists.value = [...mine, ...subs]
      .map((l) => ({
        id: l.id ?? l.listId ?? l.movieListId,
        name: l.name || l.title || l.listName || `#${l.id ?? l.listId ?? l.movieListId}`,
        subscribed: !!l.subscribed,
      }))
      .filter((l) => l.id != null);
    cacheLists();
  } catch (e) {
    if (!silent) error.value = e.message;
  } finally {
    loadingLists.value = false;
  }
}

// 懒加载：仅当配置页被打开且已登录时拉取片单与商品目录
watch(
  () => [props.active, props.status?.logged_in],
  ([isActive, loggedIn]) => {
    if (!loggedIn) {
      catalogLoaded = false;
      if (props.status) {
        lists.value = [];
        goods.value = [];
        try {
          localStorage.removeItem(LISTS_CACHE);
        } catch {
          /* 忽略 */
        }
      }
      return;
    }
    if (isActive && !catalogLoaded) {
      catalogLoaded = true;
      loadLists(true).catch(() => {});
      loadGoods();
    }
  },
  { immediate: true }
);

const listsDisplay = computed(() => {
  const have = new Set(lists.value.map((l) => l.id));
  const missing = unlockListIds.value
    .filter((id) => !have.has(id))
    .map((id) => ({ id, name: `#${id}（已保存的选择）`, subscribed: false }));
  return [...lists.value, ...missing];
});

function toggleList(id) {
  const i = unlockListIds.value.indexOf(id);
  if (i >= 0) unlockListIds.value.splice(i, 1);
  else unlockListIds.value.push(id);
}

const taskDropOpen = ref(false);
function toggleTask(c) {
  const i = acceptCodes.value.indexOf(c);
  if (i >= 0) acceptCodes.value.splice(i, 1);
  else acceptCodes.value = [...acceptCodes.value, c];
}

function removeTask(c) {
  acceptCodes.value = acceptCodes.value.filter((x) => x !== c);
}

function applyTemplate(name) {
  if (name === "keepalive") {
    acceptCodes.value = ["D_UL_1"];
    form.value.max_unlocks_per_run = 1;
    form.value.mall_enabled = false;
  } else if (name === "daily") {
    const all = availableCodes.value.length
      ? [...availableCodes.value]
      : ["D_UL_1", "M_UL_50", "M_UL_ML_20", "M_UL_ML_50"];
    acceptCodes.value = all;
  }
}

const SCHEDULE_RE = /^([01]\d|2[0-3]):[0-5]\d$/;
async function save() {
  error.value = "";
  saved.value = false;
  const sched = String(form.value.schedule_time || "").trim();
  if (!SCHEDULE_RE.test(sched)) {
    error.value = "调度时间格式应为 HH:MM（00:00–23:59）";
    return;
  }
  saving.value = true;
  try {
    await api("/config", {
      method: "PUT",
      body: {
        schedule_time: sched,
        timezone: form.value.timezone,
        max_unlocks_per_run: Number(form.value.max_unlocks_per_run),
        monthly_unlocks_per_day: Number(form.value.monthly_unlocks_per_day),
        mall_enabled: !!form.value.mall_enabled,
        mall_good_id: Number(form.value.mall_good_id) || 0,
        proxy: form.value.proxy,
        accept_task_codes: acceptCodes.value,
        unlock_list_ids: unlockListIds.value.map(Number),
      },
    });
    form.value.schedule_time = sched;
    lastSyncedSnap = curConfigSnap();
    saved.value = true;
    emit("changed");
    clearTimeout(savedTimer);
    savedTimer = setTimeout(() => (saved.value = false), 2500);
  } catch (e) {
    error.value = e.message;
  } finally {
    saving.value = false;
  }
}

function onDocClick(e) {
  if (!taskDropOpen.value) return;
  if (!e.target.closest(".task-drop-area")) taskDropOpen.value = false;
}
function onKeydown(e) {
  if (e.key === "Escape") taskDropOpen.value = false;
}

const sections = [
  { id: "sec-telegram", num: "01", label: "Telegram 连接" },
  { id: "sec-login", num: "02", label: "Picix 登录" },
  { id: "sec-schedule", num: "03", label: "调度与运行" },
  { id: "sec-unlock", num: "04", label: "解锁策略" },
  { id: "sec-tasks", num: "05", label: "自动领取任务" },
  { id: "sec-mall", num: "06", label: "商城固定购买" },
  { id: "sec-parse", num: "07", label: "站点数据解析" },
];
const activeSection = ref(sections[0].id);
function scrollToSection(id) {
  activeSection.value = id;
  const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
  document.getElementById(id)?.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: "start" });
}

function setupObserver() {
  if (typeof IntersectionObserver === "undefined") return;
  sectionObserver = new IntersectionObserver(
    (entries) => {
      const visible = entries
        .filter((e) => e.isIntersecting)
        .sort((a, b) => b.intersectionRatio - a.intersectionRatio)[0];
      if (visible?.target?.id) activeSection.value = visible.target.id;
    },
    { rootMargin: "-20% 0px -65% 0px", threshold: [0, 0.1, 0.35] }
  );
  for (const s of sections) {
    const el = document.getElementById(s.id);
    if (el) sectionObserver.observe(el);
  }
}

function onChanged() {
  emit("changed");
}

onMounted(() => {
  lastParseAt.value = Number(localStorage.getItem("picix_last_parse") || 0);
  if (!props.status || props.status.logged_in) hydrateLists();
  setupObserver();
  document.addEventListener("click", onDocClick);
  document.addEventListener("keydown", onKeydown);
});
onUnmounted(() => {
  clearTimeout(savedTimer);
  sectionObserver?.disconnect();
  document.removeEventListener("click", onDocClick);
  document.removeEventListener("keydown", onKeydown);
});
</script>

<template>
  <div class="config-layout">
    <nav class="config-anchor-nav" aria-label="配置分区导航">
      <a
        v-for="s in sections"
        :key="s.id"
        :href="'#' + s.id"
        class="anchor-link"
        :class="{ active: activeSection === s.id }"
        @click.prevent="scrollToSection(s.id)"
      >
        <span class="anchor-num num">{{ s.num }}</span>
        <span>{{ s.label }}</span>
      </a>
    </nav>

    <div class="config-sections">
      <section id="sec-telegram" class="config-section">
        <TelegramCard :tg-status="tgStatus" :config="config" @changed="onChanged" />
      </section>

      <section id="sec-login" class="config-section">
        <LoginCard :status="status" :loading="loadingStatus" @changed="onChanged" />
      </section>

      <section id="sec-schedule" class="config-section card">
        <h3><span class="sec-badge num">03</span>调度与运行</h3>
        <div class="grid config-grid">
          <label class="field" for="cfg-schedule-time">
            <span>每日执行时间（HH:MM）</span>
            <input
              id="cfg-schedule-time"
              v-model="form.schedule_time"
              type="text"
              placeholder="09:00"
              pattern="^([01]\d|2[0-3]):[0-5]\d$"
              autocomplete="off"
              spellcheck="false"
            />
          </label>
          <label class="field" for="cfg-timezone">
            <span>时区（IANA 名称）</span>
            <input
              id="cfg-timezone"
              v-model="form.timezone"
              type="text"
              placeholder="Asia/Shanghai"
              autocomplete="off"
              spellcheck="false"
            />
          </label>
          <label class="field" for="cfg-max-unlocks">
            <span>单次解锁上限（含冲刺补解，恒定生效）</span>
            <input id="cfg-max-unlocks" v-model.number="form.max_unlocks_per_run" type="number" min="1" max="50" />
          </label>
          <div class="field">
            <label for="cfg-proxy">代理（留空直连；PICIX_PROXY 优先）</label>
            <div class="row proxy-row">
              <input
                id="cfg-proxy"
                v-model="form.proxy"
                type="text"
                placeholder="设了 PICIX_PROXY 时此处不生效"
                autocomplete="off"
                spellcheck="false"
              />
              <button type="button" class="btn small proxy-test-button" :disabled="testingProxy" @click="testProxy">
                {{ testingProxy ? "测试中…" : "测试" }}
              </button>
            </div>
            <div v-if="proxyTestResult" :class="['alert', 'proxy-result', proxyTestResult.ok ? 'ok' : 'err']" role="status">
              {{ proxyTestResult.ok
                ? `连通正常（HTTP ${proxyTestResult.status_code}，${proxyTestResult.elapsed_ms}ms）· ${proxyTestResult.proxy}`
                : `连通失败 · ${proxyTestResult.proxy} · ${proxyTestResult.error}` }}
            </div>
          </div>
        </div>
        <p class="muted config-note">
          会话失效自动恢复在上方「Telegram 连接」卡配置（开启后请勿与浏览器同时使用站点，会互顶会话）。
        </p>

        <h4 class="template-heading">任务模板（预设加载，加载后可再改）</h4>
        <div class="template-options">
          <label class="template-card">
            <input v-model="template" name="tpl" type="radio" value="keepalive" @change="applyTemplate('keepalive')" />
            <div class="template-body">
              <strong>最低保号</strong>
              <span class="muted">只领每日解锁任务 + 解锁 1 部，不碰商城</span>
            </div>
          </label>
          <label class="template-card">
            <input v-model="template" name="tpl" type="radio" value="daily" @change="applyTemplate('daily')" />
            <div class="template-body">
              <strong>每日任务</strong>
              <span class="muted">领全部任务 → 商城 → 按缺口解锁</span>
            </div>
          </label>
          <label class="template-card">
            <input v-model="template" name="tpl" type="radio" value="custom" />
            <div class="template-body">
              <strong>自定义</strong>
              <span class="muted">保留当前配置，下面手动微调</span>
            </div>
          </label>
        </div>
      </section>

      <section id="sec-unlock" class="config-section card">
        <h3><span class="sec-badge num">04</span>解锁策略</h3>
        <div class="grid config-grid">
          <label class="field" for="cfg-monthly-pace">
            <span>月度解锁节奏（部/天，0–5）</span>
            <input id="cfg-monthly-pace" v-model.number="form.monthly_unlocks_per_day" type="number" min="0" max="5" />
          </label>
        </div>
        <p class="muted config-note">
          解锁决策：每日任务未完成解 1 部 + 月度任务未完成按「月度节奏」解 X 部（0 =
          月度只靠每日任务搭车推进）；两者合计受「单次解锁上限」约束。月度截止前 3
          天若有缺口会自动冲刺补解（仍受上限约束）并推送提醒。
        </p>
        <h4>解锁片单（按顺序解锁未解锁影片）</h4>
        <div class="row lists-summary">
          <span v-if="lists.length" class="muted">已解析 {{ lists.length }} 个片单，已选 {{ unlockListIds.length }} 个</span>
          <span v-else-if="listsDisplay.length" class="muted">尚未解析片单，当前保留 {{ unlockListIds.length }} 个已保存选择</span>
          <span v-else class="muted">尚未解析片单，请点下方「总解析」</span>
        </div>
        <div v-if="listsDisplay.length" class="grid list-grid">
          <label v-for="l in listsDisplay" :key="l.id" class="list-option">
            <input type="checkbox" :checked="unlockListIds.includes(l.id)" @change="toggleList(l.id)" />
            <span>{{ l.name }}</span>
            <span v-if="l.subscribed" class="badge plain">订阅</span>
          </label>
        </div>
        <p v-else class="muted">登录后点下方「总解析」拉取我的片单后选择解锁来源。顺序即勾选顺序对应的片单顺序（列表顺序）。</p>
      </section>

      <section id="sec-tasks" class="config-section card">
        <div class="section-title">
          <h3><span class="sec-badge num">05</span>自动领取的任务</h3>
          <span v-if="tasksSource" class="muted">{{ tasksSource }}</span>
        </div>
        <div class="row task-drop-area">
          <button
            type="button"
            class="btn small"
            :disabled="!availableCodes.length"
            :aria-expanded="taskDropOpen"
            @click="taskDropOpen = !taskDropOpen"
          >
            从站点任务中选择（已选 {{ acceptCodes.length }}）{{ taskDropOpen ? "▲" : "▼" }}
          </button>
          <div v-if="taskDropOpen" class="task-menu">
            <label v-for="c in availableCodes" :key="c" class="task-option">
              <input type="checkbox" :checked="acceptCodes.includes(c)" @change="toggleTask(c)" />
              <span>{{ taskLabel(c) }}</span>
            </label>
            <div v-if="!availableCodes.length" class="muted">暂无任务，请先总解析</div>
          </div>
        </div>
        <div v-if="acceptCodes.length" class="row selected-tasks">
          <span v-for="c in acceptCodes" :key="c" class="badge plain task-tag">
            {{ taskLabel(c) }}
            <button type="button" class="task-tag-x" :aria-label="'移除 ' + taskLabel(c)" @click="removeTask(c)">×</button>
          </span>
        </div>
        <p class="muted">
          选中后每日运行时自动领取；片单类任务（M_UL_ML_*）需同时配置上方解锁片单。
        </p>
      </section>

      <section id="sec-mall" class="config-section card">
        <h3><span class="sec-badge num">06</span>商城固定购买</h3>
        <label class="mall-toggle">
          <input v-model="form.mall_enabled" type="checkbox" />
          <span>本轮资源包次数不够时自动购买下面的固定商品</span>
        </label>
        <label class="field mall-field" for="cfg-mall-good">
          <span>固定购买商品</span>
          <select id="cfg-mall-good" v-model.number="form.mall_good_id" :disabled="!goods.length">
            <option :value="0">未设置</option>
            <option v-for="g in goods" :key="g.id" :value="g.id">
              {{ g.name }}（{{ g.price }} 积分<template v-if="g.validDays">，{{ g.validDays }} 天</template>）
            </option>
          </select>
        </label>
        <p v-if="!goods.length" class="muted">登录后可拉取商品列表。</p>
        <p class="muted">
          开关开启且可用资源包剩余次数不够本轮解锁计划时执行购买。
          支付请求每轮只发一次；买没买成以下一轮的资源包列表为准，列表里已有新包就不再买。
        </p>
      </section>

      <section id="sec-parse" class="config-section card">
        <div class="row parse-header">
          <div class="row parse-meta">
            <h3><span class="sec-badge num">07</span>站点数据解析</h3>
            <span class="badge plain num">任务 {{ availableCodes.length }}</span>
            <span class="badge plain num">片单 {{ lists.length }}</span>
            <span class="badge plain num">商品 {{ goods.length }}</span>
            <span v-if="lastParseAt" class="muted num">上次解析 {{ new Date(lastParseAt).toLocaleTimeString() }}</span>
          </div>
          <button type="button" class="btn primary small" :disabled="parsing" @click="parseAll">
            {{ parsing ? "解析中…" : "总解析" }}
          </button>
        </div>
      </section>
    </div>

    <div class="save-bar save-bar-sticky">
      <div class="save-status">
        <div v-if="error" class="alert err save-message" role="alert">{{ error }}</div>
        <div v-if="saved" class="alert ok save-message" role="status">已保存，调度已生效</div>
        <span v-else-if="!error" class="muted save-hint">修改后点击右侧按钮生效</span>
      </div>
      <button type="button" class="btn primary" :disabled="saving" @click="save">
        {{ saving ? "保存中…" : "保存配置" }}
      </button>
    </div>
  </div>
</template>

<style scoped>
.config-layout {
  display: grid;
  grid-template-columns: 1fr;
  gap: var(--space-4);
}
.config-sections {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  min-width: 0;
}
.config-section.card {
  margin-bottom: 0;
}
.config-anchor-nav {
  display: none;
}
@media (min-width: 67.5rem) {
  .config-layout {
    grid-template-columns: minmax(0, 12.25rem) minmax(0, 1fr);
    align-items: start;
  }
  .config-anchor-nav {
    position: sticky;
    top: calc(var(--space-3) + var(--topbar-offset));
    display: flex;
    flex-direction: column;
    gap: var(--space-1);
    padding: var(--space-2);
    background: var(--color-surface);
    border: var(--border-width-thin) solid var(--color-border-subtle);
    border-radius: var(--radius-lg);
    box-shadow: var(--shadow-card), var(--card-highlight);
  }
}
.anchor-link {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  color: var(--color-text-muted);
  font-size: var(--font-sm);
  text-decoration: none;
  border-left: 0.125rem solid transparent;
  border-radius: var(--radius-md);
  transition: color 0.15s ease, background-color 0.15s ease, border-color 0.15s ease;
}
.anchor-link:hover {
  color: var(--color-text);
  background: var(--color-surface-hover);
}
.anchor-link.active {
  color: var(--color-accent-strong);
  background: var(--color-accent-muted);
  border-left-color: var(--color-accent-strong);
  font-weight: var(--weight-semibold);
}
.anchor-num {
  color: var(--color-text-muted);
  font-size: var(--font-xs);
  opacity: 0.75;
}
.anchor-link.active .anchor-num {
  color: var(--color-accent-strong);
  opacity: 1;
}
.sec-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 1.5rem;
  margin-right: var(--space-2);
  padding: 0.1rem var(--space-1);
  color: var(--color-accent-strong);
  font-size: var(--font-xs);
  font-weight: var(--weight-semibold);
  background: var(--color-accent-muted);
  border: var(--border-width-thin) solid var(--color-accent-border);
  border-radius: var(--radius-sm);
  vertical-align: middle;
}
.config-section {
  scroll-margin-top: calc(var(--space-3) + var(--topbar-offset));
}
.save-bar-sticky {
  position: sticky;
  bottom: 0;
  z-index: 20;
  grid-column: 1 / -1;
  margin-top: var(--space-2);
  padding: var(--space-3) var(--space-4);
  background: var(--color-surface-glass);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: var(--border-width-thin) solid var(--color-border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-lg), var(--card-highlight);
}
@media (min-width: 67.5rem) {
  .save-bar-sticky {
    grid-column: 2 / -1;
  }
}
.save-status {
  min-width: 0;
}
.save-hint {
  font-size: var(--font-sm);
}
.config-grid { grid-template-columns: repeat(auto-fit, minmax(var(--size-grid-min), 1fr)); align-items: end; }
.proxy-row { align-items: stretch; flex-wrap: nowrap; }
.proxy-row input { min-width: 0; }
.proxy-test-button { white-space: nowrap; }
.proxy-result { margin: var(--space-2) 0 0; }
.config-note { margin-top: 0; }
.template-heading { margin-top: var(--space-5); }
.template-options {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(var(--size-grid-min), 1fr));
  gap: var(--space-3);
}
.template-card {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  padding: var(--space-3);
  background: var(--color-surface-raised);
  border: var(--border-width-thin) solid var(--color-border);
  border-radius: var(--radius-md);
  cursor: pointer;
  transition: border-color 0.16s ease, background-color 0.16s ease, box-shadow 0.16s ease;
}
.template-card:hover {
  background: var(--color-surface-hover);
  border-color: var(--color-accent-border-strong);
}
.template-card:has(input:checked) {
  background: var(--color-accent-muted);
  border-color: var(--color-accent);
  box-shadow: var(--card-highlight);
}
.template-card input {
  width: auto;
  margin-top: 0.2rem;
}
.template-body {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}
.mall-toggle,
.task-option { display: flex; gap: var(--space-2); align-items: center; cursor: pointer; }
.mall-toggle input,
.task-option input,
.list-option input { width: auto; }
.lists-summary { margin-bottom: var(--space-3); }
.list-grid { grid-template-columns: repeat(auto-fill, minmax(var(--size-list-min), 1fr)); }
.list-option {
  display: flex;
  gap: var(--space-2);
  align-items: center;
  padding: var(--space-2) var(--space-3);
  color: var(--color-text-secondary);
  background: var(--color-surface-raised);
  border: var(--border-width-thin) solid var(--color-border);
  border-radius: var(--radius-md);
  cursor: pointer;
  transition: background-color 0.15s ease, border-color 0.15s ease;
}
.list-option:hover { background: var(--color-surface-hover); border-color: var(--color-accent); }
.list-option:has(input:checked) { background: var(--color-accent-muted); border-color: var(--color-accent-border-strong); }
.task-drop-area { position: relative; align-items: center; }
.task-menu {
  position: absolute;
  top: calc(100% + var(--space-1));
  left: 0;
  z-index: 30;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: var(--size-dropdown-min);
  max-height: var(--size-dropdown-max);
  overflow: auto;
  padding: var(--space-3);
  background: var(--color-surface-raised);
  border: var(--border-width-thin) solid var(--color-border);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-lg);
}
.selected-tasks { flex-wrap: wrap; margin-top: var(--space-3); }
.mall-toggle { margin-bottom: var(--space-3); }
.mall-field { max-width: var(--size-field-max); }
.parse-header { justify-content: space-between; align-items: center; }
.parse-meta { flex-wrap: wrap; gap: var(--space-2); align-items: center; }
.parse-meta h3 { margin: 0; }
.save-message { margin: 0; }

@media (max-width: 36rem) {
  .proxy-row { flex-wrap: wrap; }
  .proxy-test-button { width: 100%; }
  .task-menu { right: 0; min-width: 0; }
  .save-bar-sticky { padding: var(--space-3); }
}
</style>
