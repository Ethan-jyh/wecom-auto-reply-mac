# 企业微信自动报名助手（macOS 通用版）

面向 macOS 用户的**轻量、非侵入式**企业微信智能语义自动报名助手。基于 macOS 原生辅助功能（Accessibility / AXUIElement）与系统通知中心横幅监听，接入**阿里云百炼国内直连双模型**（主模型 `qwen3.8-flash` + 热备 `deepseek-v4.1-flash`），在目标工作群出现新任务招募/找人消息时，毫秒级语义判定并自动回复「报名」。

> **适用环境**：macOS 13+（原生兼容 **Apple Silicon M1–M4** 与 **Intel Mac**，支持标准版企业微信 `WeCom` 与私有化版本 `UniWeCom`）。仅限 macOS，不支持 Windows。

---

## 核心特性

- **国内直连零代理延迟**：默认接入阿里云百炼（`dashscope.aliyuncs.com`）OpenAI 兼容接口，`bypass_proxy: true` 自动绕过本机代理直连，叠加 45 秒 0-token HTTPS 长连接保活，典型判定耗时 **0.5s ~ 0.9s**。
- **双模型热备容灾**：主模型 **`qwen3.8-flash`**（高准度零误报）+ 热备模型 **`deepseek-v4.1-flash`**，主模型超时或异常时自动毫秒级无缝切换，绝不漏报。
- **后台/最小化/多显示器全支持**：
  - 企业微信被其他窗口遮挡、最小化（`Cmd+M`）、隐藏（`Cmd+H`）或在副屏显示时，依然可持续监听；
  - 兼容 macOS 通知中心横幅监听（含 macOS 27 `AXNotificationCenterBanner`），收到目标群招募横幅后自动唤醒并切换至目标群回复，发完自动还原原窗口。
- **多重物理防误发安全锁**：
  - **基线防回旧账**：启动时仅建立当前记录基线，绝不回复历史消息，手动翻看聊天记录也不会触发；
  - **精确群名锁**：严格全字匹配 `target_groups`（零模糊匹配），可选开启右侧栏**群成员人数下限**（`min_member_count`）与**核心成员名单核验**（`required_group_members`），绝不误发到同名小群或私聊；
  - **智能排除非招募消息**：精准识别并忽略「人数够啦 / 已满 / 帮我拉前 X 位同学 / 已报名跟帖 / 催稿 / 格式通知 / 转发聊天记录」等非招人消息；
  - **防重复连发**：同群自动检测底部自己是否已回复，发送后自动进入冷却锁（默认 300 秒内最多发 1 次）。
- **零外部 Python 依赖**：仅使用 Python 3 标准库 + 原生编译的 Swift 二进制 `wecom-bridge`，无需 `pip install`。

---

## 快速开始（3 分钟上手）

### 方式一：下载「Mac 通用一键版」（推荐，免装 Xcode）

1. 前往本仓库右侧 **[Releases](../../releases)** 页面，下载最新的 `wecom-auto-reply-mac-universal.zip` 并解压到固定文件夹（如桌面或文稿，不要在压缩包预览中直接运行）。
2. **首次打开防拦截**：找到文件夹内的 **`启动助手.command`**，**右键 → 打开**（首次右键打开后脚本会自动清除整个目录的 macOS 隔离标记，以后直接双击即可）。
   - 若系统仍提示“无法验证开发者”，可在终端执行一次：
     ```bash
     xattr -dr com.apple.quarantine "把解压后的文件夹拖到这里"
     ```
3. **按终端引导完成 2 项一次性配置**（目标群已默认预设为 `国家舆情报告工作总群` 且自带 `>= 100` 人防错群校验）：
   - 粘贴你的**阿里云百炼 API Key**（获取方式见下文）；
   - 输入你在企业微信中的**真实姓名**（用于识别自己发的消息，避免回复自己）。
4. **开启辅助功能权限**：如果提示缺少权限，系统会自动打开 `系统设置 → 隐私与安全性 → 辅助功能`，勾选 **「终端 (Terminal)」**，随后关闭终端窗口并重新双击 **`启动助手.command`**。

看到终端打印 `WeCom Local Message API & Auto-Reply Agent listening on http://127.0.0.1:18080` 即启动成功！

### 方式二：从源码运行

需要 macOS 13+、Python 3.10+ 和 Xcode Command Line Tools（`xcode-select --install`）：

```bash
git clone https://github.com/Ethan-jyh/wecom-auto-reply-mac.git
cd wecom-auto-reply-mac
cp config.example.json config.json
# 编辑 config.json 填入你的 api_key、target_groups、self_names
./启动助手.command
```

> `启动助手.command` 在未找到 `wecom-bridge` 二进制时会自动调用 `swiftc -O WeComBridge.swift -o wecom-bridge` 编译。

---

## 获取阿里云百炼 API Key

