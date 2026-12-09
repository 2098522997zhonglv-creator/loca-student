<template>
  <div class="testcase-content">
    <div class="page-header">
      <div class="search-box">
        <a-input-search
          :placeholder="pageText.searchPlaceholder"
          allow-clear
          class="search-input"
          @search="onSearch"
          v-model="localSearchKeyword"
        />
        <a-select
          v-model="selectedLevel"
          :placeholder="isSmallScreen ? pageText.priorityShort : pageText.priorityFilter"
          allow-clear
          class="level-filter"
          :style="{ width: isSmallScreen ? '112px' : '142px' }"
          @change="onLevelChange"
        >
          <a-option v-for="option in levelOptions" :key="option.value" :value="option.value">
            {{ isSmallScreen ? option.shortLabel : option.label }}
          </a-option>
        </a-select>
        <a-select
          v-model="selectedReviewStatuses"
          :placeholder="pageText.reviewStatusFilter"
          multiple
          allow-clear
          :max-tag-count="1"
          tag-nowrap
          class="review-status-filter"
          :style="{ width: isSmallScreen ? '158px' : '190px' }"
          @change="onReviewStatusChange"
        >
          <a-option v-for="option in reviewStatusOptions" :key="option.value" :value="option.value">
            {{ option.label }}
          </a-option>
        </a-select>
        <a-select
          v-model="selectedTestType"
          :placeholder="isSmallScreen ? pageText.typeShort : pageText.testTypeFilter"
          allow-clear
          class="test-type-filter"
          :style="{ width: isSmallScreen ? '112px' : '142px' }"
          @change="onTestTypeChange"
        >
          <a-option v-for="option in testTypeOptions" :key="option.value" :value="option.value">
            {{ option.label }}
          </a-option>
        </a-select>
      </div>
      <div class="toolbar-actions">
        <div class="utility-actions">
          <a-button type="outline" class="io-btn" @click="handleExport">
            <template #icon><icon-download /></template>
            <span class="io-btn-text">{{ pageText.export }}</span>
          </a-button>
          <a-button type="outline" class="io-btn" @click="handleImport">
            <template #icon><icon-upload /></template>
            <span class="io-btn-text">{{ pageText.import }}</span>
          </a-button>
          <a-button
            v-if="selectedTestCaseIds.length > 0"
            type="primary"
            status="danger"
            @click="handleBatchDelete"
          >
            {{ pageText.batchDeleteButton(selectedTestCaseIds.length) }}
          </a-button>
        </div>
        <div class="action-buttons">
          <a-button type="primary" @click="handleGenerateTestCases">{{ pageText.generateCases }}</a-button>
          <a-button type="primary" @click="handleAddTestCase">{{ pageText.addCase }}</a-button>
        </div>
      </div>
    </div>

    <div v-if="!currentProjectId" class="no-project-selected">
      <a-empty :description="pageText.noProjectSelected">
        <template #image>
          <icon-folder style="font-size: 48px; color: var(--theme-empty-icon);" />
        </template>
      </a-empty>
    </div>

    <a-table
      v-else
      :columns="columns"
      :data="testCaseData"
      :pagination="paginationConfig"
      :loading="loading"
      :scroll="tableScroll"
      :bordered="false"
      row-class="testcase-row"
      class="test-case-table"
      @page-change="onPageChange"
      @page-size-change="onPageSizeChange"
      @sorter-change="onSorterChange"
    >
      <template #selection="{ record }">
        <div data-checkbox>
          <a-checkbox
            :model-value="selectedTestCaseIds.includes(record.id)"
            @change="(checked: boolean) => handleCheckboxChange(record.id, checked)"
            @click.stop
          />
        </div>
      </template>
      <template #selectAll>
        <div data-checkbox>
          <a-checkbox
            :model-value="isCurrentPageAllSelected"
            :indeterminate="isCurrentPageIndeterminate"
            @change="handleSelectCurrentPage"
            @click.stop
          />
        </div>
      </template>
      <template #name="{ record }">
        <a-tooltip :content="record.name">
          <span class="testcase-name-link" @click.stop="handleViewTestCase(record)">
            {{ record.name }}
          </span>
        </a-tooltip>
      </template>
      <template #level="{ record }">
        <a-tag :color="getLevelColor(record.level)">{{ record.level }}</a-tag>
      </template>
      <template #testType="{ record }">
        <a-tag>{{ getTestTypeLabel(record.test_type) }}</a-tag>
      </template>
      <template #reviewStatus="{ record }">
        <a-dropdown trigger="click" @select="(value: string) => handleReviewStatusChange(record, value)">
          <a-tag
            :color="getReviewStatusColor(record.review_status)"
            style="cursor: pointer;"
          >
            {{ getReviewStatusLabel(record.review_status) }}
            <icon-down style="margin-left: 4px; font-size: 10px;" />
          </a-tag>
          <template #content>
            <a-doption v-for="option in reviewStatusOptions" :key="option.value" :value="option.value">
              <a-tag :color="option.color" size="small">{{ option.label }}</a-tag>
            </a-doption>
          </template>
        </a-dropdown>
      </template>
      <template #module="{ record }">
        <span v-if="record.module_detail">{{ record.module_detail }}</span>
        <span v-else class="text-gray">{{ pageText.unassigned }}</span>
      </template>
      <template #operations="{ record }">
        <div class="row-actions" @click.stop>
          <button type="button" class="row-action row-action-view" @click="handleViewTestCase(record)">
            {{ pageText.view }}
          </button>
          <button type="button" class="row-action row-action-edit" @click="handleEditTestCase(record)">
            {{ pageText.edit }}
          </button>
          <button type="button" class="row-action row-action-run" @click="handleExecuteTestCase(record)">
            {{ pageText.execute }}
          </button>
          <a-dropdown
            trigger="click"
            @select="(value: string) => value === 'copy' ? handleCopyTestCase(record) : handleDeleteTestCase(record)"
          >
            <button type="button" class="row-action row-action-more" aria-label="more">
              {{ isEnglish ? 'More' : '更多' }}
              <icon-down />
            </button>
            <template #content>
              <a-doption value="copy">{{ pageText.copy }}</a-doption>
              <a-doption value="delete" class="danger-option">{{ pageText.delete }}</a-doption>
            </template>
          </a-dropdown>
        </div>
      </template>
    </a-table>

    <ImportModal
      v-if="currentProjectId"
      ref="importModalRef"
      :project-id="currentProjectId"
      @success="onImportSuccess"
    />

    <ExportModal
      v-if="currentProjectId"
      ref="exportModalRef"
      :project-id="currentProjectId"
      :selected-ids="selectedTestCaseIds"
      :module-tree="moduleTree"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, onMounted, onUnmounted, computed, watch, toRefs } from 'vue';
