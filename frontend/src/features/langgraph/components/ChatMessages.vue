<template>
  <div class="chat-messages" ref="messagesContainer">
    <!-- 顶部加载更多历史记录按钮 -->
    <div v-if="hasMore && messages.length > 0" class="load-more-container">
      <button 
        class="load-more-btn" 
        :disabled="isLoadingMore" 
        @click="emit('load-more')"
      >
        <span v-if="isLoadingMore" class="loading-spinner"></span>
        <span class="load-more-text">
          {{ isLoadingMore ? text.loadingMore : text.loadMore }}
        </span>
      </button>
    </div>

    <div v-if="messages.length === 0" class="empty-chat">
      <div class="empty-stage" aria-hidden="true">
        <span class="empty-orb empty-orb--a" />
        <span class="empty-orb empty-orb--b" />
      </div>
      <div class="empty-icon">
        <img :src="brandLogoUrl" alt="" class="empty-logo" />
      </div>
      <h2 class="empty-brand">{{ text.brand }}</h2>
      <p class="empty-title">{{ text.emptyChat }}</p>
      <p class="empty-hint">{{ text.emptyHint }}</p>
    </div>

    <MessageItem
      v-for="(message, index) in messages"
      :key="messageKey(message, index)"
      :message="message"
      :floating-tool-image-src="floatingToolImageSrc"
      @toggle-expand="$emit('toggle-expand', $event)"
      @quote="$emit('quote', $event)"
      @retry="$emit('retry', $event)"
      @delete="$emit('delete', $event)"
      @preview-diagram="$emit('preview-diagram', $event)"
      @preview-html="$emit('preview-html', $event)"
      @tool-image-detected="$emit('tool-image-detected', $event)"
      @float-tool-image="$emit('float-tool-image', $event)"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, watch, nextTick, onMounted, onUnmounted, computed } from 'vue';
import MessageItem from './MessageItem.vue';
import { brandLogoUrl } from '@/utils/assetUrl';
import type { TodoDisplayPayload, ToolFileAttachment } from '@/features/langgraph/utils/toolResultParser';
import type { FileAsset } from '@/features/file-management/types';
import { useAppI18n } from '@/composables/useAppI18n';

interface ChatMessage {
  content: string;
  isUser: boolean;
  time: string;
  isLoading?: boolean;
  messageType?: 'human' | 'ai' | 'tool' | 'system' | 'agent_step' | 'step_separator';
  toolName?: string;
  todoPayload?: TodoDisplayPayload;
  isExpanded?: boolean;
  isStreaming?: boolean;
  imageBase64?: string;
  imageDataUrl?: string;
  fileAttachments?: ToolFileAttachment[];
  attachments?: FileAsset[];
  imageBase64List?: string[];
  imageDataUrls?: string[];
  isThinkingProcess?: boolean;
  isThinkingExpanded?: boolean;
  isProgress?: boolean;
  isExecutionLog?: boolean;
  toolEntries?: Array<{
    key: string;
    toolName: string;
    summary: string;
    detail: string;
    time: string;
    step?: number;
  }>;
  // Agent Step 专用字段
  stepNumber?: number;
  maxSteps?: number;
  stepStatus?: 'start' | 'complete' | 'error';
  // Step Separator 专用字段
  isStepSeparator?: boolean;
}

interface Props {
  messages: ChatMessage[];
  isLoading: boolean;
  floatingToolImageSrc?: string | null;
  hasMore?: boolean; // 🆕 是否还有更多历史消息
  isLoadingMore?: boolean; // 🆕 是否正在加载更多历史消息
}

const props = withDefaults(defineProps<Props>(), {
  floatingToolImageSrc: null,
  hasMore: false,
  isLoadingMore: false,
});
const { isEnglish } = useAppI18n();
const text = computed(() => (
  isEnglish.value
    ? {
        brand: 'Knowledge Studio',
        emptyChat: 'Ask about your knowledge, cases, or a live check',
        emptyHint: 'Pick a session on the left, or type below to begin.',
        loadMore: 'Load older messages',
        loadingMore: 'Loading...',
      }
    : {
        brand: '本地知识中心',
        emptyChat: '询问知识、用例，或发起一次实测',
        emptyHint: '从左侧打开会话，或在下方直接输入开始。',
        loadMore: '查看更早的历史记录',
        loadingMore: '正在加载历史记录...',
      }
));

