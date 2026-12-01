<template>
  <div v-if="visible" class="task-stage-bar" :class="statusClass">
    <div class="task-stage-bar__head">
      <span class="task-stage-bar__label">{{ statusLabel }}</span>
      <span v-if="currentStage" class="task-stage-bar__current">{{ currentStage }}</span>
      <span v-if="budgetLabel" class="task-stage-bar__budget">{{ budgetLabel }}</span>
    </div>
    <ol v-if="stages.length" class="task-stage-bar__list">
      <li
        v-for="(s, idx) in stages"
        :key="s.stage_id || idx"
        class="task-stage-bar__item"
        :class="{
          'is-current': s.stage_id === currentStage,
          'is-done': isDone(s.stage_id),
        }"
      >
        <span class="dot" />
        <span class="name">{{ s.stage_id }}</span>
      </li>
    </ol>
    <p v-if="waitLabel" class="task-stage-bar__wait">{{ waitLabel }}</p>
    <p v-if="evidenceText" class="task-stage-bar__evidence">已采集：{{ evidenceText }}</p>
    <p v-if="businessArtifactText" class="task-stage-bar__artifacts">{{ businessArtifactText }}</p>
    <p v-if="toolCallText" class="task-stage-bar__tools">调用：{{ toolCallText }}</p>
    <p v-if="runtimeMeta" class="task-stage-bar__runtime">{{ runtimeMeta }}</p>
    <p v-if="retryState" class="task-stage-bar__retry">重试：{{ retryStateLabel }}</p>
    <p v-if="blockReason" class="task-stage-bar__block">{{ blockReason }}</p>
    <p v-if="recoveryHint" class="task-stage-bar__recovery">恢复：{{ recoveryHint }}</p>
    <ul v-if="blockerTags.length" class="task-stage-bar__codes">
      <li
        v-for="tag in blockerTags"
        :key="`${tag.role}-${tag.code}-${tag.step || ''}`"
        :class="{
          'is-root': tag.role === 'root_cause',
          'is-stop': tag.role === 'stop_condition',
          'is-affected': tag.role === 'affected_acceptance',
        }"
      >
        <span v-if="tag.role === 'root_cause'" class="role">主阻塞</span>
        <span v-else-if="tag.role === 'stop_condition'" class="role">停止条件</span>
        <span v-else-if="tag.role === 'affected_acceptance'" class="role">受影响验收</span>
        {{ tag.code }}<template v-if="tag.step"> · {{ tag.step }}</template>
      </li>
    </ul>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import { isNoopCompletedTask } from '../utils/streamUiHelpers';

export interface StageItem {
  stage_id: string;
  goal?: string;
  acceptance?: string;
}

export interface EffectiveConfig {
  expected_business_steps?: number;
  completed_business_steps?: number;
  max_tool_actions?: number;
  used_tool_actions?: number;
  config_version?: number;
  /** tool_prep = 工具准备/权限检查；business_exec = 业务执行 */
  progress_phase?: string;
  phase_label?: string;
  wait_kind?: string;
  wait_label?: string;
  root_cause?: string;
  stop_condition?: string;
  evidence_summary?: {
    text?: string;
    has_discovery?: boolean;
    case_ids?: Array<string | number>;
    urls?: string[];
  } | null;
  tool_call_summary?: { text?: string } | null;
  loop_guard?: {
    no_progress_tool_threshold?: number;
    runtime_git?: string;
    runtime_instance_id?: string;
    threshold_source?: string;
  } | null;
  runtime_git?: string;
  runtime_instance_id?: string;
  no_progress_threshold?: number;
  retry_state?: string;
}

const props = defineProps<{
  taskStatus?: string;
  currentStage?: string;
  stagePlan?: StageItem[];
  acceptance?: Record<string, unknown> | null;
  effectiveConfig?: EffectiveConfig | null;
}>();

const stages = computed(() => props.stagePlan || []);

const visible = computed(
  () => !isNoopCompletedTask(
    props.taskStatus,
    stages.value,
    (props.effectiveConfig || {}) as Record<string, unknown>,
  ) && (
    Boolean(props.taskStatus) ||
    (Boolean(props.currentStage) && stages.value.length > 0)
  )
);

