<template>
  <div class="module-panel-wrapper" :class="{ 'is-collapsed': isPanelCollapsed }">
    <button
      v-if="isPanelCollapsed"
      type="button"
      class="module-panel-expand"
      aria-label="展开模块侧栏"
      title="展开模块侧栏"
      @click="isPanelCollapsed = false"
    >
      <span aria-hidden="true">›</span>
      <span class="module-panel-expand-label">模块</span>
    </button>
    <a-card
      v-else
      class="module-panel"
      :bordered="false"
    >
      <template #title>
        <div class="module-panel-title">
          <span>模块管理</span>
          <a-button type="text" size="mini" aria-label="收起模块侧栏" title="收起模块侧栏" @click="isPanelCollapsed = true">
            <span aria-hidden="true">‹</span>
          </a-button>
        </div>
      </template>
      <div class="module-panel-content">
        <div class="module-panel-header">
          <a-input-search
            v-model="moduleSearchKeyword"
            placeholder="搜索模块名称"
            allow-clear
            @search="onModuleSearch"
            @input="onModuleSearch"
          />
          <a-dropdown @select="handleModuleAction" trigger="hover" position="bottom" :popup-max-width="false" class="module-dropdown">
            <a-button type="outline" size="small" class="module-action-button">模块操作</a-button>
            <template #content>
              <a-doption value="addRoot" class="centered-dropdown-item">添加根模块</a-doption>
              <a-doption value="addChild" :disabled="!selectedModuleKey" class="centered-dropdown-item">添加子模块</a-doption>
              <a-doption value="edit" :disabled="!selectedModuleKey" class="centered-dropdown-item">编辑模块</a-doption>
              <a-doption value="delete" :disabled="!selectedModuleKey" class="centered-dropdown-item">删除模块</a-doption>
            </template>
          </a-dropdown>
        </div>
        <div class="tree-tools" aria-label="模块列表显示设置">
          <span class="tree-tools-label">列表</span>
          <a-button-group size="mini">
            <a-tooltip content="缩小列表">
              <a-button :disabled="treeScale <= 0" aria-label="缩小列表" @click="changeTreeScale(-1)">A−</a-button>
            </a-tooltip>
            <a-tooltip content="恢复默认大小">
              <a-button :disabled="treeScale === 1" aria-label="恢复默认大小" @click="treeScale = 1">A</a-button>
            </a-tooltip>
            <a-tooltip content="放大列表">
              <a-button :disabled="treeScale >= 2" aria-label="放大列表" @click="changeTreeScale(1)">A+</a-button>
            </a-tooltip>
          </a-button-group>
          <span class="tree-tools-spacer" />
          <a-button size="mini" type="text" :disabled="!hasExpandableModules" @click="expandAllModules">全部展开</a-button>
          <a-button size="mini" type="text" :disabled="expandedKeys.length === 0" @click="collapseAllModules">全部收起</a-button>
        </div>
        <div class="tree-container" :class="`tree-scale-${treeScale}`">
          <div v-if="moduleLoading" class="module-loading-container">
            <a-spin />
          </div>
          <a-tree
            v-else-if="filteredModuleTreeData.length > 0"
            :data="filteredModuleTreeData"
            :field-names="{ key: 'id', title: 'name' }"
            show-line
            block-node
            draggable
            @drop="onDrop"
            @select="onModuleSelect"
            v-model:selected-keys="selectedModuleKeys"
            v-model:expanded-keys="expandedKeys"
            @expand="onTreeExpand"
          >
            <template #title="nodeData">
              <span>{{ nodeData.name }}</span>
              <span class="module-count"> ({{ nodeData.testcase_count || nodeData.test_case_count || 0 }})</span>
            </template>
          </a-tree>
          <a-empty v-else :description="moduleSearchKeyword.trim() ? '没有找到匹配的模块' : '暂无模块数据'" />
        </div>
      </div>
      <!-- 模块管理模态框 -->
      <ModuleEditModal
        :visible="moduleModalVisible"
        :is-editing="isEditingModule"
        :initial-data="moduleForm"
        :module-tree="moduleTreeForSelect"
        :project-id="currentProjectId"
        @submit="handleModuleSubmit"
        @close="closeModuleModal"
      />
    </a-card>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, onMounted, computed, watch, toRefs } from 'vue';
