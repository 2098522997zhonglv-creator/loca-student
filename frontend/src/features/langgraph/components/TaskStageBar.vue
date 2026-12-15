<template>
  <div v-if="visible" class="task-stage-bar" :class="statusClass">
    <div class="task-stage-bar__head">
      <div class="task-stage-bar__status">
        <span class="task-stage-bar__pulse" aria-hidden="true" />
        <span class="task-stage-bar__label">{{ statusLabel }}</span>
      </div>
      <div class="task-stage-bar__chips">
        <span v-if="phaseChip" class="chip">{{ phaseChip }}</span>
        <span v-if="bizChip" class="chip chip--biz">{{ bizChip }}</span>
        <span v-if="toolChip" class="chip">{{ toolChip }}</span>
        <span v-if="modelChip" class="chip">{{ modelChip }}</span>
        <span v-if="currentStageLabel" class="chip chip--stage">{{ currentStageLabel }}</span>
      </div>
      <button
        v-if="hasDetails"
        type="button"
        class="task-stage-bar__toggle"
        @click="expanded = !expanded"
      >
        {{ expanded ? '收起详情' : '展开详情' }}
      </button>
    </div>

    <ol v-if="stages.length" class="task-stage-bar__list" aria-label="任务阶段">
      <li
        v-for="(s, idx) in stages"
        :key="s.stage_id || idx"
        class="task-stage-bar__item"
        :class="{
          'is-current': s.stage_id === currentStage,
          'is-done': isDone(s.stage_id),
        }"
      >
        <span class="dot" aria-hidden="true" />
        <span class="name">{{ stageLabel(s.stage_id) }}</span>
      </li>
    </ol>

    <div v-if="frontendUrl" class="task-stage-bar__deliver">
      <span class="deliver-label">前台地址</span>
      <a
        class="deliver-url"
        :href="frontendUrl"
        target="_blank"
        rel="noopener noreferrer"
        :title="frontendUrl"
      >{{ shortUrl(frontendUrl) }}</a>
    </div>

    <p v-if="waitLabel && waitLabel !== statusLabel" class="task-stage-bar__wait">{{ waitLabel }}</p>
    <p v-if="executionSplit" class="task-stage-bar__checks">{{ executionSplit }}</p>
    <p v-if="primaryEvidence" class="task-stage-bar__evidence">{{ primaryEvidence }}</p>
    <div v-if="primaryCtaLabel" class="task-stage-bar__cta">
      <button type="button" class="cta-btn" @click="emitCta">
        {{ primaryCtaLabel }}
      </button>
    </div>

    <div v-if="expanded && hasDetails" class="task-stage-bar__details">
      <p v-if="evidenceText && evidenceText !== primaryEvidence" class="detail-line">
        <span class="detail-k">证据</span>{{ evidenceText }}
      </p>
      <p v-if="businessArtifactText" class="detail-line">
        <span class="detail-k">产物</span>{{ businessArtifactText }}
      </p>
      <p v-if="toolCallText" class="detail-line">
        <span class="detail-k">调用</span>{{ toolCallText }}
      </p>
      <p v-if="runtimeMeta" class="detail-line detail-line--meta">
        <span class="detail-k">运行</span>{{ runtimeMeta }}
      </p>
      <p v-if="retryState" class="detail-line">
        <span class="detail-k">重试</span>{{ retryStateLabel }}
      </p>
      <p v-if="blockReason" class="detail-line detail-line--warn">
        <span class="detail-k">原因</span>{{ blockReason }}
      </p>
      <p v-if="recoveryHint" class="detail-line detail-line--hint">
        <span class="detail-k">恢复</span>{{ recoveryHint }}
      </p>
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
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue';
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
  business_artifacts?: Record<string, unknown>;
  tool_execution_status?: string;
  business_check_status?: string;
  business_assertions?: Array<Record<string, unknown>>;
  recovery_position?: Record<string, unknown>;
  primary_cta?: {
    cta?: string;
    label?: string;
    blocker_code?: string;
    next_case_id?: string | number;
    command_hint?: string;
  } | null;
  case_coverage?: Record<string, unknown> | null;
  business_progress?: Record<string, unknown> | null;
}

const STAGE_LABELS: Record<string, string> = {
  fetch_conditions: '采集条件',
  check_executable: '可执行检查',
  verify_deliver: '核验交付',
  deliver: '交付',
  query_cases: '查询用例',
  query_modules: '查询模块',
  execute: '执行',
  run_or_browser: '浏览器核验',
  summarize: '汇总',
  kb_rules: '知识规则',
  tool_prep: '工具准备',
};

