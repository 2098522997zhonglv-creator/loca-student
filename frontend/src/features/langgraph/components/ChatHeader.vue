<template>
  <div class="chat-header-container">
    <div class="chat-header">
      <div class="left">
        <label class="kb-switch">
          <span>{{ text.knowledgeBase }}</span>
          <a-switch
            :model-value="useKnowledgeBase"
            size="small"
            @update:model-value="handleKnowledgeBaseToggle"
          />
        </label>

        <div v-if="useKnowledgeBase" class="kb-pick">
          <KnowledgeBaseSelector
            :project-id="projectId"
            :use-knowledge-base="useKnowledgeBase"
            :selected-knowledge-base-id="selectedKnowledgeBaseId"
            :similarity-threshold="similarityThreshold"
            :top-k="topK"
            @update:use-knowledge-base="$emit('update:use-knowledge-base', $event)"
            @update:selected-knowledge-base-id="$emit('update:selected-knowledge-base-id', $event)"
            @update:similarity-threshold="$emit('update:similarity-threshold', $event)"
            @update:top-k="$emit('update:top-k', $event)"
          />
        </div>

        <div class="divider" aria-hidden="true" />

        <div class="prompt-pick">
          <span class="field-label">{{ text.promptLabel }}</span>
          <a-select
            v-model="selectedPromptId"
            :placeholder="defaultPrompt ? defaultPrompt.name : text.selectPrompt"
            class="prompt-select"
            allow-clear
            size="small"
            :loading="promptsLoading"
            :fallback-option="false"
            @change="handlePromptChange"
            @popup-visible-change="handleDropdownVisibleChange"
          >
            <a-option
              v-for="prompt in userPrompts"
              :key="prompt.id"
              :value="prompt.id"
              :label="prompt.name"
            >
              <span>{{ prompt.name }}</span>
              <a-tag
                v-if="prompt.is_default"
                color="arcoblue"
                size="small"
                style="margin-left: 8px;"
              >{{ text.default }}</a-tag>
            </a-option>
          </a-select>
        </div>
      </div>

      <a-dropdown trigger="click" position="br">
        <a-button type="text" size="small" class="more-btn">
          <template #icon><icon-more /></template>
        </a-button>
        <template #content>
          <a-doption @click="$emit('show-system-prompt')">{{ text.managePrompts }}</a-doption>
          <a-doption @click="goToLlmConfigs">{{ text.llmConfig }}</a-doption>
          <a-doption @click="$emit('show-tool-approval-settings')">{{ text.toolApproval }}</a-doption>
          <a-doption v-if="hasMessages" @click="$emit('clear-chat')">
            <span class="danger">{{ text.clearChat }}</span>
          </a-doption>
        </template>
      </a-dropdown>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, watch, computed } from 'vue';
import { useRouter } from 'vue-router';
import {
  Button as AButton,
  Tag as ATag,
  Switch as ASwitch,
  Select as ASelect,
  Option as AOption,
  Dropdown as ADropdown,
  Doption as ADoption,
} from '@arco-design/web-vue';
import { IconMore } from '@arco-design/web-vue/es/icon';
import KnowledgeBaseSelector from './KnowledgeBaseSelector.vue';
import { getUserPrompts, getDefaultPrompt } from '@/features/prompts/services/promptService';
import type { UserPrompt } from '@/features/prompts/types/prompt';
import { useAppI18n } from '@/composables/useAppI18n';
import { toArray } from '@/utils/responseHelpers';

const router = useRouter();
const { isEnglish } = useAppI18n();

const text = computed(() => (
  isEnglish.value
    ? {
        knowledgeBase: 'KB',
        promptLabel: 'Prompt',
        selectPrompt: 'Select prompt',
        default: 'Default',
        managePrompts: 'Manage prompts',
        llmConfig: 'LLM config',
        toolApproval: 'Tool approval',
        clearChat: 'Clear chat',
      }
    : {
        knowledgeBase: '知识库',
        promptLabel: '提示词',
        selectPrompt: '选择提示词',
        default: '默认',
        managePrompts: '管理提示词',
        llmConfig: 'LLM 配置',
        toolApproval: '工具审批',
        clearChat: '清除对话',
      }
));

interface Props {
  sessionId: string;
  hasMessages: boolean;
  projectId: number | null;
  useKnowledgeBase: boolean;
  selectedKnowledgeBaseId: string | null;
  similarityThreshold: number;
  topK: number;
  selectedPromptId: number | null;
}

const props = defineProps<Props>();