import { Message, Modal } from '@arco-design/web-vue';
import type { TreeNodeData } from '@arco-design/web-vue';
import {
  getTestCaseModules,
  deleteTestCaseModule,
  moveTestCaseModule,
  type TestCaseModule,
  type CreateTestCaseModuleRequest,
} from '@/services/testcaseModuleService';
import ModuleEditModal from './ModuleEditModal.vue'; // 引入模块编辑模态框

const props = defineProps<{
  currentProjectId: number | null;
}>();

const emit = defineEmits<{
  (e: 'moduleSelected', moduleId: number | null): void;
  (e: 'moduleUpdated'): void; // 当模块（增删改）更新后触发
}>();

const { currentProjectId } = toRefs(props);

// 加载状态
const moduleLoading = ref(false); // 模块列表加载状态

// 搜索关键词
const moduleSearchKeyword = ref(''); // 模块搜索关键词

// 模块管理相关
const testCaseModules = ref<TestCaseModule[]>([]);
const selectedModuleKey = ref<number | null>(null);
const selectedModuleKeys = ref<(number|string)[]>([]); // For a-tree v-model:selected-keys
const expandedKeys = ref<(string | number)[]>([]); // 树节点展开状态 - 默认收起
const treeScale = ref(1); // 0 紧凑，1 默认，2 放大
const isPanelCollapsed = ref(false);
const expandedKeysBeforeSearch = ref<(string | number)[] | null>(null);
const hasExpandableModules = computed(() => moduleTreeData.value.some(node => (node.children as TreeNodeData[] | undefined)?.length));

// 模块编辑模态框相关
const moduleModalVisible = ref(false);
const moduleForm = reactive<CreateTestCaseModuleRequest & { id?: number }>({
  name: '',
  parent: undefined,
});
const isEditingModule = ref(false);


// 获取模块列表
const fetchTestCaseModules = async () => {
  if (!currentProjectId.value) return;
  moduleLoading.value = true;
  try {
    const response = await getTestCaseModules(currentProjectId.value, { search: moduleSearchKeyword.value, pageSize: 1000 }); // 假设API支持search参数
    if (response.success && response.data) {
      testCaseModules.value = Array.isArray(response.data) ? response.data : [];
    } else {
      Message.error(response.error || '获取模块列表失败');
      testCaseModules.value = [];
    }
  } catch (error) {
    console.error('获取模块列表出错:', error);
    Message.error('获取模块列表时发生错误');
    testCaseModules.value = [];
  } finally {
    moduleLoading.value = false;
  }
};

// 构建模块树 (扁平列表转树形)
const buildModuleTree = (modules: TestCaseModule[], parentId: number | null = null): TreeNodeData[] => {
  if (!Array.isArray(modules)) return [];
  return modules
    .filter(module => module.parent === parentId || module.parent_id === parentId)
    .map(module => ({
      ...module,
      id: module.id, // 确保 id 作为 key
      key: module.id, // for a-tree
      title: module.name, // for a-tree
      children: buildModuleTree(modules, module.id),
      test_case_count: module.test_case_count || 0,
    }));
};

// 模块树数据
const moduleTreeData = computed(() => {
  return buildModuleTree(testCaseModules.value);
});

// 用于 TreeSelect 的模块树数据 (排除当前编辑的模块及其子模块，防止循环引用)
const moduleTreeForSelect = computed(() => {
  const modules = Array.isArray(testCaseModules.value) ? testCaseModules.value : [];
  if (isEditingModule.value && moduleForm.id) {
    const filterOutIds = getAllChildModuleIds(modules, moduleForm.id);
    filterOutIds.add(moduleForm.id); // Also filter out the module itself
    const filteredModules = modules.filter(m => !filterOutIds.has(m.id));
    return buildModuleTree(filteredModules);
  }
  return moduleTreeData.value;
});

