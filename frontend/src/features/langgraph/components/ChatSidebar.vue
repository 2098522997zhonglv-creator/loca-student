<template>
  <div class="chat-sidebar">
    <div class="sidebar-header">
      <div class="sidebar-brand">
        <span class="sidebar-mark" aria-hidden="true" />
        <div class="sidebar-brand-text">
          <div class="sidebar-title">会话</div>
          <div class="sidebar-sub">{{ sessions.length ? `${sessions.length} 条记录` : '开始新对话' }}</div>
        </div>
      </div>

      <div v-if="selectedSessions.length === 0" class="header-row">
        <a-button type="primary" class="btn-new" @click="$emit('create-new-chat')">
          <template #icon>
            <icon-plus />
          </template>
          {{ text.newChat }}
        </a-button>
        <a-button
          v-if="sessions.length > 0"
          class="btn-select"
          @click="toggleSelectAll"
        >
          <template #icon>
            <icon-check-circle />
          </template>
          {{ text.selectAll }}
        </a-button>
      </div>

      <template v-else>
        <div class="header-row">
          <a-button type="primary" class="btn-new btn-new--full" @click="$emit('create-new-chat')">
            <template #icon>
              <icon-plus />
            </template>
            {{ text.newChat }}
          </a-button>
        </div>
        <div class="header-row header-row--bulk">
          <a-space>
            <a-button size="small" @click="toggleSelectAll">
              <template #icon>
                <icon-close-circle />
              </template>
              {{ text.clearSelection }}
            </a-button>
            <a-button
              type="primary"
              status="danger"
              size="small"
              @click="handleBatchDelete"
            >
              <template #icon>
                <icon-delete />
              </template>
              {{ text.batchDelete(selectedSessions.length) }}
            </a-button>
          </a-space>
        </div>
      </template>
    </div>

    <div class="chat-history-list">
      <div v-if="sessions.length === 0" class="empty-history">
        {{ text.noHistory }}
      </div>
      <div
        v-for="session in sessions"
        :key="session.id"
        :class="[
          'chat-history-item',
          session.id === currentSessionId ? 'active' : '',
          selectedSessions.includes(session.id) ? 'is-checked' : '',
        ]"
      >
        <a-checkbox
          v-model="selectedSessions"
          :value="session.id"
          class="history-item-checkbox"
          @click.stop
        />
        <div
          class="history-item-content"
          @click="editingSessionId !== session.id && $emit('switch-session', session.id)"
        >
          <div class="history-item-info">
            <template v-if="editingSessionId === session.id">
              <a-input
                v-model="editingTitle"
                size="mini"
                autofocus
                @press-enter="handleSaveRename(session.id)"
                @blur="handleSaveRename(session.id)"
                @keydown.esc="cancelRename"
                @click.stop
                class="rename-input"
              />
            </template>
            <template v-else>
              <div class="history-item-title" :title="session.title || text.untitledChat">
                {{ session.title || text.untitledChat }}
              </div>
            </template>
            <div class="history-item-meta">
              <span class="history-item-time">{{ formatTime(session.lastTime) }}</span>
              <span v-if="session.messageCount" class="history-item-count">{{ session.messageCount }} 条</span>
            </div>
          </div>
        </div>
        <div
          v-if="selectedSessions.length === 0 && editingSessionId !== session.id"
          class="history-item-actions"
        >
          <a-space :size="0">
            <a-button type="text" size="mini" @click.stop="startRename(session)">
              <template #icon>
                <icon-edit />
              </template>
            </a-button>
            <a-button type="text" size="mini" status="danger" @click.stop="$emit('delete-session', session.id)">
              <template #icon>
                <icon-delete />
              </template>
            </a-button>
          </a-space>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue';
import { Button as AButton, Checkbox as ACheckbox, Input as AInput, Space as ASpace, Modal, Message } from '@arco-design/web-vue';
import { IconPlus, IconDelete, IconCheckCircle, IconCloseCircle, IconEdit } from '@arco-design/web-vue/es/icon';
import { useAppI18n } from '@/composables/useAppI18n';

