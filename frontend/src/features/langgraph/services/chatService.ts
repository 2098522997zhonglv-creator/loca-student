import { projectRuntimeProgress, clearedStreamSnapshot, snapshotProgressConfig } from '../utils/streamUiHelpers';
import { ref } from 'vue';
import { request } from '@/utils/request';
import { useAuthStore } from '@/store/authStore';
import type { ApiResponse } from '@/features/langgraph/types/api';
import type {
  ChatRequest,
  ChatResponseData,
  ChatHistoryResponseData,
  ChatSessionsResponseData,
  ChatSessionDetail
} from '@/features/langgraph/types/chat';
import type { ToolFileAttachment } from '@/features/langgraph/utils/toolResultParser';
import { parseToolResultDisplayPayload } from '@/features/langgraph/utils/toolResultParser';
import {
  absorbToolResultEvent,
  buildProgressText,
  looksLikeEnglishToolNarration,
  upsertProgressMessage,
  shouldAppendTaskTerminalMessage,
  type ToolLogEntry,
} from '@/features/langgraph/utils/streamUiHelpers';

/** RC09：业务硬终态不可被 complete/finished 覆盖 */
const HARD_TASK_STATUSES = new Set([
  'cancelled',
  'cancelling',
  'failed',
  'completed',
  'blocked',
]);

function applyBusinessTaskStatus(
  stream: StreamState,
  incoming: string | undefined | null
): void {
  const next = String(incoming || '').trim();
  if (!next || next === 'finished' || next === 'stopped') {
    // 传输结束标记：不把业务态改成 finished；stopped 仅在无硬终态时写入
    if (next === 'stopped' && !HARD_TASK_STATUSES.has(stream.taskStatus || '')) {
      stream.taskStatus = 'stopped';
    }
    return;
  }
  const cur = stream.taskStatus || '';
  if (cur === 'cancelled' || cur === 'cancelling') {
    if (next === 'cancelled' || next === 'cancelling') {
      stream.taskStatus = next;
    }
    return;
  }
  // 已阻塞/完成/失败后，结束事件里的 waiting_approval 不得盖掉业务终态
  if (HARD_TASK_STATUSES.has(cur) && next !== cur) {
    return;
  }
  stream.taskStatus = next;
}

/** RC11：中文任务下英文旁白不得固化为 final 气泡 */
function demoteEnglishNarrationIfNeeded(stream: StreamState, time: string): void {
  const locale = stream.responseLocale || stream.effectiveConfig?.response_locale || '';
  if (locale !== 'zh') return;
  const text = (stream.content || '').trim();
  if (!looksLikeEnglishToolNarration(text)) return;
  upsertProgressMessage(stream, '进度更新', time);
  // 旁白降级后清空 final 缓冲
  stream.content = '';
}

// --- 全局流式状态管理 ---
interface StreamMessage {
  content: string;
  type: 'human' | 'ai' | 'tool' | 'system' | 'agent_step';
  time: string;
  toolName?: string;
  imageDataUrl?: string;
  fileAttachments?: ToolFileAttachment[];
  isExpanded?: boolean;
  isThinkingProcess?: boolean;
  isThinkingExpanded?: boolean;
  /** 本轮唯一中文进度行（持续更新） */
  isProgress?: boolean;
  /** 本轮汇总的折叠执行记录 */
  isExecutionLog?: boolean;
  toolEntries?: ToolLogEntry[];
  eventKey?: string;
  // Agent Step 专用字段
  stepNumber?: number;
  maxSteps?: number;
  stepStatus?: 'start' | 'complete' | 'error';
}

interface StreamState {
  content: string;
  error?: string;
  isComplete: boolean;
  messages: StreamMessage[]; // 存储所有消息,包括工具消息
  seenToolEventKeys?: Set<string>;
  contextTokenCount?: number; // 当前上下文Token数
  contextLimit?: number; // 上下文Token限制
  currentStep?: number;  // Agent Loop 当前步骤
  maxSteps?: number;     // Agent Loop 最大步骤数
  userMessage?: string;  // 用户发送的消息内容
  userMessageTime?: string;  // 用户消息时间（会话创建时间）
  taskId?: number | string;       // Agent Task ID
  // ⭐ 脚本生成信息
  scriptGeneration?: {
    available: boolean;
    playwrightSteps: number;
    message: string;
  };
  // ⭐ HITL 中断信息
  interrupt?: {
    id: string;
    interrupt_id?: string;
    kind?: string;
    action_requests: Array<{
      name: string;
      args: Record<string, unknown>;
      description?: string;
      auto_reject?: boolean;
    }>;
    /** 切回页面从快照恢复；禁止因此自动 resume */
    restoredFromSnapshot?: boolean;
  };
  isWaitingForApproval?: boolean; // 是否正在等待用户审批
  /** FR10：任务阶段与验收状态 */
  taskStatus?: string;
  currentStage?: string;
  stagePlan?: Array<{ stage_id: string; goal?: string; acceptance?: string }>;
  acceptance?: Record<string, unknown>;
  taskEvents?: Array<Record<string, unknown>>;
  lastEventSequence?: number;
  lastEventId?: string;
  /** D04/RC06：业务检查点 vs 工具调用双计数 */
  effectiveConfig?: {
    expected_business_steps?: number;
    completed_business_steps?: number;
    max_tool_actions?: number;
    used_tool_actions?: number;
    config_version?: number;
    config_hash?: string;
    response_locale?: string;
    progress_phase?: string;
    phase_label?: string;
    wait_kind?: string;
    wait_label?: string;
    root_cause?: string;
    stop_condition?: string;
    evidence_summary?: Record<string, unknown>;
    tool_call_summary?: Record<string, unknown>;
    loop_guard?: Record<string, unknown>;
    runtime_git?: string;
    runtime_instance_id?: string;
    no_progress_threshold?: number;
    retry_state?: string;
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
  };
  /** RC11：任务语言 */
  responseLocale?: string;
  /** 本页是否有活的 SSE 生成；切回恢复快照不得伪装成生成中 */
  liveGeneration?: boolean;
  /** 切回快照把流标成空闲完成；禁止触发「流完成」固化副作用 */
  snapshotIdle?: boolean;
  imageDataUrls?: string[];
}

function applyToolResultToStream(
  stream: StreamState,
  parsed: Record<string, unknown>
): void {
  const toolOutput = parsed.tool_output || parsed.content || parsed.summary;
  const toolPayload = parseToolResultDisplayPayload(toolOutput);
  if (!toolPayload.content && !toolPayload.imageDataUrl) return;
  const time = formatStreamTime();
  absorbToolResultEvent(stream, parsed, {
    time,
    content: toolPayload.content || '[工具返回了图片]',
    imageDataUrl: toolPayload.imageDataUrl,
    summary: typeof parsed.summary === 'string' ? parsed.summary : undefined,
  });
  // 图片/附件挂到执行记录消息上（若有）
  const log = stream.messages.find((m) => m.isExecutionLog);
  if (log) {
    if (toolPayload.imageDataUrl) log.imageDataUrl = toolPayload.imageDataUrl;
    if (toolPayload.fileAttachments?.length) {
      log.fileAttachments = [
        ...(log.fileAttachments || []),
        ...toolPayload.fileAttachments,
      ];
    }
  }
}

// Agent Loop SSE 事件类型定义（供文档和类型参考）
export interface AgentLoopSseEvent {
  type: string;
  session_id?: string;
  context_limit?: number;
  context_token_count?: number;
  max_steps?: number | string;
  step?: number | string;
  summary?: string | Record<string, unknown>;
  message?: string;
  data?: string | { content?: string } | Record<string, unknown> | null;
}

// 格式化时间辅助函数
const formatStreamTime = (): string => {
  const now = new Date();
  return `${now.getHours().toString().padStart(2, '0')}:${now.getMinutes().toString().padStart(2, '0')}`;
};

// 格式化 ISO 时间字符串为显示格式
const formatIsoTime = (isoString: string | null | undefined): string => {
  if (!isoString) return formatStreamTime();
  try {
    const date = new Date(isoString);
    if (isNaN(date.getTime())) return formatStreamTime();
    return `${date.getHours().toString().padStart(2, '0')}:${date.getMinutes().toString().padStart(2, '0')}`;
  } catch {
    return formatStreamTime();
  }
};

// 数字字段归一化（处理字符串或数字类型）
const normalizeNumericField = (value: unknown): number | undefined => {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return undefined;
};

