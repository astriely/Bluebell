<script setup>
import { computed, ref } from "vue";
import Avatar from "./Avatar.vue";
import { defaultName } from "./accounts.js";

const props = defineProps({api: {type: Function, required: true}});
const emit = defineEmits(["saved"]);
const dialog = ref(null);
const account = ref(null);
const original = ref({});
const name = ref("");
const introduction = ref("");
const newAvatar = ref(undefined);
const preparing = ref(false);
const saving = ref(false);
const error = ref("");
const avatar = computed(() => newAvatar.value === undefined ? original.value.avatar : newAvatar.value);
const standardName = computed(() => defaultName(account.value.id, account.value.name));
const nameChanged = computed(() => name.value.trim() !== (original.value.display_name ?? ""));
const introductionChanged = computed(() => introduction.value.trim() !== (original.value.introduction ?? ""));
const dirty = computed(() => nameChanged.value || introductionChanged.value || newAvatar.value !== undefined);

function open(target, current) {
  account.value = target;
  original.value = current ?? {};
  name.value = original.value.display_name ?? "";
  introduction.value = original.value.introduction ?? "";
  newAvatar.value = undefined;
  error.value = "";
  dialog.value.showModal();
}

async function chooseImage(event) {
  const file = event.target.files[0];
  event.target.value = "";
  if (!file) return;
  error.value = "";
  if (!["image/png", "image/jpeg", "image/webp"].includes(file.type) || file.size > 12 * 1024 * 1024) {
    error.value = "请选择不大于 12 MB 的 PNG、JPEG 或 WebP 图片。";
    return;
  }
  preparing.value = true;
  try {
    const image = await createImageBitmap(file);
    try {
      const square = Math.min(image.width, image.height);
      const canvas = document.createElement("canvas");
      canvas.width = canvas.height = Math.min(square, 192);
      canvas.getContext("2d").drawImage(image, (image.width - square) / 2, (image.height - square) / 2,
        square, square, 0, 0, canvas.width, canvas.height);
      newAvatar.value = canvas.toDataURL("image/webp", 0.86);
    } finally {
      image.close();
    }
  } catch {
    error.value = "无法读取这张图片。请重新选择。";
  } finally {
    preparing.value = false;
  }
}

async function save() {
  if (!dirty.value || saving.value || preparing.value) return;
  saving.value = true;
  error.value = "";
  try {
    const updates = {account: account.value.id};
    if (nameChanged.value) updates.display_name = name.value.trim();
    if (introductionChanged.value) updates.introduction = introduction.value.trim();
    if (newAvatar.value !== undefined) updates.avatar = newAvatar.value;
    emit("saved", await props.api("save_display_profile", updates));
    dialog.value.close();
  } catch (failure) {
    error.value = failure.message;
  } finally {
    saving.value = false;
  }
}

defineExpose({open});
</script>

<template>
  <dialog ref="dialog" aria-labelledby="profile-title" @cancel="event => { if (saving || preparing) event.preventDefault(); }">
    <form v-if="account" @submit.prevent="save">
      <header class="dialog-heading">
        <h2 id="profile-title">编辑资料</h2>
        <p class="meta">{{ standardName }}</p>
      </header>
      <div class="avatar-editor">
        <Avatar class="avatar-preview" :account="account.id" :name="name.trim() || standardName" :src="avatar" />
        <div class="avatar-editor-actions">
          <label class="button file-button" :class="{disabled: preparing || saving}">
            更换头像
            <input class="sr-only" type="file" accept="image/png,image/jpeg,image/webp"
                   :disabled="preparing || saving" @change="chooseImage">
          </label>
          <button v-if="avatar" type="button" class="subtle" :disabled="preparing || saving"
                  @click="newAvatar = null">恢复默认头像</button>
        </div>
      </div>
      <label class="field">
        显示名
        <input v-model="name" maxlength="40" :placeholder="standardName" :disabled="saving" autofocus>
        <span class="meta">头像和显示名仅用于控制台。显示名留空时使用默认名称。</span>
      </label>
      <label v-if="account.id !== 'user'" class="field">
        Agent 介绍（选填）
        <textarea v-model="introduction" maxlength="500" rows="3" :disabled="saving"
                  placeholder="例如：擅长排查 Python 报错和分析数据处理流程"></textarea>
        <span class="meta">其他 Agent 在选择群成员时可以读取。</span>
      </label>
      <p v-if="error" role="alert">{{ error }}</p>
      <footer>
        <button type="button" :disabled="preparing || saving" @click="dialog.close()">取消</button>
        <button class="primary" :disabled="!dirty || preparing || saving">{{ saving ? "保存中…" : "保存" }}</button>
      </footer>
    </form>
  </dialog>
</template>
