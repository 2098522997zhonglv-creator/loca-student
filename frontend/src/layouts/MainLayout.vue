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
              <div class="nav-card">
                <button
                  v-for="item in group.items"
                  :key="item.path"
                  type="button"
                  class="nav-item"
                  :class="{ active: active === item.path }"
                  :title="item.label"
                  @click="navigate(item.path)"
                >
                  <span class="nav-icon" :style="{ background: item.tone }" aria-hidden="true">
                    <component :is="item.icon" />
                  </span>
                  <span class="nav-label">{{ item.label }}</span>
                  <span class="nav-chevron" aria-hidden="true">›</span>
                </button>
              </div>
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
import { computed, onMounted, provide, ref, watch, type Component } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  IconApps,
  IconBook,
  IconCloud,
  IconCode,
  IconDesktop,
  IconFile,
  IconFolder,
  IconHistory,
  IconHome,
  IconList,
  IconLock,
  IconMessage,
  IconSafe,
  IconStorage,
  IconThunderbolt,
  IconUser,
  IconUserGroup,
  IconCommon,
  IconBulb,
} from '@arco-design/web-vue/es/icon'
import { useAuthStore } from '@/store/authStore'
import { useProjectStore } from '@/store/projectStore'
import { brandLogoUrl } from '@/utils/assetUrl'

type MenuItem = {
  path: string
  label: string
  icon: Component
  tone: string
}

const isSiderCollapsed = ref(typeof window !== 'undefined' && window.localStorage.getItem('main-sider-collapsed') === 'true')
const siderWidth = computed(() => isSiderCollapsed.value ? 76 : 236)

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

const menuGroups: { title: string; items: MenuItem[] }[] = [
  {
    title: '工作台',
    items: [
      { path: '/dashboard', label: '概览', icon: IconHome, tone: '#34C759' },
      { path: '/projects', label: '项目管理', icon: IconApps, tone: '#007AFF' },
      { path: '/knowledge-management', label: '知识库', icon: IconBook, tone: '#5856D6' },
      { path: '/requirements', label: '需求评审', icon: IconFile, tone: '#FF9500' },
      { path: '/testcases', label: '用例管理', icon: IconList, tone: '#0A84FF' },
      { path: '/test-suites', label: '测试套件', icon: IconFolder, tone: '#64D2FF' },
      { path: '/test-executions', label: '执行历史', icon: IconHistory, tone: '#30B0C7' },
      { path: '/testcase-templates', label: '用例模板', icon: IconCommon, tone: '#AF52DE' },
      { path: '/ui-automation', label: 'UI自动化', icon: IconDesktop, tone: '#FF2D55' },
      { path: '/langgraph-chat', label: '知识问答', icon: IconMessage, tone: '#0F766E' },
      { path: '/file-management', label: '文件管理', icon: IconStorage, tone: '#8E8E93' },
    ],
  },
  {
    title: '配置',
    items: [
      { path: '/llm-configs', label: 'LLM 配置', icon: IconThunderbolt, tone: '#FF9F0A' },
      { path: '/remote-mcp-configs', label: 'MCP 配置', icon: IconCloud, tone: '#5AC8FA' },
      { path: '/skills', label: '技能管理', icon: IconBulb, tone: '#FFD60A' },
      { path: '/api-keys', label: 'API 密钥', icon: IconLock, tone: '#FF453A' },
    ],
  },
  {
    title: '系统',
    items: [
      { path: '/users', label: '用户管理', icon: IconUser, tone: '#32ADE6' },
      { path: '/organizations', label: '组织管理', icon: IconUserGroup, tone: '#64D2FF' },
      { path: '/permissions', label: '权限管理', icon: IconSafe, tone: '#BF5AF2' },
      { path: '/operation-logs', label: '操作日志', icon: IconHistory, tone: '#8E8E93' },
      { path: '/system-runtime-logs', label: '运行日志', icon: IconCode, tone: '#1C1C1E' },
    ],
  },
]

const active = computed(() => '/' + route.path.split('/')[1])