// 解析消息内容 - 支持 Agent Loop 纯文本和旧 LangGraph 格式
const parseMessageContent = (data: unknown): string => {
  if (typeof data === 'string') {
    // 旧 LangGraph 格式: AIMessageChunk(content='xxx')
    if (data.includes('AIMessageChunk')) {
      const match = data.match(/content='((?:\\'|[^'])*)'/);
      if (match && match[1] !== undefined) {
        return match[1].replace(/\\'/g, "'");
      }
    }
    // Agent Loop 纯文本格式
    return data;
  }
  // 对象格式 { content: string }
  if (data && typeof data === 'object' && 'content' in data && typeof (data as Record<string, unknown>).content === 'string') {
    return (data as Record<string, unknown>).content as string;
  }
  return '';
};

// 上下文使用快照（独立缓存，不受clearStreamState影响）
interface ContextUsageSnapshot {
  tokenCount: number;
  limit: number;
}

export const activeStreams = ref<Record<string, StreamState>>({});
export const latestContextUsage = ref<Record<string, ContextUsageSnapshot>>({});

export const clearStreamState = (sessionId: string) => {
  const stream = activeStreams.value[sessionId];
  const snapshot = stream && clearedStreamSnapshot(stream);
  if (snapshot) activeStreams.value[sessionId] = snapshot as StreamState;
  else delete activeStreams.value[sessionId];
  // 注意：不清除 latestContextUsage，保留最后的Token使用信息
};
// --- 全局流式状态管理结束 ---

const API_BASE_URL = '/lg/chat';
// Agent Loop API 端点 - 解决 Token 累积问题
const AGENT_LOOP_API_URL = '/orchestrator/agent-loop';
// Agent Loop 停止 API 端点
const AGENT_LOOP_STOP_API_URL = '/orchestrator/agent-loop/stop';
const AGENT_LOOP_TASK_API_URL = '/orchestrator/agent-loop/task';

// 获取API基础URL
function getApiBaseUrl() {
  const envUrl = import.meta.env.VITE_API_BASE_URL;

  // 如果环境变量是完整URL（包含http/https），直接使用
  if (envUrl && (envUrl.startsWith('http://') || envUrl.startsWith('https://'))) {
    return envUrl;
  }

  // 否则使用相对路径，让浏览器自动解析到当前域名
  return '/api';
}

/**
 * 发送对话消息（旧版 API，已废弃）
 * @deprecated 请使用 sendChatMessageNonStream 调用统一的 Agent Loop 接口
 */
export async function sendChatMessage(
  data: ChatRequest
): Promise<ApiResponse<ChatResponseData>> {
  const response = await request<ChatResponseData>({
    url: `${API_BASE_URL}/`,
    method: 'POST',
    data
  });

  if (response.success) {
    return {
      status: 'success',
      code: 200,
      message: response.message || 'success',
      data: response.data!,
      errors: undefined
    };
  } else {
    return {
      status: 'error',
      code: 500,
      message: response.error || 'Failed to send chat message',
      data: {} as ChatResponseData,
      errors: { detail: [response.error || 'Unknown error'] }
    };
  }
}

/**
 * Agent Loop 非流式响应数据类型
 */
export interface AgentLoopNonStreamResponse {
  session_id: string;
  session_title?: string;
  content: string;
  total_steps: number;
  tool_results: Array<{ summary: string; step: number; tool_output?: unknown; tool_name?: string }>;
  context_token_count: number;
  context_limit: number;
  interrupt?: {
    interrupt_id: string;
    kind?: string;
    action_requests: Array<{
      name: string;
      args: Record<string, unknown>;
      description?: string;
    }>;
  };
  script_generation?: {
    enabled: boolean;
    message: string;
  };
}

/**
 * 发送非流式对话消息（统一 Agent Loop 接口）
 *
 * 使用 Agent Loop API 的 stream=false 模式，获得与流式模式一致的功能：
 * - HITL（人工审批）支持
 * - 上下文摘要中间件
 * - MCP 工具调用
 */
export async function sendChatMessageNonStream(
  data: ChatRequest
): Promise<ApiResponse<AgentLoopNonStreamResponse>> {
  const authStore = useAuthStore();
  const token = authStore.getAccessToken;

  if (!token) {
    return {
      status: 'error',
      code: 401,
      message: '未登录或登录已过期',
      data: null as unknown as AgentLoopNonStreamResponse,
      errors: { detail: ['未登录'] }
    };
  }

  try {
    const requestData = {
      ...data,
      stream: false  // 关键：使用非流式模式
    };

    const response = await fetch(`${getApiBaseUrl()}${AGENT_LOOP_API_URL}/`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${token}`
      },
      body: JSON.stringify(requestData)
    });

    if (response.status === 401) {
      // Token 过期，尝试刷新
      const newToken = await refreshAccessToken();
      if (!newToken) {
        return {
          status: 'error',
          code: 401,
          message: '登录已过期，请重新登录',
          data: null as unknown as AgentLoopNonStreamResponse,
          errors: { detail: ['Token 刷新失败'] }
        };
      }

      // 使用新 token 重试
      const retryResponse = await fetch(`${getApiBaseUrl()}${AGENT_LOOP_API_URL}/`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${newToken}`
        },
        body: JSON.stringify(requestData)
      });

      const retryData = await retryResponse.json();
      if (retryData.status === 'success') {
        return {
          status: 'success',
          code: 200,
          message: retryData.message || 'success',
          data: retryData.data,
          errors: undefined
        };
      } else {
        return {
          status: 'error',
          code: retryData.code || 500,
          message: retryData.message || 'Request failed',
          data: null as unknown as AgentLoopNonStreamResponse,
          errors: retryData.errors || { detail: [retryData.message] }
        };
      }
    }

    const responseData = await response.json();

    if (responseData.status === 'success') {
      return {
        status: 'success',
        code: 200,
        message: responseData.message || 'success',
        data: responseData.data,
        errors: undefined
      };
    } else {
      return {
        status: 'error',
        code: responseData.code || 500,
        message: responseData.message || 'Request failed',
        data: null as unknown as AgentLoopNonStreamResponse,
        errors: responseData.errors || { detail: [responseData.message] }
      };
    }
  } catch (error: any) {
    console.error('[ChatService] Non-stream request error:', error);
    return {
      status: 'error',
      code: 500,
      message: error.message || '请求失败',
      data: null as unknown as AgentLoopNonStreamResponse,
      errors: { detail: [error.message || 'Unknown error'] }
    };
  }
}

/**
 * 刷新token
 */
async function refreshAccessToken(): Promise<string | null> {
  const authStore = useAuthStore();
  const refreshToken = authStore.getRefreshToken;

  if (!refreshToken) {
    authStore.logout();
    return null;
  }

  try {
    const response = await fetch(`${getApiBaseUrl()}/token/refresh/`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        refresh: refreshToken
      }),
    });

    if (response.ok) {
      const data = await response.json();
      if (data.access) {
        // 更新token
        localStorage.setItem('auth-accessToken', data.access);
        return data.access;
      }
    }

    // 刷新失败，登出用户
    authStore.logout();
    return null;
  } catch (error) {
    console.error('Token refresh failed:', error);
    authStore.logout();
    return null;
  }
}

/**
 * 发送流式对话消息
 */
