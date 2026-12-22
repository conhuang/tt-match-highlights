import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
export default defineConfig(({ command, mode }) => {
  const env = loadEnv(mode, '.', '')
  const backendTarget = env.VITE_BACKEND_URL || 'http://localhost:8000'

  return {
    plugins: [react()],
    // Serve at '/' during local Vite HMR dev; keep '/static/' for FastAPI production builds
    base: command === 'build' ? '/static/' : '/',
    build: {
      outDir: '../app/static',
      emptyOutDir: true,
    },
    server: {
      port: 5173,
      proxy: {
        '/api': {
          target: backendTarget,
          changeOrigin: true,
        },
        '/static/videos': {
          target: backendTarget,
          changeOrigin: true,
        },
        '/privacy': {
          target: backendTarget,
          changeOrigin: true,
        },
        '/terms': {
          target: backendTarget,
          changeOrigin: true,
        },
      },
    },
  }
})