// 获取一个模块及其所有子模块的ID
const getAllChildModuleIds = (modules: TestCaseModule[], parentId: number): Set<number> => {
  const childrenIds = new Set<number>();
  if (!Array.isArray(modules)) return childrenIds;
  const findChildren = (currentParentId: number) => {
    modules.forEach(module => {
      if (module.parent === currentParentId || module.parent_id === currentParentId) {
        childrenIds.add(module.id);
        findChildren(module.id);
      }
    });
  };
  findChildren(parentId);
  return childrenIds;
};


// 过滤后的模块树数据 (用于搜索)
const filteredModuleTreeData = computed(() => {
  if (!moduleSearchKeyword.value.trim()) {
    return moduleTreeData.value;
  }
  const keyword = moduleSearchKeyword.value.toLowerCase();

  function filterTree(nodes: TreeNodeData[]): TreeNodeData[] {
    return nodes.reduce((acc, node) => {
      const nodeName = (node.name || '').toLowerCase();
      const children = node.children ? filterTree(node.children as TreeNodeData[]) : [];

      if (nodeName.includes(keyword) || children.length > 0) {
        acc.push({ ...node, children: children.length > 0 ? children : undefined });
      }
      return acc;
    }, [] as TreeNodeData[]);
  }
  return filterTree(moduleTreeData.value);
});

const collectModuleKeys = (nodes: TreeNodeData[], includeLeaves = false): (string | number)[] => {
  const keys: (string | number)[] = [];
  for (const node of nodes) {
    const children = (node.children || []) as TreeNodeData[];
    if (includeLeaves || children.length > 0) keys.push(node.key as string | number);
    keys.push(...collectModuleKeys(children, includeLeaves));
  }
  return keys;
};

const changeTreeScale = (delta: number) => {
  treeScale.value = Math.min(2, Math.max(0, treeScale.value + delta));
};

const expandAllModules = () => {
  expandedKeys.value = collectModuleKeys(moduleTreeData.value);
};

const collapseAllModules = () => {
  expandedKeys.value = [];
};


// 模块搜索
const onModuleSearch = () => {
  const keyword = moduleSearchKeyword.value.trim();
  if (keyword) {
    if (expandedKeysBeforeSearch.value === null) expandedKeysBeforeSearch.value = [...expandedKeys.value];
    // 搜索时展开匹配路径，保证命中的子模块可见。
    expandedKeys.value = collectModuleKeys(filteredModuleTreeData.value);
  } else if (expandedKeysBeforeSearch.value !== null) {
    expandedKeys.value = expandedKeysBeforeSearch.value;
    expandedKeysBeforeSearch.value = null;
  }
};

// 模块树节点选择
const onModuleSelect = (
  _newSelectedKeys: (string | number)[],
  data: { selected?: boolean; selectedNodes: TreeNodeData[]; node?: TreeNodeData; e?: Event }
) => {
  if (data.selected && data.node) {
    selectedModuleKey.value = data.node.key as number;
    emit('moduleSelected', selectedModuleKey.value);
  } else {
    selectedModuleKey.value = null;
    emit('moduleSelected', null);
  }
};

// 树节点展开/收起处理
const onTreeExpand = (newExpandedKeys: (string | number)[]) => {
  expandedKeys.value = newExpandedKeys;
};

// 拖拽排序/移动模块
const onDrop = async (info: {
  e: DragEvent;
  dragNode: TreeNodeData;
  dropNode: TreeNodeData;
  dropPosition: number;
}) => {
  const { dragNode, dropNode, dropPosition } = info;
  if (!dragNode || !dropNode) return;

  if (dragNode.id === dropNode.id) return;

  // 检查移动后的深度是否超过5级限制
  let newLevel = dropNode.level as number;
  if (dropPosition === 0) {
    newLevel = (dropNode.level as number) + 1;
  }

  const getSubtreeDepth = (node: TreeNodeData): number => {
    if (!node.children || node.children.length === 0) return 1;
    return 1 + Math.max(...(node.children as TreeNodeData[]).map(child => getSubtreeDepth(child)));
  };

  const subtreeDepth = getSubtreeDepth(dragNode);
  if (newLevel + subtreeDepth - 1 > 5) {
    Message.error('移动后模块层级将超过5级限制');
    return;
  }

  moduleLoading.value = true;
  try {
    const response = await moveTestCaseModule(currentProjectId.value, dragNode.id as number, {
      target_id: dropNode.id as number,
      drop_position: dropPosition
    });

    if (response.success) {
      Message.success('模块排序/移动成功');
      await fetchTestCaseModules();
      emit('moduleUpdated');
    } else {
      Message.error(response.error || '移动模块失败');
      await fetchTestCaseModules(); // 失败时刷新以恢复原状
    }
  } catch (error) {
    console.error('移动模块出错:', error);
    Message.error('移动模块时发生错误');
    await fetchTestCaseModules();
  } finally {
    moduleLoading.value = false;
  }
};