const emit = defineEmits<{
  'toggle-expand': [message: ChatMessage];
  'quote': [message: ChatMessage];
  'retry': [message: ChatMessage];
  'delete': [message: ChatMessage];
  'preview-diagram': [payload: { xml: string; sourceMessage: ChatMessage }];
  'preview-html': [payload: { html: string; sourceMessage: ChatMessage }];
  'tool-image-detected': [src: string];
  'float-tool-image': [src: string];
  'load-more': []; // 🆕 加载更多历史记录事件
}>();

const messagesContainer = ref<HTMLElement | null>(null);
const userIsScrolling = ref(false); // 用户是否正在查看历史消息（离底则锁住自动滚底）

const messageKey = (message: ChatMessage, index: number): string => {
  const kind = message.messageType || (message.isUser ? 'human' : 'ai');
  const step = message.stepNumber != null ? `s${message.stepNumber}` : '';
  const tool = message.toolName || '';
  // 稳定一点的 key，避免纯 index 在流式追加时把滚动位置打乱
  return `${index}-${kind}-${step}-${tool}-${message.time || ''}-${String(message.content || '').slice(0, 24)}`;
};

// 检测用户是否在底部附近
const isNearBottom = (): boolean => {
  if (!messagesContainer.value) return true;
  const { scrollTop, scrollHeight, clientHeight } = messagesContainer.value;
  // 如果距离底部小于100px，认为用户在底部
  return scrollHeight - scrollTop - clientHeight < 100;
};

// 滚动到最新消息；force 用于主动发送后强制贴底（并解除上翻锁）
const scrollToBottom = async (force = false) => {
  await nextTick();
  if (!messagesContainer.value) return;
  if (force) {
    userIsScrolling.value = false;
  }
  if (!userIsScrolling.value) {
    messagesContainer.value.scrollTop = messagesContainer.value.scrollHeight;
  }
};

// 处理滚动事件
const handleScroll = () => {
  const nearBottom = isNearBottom();
  // 离开底部：立刻锁住自动滚底，方便翻看上一轮；回到底部才解锁
  userIsScrolling.value = !nearBottom;

  // 自动加载更多历史记录：当用户滚动到顶部附近且有更多数据时自动触发
  if (messagesContainer.value) {
    const { scrollTop } = messagesContainer.value;
    if (scrollTop < 50 && props.hasMore && !props.isLoadingMore) {
      emit('load-more');
    }
  }
};

// 监听消息数量变化，只在用户未主动滚动时自动滚动
watch(() => props.messages.length, () => {
  if (!userIsScrolling.value) {
    scrollToBottom();
  }
});

// 监听流式消息内容变化，只在用户未主动滚动时自动滚动
watch(() => {
  // 找到最后一条正在流式输出的消息
  const lastMessage = props.messages[props.messages.length - 1];
  if (lastMessage && lastMessage.isStreaming && lastMessage.messageType === 'ai') {
    return lastMessage.content;
  }
  return null;
}, (newContent) => {
  // 只有当内容确实发生变化且用户未主动滚动时才滚动
  if (newContent !== null && !userIsScrolling.value) {
    scrollToBottom();
  }
});

// 组件挂载时添加滚动监听
onMounted(() => {
  if (messagesContainer.value) {
    messagesContainer.value.addEventListener('scroll', handleScroll);
  }
});

// 组件卸载时移除滚动监听
onUnmounted(() => {
  if (messagesContainer.value) {
    messagesContainer.value.removeEventListener('scroll', handleScroll);
  }
});

// 暴露滚动方法和容器DOM引用给父组件
defineExpose({
  scrollToBottom,
  messagesContainer
});
</script>

