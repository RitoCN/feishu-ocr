import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', '')
  return {
    plugins: [react()],
    define: {
      __TARGET_TABLE_ID__: JSON.stringify(env.VITE_TARGET_TABLE_ID || 'tbl8SmrWcQadcF9k'),
    },
    server: {
      proxy: {
        '/api': env.OCR_API_PROXY || 'http://127.0.0.1:8000',
      },
    },
  }
})