import { Message, Modal } from '@arco-design/web-vue';
import { IconFolder, IconDownload, IconUpload, IconDown } from '@arco-design/web-vue/es/icon';
import { useAppI18n } from '@/composables/useAppI18n';
import ImportModal from '@/features/testcase-templates/components/ImportModal.vue';
import ExportModal from '@/features/testcase-templates/components/ExportModal.vue';
import {
  getTestCaseList,
  deleteTestCase as deleteTestCaseService,
  copyTestCase as copyTestCaseService,
  batchDeleteTestCases,
  updateTestCaseReviewStatus,
  type TestCase,
  type ReviewStatus,
} from '@/services/testcaseService';
import { getLevelColor, getReviewStatusColor } from '@/utils/formatters';
import type { TreeNodeData } from '@arco-design/web-vue';

const props = defineProps<{
  currentProjectId: number | null;
  selectedModuleId?: number | null; // 可选的模块ID，用于筛选
  moduleTree?: TreeNodeData[]; // 模块树数据
}>();

const emit = defineEmits<{
  (e: 'addTestCase'): void;
  (e: 'generate-test-cases'): void;
  (e: 'editTestCase', testCase: TestCase): void;
  (e: 'viewTestCase', testCase: TestCase): void;
  (e: 'testCaseDeleted'): void;
  (e: 'testCaseCopied'): void;
  (e: 'executeTestCase', testCase: TestCase): void;
  (e: 'module-filter-change', moduleId: number | null): void;
  (e: 'requestOptimization', testCase: TestCase): void;
}>();

const { currentProjectId, selectedModuleId } = toRefs(props);
const { isEnglish } = useAppI18n();

