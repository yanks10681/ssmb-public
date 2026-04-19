import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  base: '/',
  build: {
    outDir: '../static/dashboard',
    emptyOutDir: true,
  },
  server: {
    proxy: {
      '/lucas':  'http://localhost:5000',
      '/status': 'http://localhost:5000',
      '/trades': 'http://localhost:5000',
      '/events': 'http://localhost:5000',
      '/auth':   'http://localhost:5000',
    },
  },
})
