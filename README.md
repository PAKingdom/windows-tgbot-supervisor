# tgbot.py — 通用 Telegram supervisor

把宿主机上**任意长跑命令**挂到 Telegram bot,远程 `/up` 启动、`/down` 停止、`/logs` 看末尾、`/follow` 流式看实时、`/config` 在线改业务/运行参数。bot 自己崩了或手动 Ctrl+C 重启,**已经在跑的子进程不会死**,bot 起来后扫 `state/*.pid` 自动 reattach。

跟具体业务项目无关 —— 把你要管的命令登记成 `tgbot_config.json` 的 preset 即可。本文里以 [examples/tgbot_config_feed.json](examples/tgbot_config_feed.json) 这种 "管 FEED 工作流" 的配置作为真实用例参考。

> 适用平台:**Windows**。子进程管理用了 `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`,Linux 上跑不了(代码也没做跨平台兼容)。

---

## 一分钟跑起来

1. **拿 bot token**:Telegram 找 `@BotFather`,`/newbot`,记下 token。
2. **拿你自己的 user id**:Telegram 找 `@userinfobot`,任意发一句话,它会回一串数字。
3. **装依赖**:
   ```
   pip install "python-telegram-bot~=21.0" "psutil~=5.9"
   ```
   (或者 `pip install -r requirements.txt`)
4. **配置**:
   ```
   copy tgbot_config.json.example tgbot_config.json
   ```
   编辑 `tgbot_config.json`,把 `bot_token` 填上、`admin_ids` 改成你的 user id。模板自带一个 `echo_test` preset 验证链路。
   - 拿现成的 "管 FEED 工作流" 配置作为参考: [examples/tgbot_config_feed.json](examples/tgbot_config_feed.json)
   - 自己加 preset:在 `scripts` 段加一段 `"<name>": {"cmd": [...]}` 即可
5. **启动**:双击仓库根的 `启动telegram bot.bat`(它用 `start "tgbot" python tgbot.py` 在新窗口里跑 bot,原 cmd 窗口立刻退,**只剩一个标题为 tgbot 的窗口**),或者控台 `python tgbot.py`。
6. **试用**:Telegram 私聊 bot,发 `/help` → `/ls`。点 ▶ 启动一个 preset。

> **关停 bot**:在 tgbot 窗口里 **Ctrl+C** 或点 **X 关窗** 都行。子进程是 DETACHED_PROCESS 起的,bot 关了它们继续在后台跑;下次启动 bot 自动 reattach。

---

## 配置文件 `tgbot_config.json`

```json
{
  "bot_token": "123456:abcdef...",
  "admin_ids": [123456789],
  "stop_timeout_sec": 5,
  "log_dir": "logs",
  "state_dir": "state",
  "app_config": {
    "path": "config.json",
    "label": "业务配置"
  },
  "scripts": {
    "my_long_running": {
      "cmd": ["python", "worker.py", "--watch", "--interval", "{interval}"],
      "vars": {"interval": 600},
      "var_notes": {"interval": "轮询间隔(秒)"},
      "cwd": ".",
      "description": "持续轮询的业务进程"
    },
    "oneshot_task": {
      "cmd": ["python", "pull_data.py", "--count", "{count}"],
      "vars": {"count": 100},
      "cwd": ".",
      "oneshot": true,
      "description": "拉一次就退,跑完自动清理 pid"
    }
  }
}
```

> 真实的多 preset 案例:[examples/tgbot_config_feed.json](examples/tgbot_config_feed.json)(管 `feed_check.py` / `feed_seed.py` / `feed_pull.py`)。

