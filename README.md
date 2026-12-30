# WorkBuddy 每日签到 + 宠物探险（青龙面板 / GitHub Actions 通用版）

以 [`jeio258/workbuddy-checkin-qinglong`](https://github.com/jeio258/workbuddy-checkin-qinglong) 为基准整理：
**青龙面板和 GitHub Actions 共用同一套 Python 脚本、同一套 `WB_ACCESS_TOKENS` 凭证变量。**
不读取旧版 `WORKBUDDY_*`、本地 `config.json`；也不再有 `WB_ACCESS_TOKEN` 这种“单账号模式”。

## 功能

| 文件 | 功能 |
|---|---|
| `workbuddy_checkin.py` | 每日签到（`checkin-activity-status` + `daily-checkin`）；已签到幂等跳过；回传积分/套餐（`get-user-resource`） |
| `workbuddy_buddy_travel.py` | 宠物探险状态机：已归来领取 / 空闲自动派出 / 探险中等待 / 达上限跳过（可选任务） |
| `workbuddy_common.py` | 公共层：账号解析、JWT `sub`/`exp`、固定请求头、HTTP、日志、过期预警、青龙通知 |

## 一、先看变量总表

### 1. 唯一必填：`WB_ACCESS_TOKENS`

| 项目 | 说明 |
|---|---|
| 必填吗 | **是**。签到、宠物任务都只读这一个凭证变量 |
| 填什么 | 逗号分隔的账号列表；每项支持 `uid:nickname:token` / `uid:token` / 纯 `token` |
| 只签到 1 个账号 | **也填这个变量，只写一项就行**，没有单独的 `WB_ACCESS_TOKEN` 单账号模式 |
| 多个账号 | 用英文逗号追加，例如 `uidA:账号A:tokenA,uidB:账号B:tokenB` |
| 没有它会怎样 | 直接报 `❌ 未检测到 Token：请设置环境变量 WB_ACCESS_TOKENS`，退出码 2（失败） |
| 填错的常见情况 | token 是 `$wbEncrypted` 加密对象不是明文 JWT → 401；账号多了/少了逗号 → 解析失败或 token 错误 |

格式细节：
- `token` 必须是明文 JWT（`eyJ...` 开头）。它在 base64url 里不含冒号/逗号，所以按最后一个冒号切 token 是安全的。
- `uid` 可以省略：脚本会从 JWT payload 的 `sub` 自动解析。
- `nickname` 可以省略，也可以包含冒号（例如 `uid:我的:昵称:token` 也能正确解析）；只用于日志显示。
- 同一个 token 写了两次会自动去重；未写 uid 的账号自动用 JWT 的 `sub`。
- 某个账号失败不影响其他账号继续签到；最后 `成功 X / 失败 Y / 共 N`，有失败退出码就是 1。

### 2. 可选：`WB_PROXY`（网络代理，跟签到逻辑无关）

| 情况 | 具体作用 |
|---|---|
| **不填（默认）** | 所有请求从运行脚本的机器**直连**官方接口；脚本会忽略系统 `HTTP_PROXY`/`HTTPS_PROXY` 环境变量，也忽略系统代理设置，不需要任何代理软件 |
| **填了** | 所有签到/积分/宠物请求都走这个代理地址，例如 `http://127.0.0.1:7897`；用于“本机/容器不能直接访问官方接口、必须走代理才能出网”的环境 |
| 必须吗 | **不必须**。GitHub Actions 官方 ubuntu runner 能直连官方接口（本机真实直连测试也通过），所以 **GitHub Actions 里不用建 `WB_PROXY` Secret** |
| 不填但网络被墙/被限 | 请求会超时/连接失败，日志里 `异常: ...`，需要时再配代理即可 |
| 填了但代理不可用 | 所有请求走不通，同样报连接错误；把 `WB_PROXY` 删掉就恢复直连 |

→ 一句话：`WB_PROXY` 只是“网络不通时的出口”，不是账号配置，默认不用管。

### 3. 只在宠物探险任务用的可选变量（不跑宠物完全不用管）

| 变量 | 默认（不填时） | 填了会怎样 | 必须吗 |
|---|---|---|---|
| `WB_TRAVEL_LOCATION` | 取官方配置里的第一个地点 | 指定宠物探险地点：数字 id 或 code（如 `coffee`）；找不到就回退第一个 | 否 |
| `WB_TRAVEL_AUTO_DEPART` | `1`（空闲且未达上限时自动派出） | 设 `0` 则只领取已归来的奖励，不自动派出 | 否 |
| `WB_ENABLE_TRAVEL`（仅 GitHub Actions 的 Repository Variable） | 不填 = 宠物 workflow 启用 | 设 `0` = 跳过宠物 workflow；或者直接删 `.github/workflows/travel.yml` | 否 |

### 4. 已删除的变量（不再读取，别再配置）

`WB_ACCESS_TOKEN`（单账号） · `WB_USER_ID` · `WB_DOMAIN` · `QINGLONG_NOTIFY` ·
旧项目的 `WORKBUDDY_ACCESS_TOKEN` / `WORKBUDDY_UID` / `WORKBUDDY_ACCOUNT_NAME` / `WORKBUDDY_DOMAIN` / `WORKBUDDY_ENTERPRISE_ID` / `WORKBUDDY_ACCOUNTS`。
原因见下面“请求头”和“相对基准的简化”。

## 二、请求头都写死在代码里了（没有配置项）

`workbuddy_common.py` 的 `_headers()` 固定发送下面这些；**没有请求头相关的环境变量**：

| 请求头 | 写死的值 | 作用 / 怎么来的 |
|---|---|---|
| `Content-Type` | `application/json` | 请求体是 JSON（空对象 `{}` 或积分查询体） |
| `Accept` | `application/json` | 要求服务端返回 JSON |
| `User-Agent` | `CLI/2.63.2 CodeBuddy/2.63.2` | 官方 CLI 的 UA；`get-user-resource` 会校验，缺失/不一致会报 `10085 请求不合法`；不能随意改 |
| `X-Domain` | `www.codebuddy.cn` | 告诉接口按 CodeBuddy 国内站站点处理（DOMAIN 已写死，不再用 `WB_DOMAIN` 覆盖；当前账号实测该写死值可正常签到+查积分） |
| `Authorization` | `Bearer <当前账号的 token>` | 真正的登录凭证；每个账号不同，不能写死成一个值，由 `WB_ACCESS_TOKENS` 里该项 token 自动拼出来 |
| `X-User-Id` | 当前账号 JWT 的 `sub`（= uid） | 账号标识头，不是密码；每个账号不同但**不用你填**，脚本自动从 token 的 `sub` 解析（`uid:nickname:token` 里写了 uid 就用那个 uid） |

所以：**固定值全部写死；每账号的 `Authorization` 和 `X-User-Id` 自动生成。你不需要配置任何请求头。**

## 三、青龙面板用法

1. 把 3 个 `.py` 文件放到青龙的脚本目录（或订阅本仓库）。
2. 依赖：`requests`（青龙通常自带，`requirements.txt` 也声明了；没有会自动用 urllib）。
3. 青龙「环境变量」里新建 `WB_ACCESS_TOKENS`，值是逗号分隔的账号（单个账号也只填它）。
4. 任务命令：

```bash
task workbuddy_checkin.py
task workbuddy_buddy_travel.py    # 可选：宠物自动探险
```

签到 cron 可设 `0 0 * * *`；宠物任务每 1~3 小时跑一次即可。
青龙运行时会自动注入 `QLAPI`，脚本检测到它就直接调用 `QLAPI.systemNotify` 推送；本地/GitHub Actions 没 QLAPI 会自动跳过，不会报错，也不需要 `QINGLONG_NOTIFY`。

## 四、GitHub Actions 用法

去私有仓库 **Settings → Secrets and variables → Actions**：

**Repository secrets（敏感）**

| Secret | 必填 | 值 |
|---|---|---|
| `WB_ACCESS_TOKENS` | **是** | 逗号分隔账号列表（1 个账号也写一项）；当前账号的值见本地 `workbuddy-analysis\WB_ACCESS_TOKENS.txt` |
| `WB_PROXY` | 否 | 一般不用。只有 Actions/你的 runner 不能直连接口时才填 |

**Repository variables（非敏感，可选）**

| Variable | 要不要填 |
|---|---|
| `WB_CHECKIN_TIME` | 签到时间（北京时间），如 `08:30,20:30`。不填默认 `08:30,20:30`；只填一个就是每天一次；填多个即每天多次 |
| `WB_TRAVEL_LOCATION` / `WB_TRAVEL_AUTO_DEPART` | 跑宠物才可能填；不填就用默认 |
| `WB_ENABLE_TRAVEL` | 不填=宠物 workflow 启用；填 `0` 关闭 |

`WB_DOMAIN`、`WB_USER_ID`、`WB_ACCESS_TOKEN`、`QINGLONG_NOTIFY` 均已删除，**不要建**。

### 工作流

| 文件 | 运行什么 | 定时（UTC → 北京时间） |
|---|---|---|
| `.github/workflows/checkin.yml` | 先 `workbuddy_schedule.py` 判断时间，到点才跑 `workbuddy_checkin.py` | 心跳 `*/30 * * * *`（每 30 分钟）；实际执行时间由 Repository Variable `WB_CHECKIN_TIME` 决定，不填默认 `08:30,20:30` |
| `.github/workflows/travel.yml` | `python workbuddy_buddy_travel.py`（可选宠物） | `15 */2 * * *` → 每 2 小时第 15 分；默认启用，`WB_ENABLE_TRAVEL=0` 关闭 |

两个 workflow 都支持 **Actions → 对应 workflow → Run workflow** 手动触发。
流程：checkout → Python 3.11 → `pip install -r requirements.txt` → 运行脚本（输出也写进 Step Summary）。

### 定时时间变量 `WB_CHECKIN_TIME` 怎么生效

GitHub Actions 的 `on.schedule.cron` **不能读取 Variables/Secrets 或表达式**，所以 workflow 里必须保留一个固定的心跳 `*/30 * * * *`；`checkin.yml` 只是在每 30 分钟时唤醒，然后运行 `workbuddy_schedule.py`：

- 读取 Repository Variable `WB_CHECKIN_TIME`（**北京时间**、24 小时制、`HH:MM`、逗号分隔，如 `08:30,20:30`；只写一项也行）
- 当前北京时间落在某个目标时间之后的第一个 30 分钟窗口内 → 输出 `run=true`，后面的 Python 3.11 / 安装依赖 / `workbuddy_checkin.py` 才会执行
- 不填或留空 → 用默认 `08:30,20:30`
- 填错格式（如 `8点半`）→ 该次 workflow 直接报错提示，不会静默乱跑
- `workflow_dispatch` 手动触发 → **不看时间，立即执行签到**
- 实际执行可能比目标时间晚 0~29 分钟（因为要等下一次心跳），加上 GitHub 定时任务本身也可能延迟几分钟；例如填 `08:15`，下一次心跳 `08:30` 就会执行。
- 每 30 分钟一次心跳、共 48 次/天，会消耗私有仓库 Actions 免费分钟数；如果免费额度紧张，可以关闭不用的宠物 workflow，或把心跳 cron 改稀疏（同时改 `workbuddy_schedule.py` 的 `HEARTBEAT_MINUTES`）。

### 推送到你自己的私有仓库

```powershell
cd D:\admin\Downloads\workbuddy-checkin
git init -b main
git add .
git commit -m "feat: WorkBuddy unified automation for Qinglong and GitHub Actions"
git remote add origin https://github.com/<你的用户名>/<你的仓库名>.git
git push -u origin main
```

项目目录里不应出现任何 token/config 文件；`.gitignore` 已忽略 `.env`、`.token`、`*.secret`、`config.json` 等。

## 五、相对青龙基准的改动

- 新增 `workbuddy_common.py`，把青龙两份脚本里重复的账号解析、JWT、HTTP、日志、过期预警、通知合并成公共层。
- 新增 GitHub Actions 的签到 workflow、可选宠物 workflow（参考仓库只有 release.yml，没有签到 workflow）。
- 新增 `workbuddy_schedule.py`：签到时间由 Repository Variable `WB_CHECKIN_TIME` 在运行时判断（心跳 `*/30 * * * *` + 到点才执行），不在代码里写死 08:30/20:30。
- **按使用者要求继续简化**：删除 `WB_ACCESS_TOKEN` 单账号变量（单个账号也用 `WB_ACCESS_TOKENS` 一项）；删除 `WB_DOMAIN`、`WB_USER_ID`、`QINGLONG_NOTIFY`；固定请求头/域名/UA 全部写死在公共层，`Authorization`、`X-User-Id` 自动从 token 生成。
- 修复参考脚本 urllib 回退的问题：没 requests 时原 `ProxyHandler({"http": None, "https": None})` 会抛 `TypeError`；统一版无代理用 `ProxyHandler({})`。
- 修复通知：原脚本在 Actions/本地会打印 `QLAPI is not defined`；统一版检测不到 QLAPI 就静默跳过。
- 多账号 token 自动去重；GET 请求不再带 body；宠物归来时间按北京时间显示。

## 六、文件清单

```text
workbuddy_checkin.py          每日签到 + 积分/套餐回传
workbuddy_buddy_travel.py     宠物自动探险/领取（可选）
workbuddy_common.py           公共层（也包括写死的请求头）
workbuddy_schedule.py         GitHub Actions 签到时间判断（WB_CHECKIN_TIME）
requirements.txt              requests>=2.25.0
.github/workflows/checkin.yml 签到 Actions 工作流
.github/workflows/travel.yml  宠物探险 Actions 工作流（可选）
.gitignore                    忽略缓存/.env/.token/*.secret 等
README.md                     本文档
```