1. 访问 [阿里云百炼控制台](https://bailian.console.aliyun.com/) 登录并开通模型服务（新用户通常有免费额度，按量付费成本极低，单次判定仅消耗数百 tokens，约 0.0002 元/次）。
2. 在左侧「API-KEY 管理」中创建一个新的 API Key（通常以 `sk-` 开头）。
3. 填入本地 `config.json` 的 `classifier.api_key`（或在首次运行 `启动助手.command` 时按提示粘贴）。
   - 也可以通过环境变量 `export DASHSCOPE_API_KEY="你的Key"` 传入，无需写入文件。
   - **主模型与热备模型同为百炼时，只需填写一次 `classifier.api_key`**，`fallback_classifier` 会自动复用。

> ⚠️ **安全提醒**：`config.json` 已被 `.gitignore` 忽略，请勿将包含你个人 API Key 的 `config.json` 上传或分享给他人。

---

## 配置说明（`config.json`）

| 字段路径 | 说明 | 默认值 |
| --- | --- | --- |
| `classifier.api_key` | 阿里云百炼 API Key（留空时自动读取环境变量 `DASHSCOPE_API_KEY`） | `""` |
| `classifier.model` | 主判定模型 | `"qwen3.8-flash"` |
| `classifier.fallback_classifier.model` | 异常/超时自动切换的热备模型 | `"deepseek-v4.1-flash"` |
| `classifier.bypass_proxy` | 是否绕过本机系统代理直连国内百炼 | `true` |
| `classifier.auto_threshold` | 触发自动发送的最低置信度（0~1） | `0.75` |
| `classifier.draft_threshold` | 仅填入草稿箱不自动发送的置信度下限 | `0.7` |
| `agent.send_mode` | `"auto"` 自动发送；`"draft"` 仅填草稿不发送（适合初次试跑） | `"auto"` |
| `agent.self_names` | 你在企业微信中的真实姓名列表，防回复自己 | `["请填写你的姓名", "我"]` |
| `rules[0].target_groups` | 监控的群聊精确全称列表（支持修改或添加多个） | `["国家舆情报告工作总群"]` |
| `rules[0].min_member_count` | 发送前二次核验右侧栏群成员数下限，防止误发到同名小群（`0` 为不校验） | `100` |
| `rules[0].required_group_members` | 可选：发送前核验群右侧成员栏必须包含的若干成员姓名（强物理锁） | `[]` |
| `rules[0].cooldown_seconds` | 同群成功发送后的冷却秒数，防止重复报名 | `300` |
| `rules[0].reply_template` | 默认自动回复内容 | `"报名"` |

> 如需先测试效果再开启全自动发送，可以把 `agent.send_mode` 临时改为 `"draft"`（只把「报名」填到输入框不点发送），或在 `rules` 里单独加一条自己小号/测试群规则验证。

---

## 挂机使用注意事项

1. **保持企业微信主窗口打开**：
   - 可以被其他窗口遮挡、放到副屏或 `Cmd+M` 最小化，但建议把**目标工作群右键置顶**并保持打开，响应速度最快。
   - 如使用企业微信通知横幅唤醒，请确保「系统设置 → 通知 → 企业微信」已开启允许通知，且横幅样式选择「横幅」或「提醒」，并勾选「显示预览」。
2. **不要锁屏或合盖睡眠**：
   - `启动助手.command` 已内置 `caffeinate -dimsu` 防止系统自动休眠。
   - 人离开电脑时，请插上电源、保持屏幕未锁屏状态，直接按键盘 **F1 将屏幕亮度调至最暗** 即可（macOS 密码锁屏后系统安全机制会禁止一切辅助功能点击与输入）。
3. **查看运行状态 & 停止**：
   - 浏览器打开 [`http://127.0.0.1:18080/api/status`](http://127.0.0.1:18080/api/status) 可查看连接状态、已触发次数与当前模型配置（`/api/config` 已自动脱敏隐藏 API Key）。
   - 停止方式：在终端窗口按 `Ctrl+C`，或双击 **`停止助手.command`**。

---

## 本地 REST API（进阶）

服务默认监听 `http://127.0.0.1:18080`（仅限本机访问）：

- `GET /api/status`：查看企业微信连接、权限、模型配置与自动回复统计
- `GET /api/snapshot`：获取当前窗口会话与消息快照
- `GET /api/config`：查看当前生效配置（API Key 自动脱敏）
- `GET /api/events`：SSE 实时消息与触发事件流

---

## 开发测试

仓库内置离线单元测试套件（不依赖真实企业微信窗口，也不消耗 API Key）：

```bash
python3 test_agent.py
```

---

## 免责声明 & License

- 本项目仅通过 macOS 官方辅助功能 API（Accessibility）进行本地窗口读取与模拟输入，不注入、不修改、不逆向破坏客户端进程。
- 请在遵守所在组织及平台使用规范的前提下合理使用，避免配置不当造成误发。
- 基于 [MIT License](./LICENSE) 开源。
