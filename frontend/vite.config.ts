import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  // GitHub Pages 项目站点挂在 /<repo>/ 子路径下（pages.yml 注入 PAGES_BASE）；
  // 缺省 / 保持本地 dev 与 8765 生产产物不变。
  base: process.env.PAGES_BASE || '/',
  server: { proxy: { '/api': 'http://127.0.0.1:8765' } },
})
