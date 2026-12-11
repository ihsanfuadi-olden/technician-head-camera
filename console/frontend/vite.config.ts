import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// `npm run dev` proxies /api to the backend started with run_web_gui.sh
const backend = `http://127.0.0.1:${process.env.TH_WEB_PORT ?? '8770'}`

export default defineConfig({
  plugins: [react()],
  server: { proxy: { '/api': backend } },
})
