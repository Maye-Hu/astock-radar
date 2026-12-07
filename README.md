---
title: A股估值雷达
emoji: 📈
colorFrom: indigo
colorTo: green
sdk: docker
app_port: 7860
pinned: false
license: mit
short_description: 行业周期×时间成本的 A 股基本面估值看板
---

# 使用说明

1. 这个文件要作为 Hugging Face Space 仓库根的 `README.md`（上面的 YAML 头不能删，`sdk: docker` 与 `app_port: 7860` 是平台识别用的）。
2. 仓库里需要同时上传：本项目的 `app/`、`scripts/`、`requirements.txt`，以及 `deploy/Dockerfile` 重命名为根目录 `Dockerfile`。
3. 在 Space 的 Settings → Variables and secrets 里按需配置：
   - `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL`：启用 AI 研判与一键解读
   - `WEB_AUTH_USER` / `WEB_AUTH_PASS`：给公网地址加登录口令（强烈建议）
   - `READONLY_MODE=true`：只读演示，禁止抓取与改配置
4. 免费实例的磁盘是临时的：重启后 SQLite 会重建，需要访问一次 `POST /api/sync/all` 重新抓数据（或配置 Hugging Face 持久化存储，需付费）。
5. 首次启动约 1~2 分钟（安装 akshare/pandas 依赖）。