export async function sendChatMessageStream(
  data: ChatRequest,
  onStart: (sessionId: string) => void, // 简化回调，只保留 onStart
  signalOrOptions?: AbortSignal | { signal?: AbortSignal; onError?: (error: Error) => void },
): Promise<void> {
  const options = signalOrOptions instanceof AbortSignal || signalOrOptions == null
    ? { signal: signalOrOptions as AbortSignal | undefined }
    : signalOrOptions;
  const signal = options.signal;
  const onError = options.onError;

  const authStore = useAuthStore();
  let token = authStore.getAccessToken;
  let streamSessionId: string | null = data.session_id || null;

  // 错误处理函数，用于更新全局状态
  const handleError = (error: any, sessionId: string | null) => {
    // 判断是否是用户主动中断（AbortError）
    const isAbortError = error?.name === 'AbortError' ||
                         error?.message?.includes('aborted') ||
                         error?.message?.includes('BodyStreamBuffer') ||
                         error?.message?.includes('The user aborted');

    if (isAbortError) {
      // 用户主动中断，静默处理，不显示错误
      console.log('[ChatService] Stream aborted by user');
      if (sessionId && activeStreams.value[sessionId]) {
        activeStreams.value[sessionId].isComplete = true;
        activeStreams.value[sessionId].liveGeneration = false;
        // 不设置 error，避免显示错误提示
      }
      return;
    }

    // 真正的错误：结束生成态，避免停在「生成中 / 0%」
    console.error('Stream error:', error);
    if (sessionId && activeStreams.value[sessionId]) {
      const stream = activeStreams.value[sessionId];
      stream.error = error.message || '流式请求失败';
      stream.isComplete = true;
      stream.liveGeneration = false;
      if (!HARD_TASK_STATUSES.has(stream.taskStatus || '')) {
        stream.taskStatus = 'blocked';
      }
    }
    if (onError) {
      const err = error instanceof Error ? error : new Error(error?.message || '流式请求失败');
      onError(err);
    }
  };

  if (!token) {
    handleError(new Error('未登录或登录已过期'), streamSessionId);
    return;
  }

  try {
    let response = await fetch(`${getApiBaseUrl()}${AGENT_LOOP_API_URL}/`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Accept': 'text/event-stream',
        'Authorization': `Bearer ${token}`,
      },
      body: JSON.stringify(data),
      signal,
    });

    if (response.status === 401) {
      const newToken = await refreshAccessToken();
      if (newToken) {
        token = newToken;
        response = await fetch(`${getApiBaseUrl()}${AGENT_LOOP_API_URL}/`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
            'Authorization': `Bearer ${token}`,
          },
          body: JSON.stringify(data),
          signal,
        });
      } else {
        handleError(new Error('登录已过期，请重新登录'), streamSessionId);
        return;
      }
    }

    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }

    const reader = response.body?.getReader();
    const decoder = new TextDecoder();

    if (!reader) {
      throw new Error('Failed to get response reader');
    }

    let buffer = '';
    while (true) {
      const { done, value } = await reader.read();
      
      if (done) {
        // 流结束时，处理buffer中剩余的数据
        if (buffer.trim()) {
          const remainingLines = buffer.split('\n');
          for (const line of remainingLines) {
            if (line.trim() === '' || !line.startsWith('data: ')) continue;
            
            const jsonData = line.slice(6);
            if (jsonData === '[DONE]') continue;
            
            try {
              const parsed = JSON.parse(jsonData);
              
              // 处理上下文Token更新事件
              if (parsed.type === 'context_update' && streamSessionId) {
                const tokenCount = parsed.context_token_count ?? 0;
                const limit = parsed.context_limit ?? 128000;
                latestContextUsage.value[streamSessionId] = { tokenCount, limit };
                
                if (activeStreams.value[streamSessionId]) {
                  activeStreams.value[streamSessionId].contextTokenCount = tokenCount;
                  activeStreams.value[streamSessionId].contextLimit = limit;
                }
              }
              
              if (parsed.type === 'complete' && streamSessionId && activeStreams.value[streamSessionId]) {
                activeStreams.value[streamSessionId].isComplete = true;
                activeStreams.value[streamSessionId].liveGeneration = false;
              }
            } catch (e) {
              console.warn('Failed to parse remaining SSE data:', line);
            }
          }
        }
        
        // ⚠️ 流结束但未收到 complete/[DONE] 事件 = 异常中断
        // 不自动设置 isComplete，让前端保持加载状态直到用户手动刷新
        // 这避免了网络波动导致停止按钮过早消失的问题
        // HITL: 如果正在等待审批，不设置错误状态
        if (streamSessionId && activeStreams.value[streamSessionId] && 
            !activeStreams.value[streamSessionId].isComplete &&
            !activeStreams.value[streamSessionId].isWaitingForApproval) {
            console.warn('[ChatService] Stream ended without complete event, possible network interruption');
            const stream = activeStreams.value[streamSessionId];
            const snap = await fetchTaskSnapshot({
              taskId: stream.taskId != null ? String(stream.taskId) : undefined,
              sessionId: streamSessionId,
              afterSequence: Number(stream.lastEventSequence || 0) || undefined,
              afterEventId: stream.lastEventId || undefined,
            });
            if (snap) {
              applyTaskSnapshotToStream(streamSessionId, snap);
              const status = String(snap.status || '');
              if (['queued', 'pending', 'running', 'cancelling'].includes(status)) {
                stream.liveGeneration = true;
                stream.isComplete = false;
                stream.error = undefined;
              }
            } else {
              stream.error = '连接意外中断，请重试';
              stream.isComplete = true;
            }
        }
        break;
      }

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';

      for (const line of lines) {
        if (line.trim() === '' || !line.startsWith('data: ')) continue;
        
        const jsonData = line.slice(6);
        if (jsonData === '[DONE]') {
            if (streamSessionId && activeStreams.value[streamSessionId]) {
                // HITL: 如果正在等待审批，不设置 isComplete，让 resumeAgentLoop 处理后续流程
                if (!activeStreams.value[streamSessionId].isWaitingForApproval) {
                    activeStreams.value[streamSessionId].isComplete = true;
                }
            }
            continue;
        }

        try {
          const parsed = JSON.parse(jsonData);
          if (streamSessionId && activeStreams.value[streamSessionId]) {
            projectRuntimeProgress(activeStreams.value[streamSessionId], parsed);
            const seq = Number(parsed.sequence || parsed.event?.sequence || 0);
            const eventId = String(parsed.event_id || parsed.event?.event_id || '');
            if (seq > 0 || eventId) {
              const stream = activeStreams.value[streamSessionId];
              if (seq > 0) {
                stream.lastEventSequence = Math.max(Number(stream.lastEventSequence || 0), seq);
              }
              if (eventId) {
                stream.lastEventId = eventId;
              }
            }
          }


          if (parsed.type === 'error') {
            handleError(new Error(parsed.message || '流式请求失败'), streamSessionId);
            return;
          }

          if (parsed.type === 'start' && parsed.session_id) {
            streamSessionId = parsed.session_id;
            if (streamSessionId) {
              // 从缓存中获取上一次的token使用信息，避免闪烁
              const cachedUsage = latestContextUsage.value[streamSessionId];
              const prevTokenCount = cachedUsage?.tokenCount || 0;
              const contextLimit = parsed.context_limit || cachedUsage?.limit || 128000;
              const initialMaxSteps = normalizeNumericField(parsed.max_steps);

              // 初始化或重置此会话的流状态，保留之前的token信息
              activeStreams.value[streamSessionId] = {
                content: '',
                isComplete: false,
                liveGeneration: true,
                snapshotIdle: false,
                messages: [],
                contextTokenCount: prevTokenCount,
                contextLimit: contextLimit,
                currentStep: 0,
                maxSteps: initialMaxSteps,
                userMessage: typeof parsed.display_message === 'string' && parsed.display_message.trim()
                  ? parsed.display_message
                  : data.message, // 优先使用后端规范化后的展示文本
                userMessageTime: formatIsoTime(parsed.created_at) // 使用会话创建时间
              };
              onStart(streamSessionId);
            }
          }

          // 处理上下文Token更新事件
          if (parsed.type === 'context_update' && streamSessionId) {
            const tokenCount = parsed.context_token_count ?? 0;
            const limit = parsed.context_limit ?? 128000;
            
            // 总是更新独立缓存（优先保证缓存被更新）
            latestContextUsage.value[streamSessionId] = { tokenCount, limit };
            
            // 如果活跃流还存在，也更新它
            if (activeStreams.value[streamSessionId]) {
              activeStreams.value[streamSessionId].contextTokenCount = tokenCount;
              activeStreams.value[streamSessionId].contextLimit = limit;
            }
          }

          // 处理警告事件（如上下文即将满）
          if (parsed.type === 'warning' && streamSessionId && activeStreams.value[streamSessionId]) {
            const warningMessage = parsed.message || '警告';
            console.warn('[Chat] Warning:', warningMessage);
            activeStreams.value[streamSessionId].messages.push({
              content: warningMessage,
              type: 'system',
              time: formatStreamTime()
            });
          }

          // 处理状态事件（如知识库预检索进度），不打断主回复流
          if (parsed.type === 'status' && streamSessionId && activeStreams.value[streamSessionId]) {
            const statusMessage = parsed.message || '';
            if (statusMessage) {
              const msgs = activeStreams.value[streamSessionId].messages;
              const last = msgs[msgs.length - 1];
              if (last && last.type === 'system' && last.content && String(last.content).startsWith('正在')) {
                last.content = statusMessage;
              } else {
                msgs.push({
                  content: statusMessage,
                  type: 'system',
                  time: formatStreamTime()
                });
              }
            }
          }

          // 处理 Agent Loop 步骤开始事件 → 中文进度（不刷分隔符）
          if (parsed.type === 'step_start' && streamSessionId && activeStreams.value[streamSessionId]) {
            const stepNumber = normalizeNumericField(parsed.step);
            const maxSteps = normalizeNumericField(parsed.max_steps);
            const stream = activeStreams.value[streamSessionId];
            if (maxSteps !== undefined) stream.maxSteps = maxSteps;
            if (stepNumber !== undefined) stream.currentStep = stepNumber;
            upsertProgressMessage(
              stream,
              buildProgressText({
                step: stepNumber,
                maxSteps: stream.maxSteps,
                interim: stream.content,
              }),
              formatStreamTime()
            );
          }

          // 处理 Agent Loop 步骤完成事件
          if (parsed.type === 'step_complete' && streamSessionId && activeStreams.value[streamSessionId]) {
            const stepNumber = normalizeNumericField(parsed.step);
            if (stepNumber !== undefined) {
              activeStreams.value[streamSessionId].currentStep = stepNumber;
            }
          }

          // 工具结果：汇总到一张折叠执行记录，并去重；中间旁白不固化为 AI
          if (parsed.type === 'tool_result' && streamSessionId && activeStreams.value[streamSessionId]) {
            applyToolResultToStream(
              activeStreams.value[streamSessionId],
              parsed as Record<string, unknown>
            );
          }

          // 处理工具消息(update事件) - 兼容旧 LangGraph 格式
          if (parsed.type === 'update' && streamSessionId && activeStreams.value[streamSessionId]) {
            const updateData = parsed.data;
            if (typeof updateData === 'string' && updateData.includes('ToolMessage')) {
              try {
                const contentMatch = updateData.match(/content='([^']*(?:\\'[^']*)*)'/);
                if (contentMatch) {
                  const toolContent = contentMatch[1].replace(/\\'/g, "'").replace(/\\n/g, '\n');
                  applyToolResultToStream(activeStreams.value[streamSessionId], {
                    type: 'tool_result',
                    tool_name: 'tool',
                    summary: toolContent.slice(0, 160),
                    tool_output: toolContent,
                    event_id: `legacy-${toolContent.slice(0, 40)}`,
                  });
                }
              } catch (e) {
                console.warn('Failed to parse tool message:', updateData);
              }
            }
          }

          // ⭐ 处理真正的流式输出 (type === 'stream') - Agent Loop 逐字流式
          if (parsed.type === 'stream' && streamSessionId && activeStreams.value[streamSessionId]) {
            const stream = activeStreams.value[streamSessionId];
            if (parsed.response_locale) {
              stream.responseLocale = String(parsed.response_locale);
            }
            // RC11：显式 progress 不进 final 气泡
            if (parsed.message_kind === 'progress') {
              upsertProgressMessage(
                stream,
                String(parsed.data || parsed.message || '进度更新'),
                formatStreamTime()
              );
            } else {
              const content = parsed.data;
              if (content) {
                stream.content += content;
              }
            }
            const shot = String(parsed.image_data_url || '');
            if (shot) {
              stream.imageDataUrls = [...(stream.imageDataUrls || []), shot];
            }
          }

          if (parsed.type === 'captcha_required' && streamSessionId && activeStreams.value[streamSessionId]) {
            const stream = activeStreams.value[streamSessionId];
            const text = String(parsed.message || '');
            if (text && !stream.content.includes(text)) {
              stream.content += (stream.content ? '\n' : '') + text;
            }
            const shot = String(parsed.image_data_url || '');
            if (shot) {
              stream.imageDataUrls = [...(stream.imageDataUrls || []), shot];
            }
            if (parsed.task_id) stream.taskId = parsed.task_id;
            applyBusinessTaskStatus(stream, 'paused');
          }

          if (
            parsed.type === 'progress' &&
            streamSessionId &&
            activeStreams.value[streamSessionId]
          ) {
            upsertProgressMessage(
              activeStreams.value[streamSessionId],
              String(parsed.message || parsed.data || '进度更新'),
              formatStreamTime()
            );
          }

          // ⭐ 流式结束事件
          if (parsed.type === 'stream_end' && streamSessionId && activeStreams.value[streamSessionId]) {
            demoteEnglishNarrationIfNeeded(
              activeStreams.value[streamSessionId],
              formatStreamTime()
            );
          }

          // 处理AI消息(message事件) - 兼容旧格式（非流式模式）
          if (parsed.type === 'message' && streamSessionId && activeStreams.value[streamSessionId]) {
            const content = parseMessageContent(parsed.data);
            if (content) {
              activeStreams.value[streamSessionId].content += content;
            }
          }

          // ⭐ 处理 HITL 中断事件
          if (parsed.type === 'interrupt' && streamSessionId && activeStreams.value[streamSessionId]) {
            console.log('[ChatService] Interrupt event received:', parsed);
            activeStreams.value[streamSessionId].interrupt = {
              id: parsed.interrupt_id || parsed.id,
              interrupt_id: parsed.interrupt_id,
              kind: parsed.kind,
              action_requests: parsed.action_requests || [],
            };
            activeStreams.value[streamSessionId].isWaitingForApproval = true;
          }

          // Tool/action counts come only from persisted runtime snapshots.

          // FR10：任务阶段 / 验收终态 / 租约冲突状态
          if (
            (parsed.type === 'task_started' ||
              parsed.type === 'task_completed' ||
              parsed.type === 'task_cancelled' ||
              parsed.type === 'task_blocked' ||
              parsed.type === 'task_cancelling' ||
              parsed.type === 'task_status' ||
              parsed.type === 'step_result' ||
              parsed.type === 'stage_changed' ||
              parsed.type === 'complete') &&
            streamSessionId &&
            activeStreams.value[streamSessionId]
          ) {
            const stream = activeStreams.value[streamSessionId];
            stream.taskId = parsed.task_id || stream.taskId;
            if (
              parsed.type === 'task_started' ||
              parsed.type === 'task_completed' ||
              parsed.type === 'task_cancelled' ||
              parsed.type === 'task_blocked' ||
              parsed.type === 'task_cancelling' ||
              parsed.type === 'complete' ||
              (parsed.type === 'task_status'
                && ['blocked', 'completed', 'cancelled', 'failed', 'paused', 'waiting_approval'].includes(
                  String(parsed.status || '')
                ))
            ) {
              applyBusinessTaskStatus(
                stream,
                String(parsed.status || parsed.type || '')
              );
            }
            if (parsed.response_locale) {
              stream.responseLocale = String(parsed.response_locale);
            }
            if (parsed.payload?.stage) {
              stream.currentStage = String(parsed.payload.stage);
            }
            const plan = parsed.payload?.stage_plan;
            if (Array.isArray(plan) && plan.length) {
              stream.stagePlan = plan as Array<{
                stage_id: string;
                goal?: string;
                acceptance?: string;
              }>;
            }
            if (parsed.acceptance) {
              stream.acceptance = parsed.acceptance as Record<string, unknown>;
            } else if (parsed.payload?.acceptance) {
              stream.acceptance = parsed.payload.acceptance as Record<
                string,
                unknown
              >;
            }
            const eff =
              (parsed.effective_config as Record<string, unknown> | undefined) ||
              (parsed.payload?.effective_config as
                | Record<string, unknown>
                | undefined);
            if (eff && typeof eff === 'object') {
              stream.effectiveConfig = {
                expected_business_steps: Number(
                  eff.expected_business_steps ?? 0
                ),
                completed_business_steps: Number(
                  eff.completed_business_steps ?? 0
                ),
                max_tool_actions: Number(eff.max_tool_actions ?? 0),
                used_tool_actions: Number(eff.used_tool_actions ?? 0),
                config_version: Number(eff.config_version ?? 0),
                config_hash: String(eff.config_hash || ''),
                response_locale: String(eff.response_locale || ''),
                progress_phase: String(eff.progress_phase || ''),
                phase_label: String(eff.phase_label || ''),
                wait_kind: String(eff.wait_kind || ''),
                wait_label: String(eff.wait_label || ''),
                root_cause: String(eff.root_cause || ''),
                stop_condition: String(eff.stop_condition || ''),
                evidence_summary:
                  eff.evidence_summary && typeof eff.evidence_summary === 'object'
                    ? (eff.evidence_summary as Record<string, unknown>)
                    : undefined,
                tool_call_summary:
                  eff.tool_call_summary && typeof eff.tool_call_summary === 'object'
                    ? (eff.tool_call_summary as Record<string, unknown>)
                    : undefined,
                loop_guard:
                  eff.loop_guard && typeof eff.loop_guard === 'object'
                    ? (eff.loop_guard as Record<string, unknown>)
                    : undefined,
                runtime_git: String(eff.runtime_git || ''),
                runtime_instance_id: String(eff.runtime_instance_id || ''),
                no_progress_threshold: Number(eff.no_progress_threshold ?? 0),
                retry_state: String(eff.retry_state || ''),
                tool_execution_status: String(eff.tool_execution_status || ''),
                business_check_status: String(eff.business_check_status || ''),
                business_assertions: Array.isArray(eff.business_assertions)
                  ? (eff.business_assertions as Array<Record<string, unknown>>)
                  : undefined,
                recovery_position:
                  eff.recovery_position && typeof eff.recovery_position === 'object'
                    ? (eff.recovery_position as Record<string, unknown>)
                    : undefined,
                primary_cta:
                  eff.primary_cta && typeof eff.primary_cta === 'object'
                    ? (eff.primary_cta as {
                        cta?: string;
                        label?: string;
                        blocker_code?: string;
                        next_case_id?: string | number;
                        command_hint?: string;
                      })
                    : null,
                case_coverage:
                  eff.case_coverage && typeof eff.case_coverage === 'object'
                    ? (eff.case_coverage as Record<string, unknown>)
                    : null,
                business_progress:
                  eff.business_progress && typeof eff.business_progress === 'object'
                    ? (eff.business_progress as Record<string, unknown>)
                    : null,
              };
              if (stream.effectiveConfig.response_locale) {
                stream.responseLocale = stream.effectiveConfig.response_locale;
              }
            }
            if (
              parsed.tool_execution_status
              || parsed.business_check_status
              || parsed.recovery_position
            ) {
              stream.effectiveConfig = {
                ...(stream.effectiveConfig || {}),
                tool_execution_status: String(
                  parsed.tool_execution_status
                  || stream.effectiveConfig?.tool_execution_status
                  || ''
                ),
                business_check_status: String(
                  parsed.business_check_status
                  || stream.effectiveConfig?.business_check_status
                  || ''
                ),
                business_assertions: Array.isArray(parsed.business_assertions)
                  ? (parsed.business_assertions as Array<Record<string, unknown>>)
                  : stream.effectiveConfig?.business_assertions,
                recovery_position:
                  parsed.recovery_position && typeof parsed.recovery_position === 'object'
                    ? (parsed.recovery_position as Record<string, unknown>)
                    : stream.effectiveConfig?.recovery_position,
              };
            }
            // stage_changed 可只推业务完成数
            if (
              parsed.type === 'stage_changed' &&
              stream.effectiveConfig &&
              parsed.payload
            ) {
              const p = parsed.payload as Record<string, unknown>;
              if (p.completed_business_steps != null) {
                stream.effectiveConfig.completed_business_steps = Number(
                  p.completed_business_steps
                );
              }
              if (p.expected_business_steps != null) {
                stream.effectiveConfig.expected_business_steps = Number(
                  p.expected_business_steps
                );
              }
            }
            stream.taskEvents = [...(stream.taskEvents || []), parsed];
            if (
              parsed.type === 'task_blocked' ||
              parsed.type === 'task_completed' ||
              parsed.type === 'task_cancelled' ||
              (parsed.type === 'task_status' &&
                String(parsed.status || '') === 'ambiguous')
            ) {
              // 业务已收口：停生成态，前端据此隐藏「停止」
              stream.liveGeneration = false;
              const reasons = Array.isArray(parsed.acceptance?.reasons)
                ? (parsed.acceptance.reasons as string[]).join('；')
                : Array.isArray(
                      (parsed.payload?.acceptance as { reasons?: string[] } | undefined)
                        ?.reasons
                    )
                  ? (
                      parsed.payload.acceptance as { reasons: string[] }
                    ).reasons.join('；')
                  : '';
              const st = String(parsed.status || stream.taskStatus || '');
              let label =
                parsed.type === 'task_completed'
                  ? (stream.acceptance?.test_result === 'failed' ? '测试执行已交付，业务用例未通过' : '任务已验收完成')
                  : `任务未完全完成${reasons ? `：${reasons}` : ''}`;
              if (st === 'cancelled' || st === 'cancelling') {
                label = st === 'cancelling' ? '任务取消中' : '任务已取消';
              } else if (st === 'blocked') {
                label = `任务未完全完成${reasons ? `：${reasons}` : ''}`;
              } else if (st === 'ambiguous') {
                label =
                  String(parsed.message || '') ||
                  '当前会话有多个未完成任务，请指定要继续哪一个（task_id）。';
              }
              if (shouldAppendTaskTerminalMessage(parsed)) {
                stream.messages.push({
                  content: label,
                  type: 'system',
                  time: formatStreamTime(),
                  isExpanded: false,
                });
              }
            }
          }

          if (parsed.type === 'complete' && streamSessionId && activeStreams.value[streamSessionId]) {
            const stream = activeStreams.value[streamSessionId];
            // ✅ 标记传输完成；RC09：不覆盖 cancelled/blocked 等业务终态
            stream.isComplete = true;
            stream.liveGeneration = false;
            demoteEnglishNarrationIfNeeded(stream, formatStreamTime());
            applyBusinessTaskStatus(
              stream,
              String(parsed.task_status || parsed.status || '')
            );
            if (parsed.code === 'waiting_user_captcha') {
              const text = String(parsed.message || '');
              if (text && !stream.content.includes(text)) {
                stream.content += (stream.content ? '\n' : '') + text;
              }
              const shot = String(parsed.image_data_url || '');
              if (shot && !(stream.imageDataUrls || []).includes(shot)) {
                stream.imageDataUrls = [...(stream.imageDataUrls || []), shot];
              }
              if (parsed.task_id) stream.taskId = parsed.task_id;
            }
            // complete 若只带 finished/空态且业务未完成，固化为 blocked，避免卡停在执行中
            const biz = String(parsed.task_status || parsed.status || '').trim();
            if (
              (!biz || biz === 'finished' || biz === 'running') &&
              !HARD_TASK_STATUSES.has(stream.taskStatus || '')
            ) {
              const bp = stream.effectiveConfig?.business_progress as
                | { completed?: number; expected?: number }
                | undefined;
              const done = Number(bp?.completed ?? 0);
              const exp = Number(bp?.expected ?? 0);
              if (exp > 0 && done < exp) {
                stream.taskStatus = 'blocked';
              }
            }
            if (parsed.acceptance) {
              stream.acceptance = parsed.acceptance as Record<string, unknown>;
            }
            
            // ⭐ 保存任务 ID
            if (parsed.task_id) {
              stream.taskId = parsed.task_id;
            }
            
            // ⭐ 处理脚本生成信息
            if (parsed.script_generation && parsed.script_generation.available) {
              stream.scriptGeneration = {
                available: true,
                playwrightSteps: parsed.script_generation.playwright_steps || 0,
                message: parsed.script_generation.message || '可生成自动化用例'
              };
              console.log('[ChatService] Script generation available:', parsed.script_generation);
            }
          }
        } catch (e) {
          console.warn('Failed to parse SSE data:', jsonData);
        }
      }
    }
  } catch (error) {
    handleError(error, streamSessionId);
  }
}

