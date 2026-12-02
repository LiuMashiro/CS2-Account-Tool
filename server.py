# -*- coding: utf-8 -*-
"""CS2 账号管理器 / 本地服务端

模块划分
    环境探测    Steam 根目录、CS2 安装目录、账号清单与名称映射
    设置集合    按类别枚举账号的 CS2 配置文件（白名单机制）
    备份引擎    覆盖前落盘、清单记录、原样还原
    同步引擎    以某账号为源，写入本机其他账号
    导入导出    设置包 zip 的生成与回灌
    静音名单    voice_ban.dt 清空为空文件
    本地接口    仅监听 127.0.0.1 的 JSON API 与静态页面

设计约束
    1. 只处理 CS2 设置类文件；语音名单、云端同步缓存、反作弊启动记录归为独立文件，单独管理。
    2. 每次写入前把目标账号原有文件完整复制到 backups/<时间戳> 下，并记录 existed 标记，
       还原时可据此决定回写文件或删除新增文件。
    3. 服务只绑定回环地址，写接口校验请求来源。
"""

import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(APP_DIR, "web")
BACKUP_DIR = os.path.join(APP_DIR, "backups")
EXPORT_DIR = os.path.join(APP_DIR, "exports")
LOG_DIR = os.path.join(APP_DIR, "logs")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
APP_VERSION = "1.0.0"
APP_NAME = "CS2 账号管理器"
DEFAULT_PORT = 47821
STEAMID64_BASE = 76561197960265728
MAX_UPLOAD = 64 * 1024 * 1024


# ---------------------------------------------------------------- 设置类别

CATEGORIES = [
    {
        "id": "settings",
        "label": "游戏设置与准星",
        "desc": "灵敏度、准星、HUD、雷达、音量等全部控制台设置",
        "patterns": [
            "remote/cs2_user_convars.vcfg",
            "local/cfg/cs2_user_convars_0_slot0.vcfg",
        ],
        "default": True,
    },
    {
        "id": "keys",
        "label": "键位绑定",
        "desc": "主键位表与各槽位键位表",
        "patterns": [
            "remote/cs2_user_keys.vcfg",
            "local/cfg/cs2_user_keys_0_slot*.vcfg",
        ],
        "default": True,
    },
    {
        "id": "video",
        "label": "视频设置",
        "desc": "分辨率、显示模式、画质与帧率设置",
        "patterns": ["local/cfg/cs2_video.txt"],
        "default": True,
    },
    {
        "id": "loadout",
        "label": "武器配置",
        "desc": "购买菜单偏好、配置收藏与随机槽位；装备栏由账号在服务器端保存，不随文件复制",
        "patterns": [
            "remote/cfg/cs2_preferred_items.txt",
            "remote/cfg/cs2_loadout_favorites.txt",
            "remote/cfg/cs2_shuffle_slots.txt",
            "remote/cfg/csgo_saved_item_shuffles.txt",
        ],
        "default": True,
    },
]

CATEGORY_MAP = {c["id"]: c for c in CATEGORIES}

# 同步与导出均跳过的文件：状态记录、云端缓存、反作弊启动记录、机器级与平台集成配置
EXCLUDED_NAMES = {
    "voice_ban.dt",
    "socache.dt",
    "remotecache.vdf",
    "trustedlaunch.cfg",
    "cnlauncher.txt",
    "boot.vcfg",
    "cs2_video.txt.bak",
    "cs2_machine_convars.vcfg",
    "gamestate_integration_5e.cfg",
}
EXCLUDED_SUFFIX = ("_lastclouded",)

GAME_CFG_SKIP_PREFIX = ("gamemode_", "devonly")
GAME_CFG_SKIP_NAMES = {
    "server.cfg",
    "server_default.cfg",
    "machine_convars_default.vcfg",
    "user_keys_default.vcfg",
    "user_keys_dev_default.vcfg",
    "perftest.cfg",
    "boot.vcfg",
    "cs2_video.txt.bak",
}


# ---------------------------------------------------------------- 基础设施

_log_lock = threading.Lock()
_logs = []
_log_seq = 0
_log_rotated = False


def log(msg, level="info"):
    """记录一条操作日志，同时写入内存与文件。"""
    global _log_seq, _log_rotated
    stamp = datetime.now().strftime("%H:%M:%S")
    with _log_lock:
        _log_seq += 1
        item = {"seq": _log_seq, "time": stamp, "level": level, "msg": msg}
        _logs.append(item)
        if len(_logs) > 600:
            del _logs[:200]
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            path = os.path.join(LOG_DIR, "运行日志.txt")
            if not _log_rotated:
                _log_rotated = True
                # 单文件超过 2 MB 时归档，保持日志文件可用
                if os.path.isfile(path) and os.path.getsize(path) > 2 * 1024 * 1024:
                    os.replace(path, path + ".old")
            with open(path, "a", encoding="utf-8") as fh:
                fh.write("%s [%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), level, msg))
        except OSError:
            pass
    return item


def newer_logs(since=0):
    with _log_lock:
        return [x for x in _logs if x["seq"] > since]


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_config():
    cfg = read_json(CONFIG_PATH, {})
    if not isinstance(cfg, dict):
        cfg = {}
    return cfg


def save_config(cfg):
    write_json(CONFIG_PATH, cfg)


def human_size(num):
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return ("%d %s" % (num, unit)) if unit == "B" else ("%.1f %s" % (num, unit))
        num /= 1024.0
    return "%d B" % num


def is_running(image):
    """检测进程是否存在，用于提示退出游戏或 Steam。"""
    try:
        flags = 0x08000000
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq %s" % image, "/NH"],
            capture_output=True, text=True, errors="ignore",
            creationflags=flags, timeout=6,
        )
        return image.lower() in (out.stdout or "").lower()
    except (OSError, subprocess.SubprocessError):
        return False


