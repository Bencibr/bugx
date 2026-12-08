# BugX Core Assets (品牌视觉与图形资产)

`core/assets/` 存放 BugX 官方品牌、头像图标、宣传横幅以及用于 WebUI、HTML 报告与 Markdown 文档内嵌的视觉图元。

---

## 1. 资产清单 (Assets Inventory)

| 文件名 | 类型 / 分辨率 | 用途与场景 |
| :--- | :--- | :--- |
| `bugx-avatar-1024.png` | 1024x1024 高清 PNG | 官方发布、应用商店图标、高清桌面通知徽章 |
| `bugx-avatar-512.png` | 512x512 PNG | 插件扩展商店（VS Code, JetBrains, Chrome）图标 |
| `bugx-avatar-tight.svg` | 纯矢量 SVG (紧凑边框) | 报告内嵌、终端徽标、轻量级 Web 图标 |
| `bugx-avatar.svg` | 纯矢量 SVG (标准呼吸留白) | 官方网页导航栏、暗色/亮色自适应图元 |
| `bugx-hero-zh.svg` | 中文横幅矢量 SVG | 中文 README、技术文档与官方站点 Banner |
| `bugx-hero-en.svg` | 英文横幅矢量 SVG | 英文 README、国际开源社区分享 Banner |
| `bugx-social-preview.svg` | 社交媒体预览矢量 SVG | OpenGraph 与社交媒体分享图元 |
| `project-layout.md` | 项目物理布局模板 | 项目初始化由 `bugx init` 复制至 `.bugx/README.md` 的运行数据说明 |
| `axe-core` | 无障碍审计内核资产目录 | 本地 Web UI 无障碍检测脚本资产 |
| `bugx-wechat-group.png` | 微信群二维码海报图 | 文档与发布页社区入口图片 |
| `codex.png` | Codex 宿主展示图 | 文档与宣传物料截图 |
| `dsh.png` | DSH 宿主展示图 | 文档与宣传物料截图 |
| `release_card_v0.1.20_en.png` | 1200x675 PNG | v0.1.20 发版宣传卡英文版位图，供社交平台直接发布 |
| `release_card_v0.1.20_en.svg` | 1200x675 矢量 SVG | v0.1.20 发版宣传卡英文版源文件 |
| `release_card_v0.1.20_zh.png` | 1200x675 PNG | v0.1.20 发版宣传卡中文版位图，供社交平台直接发布 |
| `release_card_v0.1.20_zh.svg` | 1200x675 矢量 SVG | v0.1.20 发版宣传卡中文版源文件 |
| `twitter_promo_art.jpg` | X/Twitter 宣传配图 | 发版宣传素材 |
| `twitter_promo_card.svg` | X/Twitter 宣传卡片 SVG | 发版宣传矢量卡片 |
| `twitter_promo_clean.jpg` | X/Twitter 宣传高清配图 | 发版宣传素材 |
| `twitter_terminal_real.png` | 终端实拍宣传图 | 发版宣传终端截图 |
| `webui-chatgpt.jpg` | WebUI ChatGPT 集成截图 | 界面展示素材 |
| `webui-session.jpg` | WebUI 会话视图截图 | 界面展示素材 |
| `webui-skills.jpg` | WebUI 技能视图截图 | 界面展示素材 |
| `webui-studio.jpg` | WebUI Studio 视图截图 | 界面展示素材 |
| `webui-zcode.jpg` | WebUI ZCode 集成截图 | 界面展示素材 |
| `zcode.png` | ZCode 宿主展示图 | 文档与宣传物料截图 |

---

## 2. 规范与引用契约

- **内联嵌入优先**：在生成独立离线 HTML 报告时，优先将 `bugx-avatar-tight.svg` 进行 Base64 编码或原生内嵌，确保无外网时图标正常显示。
- **高对比度自适应**：SVG 采用自适应 CSS 变量或干净的纯色渐变，在暗色（Dark Mode）与亮色（Light Mode）模式下均具备极高的清晰度。
