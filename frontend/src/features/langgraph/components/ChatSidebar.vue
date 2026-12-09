<template>
  <aside class="chat-sidebar" :class="{ 'is-selecting': selectMode }">
    <header class="sidebar-top">
      <div class="sidebar-heading">
        <h2>{{ text.sessions }}</h2>
        <span class="count">{{ sessions.length }}</span>
      </div>
      <div class="sidebar-tools">
        <a-tooltip :content="selectMode ? text.doneSelect : text.manage">
          <a-button
            type="text"
            size="mini"
            class="icon-tool"
            :class="{ 'is-on': selectMode }"
            @click="toggleSelectMode"
          >
            <template #icon>
              <icon-check-circle />
            </template>
          </a-button>
        </a-tooltip>
      </div>
    </header>

    <div class="new-chat-wrap">
      <button type="button" class="new-chat" @click="$emit('create-new-chat')">
        <icon-plus />
        <span>{{ text.newChat }}</span>
      </button>
    </div>

    <div class="session-list" role="list">
      <div v-if="sessions.length === 0" class="empty">
        {{ text.noHistory }}
      </div>

      <div
        v-for="session in sessions"
        :key="session.id"
        role="listitem"
        class="session"
        :class="{
          'is-active': session.id === currentSessionId,
          'is-checked': selectedSessions.includes(session.id),
        }"
        @click="onSessionClick(session)"
      >
        <a-checkbox
          v-if="selectMode"
          class="session-check"
          :model-value="selectedSessions.includes(session.id)"
          @click.stop
          @change="(v: boolean | (string | number | boolean)[]) => toggleOne(session.id, Boolean(v))"
        />

        <div class="session-main">
          <template v-if="editingSessionId === session.id">
            <a-input
              v-model="editingTitle"
              size="mini"
              autofocus
              class="rename-input"
              @press-enter="handleSaveRename(session.id)"
              @blur="handleSaveRename(session.id)"
              @keydown.esc="cancelRename"
              @click.stop
            />
          </template>
          <template v-else>
            <div class="session-title" :title="session.title || text.untitledChat">
              {{ session.title || text.untitledChat }}
            </div>
            <div class="session-time">{{ formatTime(session.lastTime) }}</div>
          </template>
        </div>

        <div
          v-if="!selectMode && editingSessionId !== session.id"
          class="session-actions"
          @click.stop
        >
          <a-button type="text" size="mini" @click="startRename(session)">
            <template #icon><icon-edit /></template>
          </a-button>
          <a-button type="text" size="mini" status="danger" @click="$emit('delete-session', session.id)">
            <template #icon><icon-delete /></template>
          </a-button>
        </div>
      </div>
    </div>

    <footer v-if="selectMode" class="select-bar">
      <button type="button" class="bar-link" @click="toggleSelectAll">
        {{ isAllSelected ? text.clearSelection : text.selectAll }}
      </button>
      <span class="bar-count">{{ text.selected(selectedSessions.length) }}</span>
      <a-button
        type="primary"
        status="danger"
        size="mini"
        class="bar-delete"
        :disabled="!selectedSessions.length"
        @click="handleBatchDelete"
      >
        {{ text.delete }}
      </a-button>
    </footer>
  </aside>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue';