// 模块操作处理
const handleModuleAction = async (action: string | number | Record<string, any> | undefined) => {
  const actionValue = action as string;
  switch (actionValue) {
    case 'addRoot':
      isEditingModule.value = false;
      moduleForm.id = undefined;
      moduleForm.name = '';
      moduleForm.parent = undefined;
      moduleModalVisible.value = true;
      break;
    case 'addChild':
      if (selectedModuleKey.value) {
        isEditingModule.value = false;
        moduleForm.id = undefined;
        moduleForm.name = '';
        moduleForm.parent = selectedModuleKey.value;
        moduleModalVisible.value = true;
      } else {
        Message.warning('请先选择一个父模块');
      }
      break;
    case 'edit':
      if (selectedModuleKey.value) {
        const modules = Array.isArray(testCaseModules.value) ? testCaseModules.value : [];
        const moduleToEdit = modules.find(m => m.id === selectedModuleKey.value);
        if (moduleToEdit) {
          isEditingModule.value = true;
          moduleForm.id = moduleToEdit.id;
          moduleForm.name = moduleToEdit.name;
          moduleForm.parent = moduleToEdit.parent || undefined;
          moduleModalVisible.value = true;
        }
      } else {
        Message.warning('请先选择要编辑的模块');
      }
      break;
    case 'delete':
      if (selectedModuleKey.value) {
        const modules = Array.isArray(testCaseModules.value) ? testCaseModules.value : [];
        const moduleToDelete = modules.find(m => m.id === selectedModuleKey.value);
        if (moduleToDelete) {
          const children = modules.filter(m => m.parent === selectedModuleKey.value || m.parent_id === selectedModuleKey.value);
          if (children.length > 0) {
            Message.error('该模块下有子模块，请先删除子模块');
            return;
          }
          // 检查模块下是否有用例
          if (moduleToDelete.test_case_count && moduleToDelete.test_case_count > 0) {
            Message.error(`模块 "${moduleToDelete.name}" 下包含 ${moduleToDelete.test_case_count} 个测试用例，请先处理用例。`);
            return;
          }

          Modal.warning({
            title: '确认删除',
            content: `确定要删除模块 "${moduleToDelete.name}" 吗？此操作不可恢复。`,
            okText: '确认',
            cancelText: '取消',
            onOk: async () => {
              if (!currentProjectId.value || !selectedModuleKey.value) return;
              try {
                const response = await deleteTestCaseModule(currentProjectId.value, selectedModuleKey.value);
                if (response.success) {
                  Message.success('模块删除成功');
                  fetchTestCaseModules(); // 刷新模块列表
                  selectedModuleKey.value = null; // 清除选中
                  selectedModuleKeys.value = [];
                  emit('moduleUpdated');
                } else {
                  Message.error(response.error || '删除模块失败');
                }
              } catch (error) {
                Message.error('删除模块时发生错误');
              }
            },
          });
        }
      } else {
        Message.warning('请先选择要删除的模块');
      }
      break;
  }
};

// 关闭模块模态框
const closeModuleModal = () => {
  moduleModalVisible.value = false;
};

// 提交模块表单 (添加/编辑)
const handleModuleSubmit = async (success: boolean) => {
  if (success) {
    fetchTestCaseModules(); // 刷新模块列表
    closeModuleModal();
    emit('moduleUpdated');
  }
};