| 字段 | 必填 | 说明 |
|---|---|---|
| `bot_token` | 是* | BotFather 给的。`*` 也可以留空,改用环境变量 `TGBOT_TOKEN`(环境变量优先级更高,适合不想把 token 写文件里的场景) |
| `admin_ids` | 是 | 允许操作 bot 的 Telegram user id 列表。**不在名单里的消息一律静默丢**,bot 不会回任何东西 |
| `stop_timeout_sec` | 否 | 默认 5。`/down` 调 TerminateProcess 后等多久兜底再 kill。子进程是 detached、收不到 ctrl events,这个 timeout 实际只是 TerminateProcess 生效的安全 buffer |
| `log_dir` | 否 | 默认 `logs`(相对 tgbot.py 所在目录) |
| `state_dir` | 否 | 默认 `state`。每个 preset 的 pid 文件存这儿 |
| `follow_max_seconds` | 否 | 默认 60。`/follow <name>` 不带秒数参数时的默认观察时长 |
| `follow_interval_sec` | 否 | 默认 3。`/follow` 每多少秒读 log + 编辑消息一次。低于 1 会被 Telegram 频繁罚 429 |
| `sensitive_keys` | 否 | `/config` 时哪些字段名(case-insensitive 子串)只显示"已配置"。缺省 `["key","token","secret","password"]`,写了就完全覆盖。空数组 `[]` 表示"不隐藏任何字段" |
| `app_config` | 否 | 可选业务配置 `{path, label}`,声明后 `/config <无点号 key>` 能改这个 JSON 文件的顶层字段。不写则 `/config` 只能改 preset vars |
| `log_max_bytes` | 否 | 默认 `52428800` (50MB)。后台 task 周期扫所有 `.log`,超此尺寸触发 `log_rotate_action`。设 `0` 关掉监控 |
| `log_rotate_action` | 否 | 默认 `"warn"`。`"warn"` 只给第一个 admin 发通知 + cooldown 1h;`"cycle"` 自动 `/cycle` 那个 preset (重启时旧 log → .prev,新 log 起干净) —— **会打断子进程**,只对接受重启的脚本用 |
| `log_check_interval_sec` | 否 | 默认 60。多久扫一次所有 `.log`。设 `0` 关掉监控 |
| `scripts.<name>.cmd` | 是 | 完整命令行,**数组**形式(不要写 `"python worker.py --watch"` 这种字符串,会被当成单个文件名) |
| `scripts.<name>.vars` | 否 | 模板替换 `{key}` 用的初始值。`/config <preset>.<key> <值>` 在线改 |
| `scripts.<name>.var_notes` | 否 | 给每个 var 配人类可读说明,`/config` 一览时展示 |
| `scripts.<name>.cwd` | 否 | 工作目录,默认 `.` |
| `scripts.<name>.description` | 否 | 给 `/ls` 看的描述,不影响行为 |
| `scripts.<name>.oneshot` | 否 | 默认 `false`。`true` 表示一次性脚本:跑完自动清理 pid 文件、给第一个 admin 发"已完成 returncode=X"通知 |

> **安全注意**:bot 只能跑 `scripts.*` 里登记好的 preset,**不**支持 `/exec` 之类的任意命令。要加新脚本就改配置文件然后重启 bot。

要往 git 里提交?把 `tgbot_config.json`、`state/`、`logs/` 加进 `.gitignore`。

---

## 命令

| 命令 | 行为 |
|---|---|
| `/ls` | **一条**消息列出所有 preset + 状态(🟢 pid / ⚪ 未运行),每 preset 配 1 行状态 header(no-op,仅作分组)+ 1 行 5 个 action 按钮:▶ 启动 / ⏹ 停止 / 🔄 重启 / 📜 日志 / 📡 follow。1 次 API 调用,不撞 Telegram 速率限。约 16 个 preset 以内不会触及按钮 100 上限 |
| `/ps` | 列出**正在跑的进程**(等宽表格):name、pid、运行时长、CPU%、RSS。空时回"无运行进程" |
| `/up <name>` | 启动 preset。已在跑则拒绝。启动 `post_up_delay_sec`(默认 3s)后回 pid + 日志末尾 10 行(看是否秒崩) |
| `/down <name>` | 停止 (TerminateProcess)。子进程 detached 收不到 ctrl events,直接硬退,等 `stop_timeout_sec` 兜底 |
| `/cycle <name>` | 重启 = down + up |
| `/logs <name> [n]` | tail 末尾 n 行(默认 30,最多 200) |
| `/follow <name> [seconds]` | **流式 tail**(伪流): 3 秒一刷,默认 60 秒后自动停;同条消息反复 editMessageText,详见下方 |
| `/unfollow <name>` | 立即停止 follow |
| `/config` | 在线查/改业务 app_config(可选)+ tgbot preset vars,详见下方 |
| `/help` | 命令说明 |
| `/start` | Telegram 客户端的默认入口命令,**且支持 deep link 路由**(`t.me/<bot>?start=up-checker` 一键直跳,详见下方"深链") |

