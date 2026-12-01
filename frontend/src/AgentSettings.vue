<script setup>
import { computed, onMounted, ref } from "vue";
import Avatar from "./Avatar.vue";
import { defaultName, displayName } from "./accounts.js";

const props = defineProps({
  api: {type: Function, required: true},
  profiles: {type: Object, required: true},
  me: {type: Object, required: true},
});
const emit = defineEmits(["edit-profile", "agent-runtime"]);
const agents = ref([]);
const busy = ref(true);
const error = ref("");
const installedCount = computed(() => agents.value.filter(agent => agent.installed).length);
const enabledCount = computed(() => agents.value.filter(agent => agent.enabled).length);

function nameFor(account) {
  return displayName(props.profiles, account.id, account.name);
}

async function update(action, args) {
  busy.value = true;
  error.value = "";
  try {
    agents.value = await props.api(action, args);
  } catch (failure) {
    error.value = failure.message;
  } finally {
    busy.value = false;
  }
}

onMounted(() => update("agent_settings"));
</script>

<template>
  <div class="agent-settings">
    <div class="settings-content">
      <header class="settings-header">
        <h1>Agent 管理</h1>
      </header>

      <section class="my-profile surface" aria-label="我的资料">
        <div class="account-heading">
          <Avatar :account="me.id" :name="nameFor(me)" :src="profiles[me.id]?.avatar" />
          <div class="account-label">
            <h2>{{ nameFor(me) }}</h2>
            <p class="meta">我的资料</p>
          </div>
        </div>
        <button aria-label="编辑我的资料" @click="emit('edit-profile', me)">编辑资料</button>
      </section>

      <section class="agent-directory" aria-labelledby="agent-directory-title">
        <header class="directory-header">
          <div>
            <h2 id="agent-directory-title">本机 Agent</h2>
            <p v-if="agents.length" class="meta">已检测到 {{ installedCount }} 个 · 已启用 {{ enabledCount }} 个</p>
          </div>
          <button :disabled="busy" @click="update('agent_settings', {rescan: true})">重新检测</button>
        </header>
        <p v-if="error" role="alert">{{ error }}</p>
        <p v-if="busy && !agents.length" class="meta" role="status">正在读取 Agent 状态…</p>
        <ul v-if="agents.length" class="agent-list" :aria-busy="busy">
          <li v-for="agent in agents" :key="agent.id" class="agent-card surface">
            <div class="agent-card-header">
              <div class="account-heading">
                <button type="button" class="avatar-trigger" :aria-label="'设置 ' + nameFor(agent) + ' 的默认模型'"
                        @click="emit('agent-runtime', agent)">
                  <Avatar :account="agent.id" :name="nameFor(agent)" :src="profiles[agent.id]?.avatar" />
                </button>
                <div class="account-label">
                  <h3>{{ nameFor(agent) }}</h3>
                  <p class="meta" :title="agent.id">
                    {{ profiles[agent.id]?.display_name ? defaultName(agent.id, agent.name) : agent.id }}
                  </p>
                </div>
              </div>
              <span class="detection" :class="{installed: agent.installed}">
                {{ agent.installed ? "已检测到" : "未检测到" }}
              </span>
            </div>
            <p v-if="profiles[agent.id]?.introduction" class="agent-introduction meta">{{ profiles[agent.id].introduction }}</p>
            <div class="agent-card-actions">
              <button class="subtle" :aria-label="'编辑 ' + defaultName(agent.id, agent.name) + ' 的资料'"
                      @click="emit('edit-profile', agent)">编辑资料</button>
              <button class="agent-toggle" role="switch" :aria-checked="agent.enabled"
                      :aria-label="'启用 ' + defaultName(agent.id, agent.name)" :disabled="busy"
                      @click="update('set_agent_enabled', {agent: agent.id, enabled: !agent.enabled})">
                <span class="switch-thumb" aria-hidden="true"></span>
                {{ agent.enabled ? "已启用" : "已停用" }}
              </button>
            </div>
          </li>
        </ul>
        <p v-if="agents.some(agent => !agent.installed)" class="meta scan-note">自定义安装路径漏检时，也可以手动启用。</p>
      </section>
    </div>
  </div>
</template>