const pageText = computed(() => (
  isEnglish.value
    ? {
        searchPlaceholder: 'Search case name/precondition',
        priorityShort: 'Priority',
        priorityFilter: 'Filter priority',
        reviewStatusFilter: 'Filter review status',
        typeShort: 'Type',
        testTypeFilter: 'Test type',
        updatedAt: 'Updated at',
        export: 'Export',
        import: 'Import',
        batchDeleteButton: (count: number) => `Batch delete (${count})`,
        generateCases: 'Generate cases',
        addCase: 'Add case',
        noProjectSelected: 'Select a project from the top bar',
        unassigned: 'Unassigned',
        view: 'View',
        edit: 'Edit',
        execute: 'Run',
        delete: 'Delete',
        copy: 'Copy',
        select: 'Select',
        caseName: 'Case name',
        precondition: 'Precondition',
        priority: 'Priority',
        testType: 'Test type',
        reviewStatus: 'Review status',
        module: 'Module',
        creator: 'Created by',
        createdAt: 'Created at',
        actions: 'Actions',
        fetchCasesFailed: 'Failed to fetch test cases',
        fetchCasesError: 'An error occurred while fetching test cases',
        reviewStatusUpdated: 'Status updated',
        reviewStatusUpdateFailed: 'Failed to update status',
        reviewStatusUpdateError: 'An error occurred while updating the status',
        selectProjectFirst: 'Select a project first',
        confirmDeleteTitle: 'Confirm deletion',
        confirmDeleteContent: (name: string) => `Delete test case "${name}"? This action cannot be undone.`,
        confirmOk: 'Confirm',
        deleteCaseSuccess: 'Test case deleted successfully',
        deleteCaseFailed: 'Failed to delete test case',
        deleteCaseError: 'An error occurred while deleting the test case',
        copyCaseSuccess: 'Test case copied successfully',
        copyCaseFailed: 'Failed to copy test case',
        copyCaseError: 'An error occurred while copying the test case',
        confirmBatchDeleteTitle: 'Confirm batch deletion',
        confirmBatchDeleteContent: (count: number, names: string) => `Delete ${count} test case(s)? This action cannot be undone.\n\n${names}`,
        confirmBatchDeleteOk: 'Delete',
        batchDeleteSuccess: (count: number) => `Deleted ${count} test case(s)`,
        batchDeleteDetails: (details: string) => `Deletion details: ${details}`,
        batchDeleteFailed: 'Failed to batch delete test cases',
        batchDeleteError: 'An error occurred while batch deleting test cases',
      }
    : {
        searchPlaceholder: '搜索用例名称/前置条件',
        priorityShort: '优先级',
        priorityFilter: '筛选优先级',
        reviewStatusFilter: '筛选审核状态',
        typeShort: '类型',
        testTypeFilter: '筛选测试类型',
        updatedAt: '修改时间',
        export: '导出',
        import: '导入',
        batchDeleteButton: (count: number) => `批量删除 (${count})`,
        generateCases: '生成用例',
        addCase: '添加用例',
        noProjectSelected: '请在顶部选择一个项目',
        unassigned: '未分配',
        view: '查看',
        edit: '编辑',
        execute: '执行',
        delete: '删除',
        copy: '复制',
        select: '选择',
        caseName: '用例名称',
        precondition: '前置条件',
        priority: '优先级',
        testType: '测试类型',
        reviewStatus: '审核状态',
        module: '所属模块',
        creator: '创建者',
        createdAt: '创建时间',
        actions: '操作',
        fetchCasesFailed: '获取测试用例列表失败',
        fetchCasesError: '获取测试用例列表时发生错误',
        reviewStatusUpdated: '状态更新成功',
        reviewStatusUpdateFailed: '状态更新失败',
        reviewStatusUpdateError: '状态更新时发生错误',
        selectProjectFirst: '请先选择一个项目',
        confirmDeleteTitle: '确认删除',
        confirmDeleteContent: (name: string) => `确定要删除测试用例 "${name}" 吗？此操作不可恢复。`,
        confirmOk: '确认',
        deleteCaseSuccess: '测试用例删除成功',
        deleteCaseFailed: '删除测试用例失败',
        deleteCaseError: '删除测试用例时发生错误',
        copyCaseSuccess: '测试用例复制成功',
        copyCaseFailed: '复制测试用例失败',
        copyCaseError: '复制测试用例时发生错误',
        confirmBatchDeleteTitle: '确认批量删除',
        confirmBatchDeleteContent: (count: number, names: string) => `确定要删除以下 ${count} 个测试用例吗？此操作不可恢复。\n\n${names}`,
        confirmBatchDeleteOk: '确认删除',
        batchDeleteSuccess: (count: number) => `成功删除 ${count} 个测试用例`,
        batchDeleteDetails: (details: string) => `删除详情: ${details}`,
        batchDeleteFailed: '批量删除测试用例失败',
        batchDeleteError: '批量删除测试用例时发生错误',
      }
));

const levelOptions = computed(() => (
  isEnglish.value
    ? [
        { value: 'P0', shortLabel: 'P0', label: 'P0 - Highest' },
        { value: 'P1', shortLabel: 'P1', label: 'P1 - High' },
        { value: 'P2', shortLabel: 'P2', label: 'P2 - Medium' },
        { value: 'P3', shortLabel: 'P3', label: 'P3 - Low' },
      ]
    : [
        { value: 'P0', shortLabel: 'P0', label: 'P0 - 最高' },
        { value: 'P1', shortLabel: 'P1', label: 'P1 - 高' },
        { value: 'P2', shortLabel: 'P2', label: 'P2 - 中' },
        { value: 'P3', shortLabel: 'P3', label: 'P3 - 低' },
      ]
));

const reviewStatusOptions = computed(() => (
  isEnglish.value
    ? [
        { value: 'pending_review', label: 'Pending', color: 'orange' },
        { value: 'approved', label: 'Approved', color: 'green' },
        { value: 'needs_optimization', label: 'Optimize', color: 'blue' },
        { value: 'optimization_pending_review', label: 'Re-review', color: 'purple' },
        { value: 'unavailable', label: 'N/A', color: 'red' },
      ]
    : [
        { value: 'pending_review', label: '待审核', color: 'orange' },
        { value: 'approved', label: '通过', color: 'green' },
        { value: 'needs_optimization', label: '优化', color: 'blue' },
        { value: 'optimization_pending_review', label: '优化待审核', color: 'purple' },
        { value: 'unavailable', label: '不可用', color: 'red' },
      ]
));

