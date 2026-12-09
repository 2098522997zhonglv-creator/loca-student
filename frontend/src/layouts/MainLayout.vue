<template>
  <a-layout class="shell" :class="{ 'is-chat': isChatPage, 'is-sider-collapsed': isSiderCollapsed }">
    <a-layout-header class="header">
      <div class="header-left">
        <div
          class="brand-block"
          role="link"
          tabindex="0"
          @click="router.push('/dashboard')"
          @keydown.enter="router.push('/dashboard')"
        >
          <img class="brand-mark" :src="brandLogoUrl" alt="" />
          <div class="brand-copy">
            <div class="brand">本地知识中心</div>
            <div class="brand-sub">Knowledge Studio</div>
          </div>
        </div>
      </div>

      <div class="header-main">
        <div class="project-wrap">
          <span class="project-label">项目</span>
          <a-select
            v-model="selectedProject"
            :placeholder="projectSelectPlaceholder"
            allow-search
            size="small"
            class="project-select"
            :loading="projectStore.loading"
            :disabled="projectStore.loading"
            @change="changeProject"
          >
            <a-option
              v-for="item in projectStore.projectOptions"
              :key="item.value"
              :value="item.value"
            >
              {{ item.label }}
            </a-option>
          </a-select>
          <a-tooltip
            v-if="!projectStore.loading && (projectStore.error || !projectStore.projectOptions.length)"
            :content="projectStore.error || '暂无可用项目，请先到项目管理创建或加入项目'"
          >
            <span class="project-hint-dot" aria-label="项目提示" />
          </a-tooltip>
        </div>

        <div v-if="isTestCaseManagementPage" class="view-switch">
          <a-radio-group v-model="testCaseActiveView" type="button" size="small">
            <a-radio value="list">列表视图</a-radio>
            <a-radio value="mindmap">思维导图</a-radio>
          </a-radio-group>
        </div>

        <div class="spacer" />

        <div class="header-actions">
          <div class="user-chip" :title="auth.user?.username || ''">
            <span class="user-dot" />
            <span class="user-name">{{ auth.user?.username }}</span>
          </div>
          <a-button class="logout-btn" type="text" size="small" @click="logout">退出</a-button>
        </div>
      </div>
    </a-layout-header>

    <a-layout class="body">
      <a-layout-sider :width="siderWidth" class="sider" :class="{ 'is-collapsed': isSiderCollapsed }">
        <button
          type="button"
          class="sider-toggle"
          :aria-label="isSiderCollapsed ? '展开主导航' : '收起主导航'"
          :title="isSiderCollapsed ? '展开导航' : '收起导航'"
          @click="toggleSider"
        >
          <span aria-hidden="true">{{ isSiderCollapsed ? '›' : '‹' }}</span>
        </button>
        <div class="sider-scroll">
          <nav class="nav" aria-label="主导航">
            <section v-for="group in menuGroups" :key="group.title" class="nav-group">
              <div class="nav-title">{{ group.title }}</div>
              <button
                v-for="item in group.items"
                :key="item.path"
                type="button"
                class="nav-item"
                :class="{ active: active === item.path }"
                :title="item.label"
                @click="navigate(item.path)"
              >
                <span class="nav-indicator" aria-hidden="true" />
                <span class="nav-label">{{ isSiderCollapsed ? compactMenuLabel(item.label) : item.label }}</span>
              </button>
            </section>
          </nav>
        </div>
      </a-layout-sider>
      <a-layout-content class="content">
        <div class="content-frame" :class="{ 'is-chat': isChatPage }">
          <router-view v-slot="{ Component, route: viewRoute }">
            <keep-alive :include="['LangGraphChat']">
              <component
                :is="Component"
                :key="viewCacheKey(viewRoute)"
              />
            </keep-alive>
          </router-view>
        </div>
      </a-layout-content>
    </a-layout>
  </a-layout>
</template>

