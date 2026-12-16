---
name: browser-session-keepalive
description: >
  Diagnose silent browser session drops and cookie expiry; replace static
  exported storage_state/cookies with a dedicated persistent browser profile;
  build login/keepalive/status CLIs with cross-process file locks and health
  files; harden auth-expiry circuit breakers and alerts; audit Playwright
  Chrome or Camoufox anti-bot fingerprint leaks.
---

# Browser Session Keepalive — 浏览器登录态保活与可观测性架构

将易过期的静态 `cookies.json` / `storage_state.json` 升级为可长期自愈、可观测、低风控的持久化浏览器会话体系，覆盖从首次登录、运行中滑动续期、定时保活到掉线即时熔断告警的全生命周期。

---

## 一、四层核心架构（Single Source of Truth）

1. **持久化 Profile + 跨进程文件锁 + 会话 Cookie 桥接**
   - 为自动化任务创建专属 `user_data_dir`（`chmod 0700`），与日常个人浏览器物理隔离。
   - 所有会启动该目录的进程（定时爬取、保活脚本、手动登录）必须先获取跨进程文件锁（POSIX `fcntl.flock`，Windows 回退安全空锁）。
   - 站点把核心凭证设为会话 Cookie（`expires=-1`）时，浏览器关闭会丢弃它们；因此每次正常结束后需原子导出 `cookies`（`0o600`，保留 `"origins": []` 兼容旧接口），下次启动若 Profile 缺失核心会话 Cookie 则从快照回填（跳过已过期项并清理不合法 `SameSite=None`）。
2. **确定性登录校验 + 接口状态码分类 + 分级熔断**
   - 访问业务页前先在首页执行多维校验：URL 必须停留在目标站点域名且非登录页 → 核心会话 Cookie 存在 → 页眉未显示登录入口且无拦截提示文本。
   - 在解析任何搜索/列表接口 JSON 前，先分类业务状态码（如 `ret` / `code`），把会话过期、风控验证与真正的「0 条正常结果」彻底拆开。
   - **分级熔断**：仅对确定性认证失效或配置缺失启用 `threshold=1` 立即熔断并推送告警；对网络超时、空白页、元素加载慢等瞬时故障保留 `threshold >= 3`。
3. **低频后台保活 + 锁忙跳过 + 隔离健康文件**
   - 复用同一个持久化 Profile 执行低频保活（如 `launchd` / `systemd` / `cron` 每天 1–2 次），只访问首页与个人中心等低风控页面，避免触碰高风控搜索接口。
   - 抢锁超时说明后台任务正在运行并刚刷新过会话，直接返回 `skipped: true`（`profile_busy`），严禁误发掉线告警。
   - 健康文件放在独立子目录（如 `state/auth/health.json`），避免直接落在 `state/*.json` 账号池扫描目录里污染多账号轮换与 Web UI。
4. **反爬指纹卫生 + 调度错峰抖动**
   - 清除 `--disable-web-security` 及伪造 `navigator.plugins` / `maxTouchPoints` 的陈旧初始化脚本，保留真实 Chrome 指纹。
   - 仅在 `headless=True` 时覆盖桌面 `user_agent`（规避 `HeadlessChrome` 被拦截）；有头模式保留浏览器原生 UA 与 `Sec-CH-UA` 一致性。
   - 任务之间错峰执行，配置 `cron jitter`（如 `60–180s`）与夜间静默窗口；长期生产建议主号与监控号隔离。

---

## 二、浏览器内核与保活频率选型

| 运行形态 | 推荐引擎 | 为什么 | 推荐保活频率 |
|---|---|---|---|
| **每次任务都开浏览器抓取**（如 Playwright 监控/爬虫） | **Playwright Persistent Chrome**（`channel="chrome"`） | 对国内风控体系（阿里霸下/mtop、常见 Web 滑块）原生兼容性最好，每次抓取本身即在续期 | **低频补充（每天 1–2 次）**：主要用于停跑夜间/清晨唤醒与独立健康巡检 |
| **平时走纯 HTTP API，只在续期/登录时开浏览器**（如 `httpx` CLI） | **Camoufox** 或 **Playwright Persistent Chrome** | 反检测指纹隔离强；每次刷新后把新 Cookie 原子写回 CLI 配置供 HTTP 客户端消费 | **高频保活（每 1–3 小时）**：因为常规命令不启动浏览器，必须靠定时任务驱动页面 JS 续期 |

---

## 三、五步审计与落地流程

按顺序执行以下 5 步，每步必须满足对应的 **Completion Criterion** 才进入下一步：