const testTypeOptions = computed(() => (
  isEnglish.value
    ? [
        { value: 'smoke', label: 'Smoke' },
        { value: 'functional', label: 'Functional' },
        { value: 'boundary', label: 'Boundary' },
        { value: 'exception', label: 'Exception' },
        { value: 'permission', label: 'Permission' },
        { value: 'security', label: 'Security' },
        { value: 'compatibility', label: 'Compatibility' },
      ]
    : [
        { value: 'smoke', label: '冒烟测试' },
        { value: 'functional', label: '功能测试' },
        { value: 'boundary', label: '边界测试' },
        { value: 'exception', label: '异常测试' },
        { value: 'permission', label: '权限测试' },
        { value: 'security', label: '安全测试' },
        { value: 'compatibility', label: '兼容性测试' },
      ]
));

const getReviewStatusLabel = (status?: string): string => {
  if (!status) {
    return reviewStatusOptions.value[0]?.label || '';
  }
  return reviewStatusOptions.value.find(option => option.value === status)?.label || status;
};

const getTestTypeLabel = (testType?: string): string => {
  if (!testType) {
    return testTypeOptions.value.find(option => option.value === 'functional')?.label || '';
  }
  return testTypeOptions.value.find(option => option.value === testType)?.label || testType;
};

// 本地模块选择（与外部 selectedModuleId 同步）
const localSelectedModuleId = ref<number | null>(props.selectedModuleId || null);

const loading = ref(false);
const localSearchKeyword = ref('');
const selectedLevel = ref<string>('');
const selectedTestType = ref<string>('');
const selectedOrdering = ref<string>('-created_at');
// 默认选中除"不可用"之外的所有状态
const DEFAULT_REVIEW_STATUSES: ReviewStatus[] = ['pending_review', 'approved', 'needs_optimization', 'optimization_pending_review'];
const selectedReviewStatuses = ref<ReviewStatus[]>([...DEFAULT_REVIEW_STATUSES]);
const testCaseData = ref<TestCase[]>([]);
const selectedTestCaseIds = ref<number[]>([]);
const importModalRef = ref<InstanceType<typeof ImportModal> | null>(null);
const exportModalRef = ref<InstanceType<typeof ExportModal> | null>(null);

// 响应式屏幕宽度检测
const isSmallScreen = ref(window.innerWidth < 1222);
const tableContainerHeight = ref(400); // 默认高度
const handleResize = () => {
  isSmallScreen.value = window.innerWidth < 1222;
  // 计算表格容器高度：视口高度 - 头部(56) - 边距(86) - 搜索栏(60) - 分页(50) - 其他间距(40)
  tableContainerHeight.value = Math.max(300, window.innerHeight - 56 - 86 - 60 - 50 - 40);
};

// 表格滚动配置
const tableScroll = computed(() => ({
  // 必须 ≥ 列宽总和，否则 fixed 操作列会与表头错位
  x: 1280,
  y: tableContainerHeight.value,
}));

const paginationConfig = reactive({
  total: 0,
  current: 1,
  pageSize: 10,
  showTotal: true,
  showJumper: true,
  showPageSize: true,
  pageSizeOptions: [10, 20, 50, 100],
});

// 复选框选择相关的计算属性和方法
// 获取当前页实际显示的数据
const getCurrentPageData = () => {
  const startIndex = (paginationConfig.current - 1) * paginationConfig.pageSize;
  const endIndex = startIndex + paginationConfig.pageSize;
  return testCaseData.value.slice(startIndex, endIndex);
};

// 当前页是否全选
const isCurrentPageAllSelected = computed(() => {
  const currentPageData = getCurrentPageData();
  if (currentPageData.length === 0) return false;
  return currentPageData.every(item => selectedTestCaseIds.value.includes(item.id));
});

// 当前页是否半选状态
const isCurrentPageIndeterminate = computed(() => {
  const currentPageData = getCurrentPageData();
  const currentPageSelectedCount = currentPageData.filter(item =>
    selectedTestCaseIds.value.includes(item.id)
  ).length;
  return currentPageSelectedCount > 0 && currentPageSelectedCount < currentPageData.length;
});

// 处理单个复选框变化
const handleCheckboxChange = (id: number, checked: boolean) => {
  if (checked) {
    if (!selectedTestCaseIds.value.includes(id)) {
      selectedTestCaseIds.value.push(id);
    }
  } else {
    const index = selectedTestCaseIds.value.indexOf(id);
    if (index > -1) {
      selectedTestCaseIds.value.splice(index, 1);
    }
  }
};