const emit = defineEmits<{
  (e: 'clear-chat'): void;
  (e: 'show-system-prompt'): void;
  (e: 'show-tool-approval-settings'): void;
  (e: 'update:use-knowledge-base', value: boolean): void;
  (e: 'update:selected-knowledge-base-id', value: string | null): void;
  (e: 'update:similarity-threshold', value: number): void;
  (e: 'update:top-k', value: number): void;
  (e: 'update:selected-prompt-id', value: number | null): void;
}>();

const goToLlmConfigs = () => router.push('/llm-configs');

const selectedPromptId = ref<number | null>(props.selectedPromptId);
const userPrompts = ref<UserPrompt[]>([]);
const defaultPrompt = ref<UserPrompt | null>(null);
const promptsLoading = ref(false);

const loadUserPrompts = async () => {
  promptsLoading.value = true;
  try {
    const [promptsResponse, defaultResponse] = await Promise.all([
      getUserPrompts({ is_active: true, ordering: 'name', page_size: 100 }),
      getDefaultPrompt(),
    ]);

    if (promptsResponse.status === 'success' && promptsResponse.data) {
      let allPrompts = toArray<UserPrompt>((promptsResponse.data as any)?.results ?? promptsResponse.data);
      if (!Array.isArray(allPrompts)) allPrompts = [];
      allPrompts = allPrompts.filter((p) => (p.prompt_type || 'general') === 'general');
      userPrompts.value = allPrompts.sort((a, b) => {
        if (a.is_default && !b.is_default) return -1;
        if (!a.is_default && b.is_default) return 1;
        return a.name.localeCompare(b.name);
      });
      if (selectedPromptId.value !== null) {
        const ok = userPrompts.value.some((p) => p.id === selectedPromptId.value);
        if (!ok) {
          selectedPromptId.value = null;
          emit('update:selected-prompt-id', null);
        }
      }
    }

    if (defaultResponse.status === 'success' && defaultResponse.data) {
      defaultPrompt.value = defaultResponse.data;
      if (selectedPromptId.value === null && !props.selectedPromptId) {
        selectedPromptId.value = defaultPrompt.value.id;
        emit('update:selected-prompt-id', defaultPrompt.value.id);
      }
    }
  } catch (error) {
    console.error('加载用户提示词失败:', error);
    userPrompts.value = [];
    defaultPrompt.value = null;
  } finally {
    promptsLoading.value = false;
  }
};

const handlePromptChange = (promptId: number | null) => {
  selectedPromptId.value = promptId;
  emit('update:selected-prompt-id', promptId);
};

const handleDropdownVisibleChange = (visible: boolean) => {
  if (visible) loadUserPrompts();
};

const handleKnowledgeBaseToggle = (value: string | number | boolean) => {
  emit('update:use-knowledge-base', Boolean(value));
};

watch(() => props.selectedPromptId, (v) => { selectedPromptId.value = v; });
onMounted(() => loadUserPrompts());
defineExpose({ refreshPrompts: loadUserPrompts });
</script>

<style scoped>
.chat-header-container {
  position: relative;
  flex-shrink: 0;
  background: rgba(255, 255, 255, 0.78);
  border-bottom: 1px solid rgba(15, 61, 56, 0.06);
  backdrop-filter: blur(14px) saturate(1.1);
  z-index: 2;
}

.chat-header {
  height: 52px;
  padding: 0 clamp(12px, 2vw, 20px);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  box-sizing: border-box;
}

.left {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  flex: 1;
  overflow: hidden;
}

.kb-switch {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  font-weight: 600;
  color: #3d5a52;
  white-space: nowrap;
  cursor: pointer;
  flex-shrink: 0;
}

.kb-pick {
  min-width: 0;
  flex-shrink: 1;
  overflow: hidden;
}

.kb-pick :deep(.knowledge-base-selector) {
  padding: 0;
}

.kb-pick :deep(.advanced-settings) {
  position: absolute;
  left: 16px;
  top: calc(100% + 6px);
  z-index: 6;
  background: #fff;
  border: 1px solid rgba(15, 61, 56, 0.1);
  border-radius: 12px;
  padding: 12px;
  box-shadow: 0 12px 32px rgba(15, 61, 56, 0.12);
}

.divider {
  width: 1px;
  height: 16px;
  background: rgba(15, 61, 56, 0.1);
  flex-shrink: 0;
}

.prompt-pick {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.field-label {
  font-size: 12px;
  color: #7a9089;
  white-space: nowrap;
}

.prompt-select {
  width: 180px;
  max-width: 28vw;
}

.more-btn {
  color: #6b7c76 !important;
  border-radius: 8px !important;
  flex-shrink: 0;
}

.danger {
  color: #dc2626;
}

@media (max-width: 860px) {
  .field-label,
  .divider {
    display: none;
  }
  .prompt-select {
    width: 140px;
  }
}
</style>