import {
  Button as AButton,
  Checkbox as ACheckbox,
  Input as AInput,
  Tooltip as ATooltip,
  Modal,
  Message,
} from '@arco-design/web-vue';
import {
  IconPlus,
  IconDelete,
  IconCheckCircle,
  IconEdit,
} from '@arco-design/web-vue/es/icon';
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
        sessions: 'Chats',
        newChat: 'New chat',
        manage: 'Select',
        doneSelect: 'Done',
        selectAll: 'Select all',
        clearSelection: 'Clear',
        selected: (count: number) => `${count} selected`,
        delete: 'Delete',
        noHistory: 'No conversations yet',
        untitledChat: 'Untitled',
        selectBeforeDelete: 'Select chats first',
        confirmBatchDelete: 'Delete conversations',
        confirmBatchDeleteContent: (count: number) => `Delete ${count} conversation(s)? This cannot be undone.`,
        confirmDelete: 'Delete',
        cancel: 'Cancel',
        unknownTime: '—',
        today: 'Today',
        yesterday: 'Yesterday',
      }
    : {
        sessions: '会话',
        newChat: '新对话',
        manage: '多选',
        doneSelect: '完成',
        selectAll: '全选',
        clearSelection: '清空',
        selected: (count: number) => `已选 ${count}`,
        delete: '删除',
        noHistory: '暂无会话',
        untitledChat: '未命名对话',
        selectBeforeDelete: '请先选择会话',
        confirmBatchDelete: '删除会话',
        confirmBatchDeleteContent: (count: number) => `确定删除选中的 ${count} 个会话吗？此操作不可恢复。`,
        confirmDelete: '删除',
        cancel: '取消',
        unknownTime: '—',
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

const selectMode = ref(false);
const selectedSessions = ref<string[]>([]);
const editingSessionId = ref<string | null>(null);
const editingTitle = ref<string>('');

const isAllSelected = computed(
  () => props.sessions.length > 0 && selectedSessions.value.length === props.sessions.length,
);

function toggleSelectMode() {
  selectMode.value = !selectMode.value;
  if (!selectMode.value) {
    selectedSessions.value = [];
  }
}

function toggleOne(id: string, checked: boolean) {
  if (checked) {
    if (!selectedSessions.value.includes(id)) {
      selectedSessions.value = [...selectedSessions.value, id];
    }
  } else {
    selectedSessions.value = selectedSessions.value.filter((x) => x !== id);
  }
}

function onSessionClick(session: ChatSession) {
  if (editingSessionId.value === session.id) return;
  if (selectMode.value) {
    const on = selectedSessions.value.includes(session.id);
    toggleOne(session.id, !on);
    return;
  }
  emit('switch-session', session.id);
}

function startRename(session: ChatSession) {
  editingSessionId.value = session.id;
  editingTitle.value = session.title;
}

function cancelRename() {
  editingSessionId.value = null;
  editingTitle.value = '';
}

function handleSaveRename(id: string) {
  if (!editingSessionId.value) return;
  const newTitle = editingTitle.value.trim();
  if (newTitle && newTitle !== props.sessions.find((s) => s.id === id)?.title) {
    emit('rename-session', id, newTitle);
  }
  editingSessionId.value = null;
  editingTitle.value = '';
}

function toggleSelectAll() {
  if (isAllSelected.value) {
    selectedSessions.value = [];
  } else {
    selectedSessions.value = props.sessions.map((s) => s.id);
  }
}

function handleBatchDelete() {
  if (!selectedSessions.value.length) {
    Message.warning(text.value.selectBeforeDelete);
    return;
  }
  Modal.confirm({
    title: text.value.confirmBatchDelete,
    content: text.value.confirmBatchDeleteContent(selectedSessions.value.length),
    okText: text.value.confirmDelete,
    cancelText: text.value.cancel,
    okButtonProps: { status: 'danger' },
    onOk: () => {
      emit('batch-delete-sessions', [...selectedSessions.value]);
      selectedSessions.value = [];
      selectMode.value = false;
    },
  });
}

function formatTime(date: Date) {
  if (!date || !(date instanceof Date) || isNaN(date.getTime()) || date.getTime() === 0) {
    return text.value.unknownTime;
  }
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const yesterday = new Date(today);
  yesterday.setDate(yesterday.getDate() - 1);
  const hh = date.getHours().toString().padStart(2, '0');
  const mm = date.getMinutes().toString().padStart(2, '0');
  if (date >= today) return `${hh}:${mm}`;
  if (date >= yesterday) return `${text.value.yesterday} ${hh}:${mm}`;
  if (isEnglish.value) return `${date.getMonth() + 1}/${date.getDate()}`;
  return `${date.getMonth() + 1}/${date.getDate()}`;
}
</script>

<style scoped>
.chat-sidebar {
  width: 268px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  min-height: 0;
  height: 100%;
  background:
    linear-gradient(180deg, #f8fbfa 0%, #f3f7f5 48%, #eef4f1 100%);
  border-right: 1px solid rgba(15, 61, 56, 0.07);
}

.sidebar-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 16px 14px 4px;
  flex-shrink: 0;
}

.sidebar-heading {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
}

.sidebar-heading h2 {
  margin: 0;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: #0f3d38;
}

.count {
  font-size: 11px;
  color: #8aa098;
  font-variant-numeric: tabular-nums;
}

.icon-tool {
  color: #6b7c76 !important;
  border-radius: 8px !important;
}

.icon-tool.is-on {
  color: #0f766e !important;
  background: rgba(15, 118, 110, 0.1) !important;
}

.new-chat-wrap {
  padding: 10px 12px 8px;
  flex-shrink: 0;
}

.new-chat {
  appearance: none;
  width: 100%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  height: 38px;
  border: 0;
  border-radius: 12px;
  background: linear-gradient(160deg, #12857c, #0f766e 55%, #0b5f59);
  color: #fff;
  font: inherit;
  font-size: 13px;
  font-weight: 650;
  cursor: pointer;
  box-shadow: 0 8px 18px rgba(15, 118, 110, 0.22);
  transition: filter 0.15s ease, transform 0.15s ease, box-shadow 0.15s ease;
}

.new-chat:hover {
  filter: brightness(1.05);
  box-shadow: 0 10px 22px rgba(15, 118, 110, 0.26);
}

.new-chat:active {
  transform: translateY(1px);
  box-shadow: 0 4px 12px rgba(15, 118, 110, 0.18);
}

.session-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 8px 16px;
  overscroll-behavior: contain;
}

.empty {
  padding: 36px 12px;
  text-align: center;
  color: #94a3b8;
  font-size: 13px;
}

.session {
  position: relative;
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 11px 12px;
  margin-bottom: 3px;
  border-radius: 12px;
  cursor: pointer;
  transition: background 0.14s ease, transform 0.14s ease;
}

.session:hover {
  background: rgba(255, 255, 255, 0.72);
}

.session.is-active {
  background: rgba(255, 255, 255, 0.92);
  box-shadow: 0 6px 16px rgba(15, 61, 56, 0.05);
}

.session.is-active::before {
  content: '';
  position: absolute;
  left: 4px;
  top: 10px;
  bottom: 10px;
  width: 3px;
  border-radius: 3px;
  background: #0f766e;
}

.session.is-checked {
  background: rgba(15, 118, 110, 0.08);
}

.session-check {
  margin-top: 2px;
  flex-shrink: 0;
}

.session-main {
  flex: 1;
  min-width: 0;
}

.session-title {
  font-size: 13px;
  font-weight: 500;
  color: #243b36;
  line-height: 1.4;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.session.is-active .session-title {
  color: #0f3d38;
  font-weight: 650;
}

.session-time {
  margin-top: 3px;
  font-size: 11px;
  color: #9aada6;
  font-variant-numeric: tabular-nums;
}

.rename-input {
  width: 100%;
}

.session-actions {
  opacity: 0;
  display: flex;
  flex-shrink: 0;
  transition: opacity 0.14s ease;
}

.session:hover .session-actions {
  opacity: 1;
}

.select-bar {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 12px calc(10px + env(safe-area-inset-bottom, 0px));
  border-top: 1px solid rgba(15, 61, 56, 0.08);
  background: rgba(255, 255, 255, 0.96);
  backdrop-filter: blur(8px);
}

.bar-link {
  appearance: none;
  border: 0;
  background: transparent;
  color: #0f766e;
  font: inherit;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  padding: 0;
}

.bar-count {
  flex: 1;
  text-align: center;
  font-size: 12px;
  color: #64748b;
  font-variant-numeric: tabular-nums;
}

.bar-delete {
  border-radius: 8px !important;
  min-width: 56px;
}
</style>