// 处理当前页全选/取消全选
const handleSelectCurrentPage = (checked: boolean) => {
  // 获取当前表格实际显示的数据
  // Arco Table 会根据 pagination 配置自动切分数据显示
  const startIndex = (paginationConfig.current - 1) * paginationConfig.pageSize;
  const endIndex = startIndex + paginationConfig.pageSize;
  const currentPageData = testCaseData.value.slice(startIndex, endIndex);
  
  if (checked) {
    // 选中当前页所有项目
    const currentPageIds = currentPageData.map(item => item.id);
    currentPageIds.forEach(id => {
      if (!selectedTestCaseIds.value.includes(id)) {
        selectedTestCaseIds.value.push(id);
      }
    });
  } else {
    // 取消选中当前页所有项目
    const currentPageIds = currentPageData.map(item => item.id);
    selectedTestCaseIds.value = selectedTestCaseIds.value.filter(id =>
      !currentPageIds.includes(id)
    );
  }
};

const getSortOrder = (field: string): 'ascend' | 'descend' | '' => {
  if (selectedOrdering.value === field) {
    return 'ascend';
  }
  if (selectedOrdering.value === `-${field}`) {
    return 'descend';
  }
  return '';
};

const columns = computed(() => [
  {
    title: pageText.value.select,
    slotName: 'selection',
    width: 48,
    dataIndex: 'selection',
    titleSlotName: 'selectAll',
    align: 'center',
    fixed: 'left',
  },
  {
    title: 'ID',
    dataIndex: 'id',
    width: 72,
    align: 'center',
    fixed: 'left',
    sortable: { sortDirections: ['ascend', 'descend'], sortOrder: getSortOrder('id') },
  },
  {
    title: pageText.value.caseName,
    dataIndex: 'name',
    slotName: 'name',
    width: 280,
    ellipsis: true,
    tooltip: false,
    align: 'left',
  },
  {
    title: pageText.value.precondition,
    dataIndex: 'precondition',
    width: 180,
    ellipsis: true,
    tooltip: true,
    align: 'left',
  },
  {
    title: pageText.value.priority,
    dataIndex: 'level',
    slotName: 'level',
    width: 88,
    align: 'center',
  },
  {
    title: pageText.value.testType,
    dataIndex: 'test_type',
    slotName: 'testType',
    width: 108,
    align: 'center',
  },
  {
    title: pageText.value.reviewStatus,
    dataIndex: 'review_status',
    slotName: 'reviewStatus',
    width: 120,
    align: 'center',
  },
  {
    title: pageText.value.module,
    dataIndex: 'module_detail',
    slotName: 'module',
    width: 148,
    ellipsis: true,
    tooltip: true,
    align: 'left',
  },
  {
    title: pageText.value.actions,
    slotName: 'operations',
    width: 236,
    fixed: 'right',
    align: 'right',
  },
]);

const fetchTestCases = async () => {
  if (!currentProjectId.value) {
    testCaseData.value = [];
    paginationConfig.total = 0;
    selectedTestCaseIds.value = []; // 清空选中状态
    return;
  }
  loading.value = true;
  try {
    const response = await getTestCaseList(currentProjectId.value, {
      page: paginationConfig.current,
      pageSize: paginationConfig.pageSize,
      search: localSearchKeyword.value,
      module_id: localSelectedModuleId.value || undefined, // 使用本地模块筛选
      level: selectedLevel.value || undefined, // 添加优先级筛选
      test_type: selectedTestType.value || undefined, // 添加测试类型筛选
      // 多选审核状态筛选：有选中项则传递，否则不限制（显示全部）
      review_status_in: selectedReviewStatuses.value.length > 0 ? selectedReviewStatuses.value : undefined,
      ordering: selectedOrdering.value || undefined,
    });
    if (response.success && response.data) {
      const list = Array.isArray(response.data) ? response.data : [];
      testCaseData.value = list;
      paginationConfig.total = response.total || list.length;
      // 清空之前页面的选中状态
      selectedTestCaseIds.value = [];
    } else {
      Message.error(response.error || pageText.value.fetchCasesFailed);
      testCaseData.value = [];
      paginationConfig.total = 0;
      selectedTestCaseIds.value = [];
    }
  } catch (error) {
    console.error('获取测试用例列表出错:', error);
    Message.error(pageText.value.fetchCasesError);
    testCaseData.value = [];
    paginationConfig.total = 0;
    selectedTestCaseIds.value = [];
  } finally {
    loading.value = false;
  }
};

const onSearch = (value: string) => {
  localSearchKeyword.value = value;
  paginationConfig.current = 1;
  fetchTestCases();
};

const onLevelChange = (value: string) => {
  selectedLevel.value = value;
  paginationConfig.current = 1;
  fetchTestCases();
};

const onReviewStatusChange = (value: ReviewStatus[]) => {
  selectedReviewStatuses.value = value;
  paginationConfig.current = 1;
  fetchTestCases();
};