<script setup lang="ts">
import { computed, onMounted, provide, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '@/store/authStore'
import { useProjectStore } from '@/store/projectStore'
import { brandLogoUrl } from '@/utils/assetUrl'

const isSiderCollapsed = ref(typeof window !== 'undefined' && window.localStorage.getItem('main-sider-collapsed') === 'true')
const siderWidth = computed(() => isSiderCollapsed.value ? 64 : 200)

const router = useRouter()
const route = useRoute()
const auth = useAuthStore()
const projectStore = useProjectStore()
const selectedProject = ref<number | undefined>(projectStore.currentProject?.id)

function viewCacheKey(viewRoute: { name?: string | symbol | null; fullPath: string }) {
  if (viewRoute?.name === 'LangGraphChat') return 'LangGraphChat'
  return viewRoute?.fullPath || 'view'
}

const testCaseActiveView = ref<'list' | 'mindmap'>('list')
provide('testCaseActiveView', testCaseActiveView)
const isTestCaseManagementPage = computed(() => route.name === 'TestCaseManagement')
const isChatPage = computed(() => route.name === 'LangGraphChat' || route.path.startsWith('/langgraph-chat'))
const projectSelectPlaceholder = computed(() => {
  if (projectStore.loading) return '加载项目中…'
  if (projectStore.error) return '无法加载项目'
  if (!projectStore.projectOptions.length) return '暂无可用项目'
  return '选择项目'
})

const menuGroups = [
  {
    title: '工作台',
    items: [
      { path: '/dashboard', label: '概览' },
      { path: '/projects', label: '项目管理' },
      { path: '/knowledge-management', label: '知识库' },
      { path: '/requirements', label: '需求评审' },
      { path: '/testcases', label: '用例管理' },
      { path: '/test-suites', label: '测试套件' },
      { path: '/test-executions', label: '执行历史' },
      { path: '/testcase-templates', label: '用例模板' },
      { path: '/ui-automation', label: 'UI自动化' },
      { path: '/langgraph-chat', label: '知识问答' },
      { path: '/file-management', label: '文件管理' },
    ],
  },
  {
    title: '配置',
    items: [
      { path: '/llm-configs', label: 'LLM 配置' },
      { path: '/remote-mcp-configs', label: 'MCP 配置' },
      { path: '/skills', label: '技能管理' },
      { path: '/api-keys', label: 'API 密钥' },
    ],
  },
  {
    title: '系统',
    items: [
      { path: '/users', label: '用户管理' },
      { path: '/organizations', label: '组织管理' },
      { path: '/permissions', label: '权限管理' },
      { path: '/operation-logs', label: '操作日志' },
      { path: '/system-runtime-logs', label: '运行日志' },
    ],
  },
]

const active = computed(() => '/' + route.path.split('/')[1])

function toggleSider() {
  isSiderCollapsed.value = !isSiderCollapsed.value
  window.localStorage.setItem('main-sider-collapsed', String(isSiderCollapsed.value))
}

function compactMenuLabel(label: string) {
  return label.startsWith('LLM') ? 'LLM' : label.replace(/\s/g, '').slice(0, 2)
}

watch(
  () => projectStore.currentProject?.id,
  (id) => {
    selectedProject.value = id
  }
)

onMounted(async () => {
  await projectStore.fetchProjects()
  selectedProject.value = projectStore.currentProject?.id
})

function navigate(path: string) {
  if (route.path === path || route.path.startsWith(path + '/')) return
  router.push(path)
}

function changeProject(value: string | number) {
  const project = projectStore.projectList.find((item) => item.id === Number(value))
  if (project) projectStore.setCurrentProject(project)
}

async function logout() {
  auth.logout()
  await router.push('/login')
}
</script>

<style scoped>
.shell {
  height: 100vh;
  max-height: 100vh;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  background:
    radial-gradient(900px 360px at 0% 0%, rgba(126, 224, 200, 0.16), transparent 55%),
    linear-gradient(180deg, #f3f6f5 0%, #e8efec 100%);
}

.header {
  height: 56px;
  flex: 0 0 56px;
  display: flex;
  align-items: stretch;
  padding: 0;
  background: rgba(255, 255, 255, 0.92);
  border-bottom: 1px solid rgba(15, 61, 56, 0.08);
  backdrop-filter: blur(14px);
  z-index: 20;
  overflow: hidden;
}

.header-left {
  width: 200px;
  flex: 0 0 200px;
  display: flex;
  align-items: center;
  padding: 0 12px;
  border-right: 1px solid rgba(15, 61, 56, 0.07);
  box-sizing: border-box;
  transition: width 0.2s ease, flex-basis 0.2s ease;
}

.shell.is-sider-collapsed .header-left {
  width: 64px;
  flex-basis: 64px;
  justify-content: center;
  padding: 0 8px;
}

.shell.is-sider-collapsed .brand-copy {
  display: none;
}

.brand-block {
  display: flex;
  align-items: center;
  gap: 9px;
  cursor: pointer;
  min-width: 0;
  border-radius: 10px;
  padding: 4px 6px 4px 2px;
  transition: background 0.18s ease;
}

.brand-block:hover,
.brand-block:focus-visible {
  background: rgba(15, 118, 110, 0.06);
  outline: none;
}

.brand-mark {
  width: 28px;
  height: 28px;
  border-radius: 8px;
  box-shadow: 0 3px 10px rgba(15, 61, 56, 0.12);
  flex-shrink: 0;
}

.brand-copy {
  display: flex;
  flex-direction: column;
  line-height: 1.15;
  min-width: 0;
}

.brand {
  font-family: var(--kc-display);
  font-size: 15px;
  font-weight: 700;
  color: var(--kc-forest);
  letter-spacing: 0.01em;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.brand-sub {
  font-size: 9px;
  color: var(--theme-text-tertiary);
  letter-spacing: 0.08em;
  text-transform: uppercase;
}

.header-main {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0 16px;
}

.project-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 1;
  min-width: 0;
  max-width: 320px;
}

.project-hint-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #f59e0b;
  flex-shrink: 0;
  cursor: help;
}

.view-switch {
  flex-shrink: 0;
}

.project-label {
  font-size: 12px;
  font-weight: 600;
  color: #6b7c76;
  white-space: nowrap;
  flex-shrink: 0;
}

.project-select {
  width: 220px;
  max-width: 100%;
  min-width: 140px;
}

.project-select :deep(.arco-select-view-single) {
  border-radius: 8px;
  background: rgba(15, 61, 56, 0.04);
  border-color: transparent;
  font-weight: 600;
  color: #0f3d38;
}

.project-select :deep(.arco-select-view-single:hover),
.project-select :deep(.arco-select-view-focus) {
  background: #fff;
  border-color: rgba(15, 118, 110, 0.28);
}

.spacer {
  flex: 1;
  min-width: 8px;
}

.header-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.user-chip {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 4px 10px;
  border-radius: 999px;
  background: rgba(15, 61, 56, 0.05);
  color: var(--theme-text-secondary);
  font-size: 13px;
  max-width: 120px;
}

.user-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.user-dot {
  width: 7px;
  height: 7px;
  flex-shrink: 0;
  border-radius: 50%;
  background: #0f766e;
  box-shadow: 0 0 0 3px rgba(15, 118, 110, 0.14);
}

.logout-btn {
  color: var(--kc-forest) !important;
  border-radius: 8px !important;
}

.logout-btn:hover {
  background: rgba(15, 118, 110, 0.08) !important;
}

.body {
  flex: 1 1 auto;
  min-height: 0;
  height: calc(100vh - 56px);
  max-height: calc(100vh - 56px);
  overflow: hidden;
}

.sider {
  position: relative;
  transition: width 0.2s ease, min-width 0.2s ease, max-width 0.2s ease;
  background: rgba(255, 255, 255, 0.78);
  border-right: 1px solid rgba(15, 61, 56, 0.07);
  backdrop-filter: blur(10px);
  height: 100% !important;
  max-height: 100%;
  overflow: hidden !important;
  align-self: stretch;
}

.sider-toggle {
  position: absolute;
  z-index: 2;
  top: 8px;
  right: 8px;
  width: 28px;
  height: 28px;
  display: grid;
  place-items: center;
  border: 1px solid rgba(15, 61, 56, 0.1);
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.9);
  color: #4a635c;
  font-size: 20px;
  line-height: 1;
  cursor: pointer;
}

