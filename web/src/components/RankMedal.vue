<script setup lang="ts">
/** 排行名次：前三名是金、银、铜奖牌（冠军多一顶皇冠），其余显示数字。 */
import { computed } from 'vue'

const props = defineProps<{ rank: number }>()
const tier = computed(() => (['gold', 'silver', 'bronze'] as const)[props.rank - 1])
</script>
<template>
  <svg
    v-if="tier"
    class="rank-medal"
    :class="tier"
    viewBox="0 -1 32 41"
    width="28"
    height="36"
    role="img"
    :aria-label="String(rank)"
  >
    <path
      class="ribbon"
      d="M9 24 5.5 38l5.2-2.2L14 39.5 17 27z"
    />
    <path
      class="ribbon"
      d="M23 24l3.5 14-5.2-2.2L18 39.5 15 27z"
    />
    <path
      v-if="rank === 1"
      class="crown"
      d="M10 8 8.8 1l4 2.6L16-.5l3.2 4.1 4-2.6L22 8z"
    />
    <!-- 十二瓣花边：三个同心正方形错开 30 度。 -->
    <g class="edge">
      <rect
        v-for="angle in [0, 30, 60]"
        :key="angle"
        x="7"
        y="10"
        width="18"
        height="18"
        rx="2.5"
        :transform="`rotate(${angle} 16 19)`"
      />
    </g>
    <circle
      class="face"
      cx="16"
      cy="19"
      r="8.6"
    />
    <path
      class="shine"
      d="M9.6 19A6.4 6.4 0 0 1 16 12.6"
    />
    <text
      x="16"
      y="23.2"
      text-anchor="middle"
    >{{ rank }}</text>
  </svg>
  <span
    v-else
    class="rank-number"
  >{{ rank }}</span>
</template>
<style scoped>
.rank-medal { display: block; margin: -4px 0; }
.rank-number { display: inline-block; width: 28px; text-align: center; color: var(--cm-muted); font-variant-numeric: tabular-nums; }
.gold { --edge: #e2a012; --face: #ffd454; --ink: #7a4b00; --ribbon: #d64545; }
.silver { --edge: #94a1b2; --face: #dfe5ec; --ink: #445164; --ribbon: #4a78c9; }
.bronze { --edge: #b06a35; --face: #e6a672; --ink: #653312; --ribbon: #3f8f6b; }
.edge, .crown { fill: var(--edge); }
.face { fill: var(--face); }
.ribbon { fill: var(--ribbon); }
.shine { fill: none; stroke: #fff; stroke-width: 1.6; stroke-linecap: round; opacity: .75; }
text { fill: var(--ink); font-size: 12px; font-weight: 800; }
</style>