const onTestTypeChange = (value: string) => {
  selectedTestType.value = value;
  paginationConfig.current = 1;
  fetchTestCases();
};

const onSorterChange = (dataIndex: string, direction: string) => {
  const sortableFields = ['id', 'created_at', 'updated_at'];
  if (!sortableFields.includes(dataIndex)) {
    return;
  }

  // Arco 表格默认会在“升序/降序”后进入清空态。
  // 用例列表需要更顺手的两态切换：升序 <-> 降序。
  if (direction === 'ascend') {
    selectedOrdering.value = dataIndex;
  } else if (direction === 'descend') {
    selectedOrdering.value = `-${dataIndex}`;
  } else if (selectedOrdering.value === `-${dataIndex}`) {
    selectedOrdering.value = dataIndex;
  } else {
    selectedOrdering.value = `-${dataIndex}`;
  }

  paginationConfig.current = 1;
  fetchTestCases();
};

const handleReviewStatusChange = async (record: TestCase, newStatus: string) => {
  if (!currentProjectId.value) return;

  // 如果选择"优化"，触发优化弹窗
  if (newStatus === 'needs_optimization') {
    emit('requestOptimization', record);
    return;
  }

  // 其他状态直接更新
  try {
    const response = await updateTestCaseReviewStatus(
      currentProjectId.value,
      record.id,
      newStatus as ReviewStatus
    );
    if (response.success) {
      Message.success(pageText.value.reviewStatusUpdated);
      // 更新本地数据
      const index = testCaseData.value.findIndex(tc => tc.id === record.id);
      if (index !== -1) {
        testCaseData.value[index].review_status = newStatus as ReviewStatus;
      }
    } else {
      Message.error(response.error || pageText.value.reviewStatusUpdateFailed);
    }
  } catch (error) {
    Message.error(pageText.value.reviewStatusUpdateError);
  }
};

const onPageChange = (page: number) => {
  paginationConfig.current = page;
  fetchTestCases();
};

const onPageSizeChange = (pageSize: number) => {
  paginationConfig.pageSize = pageSize;
  paginationConfig.current = 1;
  fetchTestCases();
};

const handleAddTestCase = () => {
  if (!currentProjectId.value) {
    Message.warning(pageText.value.selectProjectFirst);
    return;
  }
  emit('addTestCase');
};

const handleGenerateTestCases = () => {
  if (!currentProjectId.value) {
    Message.warning(pageText.value.selectProjectFirst);
    return;
  }
  emit('generate-test-cases');
};

const handleViewTestCase = (testCase: TestCase) => {
  emit('viewTestCase', testCase);
};

const handleEditTestCase = (testCase: TestCase) => {
  emit('editTestCase', testCase);
};

const handleCopyTestCase = async (testCase: TestCase) => {
  if (!currentProjectId.value) return;

  try {
    loading.value = true;
    const response = await copyTestCaseService(currentProjectId.value, testCase.id);
    if (response.success) {
      Message.success(pageText.value.copyCaseSuccess);
      await fetchTestCases();
      emit('testCaseCopied');
    } else {
      Message.error(response.error || pageText.value.copyCaseFailed);
    }
  } catch (error) {
    console.error('复制测试用例出错:', error);
    Message.error(pageText.value.copyCaseError);
  } finally {
    loading.value = false;
  }
};

const handleDeleteTestCase = (testCase: TestCase) => {
  if (!currentProjectId.value) return;
  Modal.warning({
    title: pageText.value.confirmDeleteTitle,
    content: pageText.value.confirmDeleteContent(testCase.name),
    okText: pageText.value.confirmOk,
    onOk: async () => {
      try {
        const response = await deleteTestCaseService(currentProjectId.value!, testCase.id);
        if (response.success) {
          Message.success(pageText.value.deleteCaseSuccess);
          fetchTestCases(); // 重新加载列表
          emit('testCaseDeleted');
        } else {
          Message.error(response.error || pageText.value.deleteCaseFailed);
        }
      } catch (error) {
        Message.error(pageText.value.deleteCaseError);
      }
    },
  });
};

const handleExecuteTestCase = (testCase: TestCase) => {
  emit('executeTestCase', testCase);
};