按钮的回调走同一套逻辑,等同手打命令。

---

## `/follow` 流式 tail 日志

Telegram bot **没有真正的流式 API**。我们用的是"伪流":每 N 秒读 `logs/<name>.log` 末尾 30 行,把**同一条消息**编辑一遍。客户端看到内容在动,体感像流。这是行业惯用模式。

### 用法

```
/follow <name>                    用配置默认时长 + 默认间隔
/follow <name> <seconds>          覆盖时长 (1 ~ 任意, 实操建议 < 600)
/unfollow <name>                  立即停止当前 follow
```

### 配置默认

```json
"follow_max_seconds": 60,     // 不传秒数时的默认观察时长
"follow_interval_sec": 3      // 多少秒刷一次
```

### 速率与容错(代码里已经做了的事)

- **内容没变 → 跳过 editMessageText**:省请求,也避免触发"message is not modified"的 400
- **`RetryAfter` 自动 sleep**:Telegram 罚 429 时按返回的 `retry_after` 秒数等待再继续,**不会**崩
- **撑爆 4096 字符 → 发新消息接力**:旧消息留在聊天记录里,新消息接着 edit。`follow_interval_sec=3` + 30 行 tail 实际撞不到这个
- **超时收尾消息**:超时/取消时把消息末尾改成"follow 已超时结束 / 已手动停止" + 当前 tail,让你知道流停了

### 并发约束

- 同一 `(chat, preset)` **同时只允许一个** follow。再 `/follow` 会拒绝,需先 `/unfollow`
- 不同 preset 可以同时 follow(`/follow checker` + `/follow uploader` 并存)
- **bot 重启 → 所有 follow 中断**(任务在内存里,不持久化)。重启后从新发 `/follow`

### 速率限制 + 风险 (Telegram 视角)

| 维度 | 软限 | 触发后 |
|---|---|---|
| 单聊 sendMessage / editMessageText | **~1 Hz** | 429 + `retry_after`,我们 sleep |
| 单 bot 全聊天合计 | ~30 Hz | 同上 |

我们的 `/follow` 3 秒一刷,**远低于 1Hz 软限**。

**封号风险:零**。Telegram 对超速的处理是 throttle 不是 ban,而且我们这种"自己跟自己 admin 私聊播报"对风控来说是完全正常的流量。实操上要主动做错的事(把 bot 拉进群、大幅缩 interval、token 泄露被别人滥用)才可能踩雷,正常使用不会。

如果想更保守一点,把 `follow_interval_sec` 调到 5 或 10,任何风险都基本归零。

---

## 深链 (deep link) —— 一点直跳命令

Telegram 的 `t.me/<bot>?start=<参数>` 链接行为:
- **没 /start 过** bot → 打开 bot 聊天 + 显示 START 按钮,要点一下
- **已 /start 过** bot → 打开 bot 聊天 + **自动发送** `/start <参数>`

我们的 `/start` handler 把参数路由到对应命令,等同于你手打那条命令。

### 参数格式

| 参数 | 触发的命令 |
|---|---|
| `ls` | `/ls` |
| `ps` | `/ps` |
| `config` | `/config`(一览) |
| `help` | `/help` |
| `up-<name>` | `/up <name>` |
| `down-<name>` | `/down <name>` |
| `cycle-<name>` | `/cycle <name>` |
| `logs-<name>` | `/logs <name>` |
| `follow-<name>` | `/follow <name>` |
| `unfollow-<name>` | `/unfollow <name>` |

**用 `-` 分隔动词和 preset 名**(不能用 `_` 或 `.`,因为 preset 名常含 `_`,如 `feed_pull5_any`)。Telegram 规定 start 参数只能含 `[A-Za-z0-9_-]`,最长 64 字符。

