/** WebUI 表单与宿主工具测试共用项目路径映射。 */
import { fileURLToPath } from 'node:url'
import { configDefaults, defineConfig } from 'vitest/config'

export default defineConfig({
  // 本地发布验证会把旧版本完整解压到 .tmp，不能将其测试混入当前项目。
  // 广播服务使用 Node 原生测试运行器，交给 CI 单独执行。
  test: { exclude: [...configDefaults.exclude, '.tmp/**', 'telemetry-server/**/*.test.mjs'] },
  resolve: { alias: { '@': fileURLToPath(new URL('./webui/src', import.meta.url)) } },
  esbuild: { jsx: 'automatic' },
})