// 批量删除处理函数
const handleBatchDelete = () => {
  if (!currentProjectId.value || selectedTestCaseIds.value.length === 0) return;

  // 获取选中的测试用例信息用于显示
  const selectedTestCases = testCaseData.value.filter(testCase =>
    selectedTestCaseIds.value.includes(testCase.id)
  );

  const testCaseNames = selectedTestCases.map(tc => tc.name).join('、');
  const displayNames = testCaseNames.length > 100 ?
    testCaseNames.substring(0, 100) + '...' : testCaseNames;

  Modal.warning({
    title: pageText.value.confirmBatchDeleteTitle,
    content: pageText.value.confirmBatchDeleteContent(selectedTestCaseIds.value.length, displayNames),
    okText: pageText.value.confirmBatchDeleteOk,
    width: 500,
    onOk: async () => {
      try {
        const response = await batchDeleteTestCases(currentProjectId.value!, selectedTestCaseIds.value);
        if (response.success && response.data) {
          // 显示详细的删除结果
          const { deleted_count, deletion_details } = response.data;

          let detailMessage = pageText.value.batchDeleteSuccess(deleted_count);
          if (deletion_details) {
            const details = Object.entries(deletion_details)
              .map(([key, count]) => `${key}: ${count}`)
              .join(', ');
            detailMessage += `\n${pageText.value.batchDeleteDetails(details)}`;
          }

          Message.success(detailMessage);

          // 清空选中状态并重新加载列表
          selectedTestCaseIds.value = [];
          fetchTestCases();
          emit('testCaseDeleted');
        } else {
          Message.error(response.error || pageText.value.batchDeleteFailed);
        }
      } catch (error) {
        console.error('批量删除测试用例出错:', error);
        Message.error(pageText.value.batchDeleteError);
      }
    },
  });
};



// 导出处理函数
const handleExport = () => {
  if (!currentProjectId.value) {
    Message.warning(pageText.value.selectProjectFirst);
    return;
  }
  exportModalRef.value?.open();
};

const handleImport = () => {
  if (!currentProjectId.value) {
    Message.warning(pageText.value.selectProjectFirst);
    return;
  }
  importModalRef.value?.open();
};

const onImportSuccess = () => {
  fetchTestCases();
};

onMounted(() => {
  handleResize(); // 初始化表格高度
  fetchTestCases();
  window.addEventListener('resize', handleResize);
});

onUnmounted(() => {
  window.removeEventListener('resize', handleResize);
});

watch(currentProjectId, () => {
  paginationConfig.current = 1;
  localSearchKeyword.value = '';
  selectedLevel.value = ''; // 项目切换时清空优先级筛选
  selectedTestType.value = ''; // 项目切换时清空测试类型筛选
  selectedOrdering.value = '-created_at'; // 项目切换时重置排序
  selectedReviewStatuses.value = [...DEFAULT_REVIEW_STATUSES]; // 项目切换时重置审核状态筛选
  fetchTestCases();
});

// 监听外部模块选择变化（来自左侧模块管理面板）
watch(selectedModuleId, (newVal) => {
  if (newVal !== localSelectedModuleId.value) {
    localSelectedModuleId.value = newVal || null;
    paginationConfig.current = 1;
    fetchTestCases();
  }
});

// 暴露给父组件的方法
defineExpose({
  refreshTestCases: fetchTestCases,
  // 获取当前筛选后的用例ID列表（用于编辑页面导航）
  getTestCaseIds: () => testCaseData.value.map(tc => tc.id),
});

</script>

<style scoped>
.testcase-content {
  flex: 1;
  background-color: transparent;
  color: var(--theme-page-text);
  border: 0;
  border-radius: 0;
  padding: 0;
  box-shadow: none;
  height: 100%;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  min-height: 0;
}

.page-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 12px;
  padding: 12px 14px;
  background: #e5e5ea;
  border: 0;
  border-radius: 16px;
  box-shadow: none;
  flex-shrink: 0;
  flex-wrap: wrap;
  gap: 12px;
}

.page-header :deep(.arco-input-wrapper),
.page-header :deep(.arco-select-view-single) {
  background: rgba(255, 255, 255, 0.96) !important;
  border-color: transparent !important;
  border-radius: 10px !important;
}

.search-box {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex: 1 1 520px;
  overflow: visible;
}

.search-box > * {
  margin-left: 0 !important;
  flex: 0 0 auto;
}

.action-buttons {
  display: flex;
  flex-wrap: nowrap;
  gap: 8px;
  flex-shrink: 0;
}

.toolbar-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  flex: 0 0 auto;
}

.utility-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  padding-right: 8px;
  border-right: 1px solid var(--theme-card-border);
}

.action-buttons > * {
  margin-right: 0 !important;
}

.search-input {
  width: clamp(220px, 21vw, 300px);
  min-width: 190px;
  flex: 1 1 240px !important;
}

.level-filter {
  flex-shrink: 1;
}

.review-status-filter {
  width: 190px;
  flex-shrink: 0;
}

.test-type-filter {
  flex-shrink: 1;
}

.review-status-filter :deep(.arco-select-view-multiple) {
  flex-wrap: nowrap;
  overflow: hidden;
}

/* 导入导出按钮响应式 */
.io-btn {
  flex-shrink: 0;
}

@media (max-width: 1200px) {
  .page-header {
    align-items: stretch;
    flex-direction: column;
  }
  .search-box {
    flex: 1 1 100%;
  }
  .toolbar-actions {
    justify-content: space-between;
  }
  .utility-actions { border-right: 0; padding-right: 0; }
  .action-buttons {
    justify-content: flex-end;
  }
  .io-btn-text {
    display: none;
  }
  .io-btn {
    width: 32px;
    padding: 0;
  }
  .io-btn :deep(.arco-btn-icon) {
    margin-right: 0;
  }
}