.sider-toggle:hover {
  color: var(--kc-forest);
  background: rgba(15, 118, 110, 0.08);
}

.sider.is-collapsed .sider-toggle {
  right: 18px;
}

.sider :deep(.arco-layout-sider-children) {
  height: 100% !important;
  overflow: hidden !important;
}

.sider-scroll {
  height: 100%;
  max-height: 100%;
  overflow-y: auto;
  overflow-x: hidden;
  overscroll-behavior: contain;
  -webkit-overflow-scrolling: touch;
}

.sider:not(.is-collapsed) .sider-scroll {
  padding-top: 28px;
}

.nav {
  padding: 14px 8px 28px;
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.nav-group {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.nav-title {
  padding: 0 10px 6px;
  font-size: 10px;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: #9aada6;
  font-weight: 600;
}

.nav-item {
  appearance: none;
  border: 0;
  background: transparent;
  text-align: left;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border-radius: 9px;
  color: #4a635c;
  font-size: 13px;
  font-family: inherit;
  cursor: pointer;
  transition: background 0.16s ease, color 0.16s ease;
  white-space: nowrap;
  overflow: hidden;
}

.nav-item:hover {
  background: rgba(15, 118, 110, 0.07);
  color: var(--kc-forest);
}

.nav-item:focus-visible {
  outline: 2px solid rgba(15, 118, 110, 0.35);
  outline-offset: 1px;
}

.nav-item.active {
  background: rgba(15, 118, 110, 0.12);
  color: #0b5f59;
  font-weight: 600;
}

.nav-indicator {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
  opacity: 0.35;
  flex-shrink: 0;
  transition: opacity 0.16s ease, transform 0.16s ease;
}

.nav-item.active .nav-indicator {
  opacity: 1;
  background: #0f766e;
  transform: scale(1.15);
}

.sider.is-collapsed .nav {
  padding: 44px 5px 20px;
  gap: 12px;
}

.sider.is-collapsed .nav-title,
.sider.is-collapsed .nav-indicator {
  display: none;
}

.sider.is-collapsed .nav-item {
  justify-content: center;
  padding: 9px 2px;
}

.sider.is-collapsed .nav-label {
  width: 100%;
  text-align: center;
  font-size: 11px;
}

.nav-label {
  overflow: hidden;
  text-overflow: ellipsis;
}

.content {
  padding: 14px 16px 16px;
  min-width: 0;
  min-height: 0 !important;
  height: 100% !important;
  overflow: hidden !important;
  display: flex;
  flex-direction: column;
  align-self: stretch;
}

.shell.is-chat .content {
  padding: 0;
}

.content-frame {
  flex: 1 1 auto;
  min-height: 0;
  height: auto;
  background: rgba(255, 255, 255, 0.82);
  border: 1px solid rgba(15, 61, 56, 0.06);
  border-radius: 16px;
  padding: 0;
  overflow: auto;
  box-shadow: 0 8px 24px rgba(15, 61, 56, 0.04);
  animation: rise-in 0.35s ease both;
}

.content-frame.is-chat {
  overflow: hidden;
  display: flex;
  flex-direction: column;
  background: transparent;
  border: 0;
  border-radius: 0;
  box-shadow: none;
  animation: none;
}

.content-frame.is-chat > * {
  flex: 1 1 auto;
  min-height: 0;
  height: 100%;
}

@keyframes rise-in {
  from {
    opacity: 0;
    transform: translateY(6px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

@media (max-width: 960px) {
  .brand-sub {
    display: none;
  }
  .header-left {
    width: 64px;
    flex-basis: 64px;
    justify-content: center;
    padding: 0 8px;
  }
  .brand-copy {
    display: none;
  }
  .project-select {
    width: 160px;
  }
  .content {
    padding: 10px;
  }
  .shell.is-chat .content {
    padding: 0;
  }
  .content-frame {
    border-radius: 12px;
  }
}
</style>
