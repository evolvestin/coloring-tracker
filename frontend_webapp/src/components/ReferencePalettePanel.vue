<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { api } from '../api'

const props = defineProps({
  userBookId: { type: [String, Number], required: true },
  pageId: { type: [String, Number], required: true },
  onAddMarker: { type: Function, default: null },
})

const palettes = ref([])
const loading = ref(false)
const error = ref('')
const expanded = ref(false)
const addedCells = ref(new Set())
const colorCount = computed(() => palettes.value.reduce((total, palette) => total + (palette.cells?.length || 0), 0))
let requestVersion = 0

function cellKey(cell) { return `${cell.position}:${cell.symbol}` }
function cellAdded(cell) { return !!cell.already_added || addedCells.value.has(cellKey(cell)) }
async function addCell(cell) {
  if (cellAdded(cell) || !props.onAddMarker) return
  const result = await props.onAddMarker(cell)
  if (result === 'added' || result === 'already') {
    addedCells.value = new Set(addedCells.value).add(cellKey(cell))
  }
}

async function load({ collapse = false } = {}) {
  const version = ++requestVersion
  loading.value = true
  error.value = ''
  if (collapse) expanded.value = false
  try {
    const result = await api(`/api/tracker/books/${props.userBookId}/pages/${props.pageId}/reference-palette/`)
    if (version === requestVersion) {
      palettes.value = result.palettes || []
      addedCells.value = new Set(palettes.value.flatMap(palette => palette.cells || []).filter(cell => cell.already_added).map(cellKey))
    }
  } catch (err) {
    if (version === requestVersion) error.value = err.message
  } finally {
    if (version === requestVersion) loading.value = false
  }
}

async function refresh() {
  addedCells.value = new Set()
  await load()
}
watch(() => [props.userBookId, props.pageId], () => {
  addedCells.value = new Set()
  load({ collapse: true })
})
defineExpose({ refresh })
onMounted(() => load({ collapse: true }))
</script>

<template>
  <section class="reference-palette-panel" aria-label="Справочная легенда книги">
    <p v-if="loading" class="palette-muted">Загружаем данные книги…</p>
    <p v-else-if="error" class="form-error" role="alert">{{ error }}</p>
    <p v-else-if="!palettes.length" class="reference-palette-empty">Для этой страницы нет готовой палитры книги.</p>
    <template v-else>
      <button type="button" class="reference-palette-toggle" :aria-expanded="expanded" @click="expanded = !expanded">
        <span><b>Палитра книги</b><small>{{ colorCount }} {{ colorCount === 1 ? 'цвет' : colorCount < 5 ? 'цвета' : 'цветов' }} · готовые данные для сверки</small></span>
        <i aria-hidden="true">{{ expanded ? '⌃' : '⌄' }}</i>
      </button>
      <div v-if="expanded" class="reference-palette-pages">
      <article v-for="palette in palettes" :key="`${palette.page_number}-${palette.variant_name}`" class="reference-palette-page">
        <h4>Страница {{ palette.page_number }}<small v-if="palette.variant_name"> · {{ palette.variant_name }}</small></h4>
        <div class="reference-palette-cells">
          <button v-for="cell in palette.cells" :key="`${cell.position}-${cell.symbol}`" type="button" class="reference-palette-cell" :class="{ 'is-added': cellAdded(cell) }" :disabled="cellAdded(cell) || !cell.top_shade?.brand || !cell.top_shade?.number" :aria-label="cellAdded(cell) ? `${cell.top_shade.brand} ${cell.top_shade.number} уже добавлен в мою палитру` : `Добавить ${cell.top_shade?.brand || ''} ${cell.top_shade?.number || ''} в мою палитру`" @click="addCell(cell)">
            <b>{{ cell.symbol }}</b>
            <i :style="{ backgroundColor: cell.hex || cell.top_shade?.hex || '#fff' }" aria-hidden="true"></i>
            <span v-if="cell.top_shade">{{ cell.top_shade.brand }} · {{ cell.top_shade.number }}<small v-if="cell.top_shade.name">{{ cell.top_shade.name }}</small><small v-if="cellAdded(cell)" class="reference-palette-added-note">В моей палитре</small></span>
            <span v-else>Оттенок не указан</span>
            <strong aria-hidden="true">{{ cellAdded(cell) ? '✓' : '＋' }}</strong>
          </button>
        </div>
      </article>
      </div>
    </template>
  </section>
</template>
