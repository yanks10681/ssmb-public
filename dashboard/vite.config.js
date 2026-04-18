import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  base: process.env.NODE_ENV === 'production' ? '/dashboard/' : '/',
  build: {
    outDir: '../static/dashboard',
    emptyOutDir: true,
  },
})