const budgetLabel = computed(() => {
  const cfg = props.effectiveConfig;
  if (!cfg) return '';
  const done = Number(cfg.completed_business_steps ?? 0);
  const exp = Number(cfg.expected_business_steps ?? 0);
  const used = Number(cfg.used_tool_actions ?? 0);
  const maxA = Number(cfg.max_tool_actions ?? 0);
  const modelUsed = Number((cfg as { used_model_calls?: number }).used_model_calls ?? 0);
  const modelMax = Number((cfg as { max_model_calls?: number }).max_model_calls ?? 0);
  if (!exp && !maxA && !modelMax) return '';
  const phase =
    cfg.phase_label ||
    (cfg.progress_phase === 'tool_prep'
      ? '工具准备/权限检查'
      : done <= 0 && used > 0
        ? '工具准备/权限检查'
        : '');
  const bits = [`业务检查点 ${done}/${exp || '—'}`];
  if (maxA || used) bits.push(`工具调用 ${used}/${maxA || '—'}`);
  if (modelMax || modelUsed) bits.push(`模型步骤 ${modelUsed}/${modelMax || '—'}`);
  const core = bits.join(' · ');
  return phase ? `${phase} · ${core}` : core;
});

const statusClass = computed(() => {
  const s = props.taskStatus || '';
  if (s === 'completed' || s === 'task_completed') return props.acceptance?.test_result === 'failed' ? 'is-blocked' : 'is-ok';
  if (s === 'blocked' || s === 'task_blocked') return 'is-blocked';
  if (s === 'cancelling' || s === 'cancelled') return 'is-cancel';
  return 'is-running';
});

const statusLabel = computed(() => {
  const s = props.taskStatus || '';
  const wait = String(
    props.effectiveConfig?.wait_label || props.acceptance?.wait_label || '',
  );
  const waitKind = String(
    props.effectiveConfig?.wait_kind || props.acceptance?.wait_kind || '',
  );
  if (s === 'completed' || s === 'task_completed') return props.acceptance?.test_result === 'failed' ? '已交付 · 用例未通过' : '已完成';
  if ((s === 'blocked' || s === 'task_blocked') && wait) return wait;
  if (s === 'blocked' || s === 'task_blocked') return '未完全完成';
  // 护栏已停但业务态尚未翻到 blocked：仍展示等待文案，避免假「执行中」
  if (
    wait
    && [
      'same_stage_no_progress',
      'no_business_progress_threshold',
      'prep_stall',
      'waiting_skill_authorization',
      'action_not_allowed',
      'fetch_conditions_stall',
      'data_conflict',
      'degraded_draft',
      'draft_human_handoff',
      'detail_read_limit',
      'project_context_drift',
      'identical_failure_cap',
      'evidence_gate_failed',
      'missing_evidence',
      'no_evidence_progress',
      'same_call_no_evidence',
      'no_progress_wall_clock',
      'orchestrator_advance_failed',
    ].includes(waitKind)
  ) {
    return wait;
  }
  if (s === 'cancelling') return '取消中';
  if (s === 'cancelled') return '已取消';
  if (s === 'failed') return '失败';
  if (s === 'awaiting_approval' || s === 'waiting_approval') return '等待确认';
  return '执行中';
});

const waitLabel = computed(() =>
  String(props.effectiveConfig?.wait_label || props.acceptance?.wait_label || '').trim(),
);

const evidenceText = computed(() => {
  const fromCfg = props.effectiveConfig?.evidence_summary;
  if (fromCfg && typeof fromCfg === 'object' && fromCfg.text) {
    return String(fromCfg.text).trim();
  }
  const fromAcc = props.acceptance?.evidence_summary;
  if (fromAcc && typeof fromAcc === 'object' && (fromAcc as { text?: string }).text) {
    return String((fromAcc as { text?: string }).text || '').trim();
  }
  return '';
});

const toolCallText = computed(() => {
  const fromCfg = props.effectiveConfig?.tool_call_summary;
  if (fromCfg && typeof fromCfg === 'object' && fromCfg.text) {
    return String(fromCfg.text).trim();
  }
  const fromAcc = props.acceptance?.tool_call_summary;
  if (fromAcc && typeof fromAcc === 'object' && (fromAcc as { text?: string }).text) {
    return String((fromAcc as { text?: string }).text || '').trim();
  }
  return '';
});