### Step 1：审计现有认证链路与掉线根因
1. 检查登录态加载与关闭方式：是否使用临时无痕 `new_context(storage_state=...)` 且从未回写更新后的 Cookie。
2. 检查运行时环境变量与启动参数：查找 `HeadlessChrome` 暴露、`--disable-web-security`、与桌面 UA 矛盾的假移动端 JS 补丁。
3. 检查接口解析与熔断器：空结果是否吞掉了鉴权错误码；单次瞬时超时是否会错误触发长期暂停。
- **Completion Criterion**：列出每处具体的代码位置与根因（登录态存储、校验逻辑、错误处理、调度频率），无遗漏的隐式入口。

### Step 2：落盘核心认证模块（持久化 Profile + 锁 + 状态桥）
按 [`references/templates/session_auth.py`](references/templates/session_auth.py) 的结构实现认证模块，确保同时具备：
- 独立 `profile_dir`（`0o700`）、独立 `health_path`（与账号池 `*.json` 目录隔离）、跨进程 `async_profile_lock`。
- `seed_profile_from_state_file`（过滤过期 Cookie、校验 `SameSite=None` 必须配 `secure=True`、批量失败自动降级单条写入）。
- `export_context_state`（原子写入 `0o600` JSON，只保存 `cookies` 与 `"origins": []`）。
- `check_page_logged_in`（域名守卫 → 核心 Cookie → 可见 DOM 登录态 + 拦截文本）。
- **Completion Criterion**：单元测试覆盖 `seed` 清洗逻辑、`headless` vs `headed` UA 行为、健康文件目录隔离与多状态页面校验，全部通过。

### Step 3：实现 `login` / `keepalive` / `status` CLI 与非打断式扫码
1. 封装统一 CLI 入口，支持 `--json` 输出与明确的退出码（正常 `0`，失效/异常非 `0`）。
2. `login` 轮询期间保持页面稳定，不周期性刷新页面（以免重置二维码）；仅在检测到核心会话 Cookie 变更并等待跳转稳定后，若页眉仍未同步才刷新一次。
3. `keepalive` 遇到锁忙返回 `skipped` 且退出码为 `0`，遇到真失效写健康文件并触发告警（含一键重登命令）。
- **Completion Criterion**：在本地终端实测 `keepalive --json` 与 `status --json` 均返回 `"ok": true`；`login` 能自动识别已有登录态并在数秒内优雅退出。

### Step 4：接入爬虫/执行器与分级熔断
1. 主执行器在未开启多账号轮换且未指定单账号文件时默认启用持久化 Profile，并在开始抓取前先执行首页登录态校验（对空白加载等瞬时状态给 1 次短暂重试后再判失败）。
2. 解析层先分类业务返回码，再判断列表是否为空，杜绝把 `SESSION_EXPIRED` 当成「0 条商品」。
3. 执行器外层用统一 `try ... finally` 包裹浏览器创建与释放，确保启动阶段异常也不会泄漏浏览器进程或锁。
4. 调度器加入随机抖动（`jitter`）与夜间降频。
- **Completion Criterion**：全量相关单元与集成测试通过；本地服务重启后 Web API 与账号列表无健康文件污染，手工触发一次完整任务日志显示正常登录校验与状态回写。

### Step 5：配置系统定时保活与提交前安全复核
1. 参考 [`references/templates/keepalive.plist.example`](references/templates/keepalive.plist.example) 配置 `launchd` / `systemd` / `cron` 定时任务。
2. 逐项核对下方「提交前检查表」。
- **Completion Criterion**：定时保活任务已加载，仓库 `git status` 不含任何运行态文件、密钥或多余缩进改动。

---

## 四、提交前安全与回归检查表

- [ ] 持久化 Profile 目录权限为 `0700`，导出的状态文件与 `.env` 权限为 `0600`，且均在 `.gitignore` 中排除。
- [ ] 健康状态文件不在账号池自动扫描的直属 `*.json` 目录中（例如使用 `state/auth/health.json`）。
- [ ] 多账号轮换路径与单账号持久化 Profile 路径相互兼容：即使删除了导出的快照 JSON，只要持久化 Profile 存在仍可正常启动。
- [ ] 有头登录模式下未硬编码覆盖原生 `user_agent`；无头模式下动态匹配宿主机 OS 与已安装 Chrome 主版本号。
- [ ] `login` 轮询不周期性刷新页面，扫码二维码不会被中途打断。
- [ ] 瞬时网络/页面空白超时不会直接触发 `threshold=1` 的 24 小时级熔断。
- [ ] 锁超时时 `keepalive` 优雅跳过（`skipped: true`），不发虚假告警。
- [ ] 已跑通相关单元测试与至少一次真实无头 `keepalive` 验证。

---

## 五、按需参考资料

- 12 个真实踩坑与对照模式：[`references/pitfalls-and-patterns.md`](references/pitfalls-and-patterns.md)
- 可直接复用的 Python Playwright 保活认证模板：[`references/templates/session_auth.py`](references/templates/session_auth.py)
- macOS `launchd` / Linux `cron` 定时保活配置模板：[`references/templates/keepalive.plist.example`](references/templates/keepalive.plist.example)
