<script setup>
import { computed, nextTick, onMounted, onUnmounted, ref } from "vue";
import { changes } from "../../shared/change_stream.mjs";
import AgentRuntime from "./AgentRuntime.vue";
import AgentSettings from "./AgentSettings.vue";
import Avatar from "./Avatar.vue";
import ProfileEditor from "./ProfileEditor.vue";
import { displayName } from "./accounts.js";

const labels = {active: "活跃", pending: "待删除", deleted: "已删除"};
const me = { id: "user", name: "我", admin: true };
const rooms = ref([]);
const bucket = ref("active");
const selected = ref(null);
const showAgents = ref(true);
const profiles = ref({});
const profileEditor = ref(null);
const agentRuntime = ref(null);
const room = computed(() => rooms.value.find(({id}) => id === selected.value));
const visibleRooms = computed(() => rooms.value.filter(item => item.bucket === bucket.value));
const messages = ref([]);
const scroll = ref(null);
const draft = ref("");
const editor = ref(null);
const mentioned = ref([]);
const mentionQuery = ref(null);
const mentionIndex = ref(0);
const mentionOptions = computed(() => {
  if (!mentionQuery.value) return [];
  const query = mentionQuery.value.text.toLowerCase();
  return room.value?.members.filter(member =>
    member.kind === "agent" && !mentioned.value.some(target => target.id === member.id) &&
    (nameFor(member.id, member.name).toLowerCase().includes(query) || member.id.includes(query))
  ) ?? [];
});
const error = ref("");
const dialog = ref(null);
const dialogError = ref("");
const mode = ref("create");
const name = ref("");
const reason = ref("");
const contacts = ref([]);
const checked = ref([]);
const older = ref(false);
const loadingOlder = ref(false);
const busy = ref(false);
const clock = new Intl.DateTimeFormat("zh-CN", {dateStyle: "short", timeStyle: "short"});
let pending;
let refreshTask;
let refreshRequested = false;
const subscription = new AbortController();
const reconnecting = "与 Bluebell 的连接已中断，正在重连。";

function nameFor(account, fallback) {
  return displayName(profiles.value, account, fallback);
}

function openAgent(agent, chat) {
  agentRuntime.value.open({
    id: agent.id, name: nameFor(agent.id, agent.name), avatar: profiles.value[agent.id]?.avatar,
  }, chat);
}

function mentionText(message) {
  const targets = message.mentions ?? [{id: message.mention, name: message.mention_name}];
  return targets.map(target => "@" + nameFor(target.id, target.name)).join(" ");
}

