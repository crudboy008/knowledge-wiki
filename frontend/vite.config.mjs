import { defineConfig } from 'vite'
import { catalog } from './reports/package.mjs'

// 正式演示只读静态文件，既有 /assets 目录随前端构建部署，无需评测服务。
export default defineConfig({
  plugins: [{
    name: 'knowledge-evaluation-catalog',
    apply: 'build',
    generateBundle() {
      catalog((path, source) => this.emitFile({ type: 'asset', fileName: 'assets/evaluation/' + path, source }))
    },
  }],
})
