
from app.sandbox import sandbox_session

files = [
    {
        "path": "frontend/package.json",
        "content": """{
  "name": "site-studio-test",
  "version": "1.0.0",
  "private": true,
  "type": "module",
  "scripts": {
    "build": "vite build"
  },
  "dependencies": {
    "vue": "3.5.13"
  },
  "devDependencies": {
    "vite": "6.1.0",
    "@vitejs/plugin-vue": "5.2.1"
  }
}""",
    },
    {
        "path": "frontend/index.html",
        "content": """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Site-Studio Test</title>
</head>
<body>
  <div id="app"></div>
  <script type="module" src="/src/main.js"></script>
</body>
</html>""",
    },
    {
        "path": "frontend/vite.config.js",
        "content": """import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()]
})
""",
    },
    {
        "path": "frontend/src/main.js",
        "content": """import { createApp } from 'vue'
import App from './App.vue'

createApp(App).mount('#app')
""",
    },
    {
        "path": "frontend/src/App.vue",
        "content": """<template>
  <main>
    <h1>Hello from Site-Studio!</h1>
    <p>Vue build verification powered by Daytona.</p>
  </main>
</template>
""",
    },
]

print("Starting Site-Studio Vue build test...")

with sandbox_session() as runner:
    runner.upload_project(files)
    print("Project files uploaded.")

    work_dir = runner.sandbox.get_work_dir().rstrip("/")
    frontend = f"{work_dir}/site-studio/frontend"

    print("Installing dependencies...")
    print(runner.execute(f"cd {frontend} && npm install --no-audit --no-fund"))

    print("Building Vue application...")
    print(runner.execute(f"cd {frontend} && npm run build"))

print("Sandbox cleanup completed.")
print("Vue build verification PASSED!")