interface ChatSession {
  id: string;
  title: string;
  lastTime: Date;
  messageCount: number;
}

interface Props {
  sessions: ChatSession[];
  currentSessionId: string;
  isLoading: boolean;
}

const props = defineProps<Props>();
const { isEnglish } = useAppI18n();

const text = computed(() => (
  isEnglish.value
    ? {
        newChat: 'New Chat',
        selectAll: 'Select All',
        clearSelection: 'Clear Selection',
        batchDelete: (count: number) => `Batch Delete (${count})`,
        noHistory: 'No chat history',
        untitledChat: 'Untitled Chat',
        selectBeforeDelete: 'Select chats to delete first',
        confirmBatchDelete: 'Confirm Batch Delete',
        confirmBatchDeleteContent: (count: number) => `Delete the selected ${count} chat(s)? This action cannot be undone.`,
        confirmDelete: 'Delete',
        cancel: 'Cancel',
        unknownTime: 'Unknown time',
        today: 'Today',
        yesterday: 'Yesterday',
      }
    : {
        newChat: '新对话',
        selectAll: '全选',
        clearSelection: '取消全选',
        batchDelete: (count: number) => `批量删除 (${count})`,
        noHistory: '暂无历史对话',
        untitledChat: '未命名对话',
        selectBeforeDelete: '请先选择要删除的对话',
        confirmBatchDelete: '确认批量删除',
        confirmBatchDeleteContent: (count: number) => `确定要删除选中的 ${count} 个对话吗？此操作不可恢复。`,
        confirmDelete: '确认删除',
        cancel: '取消',
        unknownTime: '时间未知',
        today: '今天',
        yesterday: '昨天',
      }
));

const emit = defineEmits<{
  'create-new-chat': [];
  'switch-session': [id: string];
  'delete-session': [id: string];
  'batch-delete-sessions': [sessionIds: string[]];
  'rename-session': [id: string, title: string];
}>();

const selectedSessions = ref<string[]>([]);
const editingSessionId = ref<string | null>(null);
const editingTitle = ref<string>('');

const startRename = (session: ChatSession) => {
  editingSessionId.value = session.id;
  editingTitle.value = session.title;
};

const cancelRename = () => {
  editingSessionId.value = null;
  editingTitle.value = '';
};

const handleSaveRename = (id: string) => {
  if (!editingSessionId.value) return;
  const newTitle = editingTitle.value.trim();
  if (newTitle && newTitle !== props.sessions.find(s => s.id === id)?.title) {
    emit('rename-session', id, newTitle);
  }
  editingSessionId.value = null;
  editingTitle.value = '';
};

const isAllSelected = computed(() => {
  return props.sessions.length > 0 && selectedSessions.value.length === props.sessions.length;
});

const toggleSelectAll = () => {
  if (isAllSelected.value || selectedSessions.value.length > 0) {
    selectedSessions.value = [];
  } else {
    selectedSessions.value = props.sessions.map(session => session.id);
  }
};

const handleBatchDelete = () => {
  if (selectedSessions.value.length === 0) {
    Message.warning(text.value.selectBeforeDelete);
    return;
  }

  Modal.confirm({
    title: text.value.confirmBatchDelete,
    content: text.value.confirmBatchDeleteContent(selectedSessions.value.length),
    okText: text.value.confirmDelete,
    cancelText: text.value.cancel,
    okButtonProps: {
      status: 'danger',
    },
    onOk: () => {
      emit('batch-delete-sessions', [...selectedSessions.value]);
      selectedSessions.value = [];
    },
  });
};

const formatTime = (date: Date) => {
  if (!date || !(date instanceof Date) || isNaN(date.getTime()) || date.getTime() === 0) {
    return text.value.unknownTime;
  }

  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const yesterday = new Date(today);
  yesterday.setDate(yesterday.getDate() - 1);

  const hh = date.getHours().toString().padStart(2, '0');
  const mm = date.getMinutes().toString().padStart(2, '0');

  if (date >= today) {
    return `${hh}:${mm}`;
  }
  if (date >= yesterday) {
    return `${text.value.yesterday} ${hh}:${mm}`;
  }
  if (isEnglish.value) {
    return `${date.getMonth() + 1}/${date.getDate()} ${hh}:${mm}`;
  }
  return `${date.getMonth() + 1}月${date.getDate()}日 ${hh}:${mm}`;
};
</script>