/**
 * 获取聊天历史记录
 * @param sessionId 会话ID
 * @param projectId 项目ID
 */
export async function getChatHistory(
  sessionId: string,
  projectId: number | string
): Promise<ApiResponse<ChatHistoryResponseData>> {
  const response = await request<ChatHistoryResponseData>({
    url: `${API_BASE_URL}/history/`,
    method: 'GET',
    params: {
      session_id: sessionId,
      project_id: String(projectId) // 确保转换为string
    }
  });

  if (response.success) {
    return {
      status: 'success',
      code: 200,
      message: response.message || 'success',
      data: response.data!,
      errors: undefined
    };
  } else {
    return {
      status: 'error',
      code: 500,
      message: response.error || 'Failed to get chat history',
      data: {} as ChatHistoryResponseData,
      errors: { detail: [response.error || 'Unknown error'] }
    };
  }
}

/**
 * 删除聊天历史记录
 * @param sessionId 要删除历史记录的会话ID
 * @param projectId 项目ID
 */
export async function deleteChatHistory(
  sessionId: string,
  projectId: number | string
): Promise<ApiResponse<null>> {
  const response = await request<null>({
    url: `${API_BASE_URL}/history/`,
    method: 'DELETE',
    params: {
      session_id: sessionId,
      project_id: String(projectId) // 确保转换为string
    }
  });

  if (response.success) {
    return {
      status: 'success',
      code: 200,
      message: response.message || '聊天历史记录已成功删除',
      data: null,
      errors: undefined
    };
  } else {
    return {
      status: 'error',
      code: 500,
      message: response.error || 'Failed to delete chat history',
      data: null,
      errors: { detail: [response.error || 'Unknown error'] }
    };
  }
}

