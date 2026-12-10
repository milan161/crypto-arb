import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

// 端口统一在程序根目录 .env 里配置（本文件在 src/frontend，程序根 = ../..）
// 部署到 https://域名/crypto/ 时，构建前设置环境变量 DASH_BASE_PATH=/crypto（见 build_for_arm.bat）
export default defineConfig(({ command }) => {
  const env = loadEnv('', '../..', 'DASH_')
  const backend = env.DASH_BACKEND_PORT || '8105'
  const frontend = Number(env.DASH_FRONTEND_PORT || '5185')
  const basePath = (process.env.DASH_BASE_PATH || '').replace(/\/$/, '')
  return {
    // 开发（command === 'serve'）永远用 '/'，不受 DASH_BASE_PATH 影响；只有 build 才带前缀
    base: command === 'build' && basePath ? basePath + '/' : '/',
    plugins: [vue()],
    server: {
      port: frontend,
      strictPort: true, // 端口被占用就报错退出，不会悄悄换端口
      proxy: { '/api': 'http://127.0.0.1:' + backend },
    },
  }
})
