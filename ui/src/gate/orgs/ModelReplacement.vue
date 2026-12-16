<script setup lang="ts">
import { computed } from 'vue'
import type { Route, ModelFallback } from './types'

const props = defineProps<{ route: Route; selected: string[]; available: string[] }>()
const rule = computed(() => props.route.modelFallback ?? { enabled: true, defaultModel: '', replacements: {} as Record<string, string> })
const sources = computed(() => [...new Set([...props.selected, ...Object.keys(rule.value.replacements)])])
const targets = computed(() => props.selected.filter(m => props.available.includes(m)))
const matching = (src: string) => Object.prototype.hasOwnProperty.call(rule.value.replacements, src) ? rule.value.replacements[src] : ''

function update(patch: Partial<ModelFallback>) {
  props.route.modelFallback = { ...rule.value, ...patch }
}
function replace(src: string, value: string) {
  const others = Object.entries(rule.value.replacements).filter(([id]) => id !== src)
  if (value) others.push([src, value])
  update({ replacements: Object.fromEntries(others) })
}
</script>

<template>
  <details class="fallback">
    <summary>Автозамена выбывших моделей · {{ rule.enabled ? 'включена' : 'выключена' }}</summary>
    <p class="muted hint">Если модель выбыла из каталога, следующее сообщение получит указанная замена.
      Оставьте прежнюю модель в профиле. Снятие галочки отзывает доступ.</p>
    <label><input type="checkbox" :checked="rule.enabled" data-fallback="enabled"
      @change="update({ enabled: ($event.target as HTMLInputElement).checked })" /> Разрешить автозамену на этом маршруте</label>
    <label>Модель по умолчанию
      <select :value="rule.defaultModel" data-fallback="default"
        @change="update({ defaultModel: ($event.target as HTMLSelectElement).value })">
        <option value="">По умолчанию в подписке</option>
        <option v-if="rule.defaultModel && !targets.includes(rule.defaultModel)" :value="rule.defaultModel" disabled>{{ rule.defaultModel }} · недоступна</option>
        <option v-for="name in targets" :key="name" :value="name">{{ name }}</option>
      </select>
    </label>
    <table v-if="sources.length" class="edit">
      <thead><tr><th>Если выбыла</th><th>Заменить на</th></tr></thead>
      <tbody><tr v-for="src in sources" :key="src">
        <td>{{ src }} <span v-if="!selected.includes(src)" class="muted"> · отозвана, удалите правило</span></td>
        <td><select :aria-label="'Замена для ' + src" :data-replace="src" :value="matching(src)"
          @change="replace(src, ($event.target as HTMLSelectElement).value)">
          <option value="">По умолчанию</option>
          <option v-if="matching(src) && !targets.includes(matching(src))" :value="matching(src)" disabled>{{ matching(src) }} · недоступна</option>
          <option v-for="name in targets.filter(x => x !== src)" :key="name" :value="name">{{ name }}</option>
        </select></td>
      </tr></tbody>
    </table>
  </details>
</template>

<style scoped>
.fallback { margin: 12px 0; }
.fallback label { display: flex; align-items: center; gap: 8px; margin: 10px 0; }
</style>