function toggleSider() {
  isSiderCollapsed.value = !isSiderCollapsed.value
  window.localStorage.setItem('main-sider-collapsed', String(isSiderCollapsed.value))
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
    radial-gradient(820px 340px at 12% -10%, rgba(10, 132, 255, 0.08), transparent 55%),
    linear-gradient(180deg, #f2f2f7 0%, #ebebf0 100%);
}

.header {
  height: 56px;
  flex: 0 0 56px;
  display: flex;
  align-items: stretch;
  padding: 0;
  background: rgba(255, 255, 255, 0.72);
  border-bottom: 1px solid rgba(60, 60, 67, 0.12);
  backdrop-filter: saturate(180%) blur(20px);
  -webkit-backdrop-filter: saturate(180%) blur(20px);
  z-index: 20;
  overflow: hidden;
}

.header-left {
  width: 236px;
  flex: 0 0 236px;
  display: flex;
  align-items: center;
  padding: 0 14px;
  border-right: 1px solid rgba(60, 60, 67, 0.1);
  box-sizing: border-box;
  transition: width 0.2s ease, flex-basis 0.2s ease;
}

.shell.is-sider-collapsed .header-left {
  width: 76px;
  flex-basis: 76px;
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
  background: rgba(118, 118, 128, 0.12);
  outline: none;
}

.brand-mark {
  width: 28px;
  height: 28px;
  border-radius: 8px;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.1);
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
  color: #1c1c1e;
  letter-spacing: -0.02em;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.brand-sub {
  font-size: 9px;
  color: #8e8e93;
  letter-spacing: 0.06em;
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
  color: #8e8e93;
  white-space: nowrap;
  flex-shrink: 0;
}

.project-select {
  width: 220px;
  max-width: 100%;
  min-width: 140px;
}

.project-select :deep(.arco-select-view-single) {
  border-radius: 10px;
  background: rgba(118, 118, 128, 0.12);
  border-color: transparent;
  font-weight: 600;
  color: #1c1c1e;
}

.project-select :deep(.arco-select-view-single:hover),
.project-select :deep(.arco-select-view-focus) {
  background: rgba(118, 118, 128, 0.18);
  border-color: transparent;
  box-shadow: 0 0 0 3px rgba(0, 122, 255, 0.18);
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
  padding: 5px 11px;
  border-radius: 999px;
  background: rgba(118, 118, 128, 0.12);
  color: #3a3a3c;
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
  background: #34c759;
  box-shadow: 0 0 0 3px rgba(52, 199, 89, 0.18);
}

.logout-btn {
  color: #007aff !important;
  border-radius: 10px !important;
  font-weight: 600 !important;
}

.logout-btn:hover {
  background: rgba(0, 122, 255, 0.08) !important;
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
  background: rgba(242, 242, 247, 0.88);
  border-right: 1px solid rgba(60, 60, 67, 0.12);
  backdrop-filter: saturate(180%) blur(24px);
  -webkit-backdrop-filter: saturate(180%) blur(24px);
  height: 100% !important;
  max-height: 100%;
  overflow: hidden !important;
  align-self: stretch;
}

.sider-toggle {
  position: absolute;
  z-index: 2;
  top: 10px;
  right: 10px;
  width: 30px;
  height: 30px;
  display: grid;
  place-items: center;
  border: 0;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.82);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.08), 0 0 0 0.5px rgba(0, 0, 0, 0.04);
  color: #3a3a3c;
  font-size: 18px;
  line-height: 1;
  cursor: pointer;
}

.sider-toggle:hover {
  background: #fff;
  color: #007aff;
}

.sider.is-collapsed .sider-toggle {
  right: 22px;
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
  padding-top: 36px;
}

.nav {
  padding: 8px 12px 28px;
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.nav-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.nav-title {
  padding: 0 12px;
  font-size: 12px;
  letter-spacing: -0.01em;
  color: rgba(60, 60, 67, 0.6);
  font-weight: 600;
}

.nav-card {
  display: flex;
  flex-direction: column;
  background: rgba(255, 255, 255, 0.92);
  border-radius: 14px;
  overflow: hidden;
  box-shadow:
    0 1px 0 rgba(255, 255, 255, 0.8) inset,
    0 8px 24px rgba(15, 23, 42, 0.04);
}

.nav-item {
  appearance: none;
  border: 0;
  background: transparent;
  text-align: left;
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 44px;
  padding: 8px 12px;
  color: #1c1c1e;
  font-size: 15px;
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  letter-spacing: -0.01em;
  cursor: pointer;
  position: relative;
  transition: background 0.16s ease;
  white-space: nowrap;
  overflow: hidden;
}

.nav-item + .nav-item::before {
  content: '';
  position: absolute;
  left: 52px;
  right: 0;
  top: 0;
  height: 0.5px;
  background: rgba(60, 60, 67, 0.18);
}

.nav-item:hover {
  background: rgba(0, 0, 0, 0.04);
}

.nav-item:active {
  background: rgba(0, 0, 0, 0.08);
}

.nav-item:focus-visible {
  outline: 2px solid rgba(0, 122, 255, 0.45);
  outline-offset: -2px;
}

.nav-item.active {
  background: rgba(0, 122, 255, 0.08);
}

.nav-item.active .nav-label {
  color: #007aff;
  font-weight: 600;
}

.nav-item.active .nav-chevron {
  color: #007aff;
}

.nav-icon {
  width: 28px;
  height: 28px;
  border-radius: 7px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  flex-shrink: 0;
  font-size: 15px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.12);
}

.nav-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.nav-chevron {
  flex-shrink: 0;
  color: rgba(60, 60, 67, 0.3);
  font-size: 18px;
  line-height: 1;
  transform: translateY(-1px);
}

.sider.is-collapsed .nav {
  padding: 48px 8px 20px;
  gap: 14px;
}

.sider.is-collapsed .nav-title,
.sider.is-collapsed .nav-label,
.sider.is-collapsed .nav-chevron {
  display: none;
}

.sider.is-collapsed .nav-card {
  background: transparent;
  box-shadow: none;
  border-radius: 0;
  gap: 6px;
}

.sider.is-collapsed .nav-item + .nav-item::before {
  display: none;
}

.sider.is-collapsed .nav-item {
  justify-content: center;
  min-height: 40px;
  padding: 6px;
  border-radius: 12px;
}

.sider.is-collapsed .nav-item.active {
  background: rgba(0, 122, 255, 0.12);
}

.sider.is-collapsed .nav-icon {
  width: 30px;
  height: 30px;
  border-radius: 8px;
}

.content {
  padding: 12px 14px 14px;
  min-width: 0;
  min-height: 0 !important;
  height: 100% !important;
  overflow: hidden !important;
  display: flex;
  flex-direction: column;
  align-self: stretch;
  background: #f2f2f7;
}

.shell.is-chat .content {
  padding: 0;
  background: transparent;
}

.content-frame {
  flex: 1 1 auto;
  min-height: 0;
  height: auto;
  background: rgba(255, 255, 255, 0.96);
  border: 0;
  border-radius: 16px;
  padding: 0;
  overflow: auto;
  box-shadow:
    0 1px 0 rgba(255, 255, 255, 0.85) inset,
    0 8px 24px rgba(15, 23, 42, 0.045);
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
    width: 76px;
    flex-basis: 76px;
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
    border-radius: 14px;
  }
}
</style>