### 例子

bot username 假设是 `@my_supervisor_bot`:

```
https://t.me/my_supervisor_bot?start=ls
https://t.me/my_supervisor_bot?start=up-checker
https://t.me/my_supervisor_bot?start=cycle-uploader
https://t.me/my_supervisor_bot?start=follow-checker
https://t.me/my_supervisor_bot?start=up-feed_pull5_any
```

### 实操放哪里

- 手机:浏览器打开 URL → 长按 → **Add to Home Screen** → 桌面图标一点直跳
- Telegram **Saved Messages** 里发一条文本就是这些 URL,点 = 跳转 + 自动发命令
- 任何聊天里发 URL(给自己 / 给共管的朋友 / 群):点 = 跳转
- 收藏夹 / 浏览器书签:同理

### 限制

- 参数大小写敏感:`up-checker` 能识别,`UP-checker` 不行
- Telegram 客户端有时候**第一次**仍要点一下 START(没办法,Telegram 规则)
- 未识别的参数 → bot 回复"未识别的深链参数: xxx" + 默认显示 /ls

---

## `/config` 在线编辑

两种字段在一个命令里:

| 字段类型 | 命令例 | 改的是 |
|---|---|---|
| **业务 app_config** | `/config feed_keyword news` | `app_config.path` 指向的 JSON 顶层字段 (需先在 tgbot_config.json 声明 app_config) |
| **preset 运行参数** | `/config uploader.threshold 30` | `tgbot_config.json` 的 `scripts.<name>.vars` |

key 含点号 → 当 preset.var,无点号 → 当 `config.json` 字段。

### 用法

```
/config                          一览所有字段 + preset vars
/config <key>                    查
/config <key> <value>            改 (value 可含空格,后续 args 全部 join)
```

### 敏感字段保护

字段名含 `key` / `token` / `secret` / `password`(大小写不敏感)的视为敏感,**只显示"已配置"**,不打印明文。

- `/config management_key` → `management_key: 已配置 (敏感字段不显示明文)`
- `/config management_key new-secret-xxx` → 改成功,但回复也不会回显新值
- 这两个分支都不会在 Telegram 聊天历史里留下明文 token

### preset vars 模板机制

`tgbot_config.json` 里 cmd 可以用 `{key}` 占位,vars 段提供默认值,spawn 时实时替换:

```json
"my_long_running": {
  "cmd": ["python", "worker.py", "--watch",
          "--threshold", "{threshold}",
          "--interval", "{interval}"],
  "vars": {"threshold": 50, "interval": 300}
}
```

`/config my_long_running.threshold 30` → 改 vars + 落盘 + 同步内存 → 下次 `/cycle my_long_running` 时 spawn 用新值。

**只能改在 vars 里声明过的 key**,改不存在的 key 会被拒绝(防止 cmd 模板里没有的 `{key}` 留个空占位)。

### var_notes 给 var 加备注

vars 是机器可读的键值对,但用户记不住 `interval` 到底是测活间隔还是补号间隔。可选的 `var_notes` 字段给每个 var 配文字说明:

```json
"checker": {
  "cmd": [..., "--interval", "{interval}", ...],
  "vars": {"interval": 600},
  "var_notes": {"interval": "测活轮询间隔(秒) 300=5分钟 600=10分钟"}
}
```

`/config` 一览渲染:
```
tgbot preset vars
  checker
    interval: 600  — 测活轮询间隔(秒) 300=5分钟 600=10分钟
```

`/config checker.interval` 单查也带 note(斜体一行)。完全可选,不写就显示 `key: value` 不带说明,跟之前一样。

### 改完要 cycle

`config.json` 和 `vars` 都不是热重载:

- 业务 `app_config` 是被管理的子脚本在自己启动时读一次
- `vars` 是 tgbot 在 spawn 时展开一次

所以 `/config set` 后 bot 会在回复里附 🔄 cycle 按钮,你点一下对应 preset 才会用新值。

### 安全注意

