# Browser Session Keepalive

一套用于**浏览器自动化登录态持久化、后台保活、防风控与掉线即时熔断告警**的 Agent Skill 与工程模式库。

总结自长期无人值守站点监控（Playwright Persistent Chrome）与纯 HTTP API 客户端后台续期（Camoufox）的生产实践，解决静态导出 `storage_state.json` 在 24 小时会话轮换窗口频繁掉线、会话 Cookie（`expires=-1`）关闭丢失、掉线误判成「0 条正常结果」静默空跑等典型问题。

## 四层架构

```mermaid
flowchart TB
    L1["1. 持久化载体层<br/>独立 user_data_dir (0700) + fcntl 文件锁 + 会话 Cookie 桥接 (0600)"]
    L2["2. 校验与熔断层<br/>域名/Cookie/页眉多信号验活 + API 状态码分类 + 分级熔断 (auth=1, transient>=3)"]
    L3["3. 后台保活层<br/>launchd/cron 低频访问低风控页 + 锁忙跳过 (profile_busy) + 隔离健康文件 + 告警"]
    L4["4. 指纹与调度卫生层<br/>移除伪造移动端注入 + 仅无头覆写桌面 UA + Cron Jitter + 夜间静默"]
    L1 --> L2 --> L3 --> L4
```

## 快速安装

### 方式 1：使用 `skills` CLI

```bash
npx skills add seva324/browser-session-keepalive
```

### 方式 2：本地克隆并软链到 Agent Skills 目录

```bash
git clone https://github.com/seva324/browser-session-keepalive.git ~/browser-session-keepalive
mkdir -p ~/.agents/skills ~/.claude/skills
ln -s ~/browser-session-keepalive ~/.agents/skills/browser-session-keepalive
ln -s ../../.agents/skills/browser-session-keepalive ~/.claude/skills/browser-session-keepalive
```

## 仓库结构

```text
browser-session-keepalive/
├── SKILL.md                                     # Agent Skill 主指令（工作流、引擎选型、检查表）
├── README.md
├── LICENSE
├── .gitignore
└── references/
    ├── pitfalls-and-patterns.md                 # 13 个真实生产踩坑与对照模式
    └── templates/
        ├── session_auth.py                      # 可复用 Playwright 持久化 Profile / 锁 / 保活模板
        └── keepalive.plist.example              # macOS launchd 与 Linux cron/systemd 模板
```

详细操作规范请直接阅读 [`SKILL.md`](./SKILL.md)。