async function api(action, args = {}) {
  const response = await fetch("/api/" + action, {
    method: "POST", signal: AbortSignal.timeout(8000),
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(args),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

async function attempt(action) {
  try {
    error.value = "";
    await action();
  } catch (failure) {
    error.value = failure.message;
  }
}

async function editProfile(account) {
  await attempt(async () => {
    profiles.value = await api("display_profiles");
    profileEditor.value.open(account, profiles.value[account.id]);
  });
}

async function followChanges(signal) {
  while (!signal.aborted) {
    try {
      for await (const _ of changes("/api/events", me.id, signal)) {
        if (signal.aborted) return;
        await refresh();
        if (error.value === reconnecting) error.value = "";
      }
    } catch {
      if (signal.aborted) return;
    }
    if (!signal.aborted) {
      if (!error.value) error.value = reconnecting;
      await new Promise(resolve => setTimeout(resolve, 1500));
    }
  }
}

async function bottom() {
  await nextTick();
  if (scroll.value) scroll.value.scrollTop = scroll.value.scrollHeight;
}

function refresh() {
  refreshRequested = true;
  refreshTask ??= refreshPending().finally(() => { refreshTask = undefined; });
  return refreshTask;
}

async function refreshPending() {
  while (refreshRequested) {
    refreshRequested = false;
    await refreshSnapshot();
  }
}

async function refreshSnapshot() {
  rooms.value = await api("conversations");
  const chat = room.value;
  if (!chat) return;
  let latest = messages.value.at(-1)?.id ?? 0;
  const follow = scroll.value &&
    scroll.value.scrollHeight - scroll.value.scrollTop - scroll.value.clientHeight < 80;
  while (chat.last_id > latest) {
    const updates = await api("history", {chat: chat.id, after: latest, limit: 100});
    if (selected.value !== chat.id || !updates.length) return;
    const seen = messages.value.at(-1)?.id ?? 0;
    messages.value.push(...updates.filter(item => item.id > seen));
    latest = updates.at(-1).id;
  }
  if (follow) await bottom();
}

async function openRoom(chat) {
  showAgents.value = false;
  selected.value = chat.id;
  bucket.value = chat.bucket;
  messages.value = [];
  older.value = false;
  draft.value = "";
  mentioned.value = [];
  mentionQuery.value = null;
  const history = await api("history", {chat: chat.id});
  if (selected.value !== chat.id) return;
  const last = history.at(-1)?.id ?? 0;
  messages.value = [...history, ...messages.value.filter(message => message.id > last)];
  older.value = history.length === 60;
  await bottom();
}

async function loadOlder() {
  const chat = selected.value;
  const before = messages.value[0]?.id;
  if (loadingOlder.value || !before) return;
  loadingOlder.value = true;
  try {
    const history = await api("history", {chat, before});
    if (selected.value !== chat || messages.value[0]?.id !== before || !scroll.value) return;
    const height = scroll.value.scrollHeight;
    messages.value.unshift(...history);
    older.value = history.length === 60;
    await nextTick();
    if (selected.value === chat && scroll.value) scroll.value.scrollTop += scroll.value.scrollHeight - height;
  } finally {
    loadingOlder.value = false;
  }
}

function updateMention(event) {
  if (event.isComposing) return;
  const {value, selectionStart, selectionEnd} = event.currentTarget;
  const match = selectionStart === selectionEnd &&
    value.slice(0, selectionStart).match(/(?<![\w.@＠])[@＠]([^@＠\r\n]*)$/u);
  mentionQuery.value = match ? {start: match.index, end: selectionStart, text: match[1].trim()} : null;
  mentionIndex.value = 0;
}

async function chooseMention(member) {
  const {start, end} = mentionQuery.value;
  mentioned.value = [...mentioned.value, member];
  draft.value = draft.value.slice(0, start) + draft.value.slice(end);
  mentionQuery.value = null;
  await nextTick();
  editor.value?.focus();
  editor.value?.setSelectionRange(start, start);
}

function removeMention(account) {
  mentioned.value = mentioned.value.filter(member => member.id !== account);
  editor.value?.focus();
}

function handleEditorKey(event) {
  if (event.isComposing || event.keyCode === 229) return;
  const plainEnter = event.key === "Enter" && !event.shiftKey && !event.ctrlKey &&
    !event.altKey && !event.metaKey;
  if (mentionQuery.value && event.key === "Escape") {
    event.preventDefault();
    mentionQuery.value = null;
  } else if (mentionQuery.value && ["ArrowDown", "ArrowUp"].includes(event.key)) {
    const count = mentionOptions.value.length;
    if (!count) return;
    event.preventDefault();
    const step = event.key === "ArrowDown" ? 1 : -1;
    mentionIndex.value = (mentionIndex.value + step + count) % count;
    document.getElementById("mention-option-" + mentionIndex.value)?.scrollIntoView({block: "nearest"});
  } else if (plainEnter) {
    event.preventDefault();
    if (!mentionQuery.value) {
      void send();
    } else {
      const member = mentionOptions.value[mentionIndex.value];
      if (member) void chooseMention(member);
      else mentionQuery.value = null;
    }
  }
}

async function send() {
  const body = draft.value.trim();
  const chat = selected.value;
  if (!body || busy.value) return;
  const recipients = mentioned.value;
  const mention = recipients.map(member => member.id);
  if (pending?.body !== body || pending.chat !== chat ||
      (pending.mention?.join(",") ?? "") !== mention.join(",")) {
    pending = {chat, body, mention: mention.length ? mention : undefined, request_id: crypto.randomUUID()};
  }
  busy.value = true;
  try {
    await attempt(async () => {
      await api("send_message", pending);
      pending = undefined;
      if (selected.value === chat) {
        if (draft.value.trim() === body && mentioned.value === recipients) {
          draft.value = "";
          mentioned.value = [];
          mentionQuery.value = null;
        }
        await bottom();
      }
    });
  } finally {
    busy.value = false;
  }
}

async function showContacts(action) {
  const existing = action === "invite" ? room.value.members : [];
  contacts.value = (await api("contacts")).filter(person => !existing.some(m => m.id === person.id));
  mode.value = action;
  checked.value = [];
  name.value = "";
  reason.value = "";
  dialogError.value = "";
  dialog.value.showModal();
}

async function submitGroup() {
  if (!checked.value.length) {
    dialogError.value = "请选择联系人。";
    return;
  }
  if (busy.value) return;
  busy.value = true;
  try {
    let chat = selected.value;
    if (mode.value === "create") {
      const result = await api("create_group", {name: name.value, reason: reason.value, members: checked.value});
      chat = result.id;
    } else {
      await api("invite", {chat, members: checked.value});
    }
    await refresh();
    dialog.value.close();
    await openRoom(rooms.value.find(item => item.id === chat));
  } catch (failure) {
    dialogError.value = failure.message;
  } finally {
    busy.value = false;
  }
}

async function move(target) {
  if (target === "deleted" && !window.confirm("将群聊移到「已删除」？磁盘记录会保留。")) return;
  const chat = selected.value;
  await api("move_chat", {chat, bucket: target});
  await refresh();
  if (selected.value === chat) bucket.value = target;
}

onMounted(() => {
  void attempt(async () => { profiles.value = await api("display_profiles"); });
  void followChanges(subscription.signal);
});
onUnmounted(() => subscription.abort());
</script>

<template>
  <main class="workspace">
    <aside class="sidebar">
      <div class="brand"><span class="mark" aria-hidden="true">✿</span> Bluebell</div>
      <button class="overview-link" :aria-current="showAgents ? 'page' : undefined" @click="showAgents = true">
        Agent 管理
      </button>
      <nav class="rooms-nav" aria-label="群聊">
        <header class="sidebar-heading">
          <h2>群聊</h2>
          <button class="subtle" @click="attempt(() => showContacts('create'))">＋ 新建群聊</button>
        </header>
        <div class="buckets" aria-label="群聊分类">
          <button v-for="(label, key) in labels" :key="key" :aria-pressed="bucket === key"
                  @click="bucket = key; selected = null; showAgents = false">{{ label }}</button>
        </div>
        <div id="rooms">
          <button v-for="item in visibleRooms" :key="item.id" :aria-current="!showAgents && selected === item.id"
                  @click="attempt(() => openRoom(item))">{{ item.name }}</button>
          <p v-if="!visibleRooms.length" class="meta">暂无群聊</p>
        </div>
      </nav>
      <button class="identity" aria-label="编辑我的资料" @click="editProfile(me)">
        <Avatar :account="me.id" :name="nameFor(me.id, me.name)" :src="profiles[me.id]?.avatar" />
        <span class="identity-label">
          <strong>{{ nameFor(me.id, me.name) }}</strong>
          <span class="meta">我的资料</span>
        </span>
        <span class="identity-arrow" aria-hidden="true">›</span>
      </button>
    </aside>
    <section class="conversation" :aria-label="showAgents ? 'Agent 管理' : '聊天'">
      <AgentSettings v-if="showAgents" :api="api" :profiles="profiles" :me="me"
                     @edit-profile="editProfile" @agent-runtime="openAgent" />
      <div v-else-if="!room" class="empty"><h1>选择或创建群聊</h1></div>
      <div v-else class="thread">
        <header>
          <div>
            <h1>{{ room.name }}</h1>
            <ul class="room-members" aria-label="群成员">
              <li v-for="member in room.members" :key="member.id" :class="{'agent-member': member.kind === 'agent'}">
                <component :is="member.kind === 'agent' ? 'button' : 'span'" class="member-identity"
                           :type="member.kind === 'agent' ? 'button' : undefined"
                           :aria-label="member.kind === 'agent' ? nameFor(member.id, member.name) + ' 的群聊设置和 session' : undefined"
                           @click="member.kind === 'agent' && openAgent(member, room)">
                  <Avatar :account="member.id" :name="nameFor(member.id, member.name)" :src="profiles[member.id]?.avatar" />
                  {{ nameFor(member.id, member.name) }}
                </component>
              </li>
            </ul>
            <p v-if="room.reason" class="meta room-reason">{{ room.reason }}</p>
          </div>
          <div class="room-actions">
            <button v-if="room.bucket !== 'deleted' && room.owner === me.id"
                    @click="attempt(() => showContacts('invite'))">邀请成员</button>
            <button v-if="room.bucket === 'active'" @click="attempt(() => move('pending'))">标为待删除</button>
            <button v-if="me.admin && room.bucket === 'pending'" @click="attempt(() => move('deleted'))">删除群聊</button>
            <button v-if="me.admin && room.bucket !== 'active'" @click="attempt(() => move('active'))">移回活跃</button>
          </div>
        </header>
        <div ref="scroll" class="scroll">
          <p v-if="!room.member" class="meta">只读查看</p>
          <p v-for="issue in room.delivery_errors" :key="issue.account" class="meta" role="status">
            {{ nameFor(issue.account, room.members.find(member => member.id === issue.account)?.name) }} · {{ issue.message }}
          </p>
          <button v-if="older" id="older" :disabled="loadingOlder" @click="attempt(loadOlder)">查看更早消息</button>
          <ol id="messages" aria-label="聊天记录">
            <li v-for="message in messages" :key="message.id" class="message"
                :class="{mine: message.sender === me.id}">
              <button v-if="message.sender !== me.id" class="avatar-trigger" type="button"
                      :aria-label="nameFor(message.sender, message.sender_name) + ' 的群聊设置和 session'"
                      @click="openAgent({id: message.sender, name: message.sender_name}, room)">
                <Avatar :account="message.sender" :name="nameFor(message.sender, message.sender_name)"
                        :src="profiles[message.sender]?.avatar" />
              </button>
              <Avatar v-else :account="message.sender" :name="nameFor(message.sender, message.sender_name)"
                      :src="profiles[message.sender]?.avatar" />
              <div class="message-content">
                <p class="message-caption">
                  <strong>{{ nameFor(message.sender, message.sender_name) }}</strong>
                  <time class="meta" :datetime="message.sent_at">{{ clock.format(new Date(message.sent_at)) }}</time>
                </p>
                <p class="bubble"><strong v-if="message.mention">{{ mentionText(message) }}{{ " " }}</strong>{{ message.body }}</p>
              </div>
            </li>
          </ol>
        </div>
        <form v-if="room.member && room.bucket !== 'deleted'" class="composer" @submit.prevent="send">
          <div class="composer-input">
            <div v-if="mentionQuery" class="mention-menu">
              <ul v-if="mentionOptions.length" id="mention-options" role="listbox" aria-label="选择要 @ 的 Agent">
                <li v-for="(member, index) in mentionOptions" :id="'mention-option-' + index" :key="member.id"
                    role="option" :aria-selected="index === mentionIndex"
                    @mousedown.prevent @click="chooseMention(member)">
                  <Avatar :account="member.id" :name="nameFor(member.id, member.name)" :src="profiles[member.id]?.avatar" />
                  {{ nameFor(member.id, member.name) }}
                </li>
              </ul>
              <p v-else class="meta" role="status">没有匹配的 Agent</p>
            </div>
            <div v-if="mentioned.length" class="mention-chips" aria-label="本条消息的接收者">
              <button v-for="member in mentioned" :key="member.id" type="button"
                      :aria-label="'移除 @' + nameFor(member.id, member.name)"
                      @click="removeMention(member.id)">
                @{{ nameFor(member.id, member.name) }} <span aria-hidden="true">×</span>
              </button>
            </div>
            <label class="sr-only" for="body">消息</label>
            <textarea id="body" ref="editor" v-model="draft" placeholder="发送消息，@ 提及 Agent" maxlength="12000" rows="1"
                      aria-autocomplete="list" :aria-controls="mentionOptions.length ? 'mention-options' : undefined"
                      :aria-activedescendant="mentionOptions.length ? 'mention-option-' + mentionIndex : undefined"
                      @input="updateMention" @click="updateMention" @blur="mentionQuery = null" @keydown="handleEditorKey"
                      @keyup.left="updateMention" @keyup.right="updateMention" @keyup.home="updateMention"
                      @keyup.end="updateMention"></textarea>
            <button class="composer-send" type="submit" aria-label="发送消息" title="发送消息" :disabled="busy || !draft.trim()">
              <span aria-hidden="true">↑</span>
            </button>
          </div>
        </form>
      </div>
      <p id="status" role="status">{{ error }}</p>
    </section>
    <AgentRuntime ref="agentRuntime" :api="api" />
    <ProfileEditor ref="profileEditor" :api="api" @saved="profiles = $event" />
    <dialog ref="dialog" aria-labelledby="group-dialog-title">
      <form @submit.prevent="submitGroup">
        <h2 id="group-dialog-title">{{ mode === "create" ? "新建群聊" : "邀请成员" }}</h2>
        <label v-if="mode === 'create'" class="field">群名称（选填）<input v-model="name" maxlength="80"></label>
        <label v-if="mode === 'create'" class="field">创建目的（选填）<input v-model="reason" maxlength="1000"></label>
        <fieldset><legend>联系人</legend>
          <div id="contacts">
            <label v-for="person in contacts" :key="person.id">
              <input v-model="checked" type="checkbox" :value="person.id">
              <Avatar :account="person.id" :name="nameFor(person.id, person.name)" :src="profiles[person.id]?.avatar" />
              <span>{{ nameFor(person.id, person.name) }}</span>
            </label>
            <p v-if="!contacts.length">没有可选联系人</p>
          </div>
        </fieldset>
        <p v-if="dialogError" role="alert">{{ dialogError }}</p>
        <footer><button type="button" @click="dialog.close()">取消</button><button class="primary" :disabled="busy">确认</button></footer>
      </form>
    </dialog>
  </main>
</template>