/**
 * 回滚聊天历史记录到指定消息数量
 * @param sessionId 会话ID
 * @param projectId 项目ID
 * @param keepCount 要保留的消息数量
 */
export async function rollbackChatHistory(
  sessionId: string,
  projectId: number | string,
  keepCount: number
): Promise<ApiResponse<{ deleted_count: number; kept_count: number }>> {
  const response = await request<{ deleted_count: number; kept_count: number }>({
    url: `${API_BASE_URL}/history/`,
    method: 'PATCH',
    params: {
      session_id: sessionId,
      project_id: String(projectId)
    },
    data: {
      keep_count: keepCount
    }
  });

  if (response.success) {
    return {
      status: 'success',
      code: 200,
      message: response.message || '聊天历史已回滚',
      data: response.data!,
      errors: undefined
    };
  } else {
    return {
      status: 'error',
      code: 500,
      message: response.error || 'Failed to rollback chat history',
      data: { deleted_count: 0, kept_count: 0 },
      errors: { detail: [response.error || 'Unknown error'] }
    };
  }
}

/**
 * 获取用户的所有会话列表
 * @param projectId 项目ID
 */
export async function getChatSessions(projectId: number): Promise<ApiResponse<ChatSessionsResponseData>> {
  const response = await request<ChatSessionsResponseData | { data?: ChatSessionsResponseData }>({
    url: `${API_BASE_URL}/sessions/`,
    method: 'GET',
    params: {
      project_id: projectId
    }
  });

  if (response.success) {
    // 兼容：渲染器已包一层、或旧接口自带 data 时再取一层
    const raw = response.data as ChatSessionsResponseData & { data?: ChatSessionsResponseData };
    const payload =
      raw && (raw.sessions_detail !== undefined || raw.sessions !== undefined)
        ? raw
        : raw?.data && (raw.data.sessions_detail !== undefined || raw.data.sessions !== undefined)
          ? raw.data
          : (raw as ChatSessionsResponseData);

    return {
      status: 'success',
      code: 200,
      message: response.message || 'success',
      data: payload || ({} as ChatSessionsResponseData),
      errors: undefined
    };
  } else {
    return {
      status: 'error',
      code: (response as { status?: number }).status || 500,
      message: response.error || response.message || 'Failed to get chat sessions',
      data: {} as ChatSessionsResponseData,
      errors: { detail: [response.error || response.message || 'Unknown error'] }
    };
  }
}

/**
 * 修改会话的标题
 * @param sessionId 会话ID
 * @param projectId 项目ID
 * @param title 新标题
 */
export async function renameChatSession(
  sessionId: string,
  projectId: number | string,
  title: string
): Promise<ApiResponse<ChatSessionDetail>> {
  const response = await request<ChatSessionDetail>({
    url: `${API_BASE_URL}/sessions/`,
    method: 'PUT',
    data: {
      session_id: sessionId,
      project_id: String(projectId),
      title: title
    }
  });

  if (response.success) {
    return {
      status: 'success',
      code: 200,
      message: response.message || '修改会话标题成功',
      data: response.data!,
      errors: undefined
    };
  } else {
    return {
      status: 'error',
      code: 500,
      message: response.error || '修改会话标题失败',
      data: {} as ChatSessionDetail,
      errors: { detail: [response.error || 'Unknown error'] }
    };
  }
}

/**
 * 批量删除聊天历史记录
 * @param sessionIds 要删除的会话ID数组
 * @param projectId 项目ID
 */
export async function batchDeleteChatHistory(
  sessionIds: string[],
  projectId: number | string
): Promise<ApiResponse<{ deleted_count: number; processed_sessions: number; failed_sessions: any[] }>> {
  const response = await request<{ deleted_count: number; processed_sessions: number; failed_sessions: any[] }>({
    url: `${API_BASE_URL}/batch-delete/`,
    method: 'POST',
    data: {
      session_ids: sessionIds,
      project_id: String(projectId)
    }
  });

  if (response.success) {
    return {
      status: 'success',
      code: 200,
      message: response.message || '批量删除成功',
      data: response.data!,
      errors: undefined
    };
  } else {
    return {
      status: 'error',
      code: 500,
      message: response.error || '批量删除失败',
      data: { deleted_count: 0, processed_sessions: 0, failed_sessions: [] },
      errors: { detail: [response.error || 'Unknown error'] }
    };
  }
}

/**
 * 拉取任务快照 / 事件补取（FR10.3）
 */
export async function fetchTaskSnapshot(options: {
  taskId?: string;
  sessionId?: string;
  afterEventId?: string;
  afterSequence?: number;
}): Promise<Record<string, unknown> | null> {
  const authStore = useAuthStore();
  const token = authStore.getAccessToken;
  const params = new URLSearchParams();
  if (options.taskId) params.set('task_id', options.taskId);
  if (options.sessionId) params.set('session_id', options.sessionId);
  if (options.afterEventId) {
    params.set('after_event_id', options.afterEventId);
  }
  if (options.afterSequence && options.afterSequence > 0) {
    params.set('after_sequence', String(options.afterSequence));
  }
  try {
    const response = await fetch(
      `${getApiBaseUrl()}${AGENT_LOOP_TASK_API_URL}/?${params.toString()}`,
      {
        method: 'GET',
        headers: {
          Authorization: `Bearer ${token}`,
        },
      }
    );
    const data = await response.json();
    if (response.ok && data.status === 'success') {
      return (data.data || null) as Record<string, unknown> | null;
    }
    return null;
  } catch (error) {
    console.warn('[ChatService] fetchTaskSnapshot failed:', error);
    return null;
  }
}