const businessArtifactText = computed(() => {
  const raw = (props.effectiveConfig as { business_artifacts?: Record<string, unknown> } | null)
    ?.business_artifacts
    || (props.acceptance as { business_artifacts?: Record<string, unknown> } | null)
      ?.business_artifacts
    || null;
  if (!raw || typeof raw !== 'object') return '';
  const url = String(raw.frontend_url || '').trim();
  const key = String(raw.target_url_key || '').trim();
  const status = String(raw.status || '').trim();
  const matched = raw.matched_product && typeof raw.matched_product === 'object'
    ? raw.matched_product as Record<string, unknown>
    : {};
  const pid = String(matched.product_id || matched.url_key || matched.name || '').trim();
  const bits: string[] = [];
  if (key) bits.push(`url_key=${key}`);
  if (pid) bits.push(`匹配商品=${pid}`);
  if (url) bits.push(`前台URL=${url}`);
  if (status) bits.push(`产物=${status}`);
  if (!bits.length) return '';
  return `业务产物 ${bits.join(' · ')}（工具成功≠产物完成）`;
});

const runtimeMeta = computed(() => {
  const cfg = props.effectiveConfig || {};
  const guard = cfg.loop_guard || {};
  const git = String(cfg.runtime_git || guard.runtime_git || '').trim();
  const rid = String(cfg.runtime_instance_id || guard.runtime_instance_id || '').trim();
  const thr = Number(
    cfg.no_progress_threshold ?? guard.no_progress_tool_threshold ?? 0,
  );
  const bits: string[] = [];
  if (git) bits.push(`git=${git}`);
  if (rid) bits.push(`runtime=${rid}`);
  if (thr) bits.push(`无进度阈值=${thr}`);
  return bits.length ? bits.join(' · ') : '';
});

const retryState = computed(() =>
  String(props.effectiveConfig?.retry_state || props.acceptance?.retry_state || '').trim(),
);

const retryStateLabel = computed(() => {
  const s = retryState.value;
  if (s === 'timeout_reconcile_pending') return '超时结果未知，须先核对页面/登录态';
  if (s === 'halted') return '循环已暂停';
  return s;
});

const blockReason = computed(() => {
  const reasons = props.acceptance?.reasons;
  if (Array.isArray(reasons) && reasons.length) {
    return reasons.join('；');
  }
  return '';
});

const recoveryHint = computed(() => {
  const r = props.acceptance?.recovery;
  return typeof r === 'string' ? r.trim() : '';
});

const blockerTags = computed(() => {
  const tags: Array<{ code: string; role: string; step?: string }> = [];
  const seen = new Set<string>();
  const push = (code: string, role: string, step = '') => {
    const c = String(code || '').trim();
    const key = `${role}:${c}:${step}`;
    if (!c || seen.has(key)) return;
    // 主阻塞码不要再以受影响验收重复出现
    if (role === 'affected_acceptance' && seen.has(`root_cause:${c}:`)) return;
    seen.add(key);
    tags.push({ code: c, role, step: step || undefined });
  };

  const root = String(
    props.acceptance?.primary_blocker
      || props.acceptance?.root_cause
      || props.acceptance?.unique_blocker_code
      || props.effectiveConfig?.root_cause
      || '',
  );
  const stop = String(
    props.acceptance?.stop_condition
      || props.effectiveConfig?.stop_condition
      || '',
  );
  if (root) push(root, 'root_cause');
  if (stop && stop !== root) push(stop, 'stop_condition');

  const blockers = props.acceptance?.blockers;
  if (Array.isArray(blockers)) {
    for (const b of blockers) {
      if (!b || typeof b !== 'object') continue;
      const code = String((b as { blocker_code?: string }).blocker_code || '');
      const role = String((b as { role?: string }).role || '');
      const step = String((b as { step?: string }).step || '');
      if (!code) continue;
      if (role === 'root_cause' || role === 'stop_condition') {
        push(code, role, step);
      } else if (role === 'affected_acceptance') {
        push(code, 'affected_acceptance', step);
      } else if (code === 'missing_evidence' || code === 'incomplete_checkpoints') {
        push(code, 'affected_acceptance', step);
      } else if (!seen.has(`root_cause:${code}:`) && !seen.has(`stop_condition:${code}:`)) {
        push(code, role || 'other', step);
      }
    }
  }
  const affected = props.acceptance?.affected_checkpoints;
  if (Array.isArray(affected)) {
    for (const b of affected) {
      if (!b || typeof b !== 'object') continue;
      push(
        String((b as { blocker_code?: string }).blocker_code || 'missing_evidence'),
        'affected_acceptance',
        String((b as { step?: string }).step || ''),
      );
    }
  }
  return tags;
});

