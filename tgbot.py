#!/usr/bin/env python3
"""
通用 Telegram supervisor: 用 Telegram bot 控制 Windows 宿主机上的任意长跑 Python /
shell 命令 —— 启停、看状态、看日志、在线改配置。跟具体业务无关,把你要管的命令
登记成 preset 即可。

依赖:
  pip install "python-telegram-bot~=21.0" "psutil~=5.9"

配置:
  cp tgbot_config.json.example tgbot_config.json
  填 bot_token, admin_ids, scripts;或用环境变量 TGBOT_TOKEN 覆盖 bot_token

启动:
  python tgbot.py

命令:
  /ls               列出所有 preset + 状态 + 操作按钮
  /ps               列出当前正在跑的进程
  /up <name>        启动
  /down <name>      停止 (TerminateProcess)
  /cycle <name>     重启
  /logs <name> [n]  末尾 n 行日志 (默认 30, 最多 200)
  /follow <name> [seconds]  流式 tail,3 秒一刷,默认 60 秒后自动停
  /unfollow <name>  立即停止 follow
  /config           在线查/改业务 app_config (可选) + preset vars
  /help

子进程跨 bot 生命周期活: bot 重启后扫 state/*.pid 自动 reattach (cmdline 校验防 pid 复用)。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections import deque
from datetime import datetime, timezone
from html import escape as html_escape
from pathlib import Path

try:
    import psutil
except ImportError:
    print("[错误] 缺少 psutil。pip install psutil")
    sys.exit(1)

try:
    from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
    from telegram.ext import (
        Application, ApplicationBuilder, CommandHandler, CallbackQueryHandler,
        ContextTypes, filters,
    )
    from telegram.error import RetryAfter, BadRequest
except ImportError:
    print('[错误] 缺少 python-telegram-bot。pip install "python-telegram-bot~=21.0"')
    sys.exit(1)


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "tgbot_config.json"

# sensitive_keys 缺省值: 字段名 (case-insensitive) 含这些子串即视为敏感。
# tgbot_config.json 里写了 "sensitive_keys" 就完全覆盖此默认。
_DEFAULT_SENSITIVE_KEYS = ["key", "token", "secret", "password"]

# Windows-only Popen flags. tgbot.py 设计目标就是 Windows 宿主机。
# DETACHED_PROCESS: 让子进程脱离 bot 控台 ——
#   - bot 控台 Ctrl+C 不波及子进程
#   - 关键: 用户点 bot 控台 X 关窗时,CTRL_CLOSE_EVENT 不会传给子进程
#   - 代价: 子进程没有控台,GenerateConsoleCtrlEvent 没法触达 → stop 只能用 TerminateProcess
#     (对 feed_check/feed_seed 这种无本地状态的纯轮询脚本完全够用)
# CREATE_NEW_PROCESS_GROUP: 双保险,确保子进程独立进程组
DETACHED_PROCESS         = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

log = logging.getLogger("tgbot")


# ====================== Config ======================

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        print(f"[错误] 找不到配置: {CONFIG_PATH}")
        print("  复制 tgbot_config.json.example -> tgbot_config.json 并填写")
        sys.exit(1)
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        cfg = json.load(f)

    token = os.environ.get("TGBOT_TOKEN") or cfg.get("bot_token")
    if not token:
        print("[错误] 未配置 bot_token (config.bot_token 或 TGBOT_TOKEN 环境变量)")
        sys.exit(1)
    cfg["bot_token"] = token

    if not cfg.get("admin_ids"):
        print("[错误] admin_ids 不能为空,否则没人能操作")
        sys.exit(1)

    cfg.setdefault("stop_timeout_sec", 5)
    cfg.setdefault("log_dir", "logs")
    cfg.setdefault("state_dir", "state")
    cfg.setdefault("scripts", {})
    # /up & /cycle 启动后等几秒再读 log 末尾贴回复 (子进程刚起还没写日志会显示"日志为空")
    cfg.setdefault("post_up_delay_sec", 3)
    # /follow 默认参数
    cfg.setdefault("follow_max_seconds", 60)     # 默认观察时长,/follow <name> [seconds] 可覆盖
    cfg.setdefault("follow_interval_sec", 3)     # 每多少秒读一次 log 并 edit message
    # 日志尺寸监控 (后台 task)
    cfg.setdefault("log_max_bytes", 50 * 1024 * 1024)   # 单 .log 文件超此尺寸触发动作。0 = 关
    cfg.setdefault("log_rotate_action", "warn")         # "warn" 只通知 / "cycle" 自动重启 preset (重启会触发 .prev 备份)
    cfg.setdefault("log_check_interval_sec", 60)        # 多久扫一次所有 .log

    cfg["log_dir"]   = str((ROOT / cfg["log_dir"]).resolve())
    cfg["state_dir"] = str((ROOT / cfg["state_dir"]).resolve())
    Path(cfg["log_dir"]).mkdir(parents=True, exist_ok=True)
    Path(cfg["state_dir"]).mkdir(parents=True, exist_ok=True)

    # sensitive_keys: 缺省 ["key","token","secret","password"];config 写了就完全覆盖。
    # 空列表 [] 表示"不隐藏任何字段"。子串匹配 case-insensitive。
    sk = cfg.get("sensitive_keys")
    if sk is None:
        sk = list(_DEFAULT_SENSITIVE_KEYS)
    if not isinstance(sk, list) or not all(isinstance(s, str) for s in sk):
        print("[错误] sensitive_keys 必须是字符串数组")
        sys.exit(1)
    if sk:
        cfg["_sensitive_re"] = re.compile(
            "|".join(re.escape(s) for s in sk), re.IGNORECASE
        )
    else:
        cfg["_sensitive_re"] = None  # 不隐藏任何字段

    # app_config (可选): 业务侧 JSON 配置文件,可被 /config 在线编辑。
    # 写了就支持 /config <无点号key> 改顶层字段;没写就只能 /config <preset>.<var>。
    # 这是为了让 tgbot 不绑死任何具体业务项目 —— 通用 supervisor 是它本职。
    app_cfg = cfg.get("app_config")
    if app_cfg is None:
        cfg["_app_config_path"] = None
        cfg["_app_config_label"] = None
    elif isinstance(app_cfg, dict) and app_cfg.get("path"):
        cfg["_app_config_path"] = (ROOT / str(app_cfg["path"])).resolve()
        cfg["_app_config_label"] = str(app_cfg.get("label") or "app config")
    else:
        print('[错误] app_config 必须是 {"path": "...", "label": "..."} 结构')
        sys.exit(1)
    return cfg


# ====================== Config edit helpers (/config 用) ======================

def _is_sensitive(cfg: dict, key: str) -> bool:
    """根据 cfg['_sensitive_re'] 判定是否敏感。规则来自 tgbot_config.json 的 sensitive_keys。"""
    rex = cfg.get("_sensitive_re")
    if rex is None:
        return False
    return bool(rex.search(key or ""))


def _coerce(current_val, raw: str):
    """按 current_val 的类型把 raw 转回对应类型;当前不存在或为 None 时尝试 json 字面量解析。"""
    if current_val is None:
        try:
            return json.loads(raw)
        except Exception:
            return raw
    t = type(current_val)
    if t is bool:
        s = raw.strip().lower()
        if s in ("true", "1", "yes", "y", "on"):
            return True
        if s in ("false", "0", "no", "n", "off"):
            return False
        raise ValueError(f"bool 字段需要 true/false,收到: {raw}")
    if t is int:
        return int(raw)
    if t is float:
        return float(raw)
    if t in (list, dict):
        return json.loads(raw)
    return raw  # str


def _atomic_write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _expand_vars(cmd: list, vars_: dict) -> list:
    """cmd 每个元素里的 {key} 用 vars_[key] 替换。未匹配的 {key} 保持原样 (启动会暴露问题)。"""
    if not vars_:
        return list(cmd)
    out = []
    for arg in cmd:
        s = str(arg)
        for k, v in vars_.items():
            s = s.replace("{" + k + "}", str(v))
        out.append(s)
    return out


def load_app_config(cfg: dict) -> dict:
    """读取业务侧 JSON 配置文件;未配置 app_config 或文件不存在均返回 {}。"""
    p = cfg.get("_app_config_path")
    if not p or not p.exists():
        return {}
    with p.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_app_config_field(cfg: dict, key: str, new_value) -> None:
    """改业务配置文件的一个顶层字段。未配置 app_config 时抛 RuntimeError。"""
    p = cfg.get("_app_config_path")
    if not p:
        raise RuntimeError("未配置 app_config,无法编辑业务配置文件")
    data = load_app_config(cfg)
    data[key] = new_value
    _atomic_write_json(p, data)


def save_tgbot_var(cfg: dict, preset: str, key: str, new_value) -> None:
    """把 scripts[preset].vars[key] 持久化到 tgbot_config.json 并同步内存 cfg。

    读盘改写,不动 bot_token 等其他字段 —— 避免 env var 注入的 token 反向落盘。
    """
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(CONFIG_PATH)
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        on_disk = json.load(f)
    scripts = on_disk.setdefault("scripts", {})
    if preset not in scripts:
        raise KeyError(f"preset 不存在: {preset}")
    vars_ = scripts[preset].setdefault("vars", {})
    if key not in vars_:
        raise KeyError(f"{preset} 的 vars 里没有键 {key} (cmd 模板里要先用 {{{key}}} 占位)")
    vars_[key] = new_value
    _atomic_write_json(CONFIG_PATH, on_disk)
    cfg["scripts"][preset].setdefault("vars", {})[key] = new_value


# ====================== State ======================

def state_path(cfg: dict, name: str) -> Path:
    return Path(cfg["state_dir"]) / f"{name}.pid"


def log_path(cfg: dict, name: str) -> Path:
    return Path(cfg["log_dir"]) / f"{name}.log"


def write_state(cfg: dict, name: str, pid: int, cmd: list, cwd: str, oneshot: bool) -> dict:
    p = state_path(cfg, name)
    tmp = p.with_suffix(".pid.tmp")
    data = {
        "name": name,
        "pid": pid,
        "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cmd": cmd,
        "cwd": cwd,
        "log": str(log_path(cfg, name)),
        "oneshot": bool(oneshot),
    }
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)
    return data


def read_state(cfg: dict, name: str) -> dict | None:
    p = state_path(cfg, name)
    if not p.exists():
        return None
    try:
        with p.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def clear_state(cfg: dict, name: str) -> None:
    try:
        state_path(cfg, name).unlink()
    except FileNotFoundError:
        pass


# ====================== Process ======================

def _basename_eq(a: str, b: str) -> bool:
    """python 与 python.exe / 绝对路径 与 相对路径 都视为同一个。"""
    return Path(a).name.lower() == Path(b).name.lower()


def is_alive_with_cmd(info: dict | None) -> bool:
    """活着且 cmdline 匹配 (防 pid 复用误认成别的进程)"""
    if not info or "pid" not in info:
        return False
    try:
        proc = psutil.Process(info["pid"])
        cur = proc.cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False
    expected = list(info.get("cmd") or [])
    if len(cur) < 2 or len(expected) < 2:
        return False
    # 前两段匹配: python script.py
    return _basename_eq(cur[0], expected[0]) and _basename_eq(cur[1], expected[1])


def _alive(pid: int) -> bool:
    try:
        psutil.Process(pid)
        return True
    except psutil.NoSuchProcess:
        return False


def scan_managed(cfg: dict) -> dict[str, dict]:
    """bot 启动时扫 state/*.pid,做 reattach + 清理 stale。返回 {name: info}"""
    managed: dict[str, dict] = {}
    for sf in sorted(Path(cfg["state_dir"]).glob("*.pid")):
        try:
            with sf.open("r", encoding="utf-8") as f:
                info = json.load(f)
        except Exception:
            sf.unlink()
            continue
        name = info.get("name") or sf.stem
        if is_alive_with_cmd(info):
            managed[name] = info
        else:
            sf.unlink()
    return managed


def spawn(cfg: dict, name: str) -> tuple[bool, str]:
    """启动 preset。返回 (ok, msg)"""
    if name not in cfg["scripts"]:
        return False, f"未知 preset: {name}"
    info = read_state(cfg, name)
    if is_alive_with_cmd(info):
        return False, f"已在运行: pid={info['pid']}"
    if info:
        clear_state(cfg, name)

    spec = cfg["scripts"][name]
    cmd = list(spec.get("cmd") or [])
    if not cmd:
        return False, f"preset {name} 没有 cmd 字段"
    cmd = _expand_vars(cmd, spec.get("vars") or {})
    cwd = str((ROOT / (spec.get("cwd") or ".")).resolve())
    oneshot = bool(spec.get("oneshot", False))

    lp = log_path(cfg, name)
    if lp.exists():
        try:
            os.replace(lp, str(lp) + ".prev")
        except OSError as e:
            log.warning("rotate log failed: %s", e)

    # 强制子进程 Python stdout/stderr 用 utf-8,避免 Windows 默认 cp936 写入导致
    # 日志读 utf-8 时出现 mojibake / 替换字符。
    child_env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    log_fh = open(lp, "ab", buffering=0)
    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=child_env,
            stdout=log_fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
    except Exception as e:
        log_fh.close()
        return False, f"启动失败: {e}"
    log_fh.close()  # 子进程已继承一份独立 handle

    write_state(cfg, name, proc.pid, cmd, cwd, oneshot)
    return True, f"已启动 {name} pid={proc.pid}"


async def stop(cfg: dict, name: str) -> tuple[bool, str]:
    """TerminateProcess (硬退,Windows 下 terminate 和 kill 都是这个 API)。

    子进程用 DETACHED_PROCESS 启动以脱离 bot 控台(避免关窗时被一起带死),
    代价是没法用 GenerateConsoleCtrlEvent 送 CTRL_BREAK。对 feed_check/feed_seed
    这种无本地状态的纯轮询脚本完全可接受 —— 它们也没装 SIGBREAK handler,
    本来 Ctrl-Break 也只是硬退而已。
    """
    info = read_state(cfg, name)
    if not is_alive_with_cmd(info):
        clear_state(cfg, name)
        return False, "未在运行"
    pid = info["pid"]

    try:
        psutil.Process(pid).terminate()
    except psutil.NoSuchProcess:
        clear_state(cfg, name)
        return True, f"已退出 pid={pid}"

    # TerminateProcess 通常瞬时,但留点 buffer
    deadline = time.time() + cfg["stop_timeout_sec"]
    while time.time() < deadline:
        if not _alive(pid):
            clear_state(cfg, name)
            return True, f"已停止 pid={pid}"
        await asyncio.sleep(0.5)

    # 兜底: 再来一次 (理论上不会走到这里,因为 TerminateProcess 是同步的)
    try:
        psutil.Process(pid).kill()
    except psutil.NoSuchProcess:
        pass
    await asyncio.sleep(1)
    clear_state(cfg, name)
    return True, f"强杀 pid={pid}"


def tail_lines(path: Path, n: int) -> list[str]:
    if not path.exists():
        return []
    try:
        with path.open("rb") as f:
            d = deque(f, maxlen=n)
    except Exception as e:
        return [f"<读日志失败: {e}>"]
    return [b.decode("utf-8", errors="replace").rstrip("\r\n") for b in d]


def fmt_uptime(secs: float) -> str:
    s = int(secs)
    if s < 60:    return f"{s}s"
    if s < 3600:  return f"{s//60}m{s%60}s"
    if s < 86400: return f"{s//3600}h{(s%3600)//60}m"
    return f"{s//86400}d{(s%86400)//3600}h"


def ps_rows(cfg: dict) -> list[str]:
    """所有当前正在跑的进程概况;顺手清理已死的 state 文件"""
    out: list[str] = []
    for sf in sorted(Path(cfg["state_dir"]).glob("*.pid")):
        try:
            with sf.open("r", encoding="utf-8") as f:
                info = json.load(f)
        except Exception:
            continue
        name = info.get("name") or sf.stem
        pid = info.get("pid")
        if not is_alive_with_cmd(info):
            try: sf.unlink()
            except FileNotFoundError: pass
            continue
        try:
            p = psutil.Process(pid)
            with p.oneshot():
                up = time.time() - p.create_time()
                cpu = p.cpu_percent(interval=None)
                rss = p.memory_info().rss
        except psutil.NoSuchProcess:
            continue
        out.append(f"{name:<20} pid={pid:<6} up={fmt_uptime(up):<10} cpu={cpu:5.1f}%  rss={rss/1024/1024:5.0f}MB")
    return out


# ====================== Telegram handlers ======================

async def cmd_ls(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """所有 preset 合并到一条消息 + 一组按钮发出,避免 N preset → N 条消息撞 Telegram 速率限。

    布局: 每个 preset 占两行键盘:
      [🟢/⚪ name pid=N | 未运行]      ← 状态 header,no-op
      [▶ 启动] [⏹ 停止] [🔄 重启] [📜 日志] [📡 follow]
    """
    cfg = ctx.application.bot_data["cfg"]
    if not cfg["scripts"]:
        await update.effective_message.reply_text(
            "无 preset。请在 tgbot_config.json.scripts 添加。"
        )
        return

    body_lines = ["<b>preset 列表</b>", ""]
    keyboard_rows: list = []
    for name, spec in cfg["scripts"].items():
        info = read_state(cfg, name)
        alive = is_alive_with_cmd(info)
        if alive:
            status_icon = "🟢"
            status_text = f"pid={info['pid']}"
        else:
            status_icon = "⚪"
            status_text = "未运行"
        tag = " [oneshot]" if spec.get("oneshot") else ""
        desc = spec.get("description") or ""

        # 文本体 (复用空间最大,放完整描述 + 状态)
        body_lines.append(f"{status_icon} <b>{html_escape(name)}</b>{tag}  {status_text}")
        if desc:
            body_lines.append(f"   {html_escape(desc)}")
        body_lines.append("")

        # 键盘 header (no-op, 仅作分组标识) + 操作行
        header_label = f"{status_icon} {name}  {status_text}"
        keyboard_rows.append([
            InlineKeyboardButton(header_label, callback_data=f"noop:{name}")
        ])
        keyboard_rows.append([
            InlineKeyboardButton("▶ 启动", callback_data=f"up:{name}"),
            InlineKeyboardButton("⏹ 停止", callback_data=f"down:{name}"),
            InlineKeyboardButton("🔄 重启", callback_data=f"cycle:{name}"),
            InlineKeyboardButton("📜 日志", callback_data=f"logs:{name}"),
            InlineKeyboardButton("📡 follow", callback_data=f"follow:{name}"),
        ])

    await update.effective_message.reply_html(
        "\n".join(body_lines).rstrip(),
        reply_markup=InlineKeyboardMarkup(keyboard_rows),
    )


async def cmd_ps(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cfg = ctx.application.bot_data["cfg"]
    rows = ps_rows(cfg)

    all_names = list(cfg["scripts"].keys())
    running_names = {r.split()[0] for r in rows if r.strip()}
    idle_names = [n for n in all_names if n not in running_names]

    if not rows:
        await update.effective_message.reply_text(
            f"无运行进程 ({len(all_names)} 个 preset 已注册, /ls 查看)"
        )
        return

    body = html_escape("\n".join(rows))
    text = f"<pre>{body}</pre>"
    if idle_names:
        text += f"\n\n⚪ 未运行: {html_escape(', '.join(idle_names))}"
    await update.effective_message.reply_html(text)


async def _start_and_report(ctx: ContextTypes.DEFAULT_TYPE, cfg: dict, name: str,
                             reply_target) -> None:
    ok, msg = spawn(cfg, name)
    if not ok:
        await reply_target.reply_text(msg)
        return
    info = read_state(cfg, name)
    if info and info.get("oneshot"):
        ctx.application.create_task(watch_oneshot(ctx.application, name))
    await asyncio.sleep(float(cfg.get("post_up_delay_sec", 3)))
    tail = tail_lines(log_path(cfg, name), 10)
    body = html_escape("\n".join(tail) or "(日志为空)")
    await reply_target.reply_html(f"<b>{html_escape(msg)}</b>\n<pre>{body}</pre>")


async def cmd_up(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cfg = ctx.application.bot_data["cfg"]
    if not ctx.args:
        await update.effective_message.reply_text("用法: /up <name>")
        return
    await _start_and_report(ctx, cfg, ctx.args[0], update.effective_message)


async def cmd_down(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cfg = ctx.application.bot_data["cfg"]
    if not ctx.args:
        await update.effective_message.reply_text("用法: /down <name>")
        return
    name = ctx.args[0]
    msg = await update.effective_message.reply_text(f"停止 {name} 中…")
    _, text = await stop(cfg, name)
    await msg.edit_text(text)


async def cmd_cycle(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cfg = ctx.application.bot_data["cfg"]
    if not ctx.args:
        await update.effective_message.reply_text("用法: /cycle <name>")
        return
    name = ctx.args[0]
    msg = await update.effective_message.reply_text(f"重启 {name}: 停止中…")
    _, t1 = await stop(cfg, name)
    await msg.edit_text(f"{t1}\n启动中…")
    ok2, t2 = spawn(cfg, name)
    if not ok2:
        await msg.edit_text(f"{t1}\n启动失败: {t2}")
        return
    info = read_state(cfg, name)
    if info and info.get("oneshot"):
        ctx.application.create_task(watch_oneshot(ctx.application, name))
    await asyncio.sleep(float(cfg.get("post_up_delay_sec", 3)))
    tail = tail_lines(log_path(cfg, name), 10)
    body = html_escape("\n".join(tail) or "(日志为空)")
    await msg.edit_text(f"{t1}\n{html_escape(t2)}\n<pre>{body}</pre>", parse_mode="HTML")


async def cmd_logs(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cfg = ctx.application.bot_data["cfg"]
    if not ctx.args:
        await update.effective_message.reply_text("用法: /logs <name> [n]")
        return
    name = ctx.args[0]
    try:
        n = min(int(ctx.args[1]) if len(ctx.args) > 1 else 30, 200)
    except ValueError:
        n = 30
    lines = tail_lines(log_path(cfg, name), n)
    if not lines:
        await update.effective_message.reply_text(f"无日志: {name}")
        return
    body = html_escape("\n".join(lines))
    header = f"<b>{html_escape(name)}</b> 末 {len(lines)} 行"
    text = f"{header}\n<pre>{body}</pre>"
    if len(text) > 4000:
        body = body[-3500:]
        text = f"{header} (截断)\n<pre>{body}</pre>"
    await update.effective_message.reply_html(text)


# ====================== /follow streaming logs ======================

async def _follow_loop(app: Application, cfg: dict, name: str,
                        chat_id: int, message_id: int, duration: int) -> None:
    """3 秒(可配)读一次 log 末尾,edit 同一条消息。超过 ~3800 字符就发新消息接力。

    超时/取消时在末尾追一句"=== 已结束 ===",let user know stream ended。
    """
    interval = float(cfg.get("follow_interval_sec", 3))
    start = time.time()
    last_body = None
    current_msg_id = message_id
    cancelled = False

    try:
        while time.time() - start < duration:
            await asyncio.sleep(interval)
            lines = tail_lines(log_path(cfg, name), 30)
            body = html_escape("\n".join(lines) or "(无日志)")
            remaining = max(0, int(duration - (time.time() - start)))
            header = (
                f"<b>{html_escape(name)}</b> follow · 流式传输启用中 · "
                f"剩余 {remaining} 秒 · 每 {interval:g} 秒刷新"
            )
            text = f"{header}\n<pre>{body}</pre>"

            # 撑爆 4096 -> 截断 + 发新消息接力
            if len(text) > 3800:
                body_trim = body[-3500:]
                text_new = f"{header}\n<pre>{body_trim}</pre>"
                try:
                    new_msg = await app.bot.send_message(
                        chat_id=chat_id, text=text_new, parse_mode="HTML"
                    )
                    current_msg_id = new_msg.message_id
                    last_body = body_trim
                except RetryAfter as e:
                    await asyncio.sleep(e.retry_after)
                except Exception as ex:
                    log.warning("follow %s: send overflow message failed: %s", name, ex)
                continue

            if body == last_body:
                continue  # 内容没变,跳过 edit 省一次请求

            try:
                await app.bot.edit_message_text(
                    chat_id=chat_id, message_id=current_msg_id,
                    text=text, parse_mode="HTML",
                )
                last_body = body
            except RetryAfter as e:
                log.info("follow %s: RetryAfter %ss", name, e.retry_after)
                await asyncio.sleep(e.retry_after)
            except BadRequest as e:
                # "Message is not modified" 当成功;别的 BadRequest 真死
                if "not modified" in str(e).lower():
                    last_body = body
                else:
                    log.warning("follow %s: BadRequest %s", name, e)
            except Exception as ex:
                log.warning("follow %s: edit failed: %s", name, ex)
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        # 收尾消息: 让用户知道流停了
        try:
            tail_now = tail_lines(log_path(cfg, name), 30)
            body = html_escape("\n".join(tail_now) or "(无日志)")
            if len(body) > 3500:
                body = body[-3500:]
            reason = "已手动停止" if cancelled else "已超时结束"
            final = (
                f"<b>{html_escape(name)}</b> follow · 流式传输{reason}\n"
                f"<pre>{body}</pre>"
            )
            await app.bot.edit_message_text(
                chat_id=chat_id, message_id=current_msg_id,
                text=final, parse_mode="HTML",
            )
        except Exception:
            pass
        # 从 follow_tasks 摘除
        tasks = app.bot_data.get("follow_tasks", {})
        tasks.pop((chat_id, name), None)


async def _start_follow(ctx: ContextTypes.DEFAULT_TYPE, cfg: dict, name: str,
                          duration: int, reply_target, chat_id: int) -> bool:
    """启动 follow 任务的共享逻辑,cmd_follow 和 on_button 都调它。"""
    if name not in cfg["scripts"]:
        await reply_target.reply_text(f"未知 preset: {name}")
        return False
    tasks = ctx.application.bot_data.setdefault("follow_tasks", {})
    key = (chat_id, name)
    if key in tasks and not tasks[key].done():
        await reply_target.reply_text(
            f"已经在 follow {name},先 /unfollow {name} 再开新的"
        )
        return False

    initial = tail_lines(log_path(cfg, name), 30)
    body = html_escape("\n".join(initial) or "(还没有日志,等子进程写)")
    if len(body) > 3500:
        body = body[-3500:]
    interval = float(cfg.get("follow_interval_sec", 3))
    header = (
        f"<b>{html_escape(name)}</b> follow · 流式传输启用中 · "
        f"剩余 {duration} 秒 · 每 {interval:g} 秒刷新"
    )
    msg = await reply_target.reply_html(f"{header}\n<pre>{body}</pre>")
    task = ctx.application.create_task(
        _follow_loop(ctx.application, cfg, name, chat_id, msg.message_id, duration)
    )
    tasks[key] = task
    return True


async def cmd_follow(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/follow <name> [seconds] —— 流式 tail 日志,1 个 message 反复编辑。

    seconds 不传走 cfg.follow_max_seconds (默认 60)。
    """
    cfg = ctx.application.bot_data["cfg"]
    args = ctx.args or []
    if not args:
        await update.effective_message.reply_text(
            f"用法: /follow <name> [seconds]  (默认 {cfg.get('follow_max_seconds', 60)}s)"
        )
        return
    name = args[0]
    duration = int(cfg.get("follow_max_seconds", 60))
    if len(args) > 1:
        try:
            duration = max(1, int(args[1]))
        except ValueError:
            await update.effective_message.reply_text(f"无效秒数: {args[1]}")
            return
    await _start_follow(ctx, cfg, name, duration,
                         update.effective_message, update.effective_chat.id)


async def cmd_unfollow(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/unfollow <name> —— 立即停止 follow"""
    args = ctx.args or []
    if not args:
        await update.effective_message.reply_text("用法: /unfollow <name>")
        return
    name = args[0]
    chat_id = update.effective_chat.id
    tasks = ctx.application.bot_data.get("follow_tasks", {})
    key = (chat_id, name)
    task = tasks.get(key)
    if not task or task.done():
        await update.effective_message.reply_text(f"{name}: 没有正在跑的 follow")
        return
    task.cancel()
    await update.effective_message.reply_text(f"{name}: follow 已停")


def _cycle_keyboard(presets: list) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"🔄 cycle {p}", callback_data=f"cycle:{p}")] for p in presets]
    return InlineKeyboardMarkup(rows)


async def cmd_config(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """统一编辑面: 业务侧 app_config 字段 (可选) + tgbot preset vars (点号路径)。

    /config                          一览
    /config <key>                    查
    /config <key> <value...>         改 (value 可含空格,后续 args 全部 join)
    点号路径 (uploader.threshold) → tgbot vars
    无点号 → app_config.json 顶层字段 (需先在 tgbot_config.json.app_config 配置文件路径)
    """
    cfg = ctx.application.bot_data["cfg"]
    args = ctx.args or []
    app_path = cfg.get("_app_config_path")
    app_label = cfg.get("_app_config_label") or "app config"
    has_app_cfg = app_path is not None

    if not args:
        # 一览
        lines: list = []
        if has_app_cfg:
            data = load_app_config(cfg)
            lines.append(f"<b>{html_escape(app_label)}</b> (<code>{html_escape(str(app_path))}</code>)")
            if not data:
                lines.append("  (空 / 文件不存在)")
            else:
                for k, v in data.items():
                    if _is_sensitive(cfg, k):
                        lines.append(f"  {html_escape(k)}: 已配置")
                    else:
                        lines.append(f"  {html_escape(k)}: <code>{html_escape(str(v))}</code>")
        else:
            lines.append("<b>app_config</b>: 未配置")
            lines.append("  (要支持 /config 改业务配置文件,在 tgbot_config.json 加 app_config)")
        lines.append("")
        lines.append("<b>tgbot preset vars</b>")
        any_var = False
        for preset, spec in cfg["scripts"].items():
            vars_ = spec.get("vars") or {}
            if not vars_:
                continue
            any_var = True
            notes = spec.get("var_notes") or {}
            lines.append(f"  <b>{html_escape(preset)}</b>")
            for k, v in vars_.items():
                note = notes.get(k)
                note_part = f"  <i>— {html_escape(str(note))}</i>" if note else ""
                lines.append(
                    f"    {html_escape(k)}: <code>{html_escape(str(v))}</code>{note_part}"
                )
        if not any_var:
            lines.append("  (没有 preset 声明 vars,cmd 都是静态的)")
        lines.append("")
        usage = [
            "<b>用法</b>",
            "  /config              一览所有字段 + preset vars",
            "  /config &lt;key&gt;        查",
            "  /config &lt;key&gt; &lt;值&gt;   改",
            "",
            "<b>改 tgbot preset vars</b> (key = preset.var 点号路径)",
            "  /config checker.interval 300",
            "  /config uploader.threshold 30",
        ]
        if has_app_cfg:
            usage += [
                "",
                f"<b>改 {html_escape(app_label)}</b> (key = 顶层字段名)",
                "  /config some_field new-value",
            ]
        usage.append("")
        usage.append("改完会附 🔄 cycle 按钮,点了重启受影响的 preset 让新值生效。")
        lines.append("\n".join(usage))
        await update.effective_message.reply_html("\n".join(lines))
        return

    key = args[0]

    if len(args) == 1:
        # GET
        if "." in key:
            preset, var = key.split(".", 1)
            scripts = cfg["scripts"]
            if preset not in scripts:
                await update.effective_message.reply_text(f"未知 preset: {preset}")
                return
            vars_ = scripts[preset].get("vars") or {}
            if var not in vars_:
                await update.effective_message.reply_text(f"{preset} 没有 var: {var}")
                return
            note = (scripts[preset].get("var_notes") or {}).get(var)
            note_part = f"\n<i>{html_escape(str(note))}</i>" if note else ""
            await update.effective_message.reply_html(  # type: ignore[union-attr]
                f"<b>{html_escape(preset)}.{html_escape(var)}</b> = "
                f"<code>{html_escape(str(vars_[var]))}</code>"
                f"{note_part}"
            )
            return
        # 无点号 → 业务 app_config
        if not has_app_cfg:
            await update.effective_message.reply_text(
                f"无点号 key 需要 app_config 已配置。当前未配置,只能改 preset.var 形式。"
            )
            return
        data = load_app_config(cfg)
        if key not in data:
            await update.effective_message.reply_text(f"{app_label} 无字段: {key}")
            return
        if _is_sensitive(cfg, key):
            await update.effective_message.reply_text(f"{key}: 已配置 (敏感字段不显示明文)")
            return
        await update.effective_message.reply_html(
            f"<b>{html_escape(key)}</b> = <code>{html_escape(str(data[key]))}</code>"
        )
        return

    # SET (value 可有空格,join 起来)
    value_raw = " ".join(args[1:])

    if "." in key:
        preset, var = key.split(".", 1)
        scripts = cfg["scripts"]
        if preset not in scripts:
            await update.effective_message.reply_text(f"未知 preset: {preset}")
            return
        vars_ = scripts[preset].get("vars") or {}
        if var not in vars_:
            await update.effective_message.reply_text(
                f"{preset} 没有 var: {var} (需要先在 tgbot_config.json scripts.{preset}.vars 里声明)"
            )
            return
        current = vars_.get(var)
        try:
            new_val = _coerce(current, value_raw)
        except Exception as e:
            await update.effective_message.reply_text(f"类型转换失败: {e}")
            return
        try:
            save_tgbot_var(cfg, preset, var, new_val)
        except Exception as e:
            await update.effective_message.reply_text(f"保存失败: {e}")
            return
        await update.effective_message.reply_html(
            f"<b>{html_escape(preset)}.{html_escape(var)}</b>\n"
            f"  旧: <code>{html_escape(str(current))}</code>\n"
            f"  新: <code>{html_escape(str(new_val))}</code>\n\n"
            f"重启让新值生效:",
            reply_markup=_cycle_keyboard([preset]),
        )
        return

    # 无点号 → 业务 app_config
    if not has_app_cfg:
        await update.effective_message.reply_text(
            "无点号 key 需要 app_config 已配置。当前未配置,只能改 preset.var 形式。"
        )
        return
    data = load_app_config(cfg)
    current = data.get(key)
    try:
        new_val = _coerce(current, value_raw)
    except Exception as e:
        await update.effective_message.reply_text(f"类型转换失败: {e}")
        return
    try:
        save_app_config_field(cfg, key, new_val)
    except Exception as e:
        await update.effective_message.reply_text(f"保存失败: {e}")
        return
    if _is_sensitive(cfg, key):
        body = f"<b>{html_escape(key)}</b>: 已更新 (敏感字段不显示前后值)"
    else:
        old = html_escape("(未设)" if current is None else str(current))
        new = html_escape(str(new_val))
        body = f"<b>{html_escape(key)}</b>\n  旧: <code>{old}</code>\n  新: <code>{new}</code>"
    # 无法精确知道哪个 preset 读 app_config (每个项目情况不同),
    # 列所有 preset 让用户自己选择 cycle 哪些
    all_presets = list(cfg["scripts"].keys())
    body += f"\n\n如果有 preset 读 {html_escape(app_label)},改完需要 cycle 一下:"
    await update.effective_message.reply_html(
        body, reply_markup=_cycle_keyboard(all_presets) if all_presets else None
    )


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "/ls — 列出 preset 和状态\n"
        "/ps — 当前正在跑的进程\n"
        "/up <name> — 启动\n"
        "/down <name> — 停止 (TerminateProcess)\n"
        "/cycle <name> — 重启\n"
        "/logs <name> [n] — 末尾 n 行日志 (默认 30, 最多 200)\n"
        "/follow <name> [seconds] — 流式 tail (默认 60s, 3s 一刷)\n"
        "/unfollow <name> — 停止 follow\n"
        "/config — 业务 app_config (可选) + tgbot preset vars 在线编辑\n"
        "/help — 帮助\n\n"
        "<b>深链 (一点直跳命令)</b>\n"
        "  t.me/&lt;bot&gt;?start=ls            → /ls\n"
        "  t.me/&lt;bot&gt;?start=ps            → /ps\n"
        "  t.me/&lt;bot&gt;?start=up-checker    → /up checker\n"
        "  t.me/&lt;bot&gt;?start=cycle-uploader → /cycle uploader\n"
        "  支持 verb: ls / ps / config / up- / down- / cycle- / logs- / follow- / unfollow-",
        parse_mode="HTML",
    )


# /start 命令路由器: 既是 Telegram 客户端 START 按钮的默认入口,也是深链 t.me/<bot>?start=<param> 的入口
# 参数支持的格式:
#   "" / "ls" / "ps" / "config" / "help"        → 直接对应命令
#   "up-<name>" / "down-<name>" / "cycle-<name>" → preset 操作 (用 - 分隔,因为 preset 名常含 _)
#   "logs-<name>" / "follow-<name>" / "unfollow-<name>"
# 没认出来就回 /ls 默认面板
_START_SIMPLE = {}  # 在 cmd_start 内填,避开 forward reference 问题
_START_VERB_NAME = {}


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # 首次执行时填映射 (避开 forward reference: cmd_ls 等定义在前)
    if not _START_SIMPLE:
        _START_SIMPLE.update({
            "ls": cmd_ls, "ps": cmd_ps,
            "config": cmd_config, "help": cmd_help,
        })
        _START_VERB_NAME.update({
            "up": cmd_up, "down": cmd_down, "cycle": cmd_cycle,
            "logs": cmd_logs, "follow": cmd_follow, "unfollow": cmd_unfollow,
        })

    args = ctx.args or []
    if not args:
        return await cmd_ls(update, ctx)

    param = args[0].strip()

    handler = _START_SIMPLE.get(param)
    if handler is not None:
        ctx.args = []   # 这些命令本身不带参数
        return await handler(update, ctx)

    if "-" in param:
        verb, _, name = param.partition("-")
        h = _START_VERB_NAME.get(verb)
        if h is not None and name:
            cfg = ctx.application.bot_data["cfg"]
            if name not in cfg["scripts"]:
                await update.effective_message.reply_text(f"未知 preset: {name}")
                return await cmd_ls(update, ctx)
            ctx.args = [name]
            return await h(update, ctx)

    await update.effective_message.reply_text(
        f"未识别的深链参数: {param}\n"
        f"支持: ls / ps / config / help / up-<name> / down-<name> / "
        f"cycle-<name> / logs-<name> / follow-<name> / unfollow-<name>"
    )
    return await cmd_ls(update, ctx)


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cfg = ctx.application.bot_data["cfg"]
    uid = update.effective_user.id if update.effective_user else None
    if uid not in cfg["admin_ids"]:
        return  # 静默 drop
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    if ":" not in data:
        return
    verb, name = data.split(":", 1)
    if verb == "noop":
        return  # 仅作分组 header, q.answer() 已经执行
    if verb == "up":
        await _start_and_report(ctx, cfg, name, q.message)
    elif verb == "down":
        msg = await q.message.reply_text(f"停止 {name} 中…")
        _, text = await stop(cfg, name)
        await msg.edit_text(text)
    elif verb == "cycle":
        msg = await q.message.reply_text(f"重启 {name}: 停止中…")
        _, t1 = await stop(cfg, name)
        await msg.edit_text(f"{t1}\n启动中…")
        ok2, t2 = spawn(cfg, name)
        if not ok2:
            await msg.edit_text(f"{t1}\n启动失败: {t2}")
            return
        info = read_state(cfg, name)
        if info and info.get("oneshot"):
            ctx.application.create_task(watch_oneshot(ctx.application, name))
        await msg.edit_text(f"{t1}\n{html_escape(t2)}", parse_mode="HTML")
    elif verb == "logs":
        lines = tail_lines(log_path(cfg, name), 30)
        body = html_escape("\n".join(lines) or "(无日志)")
        if len(body) > 3500:
            body = body[-3500:]
        await q.message.reply_html(f"<b>{html_escape(name)}</b>\n<pre>{body}</pre>")
    elif verb == "follow":
        chat_id = q.message.chat.id
        duration = int(cfg.get("follow_max_seconds", 60))
        await _start_follow(ctx, cfg, name, duration, q.message, chat_id)


# ====================== oneshot watcher ======================

async def watch_oneshot(app: Application, name: str) -> None:
    cfg = app.bot_data["cfg"]
    info = read_state(cfg, name)
    if not info:
        return
    pid = info["pid"]
    loop = asyncio.get_running_loop()

    def _wait() -> int | None:
        try:
            return psutil.Process(pid).wait()
        except psutil.NoSuchProcess:
            return None

    rc = await loop.run_in_executor(None, _wait)
    clear_state(cfg, name)
    tail = tail_lines(log_path(cfg, name), 10)
    body = html_escape("\n".join(tail) or "(日志为空)")
    text = f"<b>{html_escape(name)}</b> 已完成 returncode={rc}\n<pre>{body}</pre>"
    # 通知第一个 admin 就够 (避免群发噪音)
    if cfg["admin_ids"]:
        try:
            await app.bot.send_message(chat_id=cfg["admin_ids"][0], text=text, parse_mode="HTML")
        except Exception as e:
            log.warning("oneshot 完成通知发送失败: %s", e)


# ====================== Log rotation loop ======================

# 每 preset 的告警冷却 (避免日志超限期间持续刷屏)
_LOG_WARN_COOLDOWN_SEC = 3600


async def _log_rotation_loop(app: Application) -> None:
    """后台 task: 周期扫所有 preset 的 .log,超 log_max_bytes 触发动作。

    action="warn"  (默认): 给第一个 admin 发警告。每 preset 最多每 1h 一次,文件缩回去后重置冷却
    action="cycle":        对在跑的 preset 做 stop + spawn (spawn 时旧 .log → .log.prev,新 log 开干净)
                          没在跑的 preset 跳过

    Windows 子进程一直持有 .log 的 fd,bot 不能直接 rename / truncate 活跃文件 ——
    这就是为啥 warn 只通知不动手,cycle 必须先 stop 才能挪 log。
    """
    cfg = app.bot_data["cfg"]
    max_bytes = int(cfg.get("log_max_bytes", 0) or 0)
    interval = float(cfg.get("log_check_interval_sec", 60) or 60)
    action = (cfg.get("log_rotate_action") or "warn").lower()

    if max_bytes <= 0 or interval <= 0:
        return  # 关掉

    if action not in ("warn", "cycle"):
        log.warning("log_rotate_action 必须是 warn 或 cycle,收到 %r,降级 warn", action)
        action = "warn"

    log.info("log rotation: action=%s max=%dMB every %ds", action, max_bytes // 1024 // 1024, interval)

    last_warn: dict[str, float] = {}

    try:
        while True:
            await asyncio.sleep(interval)
            for name in list(cfg["scripts"].keys()):
                lp = log_path(cfg, name)
                if not lp.exists():
                    continue
                try:
                    size = lp.stat().st_size
                except OSError:
                    continue
                if size <= max_bytes:
                    last_warn.pop(name, None)  # 缩回去重置冷却
                    continue

                size_mb = size // 1024 // 1024
                cap_mb = max_bytes // 1024 // 1024

                if action == "cycle":
                    info = read_state(cfg, name)
                    if not is_alive_with_cmd(info):
                        continue  # 没在跑,等下次 /up 自动 .prev 备份
                    log.info("log rotation cycling %s (size=%dMB > %dMB)", name, size_mb, cap_mb)
                    if cfg["admin_ids"]:
                        try:
                            await app.bot.send_message(
                                chat_id=cfg["admin_ids"][0],
                                text=(f"⚠ <b>{html_escape(name)}</b> 日志 {size_mb}MB > {cap_mb}MB,"
                                      f"自动 cycle 滚动 (旧 log → .prev,新 log 起干净)"),
                                parse_mode="HTML",
                            )
                        except Exception as e:
                            log.warning("发送 cycle 通知失败: %s", e)
                    try:
                        await stop(cfg, name)
                        ok, msg = spawn(cfg, name)
                        if not ok:
                            log.warning("log rotation cycle 重启失败 %s: %s", name, msg)
                    except Exception as e:
                        log.exception("log rotation cycle %s 异常: %s", name, e)
                else:
                    # warn
                    now = time.time()
                    if now - last_warn.get(name, 0) < _LOG_WARN_COOLDOWN_SEC:
                        continue
                    last_warn[name] = now
                    log.warning("log rotation warn: %s size=%dMB > %dMB", name, size_mb, cap_mb)
                    if cfg["admin_ids"]:
                        try:
                            await app.bot.send_message(
                                chat_id=cfg["admin_ids"][0],
                                text=(f"⚠ <b>{html_escape(name)}</b> 日志 {size_mb}MB > {cap_mb}MB\n"
                                      f"动作: warn (只通知,不自动 cycle)\n"
                                      f"手动处理: <code>/cycle {html_escape(name)}</code> 或改 "
                                      f"<code>log_rotate_action</code> 为 cycle"),
                                parse_mode="HTML",
                            )
                        except Exception as e:
                            log.warning("发送 warn 通知失败: %s", e)
    except asyncio.CancelledError:
        return
    except Exception:
        log.exception("_log_rotation_loop 异常,后台 task 退出")


# ====================== Startup ======================

async def post_init(app: Application) -> None:
    cfg = app.bot_data["cfg"]

    # 启动自检: 验证 bot_token + 网络。失败立刻退,不要等用户发消息没响应才发现。
    try:
        me = await app.bot.get_me()
        log.info("connected as @%s (id=%s)", me.username, me.id)
    except Exception as e:
        print(f"\n[致命] bot_token 验证失败: {e}\n"
              f"  - token 错或被 BotFather revoke?\n"
              f"  - 网络不通 (api.telegram.org)?\n")
        raise SystemExit(1)

    # 注册 / 自动补全菜单 (setMyCommands)。所有打开 bot 私聊的用户都能看到这个列表,
    # 但 handler 仍受 admin_ids 过滤,非 admin 点了也是静默 drop。
    try:
        await app.bot.set_my_commands([
            BotCommand("ls",     "列出 preset 和状态 + 操作按钮"),
            BotCommand("ps",     "当前正在跑的进程 (pid/uptime/cpu/rss)"),
            BotCommand("up",     "启动 <name>"),
            BotCommand("down",   "停止 <name>"),
            BotCommand("cycle",  "重启 <name>"),
            BotCommand("logs",     "末尾日志 <name> [n]"),
            BotCommand("follow",   "流式 tail <name> [seconds]"),
            BotCommand("unfollow", "停止 follow <name>"),
            BotCommand("config",   "在线查/改 config.json + preset vars"),
            BotCommand("help",     "命令帮助"),
        ])
    except Exception as e:
        log.warning("setMyCommands 失败: %s", e)

    managed = scan_managed(cfg)
    lines = [f"{k}({v['pid']})" for k, v in managed.items()]
    text = "tgbot 已上线,接管: " + ", ".join(lines) if lines else "tgbot 已上线,当前无运行进程"
    log.info(text)
    if cfg["admin_ids"]:
        try:
            await app.bot.send_message(chat_id=cfg["admin_ids"][0], text=text)
        except Exception as e:
            log.warning("启动心跳发送失败: %s", e)
    # 为已接管的 oneshot 启动 watcher
    for name, info in managed.items():
        if info.get("oneshot"):
            app.create_task(watch_oneshot(app, name))

    # 启动日志尺寸监控 (后台 task)
    if cfg.get("log_max_bytes", 0) > 0 and cfg.get("log_check_interval_sec", 0) > 0:
        app.create_task(_log_rotation_loop(app))


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = load_config()
    log.info("loaded %d preset(s); admin_ids=%s", len(cfg["scripts"]), cfg["admin_ids"])

    app = (
        ApplicationBuilder()
        .token(cfg["bot_token"])
        .post_init(post_init)
        .build()
    )
    app.bot_data["cfg"] = cfg
    admins = filters.User(cfg["admin_ids"])

    app.add_handler(CommandHandler("ls",    cmd_ls,    filters=admins))
    app.add_handler(CommandHandler("ps",    cmd_ps,    filters=admins))
    app.add_handler(CommandHandler("up",    cmd_up,    filters=admins))
    app.add_handler(CommandHandler("down",  cmd_down,  filters=admins))
    app.add_handler(CommandHandler("cycle", cmd_cycle, filters=admins))
    app.add_handler(CommandHandler("logs",  cmd_logs,  filters=admins))
    app.add_handler(CommandHandler("follow",   cmd_follow,   filters=admins))
    app.add_handler(CommandHandler("unfollow", cmd_unfollow, filters=admins))
    app.add_handler(CommandHandler("config", cmd_config, filters=admins))
    app.add_handler(CommandHandler("help",  cmd_help,  filters=admins))
    app.add_handler(CommandHandler("start", cmd_start, filters=admins))  # Telegram 默认 /start + 深链路由
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(up|down|cycle|logs|follow|noop):"))

    log.info("polling…")
    app.run_polling()


if __name__ == "__main__":
    main()