/**
 * 任务执行配置预检（D04）
 */
export async function validateTaskExecutionConfig(payload: {
  overrides?: Record<string, unknown>;
  stage_plan?: Array<Record<string, unknown>>;
  auth_scope?: Record<string, unknown>;
}): Promise<{
  ok: boolean;
  effective_config?: Record<string, unknown>;
  summary?: string;
  error?: string;
}> {
  const authStore = useAuthStore();
  let token = authStore.getAccessToken;
  const url = `${getApiBaseUrl()}${AGENT_LOOP_API_URL}/config/validate/`;
  const doFetch = (accessToken: string) =>
    fetch(url, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${accessToken}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload || {}),
    });
  try {
    if (!token) return { ok: false, error: '未登录' };
    let response = await doFetch(token);
    if (response.status === 401) {
      const newToken = await refreshAccessToken();
      if (!newToken) return { ok: false, error: '登录已过期' };
      token = newToken;
      response = await doFetch(token);
    }
    const body = await response.json().catch(() => null);
    if (response.ok && body?.status === 'success') {
      const data = (body.data || {}) as Record<string, unknown>;
      return {
        ok: true,
        effective_config: (data.effective_config || {}) as Record<string, unknown>,
        summary: String(data.summary || ''),
      };
    }
    return {
      ok: false,
      error:
        (typeof body?.message === 'string' && body.message) ||
        `HTTP ${response.status}`,
    };
  } catch (e) {
    return {
      ok: false,
      error: e instanceof Error ? e.message : '网络错误',
    };
  }
}

/**
 * RC12：任务配置 PATCH（expected_version 乐观锁；409 冲突）
 */
export async function patchTaskExecutionConfig(payload: {
  task_id: string;
  expected_version: number;
  overrides?: Record<string, unknown>;
  reason?: string;
}): Promise<{
  ok: boolean;
  config_version?: number;
  budget?: Record<string, unknown>;
  summary?: string;
  error?: string;
  conflict?: boolean;
  current_version?: number;
}> {
  const authStore = useAuthStore();
  let token = authStore.getAccessToken;
  const url = `${getApiBaseUrl()}${AGENT_LOOP_API_URL}/config/`;
  const doFetch = (accessToken: string) =>
    fetch(url, {
      method: 'PATCH',
      headers: {
        Authorization: `Bearer ${accessToken}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload || {}),
    });
  try {
    if (!token) return { ok: false, error: '未登录' };
    let response = await doFetch(token);
    if (response.status === 401) {
      const newToken = await refreshAccessToken();
      if (!newToken) return { ok: false, error: '登录已过期' };
      token = newToken;
      response = await doFetch(token);
    }
    const body = await response.json().catch(() => null);
    if (response.ok && body?.status === 'success') {
      const data = (body.data || {}) as Record<string, unknown>;
      return {
        ok: true,
        config_version: Number(data.config_version || 0),
        budget: (data.budget || {}) as Record<string, unknown>,
        summary: String(data.summary || ''),
      };
    }
    const currentRaw = body?.errors?.current_version?.[0];
    return {
      ok: false,
      conflict: response.status === 409,
      current_version: currentRaw != null ? Number(currentRaw) : undefined,
      error:
        (typeof body?.message === 'string' && body.message) ||
        `HTTP ${response.status}`,
    };
  } catch (e) {
    return {
      ok: false,
      error: e instanceof Error ? e.message : '网络错误',
    };
  }
}

/**
 * 质量指标看板（FR10.4）
 * 返回 { data, error }：失败时透出 HTTP/业务原因，便于弹窗展示（不再吞成笼统「服务不可用」）。
 */
export async function fetchAgentQualityMetrics(options?: {
  scope?: 'user' | 'all';
  limit?: number;
}): Promise<{ data: Record<string, unknown> | null; error?: string }> {
  const authStore = useAuthStore();
  let token = authStore.getAccessToken;
  const params = new URLSearchParams();
  if (options?.scope) params.set('scope', options.scope);
  if (options?.limit) params.set('limit', String(options.limit));
  const url = `${getApiBaseUrl()}${AGENT_LOOP_API_URL}/metrics/?${params.toString()}`;

  const doFetch = (accessToken: string) =>
    fetch(url, {
      method: 'GET',
      headers: { Authorization: `Bearer ${accessToken}` },
    });

  try {
    if (!token) {
      return { data: null, error: '未登录或 access token 缺失' };
    }
    let response = await doFetch(token);
    if (response.status === 401) {
      const newToken = await refreshAccessToken();
      if (!newToken) {
        return { data: null, error: '登录已过期，请重新登录' };
      }
      token = newToken;
      response = await doFetch(token);
    }

    let body: { status?: string; message?: string; data?: unknown } | null = null;
    try {
      body = await response.json();
    } catch {
      return {
        data: null,
        error: `响应非 JSON（HTTP ${response.status}），请确认后端已部署 /agent-loop/metrics/`,
      };
    }

    if (response.ok && body?.status === 'success') {
      return {
        data: (body.data || {}) as Record<string, unknown>,
      };
    }
    const detail =
      (typeof body?.message === 'string' && body.message) ||
      `HTTP ${response.status}`;
    return { data: null, error: `获取指标失败：${detail}` };
  } catch (error) {
    console.warn('[ChatService] fetchAgentQualityMetrics failed:', error);
    return {
      data: null,
      error: error instanceof Error ? error.message : '网络错误，无法获取指标',
    };
  }
}

/**
 * 用快照恢复本地流状态（刷新/断线后续传）
 */
export function applyTaskSnapshotToStream(
  sessionId: string,
  snap: Record<string, unknown>
): void {
  const existing = activeStreams.value[sessionId];
  const wasLiveGenerating = Boolean(
    existing && !existing.isComplete && existing.liveGeneration
  );
  if (!activeStreams.value[sessionId]) {
    activeStreams.value[sessionId] = {
      content: '',
      isComplete: true,
      messages: [],
      liveGeneration: false,
    };
  }
  const stream = activeStreams.value[sessionId];
  stream.taskId = String(snap.task_id || stream.taskId || '');
  const status = String(snap.status || stream.taskStatus || '');
  stream.taskStatus = status;
  stream.currentStage = String(snap.current_stage || stream.currentStage || '');
  if (Array.isArray(snap.stage_plan)) {
    stream.stagePlan = snap.stage_plan as Array<{
      stage_id: string;
      goal?: string;
      acceptance?: string;
    }>;
  }
  if (snap.acceptance && typeof snap.acceptance === 'object') {
    stream.acceptance = snap.acceptance as Record<string, unknown>;
  }
  if (
    (snap.effective_config && typeof snap.effective_config === 'object')
    || (snap.progress_view && typeof snap.progress_view === 'object')
  ) {
    const eff = snapshotProgressConfig(snap);
    stream.effectiveConfig = {
      expected_business_steps: Number(eff.expected_business_steps ?? 0),
      completed_business_steps: Number(eff.completed_business_steps ?? 0),
      max_tool_actions: Number(eff.max_tool_actions ?? 0),
      used_tool_actions: Number(eff.used_tool_actions ?? 0),
      config_version: Number(eff.config_version ?? 0),
      config_hash: String(eff.config_hash || ''),
      response_locale: String(eff.response_locale || ''),
      progress_phase: String(eff.progress_phase || ''),
      phase_label: String(eff.phase_label || ''),
      wait_kind: String(eff.wait_kind || ''),
      wait_label: String(eff.wait_label || ''),
      root_cause: String(eff.root_cause || ''),
      stop_condition: String(eff.stop_condition || ''),
      evidence_summary:
        eff.evidence_summary && typeof eff.evidence_summary === 'object'
          ? (eff.evidence_summary as Record<string, unknown>)
          : undefined,
      tool_call_summary:
        eff.tool_call_summary && typeof eff.tool_call_summary === 'object'
          ? (eff.tool_call_summary as Record<string, unknown>)
          : undefined,
      loop_guard:
        eff.loop_guard && typeof eff.loop_guard === 'object'
          ? (eff.loop_guard as Record<string, unknown>)
          : undefined,
      runtime_git: String(eff.runtime_git || ''),
      runtime_instance_id: String(eff.runtime_instance_id || ''),
      no_progress_threshold: Number(eff.no_progress_threshold ?? 0),
      retry_state: String(eff.retry_state || ''),
      bound_project:
        eff.bound_project && typeof eff.bound_project === 'object'
          ? (eff.bound_project as Record<string, unknown>)
          : undefined,
      primary_cta:
        eff.primary_cta && typeof eff.primary_cta === 'object'
          ? (eff.primary_cta as {
              cta?: string;
              label?: string;
              blocker_code?: string;
              next_case_id?: string | number;
              command_hint?: string;
            })
          : null,
      case_coverage:
        eff.case_coverage && typeof eff.case_coverage === 'object'
          ? (eff.case_coverage as Record<string, unknown>)
          : null,
      business_progress:
        eff.business_progress && typeof eff.business_progress === 'object'
          ? (eff.business_progress as Record<string, unknown>)
          : null,
    };
    if (stream.effectiveConfig.response_locale) {
      stream.responseLocale = stream.effectiveConfig.response_locale;
    }
  }
  // 刷新恢复：最终报告 / 阻塞态不得丢失。优先用已提交的 final_response。
  const report = String(snap.final_response || snap.final_report || '').trim();
  if (report && !String(stream.content || '').trim()) {
    stream.content = report;
  }
  const settledStatuses = ['blocked', 'completed', 'cancelled', 'failed'];
  if (settledStatuses.includes(status)) {
    stream.liveGeneration = false;
    stream.isComplete = true;
  }
  // R28：按 event_id 去重合并；由快照原子恢复完成/审批/取消态
  const events = Array.isArray(snap.events) ? snap.events : [];
  if (events.length) {
    const prev = stream.taskEvents || [];
    const seen = new Set(
      prev
        .map((e) => String(e.event_id || e.sequence || ''))
        .filter(Boolean)
    );
    const merged = [...prev];
    for (const ev of events as Array<Record<string, unknown>>) {
      const key = String(ev.event_id || ev.sequence || '');
      if (key && seen.has(key)) continue;
      if (key) seen.add(key);
      merged.push(ev);
    }
    merged.sort((a, b) => Number(a.sequence || 0) - Number(b.sequence || 0));
    stream.taskEvents = merged;
    const lastSeq = merged.reduce(
      (max, ev) => Math.max(max, Number(ev.sequence || 0)),
      Number(stream.lastEventSequence || 0)
    );
    if (lastSeq > 0) stream.lastEventSequence = lastSeq;
    const lastWithId = [...merged].reverse().find((ev) => String(ev.event_id || '').trim());
    if (lastWithId?.event_id) stream.lastEventId = String(lastWithId.event_id);
  }
  const snapSeq = Number(snap.last_event_sequence || 0);
  if (snapSeq > 0) {
    stream.lastEventSequence = Math.max(Number(stream.lastEventSequence || 0), snapSeq);
  }

  // 切回页面只恢复阶段条/审批卡片；不得把 isComplete 置 false 冒充正在对话，
  // 也不得让快照审批触发自动 resume（见 restoredFromSnapshot）。
  const terminal = new Set([
    'completed',
    'task_completed',
    'task_cancelled',
    'failed',
    'cancelled',
    'blocked',
    'task_blocked',
    'paused',
  ]);
  const markInterruptFromSnapshot = (interrupt: {
    id: string;
    interrupt_id?: string;
    kind?: string;
    action_requests: Array<{
      name: string;
      args: Record<string, unknown>;
      description?: string;
      auto_reject?: boolean;
    }>;
  }) => {
    stream.interrupt = { ...interrupt, restoredFromSnapshot: true };
  };

  if (terminal.has(status)) {
    stream.isComplete = true;
    stream.liveGeneration = false;
    stream.snapshotIdle = !wasLiveGenerating;
    stream.isWaitingForApproval = false;
  } else if (status === 'awaiting_approval') {
    stream.isComplete = true;
    stream.liveGeneration = false;
    stream.snapshotIdle = !wasLiveGenerating;
    stream.isWaitingForApproval = true;
    const pendingAppr = snap.pending_approval as Record<string, unknown> | undefined;
    if (pendingAppr && pendingAppr.interrupt_id) {
      markInterruptFromSnapshot({
        id: String(pendingAppr.interrupt_id),
        interrupt_id: String(pendingAppr.interrupt_id),
        kind: String(pendingAppr.kind || 'write_confirmation'),
        action_requests: Array.isArray(pendingAppr.action_requests)
          ? (pendingAppr.action_requests as Array<{
              name: string;
              args: Record<string, unknown>;
              description?: string;
              auto_reject?: boolean;
            }>)
          : [],
      });
    } else {
      const approvalEvt = [...(stream.taskEvents || [])]
        .reverse()
        .find((e) => String(e.event_type || e.type || '') === 'approval_required');
      const payload = (approvalEvt?.payload || {}) as Record<string, unknown>;
      if (payload.interrupt_id || approvalEvt) {
        markInterruptFromSnapshot({
          id: String(payload.interrupt_id || ''),
          interrupt_id: String(payload.interrupt_id || ''),
          kind: String(payload.kind || 'write_confirmation'),
          action_requests: Array.isArray(payload.action_requests)
            ? (payload.action_requests as Array<{
                name: string;
                args: Record<string, unknown>;
                description?: string;
                auto_reject?: boolean;
              }>)
            : [],
        });
      }
    }
  } else if (wasLiveGenerating) {
    // 仅本页仍有活 SSE 时保持生成中
    stream.isComplete = false;
    stream.liveGeneration = true;
    stream.snapshotIdle = false;
    stream.isWaitingForApproval = false;
  } else {
    // running / cancelling / 空状态：切回只展示历史+阶段，不请求、不转圈
    stream.isComplete = true;
    stream.liveGeneration = false;
    stream.snapshotIdle = true;
    stream.isWaitingForApproval = false;
  }
}

/**
 * 停止 Agent Loop 生成
 * @param sessionId 要停止的会话ID
 */
export async function stopAgentLoop(
  sessionId: string
): Promise<ApiResponse<{ success: boolean; session_id: string; message: string }>> {
  const authStore = useAuthStore();
  const token = authStore.getAccessToken;

  try {
    const response = await fetch(`${getApiBaseUrl()}${AGENT_LOOP_STOP_API_URL}/`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${token}`
      },
      body: JSON.stringify({ session_id: sessionId })
    });

    const data = await response.json();

    if (response.ok && data.status === 'success') {
      return {
        status: 'success',
        code: 200,
        message: data.message || '已停止生成',
        data: data.data,
        errors: undefined
      };
    } else {
      return {
        status: 'error',
        code: response.status,
        message: data.message || '停止失败',
        data: { success: false, session_id: sessionId, message: '' },
        errors: data.errors || { detail: ['Unknown error'] }
      };
    }
  } catch (error) {
    console.error('[ChatService] Stop agent loop error:', error);
    return {
      status: 'error',
      code: 500,
      message: error instanceof Error ? error.message : '停止请求失败',
      data: { success: false, session_id: sessionId, message: '' },
      errors: { detail: [error instanceof Error ? error.message : 'Unknown error'] }
    };
  }
}

