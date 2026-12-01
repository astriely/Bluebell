<script setup>
import { computed, ref } from "vue";
import Avatar from "./Avatar.vue";

const props = defineProps({api: {type: Function, required: true}});
const dialog = ref(null);
const target = ref(null);
const state = ref(null);
const models = ref([]);
const model = ref("");
const effort = ref("");
const busy = ref(false);
const error = ref("");
const feedback = ref("");
const loadingModels = ref(false);
const modelCatalogError = ref("");
let generation = 0;

const isAntigravity = computed(() => target.value?.agent.id === "antigravity");
const isCodex = computed(() => target.value?.agent.id === "codex" || target.value?.agent.id === "codex-vscode");
const isDsh = computed(() => target.value?.agent.id === "dsh");
const clientDefault = computed(() => models.value.find(entry => entry.is_default));
const modelChoice = computed({
  get: () => model.value || clientDefault.value?.id || "",
  set(id) {
    model.value = id === clientDefault.value?.id ? "" : id;
    changeModel();
  },
});
const selected = computed(() => models.value.find(entry => entry.id === modelChoice.value));
const efforts = computed(() => {
  const available = selected.value?.efforts ?? state.value?.efforts ?? [];
  return isCodex.value ? available.filter(level => level !== "ultra" && level !== "persistent") : available;
});
const defaultEffort = computed(() => {
  const clientEffort = model.value ? null : selected.value?.client_default_effort;
  const level = clientEffort ?? selected.value?.default_effort;
  return (isCodex.value || isDsh.value) && efforts.value.includes(level) ? level : "";
});
const effortChoice = computed({
  get: () => effort.value || defaultEffort.value,
  set(level) { effort.value = level === defaultEffort.value ? "" : level; },
});
const manualEffort = computed(() => isDsh.value && models.value.length && !selected.value);
const effortNames = {none: "关闭", off: "关闭", minimal: "最低", low: "低", medium: "中", high: "高",
                     xhigh: "很高", max: "最高", ultra: "Ultra"};

async function open(agent, chat) {
  const current = ++generation;
  target.value = {agent, chat, args: {agent: agent.id, ...(chat ? {chat: chat.id} : {})}};
  state.value = null;
  models.value = [];
  model.value = effort.value = error.value = feedback.value = "";
  modelCatalogError.value = "";
  loadingModels.value = false;
  busy.value = false;
  dialog.value.showModal();
  try {
    const result = await props.api("agent_runtime", target.value.args);
    if (current !== generation) return;
    state.value = result;
    model.value = result.settings.model ?? "";
    effort.value = result.settings.effort ?? "";
    if (result.can_model) {
      loadingModels.value = true;
      const available = await props.api("agent_models", target.value.args);
      if (current !== generation) return;
      models.value = available;
      if (isAntigravity.value) {
        for (const entry of available) {
          const variant = Object.entries(entry.variants ?? {}).find(([, id]) => id === model.value);
          if (variant) {
            model.value = entry.id;
            effort.value = variant[0];
            break;
          }
        }
      }
      if (selected.value?.efforts && !efforts.value.includes(effort.value)) {
        changeModel();
      }
    }
  } catch (failure) {
    if (current !== generation) return;
    if (!state.value) error.value = failure.message;
    else modelCatalogError.value = failure.message;
  } finally {
    if (current === generation) loadingModels.value = false;
  }
}

function changeModel() {
  effort.value = isAntigravity.value ? selected.value?.default_effort ?? "" : "";
}

function save() {
  const modelId = model.value && (selected.value?.variants?.[effort.value] ?? model.value);
  return submit("set_agent_runtime", {model: modelId || null, effort: isAntigravity.value ? null : effort.value || null});
}

async function submit(action, extra = {}) {
  const current = generation;
  busy.value = true;
  error.value = feedback.value = "";
  try {
    await props.api(action, {...target.value.args, ...extra});
    if (current === generation) {
      if (action === "set_agent_runtime") dialog.value.close();
      else feedback.value = action === "open_agent_client" ? "已请求打开客户端。" : "已请求客户端打开 session。";
    }
  } catch (failure) {
    if (current === generation) error.value = failure.message;
  } finally {
    if (current === generation) busy.value = false;
  }
}