<style scoped>
.chat-sidebar {
  width: 272px;
  flex-shrink: 0;
  background:
    linear-gradient(180deg, rgba(255, 255, 255, 0.96) 0%, rgba(247, 250, 249, 0.94) 100%);
  border-right: 1px solid rgba(15, 61, 56, 0.07);
  display: flex;
  flex-direction: column;
  min-height: 0;
}

.sidebar-header {
  padding: 14px 12px 12px;
  border-bottom: 1px solid rgba(15, 61, 56, 0.07);
}

.sidebar-brand {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
  padding: 0 2px;
}

.sidebar-mark {
  width: 9px;
  height: 9px;
  border-radius: 3px;
  background: linear-gradient(135deg, #0f766e, #14b8a6);
  box-shadow: 0 0 0 3px rgba(15, 118, 110, 0.14);
  flex-shrink: 0;
}

.sidebar-title {
  font-size: 13px;
  font-weight: 700;
  color: #0f3d38;
  letter-spacing: 0.02em;
  line-height: 1.2;
}

.sidebar-sub {
  margin-top: 2px;
  font-size: 11px;
  color: #7a9089;
}

.header-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
}

.header-row--bulk {
  margin-top: 10px;
}

.btn-new {
  flex: 1.35;
  border-radius: 10px !important;
  font-weight: 600;
  background: linear-gradient(135deg, #0f766e, #0d9488) !important;
  border: none !important;
  box-shadow: 0 6px 14px rgba(15, 118, 110, 0.18);
}

.btn-new--full {
  flex: 1;
  width: 100%;
}

.btn-select {
  flex: 1;
  border-radius: 10px !important;
  color: #35524a !important;
  background: rgba(15, 61, 56, 0.04) !important;
  border: 1px solid transparent !important;
}

.btn-select:hover {
  background: rgba(15, 118, 110, 0.08) !important;
  border-color: rgba(15, 118, 110, 0.12) !important;
}

.chat-history-list {
  flex: 1;
  overflow-y: auto;
  padding: 10px 8px 16px;
  overscroll-behavior: contain;
}

.empty-history {
  padding: 28px 16px;
  color: #7a9089;
  text-align: center;
  font-size: 13px;
}

.chat-history-item {
  padding: 10px 8px 10px 10px;
  border-radius: 12px;
  margin-bottom: 4px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 4px;
  border: 1px solid transparent;
  transition: background-color 0.16s ease, border-color 0.16s ease;
}

.chat-history-item:hover {
  background-color: rgba(15, 118, 110, 0.05);
}

.chat-history-item.active {
  background-color: rgba(15, 118, 110, 0.1);
  border-color: rgba(15, 118, 110, 0.12);
}

.chat-history-item.is-checked:not(.active) {
  background-color: rgba(15, 61, 56, 0.04);
}

.history-item-checkbox {
  margin-right: 6px;
  flex-shrink: 0;
}

.history-item-content {
  display: flex;
  align-items: center;
  flex: 1;
  min-width: 0;
  cursor: pointer;
}

.history-item-info {
  flex: 1;
  min-width: 0;
}

.history-item-title {
  font-size: 13px;
  font-weight: 550;
  color: #1e293b;
  margin-bottom: 3px;
  line-height: 1.35;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.chat-history-item.active .history-item-title {
  color: #0f3d38;
  font-weight: 650;
}

.history-item-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.history-item-time {
  font-size: 11px;
  color: #94a3b8;
  font-variant-numeric: tabular-nums;
}

.history-item-count {
  font-size: 11px;
  color: #a8b8b2;
}

.rename-input {
  width: 100%;
  margin-bottom: 4px;
}

.history-item-actions {
  opacity: 0;
  transition: opacity 0.16s ease;
  flex-shrink: 0;
}

.chat-history-item:hover .history-item-actions {
  opacity: 1;
}
</style>