function isDone(stageId: string): boolean {
  const ids = stages.value.map((s) => s.stage_id);
  const cur = props.currentStage || '';
  const curIdx = ids.indexOf(cur);
  const idx = ids.indexOf(stageId);
  if (curIdx < 0 || idx < 0) return false;
  // 仅 completed 且业务进度已满时才全亮；缺证据不得伪装全通过
  if (props.taskStatus === 'completed' || props.taskStatus === 'task_completed') {
    const cfg = props.effectiveConfig;
    const done = Number(cfg?.completed_business_steps ?? -1);
    const exp = Number(cfg?.expected_business_steps ?? -1);
    if (exp > 0 && done >= exp) return true;
  }
  return idx < curIdx;
}
</script>

<style scoped>
.task-stage-bar {
  margin: 0 16px 8px;
  padding: 8px 12px;
  border-radius: 8px;
  border: 1px solid rgba(15, 23, 42, 0.08);
  background: linear-gradient(180deg, rgba(248, 250, 252, 0.95), rgba(241, 245, 249, 0.9));
  font-size: 12px;
  color: #334155;
}
.task-stage-bar.is-ok {
  border-color: rgba(16, 185, 129, 0.35);
  background: rgba(236, 253, 245, 0.9);
}
.task-stage-bar.is-blocked {
  border-color: rgba(245, 158, 11, 0.4);
  background: rgba(255, 251, 235, 0.95);
}
.task-stage-bar.is-cancel {
  border-color: rgba(148, 163, 184, 0.5);
}
.task-stage-bar__head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.task-stage-bar__label {
  font-weight: 600;
  letter-spacing: 0.02em;
}
.task-stage-bar__current {
  color: #64748b;
}
.task-stage-bar__budget {
  margin-left: auto;
  color: #64748b;
  font-variant-numeric: tabular-nums;
}
.task-stage-bar__wait {
  margin: 0 0 4px;
  color: #b45309;
  font-weight: 600;
}
.task-stage-bar__evidence {
  margin: 0 0 4px;
  color: #334155;
  line-height: 1.4;
}
.task-stage-bar__tools {
  margin: 0 0 4px;
  color: #475569;
  line-height: 1.4;
}
.task-stage-bar__runtime {
  margin: 0 0 4px;
  color: #64748b;
  font-variant-numeric: tabular-nums;
}
.task-stage-bar__retry {
  margin: 0 0 4px;
  color: #9a3412;
}
.task-stage-bar__recovery {
  margin: 0 0 4px;
  color: #92400e;
}
.task-stage-bar__list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 12px;
  list-style: none;
  margin: 0;
  padding: 0;
}
.task-stage-bar__item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: #94a3b8;
}
.task-stage-bar__item .dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #cbd5e1;
}
.task-stage-bar__item.is-current {
  color: #0f172a;
  font-weight: 600;
}
.task-stage-bar__item.is-current .dot {
  background: #2563eb;
  box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.18);
}
.task-stage-bar__item.is-done {
  color: #059669;
}
.task-stage-bar__item.is-done .dot {
  background: #10b981;
}
.task-stage-bar__block {
  margin: 6px 0 0;
  color: #b45309;
  line-height: 1.4;
}
.task-stage-bar__codes {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  list-style: none;
  margin: 6px 0 0;
  padding: 0;
}
.task-stage-bar__codes li {
  font-size: 11px;
  padding: 2px 6px;
  border-radius: 4px;
  background: rgba(245, 158, 11, 0.15);
  color: #92400e;
}
.task-stage-bar__codes li.is-root {
  background: rgba(37, 99, 235, 0.12);
  color: #1d4ed8;
}
.task-stage-bar__codes li.is-stop {
  background: rgba(245, 158, 11, 0.18);
  color: #b45309;
}
.task-stage-bar__codes li.is-affected {
  background: rgba(100, 116, 139, 0.12);
  color: #475569;
}
.task-stage-bar__codes .role {
  margin-right: 4px;
  font-weight: 600;
}
</style>