const props = defineProps<{
  taskStatus?: string;
  currentStage?: string;
  stagePlan?: StageItem[];
  acceptance?: Record<string, unknown> | null;
  effectiveConfig?: EffectiveConfig | null;
}>();

const emit = defineEmits<{
  (e: 'cta', payload: { message: string; cta: string }): void;
}>();

const expanded = ref(false);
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

function stageLabel(id?: string) {
  const key = String(id || '').trim();
  return STAGE_LABELS[key] || key || '—';
}

const currentStageLabel = computed(() =>
  props.currentStage ? stageLabel(props.currentStage) : '',
);

const phaseChip = computed(() => {
  const cfg = props.effectiveConfig;
  if (!cfg) return '';
  if (cfg.phase_label) return String(cfg.phase_label);
  const done = Number(cfg.completed_business_steps ?? 0);
  const used = Number(cfg.used_tool_actions ?? 0);
  if (cfg.progress_phase === 'tool_prep' || (done <= 0 && used > 0)) {
    return '工具准备';
  }
  if (cfg.progress_phase === 'business_exec' || done > 0) return '业务执行';
  return '';
});

const bizChip = computed(() => {
  const cfg = props.effectiveConfig;
  if (!cfg) return '';
  const done = Number(cfg.completed_business_steps ?? 0);
  const exp = Number(cfg.expected_business_steps ?? 0);
  if (!exp && done <= 0) return '';
  return `业务 ${done}/${exp || '—'}`;
});

const toolChip = computed(() => {
  const cfg = props.effectiveConfig;
  if (!cfg) return '';
  const used = Number(cfg.used_tool_actions ?? 0);
  const maxA = Number(cfg.max_tool_actions ?? 0);
  if (!maxA && !used) return '';
  return `工具 ${used}/${maxA || '—'}`;
});