/**
 * 恢复被 HITL 中断的 Agent Loop 执行 (SSE 流式版本)
 *
 * 后端现在返回 SSE 流式响应，与主流格式一致。
 * 这样 resume 后的工具执行结果、LLM 响应都能实时流式展示。
 *
 * @param sessionId 会话ID
 * @param interruptId 中断事件ID
 * @param decision 用户决策 ('approve' | 'reject')
 * @param projectId 项目ID
 * @param signal 可选的 AbortSignal 用于中断请求
 */
export async function resumeAgentLoop(
  sessionId: string,
  interruptId: string,
  decision: 'approve' | 'reject',
  projectId: number,
  signal?: AbortSignal,
  knowledgeBaseId?: string | null,
  useKnowledgeBase?: boolean,
  actionCount?: number
): Promise<void> {
  const authStore = useAuthStore();
  let token = authStore.getAccessToken;

  // 确保 activeStreams 存在，如果不存在则初始化
  if (!activeStreams.value[sessionId]) {
    activeStreams.value[sessionId] = {
      content: '',
      isComplete: false,
      liveGeneration: true,
      snapshotIdle: false,
      messages: [],
      isWaitingForApproval: false,
    };
    console.log('[ChatService] Resume: Initialized activeStreams for session', sessionId);
  } else {
    // resume 前：中间过程说明降级为进度，不得固化成普通 AI 回复
    const pending = activeStreams.value[sessionId].content?.trim() || '';
    if (pending) {
      upsertProgressMessage(
        activeStreams.value[sessionId],
        buildProgressText({ interim: pending }),
        formatStreamTime()
      );
      activeStreams.value[sessionId].content = '';
    }
    // 清除中断状态，准备接收新的流
    activeStreams.value[sessionId].interrupt = undefined;
    activeStreams.value[sessionId].isWaitingForApproval = false;
    activeStreams.value[sessionId].isComplete = false;
    activeStreams.value[sessionId].liveGeneration = true;
    activeStreams.value[sessionId].snapshotIdle = false;
  }

  // 错误处理函数
  const handleError = (error: any) => {
    const isAbortError = error?.name === 'AbortError' ||
                         error?.message?.includes('aborted') ||
                         error?.message?.includes('The user aborted');

    if (isAbortError) {
      console.log('[ChatService] Resume stream aborted by user');
      if (activeStreams.value[sessionId]) {
        activeStreams.value[sessionId].isComplete = true;
      }
      return;
    }

    console.error('[ChatService] Resume stream error:', error);
    if (activeStreams.value[sessionId]) {
      activeStreams.value[sessionId].error = error.message || '恢复执行失败';
      activeStreams.value[sessionId].isComplete = true;
    }
  };

  if (!token) {
    handleError(new Error('未登录或登录已过期'));
    return;
  }

  try {
    // 构建 resume 数据（LangChain Command 格式）
    const resumeData: Record<string, any> = {
      session_id: sessionId,
      project_id: projectId,
      resume: {
        [interruptId]: {
          decisions: [{ type: decision }],
          action_count: actionCount || 1  // 传递工具调用数量
        }
      }
    };

    // 添加知识库参数
    if (knowledgeBaseId && useKnowledgeBase) {
      resumeData.knowledge_base_id = knowledgeBaseId;
      resumeData.use_knowledge_base = useKnowledgeBase;
    }

    let response = await fetch(`${getApiBaseUrl()}${AGENT_LOOP_API_URL}/resume/`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Accept': 'text/event-stream',
        'Authorization': `Bearer ${token}`
      },
      body: JSON.stringify(resumeData),
      signal
    });

    // Token 过期重试
    if (response.status === 401) {
      const newToken = await refreshAccessToken();
      if (newToken) {
        token = newToken;
        response = await fetch(`${getApiBaseUrl()}${AGENT_LOOP_API_URL}/resume/`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
            'Authorization': `Bearer ${token}`
          },
          body: JSON.stringify(resumeData),
          signal
        });
      } else {
        handleError(new Error('登录已过期，请重新登录'));
        return;
      }
    }

    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }

    const reader = response.body?.getReader();
    const decoder = new TextDecoder();

    if (!reader) {
      throw new Error('Failed to get response reader');
    }

    let buffer = '';
    while (true) {
      const { done, value } = await reader.read();

      if (done) {
        // 流结束，处理剩余数据
        if (buffer.trim()) {
          const remainingLines = buffer.split('\n');
          for (const line of remainingLines) {
            if (line.trim() === '' || !line.startsWith('data: ')) continue;
            const jsonData = line.slice(6);
            if (jsonData === '[DONE]') continue;

            try {
              const parsed = JSON.parse(jsonData);
              if (parsed.type === 'complete' && activeStreams.value[sessionId]) {
                activeStreams.value[sessionId].isComplete = true;
              }
            } catch {
              // 忽略解析异常
            }
          }
        }

        if (activeStreams.value[sessionId] && !activeStreams.value[sessionId].isComplete) {
          console.warn('[ChatService] Resume stream ended without complete event');
          activeStreams.value[sessionId].isComplete = true;
        }
        break;
      }

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';

      for (const line of lines) {
        if (line.trim() === '' || !line.startsWith('data: ')) continue;

        const jsonData = line.slice(6);
        if (jsonData === '[DONE]') {
          if (activeStreams.value[sessionId]) {
            activeStreams.value[sessionId].isComplete = true;
          }
          continue;
        }

        try {
          const parsed = JSON.parse(jsonData);
          if (sessionId && activeStreams.value[sessionId]) {
            projectRuntimeProgress(activeStreams.value[sessionId], parsed);
          }


          if (parsed.type === 'error') {
            handleError(new Error(parsed.message || '恢复执行失败'));
            return;
          }

          // resume_start 事件 - resume 开始
          if (parsed.type === 'resume_start' && activeStreams.value[sessionId]) {
            console.log('[ChatService] Resume started:', parsed.decision);
            const stream = activeStreams.value[sessionId];
            upsertProgressMessage(
              stream,
              parsed.kind === 'write_confirmation'
                ? '已确认，正在执行写入…'
                : `已确认，正在继续执行（${parsed.decision || 'approve'}）…`,
              formatStreamTime()
            );
          }

          // 租约占用 / 核对阻塞：确认后也要可见，避免「点了没反应」
          if (
            (parsed.type === 'task_blocked' || parsed.type === 'task_status') &&
            activeStreams.value[sessionId]
          ) {
            const stream = activeStreams.value[sessionId];
            const hint =
              String(parsed.message || '') ||
              String(
                (parsed.payload as { hint?: string } | undefined)?.hint || ''
              ) ||
              (parsed.type === 'task_blocked'
                ? '任务被阻塞，无法继续'
                : '任务状态已更新');
            upsertProgressMessage(stream, hint, formatStreamTime());
            applyBusinessTaskStatus(stream, String(parsed.status || stream.taskStatus || ''));
            stream.taskEvents = [...(stream.taskEvents || []), parsed];
          }

          // 处理上下文 Token 更新
          if (parsed.type === 'context_update' && activeStreams.value[sessionId]) {
            const tokenCount = parsed.context_token_count ?? 0;
            const limit = parsed.context_limit ?? 128000;
            latestContextUsage.value[sessionId] = { tokenCount, limit };
            activeStreams.value[sessionId].contextTokenCount = tokenCount;
            activeStreams.value[sessionId].contextLimit = limit;
          }

          // 处理步骤开始事件 → 中文进度
          if (parsed.type === 'step_start' && activeStreams.value[sessionId]) {
            const stepNumber = normalizeNumericField(parsed.step);
            const maxSteps = normalizeNumericField(parsed.max_steps);
            const stream = activeStreams.value[sessionId];
            if (maxSteps !== undefined) stream.maxSteps = maxSteps;
            if (stepNumber !== undefined) stream.currentStep = stepNumber;
            upsertProgressMessage(
              stream,
              buildProgressText({
                step: stepNumber,
                maxSteps: stream.maxSteps,
                interim: stream.content,
              }),
              formatStreamTime()
            );
          }

          // 处理步骤完成事件
          if (parsed.type === 'step_complete' && activeStreams.value[sessionId]) {
            const stepNumber = normalizeNumericField(parsed.step);
            if (stepNumber !== undefined) {
              activeStreams.value[sessionId].currentStep = stepNumber;
            }
          }

          // 处理工具结果事件（审批恢复路径同样汇总/去重）
          if (parsed.type === 'tool_result' && activeStreams.value[sessionId]) {
            applyToolResultToStream(
              activeStreams.value[sessionId],
              parsed as Record<string, unknown>
            );
          }

          // 处理 LLM 流式输出
          if (parsed.type === 'stream' && activeStreams.value[sessionId]) {
            const content = parsed.data;
            if (content) {
              activeStreams.value[sessionId].content += content;
            }
          }

          // 处理新的 HITL 中断（resume 后可能又触发新中断）
          if (parsed.type === 'interrupt' && activeStreams.value[sessionId]) {
            console.log('[ChatService] New interrupt after resume:', parsed);
            activeStreams.value[sessionId].interrupt = {
              id: parsed.interrupt_id || parsed.id,
              interrupt_id: parsed.interrupt_id,
              kind: parsed.kind,
              action_requests: parsed.action_requests || []
            };
            activeStreams.value[sessionId].isWaitingForApproval = true;
          }

          // 处理完成事件
          if (parsed.type === 'complete' && activeStreams.value[sessionId]) {
            const stream = activeStreams.value[sessionId];
            const status = String(parsed.status || '');
            const errCode = String(parsed.error_code || '');
            if (status === 'blocked' || errCode === 'must_reconcile') {
              upsertProgressMessage(
                stream,
                '恢复被拦截：存在未核对副作用，请新开一轮或先核对后再确认写入',
                formatStreamTime()
              );
            } else if (status === 'lease_held') {
              upsertProgressMessage(
                stream,
                '任务正由其他执行者处理，请稍后重试确认',
                formatStreamTime()
              );
            }
            stream.isComplete = true;
            stream.liveGeneration = false;
          }
        } catch (e) {
          console.warn('[ChatService] Failed to parse resume SSE data:', jsonData);
        }
      }
    }
  } catch (error) {
    handleError(error);
  }
}