defineExpose({open});
</script>

<template>
  <dialog ref="dialog" aria-labelledby="agent-runtime-title" @close="generation++">
    <form v-if="target" @submit.prevent="save">
      <div class="agent-runtime-header">
        <Avatar :account="target.agent.id" :name="target.agent.name" :src="target.agent.avatar" />
        <div>
          <h2 id="agent-runtime-title">{{ target.agent.name }}</h2>
          <p class="meta">{{ target.chat ? target.chat.name : "加入新群聊时的默认设置" }}</p>
        </div>
      </div>
      <p v-if="!state && !error" class="meta" role="status">正在读取设置…</p>
      <template v-if="state?.can_model">
        <section class="runtime-settings" aria-label="模型设置">
          <label class="runtime-setting">
            <span>模型</span>
            <span class="runtime-value">
              <select v-model="modelChoice" :disabled="loadingModels || (!models.length && !model)">
                <option v-if="!clientDefault" value="">客户端默认</option>
                <option v-if="model && !selected" :value="model">{{ model }}（已保存）</option>
                <option v-for="entry in models" :key="entry.id" :value="entry.id">{{ entry.name }}{{ entry.is_default ? '（默认）' : '' }}</option>
              </select>
            </span>
          </label>
          <label class="runtime-setting">
            <span>思考强度</span>
            <span class="runtime-value">
              <input v-if="manualEffort" v-model.trim="effort" maxlength="64" placeholder="客户端默认">
              <select v-else-if="efforts.length" v-model="effortChoice" class="runtime-effort">
                <option v-if="!isAntigravity && !defaultEffort" value="">{{ selected?.default_effort ? '默认 · ' + (effortNames[selected.default_effort] ?? selected.default_effort) : '客户端默认' }}</option>
                <option v-for="level in efforts" :key="level" :value="level">{{ effortNames[level] ?? level }}{{ level === defaultEffort ? '（默认）' : '' }}</option>
              </select>
              <span v-else>{{ model ? '由模型决定' : '客户端默认' }}</span>
            </span>
          </label>
        </section>
        <p v-if="loadingModels" class="meta" role="status">正在读取模型目录…</p>
        <p v-else-if="modelCatalogError" class="meta" role="status">{{ modelCatalogError }}</p>
        <p v-else-if="isDsh && !models.length" class="meta" role="status">等待 DeepSeek Harness 同步模型目录。</p>
        <p v-if="isAntigravity" class="meta">新建 session 时生效。已绑定的 session 在桌面端切换。</p>
        <p v-else-if="target.agent.id === 'claude-code' && target.chat" class="meta">应用于 Bluebell 启动的 Claude Code 轮次。已打开的 VS Code 会话沿用客户端设置。</p>
        <p v-else-if="target.chat" class="meta">应用于 Bluebell 发起的后续轮次。</p>
      </template>
      <p v-else-if="state" class="meta">这个客户端的模型和思考强度在原生界面中设置。</p>
      <section v-if="target.chat && state" class="agent-runtime-session" aria-label="客户端 session">
        <div>
          <strong>客户端 session</strong>
          <p class="meta">{{ state.session ?? "尚未绑定" }}</p>
          <p v-if="state.session && !state.can_open" class="meta">可在桌面端使用此 ID 查找会话。</p>
        </div>
        <button v-if="state.can_open" type="button" :disabled="busy || !state.session"
                @click="submit('open_agent_session')">打开 session</button>
      </section>
      <p v-if="error" role="alert">{{ error }}</p>
      <p v-if="feedback" class="meta" role="status">{{ feedback }}</p>
      <footer>
        <button v-if="state?.can_launch" type="button" :disabled="busy" @click="submit('open_agent_client')">打开桌面端</button>
        <button type="button" @click="dialog.close()">关闭</button>
        <button v-if="state?.can_model" class="primary"
                :disabled="busy || loadingModels || target.chat?.bucket === 'deleted'">保存</button>
      </footer>
    </form>
  </dialog>
</template>