<style scoped>
.chat-messages {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 28px clamp(16px, 3vw, 36px) 28px;
  display: flex;
  flex-direction: column;
  gap: 18px;
  background:
    radial-gradient(920px 320px at 18% -8%, rgba(10, 132, 255, 0.1), transparent 58%),
    radial-gradient(720px 280px at 92% 8%, rgba(0, 122, 255, 0.06), transparent 55%),
    linear-gradient(180deg, #f2f2f7 0%, #f7f7fa 42%, #f2f2f7 100%);
}

.load-more-container {
  display: flex;
  justify-content: center;
  align-items: center;
  margin-bottom: 4px;
  width: 100%;
}

.load-more-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  padding: 7px 16px;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.02em;
  color: #0b5f59;
  background: rgba(255, 255, 255, 0.72);
  border: 1px solid rgba(15, 118, 110, 0.16);
  border-radius: 10px;
  cursor: pointer;
  transition: background 0.2s ease, border-color 0.2s ease, transform 0.2s ease;
  outline: none;
}

.load-more-btn:hover:not(:disabled) {
  background: #fff;
  border-color: rgba(15, 118, 110, 0.32);
  transform: translateY(-1px);
}

.load-more-btn:active:not(:disabled) {
  transform: translateY(0);
  background: rgba(15, 118, 110, 0.08);
}

.load-more-btn:disabled {
  color: #9aada6;
  background: rgba(255, 255, 255, 0.5);
  border-color: rgba(15, 61, 56, 0.08);
  cursor: not-allowed;
}

.loading-spinner {
  width: 14px;
  height: 14px;
  border: 2px solid rgba(15, 118, 110, 0.16);
  border-top-color: #0f766e;
  border-radius: 50%;
  animation: spin 0.8s linear infinite;
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}

.empty-chat {
  position: relative;
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  text-align: center;
  gap: 8px;
  padding: 24px 16px 48px;
  animation: empty-in 0.55s ease both;
}

@keyframes empty-in {
  from {
    opacity: 0;
    transform: translateY(12px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.empty-stage {
  position: absolute;
  inset: 12% 10% auto;
  height: 220px;
  pointer-events: none;
  overflow: hidden;
}

.empty-orb {
  position: absolute;
  border-radius: 50%;
  filter: blur(2px);
  opacity: 0.55;
  animation: orb-drift 8s ease-in-out infinite alternate;
}

.empty-orb--a {
  width: 160px;
  height: 160px;
  left: 18%;
  top: 10%;
  background: radial-gradient(circle at 30% 30%, rgba(10, 132, 255, 0.28), rgba(0, 122, 255, 0.04));
}

.empty-orb--b {
  width: 120px;
  height: 120px;
  right: 16%;
  top: 28%;
  background: radial-gradient(circle at 40% 40%, rgba(0, 122, 255, 0.2), transparent 70%);
  animation-delay: -2.5s;
}

@keyframes orb-drift {
  from { transform: translate3d(0, 0, 0) scale(1); }
  to { transform: translate3d(12px, -10px, 0) scale(1.06); }
}

.empty-icon {
  position: relative;
  z-index: 1;
  width: 72px;
  height: 72px;
  display: flex;
  align-items: center;
  justify-content: center;
  margin-bottom: 8px;
}

.empty-logo {
  width: 72px;
  height: 72px;
  object-fit: contain;
  border-radius: 18px;
  filter: drop-shadow(0 14px 28px rgba(15, 61, 56, 0.16));
}

.empty-brand {
  position: relative;
  z-index: 1;
  margin: 0;
  font-size: clamp(28px, 4vw, 40px);
  font-weight: 700;
  letter-spacing: -0.03em;
  line-height: 1.15;
  color: #1c1c1e;
}

.empty-title {
  position: relative;
  z-index: 1;
  margin: 4px 0 0;
  max-width: 28rem;
  font-size: 16px;
  font-weight: 500;
  line-height: 1.5;
  color: #3a3a3c;
}

.empty-hint {
  position: relative;
  z-index: 1;
  margin: 0;
  max-width: 24rem;
  font-size: 13px;
  line-height: 1.55;
  color: #8e8e93;
}
</style>
