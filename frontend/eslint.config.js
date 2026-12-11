import js from '@eslint/js'
import reactHooks from 'eslint-plugin-react-hooks'
import tseslint from 'typescript-eslint'

// 只守真实缺陷（hooks 规则 + 明显错误），不碰风格：仓库是刻意的单行密排风格，
// Prettier 全仓格式化与它正面冲突，未引入（2026-11-28，见 audit 批次 2 决策）。
export default tseslint.config(
  { ignores: ['dist', 'node_modules'] },
  {
    // 既有代码里 10 处 eslint-disable 是「依赖故意收窄」的意图标记：react-hooks v7 的
    // 检测变聪明后它们不再触发，但保留注释比删掉更能说明窄依赖是刻意的。
    linterOptions: { reportUnusedDisableDirectives: 'off' },
  },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    plugins: { 'react-hooks': reactHooks },
    rules: {
      'react-hooks/rules-of-hooks': 'error',
      'react-hooks/exhaustive-deps': 'warn',
      // 仓库通篇 catch {}（角标静默等刻意设计）与 as any 断言，按既有约定放行
      'no-empty': ['error', { allowEmptyCatch: true }],
      '@typescript-eslint/no-explicit-any': 'off',
      '@typescript-eslint/no-unused-vars': ['error', { argsIgnorePattern: '^_', varsIgnorePattern: '^_' }],
      // 全角空格（U+3000）在用户可见文案里是有意的排版，不是手误
      'no-irregular-whitespace': ['error', { skipStrings: true, skipTemplates: true, skipComments: true, skipRegExps: true, skipJSXText: true }],
      // ── 易用性批次 3（2026-12-11）：把三条交互约定钉死，防止回潮 ──
      // 原生弹窗阻塞页面主线程、样式不随主题：确认类走 ConfirmDialog，其余弹窗走 BaseModal（AGENTS.md 前端交互约定）
      'no-alert': 'error',
      // 请求只许走 api.ts 的 api()/upload()/download()：直接 fetch 会绕过错误归一（ApiError）、
      // 挂死超时与后端可达性状态，失败又会变回英文原样报错 + 假空态
      'no-restricted-globals': ['error', { name: 'fetch', message: '请求一律走 api.ts 的 api()/upload()/download()，不要直接调 fetch。' }],
      // 遮罩 / Esc / 焦点圈 / 焦点归还都在 BaseModal 里，不要再手写 .modal-backdrop
      'no-restricted-syntax': ['error', {
        selector: 'JSXAttribute[name.name="className"] > Literal[value=/\\bmodal-backdrop\\b/]',
        message: '弹窗一律用 BaseModal（确认类用 ConfirmDialog），不要手写 .modal-backdrop。',
      }],
    },
  },
  {
    // 请求层的唯一入口，fetch 只允许出现在这里
    files: ['**/src/api.ts'],
    rules: { 'no-restricted-globals': 'off' },
  },
  {
    // 弹窗外壳的唯一实现
    files: ['**/src/BaseModal.tsx'],
    rules: { 'no-restricted-syntax': 'off' },
  },
)
