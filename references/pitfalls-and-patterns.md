# 浏览器登录态保活：13 个真实踩坑与对照模式

以下经验提炼自真实长期运行的自动化项目：
- **Playwright Persistent Chrome** 方案（典型场景：电商/交易平台长期监控、阿里系 `mtop` + 霸下风控）
- **Camoufox Persistent Profile** 方案（典型场景：HTTP API 为主、浏览器定时续期的社交平台 CLI）

---

## 1. 只读静态 Cookie 化石（从不回写续期凭证）

- **现象**：导出一次 `storage_state.json` 后运行约 22–24 小时必掉线。
- **根因**：每次任务新建临时无痕 `new_context(storage_state=...)`，跑完直接销毁；服务端返回的滑动续期 Cookie（如新 token、签名时间戳）从未落盘，下一轮仍重放旧快照直到服务端轮换淘汰。
- **解法**：使用持久化 `user_data_dir`，并在每次成功抓取或保活后原子回写最新 Cookie。

## 2. 会话 Cookie（`expires=-1`）在浏览器关闭后丢失

- **现象**：明明用了 `launch_persistent_context`，浏览器进程重启后仍然提示未登录。
- **根因**：许多站点的核心登录 Cookie（如 `cookie2`、`JSESSIONID` 等）未设置 `Expires`/`Max-Age`（即 `expires=-1`）。Chrome 退出后不会把会话 Cookie 持久化进磁盘 SQLite。
- **解法**：建立**持久化 Profile + 状态快照桥**——每次退出前原子导出当前 Cookie 到 `0o600` 的 JSON；下次启动时若检测到 Profile 内缺少核心会话 Cookie，则从 JSON 回填。

## 3. 无头模式默认 `HeadlessChrome` UA 触发「非法访问」

- **现象**：有头运行完全正常，切换 `headless=True` 后首页直接报错「非法访问 / 请使用正常浏览器访问」。
- **根因**：Chromium 无头模式的默认 User-Agent 包含 `HeadlessChrome/xxx`，服务端首页直接拦截。
- **解法**：**仅在 `headless=True` 时**注入正常桌面 UA，并自动检测宿主机平台与本地 Chrome 主版本号（避免版本号长期落后或平台错配）；有头模式下留空 `user_agent`，让真实 Chrome 自带原生 UA 与 `Sec-CH-UA` 请求头保持一致。

## 4. 伪造移动端/插件的陈旧 JS 注入与 `--disable-web-security`

- **现象**：明明套用了桌面端 `1440×900` 视口和 macOS UA，风控滑块或会话踢出频率反而极高。
- **根因**：启动参数带 `--disable-web-security`，或 `add_init_script` 硬把 `navigator.maxTouchPoints` 改成 `5`、把 `navigator.plugins` 改成普通数组 `[1, 2, 3, 4, 5]`（真实 Chrome 是 `PluginArray`），形成矛盾的“桌面假触屏”指纹。
- **解法**：移除 `--disable-web-security` 与伪造的 `plugins`/`maxTouchPoints`/`chrome` 注入，只保留必要的 `Object.defineProperty(navigator, 'webdriver', {get: () => undefined})`。

## 5. 页面常驻登录 `iframe` 导致的假阴性误判

- **现象**：明明已经登录成功且页眉显示昵称，脚本却一直报「检测到登录框」并超时。
- **根因**：部分站点即使在已登录状态下，DOM 里仍常驻一个可见的第三方/PASSPORT `mini_login` iframe 占位。
- **解法**：不以登录 `iframe` 是否存在判断登录态，改为检测**页眉顶部区域是否存在可见的「登录/立即登录」按钮**，配合核心 Cookie 与账号昵称文本联合判定。

## 6. 空白页 / `chrome-error://` / JS 异常导致的假阳性误判

- **现象**：断网或页面打开到 `chrome-error://chromewebdata/` 时误判为已登录，继续跑后续流程。
- **解法**：在校验函数最前面强制做三段守卫：
  1. `url` 必须非空、非 `about:blank`、且包含目标业务域名（排除 `chrome-error://` 与登录页域名）；
  2. `page.evaluate()` 读取到的 `bodyLength` 必须达到最小阈值，抛异常直接返回 `False`；
  3. 对「页面尚未加载 / 内容为空」等瞬时状态在调用方给 1 次 `2–3s` 复核，避免网抖误杀。

## 7. 登录轮询期间周期性 `reload()` 打断二维码扫码

- **现象**：有头扫码登录还没扫完，脚本每隔几秒刷新一次页面，二维码刚扫完就刷新失效。
- **解法**：轮询期间严禁定时刷新。先检查当前 DOM 是否已登录；只有当检测到核心会话 Cookie 确实发生变更后，先等待 `2s` 让登录回调跳转和 Cookie 写入稳定并复核，若页眉仍未更新再执行**最多一次**刷新。