const modelChip = computed(() => {
  const cfg = props.effectiveConfig as
    | (EffectiveConfig & { used_model_calls?: number; max_model_calls?: number })
    | null;
  if (!cfg) return '';
  const used = Number(cfg.used_model_calls ?? 0);
  const maxA = Number(cfg.max_model_calls ?? 0);
  if (!maxA && !used) return '';
  return `模型 ${used}/${maxA || '—'}`;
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
      'lookup_unverified',
      'lookup_verify_required',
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

const primaryCta = computed(() => {
  const raw = props.effectiveConfig?.primary_cta;
  if (raw && typeof raw === 'object' && (raw.label || raw.cta)) {
    return raw;
  }
  return null;
});

const primaryCtaLabel = computed(() =>
  String(primaryCta.value?.label || '').trim(),
);

function emitCta() {
  const cta = primaryCta.value;
  if (!cta) return;
  const id = String(cta.cta || '');
  let message = '继续';
  if (id === 'provide_captcha') {
    message = '已填写验证码，请继续';
  } else if (id === 'approve_write') {
    message = '批准写入';
  } else if (id === 'authorize_skill') {
    message = '批准授权';
  } else if (id === 'relogin') {
    message = '重新登录后继续';
  } else if (id === 'execute_head' || id === 'playwright_batch' || id === 'retry_list') {
    const head = cta.next_case_id != null ? String(cta.next_case_id) : '';
    message = head ? `继续执行队首用例 ${head}` : '继续执行队首用例';
  } else if (id === 'human_handoff') {
    message = '人工接管，暂停自动执行';
  }
  emit('cta', { message, cta: id });
}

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

/** 首屏只展示精简证据，完整原文进展开区 */
const executionSplit = computed(() => {
  const cfg = props.effectiveConfig || {};
  const acc = (props.acceptance || {}) as Record<string, unknown>;
  const tool = String(cfg.tool_execution_status || acc.tool_execution_status || '');
  const biz = String(cfg.business_check_status || acc.business_check_status || '');
  const toolLabel: Record<string, string> = {
    succeeded: '成功',
    failed: '失败',
    unknown: '结果未知',
  };
  const bizLabel: Record<string, string> = {
    passed: '通过',
    failed: '未通过',
  };
  const bits: string[] = [];
  if (toolLabel[tool]) bits.push(`工具执行：${toolLabel[tool]}`);
  if (bizLabel[biz]) bits.push(`业务检查：${bizLabel[biz]}`);
  const assertions = cfg.business_assertions || acc.business_assertions;
  if (Array.isArray(assertions) && assertions.length) {
    const shown = assertions.slice(0, 4).map((row) => {
      const name = String((row as { name?: string }).name || '断言');
      const actual = (row as { actual?: unknown }).actual;
      const passed = (row as { passed?: boolean }).passed ? '通过' : '未通过';
      return `${name}=${actual ?? '-'}（${passed}）`;
    });
    bits.push(shown.join('，'));
  }
  return bits.join(' · ');
});

const primaryEvidence = computed(() => {
  const raw = evidenceText.value;
  if (!raw) return '';
  // 抽取检查点摘要优先
  const ck = raw.match(/检查点证据[^；;]*/);
  const shot = raw.match(/截图落盘确认[^；;]*/);
  const bits = [ck?.[0], shot?.[0]].filter(Boolean) as string[];
  if (bits.length) return bits.join(' · ');
  return raw.length > 96 ? `${raw.slice(0, 96)}…` : raw;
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

const businessArtifact = computed(() => {
  const raw = (props.effectiveConfig as { business_artifacts?: Record<string, unknown> } | null)
    ?.business_artifacts
    || (props.acceptance as { business_artifacts?: Record<string, unknown> } | null)
      ?.business_artifacts
    || null;
  return raw && typeof raw === 'object' ? raw : null;
});

const frontendUrl = computed(() => {
  const url = String(businessArtifact.value?.frontend_url || '').trim();
  return url.startsWith('http') ? url : '';
});

function shortUrl(url: string) {
  try {
    const u = new URL(url);
    const path = u.pathname.length > 48 ? `${u.pathname.slice(0, 48)}…` : u.pathname;
    return `${u.host}${path}`;
  } catch {
    return url.length > 72 ? `${url.slice(0, 72)}…` : url;
  }
}

const businessArtifactText = computed(() => {
  const raw = businessArtifact.value;
  if (!raw) return '';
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
  return `${bits.join(' · ')}（工具成功≠产物完成）`;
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

const hasDetails = computed(() =>
  Boolean(
    executionSplit.value
    || (evidenceText.value && evidenceText.value !== primaryEvidence.value)
      || businessArtifactText.value
      || toolCallText.value
      || runtimeMeta.value
      || retryState.value
      || blockReason.value
      || recoveryHint.value
      || blockerTags.value.length,
  ),
);

function isDone(stageId: string): boolean {
  const ids = stages.value.map((s) => s.stage_id);
  const cur = props.currentStage || '';
  const curIdx = ids.indexOf(cur);
  const idx = ids.indexOf(stageId);
  if (curIdx < 0 || idx < 0) return false;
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
  margin: 0 clamp(14px, 2.5vw, 28px) 10px;
  padding: 12px 14px;
  border-radius: 14px;
  border: 1px solid rgba(15, 61, 56, 0.08);
  background:
    linear-gradient(155deg, rgba(255, 255, 255, 0.96), rgba(243, 248, 246, 0.9));
  box-shadow:
    0 1px 0 rgba(255, 255, 255, 0.8) inset,
    0 10px 24px rgba(15, 61, 56, 0.05);
  font-size: 12.5px;
  color: #334155;
  flex-shrink: 0;
  animation: stage-in 0.28s ease both;
}

@keyframes stage-in {
  from {
    opacity: 0;
    transform: translateY(6px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.task-stage-bar.is-ok {
  border-color: rgba(16, 185, 129, 0.32);
  background: linear-gradient(145deg, rgba(236, 253, 245, 0.98), rgba(209, 250, 229, 0.45));
}

.task-stage-bar.is-blocked {
  border-color: rgba(245, 158, 11, 0.4);
  background: linear-gradient(145deg, rgba(255, 251, 235, 0.98), rgba(254, 243, 199, 0.5));
}

.task-stage-bar.is-cancel {
  border-color: rgba(148, 163, 184, 0.45);
}

.task-stage-bar.is-running .task-stage-bar__pulse {
  background: #0f766e;
  box-shadow: 0 0 0 0 rgba(15, 118, 110, 0.45);
  animation: pulse-dot 1.4s ease-out infinite;
}

.task-stage-bar.is-ok .task-stage-bar__pulse {
  background: #10b981;
}

.task-stage-bar.is-blocked .task-stage-bar__pulse {
  background: #f59e0b;
}

@keyframes pulse-dot {
  0% { box-shadow: 0 0 0 0 rgba(15, 118, 110, 0.4); }
  70% { box-shadow: 0 0 0 8px rgba(15, 118, 110, 0); }
  100% { box-shadow: 0 0 0 0 rgba(15, 118, 110, 0); }
}

.task-stage-bar__head {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}

.task-stage-bar__status {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.task-stage-bar__pulse {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #94a3b8;
  flex-shrink: 0;
}

.task-stage-bar__label {
  font-weight: 700;
  font-size: 13px;
  color: #0f3d38;
  letter-spacing: 0.01em;
}

.task-stage-bar__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  flex: 1;
  min-width: 0;
}

.chip {
  display: inline-flex;
  align-items: center;
  padding: 3px 8px;
  border-radius: 8px;
  background: rgba(15, 61, 56, 0.06);
  color: #4a635c;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.chip--biz {
  background: rgba(15, 118, 110, 0.12);
  color: #0b5f59;
  font-weight: 650;
}

.chip--stage {
  background: rgba(15, 118, 110, 0.08);
  color: #0f3d38;
  font-weight: 600;
}

.task-stage-bar__toggle {
  appearance: none;
  border: 0;
  background: transparent;
  color: #0f766e;
  font-size: 12px;
  font-family: inherit;
  cursor: pointer;
  padding: 2px 4px;
  border-radius: 6px;
  margin-left: auto;
}

.task-stage-bar__toggle:hover {
  background: rgba(15, 118, 110, 0.08);
}

.task-stage-bar__list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 14px;
  list-style: none;
  margin: 0 0 8px;
  padding: 0;
}

.task-stage-bar__item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: #94a3b8;
}

.task-stage-bar__item .dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #cbd5e1;
}

.task-stage-bar__item.is-current {
  color: #0f172a;
  font-weight: 600;
}

.task-stage-bar__item.is-current .dot {
  background: #0f766e;
  box-shadow: 0 0 0 3px rgba(15, 118, 110, 0.18);
}

.task-stage-bar__item.is-done {
  color: #059669;
}

.task-stage-bar__item.is-done .dot {
  background: #10b981;
}

.task-stage-bar__deliver {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin: 0 0 8px;
  padding: 8px 10px;
  border-radius: 10px;
  background: rgba(15, 118, 110, 0.06);
  border: 1px solid rgba(15, 118, 110, 0.1);
  min-width: 0;
}

.deliver-label {
  flex-shrink: 0;
  font-size: 11px;
  font-weight: 600;
  color: #0b5f59;
  letter-spacing: 0.04em;
}

.deliver-url {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: #0f766e;
  font-weight: 600;
  text-decoration: none;
}

.deliver-url:hover {
  text-decoration: underline;
}

.task-stage-bar__wait {
  margin: 0 0 6px;
  color: #b45309;
  font-weight: 600;
  line-height: 1.4;
}

.task-stage-bar__checks {
  margin: 0 0 6px;
  color: #0f3d38;
  line-height: 1.45;
}

.task-stage-bar__evidence {
  margin: 0;
  color: #475569;
  line-height: 1.45;
}

.task-stage-bar__cta {
  margin: 8px 0 0;
}

.task-stage-bar__cta .cta-btn {
  appearance: none;
  border: 1px solid rgba(15, 118, 110, 0.35);
  background: rgba(15, 118, 110, 0.08);
  color: #0f766e;
  font-size: 12px;
  font-weight: 600;
  font-family: inherit;
  cursor: pointer;
  padding: 6px 12px;
  border-radius: 8px;
}

.task-stage-bar__cta .cta-btn:hover {
  background: rgba(15, 118, 110, 0.14);
}

.task-stage-bar__details {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px dashed rgba(15, 61, 56, 0.12);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.detail-line {
  margin: 0;
  line-height: 1.45;
  color: #475569;
  word-break: break-word;
}

.detail-line--meta {
  color: #64748b;
  font-variant-numeric: tabular-nums;
  font-size: 11.5px;
}

.detail-line--warn {
  color: #b45309;
}

.detail-line--hint {
  color: #92400e;
}

.detail-k {
  display: inline-block;
  min-width: 2.5em;
  margin-right: 6px;
  font-weight: 700;
  color: #0f3d38;
  font-size: 11px;
}

.task-stage-bar__codes {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  list-style: none;
  margin: 2px 0 0;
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
