<script setup lang="ts">
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'

const { t } = useI18n()
const films = [
  { id: 'platform', duration: '02:08' },
  { id: 'checkout', duration: '01:04' },
] as const
const selected = ref<typeof films[number]>()
const failed = ref(false)
const player = ref<HTMLVideoElement>()

function stop() {
  player.value?.pause()
  selected.value = undefined
  failed.value = false
}
</script>

<template>
  <section
    class="cm-panel"
    aria-labelledby="films-title"
  >
    <h3 id="films-title">
      {{ t('films.heading') }}
    </h3>
    <div class="film-grid">
      <button
        v-for="film in films"
        :key="film.id"
        type="button"
        class="film"
        aria-haspopup="dialog"
        :aria-label="t('films.play', { name: t('films.' + film.id), duration: film.duration })"
        @click="selected = film"
      >
        <span class="cover">
          <img
            :src="'/films/' + film.id + '.jpg'"
            alt=""
            width="960"
            height="540"
            loading="lazy"
          >
          <span class="duration">{{ film.duration }}</span>
        </span>
        <strong>{{ t('films.' + film.id) }}</strong>
      </button>
    </div>
    <el-dialog
      :model-value="!!selected"
      :title="selected ? t('films.' + selected.id) : ''"
      width="960px"
      align-center
      append-to-body
      destroy-on-close
      @close="stop"
    >
      <template v-if="selected">
        <video
          ref="player"
          :src="'/films/' + selected.id + '.mp4'"
          :poster="'/films/' + selected.id + '.jpg'"
          :aria-label="t('films.' + selected.id)"
          controls
          autoplay
          playsinline
          @error="failed = true"
        >
          <track
            kind="captions"
            srclang="zh"
            label="中文"
            :src="'/films/' + selected.id + '.vtt'"
          >
        </video>
        <p
          v-if="failed"
          role="alert"
        >
          {{ t('films.failed') }}
        </p>
        <a
          class="download"
          :href="'/films/' + selected.id + '.mp4'"
          :download="'CoreMan-' + selected.id + '.mp4'"
        >{{ t('films.download') }}</a>
      </template>
    </el-dialog>
  </section>
</template>

<style scoped>
.film-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 290px), 1fr));
  gap: 20px;
}
.film {
  min-width: 0;
  background: none;
  border: none;
  padding: 0;
  text-align: left;
  cursor: pointer;
  border-radius: 8px;
  color: var(--cm-text);
}
.cover { position: relative; display: block; }
.cover img {
  display: block;
  width: 100%;
  height: auto;
  border-radius: 8px;
  box-shadow: inset 0 0 0 1px var(--cm-border);
}
.duration {
  position: absolute;
  right: 3%;
  bottom: 5%;
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 4px 10px;
  color: white;
  background: #071d20e6;
  border-radius: 20px;
  font-size: 12px;
  line-height: 18px;
  font-variant-numeric: tabular-nums;
}
.duration::before {
  content: "";
  border-block: 5px solid transparent;
  border-left: 8px solid currentColor;
}
.film strong { display: block; margin-top: 10px; font-size: 14px; line-height: 1.6; }
.film:is(:hover, :focus-visible) { color: var(--el-color-primary); }
.film:is(:hover, :focus-visible) .duration { background: #16756b; }
video {
  width: 100%;
  aspect-ratio: 16 / 9;
  display: block;
  max-height: calc(100dvh - 174px);
  background: #071d20;
}
.download { display: inline-block; margin-top: 12px; }
</style>