## 8. 掉线被服务端返回空列表掩盖，导致熔断器清零空跑

- **现象**：Cookie 已经过期几天，监控日志却每轮显示「正常结束，处理 0 个商品」，熔断器失败计数永远是 `0`。
- **根因**：接口在会话过期时仍返回 HTTP 200 JSON，只是 `ret` 带 `FAIL_SYS_SESSION_EXPIRED` 且 `resultList` 为空；解析函数未检查 `ret` 直接返回 `[]`，调度层当成正常空结果调用 `record_success()`。
- **解法**：所有业务解析函数在读取数据列表前，先统一调用状态码分类器（`auth` → 抛 `LoginRequiredError`；`risk` → 抛 `RiskControlError`；只有明确 `SUCCESS` 且列表为空才允许按 0 条正常返回）。

## 9. 把瞬时页面超时当成认证失效直接触发 24h 熔断

- **现象**：只是某次首页加载慢了 2 秒导致 `页面内容为空`，结果直接触发 `min_failures_to_pause=1` 把任务暂停 24 小时。
- **解法**：严格区分两类错误：
  - 确定性认证/配置失败（`LoginRequiredError`、缺少 Cookie、非法访问、页眉显式未登录）→ `threshold=1` 立即熔断并告警；
  - 瞬时网络/页面未就绪（`TimeoutError`、页面内容为空）→ 走常规计数阈值（如 `threshold=3`）。

## 10. 定时 `keepalive` 与主任务抢锁撞车引发误告警

- **现象**：主任务刚好在跑，到了 `08:10` 定时保活脚本启动，抢不到文件锁超时退出并发送「登录态失效」Telegram 告警。
- **解法**：保活脚本在获取文件锁超时时明确视为 `skipped: profile_busy`（主任务正在运行即说明刚刚验活刷新过），返回成功退出码 `0` 且不写失败健康状态、不发告警。

## 11. 健康状态 JSON 放进账号池目录污染多账号列表

- **现象**：把健康文件写成 `state/auth_health.json`，结果账号管理接口 `GET /api/accounts` 和账号轮换加载器 `load_state_files("state")` 把它当成了一个叫 `auth_health` 的账号。
- **解法**：健康文件放在独立子目录（如 `state/auth/health.json`），与账号池目录扫描模式（`state/*.json`）物理隔离。

## 12. `SameSite=None` 缺少 `Secure` 导致整批 Cookie 注入失败 + 跨平台锁兼容

- **现象**：从外部快照导入 Cookie 到新 Profile 时抛出 `add_cookies` 参数错误，整批全部导入失败；或在 Windows 上 `import fcntl` 直接崩溃。
- **解法**：
  - 仅在 `sameSite in ("Strict", "Lax")` 或 `(sameSite == "None" and secure is True)` 时保留 `sameSite` 字段；批量 `add_cookies` 失败时自动降级为逐条添加并统计成功条数；
  - `fcntl` 采用可选导入并在 Windows 下安全降级，目录权限 `0o700` 与导出状态文件权限 `0o600` 显式收敛。

## 13. 登录态按运行环境隔离 + 托管/云浏览器无 Cookie 桥降级

- **现象**：同一账号在云电脑/云浏览器中报会话过期或弹出风控滑块，切换到个人手机浏览器或本地桌面端却能正常通过；或者在受限的托管/云浏览器环境中无法导出 Cookie、也没有宿主机文件锁。
- **根因**：
  1. 服务端会话与风控评分强绑定运行环境（出口 IP、ASN/机房段、设备指纹、历史行为），云端与手机/本机的登录态互不等价，跨环境验活会产生误判；
  2. 托管云浏览器通常只暴露默认持久化 Profile，不支持提取 Cookie，因此无法搭建「会话 Cookie 桥」与 POSIX 文件锁。
- **解法**：
  - **同环境验活与标注**：保活必须在与定时任务**完全相同的浏览器环境**中执行，健康文件与告警文案显式注明运行环境（云端掉线 ≠ 手机端掉线），避免误导人工排查；
  - **受限环境的等价降级**：无 Cookie 桥时依赖默认 Profile 自身持久化 + 低频只读访问续期（注意确认云浏览器进程是否常驻，若空闲自动回收则强依赖 `expires=-1` 会话 Cookie 的站点需降低预期）；无文件锁时用**错峰调度 + 每日随机抖动 + 串行访问 + 单次硬超时**替代；
  - **风控站点冷却熔断**：一旦某站点被标为 `risk`（滑块/验证码），后续定时保活自动跳过该站进入冷却，等待人工介入处理后再恢复，严禁定时反复撞风控把临时滑块刷成硬封；保活流程坚持只看不点、绝不自动尝试登录。
