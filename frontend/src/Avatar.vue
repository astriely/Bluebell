<script setup>
import { computed, ref } from "vue";

const props = defineProps({
  account: {type: String, required: true},
  name: {type: String, required: true},
  src: {type: String, default: null},
});
const invalid = ref(null);
const initial = computed(() => Array.from(props.name.trim())[0]?.toLocaleUpperCase() || "?");
</script>

<template>
  <span class="avatar" :data-account="account" aria-hidden="true">
    <img v-if="src && src !== invalid" :src="src" alt="" @error="invalid = src">
    <span v-else>{{ initial }}</span>
  </span>
</template>
