# 具身智能每日推荐（云端自动推送版）

基于 **GitHub Actions** 的纯云端每日定时任务（无需本机开机），每天自动抓取 **arXiv (`cs.RO`)**、**Hugging Face Daily Papers**、**GitHub 活跃开源项目**，并可结合 **Gemini 联网搜索** 补充最新行业动态，生成简体中文日报（含唯一 **「今日最值得读 Top Pick」** + 4–6 条多方向速览），直接推送到 **飞书 / 钉钉 / 企业微信** 机器人。

## 3 分钟云端部署步骤

### 1. 推送代码到你的 GitHub 仓库
在 GitHub 上新建一个仓库（公开或私有均可，Private 仓库也有充足的免费 Actions 额度），将本项目目录推送上去：

```bash
git init
git add .
git commit -m "init: embodied-ai-daily"
git branch -M main
git remote add origin https://github.com/<你的用户名>/<你的仓库名>.git
git push -u origin main
```

### 2. 获取群机器人 Webhook
任选其一，脚本会根据 URL 自动识别平台：
- **飞书**：群设置 → 群机器人 → 添加自定义机器人 → 复制 Webhook 地址（如开启签名校验，同时复制密钥）。
- **钉钉**：群设置 → 智能群助手 → 添加自定义机器人 → 安全设置建议选「加签」（复制 Webhook 地址与 `SEC...` 密钥），或选自定义关键词添加 `具身智能`。
- **企业微信**：群设置 → 群机器人 → 添加机器人 → 复制 Webhook 地址。

### 3. 在 GitHub 仓库配置 Secrets
打开仓库页面 → **Settings** → **Secrets and variables** → **Actions** → **Repository secrets**，新增以下密钥：

| Secret 名称 | 必填 | 说明 |
| --- | --- | --- |
| `WEBHOOK_URL` | 必填 | 飞书 / 钉钉 / 企业微信机器人 Webhook URL |
| `GEMINI_API_KEY` | 二选一（推荐） | [Google AI Studio](https://aistudio.google.com/apikey) 获取，默认使用 `gemini-2.5-flash` 并开启 Google Search 联网搜索 |
| `OPENAI_API_KEY` | 二选一 | 若改用 DeepSeek / OpenAI / Qwen 等接口时填写（同时在 Variables 中设置 `LLM_PROVIDER=openai`、`OPENAI_BASE_URL`、`OPENAI_MODEL`） |
| `WEBHOOK_SECRET` | 可选 | 飞书或钉钉开启签名校验时的密钥 |

### 4. 一键手动测试
进入仓库 **Actions** 页面 → 左侧选择 **Embodied AI Daily Digest** → 点击右上角 **Run workflow**，约 30 秒后即可在你的飞书/钉钉/企业微信群里收到第一份日报！

## 调整推送时间
编辑 `.github/workflows/daily-digest.yml` 中的 `cron`（GitHub Actions 使用 UTC 时间）：
- `0 16 * * *`：美国山地标准时间（UTC-7）每天上午 9:00
- `0 1 * * *`：北京时间（UTC+8）每天上午 9:00（同时建议在 Repository Variables 中将 `TZ_OFFSET_HOURS` 设为 `8`）