def runtime_state():
    return {
        "steam": is_running("steam.exe"),
        "cs2": is_running("cs2.exe"),
    }


# ---------------------------------------------------------------- 环境探测

def unescape_vdf(text):
    return text.replace("\\\\", "\\")


def registry_steam_paths():
    """读取注册表中的 Steam 安装位置（当前用户优先）。"""
    paths = []
    try:
        import winreg

        def read(hive, key, name):
            try:
                with winreg.OpenKey(hive, key) as handle:
                    value, _ = winreg.QueryValueEx(handle, name)
                    return str(value)
            except OSError:
                return None

        for hive, key, name in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            value = read(hive, key, name)
            if value:
                paths.append(os.path.normpath(value))
    except ImportError:
        pass
    return paths


def looks_like_steam(path):
    return bool(path) and os.path.isdir(os.path.join(path, "userdata")) and os.path.isdir(
        os.path.join(path, "config")
    )


def library_paths(steam_root):
    """解析 libraryfolders.vdf，得到全部游戏库目录。"""
    found = []
    if steam_root:
        found.append(steam_root)
    vdf = os.path.join(steam_root or "", "config", "libraryfolders.vdf")
    try:
        with open(vdf, "r", encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        for match in re.finditer(r'"path"\s*"((?:[^"\\]|\\.)*)"', text):
            path = os.path.normpath(unescape_vdf(match.group(1)))
            if os.path.isdir(path) and path not in found:
                found.append(path)
    except OSError:
        pass
    return found


def find_cs2_dir(steam_root):
    """在全部游戏库中定位 CS2 的 csgo 目录。"""
    suffix = os.path.join("steamapps", "common", "Counter-Strike Global Offensive", "game", "csgo")
    for lib in library_paths(steam_root):
        candidate = os.path.join(lib, suffix)
        if os.path.isdir(candidate):
            return candidate
    return None


def detect_steam(manual_root=None):
    cfg = load_config()
    manual = manual_root if manual_root is not None else cfg.get("steam_root")
    tried = []
    if manual:
        manual = os.path.normpath(manual)
        tried.append(manual)
        if looks_like_steam(manual):
            return {"root": manual, "source": "manual"}
    for path in registry_steam_paths():
        tried.append(path)
        if looks_like_steam(path):
            return {"root": path, "source": "registry"}
    for drive in "CDEFG":
        for sub in ("Program Files (x86)\\Steam", "Program Files\\Steam", "Steam", "SteamLibrary"):
            path = "%s:\\%s" % (drive, sub)
            tried.append(path)
            if looks_like_steam(path):
                return {"root": path, "source": "scan"}
    return {"root": None, "source": "none", "tried": tried[:8]}


def parse_login_users(steam_root):
    """读取 loginusers.vdf，建立 SteamID64 到账号信息的映射。"""
    result = {}
    if not steam_root:
        return result
    path = os.path.join(steam_root, "config", "loginusers.vdf")
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        for block in re.finditer(r'"(7656\d{13})"\s*\{([^}]*)\}', text):
            sid = block.group(1)
            body = block.group(2)
            account = re.search(r'"AccountName"\s*"([^"]*)"', body)
            persona = re.search(r'"PersonaName"\s*"([^"]*)"', body)
            stamp = re.search(r'"timestamp"\s*"(\d+)"', body)
            result[sid] = {
                "steamid64": sid,
                "login": account.group(1) if account else "",
                "persona": persona.group(1) if persona else "",
                "login_at": int(stamp.group(1)) if stamp else 0,
            }
    except OSError:
        pass
    return result


def account_id_from_steamid64(sid):
    try:
        return str(int(sid) - STEAMID64_BASE)
    except (TypeError, ValueError):
        return ""


# ---------------------------------------------------------------- 文件枚举

def pattern_abs(account_730, pattern):
    import glob

    return glob.glob(os.path.join(account_730, pattern.replace("/", os.sep)))


def excluded(path):
    name = os.path.basename(path).lower()
    if name in EXCLUDED_NAMES:
        return True
    return name.endswith(EXCLUDED_SUFFIX)


def list_files(account_730, cats):
    """返回 [(相对 730 的路径, 绝对路径)]，按类别白名单枚举。"""
    seen = {}
    for cat_id in cats:
        cat = CATEGORY_MAP.get(cat_id)
        if not cat:
            continue
        for pattern in cat["patterns"]:
            for path in pattern_abs(account_730, pattern):
                if not os.path.isfile(path) or excluded(path):
                    continue
                rel = os.path.relpath(path, account_730).replace(os.sep, "/")
                seen[rel] = path
    return sorted(seen.items())


def category_status(account_730, cat):
    files = []
    for pattern in cat["patterns"]:
        for path in pattern_abs(account_730, pattern):
            if os.path.isfile(path) and not excluded(path):
                files.append(path)
    return len(files)


def game_cfg_files(csgo_dir):
    """游戏目录内的自定义 cfg（全局共享，不与账号绑定）。"""
    if not csgo_dir:
        return []
    cfg_dir = os.path.join(csgo_dir, "cfg")
    out = []
    try:
        for entry in os.scandir(cfg_dir):
            if not entry.is_file():
                continue
            name = entry.name.lower()
            if not name.endswith(".cfg"):
                continue
            if name.startswith(GAME_CFG_SKIP_PREFIX) or name in GAME_CFG_SKIP_NAMES:
                continue
            out.append(entry.path)
    except OSError:
        pass
    return sorted(out)


# ---------------------------------------------------------------- 账号信息

def scan_accounts(steam_root):
    accounts = []
    if not steam_root:
        return accounts
    userdata = os.path.join(steam_root, "userdata")
    users = parse_login_users(steam_root)
    try:
        entries = sorted(os.scandir(userdata), key=lambda e: e.name)
    except OSError:
        return accounts

    for entry in entries:
        if not entry.is_dir() or not re.fullmatch(r"\d+", entry.name):
            continue
        acc_730 = os.path.join(entry.path, "730")
        if not os.path.isdir(acc_730):
            continue
        files = list_files(acc_730, [c["id"] for c in CATEGORIES])
        voice = os.path.join(acc_730, "remote", "voice_ban.dt")
        voice_info = {"exists": os.path.isfile(voice), "size": 0, "path": voice}
        if voice_info["exists"]:
            try:
                voice_info["size"] = os.path.getsize(voice)
            except OSError:
                pass
        latest = 0
        total = 0
        for _, path in files:
            try:
                st = os.stat(path)
                total += st.st_size
                latest = max(latest, int(st.st_mtime))
            except OSError:
                continue
        sid = str(int(entry.name) + STEAMID64_BASE)
        meta = users.get(sid, {})
        accounts.append({
            "id": entry.name,
            "steamid64": sid,
            "login": meta.get("login", ""),
            "persona": meta.get("persona", "") or ("账号 %s" % entry.name),
            "label": meta.get("login", "") or entry.name,
            "path": entry.path,
            "has_data": bool(files),
            "file_count": len(files),
            "bytes": total,
            "size": human_size(total),
            "updated": datetime.fromtimestamp(latest).strftime("%Y-%m-%d %H:%M") if latest else "",
            "voice_ban": voice_info,
            "categories": {c["id"]: category_status(acc_730, c) for c in CATEGORIES},
        })
    return accounts


def find_account(steam_root, account_id):
    if not steam_root or not re.fullmatch(r"\d+", str(account_id or "")):
        raise ValueError("账号标识无效")
    path = os.path.join(steam_root, "userdata", str(account_id))
    if not os.path.isdir(os.path.join(path, "730")):
        raise ValueError("账号 %s 在本机没有 CS2 数据" % account_id)
    return path, os.path.join(path, "730")


def state_payload():
    cfg = load_config()
    found = detect_steam()
    root = found["root"]
    csgo = find_cs2_dir(root)
    accounts = scan_accounts(root)
    return {
        "version": APP_VERSION,
        "steam": {
            "root": root,
            "source": found["source"],
            "userdata": os.path.join(root, "userdata") if root else None,
            "csgo": csgo,
            "found": bool(root),
            "tried": found.get("tried", []),
        },
        "accounts": accounts,
        "categories": [
            {"id": c["id"], "label": c["label"], "desc": c["desc"], "default": c["default"]}
            for c in CATEGORIES
        ],
        "game_cfg": [{"name": os.path.basename(p), "bytes": os.path.getsize(p)} for p in game_cfg_files(csgo)],
        "runtime": runtime_state(),
        "backup_dir": BACKUP_DIR,
        "export_dir": EXPORT_DIR,
        "voice_param": "-worldwide",
        "logs": newer_logs(0)[-80:],
    }


# ---------------------------------------------------------------- 备份引擎

def timestamp():
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def make_backup_dir(kind, note):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    base = "%s_%s" % (timestamp(), kind)
    path = os.path.join(BACKUP_DIR, base)
    index = 1
    while os.path.exists(path):
        path = os.path.join(BACKUP_DIR, "%s-%d" % (base, index))
        index += 1
    os.makedirs(path)
    return path


def dir_size(path):
    total = 0
    for base, _, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                continue
    return total


def backup_account_files(backup_root, account_id, account_730, rels):
    """把目标账号将被覆盖的文件复制进备份目录，返回清单条目。"""
    entries = []
    for rel in rels:
        src = os.path.join(account_730, rel.replace("/", os.sep))
        existed = os.path.isfile(src)
        entry = {"account": account_id, "rel": rel, "existed": existed, "bytes": 0}
        if existed:
            dst = os.path.join(backup_root, account_id, "730", rel.replace("/", os.sep))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            entry["bytes"] = os.path.getsize(dst)
        entries.append(entry)
    return entries


def write_manifest(backup_root, manifest):
    manifest["created"] = datetime.now().isoformat(timespec="seconds")
    manifest["version"] = APP_VERSION
    write_json(os.path.join(backup_root, "manifest.json"), manifest)


def prune_backups(keep=60):
    try:
        items = sorted(
            [d for d in os.listdir(BACKUP_DIR) if os.path.isdir(os.path.join(BACKUP_DIR, d))],
            reverse=True,
        )
    except OSError:
        return
    for name in items[keep:]:
        shutil.rmtree(os.path.join(BACKUP_DIR, name), ignore_errors=True)


def list_backups():
    out = []
    if not os.path.isdir(BACKUP_DIR):
        return out
    for name in sorted(os.listdir(BACKUP_DIR), reverse=True):
        path = os.path.join(BACKUP_DIR, name)
        if not os.path.isdir(path):
            continue
        manifest = read_json(os.path.join(path, "manifest.json"), {})
        out.append({
            "id": name,
            "path": path,
            "kind": manifest.get("type", "unknown"),
            "created": manifest.get("created", ""),
            "source": manifest.get("source", {}),
            "targets": manifest.get("targets", []),
            "categories": manifest.get("categories", []),
            "files": len(manifest.get("entries", [])),
            "bytes": dir_size(path),
            "restorable": bool(manifest.get("entries")),
        })
    return out


# ---------------------------------------------------------------- 同步引擎

def apply_tree(src_730, target_ids, cats, steam_root, note, force, kind="copy"):
    """把 src_730 中选定类别的文件写入目标账号，写入前备份目标原文件。"""
    if runtime_state()["cs2"] and not force:
        raise RuntimeError("CS2 正在运行，请完全退出游戏后重试")

    files = list_files(src_730, cats)
    if not files:
        raise RuntimeError("源账号在所选的类别下没有可复制的文件")

    backup_root = make_backup_dir("copy", note)
    entries = []
    failed = []
    for target_id in target_ids:
        _, target_730 = find_account(steam_root, target_id)
        entries.extend(backup_account_files(backup_root, target_id, target_730, [r for r, _ in files]))
        for rel, src in files:
            dst = os.path.join(target_730, rel.replace("/", os.sep))
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
            except OSError as exc:
                failed.append({"account": target_id, "rel": rel, "error": str(exc)})
                log("写入失败 %s / %s：%s" % (target_id, rel, exc), "error")
        log("已写入账号 %s，共 %d 个文件" % (target_id, len(files)))

    write_manifest(backup_root, {
        "type": kind,
        "note": note,
        "source": {"id": os.path.basename(os.path.dirname(src_730)), "path": src_730},
        "targets": list(target_ids),
        "categories": list(cats),
        "entries": entries,
        "failed": failed,
        "backup_dir": backup_root,
    })
    prune_backups()
    return {
        "backup_dir": backup_root,
        "backup_id": os.path.basename(backup_root),
        "files_per_target": len(files),
        "targets": len(target_ids),
        "failed": failed,
        "log": newer_logs(0)[-12:],
    }


def preview_copy(steam_root, source_id, target_ids, cats):
    _, src_730 = find_account(steam_root, source_id)
    files = list_files(src_730, cats)
    rows = []
    for target_id in target_ids:
        if target_id == source_id:
            continue
        _, target_730 = find_account(steam_root, target_id)
        overwrite = 0
        create = 0
        bytes_new = 0
        for rel, src in files:
            dst = os.path.join(target_730, rel.replace("/", os.sep))
            if os.path.isfile(dst):
                overwrite += 1
            else:
                create += 1
            bytes_new += os.path.getsize(src)
        rows.append({
            "id": target_id,
            "overwrite": overwrite,
            "create": create,
            "bytes": bytes_new,
            "size": human_size(bytes_new),
        })
    return {
        "source_files": len(files),
        "source_size": human_size(sum(os.path.getsize(p) for _, p in files)),
        "targets": rows,
        "runtime": runtime_state(),
    }


# ---------------------------------------------------------------- 还原

def restore_backup(backup_id, target_ids=None, force=False):
    path = os.path.join(BACKUP_DIR, os.path.basename(backup_id))
    manifest = read_json(os.path.join(path, "manifest.json"), None)
    if not manifest:
        raise RuntimeError("备份清单缺失，无法还原")
    if runtime_state()["cs2"] and not force:
        raise RuntimeError("CS2 正在运行，请完全退出游戏后重试")

    steam_root = detect_steam()["root"]
    entries = manifest.get("entries", [])
    if target_ids:
        entries = [e for e in entries if e["account"] in target_ids]
    if not entries:
        raise RuntimeError("该备份没有可还原的记录")

    safety = make_backup_dir("prerestore", "还原前快照")
    safety_entries = []
    restored = 0
    removed = 0
    failed = []
    for entry in entries:
        account_id = entry["account"]
        try:
            _, acc_730 = find_account(steam_root, account_id)
        except ValueError:
            failed.append({"account": account_id, "error": "账号在本机不存在"})
            continue
        dst = os.path.join(acc_730, entry["rel"].replace("/", os.sep))
        try:
            if entry.get("existed"):
                src = os.path.join(path, account_id, "730", entry["rel"].replace("/", os.sep))
                if not os.path.isfile(src):
                    failed.append({"account": account_id, "rel": entry["rel"], "error": "备份文件缺失"})
                    continue
                if os.path.isfile(dst):
                    snap = os.path.join(safety, account_id, "730", entry["rel"].replace("/", os.sep))
                    os.makedirs(os.path.dirname(snap), exist_ok=True)
                    shutil.copy2(dst, snap)
                    safety_entries.append({
                        "account": account_id, "rel": entry["rel"],
                        "existed": True, "bytes": os.path.getsize(snap),
                    })
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                restored += 1
            else:
                if os.path.isfile(dst):
                    os.remove(dst)
                    removed += 1
        except OSError as exc:
            failed.append({"account": account_id, "rel": entry["rel"], "error": str(exc)})
    log("还原备份 %s：回写 %d，删除新增 %d" % (backup_id, restored, removed))
    write_manifest(safety, {
        "type": "prerestore",
        "note": "还原前快照，用于回滚本次还原",
        "source": {"id": os.path.basename(path)},
        "targets": sorted({e["account"] for e in safety_entries}),
        "categories": [],
        "entries": safety_entries,
    })
    return {
        "restored": restored,
        "removed": removed,
        "failed": failed,
        "safety_backup": os.path.basename(safety),
        "log": newer_logs(0)[-12:],
    }


# ---------------------------------------------------------------- 导入导出

def safe_extract(zip_path, dest):
    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.infolist():
            name = member.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise RuntimeError("压缩包包含非法路径：%s" % name)
        zf.extractall(dest)


def export_package(steam_root, account_ids, cats):
    """生成设置包，按 accounts/<id>/730/<相对路径> 组织，附带清单。"""
    os.makedirs(EXPORT_DIR, exist_ok=True)
    accounts = {a["id"]: a for a in scan_accounts(steam_root)}
    stamp = timestamp()
    name = "CS2备份_%s_%d账号.zip" % (stamp, len(account_ids))
    out_path = os.path.join(EXPORT_DIR, name)
    csgo = find_cs2_dir(steam_root)
    manifest = {
        "type": "package",
        "version": APP_VERSION,
        "created": datetime.now().isoformat(timespec="seconds"),
        "categories": list(cats),
        "accounts": [],
        "entries": [],
    }
    count = 0
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for account_id in account_ids:
            meta = accounts.get(account_id)
            if not meta:
                continue
            _, acc_730 = find_account(steam_root, account_id)
            files = list_files(acc_730, cats)
            if not files:
                continue
            manifest["accounts"].append({
                "id": account_id,
                "steamid64": meta["steamid64"],
                "login": meta["login"],
                "persona": meta["persona"],
            })
            for rel, path in files:
                zf.write(path, "accounts/%s/730/%s" % (account_id, rel))
                manifest["entries"].append({"account": account_id, "rel": rel})
                count += 1
        # 游戏目录中的自定义 cfg 属于整机共享资源，单独归档
        for path in game_cfg_files(csgo):
            zf.writestr("game_cfg/%s" % os.path.basename(path), open(path, "rb").read())
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    log("导出设置包 %s，%d 个文件，%s" % (name, count, human_size(os.path.getsize(out_path))))
    return {
        "name": name,
        "path": out_path,
        "bytes": os.path.getsize(out_path),
        "size": human_size(os.path.getsize(out_path)),
        "files": count,
        "accounts": len(manifest["accounts"]),
        "game_cfg": len(game_cfg_files(csgo)),
    }


def import_package(zip_path, mode, targets, cats, force, restore_game_cfg=False):
    """mode=apply 时把包内首个账号作为源写入目标账号；mode=restore 时按原账号回灌。"""
    tmp = tempfile.mkdtemp(prefix="cs2am_")
    try:
        safe_extract(zip_path, tmp)
        manifest = read_json(os.path.join(tmp, "manifest.json"), {})
        acc_root = os.path.join(tmp, "accounts")
        if not os.path.isdir(acc_root):
            raise RuntimeError("设置包结构不正确，缺少 accounts 目录")
        packed = sorted(d for d in os.listdir(acc_root) if os.path.isdir(os.path.join(acc_root, d)))
        if not packed:
            raise RuntimeError("设置包内没有账号数据")

        steam_root = detect_steam()["root"]
        result = {"mode": mode, "applied": [], "skipped": [], "failed": []}

        if mode == "apply":
            if not targets:
                raise RuntimeError("请选择要写入的目标账号")
            for account_id in packed:
                src_730 = os.path.join(acc_root, account_id, "730")
                use_cats = cats or manifest.get("categories") or ["settings", "keys", "video", "loadout"]
                res = apply_tree(src_730, targets, use_cats, steam_root, "导入设置包", force, kind="import")
                result["applied"] = res
                result["source_account"] = account_id
                break
        else:
            if runtime_state()["cs2"] and not force:
                raise RuntimeError("CS2 正在运行，请完全退出游戏后重试")
            available = {a["id"] for a in scan_accounts(steam_root)}
            use_cats = cats or manifest.get("categories") or ["settings", "keys", "video", "loadout"]
            backup_root = make_backup_dir("import", "导入前备份")
            entries = []
            for account_id in packed:
                if account_id not in available:
                    result["skipped"].append({"account": account_id, "reason": "本机不存在该账号"})
                    continue
                src_730 = os.path.join(acc_root, account_id, "730")
                _, target_730 = find_account(steam_root, account_id)
                files = list_files(src_730, use_cats)
                entries.extend(backup_account_files(backup_root, account_id, target_730, [r for r, _ in files]))
                for rel, src in files:
                    dst = os.path.join(target_730, rel.replace("/", os.sep))
                    try:
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        shutil.copy2(src, dst)
                    except OSError as exc:
                        result["failed"].append({"account": account_id, "rel": rel, "error": str(exc)})
                result["applied"].append({"account": account_id, "files": len(files)})
                log("导入还原账号 %s，%d 个文件" % (account_id, len(files)))
            write_manifest(backup_root, {
                "type": "import",
                "note": "导入前备份",
                "source": {"id": "package"},
                "targets": [a["account"] for a in result["applied"]],
                "categories": list(use_cats),
                "entries": entries,
            })

        if restore_game_cfg and os.path.isdir(os.path.join(tmp, "game_cfg")):
            csgo = find_cs2_dir(steam_root)
            if not csgo:
                result["game_cfg"] = "未找到 CS2 目录，已跳过"
            else:
                cfg_dir = os.path.join(csgo, "cfg")
                done = 0
                for name in os.listdir(os.path.join(tmp, "game_cfg")):
                    src = os.path.join(tmp, "game_cfg", name)
                    if not os.path.isfile(src):
                        continue
                    dst = os.path.join(cfg_dir, name)
                    if os.path.isfile(dst):
                        shutil.copy2(dst, dst + ".importbak")
                    shutil.copy2(src, dst)
                    done += 1
                result["game_cfg"] = "已恢复 %d 个自定义 cfg（原文件存为 .importbak）" % done
                log(result["game_cfg"])
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 静音名单

def clear_voice_ban(target_ids=None):
    """把每个账号的 voice_ban.dt 清空为空文件，保留文件本身。"""
    found_steam = detect_steam()["root"]
    if not found_steam:
        raise RuntimeError("未能定位 Steam 目录")
    userdata = os.path.join(found_steam, "userdata")
    runtime = runtime_state()
    results = []
    for entry in sorted(os.scandir(userdata), key=lambda e: e.name):
        if not entry.is_dir() or not re.fullmatch(r"\d+", entry.name) or entry.name == "0":
            continue
        if target_ids and entry.name not in target_ids:
            continue
        candidates = [
            os.path.join(entry.path, "730", "remote", "voice_ban.dt"),
            os.path.join(entry.path, "730", "local", "voice_ban.dt"),
        ]
        for path in candidates:
            if not os.path.isfile(path):
                continue
            before = os.path.getsize(path)
            item = {"account": entry.name, "path": path, "before": before, "after": before, "ok": False}
            try:
                # 以读写方式打开并截断，文件句柄与文件本身均保留
                with open(path, "r+b") as fh:
                    fh.truncate(0)
                item["after"] = os.path.getsize(path)
                item["ok"] = item["after"] == 0
            except OSError as exc:
                item["error"] = str(exc)
            results.append(item)
    changed = [r for r in results if r["ok"]]
    log("语音封禁记录处理完成：命中 %d 个文件，其中 %d 个已清空" % (len(results), len(changed)))
    return {
        "results": results,
        "hit": len(results),
        "cleared": len(changed),
        "already_empty": len([r for r in results if r["before"] == 0]),
        "runtime": runtime,
        "param": "-worldwide",
    }


# ---------------------------------------------------------------- 账号删除

def recycle_directory(path):
    """把目录移入回收站，失败时返回 False 由调用方决定后续处理。"""
    script = (
        "Add-Type -AssemblyName Microsoft.VisualBasic; "
        "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory('%s','OnlyErrorDialogs','SendToRecycleBin')"
        % path.replace("'", "''")
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, timeout=45, creationflags=0x08000000,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return not os.path.exists(path)


def delete_account_data(steam_root, account_id):
    """移除某账号在本机的 CS2 数据（730 目录），删除前留一份快照。"""
    if runtime_state()["cs2"]:
        raise RuntimeError("CS2 正在运行，请先退出游戏")
    _, acc_730 = find_account(steam_root, account_id)

    backup_root = make_backup_dir("delete", "删除前快照")
    shutil.copytree(acc_730, os.path.join(backup_root, account_id, "730"))
    write_manifest(backup_root, {
        "type": "delete",
        "note": "删除账号前的完整快照",
        "source": {"id": account_id},
        "targets": [account_id],
        "categories": [c["id"] for c in CATEGORIES],
        "entries": [],
    })

    moved = recycle_directory(acc_730)
    if not moved and os.path.exists(acc_730):
        # 回收站不可用时把目录移入隔离区，保持可恢复
        quarantine = os.path.join(BACKUP_DIR, "deleted")
        os.makedirs(quarantine, exist_ok=True)
        target = os.path.join(quarantine, "%s_%s_730" % (timestamp(), account_id))
        shutil.move(acc_730, target)
        method = "quarantine"
        location = target
    else:
        method = "recycle"
        location = acc_730

    log("已删除账号 %s 的 CS2 数据（%s）" % (account_id, "回收站" if method == "recycle" else "隔离区"))
    return {
        "account": account_id,
        "method": method,
        "location": location,
        "snapshot": os.path.basename(backup_root),
    }


# ---------------------------------------------------------------- HTTP 服务

class ApiError(Exception):
    def __init__(self, message, status=400, code=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


class Handler(BaseHTTPRequestHandler):
    server_version = "CS2AccountManager/" + APP_VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # -- 工具 ------------------------------------------------------
    def send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # 页面刷新或关闭导致连接中断，属于正常现象
            self.close_connection = True

    def send_file(self, path, download_name=None):
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            self.send_json({"ok": False, "error": "文件不存在"}, 404)
            return
        try:
            self.send_response(200)
            ctype = "application/octet-stream" if download_name else guess_type(path)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if download_name:
                quoted = urllib.parse.quote(download_name)
                self.send_header(
                    "Content-Disposition",
                    "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (download_name.encode("ascii", "ignore").decode() or "backup.zip", quoted),
                )
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD:
            raise ApiError("请求体过大", 413)
        return self.rfile.read(length) if length else b""

    def read_json_body(self):
        """只读取一次请求体，原始字节留作文件上传使用。"""
        raw = self.read_body()
        self.raw_body = raw
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError("请求体不是有效 JSON")
        if not isinstance(data, dict):
            raise ApiError("请求体格式不正确")
        return data

    def origin_ok(self):
        """写操作只接受本页面发起的请求。"""
        origin = self.headers.get("Origin")
        if origin:
            host = self.headers.get("Host", "")
            if origin not in ("http://%s" % host, "https://%s" % host, "http://127.0.0.1:%d" % self.server.server_port,
                              "http://localhost:%d" % self.server.server_port):
                return False
        return True

    # -- 路由 ------------------------------------------------------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/api/state":
                self.send_json({"ok": True, "data": state_payload()})
                return
            if path == "/api/logs":
                since = int(query.get("since", ["0"])[0] or 0)
                self.send_json({"ok": True, "logs": newer_logs(since)})
                return
            if path == "/api/backups":
                self.send_json({"ok": True, "backups": list_backups()})
                return
            if path == "/api/files":
                account = query.get("account", [""])[0]
                root = detect_steam()["root"]
                if not root:
                    raise ApiError("未找到 Steam 目录")
                _, acc_730 = find_account(root, account)
                seen = {}
                for cat in CATEGORIES:
                    for rel, full in list_files(acc_730, [cat["id"]]):
                        if rel not in seen:
                            seen[rel] = {"rel": rel, "bytes": os.path.getsize(full), "cat": cat["id"]}
                self.send_json({"ok": True, "files": sorted(seen.values(), key=lambda x: x["rel"])})
                return
            if path == "/api/exports":
                items = []
                if os.path.isdir(EXPORT_DIR):
                    for name in sorted(os.listdir(EXPORT_DIR), reverse=True):
                        full = os.path.join(EXPORT_DIR, name)
                        if os.path.isfile(full):
                            items.append({"name": name, "bytes": os.path.getsize(full),
                                          "size": human_size(os.path.getsize(full)),
                                          "time": datetime.fromtimestamp(os.path.getmtime(full)).strftime("%Y-%m-%d %H:%M")})
                self.send_json({"ok": True, "items": items})
                return
            if path == "/api/download":
                name = os.path.basename(query.get("name", [""])[0])
                full = os.path.join(EXPORT_DIR, name)
                if not name or not os.path.isfile(full):
                    raise ApiError("导出文件不存在", 404)
                self.send_file(full, name)
                return
            self.serve_static(path)
        except ApiError as exc:
            self.send_json({"ok": False, "error": exc.message, "code": exc.code}, exc.status)
        except Exception as exc:  # 兜底，保证接口始终有结构化响应
            if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
                self.close_connection = True
                return
            log("接口异常：%s" % traceback.format_exc(limit=3), "error")
            self.send_json({"ok": False, "error": "%s" % exc}, 500)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if not self.origin_ok():
                raise ApiError("拒绝跨站请求", 403)

            # 设置包上传走原始字节通道，文件名由查询参数给出
            if path == "/api/upload":
                name = os.path.basename(urllib.parse.unquote(query.get("name", ["upload.zip"])[0]))
                if not name.lower().endswith(".zip"):
                    raise ApiError("只接受 zip 格式的设置包")
                raw = self.read_body()
                if not raw:
                    raise ApiError("文件内容为空")
                os.makedirs(EXPORT_DIR, exist_ok=True)
                target = os.path.join(EXPORT_DIR, name)
                with open(target, "wb") as fh:
                    fh.write(raw)
                log("已导入设置包文件 %s（%s）" % (name, human_size(len(raw))))
                self.send_json({"ok": True, "data": {"name": name, "size": human_size(len(raw))}})
                return

            data = self.read_json_body()

            if path == "/api/detect":
                root = (data.get("steam_root") or "").strip().strip('"')
                cfg = load_config()
                if root:
                    if not looks_like_steam(os.path.normpath(root)):
                        raise ApiError("该目录不是有效的 Steam 根目录（应包含 config 与 userdata）")
                    cfg["steam_root"] = os.path.normpath(root)
                    save_config(cfg)
                    log("Steam 目录已设置为 %s" % cfg["steam_root"])
                else:
                    cfg.pop("steam_root", None)
                    save_config(cfg)
                    log("已恢复自动检测 Steam 目录")
                self.send_json({"ok": True, "data": state_payload()})
                return

            steam_root = detect_steam()["root"]
            if not steam_root:
                raise ApiError("未找到 Steam 目录，请手动指定")

            if path == "/api/preview":
                res = preview_copy(
                    steam_root,
                    str(data.get("source") or ""),
                    [str(x) for x in data.get("targets") or []],
                    [str(x) for x in data.get("categories") or []],
                )
                self.send_json({"ok": True, "data": res})
                return

            if path == "/api/copy":
                source = str(data.get("source") or "")
                targets = [str(x) for x in data.get("targets") or [] if str(x) != source]
                cats = [str(x) for x in data.get("categories") or []]
                if not source:
                    raise ApiError("请选择源账号")
                if not targets:
                    raise ApiError("请至少选择一个目标账号")
                if not cats:
                    raise ApiError("请至少选择一个设置类别")
                _, src_730 = find_account(steam_root, source)
                res = apply_tree(src_730, targets, cats, steam_root, "账号设置同步", bool(data.get("force")))
                self.send_json({"ok": True, "data": res})
                return

            if path == "/api/export":
                accounts = [str(x) for x in data.get("accounts") or []]
                cats = [str(x) for x in data.get("categories") or []]
                if not accounts:
                    raise ApiError("请选择要导出的账号")
                if not cats:
                    raise ApiError("请至少选择一个设置类别")
                res = export_package(steam_root, accounts, cats)
                self.send_json({"ok": True, "data": res})
                return

            if path == "/api/import":
                name = os.path.basename(str(data.get("name") or ""))
                if not name:
                    raise ApiError("请选择设置包")
                full = os.path.join(EXPORT_DIR, name)
                if not os.path.isfile(full):
                    raise ApiError("设置包不存在", 404)
                mode = "restore" if data.get("mode") == "restore" else "apply"
                res = import_package(
                    full, mode,
                    [str(x) for x in data.get("targets") or []],
                    [str(x) for x in data.get("categories") or []],
                    bool(data.get("force")),
                    bool(data.get("restore_game_cfg")),
                )
                self.send_json({"ok": True, "data": res})
                return

            if path == "/api/voiceban":
                targets = [str(x) for x in data.get("targets") or []] or None
                res = clear_voice_ban(targets)
                self.send_json({"ok": True, "data": res})
                return

            if path == "/api/restore":
                res = restore_backup(str(data.get("id") or ""), [str(x) for x in data.get("targets") or []] or None,
                                     bool(data.get("force")))
                self.send_json({"ok": True, "data": res})
                return

            if path == "/api/account/delete":
                res = delete_account_data(steam_root, str(data.get("account") or ""))
                self.send_json({"ok": True, "data": res})
                return

            if path == "/api/reveal":
                which = str(data.get("which") or "")
                mapping = {"backups": BACKUP_DIR, "exports": EXPORT_DIR, "app": APP_DIR, "logs": LOG_DIR}
                folder = mapping.get(which)
                if not folder:
                    raise ApiError("目录标识无效")
                os.makedirs(folder, exist_ok=True)
                os.startfile(folder)  # noqa: S606 - 本机资源管理器定位
                self.send_json({"ok": True, "data": {"path": folder}})
                return

            if path == "/api/shutdown":
                self.send_json({"ok": True, "data": {"message": "服务已停止"}})
                threading.Timer(0.4, self.server.shutdown).start()
                return

            raise ApiError("接口不存在", 404)
        except ApiError as exc:
            self.send_json({"ok": False, "error": exc.message, "code": exc.code}, exc.status)
        except RuntimeError as exc:
            log("操作被拒绝：%s" % exc, "warn")
            self.send_json({"ok": False, "error": str(exc), "code": "BLOCKED"}, 409)
        except ValueError as exc:
            self.send_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
                self.close_connection = True
                return
            log("操作异常：%s" % traceback.format_exc(limit=4), "error")
            self.send_json({"ok": False, "error": "%s" % exc}, 500)

    # -- 静态文件 --------------------------------------------------
    def serve_static(self, path):
        if path in ("/", ""):
            path = "/index.html"
        rel = path.lstrip("/")
        full = os.path.normpath(os.path.join(WEB_DIR, rel))
        if not full.startswith(os.path.normpath(WEB_DIR)) or not os.path.isfile(full):
            self.send_json({"ok": False, "error": "页面不存在"}, 404)
            return
        self.send_file(full)


def guess_type(path):
    ext = os.path.splitext(path)[1].lower()
    return {
        ".html": "text/html; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml",
        ".json": "application/json; charset=utf-8",
        ".png": "image/png",
        ".ico": "image/x-icon",
        ".woff2": "font/woff2",
    }.get(ext, "application/octet-stream")


def pick_port(start):
    for port in range(start, start + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return start


def already_running(port):
    """同端口已有实例时直接复用该实例。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/state" % port, timeout=1.2) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            return bool(payload.get("data", {}).get("version"))
    except (OSError, ValueError):
        return False


def main():
    for folder in (BACKUP_DIR, EXPORT_DIR, LOG_DIR):
        os.makedirs(folder, exist_ok=True)
    port = DEFAULT_PORT
    for index, arg in enumerate(sys.argv):
        if arg == "--port" and index + 1 < len(sys.argv):
            port = int(sys.argv[index + 1])
    if already_running(port):
        url = "http://127.0.0.1:%d" % port
        print("已有实例在运行：%s" % url)
        webbrowser.open(url)
        return
    port = pick_port(port)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    url = "http://127.0.0.1:%d" % port
    log("%s v%s 已启动，端口 %d" % (APP_NAME, APP_VERSION, port))
    log("Steam 目录：%s" % (detect_steam()["root"] or "未检测到"))
    if "--open" in sys.argv or len(sys.argv) == 1:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    print("%s 已启动：%s" % (APP_NAME, url))
    pid_path = os.path.join(LOG_DIR, "server.pid")
    try:
        with open(pid_path, "w", encoding="ascii") as fh:
            fh.write(str(os.getpid()))
    except OSError:
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            if os.path.isfile(pid_path):
                with open(pid_path, "r", encoding="ascii") as fh:
                    if fh.read().strip() == str(os.getpid()):
                        os.remove(pid_path)
        except OSError:
            pass
        log("服务已停止")


if __name__ == "__main__":
    main()
