<template>
  <div class="chat-header-container">
    <div class="chat-header">
      <div class="chat-actions-primary">
        <div class="kb-toggle">
          <span class="toggle-label">{{ text.knowledgeBase }}</span>
          <a-switch
            :model-value="useKnowledgeBase"
            size="small"
            @update:model-value="handleKnowledgeBaseToggle"
          />
        </div>

        <div v-if="useKnowledgeBase" class="kb-inline">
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

        <div class="prompt-selector">
          <span class="prompt-label">{{ text.promptLabel }}</span>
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
                color="blue"
                size="small"
                style="margin-left: 8px;"
              >{{ text.default }}</a-tag>
            </a-option>
          </a-select>
        </div>
      </div>

      <div class="chat-actions-secondary">
        <a-dropdown trigger="click" position="br">
          <a-button type="text" size="small" class="more-btn">
            <template #icon><icon-more /></template>
            {{ text.more }}
          </a-button>
          <template #content>
            <a-doption @click="$emit('show-system-prompt')">
              <span class="menu-item">
                <icon-file />
                {{ text.managePrompts }}
              </span>
            </a-doption>
            <a-doption @click="goToLlmConfigs">
              <span class="menu-item">
                <icon-settings />
                {{ text.llmConfig }}
              </span>
            </a-doption>
            <a-doption @click="$emit('show-tool-approval-settings')">
              <span class="menu-item">
                <icon-thunderbolt />
                {{ text.toolApproval }}
              </span>
            </a-doption>
            <a-doption
              v-if="hasMessages"
              class="danger-option"
              @click="$emit('clear-chat')"
            >
              <span class="menu-item menu-item--danger">
                <icon-delete />
                {{ text.clearChat }}
              </span>
            </a-doption>
          </template>
        </a-dropdown>
      </div>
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
import {
  IconDelete,
  IconSettings,
  IconThunderbolt,
  IconFile,
  IconMore,
} from '@arco-design/web-vue/es/icon';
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
        knowledgeBase: 'Knowledge Base',
        promptLabel: 'Prompt',
        selectPrompt: 'Select prompt',
        default: 'Default',
        managePrompts: 'Manage Prompts',
        llmConfig: 'LLM Config',
        toolApproval: 'Tool Approval',
        clearChat: 'Clear Chat',
        more: 'More',
      }
    : {
        knowledgeBase: '知识库',
        promptLabel: '提示词',
        selectPrompt: '选择提示词',
        default: '默认',
        managePrompts: '管理提示词',
        llmConfig: 'LLM配置',
        toolApproval: '工具审批',
        clearChat: '清除对话',
        more: '更多',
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

const goToLlmConfigs = () => {
  router.push('/llm-configs');
};

const selectedPromptId = ref<number | null>(props.selectedPromptId);
const userPrompts = ref<UserPrompt[]>([]);
const defaultPrompt = ref<UserPrompt | null>(null);
const promptsLoading = ref(false);

const loadUserPrompts = async () => {
  promptsLoading.value = true;
  try {
    const [promptsResponse, defaultResponse] = await Promise.all([
      getUserPrompts({
        is_active: true,
        ordering: 'name',
        page_size: 100
      }),
      getDefaultPrompt()
    ]);

    if (promptsResponse.status === 'success' && promptsResponse.data) {
      let allPrompts = toArray<UserPrompt>((promptsResponse.data as any)?.results ?? promptsResponse.data);
      if (!Array.isArray(allPrompts)) {
        allPrompts = [];
      }

      allPrompts = allPrompts.filter(prompt =>
        (prompt.prompt_type || 'general') === 'general'
      );

      userPrompts.value = allPrompts.sort((a, b) => {
        if (a.is_default && !b.is_default) return -1;
        if (!a.is_default && b.is_default) return 1;
        return a.name.localeCompare(b.name);
      });

      if (selectedPromptId.value !== null) {
        const selectedExists = userPrompts.value.some(p => p.id === selectedPromptId.value);
        if (!selectedExists) {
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
  if (visible) {
    loadUserPrompts();
  }
};

const handleKnowledgeBaseToggle = (value: string | number | boolean) => {
  emit('update:use-knowledge-base', Boolean(value));
};

watch(
  () => props.selectedPromptId,
  (newValue) => {
    selectedPromptId.value = newValue;
  }
);

onMounted(() => {
  loadUserPrompts();
});

defineExpose({
  refreshPrompts: loadUserPrompts
});
</script>

<style scoped>
.chat-header-container {
  position: relative;
  background: rgba(255, 255, 255, 0.96);
  border-bottom: 1px solid rgba(15, 61, 56, 0.07);
  z-index: 2;
  flex-shrink: 0;
}

.chat-header {
  padding: 8px 14px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 44px;
  box-sizing: border-box;
}

.chat-actions-primary {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex: 1;
  overflow: hidden;
}

.chat-actions-secondary {
  flex-shrink: 0;
}

.kb-toggle {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 4px 10px;
  background: rgba(15, 118, 110, 0.07);
  border-radius: 999px;
  font-size: 12px;
  flex-shrink: 0;
}

.toggle-label {
  color: #35524a;
  font-weight: 600;
  white-space: nowrap;
}

.kb-inline {
  min-width: 0;
  flex-shrink: 1;
  overflow: hidden;
}

.kb-inline :deep(.knowledge-base-selector) {
  padding: 0;
  border: 0;
  background: transparent;
}

.kb-inline :deep(.kb-select-container) {
  gap: 4px;
}

.kb-inline :deep(.advanced-settings) {
  position: absolute;
  right: 14px;
  top: calc(100% + 4px);
  z-index: 5;
  background: #fff;
  border: 1px solid rgba(15, 61, 56, 0.1);
  border-radius: 10px;
  padding: 10px 12px;
  box-shadow: 0 10px 24px rgba(15, 61, 56, 0.1);
}

.prompt-selector {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex-shrink: 1;
}

.prompt-label {
  font-size: 12px;
  color: #4a635c;
  white-space: nowrap;
  font-weight: 600;
}

.prompt-select {
  width: 168px;
  max-width: 100%;
}

.more-btn {
  color: #35524a !important;
  border-radius: 8px !important;
}

.menu-item {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.menu-item--danger {
  color: #dc2626;
}

@media (max-width: 900px) {
  .prompt-label {
    display: none;
  }

  .prompt-select {
    width: 140px;
  }
}

@media (max-width: 720px) {
  .chat-header {
    flex-wrap: wrap;
  }

  .chat-actions-primary {
    flex-wrap: wrap;
  }

  .prompt-select {
    width: 120px;
  }
}
</style>