`/config set` 写文件用 `tmp + os.replace` 原子换名,半途崩溃也不会留半截 JSON。即便如此,**改完先 `/config <key>` 复查一下**比直接 cycle 更稳。

`tgbot_config.json` 写回时不会落盘 `bot_token` 的运行时值 —— 如果你用 `TGBOT_TOKEN` 环境变量启动,env 里的 token 不会污染文件(文件里 bot_token 原值或 "" 保持)。

---

## 关键行为

### 1. 子进程跨 bot 生命周期活

bot 启动子进程时:
- 用 `subprocess.Popen` + `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`
  - DETACHED_PROCESS = 让子进程脱离 bot 控台,X 关窗不会带死它
  - CREATE_NEW_PROCESS_GROUP = 冗余双保险(detached 已经断了控台关联)
- 子进程的 stdout/stderr 直接给文件句柄(`logs/<name>.log`,二进制 append)
- 写一份 `state/<name>.pid`(原子 `tmp + os.replace`)

bot 退出后,子进程仍持有日志文件句柄、继续写入,跟 bot 没关系。

bot 再次启动时:
1. 扫 `state/*.pid`
2. 对每个 pid `psutil.Process(pid)` 验存活
3. **校验 cmdline 前两段**(`python script.py`)与 pid 文件里记录的对得上 —— 防止 pid 被 OS 复用后误认成别的进程
4. 通过的标记为"已接管",`/ps` 能看到
5. 不通过的 pid 文件直接删掉
6. 给第一个 `admin_id` 发一条"tgbot 已上线,接管: ..." 心跳

### 2. `oneshot: true`

适合"跑一次就完事"的脚本(批处理、数据拉取、备份等)。和普通 preset 区别:
- 启动时挂一个后台 watcher,等子进程 returncode
- 退出后自动 `clear_state()`,并给第一个 admin 推送一条"已完成 returncode=X + 日志末尾 10 行"
- `/ps` 跑完后不再列出来

bot 重启时如果 oneshot 还在跑(可能跑半小时那种),`scan_managed` 也会把它接管 + 重新挂 watcher。

### 3. 日志切换

每次 `/up` 启动,如果 `logs/<name>.log` 已存在,旧的改名 `logs/<name>.log.prev`(单份备份),新启动写到新的 `.log`。没做按大小自动切片 —— 子进程是任意 Python 脚本,要 size-based rotation 得自起 pipe + reader 线程,跟需求不匹配。

### 4. stop 的语义注意

代码用 `TerminateProcess` 硬退(`psutil.terminate()` 在 Windows 上就是这个 API)。**不**走任何 graceful 路径,因为:

- 子进程用 `DETACHED_PROCESS` 启动,**没有控台**,`GenerateConsoleCtrlEvent` 触达不了,CTRL_BREAK / CTRL_C 都送不进去
- 这个设计是必须的 —— 详见下方"子进程脱离 bot 控台"
- 适合管理本来就是纯轮询 + HTTP、无本地状态的脚本,硬退不留半成品

被 `/down` 的进程在日志里会直接停笔,**不**会打"[退出] 用户终止轮询",这是预期行为。

### 5. 子进程脱离 bot 控台 (DETACHED_PROCESS)

子进程用 `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP` 两个 flag 起,完全脱离 bot 的控台。这是为了规避两类典型杀伤场景:

| 用户操作 | 没有 DETACHED 的话 | 现在 |
|---|---|---|
| 控台里 Ctrl+C 杀 bot | child 会收到 CTRL_C_EVENT(同控台)→ 死 | child 无控台 → 不受影响 ✓ |
| 点 bot 控台右上角 X 关窗 | child 会收到 CTRL_CLOSE_EVENT → 5 秒内强杀 | child 无控台 → 不受影响 ✓ |
| 任务管理器结束 bot 的 python.exe | bot 死,child 跟 bot 没父子绑定 → 不影响 | child 不受影响 ✓ |

代价:`/down` 没有 graceful 路径,但前面说过,对这些脚本不重要。

### 6. 子进程编码