/**
 * 恢复被 HITL 中断的 LangGraph Chat 执行（SSE 流式响应）
 * @param sessionId 会话ID
 * @param decision 用户决策 ('approve' | 'reject')
 * @param projectId 项目ID
 * @param onMessage 消息回调
 * @param onComplete 完成回调
 * @param onError 错误回调
 */
export async function resumeChatStream(
  sessionId: string,
  decision: 'approve' | 'reject',
  projectId: number,
  onMessage?: (content: string) => void,
  onComplete?: () => void,
  onError?: (error: string) => void,
  onInterrupt?: (interrupt: { id: string; action_requests: Array<{ name: string; args: Record<string, unknown>; description?: string }> }) => void
): Promise<void> {
  const authStore = useAuthStore();
  const token = authStore.getAccessToken;

  const resumeData = {
    session_id: sessionId,
    project_id: projectId,
    decision: decision
  };

  try {
    const response = await fetch(`${getApiBaseUrl()}/lg/chat/resume/`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${token}`
      },
      body: JSON.stringify(resumeData)
    });

    if (!response.ok) {
      const errorData = await response.json().catch(() => ({}));
      onError?.(errorData.error || `Resume failed: ${response.status}`);
      return;
    }

    const reader = response.body?.getReader();
    if (!reader) {
      onError?.('No response body');
      return;
    }

    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';

      for (const line of lines) {
        if (line.startsWith('data: ')) {
          const dataStr = line.slice(6).trim();
          if (dataStr === '[DONE]') {
            onComplete?.();
            return;
          }

          try {
            const parsed = JSON.parse(dataStr);

            if (parsed.type === 'message' && parsed.data) {
              onMessage?.(parsed.data);
            } else if (parsed.type === 'interrupt') {
              onInterrupt?.({
                id: parsed.interrupt_id,
                action_requests: parsed.action_requests || []
              });
            } else if (parsed.type === 'error') {
              onError?.(parsed.message || 'Unknown error');
            } else if (parsed.type === 'complete') {
              onComplete?.();
            }
          } catch {
            // 忽略解析错误
          }
        }
      }
    }

    // 清除中断状态
    clearInterruptState(sessionId);
    onComplete?.();
  } catch (error) {
    console.error('[ChatService] Resume chat stream error:', error);
    onError?.(error instanceof Error ? error.message : 'Resume failed');
  }
}

/**
 * 清除会话的中断状态
 * @param sessionId 会话ID
 */
export function clearInterruptState(sessionId: string): void {
  if (activeStreams.value[sessionId]) {
    activeStreams.value[sessionId].interrupt = undefined;
    activeStreams.value[sessionId].isWaitingForApproval = false;
  }
}
