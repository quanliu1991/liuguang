import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import tseslint from 'typescript-eslint'
import { defineConfig, globalIgnores } from 'eslint/config'

export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{ts,tsx}'],
    extends: [
      js.configs.recommended,
      tseslint.configs.recommended,
      reactHooks.configs['recommended-latest'],
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      globals: globals.browser,
    },
    rules: {
      // 既有约定：catch (e) 不总使用错误对象（message.error 兜底提示）；
      // 下划线前缀参数（如表格 _sorter/_record）为 antd 签名占位
      '@typescript-eslint/no-unused-vars': [
        'error',
        { argsIgnorePattern: '^_', caughtErrors: 'none', varsIgnorePattern: '^_' },
      ],
      // 外部 API 载荷与 axios 错误沿用 any（取 response.data.detail）；
      // 降为 warn 保持可见，不阻断构建
      '@typescript-eslint/no-explicit-any': 'warn',
    },
  },
])