`subprocess.Popen` 传了 `env={**os.environ, "PYTHONIOENCODING": "utf-8"}`,强制子进程 Python stdout/stderr 用 utf-8 写日志。否则在中文 Windows 上 Python 默认按 cp936 写,`/logs` 读 utf-8 会出一堆替换字符。

如果你的 preset 不是 Python 程序(比如调 .exe),这个环境变量对它没影响,日志里出现 mojibake 是正常的 —— 暂不处理。

---

## 文件布局

```
仓库根/
├── tgbot.py                       ← 主程序
├── tgbot_config.json              ← 你的配置 (gitignore)
├── tgbot_config.json.example      ← 模板
├── 启动telegram bot.bat            ← 双击启动
├── requirements.txt
├── logs/                          ← 子进程日志,每 preset 一个 .log + .prev (gitignore)
│   ├── my_long_running.log
│   ├── my_long_running.log.prev
│   └── oneshot_task.log
└── state/                         ← pid + 启动元信息 (gitignore)
    ├── my_long_running.pid
    └── oneshot_task.pid
```

`state/<name>.pid` 是 JSON,大概长这样:

```json
{
  "name": "my_long_running",
  "pid": 12345,
  "started_at": "2026-05-26T10:00:00Z",
  "cmd": ["python", "worker.py", "--watch", "--interval", "600"],
  "cwd": "G:\\projects\\your_app",
  "log": "G:\\projects\\your_app\\logs\\my_long_running.log",
  "oneshot": false
}
```

手动改这个文件不安全(原子写换名才合理),要改状态请用 bot 命令。

---

## 排错

**bot 启动报"未配置 bot_token"**
- 检查 `tgbot_config.json.bot_token` 是不是空字符串,或者 `TGBOT_TOKEN` 环境变量没设

**我私聊 bot,bot 不理我**
- 99% 是 `admin_ids` 配错。bot 默认对名单外的 user id **完全沉默**(连"无权限"都不会回,防 ID 被探测)
- 检查办法:在 bot 控台找 `MessageHandler did not handle update` 或者 `filter ... dropped` 这类 log(`logging.basicConfig(level=DEBUG)` 看得更清楚)
- 也可能是 token 错了,在 BotFather 重新发一次或 `/revoke` + `/newbot`

**`/up xxx` 立刻 `已停止`**
- 说明子进程秒崩了。`/logs xxx 50` 看末尾,通常是 import error、配置文件缺字段、命令行参数拼错

**`/up checker` 报"启动失败: [WinError 2] 系统找不到指定的文件"**
- `cmd` 里的 `"python"` 在 PATH 里找不到。改成绝对路径:`["C:\\Users\\xxx\\AppData\\Local\\Programs\\Python\\Python313\\python.exe", ...]`

**bot 重启后,本来在跑的进程在 `/ps` 里没了**
- `scan_managed` 校验失败。把 `state/<name>.pid` 里的 `cmd` 头两段(`python` + 脚本名)与 `psutil.Process(pid).cmdline()` 输出比一比,看哪儿对不上
- 常见原因:`tgbot_config.json` 里 `cmd` 改过(比如换了 python 绝对路径),pid 文件里记的还是旧的

**多个 bot 实例同时跑?**
- 不要这样。两个 bot 同时长轮询同一个 token,Telegram 会一会儿给这个一会儿给那个;两边的 supervisor 还会抢同一份 `state/*.pid`,场面会很乱
- 实在要并行,起两个 BotFather token + 两份配置 + 两份 `state_dir/log_dir`

---

## 改 / 扩

加新 preset:

```json
"my_script": {
  "cmd": ["python", "tools/foo.py", "--bar", "42"],
  "cwd": ".",
  "description": "我的新脚本"
}
```

改完保存,Ctrl+C 退掉 bot,再启动一次。bot 重启不会动正在跑的进程。

不想用 Python?也行,`cmd` 是任意可执行:

```json
"backup": {
  "cmd": ["powershell", "-NoProfile", "-File", "scripts/backup.ps1"],
  "cwd": "."
}
```

只要它是个能 fork 出来的 console 程序就行(GUI 程序也行,只是没 stdout 可看)。