onMounted(() => {
  if (currentProjectId.value) {
    fetchTestCaseModules();
  }
});

watch(currentProjectId, (newProjectId) => {
  if (newProjectId) {
    testCaseModules.value = [];
    selectedModuleKey.value = null;
    selectedModuleKeys.value = [];
    moduleSearchKeyword.value = '';
    expandedKeys.value = [];
    expandedKeysBeforeSearch.value = null;
    fetchTestCaseModules();
  } else {
    testCaseModules.value = [];
    selectedModuleKey.value = null;
    selectedModuleKeys.value = [];
    expandedKeys.value = [];
    expandedKeysBeforeSearch.value = null;
  }
});

// 暴露给父组件的方法
defineExpose({
  refreshModules: fetchTestCaseModules,
});

</script>

<style scoped>
.module-panel-wrapper {
  width: clamp(248px, 20vw, 292px);
  min-width: 228px;
  max-width: 292px;
  height: 100%;
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
}

.module-panel-wrapper.is-collapsed {
  width: 40px;
  min-width: 40px;
  max-width: 40px;
}

.module-panel-expand {
  width: 100%;
  height: 100%;
  min-height: 120px;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 10px 4px;
  border: 1px solid var(--theme-card-border);
  border-radius: 8px;
  background: var(--theme-card-bg);
  color: var(--theme-text-secondary);
  cursor: pointer;
}

.module-panel-expand:hover {
  color: var(--theme-accent-hover);
  background: var(--theme-toggle-hover);
}

.module-panel-expand > span:first-child {
  font-size: 22px;
  line-height: 1;
}

.module-panel-expand-label {
  writing-mode: vertical-rl;
  font-size: 12px;
}

@media (max-width: 768px) {
  .module-panel-wrapper {
    width: 100%;
    height: 200px;
    min-height: 150px;
  }

  .module-panel-wrapper.is-collapsed {
    width: 100%;
    min-width: 100%;
    max-width: 100%;
    height: 40px;
    min-height: 40px;
    max-height: 40px;
  }

  .module-panel-wrapper.is-collapsed .module-panel-expand {
    flex-direction: row;
    justify-content: center;
    min-height: 0;
  }

  .module-panel-wrapper.is-collapsed .module-panel-expand-label {
    writing-mode: horizontal-tb;
  }
}

.module-panel {
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  background-color: var(--theme-card-bg);
  color: var(--theme-page-text);
  border: 1px solid var(--theme-card-border);
  border-radius: 14px;
  box-shadow: 0 4px 16px rgba(22, 58, 48, 0.045);
  overflow: hidden; /* 防止内容溢出容器 */
}