@media (max-width: 640px) {
  .page-header { padding: 10px; }
  .search-box > * {
    flex: 1 1 calc(50% - 8px) !important;
    width: auto !important;
    min-width: 0;
  }
  .search-input {
    flex-basis: 100% !important;
  }
  .action-buttons > * {
    flex: 1 1 0;
  }
  .toolbar-actions { align-items: stretch; flex-direction: column; }
  .utility-actions { justify-content: flex-start; }
}

.no-project-selected {
  display: flex;
  justify-content: center;
  align-items: center;
  height: calc(100% - 60px); /* 减去头部高度 */
  flex-grow: 1;
}

.test-case-table {
  flex: 1;
  overflow: hidden;
  min-height: 0;
  display: flex;
  flex-direction: column;
  background: #fff;
  border: 0;
  border-radius: 16px;
  box-shadow:
    0 1px 0 rgba(255, 255, 255, 0.9) inset,
    0 10px 28px rgba(15, 23, 42, 0.08);
}

:deep(.test-case-table .arco-table-container) {
  border-radius: 16px 16px 0 0;
  overflow: visible !important;
}

:deep(.test-case-table .arco-table-header) {
  background: #f2f2f7;
}

:deep(.test-case-table .arco-table-th) {
  height: 44px;
  color: #6c6c70;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.01em;
  background: #f2f2f7 !important;
  white-space: nowrap;
}

:deep(.test-case-table .arco-table-td) {
  height: 52px;
  white-space: nowrap;
  border-bottom: 1px solid rgba(60, 60, 67, 0.12) !important;
  vertical-align: middle;
}

:deep(.test-case-table .arco-table-tr:hover .arco-table-td) {
  background: rgba(0, 122, 255, 0.04) !important;
}

:deep(.test-case-table .arco-table-cell) {
  padding: 8px 12px;
}

:deep(.test-case-table .arco-table-cell-align-left) {
  text-align: left;
}

:deep(.test-case-table .arco-table-element) {
  table-layout: fixed;
}

.text-gray {
  color: var(--theme-text-tertiary);
}

:deep(.danger-option) {
  color: #ff3b30;
}

:deep(.test-case-table .arco-pagination) {
  flex-shrink: 0;
  margin-top: 0;
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  align-items: center;
  gap: 6px;
  background-color: #fff;
  z-index: 1;
  padding: 12px 14px;
  border-top: 1px solid rgba(60, 60, 67, 0.12);
  border-radius: 0 0 16px 16px;
  box-shadow: none;
}

:deep(.test-case-table .arco-table-cell-fixed-left),
:deep(.test-case-table .arco-table-cell-fixed-right) {
  background: #fff;
}

:deep(.test-case-table .arco-table-th.arco-table-col-fixed-left),
:deep(.test-case-table .arco-table-th.arco-table-col-fixed-right) {
  background: #f2f2f7 !important;
}

:deep(.test-case-table .arco-table-tr:hover .arco-table-cell-fixed-left),
:deep(.test-case-table .arco-table-tr:hover .arco-table-cell-fixed-right) {
  background: rgba(0, 122, 255, 0.04);
}

:deep(.test-case-table .arco-table-cell-fixed-right) {
  padding: 8px 12px 8px 8px;
}

:deep(.test-case-table [data-checkbox]) {
  display: flex;
  justify-content: center;
  align-items: center;
  width: 100%;
  height: 100%;
}

.row-actions {
  display: inline-flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  width: 100%;
  white-space: nowrap;
}

.row-action {
  appearance: none;
  border: 0;
  cursor: pointer;
  height: 28px;
  padding: 0 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
  line-height: 28px;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}

.row-action-view {
  background: #007aff;
  color: #fff;
}

.row-action-view:hover {
  background: #0066d6;
}

.row-action-edit {
  background: #fff;
  color: #1c1c1e;
  border: 1.5px solid rgba(60, 60, 67, 0.28);
}

.row-action-edit:hover {
  background: #f2f2f7;
}

.row-action-run {
  background: rgba(0, 122, 255, 0.12);
  color: #007aff;
}

.row-action-run:hover {
  background: rgba(0, 122, 255, 0.2);
}

.row-action-more {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  background: transparent;
  color: #8e8e93;
  padding-inline: 8px;
}

.row-action-more:hover {
  background: rgba(118, 118, 128, 0.12);
  color: #1c1c1e;
}

.testcase-name-link {
  display: block;
  max-width: 100%;
  color: #007aff;
  cursor: pointer;
  text-decoration: none;
  font-weight: 600;
  transition: color 0.2s;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.testcase-name-link:hover {
  color: #0066d6;
  text-decoration: underline;
}
</style>