:deep(.module-panel .arco-card-header) {
  border-bottom: 1px solid var(--theme-card-border);
  padding: 13px 16px;
  background: var(--theme-surface-soft, #f5f8f7);
  flex-shrink: 0;
}

:deep(.module-panel .arco-card-header-title) {
  color: var(--theme-text);
}

.module-panel-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.module-panel-title > span {
  font-size: 14px;
  font-weight: 650;
  letter-spacing: -0.01em;
}

.module-panel-title :deep(.arco-btn) {
  flex: 0 0 auto;
}

:deep(.module-panel .arco-card-body) {
  padding: 0;
  flex-grow: 1;
  min-height: 0; /* Crucial for flex-grow in a nested flex container */
  display: flex;
  flex-direction: column;
}

.module-panel-content {
  display: flex;
  flex-direction: column;
  height: 100%;
}

.tree-tools {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 8px;
  min-height: 44px;
  margin: 8px 10px 0;
  padding: 6px 8px;
  border: 0;
  border-radius: 12px;
  background: #e5e5ea;
  flex-shrink: 0;
}

.tree-tools-label {
  color: #6c6c70;
  font-size: 12px;
  font-weight: 700;
  white-space: nowrap;
  padding-left: 4px;
}

.tree-tools-spacer {
  flex: 1;
}

.tree-tools :deep(.arco-btn-group .arco-btn) {
  background: rgba(255, 255, 255, 0.92);
  border-color: transparent;
  color: #1c1c1e;
  font-weight: 700;
}

.tree-tools :deep(.arco-btn-group .arco-btn:hover) {
  background: #fff;
  color: #007aff;
}

.tree-tools :deep(.arco-btn-text) {
  color: #007aff;
  font-weight: 650;
  border-radius: 8px;
}

.tree-tools :deep(.arco-btn-text:hover) {
  background: rgba(0, 122, 255, 0.12);
}

.tree-container {
  flex-grow: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 10px;
  -ms-overflow-style: none;  /* IE and Edge */
  scrollbar-width: none;  /* Firefox */
}

.tree-container.tree-scale-0 {
  font-size: 12px;
  padding: 10px 12px;
}

.tree-container.tree-scale-1 {
  font-size: 14px;
}

.tree-container.tree-scale-2 {
  font-size: 16px;
  padding: 20px 16px;
}

.tree-container :deep(.arco-tree-node-title) {
  font-size: inherit;
}

.tree-container :deep(.arco-tree-node-title) {
  border-radius: 7px;
  transition: background-color 0.14s ease, color 0.14s ease;
}

.tree-container :deep(.arco-tree-node-title:hover) {
  background: rgba(var(--theme-accent-rgb), 0.07);
}

.tree-container :deep(.arco-tree-node-selected .arco-tree-node-title),
.tree-container :deep(.arco-tree-node-selected .arco-tree-node-title-text) {
  color: var(--theme-accent);
  font-weight: 650;
}

.tree-container :deep(.arco-tree-node-selected .arco-tree-node-title) {
  background: rgba(var(--theme-accent-rgb), 0.1);
}

.tree-container.tree-scale-0 :deep(.arco-tree-node-title) {
  min-height: 26px;
  line-height: 26px;
}

.tree-container.tree-scale-2 :deep(.arco-tree-node-title) {
  min-height: 38px;
  line-height: 38px;
}

.tree-container::-webkit-scrollbar {
  display: none; /* Chrome, Safari, Opera*/
}

/* 确保树组件占据卡片内容区域的全部可用高度 */


/* 确保空状态也能正确显示 */
:deep(.tree-container .arco-empty) {
  margin: auto;
}

.module-loading-container {
  display: flex;
  justify-content: center;
  align-items: center;
  height: 100%;
  min-height: 100px;
}

.module-count {
  color: var(--color-text-3);
  font-size: 0.85em;
  margin-left: 4px;
}

.module-panel-header {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
  padding: 12px;
  border-bottom: 1px solid var(--theme-card-border);
  background: var(--theme-card-bg);
}

@media (max-width: 420px) {
  .module-panel-header {
    flex-wrap: wrap;
  }

  .module-panel-header :deep(.arco-input-wrapper) {
    flex-basis: 100%;
  }

  .module-panel-header .module-dropdown {
    margin-left: auto;
  }

  .tree-tools {
    flex-wrap: wrap;
  }
}

.module-panel-header :deep(.arco-input-wrapper) {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 36px;
  border-radius: 9px;
}

.module-actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 0;
  margin-bottom: 0;
  /* flex-shrink 已移动到父级 .module-panel-header */
}

/* 下拉菜单相关样式 */
.module-dropdown {
  width: auto;
}

.module-action-button {
  min-width: 86px;
  background-color: var(--theme-toggle-bg);
  border-color: var(--theme-input-border);
  color: var(--theme-text);
}

.module-action-button:hover {
  background-color: var(--theme-toggle-hover);
  border-color: rgba(var(--theme-accent-rgb), 0.28);
  color: var(--theme-accent-hover);
}

:deep(.arco-dropdown-option) {
  text-align: center !important;
  padding: 5px 12px !important;
}

:deep(.arco-dropdown-option-content) {
  display: block !important;
  text-align: center !important;
  width: 100% !important;
}

:deep(.arco-dropdown-list) {
  min-width: 120px;
  width: 100%;
}

:deep(.arco-dropdown) {
  width: 100%;
}

:deep(.arco-dropdown-menu) {
  width: 100%;
  padding: 4px 0;
}
</style>
