#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""C老师｜新媒体内容生产与运营管理系统（测试版）
零依赖：Python 3.12 标准库 http.server + sqlite3。
环境变量：ADMIN_PASSWORD（首次初始化管理员密码）、DATA_DIR、PORT、HOST、SITE_ORIGIN、ICP_FILING、WECOM_SOCKET
"""
import hashlib, hmac, html as _html, io, json, os, re, secrets, shutil, sqlite3, threading, time, zipfile
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from urllib.parse import urlparse, parse_qs
import urllib.request, urllib.error

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "media_center.db")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
PORT = int(os.environ.get("PORT", "18743"))
HOST = os.environ.get("HOST", "127.0.0.1")
SITE_ORIGIN = os.environ.get("SITE_ORIGIN", "https://example.com").rstrip("/")
ICP_FILING = os.environ.get("ICP_FILING", "")
LOCK = threading.Lock()
_ACTOR = threading.local()  # NOTIFY_SENT_V1: 当前请求账号，notify() 据此记录发送人
SESSIONS = {}
LOGIN_FAILS = {}

# TOPIC_LIBRARY_V1: 选题库(topic)为源头，四平台内容由选题分发生成
BOARDS = {"topic": "选题库", "douyin": "抖音视频", "channels": "微信视频号", "wechat": "微信公众号", "xhs": "小红书视频"}
PLATFORMS = ["douyin", "channels", "xhs", "wechat"]
BOARD_PREFIX = {"douyin": "DY", "channels": "SPH", "wechat": "WX", "xhs": "XHS"}
DOUYIN_TYPES = {"L": "流量", "R": "人设", "Z": "专业", "H": "获客", "G": "公转私"}
STAGES = ["待讨论", "已确定", "创作中", "待审核", "待修改", "待拍摄/制作", "待发布", "已发布", "待复盘", "已完成", "暂缓", "已淘汰"]
TRANSITIONS = {
    "待讨论": ["已确定", "暂缓", "已淘汰"],
    "已确定": ["创作中", "待审核", "待修改", "待发布", "暂缓", "已淘汰"],
    "创作中": ["待审核", "待修改", "待发布", "暂缓", "已淘汰"],
    "待审核": ["待修改", "待拍摄/制作", "待发布", "暂缓"],
    "待修改": ["创作中", "待审核", "待发布", "暂缓", "已淘汰"],
    "待拍摄/制作": ["待审核", "待修改", "待发布", "暂缓"],
    "待发布": ["待审核", "待修改", "暂缓"],
    "已发布": ["待复盘"],
    "待复盘": ["已完成"],
    "已完成": [],
    "暂缓": ["待讨论", "已确定", "创作中", "已淘汰"],
    "已淘汰": ["待讨论"],
}
REVIEW_ITEMS = ["开头与受众", "观点与结构", "事实与专业", "违禁词与平台合规", "涉政及敏感"]
METRIC_FIELDS = ["exposure", "plays", "reads", "likes", "comments", "favorites", "shares", "wow", "new_followers", "consultations"]
DETAIL_KEYS = ["benchmark_url", "benchmark_stats", "benchmark", "original_script", "deconstruct", "viewpoint", "script", "cover", "production", "publish_note", "final_url", "final_code", "is_shot", "actual_shot_date", "actual_publish_time", "historical_feishu", "imported_feishu", "deconstruct_by_id", "deconstruct_at", "script_by_id", "script_at", "shot_by_id", "final_by_id", "final_at", "autosave_v"]  # STATS_V2 + AUTOSAVE_V1 版本号防覆盖

def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def hash_password(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000)
    return f"pbkdf2${salt}${dk.hex()}"

def verify_password(pw, stored):
    try:
        _, salt, _ = stored.split("$")
        return hmac.compare_digest(hash_password(pw, salt), stored)
    except Exception:
        return False

def content_hash(c):
    d = c.get("detail") or {}
    raw = "\x1f".join([c.get("title") or "", d.get("script") or "", d.get("cover") or ""])
    return hashlib.sha256(raw.encode()).hexdigest()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS counters(prefix TEXT PRIMARY KEY, next_no INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS contents(
 id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE, board TEXT, type TEXT, title TEXT,
 direction TEXT, audience TEXT, priority TEXT DEFAULT 'P1', owner TEXT, stage TEXT,
 shoot_date TEXT, publish_date TEXT, parent_id INTEGER, sync_targets TEXT DEFAULT '[]',
 detail TEXT DEFAULT '{}', is_test INTEGER DEFAULT 0, pause_reason TEXT,
 created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS reviews(
 id INTEGER PRIMARY KEY AUTOINCREMENT, content_id INTEGER, gate TEXT, conclusion TEXT,
 items TEXT DEFAULT '[]', snapshot_hash TEXT, note TEXT, reviewer TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS publications(
 id INTEGER PRIMARY KEY AUTOINCREMENT, content_id INTEGER, platform TEXT, account TEXT,
 status TEXT DEFAULT '计划', planned_date TEXT, actual_date TEXT, url TEXT,
 created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS metrics(
 id INTEGER PRIMARY KEY AUTOINCREMENT, publication_id INTEGER, kind TEXT, due_date TEXT,
 recorded_at TEXT, data TEXT DEFAULT '{}', ignored INTEGER DEFAULT 0,
 notified_at TEXT,
 UNIQUE(publication_id, kind));
CREATE TABLE IF NOT EXISTS meetings(
 id INTEGER PRIMARY KEY AUTOINCREMENT, meet_date TEXT, title TEXT, attendees TEXT,
 status TEXT DEFAULT '待开', notes TEXT DEFAULT '', minutes TEXT DEFAULT '',
 is_test INTEGER DEFAULT 0, created_at TEXT);
CREATE TABLE IF NOT EXISTS meeting_items(
 id INTEGER PRIMARY KEY AUTOINCREMENT, meeting_id INTEGER, content_id INTEGER,
 decision TEXT, reason TEXT, decided_at TEXT, UNIQUE(meeting_id, content_id));
CREATE TABLE IF NOT EXISTS trash(
 id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, payload TEXT DEFAULT '{}',
 deleted_at TEXT);
CREATE TABLE IF NOT EXISTS retros(
 id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, content_id INTEGER, layers TEXT DEFAULT '{}',
 actions TEXT DEFAULT '', created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS notifications(
 id INTEGER PRIMARY KEY AUTOINCREMENT, content_id INTEGER, owner TEXT, type TEXT,
 title TEXT, body TEXT DEFAULT '', is_read INTEGER DEFAULT 0, created_at TEXT,
 owner_id INTEGER, metric_id INTEGER, sender_id INTEGER, sender_name TEXT, read_at TEXT);
CREATE TABLE IF NOT EXISTS users(
 id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, display_name TEXT,
 role TEXT DEFAULT '编辑', password_hash TEXT, created_at TEXT, disabled INTEGER DEFAULT 0,
 deleted_at TEXT, deleted_by_id INTEGER, deleted_by_name TEXT, last_login_at TEXT);
CREATE TABLE IF NOT EXISTS user_deletions(
 id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT, display_name TEXT,
 role TEXT, deleted_by_id INTEGER, deleted_by_name TEXT, deleted_at TEXT,
 restored_at TEXT, restored_by_id INTEGER, restored_by_name TEXT, wecom_subjects TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS resources(
 id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, title TEXT, body TEXT,
 created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS tools(
 id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, url TEXT,
 description TEXT DEFAULT '', category TEXT DEFAULT '常用',
 sort_order INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS activity_log(
 id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id INTEGER, actor_name TEXT,
 action TEXT, content_id INTEGER, code TEXT, title TEXT,
 note TEXT DEFAULT '', created_at TEXT);
"""

SOPS = [
 ("视频拆解提示词", "请拆解这条对标视频：1）目标受众与痛点；2）开头3秒钩子；3）观点与论证结构；4）案例与证据；5）结尾转化动作；6）可借鉴点与不可复制的表达。不得编造事实，无法核实的信息标注「待核实」。\n\n【AI生成必须人工确认，不得直接视为审核通过或发布】"),
 ("视频仿写提示词", "基于拆解结构和C老师提供的真实观点/语料，仿写一条新脚本：保留结构逻辑，不复制原句和标志性表达；开头给出受众和问题，中间观点+案例，结尾给出明确行动。不得虚构教学案例、数据或个人经历。\n\n【AI生成必须人工确认，不得直接视为审核通过或发布】"),
 ("视频审核提示词", "按五项审核脚本：开头与受众、观点与结构、事实与专业、违禁词与平台合规、涉政及敏感。每项给出通过/待修改/待核实/不通过，并列问题原文、风险原因、修改建议。教育培训类不得夸大效果、不得焦虑营销、不得承诺结果。\n\n【AI生成必须人工确认，不得直接视为审核通过或发布】"),
 ("公众号原创提示词", "根据当天视频的核心观点写公众号文章：标题不标题党，开头切入家长/学生真实场景，主体分小标题展开，案例只能用已提供的真实素材，结尾给出可执行建议。不得编造事实与数据。\n\n【AI生成必须人工确认，不得直接视为审核通过或发布】"),
 ("公众号拆解提示词", "拆解这篇对标文章：选题角度、标题结构、开头、论证链、案例、排版节奏、转化位置，以及可借鉴与不可复制之处。无法核实的信息标注「待核实」。\n\n【AI生成必须人工确认，不得直接视为审核通过或发布】"),
 ("公众号仿写提示词", "按拆解结构仿写文章，换入C老师真实观点与素材，不复制原文表达；保持事实准确，敏感表述降风险处理。\n\n【AI生成必须人工确认，不得直接视为审核通过或发布】"),
 ("原文对照检查", "逐段对照仿写稿与原文，标出高度相似的句子、结构雷同处和标志性表达，给出改写建议，确保不是洗稿。\n\n【AI生成必须人工确认，不得直接视为审核通过或发布】"),
 ("微信审核提示词", "按五项审核公众号文章：开头与受众、观点与结构、事实与专业、违禁词与平台合规、涉政及敏感；另查图片版权、未成年人隐私、夸大宣传。每项给结论与修改建议。\n\n【AI生成必须人工确认，不得直接视为审核通过或发布】"),
 ("深度复盘提示词", "按五层复盘：主观感受、客观事实（引用24h/7d/30d数据）、背后原因、底层模型/方法论、能力建设；最后给出改进行动、负责人、截止日期和验证方式。数据缺失处标注，不推测为事实。\n\n【AI生成必须人工确认，不得直接视为审核通过或发布】"),
]

def rowdict(r):
    if r is None:
        return None
    d = dict(r)
    for k in ("detail", "sync_targets", "items", "data", "layers", "payload"):
        if k in d and isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k] or ("[]" if k in ("sync_targets", "items") else "{}"))
            except Exception:
                d[k] = [] if k in ("sync_targets", "items") else {}
    return d

def get_setting(conn, key, default=None):
    r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default

def set_setting(conn, key, value):
    conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

# USERS_V1: 多账号登录（管理员/编辑/验收/只读），兼容旧单管理员密码
USER_ROLES = ["管理员", "编辑", "验收", "只读"]

def ensure_users(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS users(
     id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, display_name TEXT,
     role TEXT DEFAULT '编辑', password_hash TEXT, created_at TEXT, disabled INTEGER DEFAULT 0,
     deleted_at TEXT, deleted_by_id INTEGER, deleted_by_name TEXT, last_login_at TEXT)""")
    cols={r[1] for r in conn.execute("PRAGMA table_info(users)")}
    for col,typ in (("deleted_at","TEXT"),("deleted_by_id","INTEGER"),("deleted_by_name","TEXT"),("last_login_at","TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
    # LAST_LOGIN_V1: 用现存会话创建时间回填最近登录（之后每次登录实时更新）
    ensure_sessions(conn)
    conn.execute("""UPDATE users SET last_login_at=(SELECT MAX(created_at) FROM sessions WHERE sessions.user_id=users.id)
     WHERE last_login_at IS NULL AND EXISTS(SELECT 1 FROM sessions WHERE sessions.user_id=users.id)""")
    ensure_user_deletions(conn)

def ensure_user_deletions(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS user_deletions(
     id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT, display_name TEXT,
     role TEXT, deleted_by_id INTEGER, deleted_by_name TEXT, deleted_at TEXT,
     restored_at TEXT, restored_by_id INTEGER, restored_by_name TEXT, wecom_subjects TEXT DEFAULT '[]')""")

def public_user(r):
    if not r:
        return None
    d = dict(r)
    return {k: d.get(k) for k in ("id", "username", "display_name", "role", "created_at", "disabled", "deleted_at", "last_login_at")}


# REMEMBER_LOGIN_V1: 会话持久化到数据库（只存 token 哈希），重启不掉线，30天有效
SESSION_TTL = 30 * 24 * 3600
def ensure_sessions(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS sessions(
     token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
     expires_at REAL NOT NULL, created_at TEXT)""")
def _token_hash(token):
    return hashlib.sha256((token or "").encode()).hexdigest()
def create_db_session(conn, token, user_id):
    ensure_sessions(conn)
    conn.execute("DELETE FROM sessions WHERE expires_at<=?", (time.time(),))
    ts = now()
    conn.execute("INSERT OR REPLACE INTO sessions(token_hash,user_id,expires_at,created_at) VALUES(?,?,?,?)",
                 (_token_hash(token), user_id, time.time() + SESSION_TTL, ts))
    ensure_users(conn)
    conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (ts, user_id))
def delete_db_session(conn, token):
    ensure_sessions(conn)
    conn.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
def db_session_user(conn, token):
    ensure_sessions(conn)
    r = conn.execute("SELECT * FROM sessions WHERE token_hash=?", (_token_hash(token),)).fetchone()
    if not r:
        return None
    if r["expires_at"] <= time.time():
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
        conn.commit()
        return None
    ensure_users(conn)
    row = conn.execute("SELECT * FROM users WHERE id=?", (r["user_id"],)).fetchone()
    if not row or row["disabled"]:
        return None
    return public_user(row)

def ensure_admin_user(conn):
    """旧 admin_hash 首次使用时自动建 admin 用户，密码沿用原管理员密码。"""
    ensure_users(conn)
    row = conn.execute("SELECT * FROM users WHERE username='admin'").fetchone()
    stored = get_setting(conn, "admin_hash")
    any_user = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    if not row and stored and not any_user:
        conn.execute("INSERT INTO users(username,display_name,role,password_hash,created_at,disabled) VALUES('admin','管理员','管理员',?,?,0)",
                     (stored, now()))
        row = conn.execute("SELECT * FROM users WHERE username='admin'").fetchone()
    return row

def list_users(conn):
    ensure_users(conn)
    wc_table(conn)
    linked={r[0] for r in conn.execute("SELECT user_id FROM media_wecom")}
    return [dict(public_user(r),wecom_linked=r["id"] in linked) for r in conn.execute("SELECT * FROM users WHERE deleted_at IS NULL ORDER BY id")]

def list_user_deletions(conn):
    ensure_users(conn)
    return [dict(r) for r in conn.execute(
        "SELECT id,user_id,username,display_name,role,deleted_by_id,deleted_by_name,deleted_at,"
        "restored_at,restored_by_id,restored_by_name FROM user_deletions ORDER BY id DESC LIMIT 100")]


# DUAL_OWNER_V1: 双负责人按账号存 id（topic_owner_id 选题 / maker_owner_id 制作），owner 文本仅兼容显示
def _table_cols(conn, table):
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except Exception:
        return set()

def acct_row(conn, uid):
    try:
        uid = int(uid)
    except Exception:
        return None
    ensure_users(conn)
    return conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

def acct_name(conn, uid):
    r = acct_row(conn, uid)
    return (r["display_name"] or "") if r else ""

def acct_id_by_name(conn, name):
    name = (name or "").strip()
    if not name:
        return None
    ensure_users(conn)
    r = conn.execute("SELECT id FROM users WHERE display_name=? ORDER BY disabled, id LIMIT 1", (name,)).fetchone()
    return r["id"] if r else None

def _legacy_default_maker_id(conn):
    """制作负责人默认：第一个编辑账号；无则第一个非老板账号。管理员可在设置里改。"""
    ensure_users(conn)
    rows = conn.execute("SELECT * FROM users WHERE disabled=0 ORDER BY id").fetchall()
    for r in rows:
        if r["role"] == "编辑":
            return r["id"]
    for r in rows:
        if "C老师" not in (r["display_name"] or "") and "老板" not in (r["display_name"] or ""):
            return r["id"]
    return rows[0]["id"] if rows else None

# REVIEW_OWNER_V1: 审核负责人按账号存 id，默认第一个非老板管理员
def _legacy_default_review_id(conn):
    """审核负责人默认：第一个非老板管理员；无则第一个账号。管理员可在设置里改。"""
    ensure_users(conn)
    rows = conn.execute("SELECT * FROM users WHERE disabled=0 ORDER BY id").fetchall()
    for r in rows:
        if r["role"] == "管理员" and "C老师" not in (r["display_name"] or "") and "老板" not in (r["display_name"] or ""):
            return r["id"]
    for r in rows:
        if r["role"] == "管理员":
            return r["id"]
    return rows[0]["id"] if rows else None

# ADMIN_ROUTING_V1: 管理员「负责人与通知设置」——默认负责人 + 每类通知推送对象 + 管理员看全部角标开关。
# 存 settings.admin_routing(JSON)，全员生效。默认值保持现状：
# 选题人=当前登录人、制作=第一个编辑、审核/数据录入=第一个非老板管理员（均可在设置里改）；
# 退回/待核实/撤销→制作、重提→审核+管理员、验收通过→选题人、会议敲定→选题人+制作、
# 已发布→C老师（每平台一条）、数据待录入→数据录入负责人；沟通类抄送C老师开，已发布/数据关。
ROUTING_NOTIFY_TYPES = ["退回修改", "待核实", "提交审核", "重新提交", "验收通过", "撤销验收",
                        "会议敲定", "已发布", "撤销发布", "数据待录入", "已录入数据"]
ROUTING_MODES = {"topic", "maker", "review", "review_admin", "topic_maker",
                 "metric", "boss", "account"}
ROUTING_DEFAULT_NOTIFY = {
    "退回修改": {"mode": "maker", "account_id": None, "cc_boss": True},
    "待核实": {"mode": "maker", "account_id": None, "cc_boss": True},
    "提交审核": {"mode": "review_admin", "account_id": None, "cc_boss": True},
    "重新提交": {"mode": "review_admin", "account_id": None, "cc_boss": True},
    "验收通过": {"mode": "topic", "account_id": None, "cc_boss": True},
    "撤销验收": {"mode": "maker", "account_id": None, "cc_boss": True},
    "会议敲定": {"mode": "topic_maker", "account_id": None, "cc_boss": True},
    "已发布": {"mode": "boss", "account_id": None, "cc_boss": False},
    "撤销发布": {"mode": "topic_maker", "account_id": None, "cc_boss": True},
    "数据待录入": {"mode": "metric", "account_id": None, "cc_boss": False},
    # DATA_ENTERED_V1: 已录入数据默认推数据录入负责人，抄送C老师看结果
    "已录入数据": {"mode": "metric", "account_id": None, "cc_boss": True},
}

def _routing_raw(conn):
    try:
        raw = json.loads(get_setting(conn, "admin_routing", "") or "{}")
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}

def _valid_acct_id(conn, uid):
    if uid in (None, "", 0, "0"):
        return None
    row = acct_row(conn, uid)
    if row and not row["disabled"]:
        return int(row["id"])
    return None

def boss_id(conn):
    ensure_users(conn)
    row = conn.execute("SELECT id FROM users WHERE display_name LIKE '%C老师%'"
                       " AND COALESCE(disabled,0)=0 ORDER BY id LIMIT 1").fetchone()
    return row["id"] if row else None

def _legacy_metric_id(conn):
    return _legacy_default_review_id(conn)

def get_admin_routing(conn):
    """生效中的设置（默认值已补齐为实际账号 id；选题人默认 None=当前登录人）。"""
    raw = _routing_raw(conn)
    d = raw.get("defaults") or {}
    defaults = {
        "topic_owner_id": _valid_acct_id(conn, d.get("topic_owner_id")),
        "maker_owner_id": _valid_acct_id(conn, d.get("maker_owner_id")) or _legacy_default_maker_id(conn),
        "review_owner_id": _valid_acct_id(conn, d.get("review_owner_id")) or _legacy_default_review_id(conn),
        "metric_owner_id": _valid_acct_id(conn, d.get("metric_owner_id")) or _legacy_metric_id(conn),
    }
    notify_cfg = {}
    raw_notify = raw.get("notify") or {}
    for t in ROUTING_NOTIFY_TYPES:
        cfg = dict(ROUTING_DEFAULT_NOTIFY[t])
        given = raw_notify.get(t) or {}
        if given.get("mode") in ROUTING_MODES:
            cfg["mode"] = given["mode"]
        cfg["account_id"] = _valid_acct_id(conn, given.get("account_id"))
        if "cc_boss" in given:
            cfg["cc_boss"] = bool(given["cc_boss"])
        notify_cfg[t] = cfg
    return {"defaults": defaults, "notify": notify_cfg,
            "admin_see_all_badges": bool(raw.get("admin_see_all_badges")),
            "wecom_push": raw.get("wecom_push", True) is not False}  # WECOM_PUSH_V1

def save_admin_routing(conn, data, actor):
    require_admin(actor)
    data = data or {}
    cur = get_admin_routing(conn)
    d = data.get("defaults") or {}
    def _pick(key, required=True):
        if key not in d:
            return cur["defaults"][key]
        uid = _valid_acct_id(conn, d.get(key))
        if required and not uid:
            raise BizError("默认负责人必须是现有启用账号")
        return uid
    defaults = {
        "topic_owner_id": _pick("topic_owner_id", required=False),
        "maker_owner_id": _pick("maker_owner_id"),
        "review_owner_id": _pick("review_owner_id"),
        "metric_owner_id": _pick("metric_owner_id"),
    }
    for key, label in (("maker_owner_id", "制作负责人"), ("review_owner_id", "审核负责人")):
        name = acct_name(conn, defaults[key])
        if "C老师" in name or "老板" in name:
            raise BizError(f"默认{label}不能选 C老师")
    given_notify = data.get("notify") or {}
    notify_cfg = {}
    for t in ROUTING_NOTIFY_TYPES:
        cfg = dict(cur["notify"][t])
        given = given_notify.get(t)
        if isinstance(given, dict):
            mode = given.get("mode", cfg["mode"])
            if mode not in ROUTING_MODES:
                raise BizError(f"「{t}」推送对象不正确")
            cfg["mode"] = mode
            if "account_id" in given:
                cfg["account_id"] = _valid_acct_id(conn, given.get("account_id"))
            if cfg["mode"] == "account" and not cfg["account_id"]:
                raise BizError(f"「{t}」选了指定账号，请再点选一个账号")
            if "cc_boss" in given:
                cfg["cc_boss"] = bool(given["cc_boss"])
        notify_cfg[t] = cfg
    payload = {"defaults": defaults, "notify": notify_cfg,
               "admin_see_all_badges": bool(data.get("admin_see_all_badges",
                                                     cur["admin_see_all_badges"])),
               "wecom_push": bool(data.get("wecom_push", cur.get("wecom_push", True)))}  # WECOM_PUSH_V1
    set_setting(conn, "admin_routing", json.dumps(payload, ensure_ascii=False))
    return {"ok": True, "admin_routing": get_admin_routing(conn)}

def default_maker_id(conn):
    return _valid_acct_id(conn, (_routing_raw(conn).get("defaults") or {}).get("maker_owner_id")) \
        or _legacy_default_maker_id(conn)

def default_review_id(conn):
    return _valid_acct_id(conn, (_routing_raw(conn).get("defaults") or {}).get("review_owner_id")) \
        or _legacy_default_review_id(conn)

def default_metric_id(conn):
    return _valid_acct_id(conn, (_routing_raw(conn).get("defaults") or {}).get("metric_owner_id")) \
        or _legacy_metric_id(conn)

def default_topic_id(conn):
    """管理员设了固定默认选题人才返回账号 id；None 表示当前登录人。"""
    return _valid_acct_id(conn, (_routing_raw(conn).get("defaults") or {}).get("topic_owner_id"))

def resolve_notify_recipients(conn, content, type_):
    """按设置解析某类通知的收件账号 id 列表（去重、只含启用账号）。"""
    cfg = get_admin_routing(conn)["notify"].get(type_)
    if not cfg:
        return None
    content = content or {}
    mode = cfg["mode"]
    ids = []
    def _add(uid):
        uid = _valid_acct_id(conn, uid)
        if uid and uid not in ids:
            ids.append(uid)
    if mode == "topic":
        _add(content.get("topic_owner_id"))
    elif mode == "maker":
        _add(content.get("maker_owner_id"))
    elif mode == "review":
        _add(content.get("review_owner_id") or default_review_id(conn))
    elif mode == "review_admin":
        _add(content.get("review_owner_id") or default_review_id(conn))
        for r in conn.execute("SELECT id FROM users WHERE role='管理员' AND COALESCE(disabled,0)=0 ORDER BY id"):
            _add(r["id"])
    elif mode == "topic_maker":
        _add(content.get("topic_owner_id"))
        _add(content.get("maker_owner_id"))
    elif mode == "metric":
        _add(default_metric_id(conn))
    elif mode == "boss":
        _add(boss_id(conn))
    elif mode == "account":
        _add(cfg.get("account_id"))
    return ids


def ensure_stats_v2(conn):
    # STATS_V2: 合理口径迁移（一次性）：飞书导入批次标记、拆解/仿写/成片完成人回填、验收人账号ID
    try:
        if get_setting(conn, "stats_v2_migrated"):
            return
    except Exception:
        return
    if "reviewer_id" not in _table_cols(conn, "reviews"):
        conn.execute("ALTER TABLE reviews ADD COLUMN reviewer_id INTEGER")
    conn.execute("UPDATE reviews SET reviewer_id=(SELECT id FROM users WHERE users.display_name=reviews.reviewer ORDER BY users.disabled, users.id LIMIT 1) WHERE reviewer_id IS NULL")
    for row in conn.execute("SELECT id,board,topic_owner_id,maker_owner_id,created_at,updated_at,detail FROM contents").fetchall():
        d = json.loads(row["detail"] or "{}")
        changed = False
        # 2026-12-23 10:58:47 同一秒建的62条选题为飞书批量导入，不算手动补充/新增
        if row["board"] == "topic" and row["created_at"] == "2026-12-23 10:58:47" and not d.get("imported_feishu"):
            d["imported_feishu"] = "1"; changed = True
        if row["board"] == "topic":
            for field in ("deconstruct", "script"):
                if (d.get(field) or "").strip() and not d.get(field + "_at"):
                    d[field + "_by_id"] = str(row["topic_owner_id"] or "")
                    d[field + "_at"] = row["updated_at"] or row["created_at"] or ""
                    changed = True
            if (d.get("final_url") or "").strip() and not d.get("final_at"):
                d["final_by_id"] = str(row["maker_owner_id"] or "")
                d["final_at"] = row["updated_at"] or row["created_at"] or ""
                changed = True
            if d.get("is_shot") and not d.get("shot_by_id"):
                d["shot_by_id"] = str(row["maker_owner_id"] or ""); changed = True
        if changed:
            conn.execute("UPDATE contents SET detail=? WHERE id=?",
                         (json.dumps(d, ensure_ascii=False), row["id"]))
    set_setting(conn, "stats_v2_migrated", now())

def ensure_dual_owner(conn):
    ensure_users(conn)
    if _table_cols(conn, "contents"):
        cols = _table_cols(conn, "contents")
        if "topic_owner_id" not in cols:
            conn.execute("ALTER TABLE contents ADD COLUMN topic_owner_id INTEGER")
        if "maker_owner_id" not in cols:
            conn.execute("ALTER TABLE contents ADD COLUMN maker_owner_id INTEGER")
        if "review_owner_id" not in cols:
            conn.execute("ALTER TABLE contents ADD COLUMN review_owner_id INTEGER")
        conn.execute("UPDATE contents SET topic_owner_id=(SELECT id FROM users WHERE users.display_name=contents.owner ORDER BY users.disabled, users.id LIMIT 1)"
                     " WHERE topic_owner_id IS NULL AND owner IS NOT NULL AND owner!=''")
        mid = default_maker_id(conn)
        if mid:
            conn.execute("UPDATE contents SET maker_owner_id=? WHERE maker_owner_id IS NULL", (mid,))
        rid = default_review_id(conn)
        if rid:
            conn.execute("UPDATE contents SET review_owner_id=? WHERE review_owner_id IS NULL", (rid,))
        conn.execute("UPDATE contents SET owner=(SELECT display_name FROM users WHERE users.id=contents.topic_owner_id)"
                     " WHERE topic_owner_id IS NOT NULL")
    conn.execute("CREATE TABLE IF NOT EXISTS notifications("
                 " id INTEGER PRIMARY KEY AUTOINCREMENT, content_id INTEGER, owner TEXT, type TEXT,"
                 " title TEXT, body TEXT DEFAULT '', is_read INTEGER DEFAULT 0, created_at TEXT)")
    if "owner_id" not in _table_cols(conn, "notifications"):
        conn.execute("ALTER TABLE notifications ADD COLUMN owner_id INTEGER")
    if "metric_id" not in _table_cols(conn, "notifications"):
        conn.execute("ALTER TABLE notifications ADD COLUMN metric_id INTEGER")
    for _c, _t in (("sender_id", "INTEGER"), ("sender_name", "TEXT"), ("read_at", "TEXT"),
                   ("mention_step", "TEXT")):  # MENTION_V1
        if _c not in _table_cols(conn, "notifications"):
            conn.execute(f"ALTER TABLE notifications ADD COLUMN {_c} {_t}")
    ensure_stats_v2(conn)

def resolve_owner_ids(conn, data, old=None):
    """返回 (topic_owner_id, maker_owner_id, review_owner_id, owner显示名)。底层存账号 id，姓名仅兼容。"""
    old = old or {}
    if data.get("topic_owner_id") not in (None, ""):
        topic_id = int(data["topic_owner_id"]) if acct_row(conn, data["topic_owner_id"]) else None
    elif "owner" in data and (data.get("owner") or "").strip():
        topic_id = acct_id_by_name(conn, data.get("owner"))
    elif "topic_owner_id" in data or "owner" in data:
        topic_id = None
    else:
        topic_id = old.get("topic_owner_id")
    if data.get("maker_owner_id") not in (None, ""):
        maker_id = int(data["maker_owner_id"]) if acct_row(conn, data["maker_owner_id"]) else None
    elif data.get("maker_owner"):
        maker_id = acct_id_by_name(conn, data.get("maker_owner"))
    elif "maker_owner_id" in data:
        maker_id = None
    else:
        maker_id = old.get("maker_owner_id")
    if not topic_id and not old and "topic_owner_id" not in data and "owner" not in data:
        topic_id = default_topic_id(conn)
    if not maker_id:
        maker_id = default_maker_id(conn)
    if data.get("review_owner_id") not in (None, ""):
        review_id = int(data["review_owner_id"]) if acct_row(conn, data["review_owner_id"]) else None
    elif data.get("review_owner"):
        review_id = acct_id_by_name(conn, data.get("review_owner"))
    elif "review_owner_id" in data:
        review_id = None
    else:
        review_id = old.get("review_owner_id")
    if not review_id:
        review_id = default_review_id(conn)
    owner_name = acct_name(conn, topic_id) or (data.get("owner") or "").strip() or (old.get("owner") or "")
    return topic_id, maker_id, review_id, owner_name

def require_admin(user):
    if not user or user.get("role") != "管理员":
        raise BizError("只有管理员可以管理账号")

def create_user(conn, data, actor):
    require_admin(actor)
    ensure_users(conn)
    username = (data.get("username") or "").strip()
    display = (data.get("display_name") or "").strip()
    role = data.get("role") or "编辑"
    pw = data.get("password") or ""
    if username.lower().startswith('wc_') or role=='管理员':
        raise BizError("企微账号和管理员由服务器统一配置。")
    if not re.fullmatch(r"[^\s]{2,32}", username):
        raise BizError("用户名需2-32个字符且不能含空格")
    if not display:
        raise BizError("姓名不能为空（负责人按账号显示，通知发到账号）")
    if role not in USER_ROLES:
        raise BizError("角色不正确")
    if len(pw) < 8:
        raise BizError("初始密码至少8位")
    dup=conn.execute("SELECT deleted_at FROM users WHERE username=?", (username,)).fetchone()
    if dup:
        raise BizError("用户名已存在（已删除账号请在删除记录中恢复）" if dup["deleted_at"] else "用户名已存在")
    cur = conn.execute("INSERT INTO users(username,display_name,role,password_hash,created_at,disabled) VALUES(?,?,?,?,?,0)",
                       (username, display, role, hash_password(pw), now()))
    return {"ok": True, "id": cur.lastrowid}

def _target_user(conn, data):
    ensure_users(conn)
    row = conn.execute("SELECT * FROM users WHERE id=? AND deleted_at IS NULL", (data.get("id"),)).fetchone()
    if not row:
        raise BizError("账号不存在")
    return row

def _admin_count(conn):
    ensure_users(conn)
    return conn.execute("SELECT COUNT(*) c FROM users WHERE role='管理员' AND disabled=0 AND deleted_at IS NULL").fetchone()["c"]

def reset_user_password(conn, data, actor):
    require_admin(actor)
    row = _target_user(conn, data)
    if wc_managed(row) or (wc_managed(actor) and row["role"]=="管理员"):
        raise BizError("此账号不支持重置密码。")
    pw = data.get("password") or ""
    if len(pw) < 8:
        raise BizError("新密码至少8位")
    h = hash_password(pw)
    conn.execute("UPDATE users SET password_hash=? WHERE id=?", (h, row["id"]))
    conn.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
    if row["username"] == "admin":
        set_setting(conn, "admin_hash", h)
    return {"ok": True}

def toggle_user(conn, data, actor):
    require_admin(actor)
    row = _target_user(conn, data)
    if row["role"]=="管理员" and wc_managed(actor):
        raise BizError("不能变更其他管理员的登录权限。")
    disabled = 1 if data.get("disabled") else 0
    if disabled and row["id"] == actor.get("id"):
        raise BizError("不能禁用自己的账号")
    if disabled and row["role"] == "管理员" and _admin_count(conn) <= 1:
        raise BizError("不能禁用最后一个管理员")
    conn.execute("UPDATE users SET disabled=? WHERE id=?", (disabled, row["id"]))
    conn.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
    return {"ok": True, "disabled": disabled}

def delete_user(conn, data, actor):
    # USER_SOFT_DELETE_V1: 软删除，进删除记录可恢复；企微映射保留作墓碑，扫码被拦且不会自动重建，恢复时还原
    require_admin(actor)
    row = _target_user(conn, data)
    if row["id"] == actor.get("id"):
        raise BizError("不能删除自己的账号")
    if row["role"] == "管理员" and not row["disabled"] and _admin_count(conn) <= 1:
        raise BizError("不能删除最后一个管理员")
    wc_table(conn)
    subjects=[r[0] for r in conn.execute("SELECT subject FROM media_wecom WHERE user_id=?", (row["id"],))]
    ts=now()
    actor_name=actor.get("display_name") or actor.get("username") or ""
    cur=conn.execute(
        "INSERT INTO user_deletions(user_id,username,display_name,role,deleted_by_id,deleted_by_name,deleted_at,wecom_subjects)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (row["id"], row["username"], row["display_name"], row["role"], actor.get("id"), actor_name, ts,
         json.dumps(subjects, ensure_ascii=False)))
    conn.execute("UPDATE users SET disabled=1, deleted_at=?, deleted_by_id=?, deleted_by_name=? WHERE id=?",
                 (ts, actor.get("id"), actor_name, row["id"]))
    conn.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
    return {"ok": True, "deletion_id": cur.lastrowid}

def restore_user(conn, data, actor):
    require_admin(actor)
    ensure_users(conn)
    log=None
    if data.get("deletion_id"):
        log=conn.execute("SELECT * FROM user_deletions WHERE id=?", (data.get("deletion_id"),)).fetchone()
    elif data.get("id") or data.get("user_id"):
        log=conn.execute("SELECT * FROM user_deletions WHERE user_id=? AND restored_at IS NULL ORDER BY id DESC LIMIT 1",
                         (data.get("id") or data.get("user_id"),)).fetchone()
    if not log:
        raise BizError("删除记录不存在")
    if log["restored_at"]:
        raise BizError("这个账号已经恢复过了")
    row=conn.execute("SELECT * FROM users WHERE id=?", (log["user_id"],)).fetchone()
    if not row or not row["deleted_at"]:
        raise BizError("账号不存在或未处于已删除状态")
    wc_table(conn)
    try:
        subjects=json.loads(log["wecom_subjects"] or "[]")
    except Exception:
        subjects=[]
    for subj in subjects:
        bound=conn.execute("SELECT user_id FROM media_wecom WHERE subject=?", (subj,)).fetchone()
        if bound and bound["user_id"] != row["id"]:
            raise BizError("该企微身份已绑定到其他账号，不能恢复")
        if not bound:
            conn.execute("INSERT INTO media_wecom(subject,user_id) VALUES(?,?)", (subj, row["id"]))
    ts=now()
    actor_name=actor.get("display_name") or actor.get("username") or ""
    conn.execute("UPDATE users SET disabled=0, deleted_at=NULL, deleted_by_id=NULL, deleted_by_name=NULL WHERE id=?",
                 (row["id"],))
    conn.execute("UPDATE user_deletions SET restored_at=?, restored_by_id=?, restored_by_name=? WHERE id=?",
                 (ts, actor.get("id"), actor_name, log["id"]))
    return {"ok": True, "id": row["id"]}

def next_code(conn, prefix):
    """Number from existing library: max existing number for this prefix + 1.
    Deleted/test numbers do not push the sequence forward."""
    mx = 0
    for (code,) in conn.execute("SELECT code FROM contents WHERE code LIKE ?", (prefix + "-%",)).fetchall():
        m = re.fullmatch(re.escape(prefix) + r"-(\d+)", code or "")
        if m:
            mx = max(mx, int(m.group(1)))
    return f"{prefix}-{mx + 1:03d}"

def platform_code(conn, board, parent_id):
    """平台标号对应总体库标号：L-038 -> DY/SPH/XHS/WX-038。"""
    if parent_id:
        row = conn.execute("SELECT code FROM contents WHERE id=?", (parent_id,)).fetchone()
        if row:
            m = re.search(r"-(\d+)(\*?)$", row[0] or "")
            if m:
                return f"{BOARD_PREFIX[board]}-{int(m.group(1)):03d}{m.group(2)}"
    return next_code(conn, BOARD_PREFIX[board])

def init_db():
    with LOCK, db() as conn:
        conn.executescript(SCHEMA)
        if not get_setting(conn, "admin_hash"):
            pw = os.environ.get("ADMIN_PASSWORD", "")
            if pw:
                set_setting(conn, "admin_hash", hash_password(pw))
        ensure_admin_user(conn)
        ensure_sessions(conn)
        wc_init_roles(conn)
        if not get_setting(conn, "meeting_weekday"):
            set_setting(conn, "meeting_weekday", "3")
            set_setting(conn, "meeting_time", "10:00")
            set_setting(conn, "meeting_attendees", "管理员、编辑、C老师")
        if conn.execute("SELECT COUNT(*) c FROM resources").fetchone()["c"] == 0:
            for t, b in SOPS:
                conn.execute("INSERT INTO resources(kind,title,body,created_at,updated_at) VALUES('sop',?,?,?,?)", (t, b, now(), now()))
            if os.getenv("MEDIA_SAMPLE_DATA")=="yes": conn.execute("INSERT INTO resources(kind,title,body,created_at,updated_at) VALUES('material',?,?,?,?)",
                         ("测试│素材：家长访谈要点", "示例素材台账：来源、授权状态、使用范围在此登记。正式使用前替换为真实素材。", now(), now()))
        if os.getenv("MEDIA_SAMPLE_DATA")=="yes" and conn.execute("SELECT COUNT(*) c FROM contents").fetchone()["c"] == 0:
            seed(conn)
        ensure_dual_owner(conn)
        ensure_tools(conn)
        conn.commit()

def seed(conn):
    today = date.today()
    def add(board, typ, title, stage, owner, priority="P1", shoot=None, pub=None, parent=None, script=""):
        code = next_code(conn, typ) if board == "topic" else platform_code(conn, board, parent)
        detail = {k: "" for k in DETAIL_KEYS}
        detail["script"] = script
        detail["viewpoint"] = "测试观点：先讲清问题，再给可执行方法。"
        cur = conn.execute(
            "INSERT INTO contents(code,board,type,title,direction,audience,priority,owner,stage,shoot_date,publish_date,parent_id,sync_targets,detail,is_test,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (code, board, typ, title, "学习方法", "家长", priority, owner, stage,
             shoot.isoformat() if shoot else None, pub.isoformat() if pub else None, parent,
             json.dumps(["douyin", "channels", "xhs", "wechat"], ensure_ascii=False),
             json.dumps(detail, ensure_ascii=False), 1, now(), now()))
        return cur.lastrowid
    add("topic", "L", "测试│孩子写作业拖拉，先别催", "待讨论", "编辑", "P0")
    add("topic", "Z", "测试│错题本的正确打开方式", "待讨论", "编辑", "P1")
    topic = add("topic", "R", "测试│我为什么坚持让学生先讲题", "已确定", "编辑", "P0",
                today + timedelta(days=1), today + timedelta(days=2),
                script="测试脚本：开头点题，观点展开，结尾行动建议。")
    parent = add("douyin", "同步", "测试│我为什么坚持让学生先讲题", "待发布", "编辑", "P0",
                 today + timedelta(days=1), today + timedelta(days=2), topic,
                 script="测试脚本：开头点题，观点展开，结尾行动建议。")
    add("channels", "同步", "测试│我为什么坚持让学生先讲题", "创作中", "管理员", "P1", None, today + timedelta(days=2), topic)
    add("xhs", "同步", "测试│我为什么坚持让学生先讲题", "创作中", "管理员", "P1", None, today + timedelta(days=2), topic)
    add("wechat", "同步", "测试│我为什么坚持让学生先讲题", "创作中", "管理员", "P1", None, today + timedelta(days=2), topic)
    add("topic", "H", "测试│试听课前先看这三点", "已确定", "编辑", "P2", today + timedelta(days=3), today + timedelta(days=5))
    c = rowdict(conn.execute("SELECT * FROM contents WHERE id=?", (parent,)).fetchone())
    items = [{"name": n, "result": "通过", "issue": "", "risk": "", "suggestion": ""} for n in REVIEW_ITEMS]
    for gate in ("copy", "final"):
        conn.execute("INSERT INTO reviews(content_id,gate,conclusion,items,snapshot_hash,note,reviewer,created_at) VALUES(?,?,?,?,?,?,?,?)",
                     (parent, gate, "通过", json.dumps(items, ensure_ascii=False), content_hash(c), "测试示例过审记录", "管理员", now()))
    cur = conn.execute("INSERT INTO meetings(meet_date,title,attendees,status,notes,minutes,is_test,created_at) VALUES(?,?,?,?,?,?,1,?)",
                       ((today - timedelta(days=7)).isoformat(), "测试│上周选题会", "管理员、编辑、C老师", "已结束", "",
                        "测试纪要：敲定1条，暂缓0条，淘汰0条。", now()))
    conn.execute("INSERT INTO meeting_items(meeting_id,content_id,decision,reason,decided_at) VALUES(?,?,?,?,?)",
                 (cur.lastrowid, topic, "敲定拍摄", "", now()))

class BizError(Exception):
    pass

def get_content(conn, cid):
    c = rowdict(conn.execute("SELECT * FROM contents WHERE id=?", (cid,)).fetchone())
    if not c:
        raise BizError("内容不存在")
    return c

def valid_approval(conn, content, gate):
    # REVIEW_TOPIC_V1: only the latest review for the gate counts
    r = conn.execute(
        "SELECT * FROM reviews WHERE content_id=? AND gate=? ORDER BY id DESC LIMIT 1",
        (content["id"], gate)).fetchone()
    if not r or r["conclusion"] not in ("通过", "通过可发布"):
        return False
    return r["snapshot_hash"] == content_hash(content)

def topic_approved(conn, content):
    """视频验收挂在对标选题上；旧平台内容自身成品审通过也兼容。"""
    if valid_approval(conn, content, "final"):
        return True
    if content.get("parent_id"):
        parent = conn.execute("SELECT * FROM contents WHERE id=?", (content["parent_id"],)).fetchone()
        if parent and parent["board"] == "topic":
            return valid_approval(conn, rowdict(parent), "final")
    return False

def check_stage_gate(conn, content, target):
    board = content["board"]
    if board == "topic" and target in ("待拍摄/制作", "已发布", "待复盘", "已完成"):
        raise BizError("选题本身不直接发布：验收通过后由抖音/视频号/小红书子内容发布，公众号不审核")
    if target == "已发布":
        raise BizError("已发布只能通过「发布与数据」确认发布，不能手动改阶段")
    if target == "待发布":
        if board == "wechat":
            pass  # 公众号不审核，可直接进入待发布/确认发布
        elif board == "topic":
            if not valid_approval(conn, content, "final"):
                raise BizError("选题成片验收未通过（或过审后已修改），不能进入待发布")
        elif not topic_approved(conn, content):
            raise BizError("对标选题成片验收未通过（或过审后已修改），视频不能进入待发布")
    if target == "待拍摄/制作" and board == "wechat":
        raise BizError("公众号不走拍摄/制作阶段，可直接进入待发布")

def transition(conn, content, target, reason=""):
    cur = content["stage"]
    if target == cur:
        return
    if target not in TRANSITIONS.get(cur, []):
        allowed = "、".join(TRANSITIONS.get(cur, [])) or "无"
        raise BizError(f"阶段不能从「{cur}」直接跳到「{target}」，合法下一步：{allowed}")
    if target in ("暂缓", "已淘汰") and not (reason or "").strip():
        raise BizError(f"进入「{target}」必须填写原因")
    check_stage_gate(conn, content, target)
    conn.execute("UPDATE contents SET stage=?, pause_reason=?, updated_at=? WHERE id=?",
                 (target, reason if target in ("暂缓", "已淘汰") else content.get("pause_reason"), now(), content["id"]))
    content["stage"] = target

# TOPIC_LOG_V1: 选题库操作记录（谁/何时/做了什么/选题编号标题）
def ensure_topic_log(conn, backfill=False):
    conn.execute("CREATE TABLE IF NOT EXISTS activity_log("
                 " id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id INTEGER, actor_name TEXT,"
                 " action TEXT, content_id INTEGER, code TEXT, title TEXT,"
                 " note TEXT DEFAULT '', created_at TEXT)")
    if backfill:
        ensure_dual_owner(conn)
        rows = conn.execute(
            "SELECT c.id, c.code, c.title, c.owner, c.topic_owner_id, c.created_at FROM contents c"
            " WHERE c.board='topic' AND COALESCE(c.is_test,0)=0"
            " AND NOT EXISTS (SELECT 1 FROM activity_log l WHERE l.content_id=c.id AND l.action='新增选题')"
        ).fetchall()
        for r in rows:
            actor_name = acct_name(conn, r["topic_owner_id"]) or r["owner"] or "未指定"
            conn.execute(
                "INSERT INTO activity_log(actor_id,actor_name,action,content_id,code,title,note,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (r["topic_owner_id"], actor_name, "新增选题", r["id"], r["code"], r["title"],
                 "历史选题补记", r["created_at"] or now()))

def log_topic(conn, actor, action, content, note=""):
    if not content or content.get("board") not in (None, "topic"):
        return
    ensure_topic_log(conn)
    if isinstance(actor, dict):
        actor_id = actor.get("id")
        actor_name = actor.get("display_name") or actor.get("username") or "未指定"
    else:
        actor_name = (actor or "").strip() or "系统"
        actor_id = acct_id_by_name(conn, actor_name)
    conn.execute(
        "INSERT INTO activity_log(actor_id,actor_name,action,content_id,code,title,note,created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (actor_id, actor_name, action, content.get("id"), content.get("code"),
         content.get("title"), note or "", now()))

def save_content(conn, data, actor=None):
    ensure_dual_owner(conn)
    cid = data.get("id")
    title = (data.get("title") or "").strip()
    if not title:
        raise BizError("标题不能为空")
    detail = {k: (data.get("detail") or {}).get(k, "") for k in DETAIL_KEYS}
    raw_bench = (detail.get("benchmark_url") or "").strip()
    if raw_bench:
        m = re.search(r"https?://[^\s，。；、）】]+", raw_bench)
        detail["benchmark_url"] = m.group(0) if m else raw_bench
    raw_final = (detail.get("final_url") or "").strip()
    if raw_final:
        m = re.search(r"https?://[^\s，。；、）】]+", raw_final)
        detail["final_url"] = m.group(0) if m else raw_final
        if not (detail.get("final_code") or "").strip():
            cm = re.search(r"(?:提取码|访问码|密码)[:：\s]*([A-Za-z0-9]{4,8})", raw_final)
            if cm:
                detail["final_code"] = cm.group(1)
    detail["final_code"] = (detail.get("final_code") or "").strip()
    detail["is_shot"] = "1" if str(detail.get("is_shot") or "").strip() in ("1", "true", "True", "已拍摄") else ""
    # ACTUAL_TIME_V1: 实际拍摄日期（已拍摄才有，缺省当天）/实际发布时间（发布时系统记录，保存档案不冲掉）
    _asd = str(detail.get("actual_shot_date") or "").strip()[:10]
    if detail["is_shot"]:
        if _asd:
            try: date.fromisoformat(_asd)
            except Exception: raise BizError("实际拍摄日期格式不正确")
        detail["actual_shot_date"] = _asd or date.today().isoformat()
    else:
        detail["actual_shot_date"] = ""
    detail["actual_publish_time"] = str(detail.get("actual_publish_time") or "").strip()
    _actor_id = actor.get("id") if isinstance(actor, dict) else None  # STATS_V2 实际完成人
    if cid:
        old = get_content(conn, cid)
        _old_d = old.get("detail") or {}
        # AUTOSAVE_V2: 版本不一致只提醒有人刚改过，仍允许保存，以当前页面为准（Ernest要求）
        _conflict_warn = data.get("base_autosave_v") is not None and str(_old_d.get("autosave_v") or "") != str(data.get("base_autosave_v") or "")
        _ov = str(_old_d.get("autosave_v") or "")
        detail["autosave_v"] = str((int(_ov) if _ov.isdigit() else 0) + 1)
        for _k in ("historical_feishu", "imported_feishu", "deconstruct_by_id", "deconstruct_at",
                   "script_by_id", "script_at", "shot_by_id", "final_by_id", "final_at"):
            if not detail.get(_k):
                detail[_k] = _old_d.get(_k) or ""
        for _f in ("deconstruct", "script"):
            _new_v = (detail.get(_f) or "").strip()
            if _new_v and _new_v != (_old_d.get(_f) or "").strip():
                detail[_f + "_by_id"] = str(_actor_id or _old_d.get(_f + "_by_id") or "")
                detail[_f + "_at"] = now()
            elif not _new_v:
                detail[_f + "_by_id"] = ""; detail[_f + "_at"] = ""
        if (detail.get("final_url") or "").strip() and (detail.get("final_url") or "").strip() != (_old_d.get("final_url") or "").strip():
            detail["final_by_id"] = str(_actor_id or _old_d.get("final_by_id") or "")
            detail["final_at"] = now()
        elif not (detail.get("final_url") or "").strip():
            detail["final_by_id"] = ""; detail["final_at"] = ""
        if detail["is_shot"] and not _old_d.get("is_shot"):
            detail["shot_by_id"] = str(_actor_id or detail.get("shot_by_id") or "")
        elif not detail["is_shot"]:
            detail["shot_by_id"] = ""
        if not detail.get("actual_publish_time"):
            detail["actual_publish_time"] = (old.get("detail") or {}).get("actual_publish_time") or ""
        if detail["is_shot"] and not (data.get("detail") or {}).get("actual_shot_date"):
            _old_asd = (old.get("detail") or {}).get("actual_shot_date") or ""
            if _old_asd: detail["actual_shot_date"] = _old_asd
        probe = dict(old)
        probe["title"] = title
        probe["detail"] = detail
        had_approval = topic_approved(conn, old)
        changed = content_hash(probe) != content_hash(old)
        topic_id, maker_id, review_id, owner_name = resolve_owner_ids(conn, data, old)
        conn.execute(
            "UPDATE contents SET title=?,direction=?,audience=?,priority=?,owner=?,topic_owner_id=?,maker_owner_id=?,review_owner_id=?,shoot_date=?,publish_date=?,sync_targets=?,detail=?,is_test=?,updated_at=? WHERE id=?",
            (title, data.get("direction", ""), data.get("audience", ""), data.get("priority", "P1"),
             owner_name, topic_id, maker_id, review_id, data.get("shoot_date") or None, data.get("publish_date") or None,
             json.dumps(data.get("sync_targets") or [], ensure_ascii=False),
             json.dumps(detail, ensure_ascii=False), 1 if data.get("is_test") else 0, now(), cid))
        if had_approval and changed and old["stage"] in ("待拍摄/制作", "待发布"):
            # 验收挂选题：选题或其视频子内容改了标题/脚本/封面，整组退回待验收
            topic_id = cid if old["board"] == "topic" else old.get("parent_id")
            conn.execute("UPDATE contents SET stage='待审核', updated_at=? WHERE id=?", (now(), cid))
            if topic_id:
                conn.execute("UPDATE contents SET stage='待审核', updated_at=? WHERE id=? AND stage NOT IN ('已发布','待复盘','已完成')",
                             (now(), topic_id))
                conn.execute("UPDATE contents SET stage='待审核', updated_at=? WHERE parent_id=? AND board IN ('douyin','channels','xhs') AND stage NOT IN ('已发布','待复盘','已完成')",
                             (now(), topic_id))
                conn.execute("INSERT INTO reviews(content_id,gate,conclusion,items,snapshot_hash,note,reviewer,created_at) VALUES(?,?,?,?,?,?,?,?)",
                             (topic_id, "final", "过审失效", "[]", content_hash(probe),
                              "过审后修改了标题/脚本/封面，选题验收失效，自动退回待审核，需重新验收", "系统", now()))
        if old["board"] == "topic":
            for ch in conn.execute("SELECT id, detail FROM contents WHERE parent_id=?", (cid,)).fetchall():
                cd = json.loads(ch["detail"] or "{}")
                cd.update(detail)
                conn.execute("UPDATE contents SET title=?, direction=?, audience=?, priority=?, detail=?, owner=?, topic_owner_id=?, maker_owner_id=?, review_owner_id=?, updated_at=? WHERE id=?",
                             (title, data.get("direction", ""), data.get("audience", ""), data.get("priority", "P1"),
                              json.dumps(cd, ensure_ascii=False), owner_name, topic_id, maker_id, review_id, now(), ch["id"]))
        target = data.get("stage")
        if target and target != old["stage"]:
            fresh = get_content(conn, cid)
            transition(conn, fresh, target, data.get("pause_reason", ""))
        if old["board"] == "topic" and not old.get("is_test"):
            if title != (old.get("title") or ""):
                log_topic(conn, actor, "修改标题", get_content(conn, cid),
                          f"原标题：{old.get('title') or ''}")
            if target and target != old["stage"]:
                log_topic(conn, actor, "修改阶段", get_content(conn, cid),
                          f"{old['stage']} → {target}")
        _saved = get_content(conn, cid)
        if _conflict_warn:
            _saved["_conflict_warn"] = True
        return _saved
    board = data.get("board")
    if board not in BOARDS:
        raise BizError("板块不正确")
    if board in PLATFORMS and not data.get("_from_topic"):
        raise BizError("平台内容不能直接新增，请先在选题库建选题，再从选题库选取加入本平台")
    stage = data.get("stage") or "待讨论"
    if stage not in ("待讨论", "已确定"):
        raise BizError("新内容只能从「待讨论」或「已确定」开始")
    typ = data.get("type") or ("L" if board == "topic" else "同步")
    if board == "topic" and typ not in DOUYIN_TYPES:
        raise BizError("选题类型应为 L/R/Z/H/G")
    for _f in ("deconstruct", "script"):  # STATS_V2 新建即填好按创建人记
        if (detail.get(_f) or "").strip():
            detail[_f + "_by_id"] = str(_actor_id or ""); detail[_f + "_at"] = now()
    if (detail.get("final_url") or "").strip():
        detail["final_by_id"] = str(_actor_id or ""); detail["final_at"] = now()
    if detail["is_shot"]:
        detail["shot_by_id"] = str(_actor_id or "")
    detail["autosave_v"] = "1"  # AUTOSAVE_V1
    code = next_code(conn, typ) if board == "topic" else platform_code(conn, board, data.get("parent_id"))
    topic_id, maker_id, review_id, owner_name = resolve_owner_ids(conn, data)
    cur = conn.execute(
        "INSERT INTO contents(code,board,type,title,direction,audience,priority,owner,topic_owner_id,maker_owner_id,review_owner_id,stage,shoot_date,publish_date,parent_id,sync_targets,detail,is_test,created_at,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (code, board, typ, title, data.get("direction", ""), data.get("audience", ""),
         data.get("priority", "P1"), owner_name, topic_id, maker_id, review_id, stage,
         data.get("shoot_date") or None, data.get("publish_date") or None, data.get("parent_id"),
         json.dumps(data.get("sync_targets") or [], ensure_ascii=False),
         json.dumps(detail, ensure_ascii=False), 1 if data.get("is_test") else 0, now(), now()))
    created = get_content(conn, cur.lastrowid)
    if board == "topic" and not data.get("is_test"):
        log_topic(conn, actor, "新增选题", created)
    return created

def set_shot(conn, data, actor=None):
    # SHOT_V1 + ACTUAL_TIME_V1: 是否已拍摄+实际拍摄日期，点击即保存；同步选题与各平台子内容（发布中心可见）
    content = get_content(conn, data.get("id"))
    topic_id = content["id"] if content["board"] == "topic" else (content.get("parent_id") or content["id"])
    value = "1" if data.get("is_shot") in (1, True, "1", "true", "已拍摄") else ""
    asd = str(data.get("actual_shot_date") or "").strip()[:10]
    if value:
        if asd:
            try: date.fromisoformat(asd)
            except Exception: raise BizError("实际拍摄日期格式不正确")
        else:
            asd = ((content.get("detail") or {}).get("actual_shot_date") or "") or date.today().isoformat()
    else:
        asd = ""
    _shot_v = ""
    for row in conn.execute("SELECT id, detail FROM contents WHERE id=? OR parent_id=?", (topic_id, topic_id)).fetchall():
        d = json.loads(row["detail"] or "{}")
        _ov = str(d.get("autosave_v") or "")
        d["autosave_v"] = str((int(_ov) if _ov.isdigit() else 0) + 1)  # AUTOSAVE_V1
        if row["id"] == topic_id: _shot_v = d["autosave_v"]
        d["is_shot"] = value
        d["actual_shot_date"] = asd
        d["shot_by_id"] = str(actor.get("id")) if (value and isinstance(actor, dict) and actor.get("id")) else (d.get("shot_by_id") or "") if value else ""  # STATS_V2
        conn.execute("UPDATE contents SET detail=?, updated_at=? WHERE id=?",
                     (json.dumps(d, ensure_ascii=False), now(), row["id"]))
    return {"ok": True, "id": topic_id, "is_shot": value, "actual_shot_date": asd, "autosave_v": _shot_v}

def _record_actual_publish(conn, content, actual):
    # ACTUAL_TIME_V1: 发布后系统记录实际发布时间到子内容+选题（选题取四平台最早实际发布）
    topic_id = content.get("parent_id") or content["id"]
    stamp = (actual + " " + datetime.now().strftime("%H:%M:%S")) if actual == date.today().isoformat() else actual
    row = conn.execute("SELECT detail FROM contents WHERE id=?", (content["id"],)).fetchone()
    if row:
        d = json.loads(row["detail"] or "{}"); d["actual_publish_time"] = stamp
        conn.execute("UPDATE contents SET detail=?, updated_at=? WHERE id=?",
                     (json.dumps(d, ensure_ascii=False), now(), content["id"]))
    _recompute_topic_actual_publish(conn, topic_id, stamp)

def _recompute_topic_actual_publish(conn, topic_id, stamp=""):
    rows = conn.execute(
        "SELECT MIN(p.actual_date) AS d FROM publications p JOIN contents c ON c.id=p.content_id"
        " WHERE c.parent_id=? AND p.status='已发布' AND p.actual_date IS NOT NULL", (topic_id,)).fetchone()
    earliest = rows["d"] if rows else None
    trow = conn.execute("SELECT detail FROM contents WHERE id=?", (topic_id,)).fetchone()
    if not trow: return
    d = json.loads(trow["detail"] or "{}")
    cur = str(d.get("actual_publish_time") or "")
    d["actual_publish_time"] = (cur if earliest and cur[:10] == earliest and len(cur) > 10 else (stamp if stamp and earliest and stamp[:10] == earliest else (earliest or "")))
    conn.execute("UPDATE contents SET detail=?, updated_at=? WHERE id=?",
                 (json.dumps(d, ensure_ascii=False), now(), topic_id))

def _clear_actual_publish(conn, content_id, topic_id):
    row = conn.execute("SELECT detail FROM contents WHERE id=?", (content_id,)).fetchone()
    if row:
        d = json.loads(row["detail"] or "{}"); d["actual_publish_time"] = ""
        conn.execute("UPDATE contents SET detail=?, updated_at=? WHERE id=?",
                     (json.dumps(d, ensure_ascii=False), now(), content_id))
    if topic_id: _recompute_topic_actual_publish(conn, topic_id)

def create_sync_child(conn, parent_id, board, shoot_date=None, publish_date=None, owner=None, priority=None):
    """从选题库分发到平台；兼容旧结构：抖音母视频同步到视频号/小红书/公众号。
    标题保持原题不加后缀（板块本身已区分平台，公众号改写时再改标题）。"""
    if board not in PLATFORMS:
        raise BizError("分发目标只能是抖音/视频号/小红书/公众号")
    parent = get_content(conn, parent_id)
    if parent["board"] == "douyin" and board == "douyin":
        raise BizError("该内容本身就是抖音内容，无需再加入抖音")
    if parent["board"] not in ("topic", "douyin"):
        raise BizError("只有选题库选题（或旧抖音母视频）可以分发到平台")
    if parent["stage"] in ("暂缓", "已淘汰"):
        raise BizError("选题已暂缓/淘汰，不能分发到平台")
    dup = conn.execute("SELECT id FROM contents WHERE parent_id=? AND board=?", (parent_id, board)).fetchone()
    if dup:
        raise BizError(f"该选题已加入{BOARDS[board]}，不能重复加入")
    detail = dict(parent["detail"])
    if board == "wechat" and "公众号：根据当天视频" not in (detail.get("publish_note") or ""):
        detail["publish_note"] = (detail.get("publish_note") or "") + "\n公众号：根据当天视频改写成文章，独立标题与正文。"
    child = save_content(conn, {
        "board": board, "type": "同步", "title": parent["title"], "direction": parent["direction"],
        "audience": parent["audience"], "priority": priority or parent["priority"],
        "owner": owner or parent["owner"] or "管理员",
        "topic_owner_id": parent.get("topic_owner_id"), "maker_owner_id": parent.get("maker_owner_id"),
        "review_owner_id": parent.get("review_owner_id"),
        "stage": "已确定", "shoot_date": shoot_date or parent["shoot_date"],
        "publish_date": publish_date or parent["publish_date"], "parent_id": parent_id,
        "detail": detail, "is_test": parent["is_test"], "_from_topic": True})
    # 选题被分发即视为已确定（待讨论选题手动加入平台时同步推进）
    if parent["board"] == "topic" and parent["stage"] == "待讨论":
        transition(conn, get_content(conn, parent_id), "已确定")
    # 验收后才分发的视频子内容直接跟随选题阶段（如待发布）；公众号不审核，保持已确定
    if parent["board"] == "topic" and board in ("douyin", "channels", "xhs") \
            and parent["stage"] in ("创作中", "待审核", "待修改", "待发布"):
        conn.execute("UPDATE contents SET stage=?, updated_at=? WHERE id=?", (parent["stage"], now(), child["id"]))
        child = get_content(conn, child["id"])
    return child



def _bench_fetch(url, ua, timeout=12, limit=300000):
    """BENCH_EMBED_V2: retry fetch; Tencent DNS transient Errno -3."""
    last = None
    for delay in (0, 0.6, 1.8):
        if delay:
            time.sleep(delay)
        try:
            req = urllib.request.Request(url, headers=ua)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.geturl(), r.read(limit).decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            last = e
            if e.code < 500:
                break
        except Exception as e:
            last = e
    raise last


def _bench_friendly_error(e):
    t = str(e)
    if "Temporary failure in name resolution" in t or "Name or service not known" in t or "getaddrinfo" in t:
        return "网络暂时连不上抖音（域名解析失败），已自动重试 3 次还没成功。请稍等几秒点「重新加载」，或点下方在新页面打开。"
    if "timed out" in t or "timeout" in t.lower():
        return "连接抖音超时，已自动重试 3 次还没成功。请稍等几秒点「重新加载」，或点下方在新页面打开。"
    return "链接暂时解析不出来，已自动重试 3 次。请稍等几秒点「重新加载」，或点下方在新页面打开。"

def benchmark_embed(conn, content_id):
    """BENCH_EMBED_V1: resolve Douyin vid for official embed player (open.douyin.com/player).
    Share page blocks framing (X-Frame-Options SAMEORIGIN); official player allows embedding."""
    c = get_content(conn, content_id)
    url = (c["detail"].get("benchmark_url") or "").strip()
    if not url:
        raise BizError("这条选题还没有对标视频链接")
    if "douyin" not in url and "iesdouyin" not in url:
        raise BizError("该链接不是抖音链接，暂不支持本页播放")
    vid = None
    if True:  # no cache: resolve on every click (Ernest: server space)
        m = re.search(r"(?:modal_id=|/video/|/share/video/)(\d{10,})", url)
        if m:
            vid = m.group(1)
        else:
            ua = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"}
            try:
                final, body = _bench_fetch(url, ua)
                m = re.search(r"(?:modal_id=|/video/|/share/video/)(\d{10,})", final) or re.search(r'"aweme_id"\s*:\s*"?(\d{10,})', body)
                if m:
                    vid = m.group(1)
            except Exception as e:
                raise BizError(_bench_friendly_error(e))
    if not vid:
        raise BizError("没能识别视频 ID，无法本页播放")
    # no cache write
    return {"ok": True, "vid": vid, "url": url,
            "embed_url": f"https://open.douyin.com/player/video?vid={vid}&autoplay=1"}

def fetch_benchmark(conn, content_id):
    """Best-effort fetch of Douyin benchmark stats via the mobile share page.
    Unofficial and may be blocked; caller falls back to manual entry."""
    c = get_content(conn, content_id)
    url = (c["detail"].get("benchmark_url") or "").strip()
    if not url:
        raise BizError("这条选题还没有对标视频链接")
    ua = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"}
    vid = None
    m = re.search(r"(?:modal_id=|/video/|/share/video/)(\d{10,})", url)
    if m:
        vid = m.group(1)
    else:
        # short link (v.douyin.com): follow redirect to find the id
        try:
            req = urllib.request.Request(url, headers=ua)
            with urllib.request.urlopen(req, timeout=15) as r:
                final = r.geturl()
                body = r.read(200000).decode("utf-8", "ignore")
            m = re.search(r"(?:modal_id=|/video/|/share/video/)(\d{10,})", final) or re.search(r'"aweme_id"\s*:\s*"?(\d{10,})', body)
            if m:
                vid = m.group(1)
        except Exception as e:
            raise BizError(f"链接打开失败：{e}，请手动填写对标数据")
    if not vid:
        raise BizError("没能从链接里识别出视频 ID，请手动填写对标数据")
    share = f"https://www.iesdouyin.com/share/video/{vid}/"
    try:
        req = urllib.request.Request(share, headers=ua)
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read(3000000).decode("utf-8", "ignore")
    except Exception as e:
        raise BizError(f"抓取失败：{e}，请稍后重试或手动填写")
    def num(key):
        mm = re.search(rf'"{key}"\s*:\s*(\d+)', body)
        return int(mm.group(1)) if mm else None
    stats = {"digg": num("digg_count"), "comment": num("comment_count"),
             "share": num("share_count"), "collect": num("collect_count")}
    if all(v is None for v in stats.values()):
        raise BizError("没抓到数据（可能被抖音拦截），请手动填写对标数据")
    dm = re.search(r'"desc"\s*:\s*"([^"]{2,200})"', body)
    ct = num("create_time")
    stats["desc"] = dm.group(1) if dm else ""
    stats["published"] = datetime.fromtimestamp(ct).strftime("%Y-%m-%d") if ct else ""
    stats["fetched_at"] = now()
    detail = dict(c["detail"])
    detail["benchmark_stats"] = json.dumps(stats, ensure_ascii=False)
    conn.execute("UPDATE contents SET detail=?, updated_at=? WHERE id=?",
                 (json.dumps(detail, ensure_ascii=False), now(), content_id))
    return {"ok": True, "stats": stats}


def delete_content(conn, cid, actor=None):
    c = get_content(conn, cid)
    if c["board"] == "topic" and not c.get("is_test"):
        log_topic(conn, actor, "删除选题", c)
    ids = [cid]
    if c["board"] == "topic":
        ids += [r[0] for r in conn.execute("SELECT id FROM contents WHERE parent_id=?", (cid,)).fetchall()]
    for i in ids:
        conn.execute("DELETE FROM metrics WHERE publication_id IN (SELECT id FROM publications WHERE content_id=?)", (i,))
        conn.execute("DELETE FROM publications WHERE content_id=?", (i,))
        conn.execute("DELETE FROM reviews WHERE content_id=?", (i,))
        conn.execute("DELETE FROM meeting_items WHERE content_id=?", (i,))
        conn.execute("UPDATE retros SET content_id=NULL WHERE content_id=?", (i,))
    for i in reversed(ids):
        conn.execute("DELETE FROM contents WHERE id=?", (i,))
    return {"ok": True, "deleted": len(ids), "code": c["code"]}


def fetch_publication(conn, pid):
    pub = rowdict(conn.execute("SELECT * FROM publications WHERE id=?", (pid,)).fetchone())
    if not pub:
        raise BizError("发布记录不存在")
    url = (pub.get("url") or "").strip()
    _c = get_content(conn, pub["content_id"])
    if not url and _c["board"] != "wechat":
        raise BizError("先填发布链接并保存，再抓数据")
    content = get_content(conn, pub["content_id"])
    if content["board"] == "wechat" or "weixin" in url:
        r = wechat_sync(conn, only_pub_id=pid)
        if not r["matched"]:
            raise BizError("公众号接口已连接，但近7天文章里没匹配到这篇（标题需与公众号文章标题一致，或文章发布超过7天），请手动填写")
        return {"ok": True, "stats": {}, "wechat": r}
    if "douyin" not in url and "iesdouyin" not in url:
        raise BizError("该平台链接暂不支持自动抓取（视频号/小红书无公开数据接口），请在数据任务里手动填写")
    ua = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"}
    vid = None
    m = re.search(r"(?:modal_id=|/video/|/share/video/)(\d{10,})", url)
    if m:
        vid = m.group(1)
    else:
        try:
            req = urllib.request.Request(url, headers=ua)
            with urllib.request.urlopen(req, timeout=15) as r:
                final = r.geturl(); body = r.read(200000).decode("utf-8", "ignore")
            m = re.search(r"(?:modal_id=|/video/|/share/video/)(\d{10,})", final) or re.search(r'"aweme_id"\s*:\s*"?(\d{10,})', body)
            if m: vid = m.group(1)
        except Exception as e:
            raise BizError(f"链接打开失败：{e}")
    if not vid:
        raise BizError("没能识别视频 ID，请手动填写数据")
    try:
        req = urllib.request.Request(f"https://www.iesdouyin.com/share/video/{vid}/", headers=ua)
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read(3000000).decode("utf-8", "ignore")
    except Exception as e:
        raise BizError(f"抓取失败：{e}")
    def num(k):
        mm = re.search(rf'"{k}"\s*:\s*(\d+)', body)
        return int(mm.group(1)) if mm else None
    stats = {"likes": num("digg_count"), "comments": num("comment_count"),
             "shares": num("share_count"), "favorites": num("collect_count")}
    if all(v is None for v in stats.values()):
        raise BizError("没抓到数据（可能被拦截），请手动填写")
    # 填入最近到期的数据任务（没有任务则新建一条即时记录）
    task = conn.execute("SELECT * FROM metrics WHERE publication_id=? ORDER BY due_date DESC LIMIT 1", (pid,)).fetchone()
    if task:
        data = json.loads(task["data"] or "{}"); data.update({k: v for k, v in stats.items() if v is not None})
        ensure_metric_ignore(conn)
        conn.execute("UPDATE metrics SET data=?, recorded_at=?, ignored=0 WHERE id=?", (json.dumps(data), now(), task["id"]))
        _mid = task["id"]
    else:
        _cur = conn.execute("INSERT INTO metrics(publication_id,kind,due_date,data,recorded_at) VALUES(?,?,?,?,?)",
                     (pid, "即时抓取", date.today().isoformat(), json.dumps(stats), now()))
        _mid = _cur.lastrowid
    notify_data_entered(conn, metric_id=_mid)  # DATA_ENTERED_V1
    return {"ok": True, "stats": stats}


WX_ERR = {40013: "AppID 不正确，请检查公众号后台的 AppID",
          40125: "AppSecret 不正确，请在公众号后台重置后重新填写",
          40164: "服务器 IP 不在公众号 IP 白名单中，请到公众号后台「设置与开发→基本配置→IP白名单」添加服务器 IP",
          40001: "access_token 无效或已过期，请重试",
          42001: "access_token 已过期，请重试",
          45009: "接口调用次数已达上限，请明天再试",
          48001: "该公众号未开通此数据接口（需认证的服务号/订阅号）",
          61004: "公众号未授权或权限不足"}

def wx_error(data):
    code = data.get("errcode")
    if code:
        raise BizError(f"微信接口错误 {code}：{WX_ERR.get(code, data.get('errmsg', '未知错误'))}")

def wx_get_token(conn, force=False):
    appid = get_setting(conn, "wx_appid", "")
    secret = get_setting(conn, "wx_secret", "")
    if not appid or not secret:
        raise BizError("还没配置公众号接口，请先到「设置与备份」填写 AppID 和 AppSecret")
    cached = get_setting(conn, "wx_token", "")
    exp = float(get_setting(conn, "wx_token_exp", "0") or 0)
    if cached and not force and time.time() < exp - 300:
        return cached
    url = ("https://api.weixin.qq.com/cgi-bin/token?grant_type=client_credential"
           f"&appid={appid}&secret={secret}")
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:
        raise BizError(f"连接微信接口失败：{e}")
    wx_error(data)
    token = data.get("access_token")
    if not token:
        raise BizError("微信接口未返回 access_token")
    set_setting(conn, "wx_token", token)
    set_setting(conn, "wx_token_exp", str(time.time() + int(data.get("expires_in", 7200))))
    return token

def wx_post(conn, path, payload):
    token = wx_get_token(conn)
    req = urllib.request.Request(
        f"https://api.weixin.qq.com{path}?access_token={token}",
        data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:
        raise BizError(f"连接微信接口失败：{e}")
    if data.get("errcode") in (40001, 42001):
        token = wx_get_token(conn, force=True)
        req = urllib.request.Request(
            f"https://api.weixin.qq.com{path}?access_token={token}",
            data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    wx_error(data)
    return data

def wechat_sync(conn, only_pub_id=None):
    """Sync WeChat article stats (last 7 days) into metrics, matched by title."""
    wx_get_token(conn)  # 配置/白名单错误先在这里报清
    articles = {}
    for i in range(1, 8):
        d = (date.today() - timedelta(days=i)).isoformat()
        try:
            data = wx_post(conn, "/datacube/getarticlesummary", {"begin_date": d, "end_date": d})
        except BizError:
            if i == 1:
                raise
            continue
        for a in data.get("list", []):
            title = (a.get("title") or "").strip()
            if not title:
                continue
            cur = articles.setdefault(title, {"reads": 0, "shares": 0, "favorites": 0, "wow": 0})
            cur["reads"] += a.get("int_page_read_count", 0) or 0
            cur["shares"] += a.get("share_count", 0) or 0
            cur["favorites"] += a.get("add_to_fav_count", 0) or 0
            cur["wow"] += a.get("ori_page_read_count", 0) or 0
    # getarticletotal: 累计口径，能拿到就覆盖为累计值
    try:
        d = (date.today() - timedelta(days=1)).isoformat()
        data = wx_post(conn, "/datacube/getarticletotal", {"begin_date": d, "end_date": d})
        for a in data.get("list", []):
            title = (a.get("title") or "").strip()
            details = a.get("details") or []
            if title and details:
                last = details[-1]
                articles[title] = {
                    "reads": last.get("int_page_read_count", 0) or 0,
                    "shares": last.get("share_count", 0) or 0,
                    "favorites": last.get("add_to_fav_count", 0) or 0,
                    "wow": last.get("ori_page_read_count", 0) or 0}
    except BizError:
        pass
    pubs = [rowdict(r) for r in conn.execute(
        "SELECT p.*, c.title AS ctitle FROM publications p JOIN contents c ON c.id=p.content_id "
        "WHERE c.board='wechat'").fetchall()]
    if only_pub_id:
        pubs = [x for x in pubs if x["id"] == only_pub_id]
    matched, used = 0, set()
    for pub in pubs:
        ct = (pub["ctitle"] or "").strip()
        hit = None
        for title, stats in articles.items():
            if title == ct or (ct and (ct in title or title in ct)):
                hit = (title, stats); break
        if not hit:
            continue
        title, stats = hit
        used.add(title)
        task = conn.execute("SELECT * FROM metrics WHERE publication_id=? ORDER BY due_date DESC LIMIT 1",
                            (pub["id"],)).fetchone()
        if task:
            mdata = json.loads(task["data"] or "{}"); mdata.update(stats)
            ensure_metric_ignore(conn)
            conn.execute("UPDATE metrics SET data=?, recorded_at=?, ignored=0 WHERE id=?",
                         (json.dumps(mdata), now(), task["id"]))
            _mid = task["id"]
        else:
            _cur = conn.execute("INSERT INTO metrics(publication_id,kind,due_date,data,recorded_at) VALUES(?,?,?,?,?)",
                         (pub["id"], "公众号同步", date.today().isoformat(), json.dumps(stats), now()))
            _mid = _cur.lastrowid
        notify_data_entered(conn, metric_id=_mid)  # DATA_ENTERED_V1
        matched += 1
    unmatched = [t for t in articles if t not in used]
    return {"ok": True, "matched": matched, "articles": len(articles), "unmatched": unmatched[:20]}



ACCEPTANCE = [
    ("一、内容质量", [("01", "核心观点", "看完能用一句话概括主张，举例和结论都围绕这一主张展开。"),
                        ("02", "内容逻辑", "提问有回应，观点有解释，前后无矛盾，删去重复或跑题的段落。"),
                        ("03", "黄金前三秒", "前3秒点出具体问题、反差或看点，观众能判断继续看会得到什么。"),
                        ("04", "内容合规性", "无夸大承诺或违规引流。学生姓名、正脸、成绩等已获授权或做遮挡。")]),
    ("二、拍摄质量", [("05", "画面清晰度", "人物面部对焦稳定，展示教材或板书时，手机全屏能看清关键文字。"),
                        ("06", "光线与色彩", "面部明暗适中，肤色自然，切换镜头时亮度和色温无明显跳变。"),
                        ("07", "人物形象", "衣着整洁，表情和手势与讲解内容一致，无明显分散注意力的小动作，无扭曲画面。"),
                        ("08", "口播表现", "发音清楚，英文示范可听清，停顿自然，无明显卡顿、口误或读稿感。"),
                        ("09", "收音质量", "用手机外放能听清每句话，人声忽大忽小、爆音、回声或杂音均已处理。")]),
    ("三、后期制作", [("10", "剪辑节奏", "无多余停顿、重复镜头或突兀跳切。剪切处不吞字，结尾不截断尾音。"),
                        ("11", "字幕质量", "中英文拼写、数字及断句正确，字幕与口播同步，未被平台按钮遮挡。"),
                        ("12", "素材使用", "插图、教材画面与讲解对应，并且无扭曲。"),
                        ("13", "音乐与音效", "配乐不盖过人声，音效不打断讲解，开头和结尾无突兀起停。"),
                        ("14", "视觉包装", "字体、配色和标识符合账号样式，重点标注准确，特效不遮挡讲解内容。")]),
    ("四、封面与标题", [("15", "封面与标题", "标题点明看点，成片兑现标题承诺。各平台缩略图中关键文字清晰、完整。")]),
]

# NOTIFY_V1: 系统内通知。正式版企业微信推送在此钩子接入：
# 按负责人账号映射企业微信 userid，发送 textcard（标题+body+选题详情链接），失败不阻塞主流程。
def ensure_notifications(conn):
    ensure_dual_owner(conn)
    # NOTIFY_SENT_V1: 发送人/已读时间列（旧库迁移）
    if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='notifications'").fetchone():
        for _c, _t in (("sender_id", "INTEGER"), ("sender_name", "TEXT"), ("read_at", "TEXT"),
                       ("mention_step", "TEXT")):  # MENTION_V1: @提醒的步骤 key
            if _c not in _table_cols(conn, "notifications"):
                conn.execute(f"ALTER TABLE notifications ADD COLUMN {_c} {_t}")

def notify(conn, content, type_, title, body="", owner=None, owner_id=None, metric_id=None,
           exclude_ids=None, exclude_names=None, sender_id="__actor__"):
    """按管理员通知设置路由收件人；解析不到人时退回调用方给的 owner/选题人。返回收件账号 id 列表。
    NOTIFY_SENT_V1: sender_id 默认取当前请求账号；系统自动通知显式传 None。"""
    ensure_notifications(conn)
    if sender_id == "__actor__":
        sender_id = getattr(_ACTOR, "user_id", None)
    sender_id = _valid_acct_id(conn, sender_id) if sender_id else None
    sender_name = acct_name(conn, sender_id) if sender_id else "系统"
    content = content or {}
    recip_ids = resolve_notify_recipients(conn, content, type_)
    if not recip_ids:
        fallback = _valid_acct_id(conn, owner_id) or acct_id_by_name(conn, (owner or "").strip())
        if not fallback:
            fallback = _valid_acct_id(conn, content.get("topic_owner_id")) \
                or acct_id_by_name(conn, (content.get("owner") or "").strip())
        recip_ids = [fallback] if fallback else []
    excl_ids = {int(x) for x in (exclude_ids or []) if x}
    excl_names = {(x or "").strip() for x in (exclude_names or []) if (x or "").strip()}
    _had_recips = bool(recip_ids)
    recip_ids = [uid for uid in recip_ids
                 if uid not in excl_ids and acct_name(conn, uid) not in excl_names]
    sent = []
    for uid in recip_ids:
        conn.execute("INSERT INTO notifications(content_id,owner,owner_id,type,title,body,is_read,created_at,metric_id,sender_id,sender_name)"
                     " VALUES(?,?,?,?,?,?,0,?,?,?,?)",
                     (content.get("id"), acct_name(conn, uid), uid, type_, title, body, now(), metric_id, sender_id, sender_name))
        sent.append(uid)
    if not sent and not _had_recips:
        # 无可用账号时保留一条未指定记录，不静默丢通知（收件人全被排除如录入人自己则不留）
        conn.execute("INSERT INTO notifications(content_id,owner,owner_id,type,title,body,is_read,created_at,metric_id,sender_id,sender_name)"
                     " VALUES(?,?,?,?,?,?,0,?,?,?,?)",
                     (content.get("id"), (owner or "").strip() or "未指定", None, type_, title, body, now(), metric_id, sender_id, sender_name))
    push_jobs = [(uid, title) for uid in sent]  # WECOM_PUSH_V1
    # 抄送C老师：按该类通知设置开关；已是主收件人不重复
    cfg = get_admin_routing(conn)["notify"].get(type_)
    cc = cfg["cc_boss"] if cfg else type_ not in ("已发布", "数据待录入")
    if cc:
        try:
            bid = boss_id(conn)
            if bid and bid not in sent and bid not in excl_ids and acct_name(conn, bid) not in excl_names:
                conn.execute("INSERT INTO notifications(content_id,owner,owner_id,type,title,body,is_read,created_at,sender_id,sender_name)"
                             " VALUES(?,?,?,?,?,?,0,?,?,?)",
                             (content.get("id"), acct_name(conn, bid), bid, type_,
                              "【抄送】" + title, body, now(), sender_id, sender_name))
                push_jobs.append((bid, "【抄送】" + title))  # WECOM_PUSH_V1
        except Exception:
            pass
    try:  # WECOM_PUSH_V1: 同步推企业微信，失败不阻断站内通知
        wecom_push_notify(conn, push_jobs, type_, body)
    except Exception:
        pass
    return sent

# MENTION_V1: 工作台每步 @账号。站内通知直达被@人（不走路由/不抄送），企微绑定则同步推企微深链；
# 被@人无该步权限时，双方都收到无权限提醒。权限口径与现有系统一致：
# ⑧选题验收仅管理员/验收，其余步（加工/拍摄/发布与数据）非只读可做，只读一律无权限。
MENTION_STEPS = {
    "original_script": "① 原文案", "deconstruct": "② 深度拆解",
    "viewpoint": "③ C老师观点与语料", "script": "④ 仿写脚本 / 文案",
    "is_shot": "⑤ 是否已拍摄", "cover": "⑥ 标题封面简介", "production": "⑦ 备注",
    "review": "⑧ 选题验收", "publish": "⑨ 发布与数据",
}
def mention_step_perm(role, step):
    if step == "review":
        return role in ("管理员", "验收")
    return role in ("管理员", "编辑", "验收")

def mention_notify(conn, data, user):
    ensure_notifications(conn)
    step = (data.get("step") or "").strip()
    if step not in MENTION_STEPS:
        raise BizError("被@的流程不正确")
    content = get_content(conn, data.get("content_id"))
    target_id = _valid_acct_id(conn, data.get("target_id"))
    if not target_id:
        raise BizError("被@的账号不存在或已停用")
    if target_id == user.get("id"):
        raise BizError("不能@自己，请选其他账号")
    target = acct_row(conn, target_id)
    target_name = acct_name(conn, target_id)
    sender_name = user.get("display_name") or acct_name(conn, user.get("id")) or "同事"
    label = MENTION_STEPS[step]
    head = f"{content.get('code') or ''} {content.get('title') or ''}".strip()
    note = (data.get("note") or "").strip()[:200]
    permitted = mention_step_perm(target["role"], step)
    url = f"{SITE_ORIGIN}/?topic={content['id']}&step={step}"
    jobs = []
    if permitted:
        title = f"【@你处理】{head} · {label}"
        body = (f"{sender_name} 在工作台 {label} @了你，请点这条通知（或企微卡片）直达该流程处理。"
                + (f"\n留言：{note}" if note else ""))
        conn.execute("INSERT INTO notifications(content_id,owner,owner_id,type,title,body,is_read,created_at,sender_id,sender_name,mention_step)"
                     " VALUES(?,?,?,?,?,?,0,?,?,?,?)",
                     (content["id"], target_name, target_id, "@提醒", title, body, now(),
                      user.get("id"), sender_name, step))
        jobs.append((target_id, title, url, body))
        message = f"已@ {target_name} 处理 {label}，站内通知已发送" + ("，企微同步推送" )
    else:
        need = "管理员/验收角色" if step == "review" else "非只读账号（管理员/编辑/验收）"
        title = f"【@提醒·无权限】{head} · {label}"
        body = (f"{sender_name} 在工作台 {label} @了你，但你的账号角色是「{target['role']}」，"
                f"没有处理这一步的权限（需要{need}）。请联系 {sender_name} 或管理员调整分工/权限；"
                f"双方都已收到这条提醒。" + (f"\n留言：{note}" if note else ""))
        conn.execute("INSERT INTO notifications(content_id,owner,owner_id,type,title,body,is_read,created_at,sender_id,sender_name,mention_step)"
                     " VALUES(?,?,?,?,?,?,0,?,?,?,?)",
                     (content["id"], target_name, target_id, "@无权限提醒", title, body, now(),
                      user.get("id"), sender_name, step))
        jobs.append((target_id, title, url, body))
        title2 = f"【@提醒无权限】{target_name} 无法处理 {head} · {label}"
        body2 = (f"你@的 {target_name} 角色是「{target['role']}」，没有处理 {label} 的权限（需要{need}）。"
                 f"对方也已收到无权限提醒。请改@有权限的账号，或请管理员调整其角色。")
        conn.execute("INSERT INTO notifications(content_id,owner,owner_id,type,title,body,is_read,created_at,sender_id,sender_name,mention_step)"
                     " VALUES(?,?,?,?,?,?,0,?,?,?,?)",
                     (content["id"], sender_name, user.get("id"), "@无权限提醒", title2, body2, now(),
                      user.get("id"), sender_name, step))
        jobs.append((user.get("id"), title2, url, body2))
        message = f"{target_name}（{target['role']}）无 {label} 权限，已提醒双方"
    try:
        wecom_push_notify(conn, jobs, "@提醒", body)
    except Exception:
        pass
    return {"ok": True, "permitted": permitted, "target_name": target_name,
            "step": step, "step_label": label, "message": message}

# PUBLISH_NOTIFY_V1: 发布后通知（默认C老师每平台一条，带发布链接；收件人可在设置改）
def notify_published(conn, content, platform, actual, url):
    ensure_users(conn)
    topic = content
    if content.get("parent_id"):
        row = conn.execute("SELECT * FROM contents WHERE id=?", (content["parent_id"],)).fetchone()
        if row:
            topic = rowdict(row)
    cfg = get_admin_routing(conn)["notify"].get("已发布") or {}
    if cfg.get("mode") == "boss" and not boss_id(conn):
        return
    topic_owner = acct_name(conn, topic.get("topic_owner_id")) or topic.get("owner") or "未指定"
    maker = acct_name(conn, topic.get("maker_owner_id")) or "未指定"
    link = (url or "").strip()
    body = platform + "已发布，发布日期 " + (actual or "") + chr(10) + "选题人 " + topic_owner + " · 制作负责人 " + maker + chr(10) + (("发布链接：" + link) if link else "发布链接：未填链接")
    notify(conn, topic, "已发布", "【" + platform + "已发布】" + (topic.get("code") or "") + " " + (topic.get("title") or ""), body, owner_id=boss_id(conn))

# DATA_ENTERED_V1: 数据录入/更新保存后推送「已录入数据」（收件人按通知设置，默认数据录入负责人+抄送C老师；录入人自己不收）
def notify_data_entered(conn, metric_id=None, publication_id=None):
    try:
        ensure_metric_notify(conn)
        if metric_id:
            r = conn.execute(
                "SELECT m.id AS metric_id, m.kind, p.platform,"
                " c.id AS child_id, c.board AS child_board, c.code AS child_code, c.title AS child_title,"
                " c.topic_owner_id AS child_topic_owner_id, c.maker_owner_id AS child_maker_owner_id,"
                " c.review_owner_id AS child_review_owner_id,"
                " t.id AS topic_id, t.code AS topic_code, t.title AS topic_title,"
                " t.topic_owner_id AS topic_owner_id, t.maker_owner_id AS maker_owner_id,"
                " t.review_owner_id AS review_owner_id"
                " FROM metrics m JOIN publications p ON p.id=m.publication_id"
                " JOIN contents c ON c.id=p.content_id"
                " LEFT JOIN contents t ON t.id=c.parent_id AND t.board='topic'"
                " WHERE m.id=?", (metric_id,)).fetchone()
        elif publication_id:
            r = conn.execute(
                "SELECT NULL AS metric_id, '' AS kind, p.platform,"
                " c.id AS child_id, c.board AS child_board, c.code AS child_code, c.title AS child_title,"
                " c.topic_owner_id AS child_topic_owner_id, c.maker_owner_id AS child_maker_owner_id,"
                " c.review_owner_id AS child_review_owner_id,"
                " t.id AS topic_id, t.code AS topic_code, t.title AS topic_title,"
                " t.topic_owner_id AS topic_owner_id, t.maker_owner_id AS maker_owner_id,"
                " t.review_owner_id AS review_owner_id"
                " FROM publications p JOIN contents c ON c.id=p.content_id"
                " LEFT JOIN contents t ON t.id=c.parent_id AND t.board='topic'"
                " WHERE p.id=?", (publication_id,)).fetchone()
        else:
            return []
        if not r:
            return []
        topic = {"id": r["topic_id"] or r["child_id"],
                 "code": r["topic_code"] or r["child_code"] or "",
                 "title": r["topic_title"] or r["child_title"] or "",
                 "topic_owner_id": r["topic_owner_id"] or r["child_topic_owner_id"],
                 "maker_owner_id": r["maker_owner_id"] or r["child_maker_owner_id"],
                 "review_owner_id": r["review_owner_id"] or r["child_review_owner_id"]}
        platform = r["platform"] or BOARDS.get(r["child_board"], r["child_board"] or "")
        kind = r["kind"] or "数据"
        actor = getattr(_ACTOR, "user_id", None)
        recorder = acct_name(conn, actor) if actor else "系统"
        title = f"【已录入数据】{topic['code']} {topic['title']} · {platform} · {kind}节点"
        body = f"{platform} {kind}数据已录入，录入人 {recorder}，录入时间 {now()}。点这条通知查看选题。"
        return notify(conn, topic, "已录入数据", title, body,
                      metric_id=r["metric_id"], exclude_ids=[actor] if actor else None)
    except Exception:
        return []

def read_notifications(conn, data, user=None):
    # READ_SYNC_V1: 通知中心标已读/打开数据通知/全部标已读 -> 对应数据任务同步标已读
    # (metrics.ignored=1)，发布页角标同步减少；顶部任务小框仍显示直到补录。
    ensure_notifications(conn)
    ensure_metric_notify(conn)
    metric_ids = []
    # NOTIFY_MINE_V1: 只能标自己的通知已读（管理员也不例外）
    _uid = (user or {}).get("id")
    _uname = (user or {}).get("display_name")
    _mine = "(owner_id=? OR (owner_id IS NULL AND owner=?))"
    if data.get("all"):
        metric_ids = [r["metric_id"] for r in conn.execute(
            "SELECT metric_id FROM notifications WHERE type='数据待录入' AND is_read=0"
            " AND metric_id IS NOT NULL AND " + _mine,
            (_uid, _uname)).fetchall()]
        conn.execute("UPDATE notifications SET is_read=1, read_at=strftime('%Y-%m-%d %H:%M:%S','now','localtime') WHERE is_read=0 AND " + _mine,
                     (_uid, _uname))
    elif data.get("id"):
        row = conn.execute("SELECT type, metric_id FROM notifications WHERE id=? AND " + _mine,
                           (data["id"], _uid, _uname)).fetchone()
        if row and row["type"] == "数据待录入" and row["metric_id"]:
            metric_ids = [row["metric_id"]]
        if row:
            conn.execute("UPDATE notifications SET is_read=1, read_at=strftime('%Y-%m-%d %H:%M:%S','now','localtime') WHERE id=? AND is_read=0", (data["id"],))
    else:
        raise BizError("请指定通知 id 或 all")
    metrics_read = 0
    for mid in metric_ids:
        cur = conn.execute(
            "UPDATE metrics SET ignored=1 WHERE id=? AND COALESCE(ignored,0)!=1"
            " AND (recorded_at IS NULL OR recorded_at='')", (mid,))
        metrics_read += cur.rowcount
    unread = conn.execute("SELECT COUNT(*) c FROM notifications WHERE is_read=0 AND " + _mine,
                          (_uid, _uname)).fetchone()["c"]
    return {"ok": True, "unread": unread, "metrics_read": metrics_read}

def submit_review(conn, data, reviewer="", reviewer_id=None):
    """只有视频需要审核，按对标选题（topic）做15项成片验收；公众号不审核。"""
    content = get_content(conn, data.get("content_id"))
    if content["board"] != "topic":
        raise BizError("审核按对标选题进行，请到审核中心选择选题验收（平台视频/公众号不再单独审核）")
    if content["stage"] not in ("已确定", "创作中", "待审核", "待修改", "待发布"):
        raise BizError(f"当前阶段「{content['stage']}」不能提交选题验收")
    items = data.get("items") or []
    conclusion = data.get("conclusion")
    if len(items) != 15:
        raise BizError("成片验收表15项必须逐项评定（✓通过/×需修改/—不适用）")
    for it in items:
        if it.get("result") not in ("通过", "需修改", "不适用"):
            raise BizError(f"「{it.get('name')}」未评定，请选 ✓/×/—")
        if it["result"] == "需修改" and not ((it.get("suggestion") or it.get("issue") or "").strip()):
            raise BizError(f"「{it.get('name')}」选了×需修改，必须填修改说明")
    if conclusion not in ("通过可发布", "退回修改", "待核实暂停发布"):
        raise BizError("发布结论应为：通过可发布 / 退回修改 / 待核实暂停发布")
    if conclusion == "通过可发布" and any(it["result"] == "需修改" for it in items):
        raise BizError("验收表有×需修改项，结论不能选「通过可发布」")
    if conclusion == "退回修改" and not any(it["result"] == "需修改" for it in items):
        raise BizError("退回修改需至少有一项×并写明修改说明")
    ensure_stats_v2(conn)
    conn.execute("INSERT INTO reviews(content_id,gate,conclusion,items,snapshot_hash,note,reviewer,created_at,reviewer_id) VALUES(?,?,?,?,?,?,?,?,?)",
                 (content["id"], "final", conclusion, json.dumps(items, ensure_ascii=False),
                  content_hash(content), data.get("note", ""), (reviewer or data.get("reviewer") or "管理员"), now(),
                  reviewer_id or acct_id_by_name(conn, reviewer or data.get("reviewer") or "")))
    target = {"通过可发布": "待发布", "退回修改": "待修改", "待核实暂停发布": "待审核"}[conclusion]
    # STAGE_SYNC_PUBLISHED: 四平台已发布的选题，撤销后重新验收通过应回到已发布，而不是待发布
    if conclusion == "通过可发布":
        pub_boards = {r["board"] for r in conn.execute(
            "SELECT DISTINCT c.board AS board FROM contents c JOIN publications p ON p.content_id=c.id"
            " WHERE c.parent_id=? AND p.status='已发布'", (content["id"],))}
        if {"douyin", "channels", "xhs", "wechat"} <= pub_boards:
            target = "已发布"
    conn.execute("UPDATE contents SET stage=?, updated_at=? WHERE id=?", (target, now(), content["id"]))
    # 已分发的视频平台子内容同步阶段；公众号不审核、不受影响；已发布的不回退
    conn.execute("UPDATE contents SET stage=?, updated_at=? WHERE parent_id=? AND board IN ('douyin','channels','xhs')"
                 " AND stage NOT IN ('已发布','待复盘','已完成')", (target, now(), content["id"]))
    fixes = [it for it in items if it.get("result") == "需修改"]
    fix_lines = "\n".join(f"× {it.get('no','')} {it.get('name','')}：{(it.get('suggestion') or it.get('issue') or '').strip()}"
                           for it in fixes)
    note = (data.get("note") or "").strip()
    head = f"{content['code']} {content['title']}"
    if conclusion == "退回修改":
        notify(conn, content, "退回修改", f"【退回修改】{head}",
               f"成片验收退回，{len(fixes)} 项需修改：\n{fix_lines}" + (f"\n备注：{note}" if note else ""),
               owner_id=content.get("maker_owner_id"))
    elif conclusion == "待核实暂停发布":
        notify(conn, content, "待核实", f"【待核实暂停发布】{head}",
               ("需核实事项：" + note if note else "验收结论为待核实，暂停发布，请核实后重新验收。")
               + (f"\n另有 {len(fixes)} 项需修改：\n{fix_lines}" if fixes else ""),
               owner_id=content.get("maker_owner_id"))
    else:
        notify(conn, content, "验收通过", f"【验收通过】{head}",
               "成片验收通过，可发布（抖音/视频号/小红书已同步待发布）。" + (f"\n备注：{note}" if note else ""),
               owner_id=content.get("topic_owner_id"))
    log_topic(conn, reviewer or data.get("reviewer"), conclusion, content, note)
    return get_content(conn, content["id"])


# BADGE_WORKSHOP_V1: 加工中心首次「提交审核」——推进待审核 + 通知审核负责人，审核角标随即亮。
# 之前只有退回后重新提交一条路径，新敲定选题停在已确定/创作中，审核角标不亮、也没人收到通知。
def submit_for_review(conn, data, submitter=""):
    content = get_content(conn, data.get("content_id"))
    if content["board"] != "topic":
        raise BizError("提交审核按对标选题进行，请在加工中心对选题提交")
    if content["stage"] == "待审核":
        raise BizError("这条选题已提交审核，正在审核中心等待验收")
    if content["stage"] not in ("已确定", "创作中", "待修改"):
        raise BizError(f"当前阶段「{content['stage']}」不能提交审核")
    detail = content.get("detail") or {}
    if not (detail.get("final_url") or "").strip():
        raise BizError("请先填成片链接（夸克/百度网盘）并保存，再提交审核")
    # 退回/待核实后从加工中心点提交，走原重新提交逻辑（通知与横幅一致）
    last = conn.execute(
        "SELECT * FROM reviews WHERE content_id=? AND gate='final' ORDER BY id DESC LIMIT 1",
        (content["id"],)).fetchone()
    if content["stage"] == "待修改" and last and last["conclusion"] in (
            "退回修改", "待核实暂停发布", "撤销验收", "过审失效"):
        return resubmit_review(conn, data, submitter)
    note = (data.get("note") or "").strip()
    submitter = (submitter or "").strip() or (content.get("owner") or "负责人")
    conn.execute("INSERT INTO reviews(content_id,gate,conclusion,items,snapshot_hash,note,reviewer,created_at) VALUES(?,?,?,?,?,?,?,?)",
                 (content["id"], "final", "提交审核", "[]", content_hash(content),
                  note, submitter, now()))
    conn.execute("UPDATE contents SET stage='待审核', updated_at=? WHERE id=?", (now(), content["id"]))
    conn.execute("UPDATE contents SET stage='待审核', updated_at=? WHERE parent_id=? AND board IN ('douyin','channels','xhs')"
                 " AND stage NOT IN ('已发布','待复盘','已完成')", (now(), content["id"]))
    log_topic(conn, submitter, "提交审核", content, note)
    ensure_dual_owner(conn)
    head = f"{content['code']} {content['title']}"
    body = f"{submitter} 已提交审核，成片链接已填，请到审核中心验收。" + (f"\n说明：{note}" if note else "")
    sent = notify(conn, content, "提交审核", f"【提交审核】{head}", body,
                  owner_id=content.get("review_owner_id") or default_review_id(conn),
                  exclude_names=[submitter])
    return {"ok": True, "notified": [acct_name(conn, uid) for uid in sent]}


# RESUBMIT_V1: 负责人修改完成后重新提交验收，通知优先审核负责人 + 管理员兜底（去重）
def resubmit_review(conn, data, submitter=""):
    content = get_content(conn, data.get("content_id"))
    if content["board"] != "topic":
        raise BizError("重新提交验收按对标选题进行")
    last = conn.execute(
        "SELECT * FROM reviews WHERE content_id=? AND gate='final' ORDER BY id DESC LIMIT 1",
        (content["id"],)).fetchone()
    if not last or last["conclusion"] not in ("退回修改", "待核实暂停发布", "撤销验收", "过审失效"):
        raise BizError("这条选题当前不在退回/待核实状态，无需重新提交")
    if content["stage"] not in ("待修改", "待审核"):
        raise BizError(f"当前阶段「{content['stage']}」不能重新提交验收")
    note = (data.get("note") or "").strip()
    submitter = (submitter or "").strip() or (content.get("owner") or "负责人")
    conn.execute("INSERT INTO reviews(content_id,gate,conclusion,items,snapshot_hash,note,reviewer,created_at) VALUES(?,?,?,?,?,?,?,?)",
                 (content["id"], "final", "重新提交验收", "[]", content_hash(content),
                  note, submitter, now()))
    conn.execute("UPDATE contents SET stage='待审核', updated_at=? WHERE id=?", (now(), content["id"]))
    conn.execute("UPDATE contents SET stage='待审核', updated_at=? WHERE parent_id=? AND board IN ('douyin','channels','xhs')"
                 " AND stage NOT IN ('已发布','待复盘','已完成')", (now(), content["id"]))
    log_topic(conn, submitter, "重新提交验收", content, note)
    ensure_dual_owner(conn)
    last_reviewer = (last["reviewer"] or "").strip()
    head = f"{content['code']} {content['title']}"
    body = f"{submitter} 已修改完成，重新提交验收，请到审核中心验收。" + (f"\n修改说明：{note}" if note else "")
    sent = notify(conn, content, "重新提交", f"【重新提交验收】{head}", body,
                  owner_id=content.get("review_owner_id") or default_review_id(conn),
                  exclude_names=[submitter])
    recipients = [acct_name(conn, uid) for uid in sent]
    if not recipients and last_reviewer and last_reviewer != submitter:
        notify(conn, content, "重新提交", f"【重新提交验收】{head}", body, owner=last_reviewer)
        recipients = [last_reviewer]
    return {"ok": True, "notified": recipients}


def revoke_review(conn, cid, actor=None):
    c = get_content(conn, cid)
    if c["board"] != "topic":
        raise BizError("只有选题可以撤销验收")
    if c["stage"] not in ("待发布", "已发布", "待复盘", "已完成"):
        raise BizError("这条选题还没验收通过，不需要撤销")
    conn.execute("INSERT INTO reviews(content_id,gate,conclusion,items,snapshot_hash,note,reviewer,created_at) VALUES(?,?,?,?,?,?,?,?)",
                 (cid, "final", "撤销验收", "[]", content_hash(c), "手动撤销验收，打回待验收", "管理员", now()))
    conn.execute("UPDATE contents SET stage='待审核', updated_at=? WHERE id=?", (now(), cid))
    conn.execute("UPDATE contents SET stage='待审核', updated_at=? WHERE parent_id=? AND board IN ('douyin','channels','xhs') AND stage!='已发布'",
                 (now(), cid))
    notify(conn, c, "撤销验收", f"【撤销验收】{c['code']} {c['title']}",
           "验收已被撤销，选题打回待验收，请处理后重新提交验收。", owner_id=c.get("maker_owner_id"))
    log_topic(conn, actor, "撤销验收", c)
    return {"ok": True}


def ensure_topic_children(conn, topic_id):
    """按选题展开四平台子内容（缺哪个补哪个），返回 {board: child}。"""
    topic = get_content(conn, topic_id)
    if topic["board"] != "topic":
        raise BizError("请选择选题库选题")
    kids = {}
    for b in PLATFORMS:
        row = conn.execute("SELECT id FROM contents WHERE parent_id=? AND board=?", (topic_id, b)).fetchone()
        kids[b] = get_content(conn, row["id"]) if row else create_sync_child(conn, topic_id, b)
    return kids

def _topic_pub(conn, child_id):
    row = conn.execute(
        "SELECT * FROM publications WHERE content_id=? AND status!='已撤回' ORDER BY id DESC LIMIT 1",
        (child_id,)).fetchone()
    return rowdict(row) if row else None

def expand_topic_publications(conn, data):
    """选选题 -> 自动展开四平台发布记录（计划），已有记录不重复建。"""
    kids = ensure_topic_children(conn, data.get("topic_id"))
    out = []
    for b in PLATFORMS:
        pub = _topic_pub(conn, kids[b]["id"])
        if not pub:
            pub = save_publication(conn, {"content_id": kids[b]["id"], "platform": BOARDS[b],
                                          "account": data.get("account") or "主账号", "status": "计划"})
        out.append(pub)
    return {"ok": True, "publications": out}

def publish_topic(conn, data):
    """按选题确认发布：boards 指定平台（视频三平台一键 / 公众号单独），同一日期，
    链接各平台各填（urls）或留空待补。复用 save_publication 的验收门禁与数据任务生成。"""
    topic = get_content(conn, data.get("topic_id"))
    if topic["board"] != "topic":
        raise BizError("请选择选题库选题")
    boards = [b for b in (data.get("boards") or ["douyin", "channels", "xhs"]) if b in PLATFORMS]
    if not boards:
        raise BizError("请选择要确认发布的平台")
    actual = data.get("actual_date") or None
    if not actual:
        raise BizError("确认已发布必须填写实际发布日期")
    kids = ensure_topic_children(conn, topic["id"])
    urls = data.get("urls") or {}
    accounts = data.get("accounts") or {}
    out = []
    for b in boards:
        old = _topic_pub(conn, kids[b]["id"])
        out.append(save_publication(conn, {
            "id": old["id"] if old else None, "content_id": kids[b]["id"], "platform": BOARDS[b],
            "account": accounts.get(b) or (old or {}).get("account") or data.get("account") or "主账号",
            "status": "已发布", "actual_date": actual,
            "url": urls.get(b) if urls.get(b) is not None else ((old or {}).get("url") or "")}))
    # 视频三平台都已发布 -> 选题本身进已发布（公众号节奏独立，不影响）
    stages = {r["board"]: r["stage"] for r in conn.execute(
        "SELECT board, stage FROM contents WHERE parent_id=?", (topic["id"],)).fetchall()}
    if all(stages.get(b) == "已发布" for b in ("douyin", "channels", "xhs")):
        conn.execute("UPDATE contents SET stage='已发布', updated_at=? WHERE id=?", (now(), topic["id"]))
    return {"ok": True, "publications": out}


def _sync_topic_publish_stage(conn, topic_id):
    """UNPUBLISH_V1: 视频三平台全已发布->选题已发布，否则已发布类阶段回待发布。"""
    stages = {r["board"]: r["stage"] for r in conn.execute(
        "SELECT board, stage FROM contents WHERE parent_id=?", (topic_id,)).fetchall()}
    topic = get_content(conn, topic_id)
    if all(stages.get(b) == "已发布" for b in ("douyin", "channels", "xhs")):
        conn.execute("UPDATE contents SET stage='已发布', updated_at=? WHERE id=?", (now(), topic_id))
    elif topic["stage"] in ("已发布", "待复盘", "已完成"):
        conn.execute("UPDATE contents SET stage='待发布', updated_at=? WHERE id=?", (now(), topic_id))

def unpublish_topic(conn, data):
    """UNPUBLISH_V1 撤销发布：boards 指定平台（缺省四平台）或 publication_id 单条。
    发布记录回计划、子内容/选题回待发布（绿色消失）、未录数据任务暂停不再逾期提醒，
    通知选题人+制作负责人并抄送C老师。重新一键确认即可再发布并恢复任务。"""
    ensure_metric_ignore(conn); ensure_notifications(conn)
    topic = get_content(conn, data.get("topic_id"))
    if topic["board"] != "topic":
        raise BizError("请选择选题库选题")
    boards = [b for b in (data.get("boards") or PLATFORMS) if b in PLATFORMS]
    done = []
    for b in boards:
        row = conn.execute("SELECT id FROM contents WHERE parent_id=? AND board=?", (topic["id"], b)).fetchone()
        if not row:
            continue
        pub = _topic_pub(conn, row["id"])
        if not pub or pub["status"] != "已发布":
            continue
        if data.get("publication_id") and pub["id"] != data["publication_id"]:
            continue
        conn.execute("UPDATE publications SET status='计划', actual_date=NULL, updated_at=? WHERE id=?", (now(), pub["id"]))
        _clear_actual_publish(conn, row["id"], topic["id"])
        conn.execute("UPDATE contents SET stage='待发布', updated_at=? WHERE id=?", (now(), row["id"]))
        conn.execute("UPDATE metrics SET paused=1 WHERE publication_id=? AND (recorded_at IS NULL OR recorded_at='')", (pub["id"],))
        conn.execute("UPDATE notifications SET is_read=1, read_at=strftime('%Y-%m-%d %H:%M:%S','now','localtime')"
                     " WHERE type='数据待录入' AND is_read=0 AND metric_id IN (SELECT id FROM metrics WHERE publication_id=?)", (pub["id"],))
        done.append(BOARDS[b])
    if not done:
        raise BizError("没有已发布的平台可撤销")
    _sync_topic_publish_stage(conn, topic["id"])
    names = "、".join(done)
    notify(conn, topic, "撤销发布", "【撤销发布】" + (topic.get("code") or "") + " " + (topic.get("title") or ""),
           names + "已撤销发布，选题回到待发布；数据任务已暂停，重新发布后恢复。")
    try:
        log_topic(conn, getattr(_ACTOR, "user_name", None) or "系统", "撤销发布", topic, names)
    except Exception:
        pass
    return {"ok": True, "unpublished": done}

def save_publication(conn, data):
    pid = data.get("id")
    content = get_content(conn, data.get("content_id"))
    if content["board"] == "topic":
        raise BizError("选题库选题不能直接发布，请发布分发到平台的内容")
    platform = data.get("platform") or BOARDS[content["board"]]
    account = (data.get("account") or "主账号").strip()
    status = data.get("status") or "计划"
    if status not in ("计划", "已发布", "已撤回"):
        raise BizError("发布状态不正确")
    dup = conn.execute(
        "SELECT id FROM publications WHERE content_id=? AND platform=? AND account=? AND status!='已撤回' AND id IS NOT ?",
        (content["id"], platform, account, pid)).fetchone()
    if dup and status != "已撤回":
        raise BizError("同内容同平台同账号已有发布记录，请编辑原记录，不要重复建")
    actual = data.get("actual_date") or None
    if status == "已发布":
        if not actual:
            raise BizError("确认已发布必须填写实际发布日期")
        if content["stage"] in ("待讨论", "暂缓", "已淘汰"):
            raise BizError(f"当前阶段「{content['stage']}」不能确认发布")
        if content["board"] != "wechat" and not topic_approved(conn, content):
            raise BizError("对标选题成片验收未通过（或过审后已修改），视频不能确认发布；请先到审核中心按选题验收")
        # 公众号不审核：已确定起即可直接确认发布
    old_status = None
    if pid:
        old = rowdict(conn.execute("SELECT * FROM publications WHERE id=?", (pid,)).fetchone())
        if not old:
            raise BizError("发布记录不存在")
        old_status = old.get("status")
        conn.execute("UPDATE publications SET platform=?,account=?,status=?,planned_date=?,actual_date=?,url=?,updated_at=? WHERE id=?",
                     (platform, account, status, data.get("planned_date") or None, actual, data.get("url", ""), now(), pid))
    else:
        cur = conn.execute("INSERT INTO publications(content_id,platform,account,status,planned_date,actual_date,url,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                           (content["id"], platform, account, status, data.get("planned_date") or None, actual, data.get("url", ""), now(), now()))
        pid = cur.lastrowid
    if status == "已发布":
        _record_actual_publish(conn, content, actual)
        if old_status != "已发布":
            notify_published(conn, content, platform, actual, data.get("url", ""))
        conn.execute("UPDATE contents SET stage='已发布', updated_at=? WHERE id=?", (now(), content["id"]))
        base = date.fromisoformat(actual)
        for kind, days in (("24小时", 1), ("7天", 7), ("30天", 30)):
            due = (base + timedelta(days=days)).isoformat()
            ensure_metric_notify(conn)
            conn.execute("INSERT INTO metrics(publication_id,kind,due_date,data) VALUES(?,?,?,'{}')"
                         " ON CONFLICT(publication_id,kind) DO UPDATE SET due_date=excluded.due_date, notified_at=NULL, paused=0 WHERE metrics.recorded_at IS NULL",
                         (pid, kind, due))
    if status in ("计划", "已撤回") and old_status == "已发布":  # UNPUBLISH_V1
        _clear_actual_publish(conn, content["id"], content.get("parent_id"))
        ensure_metric_ignore(conn)
        conn.execute("UPDATE metrics SET paused=1 WHERE publication_id=? AND (recorded_at IS NULL OR recorded_at='')", (pid,))
        conn.execute("UPDATE contents SET stage='待发布', updated_at=? WHERE id=? AND stage IN ('已发布','待复盘','已完成')", (now(), content["id"]))
        if content.get("parent_id"):
            _sync_topic_publish_stage(conn, content["parent_id"])
    return rowdict(conn.execute("SELECT * FROM publications WHERE id=?", (pid,)).fetchone())

def next_meeting_date(conn):
    wd = int(get_setting(conn, "meeting_weekday", "3"))
    today = date.today()
    delta = (wd - today.isoweekday()) % 7
    return today + timedelta(days=delta)

def ensure_meeting(conn):
    m = conn.execute("SELECT * FROM meetings WHERE status='待开' ORDER BY meet_date LIMIT 1").fetchone()
    if not m:
        return None
    topics = conn.execute(
        "SELECT id FROM contents WHERE stage='待讨论' AND (board='topic' OR (board='douyin' AND parent_id IS NULL))").fetchall()
    for t in topics:
        conn.execute("INSERT OR IGNORE INTO meeting_items(meeting_id,content_id) VALUES(?,?)", (m["id"], t["id"]))
    return rowdict(m)

# ATTENDEES_V1: 参会人选现有账号姓名多选，存姓名列表文本，兼容旧自由文本
def normalize_attendees(value, fallback=None):
    if isinstance(value, (list, tuple)):
        names = [str(x).strip() for x in value if str(x).strip()]
        if not names:
            raise BizError("请至少选择一位参会人")
        return "、".join(dict.fromkeys(names))
    text = str(value or "").strip()
    if text:
        return text
    if fallback:
        return fallback
    raise BizError("请至少选择一位参会人")


def create_meeting(conn, data):
    if conn.execute("SELECT id FROM meetings WHERE status='待开'").fetchone():
        raise BizError("已有一场未结束的选题会，请先结束它再生成新会议")
    d = data.get("meet_date") or date.today().isoformat()
    att = normalize_attendees(
        data.get("attendees"),
        fallback=None if "attendees" in data else get_setting(conn, "meeting_attendees", "管理员、编辑、C老师"))
    cur = conn.execute("INSERT INTO meetings(meet_date,title,attendees,status,created_at) VALUES(?,?,?,?,?)",
                       (d, f"{d} 选题会", att, "待开", now()))
    set_setting(conn, "meeting_attendees", att)
    ensure_meeting(conn)
    return {"ok": True, "id": cur.lastrowid, "meet_date": d}

def decide_item(conn, data, actor=None):
    item = rowdict(conn.execute("SELECT * FROM meeting_items WHERE id=?", (data.get("item_id"),)).fetchone())
    if not item:
        raise BizError("议程条目不存在")
    meeting = rowdict(conn.execute("SELECT * FROM meetings WHERE id=?", (item["meeting_id"],)).fetchone())
    if meeting["status"] == "已结束":
        raise BizError("会议已结束，只读")
    decision = data.get("decision")
    if decision not in ("敲定拍摄", "下周再议", "暂缓", "淘汰"):
        raise BizError("请先选择决定（敲定拍摄/下周再议/暂缓/淘汰）")
    content = get_content(conn, item["content_id"])
    if decision == "敲定拍摄":
        if not data.get("shoot_date") or not data.get("publish_date"):
            pass  # 拍摄/发布日期可后补，不阻塞敲定
        topic_id, maker_id, review_id, owner_name = resolve_owner_ids(conn, data, content)
        conn.execute("UPDATE contents SET owner=?,topic_owner_id=?,maker_owner_id=?,review_owner_id=?,priority=?,shoot_date=?,publish_date=?,sync_targets=?,updated_at=? WHERE id=?",
                     (owner_name, topic_id, maker_id, review_id, data.get("priority") or content["priority"],
                      data.get("shoot_date") or None, data.get("publish_date") or None,
                      json.dumps(data.get("sync_targets") or [], ensure_ascii=False), now(), content["id"]))
        if content["stage"] in ("待讨论", "暂缓"):
            transition(conn, get_content(conn, content["id"]), "已确定")
        elif content["stage"] == "已淘汰":
            conn.execute("UPDATE contents SET stage='已确定', pause_reason=NULL WHERE id=?", (content["id"],))
        elif content["stage"] not in ("已确定", "创作中"):
            raise BizError(f"当前阶段「{content['stage']}」不能敲定拍摄")
        # 自动生成所选平台内容（默认四平台全选，已存在的跳过防重复）
        targets = [b for b in (data.get("sync_targets") or PLATFORMS) if b in PLATFORMS]
        for b in targets:
            if content["board"] == "douyin" and b == "douyin":
                continue  # 旧结构：议程条目本身就是抖音内容
            exists = conn.execute("SELECT id FROM contents WHERE parent_id=? AND board=?",
                                  (content["id"], b)).fetchone()
            if exists:
                conn.execute("UPDATE contents SET shoot_date=?,publish_date=?,owner=?,topic_owner_id=?,maker_owner_id=?,review_owner_id=?,updated_at=? WHERE id=?",
                             (data.get("shoot_date") or None, data.get("publish_date") or None,
                              owner_name, topic_id, maker_id, review_id, now(), exists["id"]))
                continue
            create_sync_child(conn, content["id"], b, shoot_date=data.get("shoot_date"),
                              publish_date=data.get("publish_date"),
                              owner=owner_name,
                              priority=data.get("priority") or content["priority"])
    elif decision in ("暂缓", "淘汰"):
        if not (data.get("reason") or "").strip():
            raise BizError(f"{decision}必须填写原因")
        target = "暂缓" if decision == "暂缓" else "已淘汰"
        if content["stage"] != target:
            transition(conn, content, target, data["reason"])
    if decision == "下周再议" and content["stage"] in ("已确定", "暂缓", "已淘汰"):
        conn.execute("UPDATE contents SET stage='待讨论', pause_reason=NULL WHERE id=?", (content["id"],))
    conn.execute("UPDATE meeting_items SET decision=?,reason=?,decided_at=? WHERE id=?",
                 (decision, data.get("reason", ""), now(), item["id"]))
    if item.get("decision") != decision and content["board"] == "topic" and not content.get("is_test"):
        log_topic(conn, actor, decision, content, (data.get("reason") or "").strip())
    if decision == "敲定拍摄" and item.get("decision") != "敲定拍摄":
        fresh = get_content(conn, content["id"])
        body = (f"选题会已敲定拍摄，选题负责人 {acct_name(conn, fresh.get('topic_owner_id')) or fresh.get('owner') or '未指定'}，"
                f"制作负责人 {acct_name(conn, fresh.get('maker_owner_id')) or '未指定'}，"
                f"审核负责人 {acct_name(conn, fresh.get('review_owner_id')) or '未指定'}，"
                f"拍摄 {fresh.get('shoot_date') or '待定'}，发布 {fresh.get('publish_date') or '待定'}。")
        notify(conn, fresh, "会议敲定", f"【选题会敲定】{fresh['code']} {fresh['title']}", body,
               owner_id=fresh.get("topic_owner_id"))
    return {"ok": True}

def bulk_next_week(conn, meeting_id, actor=None):
    # MEETING_NEXTWEEK_V1: 未决定一键下周再议，已决定不动；逐条走 decide_item 留操作记录
    meeting = rowdict(conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone())
    if not meeting:
        raise BizError("会议不存在")
    if meeting["status"] == "已结束":
        raise BizError("会议已结束，只读")
    items = [rowdict(r) for r in conn.execute(
        "SELECT * FROM meeting_items WHERE meeting_id=? AND (decision IS NULL OR decision='') ORDER BY id",
        (meeting_id,)).fetchall()]
    for i in items:
        decide_item(conn, {"item_id": i["id"], "decision": "下周再议", "reason": ""}, actor)
    return {"ok": True, "count": len(items)}

def finish_meeting(conn, meeting_id, notes=""):
    meeting = rowdict(conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone())
    if not meeting:
        raise BizError("会议不存在")
    items = [rowdict(r) for r in conn.execute(
        "SELECT mi.*, c.code, c.title, c.shoot_date, c.publish_date, c.owner, c.topic_owner_id, c.maker_owner_id, c.review_owner_id FROM meeting_items mi JOIN contents c ON c.id=mi.content_id WHERE mi.meeting_id=?",
        (meeting_id,)).fetchall()]
    pending = [i for i in items if not i["decision"]]
    # MEETING_END_V1: 未决定不阻断结束（前端确认提醒）；未决定的保持待讨论，下次选题会继续
    lines = [f"选题会纪要 {meeting['meet_date']} 参会：{meeting['attendees']}"]
    for d in ("敲定拍摄", "下周再议", "暂缓", "淘汰"):
        sel = [i for i in items if i["decision"] == d]
        lines.append(f"\n【{d}】{len(sel)} 条")
        for i in sel:
            extra = (f" 拍摄{i['shoot_date']} 发布{i['publish_date']} 选题负责人{acct_name(conn, i.get('topic_owner_id')) or i['owner'] or '未指定'}"
                     f" 制作负责人{acct_name(conn, i.get('maker_owner_id')) or '未指定'}"
                     f" 审核负责人{acct_name(conn, i.get('review_owner_id')) or '未指定'}") if d == "敲定拍摄" else (f" 原因：{i['reason']}" if i["reason"] else "")
            lines.append(f"- {i['code']} {i['title']}{extra}")
    if pending:
        lines.append(f"\n【未决定】{len(pending)} 条（保持待讨论，下次选题会继续）")
        for i in pending:
            lines.append(f"- {i['code']} {i['title']}")
    if notes:
        lines.append("\n补充：" + notes)
    minutes = "\n".join(lines)
    conn.execute("UPDATE meetings SET status='已结束', minutes=?, notes=? WHERE id=?", (minutes, notes, meeting_id))
    return {"minutes": minutes, "pending": len(pending)}


# MEETING_TRASH_V1: 历史会议删除进回收站，可撤回；只删会议与议程项，不动选题/平台内容
def ensure_trash(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS trash("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, "
                 "payload TEXT DEFAULT '{}', deleted_at TEXT)")

def delete_meeting(conn, meeting_id):
    ensure_trash(conn)
    meeting = rowdict(conn.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone())
    if not meeting:
        raise BizError("会议不存在")
    if meeting["status"] != "已结束":
        raise BizError("只有已结束的历史会议可以删除；未结束的会议请先结束它")
    items = [rowdict(r) for r in conn.execute(
        "SELECT * FROM meeting_items WHERE meeting_id=? ORDER BY id", (meeting_id,)).fetchall()]
    payload = {"meeting": meeting, "items": items}
    cur = conn.execute("INSERT INTO trash(kind,payload,deleted_at) VALUES('meeting',?,?)",
                       (json.dumps(payload, ensure_ascii=False), now()))
    conn.execute("DELETE FROM meeting_items WHERE meeting_id=?", (meeting_id,))
    conn.execute("DELETE FROM meetings WHERE id=?", (meeting_id,))
    return {"ok": True, "trash_id": cur.lastrowid}

def restore_meeting(conn, trash_id):
    ensure_trash(conn)
    row = rowdict(conn.execute("SELECT * FROM trash WHERE id=? AND kind='meeting'", (trash_id,)).fetchone())
    if not row:
        raise BizError("回收站里没有这条删除记录")
    payload = row.get("payload") or {}
    meeting = payload.get("meeting") or {}
    items = payload.get("items") or []
    if not meeting:
        raise BizError("删除记录损坏，无法恢复")
    # 尽量保留原会议 id（已被占用则用新 id）；恢复后状态为已结束，回到历史会议
    cols = ("meet_date", "title", "attendees", "status", "notes", "minutes", "is_test", "created_at")
    vals = [meeting.get(c) for c in cols]
    vals[cols.index("status")] = "已结束"
    old_id = meeting.get("id")
    if old_id and not conn.execute("SELECT id FROM meetings WHERE id=?", (old_id,)).fetchone():
        conn.execute(f"INSERT INTO meetings(id,{','.join(cols)}) VALUES({','.join('?' * (len(cols) + 1))})",
                     [old_id] + vals)
        new_id = old_id
    else:
        cur = conn.execute(f"INSERT INTO meetings({','.join(cols)}) VALUES({','.join('?' * len(cols))})", vals)
        new_id = cur.lastrowid
    restored = skipped = 0
    for it in items:
        # 选题已被删除的议程项无法完整恢复，跳过并计数
        if not conn.execute("SELECT id FROM contents WHERE id=?", (it.get("content_id"),)).fetchone():
            skipped += 1
            continue
        item_cols = ("meeting_id", "content_id", "decision", "reason", "decided_at")
        item_vals = [new_id, it.get("content_id"), it.get("decision"), it.get("reason"), it.get("decided_at")]
        old_item_id = it.get("id")
        if old_item_id and not conn.execute("SELECT id FROM meeting_items WHERE id=?", (old_item_id,)).fetchone():
            conn.execute(f"INSERT OR IGNORE INTO meeting_items(id,{','.join(item_cols)}) "
                         f"VALUES({','.join('?' * (len(item_cols) + 1))})", [old_item_id] + item_vals)
        else:
            conn.execute(f"INSERT OR IGNORE INTO meeting_items({','.join(item_cols)}) "
                         f"VALUES({','.join('?' * len(item_cols))})", item_vals)
        restored += 1
    conn.execute("DELETE FROM trash WHERE id=?", (trash_id,))
    return {"ok": True, "meeting_id": new_id, "restored_items": restored, "skipped_items": skipped}

def purge_trash(conn, trash_id):
    ensure_trash(conn)
    cur = conn.execute("DELETE FROM trash WHERE id=? AND kind='meeting'", (trash_id,))
    if cur.rowcount == 0:
        raise BizError("回收站里没有这条删除记录")
    return {"ok": True}


# BACKUP_V1: 管理员数据备份（数据库快照+JSON导出打包 zip，自动备份每日保留7份，恢复前自动备份）
BACKUP_KINDS = ("manual", "auto", "pre-restore")
_BACKUP_RE = re.compile(r"^backup-(\d{8})-(\d{6})-(manual|auto|pre-restore)(?:-\d+)?\.zip$")

def _backup_dir():
    os.makedirs(BACKUP_DIR, exist_ok=True)
    return BACKUP_DIR

def _backup_path(name):
    name = (name or "").strip()
    if not _BACKUP_RE.fullmatch(name):
        raise BizError("备份文件名不正确")
    path = os.path.join(_backup_dir(), name)
    if os.path.dirname(os.path.abspath(path)) != os.path.abspath(BACKUP_DIR):
        raise BizError("备份文件名不正确")
    return path

def list_backups():
    out = []
    for name in os.listdir(_backup_dir()):
        m = _BACKUP_RE.fullmatch(name)
        if not m:
            continue
        path = os.path.join(BACKUP_DIR, name)
        if not os.path.isfile(path):
            continue
        d, t = m.group(1), m.group(2)
        out.append({"name": name, "kind": m.group(3),
                    "created_at": f"{d[:4]}-{d[4:6]}-{d[6:]} {t[:2]}:{t[2:4]}:{t[4:]}",
                    "size": os.path.getsize(path), "_mtime": os.path.getmtime(path)})
    out.sort(key=lambda b: (b["_mtime"], b["name"]), reverse=True)
    for b in out:
        b.pop("_mtime", None)
    return out

def backup_info():
    autos = [b for b in list_backups() if b["kind"] == "auto"]
    return {"last_auto": autos[0]["created_at"] if autos else "", "auto_keep": 7}

def _prune_backups(kind, keep=7):
    items = [b for b in list_backups() if b["kind"] == kind]
    for b in items[keep:]:
        try:
            os.remove(os.path.join(BACKUP_DIR, b["name"]))
        except OSError:
            pass

def create_backup(conn, kind="manual", user=None):
    # 调用方须持有 LOCK；用 sqlite backup API 做一致性快照，不直接拷正在写的库文件
    if kind not in BACKUP_KINDS:
        raise BizError("备份类型不正确")
    conn.commit()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"backup-{stamp}-{kind}.zip"
    n = 2
    while os.path.exists(os.path.join(_backup_dir(), name)):
        name = f"backup-{stamp}-{kind}-{n}.zip"; n += 1
    token = secrets.token_hex(6)
    tmp_db = os.path.join(BACKUP_DIR, f".tmp-{token}.db")
    tmp_zip = os.path.join(BACKUP_DIR, f".tmp-{token}.zip")
    try:
        dest = sqlite3.connect(tmp_db)
        try:
            conn.backup(dest)
        finally:
            dest.close()
        data = all_data(conn, user, include_all_notifications=True)
        for k in ("users", "user_deletions", "current_user", "owner_names", "owner_accounts", "backups", "backup_info"):
            data.pop(k, None)
        export_json = json.dumps({"exported_at": now(), **data}, ensure_ascii=False, indent=1)
        meta = json.dumps({"created_at": now(), "kind": kind, "name": name,
                           "note": "media_center.db 为数据库快照（含密码哈希，请妥善保管）；export.json 不含密码"},
                          ensure_ascii=False, indent=1)
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(tmp_db, "media_center.db")
            z.writestr("export.json", export_json)
            z.writestr("backup-meta.json", meta)
        os.replace(tmp_zip, os.path.join(BACKUP_DIR, name))
        try:
            os.chmod(os.path.join(BACKUP_DIR, name), 0o600)
        except OSError:
            pass
    finally:
        for f in (tmp_db, tmp_zip):
            try:
                os.remove(f)
            except OSError:
                pass
    if kind in ("auto", "pre-restore"):
        _prune_backups(kind, 7)
    entry = next((b for b in list_backups() if b["name"] == name), {"name": name, "kind": kind})
    return {"ok": True, "backup": entry, "backups": list_backups(), "backup_info": backup_info()}

def delete_backup(name):
    path = _backup_path(name)
    if not os.path.isfile(path):
        raise BizError("备份不存在")
    os.remove(path)
    return {"ok": True, "backups": list_backups(), "backup_info": backup_info()}

def restore_backup(name):
    # 调用方须持有 LOCK 且没有打开的数据库连接；恢复前自动备份当前数据
    path = _backup_path(name)
    if not os.path.isfile(path):
        raise BizError("备份不存在")
    token = secrets.token_hex(6)
    tmp_db = os.path.join(DATA_DIR, f".restore-{token}.db")
    try:
        try:
            with zipfile.ZipFile(path) as z:
                if "media_center.db" not in z.namelist():
                    raise BizError("备份包里没有数据库文件，不能恢复")
                if z.namelist().count("media_center.db")!=1 or z.getinfo("media_center.db").file_size > 256*1024*1024:
                    raise BizError("备份数据库重复或过大")
                with z.open("media_center.db") as src, open(tmp_db, "wb") as dst:
                    shutil.copyfileobj(src, dst)
        except zipfile.BadZipFile:
            raise BizError("备份包已损坏，不能恢复")
        check = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True)
        try:
            ok = check.execute("PRAGMA integrity_check").fetchone()[0]
            tables = {r[0] for r in check.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        except sqlite3.Error:
            raise BizError("备份数据库已损坏，不能恢复")
        finally:
            check.close()
        if ok != "ok" or not {"contents", "users", "settings"} <= tables:
            raise BizError("备份数据库不完整，不能恢复")
        # Only restore an intact snapshot from this application. Discard former login sessions.
        from contextlib import closing
        with closing(sqlite3.connect(tmp_db)) as check:
            check.execute("PRAGMA trusted_schema=OFF")
            if check.execute("SELECT count(*) FROM sqlite_master WHERE type IN ('trigger','view')").fetchone()[0]:
                raise BizError("备份包含不兼容的数据库对象")
            if not {"reviews","publications","metrics","meetings","meeting_items","resources","counters"} <= tables:
                raise BizError("备份缺少业务表")
            if not check.execute("SELECT COUNT(*) FROM users WHERE disabled=0 AND role='管理员' AND password_hash IS NOT NULL").fetchone()[0]:
                raise BizError("备份没有可用的管理员账号")
            ensure_sessions(check)
            check.execute("DELETE FROM sessions")
            check.execute("DROP TABLE IF EXISTS media_wecom")
            check.commit()
            check.execute("PRAGMA journal_mode=DELETE")
        with closing(db()) as conn:
            pre = create_backup(conn, "pre-restore")
            conn.commit()
        for suffix in ("-wal", "-shm"):
            try:
                os.remove(DB_PATH + suffix)
            except OSError:
                pass
        os.replace(tmp_db, DB_PATH)
        try:
            os.chmod(DB_PATH, 0o600)
        except OSError:
            pass
        SESSIONS.clear()
        with db() as conn:
            conn.executescript(SCHEMA)
            ensure_admin_user(conn)
            ensure_sessions(conn)
            wc_init_roles(conn)
            ensure_dual_owner(conn)
            ensure_notifications(conn)
            conn.commit()
        return {"ok": True, "restored": name, "pre_backup": pre["backup"]["name"],
                "backups": list_backups(), "backup_info": backup_info()}
    finally:
        try:
            os.remove(tmp_db)
        except OSError:
            pass

def maybe_auto_backup():
    today = date.today().isoformat()
    if any(b["kind"] == "auto" and b["created_at"][:10] == today for b in list_backups()):
        return None
    with LOCK, db() as conn:
        if any(b["kind"] == "auto" and b["created_at"][:10] == today for b in list_backups()):
            return None
        result = create_backup(conn, "auto")
        conn.commit()
        return result

def _auto_backup_loop():
    while True:
        try:
            maybe_auto_backup()
        except Exception as e:
            print(f"auto backup failed: {e}", flush=True)
        time.sleep(3600)

def start_auto_backup():
    threading.Thread(target=_auto_backup_loop, daemon=True, name="auto-backup").start()

# TOOLS_V1: 常用工具（全员共享，管理员新增/编辑/删除）
DEFAULT_TOOLS = [
    ("违禁词检测（句易网）", "https://www.ju1.cn/", "发布前检测文案违禁词/敏感词", "合规检测"),
    ("抖音创作者中心", "https://creator.douyin.com/", "抖音发布与数据后台", "平台后台"),
    ("视频号助手", "https://channels.weixin.qq.com/", "微信视频号发布与数据后台", "平台后台"),
    ("小红书创作平台", "https://creator.xiaohongshu.com/", "小红书发布与数据后台", "平台后台"),
    ("公众号后台", "https://mp.weixin.qq.com/", "微信公众号编辑与发布后台", "平台后台"),
    ("夸克网盘", "https://pan.quark.cn/", "成片存放与分享链接", "网盘"),
    ("百度网盘", "https://pan.baidu.com/", "成片存放与分享链接", "网盘"),
]

def ensure_tools(conn):
    """建表并首次预置常用工具；tools_seeded 标记保证管理员删光后不复活。"""
    conn.execute("CREATE TABLE IF NOT EXISTS tools(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, url TEXT,"
                 " description TEXT DEFAULT '', category TEXT DEFAULT '常用',"
                 " sort_order INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT)")
    if not get_setting(conn, "tools_seeded"):
        if conn.execute("SELECT COUNT(*) c FROM tools").fetchone()["c"] == 0:
            for i, (name, url, desc, cat) in enumerate(DEFAULT_TOOLS):
                conn.execute("INSERT INTO tools(name,url,description,category,sort_order,created_at,updated_at)"
                             " VALUES(?,?,?,?,?,?,?)", (name, url, desc, cat, i, now(), now()))
        set_setting(conn, "tools_seeded", "1")

def save_tool(conn, data):
    ensure_tools(conn)
    name = (data.get("name") or "").strip()
    url = (data.get("url") or "").strip()
    if not name:
        raise BizError("工具名称不能为空")
    if not url:
        raise BizError("网址不能为空")
    if not re.match(r"https?://", url, re.I):
        if re.match(r"[a-z][a-z0-9+.-]*:", url, re.I):
            raise BizError("网址只支持 http/https")
        url = "https://" + url
    desc = (data.get("description") or "").strip()
    cat = (data.get("category") or "").strip() or "常用"
    if data.get("id"):
        cur = conn.execute("UPDATE tools SET name=?,url=?,description=?,category=?,updated_at=? WHERE id=?",
                           (name, url, desc, cat, now(), data["id"]))
        if cur.rowcount == 0:
            raise BizError("工具不存在")
        return {"id": data["id"]}
    mx = conn.execute("SELECT COALESCE(MAX(sort_order),-1) m FROM tools").fetchone()["m"]
    cur = conn.execute("INSERT INTO tools(name,url,description,category,sort_order,created_at,updated_at)"
                       " VALUES(?,?,?,?,?,?,?)", (name, url, desc, cat, mx + 1, now(), now()))
    return {"id": cur.lastrowid}

def delete_tool(conn, tid):
    ensure_tools(conn)
    cur = conn.execute("DELETE FROM tools WHERE id=?", (tid,))
    if cur.rowcount == 0:
        raise BizError("工具不存在")
    return {"ok": True}

# METRIC_IGNORE_V1: 数据逾期可忽略/恢复，状态存 metrics.ignored，全员共享
def ensure_metric_ignore(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS metrics("
                 " id INTEGER PRIMARY KEY AUTOINCREMENT, publication_id INTEGER, kind TEXT,"
                 " due_date TEXT, recorded_at TEXT, data TEXT DEFAULT '{}',"
                 " ignored INTEGER DEFAULT 0, UNIQUE(publication_id, kind))")
    if "ignored" not in _table_cols(conn, "metrics"):
        conn.execute("ALTER TABLE metrics ADD COLUMN ignored INTEGER DEFAULT 0")
    if "paused" not in _table_cols(conn, "metrics"):  # UNPUBLISH_V1 撤销发布暂停数据任务
        conn.execute("ALTER TABLE metrics ADD COLUMN paused INTEGER DEFAULT 0")

def set_metric_ignore(conn, data):
    """忽略/恢复数据逾期提醒。ids 列表或 all_overdue=true 一键忽略全部逾期；
    ignored=false 为恢复。已记录数据的任务不处理。返回实际变更条数。"""
    ensure_metric_ignore(conn)
    ignored = 1 if data.get("ignored", True) else 0
    if data.get("all_overdue"):
        cur = conn.execute(
            "UPDATE metrics SET ignored=1 WHERE COALESCE(ignored,0)=0"
            " AND (recorded_at IS NULL OR recorded_at='')"
            " AND due_date IS NOT NULL AND due_date < ?", (date.today().isoformat(),))
        ensure_metric_notify(conn)  # READ_SYNC_V1: 一键已读同步通知中心
        conn.execute(
            "UPDATE notifications SET is_read=1, read_at=strftime('%Y-%m-%d %H:%M:%S','now','localtime') WHERE type='数据待录入' AND is_read=0"
            " AND metric_id IN (SELECT id FROM metrics WHERE COALESCE(ignored,0)=1"
            " AND (recorded_at IS NULL OR recorded_at=''))")
        return {"ok": True, "changed": cur.rowcount}
    if data.get("all_ignored"):
        ensure_metric_notify(conn)
        cur = conn.execute("UPDATE metrics SET ignored=0, notified_at=NULL WHERE COALESCE(ignored,0)=1")
        return {"ok": True, "changed": cur.rowcount}
    ids = data.get("ids") or ([data["id"]] if data.get("id") else [])
    ids = [int(i) for i in ids]
    if not ids:
        raise BizError("没有指定要标已读/恢复提醒的数据任务")
    if not ignored:
        ensure_metric_notify(conn)  # 恢复提醒清 notified_at，可再通知一次
    changed = 0
    for mid in ids:
        if ignored:
            cur = conn.execute(
                "UPDATE metrics SET ignored=1 WHERE id=? AND COALESCE(ignored,0)!=1", (mid,))
        else:
            cur = conn.execute(
                "UPDATE metrics SET ignored=0, notified_at=NULL WHERE id=? AND COALESCE(ignored,0)!=0",
                (mid,))
        changed += cur.rowcount
    if ignored:  # READ_SYNC_V1: 发布页点已读 -> 对应数据通知标已读
        ensure_metric_notify(conn)
        ph = ",".join("?" * len(ids))
        conn.execute(
            "UPDATE notifications SET is_read=1, read_at=strftime('%Y-%m-%d %H:%M:%S','now','localtime') WHERE type='数据待录入' AND is_read=0"
            f" AND metric_id IN ({ph})", ids)
    return {"ok": True, "changed": changed}


# METRIC_NOTIFY_V1: 录入数据通知推送给数据录入负责人。
# 到期当天起（due_date<=今天）未录未忽略才通知；metrics.notified_at 去重，每条只通知一次；
# 新发布生成的未来任务不立即吵；部署后首次打开 /api/all 补发现有逾期（如 12 条）。
# 忽略/录入后不再通知，未读的数据通知自动标已读；恢复提醒清 notified_at，可再通知一次。
def ensure_metric_notify(conn):
    ensure_metric_ignore(conn)
    ensure_notifications(conn)
    if "notified_at" not in _table_cols(conn, "metrics"):
        conn.execute("ALTER TABLE metrics ADD COLUMN notified_at TEXT")
    if "metric_id" not in _table_cols(conn, "notifications"):
        conn.execute("ALTER TABLE notifications ADD COLUMN metric_id INTEGER")

def metric_notify_recipient(conn):
    uid = default_metric_id(conn)
    return acct_row(conn, uid) if uid else None

def notify_due_metrics(conn):
    ensure_metric_notify(conn)
    # 已录入/已忽略的任务：未读数据通知自动消，不再吵
    conn.execute(
        "UPDATE notifications SET is_read=1, read_at=strftime('%Y-%m-%d %H:%M:%S','now','localtime') WHERE type='数据待录入' AND is_read=0"
        " AND metric_id IN (SELECT id FROM metrics WHERE COALESCE(ignored,0)=1 OR COALESCE(paused,0)=1"
        " OR (recorded_at IS NOT NULL AND recorded_at!=''))")
    recipient = metric_notify_recipient(conn)
    if not recipient:
        return 0
    rows = conn.execute(
        "SELECT m.id AS metric_id, m.kind, m.due_date, p.platform,"
        " c.id AS child_id, c.board AS child_board, c.code AS child_code, c.title AS child_title,"
        " c.topic_owner_id AS child_topic_owner_id, c.maker_owner_id AS child_maker_owner_id,"
        " c.review_owner_id AS child_review_owner_id,"
        " t.id AS topic_id, t.code AS topic_code, t.title AS topic_title,"
        " t.topic_owner_id AS topic_owner_id, t.maker_owner_id AS maker_owner_id,"
        " t.review_owner_id AS review_owner_id"
        " FROM metrics m"
        " JOIN publications p ON p.id=m.publication_id"
        " JOIN contents c ON c.id=p.content_id"
        " LEFT JOIN contents t ON t.id=c.parent_id AND t.board='topic'"
        " WHERE m.due_date IS NOT NULL AND m.due_date<=?"
        " AND (m.recorded_at IS NULL OR m.recorded_at='')"
        " AND COALESCE(m.ignored,0)=0 AND COALESCE(m.paused,0)=0 AND m.notified_at IS NULL"
        " AND COALESCE(c.is_test,0)=0 AND COALESCE(t.is_test,0)=0"
        " ORDER BY m.due_date, m.id", (date.today().isoformat(),)).fetchall()
    sent = 0
    for r in rows:
        topic = {"id": r["topic_id"] or r["child_id"],
                 "code": r["topic_code"] or r["child_code"] or "",
                 "title": r["topic_title"] or r["child_title"] or "",
                 "topic_owner_id": r["topic_owner_id"] or r["child_topic_owner_id"],
                 "maker_owner_id": r["maker_owner_id"] or r["child_maker_owner_id"],
                 "review_owner_id": r["review_owner_id"] or r["child_review_owner_id"]}
        platform = r["platform"] or BOARDS.get(r["child_board"], r["child_board"] or "")
        kind = r["kind"] or "数据"
        title = f"【数据待录入】{topic['code']} {topic['title']} · {platform} · {kind}节点"
        body = (f"应统计日期 {r['due_date']}，请录入{platform} {kind}数据。"
                "点这条通知直达发布与数据补录处；已知晓可在发布与数据页标已读，任务仍在顶部小框显示直到补录。")
        notify(conn, topic, "数据待录入", title, body,
               owner_id=recipient["id"], metric_id=r["metric_id"], sender_id=None)  # NOTIFY_SENT_V1
        conn.execute("UPDATE metrics SET notified_at=? WHERE id=?", (now(), r["metric_id"]))
        sent += 1
    return sent

def all_data(conn, current_user=None, include_all_notifications=False):
    # NOTIFY_MINE_V1: 默认只返回当前账号通知；导出/备份显式传 include_all_notifications 保留全部
    ensure_metric_ignore(conn)
    notify_due_metrics(conn)  # METRIC_NOTIFY_V1
    ensure_dual_owner(conn)
    ensure_meeting(conn)
    ensure_tools(conn)
    ensure_topic_log(conn, backfill=True)
    conn.commit()
    def q(sql, params=()):
        return [rowdict(r) for r in conn.execute(sql, params).fetchall()]
    _notif_sql = "SELECT * FROM notifications ORDER BY id DESC LIMIT 100"
    _notif_params = ()
    if not include_all_notifications:
        _notif_sql = ("SELECT * FROM notifications"
                      " WHERE (owner_id=? OR (owner_id IS NULL AND owner=?))"
                      " ORDER BY id DESC LIMIT 100")
        _notif_params = ((current_user or {}).get("id"),
                         (current_user or {}).get("display_name"))
    # NOTIFY_SENT_V1: 我发出的只给限字段（接收人/已读状态/已读时间），不带正文
    _sent_cols = "id,content_id,owner,owner_id,sender_id,sender_name,type,title,is_read,read_at,created_at"
    if include_all_notifications:
        _sent_sql, _sent_params = f"SELECT {_sent_cols} FROM notifications WHERE 1=0", ()
    elif current_user and current_user.get("role") == "管理员":
        _sent_sql, _sent_params = f"SELECT {_sent_cols} FROM notifications ORDER BY id DESC LIMIT 100", ()
    else:
        _sent_sql = f"SELECT {_sent_cols} FROM notifications WHERE sender_id=? ORDER BY id DESC LIMIT 100"
        _sent_params = ((current_user or {}).get("id"),)
    return {
        "current_user": current_user,
        "users": list_users(conn) if current_user and current_user.get("role") == "管理员" else [],
        "user_deletions": list_user_deletions(conn) if current_user and current_user.get("role") == "管理员" else [],
        "backups": list_backups() if current_user and current_user.get("role") == "管理员" else [],
        "backup_info": backup_info() if current_user and current_user.get("role") == "管理员" else {},
        "owner_accounts": [{"id": r["id"], "username": r["username"], "display_name": r["display_name"], "role": r["role"]}
                           for r in conn.execute("SELECT id, username, display_name, role FROM users WHERE disabled=0 AND display_name!='' ORDER BY id").fetchall()],
        "owner_names": [r["display_name"] for r in conn.execute(
            "SELECT DISTINCT display_name FROM users WHERE disabled=0 AND display_name!='' ORDER BY id").fetchall()]
            if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'").fetchone() else [],
        "contents": q("SELECT * FROM contents ORDER BY id DESC"),
        "reviews": q("SELECT * FROM reviews ORDER BY id DESC"),
        "publications": q("SELECT * FROM publications ORDER BY id DESC"),
        "metrics": q("SELECT * FROM metrics ORDER BY due_date"),
        "meetings": q("SELECT * FROM meetings ORDER BY meet_date DESC"),
        "meeting_items": q("SELECT * FROM meeting_items ORDER BY id"),
        "trash": q("SELECT * FROM trash ORDER BY deleted_at DESC, id DESC") if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='trash'").fetchone() else [],
        "notifications": q(_notif_sql, _notif_params)
            if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='notifications'").fetchone() else [],
        "sent_notifications": q(_sent_sql, _sent_params)
            if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='notifications'").fetchone() else [],
        "retros": q("SELECT * FROM retros ORDER BY id DESC"),
        "resources": q("SELECT * FROM resources ORDER BY kind, id"),
        "tools": q("SELECT * FROM tools ORDER BY sort_order, id"),
        "topic_logs": q("SELECT * FROM activity_log ORDER BY created_at DESC, id DESC LIMIT 30"),
        "config": {
            "routing_defaults": get_admin_routing(conn)["defaults"],
            "admin_see_all_badges": get_admin_routing(conn)["admin_see_all_badges"],
            "admin_routing": get_admin_routing(conn) if current_user and current_user.get("role") == "管理员" else None,
            "meeting_weekday": get_setting(conn, "meeting_weekday", "3"),
            "meeting_time": get_setting(conn, "meeting_time", "10:00"),
            "meeting_attendees": get_setting(conn, "meeting_attendees", "管理员、编辑、C老师"),
            "next_meeting_date": date.today().isoformat(),
            "wx_appid": get_setting(conn, "wx_appid", ""),
            "wx_has_secret": bool(get_setting(conn, "wx_secret", "")),
        },
    }

HTML = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta name="media-release" content="98bfe427139a46c1868857c26dc45d785f527fa3"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>C老师｜新媒体内容生产与运营管理系统</title>
<link rel="icon" type="image/webp" href="data:image/webp;base64,UklGRtwEAABXRUJQVlA4INAEAADwGQCdASpAAEAAPjkWiEMiISEb+q4AIAOEtgBh1OB/Vefsol0v8Wvyj6JLYzuZ+SmXXcm/4D7qu0B+R/877gH6gf2/qAeYD9cv1599X0J+gB/Yf7J1iPoAeW77EH7Xfsj8BP7AdQBwgH9A7S+RMf5eIz7uxHbwr+TwSXJif7fk1+n/+9/fvgL/Wv/fdjD9cvZRYxIBZUG3iedp7k85Tlr5W60Xr8ZFGz4CTqwkqc6C9WfUlMYsCJj6KMaYJZJ9JJaG/L51dTPNur0pGbOorLCGnc8l69KiyAAA/v+YgIXUvyreOldhoRba0AhZEk/2yrkgBMH6KWM9OJnPv45bLUyf391vfqqH7onWgqJqAt6vbuo6Cp5/8uZin74OT1zvRj965/eyfKMCkNIkbMQWPZWeLYAVLB/L4ZKMcTYwT3ufNHw4xedVDT81ZMfiCJWgFCdht55omgr59en/rsF66+q4qMTkkHM8YV/vGQxnr2/yspx15G9G6bbGuMSN6AG/h1xcWLvGQCs8fTXtdA66J1UI+urdYn/AXmJ+28tiwEuYUKEJN+nFRd/X/56iDBN+yktMtXAVa9qhLwuXgKVnlttN4Rn2Wd8crbZakB4PpYImf6b2ywDm+BOSpSbOKmBDO49cpTull3py1nrVbGloa0cn2XF36xCDHhRLaa/Ytn9oK8oa3rOCGtkkjLefp0RugQhyX8MSFPlDVyD8WuIsfWM5zyiP7NERv1ERPM89umHWFjR6jaIJE3H6hWyD19jWCQTH43fFWxAtjLie6pbEG71nMT8VBRRjaLlwoVLi7/8l0qVjThmxhvM4xkj4csz2Qij/P3v+Hr28Yo7KfXZ9AKH3+RTXlbP4nM2H3v/5OuiW9eQw1WE3wDeObyrkSRynhaD1dS/IXIkwDCl/O8NLHFrneHsBTcCIAmVJ93mF2fgh3j4xqze+bxzM/SfGT8DYCTvQbVbBg6XP9OAITEe7ygjixRTjKt2FdBm86/+lh8hkBKkfzMcPPpxMsX/mIZbTBRcPyZpsPIosntu7aiwxILPu3d9PPXwCsQnpGgU60eh9/8tnSLEs/dOuFBMXSJnbSzvQI4e9x/89fw2ZzKjqrRexfn5mjtzBYk43Nk7eJJeriQu6C/SP1bDH92GvwnF5HffOglM1xpoh5s4vHhlUqHB339kR+kobgCUsZ/TuDPB37xs4KXzAHOyP+6s/zmqDOldNdGI9JUz2hDbc0xXSO6LMB+dA3SL+SWVdaVEtE0iUuL3fVz40ibYyf69DiK9Oor1iAUGf/fhJNyjhB6AoLLQ6p3k76Du6YnV6G69HwYRyaeQnfjbIMqN+4Nkp2wWn0tHYOIBnXwzEhXJHS6METyVBGoe+oEFtPg7qx9ydvbe97UDU4vo/9bIvo6GbpaaBpp2adtjxyl2ugHLvywD1w/wGaG7E+fGFiP42UNpV41aFSa7hhmwRpmh/ngoEOslJ2Dws6WSJyJY92a1L2KyNeuEzUsMeVkEcF++aMnX6brdkI1kloYx7ZPdLuNilOykuCaMypL5PaMoWI9ixLxPGQ/Lu2be76s3aa2mTJikfg9EGDB/euJc1iYZ9ePEptnP1pP8ivVDXqCWtubhPu4eRnf4UrkehDBM0VyT1Ky6roAAAAA==">
<link rel="apple-touch-icon" href="data:image/webp;base64,UklGRtwEAABXRUJQVlA4INAEAADwGQCdASpAAEAAPjkWiEMiISEb+q4AIAOEtgBh1OB/Vefsol0v8Wvyj6JLYzuZ+SmXXcm/4D7qu0B+R/877gH6gf2/qAeYD9cv1599X0J+gB/Yf7J1iPoAeW77EH7Xfsj8BP7AdQBwgH9A7S+RMf5eIz7uxHbwr+TwSXJif7fk1+n/+9/fvgL/Wv/fdjD9cvZRYxIBZUG3iedp7k85Tlr5W60Xr8ZFGz4CTqwkqc6C9WfUlMYsCJj6KMaYJZJ9JJaG/L51dTPNur0pGbOorLCGnc8l69KiyAAA/v+YgIXUvyreOldhoRba0AhZEk/2yrkgBMH6KWM9OJnPv45bLUyf391vfqqH7onWgqJqAt6vbuo6Cp5/8uZin74OT1zvRj965/eyfKMCkNIkbMQWPZWeLYAVLB/L4ZKMcTYwT3ufNHw4xedVDT81ZMfiCJWgFCdht55omgr59en/rsF66+q4qMTkkHM8YV/vGQxnr2/yspx15G9G6bbGuMSN6AG/h1xcWLvGQCs8fTXtdA66J1UI+urdYn/AXmJ+28tiwEuYUKEJN+nFRd/X/56iDBN+yktMtXAVa9qhLwuXgKVnlttN4Rn2Wd8crbZakB4PpYImf6b2ywDm+BOSpSbOKmBDO49cpTull3py1nrVbGloa0cn2XF36xCDHhRLaa/Ytn9oK8oa3rOCGtkkjLefp0RugQhyX8MSFPlDVyD8WuIsfWM5zyiP7NERv1ERPM89umHWFjR6jaIJE3H6hWyD19jWCQTH43fFWxAtjLie6pbEG71nMT8VBRRjaLlwoVLi7/8l0qVjThmxhvM4xkj4csz2Qij/P3v+Hr28Yo7KfXZ9AKH3+RTXlbP4nM2H3v/5OuiW9eQw1WE3wDeObyrkSRynhaD1dS/IXIkwDCl/O8NLHFrneHsBTcCIAmVJ93mF2fgh3j4xqze+bxzM/SfGT8DYCTvQbVbBg6XP9OAITEe7ygjixRTjKt2FdBm86/+lh8hkBKkfzMcPPpxMsX/mIZbTBRcPyZpsPIosntu7aiwxILPu3d9PPXwCsQnpGgU60eh9/8tnSLEs/dOuFBMXSJnbSzvQI4e9x/89fw2ZzKjqrRexfn5mjtzBYk43Nk7eJJeriQu6C/SP1bDH92GvwnF5HffOglM1xpoh5s4vHhlUqHB339kR+kobgCUsZ/TuDPB37xs4KXzAHOyP+6s/zmqDOldNdGI9JUz2hDbc0xXSO6LMB+dA3SL+SWVdaVEtE0iUuL3fVz40ibYyf69DiK9Oor1iAUGf/fhJNyjhB6AoLLQ6p3k76Du6YnV6G69HwYRyaeQnfjbIMqN+4Nkp2wWn0tHYOIBnXwzEhXJHS6METyVBGoe+oEFtPg7qx9ydvbe97UDU4vo/9bIvo6GbpaaBpp2adtjxyl2ugHLvywD1w/wGaG7E+fGFiP42UNpV41aFSa7hhmwRpmh/ngoEOslJ2Dws6WSJyJY92a1L2KyNeuEzUsMeVkEcF++aMnX6brdkI1kloYx7ZPdLuNilOykuCaMypL5PaMoWI9ixLxPGQ/Lu2be76s3aa2mTJikfg9EGDB/euJc1iYZ9ePEptnP1pP8ivVDXqCWtubhPu4eRnf4UrkehDBM0VyT1Ky6roAAAAA==">
<style>
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#eef2f7;color:#1c2733;font-size:14px}
a{color:#2563eb;text-decoration:none;cursor:pointer}
button{cursor:pointer;border:1px solid #cbd5e1;background:#fff;border-radius:8px;padding:7px 14px;font-size:14px;transition:transform .05s,background .15s}
button:active{transform:scale(.96);background:#e2e8f0}
button.primary{background:#1d4ed8;color:#fff;border-color:#1d4ed8}
button.sel{background:#1d4ed8;color:#fff;border-color:#1d4ed8}
input,select,textarea{border:1px solid #cbd5e1;border-radius:8px;padding:7px 9px;font-size:14px;width:100%;background:#fff}
textarea{min-height:90px;line-height:1.6}
label{display:block;font-size:12px;color:#64748b;margin:10px 0 4px}
.layout{display:flex;min-height:100vh}
.side{width:210px;background:rgba(255,255,255,.94);color:#334155;border-right:1px solid #e2e8f0;box-shadow:2px 0 12px rgba(15,40,80,.06);padding:18px 12px;flex-shrink:0}
.brand{background:#fff;border-radius:12px;padding:8px 10px;margin:0 0 10px;display:flex;align-items:center;gap:7px;box-sizing:border-box;max-width:100%;overflow:hidden}.brand img.brand-icon{width:36px;height:36px;flex:0 0 36px;object-fit:contain;display:block}.brand img.wordmark{flex:1 1 auto;min-width:0;width:auto;max-width:148px;height:auto;object-fit:contain;display:block}.brand-text{font-size:18px;font-weight:800;letter-spacing:.2px;color:#0b3d66;white-space:nowrap}.brand-text b{color:#f97316}.login .brand{justify-content:center}.login .brand img.brand-icon{width:52px;height:52px;flex-basis:52px}.login .brand img.wordmark{max-width:240px;height:auto}.login .brand-text{font-size:27px}.side h1{font-size:13px;color:#0b3d66;line-height:1.5;margin:0 6px 4px;border-left:3px solid #f97316;padding-left:8px}
.side .sub{font-size:12px;color:#64748b;margin:0 6px 16px}
.nav{display:block;width:100%;text-align:left;background:transparent;border:0;color:#334155;padding:10px;border-radius:8px;margin:2px 0}
.nav{border-left:3px solid transparent}.nav:hover{background:#f1f5f9}.nav.on{background:#0b3d66;color:#fff;border-left:3px solid #f97316;font-weight:600}
.badge{display:inline-block;min-width:20px;text-align:center;background:#dc2626;color:#fff;border-radius:99px;padding:0 6px;font-size:12px;font-weight:700;margin-left:6px;line-height:18px}
/* NAV_GROUPS_V1: 左侧导航按内容/流程/工具分组框 */
.nav-group{border:1px solid #e2e8f0;border-radius:12px;padding:8px 6px 6px;margin:10px 0;background:rgba(248,250,252,.75)}
.nav-group-content{border-color:#ddd6fe;background:rgba(245,243,255,.65)}
.nav-group-flow{border-color:#bfdbfe;background:rgba(239,246,255,.65)}
.nav-group-tools{border-color:#e2e8f0;background:rgba(248,250,252,.8)}
.nav-group-title{font-size:11px;font-weight:700;letter-spacing:.12em;color:#94a3b8;padding:0 8px 4px}
.nav-group .nav{margin:1px 0}
@media(max-width:760px){
.side nav{gap:6px}
.nav-group{display:flex;flex-wrap:wrap;gap:4px;flex:1 1 100%;min-width:0;margin:4px 0;padding:8px}
.nav-group-title{flex:1 1 100%;padding:0 2px 2px}
.nav-group .nav{flex:0 1 auto;min-width:0}
}
.notif{border:1px solid #e2e8f0;border-radius:10px;padding:10px 12px;margin:8px 0;cursor:pointer;background:#fff}
.notif.unread{background:#eff6ff;border-color:#93c5fd;border-left:4px solid #2563eb}
.notif .nbody{white-space:pre-wrap;color:#475569;font-size:13px;margin-top:4px;line-height:1.6}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:8px}
.main{flex:1;padding:20px;max-width:1200px;min-width:0}
/* READ_SYNC_V1: 顶部常驻任务小框（只显示我负责的，即使已读也显示，处理完才消失） */
.taskbar{position:sticky;top:8px;z-index:20;display:flex;flex-wrap:wrap;gap:6px;align-items:center;
  padding:8px 10px;margin:0 0 12px;border:1.5px solid #fca5a5;border-radius:14px;
  background:rgba(255,241,242,.92);backdrop-filter:blur(10px);box-shadow:0 4px 16px rgba(185,28,28,.12);font-size:13px}
.taskbar b{color:#b91c1c;white-space:nowrap}
.taskbar button{min-height:32px;padding:4px 12px;border-radius:999px;font-size:13px;white-space:nowrap}
@media(max-width:760px){.taskbar{top:4px;padding:6px 8px;gap:4px}.taskbar button{min-height:34px;padding:4px 10px}}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px;margin:14px 0}
.tools-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(250px,100%),1fr));gap:12px;margin:10px 0 18px}
.tool-card{background:rgba(255,255,255,.92);border-radius:12px;padding:14px;box-shadow:0 1px 3px rgba(15,40,80,.08)}
.card{background:#fff;border-radius:12px;padding:14px;box-shadow:0 1px 3px rgba(15,40,80,.08);cursor:pointer}
.card b{font-size:26px;display:block}.card span{color:#64748b;font-size:12px}.card.red b{color:#dc2626}
.panel{background:rgba(255,255,255,.92);backdrop-filter:blur(2px);border-radius:12px;padding:16px;margin:14px 0;box-shadow:0 1px 3px rgba(15,40,80,.08)}
table{width:100%;border-collapse:collapse}th,td{padding:8px 6px;border-bottom:1px solid #eef2f7;text-align:left;vertical-align:top}
th{color:#64748b;font-size:12px}
.tag{display:inline-block;padding:1px 8px;border-radius:99px;background:#eef2ff;color:#3730a3;font-size:12px;white-space:nowrap}
.tag.test{background:#fef3c7;color:#92400e}.tag.over{background:#fee2e2;color:#b91c1c}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.mtoolbar{position:sticky;top:0;background:#fff;z-index:5;padding:10px 0;border-bottom:1px solid #e2e8f0}
.mrow{display:grid;grid-template-columns:64px 1fr auto;gap:10px;align-items:center;padding:8px 10px;border:1px solid #e2e8f0;border-radius:10px;margin:6px 0;background:#fff}
.mrow.done{opacity:.55;background:#f8fafc}
.mrow .ttl{font-weight:600}
.mrow .meta{color:#64748b;font-size:13px;margin-top:2px}
.mbtns{display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end}
.mbtns button{padding:6px 10px;font-size:13px}
.chip{border-radius:99px;padding:6px 16px;margin:2px 4px 2px 0;background:#fff}.chip.on{background:#0b3d66;color:#fff;border-color:#0b3d66;font-weight:600}.bench{display:inline-block;background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px;padding:2px 8px;font-size:13px}
.prog{height:10px;background:#e2e8f0;border-radius:99px;overflow:hidden}
.prog i{display:block;height:100%;background:#2563eb}
.steps{display:flex;gap:6px;flex-wrap:wrap;margin:10px 0}
.step{border:1px solid #cbd5e1;border-radius:99px;padding:6px 12px;background:#fff;cursor:pointer;font-size:14px}
.step.done{background:#dcfce7;border-color:#86efac}
.prog8{margin:8px 0 4px}
.prog8-row{display:flex;align-items:center;gap:10px}
.prog8-segs{display:flex;gap:4px;flex:1}
.prog8-seg{flex:1;height:10px;border-radius:99px;background:#e5e7eb;border:1px solid #e2e8f0}
.prog8-seg.done{background:#fdba74;border-color:#fb923c}
.prog8-count{color:#ea580c;font-size:13px;white-space:nowrap;min-width:28px;text-align:right}
.prog8-labels{display:flex;gap:4px;margin-top:3px;padding-right:38px}
.prog8-labels span{flex:1;text-align:center;font-size:11px;color:#94a3b8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.prog8-labels span.done{color:#ea580c;font-weight:700}
@media(max-width:640px){.prog8-labels span{font-size:10px}}
.step:hover{border-color:#2563eb}
.sec{border-top:1px solid #e2e8f0;padding-top:8px;margin-top:14px}
.sec h4{margin:4px 0;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.sec .hint{color:#64748b;font-size:13px}
.sec .fold-btn{border-radius:99px;padding:4px 14px;font-size:13px;color:#1d4ed8;border-color:#93c5fd;background:#eff6ff;font-weight:600}
.sec .fold-btn:hover{background:#dbeafe}
.sec .sec-cnt{color:#94a3b8;font-size:12px;font-weight:400}
.sec-summary{display:none;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:10px 12px;margin-top:6px;color:#475569;line-height:1.7;white-space:pre-wrap;word-break:break-word;cursor:pointer}
.sec-summary:hover{border-color:#93c5fd;background:#eff6ff}
.sec.folded .sec-summary{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.sec.folded textarea{display:none}
.sec textarea{min-height:0;overflow:hidden;resize:vertical}
.sec.folded .hint{display:none}
@media(max-width:760px){.mrow{grid-template-columns:1fr}.mbtns{justify-content:flex-start}}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:0 16px}
.grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:0 16px}
#toast{position:fixed;left:50%;bottom:26px;transform:translateX(-50%);background:#111827;color:#fff;padding:12px 20px;border-radius:10px;box-shadow:0 8px 24px rgba(0,0,0,.3);opacity:0;pointer-events:none;transition:opacity .2s;z-index:99;max-width:92vw;text-align:center}
#toast.show{opacity:1}#toast.err{background:#b91c1c}
.login-wrap{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px;background-size:cover;background-position:center}.login{width:100%;max-width:380px;background:rgba(255,255,255,.97);padding:30px 28px;border-radius:16px;box-shadow:0 12px 40px rgba(0,0,0,.45)}.login .brand{box-shadow:none;margin:0 0 6px;padding:4px 10px}.login h2{margin:8px 0 4px;color:#0b3d66}.hero{border-radius:14px;padding:24px 22px;color:#fff;margin-bottom:14px;background-size:cover;background-position:center 32%;box-shadow:0 4px 18px rgba(7,42,71,.25)}.hero h2{margin:0 0 6px;font-size:24px;letter-spacing:.5px}.hero p{margin:0;color:#fed7aa;font-size:13px}
.sticky{position:sticky;bottom:0;background:#fff;padding:12px 0;border-top:1px solid #e2e8f0;margin-top:14px}
.warn{background:#fffbeb;border:1px solid #fde68a;border-radius:10px;padding:10px 14px;margin:10px 0}
pre{white-space:pre-wrap;line-height:1.7;background:#f8fafc;padding:12px;border-radius:10px}
@media(max-width:760px){table{display:block;overflow-x:auto;white-space:nowrap}button{min-height:40px}input,select,textarea{font-size:16px}.layout{flex-direction:column}.side{width:100%;padding:12px}.brand{max-width:240px}.side nav{display:flex;flex-wrap:wrap}.nav{width:auto}.main{padding:12px}.grid2,.grid3{grid-template-columns:1fr}table{font-size:13px}}

/* MOBILE_FIX_V1 */
@media(max-width:760px){
button{white-space:nowrap}
.row>*{min-width:0}
.quick-add-btn{flex:1 1 100%!important;width:100%}
.board-row{flex-direction:column;align-items:stretch!important}
.board-cover{display:none!important}
.board-main{width:100%}
.board-title{word-break:break-word;line-height:1.5}
.board-title a b{word-break:break-word}
.board-btns{justify-content:flex-start!important;width:100%}
.board-btns button{flex:1}
.cards{grid-template-columns:1fr 1fr!important}
.panel{padding:12px}
.chip{white-space:nowrap}
select,input{min-width:0}
.mrow{grid-template-columns:1fr!important}
}

/* DESIGN_V1: 官网质感升级（大圆角/柔和多层阴影/毛玻璃/渐变光影），布局与密度不变 */
:root{
  --ink:#16283c;--muted:#64748b;--navy:#0b3d66;--blue:#1d4ed8;--orange:#f97316;
  --glass:rgba(255,255,255,.78);--glass-strong:rgba(255,255,255,.9);
  --line:rgba(148,163,184,.22);
  --shadow-sm:0 1px 2px rgba(11,45,84,.05),0 4px 14px rgba(11,45,84,.06);
  --shadow-md:0 2px 4px rgba(11,45,84,.05),0 12px 32px rgba(11,45,84,.10);
  --shadow-lg:0 4px 10px rgba(11,45,84,.07),0 24px 48px rgba(11,45,84,.14);
}
body{color:var(--ink);letter-spacing:.01em;-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
h2{font-size:24px;font-weight:750;letter-spacing:.02em;color:#0f2a44;margin:6px 0 10px}
h3{font-size:16px;font-weight:700;letter-spacing:.02em;color:#173a5c}
h4{letter-spacing:.02em}
a{transition:color .15s ease}
a:hover{color:#1e40af}

/* 面板/卡片：大圆角 + 半透明白 + 毛玻璃 + 柔和多层阴影，去生硬边框 */
.panel,.card,.tool-card{
  background:linear-gradient(160deg,var(--glass-strong),var(--glass));
  -webkit-backdrop-filter:blur(12px) saturate(1.35);backdrop-filter:blur(12px) saturate(1.35);
  border:1px solid rgba(255,255,255,.75);border-radius:20px;
  box-shadow:var(--shadow-md),inset 0 1px 0 rgba(255,255,255,.9);
}
.panel{padding:18px;margin:16px 0}
.card{border-radius:18px;padding:16px;transition:transform .18s ease,box-shadow .18s ease}
.card:hover{transform:translateY(-2px);box-shadow:var(--shadow-lg),inset 0 1px 0 rgba(255,255,255,.9)}
.card b{font-size:30px;font-weight:800;letter-spacing:-.02em;line-height:1.15;color:#0f2a44;font-variant-numeric:tabular-nums}
.card span{letter-spacing:.04em}
.tool-card{border-radius:18px;transition:transform .18s ease,box-shadow .18s ease}
.tool-card:hover{transform:translateY(-2px);box-shadow:var(--shadow-lg)}

/* 左侧导航：毛玻璃 + 选中深蓝渐变 */
.side{
  background:linear-gradient(180deg,rgba(255,255,255,.88),rgba(248,250,252,.72));
  -webkit-backdrop-filter:blur(16px) saturate(1.4);backdrop-filter:blur(16px) saturate(1.4);
  border-right:1px solid rgba(255,255,255,.8);
  box-shadow:8px 0 32px rgba(11,45,84,.08);
}
.brand{border-radius:16px;box-shadow:var(--shadow-sm)}
.nav{border-radius:12px;padding:10px 12px;border-left:0;transition:background .15s ease,color .15s ease,box-shadow .15s ease,transform .15s ease}
.nav:hover{background:rgba(219,234,254,.65);color:#0f2a44}
.nav.on{
  background:linear-gradient(120deg,#082f52 0%,var(--navy) 45%,var(--blue) 115%);
  color:#fff;font-weight:700;border-left:0;
  box-shadow:0 8px 20px rgba(11,61,102,.35),inset 0 1px 0 rgba(255,255,255,.25);
}
.nav-group{border:1px solid rgba(255,255,255,.8);border-radius:18px;padding:10px 8px 8px;
  background:rgba(255,255,255,.55);box-shadow:var(--shadow-sm),inset 0 1px 0 rgba(255,255,255,.85)}
.nav-group-content{background:linear-gradient(160deg,rgba(245,243,255,.75),rgba(255,255,255,.5))}
.nav-group-flow{background:linear-gradient(160deg,rgba(239,246,255,.8),rgba(255,255,255,.5))}
.nav-group-tools{background:linear-gradient(160deg,rgba(248,250,252,.85),rgba(255,255,255,.55))}

/* 按钮：胶囊圆角，主按钮深蓝→蓝→橙尾渐变，悬停上浮 */
button{
  border:1px solid rgba(148,163,184,.45);border-radius:999px;padding:7px 16px;
  background:linear-gradient(180deg,#ffffff,rgba(248,250,252,.92));
  box-shadow:0 1px 2px rgba(11,45,84,.06),inset 0 1px 0 #fff;
  transition:transform .16s ease,box-shadow .16s ease,background .16s ease,border-color .16s ease;
}
button:hover{transform:translateY(-1px);box-shadow:0 6px 16px rgba(11,45,84,.14),inset 0 1px 0 #fff;border-color:rgba(100,116,139,.55)}
button:active{transform:translateY(0) scale(.97);box-shadow:0 2px 6px rgba(11,45,84,.12)}
button.primary,button.sel{
  background:linear-gradient(120deg,#082f52 0%,var(--navy) 38%,var(--blue) 78%,var(--orange) 135%);
  color:#fff;border-color:transparent;
  box-shadow:0 8px 20px rgba(29,78,216,.32),inset 0 1px 0 rgba(255,255,255,.3);
}
button.primary:hover,button.sel:hover{box-shadow:0 12px 26px rgba(29,78,216,.4),inset 0 1px 0 rgba(255,255,255,.35)}
button:disabled{opacity:.55;transform:none;box-shadow:none;cursor:not-allowed}
.chip{border-radius:999px;box-shadow:var(--shadow-sm)}
.chip.on{background:linear-gradient(120deg,#082f52,var(--navy) 55%,var(--blue) 125%);border-color:transparent;
  box-shadow:0 6px 16px rgba(11,61,102,.32)}
.step{border-radius:999px;box-shadow:var(--shadow-sm);transition:transform .16s ease,box-shadow .16s ease,border-color .16s ease}
.step:hover{transform:translateY(-1px);box-shadow:var(--shadow-md)}
.bench{border-radius:999px;padding:3px 10px;background:linear-gradient(180deg,#eff6ff,#dbeafe);border-color:rgba(147,197,253,.7)}

/* 输入框：圆角 12 + 聚焦蓝光晕 */
input,select,textarea{
  border:1px solid rgba(148,163,184,.5);border-radius:12px;padding:8px 11px;
  background:rgba(255,255,255,.94);
  box-shadow:inset 0 1px 2px rgba(11,45,84,.05);
  transition:border-color .15s ease,box-shadow .15s ease,background .15s ease;
}
input:focus,select:focus,textarea:focus{
  outline:none;border-color:#60a5fa;background:#fff;
  box-shadow:0 0 0 4px rgba(59,130,246,.16),0 4px 14px rgba(59,130,246,.12);
}
label{letter-spacing:.03em}

/* 列表行/通知/表格：柔边 + 轻阴影 */
.mrow,.notif{border:1px solid rgba(226,232,240,.85);border-radius:16px;background:rgba(255,255,255,.9);box-shadow:var(--shadow-sm)}
.notif.unread{background:linear-gradient(160deg,#eff6ff,rgba(255,255,255,.92));border-color:rgba(147,197,253,.8)}
th{letter-spacing:.05em}
td{border-bottom-color:rgba(226,232,240,.75)}
.tag{border-radius:999px;padding:2px 9px;font-weight:600}
.prog{box-shadow:inset 0 1px 2px rgba(11,45,84,.12)}
.prog i{background:linear-gradient(90deg,var(--blue),#38bdf8,var(--orange));border-radius:99px}
.warn{border-radius:16px;border-color:rgba(252,211,77,.8);box-shadow:var(--shadow-sm)}
pre{border-radius:16px;background:rgba(248,250,252,.9);border:1px solid rgba(226,232,240,.8)}
.mtoolbar{background:rgba(255,255,255,.85);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);border-bottom-color:var(--line)}
.sticky{background:rgba(255,255,255,.88);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);border-top-color:var(--line)}
#toast{border-radius:999px;padding:12px 22px;background:linear-gradient(120deg,#0f172a,#1e3a5f);box-shadow:var(--shadow-lg)}
.login{border-radius:24px;box-shadow:0 24px 64px rgba(2,20,43,.45),inset 0 1px 0 #fff;
  -webkit-backdrop-filter:blur(14px) saturate(1.3);backdrop-filter:blur(14px) saturate(1.3)}
.hero{border-radius:24px;box-shadow:var(--shadow-lg)}

/* 手机端：收圆角与模糊，防破版防卡 */
@media(max-width:760px){
  h2{font-size:21px}
  .panel,.card,.tool-card{border-radius:16px;
    -webkit-backdrop-filter:blur(6px) saturate(1.2);backdrop-filter:blur(6px) saturate(1.2)}
  .panel{padding:13px;margin:12px 0}
  .side{-webkit-backdrop-filter:blur(8px) saturate(1.25);backdrop-filter:blur(8px) saturate(1.25);
    box-shadow:0 8px 24px rgba(11,45,84,.08)}
  .nav{border-radius:999px;padding:9px 14px}
  .nav-group{border-radius:16px}
  .card b{font-size:24px}
  button:hover{transform:none}
}
/* SIDEBAR_STICKY_V1: 电脑版左侧导航固定跟随，独立滚动；移动端保持原样 */
@media(min-width:761px){
  .layout{align-items:flex-start}
  .side{position:sticky;top:0;align-self:flex-start;height:100vh;height:100dvh;overflow-y:auto;overflow-x:hidden;overscroll-behavior:contain;scrollbar-width:thin}
  .main{min-width:0}
}
@media(prefers-reduced-motion:reduce){
  button,.card,.tool-card,.step,.nav{transition:none}
  button:hover,.card:hover,.tool-card:hover,.step:hover{transform:none}
}

/* MOBILE_FIX_V2: 手机端防横向溢出+进度条标签完整显示 */
@media(max-width:760px){
  html,body{max-width:100%;overflow-x:hidden}
  .layout{width:100%;max-width:100vw;align-items:stretch}
  .side,.main{width:100%;max-width:100%;min-width:0}
  .main{padding:10px}
  .panel,.mrow,.card,.tool-card,.notif{max-width:100%;min-width:0}
  .mrow{grid-template-columns:minmax(0,1fr)!important;padding:10px;gap:8px}
  .mrow>*{min-width:0;max-width:100%}
  .mrow>div:last-child{text-align:left!important;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
  .mrow>div:last-child br{display:none}
  .mrow button{max-width:100%;white-space:normal}
  .meta,.ttl{overflow-wrap:anywhere;word-break:break-word}
  .tag{white-space:normal}
  .row>*{max-width:100%}
  input,select,textarea{max-width:100%}
  img,video,iframe{max-width:100%}
  table{max-width:100%}
  .prog8{max-width:100%}
  .prog8-row{gap:6px}
  .prog8-segs{gap:3px;min-width:0}
  .prog8-seg{min-width:0}
  .prog8-count{min-width:30px;font-size:12px}
  .prog8-labels{gap:3px;padding-right:36px}
  .prog8-labels span{flex:1 1 0;min-width:0;font-size:10px;line-height:1.3;white-space:normal;overflow:visible;text-overflow:clip;word-break:break-all;overflow-wrap:anywhere}
  .cards{gap:8px}
  .mbtns{width:100%}
  .mbtns button{flex:1 1 40%}
}

/* STEPBAR_ONE_LINE_V1: 9步一行排齐，去箭头后不换行 */
.steps{flex-wrap:nowrap;gap:4px}
.step{flex:1 1 0;min-width:0;padding:6px 4px;font-size:13px;text-align:center;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
@media(max-width:760px){.steps{flex-wrap:wrap}.step{flex:1 1 30%;font-size:12px;padding:6px 2px}}
</style></head><body>
<div id="app"></div><div id="toast"></div>
<script>
const $=s=>document.querySelector(s);
const ICON_IMG="data:image/webp;base64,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";
const WORDMARK_IMG="data:image/webp;base64,UklGRmBaAABXRUJQVlA4WAoAAAAQAAAALwIAdAAAQUxQSMgiAAAB/yckSPD/eGtEpO4TkAO4jRthAD2sEP03LHnPBiL6PwEqX33+ulrQ2Xyl+28lpcCSNAME/4MkkWCttXQt1U/Cb2jfJL21WGoLSCpzAKylVk8ZcaoAa3kpS6/lYtvS3oVKCmMpOR7bUtt+TTb0DXiRvH3LY9tJpJmxTVu1BWyXLNfgt9ebgZGS3CyBaoC2C9DRLB3rO770qJSn4+thvwG9NTn8A5LtHskCLg21PeNzANm1vVMH+6VUUu19ALMTmLHXgiS+qwbGN7vRXrrvbUma6dbMAG0jaSotIJpKopoBqukWSIrWWutIkttni+sHkASSADRzcLsKkPRC3v4xZ/XvgfbCcNA2kiTF/GF3994LICImIKWSvl6008+iyOj0dagSrejrlYdXFYeNIomSokTSzRuoIqloFE2k91poaSlKEaJJwdsciqKSWRo29F4qOiqokirSRNO7GAYhCIXiiSpcBqrRUkFZi1wVhF5IC8auVISi06K4UqGHbG9lFE1V0I+L9A9p90bbtqq30baNubYMYU6qbmZmZmZmZmZmZipmZubAnXKqXAFjbNmxZZkZI7PYwuvs+eO6dOi6dd9y2v0jIibAG7Ztx95q27as236eaZy0sZo2rsZIUjft6Kgu87Zt27ZtW49t2/bzXLZ9jbvNsW0/zpzHdvQYff5HxATw/x8K1TG4b6QjBO5Sl3upx8iojHuoT6gR29cJJKAi6gABxn1gVRzxP3XklT9JUQVQJkYGugMDcmdhcWF+epruhFrnEzsjSAgwIIEtAxLgcgIMWCDiCJVQiEA9LOHOgfOs8CuiimDy5MrW+urkgAhXLjqLCzNXT58+fvTA00AktUjSZ3zWYSWOVBcClqD5rqzIWpDziT96OFbwFAng1NX7m3IaXTx7eHj9rUCkaEvwK7d4khfpsW9hxV4B8Bl/8GACIDyE6hisADqHXvVDdwOKVojbd3JYEETfKWUBmW1f6xU6FRj4ir9/+KIhXDKJBm2TbO9/4x9+HijaEOerDgKkvqvZ6QxakZNVjL78k4aBsESjYQK4fP8VAmvBJZ7s4iBpJU4V3ftfAFSY0ULbCj7lyy/grsfkdgN/kjnND6OVNwsmPv4LbxKhDln3UKrbmZEHn3FNWCNWrS8ST7IcwxOswAe3v+xFwouobTJKPfCQlAFz5r7ysxaRGhBXcJ7s24mVNhMrn3AVdxXq2lYEdGY6lIFjBoRLqofkdO/egVRfcIN4ogWb0UpbxfoFc0zUzgGMDG8/fGGm8MDY8c2ze1vTgFs9kCo2X3MbUk2qpi+gJ5nj3CnyyprY/ZRThFE/E50dm566EJQdXt9++s7VjmP1QApv/glQTXG5ivJE03a0oiYYe/k4or478cGXPz4DhNxL4cDQg6+8S2UqB1bYz7mBVAscFOd/9s3EilrFnDgUyeTTvx+QUoiykqgY/vwvX8dVIJzpIGqQD97gie6Y3ItZQdfI8nFM1Dacfc4nQBJ1yipOf9ln4koYjK5QB4tn0JMspy2rV9IUz90YIB0MvQpC1C2ruHGCcBUE10+hSlCZu5orXI+LFqzmZUSxYhbYu6iUsGd3niOJJk3VkWHsKhA8PEJl11v+whd2aF7Uq9SCueeEMivnGkAkrYEjc5imjStnCFUCzhW4Ajz6xlecNLkrAKmXERgJk4t/PI2rmbEXjK5CChN4oJ7A7iHjYnY/K+k2ME5kxIkOYVqomBmnRpFuwxWC9/8uLfzUQ8rVMlv/iOuK+tD/psFr+8C00eQjuQbM2jGpHMgeXyp+uxB1bo2BojHnFbOA11REIrhhjqCtCa9xDrNzJFyhjYVbVJZy6uwgcf3QTM0FSWNmh6C9he8JVy7mN2K3THQPaNBxcBpdR2BGonJ5SKtlnZ8nUhCLl2m7sTmK5WAbwXVDxxNHyFV8fI2Wi9F1LGeePoDa9kkRDciPoRU7KcW1+xHlRTkLahfG7AYNmm0jLRO/QZVznDmHV+wA1RM7p+QKcDDhtL6wsxTKafGdRJvE8H9C5LRb5BW7tAJWi6cuyJSX7z0Tap+Czx50ZXBsuzHUImP1HU3ADmKlTuk57/gBsDrT/40pr+i+UjwfFXv3w1LAbxOtuvuIBsU+5P/NSAL3EIT+LyHufmXEzx7H+gSnx6KKcbDkej5AvHoylLJOfTxqD9zDS8oaP4yp1dQqNSJrQi2RFE46lF2fpHrOzUigPoZcSmqNqZb0WIxrg1hcrbg4RV/xSgX1nSe/iaAvpRs2unAG9zuiPaq6l2nQnHi6HukwWtWoVd4EaoGMCuisnFpcW7pprRdnx85cOHf8EhBSQ4mIeqgJowrqy0tF0GbrZ+HxWEABakSsXrsZMPQh1BX6krFU4bcT9GniR+dzVibyzNcrWhOrY6iJvVOqJWL1mQXVEFrCwuqSumxyp3NqNapN1fytue6ALBljcFGM3YOaklXA1sHVs9uz1F08e2joySevUkmNsHZ3HEoXYZw5ta8BVSwvdkqnCMdZyJePsaTg9jELA5OyMcgMogpERgIZQ/bqEH1VMXMMJGRhYwESBKDO7PQCUEkNGHvFDd76iOjiTQ6S2T9C6hdp9XYXKTr+d1J7buMlF/kjiOpi6stv0eb8koHa5J/36TS57mbUjDl2/8b+/hKARz8FUBzYuWMJtwZW/dKGrkMACEk3vgDLyPc+/5y7m0EQdDzxmn9ddJf45lftmzQkMLIMSAIqBAYEBpz9ln/2KtQjf/YLTlkQIAADoncIiunRp8+eP7KAm1KQfdINMbZJEHz7tSKT2Xib1C8Ef+mCdOE9d6OWOC8hlLIubaTO8K8ZI6I9eeDUnaiecviiVxCRsvzNpCYivPvKT39JByKQqGtMAF/2sWOEEomfsOlrgfKzflCoXlTbP0z22X/zJbsjQ/CN0zatjfjXgwisOvg6QDT+E5+7RKUcrIZBsP3NrFI86A5J88MEfSs+5lhRWSZn/zypHfKFRYwcO88qVxMnb3t01CKtTzWpGvkWqo5S5PybjQhu/eABVJho0rY4+7l3cNUT78zz3T4y3TkFX8XDbj1rIQDE3cNeKNSaw8N/dKwn+CoeFdGkMQTrX/RpI+SzV0NAcPQL4UvHc05kdtwg9Q/Bc0za2Y8MqCVxpYoG4FEH1RMvIIwW5/hbErVGfD3epUm/mKhN4tP/4wsnHYnHWbG1dZza4t7DLshuoVBbzD0dXZI6eQJD4g/csWltFd+HQD56Ojq0MSqWrq3nxCnvQT723TzXhTP6bRL9pM8e3kGJxfnFrbejVgQvxZVyTG3ANahLLbKmvoyoJXjZhTCaeXQA1RTwT2PGjcdsYvCTVmslvmPRORFsywTLIr9+LDIibcpFixzP3cLAYvVPaamZc2c3hU659VC485ajOVfI7Lsd9RNwZ7cTEIBQzzd/0zd+NKKNisl9GjR7D9Uh7hkUbbYOj6GGHlGmVrEyTsNicHiSSrRQBXc41A8udlzlzMQIVi+xQlg9R96KjGL1GG3OPnAXghRb0RaQGZgkqrC0RZ3vJ+hv0cdibRvlYPts1JD4xgnUriFEk8GXTobrgdk51EgwsYWbaKXM0XfT37lM1pw6jzJnCNVDIyMYFFfw0qLCryGA4CJe2tI9cjtRyrkEzqEKTtceU78h1WG3ZXPUc47iCUQdf2dOm8UQpQnF3Y+JmhXjm80kVuYJ0drw+dBRiqVLKLVjWtQWsU/WGlrV5dwh1CJ3vpcEorNLq8U/oHI0ah3poH7r7/MEDV7ZTa4mVm80Wh35SDPB853rIrRLk8GbBghabB2MhI4wDpYiE2ym1As+YaGBXaQO8vEziPbmOHEngmBxCrXJGv0cokzD1l7E8l1xDuXMyEVqDD7jilplnZ/FGgi+9lrh+tgicmLNG2i5tfVmjgyewalvTe/E6iV+kCgJcRJAsW7t0nsQkNiPsDaR/VxSGamRYJBYvoyT+03A8IJcxy8YtSnHYEI56faNLqhdrHZdqVj7YtQymP/onwqQD+yiDPtPoHrBcwklYvFcr1XCWmT9NqnHFaqW5b23ohI04hjbj5cvcXc1GhAbENWltztorfGAX4uRT/yuO25ibY508B+m0QiQLamO0Ph/iB62zjdw/2yitrhlP9kcx+bJAE/hLcqMfSYBYs0NRDain1QDufM9pDKNWtvSchZcI0hblwepUdy+vwbXF4h/DZGX7h3ORQMwOY8SwSdfzt6AY/TNUQPSX0Y9lyY84dTZQsXgS+dQwuyTMip0AZF0boD0CgQEnzHYQO1M5Dr+81J2M7uJYtmSj1ylwcz+NaiO+RXyqg+f/wdE3nHpg6JJxfBixnH8EZF3YY+s+4cf++Gf/o9BO7sB7vqYYYFzQJDg+F5y1FLcoOokiK+jgJiZI61o4v7folfsTnjGjB0b6GQ62MjscSIHp4gazQb7EMu2cWknlINNBHVsjIbqmbN/cy3IXUoYbAUhOy8uTqNcBxsncRM4Z6lveGyR6pG943c+Pei+5QfWO6uBmz4ZoRi7ihLw6HiYujrs3CHrgffvY1DYe4jqWSNvn4lsWYAFBiObPH903bwCcO4RZOLf1iWgoMGF/S+6Fg1Mt8WaGMLLV+HeoOecFj5cS3BZQf3M0DCZ+qOgemjPxTDli4UKsIXXgi1j4Wr4xXcAkVIK+KiDdssoxycBYvZUSmxCJBdmsIz+kaGe23ipl+OhjWTqVwCK41dQwunaE8yz9Km/geeOEeqnRnj63DImyg0aNKf3oWrycon8wRQNuEMdT6/DlM489mFyKbE8EKqRdeT9ZCpH9RcwEKJbq/j5TN7cghGroyStKztxOfPdiqz1PRQQ5QpZ8WRKBarDQDY9bKznNLxaci91Hn61VbmgtSentXwZ209hOdg8HtTAyT2UiPwUcn21Bi8fjQoUr9qHS8HKceqKN4yHq4iyRQRLS3fsP+OWkTPdl+RKcOFcFbhA1UlE54U9xvo4quc0cRSD6ygrtkYi9yipw5IW+xWReoiiFeaMg2Xszowr5cgPkGp5ZsETWcc3kmmzYmCDTOkc73r/FOXF8iqqkQbfqEz1nRMKygav+KLDkkFHkYryLEHm+HxCPYoeubbJ5nR0GkHhC/CS0M6kTPPncOo7zW2krPnmB5R7G6K/mxCflAotW+ImDZrTO1ENwU2C+uapC3KrEr9gypsL/+QzqFyMrtQRf709KsmfPhtBOX3Th0ZJb11HFsu7WEJsc2H3HB3BSZSA3QgwfoNQZpBUNOaskzVnZsklit9x8q+plZsIf+sLbyCWKTF0pgnYNSKqywcvoYTYHioEqiXXEXzCuXAF/cdhLlQgmKJmzPz1YriCGP4UREXxkk+bDMMEOBsWDrxpXBbbs0F9q7h097PvvU8CiwCKL7wnJTZQQIz8e0T98JNB3fYSivFtlIAhqYz596nKGK+hrppA/M5LnWN5MtaWURPbHU1wcTtjTX3tHtpsXdlGkLz72sT4jFxhpo4/9g5MRcfTL5AzKGhQYNyjKvXAl64JdclWYAzMGOUd8/sIUFz6aMb83/0PNlZSnFlPib9LqWG+erV4wh75eFSiYcP8R6FlqfCKE03IQ9QpHgxVuXVzWJBtoy47GyV3Xo5Sjun3UFH+0t1r4sI4VZdqWPzzlaiUee9RcgojEjKBGLiFeD5emumB23ipl/Xvv+K5ARVCZPdwRnL+8s+NMgejkbCK/0zQ1zj8ctLZ70e0VuLzPgEtR8b3yklbk+dwTlXnMqLF77uIZXJ84BHlWqJ81TFlpiZwhVm8j/hbTNXkdRItNc7ThF1JylhnVgGquEJaUVUdCcAABlvg2elX3SD1cA4Ispdd6Ah55Z84GpGxf4pURm4GOjy4Bi0/ovt3aNAcqYe1vSaK+hyfSkmYhQcLkbi+HpiZK5QXi0OhI+TlgSiqmMsHTFsLX4CXXCufQg6MzOcazB77dKJLsXAZJcxe4RwZbH7yaYJk5slbURnUVLHqgWXJOPdelINHp6KW/YVooH7rXeewBOyakUvJFy9hdiw+jSucnKVPbI8mV9s1glsi7M8Rap/T4noUKFYqlAtAhHCFTj5wN+oyrq5EBi7MDqoY2OTOizcgLGN+iKCs3FBm3X2I5bfos8MbULGRejdwWsQ/OobqOfZsw5TXJ3dDIK5S9cRKP/aoc1sRbTEW/w/ieaDTYwQotoL2dvJbEN3BdZxk8EPffKhA+CPAZSSzj98ulaPZgkfvRizDxm9EkLZO78Q1BKdps/lpjOTcB6mouH7JRfeFCoqhVY4O9lRUcSxuprXGwXPPk2HkEFzES2sK/zqpS969hjJw0xR9HRXSRfwlQXszpz/m24JlWMz8n7BcZsNl1SAfP49aJD6XUi/0gbPhUoqJz6LvCCpFsEUc4eykXEHm+B7clsLnh5fnAWwiHFWDV2ivffnTiB6cudCE6V9osOC9t0kV1IQ5+E2ffJ7l2Li5EcqJRwiqF9/1NjnN30id+QCmtGPsHUtdrrZ9lOgukja7rqg1cAbTfg/M7MCg2B5DLfrLiKOfPe4NqES9H4tpr3XgBx+PvCwFN3DSjguDuA6u4aVFOjuPaiXePaVKbyQ6Xeby3FrXEkslRO/IeA6eImipKtuiH62D0es6XlpDfAOlzx5By29/Fkq5CbYfTZnlWD50DTXA4FnlGlQOaPc2ibri9mGZ0k4nH5TpfWniPhIrJ+gVY6MoE3kvrRUrTxF9ABuJAlzPEmqL00dvHyXvbKGWPfsTEFmBaoOPS4WWJ87sNSHfXwTVjZ051KqHsHp6Daa0mfkzouhhxieourCO6J0cImtdOoTbc7Acap9T8Tgy8oUNjNboPx1HPTC/2iqL4+OYOpr8uFtYnsWpkchZV3fgGgoX8ZJxA8Xqs2dQnaTvmlcVfSBSRz2k6au4lnzgVJ+JwRyXR9sT7CvoA52eIIPFJY/2FPE7GL1ie4b25ryKPScw1a0GxLM/Bi1LsIaT4/jxWox7hDJNps6/YtQN3utM1bcgemcWRqgYPEWvONFNwegc1SMiMjbIu1fJZ1eSpeBQAAS3qFLZNUmr+ThKn0sDrtZETF24QtBu5Zs/d3mS6yINmoOzUYOYWkdkFzpJIEBIJoMy5Dy15/WIusH3T2SXK7RjYJWlULZQMVUFNuT0DiqUmixwlaBmcWEXVQqat4aJAlUTu7T4yCsHOFLeOaC9xdCmR8C03Xw1Xo6I5esoJ/YjqhsvOoxSzxr71TNrMYFQSLgDsqFYTCjXCZ59wpnyEs+5ywpZNtKnEPXE9nio5xCRTlQWn/2Pr38dMiAiA7742lNC3B+tUgtvH1mbNRCAKfBAMfnK0YzYh4zi6cAys++5sMarQmCBsQ0Zz+28QF+L5UuoJdY/PQYytcpNiC+/MWsZMp5ebsDx8AHWANzsBJnBs8xRe+pQM8f5j5BJi0bFzDQ9ZjKROtFFCT72t37xl36JvgZobusrQs5VgvKZp37Wyf5QEPUccycxiLODrno5dv089Uefwu5spGwg5xp434e6Ztov1lb5/1Fwq3gD/O9ZlJMPXCO/QQMFoJzBHcqvW5Cr4XJSAibnAcyVObJiZSajHedZLIp+vaEz78Ji6iyWMBvywGG94vfGXAmOHe6CHYL6ZpcGsutRdh/jXnGyEhDhSvDJo4+CmuVG4sS1J4GacDPykRfSoPkVjAZY3kf1HNd2kGml9ejJMC1XDG0ggKszOV+6m4irbyNSSvVc/6YLXNtIRWe9Kq93GC8ka7ZclVFl58iKIeeChsXEPZSwzr1rvoh/eEuuJC7uYXU17DxL9F1UTTQsdrZRLvh4SjOTKc7M4nbE5L8hWh+sYTCT14gE8GkdVKPD6/ZHpqr465TgmY5TP+v4kJ3aisWnUSJ4HAHMr6N6lk/SvLG7EZbIcf9myP/42ydxlap7lsbVjHh60NVvdIrUI9uWDR03dXuwylmjp7EG4JyczH5FVn0uYaw7pNwPS/ScHCNtce9TKtlRxsNrB0TlsLf/G8I7l8nvGVXUs+ryYiSsqzsAgr2VDBo/j1two+skxa5IBQNTg5WAK3hdDYvTm/SXlP78ZSYAKdvZzo6Jv9gXuT559wWIdGZzEQ26niW/C9Ng2EfJpnfSn3MYrMUDERno/OBL3SmAV9y+AVzDr2IwtYESYjNR1Qvu4tTPbD+tDOag4wkzNJKU6lOPNHATJZwuH8ZgPbAoVzDunY6oy6UiUj7+avo7+GmTFmsG52gwYvNiE+JhSgOK5esoET65Zm3RFSBUw9i5s8CSxnbcD+KELAg2SynF4p/71T0dAux8wTkQVb3zf/+aApbmSVrjWzG15RN3UAIeLQKUB++QNe+epHFj+3IqxyDKkP3ho5UUqy+hLqtMiAY/7URWH4nV6/2oZIp4XCqa4PJU5ByTg1gDxv5SZOTnfMtiIHSUwO4l24/+67R6TFtnI/cDTNwIYB59hyIDfuzz/tHf+tfv9MWL4zT881glznZDCY4ersT2esZpYRcGsXkOJYKv/f21RtgGySFMxkaFTx3rKbx8KjJikCjAGh+icvCKQt0uw5vflzLfeAXRR8HXTeQuWbGJlBsQN/AGGD5iar1lQTZo9i9+4rUFCHv3oOhLcfx4j+t/f/1sKIUdHO1q5MunwyrnGYLMkWlVujbsGf77NILCTbwksGj04ykA2+ZkOrvoGWyvJm7uhzUjFEd5/NuLfxRV1CPHkzdKfeM4PbXWyjif/1yC+sXQeRo0G2aiBlUTL6ZBu4li4BYMULx/R+4LGJ9HgFh/WRNghwhJ5OUn7wUQk9fIHyQo79wmyP4MBkIvIJQhuxb16Kw+CxCcJ5vTkXFyFwzlcJVq+BNpvE/Eb0xw78PuCeA3ib7B226SSflvCBqZHUA5cYA6jL0tLNeoV81sRT3v3Bk2VV2Tqo2cPMKNz5kPNdCgvHMXFMb2GkqEj1JRcWwNJcSnUXrm5zDaHH4XIB/eRgnYjXqYs5epLF405WrESzh/a4hS/lIcZnIM3YX6JS2cuxtlss58bDPG6UPyjuJ0LXCz47SLI/sBdDi0HlRWTZUVWuLoWPpkWi22JgO8cHWkSliXh3EF5hcz1sI+BsaDR7Taif/Tw+p6A5uIJc7tw1Uszt6hMQfE+jmK8eBhlQH/FKlfOHxPMmn9EYlmbuElx7Fj1Khq6D7RLtgyHaCIPZrsCIEwMrbAUlQh2CF6nPi404fWIo5Nh6ASt8iaoZPV9qaC7MU51PNDeGlVnPxPOOLqdCQcxUF6OxYfo7rrZYpGsDmIt3cxsPIH4ZnsB1aH+kNOH4eq5Bi8R2pCdG7RoHniourg7EWsVY6FhxDwzr3xUIXgf//F+AAKQSbIZNmS/vlL3erBdnEBiO4ubd4YQPQuHmAJeGQ+KgQPSqieGTaEKP+EdpvNbxA4dxRkL82SewAPToQz4s6JUCOYE3z4DRhgnHkbkSDnXyD1B5Nflajxv0g0aewMoVywlXrOjLraxbndZORvWCarWH1uHfXuIagvTk7Q10dOYtEO8XCe3ihvuTgXqueY30pF+dBl8jswENNvQK0ST2KhGH2arDm1liWzDgyScws7NKIutiYweo1vU87H7kX9oLFbb86qkuPgE1Ijhc/DS8q6uo16TxO07PRlDG9fKKF64th9BmxVi3yV/PwqOkoMP6SVDm/+INFT2V+5ak6CQ/txBTa2USIWt/cYex+m1Y7JLQRiZx0lYDfKvYj8IZTy7j0alS14tIxzlFbfqUi445emUPvCJz9FoqKZ/9erolHpfhrMsVEqanDO0frDRLbqB/AO9e2vuqkQdSZ+x6ogx8dTjkKsfYUjN+Zg/yF6i+F7KFHFD1OoX/iWOIxyOQ6OISh8Sbi1SkMJkfgHd1IF5Q5GPz533KF6ePznCZQyNt4sTp+kZPDCWVc9LA4WuG3W2Z2iquLYGqLR4BMvoRxsIOVqipmnULuCPUiP7m95oX7kr/gVB7UGP+iwSpHjG2sQpN+fgMINZAcXn5pFvYzdcxl79aqU7O+kzCEEiD+OoF27SYiBD7tDecf5j4b6iRs22y2BP3xASYkT/4lbFlEJRfflRALHsfeIljtd24ir8cxQPKbEzzhyTrPbMDWwu9Yya2Yv5Kmvx5WAn74zq66vmLmBqv4bWD8EW4ZJya7HJmD9Rzpkehc+bixSr1/B6hmrbwlPoM0UEPP/N6xNDj9GIvjkEecKOfZ8kLrBf9VwGL+FUog72+7BlA1f28USwPpLuF2ZwWuqpNjbCdGseHUnSsYeeH1SUQNcH6gsWmQPvH1A5rM57EYtwyd+nkVdn3rpTrmc41drocSZdRtmiSwpYTvB8W0fPEZi6cJXV96pl+PnEJmXVlXlpYo1x/YiKLzwYaVQW0xetWUREXznQpGtpawcvC2sTuK757pSoqpeO41SwD5M1Z1Jz5jOKeRWMXpRpqJ86kWIxxz8m0MZxcNPSNQonlOhzYr7NyLYxqifWH03tUtrH/4uKg68+xlKHTCX/uuf108AEaE+lgQLQ+9920iBXerzCsmBt57BUleei4hSafLvCcC48TBCBKBa3CWwukSa+2cCgm8qXATdFojQKweoLW7ZebEqRL34DxONWFDji0dd9UADQmqR9o9gqgbnB+KxiY+6/96ApCOEcXH+vfuR63B+58/cUUdCInoEKFBPBBAIcEYUi+PvOIIy/Pq5CyEIgQx5bPdFGhSf/NyvvDGMQWD74H1E0oni0b/4xxddPk7tfOXYox/aOU8kU1ac+PWXDxb1iOzO1I4riKz4kjd95LlAgOw8u+9lRAdA5bs+OKgi2lnMH3spKkBa819TnSzZEsZ5/FWXSQbf/eNrxaj96F9dQTTpamJujxTOp8FtseeGqR6sjzttTOcnZRECC5nFeVCmzuBtn7I6UHrooxB9+/TaQp3CoEzmX37bRy0I0VP67Z24AeCHPulm0dXTNyLSzgEHy87mxubM+MDqKGYnLh4/cPzkPIRtqn7e2oghQsgIEE2uXrkeBEhkF6tRQd/9CesWRZjIlnBXYAzZIEPYAi92UKb3F39bSIVTZAtmQAnEwtZgQSYiBJ3D28dpr8+NoVScPYfVDnHDNVSN4VnUBvGfSIczNevw/9HqcAbQh15TARgMZhbRqHyc3u4Co0nnSBW9ssCF6Q5sqovXcKRtuo0mjWwU9GkU1GlA5AwK8tYe8f73kBZ3fRHtFKs+l+rmlo/SUinXpNSupSWSdjNIS/Q2tUtg01sCm5qjV29Tc0SUsikZDYhI2SwdZbozNUopuz2IqadwBczN9+JoTGAfgkhxx2ehluBt+l+pephGc7n/MwbnAlUAM4GtZlSxOkuIpOiswlzfDqZOUln4i78KUgOCY9fXyGcujXP9W+wQ2eUQ+oGvCBSqRTLnwiuWUcbgCXT9i+DeglQBMmvWfyMQoYREVEx90gEukk6cvsL18czYySxXIOzZ13zBasCKqReEKmDh/s1xQiStfGoSXx8DTr/vGnY51LGvbf/3r7+R5Or1X/mpq7iRdHBi0wTX033mICm7FM6F7bkdv/CJ5+aOSaaxyYWnXnR5aZ5A1HcWO7ciX0eTMfo343Zhux8QgQEzo1emiXL8xGQHwhLlXdhTvwuJ6+sFvuyVEy6KckCEFSztYaJqkX3mP74EguvtCvi6/7ZzSLV6jXsIkbU1kN//mRDiOnwEA784mEWEVK92m6TOh74liOA6fcDNP/m5V8agkvSYbJK48tQbrkFw/V4Jumt3X35nECohNWQyCa7tevOQIInr+goHu/3qW2cHICJAoF4BBEiChS3rBtcAYa77SziMXntwdWOuQ7O+sn3D9u1A4IJnBEpkGFxcWpqdWpmdnhrqdAp5YW5q4vKlK+cvXZ1PQLILnkEo4RypkbHBbreDjVaxZLI7PONQEuBB/RBgd3gGo0B9DIV5xitWUDggcjcAAFCkAJ0BKjACdQA+KRKHQqGhCiT26AwBQlqbuDAAGV96v94/kXZEVa6B+Nf9o/7v+6+ZCrfzT7m/3D/t/6b5Xd3nS3+e9Enyz86/0v9c/e7/E/L/+8f5/+jfup8jv1B/rP7L8AH8b/mH+q/u/+I/Yr5x/6r9tfdD/Sv91+WnwB/k39S/5n+E/fH5mv8j+1XuV/qX+n/5P+m+AD+Y/1//2e1F/kP/L7hP9h/zX/a9wD+Pf3P/rey//ov/P/l/3h+hr9kf/X/rP9l///oG/lP9U/7n7Yf/r/lfQB6AH/D/83uMfwD91/z/8Yf+p/iR+yvqX/XP6p+Nn9e/5PmQ+n/rf5Ef3b/v/5j40K2T+d8k319/B/1/9vfZT/H/bR6f/EP+49QX8V/j/+K/Mv2t4UfF34T/jeoF6d/IP8X/df8V/0P8N6IGqh64/af9n7gH8U/k/+F/rf7nf3v///+f4Kv6z4pn1H/Df3X7mfsA/hf8t/wX9w/0n/I/u////7P4hft/+p/uX+Q/8/+/9pv5N/YP9h/jv8d/4f9D///wC/in8q/w/9l/xv/Y/xH///8P24+uT9i/YR/TP73f3/Ff5zIlZHQdvYX4dR0T2ib3O6rpBePDC2hbyMN5GG8jDeRhvIwwuffmA34CIsHeQWdB1D+O4mOFKLKcmIYljapVS3/ZqOwMJ/cnX/vQX/VV1pBTAdgHIiOXvtDwwR3W9zrpyGjIBJsXk2Xuo8XUeLqI9TD+bxGuF181wYwnFZcrCFLcz5NV3UxE46ieUXte3NzrI2nYW3VPE+2/st5usmiHr+dk1CyQw1UA0jxM891zTQStPQZpvjIhZaH22HxiO8gJay1shgy2FXn4fNdLYJcyEtBK4YBVgSJ6RL2iSx6b8awMlIL7Y6JD1X+ldcmdEiG/7uMK2XGFyRe+i8dpKBn1HqNr4OOjNzjbMCNahTTyKuTQnDD+rS1twbXesoSDU18kA2FoiUye7sRdRs/X6Q+aW6b9GZV5+VfcClzZIz03y8jvCpg4hpw8Fsu8yToyC2Fo9uBBSXDWH7PvXGK2irTXih8mKPb1tPs4LmwueRQmWJgD+Rjhd4VsfdPuY7KarxlSiHhqAvaRk7LO4/3pE3Ed69ZcVUVv1B9nqBABfEbVqRfFpkVl9VG/9yAVQg1kFTr5uSIn0fFGrnTSKWOtaU4mCoEkX8xnd86NTBXPDZ21SoAMkATeYyaUm2iAUYYj2EmNV58OZlOLpHmiQCTZPfW4Jk7vuSYTscdX4fkkn8MnejmadRQ7BWOxeazEzCp6EBoLvj/JlKe/oSg3KKhGYAf5ALRc1bLerVQazRb+Mayh+ZTyzYqN5ANmXcbXzOlyqQoMKNweRIGnvZuwgdSA9EaIg1yxYHv7dgvdfTjCMaxH0kiehNPlBorVmCWfVWuW0+E0esZevGSnjH5rwpxxfRWXEff5sNIr8SNu+jSZZlk9S/nWVyfzBbs/6QQyd1wVoWNUwnCseiniEk2YmR96GcfpHO863iA2ruwe4r/agaV1vcUIdV/M3RPe42onR/5vrVMvko2t3LYpI58qYkja3WXKv3PyYvxH+zpRCGf4An44hTyjM3MX6vi61X/yuWCzioKqQ4nw1/9y2E+97E+v1k/qqRqp7SLfN4CKDTpNx/OXdoFxVt4FfaYoj97swl6EriDNtqhwn1cMh+WZNFZXQfrYYDC8Q7+cgNc5EshL9de+CwYRhvIw3kYbyMN5GG8jDeRfRRMqMru31fhhkRj11j2jAAD60ItmcrPHXlGTE2gm8f+rWfnf7vEzBjmDoDxYrk/gyKCsQDOxXKDDfuULLxWQPryoVyBUwg2kQpUU+i+UKUqwzr63pepI7v1IZSYBhGSsLh9fzCuPjvnmftN6CYRBTy9aW3MWJZ+FnAgFfwoS+AdihuTGYP5vFm/vD1iMT2SbGrdS7z24gfjxG3PDxpmQuyGWFgUxaqEOQi5EYvMxbVkslRLuChBatZuacEskLWvMWhZJGt7s0BuvCYR1KPU+bQ8sRCIW9yNQgDce476Fu9gxrmBe0gytpinplf2hwrStdWsAal/Dn6kBNtidWBrVZpCkjabHXz2nPPz5zsu+8Ze1J8n1U+u4HFF4UGCFOS7g7+ULHLnxGD4KU0wWHNWP+ChL15payxtbVa+VYtS+Ys//v1lftONh0rUvFLWosdgDYBBFBoRpMAxUGztI7cpkI9mjDapn3hkClIkyX8svdmieBQnn/o/RYCxa9xXmRFgsmDpQC+X1W9M/2asAAAAAmTgldHKPwhg3+hzziKzFRfIIbKaDnmmm0DqlUJmZQpkImpgff33qgzDvMOVDUm9YsbfgCr9nQVfIaF6hLIjqADjjmDBMu4WmD5C/VKzlt5//cSSj50fr2pHcS85guhKePQZH+H7VbPpiXp1nxH9clRCYiMng+nOVZh95ueTWI3z9RNAhtnfrmwadH5oO1Zkn7QQ7JJVR1lYKwcKe7jHsjC83vzyUPUwaUYPg0GoVGvw6edQXQcZnD43GtcBuzFiivUIfE9h31zO5g/tvMDWCagWtpUmXJTpDQPoDzX0NPkscZoYgvslsCwy9n5h6WHJIOIfBi6g9kMpXdzkgRE4pSMj5+kSjkaJ73ewCQZ8Xkwm4cmkzapRcsr8cv6FZ30HLrJVQXeiibRp4xNnJtHrBVnS4qoKONHicHMsM5L8S7pXrPwjUL6xcZ5i1yF6bM1cG5+6aZKQqK89oLIYNk8YI57izGjHGRyHgmG27bUumhINC6hyv/nP90eL6IY1DF7BdUz7MdPBESP1jEGW70ulojzxlf9afk2HX6lFjH4AR7Z3abYHFrjntfgUJTlOVbHEb8CG83EP40JcYqknxTk9cbmzahmZyaRbS6k8v67kY0xjo8P2rtFdyI6NUAeATB7kkyLbwBmiuz7ua2MjTJME/GYm4ezgw1ITON+1h7DJpnBKKtSXmgjT8vy0+Apw3W7eyFeoys+xtoVs/YAStcxqQ8lqxWDyRN9otKFk/lv7+DPYacsiaEpZ+rSaUqaKNPoy8rsAMR7vZxR7z83+OyagHhtzt7CZCKd12XFkhHiHZlLNj4YUtQciNxAAiSZ5YBVfzpdrBsvZfIeMmx1JS19szRDZBCBX6g0e5w5glA9W7b8EJliC5ztUf7dHLZIj8HSgzbB7kpwV9D4Nni18L1Yv5wtWipMC/BK9YVJRinh9n1OpoqXCTHvCh+3xliWxIXH7aOoAnSR+PnFZyBfKn0jWuxnWAEqs3eYU4zwTHRYuWhm5s1FnNaLGzRfBzQEK+n6apqN05H1LjPhmOjMDtLLrxSGLcU3u3wn+z0HgKLx2D86nihmS2+jL6DorcUKkdf+sE/fIWelvRZ9/Zn71PDxsERXvld7lLmHYn5ExAsfuANSiAACdBLnjVnWUlgzxiMuAH+fx6AwieaKt6uGp8I/MsKcqhgeHalVgoyTkSXoS69Vi8bnPJGyspK6sJAFgfybfMYAAUP8k/z95FjhiG043lLq/zYQ3j2mf3UCRtzKhYJT/EI5LrnJg7pDiIo2UE3HTNQ807PXf0r4xYffuL665Wecg6YH2aSLgV44XdRleWtbIfs48IPdLJM324W5PQyflhgFpAhJ7Z8gShkXdbGe8o8hpqKSxQU65zVBhel25k/IyDIaM2lKm9qr1FQX8/5lXomhQrsjlLo/OLuX1USVJ8+Azdf6Vt+G1I2CWll4+uLrM6uV4/7t6HIo5TCBxbjIVLhiFH1iBFt7oRxLkQFAHuct+S3YXABnSgdLN4GNVHTSFZGwZqZ0LU9edmKa9XtMLoIfTdhesvQqQg3WLOAITvj9oYmZ5Ab62jtr1q83Ls5zA7f9gWuHYiIjXlqRu5tjoTL15N6z7sH9izKqpo26mVHMC19jNbIsXtE1a2HpggcSKbGbho8Ly/2cWdObZWlUlMD4gMSP4NWlgyN4Y6NNrp4Gxp90wIoDEqymhi40zBQ7fKoSVgxEMh9ytqQ8qad7V9+/8hkJBHLjAofPLbpaILUnwdEXc71i+7+JhGcif0D/13IJAgNPdkbPcSbENmwlkUsf04vdrzCpB6K5jNr7x6wRBaUDcHVGn2XRGk/Rs6ccJexaueR9t9y4g0i2EpX7vJmh/Qu6Kidqj1CpqdXuHSsAUKvs+2qGQiyRXsipmiCGhx1TmY7TzvjM1oXPfswWkOH1wLYk8SBvnGZUGe/81BofVBPRD+zVk79s39MLdebZgmN/k6VztDfBKqyptMIPO2oY5yRWPFt7u9SCBopYrQYfdKQTM7PsQ3as8k1qOZIRKKvzad3IgBRNeZtUV8CGPcydFZMuEVdRTvYGmPa1e/2MLEQpIAWkSDqamG41Es42hWunfoHfBtgk7ndQNmfCk11VOvnASYkBXALhK+YDpCzP7Cv/a0WW/+JrOMUJ40fl2omAM137KS3joFG4h/EQxpFtylWauxYh6WGdvaXF1P3SHN2U+Y6TjLQtpLsswVaUThCWjf+kteEmJucfrRc3yUKTelPb9SotbCaIxCKOpLI7iRnLaWy4kuNHjP5YiHYQaXVBqE+xr1xtSQpKIn/w7jXiWQY5lMstnTVGh6rvIp4f5vS7gQlZDJl5novfvFAnDdUopvGbIO81E2jkmiF5RYmZgudcWH4p15XgwsToMDlTq2egVk65eSdhUmemt8T7FxSDhfFzEu9t7BinfaWow3WQEvgPEemcQSqVmw2W9VeWnuPL0bRAogb1vpFydjRo7jdafA/9uY3uHZ/Lbbs1aQi0vAk36CYn8mxFKGb5iabR2XNgVy8oM0Ly7nUCQ+fBQb7hVJIemcYj0Y7NrJr5hs/t18IC5oFg/4nXOHghEQeDDuhfI24fNNgFedbFa4IrfyS/YBw9wVlY44+W0oMnW0WxE2bZTyz7KX/Cjafj+lCReme/twLCy9qsglWACJnLYx78D+B4WmSLYq4ip81WseOV6PdfzTA6208XSA/d2DqYt01y+SPdF0GvNEBm3+Yv+/98k7VONwtise0pH/FmJaiI+NDMBe4E/GFDOg38KNHPecviQbDSf10zIkNyCK1Q/f5f/Zt4n1fl+45mbj0NX9fjyq0o65YmK1dHlKVIZFdOPy9krjvHHoJDfHEQujqyXM4efkEh5O37+qNH4COmSXm/RCIpMl0HtwScJbJgbqq4rTTl4jKrt1oFwf5tf+ONihq7OxVffDgSlP2M/YLtdUlySBCXiL+HUJ//EGixVz1Swmiua22sTv48Nw1mrUvntrzpJVAgABFu3lxxwXdYgRg9CPKZzElBrXK7HSh6PacOQGLtCMaeFXmoDXePer5Tz0Aq3b1pBS4UH2eJ/CR+AgHFuk3ncgurIHsgQbSFwQh2qG6RDYKZlWhs0Xv+NUK2nbYQUzm77zDfdsXb4mrrbGP0DZ6eL7+NJY0ibSUPoeHvKjC4jk6eAMflfmNU34IWvmYZ/rrc1753B5gLNVQDgcj8OKGtEjrnxHkLJ06U5KnP/MxGX0pILmeXrjUuIFf94jaxhust8c0Qsq19RiU7G82nwyMmgFzbhRcnpPIxYlSpjD4q5SozmCb++RUYWqkvAd5M+gwqQS2svDZ4ZNH97ZdVLFCJNXMBAa941wE/fGhpQ0iZTh7bjfqJpthspxoA29pQRpVTbWimteM7wXVUTMojZLrH8oXItnzg4TTcnYEZVCMtDT5uvHcpFhL6h/9HBuLsy09IY7IvlRSsPyOSoHNMPdeSSzyG4XRrDs/qamg0xuFxpapjcPq391b6g1mvvsPWyfk6wfwJD822N9VhJOviD/uwwOkvbqrKpBU4ij+iFaWZpwP2u1Js46291Ypw+jkfN00GgEGADGhaKTzFDs4lYYG7hJhm0CxLjmUQNwc7m1jo26/r2YMczKUXgLZmc+qc/BxlrIfrGOZH1K9VroposXe2zh0ypA+efO5yZS7svW8T3Zcsa70Pbldjxh5AWteAYb+sGz0E59jVHiFweBEOk5Iz+y3Eh2ff0D0QmdLWEcFCOF83uud/8zJaYkArQ+66HCoLEW/qnez4rfCD2UkT2O7QOOJbb4IyZMh6iqJ1ejJLdBmvaVaLNc1k4fgrt3Pi7bjmW4oYbtqxk4Y/WwDVw29RKqFYRREW2xBhKEib4JSJbdzKBSRMn5utnoLEyR6G3drTnCFtHTSHw1XftYNeWXDUk0ILqT2oWZnzOtxBLHsu2HD8A0jY1dvDp7NICMAG/lSLA9/VWiIzvUyn3irI08Xo1Bwqo8QnBiMyL9ts/tdm4zwHcFkC5ijfkPCcnyvYc+UBYGHuSuZYvk2z/yg0quz6AUhiF8QM9IcsB03GiLJ1LIl67P/OwRilQeDPxT6h+cejmDf7p5gsEWEhgvYx6p490adUCt6rLZcNg6GHS4zLfnFzfi9HQKDSjN4lOSN00ZLMJf1cs/Wm377AgDKeT2EYcEAfenAmwULM8BV1s8JBR7mTlHxE6bqFRfgCoUAhAgDtjFLpTAawYTHYQdbzCtzU3W8nDx8leOP95lLk+/gHh12rIoYg9bWA3J813nKZpe8zK7jMOLBvrT1wgp0DRQkhD392yQMTYZjUQECkBaQ/iAC+TvOqBhQ4Mij1juOGdBTw0gJ2g/2iscmZGS7FWWkErMbMaH9fsRhPV6YR7NO+IbLqr/mOGH3lKx9XjBhM9nv5RgxONciWD0cEwJRfNuaGh3mseEjXZrjlSnUyKyrX2eLR63yBnfdyD0vz2GjJLos5mdq8dpp7C4yElR3WFspBf0mJD9DfJIGA9fpjdPDWKibMv8TCnnO78vkRA7w/ZxKYh2MHFVuvarvYSvq8muHd0QHnQTJBTU2x/j3j3uE7wT5o4TpA7r4kNxMq1IztGzu8d8x9nPTrOYeTQTyB3zV0EpI/j+axKGPEhod1CfPI2CegD6+Rs77uHNx5/r3af5z+f7uBQh0qMeCnwC8DVzDQN8j8kyYcm/ftzGYT8q8baySS3ajaeS0BN3+sgmHBI/zi3vw/BOcm7/6pjPU/xP8oHZciuz/6kheqk+pMv/CNA1Mz4wrWmaRumpgWyevfHHMTnqPY5rrUsmQQLzekb0GDx5W9BrPZAEtQ/Lp9ZxaeoMxN9x4ckqHQIUgg3XALLo78JhYxcEWejGfFii6TAlrrOGkAbwHR3+YE7snHjYLGtj+6sL5wQIx/FXfqLyUg7DM8/VtRBsClw5b+zRzDChDNGu8E0HTLXevU6zeaRlAEESkhkv/g1UE3Dxey498go52H4Jhbg4CjzPpiwXLMRNHL6Qie/cs/mV+VnLrdwQXACIoGiMjgwQxKKzy3/yWd8MKSD5g/Ez8oKnCGLsd6DMwv4zMAeV55VxO5Wt+bAoO3MzlDOie88uNr/IcUexU7zGS00RUEe+ceoXZQNpFk3MmhcR4PEiUXn9xhsTdGZA94gDSVqTANo0JwgOpkqNpCZ9aD6W+cm5T48a0Nd1RlbJvS6HZFCWXovEQ/6KdJSr+vkJsp3wZU3A8AFrIWMfQbNvglRq1mIdb5xuL/cdNcuRoycNOT6aO33M+SkRd+hSzRO9RJduhLmfTF/9FWE02XLwghqr6J5PJmmGxpXhQ6V+lnYS5Z4Zyv1CGNrQXdUPfPHJu1hDY0hnf/hZsKLKqAmcRrUaW6yd0/gEhSVYKu17bEbI3rR5+dORgW2QxEUVb/OseTXDEVRpZXyME1mahWYGkyy5Fk4t36xZimeG8CEEFCL0kll7/7zkcjTeMsYS7GJf44jm8QG9B5V3/osKQMJsI2hu4V/4Nwxpk4HTjVebmMLfXwll5w3Pxrg3gebLELySYrCXtG40yB/1azchH7RqBSEtGzxv2+xYfalJRrWzBhtIfsEJkPUHPHv3m0tt2NOTvuiL2yjLCr0VYW+PbtGAW8YsTfuk7epl5tZUaIDt6zMohJexuCQ1xTRv6oEZWOTtiBs6Wv1vXSFy9CuudL7ZdOxryGUg6XKkq4088fA15y0edVN8hHY277cetquhAWkuyXunOo4V2EBvkFzD7zel1gxJAC6s7r7Zxo4Cg81Q0JdS2yJASXYUVV43GXhees0HadPBqiBcZ0d8w+krVQdFQWp9vox1i0PCzOsm3qBwMV168Yc8wRGPPsB1g/7iKUfb0g1b+bbpzpxPfhNJZH9vXj6gI/L207wa3jEM9jaR0fUZbwOBMZU4biO6uH/+ocSar+2+nuz1ZJ1UqxtsSrPgQHaQSWt1Eh7Pw2EOkOXIPlmT1s2HbTbQm922VFMyf2jFt7bI0nnGLX4YERHStfX5c0d7yzFmrdoe/oXEOegK0yzC4yuQfMzCq4IMgW34rXKh27VlXsZ8pjDCVZfHJ4QNHnr7/9X26eykOfFjlQbLM05wqUDPeaDNrKZifW+PBAfYNLGM9watWEjxTUTORn4Wb6inwbxfDrO5sLRdA+A/CabWqF+YcUrzXS/IN0NVzn7WaMR8QKgh7X/3R+sIzLbgmulyEHBV8HJlXWfvklzY2tPKdLX13BnPpJ+xZAEBgPNO2zPvuLUPVygCbfxsaxELt3xT3CgIiyJtXY//U+kdxI+dtuAA/UxIXAcYYNyyzxpUv5j1UrNYyXMnjsoKAMKDDbMnTB7u3WOdAn79HzJQX59T/AWsDvMDBGSEG5mttVqKHpRoLrIgCi1RTyvWu1aqR1247G0+2xixzVachZGzQZPDdaQf8YMHW3IUBNIZag6qoFpVsoTxCvAB0cAzOxWfTl5fYo52YMKdhN8SpYqMVeMfb4otuVd5wf9ZyGOlsr3s8rbKrYQaOx0P2iY61nnXQTXLQfs4StOYJT1eLsOKnHHEK4DakAY2KZiFV/+x5d5ggN4IqIQYwVw90lHf+OHbi6QOCJdpWxM6AJf1Xxr/vnwAMp43l10PjH1vc/jkJwCO3ZqjY2gLGs70IVL6eu90Hfyv9HDpOhQMH5dcV4c96PDW+AVqYHmtAe1i2qfUu6VoNqAkbdgY0r8DdC0sTNiXrUgtMj66fKub7ZeN6XuOqgLvjmFwlSWB9rru0Aj6F0aZGb1BvNQuP6amvbWU+q3OHX9UlPHQIXHUQfK8wGNS77kj9KAg4q/VIHXOwXV2JSw2Si6Ja+t8sR5BVbFxMJIMzcGA6cODveOuOQrxKGZTFkamM92bNR9onceSFSyO2/mF+MFmCFsGdBcalPTIhSHhzXVH/gx7hCeZukfXGsyBJo+/q9jBBb3rYtmFBzhGszPXN90Rjqv4woBYU6QDjjjk7ZUxuCSPkaLdulrIwMXmYazf297xiciPfkae+553rgcZExETON7cc8AGeK8Jh56lxjO/27oTqS8TZ4uKqyY8HsBdsj9tVttvhzKP3grKiQ7VFWcmskWw995PGoo575d/7MY5uK1176qFgsBWrOMIPHvtnccMln0Izhy+VchESgAGqo2ZZtAibtNqOAdDu8gTobT7lwLMZkAayYCNiael1KqgmCf1dq7tzb27tMAfeZq7d4EXxgaeJQkHTf2zu6Jhb2aDtlXYRovQptvMCwAQ6MVucByWQcmCXIl+zfOmxKQqvNinSBMZQ6BsOv82X3s0WNKOoWoB7Gva0p3l6zonMZk6caTnDGMVAeoXDV5QLwnTZJA08b4N/FEWX0JFv5v7aIlOg0enCV7tSC49V67/KffkC+Hs3IoJpZUnqlne8LRVfeh55miEplzJk7ZCPJQiNbS4FWYm3qRDu76h4n0CTukU1gobMZ+3Q+FRu0nl5oBPt7C1UZ+vjNzAa/lhgzbUXWoYVf95LufaUPm3haLbJOA232XvVWboVwNocbEhLQfQJqJRfpJcXHGRWrwk+7CMFr1My9AwOeE1OlpHGh9L8ujv8I3V8KQmQVHIsnY77A3caJBGeflWOSXXzby/mnvrACh4jcNrl3H1f3yzjcNGpXUxCjpZCmHPr4fPPD1wlQSbM1dnhFSy7KfmXZQluUJkjjs8isg+e/Ow9OCFgoyGXbHgJcvvrakKK2nBlNNQHy7NSlfo0G1lmm3qqtgpij46XOQ51eqEU1iTqddUi7lMvifr02V0Fnctof2tPjAVWF4LP91ycvsXLBiM0Txf+Sa5cOm5yGG4qbzSWT9V17jhZ6xJuOklVZ78AZNQ4qCE2dulDohDbaDErdOvzlErmSuP5nBPzPb0gwucg4o9O2oRsikIvYjaogluhn0FX4+3sWRT4DqPH8ek02TLOKntJobDm9jG/urfsQz1DkSNs4/mBZCa9BlEU70X5yXi0TnXIndDe3CruzZS5dpaMHQKIfkwWt+JrjHK/n4o3YQYr5yd2VJtZtUfuL88N++Yn4wKqDyndSbjygP5gEoETgpudOMt5bkwR69lygbV4z45sxy7qfU9scyXGl99DOKqILfzrjywXP9bFzu5oZG9M77utzw01n8zTsCHg68kROHBzI3cbQgCtDRo2zPfoMNapKXfWHPmzpQkAAAh6KvjRsIxK65GYzEN1nHK/+b+n2wzaDquo1KX5kWcMQsD/HwCNaom0eqZ3t6P8dVE4d1cNO+e+OvFj2idgDqdushO43C/ncx+0Bt+tJlYrScmAkaN8rK41J7f/yG/+9dZA6VtrZq4hz7h2ywS9mqyFq6N/9ycnhdl0vowz2qHyTKw+Rf6IF5NTY1dllAzgNG2Ys6Pw8CLnS/9GQ9ATlun5O1ZrPv6K2gdJeyP0lG65tksn6rJb0AvQ2mkcSH6ixfIRWjMU2QY+dtBVQgfzZmcFXq8B4h4tPBVgrgt8IkrG3OVR1KOJccpep1pV+NzmpChwmNaVSraq5nMBXrYXe+uHrBeZLJNoGwjhMc+yZSjM1f1fK6ac34AYNKyiolVdoeJJJLbYLxFLwBf1O15ALceLkl7HFMzps3uIxXJwtnyMjFEq4/Nn1Ma0WtmjskxopFkzvfxz/lOoKvqUaYT7g+VfP1k0RsTZ6f4CLfPZZlLj3zf0cdUm+Dx+THkEDfuAqoQTpnLQXZTSr/vo6KSbRJm0F3kP21mcXMdtPa7NMVfjrB39rX3Y6AQE07ekh6HNX+q0NIAttCRYXVuQsOI44FlDnvUx+AZqAbLFIx2EZXCWd5zTOP8aqgInGEKsplwI88LbVft7pj6hDzULo8Mybl5XGwa9P/2Uqy0kgjhOfHmvDZBHZTINk73UuUFlDL+hHo9DIOUR0YQAush7jXP0mmMseuuaOzzUvuwPTizS0W8YyAdksO1qvw7hzw79AENQH7omlVZOydlRNow2ZgQ5UOk1CiJ3PsTO/4bGIbi4SH024HhDX8xI2SWTHnZ5ri6rpO19P18W1nB9QONJx3nkndo6dYi45v5kTpumq/YS6A/EbeyDGCtVrLit9Murs/RquPSQB1qbWElNotrjK1uN3xNvDD/ST/p6H/0JEbFWddq1MvBl5ybv7Fe1WpLb0pEmVwmWsWjRUE7gMBc2uymtH2y9pmS3saiRWWS+nuLIFn+okAwWuF7nL1/UXRF479ji/B/Qby4v4w88rUpqBKx667vo/C/jvrBXpkTrwnfn6QRVEL0XCbGIvok9sC16WHFLjkBPHAEsFP+8LeP/eFr+MMLHJ5c3Ci5VTLcy+fRp5PlUcPZeswcHDGQzsLvnY8URm7bCcyv9VFuDGqHqtzYB4if6UvDGB8ZuZhwUUNKSEaHYvVcO4SzcdT1AvVhjz3tJ2mzVoxoWxWcBajDvK3IaMgY71stQoZ3LcSNGS+wTCzEMGikV4kODpz7IJj6V0sHvy9hTydEXwBov5hTic/wJUR6WuXY5VkyNEl3j7HuRCRPITEbbu7F6zQnVs8Oc4R6xXGeAjC1Vn5TCPU7iQb6JzJpbeMLWrF5t/lEzV8YJCSgiySveYgO4mHxgW6BHL+50cBGUUBEpQvQ7ZeKaBArloqMCHgjfXAD9yfdLT3FyuddlMUTA/pNiETOsOtI0fsgoqLpF63ybphXQRlfBggaUpxjjHzt5HOzg+RSgb9tF5FF0ttoZnmoT4oXjeO/ay8PwdrMvDK6GW7Jlb1ajYJTmuzI1bU34k095NM6D0KOtkP2bvXSAvFuQ1oh92tasMAK6GgivgrSO5L8r8LkTvzoXYvJOzroyxvSXHKhK1CdVxUAeyUFTZSWbOxAiFvLyFqKLz0gtZqN6M61OGjZJ+XH7ugPryUN4q7WzA/XaovYHTv0BLliaWrN//81ES8AJa9f8dmyN7l65OtEmqDh4q6tmbiMllNkWn8bEcvCZExWbdzz7Zpj9IslCCX1XYN9dhI8esZIgVmhNQfoHuUoMU+ANFbjqY6mZID5AbkT3EPUbW8nVOVS6vq45C4KWZfRHp0Hi5oquR9cE4ZGIgfZ6I+RZVgxa3fjit5yChmQLUtm0wMhkLxsMrTCMr9gdL5JhRpOK3AXpjjxvJORrY5Q/Hgx9Igl6NhpZRUxrIPokwJXsMvnDNJi/M1XjcbKFBtUCoC4ndWxz/R3qd3NE16nJ3KvZBxyOzXAS6syx7u4ynIQNAGPtOHme+RhwbEjygF3vUjmh78RkZuJSEZpPFUpkYWff2JPbLAlaPrHyHPv471/LXG3QyTC2xErp9JzLiDKglBx6JWbRw6QWR28yQVej08jBsY+x3CEWVINWX4RndLA9Mv2DMgykzSVHdrcZ1WrtEH6dYnkFlDMfzEpDSP1MQa6UXSPPti4NL2WzTfd2tlTkMQNbgoYMvZgZ3KsPdZwod2itANtN4JvzW8QpkFkDBlJjlI6OYnjYyO7jT/0KCzXx0nhfzLfx25Fm+OUSJcH1bARHygC5jlk8PUxJAHYHPPHyyfLWXEf9dj9sR2v/PIm/BZ7JUglwT2h8KdPTHfvLuns1v8Dywkn1/oGg5mmmupOdwTqdGPxuzVH92eGivddl6FnnGdL8Hh4dtUjpMs4FLNPGGON9Sp7UUR68fFjbri3zKRc7lXLBG926fFd6C1M8GzY+fd4PhVhiyRIJi0DTOXJDgfCK/wTWUpsqklLYcLQj9X/0pycS1m6yQWItj44+zKsfMGjCP9OIowp42wp2UOLveBmPrEqoMWiWY2KhsOCwxtywwYHk80/Yvmr6f4cMLfLUo8CyhppQ41m8DdQ+CpeSpQt4rq2d6WP7twJGcy2/fZxUSbar+QWTLGxPQvFryNIkyZnPb2OYLXLggL77uy/1/FHTeQEZcz5TFaAPt8Wl/C5nMrwRbvhX7iwMAvAZzhCYCgvsHcdTWgc4eo2XV/7V04GV7YYIKRc9NBhujjP/g+rhhVbadgCrYwS0pywTH2NYVfin9dZ6XlTFMnHsAkZnwZeSfRshbvv+xiVF7rLEaKWXPhGJajsU2ybEqqWJOKkUcGjc83l0dU1uyNzcDYxoNurNGev1Pk9Tx0MjaMk9wQtTSNZrhAfxprxopzDywCs/d6Ie2XK96/fGWihDr3Qyg54nP5gIfjEBsfVMVcZZkeREaXdWXM/HjLJK3sm01T5QUDaL8xSBXolPcmcUDEq/4wB8/HFiOQZnz3r0zfK8IRHbvirk/OArV8W/RP87k8/NSfinzUR5CKaIIZN7IVFpqYN8ftZ0lwYMYLL23/s67Jw9z2AirTU0vIf7DMBKntvWR8XZRhX1NbAwgjG39bxc+jc5nm4qVS2N+bYZQGOlyjaO6hTOtl3f1BfASBzUNu9+3IhNvdo0LM4gO8szcXqYjM+f5i9L1+bY7yYyu5rAWmBe+pHtqq38MAfGIzRX/Cr58YyAVbgJSxHlWFFfzPNtNp9emBKL7XSs269scxz3uRwU1TKzJ5QCFRITqX4PRZZhmydk59DHss0pgByAm5Fuz5Pp/Azb5Ixgs+paT7D1v8CiVWvANOzcl0EJU3/5unNvyjpkekYvOexWVsWeWgWnLigv+0KNEyEDc+loumPuf57ADbYeX2v4laCY4EW11LmrfGH0qaiUMzDwq99nE2YS/nCdWQcsQHdzB+dWiKGmbDYUdsMWm/oaip5gJvupUUIMWyTQKHRYEJK5k5RVGVx8nrf+DBPJw6zovKjxM3yY2Knh/PBbQol+Mvu+dD15j8iIfjxX3toXzQ+ZhXCB2gZjaRqrKqHheB/oWmRLoqT6xZXVE5u6UQoEV5VqrVgt7yvzz1ey17b69SaG1ZKvVmj0HpkiAa7Fr5kwHlKtJDtAa/p7DW4rQoEE2EfjhkDNSEAdLm2/LhHSyyJSCQhSkoMqfQX1zDJP7kSN5+SZCHwD0GXtkC56+mDsArJBPGmL+N5VetLIHul47h/ifDp5P5EeuR2fcDMaGIBW/rFhS+Hua40NQAFONS/j9T0yR5Vnsp9rIlqRYd/dspz2guD9BHYVRwgXZPuF6qE/FAHeWOwJ0LEiM3fOVVxcsTEtzlZ4KLKed2AYo6e7+80GznNQGwFW9dXpo1mQuUJrcTyxCPEPhFhQblGFv8TAAARTHAb3A/2A9LZjM1okqDIXdam6JKZMWS3y7Qq9NNaNmh1oQGMGQtyFiYlnpQKBQYAOtnS4/5/Lo62dcPvhLT3qHCOryprbTQXBTRKud+mEYEkhqF5AYhrguVpkB5z8QCPMGfdaaZlCexkeYmz8hAcoUsLfWAsdUJs6eqnu/vPbU/WHzr6jW/gSNtcbA71ZGdVCAWMOxT/IUT/7UTgQ08+pm6AgWeL98mGOwnwLAB4R5KW9CMWjKMSWXvoQKh1I9vJsIXV3fKEi0DmUeEjRhw2gLMkWSYLt9YLs7rx+H3d7vcd9Lw//amE6cNHknx7hVDWpAhTeuHuaMq7ba+g7TYxCF2vhWSxSdS+eQqWdgwar1GpldpB0PWz6Kvb2A6wj5CF7GNr3qJgXt6m7hee6mCVJ9ORI9PforBUvhTNekppeuIT1bN54Pj4UC/cYnRlSxUKKr/M3/0gphbASeVFk0eUb90s8eNIGOVhPL+snjpDY59xeAwKfyzeqJZUsGMJwgViJhyze6sxz8HThRehOYyuqK2/4Efd8Pq6l7pXTdRIxu1b0C897V1hZAnOhg8tepT6blO4KmcTMluWt/dfLmoDkryplbhkEKtwKTXAvS47PCI5niBVcZyPX0CY3UnVlIW8QR6owsAh0H2Dg3/Z5jUEKoyVzYBNVZS5kunzXhspES2aw5bIyGwM7ygH+PdgsKWIFNoFFnaAE28UyH5Cv7SMPl2/4hWeS9H1OA99jvOFqfAEf7slkMXsyQodhTWr8mdwJKjigf4XNC9vFiD9YHYB66PDPmR10prjEFMYG4KceWTx74mHjbGP1IJYaf2wLFVIsGE2wPQ7UE107LEdiQt6MmSsVlZJsdA4W+opkk70Nz0mj1eEQk53U8UmzxojxpKQhfADj23QCXPPreyYS8e0AonH+TO5qcUHFu0TdIxn6xHeY0IiFaxOmlnO7i2a28JuPD6QZg68qItlgjGKR70HzHez6CG/g7yO0uX0cPlCJWB4eLTdEiG86N314SDADkRIDAIafPLfreCStoR4sBOMKz5GtM1xiQLR/nc1t1fO8Es7ZGR7pQwjtUUJ8h0hXeA6jNhMYJRkGYM/oqpb748u58ZVyQRbcbMEem2RfmuQgUAHeSedRfGQ6Y0FeLAKp+qHGvNBsB4RbPB2weuEUVQ/KQjis2Og5xgrRiwXSuX/lowJ6mSAdkBIcyDXJLFv+U42kSafDLBkDqI7A5e22PKwR9uQF4HyTtV7G47TMsI2ByBlfCf7U5/4ayCX9t0kckjZ5RsY6fC/hDYXcY1Zs/MzpSffeST/wdzKBrFEcqjVgYFv2ikyDp3BEJIG7lIokygbBEAFdfAiG7mWkuCaG3/jZUlQ41xnQhAwpLnX5+7AK7PazueTWY2HgJaCcX2/ipujac/9CuMD60uoGm3Pcd3dFiXYf9h+d0RLZFbp+XULWvwDQBlTP2qXHWH/ehj5KPg+m+dFgkDV4FYSywZjzOfhO5sD1XIJPFcJJS9lcGTxVEbmC/dewuVIdSk2uK4XT0moakrToNFzqMOlQQdeRek4o8/0rQ6FuW8lw5AOdHjw1R8/+sATCqMamO1lL0iE6Lf2s8tU+Ww0eQaBrHazuXmYwvWGtrso7nHAW6IJPAS7BuRd4xI380s7sXHJ/KMG5CjRhJ5qbHmfWpz8ajXdgx+NZipKvCWTuZ6NqyWelXLDWmViiTXnmYQQtNJVDPVsWHBpTNi16nvmzmZAtAbjiteuGtFP48wjsJNaxB/FKmqcJHxImHNVTIbmqIljvs4Z6DRCYYXO/n9yEg7g/pWMYVm5PvnE9u/rRcnYSCd8On08RlF9+yrzvLSR+0W+pcueRx/+zbPu+hRiAy4V2CcQhHuE8Wm0RcQqZxGd3d6T4Wc2I7XyLnSp8qlMX2/Hp9r/UkYgOW60GtJmtrQvb5reHCGyYTe96SKHBF/GPHDbXjH0p+XAqTyEfhRBEYl/KpeOSL0MSQ4mSmGVAyk6r/Xz/aHCxRWQG4bLiaKgVaOl0eJn8Y7ZTItiEE2d5aBui3biIao8EH8kHQ3SwC1PneLFRgJTuWlqSpbvN4y7e0La9cT3x4jb58tOdTdHLUHDcrk4psRb3NQxlr9BTUV8f9DHu4FsTFKW1B5jKL6AeH6bKh46DW6GmcDe1RzMidHwBQIeHDMoeJgryNy9iGbAOcRCjoBHmensbX5fMDnhhfw+YSKeCLnqnRyDxFWVcnwaq8c+I3HjngkOjyFgQog7lE3Hq1lOmKSiieV17JQMDOTXiKSL7964ZyerKF7ZBYm7LeruVO2Nsh7T+SKUEEGzPS+mIdGlL5IxyQHQBwDWVk+UqoZPj1iAsMC8fhYIUi08GiLlyEnadSzdy37jqnVvxgUn+4OINgN6ON19K3fhfrWd+92VXWI4zdc5GqNhsrwvU7TUqLONHGwoGAFpr43j6SxAspX0Sh3dZ0nv9/sZK7ngRQ66ZxHb27j0dTepG7q6/aLBpha+e3+Ty5VJr3c9D7ky29qYgeF0fbcAh8aDEC1vesopS1gvXddvBc+H1xgUg0h7f4bNIHOeTsJ6AwJFhclQeuM9KPcsdz4Fr29s6LxNoRNTgJiD5VZ/w1y4e3LICZXbH4EwswqvS3WnupE0dga0two5gfWhubxR1ZrerCXb4ynlfOWwAB8TnzK5CBZsLDLgmK9r3gPayKX1GfrGfchao5S9DumQRNKsVIYitVxFvowy/Nr5gx9g2yoUJdFeVCbPpw/jwvAqS+qQy5ZCDlCLx2AUmfkXTJvHA4hP0NwAvGCYPcTI/5DGfB4lxntH8q9eW6EiQrxEQB5rP4dXK9cbsAqQS0vJDuuGYGv5C26nncuEcoKrZv7nJVuCtvY8k32kk2lsqVNis1o1Q1eZkcEuC006RAt4hTCZf50OHNpAvrJbUcszIDNeRPp1wHGyntRT/EOdKLHKLV2NJWXvqXfzxxqSWsm9HVyiDQ5VdtpGJ5RbNMyQMMgq4L1ckfEiqNuAMsh9Bd1+NWhAlB0XX1y7j4ZnInkAqXC9pWAlZWELqIVUPAK+kE8I2AWS006RAtzk2QRlcJvfVrN7IBD+el3wBkrP5u5Ivo1fsh6DNKNzMDZKmJ1yuUcKDjshb503wWP4lcf6VsqgCZHtng9q5gvFeBwNuzdthoGhc32GBWKlYqRHncfF0Z/8EKX4eLHtOtDYWLDOkLsQ7cLonBmgaAZJfVGCERPvF27ECCHXyudH9gXsAuXAI2ic1+XdWUF8wc9q9c392KMg396qIQaSUqwBMpVAp7jF+1SSlcDkEOgZsQHfndt6qXS3UAUXMd19PN0DnQiy/8d6NNZHgeYVTIGXUrDTIo3eqjcBEoiMAB6ReLNUK1t9G24IgA4XgQUvwxUxU/FqC6aEg3V2I5vEyKaUDOy0aGJSABRI2o6pp+yv//Q7ZvzmIRHKmgWzXzKnFsFS/BFQg8GcCWoGfTBfOVMEnVntTFrzD9Z+Wmdgv6+GR+xTqMDNFXrSMlKPpTS1ABuxZTL9F3UravS7Ae84OyhEhbuarabqf9VSF9mkGVdFbLg8aOL8OzXp1V9dcvdwmFUUJ12fNDrzUGOYHcqsI0EGdly7HbFA5To6VC99BbslTYfrqkBv1bfPbts6DCC2/Or1s06aK9CG3hShiP/kRCU3AFCJwXpQVgQHWz2jhB8jb8EkdDrRocBB8BMCxXG36oM5J3d4GPiALT31OEOzpSzrf8XbbXaiP4GPnfLNWPloClz7/b1q3fpNshZWx+qmmhiwJlVHhnVcQFQbYF6oxyM/pglPZz+E0pcPVXoYWr25NtM4Eu+IHdYHr/pRfzJf/ytAMQP6rKstMUnbFf90yZQDLV3PkxFRs6XE6wH1SiCzKahyoXwKc2e5zRmQOuTPTU677jEUrGoQhQnaz79o31/2zbLC6VVK6yUeXyOy6v2auC4zu8E+s1cfD4qLEUZFpPeFDIs+iRdwwQykPbTcBGdR81T/6RFQLizppMlkTFoJryYoIVA12lBAM73jdfKZ9XtHtgUwyy3bIx08iXchsrfPqiESgqF40/RhAOVsMJVin5iBk0j7I0Vd4IFjsOCY8k0a566tfgZ+GR2/4d9zbi/OakcehRRDPJt2hVxbGnIxspRUiC5V7k2Z4uLG5n8Vh28YoHH1SyNmvbqlhK1RF4tUWvAydOj3F/wlu8DlVrXbBYPrBZ8YahfT8VBTkeuR28A0+wzJkjJ424AjWACMRazGsdfM99UNg5BAhXgLxYEU8BFPAASDBFIc9jyzMxo/suS9TprFlpczQUh/lU00cEvCFuOhx5SEPil7EeT4BuAgzoZbf0my3W8d4Zm/rKv5iNKK/uZqSpHfxcG8tUgAV5EWMRs3fWKHACHEi18HUyrMOA2S8/BofMezvsovIX+iaMrdhO9a9rMvaJ4UdGwCbPDI41kgYcL0zXTWh3jLav6cZrapb2a8HAatNxJUTgI+lOPn31+QYYLpfsRzQiQkmfk3PA4QW1dVPjcU1wv2Pxttk5Jx9CBlOq4XOMRrJeIZJtRv/5zfAAAAAAA=";
let faviconCount=0;const FAVICON_IMG=new Image();FAVICON_IMG.onload=()=>{try{updateFavicon(faviconCount)}catch(e){}};FAVICON_IMG.src=ICON_IMG;
const ATMOS_IMG="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAArwAAAK8CAYAAAANumxDAAEAAElEQVR42ux9d5wkV3nt+W519/TEnZ3NQZukXQWUV0JZiGRw4tnGcvZzzgEMBoPxs/xwxDbY2PjZBtsEgwFhskkSKOecw2q1q81xcuhQde/3/rixamYlsAkK39FvND2dZ7b61qlT5zsHEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgUAgEAgEAoFAIBAIBAKBQCAQCAQCgeD5B5I/gUAgEDzn13FK1nMCwJX7cHIdy59MIBAI4RUIBALBt2Ptra1atar+Iy9uNLaekDVWLq/X+vtVXXO7J+9yL9j0F10e6CHu78m4v6eWNZuNrFmrm4FGPRtQRH1QqkkZeghoMChThjOjGDAEBTCzMjDEMKyZVQFDOi+ogEZhtOrmGt1u3u22O7rVaqOVF0VrLtedQtdmmWiuVs9moNTcYE+zlaHZ1T2qu3+0293+SKtz3b3oXn+kmwPbNYBC/kkFAoEQXoFAIHj+QwGoj4yM9Gw9sdM8bV2jZ8OaZv/6kcbw8iXZyJL++uJmRotY8bDJu8Mw+SJTYFhpXgRWg7qo9eqCenSuG4XW9aKre3Ru6kVh6kabjAuV5ZqyXKuaZkVsCIYBYxjGAMY4GZcBZnKSrgIYYGaAEyGYEL4TMRQZrYhNplhzpkxGpBUpTcg0k9KKslyprJuprEPQs0R6AkpPNHqKqVpGs0rVpoCeqXbOE2PjfPTQXPfI4VkzemC6NbXzsGnv3JO3Hx8dbQPIZTMRCARCeAUCgeDZj57f+LHjlrzk1ObykUW8rFnXK2oZrx7swapFdbW0mdUWQVO/zrt9edEdyHMM5W0eylu1ZnuW6u05k3W7Gp22QafL6HQJ3VyhWyh0NCEvGLkmaA0UBigMowCgtSW4DFiiC2YwYGC/2DBABGZ2hJdgwCAme3tiZGAABAKDKd0NENn/EexzKUeMLSkm1AioKSDLGPWM0ZMx6jWgWVNo1BWaParobVKn2cOzfT2YbNbrE416bQZsZrrIDzEVBzuMsbk5Gp+ew6Edh7t7r7p3eu9NuyenISqxQCAQwisQCATfNmSXb9008LKL64trva0lS4awas2S+sq1S7KRgR69uNDdNbowG1WRrUJbLSpa6GvPFT1FS2etWWB2LsPsXIZWB2i1Ga2uQacAuoagmVAYgjYEDbBmkGFmA5CxRJQNM5gBzQCDYZhgGORFWmZLV9nyXUdm2RJYS4QduY3LuwFFpdc91rFbR4DZGXspMfhaLszMTI5I28c6fdgpxuQIOJgBsjK3gkGNGPWM0KwT+noI/T0G/fUCi3opH+6vF42m6jR79OhQPz01ONA8WBg1dngyP7p3rHvg4Ey+f3KG9+08pI586La94wBaEO+xQCAQwisQCATfMNTIyMjAD1/YM3z+WYMrtm7pWTXU312dab25RjixT9E61dXDRTsfzGeL3u4M1btzpFpzQLvFaLWAubZCKye0cqBTELoG6DLDQEEzwTBBg6GZwY5oGihoE8mqYUs5NQNskBBZgmEr6RpmGFjGazw9NQqGrJrruWCwMjhqyG5+raTusr8ejub6y+VdA4dryN0juV94/vjlXgnGEWF/P/++wQxyd86I0FCMZmbQX9MY7lUYHsow1J/rkV60RwZqc82e2gyUPpLVaYeq1Xe2Z8zux/bmu2/b09p747bDhx46jClHhAUCgUAIr0AgEFgsG/jQH29cduaJvNKgc8pgQ52xtEdvVrqzTM8WSzFLi7qzuq8zoxt5S6M1Q2jNKcy2GZ0uo10AXaPQNQqFIRQACmYUDGhDXBgGg0gbp8o6MmuYHBGEJbpkiSyztyY4ZdaxUnsbW1UWBG1MicQazzeNU2Ddb+ef09NTExguwutbpTYhyEiIsVNorZDryK1XghNW68ly+Jl5HmHm5HZPsuPORoW3RWx5sAEAY0AM1InRyIDeOmGwobG4abBksMZDA1m+qGkmF/fygZ5G7XCrMIc7MI+i1vPIwaOdXVfeNH34s0+OjwGYlW1dIBAI4RUIBM/7de2Vp6/o+97vXrJk7cpsw5bj+k46boSO4yLfnHX1lnperCymWyPFjOnpTDDmpgxmZwzmOkCrC7R1hq4GugZcGKBgQm7gbQakjVVVC0dmNduhMe0JrLMjWIXWDpV5whpJsLFEF15xdcquU189QfV+XEtZy/cP6ilSRdcu614ljoSXHLuEZ6lgooT2uuG2Y/xBE8dCtFX4OTjYKyN55kC6OZWWiRZ+AUreZ7gP2Zdw7JsNoNigDoOBHlhFuM9gSS8Xy4fqraEBGu/v1Xt7m7R7eg6PHZ41j+yf5Z0PH67t+ddrdo4D6MrHQiAQwisQCATPZdR+7BVLlv/Qd61af8ppfRsGmvr4flU7bRC8iVqdNflUd6mZ5HpnIsfceI6ZWcZsC2jlhHZB3NWgnK2/VjvF1vpsYW0JxqmzzDDGEVzrq7WXQTDGRLJryqquJb4Ew16ppeCZ9cqutx5YLywFdZadHcErrV79jaG6KvzsaTFDlSwMZRWWALZ0lJlhyNkMbFxDmSi7Z/Vk3LPdQLiD8ssJUcV8ouvvm+50gopcJuagSJbLhDtIz/Zv6/64iogUMZrKYLBWYMVQhmWLSK8Y0LPLF/eM9TZpT7MfD1M9e+iRvbzzS49N7f7wfe19mJycRCKCCwQCIbwCgUDwbEPzg1dsXb7pDKxb3MNnrFrS2NpXK06iVnc9TfMiPZY3i4k8m5swmJlizMxqtLuEdkHoGCBnQq6B3A2RaafOFobBrFA4gmsMoGEV2lS9ZU90E0uCvU+0KQQProlDZKnKy4G8RW9vOjTGnJBdRAVXI6q0no5GVddT5MR/G2wHCCqsNzQwAV70LdkRSgTaP7el0sESwTbfAc5CYY4hDUfeGwbgrFGDVCTFPiKtKjFT6ocgBDOFf+NgtnkS5Ak0GSeh16DRVycMNw2W9mqsW5Z1Vi7NplYsrh3t6WkeGJvT22eMvmv/VO2Bf/3C1L479u0bhfiBBQIhvAKBQPAdROPvrzhx6fGrGiefdmr/6QO9xTm1gk9qdnglT3WW8Hje0xk3mBvLMTcNzLWBuRxoa7IxX2yHySyptQpsoQkFM7TPsmUukV+v1IYIMGPc9Z6kxvvF7FsOP2uOw2FRlS2TWR8pFgivN7V6Ypzwv6DQ+tP+gVEimGEJKBPklDA6AulvJzckR5RYFUoklQFSwToRCTRVriPLPw3DJPYGwHJSAwOiZIgN5fuAygN1FPKDyzun8CsTg1iFZ6NkL0b+d4T9R2P/5GzfQQMai5uMVcOENcMaG5bVO4sWZUf6+mo7UWs8eWiieODBvVMPPLQf2z5w4/6jQoAFAiG8AoFA8C3F5a9euexXfmzNqRs3107uy/jMkZ7s1Fq7u4UnOktovEB7NMfcqMH0DKPVZrRzQtsQewW3KIgKBnJtyWfuyKxXbz3x9R5cexkoONoMtLHkyRhOvLccLAkG9rGWX3FQUa11QQXi5j288M+RkNDg2XWkGBSH0tiUOG0izfpvC3llqaLOomRRSNXiaILwlymoyt5eAABsInFm9/5UomJbEup+h4VKjYPx12m0KV/nBe8cSHfQdSntTo7/p+T1iOJLpQYKoqh4Mytmw1DGUE0xBmsGawYMNi6vY+Xiwhy3rH603qjv6oLvmejW77z98fa2f7jm6CP7p6dH5VMpEAjhFQgEgv8Rvve0dYtf/39Wrx0ZKM5Yt7z33MF6fo6azbeoqXwRT3TrxVGN1rjB7HSBdpcwlxPamtAtLJntajtc1jWA1uzybhmFV22dcqudTcH+7GwIRkHD+3MNtCeiiRdXp4UPyTCZcaQzEN5w+j96eAMhRnngjNOhM1QHz6JqnMaBlRy2ZddCCSEujOd7DTjQYYqxZGnigosVMyV/baJIU+LDTV65lNYQ0iLI/Y6OnNP8YTZ2z09enQ0HEXDqcOXdO6U6EN55O7VykQZ5Uh6up5J/mBlgzVxnQ4t6GEt6GccNGbNhWX1u2aAZXzTQ2DbewT0Hu+aOu3b3PPCuLz22F8CcfGoFAiG8AoFA8Eyo/elbz1x80RmNU7dsGbikSe2L+40+sTHTXmpG8z6MFWiPFpidYbTaLj2hsMS2qy2xzY314Xa1VWPzQHAZhVGW4DqrgjFAYYz13wKO3HrrAUM7VdaYqMLaaLBIcpH4eC0viykHzDw/OswPowU1FPFyqsgmPt55ZDCophzjwFKC6QbZqEJ8U6WVExLo7RDG/0KeMZqQoptk9C5ATpnmWSVSLy4zWV8whZKKhHwmPuPKnocNyrL0Mcj6vB3YAow3KL2V9GCicp5w0rsR3qtxfwuCQcaMwUxj7RCwalDz8YuziSWLsr39/bV79s3QbXfub9/9mQfU9gd37x6Xj7NAIIRXIBAIPNSH3nn+pgsuW7y1qfKXLOsrTqrNdE7JJrorMNqGOdJBa9KgNcdodQntnNDRjG4BdLRCVzNyGxeGwvjBM1e/69Tbwjh115NZk9oUEEiwJ5124t+WQ7AbVDNuQCtm6Ub1tmRP8CQ1GTAzYRCMAvM0ziMwj/AShXY0BMIcSWTVklCOGUuV4UQdDbQ3UV49MUyfs+TrtW+cyP2uC6iw8WeaT6JLObzsfL7l9+HJeXgGH+pgkqyz5HVM+huE9+RVWi63wSGqvf4tquTegdy6FyWav/crE+fw3l00GkDM1CSDxfUcWxYTNi6lfN2ynj1ZTT3aZrr+7j3m5t/97JOPAhDyKxAI4RUIBC9ANK798uXrlg7qC9avVuc0OnMX16dnT1Tjs/043EYx1kV7ukCnA3RyQqdgtDUhz+GIrld1GV1tldvcsCO61q7gSa9XbLXxQ2iAdgkCnKQqWMLpWs+YLYklhKgxS14pIcTRTsAcbQnGEdrgvXU8ybeJGe9tRTrYllgTuEyxfBKCX5rTtAR/H1Mloc6WQIFcmjCcVqbJUUEmotLzlBMW5lsU3LHKPHJLKeGe9zzzdy/BH1whuKW/gf8LlOLR4vtZSNEtvWJKqqvvhBcmt36oLoq9XL4fR9ZM9qCIa2xopIexpl9j84jqrh3B4eHe+kMHW/ndu2a71/7lVa37xPcrEAjhFQgEz2O883fO7z37suPWvOj0vnOaZF7V7HYvyqamjlOHxps4OoN8rIvuLKPTBboFo6OBTsHINdmfC6Cr7cBZV/vLhJytwlt4f25IXrA2Bt9kplm5ATRvFUgsCiaS02hdKKci+BQFY6hEdE3yfJGEufzckHbAISEhcS1Y+0PFqgBEpRcoq7pUIZepBSLQR3aFEcSOdFJJnSWihT28idqa7gqYFybI/vckKtcUmwUGzqIKXC7EIKLgV44kskyuOSSTzW9uK7//Y91KTuWNv/vXRZD9/bg8BKeo7AX2z28ZtQr/DIqZ+khj3QBjw3Bhjl+qjowswr1tU7/htn2tOz6zvXbfnY/tH3uaX0kgEAjhFQgEzxE0b/3ia7es3dJ7/nBv41W9pnsqHZlco45O9uPgBIrRDrpzBt2c0C4Y3cIOnHW1Jb2FNs6yQOh424JmdDU5r66zLjh/buGSFeLwmXJpCm7AzKu1jqh6L673yqbkNSiwJiq37FRfdi1qkZSilJlruJKgAH86PjmdnzI/b6cAzyOZqXWBQr3wsQkfE7n7JYNkab7tMQljtC0gqMrxPL+3K3BJBeaK4knz1Wb/vpJhs/RylfCmZHheDrF7RPqnK++25um/YFbunykaIkLsGpXfS+w6Ti0aPvmiTIg9EVap9xf+AMD/4xEZBhQz+jODNU2NE5cYvXkZHextNh6bM7Xr7zlornnbl3Y8ArE9CARCeAUCwXMK6qYv/sDG1Wv6XrZqeeNS1crPq81MrVeHJxo4MIVirIvObIFuTpbIFs6DWzDyHOhoIA9WBUKu2f5sHMnVQKHhms/YKbtJ2oJTdI0vjfBVvhyjxKJ9IS188OkLjvCVBsloXiyYSSLETMkLmwx3pfYDKg+ghRKypGEtEE9Hbg3Kmbup8hjTGqokTwVS7rlXGjnmH0NeBYY3PVRtC6lpAo5IR/IZhtP8a7ksYDZRUV2YZKuSvzjN8q1mS0Ti7//+JrntmXZT7tmZwt/aO3uTuN+qqPz17SCtsTkQZXL2EUXJ7enThn8I+4ceUgZr+gqcOEzFxiXq0EBf/b4jXVz96Fzja2/79GPbAbRlGREIhPAKBIJn4ZrxmX95xaozXrzqzOUjPZc0dPs1ampqizoyUcOBSeRHW8jnGHmubOlDwdGeUDCKgtDRxiq3juCG4TO2PxcufSEMo+l0GC1m5lrSa1MFfOUvJzYFb1kwHAmPceKfv52AEDnmq30tW1HR6uBprUt4qA6EcbW5oUTFYj1v6frKkBowv+0MWDinltm4l/OEFyAygbymBDsKml67LDeepeQ8WiAIqaXB/wYmvAMKBwTzbRNxwK98ObkHxceWH0fB42sw3/6BBVIq4oEByhaShYhr8lzHsns8LfFF9AKr8LPT8olLpDelx8bZHgZVgY19jE2LubNhuLFzZFF2y8G2uvGqg93b//Gru54E0JXlRSAQwisQCL6DeN3PrB/+7Te89LThRc1XLWrqV2F8bHN2cHwIh8epONpCd7ZAt0vIC2VJq1bOssDIC6Djvltya0lw4WwKnuRagmscyVUoNCN39gNtlMvPZavqusSEMIRmYlYuuxgy44ioZpWkINjfx6SXmZN4MU/2Ipk1SVYtL0RO/Snu6qAVLxC/xQkBTdTipyNf8wfQEPy78fk5IbxkY8E4TTpw6rR/X7CkLU15CCQSqNQVJ6+eJpIlVyzkT07syUGljV5emveHTNVmg8TLy7wg2T3m32uBPRsdI3liIQId1PqSh7fsCSZOia392d+mKAq9iHFwDFZgBmXMWFQrsL5X40XLMLtpaXMX9dAdR3Tt03/+5cP33rV/fI+sOAKBEF6BQPBtwkuA2t/c8JNb1q1b9LL+HrysNjt3njpydJU6NEo8OoN8qkCny+h0jSWyBaHQcMTWDqDF4TODrrG3F5ptZq6xBNZHisW0BQ5NaNrl6moXB2YM2Rxd9oSXA3nVJrUrONJqGKzIfvdFD74RjRKlNTLX4J1llLNkeR6JS0lNrNldkERh4SE0epoYsPTxx1J8S+SOYwRZqmTOsyzgWKUOVTKZ+HpLFg0KBwqR8C70HBTfYKkNOZkOYyodBJR/t6gqc2KDKP9u81VbGxX8zMN7T0ee+Wl2lJSouwvtRBVR2CKUvxdRfE/2Z2aA6qyxvK6xecjg5GVqdOXS+oM5zFeenDJf/cWPdR8FDs3KSiQQCOEVCATfAnzkr1+y9FWvPeOSZn/Pq5rF3CtobHSTOnyYcGAcZqKDvO0TFmy6grUqOG+utn7dvGB0nHqba5eba9haE9z1PhO3cJeLQG6p7M91Q2jacIwXg7UnMOzz+SG1QFidzxQhjsxGhJkkxMukebmIXlRTsSCEVIMFh7RiwpYX9Z7JchojyJ6eeD3T6XdO/sfpdFZCwBcm56lSzQvuDsqvHZ+jRL4RUynsAQaF7raFHr/QLofDv0eMfFvo99RsXGPa1+PpjTz7mQhvORmjkiSRktjwAJvwm6q7qYxeJcE2zRdW9g3/HmQtEfYGm6/BTD3QWNvU2Ly44C1L1FPLhtVNh2ezL334sambP3H3+G5ZmQQCIbwCgeB/DnX/Tb+6edXaZa9avAivxdT42bUj+wew/yBwdBpFS6PoAN2uK4LILWnt5J7oxgixwg+mGUKhOUSI5ezsCE69zdnV+aaqrvfmmui/NcYqs4Z9ha/PyOWQxOBbz3z8V4gS88SWy0Q1HTozxpXfUkVtrCqzjjwZ9yS0gKL79cAkp8yP6dVNSHaVsC2kGofEgTR5IKQTePLpqRuXbBImqJAotbOVyW+lRGJBsq7meZIplFBESjjvscl7RHr/5JvBsSLQnn43lhLf+TcqJPp+IOA2kSJL/tbJ1pL4ommBtN9wOEUmIb+VquNEgSZS3gfMICJjmJlBQ0pjfV8XZyw10xtGsnuLeuOLtx3Bl//wC089AiCX5UogEMIrEAi+AVz7/pcMH3/epWcsXzXy2lo++1Ia23uCOry7iYNHwFNtmC4j7wLdnNHNgTxndHJGN2fXgubJLqOrlbU2BFXXFkQEQutLIVy8WMzNtdfZTF0EImtMkroQ2tHKmbnGoER0DTjJ0k0TDtIq4DKJ1Qsom/MayfwQ1gI2gGPlvcb0BJpHBOcVN1DZ31t9vmMR3oXIY2qRtYkKaiEaCFQKidNrTZV8B2uHKd+PfaJDHO4rPazkZYhvKtxWJfOIRD8NpuDwux0ro9cO81Vb5uLfu3yQ4HOLU5IeCjko8WyHpzKV3WZsfbP+7fm70+q/EVG1+a1MfpU/gGIGQzEzUGNDaxpdnLxYd09eqnYO9tb/62BO//VPj+G+6+/fNSErmEAghFcgEDwNrvqXH1t99ivPe0Vff/3ynmL8HHXoqZU48BRwZBTcKmAKQpFbQtvtAnkOtHO2VoXcElpPeLvaqrndAsGbW7gc3cLESl9Pco1LXzBO7S0ccfUWBmYKtcA6tJ7FTF1OCiKMUwSNC6MtEd6SNzSxPPisWF9KQeUiiHhivqzcLUy0yoTm6chqqtSm1CxUFTNHukblpjX+OhZwnkdnqXJNQtwXWPxLAWVJ+kFaKDGvaY05nOY3SYptOvxGpBB6lX3MWjAy+NY5VVaCk5xcw8Ypv/FvYRaoGS55e72lxb1sDI6o2FO4QnixgEc6iVaj1JrMZevCMx2QVIfg0qgza3fg8mGItaewYYJiQ8OqwCmDBU5bRgdWDKs7Jqj+hU882r3hI3ft3w4fICIQCITwCgQC4PFb/mTNqk3HfX9fEz+ByafOzQ4+3sS+XeDJaXAX0AVDF5bY5l7RLRhdV/trfbvGDaM5sqvTtAUKBRHaf3fEtPBDZsG6QC6BIbEeBIJcjhjztgUDDvm4DBtFhkQBrpJdT4RTz2pQf4EFfbkxsSHWzprAdJ4+ymoh0jsvBeEYnlLNHAae0mrdcjFDmYYHaktJxXEgu1xylMZhsTJZWwhVSwNXVOD0D8YoJymUUtp44V2N/7dKG+QYMUQ3JdZeueUKeSVfGU3H3r1xxVQ9z+LAZY/xggOGKJduKGDeAQNXiLov7vCqbmqR8f5f5S6HgxMyCw7H+T8fOdV3AJo29OY4Y5lubxppPJ5n6gv3TjY+/5bPb78L9vhRIBAI4RUIXnj4yhtP7z/18p88e+TEVa+uc/sVNLrrVHXg8T4c2AOemQPnBJ0Tcm2QF4yiYOR5jBFr5wbd3PpzO9re3nWpCnkB5MY4khsrf23Kgie0ppSda0DBy2sQya3mNE0BpZixSHo5DC2Z0JgW1V+vQnKaJZvU1fqUBp43TFXOxq0mHZhjEcOvQ8071v3nkd/0NRegnilnSonwQqt6SrgqbyzEpdECLlROSyaSl2dG5QKCYu712nkdFkEGVVjIouxJrEnV8+RFzbwSjTLhNq4QwjzDcBpjYe9w+H05bivVf5v0b5ISa0oOGEz4e5b/ydJhxpLqTpUdMBEUp9uNt1XEuDNyA29Eygcoo8aaVtcLnDJU6Bctz3YNDTauPDRXfOq1V+qHgQNzsvIJBEJ4BYIXBK78nfNHXvnbP31p76L+y+v5zMV0ZPs6OrgNOHIQPJuDc6DQ0bqQF0CR+zY0oFuYUBzhvbodbRvPcm1ifq52RNd5cgtDUcVlhtYcbA0msTgYFxumfUWviW1o3rtrCQWVG9JCFFklW5dTxZFKKmkgyAupjceo0GVy7V2BuMU63fLp6XIKQvVU9ddXb8BPS6CRzKZxSW2OzIucSmrzdWOmbHgCUiXKmL7LsoMX4SAh+ozjbVVbBioVyD5CrBwM4d5TchCTKtccnicWVgTqnwyylQ4O0uvCn4Tm+X2Tf5lAtpnm/9uXdou8sCebKXDR0nMb97ullgvlUy2AUsPesQ6Q/ONL2xZcqQXFHON4OzETUcaMxSrHloEcpy2hnauG69ftaatP/P6dE7ft3j0pNcYCgRBegeD5iQc+8r2L1577vd/dv2zRj9RaRy9Vhx9ZjP1PAOMT4HYXJlcoCkKeG2tfyC3BLUJurnGlETZxoePIbYgc0ybW/fo8XW3V2yKJE/OWBuvJZWjmQFit4huVW2MYxhNKZ4GwTWixXIIDCSZocKwFZq4Q3lglTMmpb69acuU0+zEjwvwZ9rRml45FSlN7QUJAORJSlTxHwirxtBUKZJMOyrIpgZ5m5aZjvMegHkYqhWO9Oi9A6vyb50obRUkVR7U9jkqJEBwILQUSzDz/4CMQ1zRHgZGoyDFzN7xhsmcIYnkFH8OCQYBaWOEPMWq8UKQa5m0v3q5gqKL6OgKcbhmc1BGnf6MqwYUtg05Irv9LVr2/7v8Edr87DZDGCX05ti7j0RXD9WvHVe3f3/LFyet3jI9PysooEMIrEAieF9j+oV9dvvql572q1tv8iWxuz8Xq0GMD2P8keGoS6BpoR2rzrs3NLQogz7XN0HVFEXlhCWzXJS/k2iYtFNrm6NrL0ZtbGIPCqDB0ph2Z1T5yzBHgUPVrovfWK7yMaHUISquJFgUDfz/n4Q2Daxy8vZEsuZYxU679XYjUphP95hgZuJ6QGMRxL59HS6n8qWJagSd+3lqABawLSUsE4Gtpk6G6JOU28YE6/yhViW1qdygnLxBxSo0C8aLApylNwg3fucp2PVGk+YQXXCG6lUg3Jp97XM28pUoDHpX+Hfy/mVmIgCdea9c0Ef8d3S/Hxnu1eUFaH9rkFjrYqW4jlTuZivVkvhfcbh9m3hgcJf92CP9GzAuQ36rVIaTOecMOzSPLTMTMQC8b2tzfwZnL6PDxK7KbDxeNT31mt/7aR27cfUBWSoEQXoFA8JzEU//+g6uWf9cPvrLe6Pt5NX3wbHXg3kEceAyYmobpAtrZFqyaayzBza0XtzDs7AuIA2jue67h7AvViDFLfnX4oqjqhmxdHzfG0F6dNYgpDMbYgge28/ZB7fXKnffqUprD64hMQo78fZEqkKj4QhckMeXLVUJc9XBGYZGCmyB0B1TCECwZTk9hp8NQFEhLfKIyBSvLp17NtX8nhbTlwtFwl0oQI3gTAuuYFYGS9oTyy5ZFUgr2glTVjRaFSlGHOxVf/vvFWLH0+VAZvvNqrykNqFVa3JxdwgDl+LNE7fXvK820MCUFmqPaXLmutA1U/wUSb291TG2h5rnydcr9HqZkn4j3xTOo9BVbQ+K3JhXNKJS0XxDSAy4CgbgXmjb1dbF1JU9uWNpzzyTVPvve+8c+88V7J3bJyikQwisQCJ4TOHz961cNnnzO9zR6Gj+KqX3nq4OPDOLA4+CpSXCXYQog71pVt8iBvDCWzHqfbm4V3MIVRvjLubG3a0PI2cWLMYWaX29lML4ZTdtMJO/bNamtgbmcvGDiqWrD0ZMbhtKSU+DaXdClYbSo9gZi7KigJ0kEG2d2bNVu/jLIxyhVSE/VVy0BVr01QcEscVEqe30jL4mKLxIdN9HoXHYuHFF11luU87DicJN37lIgbMpKfaV0AUrbwRyJtTw5eZ8G87TQULZh5mcFp37fEl0PpNX/SKVhOOLqQJqJCRuGoiLPsV44xMgByUGOsj5rrwxz+tdMI88WyGH2v6n/pfy2t5B9ulSpF6vruHw8EF7H+DY1ThMmvP1i3mHGggc7C/p8kw1M8QKWB2W3DxX9vuwPhnrBtKm/jbOWcmvj0sYtbZV98CP3tr7y4QcOHZaVVCCEVyAQPCvx5Gd/e8WKc895VbPZ+N80d/hidejBHhx4HJiaZtM14BxU5I7YOiU398kL2g6n2SE0W+sbyK4hS3hdhFihHaF1qQpF0oIW1FuftJCquhwTGIxTgRmWNKVlEOyH1WzQvm08C/5MxJrfQGztc6BEeuLwFHMcE3u6VIVjKWopISqTkGoA1fyBNSJPTNMcVcSBt4rvNp3GJ46GAsBGk4UhKEpzcymQXWaGUkmGrMKCllyvflprA5cJlyfVC5KrqIQyokrMicpOisrqekI4Q1IGe23akXD3+4Z/YxgYl+ObVi4H9db4nOT472eqKrPzBPurDUfztT+I8n+buM2U0y9i853b/ogX9PjazOFImanSLufVaUvH4301m5Qrh7i7tMmt/Nf/eghwJMH2LIJ9jCKV+H3tOwHZrayHXaTZEj25aaR2w3iXPvaJHcXVn7jv4BFZWQVCeAUCwbMCB/7fTy0f+t6X/WDP0MBPYnr/1uzQI304tA08PQ3kGqYATM4ouj5WzLWjFRz8uXb4zNkatAnWBZ+lqw05YmtQGK/q+qEzSzg9qU2jxmJbmosYczYEbRByck2Sf2sSj208jW2cMukeg+iVTO0OnnD5ogbjSI8vNSD+eip/51cvlIatgmqbqK6IXsqQserVNK4QYfiJfraKKwhQCspP+pPtMyPHjL0Cm/p4Y/ZrmuEaazCSKgSvo4ZfjcLjLfXPCFBO8FNOBfavXUX4tzVxeJCd59b+mhl7D4UVFSnRi2N6ROqt5sCgVUIUE3WXI/Fkd6AUlF7jVVM30BhINRKinETVpb+LidtFusszybSgCRuYz1v2f8bqXziJMUtyyBY6iDJ++zKV2mLyI2km+HxT/zWzccTbHDPabqGDNf+bKefrdXza/jsj1hjbjxChSZqOa+Q4Y3ExuXE4u368yD76p9dNXfXI1NSYrLQCIbwCgeA7gqmP/PjS2kXf9araUN/PZrP7z1eHHhngg9uB2Wmga2ByZqMN6a7LznU+3dxVAIeCiNwPnXGIG/Pe3LzwKQvsSK5LXPAFEY78WI8uO1XX7qwLZ1XQbCxBckTXpy94ZdZ49Q1USVawp35NKB9ISycc4TVR7Y1kxsS82ERNY8a84oeFiUI1sYHLqyKRUyMrE/Wlui3EobOKeks+KCyZzi9VyxK7EgOFciKDqzBmAkO7N6lAbJApICODugIaSqNZB3obGZp1Qm+D0GwoNGoKPTVCTREypaAogwJxZvlc8I8kY2r2L6YUMgXKFEAgBUVUsEGr0GjlBVq5Qatr0O4y2rlBp8todw1auUJXKxSc2QOeQPnjgQMTgY0JyiaCMuu2E+dXTpV8TrzAJiW4HJvW0oOjNA4tDrzF4pGqbSVYLTj6kxf2frttNpn6Y57v6a36eUNyg/M6m9RlzOXSkOo2GLdhU/q8JP0XC5ZUhJpi93cnEGx0b8njy15hb5Km9Y0cZyzSo2sGa18+ousf+YUvzdwEjE7LyisQwisQCL4tePQdrxnc+EPf+/LaosGfpu7oK9TRh4dwYBt4agqcG0YO0jlDa40i50ByS/aFPElbCNYF4wojrLKrNaHra34ZSaSY995SkqNriacfQDMubsySWxsXFgskXAKDz9xNIqywQLqCV3RTkuOVMTZUIhaB9HpdkW0FbSBUQIU4pMpuJBfMBKWixxPgUtpBafjLP5+KE/qESIApGUJTFP22itLTzj5RwL5XVXpnlpIpY6l/XTH6GsBAD9DXAww0GH2NDD01mKwJU6+rolGjnEnNtTqqNdXC7Exu5to5z2jwhGEaM1pNaM4mFKlpw9Rmk3UMG6N1F1oDyp0HJ1ZUz4C6olqtltVVZvrrdTXYqGFRT60YVkaP9NbMYLOBwWaTB5oN6uvpVb1QRV/RyXs6bVLtllKdjqHZOYPJOYPJdoaZNmE2B3KtUCALgQohT5jJKbiO/BpLhI1BOCBijsOOkcxGSwwxwxCHyDqzQPJDSmiDLzmxm/iiYs3GEulU/U23HC5n6qJyAFc9h2DcgYWJx0YLhT6UdsfpNmuV3nJ+MvsIknlxZvNTHjLf4JYSYufzjQV6RH0w2NjTxenDvG/lcOOqne36R17/5R03A2jLSiwQwisQCL5ln8u5J/7tgp7h3l/h7tQPZOOPDWH/wzBTE6CuBgqGzhlF19iBtIJRFAZ5TshdWUShrZXBKrnsqn+NvV4jKL2FixnLDcOwsrYG55M0xu74C45JCT4+zCTDaMGrG4hJtC8Ypwj7ICXjdtZsVLl0ICW7iGQnntamUlpCbL/icNqZF1jWqnFgCtXK3vJZ/aQgNyHPPgMVcerKZyYkCQsESiS4+UTXEz1CHK3KmNHINPrrwEDdYLiXsKgvw8AAod5D6HS5OzFnZqYNj7W65sjEjDlwYLxz5NBUfuToVHHk6HTn8P4pc3RWYxzANIBZAHMAWgA6wNfZe/H0UACa7qsfwGAvMLh6KFu8YaRn+ZrFatXKpT1DSxc3RhYPqpUjTaxe1MPLBurZUE+d+w0XPdNzhsYnM4xOMUZnCJOdGtpaITfKNkU7P7JhW6vBbuiRQ6ydH1xEkrMc1dBQWAKrJAfrDKItwldEMydqLimb3Uso22SSY6NqfXE4UAukPSW+qJDT+ByUHNiYedQYALIF/vRcIdTJ9qvisB0Rh5i5hawQmfMxK3+ASCpu53a7ZWbQIGmc0Jvj7KW0e+VI8z/vn6GPvem/dt5d4f4CgRBegUDwP8Po9k+eOjQy/LMqP/paHLl/gzr6KHjqMNDpArmB6TKK3FjC6yp//VCaJ7+5dokMhkNRRBxKM8Gvm2tCodnZFqwSm7OdlNdBwU0IsLM6MDO0U8psyoIjtiAYYwIJZqZ5aq0xJpADw/F0s40fMyGLNwyqeW+j9/w66S8MqhHm5b5WB8TiqWZyp5exQClDOa82pBowBd9suK9SaYhqYISgVGWLRgvlFLqMDOpg9GUGwz3A0n6DkSFCvaFQsGqbejbeMti/+3BxcPeRuf27xzp7Dkzz3n3j3f0Hpjr7AIw6QtsFkMOGYzxbUHNfTQD9a+r1pcetrq9aMsAbN4xkm7esaKxdu7SxbOmAWdkgLFes+vOcesamDQ5NZRidJkx1FFomQ+HOKPjK3rB9JX5wq566ZImErNozClwixex9v1w+Q8CuYjqNRfPbY/T4UmnQLfULp9tXsExwdZtDsl3Op7JIyPSxiy4W2GsnQ3npSQ1KWuSoku1LoRwjIcVu2I3CKQYbMzdEml401NXnrGk8PjjU+I/bjtKVf/iFHdu/SQdQAoEQXoHghYp9d/3tuhWbT78c+dT/psOPnq7GHwYm9oG7baCrwbmGyY2NGcu1jRkL9gUTSW7hyay1LnQLm5NrFV0DrYHC2BzdQiOQXVsHzMHSwC6pIVoaUrXWq7xezbU2BrjLPlfXpHFPniA7UuCJMJJIKVPawafkwtoVfC5t8EL6HbkpK3Dz5clIqrOEJYY4J1JJMFl8DNL7UZp9mtocuBIPBZ8WhowZPWQwWCcs7TVY2m8w0AB6+lW3CzVzZKJ9cM9kd++uWXpi11G+/+5t04+MF8U+AJNOrS2eJ5u38sowgOFXbxhae/KG+gkrh/j0DUtwyqpFteN6iJe0u9xstbP6kSng4GyG8TmFlslYM1Gon+ZoFTBeqWXjUj6i/cEegEW/b1o7rQORnV9uQSgfrDkOHIbV7FZoEjWXkoa2xL/MCwxFek45v7fjGKSYEoU3JcWV+3lrCHEpuszeFOuQq9m+ytlxKCXIRO6wEFAMWpbl2Lq06G5d17y36On56AcemPvUx+/av0dWbIEQXoFA8A1h27t/cmj9j//Y99Qa2a9j7MkL1aF7Mh7fDXTblrkWBTg30LmBjRozyH0Kg8vW7ebGkVzXnqatuqsd8c0dsS20VXgLP5DmY8eYkRurompD0aLgSIZvPQuKr9tTa3c/cKz69WTZIKpsXizzvkxOyiM4qQg2wVcb48bSStlY2xrkqHnkodQmxv4UriPWjoR6X0EwLDhfY7bAahhIrbKEXqnQt+aUW+8AVWAYbhBRX81gedNg9QBj6TBAGefjs92Jo121bfe4vveOJ1o779gzu2uyiwcB7IG1H7xQsaIJbH7xyuaml5zUXLtptTpjeZ/ZumKwtgKggYlpwoEJwt6pDJOdGlpGsSYFtsc5ifrLId3BOA+5HazkZHvk8nZYir1LCi0Qt3FiwFBsa/M+Y4RtMdp1fOau37OapAXPx5lVaXBpOC6NecOxa42rpDeWoiQRcu6sApP1JMOkZx5iaxsxoFQSeZdu9wxmZGjA0PpmFxeuRWfLqp7rxqj3Pf/rXx67FvZsg0AghFcgEBwbVwDqzds++eL6skW/rmZ3f192+N7FfPgJoDNrWWuhwYWNGtOFtS8UubFEt+tixnKbylA4y0K3gMvP9STXqbguX7dgdr5dR3T9YJqLHWN2VcCJhcFGjRnnybXP5ZUxzRzKHmJBAAXyAVIuN9cPJCVqWaX1yl8uDxIlDV7Bz2vCDtk4Zuu9iLaNi6I9wXsW0+l5X9eaqFp+vkwlii2VShviaWM/z+bKcpGRQgOMkZ4Cq4YMVg4x6hkXHVajB6bx5IN7248+dKh9/7Yj+r49E+0nYG0JuXwCjonBETSOO3tDbesZq9XZ523s37hqidkyUNfHFUVtYP84YfdYDYdnFWZNnQsm2+QHAhsmDYbRHFVe45r9nCocDsoS8mtcigIbjgqyV3nT+mpKIvCA8sEcsGByQ2lAjWnBXS4nNy/UCLiQWpwqwqFHjubbLUDGkW1GYkmfl/Dgb1LkM4QpDLgRKQYIvSjoxIEcF63NDq4c6f3MAxPm337j0+LvFQjhFQgEx8D4bX+3cfCkF/80ukf+Nx28daM68qDimXFLdLUBFwZcMEwykFbkNlmh6BqXqetix7RxDWrkhtPIkVzXhuaTGBy5tVm7zrqggcIlLrCPIEsSFXwWq3aZoSakNKSeyXgqt5zEEG0MnEyfpztwrjw+FlaVo8XSyfp0Rx84RFB6OSGuQfYqR4FxEg/meXGwJHDc8atqRqql4IosGehTGkt7GasWGQz3aa718OShCX1w25Fi27ZRc/NX75+97WhRbAdwRAjufxsZgKHlwNrvO2fRuaeszl56zrr6SUv7eX27YxaPT9VqO8cUDs7UMZUr5MiY4bZtw+TTRkzIhnZpIKEYhcNtnFRVR7KbJESAk5xgH50Xt+1yPfKCJdH2MWmuGJLCDVqYzKZpIlUYju15Pl5toVzl+NmJsXvkmXopp5cC6SWvAnOaLEJQrHiRyun0oS6fu7b+6MBA7/s+uqP78ffeuPuAbK4CIbwCgQAAcPSLvzU0fP5P/i+o4udx9P6LskO31HlsF9DNg5nWkl2yJFcDurBJDLlXd7W7HNrSnG2hMCiYXMwYO+U2ktzUwuC9uYWLeNVAkqtLIZbMGH+q18TUhqCUIWSukq8JNnanqimNHKOg8KY7YE5KKBjzGYIxPo6pHANVGspBzF1NF7Po73VuRGUJMSn72sqnK3gPL1uCG07zJtFZvtA2Y6C/prGs12DNIsbwoCo6hZ7YN6d3PHage+PVD83c9uCR7uMAnoRNSRB889EDYPXLVjdO/b5zhs7etLz2qk0jdHwGjBya4NpTRzPsnaphqsg4B5Gvu7YqrnFnKygkQHibTojV819JsYk/qtLghPza7SZYI1xRBBLfrz7GLpa9vBpaAdNYM+vDNenRIaqqMLua51gljaSAperT9akT5IbzKOQis/WEqMrnxvXDlT4DFD3tBMVMhAxMK62/t3PGquaXZ7La+37gIzuug9gcBEJ4BYIXLu7aivrpn7jywmxk/S/y3L7XZAduGuIjD4Lbs0zWWAvkDOMJrgaMS17QmtHNtVV3C0ahDbqFLYrIC0bHE1xtiWxhGFor5K4tK1gamKF1zNIt0lO9LqEB7Hy7JjaheT9vLI5IBn2Smt8wBY+ogpVzdhFU3lTV9btaQjItv8DwTjp5zsljglhGKKm2nkoo8pYFCkNqyjJfq+hSzN71vkffQlYjoEkay3sN1i026G9ykWfq4K5JuuvOHXO33nWwfc+Du2cfAXAIz67EhBfKvmvtRWsGT734BHXRxSf1XrBihM7q0Wbo4CiynUczHJytY0bXOPeFKcxkDwIjedWaw4Cl5tj8Z1wSSdoS6A/g7OfAJD70SJJje1tsvUtLL8L2HcraKEl3sAdo2v12HJ4wLVVhMCt39iH5nCQtKiVtmCM5Ln0Ig48nHaKL91JKJRF65GqzfdSedf8SCHUwbezt4sKVOLB+ac+n7j9Y/NPrr977kGyeAiG8AsELDLM3vWN148Rzf5VU/nPZkQfX4sBtMDOHmIqC/KQZFyZ6dTUn2bocWtGsbcFe19VA16nAHcMw3rsbsnWtF7cwrjUt1AZ7wut26O52byOITWrJJLwjxMyRGKTxTrEKNsZDJUm24b5B2XWKmLcgmGfuAE48jDw/TszXv1J53++pSNXekCESDd+Q5u+iyN7egMGypsHa4RxLB5lNXR3cfjS//5Gj5upP3zlx496p4gkAE7J1P6uw6qLVvedcfGLzuy7amJ2zYVnthLzLS/aNEm0frWG03UDbEBfMKJigjSW//kyGt+tojnYdb9nRjtyapL7YW3hCy5urMLZ2CJOkk8QzGJwMuCX+mrJHN41FS7b/GLdHJWtQsP2Ucn5LvYHzdvbl61NDuwkHjWlRhfKHjyHCzOnSSoHYxjwMkqbThrt48ar6g7X+2nv/9qa5K6/eceiwbJYCIbwCwfMcuy9H7/K//OJL1fDwb2dT2y5Vh27t5bEdQLcFFAbk0hdYM4oc0IVrS9OA1rDJC07tLZyC23UKb17Y9rQiFEgAWhvr3w0NaRRIsNYcosV0ejrXEV4DgtGJDxeR6GqvWBmvznpCzCV/I0L0GC0YzeTb1XxRBIJOpMIEfdIXleTcxql4Iip5DoPulbT9WuIahbGwc/a3KcTngo9nAuoELKoVOG6wwOrFGqib8QMts+3uvXzNZ++ZuWbnWOceAGOyZT/rUQew6qKVvef84LlDrz5zHS5d1U/Hjc2i78mDGXZN1jBjauiycmTXuAFOdhXaMd3BcLQ2hHILYy0+doDTbkEmJDwkSjAlQ5pwZyZCrnQyXOYqh0Pygqui4yRqb35yw/whtirhrfp5SwSYI9EOBNpn8VIyyMmptYGgmKwi7M6WEFFo6gMRMla0sifHecuK6VNXNr+0T9f+4af+44mbIWc/BEJ4BYLnJ9oP/esp2fKNP0dm+sez0XvX4PD94NYYONdMRUFUGBs1pl2JRGFrgX0aQ1e7PF2v6vpa4BA55iLIdDKIpn0ig/Xr2utcUoNxZDdVsQKJtf5EU5lQ16HpKp7iDRXAbJus0ninVN1NA/z97SYM7HBgqFQhB8FfmIySE5dPB9v7GKBCZP3wThRzo+VBUczSVYSww64B3K8MrerLsW5xgUYjb08U2PHAvvyaa3fqr12/beZeAHtlh/2cRd9S1E969amNC7/v7MFLT1iBS6jAsl1HVLb9aIbRboM7dlCTtBv09ENuJii/3uZjc32Na/zzZz/CQR4njW+ILXGpomorsh3JtRu8I5xxODMKr3FozpercImvzo8t44ql4Zjgctug/Uj6ohR/xsQftkaqTKFkhcJnisLnidgekCr0wtCW/i4uXJttX7m07z8+/RR/9F1XbXtMNkeBEF6B4HmCQ++5fGD4f/38D2Z9zddh/JGzs6N3k5nYz1S0nE/XpTA4kusH0oqCrbrra4ELO5xWFK4SuHDtaJpdlq7z6zKF+3gLQ/DsmlgqYVxUmE5sCYYJRVIcweH0LUKEmGFjm6hMOVnBBMLM8ZRtokD5XWcskIj5oFyJCYu+W+UIcJplSmn0PtgNzwRvogq75+DP9QqwjxXzlb5uJg2KCA1mLOvRWDdcYOVQl+dgDj2wP7/vpl3FFz51/+w1AB6FNEo93zB8/orGJd995sD3X3pCz3nDPWbLkTFubjtax4G5Oreh7GfLMIXCFe3PdFAkv0mjm09+8DYGZgrxZhppBXGaSuKIcHISw/jPTrI39hFq5D5HBlzaICPZpdJjqlaGauPbwvy3TGiTW9yBY6huSUivr8u2tiHf3kauuIJAtLSmcd6K3Jx1XP8dR03tb3/4A49+GrYlUCAQwisQPFcxfd+/nNpcf+ZvUvvgj2YHbxnm8ceAzgyQ5yFXF4WGKbyiawLh1c6j61MYbHmE8/P6KmDt1F2ftKAZOROMphA1pg0hd+qU1i6ZweXmapeby97WAArZodGzi2RwB4EEh8a00F5lfQHGGJgQm8AJ4a1ENfk8z0QVI+fjDTPoTrEKA2ZplW84v4rQilZqSKOEMLtTs0pRkrhAqDFhQBms7u9i8wqNZrNo7Z022259qrjqE3dPX7VzUt8NYFy25Oc9mg00Nv7i1t5Xv/Tk2vesH1Rntbq0ZMdoht0zdUwVGQpW7rPDbsDTKb6hhAUhg9rHmGmTxPG5MyDaGXzDZ8jXZPtiFX/GBO4zQxT9vv7+rOIZFJSrkYHYROhn0Cj53FV38uWgs4WJ7jyCnFgc3Mc0eB0onDHx6Q9kya8nvTajmo7v6+Ki43D4uJHBf7pqNH/f//309r2yGQqE8AoEzzE89J5fHzjptZdfTj09v4bRh7eqw7cpnj2QEN0CyDWMNvarq639wGXrFhroOhKcO4tD4aPGDFAUrh0tJDHEKmDfpqZNmrPLQdVNq4H9DtlGi3GYPA+k1rCNbkpIKxuuZO2mp285iQtLo8dUyN+NLttyQ5RXau2gD4KSmzZBUbp79jYG6xkM1b0poQXYVaXaxyplJ97rRBhSGpsWd7FmpMuqVx18+BDfetVDc1/5+P0zXwOwC8+fCl/BN7bvW/GajQOXvPqUnstPW1u/NGMs3T1O2ZMTGSaLOnfY1hXnhklrR3Qd+bVKrylFmnnyGyu3PdGkZAjOfUb8ZYpWCKA89OmTH8jfv0J8qTTwRqkuW1Zuj0F4UzyTEkylTOtY/kKh4MWlm5AKEWYZKevxJcJipensxUW+dVXP9eN59p7LP7ntKwDashkKhPAKBM8BtB9838nZmrN+i7pjP5UdvXmQjzwIbs0waUPQLjvMKbmsDYpcWyuD1omyy4mNwQ+p+WxdtnFihfPsmhg1Fgsk4vBN4WpVC0Nhp6z9aVjnPQz+3SRT1J+C9VPnnFgd/E7YVq1SOXGB7Ov6nR8nU+zx53S6nBfcudrLJgnAtzt5UCygiJmgFHJCQ4RYMkRDADIi1IzBkp4Cxw93sWy4yCfzYvs9+/XV/3Fn53MPHu7cCsnKFUQMnz7YuPgnLhh69Us21y+r13jzrkPU2D6aYTSvcw5lSa8/k6L9ZyoWtZhE8Q1JD+kBoksksedICOxIrP+8MKiSzJD4epkS3673Dx+b8KYkNkizPD+vOv2spkR4IfJbVn3dGZYkzUERQXkfsFLhtsyqwAxSqAO0qaeLC5bh4LLBxr9+7nDnn/7++n2i9gqE8AoEz1bsvALNtT/3+e9Tg0vfSNPbzsfhm4CpfaBuDs6L0JhmCoZxNgYT/Lra2g2cX1drE5IXQuqCK5TQ3tJgrG/XenP9ZRMix3LnuQ0NaqzsjhmxOjVtUOOkKMKS1kTFTWKZgsfQGBgC2JFmUPmUqCfFXA3Z90ELpEoDNakWFfejVKn2JaQzbiEMH34IrUxylfveJIOVPTlOWNJBf38xs2+a7/7q9s7nPnRn96rZPH8c0nomODZ6VtZqp//yZcM/9NITG9+/uIe37Dxg6o8drWEsb3DOhIKJLOHlOOQWGgk5Rpwh5vf6iD9Okho0xxgyF/YAToZAQ9sbJb5f/wlKbA6GF7Cacyxs8YUT6Q6/mtOLp7M0VAkD+UlSnl9P7A84lf+cqhAN6M7gMKAwTAWds6jbPXdt46sHuo2//YlPb79OPpcCIbwCwbMME3e9+/jBtae9nnXrR7KJe5bz6ANAZwLoai/DAtoSXe2SGHSuYTSjyHW0JrhSiULb+LHcVQIXPoWh4JjCoJ2qZMgS4sSzaxzJtQNqqhQ75kmuBrkhtPKON+6Uqdx+VsnatT5dlQzZzC+IiGpuSnxTZcrEHSknU+AU+8yIynFhJd8gfCYol0kuATUQ+khjTV+O9SM5Gn368BNj5uavPNr69H/cO/dVAFJ7KvhG0FjXVz/1x188ePnLT2y8eijDSftG0dw2qjCuG+iyYq2J7OfQODuRL2exBLMwJqY2JCowu/g+wzGTN5a8xGm28FljhvEGXUTFN/UCV3N74669egC68Bzmgk2FONbUph1U821xFMwY8eCTnNqbZvgq5/e1y4NCg5k293ZwyZps9/BI433vfxzv/fCtOyS3VyCEVyD4ToOBrP3U5y5r9A+8had2vSwbu1vx9E6g07IG2tx29bJTc7VTb3Xu0hi0dv5c23hWaOPUXafsFsbV/pKLIeM4oBYa0+yONTe25rdI/IQ6DNTYoHzNSTpDkq5gEs8hgJjKACQkN+4gfQpDtVZ14X1n6uONz6GIyim7Sag9ONoTiKLKq+aR30oQPgF1MPrIYF1/jvUjuaGmeerBw+baT97f/eTV26ZvgwyhCf5nqNWBU1//kiWvfOnxva9dWtenP3WUe7dNZJjWde5CkR8otVXdHJsMk89baGZzubwmGWTzhDgovYh2CCSZ2H53bSzrTUc6nYJswpFhmHcrkV0qlbOUDlYXIAKMYxVVxIPQpEYjoRMchtkUAPLDo4C7TvnkBwYIy7KcLl6mW6dvHPzMQ7P0rl/92ON3yWYnEMIrEHyHMPNfv7uyec6rfwGc/1I2fv96jD8InjsK5F2g0KCcwVo7CwM7wuvIbKFDKkMRLAyW9ObGQBeIMWO63JZWIrzespAMqBk/tMaU+Al9fBKF5jSwrw72gbIuoswkjWjGRSslO8MQO1ayM1AMSPJiUzJZ7r27lHZHJP7dEol1l5SKpDZ6ArlEcoljDFIGxgAx1vd3sWFpjnaNn3rgsP7UP980eeWjh4p7IdFHgm86Gif/7sXDP/LKU5o/urhmTtp+oKAdUzXMmAZ3DCg3sQTGaE4OOn10mbc3kLUIuY+NH3LzBRaxntt9yrw6HA4mE2XXpTiUDk6tHT7E+JlwQKnKhJaTqpf0w5qS3Gp5RfI5jleaeOBaOaBVPrIsfH7d590dtNokNkIPM52+KMfLtzQeNAMD73jl/3voE/IZFgjhFQi+zeju/uS5qnfkCkzv+q5s/L66mdrD1J0hFB2XxMBAwWDnyzW5sTs8rVHkQO6IsI8ZswTXqrm5syrkLltXs1V1c9+OZmKBRMF+YM2qugXHqmBtKDSeFSGGLHp2jQu8jztOdg1qlBBbf9kElSj6BBEGZ+Ae73dqfudcjjZKd5sqWWyoFHPkbQs+I5dUVKGsEhRC7e3Ok4EBaGwY6mDtcGFyRY/esjf/zEcfmvvMQ3taD8hOUvAtRrZuUd+ZP3v+4l9/1cn1V6HdWb1tn6E9cw2eMXV0NKibDJb6RAd7loVDogPD5/Q6wmuiZcj6e92gmmtbS8++AKkS7JMeKAybptJuiDGjdHdfPvjkhbJ7/1tEgp1NKVZ5q2oeNiPx3dsab8d8WTFoXU8Xrzi+dnT9+kXv+/ADE+/5h6/u2S+bnEAIr0DwLca2d5/Qs/6nP/DDmTG/p47cfRqN3gvTGWfqtsky2dyWSARV11oXTMEotFd1nXIb/LqJiluYWBShgdyrtWkCgy+Q0G5AxsWLFa4trdBWTdVhOtxmf7JXfQPRjXm69vRnmpgwf0jN70z9d69OedIagvOB0JZWUoco2hXCo5jTfaFTdSkZRFMuTzcZRHOnQxUD/aSxcaCD9Us1t4mfuHV38cn3XD31sX15/hCQnPUVCL71GDxz5eAlv/HyxT99zmq8YvxoZ+mjBxQOdho8x5m381Ph/L2+wMJaj2yxigmfK0qGRn06SvzsckpckWT6hjTqSrsaxwY2X01MXPX40oKXOZ6SKf98DPgD36T6IhDp8OzkzAulg1n/3ZXCOLkXTDykNF20SucXntj36W354F/9zHvvvRtSAiMQwisQfGsw+cinlvQdt+kNNLPvV7JDNy/hiW3g7hyjyEFFl3zcmCkMWCNYGIwfNCt0xZ+rXVkEAukN8WLezmAoqrratqhpNxRThFxdssNvzEmDmqsC9nWooHA59eaGkonUrws4K0O5tjT16FoybUpVpGE/yM8wzY1YJJG53XJ6PdiS2hAtplSoKlVkiW4faWwc6GLjSG7yevHEzXvwub+5YfJjBybz+yGVv4LvLJb+rxcNf/dPvXj45zb26fP2H+r0PTZew6hucNsoyr1NKSmxMFweHg2lFUmyg48yM0lFcVpPHCq9qUx+Y5OhVVCNu45crbe3SShEIo0FklUWsi5w9U4JMa48A6ohD17pRVIGo4LfV7mfAUXEDEUNNjhtqItXn9z7QG3xwDsv+ZvJK4FdktkrEMIrEHwz0d31la00tOLNGH/oB2uHbqjz7AGg8CUSXaAw4MKAiwJaM9hVArM7hZkXOvp3PbnVHAMcnPWhYETV11hbgk6KI8qXCbkvkfDpDH5IDQiDMiakMiB4/+KwGcedqfvo+4B8hGrhCOMkXZPsaIPqQwAxJYMwZL188MMuKig5acJCSobJTXsr384EqwIpAjIQemGwoT/HhsVt7tbw5E278k+9/57OR7YdnhVFV/Bsw8ZfevGyyy8/ffCHB3T7zO2HTX37bB2zXOOOAfkD3Fjv7YZLYX309qyMsyoFP7w7oHWfvVTtNcnRqa8lDiUVnqwyJaQ2OT5l12PI7BTg+bUUC3nvF4ore9pK4pLNyX7WyZUU+zZEuANbb3nI7GMYRFCGsKHeoVcfT2MbNi1/7z8/MPk3/3S1pDgIhPAKBP9jPHQ5GpvffcOPZo3Gm7PRu07lA7cAnXHPUB1bLcDauFxda1sIQ2qOyGpjY8YKVxQRBtR8rq6xPt1AdNnbHTCf6DolqAhtauQ8u7be1zCHilM7oOZIbLAxWILrfbvG7wRdCxq7tijv4C1bGuIOTVe0IPLqcJpFXz2N6e6tvG8XURRy/UxR3fFfAJrMWNeXY8uKNrqs99++J//Pf7h+7oNPzomiK3jWY8sVr1j9m9+1of7D+Wx31YNHGPu6PdyBQtee0aHwmTVR3Q3DpqZcWuGtDumBqgl511Eh9sNt8whuUu1tj1PLVgX2LJi85aEcUFZ1NASLcOrhTxrfrD+3bIUopaskRDpdL5TzOKjkANhnn41wQS9ZU+QXvaj3U9vnGn/52vc+do9sZgIhvALBfxMz116xsvfM1/w2OrM/qw5ft4pHHwC6c07Z9YNp2pJdbaALDS4YutB2UM2RWZ1k7AayazzZNe6yI7vMwa9rPNH1loYwkOYUIOOD7ikhuCqoupo5WBnssEu0MOiQ5xmVoXTa29YNl3eVfjgm1Jkqe1mhPM1dGlQjArFTcryvL0xjUyiKAIfTl66SFMgANBhY1ejipFVdZM187M6n8qs+eEv7fXeMdm4G0JGtVPAcQf95qwdf/hvnj/z8ScP88oPj3YEHxhUmuc5do6jwld/e1+uTV8IZG+PO5MTiChMOUO3wG9L2thKJpUh+CcHSEJRdVvNJsWMBzPasDWBzt8uWhjjsFsltlfD6bO0yS56XtOLiHMIAa7JWZKFx0dYSMxGDCT2s6cxFbbz6pMa9utn868v+afunILXEgv8GMvkTCF7IaO+48sSe4y/+azOz9xeyfV9cxOMPA922I7oh/NaqutraGbTz6Org2WWXqxuTFwqn1BYFwQ6vMApXDJFaGExSFWx8oYRXeYzN1DVMtj3NN6SxcokLBONiwAxTsiP0vlwVMnQRrAwVosrzPXfpfs6rsZ7spupMaWeGZAKbKHhzlbKXiexOrOYyOrMMqBGhxwArshxbV8xh/arWzOOT+RffdX3rir+/beY9+1r6MYiqK3huId833X38049OXmu4eWjrpsG1Jw53l5l2R7W1YqMUiJgUqXDAF1JKSkTRnx3xDWacVG5Hwggf/ZWcRplX2x3UXeebVXGgNF4LZ+7lQETnLQe+UphU6X3G14wpDfOJbigOd49PrBTuIDmZJLD3ZBCIqYDifZ0G7Tqar1rTyC9+3SWDvdMt89gjR/IZ2dwEQngFgmcGtfZ85WX1JSf+dTb+8PfQni8ozO4F5d6vqwPhjcquJbt2OI1juYRTdXNTticUrhwiXHaDbIYp1JIGJTdpRYv2BHt9ATfJzbAklpNhljDlDSCZ9EZpMtuPq1BZvUVSL1pluoixYYRy6gIhrfRVse7XkduMCBkpZMo3LNnrFBFUBmSK0GBgMRc4ffEcTl3XyQ/p/NZ/vanzZ1d8bfodO8aK+yGqruC5jdl7D87e/uUHp+47fs3Q4Pkbm+tGVLs5O2eoQMZQBLKIZz+8FYgoOeDkSGZDnB+HMyTBqEAJKXWOAIpXhgzr9NPtI//S9BT4g9dAUq3zlsvUuERM/WUiBWIK7y1LVFzMI/Spv5fKTN9bNlyEoTf8TxR1bBvjgX7TueCHXjRw/Oa1w498ddvUEdnUBEJ4BYJjYOf71zf/6l+/8qtZ39K/yA5cfybvu4qpM+a6fYvo2S04enadumt8za+zKQQSaxwBZiTNaKn/1rcOK5fGYJyC65RcY0luaEgLWboqpC+k0UU+XszvEq2qmwyqkL8NrgJUgSs7quoOcd6OjCvRQ9Fa5x6mgm/PenFtGkNGcRhFBRKskGXWujBoGCf2d3D6cXPIezsP/+fD+Tt/4zOTb7//cH495FSl4PnEeo3Z++VtU9dMdxv7Tl/fu+5Fy/Qy7uRqNiewygBFlNbxopJpHc6eBC98cOL6ETAk3NdruI5IRgWX2NqO4medAwEGEmKNxGMfvigUWSh3Gy+YFMZuEDW5JiHTVIlDC9zWNlAsSHo9lKu8aXOGJydrtW6re8pl6+n0i08c2PvZh2Z2ypYm+LpULvkTCF5QO6DbfnFt86Tf/E0uOr+cHbx6sTl6LyhvI5DdMKTGLnbMDadpp+YWBkWh7V2Nb09L/LchZsx6bn1zGnvrghtY8bYGHzNWuHgwnXh2DSPx7cbEBc3Rk2tLJuI0tc3vjLFG7Py9SKwOQOrTTVqVkEaU2excUnGALSo1ZQsDkAbKA0qpUC/qiXAdCk1jsLKW48SVLZheve/aXfpj7/7q9L/vm8sfgGRtCp7n+9oVtdq5b3jlsp99+ab6aycmOsvvO6gwyj3cYUW5pjgDwNHzr50PX4d2NnLDqjFeEPBrgRtsQ3qGxxXKMINJ2TzstLqYYmEFLxAzWK0gBhbQeVOB1tcah7WCK0S3+lchMJlIgBFzegPhTog2uSNuxUQvWtTGd2/Ot+Wq/qff+6GDH4ecFRI8A0ThFbxgMP3o35/WPOHyd/LskZ+v7ftsL0YfZMq7gNbkJsss2TXWxsDalUk420L8MmHnFL4bCskMoWmJY7ZumMbWsUAiNKUFAkvQcD9DufIIV/0LlWR4xglrk5yPNEnRgy+GsNWjUUGZ34hGC55qjIouhRgx5QLHvE3Bl0PYL+UsCwpKATWlkBGhTgpNKCxDgbOWtbFu3WzrkRnz5bdfM/e2f7t16r3TuTkgW6bgBXGwbcy+r26fuXb/FA5uPX5g9ZlrsNrMtmk2VwzKwASyBSzuM6kolLOULAiJwSCKoVxSdFMCGc0DHIpiGNaC5EqInfLrDlw5vS7x4qY/P82XV4KRxJbRMQYFiMgOvMZ3Mm+dCnYOr3O76djD7QZ2j/LSDYPFJa+7dETfuZ0eOdzpyBkigRBewQsbc4c/fUlz+Vl/h9HHXp7t+xzR9G7mQhO0pqDsOj8Ca4bRtgLYuMu6cANlmpOCCeMUWZu8kPsszUByGdqooMpqw5HI+igixKghb2VAJT+3GkTvyWqpdYkTlpoqM25H4YOI0rixcpBRUgua7HT8Tkw536Df+apkMC0MqrnEhYwUaorQIIUhtvaFUzd2MdYo7vvAnZ0/euvnx/9iz1j+EETVFbzwkG8b7dz3mQfnblkx3N9/4ebGcasbnb7pWU0FMi+yUnoWxQUbuMgvE5y1KZtNh9YAuBBsgExCXNOzMemBbkqUfSNi4gGuktWnI68lAkv0tPcPhNfPGFA8Ek8f795Y8Bjbb0ykGFO6jh2jqn+41r3gFy+ur1g0UH/w1qfak7KZCYTwCl5wuPYK1P7583f/QFZf/De1g7edRfu/CrTH4MJwvc8AMAZUGBsAn2TtBsKrjRtUczm7zpKQBDlY7uy+a7btaYYJWsdTjoX25Df6daPK6083epWXAxlmd580esiHzsP46KHEqkBxCroaFhR2TAsMqzEbl6PLyKh8WtE+zg6jEXHw5ir3nDWV2YE0ReiDwupajrPWdtC/Qo9+aUf7P17/qcnfvfHJuasBtGTLFLygWa8xR67ZPn3dkalsz1nHD64/dXmxyrQ6NJsrsFJO7aWykutTG5CquFWPbzxnQxxJrg8to4RFB63Wxwdy2baQ+oJ9Xu9CBLdKhMkPxD6NsuvB5C0M5bDuCsUu3e4G2cKv2+GMd45nPcjzM77rpNrmC49f8cTnHhrfL1uZQAiv4AWDo//+6qHNP/+pX8u4eHtt39c28cGbgWI2pjBo3/ZQgLT36WpwbmCMgdHklF6EQbVC2yzdYG9wRRI+R9PWACMOn7l0BZ/KwC6hIRREwN4vqLhpw5KPE+NYLebzdREC6R2hLRFYKofL+x0eB7Ek7jVSJQl2slq5mCDlEuGV67sn+AE0lCwNNpHBEuEGZRiGwakjLWxa32rv1OZLf/LFibe/75apf2h1teyEBIKIzqNHWvd9/u6ZR45fO9x/0ZaeDUNmrjHVYtKUuU40Snipi/ii1KKE+BlmCpm7KrQg+sgvlFVTwPrz/VLgztowxSbESIq9FxeJwkoLEl+uRBc+I1zphXL1N/5hJeKdJMR46k6cpsgwFZTx7ql6NjdjTjx/nTrn1acvPfiJe8efhLQyCoTwCp7vmL75p5YPXPxHb86KyTdke7+0HEcfYtZdoqIA+aR3G5YLckHwHCLIvH3Bf9eBHxfaZup6chueSkfFtnDJC4Y58en6FIZoY7DfueTLDW1pzIltAaEEwlsaQsNSmMgu74iinTdOdcOdPjRAKaJIgcJpU7tjVUjjkry6q5Iq0IyibzdT1qvbx8D6ni7OXD+HvL+z/dMPtd/xGx8fe/vOseIeALlslQLBfLRhdn/p0cmbWt3m3AWn9G/Ysqi7eG66oDZnMHZci3wWbzxATVXQSI290svKH9P6bC9HjB13jKQ2pqz45AfARfIma0gk3Qsw1vSnZ1J0KxXFfsCNK+tY+swMlAZmA+mlSnmFIhyaq+PoRL76zBV88U9vHZr50D1TD0KyvAVCeAXPV0ze8QcnDr7ol/6YO4d+Idv75QEz+SRD50S+4SGouwxyGbv+iwsbMWZ8bbDxsWMINcFGs8vYjXm7IVHB+JgxhDxdXzDhPbrGkGtG8+ougmXBEll2NgYVCK/fHfk9jo8k8/sjjgXBSC0NNG+nRVEh4TgI43coShFIETKoQHQz97IZKShS1qurCDWlUCOFBimMwOCsFTNYu3Z24v7R/N//6L+m3/Lx+1ufBjAnW6RA8IyYuXf/zM13P6UfP23j8PJzNvBxtXa7Nt1RMJQBZA854UsoEtIaqa8JJRTkSKtfMqI6a/Ny01ix6A/2hin72Weq8GVg3tBcqWyCn9mvm+b+xmWJS0vU0z0+ebVAgJPaDYIiHO3UsGesWLR+sDj/ty5YxDc/1XhgtNXqyiYmEMIreF5h9oE/39q7+Yf/DLNPvTbb96W6md7PqihAWhNpT3Q1yBlvraqrwS4ewfjaT21s81lhv2z6grM9hIE0W/1bmGhZKFwlaKgKNbYKWMMlMJiYoZumLhi4xjREK4NhS2OtdYFCDJHxpy49yXWj0aUkXUeiy3Mfxg2jWIVXUSkkM7Q+gYCMODSl1YKiS9a64FVdlaHJhI19bZy1cRLT9dZ9/3ZH561v++LM3x2YMbtlaxQIviHwwZnu9k/cN3732pFFvZed2XvSYjPbmJxhaJUB9mAz9pyR9csCKLetOaXXq7RRwaV4vY8ULCnFSQmGV419M5q7f2pZiENlvi0tsSIQP73am+R5lwnvgu7dsiWDFLxVI1guVJhtIMpAk0UdO8dU3/JGfsEvnDfQt3O/vmfndFdmB4TwCgTPgz0FQG/Z95FX9ax96Z9i7IFXqH1fUTx3hEnbJAYqcrCOPb6kDaB1iB8zBYONgXHtacZ4NdfbGihmYxqyZJhtri6HZjQkg2gU63+9D9d7doNNIZJTk1YCBzuDXfI5GVYjjnuVkMzAVFJh2Lv/nE8hzV8I3rygtHApjcFfztKGNKWsuqs80VWoQ2GEDM5aPYeVKycnrt/V/dBvfXL2LdfvKK6B2BcEgv8Jjnxt29Ttc7M93QtOHdh8/ODc0OyMpi7XYEfZLOfzdqRgPQosGGE4zacmBPJIADv/vgprCqpzYYHgKooElYiwcJJLUmATvs+/r7+/fz6ed335/gqO0Jfef6ISc0qSCUzR2qEIaLPCzgnV6KX8nB+/cGRoeFHt7lt3zM7K5iWEVyB4zuLKy5Ftvua/fqI2cvI7s8O3nkH7vkrUHmfogqxEq4Eij9FjbljNFNqmMhTaFkxoA+3zdzVbZVfHumCjE6XXWFuDVXZNyNW1A2puII1j5i77xAW2ZJnTgTNfEmESOwOiopsGzDP5wHh3ztEVRDDxAucEy6HvVM3VhLUvBG+ucm1pSjmSa20LdiANwavby4QNfRqnbpgz45i76T03dv/PO65rvXs2hwylCQTfHMzeu3/m5gf2mqfO3LLohHM3mFXdyTa1dcZGeV+vXQco8emTT1xIK9ZQGvBCMAIoxNNAJcW2mr5gD6oV0ojDCpFN+tdC6kJYc/z78PEKIV8mnGWaZ70CSkNyqkqYvQRQeXzwMcNGKRbIsGuCanXdPft7Thtaumx48P4bn5iQ2DIhvALBcw8734/mi3/3+l/J+lddke3/6nrefz3QnQMVLmLBRys4v6433rKLIGOtYZylwWgEL68uONgUjHHqLltPb2g/Yrjr3LCZsdMRxpHdkLpgOLYfJcNqSAitqSi6zPF0pXGnEUPUmA+GRzWCjObthsLuh6LPzvt4FdJJ7nLsmPfpkiJLdjOFBgjDCjhtVYFlK1szV++c++BPf3jiTQ8eLG4GUMjWKBB8U2H2TXYe+dxds3duWjO04qJTaENPd7Y+NZehoAzs4wsSRVelWdzBksBgRcHlb7NY3P0S+0K0K6TkkyIxrTQtzltyKhFpoHIoIuMZfLoVskuVy/NKMNKHOAGg2v4IAjRl2DdJKm91zviek3jLCcuaD1+9bfaQbF5CeAWC5wz4c1v7Bl/9yderRv/vZfu+tIoP3wnkXaDQIKORTJVZ325hQE7NNUaDXc4uEqJrtCOwvj3NGBTG+XkNW7tCSGnwKQzkvLqUEN1E0XW2h7Qe2Kq7sVDC7xDYGdGi0suu8jMhuUzzlJZS3Bin+w8u7Zy8ShPTF9ypS5UFz65VdglZppyFgdALwuqmxinrCx6vd+9+97XTf/S31039LQDZcQgE30LkMAe/9PDUzX39A/nFZ9U3r2y0B0cngBy1SjUiSsOpVKpiS60HPuUgSXVwHlyEwThUZdNwYBxJLwUbVikPOLXnxqJygNTTEt5o0Vjg0J0WtlJQ0iDpK4hLB/jutY1SODCt1NxMd8tlG7Dl5Sct2v7JB6b3yNYlhFcgeNbjyGeWDDYv++BbSKnfVfu+NMJHHwTyAqwNSKdtEJbkWj9CjB6DQfTvOtuCCTNtFKwMmhNSyxxydo3z5PpM3UBmTRws8wTYVDJ2gyfXWxsAl8Prdw7KqbgIo9LsWtL8TiQWqXFq5rWPV0hqSBNim/j9VInsUhxQUxSixjIi1AEMEnDSkhwrV3dmbt/f+bff/PeDb7prX/caADL5LBB8ezB1y/aZm/YfUuPnn95/0gnDrSVTE6A21zhOpFHgt6pSARwue9WWEruBt0Yp5+/ncisbSqQyXVPsGSGq5pWVZmHL8Wfp8xBVkhYolgt/Pe1ulQDGZEAv/a2dAs4EQ4QDc3VMTetNZy3hc7//lCWHP/7g5DZI46MQXoHg2YqjX3z10Mhl//w2GPM6te9LA2bsiUByyWeAhSwwm7MLbe0Lzm9gia6BLZjw6mzw5yYlEi5iLLShmWhl0I7MxkE1tgNpADR8fBiC4usb0vxJvlAO4RMY3DIeB9Y4cFnDlWxM7+OtDIeUepUqTWqlnRxcIkMWB19UyNq1xLcBYFVD47R1HczVOk988NbZP377V8beOadxULZCgeDbDv34kc59tz5SPH72lt6Tz9vYWd2Z1jST12DI5SnQPJdBJZLQ+3A5OUR2a0FoMKNQAuEHxJjLj4/xZEkFcTIIF/N2udzStoDC6wlqKSrtGQivf8S829PkCSqr2s7zzIc7DYxO6ZWnLtUX/ug5Kw995N6xh2TTEsIrEDzrMH7vzwwPbX3z71N35nVq35f7eGJXSFxwYbmR7DoSzN7aYNgOqQVia2CMsgRXc0JuXYOa8YURoX04+nfh8nSTGLJgUUhsDcxRxfWFExySF+zSbRwzNmlDWuK1NaXrkgXfEeXqMFo6cU0qqieK3OlKp+La2xRIKWSAa0wj1AkYVIQTR3JsWDU39+CR7if+8Ivjb/jiY63PQ1RdgeA7CR5t509e/WD3ts1re5dfdhqfYGY7tclWHUYpl9cbw3d9ixpVFN9qikKa8hBzz1Aqu0AyEFb208IJqbQAOU0rjyuH55QS1fnK77HIbnjd5DdK1eOkbzL87JdO5e48UdRwcFIv2jJszvvFi1dNfODO0YchBRVCeAWCZwum7nrD0v6Tf+aPaPbIb2T7r2ry1D7XmhbzdYO6qzXISq9gzXYw2MWNGQOwRlB5/XCa9qkL2im2aU1wkrpgEMmvzc51yQtQsSkNsRzCwDemueXe1aSZUBlsM3hd8ruzM5Sj3dPF3M6q+L0SJ19pPBAlSQyJx40sybWZu8pNdXOwMPQAWFHXOOO4NuoDncc/eufcn77pv8b/4tC0eUq2QIHg2YG2MYf+68G5W1cM9TVfclp2Yk93rjk5V4MhBW/gjcNjDGKulFS4tsW0TdGtJwsVPCDOxznrwzwe7p7PkmyVkOiFkh1ogS8sYHmYR345eV9MiX2B57VNpqUWqeXL/xmmdB2HJoqhdYPFhb908YqZD945dr+QXiG8AsF3HJOP/NmSvs3f/6c0deCXsv1fa/DM4ejTTdTcksnWZ4UZgI2NIGMDsLHeXT9Qpt31mh35dYSWjffgsiO+lsz67F1mQIMB4/y6JnJPQ/bxoQ6Yk3ky9mNp5cixUCSRnBZEQmt9qC77lZ/LmglV8yqTCWvljLsE16bmbvdEt0YKfQBOGs5xyqYOdozNXvWnn514w3883PoUgLZsgQLBs08DuObxuVuYe/KXnl47bXVjbmBiSqGLmrMkEFFKVONkK1KPaznqKxlwi13jwSCbPl9aWkEVDy+FMpyYm6v82sZ8bE9uqvqG0QSuUHUkrXEMVKwN4T2mAeRI7R1xkHdG17B/PO9fP8jn/+qly6c+cMfY3RBPrxBegeA7hdldf7+6uebiP6aJ3T+f7b++zrNHrXobrAw6IbemQoTZxY/5ATXjbA2+UILBRjkV1+fmutQF2CQGS3J9Mxrbyl8/mBaG1ggGNn6M/UAakPhxI7tlb2NwKoUpnXZ0Ogtzxe9WrgLluHYnyo19jFIuM1PZy35HoFxGJ/kyCQCZAhpEWKo0zjmui0VLukc/dd/Mv7zuPyffsn3aPCxbn0DwrEbnzl2tO8am6qMXntk49YTF7cXjY0wdrrnyRYZSqmQBCHm83kaQnE9Ko8PswXI46VQmjinRrcaFUTn7mxdgtseyKQS1NjFdEI6lKCf3WCgBIiG3HP+H4M1wTohZXcPeibzvuCHz4l9/6Yq5998mSq8QXoHgO4DWgSs31oZP/Qs1/uRPZftvrPPcaEJuNWieuhsH19iTW6fymuDhTWp/g0DMMKxC6oL28WNww2whaoys9zfEjFFsTvOFERzjxQxi2oJXi2PUWNwDlBVd7+WN+WJcVWgomYF2qQwq3dmoZBCNrD9XAVBKhQa1miL0MWFDM8fWzTmOcvf2d189/da/u3n6HwtgTLY+geA5Af3Ioc4Dj+3hXRec0X/8i1Z1V48fLaht6sxKlTILKDHQUuXsUFB3qfpdlTNvkRZKRMMCpckISFvQODY8IolGRLnwwiqzMaWhqgRXBNvw/KW1skSeK9cGoh2sDfakFzFauoYD47p//aLi/F+6dHnrg7eP3Q/JFhfCKxB8u8CH/20zD5zyV2riiR/ODtyYcWsipC1Q8OqaqPAm17GJ/l0wnIXBRpDZATXn5UWMFvODZj6CzCTk15ZKeM8ukigyHztmnEUhEt60LQ2hicj6bzlZxDkUSCDEj6URPWGZ5/LPxGwH0fyuyu08lCJkiKkLmffqumG1GhEyAoa0wWlLOli/Ic9v2z338d/5wJE33XCge4Ms9ALBcw5mz2Tx6J33FTvOftHACWev6x43NZpTS9fZ2IPeJEE3iShMySdbXy9TSQlNFmRvI0CpsjyNOrNkUyUEWyFaCDjJzqWKsQLzlGFUr0OFvZa8u/MfW7pnSVXm8nuEjbdomTr2jureTYvyF//aJYsm3n/H1H3wYxYCIbwCwbcK7f0fPJkHzvgrmtj2mtqBG5VpTbroMUd2FyK82kaQsVd3tQ4kl115hE9jMKEG2F0OrWrKDavFWmDt7A3GJOURQCDE1qJAYEPW/1tSex3h9nuI4MFFxcObxvkgEOCqwpEOpMXFna11gQBSCorY5eqqkLmbFko0AKxQGlvXtKH6u/s/euf0X/3O5yffPm6wW7Y8geC5i6O53nndPe0HTj1hcNN5G4v17elczeV1MFQIcECSixsH1ewVnEyQKUqJJjt7gyqT3RIpdgUUfmahotj61/Q/eyLKaUWwOys1/7nLbWtRRbYH/P6M2kKDbqlNI2oPnCi+BCImIkt694ya3vWLzdZfuWRg7gO3z4i9QQivQPCtw+Tevzmxufjsd6rJHd+b7b+WuDURPbsp0dVR2bUkWIfoMXbeXaOtf9fXBrN2Q2gmyd31SQw+XxexMjiURxjbiBaUXU+KnZ3BGAUNq7p6xdaEdggq5e/Crbfsjb4Uh9l86xEzh9ix0kLOSfal75lXcdJaAciILPF1JDdTVtWtKUKTgY29OU7b2MFTrfbtf/6lyTf9272t9wNoyZYnEDz3MWPM/k/fO3vXqesXrb3kZL2FZ7tqumNJr59cTb21KmlSC1XCiMOxVLI9oERMS02OIb6sQjyTXNx5DBYIDWkKLhPcrXlMyg66ES2Q9EClFAYifto4M3a/B3G5mA5Js5t/yy1Tw74xHti0hF/88xcumvnQHVNCeoXwCgTffPD+96xXS89/B43v+v7swPWKW1NOTi2iklvEQgkyXtVFYmMoQiIDjAmNZtGzG325vvJXuygwY1Irgye8JhDiUA0Mjj5eJANqbOPJArnlsiJRzV0wYZfhzQ3+9GL5cQskZ4aFHrAWBd+eZn26lvhmBNSUQgOEQTBOWdLF+nWd7g07Zq984wfH3njXuL5FtjqB4HmHo194cPbedUsGVrz0TJzU6HSyibkMRiknvnIpHzcosaXlxZU1VJrSUjIZB+EWHi2zt6buW07Irz/453nPH66g5DnSSmSi0sxD9As/g7XBXTiWJ9lmWwBtXcfeo9y/ecSc+wsXjUx88I7J+yH2BiG8AsE3jezu+Yu1xfJL30Hju364duBGxa0Jp+gWiarrlF1m26BmvGfX3c8YSzpdhbDPzzWhWS35zsZm7zoF1yq7rv7XJNXBoGBniL5dt/oZZ2fwxNc4L27s/i1RXOMzfYL4S5X8BXsbc7l2sxQFRD5ezJ7Sy9yAWkYKpCgUSNSIUFc2W3exYpyxpkBjcfvIf942/Y7f/vzUH09CLAwCwfMYo1c/Nnf7op7egZeenZ08YFqN8ekMmjKAVFh50qSFoKYmqQ6KADvyGsliZIuqlPow34qVNK6lg7UckyFIKZSjFTnOJLBNMmeKxNre18RqdJQV6jJnLjl1XfNEtDb41+HklyN3QNDSNewbM/3HDxVbf/rFiyc+fPfkA0J6hfAKBP9jHLjviuXN9d/9DjW558ezvddYsps2qIVa4DRn10WSueujimvAzkwbkhp8nbB2ftxgWbCkln01sOGQxlCYJJkhKLuuOY1dTi/g1OVIaktRZMGvEL1k7B9Tprnl9HWnrhCp0o4juNtUTGBQybCaImVVXQJqCmgCWNlgnLohx8Gi9djffXH0LX97e/u9AGZlqxMInveYumF766Zau15/6bnNM5ao2Z7xKYVC1QAoKqc2+IPwpKQiSTYgioaHOPDGiefXV7txmvwV3oiqDKWlNi1/HSeXS63IiHXCafq4fa8AyA/74hiEF1G1rtoqOFWsydkjFBEZzBV1HJwwgyeO6PN+8sWLDn/47qkHIDm9QngFgv8uJh66YmR4y//6I5ra9zPZvmtrPDfmWiB0yafren8dwdUg5y9gLvt2SZtgcWD2cWQpyXUEOFgW7GG75chU8vQasB1sc9E3JmldM0lFcDq8BkeI4YltqAbmoCTE5Iayt3f+lAYDXM6YVKRATKFAQhEhc3FjNWVtDHVF6GNg/aDGuvWs7z0y94U/vfLo67+wq7hKFmyB4AWF9m17One1Z3v4shf3nLayNts3PqFQkCW9yekjAGmublrS6y+mSwcnA2HxzBP7IbiU3CaPKa1xvHCW70KIJLlcMOFuLBHqhUkvx+xyqvqSnUs4meuzY36MuaKGgxPFwJbhfOtrTxs69LEHZh6RNVQIr0DwDWP83p8ZHtj8E1eo2cO/nO2/rsGzR8uFEiGBIU6Lee8ueyuDa1VjY0rElxPFNqQwcBw8M64tLTSpORJsm9asUhxqg5mTCDJvY2BnU6BQJczMcYyD7alBsLcuRKm35OgNsm/lFGNoK0ojx1SsAiVCphCSGGrK/lwnwgAMTlhiMLyaxr/6xNTf/9yHDv3hnpZ5XLY4geAFic49+1p3zY5nUy+9oPfU1T2zi6YmCG3UIz0Ny05CUEuJCTGeQaEy6ZUcozMBistJEP5LVclvKaLMK8tlUnwsEszMiUWi3P6m0meKDT3hTZYqltMc4dTf64VqBcwUNRydMotOXpqf8YqNvU995rGWrKVCeAWCrx+Hrn3JwKLTf+8PqTX1m9n+axs8e9gOpHmyWzgVV7MrmUDJ2sBuSoxN/PLE2MaQcVB3tUn8t4ahWblhNJ+0wNBBzU1cE54Uey+vI8jgJH7Mst7SIs3e8+ZSG9Ja99J4CJf9aD7GLCziyU6FFIGUzd5VpKAUgrqbZUBNZaiDsEgxTl5FwGLe/5Hbxt/+ts8dfSeACdniBIIXNPL7D3buHjtSm7jskt5zj+udHZoYJbQRlV5PImPGrue41fpeW23uY8VK9gPyqV+UJDz4tSyqwim59sk2lKZCJErxQiNxRMcgxWzXxbKXOGYFE1etDio+R9pamdBgRcB0Xsf4jBk5e40+6cwVjce/8mTnKdmkhPAKBM8I3n15b8/xb/t9VRS/le27tsnT+136QlR1vYobGWiMHnNBuCCXscscVeCgxvoBNoPgtdVsghUhDqTZhyJVfGGjy9grxImPl5xCa1iFNIVSWkOgtVHt9bYGk6oaHMsmLOzCq3wmJhKySwyCCkkMRLDlEkqhphQyIjQBLK0ZnHgcMKb03e+56vAb/t9NEx+HFEkIBAK39D50qPPw2Hht8pILe89a1z+7aPyIQgcZTKinSEhiOEin8vUVUugZL3NKSBcioxQiyOYlKoS7lAfoULnv/J8q14cGOHcdJ0oz07xqY1V5r0Biy/Ck3P0KU3kNMy1edf4GetHxw/V7rn2qc0A2KSG8AsGxV9zPbe0zJ//+W8moN6r91/Tx5FNAoQGdg3QRLAqx99f6colNVHzZEl9fGsGB+HKMFktTGZihXSUwe+4MCtm7wdaQWBzYcFB0DdwwmnFk2KnCoSWN42LPyVLKFUXCzKvddPIBvGoS9QyFsl/Nk9wsKLwKNQXUFdBHwMqmxvHrDR6dbH/1Dz+z/7e/8GjrRojXTCAQlKEf3t954NBhmn3JRb1nHNc3t2jiKKHLzt5AsQeSkga1UowZpSqsjVEkjlG7iuKQGQLRTNXeaNUK5JRjA1y15M0P71JSU3xM2stlWwalCjTNb2+rqteBpHP1d7dXTHTqlBe85rIT68cdN9R36/U7Z8dlkxLCKxDMw0NXoLHkJ/759wj9b1YHruvlse1uMK2IdcGe6BZW4VUcCa6NC9MlK0O0MBh3u1Nkw2BabEUzhuw8HNscXp1YFVKrcAiDQBJTBp+bq2J1MFuTlwn7iGrMGFv12fvJSpGUbkFNfL92CM170/yOwyUyuME0ymDrgRVQVwq9ANYPMdasyfMbds1+/Lf//cAbHh81j8rWJhAIjgHz6MHu/UcPU37ZJc2tx/XO9U8cVeigZilsUEljjGLadBbJoAoFEIlIWybFVKkKrtgWQLH1LPp9Yxwj/PzDAopxKSmiNHOXPj9FpZZV8gajslwtyoB/X76Rzb0Pz81HW3XA6BO+6/TGot6sfsdtu+dmZJMSwisQxAPvK5Et/umv/DrVl78tO3DDAI8+ChRFTGMwZVUXzC7lxpVLOGmWTLQu+NQG4zwFxth8MJOUUQSyC1siUUplQCyUsCkNHKuDvWLLnPh1XaGFJ6msSjFkRArsvHBBX+BYYcnMsVMiXXmRVkt4xTeNGyPr2YXz7droMe4D0wkjGgMj+cTnHpr8x9/4+NE/mNXYJ1ubQCB4JtL7yMH84alR6l52WfOMVT2tgcmjCl1krkjYOraIy01p7K9PUhLKqimlQ18wiMSZKkQzUFuyNgcKxRTl56VkTSzHj3FcRkt160jIa+U9ps/t0neoQqRVojyr4O2NKQ6sCEenM6qZ9qmvPLW5+KnZ3tt3HJqVqEchvAKBxR+894s/oJqr/jw7cNNSPnK/JbtGg40BaRdmGzy7Po2BQe4+3osQ0hiCymvCkFoYMDOmNHwW7Que7DrVlsmJyhwJsVuk2aSxZRTyd8EoeXMtuaXgYeNExS2F+LCJ3e2cnA4ElbvmnZoLcKgNVj6VgYBMKdQADGZMJywz0L3dJz98x/gVf/SliXcDmJItTSAQfJ3oPrg/v39uNDMveUnjjFWNVv/kqEKH6pEiVtYy5buHnReXkjKccHAfyC2Xh8Go3LgWG86SiLCQUONodxJakyaopTXHXjFWiKUWyq2tqlSrlii6nFokqKJEp+89SXgAh6QJJsKhKaWG6p1Tf/isWs91j03fOtZCRzYpIbyCFzjmDn3iwtrAlr/Mjt6xmffdBhS58+3a4TQ7qBa9BOQ9Bo4ERzU3xoPZKDLtbAzGfcENqyXeXfZVwhy8u9oY68X1WbsJOWZW1huMcmwZXAxZILjOt8tkFz9jODjLymmV7rFU7nH3yoYdkFChaMIVAlmy6xZupSwJzgioAxiuGWxawTxN3a+966rRN77v9unPQIbTBALBN478vn3de7vjqueylzXPWFZr946PKuSo+YP4MALGfngWPqc3lKGXYr2SpDMoT44dibSPVZHIloveAoFVSQul8mfMVHytSLSTRBssYHkIiTdOPPAKdEklLhNeb+fgVPENv0PqSlM4NKmy1f35aT+2tb94/x2zdwHIZZMSwit4gaK99++31EfO+2s1dv+F2Hs9OO8waU1WxdVW3dWO5Nr4A0t62YSqYDIM8oURvlyC/aBabD/z9gUOBRLkCGtsTGO4Xgu2x/fal0b44TR4/y+H6zmOm4XSCFv/S+E6dspC4MPBw1ulv8lpOvLZDBxUXPINao7kKgAZETIQagyMNAw2rGBzcHbuP9/68T1v+MrO7r2ylQkEgv8J6b17b35/PlPredllPWeMULtnfLSGLjI7TsuUqKGpYEpJfQ654bKyTQDpkFnaoKbKPRYUshvTDkpPMil4a1OyGi9ypRnu2Pm9nvjG2uPKIF1CeFF1RxACAfbPU6CGw5OqccIys/Xys/pm/uOe2bshFcRCeAUvPMw98bbj1IpX/5Wa3P49tPda4vaMJbvagLR2sWNO5WVYxdclMrAz27LxVga3FmodPbxOvQ2JDM5SYNxQWrjsWtAMA4UjxLo0mJYQZWfeNaFgwi3fXtH16QshUcFZHcg50Hgh9SDJ3SWUJpEjyXWqh7I7DsV2sc+UrfKsA1jea7BmJTqPHZz597d8ZP/v3zuFp2QrEwgE3wxt4q6nuvdlRa35sst6Tl9UzPVMTtbRpSy4V92cWpqwG9Yz6/f1w2tqgWE3ThRUDhFhTPMH20r5uyXFNkn3JfbOilKVsa0G5vj+vDUhvI5yosUCvmKULROU+IxLC3tis1AEdIoaDk9S89Q1OOvlJzb3f+qBuQdkcxLCK3gBYeKW3xlpnvQjf5S1xn8y23u1Mq0xVtpQzNM1wavr0xbI+DIJU8rbBcdYMPa5uN7Pi2Q4TbPjzSkJpqDohlphXyLhsnKNoVRcBvztxvt2I8Hm0AXEwbPrPb6e5xqupoFR9OtWMyXTBjUfSUZAlqmg9tbBWDmgsWIpt+7YPvneX/noof+zr8BB2coEAsE3Ea1bt3fuWlzrHbnskuyM5sxcbXKmjpxqLlwhrHDBvxtXOC6RRRVU3VhGoRIim5JQBZeHCxfTGB9aKqRM587sMF1Z6p2nyvr0CKoOxHGp8piqdrOSsssly0V8ubRGjjGT1zA2rfvPO55OP2lF/46rHpvdJpuTEF7BCwDb3n1Cz/LX/N/fVUXn19Seq3rM9AEobcgnMviBNITBNG9j8MzWkUuOQ2nWx+usDJqDd9eruGySCN9gU7BLc1Bx7VLnGtR88YRNToiE2sTkBUeKAQQLg7/dXmmVDXAl8DZRK9LEhqgqROWitJNw+bqUwdkZCE0w1gwUGBnW09c/PPVXv/yZI3/eBST7USAQfCvQvvbR1oOrFw8uu/Q8PkVNtGqTcw0UlAFMVI798k6DxOrA1usbshUoVvxSaUA3XRerRDNluTHRnFLFFggMWiVWC8YCA21pbTtiri9K9yv/jGSouKz4pmfo0lgzYLqTYW6uO3LZSXzKEqXuu2l3VxJzhPAKns+4AlA/8J+f/9/Etbdl+7+2yIw9yaQNsc/a9Xm7hUteiL2/tl3NWxnc0BobbcmmNjBsLNlFEjemuZzI4GPGDDuBmEOGbvTy+kE0JDaIEtd238mpy0kkj1/wfKajY8acLpn+iealMFBpillR9IMppVwEGZBRhgy2UGLdkMaiwfzIl+6bevvrvjT6bgASfyMQCL6VmLrqvtkHT9q0aOX5pxcnFke7tdluA9rnE3giyNE7a6sZHFFEksZAqQ0ByUG/ipw2SXVAMrQWCKZSkQgn5JM5Xk6TIFTi+QWoQnYrAZBPq+6W5OKYrEMlPh6tDwoYb9W4xsWql53WWDExq2945FAxLZuTEF7B8xRfnfrSa6i+9K+zgzeu4CMPgQpNMJHsUkmGTWLIEFipqwo2MQrM2x5ckAPYV/5GZTd+udY0+FgxCg1rujwXBw2EljTmOG7BTEmebtKilloV/KAaka0ZTiJ35q2clezI0uKs7IJOiJm7GQH9xNi4hNHobR/5xJ0Tf/DWr038E2QCWCAQfHsw/rnbZ+8/78yhE849tdjSOlDQXF6Hocw5BxjshtTC4Bp7wssJSYxkUrlh3kAauWLwUiilM3h7F4LQsABB9a9D5fzf4LENRBwpk51HgJFKGpWBN1+GDGI7Y+Ff2fdaeKXZXT40VaPFTbPxe88d4PfdMHWrrNtCeAXPQ3SPfvF81b/hPdnoPZv4wB1A3oUfUAstaomiG5RdRx59zi6MJbSeiabZu8Zoe9nZEbzXVpukItjbGdhqrxrlPF7DMVfXUEponT0iEFqXxuB9vEQJ8Y0JDSaeNUsFgeiLCIMc1g9m83V94Lr9nrliiQYpDBKwYYWCbnYPfeKWsbf80XWT74dM/goEgm8z6b37ru4T572478TTT8o3zOw3NFfU2ZBKKGXloJ7SdNvUZpCmNLCzIZQHx6J0auPP0oxfCrk3iEQ1NL+h/FyVOuRUiAikuFIz7J+zWnphVWp21oo0hM2SX+XmLKzXl0BExMhweJyz1QPtU3755YtmPnDzjCQ3COEVPJ/Q3vOPm9XiM/++NvX4Vt57LdBtOXLrmtR8IoP2Wbt2GI18eYQjtqFVzRNdnZJdU+LKoSrYk11fD+yJMFPy3UeXJWQX3rsbSyS8lxduOI6dcsFU8YIlcWiUVNAbZne6LvGXJZ5dpVSSCenrhN1wmiL0K8aGVRna9WLH+6859Ht/edPUR2SxFAgE3xHGW5j9D93X3XPRxX2nnHRcZ/XUAaK2zmCgiFMtlpIaYpdNbtdKFRRfPzzmc2/ZXVlWWSsDYZxGnjnSqWLRBQCQ8hnmyVqLICKHsghFPhaiOhXHmC8ClzTkyuBa4lF2byC9XRFQcIbxSe49ZVXn9Nec3rfvo3e1HpKtSQiv4HkA3nbFEK961Ttq7UOvwa4vA61JS3B1EWLEYBjkK4MrQ2rMcYDNE1skSQ1s2NUCc7Ae+GIJn8xggDCMxkyhHtjHjWm4oTUDZ1dI7Asmenbj9d7Ly1FfmGdpcBfJqcHhRpUMayCZXKbgN1Nwvl0iZESogXhQMW1alWFC6cf+8SsH3/iPd0x+EpV5OIFAIPh24mCLd+7eiYMXXdj34uNHWiOjBzO0TA0GSb8wYlVvHGKjEjnkwBijcODXQ8sbS40QkYgSVzy2zmRABoqUL/4N63K5Kti+L4UkM5jUvLycUulExeZQsjcQkvIL2DKMZJFXoRkTaOs6pqcxeO6J6rTzNw7e+5n7ZnbL1iSEV/BcJrtXIsvPeddvq6L9q2rPlxuYOejIrgaMtkquNuUWtVAV7CPIrDTLSSQZOw+v0QZMVpm1A2r2Pt6vy8xll4RBKJRI/bw2s9euxcaVSoABzSb4eOMv5b27VBpYizcnHZf+i1HqnI/igMvV9Vm7ABSxI7tATdliiUWZoXUrMxzQ+t73XHXoTR+6e+KLsnUJBIJnA3aMFk9OHc2mLrygec7y+tzQ2GiGnGtRG/VDvpX4sEAU/SAal1MPCFQxR3Aph5cqa2v005Yze9O8XV/kU06ASBIV4ATptOwHaQ5vxc4QKb1rXau+d441y75EyM1kTLZryOf0kgtPU+sX1xq33/Bka1S2JiG8guco3vrea19bqw/9UXbwuiVm7HFQYYkuiiLx7JpIdEPeri2TMJ4MMyL5NbE5jU2I7A05usYXTgRC669z7WnwbWtR1U2zdr0aa5wajETd9f5ew1EdgFN9iWNKg1eCY0wP+yUyUSI4sTDYU2lK2cixTBEyAHUiDGUG61Yr7O2Ym//sPw++6bOPTlwjW5ZAIHg2aRsP7es+zN2e2csuzs4c6raHJibr0FCRIXKo4nG+VyoXSQS1NiGRYSiNSwNoCyXcIOTqciK1WkU51rRXaXYlL7jCxtO0BuKyj1clj1GYX6KREt6UtCuFkKFOijA2m6Fh2htffk592dghvumhw7kk7QjhFTzX0D34kQtqgyf9tRq9/QRz4C4gz5mMtnm7PhbBJN9tjlgYUvPJC3CXOaQ0ICq9cIoqG2hjXL4u2YgyVyrhCSy73FxPhv19/XOYUOSLUjIDkvSGoO5Scj+3NEZl175m2uZjK4go0t7SpC/HGDIAmSLUCMhAGFSMDWsz7GzxLX/2mUNv/trOiZtkyxIIBM9CmDufbD+wtNnsveRSPrcxlfdMzdSRIytlGpSNCYmlIbEvBM5ZalXzPluf0+tII1CqNQ7kNqyzib8XiPVtFetEiWGnbyLkoVNCko17farYKZLnDPdVgSgr5dXsqGpDEcYmM1rZ3z3xpWcO4L03TN0Id+JRIIRX8BzA3P6/Wl9bfPG7sukdF5g914PyOZAuyA+pkeaSwhvix4wtjjCJ4huH1sqX/SCabzyziWbk/LyuPQ3hqaFdpbC9jlw6A4eSCf+czChFjhnE60ICgyfiflVk9ta00LoWLochjDRkvVId7BbkjICaUshAvCgztGZNjZ+c45ve+dlDb/za9vHbZMsSCATPYuhrH2k/ctra5qoXv1ifURzWarrVYBOoKYdBroRPpom4CcHlmJgQbirHNgYrA8UUiLi+Uqg1BhiunT2qq2k5HGw6TrBMqPl5vEGBVsnrhRi1RNH1pDz5OSRJJIp05gi0IkaBDEfGVLZxeX7yj1w0sP/DN888CJnPEMIrePbj0JWnDAyc/ro/V93ZH6LdVxNao4DObaxY4ZIYNIfMXfKpDE7lZY4/+1rgSHxd8zAz2DcRB4tD2daQenft4BqF5IWQwMCAYeXItI0WM0nkGLPtdfcRZmG0wV1vB+CSbnYXozY/viZRAZJUhsydglM+jUEp1ABepAwdd1wdT87h+j+9cu8brt05cZdsWQKB4Lmgd9xxJ287Z2vvhlM3t4+fO4CsldfZRKMtUGlHg4vt4uT6UvlDiVACqbqr4EMgqJTxqxCJdExgSIos2LZXoqIsI3kMpaG9oUY4jqyV6oSprE4HVRcIpmBy8WUuhTLxCQOdQmFqMu87e50549QVfY9+4eG5J2VTEsIreBaDr4Bq/MT7fznLBl+n9n2thyd2gwsN0gVQaJDRieRqkjQGJNYFDmSXS2SXY0SYiaprjBdLSiMSG4Nmnlc+wfBe3IQQpwkM4Suy1/JlCukP4YWCT8wueT6SLPnrQEGF9jQfnG4XbdukViNgSDGtW9/Atlm+6V0f2/XWa3dP3SFblkAgeK5gBvro/bcV21/6ioFTt6xur5vcp9A1NWi38FGS/uWtAhypYiiUiNm8SAhyvJxWEJf9wPF+KuT/2nU2PiQS12B3KDWxJeQ1/F9ZcZqpNOgGT6odgU+H1/wFpajU+qbSfYAzAc90a+BWsfiSsxrrJzuNmx/YPSdDbEJ4Bc9W/MF/fuwyNbjpz7JDt63gww+Diy6TLigmM3h114QvT3RNSGcw5axdZxFgp+b6HF1fERxyduHtwG4gzRgYkIsj8+VtqX3BrkahShjKtrTBDasBgRQDZRLsY8VK0WPJAumdaZwsnumwhXIGBz+0Zsmu4iFlaPVxNX5ihm951yd2v/GqXdNiYxAIBM85HCnM/vGdmHjJq3rOXj3QWTJxKEPHZCB2QWJJ7i7SobQw9AWUyLFCYkXw5FEl6QgcrQxAKO1BaaAtrXGHk4Gt4qoC2Y5acSy3SLOCk6a24M31VcoVspveL6H0imJZRvT72t97bCZDn+qu++5z+vvvuo+uP9Bud2RrEsIreJah9cQVJ2TLLnhHNvH4Vt53G7jbBmk3pKa1LY4oLMllzamnwBVImBCi6xVcL71a64IJ9gVOUhjC0xiXsRtiyZRLZEiG1AyF1mL7UiZ4a+1QWrQycKIEwz/eLVj+rTJiqxr5mMlqUw+XfbvKWSOUsktsRkCNiAeVprXHNbBjDjf8+YeefMM1e2fvlK1KIBA8V/Ho0WJ7M2/kl7wyu7B/rtU7PVZHFxkUeW02GV9zVcR+RCL17qZEEyXCiXh/JLepNBYsUX9T3617bp8jwT4yjGyRkE9msO8lHTSOTW8AAkEuR66lbzpmrKfWjBi/RjHLwpVyjI4zrR/OX3Tp2b3Fh2+duhlSLiSEV/Dswc73v6Q5dNEv/x/Vmric9l6j0JoGFdbGAK2BwkWP+WIJ951N/DnKsE45NRya0UIBRZKfG6PE2HdQOCuDVXE92WUfS+bui2Bd4DDUFuLHkPRH+FXXPUcol/CMNj1mT4N6KSmjCItwOJEVB9XIJjJkitCvNB23tgc7W+bGd31s1+99bd+s2BgEAsFzHeaWbZ0nVi1u9l/yMpzNh4v6zEwNGoqCEwwxDSesl8lXKYnBJ92khNF/Odbo19pUfSiXSPj7UyDDwfqbkFSruKpgibBxk5wMx/H850yINJXeX7RAKPc4RSpRnGMSRaYAbRQmJ0125mY69fTjh3Z94Z4paWITwit4tuCdH/rnnyZTf0PtwHX9mDxoc3ZduQSSRAZyhRHEsVSCg7kWcXjMWxkMQ4dUBufH9dYGWIVWh+xdhKxcExRftmkNTMGOoL3318WahdIJR1rZDah5UswcSS2X69PiiIWvy+T0VFZs2fGn10i5ATXXs56B0a8M1q6qYV9H3/FPn9r9e5/bMXOLbFECgeB5gvZVd7e3nXf6wJazz+YtrT1azXVrLrkBMM6zwMlAWCnxwIkI6QBb8OwG9ZZisgOVh4PDY+Gzc8vlFmXrQjRZ+ExfBf8cBKVivjqjrPqi8jyKvDeYwj4i/E5JPns5tQfB79vOM+jpdt+FJ9c29/XU77ple2u/bEpCeAXfYfChK8/kvrXvrB29bb058ggoL2xtcOEjyHwSQxI95jy7gexqDXZlE3CWh0BKfcGEz9ANdgZjLQqGQkRZjB3jEvm1Gb2xdc2EcgmVWBhioxonBBhIb6umSFIgyVHzDbPD7kie4uLp0xiIkBGjTwHrVgJHTf7Y31+56/VXbm/dIFuUQCB4nmHyofuw4yWv7Dln89rOquk9Cm1dgyW95VAyTgivT0YgZLaYh1LyGNdiX/AAQoj7Ci1nnlCqZCAuSWdIa4ZLkWb+klOOg384PGc8UxeTJOx9MiI7jJ0Oz6n4x7C8lmN5BWhejJlShKm5GkYanRUXntJc9Nlrp66dBlqyKQnhFXyHMHXDzy3LNr38z9TktpfQgduIO22byKANUPgWNUdsXdxYKJUIZNc3qSHk7xq4q4NfNxlYg48fswNpmqM9QQNJRJm7nzN5GUMhU9cvMzGJIaoLnNgTYqta+TF+leXk/uWSSX8XFUPT/VE/ATUCmkRYt4yRN7q7P/Dl/b/7rw+1vyxblEAgeD7iSKvYN7FPTb/0+wfOXao6wxMHa8ihwEQU7F8cT+0TUyk3NyqzNC+tAcfIxE2X4/gYY29nrqizVdEi+nNTu0Jsxkwa1qpf7smY42By+hpBqeakPCOtI3ZFRFAKoxOM9cv0xh96yeLxf7txSoaYhfAKvhO4AlCX/e3bf03lc7+e7b++zrMTVt0ttGWrSd4uaeNsDC6NYV6xhK8KNmCNoOqyYRT+rsHGkKi5aQ6vv40ZhpX7HpViJx4naQvkhtYQVV74QbjEyoC0dMKNqrFdNucru25xVRQmiAPZVfYrU0CTgDVLDGp97dHPXH/oLX9yU+tK2aIEAsHzGY/sy3csqfX2XPCqnnPro52e6ckaNBRsAjpF+4AnfIlgEHlttCR4i0J5OC3N4lWhECjaFCgZilOxTa2SpqNUJQLNCRipdziw2FQSofQyzY9Ic/uLSG55nsLrh9gUETQrtKdN44zj1clbNw09+um7p7bLliSEV/BtxlcPfOil1Fz6f+uHb13GY7ttzm7h1V1XKqGjVzeQW23s9KthGJ00p2kfSQbnszVgQ9DBi8uxXMK1qnniqh3Z1enP3rfrkxmAoBQDFKwNfhihnL3rotDg/byxSQ0urSG0qQUlQYH9UBqilUGBkTmyW1dAL4FXDxvqX4ypL91y5O2v+8rMv0CmcAUCwfMf+bX3z20/8/j+9VsvMCe3d5us3a25fASAXf4YMeJgGMX6YX9WLaqpHKwMqdLr7QU2TwEhdSGMkJFKYtAAxZ5gKhc1RqEYolxWYW0IIXosIbmeIFNg02kxRRpXRoHk+p+jXQIh2zdktGcKrW4GdPNF55zWPIGynltuf2LmqGxKQngF3ybMPfHXx9VWnPFXtfFHzuGDDwGdth1UK3Qw0vr6YPLqqPfjso8hi0NqxiBk49rLJjgeItmNJFWHOmEOFcG2PY3AUElFsEtncLcBfiiNKkUSCC0/jFhG4YsoyJFfuBzf0jG+y/CNC3BUERQApRQyYtSJ0EuEFUOg/mX11jV3jv/1L3z26N8AKGSLEggELxBMb7+ps+/CVy7aunkTVk/vMsg5A3NiKkiTFQJpVMGuEBG9tCXvL7hcPeyuispuHGbjQHypRDoDOBksI1pQ0V2wqS0djvN3TAmyv91HqLnXybzCqyyJ9n7eyRlgSU++9sUn9/Z+7GvjN3SAtmxKQngF32Jse/cJPcte8mtvptboj2H/LRnmJoA8T6wMHBIZwCakLsDbGbQJ6i58e5qOVgKTKLk6rQr2FgXjc3AplFBo+EEzgoZViy3J5WB9AKJVIZBaTtc1DkZcS46pFJeWDkkEywNVoseSLzuYpmzOrlJoKmBJv8LQymbntocm3v3jH93zZwAkVFwgELygcMiY/eYATV3wPQMXLKHW0NyRDDkUAcplnTv5IXBghdSSG0IfS41m7OqEKdyHqZyJXiqB8MUVKvELu9dQTCBFTs11irOiynAaYqRZSphL9oiY3lCi6JUMXpXYMaKf1xo2shDvoDA1zti0Eie89NxlEx+9Zex22ZKE8Aq+xXjXx//fq4De/5MdvHWYJ/Yx5V2CtzIkhNc3PLC3KrjhNJMUTbBJhtK0iyFzXz45wRhEy4JXgR2x1UEFRvDsphFkPmc3+G5NjPsNdZYc64pBVGpZC95dt+hykrlbblGLC7JVdW2hRKaAuiL0EGFxkzCyuqHvfezoB3/r/U/93ylgWrYmgUDwQsS9+zo7VmS9Ixe9qnlW7Ui7MTeTcWFTc8jGoidpNyF2LDm7lrSypT2XiS6RlP+kJBfzlN8SKeb0Pigpxva5TIgd82xbufWfvP0iJEyoMtmlcvxYtGTEJjilYhNc1R5XGIViptNz1uZs85Lengeue3z2KdmShPAKvkWY3fPetbWh4/9EHbnvLBx5DLCpDITCJITXlU0wwBow2lcI28tsNKg0cMYwOtb4RnsDQ4OS3FzfikZhGC3YFkIEGcUWNk92Q0QZQnuaJ7RIFF+bwFDJ200WTX+VQVwJ/f3SyVoidjYGQkZAXSkMNoAV63uwbdfo5//mH3f93j3AIdmaBALBCxj51+6feeLSswY3nHImn9zdramV16DZ6pxhZphj5i1CAVC0EXCwLyQFQKU0B55X0VZSc8scuuxYKBFnKtcCk2slrtgvyJUVxUi1UDkU3jERlUluqbUN7v4c9ytw9gYFtDsKvdxZfO5pvWsf3Y/rnzranpRNSQiv4JuMa69AbdOrfv83MLnj59SBOzJqzQFFTijyYGGgkMCAOKjGJvHtsrM2UMzX9X5cVzKhuazuMpuo6qbWhjTZLP3ZnQ6LQ2sMhioru8mQmnGLpLU9eJ8DJUUUnKQ2IFQRl05luYU0c4uWIoVMERqKMFBTWLG+if0TnWv+4d+feMNnZrBDtiaBQCDA5KEHW3sv/r7F56xbkq9q7Wdqm4w1KwrJORQzceGrfSkKF6H10g2Uhdk1xGze1GIbSS1HJRWAYra2hdCmpmIWL/v7VwbWqokMSFrcqg1v8DuNpOWtlL2bEGpPzJOUCpsQwQApzMwYrB3ON569pdn37zdPXQMgl01JCK/gm4h/+synL824dUW276alPD0GFDk82bWZu35gjYJvgA1bf64xSYtaLJSIRRIINgbv09Uc83ZLFcLO45tGkfm83EheHUmFdXbZVrW4MEbll+cputHfG5vXECLCIxmOww9JGoOb8s0UoaYYTaWwavUAxjl74J8/9NjrP7iruF+2JIFAILDYOW0ODLfq+QU/0Ly0f6rdnB6rocuKfDkQkpU5NFv6eWMnYKT+19IQGlnRQyV1EiWCGuwKzn4Q0iGSZjRwmaAitrNF1ZagOJ3ziBEPaYuaV3N96YRCmsMb89P8sJonyjHv1z0fZ+jM5nTa8dhy4upFO794//QDsiUJ4RV8kzBx41sWN4478Y/rh+65mI/scNXBBSikMmg72GVgG9USNdeT3BBLZijx7yI0oaUxYoVXbA0Fa0KwPPiIMcRmNcDl4vpiiJT8JqkMYVBtgbII5kQXKJVRUKlcghFbefx35UYMlFJQxKgpoEcRVixtoNPIDn7y80+89Z33TV8lW5JAIBCUmeyNj8/tPnfj4MmnX1Q72ezSNNeuoUjaKObbGDxRTQgwkjR0Kiejp1aFklc3uYGoXPULzLcrBIMvAqsu0ehSmkOJqHJpWE1R5f5AMuyclG8k9w+k3pHxbp6hXnR6zj21turomLr2wf2dcdmUhPAK/qerEYOw9Pd/LpvY9avqwH096HRcBFlR8e26y07N1aE8wsQ4MmPLHqx/17ghNASVl5ldwxol5NbbGLyX15c+kH1+IKi71r4QSSmblOxyUG6D+uvIsdcGyi1rCfml2PHOrh3HHsTHIQPlLtdIoa4UlgwqNJc1Wtdct+uv3/jVo/8KydoVCASChTD31J2tvZe+enDr+lXdVTO7M7S1gmEQU7XpMiGJPm03yq5xMMz/DCyQpmPzHFQgzjSfHKeklMoKK8K8BhLvb6VNjU3JkxvtDkCpxjhNdVDs3lv4bUM7Zynb3eW6t+YYywa6a849cyh739cmb4BYG4TwCv5nePNvfuKcGugv6vtvW4OpMbDOobQGChc9ZrTz7lpiS0lFcGxRM0lFsE9ciM1osQ6YoT15DfYF58k1xtoTXGkEjE9i4NCY5muATSDCTgsIRBgJ2XVqsL8tsTb4jF7DcSEMA2pIT09Fi5hSQKYUMgUsahCWru/DbfeN/sfrPr7v7W3pQBcIBIJjYn/X7B8cJ33+9/ZdMDCT90+P1tAlRdbHq/zpNS9NoHx+LtofFMdFWaGcuZuqscEr6x6oHFtVSSEER+kkkmliGLf2s1dGSvYIBCtF8PISuVxdlC0OqCRGUHq7KQ+tuTcesnkJIMrQmS5oy3p98unHDz/1ubumxTInhFfw38XELb8z0jzujLeo/Xe/XB3dqbjIQVpHKwP7RAYO/gJPcsNQWFBvfSwYB3+utyb4ObeYmxtTFgy5ATYmR3Y5WCFi7FjMzo3FEvGoPii7yTIZfLqEilcMKE0jpAovkWtWS05PAcgyuwDWFaG/Bqxc14PH909f+w8ff/J3H5rDAdmSBAKB4GnBNz/Z2X3Gqp6Np19EZ3R3M1qdGhmQ3a+UBAtKTpf5TrXK+oy0oS25jGTQ2J8P9MNoJbU2piiEn5HmrXsSSlHtLSm3qTjivrhMeP0+xSvGKv0ZafqPS3ogQJHtpcuIoIihtUKWd3tOf1F909ho7YYH97WOyKYkhFfwja4+AOGdv/9ztbnDr1P77upFt2XJrY8g80NqDLC7HKPF7LCajxPz7cJhYI2TITQDFCbN0C3HivnIMavyuqY1NzVrB92id9c/t48uA2LEWUxnoHmENhypA8HiQD6uzJ1iSrvW7YAalU4x1ZRCryJevSajyU77nvd9ZMfvfGKfeUi2JIFAIPi6MDd6X/foea8cvGDN0mLZ7F7FOSuAQX7tZg57p1gywYilDUl6DhLiCSo3qZW8thSzcwHlVNQ4uIYqmXUSiQIlJRgoJUQoKqu4isrkV5U8uxwe459KqZScO0Lsiyq8hY4AUsRzs0xLBzorzj27V73v6unrINYGIbyCbwy/u+s9L6r3jfxJbf/tGzBx2A6pGWdlcEyVYi5Y8Nf6gTSYeB1c5JiBy+ZFtCto44fVAEMULAu+Pc2S30TZpUis2dsbEgIdfLfhPoHXlny5pVIJTk9eJQ1r7tRUKerGH+GDoRQhUxkyApoZYcWSGvEA7f/4f+1+87vub18jW5FAIBB8/djVNfv6pogu/p6eC5qTundusoaCifxcB5MKeQ3wlcKqEgFWSmmw91bpAJiNboiDYW6NV1RNVQjPGFMdgoLslVzX1uYVYpUWWrB7Tk5IKlVeh5Mq4oSkJwNx5DJ7/VCdKrV5WkaczxR04ia9+YJTB7d94pbZh2VLEsIr+Drx0JWXN5Zv/e4rssOPfI868LCytcH2i1wVsPcoxAY1E2t/TSS0wacbKoE53Edz9NIaANrXBZs0V9fZGdLGNP/yjpxySFKgQIpjqYRy8boGcHm8SaZNqLBkf4Dv0x1Ihfulk7vpNK0dUiPUFWHJoELfcpq56sbDf/HGL499GDKkJhAIBN8o+NYnO09eclLfulPONqd1d0N181qc3YDbZ3hSCZRCcdlHiflhNpRby3w8g0LSvpZYFpCorGULQxJfltoVlH9NazPwpFpR+awgSrm8aeUwxSIKJEow+0g0dtxcuf2OQuZeO1PxDKPWCk3TaZ54UnbSxFTfrffvmjsom9LXDyV/ghcuNrz8R1+qZsdfkx16ODPdgqG1HVDTsCUTXtXV7AVeFzcWya52g2mhaTi9Pnh1ERIYCpfFqw3C4uZzdg1bX3ASBOEGzhBJNZRLcPDvwS1ZzCWya4swTKIGu8qcZLDNhIofU6mG9N3nzkelCDUFDDaAxavJPPj40f948ycP/gvklJJAIBD8dzH6d3879s/7uurhtWfmGG4a7qsBvTWgoQwailFXQM1FQGYAlLI2s5pbl5WyJDVTBjVF0RPrSaVyqivIPb5yu1vjlctY97m5Vm1Nv/z+wCu1DGIOkWSK/GV7PTGXXiMJ1ASSPVDa1OYZuO1cNjBOS/F2P20IORSe2tdAMZqf+puvafwugF7ZjL5+iML7AsWhh65Y2b/8pD/J9t2+FWN7oKxflwJ7dQNqab5u8OwaTiqDKeThMsdoMU+QgyUBSQSZjx7z1xkEdTcUTfhjcf/cad2wPfyvVAj77jWV2BqcSuDrKhnw8TdMFLxhnJy+Ukk0TZY5dVcR+pTC6g117Bht3frH79v1psc72C9bkUAgEPz3sWPWHFiZ08i535VdUh9F1p6uuar5WPXu9wPRe0BR2XXJDt6GwKXBNVce5EsngKD+xmEyNS95gagydJa0rnmbWzrUlg66Ia0KDnaFdDAuHXxjEJe9u1T17wLIQpW9b4BTMLMGJ2zAulNPWPzQZ2+feky2JCG8gmOAAcr+6vf+d236wK9ne++uodsFtCbWiV83SLoEo230mCfAhlMrgy2O0M7SoH2RhPPrchJBpjkWT2jETF1jCBpJ1TAQsnfTIQZGjB6Dv56QeHgpnAYz3puLtEktvZCQXH/E7tUBdr5dImSZQpMUVqzKMFPnHR/41O43fmJnfpdsRQKBQPA/3x3d92h35wVnN7eceAq2dPdmaBcZjGHyaznH0MgQK+b7hUuklKu+XEdKk+zeQEgrfl1f+xsUV2X3CZ75ZpTGksVyCMBFiBHZfF1PipX1+UYi7XN7OXp7S6kNZbKtkkE33+pJyRCb1gpN7jZP2dKz6vBo77UP7p2ZlE1JCK9gAbz+8b88szGw/A/re29Zx5NHQNpn7RqQhktm8OURtjnNaJ00psGVS1hB2LjEBW3i6ZcYJ2ZVX/bXG0d+oVxRhSe7CKkNUTG2i4wltJyQWROU2yoBBlAplihn7vrHJbO88eicCMp5qDJlv+pEWDKsUF/VHP/cVw793z+5buw/ZQsSCASCbw7awFRrW/fIpa/pvXRpgxe3DtepMIoNW702xEzGJgrXupaUOsB7bGN5kOXGnAyHJRW+SaOZ8n7fpJUi9QOHBrQkpzdYG/xQHMqlEWnhcLBIJCTbE2Kq1A4TOUVX2ccrFYfXUuVYEaFoAysW6XUnbO7NP/C1iRtgzYgCIbwCj2tfgtr6X/6dt9Ynd72G9t5PNn5M22QG7Uz0zlvgm9N8w0MYNDPsWoat79YYDvYFY1DK4w1ZvEwxtcHHi/n6YD/U5gmpz9Mlr9i6YbiE9AbBNii4BCZ2UWNpWDnitEGyKMYER7bqLvmedOf5UoR6pjDYQ1i8sdfcevfkh37lo7v+GuLbFQgEgm8qHh3nvacs61125stq56v9nLXnMuTGxuewixELUZIwSMIOYgNbVC/sPoAqk2le5EgILRJFNQwul9J6VIUAO8tEctkrtGmERCmXl2J6gyfavqYezKWCI/9cSlkvsUrzeZ3/OHNtnwoKaBe0ca3asGrp8L1XPzC5Q7YkIbyCBH9/4wcvaTQXvam258YRnh5n0oZg3LCaYZD29cCuQU0bsGZonaQxhME0hIxcb2PwiQvaxOBwk1QIa+NsEuAQMcYpAU5SF+x3E/N53e3+VBI7n0Mon3DpC1HhTYspYu5uWJAShVe5ehy/wNQzhWYGrNzUxK5D3Zvf+w+P/v7jGjIRKxAIBN98mN13Fwcv/q6BCzdt4tWdXYRuQWSMEzyAoJLGxAPXJuRJLsUutmA9cAt89PzaL8XlhAakLWuIMWPRixuH0JSK1gblVOI4HOeb1iiUR0R/btzv+Lpj+3zWZ5x5G0MooCinQWRkorVBAZkCdEEYbhRDJ57QHLnq/vzq0ZnunGxKQngFAO799M8Mrz7rVX+cHX7gQuy/n6jQFEomDIOMJ7ocfLtsjIsiM2FoLU1i8EkKxpio2BrfsGaVWe0rgH07G6wVwqq5rjwikFdHoCnw16AQh0gaZ3GAG5hLbQvBuuAiyPy8A8LRdIyx8TRYKRVOddlUBoWGIixdXscc1JFPfmLH7/3b/u4tsgUJBALBtwaHjBntm1R84Q/0XTgwm/e1jhLndn9BsfAdpSEydgpqOKdHCggqbLQGcOLfVcFAG5XZNH4sKL+V5jUkhNUrs0ohKarwNgSf5pD8lwzNKa/QJsQ2DLh58hv2TamfN7E0qEi+uauxZimvP3HTorErbx6/DQuVigqE8L7Q8Df/7+2vqRn+rWzn1X08N+UiyELGmLMymKicahNSGoz2BRImpDRoYwJhDe1rSZJCnH8zzoOb1gubpBiCypeJQlyD9fGWB8+YDULqN6hMdikqAj6uLIDiAITnwFlQBkzIPKyRwqIBhb4lva3rrnrq7956y8QHIP4ogUAg+FaCb3uy8+SlZw6uOXErnW12Fei0FTQrKiXsIFajlU7uOSuDQrmgIii8qTIMO0Bm1Vkq5fIq5QfgOCqulJYRlYfWgLQaGDH+PSmoKBVJuPdn5+7SaDPEOEyVEGH3PXPkNyNC5lIbMudn7kFRO2Fj7YS5Tv/td+2Y3iubkhDeF/bR811vO35w7dY/zvbdeDIffBQomElroqrxliPBtQqvDlXBxphkMM1n8/rkhsTS4L29/nb4nF1PTE3Zw+u8wkyJf9dZG3zhhDHp8Blc65pXepFEjlFMbEjUgDLscpP2mGd+UI0I/TXCyKo+fnzH1Efe/LG9b58CZmQLEggEgm852pP354cv/L7+S1YNF8vm9hJ1C0D7WQ7XwOajJDmxqAGc9PZSuXpYqRDuEGPIqFwu4csmiGN8mUqri51lIlFdoch5bb2FoZymoJBc760S3gbhM359fnC1qc2R5SyQXUt+M/daWUiHIHBusGxQLz5hcz+976qxr0FmTYTwvmAPmwFVe8cf/GLWOfqztPNrGdodkDFEjmgG0usH09iSWw6qriWuWiPUCGv2zWrkiiDIXe/KHthHlZk4tBbKIygkNvjoMg4VwsZ5fCMhZjel5lXiMOCG8hF/VIDdwIIjztVSCX80jaTv3A4CKPQQsHJVL8bb+u73/vv2N908o3fLFiQQCATfHjwxVRzc2Fsb2Prdzf/P3nvHW5Jd1cFrn6obXujXOUx3T44aJZQjkkAWQYhgMpgf2GCCgQ8wSEgiydjYQgghISFsMCBjIYMxAoERsowEyjmMZhRGMz2xe6Z7Ovfr7hfurbP398fZ+5xTt1vYgDDq7r3md+e9d0Pdqrqv+q1atfZaT28Odu3aciNTDpSz2i3XXZloFjao+kedquazUE1r9NTaKr2BJKvAgtmYsNS8hlA1pNnjUqvAVKVCUJUAgV4UWbZCIJHsJtcThxxBZgNqIZQBNgqUyK+VbpCgpVAI9bTDlbvDFTdet+lTf/bBU57Nex5409olgJPv/fFHt+P2n4aDHxzg7LII6+CryqzFA2v5uupyyOQXSfHNzWqs+btVUQRzSlHQs+6uIquJ7NYVwugTXY0jyxm/sBY0HUiTshxUKQ0WdTZrWLJ0h2TwCsXGYP846hLqoQAKwIAImza2iMNw8h3vu+9Vbzg0+bT/9jgcDsf/U8Tf/I3jf3TbHc2HNz+pwdJcpFHQtjUCWgCtNbBRKgZqVL1rCKmFTaPDmlD8ro1WxDd2gzW2odwXKD+n1ecEtRA0vSE2FHKqg2fpVkeHJS9voy1tmazCWt0ELUSXXda7eH3tWmQpp6Dc3KZRbDqzMpWAk2cbrB1d3fbsh4cfvvnK+V3+a3QuXOG9yPG+f7137spv/eGfbpbvex7u/WDANBJVtWaUDLWpMlg0bkwH1JgtnYHVswtVbUOu9bV+iggjy5TLJbjK7c1EOr91KZSwoolcwli3pHHl3a1iyQAbZLPGNSBNulFWhEGauSuUteB0lhfypCsRITRAQwGLI2Dj1rb7+McPve5Ff3r011eBif8GORwOx/9bHAVObDzK8sSvWfzi+ZVu7uxDQaZMZAPLFimZpzgICFT0u5J5W5U8wHJ5Q1J9M3kNJUMXkkonLGtXX5ftA0iJPoXQluEzksqfWycumG0uUM+y0JptoWdjUFJMlAl0yoRP69E2ar1DGq622nsKQBsCZMq4bAvvefiNm5ff8I4T7/HfJCe8lxR+7ff+7TMHS1ufH+5952acOp7qu9XCUPJ2gxJZaK5uUnSjfrUBtWgkVxMZemQWOv9m7ghRX68tlylX/mbVV728MjPsJmqJqD28NuM6+7i1raXLXPoPoAU4AJnm1peTSC8dpQgZQhsC5hrC9u0tDh5Zffcr/ut9L/pUxEP+2+NwOBz/OHj/vZMDT71x7otufiLdOLmTaW3SpIbObFCoM3LTv/R16kEwy4ElKYQ6B9dUYPXYmi83pPKhelgs5MEzSSTVlFoKWVU2AtwocbUBswCq5kNsXkTyVcWyrkkhbmCKdLWsrEIXNToEU7cri0NIA3sjdO2ePeGqyXTw7g/tW/EozQpuabiIcfC/Pmqhuezq78bx2/fi+APJp88lAgxCWdk1pZSj1fpqBTADnfl4s3c3dZ1HNnWXsg1CKv+tVQ3b2zHUugD0bRTqxyqBCiW1oczSqa84pzdgJm+33vJSRml9ain5gaoSivIPYEOQjRsIazE+8NZ3Hvqlt6/DA7wdDofjHxdHX/9by791hMN92x8VMd8wRg0wCoJhEAyCYEAot5BuLREGIdkV2gYYBEqP5eckVbRVEtqqjSHdB7SBk10iJJtBq68b9jy0ap+ol9cQ2iYprS0Ffbxajq2f3gZky5e8Hkm9NasFYQDKlodkw2A0YH1cMnluSBDU4nfyZIPhmbVrvuufLHw3gJH/GhW4wnsR4+de/eLnjEfjF4R73rMgp08jy7AlakH9tZxtCxzVthAFMTI4ci9hwawNuTiCLWWhiiFj1ja1dNEpk1auLAxZ5VVl1rJ2c0RZxctRVN2i8uqkrj6HWKrBNR1OSJ3DgObslhpH6yYHBiFgYQha2ha6j95y/Nd/7G3HfgdpFR0Oh8Pxj4jPHJ0e+KLtg6se9YzmCd29kSarbU/OsEivcuWuxHoRAQ2oSjao1FAjkKEk9AQqg2EhlFrf7AMOlFRdqlVd8woHNCgJCoHMc0wgLYmw9UrPCfq99BRgI9H2s6UxBCPKFDJRHyjpzaS6eo8BC+3cieuv2LXpU3/xseXP+m/SBU54H33lxk0/+cIv2/vAvUcWjpxYW/aPso+P/OLjNu790ue+qDnymSfhgTshHYRYiGqya1XBeTCt8u4ygzspdcG97F2tEjbCbINm0r/lx7jEjbGSWWbOmbmJwYaczmBE1yZwi5dX+kquWilyDw6VeN66XDho+XqopmUb/cdr1Ai2bwcePLzyrle+cf/P3ruG4/7b43A4HF8QmB7dNz329GeMnnbZ1m776oEWkZvsjQ3WVlbV8JpdobYPJM8sKuIrZYBMf24zAbXhtjT0NrDYShs8a6Sv9Iagj0kePGszmUYejGv1/jRkl1RkI7atvlcmvkHUn0uZODe1Ck1GdAkDiKrFhNbsEkzYMh/nduxpl/74PafeenqCVf9VuoAJ77QZXPMrr/iqf/akx1719Nf/wcfeC8+d6+Flv/WvnzcaDf91c/eH53H2LMjiEZjToBqXwodeZbDm7ZqHN8ZCeDvz7dpXhGxZyItXy4MVUmT1F6jKJ6iot5rgkJTcKpEBfdtD4bgzSq4SY0BAokUToVgZ0qBCHQlTnUkTYcsSIAM+/Ka/eOBnXn9f90H/zXE4HI4vHNx/lh+6Ak37hGfTFzdHMJystPmffaKSXdsEFJXV0hYyWWQMQlDiKWibUF5T/U0wG0IIlpqQSGUw4qsDawMVTFr10g6q4bI2KHlFsTK0UNIdLJmhqM3tjE2ip/ZS2Y5BANomEetBAwxURR6QkWLpvT9NBTt38p5rrtr00B+9b/nD/pt0ARPe1dXJsZf90pd/7XUP2/AdX/KUh8mb3/CRu1a8IAAAcM8rr9y09Yuf9+LBsbseLw/elTLCGKAcm2DDZVISGWL9/QzxjZK8u5xiySxdIVoOr9j9tdWh2BRYK4ZF/b42ZVuIrvmGZ6LHrCaYURFfQoQU5ZdQUhoIkJBeT5ByrUvQDwNX/9b8ULBxa9N99Lbj//HH337yN+Ftag6Hw/GFBn7fpyb3PfeLFx575RVy3fr+BiIhV/D2rQnlMn9jCqgRUP25eGmp8vVKuZ+S57eh5Nstimr1XEpfzSts/uGGao+wYEjV/U1RZwdB/b4kxddLaX1SEgMwVCtEIrWS3zt5lqufA6fnKmlOxJwRhLBh0A127hndsLw2fNfH7vYBtgvZwxt++kVf98+Hxz/1hN07+AlPfMYj9nzozfd8+uhkcuxS/1B/4bXP/6eD0cL3h3s/vIiza0AESGuCk5WhT3ZLk5r6dis/L/cUYMnZuxGAREnkM3t3zROcVFugTnRICjDycBty2YTyWvX5GrmVKoNXcoVkqilGYcBic5elY1Ky8NsvmSj1jAHDINi5s8FDJ9fe+/I/vP9n7l/HMf+74nA4HF94mAJndnKYPunZg2fNnZL57kyjcWGil/ptYKwMhyWCKWibRB6HgRNZbHSYrSmksW2SemrPH9hQnN5ny0pkVjBs9Hk1YdX3HTY1ibblQMmvkW4pQ3YhrUtL1fs09XMorWtFkPP62WszmWYlzeoh7oCdO3nLwvYlev3bj78Vl/h8yoVMeNsX/dQ3fsfwgbtuaPZ9bHT5I7c84mnPvXH3wfcd+cgdx86evFQ/0Ftf+sjNu770eS8ZHPnsY+TQfZBOQDFWJttS3dtTeGtbQ5wZSEMaZIsaEdZpm1oirVo4YZm6VgusSQtVY7F6brUhp2dr4PxzTmuoWtMs4SEruRJmLA0M1P3kKIHd0Jac1Jaj+YeBsGUDoV3Aibe87cC/+d19U88rdDgcji9gvPuO6QPf/OzRo664HDd3DxTCmxISEpEdNMCwTSRw2CZSOGxECWO6b6hEdtgkZXRYfx8Eo0b0Pn2eEctWEmkOoqSW9Xkp2WHYVOkR1fPsvmFTkdSQljWsEyeCYNhQ2oYm5tfaurUhpVQMbN0yueZEvInLezdG7AljTLD98tHeDhs/9P7PnLr3Uv4dai/gdY9EwzVICz7RyeCTt7ePuvGKb3jp656ycNWLP/Qzr3nXgx+/FD/Qy7/pG58VuuUn46G7QFMWRCZwKpiQ3JBWCK5oY1q0+9W+kPN1xSwNRcVN5RLFrxtzgkOSalPVMJeYshniyyikOym4oYoYS41rALJFIpdNKMkVYSiXTY4FJnUuMLiqEeZMgHW0TXMRxy1jcVsrn/zkyT99zfvP/rn/KXE4HI4veJx88190r7/xB9tnbdrTbTv7QIOp/j3qVEiJVepP+RtlVjvk72HijEVgopobkZL3bnMn6c+PRnjmORJLeJ/p+swB8DqZQrOxmfp3DCk3V7ShNFUhi/6tkhSbKcmaRyG9IkCvVELTG4jV1iHZw2teYvMRT04JNm05u+ufPWfrd73ijfggcOkOsLUX9upTgBAQA+Q0MPjk/eHmh+1+7g+9/PEL4d9/9IW/+mcPXFJDSLe+9OmbF3Zf9+20/+NbZPlEPUmmVoZEFs8ZTGNJCQ1R7QeREjmOUYfURKuF9blc6oBjlcCA7OstFcPJ0kA5nUEqstsbUqsUXcCyfKt/bErkrpZL6D9SRnarf1HSoBryP0yQ9K8EQdCCsHVrg9MrfPt/e/OB1x5x37fD4XBcEHjFH5x+13O/dv6dj3v49BuaM0DsGhEQpYx3nSWB2vSkWPCM+CIlDIkwqBeZifI3zCQS5ZrVlcUk4BBJ/rtFmjRESo6zNw+lAQ4VL852O/2/vlr/cIVEeHvEl/N8ilUOE0E0zowCuFQnW0xaILEG0RAiAhHk6CrdfMXKl/3Wj930xf/yVbf/bye8Fx6EIOtpGAuEaYB0AfjEQdxw045n/vi/fcKvzIfBT730Tfe+81L5MK/4luc9p5muPpsO30PogJzKYART+nYG6eXoSmlO46TOMoK2odUlENKLIcuqbVUQYWRYsnd3huxCh9NynmL6R4qrM2Q555RZcqUwbBmWQQYbUusXUQQqrw8aT7YwZgwWR/yedx/+vTcew0f9T4jD4XBcGDgFnHzzW/G7D/vR8Mz5Z61sG5wepnAxKxVimRkSmfkjBQEikyiDzWIL9fIu81+boq1JJqwlBVjK3yArM8psVtD7E5cf1ShOsp/r96EsAhEDEqEzL5L/yhEAkjScQlZpbH8Xg2Wxoeoo1q9hgNGc7H7GE+d+9pv+yTW3/4+33X2/E94LjPCC4ipYIB0gJGCB0PoA7SeO0RXXd0/9oZc8/FeGW8PP/vxv3/0WnHPd4eLCJ//zl22Z27r3m8KxT26W06cgOqhGzFXebhlWy81lZm+I3CO/Mau5SnRB6uMtbWuZ6Gr4Q0peoN6/L6y+XaAmxGoykHRum87Ei23BLiNJJrrVPxT5Hyg7k6bq36RQ/nHK6QzIfeWDAGzd0eLBB89+8PffcfC/Xey/Ew6Hw3Gx4SX/5aG3PeUpu151/eXh65l4PkrbQQZMFARE6U+JgHS0Okm6EBFiIhagTT4+SsqJiHrmBAIhSvdYOShUDWaEyNRonntHkKk12ItJvYkMsxCISRrKwfDp/wHoKIQojBCFAqULlSRCRCSRQUGEKCRHYKo4RgSJTa0kv14gMBBIhAIJBQRpBAgSE22nruGIRqIEjmgFoTkduVmddAFrq/jMjm2D7lL93bmgLQ1CcQpmxCkj/RcIIugmQZpbT9Cem/ixP/DDN/5yGA7pJf/x9jdfzB/kzi9+5jNa6p6Bg3cAUUCcblJl4cbImqtraQzIQ2qxzuEVKmSXUX62EgrNzuWawKpaDBgBToptih7jqq7YhtCo59U19ZYhIAS9LIVsYciXmkTPjMXOeqVcMtJmGkLyPhHZlaQ0vrZhHqCGTrz7fQd/7Z2ncK//6XA4HI4LDqtf9v2HfhXAGxKPzIVr9pdCZr6Xmcc/12Oz9xvpxcz7RHzuCEtbvgUC1MvudHl0nlt9v8yIMX0ZuKxTA+RZ7Xpeu153BjDRm+h6rzvhvQAReCLCEdN1EaHULpt8N0JTNDK9ZRk7b4gP+8Hvv/blwwGGL3717W/CRajq/cbzML9h95XfHE7dtUNOnU4xZKLsNKoqGi1JQcknp8iwGOv2Mxtgqy0MBBZWVVeTGqRWcZV2CmUfbRoeUIKLRKAzsa2rhS2SzAYDhIrBXyR7ovKAmx39vX++8olvL76M8hAAIQgwboAt2xrsu+fUX//2B87+hf/NcDgcjgsWZ+DzF45LivC2U4IAcSrEYERrL6AACKgLDeKnz2LLFA/7vu+57uWj+eHij//irf8NF1nBwFe9+Mef0kKehgfvgExZKDIhGrGF2hZM0eWemiu5Mli9QnnQTEoKgw22SbFF1C1tQElu6GXyojxPYBYqUusD66krKeHV3F0lrtnddA7ZtYGAkF5HVaWwneBKmnAFEhduCdiyibC+tv7g/37HA795H3DSD32Hw+FwOJzwXhjg9Ua6DtzpNQa2wSe9rE2CLjSIt5/FJpZr/8V3XP3SgLDhx37xlv8CYOVi+ABf910Yb7nxi76FTh7YI8cOg6zhQW+lMpjAHFOZRCwRZDl6rLYsMNBp3Ji1q0W1Mphfl3vElxA5mREstzfZoordQTSuzCLFhEJWd3MMjP4IjZYBKgJMGkeWTnWy6huC/oxil7LrTqRTq6OBYONGwgc/tvzmX/1s/Cs/7B0Oh8PhcMJ74fBd6YIIo5sKIonm73GqHSSCkCAwIKGRk7evYrE7uue7vvPafzecH+38wZ/74CtxESh9z/qOH33McDx6Trjns41MO53w1BgyU1wtGoxLUoMpvKbexpyvy7kKmLkQ4qTQpmUwLO6l5PFaMkMulajVXSG1L3AeOJMcOWY+XlN6cR5F16wPltcrxbKg6jARaRQZ51wy0p7xbZsIx5Yn9/75B4/9VwBTP+wdDofD4XDCe+EgMkkHdBGIlEgdiMASlQwROBCCgFgaLO9blQ18aMt3fPOVz984H3b8y+e//9+tAg9eqJv/h3sxt+3mx3wlndq/G8cfBEVISt6WqiTCBtO4+HYZiMxaMCGIsVgf0s91SkNVSqEKeowaI8alXY1RkVtLgVCiKiwQsiixOntXVLWlmTDvQnprH2+xLdRe3ZBJs6m6ifymGLK5oWBhqZ2+591Hfv/393cf9EPe4XA4HI5LD+GCXvuuI3DMamMUwlQJWhcFnZK3LgJTBiaxwfJda2g+un/+a5+3+7vf8BtP+5XrgWsu1M1//K9+/w3jpblvDIc/O5S1CcwoK5U3N6uzWa0trWjRkhYqe0PU/WePmZXBYsgia60wp3xdDX5J5JWrEG+U5Abz73KV01vKJghgKoNwtv55OZSfZ49nxVcAgAESnVtLJzyk1TQNBWzb0uDgkbXP/v77T70Bru46HA6Hw+GE94JDjElNBHIVbmRGBNAJo2NBxyi3CJpwI6fvnyC+f//wy5+24xtf+3vPesWTtg2vvwC3nrY+8hFf0q4duRZH9wMREBYSlkIqc10wg0FVJFml4EbKxLjLubtVKYWk2DJThq3BJlYDbFEJsBHSdF9iv0IoSq+mPpjNItskxFpyOBPc1KKWIh2kDg+nYqEAFeKbfhZoojgCAYsjwWAcpx+49fgfvffE9HY/3B0Oh8PhcMJ7Aa58x8KJzAlISZemCujQVSK7gq4DplEwjUKTGHD2YMTkPfubp9+88ete8ZvPfO3Tdy3efCFt+/tf+KQrx9u2fQ2O7RvyyqrKscmbkAgl9VIYjPzGKPmrlU9ELZoow22Ejqnk8iJVCEcrkVC1NmrphJHSnudXP4uUDmHDZsW7mwfclBTXFgbrQu/1q5nKq1GFJFS6yq2cUdMZKBBaEmzdTnjg8Ponfvdtx38PF1kyh8PhcDgcjkuE8CIy6aCT5GEr9Ile1Mv0HTOmEZh26bYeCWcOR5x95/143K7Bc179u8947T/9ok2PvlA2/fpv+YZntGHti/DQPaDOqsuUjGYrA+d631ipt53l7MaSwpD3mXCqE1blNnuBlVAKV/3jSjqtx5xJK4UR0ucA6ber5YriKgo52yFKhTFkplh4pkqYcpVjLhtOdJpCsjRQwMIYaJo4fd9Hjr3xU8Bdfqg7HA6Hw+GE98KEXnMXChBqwAjWs6CX3ZPCO2VBFwXTyJh0jMlUMJkI1mLA6ZPAyXc9gJsGk2f9+1c99bXf+aV7n/iFvtl//V0bNy1dueurcfzuzXLqZCpsUMmV2SrJTK1FIrGRsy3BBtAiF5U21Qabh7dEknGV2Rul7+eFJHWdofexxZZxjiSD+mmzf1cZqmX9ZgWXUphY6XOUmcIJyaNp0iuo0ffQNjWCqrubgQMPrt365o8s/5Ef5g6Hw+FwOOG9cPlunIpVzxovsmavKAERkr28U06WhknHWOsY61NgfSpY7wjLp0mOvvsQrpmcftpLfv4Rr/2Rr7v86V/I233Td3zL0wYjPDEcvSsVTajkmsvVIutwmRLbrhpS49qfq8NqWifMaluIWjcs1aAZzBahJxNs5Bczg2hA1cRGlRosM+1siaiWYTYbrANYQm/ADfb56s9kvecWR6afPJEgEGF+DDStTN/34WP/4wPrru46HA6Hw+GE94JGpF61LEpKAMMm/qvUhiiYRmDSCda7RHbXp4RJDHR2rZUH33MMO08uP/4nfvLm17zgm/d8yRfiFv/qdRhtePgjv4JPP7BHjj2EwEJ1oxrqtrPImmBRiGYaYrOWNVTJDKJWBsq1wr0hNZThM1QVwZRTFdSLC6sXTmSWcK4/N91Q92MU9VfZbbJEhHyrQ8nYIsloph6dAhoCtm0hHHjw7G1/euuZN+IirJJ2OBwOh8Nx6RBeopiKJ1KyFYEpXe5OJIqTpcGSG3JqQ7ole4Ng0gmmnWDCRKvTgRz68CnZ/NCpL/rxn7jp11/zQ1c/7wtto7/s5d90w3hp/svCkbsbWZ1AmHJ+GGumLkdTbot3N1b2hFI2wT3VN1YEuPhtgaiKqw2qxezPFUQrmEAomb/ayCZ1aYWdhAhBJKj6a4UVkqPMpFJv+7aGyiJRMsn0sYAQGgDAwghoA08/duvxP/i4q7sOh8PhcDhwwTetTUOAFhxAlUZLbKgHrrLvNHlGSY2kgTSuSwitEGITiNHKoY+clh2PjTd9yz+/+tULS83Sd79033/HF8iU/86bb/oSmpy+Qh56MLH5tAGFbFqmblSfLFeqbqwrhO05abDPXh/Zhshyh0VRhpWklka0lIgBqBJckdC6QIIru0lpVEufFSyhQXQoTZvVCHRe/26gMq8m0PxdAkCCQSBs39rg4JHlT//h+1b+BK7uOhwOh8PhwAUfS6aaLgUtG9C4K6lLFqDDVknRZBZ0IuiE0AlhympziIJJSm+g1TjAoY+votm3fPXXfv3el7/hJTf9iy+Ek4M/+7bLts3t3PPscGz/GGfOIJhsapaGqMNpFjNWkdwoVhiB0rYG5H0Vay+tqbiS4t3ECip6hBaFyKqNBHpioXwUGqNb0huyemuvrSqEtTgiEeJQQieoqLnpTIVnUhxSpTABmBsBwzmJH//0qTd9HNjnh7fD4XA4HA7gwlZ4CcwN2aX1JEoSC+dL7onIUVVy0OdKSR4lcGAw62V7EKQBgVoc+dSqbJ/w7q/4ql0v/e+Lw/lvecGt/wnA5B9rg5/ywm9/VMv8eBy+B9RFiBAhRiW1yFm6MRI4xpysULJ3rS6YyglAldlbVGJUym4ZVCvDZ0ELJaBKK5V0CPP7lilCQELPX533v5HjHn+l4gPWMgkGaaGEJjRYsxqVpIZAkK2biY4eW7vjrR869UY/tB0Oh8PhcBgu8KE1DiycN0WsCKG6BF8u4ZdUgeTrlbqBTQfa0m0SBesRWI8tHbljHfzJk9u+/Eu3/PybXvlFLwKw6R9jS19yM4bj7Zd/RTh9cCdOHIdEgDgNmUWNH4uRETV+jLNfmbVRTePJWPLjuYmN0SuNYGthY5RWNPPjii0HEKsZluLX5cqKYBaS9LqSs5tORlC9n+QTlL5vl/RzrZTgxIFzXi9Ryt8dDYQW5oVv+cTh//m2s/iMH9oOh8PhcDguBsJLEG6I8nQ/AQQhypJhj3hpq1gmdBqr1WkagZHfaSeYdsBkCqx3wFps5Ni+TtY/enzTs5+97YVv++0n/uzNwK7/1xv7VT/85VePF8ZfHI7d28jqBBRFpAMkSo4Xk1iKHdLAGkrsmA6uRY0nk96AmpZTSCLP0cgvW4VwWp6YF5oox49BLSQpVUFtDzlCrFghBPY60iE3HWID0v3VfUVR5uzplZzZm5ZPAlWD0/dbNhKOH1/Z/5aPnf5jAJ0f2g6Hw+FwOC4GwguQBImmFLKIcD8jViyBQPNgYUNZVkwh1Vdk1Xeq6Q1r04C1KdFK19CRe0SW33Vo/vGP2/Ajv/Y7T3zlF2/E1f8vN/WKpz3huWH95E04eggU08SYaC1wLpUQLY3oBJGjKrPm2eUqb1c9vWzJC+p37qm8qXyi5OtKUWxVJU7+6LQOdbJCyeglsCYy1G1rsKphvQ85t7e6oSRu1CcyKf5Mep0Tw0YwN8ey7+6VP/2L4/iYH9YOh8PhcDguHsKLogACyeaZLtdzqaqlehiLemUInIfZ0qX/KZeSikkkrHeMtY6wMiWsdA0duZ/k+F8dah/zRUvf8h9e/YTf+obdg8f8v9jK//w9e7cs7d7+nLD84CY+syISrTpZit/WsnQj9+PHIrRQQskwazuaPs6WtVsvq6oBjrkIgipirO1sSMuGzHiAoUNpQoAk/3Ss8nYtz7cUVEhRgavaYjbVt44lIyW/ynhJgKUNjDjpDv7lB0/8EYCpH9YOh8PhcDguJsJLdmHcFETK9bRUxbXaxfBymdyIFLOURAEljamkgtFFYNKl29pUsBoDjj/Y4PBbH6RH3zj+0hf+8iN+/RtuHD3rH3orn/x1z3zUoJ08CofvByYMYtKyB0A4wpRe4b5anaLHYrYupLixRHY7LukVZvHoVO2Olbc2e3bVthBFSuZxreyq4mpWB7MmRKCqAk6/ckZsgWI76dXl5Ttg8Q05wgyClD2M9J5NEGza2Mi995156xsOdh/xQ9rhcDgcDsdFRXiDSCgFBKhIGvV+zjaHKp83kUUuPlZrFFPS2MWk+E7ZCiqAtU5oNUJOHGlw/1uO4IZdgyf/1Euuf80/f8T8cytG93nHzuuu+opw5vh2nDiZyuWYewNnsU5X4BK/xkpqO/PwRt02s3lU2btsqi2T2h7KkF8dXSaq5tZ1wj0LiSBHkDELIEGfr+urNW3WupbSHuwz4tzEZt1sXJ2cVDQ4q7wb5wOw3h1+1y1nfx/Aqh/SDofD4XA4LirCCy6+UJFSZytKngQo1bpIEq6NPkUjdFqmEHMjm0V8JYLYRW1m64BpR5h0RGuR5OTJVu75y9O4ZmP7iH/9s9f+p+9+0sav/4fYxD/5/iuvWtq+7Wnh2INDWVsHCZNl6aYhvJKgkIl9VS5hUWWJ/FImtzHvu1IuEe2EgGOuDo5VcQdma4qtxpnSiUId/ZbtCtn7qw6HullNpFhPkBrYiqKrVhUdaENlcbA4soaALRsIDz40+fh/vf2se3cdDofD4XBcfISXhQmwfNaSE5tRqYIpBaDy8BKX5ZjSC5RaYiWLOa6MU1yZJjjQhANOrzTY98417Bm2l//EC6571Q89ZfO3fr638dHf9pwnNjx5JE4cAaaspFMqYol+xJequiWXt2T0RhteA6qqYMmJFUUhD73li4rXiVyz7tOQh8qES9GE7faSkGH73dIbtFpYUx/se9QDcj27g6YyKM9NHWwAQFgcBoyGWP3AbUf+9DRwzA9nh8PhcDgcFxvhpSCgXFErVF0IRzWcVi6n53xX9btmgkdVMQILWGKJ8VJLwCSy5vNyGmrrQOsd4exqizvfvYotU9n7Yz/9sF/+ua/e+T34PBV6/MSjsLC4Z+8zw8qxRVlehjBJWve0ntEG07IdoeTncmVryDYHoTTAZkUU2RYhvWE1BiHCEi2oUnMpK8KSs3ltGDDkfZ4VXKpJLGW1HflzUGKbPznL17XPE7lCGJo2Z/NqAYRtWwgPHV39zB9+fPUv/FB2OBwOh8NxMRJesFiFF+dq2zzdn5u5TDGcucQulHNgCzmUnGaQLudzUUUZanHQGuIITCNhjQkrkwHuev8K5o6f3fPdP3LdL736Oy///wAM/r7b96Xf+vQ9G7dsfUI4fqjBJIIiiDV1gStbQbExVCpvVaoR1ZsbY79uOarNoV80QaWYore/OKu2RQ2vVGH0rQqs1cbZcqIEmHveXSPHSm5RmteyIIwytEaa0CBEGLbAwhhy274zb70bOOCHssPhcDgcjouS8CYiJEV1tHKCbGWoyVR+QfGPSp8M56dkDyqVwS/19nZsFoek+HZdchqsc4t7PrqOeM+pLd/0PVe+5PUvuOrFADb8fbbtuic/4UsaohvlxNEUdwAUy0IeKFNrAkgrgkuuLjNmhvaQh/JSfJiUwTTzNovAzB5CFZnV13f6uCm/kn22SoxZikVBh85A6J14AOd+LT7f8nM9B1gPyREDWzcQ1tbjA//r48f+HAD7oexwOBwOh+OiJLwBESTUJ0Zcsl1zXICU5rBMBM/Jgq1qdDGT8FDZAqytbGrDbAxMIjBR0rv/kxHLt57Y+BXPu+yFf/oL1/ybDcDWv8u2fdN2LG6/4bpnNCuHl+TMMhAZEiuLganOed2kFzEWmdSfa+1p1spmCnG6L4JzsgVXnl1G8ebGPICmZDRbEzQeLUekqW0BJYs3KeiS64mjRcGdUyMM9DvzUBrbABARiNKvaxuAHVta3H738rv/+gRu9cPY4XA4HA7HRUt4IUym6lJuBDMya8ollUIDFBtDTbZy7BZrRS5L5W1Nl+CjcM6pNf/rVIlvIsCEKROm0uLBOwWHP7Q8//SnbvmhP/nVm/7DlX+HKuJ/8dNffc3cfPNoHLsXWIsikYpiy6Ke3arVTC0XqXxCSg5vzuNlVYGhfl5VapmyRaIsr2x7tjOg8vvCLAwo6q96qIUovw5AjjLrFX4g2S1KjBlBlMzWSq8p9KTG3aT+BmwYE2Kcrn7g9uX/DeCMH8YOh8PhcDguXsLLZUgtF01UloZMoKx8whIGqmGp7FUVW2RF9MxnysVC0ImgA3qWgWksftmOgU4aPHQAcuC9K6NH3zj/3f/l1x72iieO/nZVxJc96jFPGVLci+OHlTUWiwBzaS7jnLJQ1scG7WJlZbDtYFAvvk2EIURaD6ypYGonMJ+u6ACZ1f0ClJVxqI0a+l55v6OkLJRs3RkbQ30ywtK3lQA6oQZk/7UIggh2bArYf3j1gfd8esWLJhwOh8PhcFzchJcBAUlFapE9ulwTKVS+XC4NYsIzSq8pn/ZzBDhqpq8Ncunl+U7SMJsRy+TtBaZqb+g40JHDQe57z2r7sL2jb3vVK2/+tefuHnzR/812PRMYX3XTVV8alh9ckuXTIJWmix0jWRVKcQTn7ODOUhtEwKYKm3Jt9gyhijiTZvJa+oIO7lkiWJXXW6ctpJzjtO11yUfMg3+lqAJV09ps7JhIfdJSEWXNWyOLNCOAEDBqCfMLJLd89vhbbgc+64eww+FwOByOi5rwmppLEoD6MrtU8VbU9+jm6DKuUhvs3qx6akqDXva3y+4MymSQudTwdjrMlklvR5hEwlQIx04E3P3eVbp2Z/vcn3/J1b/+zdePn/F/2qof+tlnP2ZubvQ4nLifZH0iiEogc1MaqZe4xJJ1VcJETlwAaS2wqb8le7eUbvQJrD1P6gSI2uds6nCluuZ2NcwOp1HvhCIK58/JFHRLbrCUBkaoEhpKAYVl+W5dAk6dOnv0nZ9efQuAqR/CDofD4XA4LmrCGyBUx1fVl98LlaXiC4Voa5ddaFdiZoIimd/Ucmcl2yZYSIe47FJ+IX9ROA+OpWY2xrQTTBnUSZDllYF89n3r2L3YPuWnfnL3r/34U4bP+xv2Pd30jKc+oeFTu3H8IWBaKc85OqxU/Vq8WCGoRdHmnOZAxdqQh/i0xlfK8jhvH2WSyxSyrznXBevJgSnHudhDCgnOiRkI6ZOqSjLKPCGVZrU6I9kUYeonbLQEbN5IuOPA2VvfdSJ+0A9fh8PhcDgcFzvhJWFpzIfLXHyuWaWtrA59IlZ+TukBdQ6t9Abfio+1nzQQgRLvpQNsKbVBSa+2sk0ZNGHgzOpA9n2UsbVtH/mvfmDXf3rZ18z/85n9TwDwfddgadOunU9vVw6OZHkZ6HQYLaJYBSIQo6rMWiKRFGaU6mDQTDwZSgQZa1IDU0U0QyHvVaKF1MN76u21JIhMpM02kr295hEOVQUyUj2wrl9OeND1gza3lexfzsQaIJAQFoeEEOLqx/edfROA4374OhwOh8PhuNgJb7IzVLwoZ/BKPRBlJJf7Q1I5oaHEZ4mqoanAgnPrWCaLFDT1ISTva1XNG8WILidbAwu6TjDtBB2Dpgysrrdy1ydaDCejPd/+HTtf9l++fcuPAphDRe2e8+1fvXfr7qXH4vi9ASsTSCTiWJadCzKU+HaVtaG2LdjzetvJ/UzefJ8NqEF6CqylQYhuM0tQv2+VY4yierMqx6UERLI1IX1cxVtiJw+sqrvkE5Z6mWJ9wgAE25YIJ06t3/nWT67+lR+6DofD4XA4Lg3Cq3bRukI458WWKAZYqgAqtTffr8NcdTUxQ2qWVnl9Ky+wKpmlsayoqDErrly8twyasmA9Btx/+xCT4+NtX/Gtu3/uL35k70/eDCzaBm27fudTx4O1y+XwIWDC4I4Ro2boxpK7KzmirPrKnIi6DYwpibc2NdZBPUYVP1YTX0bO50XO3q33bRlUKycJRVUv+7ry6daqusaPsUWQEXKxhVQtbbkhTwN5BUAgyNYl4PZ7lj96P3C3H7oOh8PhcDguDcKr3bVZnRU5J2M3VeLiXFWSKqIM9AgX8+zzLdWBZ1IdkC/fcwQ6SekNnZZUdNnTq8NmAuoEss4kh+9psHJANj3pK3c+/7dfcu3PfQWwBGDusodd/qywfmgoJ06C1c7AXVJ3I0O/r4fYGF0sCQk5six/XxdolGSG7N3lyr6QbQaSW9RitntwVoeLZ7om3+ilZWTPLkjtFSUeTSoFHnoiYm1v9clJUegJS+NA07W19U/ct/ZOAGt+6DocDofD4fi/RXsBr3u6MC619zag39mlCqEpj0SaRVYuwZdM2KTysghIvbtAavhiSfFYNnyFIhZbFkEigUwACRpbIgESEssjEhAFRBbqIskkkhzZD1C3sviIxyz96C/+h2sO8KsOry1s3vh4HP0UsDYFd1YowcbtS1tcRK8FLqm7FjEmeUAsK7uWlFDZD2q/MueBsaTyAhZNVu4vA2o2tafDZVJSLtK+SXuLRSCkQ2j6BMqFEqh2oubtaiYwRCCBQCJgIjQAti8CDx6fPPCOu9Y8e9fhcDgcDsclQ3ghKhfmDNcc8loRs2LrNZbci86qG4itzparbAD7PtlJCYANb6WfjTxSIJAgkbSQlEsG0DCDVEgnCKZECASadBAiwtGDJGHtzPCaHZMX/9K/eUSzZcvCEj51COgEzEFzgFVJjtIvmGBURBg5d7hEi1mOLuXEhpSjK1XertYBcyG7pmijrv6lUO1TmlFyCRJmvLr5e8oEmShtA6jef5JJL9kJRdDXqX+3JWDTXMSHP73yzv1T3OOHrcPhcDgcjkuG8AJFyTT2JZqXWzJjWdVLVJfJqyXYYJSQDlAlVbGwN1IFknJ2bK9EAVaOUFrBmFM1biABEdAhvQexgCKU9EqSgzng8NGAeJp33fi8GzAeisQTJyHRsoDNalARWyuX0AGyZDkgtTgUT240+0IdZ5aHzkoFcMokDonoVpaGRPgpN6llVVaH+fQT0Ha29J5UnVj0yW/aHqSt7rWuCUsiubpniRPpBSUCvmEMdBLPfODO5b8CsOKHrcPhcDgcjkuH8IpIqQ02Ipr6gEkqkkYlMaBctq8aiGvvKVFOC0jfSnWp3gRkqlbBfkzPU+MDkpOBoVfoc5oECEp8CQImCMAdZLrSYMP4aoy7FcjCEqZYRYxcRXWhZ1OQKhJtNuM2l2r0WtCqeDUxIl15mKlKo5AqXxdqUVAHQ65gto3JRR7IOy0PsFF9amJEV7IiLpxUX9tJQpSJsJFyEmD7BuDBwyv3ffgQf8APWYfD4XA4HJcW4WVU5KhKFADAVKKuegNQNWk1YieAkGRCKKKX3zMJLsslIgjzDPFOsmXuUACRSCK9EEqjWdb8xgDF7LMliUDkCBnNYeGymyBH30fNxiF47zZM7z4GnkZVYzkPcIlVHJsXl03llSptwcoypB9XZrXCltDATV623ScUUg6uqcso8WG2v+tviiuhioHrkd2yT3uv1RMKsqxdPamIuu8EggGADWPBJ/atf+QIcJ8fsg6Hw+FwOP62CBf8FmRlk6rBKioe3UyCK7KLEskFVDXEBqIqcqtOfUCp1UUZ/GJVLZU3gkUkCksUksgilnAQRdMbIiPG1MY2iVHWViYY7t2Ldm4OOHIQOHYMg00Bo2s2Q9q2KnmgvtdW1IKg9gau1NuoSRHJ0lFKJur4MeFEpJHrkm179T5Qlc0bsm2hPsmwsmDOucXniSMTG/hTBR6heq++fC1ZXU6ZxwsjQDieve3OU38NrxJ2OBwOh8Nx6RFepbmq0Jba39lkgeTRpeo+CJWsWSlDb5JVS1FlExVpo0yWM+lFGXrrxaLB8m7T82Jd+sCMTgQxRkynjPX1CTZdczMGvAxZPgWsE3B8BcN5YPG6jaA2gLsSqZZb5bJiW9sa+j/nCDJbxyohwewQsbZ0KJmOORJMTxx6+wboRRXX+xkhWROkpFpY7BtXebt5H5tVAnU8nCrEHbB9gXDi9PoDb9/Pt/jh6nA4HA6H45IjvISoZCnlf80WSpQyBKVS5s/NjE0JHFGvHCGTWFTWAHuMC1nT9xERSASJkWZTREUb28RqdiMr8U1RYzGKdNMIGTbYeO21wIn7gbUJhANkEoATE4wGgk3XbUI71yBOGRyLhcHqhVN9rw6mRRs8S3W+kamyOkjVxFb8tGJKLkpmbynX6CvcokNm+blsQ4NV/TJI3Rt9klusJ1I+NxsyzCcrBKgHORDL9o0Bn7ln5U63MzgcDofD4bgkCW/tFM0lE+DKagAwFeKa6nP71geeqcDtWRjqAgpQVdebLvszUvFD1O9Ta1mJ/sq1vdk3q/m2Vg8sjG4ywXBxCVuvupz48N1EHRAYoAjQlMCnOgyDYPt1WzHeMMJ0koomUuMa5cG13veikWYMIPtzq4E3S2KoSybUH4xIufa3b02oyipQWu3SmUchzFmt5WSZgIT8fd4/XNkxgByzkfe9DsctDonQTeNtD65+CMBJP1wdDofD4XBccoSXgOxhtQvsLFTRYCs0sK9WR0G9xrVCdEurmimPtpzassBCiBLAEiQpuSFHGJRL86iGvirSLLXaKeDpFJuu3IPxXABOPgRrGiMdTKMYgDMRg9jhshu2YGn7Arr1iNgVVZe5tjFo81lmt9V7ZcWWqvWkfgIEVVaE2t5RM9wqTWHWCmL7uxBlMfcIqMrkTY0clP26QtX+VlK+ZZFw7PTk2GcOrL3ND1WHw+FwOBx/V7QXw0bUMWOFsIZMnAqhrYguUIbWsv1BbQqc+VhVWlE63Ep0Fhcja+5cS61qQQDWr8KpOYxFQCwIQT3HzJBph50PvxE4exBYXUFvWo6Dqp8BEgXNcILLr98EaQgH7jyZSDdsQM1a2CSruJwzdksNsnAdU1bIMCqlG+ivBursYnuNNahxfe4khVzPBPLWzXeMVNBBZjGhmDzWlBT3QEADwpY5wqfvX/vkLWu4ww9Vh8PhcDgclyLhJRACq71A6ogxsxAYWVOWliO2ssI5o0RaggNJZfGlPGbFsNpcKc5UKoNsBM2apeQXbhBSCoISuwZl6CwEgUTGYNxg+/XXAMf3gyYdiEOOHqMkuSZiTQSJQIgTXHnNEkJD2HfbMXQcgEAp4UDVXmGe8eCe68W1QTazJ3BF/PPQXa3aWrpCNciWBte4xLJZS12OH2ONI0uE2NrqWBjB6oeRlF/bq0p6ZaFhmhsQf+a+5fcAOO6HqsPhcDgcjkuR8IKEyNrG8n1WCiFcKnCzcim94bS6cAJmPchdCtYkVtkT8hV3EWHJZRTpG84tbLlETQRNYsNavctVmoRApowNl23BwrYF4K6PAZHVHhET0WVOKq+ZWi1buFvDFVctIAyAT3/oGNangARVl+vtQ+W3BXpJDIBZQc4Tv0bIj5XHOQ395e2V80S/2fMlE2Sgn9Wb+LCeCOgJQopETgqvnZxsmmuwstIdv+1A9wFUOrLD4XA4HA7H3xYXdixZpMB2Kd9qgfNgVWkKOydpIXta+57bmvQxGEKcrQ7VpX0RIYACaq+r9PJny+tYB9rMUsHZdkHgrsPGKy7D3HxDfOJwqqwQBjEDHEFMoMigqF3CXQRNBbIukBNr2LtnjEc9fRuGLaObdEqY+/XA6b3KEFpWdrPfN9kPakYpPOvLVa8tz6jEBMScxECqJFPP/1uTXala7qxquFQ1S07VIBHavkg4eGTts7edjrf4YepwOBwOh+NSJbyEICRcen97RKuWNFEyX1Fl1NqAGDNylFfeLZYuYH5XpPzc3HimZQtSJRyIVfcqeYtS0gzyaxm5KIJEsPW6K0Arx0BnzpjfQe0MDOEIYQZzKqrgKOimApkCshYgRybYtXWAxz97F+bnCZO1rkpe4BIbVsWO9SPGNLWiPgHozZ6lPN5oBB7SK91gKX3JfE7ZRJ09bBXPIfufgToHOTNiMICWgHkC33N87f0rwEN+mDocDofD4bhUCW9ibISsMNZ3m93AMnVBkn8uiq70XiOY9brmrN2+Yon+JfzZVTLfLKzowQgm6/ro9yBg2/V7gGP7gS7mBgvKZmLLzJU8eMYMxE7QdYJuEtAd7rB1FPDkr9yNTdtbTFemmtUr/eE0loqo19YOKWUdqAsqtGij2u4cbWYJFjlrGDnyola88weEEhuHmb1mBNoGBgkBiwMCx+nqp+45fQvczuBwOBwOh+OSJryIyqeUVBHlWmAGQSjkgoNUVVvKDnpxXJlVUS5XQE2WIVWpBcjUUxEBx4pMVopuJqgStLZXbRZaqtBNI0ZLc9i0axPk2GEgEkiSsgwOmqZQbARRyyY6FkwZmEZg0gGTScDqYcaGqeDpX7EXO68aY31liq7jVHRRl0HIjJ2jzuCdrQTWxyJzqioWqmwLqEis5Lrl3OJm+1jQ2yflvor0I50cRCXRkVm2jIFTZycPffTg9HY/RB0Oh8PhcFzShJeTJJia0jCTpYuikgLoEdFSLEF9n2q2JkAb1ShX9VLO4oWkIgXk/F9TbyVbI0wJ1e9ZcvJCutQPdOsRG6/YhsGgA06dgE61ZZWXNZ0hlVtYUYWg49TW1sUkCk87YDoNWD3CGJ6c4BnP3o1rb17E2tkOcZqSIJIyzNmGwKIDd9qswTm2DLmwIxNZCuirtEUpN6JbJ12YhYGt1hiUPMJU5RgbuSYlzGQZykAA0dZxwIHDq3fcD9zth6jD4XA4HI6/Ly7sHF5VRHNMlua8ivL4bG2QouBWLy5tbDmyDH1iRzmyIT8XZcn1oiAkxr7THVSsD/puYBEEjeyKkyk2X3UZ2m4NsrIOSzuw5aXqXiOqIVsbOKurUVcjpKiDAExPMIaTNTztaTvQDFp89EMn0AwbSIPesss2Uh1IUZrPMiyNQfL5kaDkFaMixmnRlspQZfrm6AtbXEqwSD9qFBmnlAlAMATQEMs9x9c/BW9XczgcDofD4YRXGZrZGiy/VulUbkcTjeuqcnVZSWlVy5aiwCixNNIIsJSvS2aNkFzNVmhzeblmzlJ9uZ4sh7by/rKgaQhbr7oMOLtMWJ+CpAFUITZFlysPb10NbGqs5eAKUmgEERBPAbFbxZOftBnNkPD+9xwDtQ2oCVVahKrSlJRqm2AzO4dAqjQJJdUoBLaOeDN7SCbR0GzeGVAur5AcAVe4tuYIE7BhCEzXutP3HF//6LlnFg6Hw+FwOByXGOEVTo7dUvubVN46GaAomdRvZONUgCDZdkCaB5uer7RXSStBxOgaV8UKRf2larBNIAhC+XmlnU3fq2OM5obYuHcbcPwAoENmJLX1otQBsyYe5OQDriLOdF1Jh+ACAd1poLv3LJ74mCW0LfCOvzoKahqEQagYa789rSbwmfhKP7tXbNIOpniHKr2hn8NLRDnTN+0bzicOoWqqI2uzCwQSYOMQODOJh/YdnX7KD0+Hw+FwOByXPOFNJb5QBwGVtrWKlOEcTie5oMFiyXJCwUy0maUHSFWekBwL0lu+fTXCbF+rNdT7lUx2jOGmMTZvW4Tcehzg1DoGkeIDtirgauisU2U2VjFozIyeyk1ACIR4pkG3bwWPvmkB7bDB29/6EKZrjGYY+mUa9lqmUq2Mqn/5fCcalc+37JdC6NNi0skHYSbqzEiwUPZepyI6QQBksQ106Hh35x1THPLD0+FwOBwOx+cDF3hKg+mslBXeHH9ljgVTa7mkKaC6tI+KkEnF8noxvpWSWoixkT1TlUt8WM+/WhNpXT+eRmzcuRFzwwg5vZybIPL65fKKNGAWQarwprQGZkpDbMyIUdBFRtdx/jqdRkyiYHUl4Pi+NTzsqjG+6ut2YTQQrK9FgC36rESHSfYdF8tBSbRAan2TyrYglmQh1XCeepgpzLS7Ua51zqS39xmk1RgQaNwE2X9sZR/cv+twOBwOh8MJL0g6DqgLEXrlEv2osEzuKuUyt4cBPRUXQNXYZjXE+jxW8sYhEU8p9gIWyuTYbBWF4Ok6MNB1EVuu3QmsniZamaiyK7n8IkeGcdUcx6zvoUUURng5goXRCaNjxpQZXRR0HWO9A1bXAg5/dhVXbGrwT79+FzYtAOurEZy9HdDvMeNf6O8MqSuEGVWeb7FtZGuDSNU0d246hr0dKssEM7DQAESyds/xtVsATPzwdDgcDofDcakT3kIme9NUUlkayFpri2+1GrYqnV/SSyPgzPrM+6uapNjzkVkz5dclrZOrx2oCXV/u5y5i+1XbgOUTwCQWOwMkNatJ1VBmBJOoKn6wiDJBFKSvrGUUnWDaMaZRECMw6QTrk4CD+9axkYBv+uY92L1jgPWzHaSTbGoW9BMaerm8VPY1WyWwlOfU/RT9ZIqyD4hIf93SdF3Ry0lTHgQbBoSzZ7vDnz2yfqcfmg6Hw+FwOJzwAgQSsQQEs7Ka79UyZi3IoVh1lcTO2A9qzsxcqnRJmWBdy8vMYHDOyeUcxZVUXuZa7URWnE1NbUcB2/ZuAk4cRy13CnNRTK3RrCpqqBvXbHgtMifCG6UQ35hI7/q0w7QTTCNjMm3w0H0RdHKCb/jGvbju2nmsraZWNuSKZFOjOTP7c1rnTJVVD3Ha+ZVyq9m90mtd4167G6Tf9sa6vI0jwtEz6/vvWsP9fmg6HA6Hw+FwwptCxKSfJFDrlJR/ysUKxbiAWrEt6m+lSgIz1buU28TMk8r5NZKLKgBLdaD8TjkjGILYRSzuWMTipnlg+XQa3lLSW8eWCVcxZMIaU1aG1kpcGYGZ0DEwjRFdjJiyqrxdxKSLWJ8yph1jEgmHH2Ss7D+Nr/3q3XjkIzdgdaVD11XREJUnN+8abQTmihSzbbmU6DJbBHHSui1tt7csI85UR5kJAgQDIhxZmd6+Bhz1Q9PhcDgcDsfnCxdySgNFARH1ldRZqy7VBLauus2uU+pdzC92B8qUTWME8oKqAK4qCaK2PEhWR1MUl9kGAJ4ylrYvYW4E4PRKTkQo60aquFKKGjOF2pRerobjkH6OWf21eDbu5eUGIkQIqAEaIhw7wphOj+O5X7YN8/PAe993GmHYoGlCKoCohu2globeiQVVEWxM5wz7pSa3dDIQqgg0S6zATHkFhDBuGJjy9IEz3R0A1vzQdDgcDofD4YQXkCDCkpu8WL8Wn25WJLNftwymMarn5qG00gAWpVBiy/E1Qiw9z2rI7JAoEV1WU2sgyskHpC1j3EVs3LmAEa1CVtYASfmznKPISvZuuZXmsqjqqiU1dDrMJlUhRd2YlhPCADQSwCQIIeDECaD75El8yZMWsLgQ8Na3nYIwIQyg+cGSkxag5J+1UU7qtjZUyi2p/5ks9q3sJzLVm0omL1OJcptvAzrm1UMn1+6CF044HA6Hw+FwwmuEK8cLZHXTKoRTzJY2eqlqmpVfa0NDsg9YDTBnhVXfgJCqi+v3pPwA0Mv75WyNSI+mN6lLGKyDd+ueTcDqGWAaQdxkjy7q1AP7WdeLpcSWpaQI9QtXkWhgrUpGUV4T4U3ryiKgAAQGmgAsn2oxvXUdj7t5hMUNW/Gnf3ock/WAdhhAStxL8JtkpVs0kJhBIB1ASyS70srNsqD7mnofHIq4q5/QfBPozJSX9x9ffdAPS4fD4XA4HJ9PXNgpDVbfKyVvIZHWWKwNqtSy+kallyWLnDDAMltNIdWV96obGFV7mzJT0l0p2cdalN5iBVDyGAhb9i4By2eSFwFFlWVJebeirJU1mkxSNEMvBozNvmCPCxCF8tAcS0l7iDbMppFlU2ZMI2EiwOnVFvd+Yorrtgd86zdvx/yAsbYWIbH0F1tEmoicY/9gZh3iqxR1qdTwXuNdlYNc5SUDhPkQsLwaH9i/ioN+WDocDofD4XDCW8MitYyAwobLLAChqJTpUvrMpfZMcUueLKPyzQIlKoxK0UTdplbKIqRfNsFKhpXUMQMNCbbsnAdOLxOiktdMdkuGr2QrQyHkkiuGi2UDqIovoMtSS0aqJLZbiilLsWWCaRRMI2EqhJXpAPfeNsWuOcI/+47LsHWJsLYa0wtZsnJep2CwcL9prTJR5CC3anCPcb7Wu5Tm0AA0bAUnzk72nfSBNYfD4XA4HE54a67LVeFEHQSbZFuSc4fRSpVwvxY401+paVldtxvU93ue9cC55RU9fytK+sJorsGGTS1wdjXn/yLXIsuM/9iqhpGJsRFJzgq2El0t0Yjol2HY65LCGxGlEN8YNc4sAms8xH2fmWJpOsV3f9cuXL2nwcrZDtGU3l7tMvXqgm2jqR4YlNr+IDnZIavjur8igAYAhKYn16d3AFjxw9LhcDgcDocTXkNEsTVAKkImdWADZvMa0pAaVXYFynW+s+pusibopfyZS/Qg6lkhyPRjHVZLyqs+hwXcMTbvWMBoIMDqelZvY62UshHZko2bIsnScBoY52bz6o2hcWZRchRbZEGXld4GU05FFdPImETBdJrye6csWOMG990ZEQ+t4Lu+bRse+6gxVlc6xE762blcmDyzxqYJga1YIvugpRoknEl6kPQZEIBhACadnD6xLnfAB9YcDofD4XB8nnFBD62lzKvSYJYGxcwvGvqRX9XzMkFWdhWtEIFCGW5Lrz+nW00yOa4V4lr5nSXXkmfc4jRi42WLaJkh6x2Iks0BlhPMcp6iCavxrdRc5irVIZSf82Bb8vOmbYPaPjTuLNNyQlCbRgTQMIEbQKTFgfs67Fhbwzd/zRYsLp3FX7/7JMKwRWgskpeLr1kH+1JDR1TCqw/lrF1k0ovaCkIBIiLjEGi6zsvHz0wP+CHpcDgcDofDCW+NmGVa5ZSlqaxMrVGPilr1bxkkqxVdmSGuff5allteq2ZelOSGz0V7CTwVbNo+RtOtQqaxVB/X/ceZbNeDXlR9X9ZFJOXrGnFnTmpyzI3BZYiMawJuHJwAJkIQgElfEwQSWhx+KCKun8XXPHsJiwsN/uwtJxDbBs2AQBZNRpp+oetfsnbr9Io+xCLLqOy/QQOsTOLywfUzx/yQdDgcDofD4YS3B5Ki7ioJrRrWBNTLzC0ZvZQpJlc5ZVkRzmUUSigrywERekkMwtWwFhnxMx21MEsWgJixtH0ITFcJUXKcl5HTZAuwCDLkG2vcmCm/kVP+b7ZKVBm8bMvhkjdcmtGK2goRcEgieSK+Rqx1UK4JOHpygPiRZTzrMfNYGi3hD/7sBNbXBxiOAgCGSKj2qp52SJ/sWiyZgTlFnpFZoyFo0ODMlI/ecxwn/ZB0OBwOh8Px+cYFHkvGyiergbRSMVaGplBybSkPUCVrQF5UHgKrm8Y4X7nPXtTziMD5x97wXJ1gkHy17SBg07YBMFkFIvdSJETfT3L8mOShLtbqYs6DaObp1fQI5kJ22ciupjSIIGo1cYxlGQxKw2sMTFkQuXw/ZcGkI6xxwLFTI9zz8VU85poW3/9tm7BxGLG2mt7PhgKJSAlsGbqrhwhrpZeFS54wBCRCIsCpdb5/BVj2Q9LhcDgcDocT3pnVt2KJfr2tVHzUvKYaK4ZU70VUHmONLCvJCnKuhYDOTXaY/YpzuHDJ75XIaMeExS1DYGU9Oxi4GlCz11lKQ9RoMzMfS+oV7g2ASZ3WYA1ytlzUmcGUZ8m4ei5r1JkNrnVRY8tYMImCdQZOrQxw16cYV25s8IP/bAt2bhCsrrCq26Zo57Wf2Q9pv3O1n/LnIIKWCCTcnV6b3gOvFHY4HA6Hw+GEdxZFoRWp0hdmNqs/rJaI6IwQm1TK3pCVDlXNvF75Naqggup1NdFGzqoVEXAEBuOAxY1DYGVaUhUkpteoypqJbK5MK4NoSbG11IZyi1xKKKCZwaIEWbgiv2qPEEgutbDBuFxOETmR347RdUgFFR3h9OoAd32WsCkIfvifb8cNewJWVyMknrNzC7Gtijns8yklG2IZvOiEVk+sTO5Dmp9zOBwOh8PhcMKLQjST7ZbqLNuqJtg8vXWzGqyCuPL5zgyHJdYWKiIt56i+vXxd6ft8Yy6FqHJro2A8F7C4GCAr0xwvxrl4Ii0j5qIH/dlIrhSSmHN5q0KKvuUh/Ryr4ork500VECXhQRBFY8sEanEgTBnpFoH1TrDeESaRcGY6wL13NRiudPjB79mNxz58jJUzE3CXVkakT/qzl1q0ekKSDaOwY6EmBERg+dT6dL8fjg6Hw+FwOP4hcEEPrQlxAEmx7VIZJivZr6KDa6WJDVbeAIG9Psdm5WWX+a76gWyhEAFIo89IvcH2/EyG+xm0SxtbDIcBMom9OuHiWqCqnhfZv1uT7KwYoyazjJKMUGURC1KdMktWvc3awFXaBLEOl0FAYs8nSAAaCKYacZYcDAH33cPYE1fwL799OzZvbPC2dy9jMDdAaDXBwawm5dQk72ZTewMFAJA2gDrGiZOrU68UdjgcDofD4YT3fJw3N3uhdB0knyv1I8kkpShwjtOSQlx7xQjp50w0kZm03qfJBFSpwUxgSnoyWMt+iZKqGbRRjIFNO8eJNa5XVgNGNXSmqmtWa+vWtVApwOU1VkHMXEWRWW6v1hkn9TspqwwCs1Trn5ZPSpiTIYRypXJKumAwUVHM0eD+exm71s7gm563GUtbxnjTm4+g4waDllRx74e0EUpcRrKAsAQKGDTA2lo8vv/45KQfjg6Hw+FwOJzwngPq2QsgNhAVesNnbCRW0LclkL5IqEdu84CV1EUWSnzxOYbVVAUNdbcbUakZ5oilnfPAhEmmXBFUZIId1VcrSkpzNBlCIrqVbaC2KpT3KCS3V29MRZk2ZZeZ+4q2LidQGnALSMo4i0aWgSAS1GJBiLHBgQeB9ZVlfOWTN2Jxw268/r8fxOp6wGiIUkxh5wsoaclWEEJEaJuAM7E7cdQH1hwOh8PhcPwD4UL28KbUWyVWnIfWKvaWSarlxVYMzLiu+mABqwamKtO3JrVJ+8ytbUYkczOxEkkUsle8vQSOgqUtc8DaOmRahtmKPxg5L7e8p+R4MRbpJTvMrp9UKjWUrIolUVhKQya3Un38obJSWDoEo0NKbog6BNdZJTED6xFYjcCZScDBoyPc8b6TeOp1hB/87sswHjJWVyPA0uufIxEQCSgARIyGgIYITQiYRjkOYOKHo8PhcDgcDie8faSAAynmUPM3MCR5V4myilt7YFlmY8vSrVKA5XwRW+W+Gb9vTiVQdbn2C0MHypixYVMLrE4gU6kGz3RITT286fUBDB1WM7W3IqTZ0sAoRRF5SE+XxVLybrPNgcuQm3p/maMq2iFl84KKRQJAJ2mALcWVMbpOMOkE65Gx3gnOdoTDp+bw6fefxY0bp3j+D+zEzq2EldUuJTRQcg9TSGS3JUIbgKDpcIGIJyLHAKz74ehwOBwOh8MJ7yxIOLerZVGXQBR6dbygktxgZJUhPd+szbqZDzjZA0rigdkcSotbsQZYqkJSei0LQTSVIBHQEIC5xQCsrYPq5bHkSmCWQlJzUxoXC8Zstm7f42sktxpgy4S79+KZ5YUq7YFyZFidHsECdMyYimX1MqYdY8KMdQZWI+HY2RE+/ZEOWydreMEPXIbrrxhhbaUDsaABowGhJUIIhBCCUCA0AWCWuDLpjsAjyRwOh8PhcDjhPQ84VPlgVCLJMnXtX+a3nynbHPqX3bmyFxik8vSy+U9BgCRSnfJ7Q0UyjQyHQjhFMBg1GI8ArHWI5sUFVQN3ZV1jHpqr10Pb4ay6F9zLtmUxiwUVe4e+ToiSt5n6+ynbN/JOquwVACIK2Y2a1TuNjClzUnwjMO0Y68xYF2B5OsDtnwT4wdP4se/bi8c8YgMmK50Il3E3SvkSZhBBxzw9M+GjOFdOdzgcDofD4XDCC+bMMnPkFYp/V/LXEktWYr64Rzgtl9eSHWrCmRIXALM+WLpBskpQ8c3WdcKVfzcyYTwfMGwBrEewemotSQFcRZSBsrwsuWhCLQdsrWyoLBpVljCzRqFVSrVQEsJ1qK34f6mnILNGlSW1mhG15jgpzpwqiplSZi8LOuZyi9bMBqx2Le69h3D6jqP4vu+8HM98+nZ0650QizQkUKcJiAghBEwjr5+erB/1Q9HhcDgcDsc/FC7wHN4ASCxVwtmvGvrFB6Z2EhK5zAvIC0JdG5yTDHJpRdUSNhPKy9VQW5qiS89uspYJcBQM5lsMWwImrD7jRGxZGLlUjaWKGuMyJCdceXWLpQGWwWvqbi6XIDAz6sg2TUzTE4J+SYcRdzsHKjm+nBRsey8wiJL3QEIaxEPQyDMhoBEQBRAP8MADUzAfwLd9w5W0ZcsAb/2LB9DJQNphKfQgEaxzXF1eWTvuh6LD4XA4HA4nvOcDc7kij7pZ7dxsXiOGiWdKJrl1K26dyEC9NwozDLlk8FIvkaFk8LL1X4AQOWI4bjFoGDKRTJxZL+zXmb8CQoQUBVjUktDbxrpNLkWx5dgII5N6f22dyLvNYtaqLGGpDcyJt4MoDc+lIjvdXvM6CxBA2ioHvTMVTAQOWOUBDh3u0H3ofnz503fKxg2X40/e+AAma4LByCwgAV2UlUPLa8t+KDocDofD4fiHwgVtaRCEpEUK9fkokAog6vguS09gVWxJzkOKSS2uUny7UtUKA5WdgbSEglSBleypTeJqeT5HwXiuwYAY0kWzy1avM2KqzW2akWu2CmFAGyQ0WQG9uuS8nqYwaxObbVg/rQHZh8z1+N0M8c+WDJGqDljb4EBgJrU5mM9XwDF9nTAw4YDVOMDRYwH3vv8gPenGhr7rO/dgsRWsrzI4MsAR68ynz5zFGT8UHQ6Hw+FwOOE9DwgUChFDHrhKdoCZZIWZKLK6mCHWSq9I319rA2lixLpOgGCk/wIIlNVeWz4j+W1jBIYjwiAwuJOybije4qTYauOaKsQsqIg3cnRZjlnT+mGrMI5S5QBnwlqp3VIVV5i1wfYFc7+UQ+PQWO/nXHxRZQbr+3eSSjOSpzdFmE0isN4RVrsBjp8e444PnsD1W9fp+/7lTmxZiFg904GnHSbr3YlTwIofig6Hw+FwOJzwng8yI08m2gnKHt78vOobygTZiCxJn0bn7AZllaLqKVHf6GCpB6l2GL3MW1sW62KGY337SMU3iz4ZLW+p9ggx4krZl3zO1to6FtZfcncrD/PnShTOWcE1AUc5GUjGZPPwUnmeVQ0raWYpA21TBiaRsN4Bax2w2hFOrs7jsx/tsIVX8YPfvRXX7BJMVyY4O10/CS+dcDgcDofD4YT3c/JdKZfiNYVB1V3MJjSgHuoyPlsydYt1oSjFpZJXL+VX1gUjjVHJbj+yzMg0ZRV1fq5Jg2Nc6Kp5gYtqanFklqDAuUgjRSygp9pmD28m8OjHqmm1cV/t7bfA9bbHlFvmQtiZstKMer/lpAvRLOKUKDFloGNofBmwHglrMWClCzi5PsJnP0nUnlqn7/uuJTzsuoAjhydzwJIfiQ6Hw+FwOJzwnhcMgV7+L5fuqxpdqUomepkEM8RZ83SLimpktKit9QsZVQUwlaY2yExMmCm1RJifa4EISCwNa9k+AdL8XOpFpNn3lImt9OPI6ri0qknZHiepa4pVoc2+5H7iRIlXQ84VlpnXm62hoGQAp2a4FMHWsaCLwDQKptrMNo2CtQgsT4f47B0NTh+Y4Fu+fQlf+rQNNy5i+ZF+KDocDofD4XDC+zkgYl7Uir7JDLHNhJh6j4PKz+bzpfyzPYXUtdAnhyz1e5na2X9/ItJYA8J4REkCNQVXiTnyYFhScYVrw0MiwbG2WaCUa1jO76yNohB7rVeu0h3yuqmVo96uvD+rr2UXSf/9c06wnihw8gEzR0RO1oYYBRMWTCJjvePk642ClTjEvfcO6chta/hX37509a/++NX//rK2fZofjg6Hw+FwOJzwznJdrqqC68vzVC7PQ0ls+bkMnuVyikrNLT1gdbZveVNWNZcQUtsaU0pRUH9rVmervFwKhLEqvGD02syKbaLqIGNki0UmsVKIuEhF6nMqQ8kKLvukYv1S/aDlEv1q4mJlMBX3XNtDikiLVoUM9Ah7NILOjI6TqtvFpPZ2kVMlcUxRxOtxiEOH5nHgw2fpq581furvvOK6X/nyvaMvB2YS4RwOh8PhcDguYcILSBCLGcvX8+scXrKkBaAMidXkrXh1C89SY0SODksJDDlirCKImYxmS4Og7ykuJuDRMACdkuOKRHLlNa7ePZdD9Ih8lcGbWTwAEKlay9XAWZnG68Wv2cduARdE+dfAhvLyCUKtKmc/NEMk9uLUWBMbSnNbSlGLDMQo6CJX7WxpqC0KMJUG+x+aw+3vOEOPvbp54ktffsMv/8vHLX0rgKEfmg6Hw+FwOJzwAiCdOjMyWMhZ//L7OY/bkJrxxdrfO0M+USmtYvFjfdZdLBMzJBEEsGYEN8NkaSh2hH4kmanUqNrcRCoaTpUDWfoFFJItD31aO0t2ey5mexrLOUouV+uUiS5pyYSq2ZnoZnIPHV5Lz7GvUSPLkv83PUeiKsIsWOGAh07Myy3/awVbJT7iJ372Yf/+R5658/sALPjh6XA4HA6H45InvCWFwdRX6iUwnNdbK8mOQBR6JJCV1EEV4TIYVl7bo825BU1VY6I07CWkJFfzepW+jgYBiIkQRqlycWGNamonEEl+WJmNLUMvI7c3UJY9x6GQ+Cxx1ztJ83ZRVQyf8yug5Fmk91z7nuohPVSlF1ntRSa4UUsyWNVdZk7EF2kbOwamHLAeA506O5JP/vU6msNnrv7Rn77pZ1/8TVe+AMAmP0QdDofD4XBcyoRX1M+QSSoqu4LxW8oJBqaKstYMz9oS0EtjkBlSbXXD5SnSH+ySMmwmVWWvvb5tCOAy7JXfw5TmXGZRb2DPJZEH73KjWn7busrC1iK/RDexsi1QNdrWewPkvdSrL66a7IoXGjNKcPEBZ09xXVKBZGMoFghBx4RpRPL1CuHMdCh3fGAd09sP7/jh/+/qH/2333vtSwBs88PU4XA4HA7H3wfthbzyRCR1vBdgkixBqHhj0yOEOrurLl2w4beeFVhm4rdA50kwCDmbl6pBN8wkOhCANlCuBwbqFrW+rQEaHdZXk6Ui0qRdw6REu8rWtWUn/pz8tHXZRjXY1vcMS6G6mUWn9ebekjXJgigv1wh3eUWxkHB+DaEBwCHN7TWSrB5TTtFluu8JDWFFhnLHxzq6av3gpu/7jq3fu2UzNz/8S/e8FMBBP1wdDofD4XBccoRXsvRoimsZWiuCp1IxJabVq5Pem67TK5GDpiWgTL3VaioqPqv3U02c9buA6jWab9uGAKj6mZVavbxvpLCSbCtCXEg3kLJ1exJtbnczm0HJ7bXeub7aLLmQguokCtLWOQi4imGjmrhTRWgJKaVCErUVQt9wrOsiKSo5ZyNbQUWn1o0u6maojYMbokgD2XdrxPrK8YVvfs7CD2zecOXm7/nZ+35mDbjPD1mHw+FwOBx/W4QLffVnx7Sk9/+K0KGuBq4ILNXDbnWmbf+59Zvk1AYq90g94YUed9VFJUuDMPpWhJn0Be5tB0pxW1XvW2+rUNJVifpFEnVyhNDMuktRdHO9cibeFYHvlWdYQkM/yiyvHVHv5+qkpFgeGJVn2UoqtKCCgSlTamZj4Ky0uOvOkdzxtpXBlz12/K1vfMX1v3wFcI0fsg6Hw+FwOC4pwksUOaBft2uqopHMXLiAKnO3rgDmUjhR8eEyJMaaukuUlFOWmaTYmuilZUdTTKt835AtBpQrjlkol1gUHy9pWoP0vcPCyaZBxRdb68rCWlwhtYWhEqnTDijKL2Umrd/bwN6slzi9OnlzS4QbSahIMUGYcrNdSWywbUrJFGkVLa0hqbudRpR1nFrZuiiYRKH1yFhjwn37x3Lb/562j70yfN1/f90jXvVPbtzsrWwOh8PhcDguHcILKmkDVduEqphGCqVqYavaxiprQOK9NDu/BQTqJyRQKpGoUXtvlT2WdcmeXio2B5bykDFIES0rziFfpd431/lSbjMTKqqpDeSRpUTk9dJ9oe9DquhSb/uLiouqqKNH4HW/pOVTiTFDlYRRe5dZ8vrUw39SbbsRXhZLagCmLJgyY9oxph0wjUSTKLQuhAcOj+QTb5+2Vy9Mv/rVv3D5r33fMzc/3Q9dh8PhcDgclwbhBUJPlq2/m60X7pFUqlRamhn56qc1pFQDKlaDmfgD6ad0VUSXdHgspSoQCcJsMgNRydGVUBHnUK2NeWctkCJkJbXeotmEh3ol5bz7QdMaiHqFE+VrIfZE5QSiv/h6n0lvR7BU4cS9ExTo42prsBgzIUyFMBVGxxHTyJgwMIlCawI8dGooH/xf61hcXXnGz7xw56ue/w1bvgzeyuZwOBwOh+MiJ7xUE0zuNZyZmkm9nN5ey1pF4KrSBeWvIcec9ePLMr2cIbh9/2w/Sky0BQ1glZizV5hrUsjZwCsioKyk1hFrybZA2gSXCLAUiwJKCgSxDotZk1rNO83CIFUWcO3pUHXZkiDO4bnVPpvN5K2VdiPzzFUOsGb1sim92tLWsSAyI7KlNzC62Km/l2jCwInVkXz47Sxr96w97gXfu+U1r/5Xu78Z3srmcDgcDofjIia8jw7OwgABAABJREFUAHUi1fCVzLSu1U1licQF9PoYUHhgnUDQK3hAKPkHcn7eTTkLmKpl9RVmyU2/M5FogmKDQGGXdd1xSUxQEq+qdK4ALnVoRa3OEWYptSFk8qrbR1KVIleVyFIFBWOG7M9OByoblh7BrTe6sP9zyjOM7Jq3V09aOrFyDs3pZVZfL9EkEpbXB7j1Aw1OfGp6w7d+7eIv/9aPX/EjADb6oexwOBwOh+PiJLyFbarqafSNVYWtYhKUxJGQPq8wNzl3qenL5+B6fdQpCDPZvXVKQ1aY6+cFfShPj5U3l3pVdHCNCEKhalbLbH1m/SgHQ5RwMOnZMOoiYhuAy3FjqiBXS8p7qj8sV9aRiEy+BigUIo26Ia6OQbNoNvVQM2W1N3KqHY7C1c+MjoU6AVZiK7fdMpRDH57s/fqvXPiZN7zkqpcA2O2Hs8PhcDgcjouP8Erg3qV5qjJfpf5qz5feCFtP48xkMA2KSSayklVSEfk/rA8qgieVvVggHJHjcvNwGPezfesROKpVZam8v9xrlaOalGbiKz19mQKptUGJqZzH/EqqIEvIJLsmqYVb03n3g0hdThF1WE7JdLD9iF6sGVdtcQzOn1VUby8zq82BEVnQCdAJaCrAOje4886B3POutY1f8fS5H/qfL7vyldcMcb0f0g6Hw+FwOC4mwqthV6Y4BghClSNbqG0ZYitxZMXLK1W2bTWoVYJ687uEEGYKKPrDYr3yBVAd1IvISTUllt4Ti1kBVc2bvVYy8aXsmKjUV6KqCFhXOtcPU4+MljU/v2xtaQ5CpTONkIou6JyBNTnn9bP7j3PKGWUPiXl3i9Ph3PY7UT+zlVSUCDfkxIrIoChCE25w/31DufNt0+GTHzH+xt/+5Ste+9St7eP9sHY4HA6Hw3GxEF5QCCJVaxiJ1qtJVTGs/6/zeAvJoxlbqmgJQ01GC23uFStUzRMVt+xlRVAVBhFj7jjuJzCch2z3SSXlZjSLB5PeU6RPWs9Tb9xffpXKQIU4Z8JeJViIAKwpE+c73xD1CivFRV1CQb1dZRFwUvzCs6UVlV+4TsLIJxXgbHlgFnSq+K6DcPDQUG7/Sw6P2Dt6ziv+3WWvffa1o2f5oe1wOBwOh+OiILwQtmLarMJmdbMiUWJKaE+YJBUeBaV5rSQjyDmEkLJKnFJ1Q488ZsJZ8Uy2sggAHBmBKL+GzvuaUIiokU76HHFjAkQyIklZMaUQlPzrFmXyem4DGjQv174PIIRcrsGgoFsqM/FllAbgAtkpBVcnA1J5dMsGCopSLCR5v0CtDf0JQ60ZJvRIMCMpvMxAZCCyUBdBUxEcOz6Qz7yNcN3i6Ikvf9EVv/Htj9ny9fDYMofD4XA4HBc84aXsDkVWGEWVXitdsJgy4YpMIRMz0GzqLHoKp9R5vkSFyKLfelZIXu31pazhdtbQZoRSkl1AepEGXFkbajIsZcgsJ0JUiq4Uu0O2aAR9Zynk3gbLkr+4mEGM0OdmNs36JU4TZbOkuXzltM5KhvMNxSKh5XCZ7KbH0+BgIcyCQKE3IFdUZ2uiK0kQLILIQBcZMQq6KDQVoZNnG/n0ewJ2I9zwkp/Y/Zof+sod3wOPLXM4HA6Hwwnvhb36ROfT8Ho+21kCVeXw9i+ZS+WhLZrvbFxZeWtG3+2Kv3GorevOt/pKiqvNyPZesc3r2yvqF+ehNlOi66KHXsqDVFUWFams3Mvn7kH0vBr1cBzRDFGezTPWExAK0ht6y3XGUn901b6b2X+hsmHUj5RSC0oDbTGpxB0EK12Qez/G2HxmuvuF33fZS//dv7jixwDM+aHucDgcDocT3gsSglhyBDSDNqmUVQ5vlROLEliWiGUoFgPBuZFgmTyrMpmqhou3Ns2Icfa+ElQZpVJoLFoY3JmHt7ZBSEWmjfyJaFSXtbtVjNbsC0bJqbSgGa2FtbLRLEWmimv2iaT0sn/NUqEeZJJiFqE+6e8TX/Tupzx413+O6HJAKb2BSIpBRFXrBkAQ1nFBqpzYhVwzM6LZT5hVNU9mifUY5OBnOiwdXN32A1+39af+40/c/GMAlvxwdzgcDofDCe8FBwJx3aKWTQvWYKZZr6QFEiLUUy17SQ3CUgfvEvUiF2aIsFSk0nJxOa0Bpe/K8JtAhNBNo17n516El9LYcjk/Ox/Mh4t+EoRUBFZCTjUA9UlxrZ/acB6d55QhEVv15FYVcbk8g/rBZIH6FoVciqG+aSIBsZ4E6PamfZC+UlWykYmuRrglV3T/eUSJIAeSnt5rzXIEgEKysQQbTSQmoMHJ/SybDq9v/M7nLLzodS++8acAbPJD3uFwOBwOJ7wXFESEUhZtGlTLPk8yQgiU9IC6xrdPm7PKWyu7cs57VYwxFHWWJBdZSI/CFkINEUynHYBYchmMwFUkOt1PlVVidnnUr26DVOpylSkhffuCkFUSz6xlNVDW3xu9k4ocaUY560KQjbp1JrBIUWp1P1F1AtEPY5My+EblfUMISp7t/uKDNlHelOeGgIYYDUW0DaMhxiAIBoHQtsBo2IDXgPnh2tKTHze8etfi4sAPeYfD4XA4Lj20F/LKUwgk0iVBlwVEIRFAlr4Sahwxe0jzxf1+kQKVFjBTWUVmFeFCok0QLU3CSiRnFFUWYLIe1ffLsCzgxNwYOdJgZt1YKJVTVN5iovpNOYvSXHl2A4BoxFIVWcmEvl+93O9SM6GYLAMtVzVTNbgWAvpVxBoUXEcQp33ChewS5SSGTHBDQEOEmBMf9LUlRwOBlATreqafgYaU2DbAIBCGDWNuQJgbBGwYETYvBGzeHjC8qsWdR3H3L/7OobcfOnPmtB/yDofD4XA44b2g+K4IkQjlS9zCUpG2ugKX7AUongGU5rWZYaq6E5gK9yvJZAAkkCquAqb0BOJS/JAVXCWuq2sRRW02Rs299TJ/bRWMVlkVZIZYSxZYs62g0moJAs6pDClaLMKa6CRn+hZybXS5VsMpE+DyPmb0Tf5aa2iTnl2hJGSUu5QoV01yptYGc1BbTbQIQqjeWwSBCBSStaEhQhMC2iAYBcJ4IJgbEOZbYMMY2LKhwdYdhOHNY7r1SHPPT79q/0/++fsO/zH+poZoh8PhcDgcFy0u6KY1aiApd7cmuiVsoSi70i/btXSBJDMWBl15DHpxZDin46HcYbIkkPN/rXjBFGAmwcoqV89HtmGkT6FInGZnKBYA6qme9upZZbZ+RFem+h51n0T27NbbkQfJqJ/ikLhvVSoR+gNvVLdr1OthtgSo84Hq984SMJpQr3V6LJHdZKYItj9DMkgEoqTuEmPQAMMBMD8AFgfAhnGQLYutbNvRYPiwOXzoQPjMi375wI//+fsOOdl1OBwOh+MSxgWt8EYhMhVQbECN+vNbprwSEZjU7yvFzgChnjKaFUq9nK/6MZKBQHNgA3JKQ47lMquBWBJBUJU3jWGdWdGMYISKJBYVsybsedQuEMDJeyuWX0tAIEFU9ZUs2zaLr2k9AqX4LlFOb9tQ8nBLcxtq5fs8VJpmquTy4yGp6omQ2v4qw3qkywxk+zT0lV0iNIFAxAhBvcKUCjBKnTJVfl1BG5CtDMMGmG+BhQFhcUzYstjQ1u0t2usGePtnJp94/i/f94Jb7ln+Sz/MHQ6Hw+FwwnsBIxUW5Gn9xEpzEQNJ/7l1yYPoJftymV5KtJnQ+RLKMhkkyYaDXEJBamMQkhQSYORZUpHD2VUBoiA0oVJ2kbOAMzkP6gHmKiYsEIihdxQfbLZOVJtgi1WnMAII0by+lNa9VqUxa/yQotwagQXQS2PIFg+La8upFJWf2RIblMkTEmEFpc+soVQ80YZkVTAiHKq2uaDKc/LsMhoitIEwIMG4Icy1grkWWBgSNs832Lq9weCGFn/+ibPv/+H/cP9P3Hdi7f1+iDscDofD4biQCa8kmyqVQgNothUEwqrb6qSTKAnrJRhUwiVJUBLcz8sVlmKPkFySm4mhkWCgEFKyYTQUEru2JpiC0TRNlamAKhZBzpNoIP0a4jzMVau72o4mFTlX1TY3p1Xvl8simIGK2GedO6vgM0SfqOrDoOwFns3gzbuWqvUkUfJK6sWl7OIYNCl31xRfAiryS2hyIkNAS8CQgFFLGDeChRZYHJBsHAds3R4IVw7xPz6w8pc/+Iv3vPDoyvTjfng7HA6Hw+G40Alv8hZQVEuusqxsN531okomYGLxuVEfFS6hW1Reb5f+WWoTak0uZxoqtKwBrCmzJIAEhIawtg5MWBXc6lK9pQTbcJcpovZyU6ozCSRBzNtCCMZbxVTmkHl00FpegqTEhzpnOISUZmEkOLVd5HKN0HMNV/uyimfLxLfowLo8HajTxxt932xVJgGFRGaHTUj+XCPDYDRI+6lBsjAk326yMoxIMG4Fiy2wOCTZPN/Q9h2EuHcU/8cH1970vb9wx09NgDv80HY4HA6Hw3FxEF5wn9wqQc2zZ0oEZ5wNFVFUv6vVHWTPLnpUr3ILKNmth6xM6VRSXaRUtREwmhAy4R2HUtxQ2HX1LsrISQllIM36RTVwl7dRQCGAGMkHC5Tt0OUk10QZpKv3g9gwHKM/8WfkHcXvyyiKshVbiJiKWzKAIWYzgZZFSB48CxA0ITF+LbnDoA2q4mrcmBLjRlXgAUh9u4JhYIybgPmWsWFE2DIXaMcOwnTP4vQP3nv2Dd/7itt/CsBBP6wdDofD4XBcPIQ323K10UzjtaQqVMjFDTVrFemrkjM/61MK6aUZCwLKkBgzn2fFbH0SsQ1EWFkTTDtgjkQrgMt7UW80rlJrZ0i3qb0lZxc6oFa2gYr3orc9hcCWjNys4vZqiKm33YaAQorT65P3tl+3oRaG2VKJyuIAAkKQrPS2BLSN/TIKGlV+GxK0lMjuMAiGDTAOwPxQsDhsZdMY2Lk70JmdC2tveNfab/zIr33mFwAc9UPa4XA4HA7HxUV4dTxMNGt2NpIrz2Zxf4At65GV75cqjy9V/t7SSSG5BS23uUlFCkVzHMyHKpT9sBQEZ1YF6+uSBrR0pCwNlPXb3wKAGEJKlqjYbia7VN4jaPJESVtQv6zaF2Jv/ZT+19YMoFcwkfOLVaEV4X5yhBZYpNdHfV4V3KaGYlN2k6UhqIcX2bvbZIuGIISAYUtgFgzUt9vacFoQDAMwbAhzbRpSWxiRbB43tGNvg+Pb51Z+669Ov+anf+MzLwVwyg9nh8PhcDgcFyHhLUQrl5QpmRSbNBNGXXH7OZcilmsA9GrSqgQFVKkFtZ1BuXdRV/sLABGwNmGsrgHU1gYG6bWR1UkR6T7JHt38zkogs1XD7q76NFBKzTK5JwIaKdaNunxYqOyh5A8uJLZepkWOlZAHqbKDy2cRchyZJi2IoGnSkgLUvxsIAWlobdgQOimKbkvIZHcUCOOWMT8UbBi22DhuaPvVAzy0ZXT2V9909FUv+719vwRg2Q9lh8PhcDgcFyXhFZaQSWkWSUO/CEGKnSETSeOwajso0WQ6wFYnD/QivIyIoiQ2iKQ5MSEIcYn2CsUNHECYMuHMCqPZllROqoboLNTB/LAp4EFy/m4WZvWxTDyr7RKt4Y2Cnrqd2ucIQRixiLvJzlDbHtTTG6pcXvMB1+USRDVVrss6apJcxZUFKlYGSiQ3hJLW0AbCuA1YZ8YoEFpKRHdAglFDGLWMhQFhadxgaa7BtquHuG/D4PjL3/DAa177J/tfAcDrgh0Oh8PhcFy8hLe0mVHPE1vX74IA0jQCiHpdqwxZqYfWUCwA/VQuUYtCysclCNiyZ6lklmXRM1foViovWpw40yHsbnVgS8mf2Roqkkqal9sjtdaEBil+WM0fLk0T6uDgqG0TNkxXcnmNfPIMg5dg61+CjG1IjnrkvyKz+W6qAngrIo+cCmeauzamAU3QIbWGMB4SJKaa4EEIycYQJEWPDQM2jAmbFxtsvG6MOwmH/t1v3PsfXv/2h/4zgDU/hB0Oh8PhcFzUhNd8pT3iVT0mMz8J1TYESnFjvWE1szRwL96rmnUrFlhJzLZYGlSZ7bWSKeHWmK3jZzrQqAxtcbXeZSiNKhIp/a2iimCTFNss0CvDsOfkUbLsKxZYfwVZdTLlDrbKsByKKl5MzPWaVmccDKKAeuzPnhlIND2ivKokyAmakKqF5wYN4qTDKBBGDTAKSd2dGwBL44AtG1ss3jTCpyb0wM/9p3tf/MfvPPIHAKZ++DocDofD4bjoCW9KAevFKYBYiaBW78p5UxSQB9aKS7VqHguhiuSinG6QSbTUxLnUCksmwsU7YMsIBBw7CWBAQgEUlAQHAQIYnD3Cqjcr+Q0WH0boWRACAM4KNXJjm6CUQViShK2DqHXC0hkipfcrK0+lgEJVZbHYMQlqq0gKcK6hCMX3THU+ryU1wLKHdWCNLIUhDac1BLSDBl1DmGuBuSaR3rkWWJprsGlzg/mbxrhtRW574S/f/XNv+eixPwfQ+aHrcDgcDofjkiC8YM5ZsBYvlikhARLzyFYigyKFpCrF7QmYSmnr1rJeJi9RJsoErREmI86qIEt5bl29SyAcPZ5YYdOUvGAiyRm5iepy8rdK1fCGspJSxXuREVl9zAh0sjBILoWgXP2bUh1QeYstui0EyjN+ZCZnfQaBdMG65TS7T0oMGaD5u2bLINFSCVN1oTdOSQwNYdAE8JAw3xDmW1V2RwEbt7QYPWyMDx/Hx370l+54wftvPfVXfsg6HA6Hw+G4tAivBAgiRM5hpr1mNVSDXEY/jdxaVJdIz7xQPLAAuBfCy9VEGHKzmpAYJ0xLkHMJ6ckzgq5jhBa5eCFbECqfKwq1zAUWpPYLU62to61XioG6hyNFm1kZhSnENUEtA29U+ZrRX5oKwEbQ2Qh3JYpnRRdFze75dZG+BqJEdonSTYfTxi2AUcA4AAtDYNO4xdK2gPaGEd5zEO/80V/Y96KP7Tv1AT9cHQ6Hw+FwXHqEl1mtC31bgkjJti2qb3pcUD1VSv2uVKkE5fmFP9trSckxSYrYsqeFinVSJsMhy8hNQ1hbDVhej1gcDpKPl0OyMkD6A2uW1iDQdIUkn1IvMsxSIKzOt+LqBAQRSBCtFqZq71BFyjmnKKTBvuQblsqb3MsClpShKynmIVsmLG7MLBE2pJYsDEG/Inl2jegGYECEtgHGA0LLAWNibFkcYGkHQa4b4a37urd//8/f9fz7Hjx1ix+qDofD4XA4Lk3CC8mxW+a5NcsCIWh1cBngKhZY6RG/Ol83K6DF1oogKZ/W2GTytlbpBxpLVqJ7JefamppKJJhMBSdXIzaPBiAKKZNW47pyigGQbQRCKbOWmHrqb1BZOerAWZCUGiFIcV/CFkFGJcIsZ+9mzwVCCNmbPFtGl6PITCnPuW5VQUWom9j0nbQlzUhusjOwNqgFNEFSVXADDBvR+DHB/EhkYUjYtJuou34Of/yR9Xf88M9/9vlHTq042XU4HA6Hw3HpEl7qj5KlHFqCWh3MBlDIbVCCWiISqJA7Ma9vGnIzh4NUxBdCM4UNlAfGWMpwXIkqQx56awJhbQ04uRxA203RraK8qNDTpDan1AepWt9KDINmCWfvbwooS1+rZAixnGHOG5FtDajLLlAk4l5jHZKaTdIrmqCq1o5QWxqM5KZWNasITmSXEIJgEFKV8DAAwxYYtRHzgwZzcy0Wtwut37ggr//rM+/4kZ/59E+uonOy63A4HA6H49ImvJDAAtbaXCWH0ne1ZgWz7qawMgYIYqZtabLNFF4jq/UgHKjuLlNPa92UJiUhIZNOSPaunp0Ax04IcBklFVQVWSLJcV0gQRAGa5xYEMmDeSokI0J6xgZtR06Danpv0MQGybllpsDmPVXcG6Go4EF3YfH5VqkP+QTBbBRFlQ4hUfVkXQipVAKiim5JZBg0AW0QjFrCuBHMDwjzY2Bh14hW9s7x695y4q0/+bLP/uwquo/64elwOBwOh+OSJ7wiQnbJXX9WKqqTVjl0TIsQaj0458xWdoeqKtgya3MRRWV7ENTDX8FWptT4SpVTC+RhMAkBR04w0LBQ0xCmdS5tWsFAQFSya5VwRAAFyVYLyo1o0NSF5NlNP9f1yEq4Q1CeLyBJ+4bVs2zNaXWOrkWYGcml2hCi710IL+VyiUBAAxtM41QTHLQuOFh1cCK7IyW7S/MB8ztbnN0zv/baPzz81z/92tv/bQc42XU4HA6Hw+GE15BzY+sc3b/x+eWSvpzvsfPc32fZ9voy5FYrwoBW9NZro2rvoCUcO9UhNiOEIJnUzq6xWSLMm0tEpXq4GnAranPJxA1IfuOsOAtgtRDpdalzLYiq11VOb+LmVo/crxRGpe5C1enUFmeEN1kXWrLYsZC8ugQMG0ITBINAqUGtZcwPAxbnG2zYM8KZnRvwi795/9pv/cH9f9EBnsbgcDgcDofDCW+Pf1ZpAoX81nQYKMW6hST2ni/lEr9ZBKQX0WVEWDLZhVoNzsevy6X/8nAAMGgJR48CHTUIIdX/WnRaUOWUwUWNVkIJSbFnYu1qtkyy0ohUXBHUc9xQapGTGYLf12rLtqg9Od+XYneVzGNmP4QSx0bqYSZK0WOF7BIGIfl020YTGQIwagTjBhgPAxY3NFi4YhHHFpfkZb9+N93yiVPxqssW1h964NT/8ZzD4XA4HA6H45IhvCQcsrdVSa2lNaA3zmZEtwRzmbeXIEAIEJbcniYVPbTviAhRJA2AVX5YkfMRXin+X60zBghtIBw5wZhMU3VuqOwYqC0FUsoa2OqJqWynWJQZSR5es7zdMvSWBshY1Mdc1RyztcEZ0adUAywiifha8UXo7bHi5dWIMRvIs/ixhoCmEQyV4A4DoW1IB9RSk9rCqMHCUoPRlYtyoFnEv3/1Pnz69pPYsWk07ChuQ+LO3qTmcDgcDofDCS8AiDSARJQwL2R6Vv5XDbCpcsrVvcjtafbSusA3EUzVMfXplAm1pRzIzP3IjWOWEcwgbVhbnQAnTq9j76hFoNATiLOft44Tq9aEtM0hk/q6foIsSk3Oa+ooyjSnzGBKqrEtXizGzCzAhBmF29IaSEskkEl1IEEgQRtCak8LgkEIGj0GjFtgNCAsjhvMbx5ieM0G3Hl2gF945Wewf/8qlhaHADA3Gg536++kE16Hw+FwOBxOeAtBDLkOOACaTYs0OKZFDdliIJyjxMy/miwC1ramTWEVAaw9C1QNhJWWNvT6zs61CVhsF4OogUiDwyenuGJ7mym6eWBtSM6UWyARybQVnEloqOLJYki2XCnxulnNBYJ6iSXXboh6b6WKFhMIAoJGFiflWIIAEnIDXLAhOLVpNIHykFoIqZp4QMAgUPLqNqbqEuaGSna3jtBcs1luO8L4pdfcjoMHJ1haGEAIwkA7DIO9lwGLB4E1PzQdDofD4XA44dW8AKDTml4dzBJSvytybm4Z2aKcygC7rF/RwQIpLcJUVRFLSSooA2tQOqrqbE8urmLM1DZATHjosAB7SALVc2EpJi3VEQuCJEJpy7fnFZ8vZfLL+nxkW0Jqg0tENpH8xIMJTMWXayaJ7N+F6FCb0fDifQ4aOBxCWs8mpPdvSTSVAaruptuoAeY0iWFhvsH81jHCddvkQ/dM8crX3o7jJxgbFgcQYogALAGhaS6f27ywCyfOHvVD0+FwOBwOx+cL4QJe98I+pU4u0IEvqWwAoN4AGVBKGwDk5rAel+59n5YV6DzPoJSOQDT7SCKP1shmdoUI4KGjDDQxJTXU76++XShpJ1LF2UwVts4Uqla25GKuyx/q9Afz2WYPb8+qwIANyWXbRECgoLYFScURpI1wTcrTbZuAEAIGIVQ2Bi2TCIJRYMy1wPyQsLjQYGHnPMLDduOvPrOOl7/6Uzh9WjA/36iiHABqkLIh4raNo2avH5YOh8PhcDic8BZuKaa2kuigVVWGkKO5LJugdP9mxtwnvlW6gvQ9rKmBrR8/Zk/Wt1UyasNdlJ0FpOooUbr0f+QkYxqnaBvRwTWoS5g1N7eQ3IBqaE0EFKQovlpZHMAgYlBIdcHldSVrNwT13YogIP1shNqIcNA4NSJ9n0AgtSs0TR05hmowLQ2nDXU4bdQQ5tqAuQGwsNBgftcC6IbL5X++/4y85rWfwvoqYTAKQEhkV0BGu9EgbJ4fDG8CMPRD0+FwOBwOx+cLF3YsGRHZ8FbqUwiFzFb1u4XkasOaxnbpA1UVcL+KOE246WBYCBARKyU7d7lE5wyLBfP35hgvxqBpcPJUwJmOsDQUhDVBg2Q1sEGyXv4uLEdX31sIQgxWD0UggaQ4BzMlFHINAMJ5twgEoVEnr3D2AUsvkUEVa/TJv5HhEEhLJKxBDTl/dxjSgNpcC2xYbLBw2SJw/R55w18ew++9/pNo2yEGo7Q1LPY1rTODEAItzA3DIxcXF5fOnDnjtgaHw+FwOBxOeBEgWcHMMWNZ+AVLKkiIKD5dImsW1lQDOYdDE6vJNbkLpHh+M0WWngMip/1qnFi6MxX9itXz6nObRnDipOD0WsCmoSq1DASQVgOH4tXV9Wf16+Z2M0p5uMQVsVcPMJu8zcmDW2dO1HK+NbTVyQxWnZwV8pDIfghpHzchVSJbVXAbCANK5HcYAoYNMD8ANiw0mNu9gOk1l+G3/+Qg/vCP7sTCeIRmkD4LCIElkVzLOxZAmKiZHwxu2oDJtjOAE16Hw+FwOBxOeIHKx0qcrQkIAMWU4JDqdIuPtpQPh0T6dMgrVfMSGCKJLCupREp8YMwowvZTRXxDIEDSukAjyUj6juDQAKdXgMMnIq7YBjRoEKua31BV96aghDSQJrk8QpVblV5ZEyUoAMRG/HU4TRMjBNBBNs0RVkKNniJcYtfM70zqFQ7anNYo6U1pDKKEV60MQVJ72mKL4Z55rO7dKa/5b/vx5j+/H4vzYzQtdDitrBPyiUI6AemiYNOo3TNoBnuAye1+eDocDofD4fh84EL28Nq8VrYOlNzbQtxwDpFLztGcQYsqWYEKFQsqBSfLhKUiGAGuKFtQ4paHxEqXGfWCge1bAYUB9h/qgHFSfCln2aqSqrm2yXcbEDRyLagH2Py4qZyCEjG38gdNUbB9QiFZKYgYIUjy+IbS7tZoykKKFhM0KMtpCRg2kiLGLFO3Ub9uEzBqCOMWmG8JG+YCNmweYHj1Apb37pKXvu4+/Omf3o+F+RGaNrmTo6TyDivDiMypEU7TLqYiGDRhy9a54XW40P3lDofD4XA4vmBwQSu8gShQryZC2aV2/kq2ElCl7hYy2iuMQL90WFly1TRWk9YqWSEPylGP4ZZhOKki0NJymkZw/wEBntokkqk2i9SWRtUQW0peMN+wRY1l4q2KcElRUx9wCGk4TZI/l4lwvr5eqqItKLfHJeIbQGiC2RgCmgC0ehuQDakRxg1hbhQwv7FFc8UiTixtwS++9k687/3HsHHDCE1j664WBtSqOJVdI4JIhE5kfsfi4BEAFgCc9kPU4XA4HA7HJU14jaflm/2XY7uSMzaQqHe0SmKQ4vOtEx0CgURkpvS3bmtTEgq1PaiKmjN6pSa+RipDbjkjIjSB8OAxxtqkQ9s2CFNCY8UPqmsyF/9uCAJhJY4B6s9Vbh8ASf4LUND4NNjQW7IQlDxfgK2AmELeuoBQFOpAaGD1wUFJbmpRG2j82KBJObujBlgYNxhuHKC5egkPhI3y0l/5ND516xksLQzVxqC2CyW6QqU7rvwv0XEGpBNpto5HN49Go23r6+tOeB0Oh8PhcPy9caFfNq6lWbUpaFaB1CUKquhqtJhk0pd5bGbPZeiNgbqwgowcKnEW5MLhVBKR6DVVEWJlxfp1v01DOLvS4NCpibRznDNvQ0Xeg2byNtWQWoDFhul7qE2j0fiwFCNmpJ/6MWW57jhotm95T2tKa0NIqQuUlNzhbOxYSxgPQsrYHRAWFwLGWwdobtiM+3hJXvKLt+HTt57G4sIATSu26XrTNAYWRKiNQZ3RjESKwYw1JozbcPVlc3OX++HpcDgcDofDCa/OXBHVI1DnfV6irlTVNSjbDRoRQDOkNJG1arkiJSGh395QpuHySJyF8kqfWOvPTWCsrgCHjgVgbINq6cNo9ENpLAYMKcGBKqJL1tqWc3aNvIrm+OoyUbzAlIlt2uaGJCUtEKHRW1A/b6t2hTyYZopukDScNghYWAgYbxuAbtyCO8/Myc+/9Bbcd88qNiwM0DSSnRxMVKwMNq7GFQk2Qqyf0WoUDANt27JAN/rh6XA4HA6H4/OBC9rSQNDIgexgLRFbVKmyRkatnMKsDL2IBep7XAWWumCPl0vxOS+hIr2W5UtE+VlGxHvRvkpmowTcf6jDk68kaYJQRNBq4aTICkvJ2BVS20JZnFCqBQZzIuZVPXCuVZZ0MsCiTW1GOam0s5UGOa0IDgENko2hCQ3axhReSUNqA2B+njDYNgCu2YpbHxzIy17+cRw7GrE4PwBCytgFpegxqXYBc/+0RHoZyAmTKCIUFrYO25sBDABM/TB1OBwOh8NxyRJeqRVqolzykCXXXC+cBsiEuDBbHdiazdglXVZ2uM5Me5HFfM2MuIk9ItITf21NbfgthToIBoOAAwcFkxZoWkaYBjClKDKGKbSpYljELAoC4qQCWxxZCAFCDIk5RjeRbZ5piiNbt6DDfFVbGwRNE5LyC6ANnOLHVOUdNsCwFcwPCOP5Bu22AXDjFnx4H+QXf+kTOHOKsTA/SH5i3aes5RnJUaz7K30I5+zzsqPTl7OdhG1zw4cD2A7gQT9MHQ6Hw+FwXLKEN1lxc9JsyY6lUgFcaoaB1GdbihUgqrZm0tVvWsulCNnjWwa90uOm4pq6G/K61ATZVoCkrOegFTx4CFgVwtKQEaaCQCElNpgFIwDElFvTpFKK05AX6fYHUOCU16sFFq21q0k5LRChfC5gg3op6aFBIG1N0za4VquD2yZg1Ajmhw3G84R2RwtcvwnvvK2TX3nl7Vg7GzA/31Ztbin1glF2nAhXQ2t5v1J9kiFlN+PMlLFjNLh216bxdYdOrjnhdTgcDofDcQkT3swsjVyVXIVZNkX52bVcS/VTCtm1rDKqQs2q+DJLdChpDDME176vIstISs4uAWgb4Mx6wIMnJtg4P0JYUVKrA2upale9sFYaYTFeWnccdPwuAEAgMCdfb1JyKftkych7UEJOKckiwAgvodEyiSaERHQDMFDf7twwYLSB0G4fAtduwJvfvyKvee09iNMGC/ONkthK3UW9vtIXyFnq4Dct/rDdTEIAVlP+8fYrN8w9/NDJtffYqY3D4XA4HA7H3wUX9tCamGhaE08p/t2+JFoenx06QxkGMxKWOGRVZGE+4JlZtd6y6Zye4vOssy1bQNzg/gcYWDJ7gVQJDSmWLGSVuiq+sCSHbJFAbkSjUJVRBEJoUoZu06SK4EZvbSDN1k22hUEjOqwGDBrBKABzDTA3Iow3BLS7R8CNm/GHb1uWV736HkjXYG6uT3ZZCThXpwCCKq2h2n+ilgeuLLwiQiKCqQDrLAu75gePBDD2w9ThcDgcDsffBxe2wivCNrCWHL0EdJVWm20EhaySJJWTKi3WFFuWEiMG0koHS2+gVDFsFJp6BlmphtrkHCLdY+iWsqCy870PAHiCSGiFQhdU4RU0oEQmidCgDMzZdX9Rm4MaZiGkiQhabSzgVFEsWkShpD1bPKydTYnyQJvVBgHZtzseBow2BDR759Bdvgmvf+NB+YPfP4RBaDEYh7wimeyKFUtIVnulF6CRwt5AJXlCsqe6tFEIIKtCYWkwfMzS0mj38vL6Pj9UHQ6Hw+Fw/F1xISu8kuJcjb5SvvyfiGZRYLO3F5axq21m1CeiIYT8NZDWCs/UFQeEnP4gVWlFiS4rWb52Jd7qiKnO5SVC2wYcPkxY7iLCOFZ1wqVGmLTylyx2LCSlNmX2co4ao5BU4EbTFiyjNyiRbYlSgURD6aaWhUEDjBrKX0ctMG4J80PCeFNAc+UCJnu2yG+8/gF5w+8doEHbYjwKOSKtDKmpfUHSkF2uDE4jdZq4a5sv9uEhB22gn3hxpmMsjttrLx+NH42/IXHO4XA4HA6H42ImvJXCWxFbsyzUmPUhZKtvP16sfhWdhzSHqpDi3BuqKmIpcmpeYEAvmwyCQSs4eoRw9DQBc4xGExMyWdUbqbXByijI8nWNxKuFoaFUUxwoKGknXUby6DYhJDtDQyl5IZCS3fR12AjGDTA3ChhtCghXzGN15xa85rf2401vehCL82MZjagagkMmudDyCJG+S7oaJ8zpDEFCsj4QdPCu7EVWCj2JwFRk8+VLgycCmPdD1eFwOBwOx98V7QW/BTYURcW7K1yG1ohCqfuapbUEhFx9K/X0GqCmB1ECKkK9ySkrfDDCl98n+1SrCmMKOQYMVYlEG4DV2OD+/VNccwNBTgyhGjICp+0KZNaGtPiGAQTKrguStA3mcRBlnI3Y6UwxbzSqyjbazmbJDG3gZGMIhNGIMNgQQFfM4+TCRnnNa+7Ge99zBBsW5xBCNZJHxbKQO+lIzKurgrdk5TvHtmUanOwlRWRPkXFBTz44kJyNaHcvzT0CwEYAZ/1wdTgcDofD8XfBBa3wcmWYFRDYmtQqkmgaoqm15mUNqjsKuCKimloAlEExUyerljMyAVeLJkIImehSPWSWyWHdutb3FA+agDv3CbCQcnYDARQk1QVDm9EaVI1qVfUwUCm/ktvUGl1OYzcdUmtDwEAV3UEAho1gEIBRSDaGuTFhsDGArlrAQ8MN8rJX78N7332EFhfn0DaBiKjUW1iTGiQrvSxCNdkFrEHNvM2mk9seqB4XU9qL2n56Khi19PAbdowe5oeqw+FwOByOS5LwJmJVknNroknVxlkqQ6gHy5Q5UuVbSK+pPLtGwURJMHFeXrYSSH8YLAnFxdpAVC18pmIYYIQW2H+QcLbrQEPO9cDmvw15m1KFA1VkNpNzI70ow2BNk+7LqQzZu5v8uoM21QePWsF4QBiNA5rNLejqRTyIObzslftw6y2naePGOWma3FmXPdL1Hq+la5rNrhAqAbvZ11yUXjE9OKhZRARMQgLBasdomvayyxc3PAUXw9UIh8PhcDgc/yi4kEmE6rQRISc11MRTdDCNEEWyWyENnqklwF4ggnNcvHVGb91glgmsRfVSj8OazSE9OwDEGiBB51QMA0DbCM6cDThwhOXGxUhYHyAEAJyGz0RSkoKEtInJvZAsAm1IjWYkSd2WHMUWtAijGoDTWxsEDUlSe0mS2jsXEDY1oCsWccdxkl/9j/vwwP4pbVgcghoiZrNUUE1T1SViZgVtsxNWvzJKpTMwk12R96ySYtF9ZbXH6f0ik6xEGe5ZGj4OwE4AD/gh63A4HA6H42+LC1nhJYBD0D5dK1Iw1kkUqmG12qZgo1ECUyRNIS1zZqqmoi5yQB4YI6oeo75n10hvuaXlM1W2iryagqZhrK8C9x0gYF4kKbhU0ho0paF8T2hCSMkMRDqgRprJS9rWlshwsTKkmuBhA/1KGBEwGhCG8w3C1gHo2o249SHCy1+5jw4d6GhhvkVoCMIl3djix8yiINoyV2fuVpUfyu/p/B+d/vopiQYrm0/1zPqsBji+1mHn4ugRu8bttX64OhwOh8PhuNQIbyJVvbIzJbFVfTAJUqatUrWeX/c8HMzizQBVZe25knJ4KZNnUatDon8pNUFJqj1HyXKjw3Hlrcr6BRK0gwb33ieIAwGaqMtDrhQOABpYEYVm5+rwWYCggaAlwUBzdFsSrQa2kok0IGc5u8NAGA0J7XxA2DEAXbsJH76b8apX3YHTJ4CF+TaLtCl5olQtn5tlkafjyj5lyZ9J3xxin1myNdhXot6TS/MagLMdwMJ7HrZ745Pg8WQOh8PhcDj+DrigfZFiXAozlb51nbBe/oeE3L5mg2PCnGuD7QUiJRmh4ntSCHXxJAQKmoog5X1Te66quWXZxfcroDoNTYDRUHDfvYLTQtg0YlBMqQuBAASBMEEaTWgQAQfSVRFQQzn3NjNFIgTi0sZGQBOAARIRHg4IYS6Atg+AKzfh3R9fwW//1j5066k9jSvWad8Kz5BdCciDeCg2jkJVqewqsYpk5PUzslx4cP/ci9R/MhWRlQ5zV24cPxXAZgDH/bB1OBwOh8Pxt8EFrfCmsgXJJIuIsnUh1DkLecArKasNkdb4lrpe2xsU1KaQ76LkWrC6XqmXj15hhRHClNpQyHd+RO0PybaQiHLQooizqwH7D02BDaIJE5KTF5pcRiE5eSENpCX7QkOixRLpuW0DNE0oA2oNMAzAsAWGLSGMA2j7ELhqC/7yA2fxn//TPvC0wXisPtrcj1ESGLKnA8j+Z9IzjprsUs4bLlXLpV2OQGKatdpO8vfVyYqRbAhAAUfXgU3D5hHbF8c3+yHrcDgcDofjkiK8oBLXde5jVSauoM+m8o+l9KAOUSiZBLqTalI802FhjQnnJDX01ouruDMpSq+S6EGTCPQdd8WUONuw+oNLy1oDJbpIloYWVfRYIDRBcntasjMkS0OyMAhGIUWghbkGtGMIuWIT/udfncTrf2cf2tBgPFJWbZXAeQdXe0JYB/Vm2tJ6e0v6gRQoebzlVhd2lCKPXj9IbrcTnFxnDAeDvddvGT1VN9/hcDgcDofjUiG8RAKuosBmiBNVkV1GWvXBYL5cSE6GzYovUYkEs+QtpWAhVMvLSrEkdTindNmIV9WIlnN0qRpm02G4JqmvB/YD6yEKjSIQBCBGQCKzIUgeRgsBSdWFoA2k92uLWgiJ6BJhEDSFIRDalkDzDWjHAN2eJbzxL47ij37/HowGAwyHIadO9J3GM1YF3Uf2vJrUJ8WXKgNu8f7WCnjdXodqv3+OjxdERFMQTq5Px9dumn8GgK1+2DocDofD4fjb4ILPNiUtXQg1AVPSFQiIStiCEiybp+JqSOqckjUlehSqe5WssnlRiQDmOrO30ESiEtlFpG1taqmgcqZhNgUQMBoRjh9kHD1L2LPIkAlyixwJJaUXDOJEIzmk+0WVXmhpRs7wlTSwFiAITQDGAbSjwfq2efyPP34Q73j7McwNW4QWWglsEWFa4gFGNhozlzMIlJMIZkZAQDxHIz+XIPfugw4S0vniymbOyLRd5NiaYO/C8FGXLY6vP3hm7bAfug6Hw+FwOP5vcUErvCFfWrcyCCOfXFTbmsT21NXSiAblr1SVRtSqo0WXWV5vA0IQjQ8j24mcCGllpUiVwnWcWbHCJv9xWnogwbAVrK8T9j8wBTYKEDgR7iClWY2AQIyGUhPbIFsXzMpAPStDS0AzCKB5Al3W4uzGMX73Dw7gPe84hrnxAIMB9ZTXQj5T8G4mqlojfH4d9jwZxmWvnUN+/6YTl9nvUwkFACI51QEN0c5HbFt4KryEwuFwOBwOx6VCeBkczGKAXo2wtqgZ8TJLgZK37CVV4hlQJSj0PLaSCay1R4QAInCJJxPz0qYc4CCWiQsEcFX6EDJxzuSu0SEzSs1o43HAvk9OgU0NMGRI4DREF1AG79TSYK9JLWo2oFa+b1oCDQlYCKC9I5wYD/C633sAt3z4DMbDAUKTPn4bShOUFjqWzP57/tsUtVBa0sgSKHImMbJ/uafdksx0esz6rum8ZLio50JTkCxPeXjVpuEzAGz3Q9fhcDgcDsclQXgRiEQ05kskJzIoScq+XqrqbI3AmgUivY57A2uzw1OpBKJ6Tfbvmj8Vlac3aHGEIAQqWbokiVwHU2pJ0yLMIgCMWuDQA4LlKQstJKIrQdTPm+qQKeiym1RD3FjBRJO+hgagRlIsw1IAXTnGQ9Lida97ALd/ag1zc4NEhvPEXWL9rFYG0ZMASM5WKyNmmsNLQlZsh3OsDD3emsgwJFRKeiHW5vsNqNrpzCPcs0EkNf3QKmPHhtFjbt48erQfug6Hw+FwOC4NwisilPOxrNeLKhqmvtQq8iqVRxRFMWhSQmldS88PqC73m/mBjBwzhRwbZvEMrIqwflVimH27dSYtCUJIGcCBig950ALTM4T79wuwLQga1rpdAZp0owDLJQM1lKwRocSdIRAwboBNAXT1PPavNPjd396P/fdNsDDfog2F6Bbt2oipaGYul7gJ6acuUNVSl/ZppVxD7RolkQyzg2pS7tXVkDry93N8zmltzzKw2vGux+/Z/KVwW4PD4XA4HI5LgPBSaBBgSq6acC3uC720hZIZEEqcbGpkEyuFKPYFMrUxP36u6ktE6W005SHoYBrlr6yRYprfa4quqrykA2s2uBaCoG0BMHDfHR14qQENkavWRFdcjOTa15ZADSANQdoAzDegbS3o2gXceyLg9193L44dmmJhrkUTpKjTWsecvc91YHBPJU+Ms6fjGgkmym1pYI0pg2b3UsVWKz91r6dtZsd+bo8vQUQoCsnhdTR7Nwyevm04vNoPX4fD4XA4HBc74VXSFXo1wjIz92/RYxYBJkilDhVx1cphbSQj0qKHkJatJRJqpc3pCho7VqoTVOkMSiBzFJl6bpOlQbN1oQpyIFAIOeqsaQjz44D9t61htRkCi9AeYWgpBgq5TdlkhcEPGmChBXYNgGs34K6DwB/99t04fSxifqFF08x4Z4kSuwbnoo3iba49ttLb3yJVU5qdLNhQHZBPKuqzBEI/79j2fVbeq6KLmvxma4Ny8YaIDq9EjBfahz1yx+jpfvg6HA6Hw+G46AlvuRhekgL6loZ+IUK5n2Zsp/1hsmSXZU174LST9BI/GZkrRC7JvSWGtyRBVGTOJuQyMcxZvjqIpiUSwxGwekLw4P0TYGurTRPpQTErg95EFV8ZNMBiA+wegK5dwmfvmuDPXncX1pYFc/MtmrJmyX87UwNhtcnZwKG+6Lwdvdg223F8zq9RqXLm7KuePUHJn4bWDVcpcvn+8yU2QIn1BAEPneWNj9279BwAm/wQdjgcDofDcVET3soIqpxI1KNb1doaqaOQeSeqiLBE6KQQvkqZDLm0QlXdbAEoirGpswRVYENJf8g32JCaoEHK9w1NUpIbW75aHdqWMAyCfR9dBbbMC0bJskBpOg3SBEgbIAPtHB4GYKkFdrWgyxfx6U+cxf/+r/egOwuM5xo0AZWHNp0ilBazvvpdTh7EbMmlR3hmKDDtU3UAC6N258KWK/XJxmwjW1VPLNI74agH2OwEhGx2j0gOnmVamh899ZHbFh/lh7DD4XA4HI6LmfCKlUkgEzapLs/ryFqOFiue1EABQSpSXCUHQKRHiJFfk4RWey+qh93yAFuaQlNzL3IzW0Mm0iKEBk0IWhMsaIJoNXAiwG0AxnMtjt21ilPdALQxQFrSHLJEeklvGLXAYgPaRaDLx7jtAyfwjt+7G7JOGM41yeeLUHmazXRQ/MZSe3ZnEhbKeYJkhdUIcirCKK+r91Uh1CWJV8h+2yQ34AlgObvn/4CtDMNOKFTgPjURrAO7H3PZ/NMv+JM2h8PhcDgcTnj/BhAo6PhUSWlQSoXSkGauB64ulatnV1VKqv6ztIa6VQzZOJHiy1LOLumAGnISQ7LaJl9vg8RPAyTZcHMUWXEpmJUhe4cJaFrCaI6wfnSKYwcZ2LEADJJvl1qA2vQiGQZgEaDdAtk1wCf++jg++McH0EiD4SigJcsnrtVrpBSJvAPVf5xtIGld89aL7mYqJwvZKpJ372xJhC28+kxsME4qP2+lqp/zwVI/wiyvrD6fKciDZ7rBDbsWnzMG9vph7HA4HA6H42IlvMpjpZDYPjfSy+qSVU4x2VWMy5kLl4v6q4NnRmoDzVgbUIbWrHiC8uOUCGNQBZSKMtxoYkQTin0hZGWX0DQlT3cwAOZGDR78xAlg+xbBKIAGlOTfFsAoAPMA7e7QbQVuecth3PqWw2jDAMNhUG8wcsJE0Cxh0jxbqnaU+YhLSUd1C7XnWarUBvRPBtTu0VCoDLnJS0Gh7BsCzvVOS7E2kHyupIZy8kJJ6KZDZwSB6LFfdv22p/ph7HA4HA6H4+ImvKJESiq/J7i0plVKYgBrDi7nx9IAWe2/lSrezMgWQ8AIIWgCQVUqofFglsJQq7ZWLmHk1ohnIr2SGtECqa0BaBu7EcZzDU7csYwVHoI2j4AWkBaQAUHmBLRnHdNNEbf+2VHse+cyhm2D4SAtL6CyXdj3SOt4bkRYyhCz/VU/Fmo/by9rV9VjoNdGl/YnI6ec1fm72Zdr91O2Woh+fH9THm89MEcEmQjJg2fjhofvWHgugCU/lB0Oh8PhcFyshJeK+lezOKruCyg2Ucr+0TL8X6qAKftL0WtPoIrggTRyLFfqlniGuuXN2tWaQJkUNlWrWhlUm1WAU0XwcC5AzkY8dOcKsHMDZEjAAMCcgHZNMZ0T3P4nJ/DQR9cxHg8xGAS0aqGgQFmJzgouFeJbD6mZuksSCqFElTahdLOOEwPq2uX0ihwzZlaRbDPh/Lqs3krvkytRaCiWh96H3MvAMEGZ6MDpSItj+pJHbZ53ldfhcDgcDsdFSnhLZlWPsCKUi+9poKz25FYKZqgjxMyXa4kMpVbYhthyWgM41wrX2bymFudcXbsEb9m+DbLC2/bsDAGhIQwaoA0Bg7ah4TBg2DY4dttDiPMbhBYImCfQdsGkCbj3z05j+TOCubkhhkNC2xhhTio0VdYJU64L2ZXedhNUnSZRdbhEqpWc4dnki/JdOUGYzfKtdGQz/Up5fp2fDBGzDPc+3uznrZIe7PM+MyUcX5e9T7566asAjP1wdjgcDofDcdERXu4x2POok1QPsZUyA1SkLl8sN3KaCSzlnROqFILyfHu0iiij0gVRYs+k2BsANBC0Qf26BAwCoQ3JljsMhGETMGgDhoOG5je0WL37BFaWO2DTELR1gGk3wJG3LWNyH2M812LYki6DKqJLWjcsfXtBkBKvhlK9nJVaKr8UhfBbokN1P5CH9uqBuIC60lm0BKTUE+f9fD4VV9IyZyPJRCSXiVD9f2Xv+88Itm0Yf+nu+cHD/HB2OBwOh8NxsRFe0lbhMsEfqtpcSIrUsoiwHBMW+paGTPgYhUlB/aiiSQ79Ya4QQia6Rm5LyxihIaJgfl716zZB0DSEtgloQoNBALUNUdsQjZpAwwbpNiAaNQHjlrAw12KpAdbuPARsXZDuNOTse08IjghGcwMMhiGpw+Yn1q/U1KSXMxkvcWlcFN78mNUgm4e5UnFrm0JP6UVWxSmffBQvdbmr+Hxrglsm1cpnEaRva7D3JiFLjCt+bQKdmgATwTWPv3LpnwAgP6QdDofD4XDMor2wV78mRkai0CtIIBIECToUxb1YLFN8AxHO6QTLJWo5nasidlyRtH7qQbYNhJQLEQgSQimXaAJRS0BDAYOG0JJg0ACjJv08aoDhgGTUNlgYEBaXAjYsrBGaKHz3MsJZpuGowTQI2gkQGkHDFnNGqQKZlWyL/gwBScipDUZ0076hlHOrA3xClDKKoTFjKNXLiZCShrMpKZZaf5W8/+szqVz3LDzrxVU7b/rw6pY1qYjxOSyWygBcFJLDKzK+ftvi145w7I3rwN1+WDscDofD4ahxYVcLc21fQI6t6jd9EYSkGoyinse0lDLUl9ormwJSO1pjZQ219xRSZcZKTmow324bUrZu+howIMKQgAEJhg0wJGDUEEZNsjLMtYS5IWFxCGyZD9i1m2jnUzbF93169dZP3b5+crg5YDhs0LQl7cGG3Sh7dasBsFrVJUl1ydm/K1UiBUrqQm7MoOx9tj1TrA5VMxtRf99W7WqNDa1V0WX9D9AIbSmjqDmtncBINeAm6Cc+hEA4vAo0bfPoL7lu65cjuVIcDofD4XA4LgrCK3aVnKTuVpMSoaWJCGZPyAkDFokF1mEzBjTKLA96CfVSGAJRdZm+bwUI2aebCtEGBDTEaAgYNIEaEhoEoWEADdSnOwwBwyYR31FLGLfAuAUWhiSb51vsuGxA84/bhQ8cmHvf977onu/58EfOvJp3zJ9t5wVNCzSNxZ2V4boAiz8r65SKLlKyBCiAQijZvFaVnJMXdJtCAEkp1yDzGtSwfaL7A2LPK/sIVZ4xmSqM2otiv4UzGq6Ukwqpfi7P7VVgYCqQIyuyeNOuxX/qRRQOh8PhcDguJsILYfQm+0t5gv5kyqKSpF6pgpSSCbKvoaQ11Fm6pn6GEJKimtVe5K/UK5gIOYWhDWkwbRBSvu5AB9RGSnRHDTBqBOOWZWFAsmncYuuuMbVftBfvvGPw9hf+5C3Pv3u1+8i733Hkj84Mw2fbLaF4ggOqr0AIrENmui0U1F6RfLtB17ceqrN0i1CrvFJSGQJVPXQU+pYI9NMYKNsZ5JxfsqTW9r0f9WdB5knp+YfP9fSCpbYCg4ioCUQPrUTMDQdPfuoVW/4JvG7Y4XA4HA7HxUJ4rTKt12iLyo+bL5mrIqs+VRgJrCbXApLftSi60IE1lBILYlBgEHGJIwMK4TRCGQSBQs/SMGiSnWHYAIMmfR01AXMNMA7AfBuwYdhgy44htY/dhTd/5PS7XvD9f/3idx1Y/jAA/M6bD+x78Njy+7EVMhgCbZNIb1F00zrkWLW6JQ51zm05OcjqLUytTQq3WTyCktdgxR25YliybluG9ZA/CyWi1dfKEoFzPbmzyQznPKGK75VscZD8+YKAKRMOrXQbHrV341cB2OWHtsPhcDgcjouC8BqJqtXYfF+lwlIdnUWCplJxURNcqvJ08yX4Et1lvuBcHmHDaFINjWncWBskfSVgEIBhSCQ3EV3CuBHMBU5pDIMgS4MG23a0FG/cIL/3l/8/e18dJ9lVZ3++3/dKWsfdLTLxECEJEQgeHAKLywL7g8UDixNCkLDI4kuw4IEEDxACIULc3XVceqZdquq9d7+/P66+6g67LJaZuSefznRXV1dXd7+677xzz/ecLZe9/52Xv/v6ify64MdtXH/5jj80e2Rnpcu2tAVKb1hm0Wa3cCS+LR84rE4m2whnCW6Q7+aVcW0fIVNmYW0OnjyLZ72iEDpv7fcjOwQnyv8diSYVW4QyriW6/iJFm3qVGYfT/SIk28cF1Qof8/hlM06IL+2IiIiIiIiI3YLwKlFsCRfg1UdnY6CgbIKCSKwgcSGB2TZ3KQQ2ZcGQSQiSMH6MYAbYPKnW6i4ZS4NWdDXpBSoJ63xdZlQToJ4AHYmgIyXUKySdFZbeeoLZ8xPKVleLsy/Z+tPXvvem1902gavbf96P/ufA9Tvz1tXJXKCSwhRVaHKdMCGBzvq1aq+NVPOFGd7CYHN5/e/GN6JxWFIhoboLR4pteoJPfCA31AbADdCFg4QIa4o5qDN2XuwgzowDi4PodAgIQEoZxdnUEgfhEM0C0t+UufvM6XkhgDnx5R0RERERERGxyxNeonJ7WnnDHk6t9GURgRop5aQGl0NL3ouqc2l9tTAHVgfr+03M51LSJLed9FZIF0PY6LFawqimOme3s8qY1kGYs4Cpubyef/eS4e+/5iP3vqMF3DPVz3vPxMTmO+6ZuFTNUUWlU2f6pgmckmy/Z+KCFsSptz6RIiCnQi472JZRAO3Vy/CtaL4WrZzUYJrS7G+eTJab5rjiLkbcY9sfSAJFOIyYe4S/M0BQpN8AgJQutUBQE711rMC0zspRxyyadmx8eUdERERERETs6oSX4DyofvrfJhQ4bmaHrsxQlIvlcg1iqq0ZTXkrAMQrooGP1ZVJ2NpgaxFg1uUSpklNF00IKiaNocpAhyG6XdVEejsSzFqU0siievPMP46d9YZP3vt+ABv+3A990e+HLutXsrk6i1BJvSc4TZS2UTD5uDJDbH1qgwQ+Y/NzwNoflFd87c8KS/g58AATiJJAym2PNbPFFuLi4TyNFR0RRyGx1ooy2gbdws+L+NpihvZiCwkUmWdqCDcR0FSEHa1izqFLpr+kC5gbX+IRERERERERu7jCG2zTtyUw2AEsRkD0QDpyi6mUJ8sMN5TGbAmyuC15thW7jFJMmfXxJpZksqBKQMqss3ZZdAoDGytDBegwaQy9dcasRQn1z6tnX/7dyDfe+bm73gtg0//0M5/x05E7Nver36p5oqp1Y21IoUssWFscEmtpML5cS35tPnCo+pof3idWOBJK/uc0Krl9n0iVgsGsD4FJl1ggzO8lBEURuuACdnhQdNmESJkEMxhQEtgbAO/rDaYUzYWNlZ81NydsnwD11CsnHrVsVmxfi4iIiIiIiNi1m9bE2UTDjFc4S4JAq5l6V903g1mOpBDW7YZb6t4CYYmeZWQcNKsliYklQ1gyoclmxbzVGKin4nJ2O6oJeqqEaYuZtkxPG1/5Zf9XP/qtB04H0P+//LFHr/jj0K/3eeWs51Sm07x0nFBJBdUCyJiQMZCQIAGQkqAAUEB/zACUUXepgKtGFtENayKBv9f8/GLb62wamCGtxAAK81umso5rf5squE3a/nKOqAq53zP8n6f0Rw6jHSiMbDBpDdTWuNcogB3NfPpjlvY+/8J1O/8IYFt8qUdERETsdqgDmA4gNx9z278W7acjmuJMUz6NTaGxtf2rgq8LDX5Ae1h8+THab+fg4/bnIP/Dc5TgeajgufAUt9lSpsLcXgBoAcgw1RZrJLyPLpCpUAsVV5chK+L+zMwEJXorXBmKBNZJDSK+rAKk9Jdw+IoRl7tldUsbz8XEJh1BtIfXKL0pAzUmVE0aQz1l1FNBZ5Wkt87UszjBhm4e+uyPdnzlc+eu/xSAgb/k5/7eT3Zc++STum5dNb/+pOqOBFkm2s6QAEkhfohNERJS7neTkIKyg3dkSC5Ex3wxIIogDKhC2wyECEp8IYV+9ejfG0SgTCaYhP5dWzVMcGzZkWKBl+VNDrKQX4mAcpyZQMAgqKnsDgG5DkkxiQBMsmVcaN6c5AnPWT37pF/cv+Nb8bwQERERsfvgpU+d2fvBt8x+28xpyUkgUpxIrqRIQFRACighFjFnMWFFSkT3SdmTlD/zKCJhzRJQCBEpACxKvJBCVpDxQpsoKBLRJzIicidCAhEJFEFATCLCLCJCYNY9WBDSHIQhYrZZ9e6mgptqEQBKUDCRaFZDJAWbE6Ii1gFGAiESBZAQiRIh/aDCIFBOCXIoRqGfoRAhB7c4qTfH77mt+sujXn7XzwGMRcL7KIcAYksTXJ4sE6SwhVwEUTq+imGirYjN8W4JsdlSZ6P4wqq4hqyVvKoMMmopEeuhNRZdI0xAmuiWtUoiulwiBTpS0VaGKkt3PUHPcsb9CY99/JvbPnfWBVv+E8D4X/pzX7UNfXfc2vjVkmNrR9c6pavZZCS50gNsCZAoRkpAbqPIREBCSIRQQCceaM8uNH0t7BCfJqnEJlXMqOLaQ2szj42mStYjbewJDChlvLxilFdLci3DJQGLy9IopWvYj8T9Fdwf+JH+9u4rJhVaQKhRkGwbV9PXLu552fn377i0CTwQTxERERERuwee8cS5x61axG9P+1rTMSoQYRRQUCIQ+6+Ecoky55Tg7OGEGbvhaGMzKTi3SFj7WZJXDRkundPIbokSSpY7TUCCL4IfrydzXnR8w3wvEQVSMMJPOBNTfj98TtY66BOTDJ9OBEjNW72BopWP3X9/egO00rtHYNdWeImDQ8ykLChxW/Ak5WPMHbB2rz5oZCMRo/eHJQhiWtr0Y7FLOCBwon95TORsDFVjY6gmtipYx4911hLpqRN1r6jiTiU7P3zmpjPOvbTvq/8Xsmt/kq+cNfCHI4/qecW8+enhPCRIEzLZv4SUlMvmTeDfCpuQYNIbWAQsCsqmVIjx4Yp+BRDDvdgKtyiwsyswFJTo8jOr3FKwNrB5YSsTbSal3y9sb0jw9/SKOyYtK+1//LaSkbZPMgObRgvMnZce/rS9Zz3vF/fs/C/4ba+IiIiIiF0XtcceWn9Runlk+vB1BcbHCc2skKwA5QIUIigEkosPERKj4Srl7XNa/GK3S6lJpiGTErS2eg+dIbhtgpgtQgqaQ4kCXlJKlBIX12lFG7YD40lQEpVY0UmCofrgDcHsuLEn2u/BCEqpkgJJopCkQlwtJK3mVJ+dY+NY5Y+nndn3TQCNSHh3CSjyM1JiiA6DCuW24Em8x9QeXGQOV7cVL4bNAmban3x+LAzRZXYRXuzixwzRBFBhcZm7tVTQmQL1KqOzSujpYupanuLmMbX53V/a+Inf39T/jb/2ILvgntYDt9w2dv6JByaH1NZz2sp1dXGaCCqKkBWmAU7smyARnS7BQlCsr2I1qdU/k5BWb5VJs2DRnl8CQYihSIGV/g3qz5mKZhK9GcSAKHH1zJroKu+nDi55vTdYXJmEGGLsaLG7OwULEtwFiFWRJ9FdETCBcmHZPKK691/Y/cIrNw5fsH0suzWeJyIiIiJ2bXzp9L0On1sfe1J2fwtj41WMNoFWAcoUkIkgV0AhQkoYSsQIM9raqIel9flDBQ5cBWj1hlxsvN9sFCmTW80MfGQnyvMr7IaqycWDejLqiwDczJEy9ynEDYxTbngHl+dqiM05jqlUqqV3u5XboU7MkH1SCNJUi1gpMZIaocmV1o33VS6/fyt27EnHzS6u8CakRTt/YBVuoMoMrOlrNqdcQvzBa4edVHB1ZA28ROJtDTDDaUR6IIzZkd6UROfscoJaolMZOiqEjopIVz2hnk5Cx6oKrt2pNr7zC+s+fNkdQ9/5GymN+YXnDf3y0LUdL5g5u7K2Oc7IWKGSKKQFocJAxoJE6ca33PwOEtI/rzJJDtqXK9D2In31a1vZlNJkWZmfX2u6/ncl5jUPU99st4aMs9df1dpb3EW01ofFxp+JoAiumC3xddtRlLjHChcem/Cg/172NseGwUTYOi5Y2M37P2HF9Bf+6Pa++wBMxNNFRERExC6L5PhD5Lmd4xPzBrcnmMgYrYLQKBRyBWQKyEWQK0aujIgjZCwOgIi2B3jiG7h5xe8uSrALXNpLtBPclivYHWar5lr+APb5/m72xyu0lm642SCXAmVSklg/MeZALXZfY1OoNLllV4bFOjLVqNZs7RYFoZJotarSwdgxnt7xrV+Mnoc9ZFhtdyC8AlHB1RTcNrdVJsUdiAHZClIWLDVjN9Dor6TCsgUyRJHJl00kJLpJjQlVJlQSQYdJYqhXgJ56Bb29hOqKFFduKx56+389fOq1946cjb/htvqnLhi//bknN39++ELeq7qF01bGOh0iEWTO3iDICZqki7U2iFfATVavsiTRRrIpChIbJLCDBFe+EhRUWLJrPLy+nFn/3grxl8sU+qSstUmklNDghwU0kfa6PEpqb6jw+tv1SkEQKoRk3WBR32tB13NXrB/45UPDpbrmiIiIiIhdCKf+69z9Vs7Mn57fqzA6VkMjBxq5oFEAWQHkQsiEUCigEEJhbHeiNNFVygozfn7NTIFBzIi0Pu8wJAhhsIVKYVAQYFtIfQyn3ZVkUIng2vMpO2uh4S6sRR82Wf5WcGO2pBk+754ZXCjNSdz8ErnYVTukLixgpYfobUa9KhjEBfI0zW+/j37y69tH797Tjp1dmfD66yTx0VRhBBmJMkNUXukVN/9oSJed7DdXYlASVOKa4gmr6rImh9orq0seqgmZ6DETO1YjdNdYpk0jqqyq4E8b8wfefMZD7751/egv8Lc3h7d+fX7/L/Z/y7yTO2Yme6VNU0ZRABkDKSut9CrRtcOkfbwJEQoIhPV2hyKboasLHRIAwkrX+Sob72Zsz0GpBxvDvy6BMIuCHj51W0dwi4JNW9BXni7NIejII0Yp8aE0jDYFwQ2J7iPdzkTY2WQsUNj7yWvn/MuZV2+5A/9373RERERExD8Pleed1P3y+li219DWCsYzQrMgNAtBKye0RJApo+6KoFCEXPRAmyilM7qMzcF1gIpyvCEcBRORIFM+OM9QkEpkxLSweZTNMEsYk8qsz43u/MlUEteYyAzD+1khEIEM53CdA6R8YZQrjtIlWAxAWM8UZaJ5iiXhieHtlQ5Cf4PuPuvc4Z/tiQfPLu7hNdsIDLBSbtvAX33ZrQubuoBSfivD+2ocoWJy/hsQIwG5corEbBVossulnN3OlFCvkXTXmHpmJFRZU8OlG+TON336oQ/cvn7053+v38DHfzpx68kvav7qwAXJW2s7q5WsEFQSnwOcEZASITdpDQmLGTgz8WMMsBjPMwGKAVZUmutzV6PWqi829YJNiYS+KlVQblKQTCIGlPVLK6P4KoQXylbppXAwLvD0wjxyWEcsgVIc/tsehqiPBSEBy/ohSdbO6XjBwXO7zr95+9iF8bwRERERsWvhjDfNO2TlXH6pPKh4bLSKRsZo5IJmATSVoKUImQIKAXJFyJX17mpSq6DnTJQ9v4jOXXJmPDvk5vaHQ4XNeAxMnCaLOQfCK7HOymfFMgSpCdCWA5eGZPkKedukLckiaLJLyiq4yolzrlRK2UhUPU+TkleuU2Yo0UkVRuRFkiigzvmt96ofnH376D2R8O5isHYD65nRW/OYFB+SUJAkYBVHV0tMrrrA2iMoaPCyB2BChARkyK5OZKgmJomhAnRUga56QtOmJ0jXdOOCh9Ttb/nEXe+6d+Po7/7Ov4bWRReN/nSvl3U8vz5DrWi2IGkilCZAWhjPsVFttbIbtNM5wzs5MzwXBLHbImSjxMIM3iBp2w6ZWWYsOr/BGkXKqQzlwTMyi4bdboFYC0QpYbd8ta2vSKb0806GUZK1F5sGW0B/A4ufvv/MF9580dg1AEbi6SMiIiJil0HytBM6X9qdNxcMbE0wNkFo5oJWYd5Ek92WAgoljvQqAIXSA2t67kOrsspGf7lkBnKqrrJ5/qUzUbkDgozgA9js/8nqLgcNoppXGGsCvCpMCDiMU3gBEuXsCjY1KiFGbqJRdRKTln4TVzWhybWyDabm+Sck6OgBdozjrh/8ofVz7GHeXc8KdmEUyoXWkc9gtdc4EmwPmCunILPX1+jaxAVTx+sqedlUBuurJZ2zK6gkxsZgLAydKdBVZXTXKtI7nZHs1Y3f3IcbX//xu99678bh3/0jfg+nfHXk1o0DrSuSRQrVqibiFRZUWEzVsK0Ltj4hnTBhTfIJGaWXfEud/V1ZA5L1SWtibC0g4n+POtzFZBD6xYKCKmO2viahYNEwDyy+SlhfRSu31PgFg11igyW7EtYTl8hxsFjpaVlZPwzu6qie9Jy9ep+GWDkcERERscvg46+ed9jKeXh2sUlheDgRbWcQtBSQCSErrJ3BfKwYmQBZIcgFJrmBzH10C2muvBKcK+3/zZ1CzNoSURhrhCLzrybQhQLyAv7fAv5xzPBcpsg9p7zwb5mYzxX685kS870JrYLM1+m3VgH/GO57CYqC9GMpIBf7nPSweRgDkRBQqQKqLvmN9+Zn/+D6nfftqccQ7+LPX8wQmhApR2o9oQ2Hn3w+nd7EUIboamN3wmRy6/S/CeutggppL0wlJVQZqCW6JrgjBTorgs4aS1c1kd4ZTLxXN352V3716z98+5vXbxq66B/4exi/4oqxs5szsw316aBqwqgkxmts83jNEJsdumOT0cu2nMJEiXE4JWoIo/U0J6H1gwI6GnqOoJVwfbOxLxjPrh8MNG9CrszChwpK+bHb/9xtqQylZrZw6i0IKTQJHjSRQdaPqIUHLp/2hl5gZTyFREREROwSSJ7+tPqLu/N82dCmBGMTCTULoFkALSXICkJuiGIuhgQq0WRU2Ci+CoUSKKsAK01WldLJDfo2cepwoQRFgeD+glz01+ciyAptjSgE5jbyjyswj2+egyWsAkdsc/M4hZjbCzEWDHHfuygEuVKG7AryQkEVlkgjIOL6OSgj9ymjVBMz0oTQOU3QNy43fOrHQz9Eudw0Et5diO6SznkN3Jt228Dc7pVHlFVfm0ZA3ktjs3Wt/zVl056WaAtDjRnVhNCREDpToLPC6KklNG0mk+zdgx/cnF/x6vff9PbNAyNX/qN/FZ88Y+Cy7c380nRJhrSia4Z1XJohvoBTs7XNo6zqcmDfoLCumS1v1GSVA2+Sa7gTcZXOXmH3dhPPQafIzLWXJKHyLn66FRS23QXfQ8qxZJNJ8OSqdCbB5mGCJOnhzzx41skAKvE8EhEREfHoxn+9fO4Rq5ekz803CoYGU4xlhEYOT3QFyMBQQl59FRgyKoYQkiej0kY4jdfXkeDCkFVY9dR8XWEeU1iTXRV8TrSSXMA8BjRxtRnAYsmxyQXWpJi17cI9Bhy5tR/bn0kpMgkUpljDEF5R5nGDZlNys0eMWg3Ia0XryjvzH1y1tbFuTz6Odm3Cy74k0NkTYCYiOYgDseots29AYXK5tAlZtZeRMiNJCAmzIbuko8cSoJYQOhOgMxV0Vhm9HQl65xCyfabJt6+auPRNH7njlJGJ/Op/xq/iHmDk2uvHf5HNy3fWpitUU0YltYSXPIknIAmIPzN7Zdfk/VlrQvkigQK/tFVlxZVxhLnG4ko/LBF1fNXbG+D+cM5G4QYGAoKNtkG2UjwaUGqxcdQ2yAOWIOmBCMgV5KF+dO21sPsl+85MD42nkoiIiIhHNTqe8MzO13aOZ0sHNxCGxhmNDNq/q5SzIeRKkDk1lEqRZJpQSvCm4+BFEZTSHt7CDERbQ50ALs1BpzvY2zSJVkp8qQVI5/uKIdaWqMKT2dx8H028zdcrZcgvQRX6uRTiyXmu9PeSwn8vcap0eBs5pRogECdgE5faOVOhr4WrPv7T0Z/u6QfSLk14STTVYdLJrm5r3CiMVrEtk6Oymskmo1a/aVW3At1aVjE5uzUG6gmjowJ0VYGuGqOnzpg2l9HYq7c48+KR377+tJvePDIxcc0/8/dx+sf6/7h5vHVBuriQapW1lzclk9qgB+6sJzmx9gan2vr4EybWFwwszvbBaCO9pnnODcAFCm1CPunCBW8HhNiyYGfGF/icQUtagYDoesLsoRyRbitha2vEEacGA0TMwM4GYbjBa5+6ds6rAMyM55OIiIiIRyc+/fq5R69aQM9uPZRhYDDBeIvQyCTwunqPriW/ypLBwtUMa1Ip5EkutAqrjOoqgfpqSalVaK1FQYkfiPMKLNyQmCWkMETXqq9FSFbN4JwSnwuslJjhOmtN8KUYBcg9T1G2RINcc5wSmynsd1GJgCRh1DsUVFcx/qeb8+/cs3NicyS8uzDf9fEKmpjZoSYOCJIdwPJtJCak2Q5RkVV/zdRjAiRGGa0aC0M9Zefb7aoyejsYvQsZo6u6iq9eMHzO28649a0Abvtn/0JuGcLgDde3fpLPK4bq0xUqKUk1McUYrOPJ7IBeisDDS3D2BkbwL8hUIkpZjbUqsGuOEXN/gMhYSUSCiTPr8YWrHdZ/Nr0COPW2NN1KbjK1vdAxqJpA2DX+iIcJ+cIKk74oDw8hmTWt8zlPWNHz9HhKiYiIiHhUouvJT5z2hq6JfNbgpgRD4ykmMhiyK3owzHhnlfHXKksUlTIEltpUUO9zFUdYyRFaZYiwNUQq0eqtbWwTa8Qjdl/vya8YcmrjOE0qhH1sI75oVdk2v3myHSrIBRRECcQM2+l0Cfu49rFgotWsPVC5Qf1KItI5q8DGIXX1N84b/208lHZtwiuQQgw5EoKUVFu2yQEuVgxg1qQ3AZkEBkNyWZCycs1pFQZqpC0MdkitMxV0Vwk9HYyuhYSh5R2t//rljh+d8uk73g/ggUfLL+WMz/T/qa8lF6VLlNQqTJUUqKWESiqoJmSG8DTB9Upv0CLH+vdkLR8UDLrZGDNbs8wgk9hAPjvXpCmEqq59IfqqEG9TKNcPA24DyZNT89f2vmAgsEuYD3wEWTi85iv4JLB4JwRMZCwbRmT+cXvNelVvDavjUhARERHx6MLX3rnsySvnqSc1HsjQP5hiPCM0ckErB7KcTOqBcgkGhfHQatVUT/KowtoAlCabsINr5AhuIQKhUAGGiy8T8aFkml+yIcK6yErs/rJoSmUJtFVtlZ0RE2OzcGdSODuFOIJtM+h16ZMnteKIvCvXgnIEGBLsYDOhkjA6OhXlHcXIH29onHXN9rFt8Wja5T28ZH8Im4alDyOGG0hzUVjmP61kiiN6OldXnPpZYUKV9AFjB9Q6EqCrSujpIHQuJgwurk18+kfbv/OhLz/wXgAPPZp+Jddtxs4/XjLxzXx+sak2Q1BNSCoJaS9y4n28qUms8GTXDKGxVXbFKLJarSWT5UsBCfaFivoVZx/LDa2ZV6IL4IYviCgbFJTzRPiEBl+/GHp2p7ru8byYHZH2PHnKwTZiBjYPAwXSo1+0/7yXAajF5SAiIiLi0YGDpmH6CSd0vLZrLO/duYkx3KxgIgOy3CQzKB8rlklQI1wo5BJ4bU3Dqia21kpg83dN45IlrO5UQW4WxXp5y6qteVMhaYUbGvNKsZVzxJFTpfx9jSkTtmjJvfmzqLXjGa+EBLJQYDE0Fr/ExI/WUqB7jmD9TvrjW747+Jt4NO0GhFeIxBdE2JY1XZSQBNFkZc8ugRMCm9gxHd7MpiZYx5BVEzY5u4LOiqCrCnR3EDqXMXbOqU58+uwdZ370m+veC2DDo/H3cvrndly+tSGX15YqVCuEWkqoJYxq8DOmoZXD5BRTYGmwirgd+HNXj6XECzHDgdZa4MsoiMUpwbqFhtoydeEaZgimicbVCouxRsC9wO33nIzJ9cOORLu78KSvJgIKIXlgUDpWz+t50VHzasfE5SAiIiLi0YH3vX3pS5fNKh4/fn8TAyNVGW8BzVxHcuUFmSE1GwdGPnLM2BBUYGGwKQyesIZDaAHRDD2xyiu8doswvJ8ggZLQYEfeDiECXX5k1GMxBDqwMfhBODF1TYGaTOQfh0KRKCxm8mTX72jr+aOungITlWLowmubZwEYiEfTbkB4ISSutcRQmpSkFLVFEDBrRTexii7EFEmQqQgW05xGqKaMWiqoJ4LOVLyyu4TQNzsd/uy5Oz//sW+v/ziAnY/WX8v9/Ri+4rLxc5rz8u0dM4QqKVA1OcI6m1fn8+rfBSElNgTXlFSwJqUJyPl8LcFlVyShiXIY9RaqvE5RN38X2yzD1qcrwQaOI9JtMWYC0z9ebrqxmb/eC2xJtwou0cNOOB9bF1xFE7NgqCnYMq7WPGHfef8GYHFcEiIiIiL+uXjVYTOWHH1M1yuqfeMdO7cyRhoJNXKdfdsqdB5uLmSG1crZuV511WYCZTy01jvrh7zs7daby56EhsRWrGdWk2h75nKKrZDz5OpzjNOPzdeSU3QFWkRyqrEl3GaYzQcRme9P3tIgQUoRux1acefVhPQMUr0iqM/OcP/G4rx3/mjnH+PRtLsQXqsqtmXHWu+o86WCtJpLcO1piSlkSO1QV2oa1BJNdjsqZBrUgI5lgm0z0v5P/XDnRz+uyW7fo/0384EPbL9o60TrwtqyHNUKoZJAbDavLaNIrfJt0xgsObUJCm05vWTYZaku0RBJNlI7kff4mjuZoTFLVsuV0BZ+s4ZK2zw0xd9cSte57mbnbQoKiYP3VSnOIWiflnXDknR0VJ/ykv1nPg8xmzciIiLinwk6+aXTX7awt3Xo8P0tDI5UMJ7pxrHc5N7mJvPWDpT56DEfIVYYa0EhCgrKEEZvE7DE14X5GJIMQzQR9Lhae4MpBQ3aPf3eozUbiAR7k65INCTE4k5Ffv/SnCvbrBHl1tDg3uKriV28KmvrYs+MAuMim39x/sjXAIzFw2k3IbzMZGKxxEdckU4KsEpiYrJ3YeqCmQlJoi0MKWvVs5IQagnQYTN2U6CzQuiqE+rLGBs6qjvPOHvwo5/63sYvABjZFX43DwJDl10y8fOJ2a3++owc1RSoprpII2V7AcBmGM1nEjP7JIfEWULCiwj9Ig4b2dimY7hCDzPgxlRKe7D+3KDDzSvC9mtEvOXBU1NPsAmTUxuCfGCv909+X/u4wlE4ndLbUiwPDBTTDljc+8q1M+pHxmUhIiIi4p+Dtzxu+gGHHVp5JW0cTQf7KhhpJWgWhMxU8upKYJNZq8REfokb8LL5uGLivixj1VFkPs3BpvZYPVbrwd564JMUxKmsJVZOBOe2JUa75UB/nXIiTXl2Jbgf/OCZWOXGDXf7bHvfN8DuX7a2zETzmc6aQnVWITffm/3yU1eOXhOPpt2I8GovurgYrcS0qqXOgwrna/FETm/pV0j7WasJtF83IdRTrex21BjdHUB9OeGhaqXvo98fOO1zP9zwFQDNXenX84HT+i/cNNj8VWV5U1WroKpRsV3tMBlrhxlIs6kVHPifrbprPdEMH0kGu7ljIhPYT6o5TxFIgZjaXupSGnpD8NK3FzHaH1zOUDarSIkEu0PBtL2VWxNDS4Oh2IYxe51Yz9hunyAZaOKgZ6yd/q8A5sSlISIiIuIfjsoLXz3jNbOludfQ/YKB0QomckbLZO0W5l9lmtSUycfNFel0Bkd4qaT+eluC/trwvOEkEDIeXJulSzp1SMJBNjtQ5s4hweOILpIQhAlDYecrvFfXEO926uuSiES55wQ74+I6BZRrPLUzOAkDtVQwbbbCUEH3fe3nI98C0IqH0+5DeIVYnIeXXWoenHc0gZX64X27Jo82NZ7dWkKoJ0C9wuioMDqqCbrqjNqqBPdVkq2nfX/n+7/2841f3dXILgCsAwbPP7/5vYnZ+bbO2RkqCaRqkhoS8rYOXzPsPbvMluT6Ol/nx3VKLtosDFTSVMu1wOTKLdp9CiT+6tUNCaAcP4b2a2QK1oMproT81bFNCDZJheGQgSPoQgDj/iFKpvfUnn7y2p6TdvmLwYiIiIhdDB87efrRB6zCC+XhBvX3VTDaTNHIyeftmkIHZVIVfHICQQpzG8jxRTFZ70rKRjifhOC0s7KAS1OfVvxQGrz/FgiUXmuZ4JBVO3XYWxmm8PsGNNlPtPhzmU+pN7GghvQmCaGaCLo6FNIZqrju7uz7v3pw4oZ4NO1ehNf5WGy+rs2LTQwBTklpsmtJLwMVYl0qkQC1RGfU1lNCRwXorCTo6mBUVyW4C+m2D3+z/9Tv/GrTWQCyXfVXdPqXhq59YGN+Aa9oSa2uqJKIKdUwjXJsLwLMBYIZbEvc79Mouww3zFby4RK86msUWfv5JMjhpVJJhLWeSPB4gbILMYNo5vGlfB1MQbmIOB+3zdqlwBIRep/K649b9JQuvAArTBQs9w3S3MNXTH/dQdMqB8blISIiIuIfg9VA77Oe3fXG3vHmgv6HGQPjNYybCLK8gGs+s81lekhNF0ZYpbaQsPJX/GyIlGO/UPLe+hxdN0gGX0Xs3rciigSElcKSiqkr7mGGrsUkGHnvr9V02Z233PmJ4GdfzKnPnmcTJidKpYElc9pche2j6pazfjBwNjBlpFEkvLs23/XXPMTwE4ssuiqYGCk0masQGd8uUGNBPdUHiR5QY21l6CSkKwm3tWjDe7+45T0//N2mbwHId+XfUR8weu73x88a7c0f7JyXuZ+7lggqiQSKNyFxaRbkSK6NLiM3yEYmOcH7eAFjHyGfzEvmqtbaF3zJBAexZrARC2U1OKgEdk16hvOSWzxMQ5uwI7AkRssV5cz+REHci8sxbFN5hUBQxKSwdYKxo1V57PMOm/dGAHPjEhERERHx98d73zj7qavmytPHH8ixY6CKkYzRyBmtQqu7uYjO2lXsa35BQV1v0FxmFVtTE2wJqDIFEzolQXkrQmBtKBPjKXhHsAPp7yMua9ecjfx5RqTd/tv2+OJUY7j0Ip9yxGILtMRFebKxMaRGvOrqElC3jF9xZeNrv+9r3h+Ppt2P8JrjVg86JaJTBnRtLrkEAk12tWpZYUEtMfFjCbSVIYUmvHVCuibBjWP00Du/sOldv7xs23d2dbJr8bFfjV591335L2hlpmp1TfarqW6Sq7KgQsp4eUnn85JOsmD4ljWn9JI4u4O72Aij4ch6jajcpBYMoZErkvD5uOGGja2IDi9tNKH1t7na4VKOGTmP1OTBN9W24FB5ATOklwC5e6dwV2/tBf/vsFknQ7cwR0RERET8nfCYbsw+4QnVf+0YbnX3bUox1EoxkZNWdxUZtdWQXohJX9CeWQWtwuZ2LQ+azyQkmOZUoN/354OwzkF83M8UxDQguIJy6gKmkFSJSooykY8jC8+NXgm2z908Kx9cH45eG45jYkUTQrUC9M5R2NSnfv/xc3b+OB5NuyfhBQSSgILBKkJqsun01Q9BR3GJI7lVNlaGRKGeivbudgDJqgqu3on73/nZ9e/5/TU7zsXutSXQ+vnZgz8crBZ3di3NNNlNgWoiqLLSDWzW22v8vQwgIaWtIkBAdMlZClyZB5PzFLlEDArUXftaZnH5ZtoDLEFWb3hd7MkvBwsF2lvT7FBcmNBhTRRSti54kkyPfNVODGZBq2C5rQ8zDlo147VHz6sdG5eJiIiIiL8fD/nw+xa9bnGvnDBwH6N/tIaRjNBQhGah/YS5SVZQSlf35rYxTbSlwVkZgNKQmk5qUM52oEy8WGHsC8WkqDCCEE86T7Srvu6cElgRyDx+qDZPfgz4DF9BIM6QP2GFpUzWTmjnamxRVKKtDdUEmN4ryGvc98uLhr+2DhiMh9PuSniJRVypgUlqINJZsySmUEJn01UZqDGhnirUUkFHSqinjM4OgJcn+NPW4q7/d8a6t118y8A5aJcDdwN86oLs5ptvyb6Jlfl4vVfpIooUqKWMWkKoUDDMRjatgUBJ2LQmLrGBWMeRMYXBX+RKKlzVM3mx1g2tQYJKRHGRZ25C1S4ozpdrvdoAc3jImglW6wG2W0LiPcYSXE2Luyo3UTFBuLe9ageEEhJsGxF5cAgHveCoeW+pA0vjUhERERHxt8f7n9zz2CMfw2+UjUV16/aaVnczRivT6q5uVNMlE4WItjMopaPFbHSYClrUlIkkg09UsPW+oWgibWTWdJa5/UB9ljBJDZaEhrX1qq1mGBKkPoRDarZAwp9ownzdsHYY1J7aIGAQEjYRZCSuR6CaAJ01ha45gjsfaP3q9ItGLopH0+5MeAHRjWDi7AyWkFXsG+shrVqqYztqKVCvaCtDZ5cCr2T8YX3zpted9sCbbrlvYHfunFZfPHPi7O1586LOFQ3UK3pgr5oCepDNx5T5Gma9dWIH0EI1nUu5gHBlFBx4eyksqKDgxSwwJYzhshNEjyEYYHNqsJ1YNe3kNhbNLByhiiuPEFvmN69oSn+WvcInE+J997aCVKX+lLc9fsG/AuiKy0VERETE3w57Az0vfuXMN8yWfPG2BxMMNKqYyIFWIciUIAvU3AKEHKaqF6QVWtjBNJ23q4fTggU9jPSRgFhOXvjNeUOZWY+AfXqa6pIUSjaE8GEkqEsq+XntPEnpUUo+3jDRqL1Uy5I1vaOqhbxqSpgxGxhR6rbv/WHo89gFk6Qi4f0LkBC7WtkESv/LYrJ29fRiJbG+XU12axVCRwp09hBkRQW/uT+7+rWfePjN924b2+2vjs67fWzbxRdmX8kX5ps7Z+eopiS1hI3aS75umAgpQt8ufMC1JbzGOsLst2RK9gWQHnCDzfRltxgws18Ugitm5we2BNpcvdscX3vAJq4x5xFsCkRtUTASHOriVF9noHDNOuSu6ZlASlhu3JB1LJvf85p/OaD3WXgkP0RERERExF+MM06Z85xVS/DMwbsVdgzWZCwjNHMgK0h7d5WgKIxtQQlUIUEphKn1lSCFQdmMWyOPBIkNWu0tV8wDgOhMzlLKQinJR9o2fAle4ZHwZgKDg1pgP2PS7gUmKosxFDJmU2Rhz7nMweyMKY2qJEBPJ1Cfza2r72x9/Ye3jd0ej6bdnPAqBWEqx44lCIfUFKqsG8bqFdHRY1VCxzRCsTzFeXfnl7zstAf/3/q+xhV7yh/8ZR8fuPi+7XJOdXWWddQVaS+vtjNUmFAxv0eddEFO7SW28WTk3ycGiy78CKPKXDUxjL1BlI7fJu3jFbPF47/GJyeQr08zTW3kbgurjEP7Ax7xir09xzckx9T2sZQWTBvuPTBOcvuWfPHj185782PmdRwRl4yIiIiIvx7veEx1n6NO7Dkl3dGatnVTBaNZQs0CaBWEzBVNEHKljEdXZ+xa/62yRQ+CUtKCGPtCaRPPEk4p7waqtnkPf07Qpgai8nnGqbul+4efRXAuo8CWa28TsPEWl8ivi+Zkd07koE2NTStqwkA1ZdRTxsz5go1D+VVf+NnQTxBjyHZ/wstE5CM7bLmEMk1qmsBpZVehljLqVUZtOqFYWcUv7mxdcvL7737L4Hh2yx72N298+9yx/x6bkV/XvThDNdXlG5VSTJlObEhgyzuoPKwGq8KKe6GWnLU2S9dcCevPG1VXjGJss3vbr3iD+mB9k1l4EG4hSYmkQtCWuwuTuuCvwn32ortcMlfuCr6gwn+tfS5pwlg3KNg8giNedNiCt9eBJXHZiIiIiPirUHnha2a/YXZXfsC2u4ChcWNlyIFMKZ3GoIDcmN8KG0EWNqYFKqyrFiZMtquZLF3vD6AgDaH9rlYs0e7ZSc43p9KgfA4KiG55sE1KXFiZ0wtReD8K5k58JFlY5JSS0qKUGcKf1qugutH3y0tGvnDDjvEt8XDaAwgvmIiTwLvLMPm7ZCwN5mqowqhVCZWZQL6iip/d0vrj6z7x0Jsy4LY98Y/+2R+P3Hf9bfkPaE3e6OgtUEmBasKoMKPCfmjN/+s9vVbd9UNr5YE2ZnIThL75Ttzn/XojwctaK7/EgR0iiGKxJJTtVTIbVViCNUxUUIZBluVqXdco0yU+LOFLgILgcLOoKhvQq4iY5PYtWZJW02f++7ELXwmgGpeOiIiIiP8bvvH62UftfwC9YPy+Ju/YUcN4xmiaRjU9nEamWEKMnUEPqtnyCWdTkJKJzi77LpJsso3BfExebpkshsAVRPh2TvMWWuUIbYRYgqz3dhLtw8/sd9DnKuUGtxFkxyehlZB04lSSAFUmdFaBnnkid27Kf/DR3/b/Kh5NewbhJSI2B4MgZaWvgkx9sG4TE9QSQbUKVGYJmstq+MlNxe9e+IF73jQwlt2xB//d5RNfHv/plgIXd6/J0FERHdmWGCtI4m0ik0gvKBhME3OxIWBiV07hVGDTCBNGhtnHCEktkcnYleA247NNmMskFr7WmBFYHChYkOzHljQbSUBQlK7Ewyt0UQUAZTrSQ1asQArUFJZbNrc695o/7V+ftte0p8elIyIiIuIvx1PnY84Tn15/T9dYvrDv4QqGGikaOTTZVYS8EORKITeRYoWIU3ULJVAgo+6Suc14dZXSFgf4yt/CljpQkLgQJiuYIgqFKTJ3Q+oqZQucmDQgBJYHCYhs2+nWn3f8acycm3wrKIGQOBFJD+IzUVAwoXdjZ88WTEhx+5fO2flN7CZdAZHw/q+ePTGzuKzdlAVJopAmCpVE9DBWlZDMFLSW1nHO9fn5L37/HW8BcPee/oe/6Paxbef9avSrzcXF+q65uc/lTYCqiXSr2MphUzvMZjBQD6eJT2nQCYS+jIIADiJYtJqLoHzRl08wkakOLpdIUDAAZ5Y2tyhY0gvYxAdr/C9P4NKkg92SYx9d5rMQ2b8cyC5+uskNhuzvaDDu2t5Y/ox9Z58yv7u6b1w+IiIiIv4yvPOUua9YNFOd2H83YedwDRMZad9uAWSiAguDzcv1xNaSTcBbGoKTRlBiD5PgQ46sStugmKOiU6Q3qDa66r/WVwG7CDRrq5sc/1Ciu/58pc91LobMCjMm/sw1lgbqbmqiVXs6Feqz89bFN058/Td3x0G1PYnwEhJhSgRJ6osmKnZYLRVUqwrJLMHEwi45+2r89rWn3/c2APfFP7vGmz8/+Ls7H5RvVfaW8a5O5TJ5aykZr5CpHDbh16mxOzCbK1H2Wy6uitjkBpJtY6M2JTdoYKOgatz7l9oIq6kLLj1OO0EulVEEft+poHQnpZAEW01+ERRBW7OO6UoXQUKQBwcFgy157FuOXvjvAGbHoygiIiLif4fTTp5x1BGPqfw/tUFVt26pY7SVollo724upIfUTH2wUoLCDHgVhlgWTpmlIK0hrI/3lgPlb3QeB0+WJ7ejWftDSHbd/VxRhLctlM9JEtgg/CO6BAb4ymOfWGTos4gb9E5If5zYKFATFVplQmeNMGuhyMMD+a8+8ou+H8ajaU8jvERMKSFJgTQVp+zWUkK1CiSzFUYX1OT7V+OcV3341je0Wq1745+8hNanPrPjrJ0dcnXPmgL11GTzJoQas1d5HfFlk9ygCaj3GZmhNrOdo7dijIfXNa5Z64JCAnOVa724MFYJIV9EEVQSh4sKXKmFaWqziRE2zcFYH8Kc4PCK3m03BVO2hLbIGEGwyBml18wVKLDctLVIezr5Za8/cu4rEP28EREREf8jDgKmv+SFXaf0FMXqHQ8mGJyoYjwXM6gGZIW2LDgrgzI2BpfCgGBoTRNQv77DzWwEybbexmAVWaD0b3gqoGDNhyWqbUUQaDs/ISi3cKefkKRQ2XbnYsvgy7LEzMRYZTdJbCSZaBEvAeoJY+YsAXrU/d//zdjHN49gZzyi9jTCy1QBC9IU5k1QqQCVKpDMLTC6sIrvXK7Oef1Hb3kXgPXxzz0Z597QWH/xhY2v5st5e/ec3BR0wNQwUym1gY3a60o+bC6vIbiJXWLYHlgUDKH5Igm7uFBpUbB5vT7iEG33aV9N7BV3uCixlLN5S18/+YuD91W4pJXDxXWymiPgDZXITZuKaUesnPZvT9l7xuPjURQRERHx58/Xp5+x8DUrFtPTRh8AdgzWMN4EshzIlehUBigXRVZA+2+1MOtzdPVy7QfJwl25drU2vEH5YN2AEIenAB1n5ssfePKdwjNKEL5g7QiOAJd67dvONcb7QGTPjya/XoLzH+Da1CoM1BJGVwfQNR9y+S2Nn3/1qqGb4+G0xxHeBUxABSmDU0FSASpVQrUOJPNzDC2oFl/+Q/GLN/3nQ+8BsCH+qR8ZL/3I1t/cvbnxw+raIu/sVK6Iomp8Q1UWVMg0sbk+b3K5vInL5SX3onVFFLZ+OPAl2Qxf39QWDAKEyQ1uy8gT4sRZIjBpmC0kuGFYONPkQQJrqaC2SBnCI0TXOF+vEJFgeyORu7bke73wsDnv3mtu5cB4FEVERERMjY+/fO5jjzmq/mbe0urs21jFcCPVBRO5Qq6ssgvkZgCtUDopR5n8XUdqQ4LbZkGzQ2PKKbshmQ3rgttFELHRP8Ht4shsEA2P9qSGxG39GVXYpQtZwmu+o0hgtbNqrt2hhCtwYrbnOWMpTBn1FJi9EOgbzy79/E8HvoqYubsnEt6cBZSAFdIKJK0AaZ3AcwsMzOXii7/Oz33PFx58K9B8OP6Z/0eMf+2z2786Oq24rntFjnrF+HhT3VaXMpAmhIrxFaXG2pCY/N2wgS21Pl6X1uDtBeFioq3/emCN7WAbBV8X1BdzoODqK2Dlh+ZkcgmF9wZLsAy2L3JtULqmWESZK3Q1aWH1aoC2Yd27E9g8mJ/wpmOXvhfAgngYRURERJSxDzDr2c/qetdMyZbvuDvBwEgVEy1BVohJZBBDegGlSJdM2KxdY2tQJh5MKSoRXEdiiSf5bx3ZlbbZECOAhPm5tiCpnKE7FbNUkywN/jGnqBym4HsG/zI8x7aiTkKCFPocqouzCHUGpk8DqFtt/fnvh864dlvzoXhE7ZGEt2AkkiABkgRIagSem2NgNudfPE+++8Ez10cbw1+Ar17Zuufai8e+hDUy0D1bUKuw1FM2cWUchF4jqCBGoO6aF7H4XG67PYPQw+s8UIG318Z8B+otG2YpU6i3lnWGMWXhiKy9wpagqtEuOpO8vO0PrsxjO2W53LLj3xdCwnLzJqFqpfLs009a9W8AOuORFBEREeHxsQ/NfsXqBfnTRu7IsH1nDSNNMoNqghyEXGDeDNmF9eh6T67P1Q2jwbydwLWfTZHEQFOUTOhP2WSeySJIaKErn3cQtLXJpMf1KUTtvDc0UvhyCW/ngyt4SkzraZUF3TWgdx6KG+8e/87pFwxcHI+mPZTwdi9oVQulEjAgVSGam2NgJo18/rzizFO/vumDADbGP+9fhne8f+d5GwaKczv2a6nODkW1CqFWYT3IZtTeSkJumK1C5BrZUvdiNRWIhGCgjZ03V1sdzLJlWth0jTAbEmwnYKVcUWwIKKNsc3ALjdghOCotWGS9WKUrcWqbptWPDCIws7ZbCAVkeXLjjlWqW2C54sFmx6Lp1de+6oh5/wKgEo+kiIiICOCDz+w+5vjH1d9E6/L61nU1DE2kGM/soJrO3C0UaSVXmTiyQqu5hR1SU7723YgN5cxcMRMYhCk3+1WJjgZFEpNzxNy5IUxesMVJ7TFjpTT3UrSZTGp7sxYLb8WziQwIhr/FiUnVhFBPgbnzFXZm2VWnfmfj1wC04hG1hxJeCEhQMLgAzSvQ35uMfuoc9c3Tvr71QwA2xT/tX457gJGzP7vzyxPT6Lre5Tk6KoR6hd0Amy2nqDJpfxEBKXQphbUjJJBSekNoU0hAPrWBfcdZEtQYkyGd3qdrW9XE1weLmKa38Aq6TIEZQapDuzYgUopHc1NpogAU2v/r2nc4aNzxlZOWPzOAgSbLteubi47be/pbj1rZdWw8kiIiIvZ0rAVmvugF3e+epYqV2+9O0T9awViL0MwJrcIMqylCXpAhvcavC5hEBp2/6weJyW3sWUdsoYJdPltGH1QJl8mulz58wZBRaoOa4oD9et+uaXFzw9VoH7wO5tbaZkZc5BiCGE/Y5lI/qJ2Y+RgrLM3sYfBM6vv1ZUOfvm0ID8Yjag8mvKOtapPSosDcAgNdychnf5J/+RPf3fZxAP3xz/p/x2kXjd1+7eXDX+HV2Y7umYVObaj4ITZd8KFtDUmg4NocXnLNwkHEmF0cSNwLPVwkbAUxnL1BBakL3uYQOq6CNSm4eFcAKZtM1qYB+8WOSlWTQRiwXVDd+jj1hlW4lSUAMRM2jxDu2pwd8JrHLX7ffvO7YylFRETEngz61OmzX7VmIT154FZC31AVoxnpRrUCQYWwuKIJVXoz8xQ6ubYUu9AefODTG6RtlZ5i7TaDH2V11hNbtwNohZHgkexOoxuCC/y5pe8qgcBSitcMTjXOCqijO225kz23dlUEM5aq/L5tza+eet7O38TDaQ8nvOjvz9POfPMOqWSf/jH998fO2v5ZAH3xT/pXQ73pP/p+sWFH9pPOvRuqo6a3V7SVgVBhdgNs1lxvw7FtWHaKKSLLQn8uk6sdTtpSHTiYcnX+3pIvuL3zXFyWL0kYgeaJNoNKw3Klr59yiM2TXxEp3Ud8PY5TCsiEAt+zk2jLoHrC646ff1qthlXxUIqIiNgTccaLZxxz9GG1t6p1Utu6uYahZoJGTmgqQasgr+4qoFAKSpS3MNhCCUNG4dIYYMonggwFo7I4M0EwdCZuJ89OkgR5vGbxVgFhLQ2dhecCU8lprRRwmfIhBVfBqcPuN5qM+WA3UacTkbuNEUR8mrKnjoQxez5hhOWS08/q+2/E+uC/GZJd9YnPmIHOZxw3r+cb545u/MR3t34EwI745/wbXUsAzVnjasNjnlA5vFvxotZgquNijI/KbTmBIEp3lZMwrHdJyNQ52lWK2C1cwZoQ2BR86LZdyKayYwmF1cL+apmCa3ASWwNZzvsVV9FGU5BdarsCp/LVfhvpDb/OqwVCIJatQ4oWzaQ1Ry7r6Ljk3pFrAYzHIyoiImJPwUtXdyx++7tmfGZuSx268Zaq9I1VMZYJNXOgVQhahuxm1rOr/Jv17irFTtS182hw9gZzTnGUMmjGLH3EIGL/9WQFDHYnBmo725Rz4sl7d6UcrUk2QpNc15E7F9jqemabs2t2PTkYTjP2BZtxX0kE1ZRQSwizphF6l/DATy/Y8aGzrhu+Lh5RkfCi0YD86cp808+v3HExorL7N8el92bbjl9TG1lxIB3HA9zVmkj8tpPS4eDKWl+FzNWvNuYr63mlcDNILxBC9nZHE93VtyOf4fZT6VrbhJFNUmUFpRXMkdiyl0qoXFw8ObGhLROYHiHRASgFh4u5gQhQYGwfLNJ9F9bW7Devo3HlgyPXxSv0iIiIPQQdXztj7mn7zKMX7bgRtLW/jpGM0MiF3KCaQKu7xtKgCS5Bic7dLYRMPCQZTy850urPLWTNDg4K5UR2LbyYW8mfK6jtfTLkOCS9XBJUqFySRF5pceIN+bMY288FsyyO7LIlu3qwO2FBmujYz1rC6KkJFq5MizvWN77+um9vORNAFg+pSHgBoOgbbQwBGI1/xr8PLrpo/MGnnVidMX8hDs37qpUsJ0N49eqjRNpyC8mTSlEmLoZAUHopYXIEuDTzSmxuIZc1Izr4SxNKsWSVIMbfawms9Vv5aDJr4JUSMRayN4VtOjQlmbVTvHorrL3dzS+YzOXRBUvFc0XYOVLUD1vZdcC0ejp468bRWwEU8YiKiIjYnXHO+xa85oRja+9q3d6qb9rQicEG00QOR3YzZUivEuSG6Nrdw8IMqenTC+t/7bkAgXhCXFqP0VYfj9I5xt6fAkGDSh/76t82hdfYISTw45KbXwtKksIkIWunszn1rqDJKrv6LWWdcJQm+v1aQuhKCQsXMlqdxW9O+/bW/3hoMBuMR1QkvBH/IIwC2egdxf3HPqN2yIwqrZzYWZGi0OEHLhBc2HmtdEC4uG0nq/xqrxS520nKSmwppVC8HgwxJgfx204uayFYmMRMtEmpKcdvNXk1FgiXT6KpyCwFC9/kOuJSExvaAsjtRT8RxjPCaCPrftyqzrUjo82HHhpo3ROPqIiIiN0Vpz6t97CXvGbmpzu3NhZuuiPFzvEqxjKgmQlaCshEkItVeHXCgrIqrk1kMGKDjUP3EV/eEqfcuk5e9Q1mRPx5xdvkfCNneU3nUlNn2JSG0uOxE0lCW50eOrNfy4aHM/xwdmLiNjXhZSTsU4z0DIweCO9ICHNnCKYtUg/9+Pc73/Ht64bvjkdUJLwR/2DcurMYPGxOOrT6cD6+Oso92VgSDBeYpUJ5b5X4DjS/4UThrCv7q2/rp4Ju1rHWX+sH1vUO9nEMUbUjrqVreU+FrWGXggUy4KPluuBHChx3aoE44ltOc3B3NoNrwRJo2DURMDRBUFk+8/hVncsf7Bu9u29cxSKUiIiI3Q5PX9Y5/30fWfDJuWges/2GAjuGOzDcIjRy3aiWCSETr+4WAqPoiktl0IkN4mxzvu3Mq7VC7Ft70VYuIfCWt2CQLfz8lEPKZr6D29XdUlmEb0qzdoXEzXeEue/ki5iIwAmZJCNCYtRcWyyREqOSAvWUMb0GLFxeTNy0fvgz//79necg1gdHwhvxz8FPr248+IzDu6Yv3YePxA5O8oxRgDTRdZYGP6tqBwyUsRhI4Oe1pBOhguoWF72YKEdxTY4imVE2MVtTVCbS9jHDq3PA5PnawG9LRq1aTP4qHfRIPzm5hRLueYih7OQjzkLFoaQQMPrHiboTtei4lb2zL3p46PqiiLF5ERERuxXq53x2/vv3XYZXDF/b5G3bOzDQStDIgFYOtJR+y00UWW7ydu2gmnLJC9oCJ2LdaRQMpoWqBeCSytxgsRszcxIIUVnl9cQ3+BwFFfUlMcO3gmqZxiu8QFCE5E5F4jrbmLUVImHW3l0WpAmDWUd4piS6tTQFagmhp0JYvlRhoGj+8jVnbD1tOA46R8Ib8U+Fym8r7jn8KZ1LZ02jfYudzIXpNHe5iW6xEqd6OsLqVxCzgIlTYcUtIuQmae1VPfkP3L/Wy0VUrnX01+OWwHIpS5fakhvcdbuVlQMloKwKhPYI3brmFksxPmPXky6W+YKISEgvmNvHQIt6aMXxS7o7Lnxg+CoAE/GQioiI2B1wzlvnvO5xR1feo+4Y79i8vob+RgUTLaCZAy1F2sZghtIyO5imTJMa9OCaiwsL9+vM+QWBGOKp7+TBZbJZYVYgodJKX27hNGCYXUWgRJBdAoMdRAsGqZ2aa89GplyJTFsaGWU3ITIk1w+qad+uqQ5Ogc6UsWQuozJD3ffV3/WfctG65gPxiIqEN+KfjFuG85FFGd170BO6HtMNWZwNktuSEtFjacqsCOIYYlsqQpglBhsVRt6jhZBcmsgvsuTXzipQybqAoC3NiAKagIpXAUr3D4ltOK2LqQbYJkeYT4qwCX4mQTmAnPSqCEWMbaOS7jWT9nrM3Lr8af3YDYg1kREREbs4Pvn8aSee/MKuT3Vta87dcm8VfWN17du1BRMFIRcpF00ofZsKBRM3oOaFC2WTLeEHk/VcCJXsDG4OxOoj0j5fQYGA0RYxiTBtoVySVCbHNGlz0Rcrkau1JzOYxiSa7Cb2YzOslggqiS5x6kgZc3oIc5ZX+i+6cfiDp5634/x4REXCG/EowR/uamw7dnW1ufKg9LjqMDpbEyyFENlBNQV2pE+ZlAU4W0J4Le4/Fh+cC2dmsAxVyuQzzFiUgJOWGtgobNQJFjsOutNLnuIyufU+rUciv+03T6UOh+mQRMyCliToG1P1A+alB66cVR24ZsP4rYhxZREREbso3nREbcW//ev0L8yX4oAddyTYPlrHSIsxkXkbQyY6hSFX2rNbKBtFFpJdOyfhrQnOKud21tA26IxJhBYkgacWj+jZtYIIh+mXhuwy2sc09PPhcLeQSQ+mBTt72tJgHoPZqLvsiG8avFVZUE8TTKsTlq7k1sbh1hef98V1X4rng0h4Ix5l+OHFow88/9ieWQtXp4fRDkryzObxiiG8QcYu2Lfb2CtwCfJ53celVvIS6bULoFuZvIyL9qgZaiOnEi5abtEUhPe2sTJhWYWRCaZYVNvfpia87ZO+diCioVIMTuSdRyyuHtxTSfpu3TZxOxC4PiIiIiJ2DfR+9f1zT9t7vjx3+HZg60AXBlsJGjnQVISsIJO5q5MZCiHkosyuIJkmNW+LEwriLck0q/k6IT2sBrivCUULAUpxYxTsGoZDyMwcRFI6icTtKFKwW0ftRRTBHIhv7SQXSWYH1XwkmWlPs3m7RKgwUEmAWkroTgkrllcwyrjstWfc867tGYbiIRUJb8SjD9n47c27Hvu07lUze2QfNcDajxWEg7t0hdBza8im2z8yjLdsRzC2fye9SonGhjWPVI7tbduuEl9FQf4jP2HrpAPjJTb6sc0ADvN6S9tmJjlCpKQCCNnYmrZYNMfN9f+ZCGNFgvGW6j1hTfdaEDbetW0ixs9ERETsSqDfnD7nrY89KHlrfq9Utm/vRH8rwURG2sqgjIVBkVN4C2h1N3f57XBFRmJmLiQog9c7hvqTIhKs6J7gim07A5vzjZTW4JIAQV41ZpDZ8UOpLc1lupecatQ2Y11uB2Uyim9oZ2ACm8iyxA6qJZrwVpnQlTIWziZ0zJEtP7yg770/vWf8pnhIRcIb8SjFrQP50LyM1h16Yseh3TkWtEY06S0tWBLm65KrG/Z95giu0CngweLivqhU/Bh2Qfp+dMtgDaX06QtEk4olCDalQYIFzPqJ2zzEbRaHcsSNfU/X5xAmD0M4FcD83Gbbi4gIQ62EcqVmPXHv3n0mxlsP3bczDipERETsGjjzNT3PesbTOk6rbSpmbVvfgZ2NGkZbQCsXNAtBS2l1NzONatrKIJ7gukFnBBYGqy2YqDKC2/uyg8FCVCK7dlV30ZClobRHsDKQr7HXt00ef2NSIOJJO3YCOGLLZOwPDF8fDHJ5u2SIb0q6QrhC2rfbmRBmdwPzltLIpbcOnPaun/edjRhBFglvxKMbF94xsfGY/bsHVu2Hx9VG0NNqpKYLHaVWHLvAhT3opaEDCha8sGlNPMH1EbhUWuQQkOKQ1Ibx4uSoqbSRUXNvDuJsSt3qyi3ArkoSbVtcQSZj6N/1mY/+OWnCy2bLi9HfIJDk849b2bF6887GPZtG85jRGxER8ajGKY/rfMxr/m3G52aO5Xv13VvF9rG6jLZAjVy0umsSGQrRpLdQuhuzcJXBmqwWJr9SBau0DWSQ4H2Y84SE8ZABpJSrXhYd7I5f+6CaX5ODck4EZjVCqaiCggphq4VYIYSN/YEISGCTGbTyWyEgdVYGQgcTZlQFy5ZJ/uD25pdf+NVNn0EcXo6EN2LXwA9/P/Tgs57U07NosToSA5zmeQJlJtREgi0pCn29FCx0KG1DhQzVpjOApmpFk0B/FW8nKKVAlBrQgwnbwKLgZQWn/jqPhP2ykteLfI5w+AzaLA7tD+BLKbS9QTvSGNvGGLUkX3zsiuryuzY17hxoqs3xqIqIiHg04nnL68ve86F5n13aWTxu4BZC33CnDLcSamRAs2A9pGbedOaujh7LTTKDHVhzCq9tyJTyMLJAz4S41ZrK7ZqlNV58rFhIestZu+WdNytUMNpOPeR3/9xciM3hJU/LiUg3qbGxR1jVl8MoMrgK4QoDdSb0pILlSwSNuvrpG7/+8Ae2jUXfbiS8EbsS8ptvyO484cnTV8yfrvYtBohyxSICEhdXpkoLmQpIpjMxtMfLCNoG0Kik5IYqbjnpzC4+5Stz5wUOYmdKtggK/VxhgYV/fvbxp9p70lYKLusHFGT3EqE0E2dMxMyE7aNEvTVZevya2pLbN7RuG87U9nhYRUREPMrQe9YnF562dhm9aOyWFvXt7MRQs0JjGdAsgFYBZIW4conMFUtIaedPKTOwJt5za3f3VBgtRj7eUqQ82evPF6xJM0K7wmSSa88ZHJxFfO5uuUjCx45NmsNwt9vaYDbnGoYdUmMwCxKCSWQQVFihlhC6mbBsLqE+h2/84s/63/rbeycejodUJLwRuxg2D2WjMiZ3HXF07ZAZlXxJayihQlhbGYLmHGV9u8p7rsK0GQG10clwa8oafJW7nKfAL2xJZOj4dY8RTuUGV/1cijMznzMfubpKwCyTKE31tkNIJkXZhNXEzvoQLJ56O00glGD7GPPcTiw/elVt7tUPj97cjG1sERERjx5UzvvIwnce87j6G/LbJ2rbN3dgqFnBWEZoZIJmEaq6xtbghtKssguTu6sFDwnWZrfamuE0W1dv13U1SWUIq+vFV8aHSQvtZxLBpCG2sJDCDi2XCa+4mDF9BgvTGKx319cIJ2zeoK0MVSLUmNDJwMJehXnLsO03142876N/6Ls0HlKR8Ebsorju3kbfitnp1v0O4mM6s2J6ayzVV/Jip2xRatIJqGXg5/WLFibVPJatBFatZZR9Vv7ujMB2O0V4uP/+oDCqpt2nawfPgLa03/KWWfC1hgJPrTbofmSUfjAICbFsG0WysAerj1vZ0XXZvWO35ojbXREREf900E//Y/ErnvSsaR9I7x+d3vdABUONOsZMk5oumNCpDJmQI77K+HcLEz9WCKCM0quCNV/vBNp2TriBZiF/nlAI/bgIyC5QinFvs775RswpioaCdZjZ+3BDQmwTGEi8UKHJLRvyawmwJrpEQELibAyVRNDFwOw6sHS1NG7dOv6JV35r67cQh9Qi4Y3YtfHba8YfOHifrtF991NHJqPSnU2kvmq4RHw99xOZdB3eNkBg1NhguA3khwcm2WZFucQGN/BgPVnl71KyGUzuhEPQAOfvH0bjEHObimAWTTMIJ0G0WrsyEVZl2p+xoATbRildPoP2PWJFtePi+8dvBjAaj6yIiIh/Fr756plPfPpLZ3y2e+vYwu13JhgYr8p4RjSRAY0cgW9Xk91CtJVBifbwKvOxKPjzADggumZNNFNqpdx1Q3SltHYGizt58YOIph5MwxT2hknFEkHTWil3N6gWJtYWBrYBaiaCDGJqhDXZrTBrdTcR1BPCjBRYsZJlQ1N+8LRPrT8dQCMeVZHwRuz6kJ9cPHrn04/rai1dWRzJg1TPm6mxMhjPFuC3rEQTSAlq16SUwWsjxCgohTD+X/ZtPOFwgc3yDYNmiCb7bt2AWlvj2qROi3ARtM/lkS7Ow+SHNm+YUxLgFeNSUoTRMwpJsH1UqvvOTfc9YmlH5ZL7R28AMBEPrYiIiH80Tj+sfvS/nLLws7MazX37blYYHKthtJXQRK4jyFoF+cxdIWS2WEKRG04TK78qvfLrumC/hmrhw5ZDuHyc4Hzhl1cfF0nuvCAlD26wgcbGYztFZXypjJMIJKqUzBCSZGs/c2kMgCmw8DYGJpgIMkLKQJUF1YTQmxBWLRXITP7t6T/c8a57+xp98aiKhDdi90F+3q9Hb3vWszumz59bPEb1J0lRsCt5cAqv2cryVQ6e9IZ+V72XFC5EVum1vi12BJNCj5YNuyFyJJVCORcoqcBuYbTEue37l5ot2+ss7b88uY44bPlxucBhW0bA4016A1qSYNuo1A+cX1l7xKLO4qIHRm6NqkBERMQ/Eqcsra791zNWfXpxL47uv66B/sFOGWkxGiaCrFWQUXfJkF1CoRhKAYUo493VA2qFKGNj8DMdnuhqQqkc+RWn2JaIsfgxZTHZZaUhY/HtndqGQKXgHvMF5VkKZ20QR2xL5Nlk9CbEACkQMxJmR3CTIJkhZWtlED+kNk+hZ6lcc9YlQ2896/Kd98WjKhLeiN0M40DrofX1O5/05MriaZ3ZfmogJREO/Fpo8/KSK58g3zdsVFYOSKsnl2EomWeXJYtWmTjb4gvfueazcu2wRDB4JmK/CwWLpPWTBYqCDXI0X0tiVIDA7lBSCkp5wjI5G93EAjfzFNvHio6DFlYPOnRBx9jFD4zcjpjXGBER8Q/Ac4EFp3x1v/9cvZyePnTNMPX3dchoK6FGi6hhiiVaBdBSujY4F+PbFR07plMZKCiXMB8reAFBGdsXhbYFv6irUjJDaHEw6yfTJN2BgjbNsKWzlJgD68X1672tHLZDaE5DDprYOHizkWPMhIR1sURqSiaqCdDBJAumEc1dWXno/Nsab//AjzZfHY+qSHgjdlPcv2liOCmS+w4/tnbwdC6WZIMJlGtZQ+kqHwHJLRPXMIxcR7+E/t5ycQVscG9gyPWDDSAxZDRkxWE5RHngbFLOblha0ZYHWSqnCHxmpUBzKhP0dstE8MimjQ3UyBPZNqo6D15UPeiQ+fXRSx4cvQVAHo+uiIiIvxeOAHr/81v7f2DtAZWXNa7vT3dursloltJEJmhk0MquqQ/OgyE126amlKAAu2QFHUEmpsXdx5HZZd8NrFl7G01Fckt5Om27gGXtIKyDJ6agda08SOx229yabhVf38BmY8ysouveTxgJGbJLQGpiyCqsUxnmdoCWr5TR2zc2T33V19b9JB5VkfBG7Oa48vbGtjULOrfsfYgc1V3IjGyURYSpCCZ17WKm1V2CkEwiq7pqWNwCFdREBPm53pdrr9BdY1uJIntFmalMaCnY72IXqiDlhLO2wTq3cIYVPPBVmP7H8dKxU4XbvMBhUzyRgBmYyBPsGJPugxdWDjpgTtK89KHxOxCV3oiIiL8P6j/6/Nq3HHxM91vVrX0d/Q+nGG5WaTwDGiZvN1NkvLtAbnJ39aCajhxT0O+LUXuVshm74nt+hEO1AAgbN4G23Tz7PqM0sRzyYpdQ2RY7RoKyE1h/B0ZYMBE2qBlSa5vTiNvUXdJZu4n27aaW8DKjkgB1BmZVFVavKCa2jLe+8Mr/Wv/lsbheR8IbsWfg11eMPnTovrWJfQ+WIysj6MrGU1MviVJ3ulVQfdg4vGKLsuLrPLlmgZKQeLYn+hKVCiwkIKOGWgZRZCj1TCoEqnKwfUbkJ4p90oNPXQg9Yi4mJxikQKhElHlz2woulBAwljF2jkvvIUvSQw6ckfZfum7idkSlNyIi4m8L/vX793/N45674D3pPZtn7rgHMtSoUaNFRtn15RK6PhjIBCgU+bxd0XFkYjJ3oYJdPAlEDEWe75Je9yHlRAZBOY5M38+6FQKhQwLxYtKO3eQ6eSYKstDJbeiRG0ozRRLGlsZss3bZDKkBKTFSY2dIE63s1plkWqJo9VKRobT44Ys/tuFDm4HheFhFwhux50B+ctHEHU98XLdavlodTgOo580KlHgSqOy6RAIIl8sgMHnxkvZhMfHE1vpznc+LyJQ7mDuKTUqwcWVt+buBqhC2rbkhidAkbAm3BGS3/KMDYky5ZiQjzPNtD0in4Dn47nYiZsF4xtg5Qd0HLa4cesjsyo6LHx6/HeXyoYiIiIj/M9k9960HvOiJr9371PqGdYt33tyQ4YkaxjPS6m5hyiWE9JCaElMsof27SnTmeiF6XVXKk11lyK+1oCnxMxJuN09Q1mGpvA67XcBSWZFJaaAgdQd+PkKEECZHMhESkjZx2OzrsS8jKlUFk7E2kK4I1m1qQJLAtalVCKglQA8J7b2I0OjA5Z/44eZ3XNNfxJr4SHgj9kDk3zlv7LZnPnVG95IlxSHUTxVVsNvisiRWbJwYtVegeQLoVVsupy2Yx6C2rS6ntDpO6r1aIC6nN6Atf1GsncIvvOXiC3aZu+TSF9CWC2kmkW0DUGg3lskqr/95fEEGmcjfsSzBzgn07r8wOXT/uZWhPz00fiei0hsREfHXgb7z8n1OevrbD/5Uz46HVgxcOyDDY3WMN9ln7ZomtZYCcuWH1HTBhLYtaGKrFV67HisbN2btCnYtRDmdx2ay60jJkqQATFH3XhoEDrN2S2u8eRamGIJElRZfvXvnfb0cxJHpTT1tK2MwkoSQQA+pMQMJaVU3ZUKVIT0MrJwLqkyTu775+51v/e6to7fEwyoS3og9F81bL89vO/Gk7gXz5hQHFP1gVSR6sEHMlboEObvOaiAQp97y5Jxe+Kv6kCNLeCXvCKTP6y1ZJMgryFRSFlDKY3Q2CjHDEIGmbNXicOFF+GO4dbZ9i600peG/T2lbjsBmZR/NWAYbNO3QRZXDDpiXDF/64MQdkfRGRET8X3Hm89Y88RkfOPJTM5sP7z181RYMDtUw3kyokYmuDVaErCC0CkGm2Ku7yqQwKPMmoq0KAoiScv66AMoQziB23ba9+2x2CtfB4H2hUt76ZJGgvEMXRoo50SP4ngxdIGHXaoZxCNsmNdYqQ0KmUILZkF2TtZsQ0gSoMaSTiFbOVDRrCe7/8ZXDb/7PS3ZeEo+qSHgj9nBsHs9Gsz657fATOlbM6GjtUwwQlEpMbzoZjxdcRFn7oudXSE8TSwNstqkHopUCG3geqKsubYHEzUlQyeLgK45dDiQFfmAKTbptTy2MIgsWb1+JKZNI+hQ+CCBQKHx2r99aG80I/RPoPXRx9TGHL0gGL3wgkt6IiIj/A9k9YfmRz/zkUz4yv7L5iNHLH8DQzhrGWgkameisXWWrg7WdwUWQFVbN1YNqYtRdO5ymjJfB7+DBlQ2VLu7DpjXitgt/WBpaIrkShKK3t6vptVb8jhu0UutXVjPYzOy+nhHMvBm/Lpna+oTJJTIwG2sDWWWX0AlgWU9B85erjb+7q/Ged/1066/iURUJb0QEAOCGh5sDiardefhjK/v2UGt5McwojG9XXN+YT8uVEnu0UV+uqSGgxWH1sLUWSFsEDXwSA6j09U49sF7iSQZblJoq3HIaDKbp+WRq462E9oCzdlViakiJV/vsYBCzYLRF2DFOPfstqh565JL6yIX3jd4JIItHWERExP8G/3X0wr2f8Znn/eei3u0njv3pFoxsr2GsmUqjBWpmgkYBtHJyCm+hNPEtBGY4zdoYyKi55HLWrU9X2XUdAjJ1wk6WcC0RtjGzTeiQUv9leTm2iT0S7oYJiFT7Ku932IyFTFvQysEO7G7XpJYRFEuQz9lNSFBJgCoT6qRkQZeipSux9Zotjff96zc2nz2VRhMRCW/EHowrbx/b1lPtevDQI6oH9UprQT6SQoHdgINe6zxNLG11tU20CVDOUnR3Ex89xkYSZpdybtRa5dUD0WTbEV4vIbjF0tNuY7MgPxxHJeuCT4oIn3rYrhY2sD0i+Q08GVROQyMmYDRL0D+O3oMWVY543NLO4oJ7R24H0IxHWERExJ/D+9Z0LHrJl1/7+aWLR5/SuPQKHt6SynizQo2WUKNlh9RM3m5uyiVM7m5hia4KiG3pfYHnq+QSGpQql7KbcEg/JyHlyl8pqw1up8yvu1MlMvg1l2G1D3GFEgjUX7a3GXJrY8hgSHDCOqlBq7tAkmgrQ5WBDgLm1UErVySjdw2rU1/w+fXfQhwijoQ3ImIqXHLz6PolM7o37X9o9aB61pqbjyUoYCqIXUGFr4/Uww7iFixBGyEGl66tSxS4xJiDCDKEj+M9v2y25ewjuESxtqzdcMrY3pfckJu4qBtBecDCVw3RI5NdoJ3klgbhACJmYLxF2D4qXfstqh967Jqe6u/uHLwbwEg8wiIiIqbCqUtrK1/5nbefunxV9vzWpX9IRzcIxpoVNDKmiZZgwtYG2+pgE0FmUxmUaUxTQToDXMykmCixMFPXyA9UjnYUaRtMYwosDuF6N/U6SeQNcGHGOrvvDNd+6XbbbHlE0ObpfLsEMFnfbjCg5prUWJNdFsytASuXFdmWRvGlJ3/6wc9FoSES3oiIP4vzrx95YOWSrq0HHJgeUm9ms/IJFkFCrn7YsFWZNNRlySWVioaJJNADYEoeEFRKBJYEmvzIEs4NEwf1lOZj881D/3BokyhPDsM9M6J2vYJc9iSRVy7+LOklRtjHRiQg02A8kSfYMlR07jM7PeSJ+/ROv+y+wXtbBfrjERYRERHiIz3VNSd/700fXLkvv7y47PzK8EMtjDar0miBGi1BI9dWhiw3JRMFSsquHlRr8+0qY2mArROmoD4+yNxFuTFNaxt+103cuktumG2q1rV2MSCUMpwfN6gSZpOmA9OcZiPVXZGEi1q3BJcChRfGxqDJbp0FsyvAmpVZPl5vfP9N39xw6uYRDMUjKxLeiIj/CfLrK0fu2W91z/jaA+mI2kTRkzUYSjhQCPwwm08dNwucs3iZwTI7tCb6ct0vmKHXyww2hOTZNVFykLAQ2inaB83CYTIqFUa4pIbSMl3eyPP3Lau34XBbaSJZKHBZWPuE9/gyAc0iweahorZyBh30pFX1+bdsGL1rqIW+eIhFREQAwOuBpS/90Rs/se+R3S9Ul/+6Mnz/mIw169RogRq5mCY1Mb5dHUNm48e0jYF8pq6xLgi8bxfQzWqO3DrvrF6oVJBQ43bWpJ3FGvJLZR9umItObk+vnMhu9WQKMtcBMwvHfgfOrrusQ3YDNZdMVq9+Konx8CYJocJAnQQzEsGq5YXIHPnRh37c/54/3pttj0dWJLwREf9r0vvzy4bvPPrAntaaveXw6rh0ZI1UlN2wMv3rNhPXdawR+QUVKGm1nkgGiQrhgmo/F0aQ2WWYJlPUySMT5WEIJt/81l5kIaVHCYixuY2D1IfJW3dSmp1z/rXAiKG/jIhIKEMiGweRLuyhvU9cWV31QN/4fX0TiOHnERF7ON4MLH79OW//2AHHzXyuuvyXtZH7RjDWrKPRImpkAj2kZmwMpk0tV4RMiakMtm1qOme3EJghNW/5spXxJfpp/byTZheCNVIEtiEiHFoLV2spLd9SWoTDHbVwJ06LEezUXrZ5vPCeXTZpDMxwZJfNgJqtDq4woYMFM1hhzSJBbT795BM/Hnjvj64b3RiPrEh4IyL+UuRnXzRy64lHTUtWrCgOT8ZQy1o8uXrYLa5UylT0Q2IyifzCZd/atrNguI18IEOoIoQkle0C6uwN5OLHCG1k1WyhuU72KT1ofkuPiYPWoKm8vDSp4909jivAYNiECiZQjkQ2jXAyqyNZ/cQ1nfuMjGUPPzRUrIuHWETEnomP9GDvF//ovR/a/7hZL1RX/bxj+J4BjDY6ZLwFamRAMyddLpHrVIZMQeftiqCw3l1FJoIM2r6gjH1BKVcaoYI1WpcKmY+DljWxO25+Wy3I0IUp8ymvhXq0jUu56GQGjMOUnrDCXacxGKJrBtRcAgP7amFLdq1vN2GbuwukCaPCjBoB0xOFFXML6ZiX/PITvx/5j29f1v9QPLIi4Y2I+L8i++4Fwzc99fiu6ctXyKE8jCRvprC1kwEtDN7Xi53pzPHtPaKXSJS0Av8RJgWUUdvwWQjRjyR6a87NGbukBzNrXGpjY0+kg9ZhS1y9EjE5wSZcyK0a4dvbyiqJH6KTQKHWz3jLeELTO2jZiWs6Dx4dy9fdP5DdHw+xiIg9C+8Glr/wR6d9YO1xc19WXPXj2ujdOzHa7JCJjKiVkRlQ00TXDqnZRIZCCIUiFK44wiYxkFduDdu19xFIsM5C56uHZRJckhyCVbYcv1MitvDzGQjmHahtPsILC/p/1s/L8ASXIEZM9pFj7CqDNfmtGCtDxQyp9bJg5XyFzoXphV+9ZOht/31h3wPxyIqENyLir0Xz/D/hhhOP7+xdsrg4EEOSZi02DWtmvaO2HFtXDhEQ23YnQ1vIDdoKJxz5DfIaEXzeecJgRnnt11CgJ5e6KKRkq5DJATuaIIv3nPkFGUESQ/t2YHBCMPXIoR/ZaSQkBGLZMsqoV2jBU/ftPZAL7Lht+8S9iNE5ERF7BtmtYfmLzzntY/s9fsHziyu/Vxu5e7uMN+toZETNTNDMtKrbNANqLZvGoIBCiYsf05m7KrAxwGfuwhdO2MVKzNomNoaMy1atIJ0xWLkoKPYJluogiszuz4HDDHTlrAkk5l/yA2yJHfC1ebqkbQ5hg5ptUUsJSFiQMukhtQToSgRrFgi65yXXfvfi/lM+9Ycdt8cjKxLeiIi/CUZbrfE/XayufcLju6YtXJAdIMNIizyR8PLdR5eTHogI1AEJVALthuCgr11cccVUQ2V20YXZBhPyaoEdTnN6sklBY/JFF6EP16/kPGUjEHmWW1r2Jw+4UTn0rDzFYVIgECjH9vnrSZEtY0yiinlP3rvryIWd1Lxyw0QsqIiI2M3xpXmV/Z793Y9/Yu0JC59ZXPntzrG7NmG82YFGBmq2gGYmmuTmQMtWB5vKYKUEhR1WM4NqEqi81iJmSW4hYdOZt4T54WFfG+xz06eoBzbrZbsVzK+ZMIkKQR+n3REzFgYrVLAdIGa/9lo119oaXF2wGVBLTfRYyowaE7oTkpVzC+qdJXf+9vL+d33gD/2XxyMrEt6IiL8pdrZa4384L7/+yU/vmr1wbnagGkZSFKx9X47uslMABPpzYrf+20iw5bROj/VOgGDYzKsUTD6jERIm8baXREjgpw2+F5UrMCASKMO61nKq4bg/jzYVOiDOFAzlWXLMged42zhjvFFMP25V5YgD5ydy4f0TtwFoxCMtImL3wzcXTT/oxO+c8b7VR896XnHZN2pjd2/AWLNTGlmiPbuZUXQLaAtDQchEk9xCBU1qgPHq6uQbhaA+2MaOifb1Enka6hfX8mCwTb+xaTpTgic3qrm11u5otQkHpWh00rtntlTCJtqwJcI2b9cWShDALKgQkCbQnl0mdLJg5SzQ9JnqwfMuG3znOy/s/108siLhjYj4u2AA2dg1N2c3PP7onjkLZ2f7yyhYFWxicHxOY3tGL+xghCt5kJKNl0IjA3lFoEQkw+QE8zV22IKsskFwzmER5ewG5SrgtoEzCfMZpERcMcVHKNFsBJFl5nuFRLscDmGzh4lIiIjQ30rQN6K6Dl1SOeIJe02be9kdQ3c0gcF4pEVE7D742j4L9zrx6x/5yNKD6s/PL/96On7fJow369LImRoZ0MoEzRxoFYSsALJCJzHkyvh2TQJDYZRepYACPpLMLLFuXVKlj0OlV8xgml9YS2TVyrVoi5qkcgulU3qDCne7FjJsc1rIl413l03urk1mMP/qbF3v301N7m4l0Z7dWgJ0J5CVs4hmzsK6318/+K63/2HHL+ORFQlvRMTfFVuH85Hbb82uPfqYnvkLZ+f7YVRYqcSsnsqQX7hGNrTxv/bMcp/j2J6oYAYbEAye+X60NlJJpX62MDEBpWnjwGMcUtfAz/ZICQ7tn9NxkSabmPywhgtxDzJ7vZdOgpOHEBNhNE+xbQi1/RZWDn724bPn37dpaP3WUbUlHmkREbs+vnnE0rVP+eL7P79oPzw1v+zr6cQDWzHR7JBGllCzZckum9gxncSQCVAUMANqOkfXNqiJ8oTWKbpoS12Q8kW5U2+pTGadkBCW+Uxac9FWXkk+WzdYvzm4Y0hmrbJLTE7V1Uou+1IJCskumyE1RoUJtQTSkxBWzEpo5oLk4UtvGzjlDb/a/rN4ZEXCGxHxD8H6oWz0xptb151wbM+CBbOK/TAKLgqGapv0tcUUJd2UAOPGLefyBguuvaOQtJHhgEvae9oonXBKze3cUYl8hlw7HEazt5acu22RY5MGOqZocMMjfr09oXg/slWwmYAJlWBDP5JFPVj7nANmHDA02hq6Z2frfmghJyIiYlcku8cf+LinfuW9H1mwYuzE7JJvVSYe3omJVoc0MkKzRdTMdfxYM4eJHbMZu6ZcQjApiUEZHUEp+6+nn353ze9YSTgXLDbIJtiJorb1urSetQ+tmcSZILfRNgnrx2xTe4PduDC+jG3cGMG8kcvZTUwiQ4UJtZTQzYQVs5hmL6psvOTOoXe+7pxNP41HViS8ERH/UGwayYdvvbN5/QmP6507f5baD2OKiyJ1AxJ2EaZSfJn3lYWLaPvnQ+tC8Bk/aBYs6tTWBW+XaxswRsxaWWVfe0zhmIYTliXgxZP9aDQF2S0TXJQItU17QGgnFk+tQzcHA8hAWNcP7uBiyTP27jxkWoXzazZN3AmgFY+2iIhdBycD1Q+cdPBzn/S5d7177oxNT8wv/XbS3DiEiaxDmhlRIwM1c3JpDJkyNoZCkCvlWtQkSGXQ5RK6GU0VCCqD9ff0Xl44sos28YGCC3/r9ZUgTsxn54hLzLHLofihCr+WCrx9wa2bYpIYjEPCxIoxgIQYRIw0UIF1IoNOY0iNqltNCLWEoJVdplmLZeP1Dw+98+Xf3nBuPLoi4Y2I+Kdgw0A+dPtdzeuOPHr6wsVzi31pRLEqqK1Koi143NkcxA13TcrDRbvyGsq79n/Kf4YAFgLZ0PTEqg9m+438/az1IBxsa7cxED0CqcXk1GGvMvtTCxsbAztPL6G0pdj+PVnTakWMDSMJslzNesKqjiPXzkq6Lnxw/DYAY/Foi4h49OP1QOUFL3riM4/7+Fs/Orf7ocNal36HGpsnpJHX0ciYGhnpmmCr7BZhGoOgEEYhDGUG1pSIsTLodVVg/4UbToMhu3YRUmZNIlOiQ+0DvAgbIgOCTP4CncJ2tSCHXC/dqrRp5mxeCJrTmNxaqsmurQoWJKYyWJdKwHl404RQTRj1hNCTsKyYDZq5hB+8/MGhd7z0axt/Eo+uSHgjIv6pWNefD19/xcS1x544c96iecV+PKa4KAgiXCKpZBQJvTCaeLFgERaEg2VBMwSAcjQYtT1m2NJWtk0giAcTSz5JfMpDW0zwZIIrLpKndDu1OYlLKnD4/KaoIZay0hIo1Pr0Q8D2Ror+cek8cmF66IlLkvk3rJu4c7hAfzzaIiIe1eDTX/usfzn6w288Y0Z626rmJd+hZl+myW6LTfQYmUQGcsNpmdihNHIkV4xntxBArG3BDq25QTW7XxXYxuwOm5RTbMJVrr0xLfx8aSBNzCpKlhATJo1HEMACTcOtX9f6ekl0eYSJGNPqLjnCWyHR7WkMVBKdxFBPCD2cYNVcRTMW8gO/vXngXa//zuafx0MrEt6IiEcFNjfy4VvvnbjmmMfO7l2wMD8wGSuSIiMdTRbwVN96FhJD7xmTSQNs9vMBcab2xysTTTLKhvMIkzea+d4In9NbblrzObztKi9zWHhRtme0zeY5awUF23wUfL9A2fXPwTygVUWG8xQbR6m6egYd9Jz9elZuHy7ufmgo2xqPtoiIRx+eAXSeeer/e+Nj3/2Kd3eN/Wll87IfUKtfodGqoZkRNU1dcMukMbRyPaTmkxi0klso0Zm7JopMBUUSSsQNrHnfru9Rs4KCTLpsp0Au8O8rlAuDSkRYvKRrL9C57dFtEg4FqQsul9fcnhC7fN2E4by6bPJ1k4SQcoIqEzoSRi8Dq+cV6F2Q3/n7W4be9e8/2hrTGCLhjYh4dGHDznzkgosmrn3sMTOmLV+q1lYbRaVo2SkGq2iyrZpAOFhhpQKmgB2TVldLJFFCsuklCqL2Rdt8B6aSX9eNUPg8Mk+YiTDFHEcwUjfZkoDg6yiYTPanmNAAIY7I2+EQfxcqpwAJiEgwoVJsHE15VhftfdLazgOmU7H1mi2tdYjDbBERjxq8HZj5pq9/4N8f8+qnv72+5bxljct/Iq1BRjMzDWotMmSX0CzYeHb1UFqhBLkju3BpDAoEJUaxVeTIrl3zlAhEeXLqBtZKu2JcvpgHQzi4X0BS2zE5scbVCpVmH5Jg/WM3iGv8ua41LbAuJLpFLWUgNbFj1QToSAjTWbB6foHORXLb2dcMvfMd527/bTy6IuGNiHhUYiDLxs46f+e1Jx45s75ytRzY0cyr2QRDEQmESEr5Nnb5FEeBffKCJ6k+4UGCkgerACuw/zR8PBn5QHVAE+d2Bgu/JegttlSKLguJLQVkOey1sOTWfl89/CaAa40PcizDSTUKE4JpsvUBQgkJckmwcZTBSpY+cU3tqL1nVOjCh8bvBTARj7iIiH8u3gcsePlPvvjetc86/N+r93xvbuPq30lzNEUrr1EzI2plpMskCqCVk8va1XXBpkWt7U3bGMQkM/gBNV0LHIaC6dVEAS6TPJyXMIscwst4Cu7L4vuAKNincquS85mVxQF2F/A+OpLM8JrN3GXzfmK8vCnrN02CgTSxA2pAnYEZLFi1QKGyQC751tVDp3zkZ30Xx6MrEt6IiEc7xr974cDVR+83o1i5F+/X0Wp1qQaRtzcEFgbYjTIKxNv2uDAfTeZ8uFZpKHlzw+53tJFIKTefOa+ZbYHDpDgeryrLpBzgsMiifZStPPQmjvACAJR/3nC8PbBHWGE7MHEQCRQxto0nGBpXMx+7snbU41d3L73h4eH7hzNsj4dbRMQ/Bz9as/ygZ/386x9aedSil/KN/z2tefMV0pqoo5lXqZGxJrg5OxuDHlBTKEQPq1lFtwgTGIyVQScwkPlXXJuaBJ5eZeYQ7LyahCkNrjp4qukEcTtnyq1pWg1mQ4TtmirGm2t1CGfZovbscr2m+iE0dnm7ic3aZUKSaEtD1SQy1BmYVSEsX6QknSfnfPHCgXd99tc7bopHVyS8ERG7Cpo/vHTwurXLpw3tu3eyb2fRmlE0AYD9wEWgOkyeHCsrrwjJMLVRTZebbhZd9u/rzxsNgsMaYKNOuED2kKhyUGsszqbgCHow3UwIHRvUZk/wjUQkk8ltiPIQmz+pSEiFCTSQVbB1GLX959KBz96/64CRMbXhnp3ZevwlbcgRERF/LfiSkx//zCO+/JkPzVtRnISr/6sjv+c2aTU70CxSrermQJZ7dTcvrI2BkBeE3MSCFcoSX21RKEzNr7KKriCIHjPWBfJZZJ7gUlvRhG2cbF8aqHTRTTZNBoCQmjxoa4gut1kcIL4uOCG7TurSCFc4wboaOGEgSTThrTCjkjAqLKgzYVaFsWoJcp6tzv7Ub/rf/dWL+h+Mh1ckvBERuxqyn181dNPKBb0b1+5T3adHWvNUE1BgERdJHgSjC7XFfZmYMSJThxkSxjDL1hBL51pQkwi048gUKq7BQJojl9K20lPZvkBt1cFuC1DciYLaRtjIJEaw7yIuc3vzgeW8grbv1+aZGy9SeaifeHYnLXv6QT1HLe5F89IHG3cByOIhFxHx98UrgfrX3v6Sk/d7/ymfmNmz8TB12WeSbMM6abU60MxTahmvbivXFoasEE14FSFT2spgB9BsPXChTAIDCKqN5NryCBWQWUtow3iysCQi3EmbIo237ULbrpltTZWlSQt/UR4M2IKtcMCW4IqJH2PXoKZtDCZr13p3CagTYU4VWLlcZdKTnfXZc7b+x9evGopDuZHwRkTsslDnXTd01/wZPffst199aTc3l3NTkQjrePIg48appdCNPd4VGwSXkQSFanY6mUsxOaUBNBfLwCXbg29ZY69mWAWYreJBzu7g58v8wFv79wxVW7/154m2U3sxxf1LFZ7t1Z8IfHQEIqECiWwYTCgv1Kzj9qsffcKKzhlX3z2yfrTAjnjIRUT8ffAZYObLvvCRt+3z+hee2jlx5ZLi8q8i3zEorawDWc7ULBKn7GaK0CpE1wWLT2IoDHkthE0iQ9m/K8bGIAha1SSsDPbVOcopuMEAMPz6JHikqnSBt1tNXZ0eWhV8i5q4JVv7dBnE7BTdxKi82sKg7QypSWWoMKFChCoDnQTMqwtWrC4aYzzx+Y//6OEPf/vmVoxdjIQ3ImLXxwU3Dz1UqUy76eADawtmduZ7YaKgwpLeEumT8tZ/0CXsVF/7JcQgRqn/PazstcyTiX1zkLEroI24liLDYGuJy6pGWEPvLQhUvg/C504ByaU/+/uZTH6l5L0r/T6cvM3YPsbYvrPo2H9xevjzjpx+oBpvbbt1W/YQosUhIuJviq/Mxcpn/eRbH15x0mGvq607d6a67hwUw5lkeY1aeULNnJFlYgbTBK1ckBea+BamOS0XQg79via6WqVVVuFV9n3yTWjwFgdrUfA5vP75Sdsa0l7cHn6O2tIZmIOh3mAh9Cm/fgS3/et9PTBrS4OxMKTGr6uVXV0XXGVCJ4DF3QrLVydDG7Lmp57+4fX/ee12DMUjLBLeiIjdBpffNbht587k+oMPntYzb2axlieKtFDWQWa8ZG5ozSue3gAb1g2TW4jD0DOCmGxbHyFGIVs14NArTDZZgcJ43uAEoZ+DSLlXfhIhDkhqmMgQnmT+3PsICDvaMoCt8lwmwAIiyGhewbrtlMyqyfKnH9J75D7zOuiCu0buAdCIR11ExF+Hk4HqJ05+0vFP+saXTpu/tvfZ6S1n9qg7L0U+kUizqKCVJ9TMdGuatTJkBSFXujI4Fx07VgiZGDJTGey8ujA2BnIZuwC58gkQnJcXZKLKEGq0cKUUpbUFUzdFTo1A5bUbbyKli3EvLPi5BnapDKY5zaUwkCubSAmoJFrZ7SZg5fQcC1YU267f3vro0z657vMTwHg8yiIi4Y3Y7XDLhvGB6+7iaw5/TI8snif7VxtZhyi9LeYDzMMFmv0AWmmgTO+pOdtB4C9gCpt+fANRKYOBvJ3BnyTKZNaSztDKwC7Tpy2+JxhWC5+b99TJJHI7ZXVx2cPg4ohL4ouxN7hvSUAOxsaBBGNjataRKzse96z9uhfetSl7cNtY1hePuoiI/xvOAqaf9MHXv/Swd77xw7OnbXscrvlSpXj4LsmbFbTylLKMqdXSFgZdEyxoKZ3IkBu/bqF8g5oul/A2BqfqmvcLa2cQb+mCGGsD+dvDVcJbwlxa+KQ1RkSVL5YpGBlmvbCEF9T+Ytwby6xX166rDEtsbWUwkICcwlsxnt1qQuhgYDoEK+bkmLWC7rnk4Yn3vPjLG78NoBWPsohIeCN2W2waHBv7xgU7rz7xmEXNZUvpkC7V6lSZ9n7B0ltqtzRYBRUmMYEQFrZp8qe8fSBoJib2p4OSfzf0B5f8vqZO2NxHmCfdh6mtyiKs47TRYkFaWYnsBueVUFlul2GcrTck0qF1gyj4bQkJMXZOJNjQl9eWTqdDX3DEtP06k3zs2vXNdYgDbRERfxHOBBY89punf2Dty096e8/YFcvUVd9E0bdT8lYNWZFQK2O0MkYrF92cVrRl7Baa4BYFUIhyxLZQNoGBPOk1a4FWcsU3qNnPkw3MRZtn138sbTYof19p8+NKaakJB4DJmMy8hUH/x2wLdXSRBAOByislZTcxebvawgB0EWFmUmDNohzJIlz9ozvG3/Lmb2z5LfwcXkREJLwRuzWy7/2x76Z9V8/fstfq6tppSXOWaioQeyrJpWY1KqcbhF5dKifhuoXd6RkUkGJ3KigpGWID1YkC+yw5NdXl/ooElgNPTMmkt4v1xE1KifAKMk263TyfNgNxW5CEC3cPdJry70KL1phQjHX9CVFRLH/Cmtqxj11S7z3vrtG7AIzEwy4i4n8E//aJhz/hqLM+89EVx61+Tu3+H85Qt/4OxUghWVZBlieUZdApDM6zSy56LFeilV3RtoUwa9fbGMRYGfTKomBVXjaxY2YYLfDq+qxdf4EcUleZIv1l8i6SlC71faqMUXKtLQLl5sjE7ZjB2BfYq7rWw8taAU6Z3XBadyKYXymwapmSwR6+9JPnD77jc7/cflU8xCIi4Y3Y05D/4qq+W2f19t6z//4dS3qrraVJU4iIHfEUYkPyrGeXywNkNHWTGWBrhT051EqHGc6QctyYrTVuJ9MUDNFRIImUkhSCx+GQYJv7sfmYgxMUh63D1l4h5PzCLtyBfA6mHWaT0lCe13pInwiJACqIZOtIgr4R9Ow7D4e95rDufSo5b71pW3NjVFYiIqbGmcC0D5z6tlcc+IF3vm/OnIHj0pu+XpcHb0cxnkgrTyjLiLJcD6RlOQXKriDLxfh2bSKDsTAYJVeTXDFlEjZT16i8yhdIWFVWiYKQ8fIGiq7dvRJ38W3L2rX9y+bjSsCI23N1gTal1ynAHNjHyFnMvJqr026YDcElQWqIbsKJVnaJUCfBNAYWdSgsX1W0Ntfo5285e9u7zr9+6JZ4lEVEwhuxp0IuvHXggQlVv+6Qg2Z0z+7O9qplRUXEbKiZQQ5XXWnUT/a6RuDHtZmQ4aLu3w/VWya7fRcSVzYE1yz6NhAhSE8L0xxCZRltqm+45eidEOJOTu4boBxD5r7S5mCa0opQp9ET1VSqFrX/ZxujxkJEhOEsxbp+rnTXsM9T9q8/7vCF1c5f3zX+MIDheOhFRHh8A1h41Nc+ecq+r/yXU3onrlyN675Bavs2yVsVZBlTKwOyDGhlFJBdXSaRFYJcdM6u9ukaZVdpwmpvs8kMUvLx2vQFk70r/tUuzsbgL9x95K7+nL96FXeB7pYbqPLul/mE3c3yF9l+h4vbB9LseuhydS3ZhR9UY0JKhCoBnQkwI1FYNk1h0V4YuzdX//3UDz30gYf6Wg/HoywiEt6IPR7X3Tvcd8ntuPKEw6Y15s+StbU861aZ2dpzfJJKkWNWrS21BpUmlCXYwKPy2FpQQKEV1Lb0BbRZCuznxPvk2H3e1HSGA28oZ/a6UHj4LcNQDRbx/mSGsVjQ1LFC7d8j5Mv2a4wfmpgUFZTIxuEKdozIrAMXJUe/8qgZB6Dgvlu2TGwEUMSjL2JPx/lPOfTYI8/878+sOPHg56X3fXem3PozodEm8qyCLCNtYTA2hqyw/wpaikwiA2mvrhIok61bQJxPV4XRYlblhU9XgOgLYefdDT9nyGx4gSvhAK74HaHyYuEVXGmLVHTDbGTTcewQGgdeX7i2NDYeXU+CfVWwtjAANQa6EsEcVlgxWzBjTeWhK/uzj5300Yc/lwExYzciEt6ICIttA2NjX/3d9muf8Ni5O5YulAPqks+QlohuhAg8ZzbJoUQgpbwVB18r7E4M8ESWHTnlNrVWAq+sgLVjDaVBtWDwg43W7APdw6GywG4QPItSe1Fwqx62k/LzxyN78tob4EKlV1BqSyJi0HCzgocHuNJbkzVPOajj8Ucu7+664bbhB0ai2huxh+IzQMfnPvPOl+z3rvd+aPb8iWOTm75Qx4NXChqEPGPKMjZ+XdGEtwBaCjpftwAy49fNC0FhLQtKx4+pwqi7bakMdijNqrk2lUEZdittqSz2xS72Ep689WHyhX550Je5LaLMFeB4hZZdsg2cXcEmL9j7pUR6WI28opuQKZQgQS0BehOF+QmwclGB+tLkuvPuz0551ece/hGAZjzSIiLhjYiYjPy7F+24dcXCWffttTrda3otX6QaYjy3dmtNSgu8/T878id+BoypXARhZA23pQeB2IpMS6qZTPQv+Wph8fFn7IipOanYrURgkrfWD9b5gTYJAt9DUYaJ/sdfjiPDgUHPR6cFak5Ip8lnCReSyMaBBIPDMu2AZZWjnn/MjEPriosbNk7cByCPh1/EnoJb9+/e57Azv/Khxc962ildo5euwnVfItq+ASqrIC+YsoxgyW6WiUlgYGNhUN6nW9giCTOIFvhyra0B4iuBxZZMiB9Gcw1qVul1yQs21pCCi1izmhm7U9hYLm27UyRm3Sk1piFY/7y9i8iviQxByuxIria/4nJ1U9J1wbUE6CBgOissriksWy3F8OzKed+4YuId7/v+hisQC3AiIuGNiPizUOdd339vTzrt5lXLanPnTGutSHKVKgWd12s0TA4azMLIr3ITWkgqgyIKc4agUryZH1SzHzO83QCThtgoIJ3W3ysotbgFz8BFoolg8jz1/w72e1BgJA5tHE7llnJScJiYBgYNNVnWbZW0i2nliQfUjjtxTef0u+9vbuprFbGaOGK3x+1vfO5TF3/0Pz83Y/95z0zu/HqX3P5LobEJqKJCWU6U54xWDuR5YGMoBHkhPoXBvqFcDVxMIrWGwAqbNAZTMBHs/4hhw+JydNs+V7qabiuVmKK8xv4jwYU3w1amo0R+ARsrpu0M2p/LftaBRZNcZq3qEqHCQJWBDhLMYoUV03LMXS1DD3LlC6/91s5Tf3rF9vviURYRCW9ExP8Sl9w9uPme9XTpIWunNxbMpdU1yXpVATAn3r8bkj7BlBXAzuNLvh7TxX4Zq4JLgQgH0RxpJaPKUrnZzSkivijCnSR8epiZnrZDc1Jqc9NRZ5gUQVYiuMFJToLoIJTi1wKIlDPYKCDe/rlTBsbmQUbfgHTuPTd57AsO6zxycWe1ecnD4+sQtyEjdkNcOROLTvvW59626DWv+o8Ouvcgvv7zTJtvA1oJiiKhLCfkOSPLtbqbFUBmCG9elBMYclMm4Ty7SlCooDiiRHi5ZGlAkLEbWhhU2ZTgSybIq8FkmOyk2MLQQmVsVz5KTPxa57y4ML5d69ElMCldEcwwSQyaAFv7gia7hFoCdJHCnERh5fwMncvp3quH8o887fSHP7etf2IgHmkRkfBGRPyFeGDH+OjXLtpx5eFr5ty7elm6vKvSWoLcxJMR+zYzUBBfZkgoaysCk40BI9O8Ji5qxwUmIHDXhhG6oZ9WUE6HcCcjKcefBV9PJbXXhAdZsipoy/QN7luqCA1jyezPgeBxp1K6qS0TuBxdYSPYiFlGsxQP7SBOFBYdv0/1+Ges7V6xeVu+bt1Ith1xSzJiN8CpQPqtNz37mOVf+PJp0w9d/arqw2cvoJu/BxoZhMqrUhhVN891AkNmYseyQvRQWiHIVdCeJqQJrlFzw/Y0pfRtha5HMykKBFEC5Z24EPiYQfeaDS5MRSRIbCmP4AoExBLcLu7iFsCki3OrAifwVoYkSGKwrWqa4LJJX2CdykCESsJICagRoc5ADwQLaworVjRVsZDOP+vm/JR//8rmXyAOwUZEwhsR8VehOOeanff0dE2/ae9VHTNmTStWV/I8FWWyDqwNQcjHl1HQFuQWdv+xJaalLT6ExNcnPSQIWtNgPW9ok1bFfF+aOhINbdm9YVZvySohTqEphW7axyMFmjKywQ+8hYHyIRkWYwPxX0buKShibBmrYFM/OpbMpoOff3TnMWvmVOu/v2vsIQCj8RCM2FVx8QLMfuq3vvzqOS979ekd9Y3H8vVfqNDDV0JaEFUklOesyW4GtFxFMHtV1zSnZc7GIHooTQApxHl3xbSoiYi3LpSUXG9YUP6S2hNe58c1/l2R8sJjFhRxaxyZpENfqT6J7JaydPXalYBc8oIdTEuswsua2GpFV9sXUmNpqCWkI8dIsHRajvlrsta6VH3vlO/sfNdZfxy4PR5pEZHwRkT8jXDRHQNbbnxIrjhk7XS1eD6t6ZSiWzIFQmKqgKW0sBOxJ7QIh9h85i4b2db7gu0pKIgYY1seUQraDVTWIBpNfCc9UVlhAUnwEBKUHWuvHQcKs+27L3ntSNwJzsWPgSZFkgG+TtTyZW6XntFeyywgBsaLFOt2Jmg11LzDVyYnvPSxPQd0Szpx3caJzYg2h4hdCG8Game9/3WP3+tTX/j4tEPWvL6y8WcL5IZvgPq3CIrUE92ckGdw2bpZrlMYbPpCpghKiSO8yii6UthaYEJhLAu6Irg8kAYi7emF6zNrsywY726o8NphNftCtZNtTJOyvi35BQTMcBfMzHYoTbySy96nS2bwTFsWBGw8umE9cMKCKjNqDHQnhDkMrJjfRNfK5rorN2dnPPXj2z75YF++NR5tEZHwRkT8jbF+x/joN//Yd+VB+85/aOXyyuKeNFtAmWI7nUFhdJloQpvAqr3s/LJEoYWBnEIsVM508H5ecxKBtEWDiQuCR5gBHCrGpc+FJNicnMJ4IfhpbJrCoOtulzabQxvhDT2+TCWPRfCzlxVv+9yEWPrGKrRxO6XT6rLmiYfUnvjUA7oXb9uab3l4KNocIh79uOQxiw947je//o6FL/qX93UkGw6nG79QofsvAjVzUUUFeZFQnpMmu3YwLdeZullho8bghtNyWxqhTA2wahtSE21ZEFFGzdXqbil1wQ6liZjUBXKKr6sGFqvi2pQG6/cXR4ClVIve/tr3O1pWAEjsRTOzz9UNsnRTk8LADK3uGt9uhYAqE2oJoZcIC2oKy5a2MNqb3/D9q8ff88Zv938HwHg82iIi4Y2I+Psh/+mVfXcAnZev3bs3nTtdra0VeVUKMaqG+JB0Z3lglzXJ8J5ZDpMaSh3y4rMp4Yff/ElGSqm3TNYywKXqzjD7N1RdPcEUX7rmyKiUkhbI7GO6pjhQkEQRnvB8QgQpcUTb3lfKs92OECO4n2gSTMyCliTYPJBi+w7pXDaDDnn2Y7uOOXhRbf6D67KNO1pFDJKPeNThB8DsM77wkeetef/H3j9tn3knV9adOwM3n4Wkf6NIlkCplPKCSZNbY1vIgFbBWtlVgbqrpBw9JiaRobB2BZO3q0STXWiFt3DZulaYVYHLll3BBCx5Na9rNakHuLxLE5bYUKlW3a9LCQQMm69rCC68rSFhIEkosDCY21gPpVnFt8KEakLoSoDpBCyfUWDO8ubovY38nA9+b+g/vn7VyGXxwjfibwmKv4KIiD+PheiZ9Z0PLXnFoQvp32THxN4DO4ChZoLxHNLKmFq59t7pnntyQfGZEmS2AlSAQvTtAu3JK7Q4g0IZDx4IhZu8FhMrZHM3jS9PgMJuV4ZbmqCg/tMEzgPBSTDw+ZGtExWn9FpFiJngE4ps5ai0eXqDE6JYtcdsj5Le3iyH1JPP3izZQsxJUt9HUlG0cmYL+y0vcpXi2j9cP3LuaRf2/xTAhngURvyz8Smg6/hXP+uoJa9542tmHbTvUypDN85Ud/4Q6LtPOBOonKkoBHkmrjQiz0V7dM2AWiFAXijkuSa2mRKowg+oKdOQVhQKStivE+LXjEIZ24JS+n0zfKbc/aztwai85ipTGTKtq4Ot91fcBbUKfL3ODiGBOizicsg1rQ4aKeEV3bCox9m/hMCJ/pzN2K0y0EmEWZUCixdkwIz83j/e2/z8y7/e9wMAQ/GIi/hbIyq8ERH/A0bQmvjepX3Xzpo2/ea996rXZ3UXy2uFqokiIrtVZ/8VeOUW7ILbfbuaiRBzEWQSKKniQty9Q4F8XlCoHk+V7WsH3pxaQ0YVDiqKreVAqFyjTD7yDAEJDsmtP7VJUC/svcXtgyyeH5eb4SR4znC3C4EI/Y1U1m1Lkkqhlhy9T+2EFx/RddDslBtXrW9uR9zajPgn4ddLayuP+eLn373qDW9+X+88dTTf/d1OueNs0NB2cJ6gyJiKAiisZSEjreLm1q+rvbo2iaEQrfQqRSgUoYDN1jVEFFrdLeAbz8Tcx3oQXPZuyZcbeHqDinJxF7dsX5JBM1qggAUDbIxyC2M4S8AIyyW0cms9vAn5iLGEpRQ3VjWqbqdRdZf0ZFi0qpn3d2a/PfPCsfedck7/TwA04hEX8fdAVHgjIv4CPGavBbO/8ppZL9l3ev62Vl9rxWA/YbSVoJEzGhnQzAStAnoKWxl1RwG52KghQQHTjmTUmAImZxNiakLJDKoYdcdsTxZBwLyY6Wl9ctS1xCLWo6dvJ/KDLUQEFQTMK3hlx22LBp+nR2hkc7eLwBoriO1pMJjg5jC+TSaRew7IMRt7h1Z7Sezs3fRKgX0XZFg2X+3c1t+8/Pybxs78/DUjlyEmOkT8g/ADYPYBn/rwM5c+/3mv6JmdPobX/75HPXABaLQPkpOgIFKFoMgFRa4V3VYhTtnN84DoFnodKJRvUFNKk1hllVulX5vKkGIlom9TylgZfK6uXQ9g1w/x6QwqGGAD4HaOAILS7TrmZRykNQTEGGY4juC/R0h+ubQ7E1YJi7YxwOfwJqSVtYQJFRZ0EWFGqrBwXoFkQWvLdZsa33vr90a/9MDmRtzJiYiENyLiUYb0m2/a94RnHJi8o3Oi8aSxbUgHxgjjWYKJFqGRiYkdgsnY1BFDLRs5JMa3J2GDkqAQu6UJ8745sVmFx9geVKD4WBuDMiczgT2xmTJiUVDiB9WKQBES8cMp+r5+UQh2Mp1a5CLPwqzgIJO3FJXG5c9ba2BiPggVYXZqtPiTKAtIWFhAs+o59l+SY+Es2bKpP//9OZeNfP+s24Yuj0pQxN8LvwbmL3rbKx+z+NWvf+q05fNfUBm6cb7c9QvIjvu18VYxRBFJIdqekJvXuSG72t6kyW6RK2SKUCilbQthi5oEw2lKPFkVuMKJkNza9QGwhRTKXn8GhJdcRJkyn1SgoF7YW50kbKSw64vo4hlVGlyz7Yvli1QmAoNNmYTfgWIiJNAKb0pAhYE6CTqZMKerwOwlrWKwo7jinCuzz7zvR9t/B6AVj7qIvzeipSEi4i+H+tW1Ox7cOkhXrt23p1iwkJd0UzGNWgWESJg1lbP+tcR5XOELIYLeeWOELUeMIUgoC4bCQO0tbghU0/JwiX9MT2rZRAaV84B99JALiHcFF+SyhLWQK0Eqg1FyqS1VgoMaUpP04Mo3aOqaZhG4JAt/khUiJkzkLBv6U+wYpJ5FM9ODn3hIx/HPWNu5vBhWjdt3ZpsQg+gj/obnxMtOevyhe3/24x9c/opXvqOro/+E9O7v9qg7fi4Y2g7OGaKYpCAqjIJbWDW3UF7VVV7dLYKKYGWV3VJDmvfNam+tv8CFu7ilgKiGPlt/O2D8vIGO5awM5hJVgsxt35YWLiQo5+tauxKUSV/QsWLMrGPFiJAk1r5A5WrgRFBPgHoC9DBhdhVYNr9A17LGwG3DrTPf/OX+D3z7yuGr4+s34h+FqPBGRPx16PzBKXuf+KQDa2/qGmmdMLqlqPaPEMZa2uLQKMQovYSWUXxaCsgKhUz0kJoPmdfvK5AZUNEKTWH2F62i6/M3/XCaCiRZBTgfYFn9YXe/0uecrcF7/mw4p9gK4fCsijC5wZDgwA/oY82klCls7Q0MBOUVNootiHqz1aSmxMIPwjBSCBZ2K+yzuMD0nmL9fZsavzznitFzzr139EZEj2/E/xGnAtXjHn/g45a+5nUvWPTUZzyulg7uRQ+cX5OHLwWN74QoEhQMKJAqTANaITpZoRBjX5KS0lsUugY4U+LUXTHqrt7RKUePiY0lEzG7OqHFQdzrPVR5femEtyqF6Q3+9e7v74lzIPealyskJMVBJrcgsB3Z2DEgZdbVwXaGAdrSkMKouiw6W7dLMG1+s9iRZtefd/3of7/rR4PnxtdrRCS8ERG7IF527F4r3vr8rjfuO614ebF1fF5/HzDSTGQiJ2rmQKsQtApCqxA0Tf5mM7feXuPpE0FhyK6y25CiCW94Yivg/bhWIbJEV4I0BmVPbBIqQjYFwjanmRMqAoIbqEX+hGiH6twYG4TEtowa8uuTGqgt/SiII5tEdsOCC5CJfRO4+Dc7EBhGt1UgWNRbYK9Fuertyjfcs7U476eXjnzv3PuGbwMwEY/IiP8NzgE66kctPHqvN/7Hs+Yf9/gn98yoruJNl1bk3vMhgxtBigCVGB+tjgsrCu2xzZUgL5SJFPN+/aJQKOyQmlLap6uUTmIolLcuiK8J9i1qCmKH1UykSuESWshZH8QQW2tvshevIgJlU1jEK7wi2rfrm9goSGohl9NArofRX+DqlAVfRZ4Y+5ElvPY2/aYtDFUCOlkwowLMnZODZza337B17OyPf2/ky3/a1LovHnkRkfBGROza6PzW2w540tMPSv+tZ2z8xLEteXVgJJGxgqmZAY1Ch883CqCZG+XXZHHqwTYzxCbhCdF4eYN4Mlsnau9jz01KAgKrtLpqT6q6Qc1Hl+kQextp5H8APdBiTpZtn3vERYQmNVcEdgsffeZOnuFwG3k7BeCb5bytQpAwBVYLpRvszIBbBUKLpuVYtTCT6b3qgft35Jf98vKxX37v5sFLAQzGQzLikQ7bHxzcs/rAt77/hYuOfcLLeub07JXuuJ7VPb8B+h8CWrmQMIkinYmr2NsRisCDq4qA3MKoujaNwfjxC/1vrpQpjoAbSCupu9bHK7Z4QnmvvbstHDLVxFu/4g1RVTrlRQHmf2TWBlWKGTSXvnqNUAjiU2BSXAz5JXJFOAxLdAkJW98um2QGQoV0kUSNBD2JYG5Pgd4FWbG1aF71s2uGP/P+n42ej9ikGBEJb0TE7oNnHLNg6akvmP+Kfboar5a+YuXggGC0RRjNSRoZUaMQtDKj9hZmuE2RsTYIcjET2aZxSWx2r0lwUCZk3k53W0+fMiqMEp/na5Ugu73pfYGAkFaT7bBKKdoobHByii35KW601QyLz+VVAWl1BXFmuSl7lMtkl8KotqCkww21wai+Lg6JA8W3wPzeHGsWCabNwvatQ8VFf7xu+DefvmjnnwCsj0dlBACcDCQve/yqfZa/5OXPWfL4pzy7e3bP/pWdN3eoB38P6XtAqNUCKZAUDCngCiGUsRtYK4NLXDEE19oXCqVQFMoQYgUxaQt6WE2Z167J3IWNIbO2I5O9a4gtENiX2q0MpTa1gATbC1WY13VoYZDyq7H0WqdwaNWnqsC+zlhfqLqyHTLFEhCkREgZqBGhkxRm1oE5c3IUvY1NN24cP+sjPxz5/pWbW/fEoy8iEt6IiN0TlW++Yd/jTzqg8vaerHl8oz/v6h8ljGaMRosxkQGNHGgVQCvXCm9W6Fal3Hl5EaQ2lE96Lt3BevzcIAuZLc+yPxeGILtMz+DECfHbm97WYD3AVNoGhTnRUpD9SYHlQYMReh14ymriyYS3RHpJAgsDApJLfkLcDeF5QpxCMLc7x5qlgrlzaKh/NL/xyltGf/ilX26/eAPwMOKAzJ6K5LfHLzlq1evedNK8Y054Uvfsrv2SnbfV8eBFUNvvBLdaIrlWdKXQr6u8MIqrIuSFjQrTNgZNgA3RFZO+UCCIG7OJDHBpCirw1Srx1iJfAqF3XQqzmyPWumBfy+Y2RcHgWjDs5ny8FJLbMun1LFdHGRLZ13nY6gif+W2sRT5mTPvoiQUVYm1fYEGdgGmpYM4Mhc55rfEtrcZlP7688eVTfzl4AWICQ0QkvBERuz+eunrR4g+8csZz95+j/j0dbe092K8wNJHIRItpIiNMZIJWTmg5pddMeMNHmBXtMWVBq1IBP+wmYE1wrScQCE6WmhTbE6D/mPywilN6pHSidPchKdsfRMDs8zynzO6lctXwpJQG/Uil232UmQoIMPlWNzbkl8mF4zMTSA/QCAFIoWhmR4HVCxWWLMTwaKu455p7Jy4451c7fnrpUHZnPAnvGXg70PG0fzl+vzWvfOWTZu23/4vqvZV9KgN31PDgxVA77gOyJljn6UIVRIXx5GqvrlF0FVycmBLWA2mwA2jWo2sTGPSAmia4ulRCRwPq3RkyOzj2daRUYDuCH1pzEYLhLo173YqLEfRkliFKeTuDwBHZEs8t5Wz7z7sdGPOBvchMTDOiTWZJYUskgCoJaizoZmB2t8KM+Tka3eq2qx+a+MabvrTt3PXj2BKPwIhIeCMi9jB16YwX73XU8x5b+/f5afNpaqiYNjgIDDcTTGSMiRahldv0BtLZvUqTXyVAZrdEhVCYk6e1LRQBCXYlFQKn+Cp7ooTP7i0NspniirDNyU6r6ffFkVt/0rRNbKVzpmuLs01Pk7nvVEqvCVpq+xwZTyGRClrdQssD+QQH8sovyE+MQyAJBNMqBS1bUGDpApWlHeqe+za1LrnkurELP3fZ4PUANk9iBRG7PH4AzF7zwVetWPCkpz1rxuoVz6rVm/ukfbdUZd0VkIEN4FZLZ+kWIFGAyskQXE1024lsroIdFfM5BXO7skqwuIFTa3dQxievTEKDgrUliFN3w9ep/dhmclsvvS2SUMHFqEKb/97aiSR4WQZ+XxeODe+t54Dq6thDBTIV4yTi4hQTIiQCpIkYny7QnQim1xTmzs2gZuT9D43KuWf9fuTML/5x6BYgaDqPiIiENyJij8Ps89673xOPXiEn1xv5U8YHVNfgCGGsyZjIGI2Q9Jaa2giZaMUotydUoJTnaQmvPaHaGCNx26d++rqU8BCovr7BLSivCMe1AecVhDuZiiO/QQlb6Tah8lJDgf2BaLI6XFaBlbdEOHuDnivnMN8YYhVeEAdk2OQhQ0E6k4IWzy6wenmO7mnUv31U3Xr9LeMX/PjCwWuv2tm8HsBwPER3bZyzGIv2fvvbj5977HFPn7FqyVFpvm1Zsu26RK2/ARjeBi5ERCVE1pebayuCJbraotCWmWusDCViK3bIVL9uVGF2XixRthakYPBMv29jBxVs4XihPHG1A6liFGQJhkfFDbCGF6fKvGYJ3mNvXk9C7rVYBFkMHOYMkrccEQIrEVi3pMHEj5EgZa3qdjEwPRXMmZWjPjfLdlBx0e9ua339377a93sAI/EojIiENyIiAgDwlH1mL/jIK+a9Zs3s4tXJcL58dECS4XHGRJ6gkRlfryW9hf44U4JcyA3LWJ9vWEvq/L1k4428+gti5wEE/Lapy/INLAtuwMWS5JIf0J6Ajd/XU2GnylqKLCIAE0io5PkFtdUXt+f1thHekt0BQaKDUaV4Uktb0OLmbA/G9yt6inxOT47lSwTzFkmrRcnWux9sXHvtjaO/+MIlO69qAusQvb67DL4IzNrnlccfsOKZzzl89mMOfmrntOpaHr5vdrLpulS23gmZGAUUCRSDFUEpkChBUWjLQdnGYHZPgoKIwpJam7qgbFWvv82lK5gkBjt4poI68CKIBtRDaeRVXvN6KfvszWtU6VgxH0WmdzncYzv+St5rby0LVhEmBNXf/uTvB9TMDkopkQFa1WWgwoIOFvQyMHtage55LTXekd9z3cPZD977tZHv3NY/sTEeiRGR8EZEREyF2mknLzv0Jcd0PXd+NX+pGlYLBweBcaP2NgugmRNaOVx+b1boEPvcRJjZ6W9dXmHUXsDcroyaq4dt9IlSmbpQHbXkFN9wklt5V58fmPE5n1rTZZcI4RVgtnJtQIHLBFbaPkcclFyYd9m/A68CU2nBIvIEm4kdCWZLiN2QjU5wSMxOrsvzFQiDkEJRT6XAwnmCJUsIHdMwODRa3H3DraNXXHnL+O++d9vQbQC2xUP10Ye3Ax2PO2zequUnPfmIhU960tO6Vyw7tLPenMfbbu7CxhsgO9dDMm1bgEpAAh0xZtMWCjtkBiibpavIk1o7IKY8AbY+XDFDamJUX/uvMkkLLlXB3scSXrQ1qIFKKQxi/bkBAfZDaSi9hizRVYpc15otptF01aerSHCmp1DNBZAERTG66EXfN4GJGoOgngi6WDCrSzBjfoaiN1t3147sx9/+/fAPz7x4/DZE+0JEJLwRERH/G+L7g7eufdbjVvG/zqTW4a1BNXN4GBjPGI08kUZO1MwFWQ60CkamBFkuaBnlNg/ye3OjLBVWcYLP8rWJDUV4goWvLQ3/BSYPvVlToMArvzAnaBJAWE/LEAjKTb6Qqwz+c4G+k4fdxMSCSinaDEGDm1N5mQEp+3t9M5u+LQ2SH9iF5wsYDCIIiaBCQjO7CixdCMydDwjyrRv6Gjfddkfrj7+8ov/yy/vzOwCMxsP1n4vPA3PWPH+/Q1Y88xmPn3nQIU+ZuXLRqnR0Yy82XgdsvAVqbFC4EAApxOToQgX2n4KcVcENoplIQF/7a5RaVwwhyM3FoDK2hfBzygyb+SIYcRYGO2QGGAJtYsn0oKiJHSQdT2ZJMWDzsBmYRHrLg6PhRaQtlrCvqSBXBWR8+j7uT1y8GCOsPhckxspQI6CTBDM6BLPnKaiZ2egDAxMX/uKqka+c/vOxSxEHPyMi4Y2IiPhLsfeSWQu/8LK5Tzh4Ab2qsyiOaQ4V9aExwniL0cwJjZyQ5YSWEpPowGgVSnt8xQbh20QHm+lpqogVfMSZJbNmixUCKNIT3obDlibAbUNTSQU2pNMRZCMl+bgyCma/GSUJN4hZaie61s8LsuqxJ7xcuq8Ylddm8lplF6a6mMrbtExBpJmvL7bbtsT6BA8QWAnqiZKZ03JaPE9h1uyiVZCsu39L67bb7s+v+N3FQzdeMdS8DcDOeNT+Y/AYoPNdz1i6z74nPfkxMw7a79mzVy0/uIqJWUnf/TXZcDPJwGZQqwmoVBdXK0AKs6vhrAZwb3qgDBCloMDmfa3E5q4EQgWqrfgCGAlUX/E+W6UKaM+7uFSUEvmFvw2B0isg79FV5Zrv0D4fKrzhhakfL/U6r000cbfx5PQFZ1lgcj73lLXim0Khgwi9VWD2zALp7GxiS15c9btrR37w3u/1/3Yc2BqPyohIeCMiIv4qvOSwuStf/8RZLz5gUfKCaivbd2Ior42MM8YzTXybGRmPr7c6tAqdGaozfLWdwZLbwpyYfci98rFHARn2qq+UtlMNvSwXVgDlbVYX08DBSRkux9cpUW1RSPaxXf4nqZJyRY+Q3xveRqbemIxCBdMGFZZb+MG2UMmCqyv2n4cj0AwgEUFnqjBnZo5Fiwr0zOZmk2n7ps3ZTdfeMnbtDbdnl5z34MDDALYDyOLR+7fD0UDP6165/6LlB64+ds0JBx3fO3/+YR0VWpgObOvG1nsJ2zZAjY3oQ0YSiGLTNEg66kvZeD4f9eVUXmVtPuLKJFRAVJWt9zaRYj4X11iAbHSYsw3BD5gJAhuD0gkolgAjSFhwHnhbHBG0pplSmHI8oPfQl4dFLfH13Yb6GNYDqLDpC7bMJWxLI01wEybn060B6EqBGdOA2uw8G6DW3ZfcMnb2J7/T98O7GlgXj8yISHgjIiL+pq/LNxw3f59XPnnmS/adh5fyaGtFc0hhaJR0moMlvya/t1kAWW7tDYSs8OH1hYs48mkOPsOX/ICNsTwgKLiwJ0y9vWrIcFBXGjY0WQpr1V8Qa8JrT/RC5iSONsKr0xUgDEihmWiIQBwWCNhs2+qTvdLxYwi8v/CpDYDOCaaAj3vSGwy6EU0iA3b4TUTAQkih0FPLsWAOMG+xwvSZ3BrPse2Bza1NDzyUX37RNTsvver+/J4daG0CMB4P4b/8mH8i0HvSs5etOOqFRx45f5+Vj50+f/4hXR28Ih3Y2ott64EtG4CRYahMQRQLSQoBkbIkV3xzmR3QtCTXZVM73y1c8oJWYJWuDw5VWRFzgagtD5ZwFsrH/yFMQZHAsws9aKbAZkBNlRRbJToFWxnSC+jnQ9byoGzJi91AERcxZr/Olr2QK46wZRJsLvakNJhmFd7U7HCkCVBhQjUx9oUUmN4DdM4tMJxk6666Z+ycr/xo53f/sDG7E9GnGxEJb0RExN8RXR981qIjXnzitKct7syfhrF8v9YAaHiUMJ4lJsoMaGVAsyAdX2YyfHNjbShcaxshN1uwNtlBBQUUVuEqAlJr60uVG1aj0hCbEu+pFecW9IkQdolxX0+6ScpUs01ahh6xvIKp7E2UsIpYPza3xZ4xyRSVxmRimHxcmfc0BoUWNtGBUFKGWf/QkpJQd01hzswCCxcwOmeJolqyY+egWn//huy+DZuaV1xz7dCNv1g3ch+09SHm/E6Njrcuw/LjX/m4/efuNf+ApQcuP3jWglmrK3ljeWVkqANbtwDbt0INj4m0Cm1XAJFYkmqG0LT/Fc5Lqxy5Nd5a6NcAxMf4KRNNolRwnNvdDlgFl9wgmTJBuIUho1aV9fFhRrUlO+xmK37187ENhRZKTCxZcGFpFWOn5LaXRigqXwEGrx4Ko/vCdkIRN0+aQO9ipEyoMFBNgI6U0F0h9PYyOuYC4/XW+jvWj17wo9/0nfvlK5pXxIu3iEh4IyIi/pGonX7yksOf89iOly7vxZNotFg+PqCSkTHGeCvBREZo5GwSHUxuryG2uRLkil1yg87wNQM6xluYWz+hkFfB7NR34EFE6O39/+29W5Bs6VXn91/r23tnZt3Ppc7p0336IqklNS1uogUIENMwgRgYCMXgcHvAHo9NjB/84Gc/eB4YIuxxOBx2+MF+cYTfPBFEtMHGYMYzwwAHBAhMC6FLS2qpJXWru8+97pWZ+/Kt5Yfv+/b+dladlloaoCWtX4RUdSozd2VlZWf987//678oXB/5Nrb055goO2WbbX4iirKZskEczXp5GXnWd/XlKd12+LKO/9jnAiCdwiUaiQKiwQFzIGQ6oc/2ErKsIw0DcRyP4eLlLvaTTkuPS9uEy7vAxd0CbqbLluXOfNF+7qUv1F/4i08df/HlW93nXnjx6KVXgXsIw2/fcY7ZY8CFX3x39dDu+68++dQz15956sfe9Z6dqztPrc2qd685meLeUYE796F37kOPF9BOIHDRhR3q8yR7rkqc+vLJ3QX6uEJyaTHqrx0GOgHEtpL4XI/v0nwUstIL22zLWXRz0xu0YRGEjCINCsnWfaeV3QSFD0Oe2XKXPv4jEsUvwg+Zgrf9f2N5tIHG9WJ9bCGesYDE568DSIc+XSZMWLFeKtYnDlubjOlDJer17v4nv3r8e79zY/9/++e/uf/HsAFNwwSvYRh/i2z8d7/0xDM/94HqHz9xgX9G95uHlvvgo9PB8U0xh1ZDrrf1wdlto4OVtrcNK4tjy4MOp3zRD7cN7lcSCyoCIe43t1FWX9ZLTVVonDAHhkEcpIL8tOAiF7EZMtpiEV0rKITytjLqt0WNBG9yYrO4QzSBY8Q4uLlpwI0w1DoRhfXEFHfP0UrmN+R9OYrgrOYsOsYOigkL1qaCC9uKi1eAzR1gsuHmi9Yf3j3sXr97v33p5lfbL3zqrw4+98mX6ldeXnY3bwP7UWB8O3X/Th4D1n72yeraj/zEo9/95A9fe2rr4Z3v3t7des/laxtXKvYXitPlFPsL4NY+/P4xZOGhXfDrRTitUOgd28GhpdhNO4jeQbBSXwemRKPu6X6pio/P57TBTNP30VH+XGJgVpXgxcc8rg7Pd8kaGOJ/Nz4ei9IxVfpnuSil8yYg5WF5BMZb0Sh7IxjqsXX0xzo43aGfmjX8R9G/oYOOhjPTc7dAdHQdsD4BdnYc1q+WmG8VRy/eXPz+//Fvbj3/3/+fd/4NQh7dMEzwGobxt882cOGf/keP/uDPf2D9px9bl3+/OOkeP9lTHJ4y5q1D3TFqAZouuL2dJOc3Cl4PtP1qYkUX3Smv4xWmeaODIomOIDxTLdNIpIKhpCtLKbKBN2TZx3wRhebCl861PtO64v6P/oO2s2Xubn9ZMst4XLyPFG3QwQ0ejjMM+aQaM2SClxCGfTh2/DqmTBQTCKSOBFNWWp8ptrcEF3eB9R1GsQbPpTuZL5p7d+/Wd157vX7j1p3u5ZNDfPKlLxx96V+/vLx1GzhE2Fr1rTAMN/0IcPHDH7n08PXvvXR9crF46vLFtfdeuX752oUr6w+xK5+oiDYr3zEO5pC9U8hhDT9v4GtRFe7PGPSFc7FhIXRD01CnJ6kvWqODOgxcpjdKIWKQubApQ675QKVmTSTD9sHhNnlFnw7P71H7gmZLWIbnZWpAIeJ+01pyZWP6dvTfiOrZUc58DI37/zqyDYXx/zh9PYvfOA5vDJkJjgQVAxNHWJsStrcc1q9VOJ3i4Iv3uj/+rRv3nv9nv/bVf5kJ3fwUi2GY4DUM4+2hff+X/+SxD334/dP/4JEN/XEcyzuWB4rjUwo9vi2HbG/a3OYH4dsJ0MWVqZ3EVcUx4yux7SFfY9oP5lC+LjVzanshgf56vdhVzarKhngE8mE3HabOUx54UKZh2UV+djff0jY+tTsWw5RLB4pb2uIaVvQb27LBnkxApwxvuE5ycrNWB8pWGHMQGmG725ADdkRgBZhUHREVLFibCDY2CBtbwOaOx8aGg0Kl9e2iFex7cbfnx+2t+/vNG/f2lrffuOXv3Tvxbxwu+eadW+39L75ysvfpkK1soiD+64xHMIDip4DZ+390tr55dbK7uVk8/MiFYvfao9MrDz1x8fLscvVwUeFxB/fYxqS4WJKuucYVmAN67OFPWrQnDXyt0LjSF4p+wQJ0eN4kcZpiC2kgcjQYJsN1VdPzbBC5kk1RahoCi8+VfIlKupoftSEASjxa+iCSDWdmZ0B0JZc7FsyKPAKE+LxUyZ9n6bnOwRFOaR3NWkaQxRWQvxljpKbdNHxJoKF1gTQMo5XAWkXY2Cowu1xhsUb7L95a/tm//bP9f/Ff/4tX/2ABvJ6JWzKha5jgNQzj7czF//k/ffyDP/X+yT96Ypt+VI7bR9tD8NExYdEw5l2MOmSVZq2kuEOqNAsT7V3mUPnsVK+Pq4eDA0wxs6ihw1eHvC8RDaed03Bav46416ijdofxad0sE5zWRNF4I9sgaMd/n0fRBsWommy4Dla2TmmfHuZc5cW8cSqN6KMOGnt949cdcYg/UHTWktPGw2Bc2mblmDTkgIU4OncuDstVhWBaKdZmwNoaYzLzqGYdqkp9VblWgWUt/rT23WHt6V5T617T+vtdU96dL9o7pyd+b3Gih0svR13TzrtWFsetq48XJPstdK8hnXck84VSWYFKVdrYqGh3TfnSuhSPXvDllZ1yfWt7tlltTC+4SXF5tomdYk02qkmzM5nw7nQ2u7I2qa4UFV9QlomIlm5ZlkUtjFMPf6zoTgQyF/gOEJ86axmSHngK7i2t1NtpyrjGITOJDSI6ynsnwYl+ADIJ1/5NU5SGyJxcAP1xe7GLdLaChsjDyu3Gb+KSoB7iEuH+DcNnufBN82VDk4n2Tm4vdnV438UIPxNlcZ68ci89d/vO6fSmLD6PgptLKFhRMWFaAGtTwuZOgemlCidTd/iZN+qP/faNO7/2P/zGV393Abz2AB1ggtcwwWsYxtvc7gV2/vkvX/++D//Q+kce2aRfKBbtY82+upMDwumSddEx1S1h2QWxOxK/Esr4k7PbZVlfgfYRB5XY5JAcMhpcNNFBQI7cYcodvXgBc9/7m61SG3KNNHw+WmGcb5OK1xtm1wm5bZwvr0A2nDZmcMf4HPHct0BkK1k53+iWKs1oWNXKlLc8DC5wiD3okAkmHVohMBwjOHWCgjycU0xKwrRSTCeC6ZrHZEaoJoyyInChAuc7sHbE2hBJy9CGVVsCecBB2KmoU0UhShpSGgziwpNzSkSeybUOcCVzWTGVFcFVzOQg6qASFjm0DF8TtAakDk8SaQnSKcSnoSwKTbKaotO9POt/pxS7aTESlrGTNk44ShaFQXJ3Mbi4yJ6DSab1MYE0KEYEqARDX7gXs7ISHtCVMw3Aylrfla+nActUZzZ6n5YdZ/Rmrl8pPN4eyKM/xjRanc3A+HlBwxmLcKYBfZ9u6QglK6YlYW3msLnjUF4sccR08Jlbyz/9rd+/++v/02++9q8yoZu99Ru/5zQME7yGYXyrsPk//pN3fu+Hf7D4uccv8kemS/+U7Ik73gNO54TTlnXZETUtYRmFb+tDj2/rKUQcYt/osLktNjekRRapcxTZKWdkkQbNK54GcZPWqSYx1Ltu8Y+4rNSPpeziEIcYtzcMHm/W4KC00tygw1rVvgYq3HrohQhO3Xj+jfruiXQ8zkR2LmjTZb27S9Q7v7noJcpEcT9JDxDrKC6RXOYkfBiqSUQH11iJSVE4ReEA5xSO4/8IcC5mOHkYuAMTiOPxoqXNcYCvF2JC/e8J4oL7SS51bKWdz33+ebi7PK7SSlGDXFkSI192m54wqb5r7IiubBej8eKFVBit2ZucQQynjMdK3ECReb65aKa0LLAXw5K+GcUe6jOCOJ2BCFEEKM4KYgxrhEfdI2k9NvJ4AvrnA2nWChKd3jhvOQxNxjdXpSNUDEwrwnSNsHmhBLZLPXL0xie/Mv+T//djd//v//bXX/8DxOjCs8+i+IkbkF89K3BN7BomeA3D+JZl/Z9+5KFnfuGnt//+u6/iJ9e9/17Z0+nJPcXJCXBaMxYh7qB1B2qF0HZxVbGnmPMdRG+/wEKG07ZehjzjULg/ZCo1VpT19U4rp5WV4ynlzNENcQYa1BDOfDp0NPTu71Csf5Z89Wp01tIAUTakhnNWHZ+X7aWVIbd+Q1vM64I1W22cdf7GZghHPLh1NFw3idHBAR5uj+QG90IzCNuhYQK9q9wP4cXjo+8VDsfpGyaiBmUO4pizn4l6UR7uEIc7P9yflB9Nf0b6uMnY7sxjJaNmZKJhcGxQgr0Lm+vmPBaQxGYY/uLhDEF/PySKaQLgQ0wge04SadbjnMUpznF405W8SOhFUB0rxJQJpmFJBGjlbZauRm/GZxK43w6Yfm8h7sE8rsZLv3vHoRavZGDqCNMJYbbpML1UQjZdt9/h8598dfHHv/Y7t//l//p7Nz8O4CYAj+dAzz0P3HkWdOUG9PmzuW8TvIYJXsMwvuWZ/uL7t777l3/h0oe//z2Tn7rA8v2y115o7isdHxFOGu4rzepuGHLr0oCbEiTGHcI6Yu2Fbqot89EVGw0XxZhDvla1jz1obwL2W91UNTqwfDbbO3rJSuIFIyGbHGAmyqPAvVPXiy0dbqVZLrI/WrwvTIPzmccjKB+UWxG8+aln9HEH7SvNUvsDZy5uPwyHJIoz8dofu3dU4/G0F7HUT+jnHwchnUTu6LR4P2wXs8kcRTE4ZJSzvw7BVcyWfYx+E6OCuKQEe5EO5I9vXno8vP3IWzxyoUv51860IeQ9BpnHr+cZl9QPmw1/8bKMeNKlujKc1n8vGd2/8EYrxit09TmaObz9Q6DZG7LwHOdY78HZmQemIZ/bb/xLbi4THGsQuiVhMmGsbZUoLhbo1ov5zVq/+BefO/7X//tv3v3933jh1l8AuAsAzz0H/sxn4HZ3IVduQJ8G9FfPF7gmeA0TvIZhfNvAP3Zhev0//sUrP/N3n6l+9PqW/mhxKI93+6iODoDTJem8Yyxboroj1J7QxXaHziu8Eto4KDQ4vxLWsoLjeuIoEProA/WndlPVE2VxB4D6THAQHqmuqY+Bjpsbevc3e/lSiTVnFMsdaOTC9e6iysipzf/W08oxKU69jfbB6SAk82PkiyqCACaAZBCI2UY4l7a9YchqpuhEclWT85dqpkAyqjzrhROQ3TY6vjRsmoMOeWKC9quV0d8mc3IpOblDVhlR+HLmdiMT7dky594jHSRuPFWvWVSEKMZNVpRW/2uM1ibGLvEoEjB6o6Mjd3kkts8I0KRnMzcWQ09C3+IQHdZUN0ZYdXUx+knTgVKLCKXaMRpyGvmyFIpbAWP5Goq0BlgBx+HgLv7+HMflJgyUDqhKxnTmsHahAHYKLCo+fPl+97l/+7GDP/yN39v7rT/8wr1PADjFc6Cf+csnCwBYPPJFf+UK9Pnnob8Sf4ZfNbFrmOA1DOM76L/7S//Nv3f1e376Qxs/8e5d/tBM5AdxqJun+4LjE8Jp7TBvSeuO0HVEjQSx67Nas6G+LG5vi0I2baySGGHw0fUNK1rRn/oWZDVSUEg8Rd2LERqGijJpupLCzEt1x44hRdeZiJCHSTUJxyEQemZ5RbbMLWZcB7fuzPY26FjcxkaL1W7fIHiHu8uM6BZnw0qZmB0G26gXaknw9rEFzvPEySkMEQXNxWoenchd41FMgTIBTcPPAB5qsFac4sEVP5usHmqzssezr9PqFX/mpqZ7PNimGgX50MCA0cro1JpAzHlnXXhc43OSVn7Hq40KtBpJGGXOB0E+1uHDxsBczA4RZwalNz19V25YaII4aAbEBg+kgcdwn4vQ6IEirv+dTAiz9QLFhRKyUckB45VPv3r62d/92OG/+vXfvvmxF48WX3gcjy9+6LqnL3lPiws3OwCYzaDvfGeILjz9fPipLLtrmOA1DOM7lelz33Pp8V/+B+vPvv/J8sMXK/pBPdFH2z3hk33gdEGYN4ylDwNuXRxy6+IGt67f2EZR2CLb2hYryij9Ox9uE/h8VXG2hpiyYbiUCUbW3jD27XIbMFt28YAfVjHSWr1oGeV0R7Wk46Pl12PgzJBb+Hp08CjvUNVsCp+gJPH2DKicFb1pYxxkcGA1zwaH47usTaKPSYzc5nzFcuYKx++TTpmnYaoQu5AsDkF9iwVSTRuNBSdRXpkcogIjZ7hvyuChF5kyF1S1zxondz93XfuwLVKrgfZvYpTGf8goNjNg5Xf6wIrZPppwnijO5fWwYa1/Pij3Ln16c5DuST9klvzfLLqS4irJyWUd6uscAyUpyooxnTCqrQK8VaKdusPbC3n1Lz53euP/+t07f/D//MmtT90D7jz7+ONLALjiPS28p3vO6dHWlp/NZrqx8YLeuAF9DoBFGQzDBK9hGJFd4KH/6peuf/AnPzj5mXdd4x+vannC78us3lM6PITOG8aiI1p2hEZi3EEoil4eBtviOtjUo+oF6EZ1ZWF5gEQHTilbHZv3nGo+tMQrQ23hGATqTz9rcg9z8atJWOlKv0MmaB/wKjiqNUsil5CJIx4vCYiDWMFNHbubSkP9WG8XkwaBmTnHo1qqzM1FNkDXb+DiJCppiBwgLcQYhtXGOeMVcUhDFpY4G5yi4bR7yh8PgnCIYWA0xLYirBGyqqrpZwlilMnl71FGgjZq5j4XTKOIiq56+md/h0Qg8b1YP//dThSoqz4nD67yEDEehzVWj8erseT42DAN/SIUu5o5NnGEDX3B7Q3duRwaFwpGWRKqNYdi2wEb7E/J3fv0q/Wnf+9jB3/2O3/4xh999LX5XwLYe+YZ4GJ7tdKTpjhiUn866XbX1/0XAWxvbwsAbGy8oFduhDtugtcwTPAahnHW/pr9Fx/c+IGf/alLH3zfu/jHr23wB3DsH/H3FSd7hMNTwqIhXXSMRohqobi1jeJQW4gzeAkZ3uT8eiWISj/YJsjWFyNzf1dWu/rMZZPeDc7SomnDVu8M6qovG93hIfKQRChlli9lkpiyVoDelU1H0hSL4JEzmFpemXkQuRqaF5SzLVnI4gI6RBX6U/YpJ5zcXA2bCXKxGgbcUkSCMrE8bohIDQIOw/Ac9ZZs7vgOopI59RKjV36cieNBW2bbv5gGpzrLvxJz3zU7yj5rcH77LEZWiKuc/WFSAbHrdwoTD1Ud/WOJkP2l7LedzcQNq3wJYAWUZIg9ZL/nfOd03umheVwji0Age3OSmjg4z0b3W9DiAFpWCVeEyIJWBZErHaoJo9gsgO0CfsqLV+52r73wuZNP3fjTu7/9e3+8/9HPNs2tZ65d85cunE51OSuq9WXrF877tdIf75UycU4B4PWy1KqqdDab6cYLL+gVvKngNbFrmOA1DMMAMPmhi7Pdf/Sz69/3d35o/YMPP+Q+tE14Cgf+ocV94HSfcTRnLFpCLYRWODQ5CMFLiDP0Xb5xZbHXJHIJXmWIQCANvOkQf4h5xySY9cww22hv1RCBiDahnpH0OgRO+/7WLKT7QFa7f4c2gr6JgBjIhrm4F9RZY0HenLDiXA6CNY8JUHQRpd8sFwS3gGO2gGkQftxneochuHA7HwbSMF6XTHk+mTjqxqHejTFevjHkjlOtLo0cWKY8+iH94+yQxztWNt+l7WYp75w1JtDoMZdevaZtZJQNfyFGMfr7nIbJOLVyrMZS0gKUUX/E2b7c/u1StgEtE7vZWo2R454+d/GNVOhIJhQOKAugrBjF1KFYL4DNAthw9b3T7vbnX68//ycvHN74i08c/tGf/OXxGzvrxfG1qxuKDYC6sisd6+HhITYq5xeVk6pgxW3guAyi9/Wy1O3tbdnY2NArN24oADx/fuGJiV3DBK9hGMY5rP384xuP/cOf3/rhD7y//LsPX3HfW9V4QvZ0q7kHPtojLGpGrYTWM1ohbT3BK8h3GoSwahDDKvDCQfRC4HUYchPNtropjfO/yLdeaez4HTzdQQinGqnVU9oaen9zDy/rjx23O4zXwD7wBTSL+/YDaDRcmE5pD9cZhB6N8rAYO4ZJRGpwcgeZPoi8fuMbhm1vfVNAqhzLzMu8Uzg4kNKv3hiywxiJ7z5zC+kFb8iuxvuh+RCfZE0Pgyh0tOLwrr6X4DToNwhN6hs74mOQlTEwDcNqzKlzV/v3MmndrmTfj3VYPoJ+hW8Uztn7mdTH3DdP5Gt+413mLAIyxEjCmwYHjQ0LMZcLUueICqeoKkYxYbjNArRTABuuWxblyWt365c+9vGDT/zRR/f/5KP/397Ld5f8xV2sn+w+vYtCDiYFmgoAOlRNNyn94vRYAGCWBC+A471S7k2n8iSAu9vbkuIMJnYNwwSvYRjfGAxg+59839a7P/IPLr3nqafKn7y+Ix8o5/JOf482uvvA6SEwr0nrDlgKUdshZH09YvQhqzVDELnBAeZx44OmjVdx+C2bmvfRwdXoDsoQ2IVmPQ6aahby5odslfFoYwLRqK7q7IvkSu7zvBdUosyl1TM1ab1gzYVyHifot6slBSZnXOE+mpCqzMBDPpdpMCMpieEoWFXhmMcCGCsVazzkiNPw3bCeeexCcyZkgzhMAnroKWYMnbOUpX05ufWU15oNlinFqjloignwoNXy2xCNl28Ag4Aliu1wGh+XcQVcL/RjFAM0Frwu/rI1z0Bnvcz9MGKMMqS+4oIZBQOuIBQOWlaOinUHulCGyMLMzW/tNa985qXlx2/cuPfZP//Eycd+99X7n97F7ulP/9A2H82PZipu0jkWbZ2nrunagqUuC5meFgLs44hJC0daOtaqYE2CN8QZXtSNF6A38MA6axO8hglewzCMt4DbBrb+849cfuLHf3z6I0+/a+Mnd9e6D8xquYp7OqvvAfNDxXxBWHSsdQe0nsJGNyW0PuR8w7riuNhCw8CbUKg3E6XY80t9/GHI/w7b2SRbPtC3PmTnp5X0jJubhqZEdVTfsFpHRYqVNlYMp96RDSutFHOturdpgGsYqBocUsbQCQvKVjVwFNlEWVRCR0smegHLeUvE2DHmVaGmOsrunqk9A52NVyBf85EL2dX1y5q1O2T1bLmm7d9caOakUpZTFoDj5jpgVBXHMSPMPPwO3ejPmY7q4vrHp2+6yJZ4AKOPvaiPWeYk7EdVbsCw9CNe1zEHV9eF4bNi4lCuOdBmCeyU6Ca0vHvs7778yumXP/6J44/+1V8d/u7v/vntr2zPLraPXV9TKr0DAC2dd0vSOQBHpEteaFWwLOakkyh6m8WJT2L3ZL8IA2pVJXfX1yXP7j7/oN0tJngNE7yGYRjfMOU28Mh/+Y+vvuOZH6x+9H3vKp++PKWny1N5ivYwbe4p5gfAYkFYNIRFR2iFtRFF54m8MrxoHGzjsNBCQlevlyHjK6oQyaMPFF3guNkNGuXd8LddY1VWcuvi1Xsnt29+iO0QyNbVnpnQz1oZVhcS9Fv+2x8AAC1HSURBVK5mHEYLglhWNo3FQSmKorM3zRFWEq+IQogMg1rx2EP9WCZseSUbHE/Xc/oeUTwO0QUdDaAx0Vh4ImuaYMqcXBkEezo+ZU4rjWMDw5IF7TU+gUY/U+7UUsqSMIX1z5THObLj94J13C2ct0VQ3uiQvznoF3AMRWiIzrnLr593FfeDhsNwGjOpY1DhCK50KCYOPHPgrRLYLNE6Xh55vfnlry4+9eLnjz/9h79/8zOf+PjJTVqr3ri4uTm/eNX5mkmLTrgTpQWAqmGZA5hMw7OnXpK2jmW5WOjGpOjqeSFNdeJTnOF4r5SbzmnZD6u9qO98AWKtDIZhgtcwjL9+pheAK//Zz19+x8/9/e0PPHadf+LqOt4zrf0Vf1+2/D54cUA4PQaWLaPpCE2sOGtVIZ57oZuG3iSuNdb4NSGCl+D8Sur/TYI4TECFQTcaNzbEdQQYulWz+rPkBveZ4Gy5wLl6YehsHQ2gZZvH8s7atOZ3WMWrQ/uD5tfVXtBpXEM7DEeNT8cPjQz5uuVMfAN9dy6yjPEgILPNbsmF7gfjeBCbfd44E9nJOWb0WdiRS9q3UMjo672DnDcd9FVgOsQL8jXGeX1aEq/5Io1+6UOKg+howx0z9YKXR1llXfmcRuuf0yY6jsstHIccs3MEV8ZM7loJbJfAegXMiuXdY3/zq3eaz3zihb1P/t4f3Lr7pdfaT965v3z1+uNbJ49dKdvDzk2KjqbovHOl6xZd6zvH4pjUS3ybFD92DUvrltI1zq9VzueC92S/kHtVJWXezGDZXcMwwWsYxt8KxS5w+Zd+6tL7nv2x2Tu+5z2T77m0ox9ahz5Kc1zAARWLPWB5BCxrRttBGw80wtQJwXsMmV9RiDqIKrq+9YGGlgdFPwjXNzWkrW6xJyxtX8sbHTQqXiGKa5FzJ/jNDTLFSh43ZouH4TP0oWE6U/irWYUX8u0NWYQguaqZWIyDWpx9j1FOuK/v0ixzGtxjHtTq4HhiqCrr875R/I6PQclPH3f/ZnEL4qy7mDS6ynnuGHFILesJHgnvLM+crTdObyK4t7F5GM7DUMmmCI8P6+AG5/lbplX3Nm+lGP7NFDK8TKk3FyDn4EpCMWPwRglsVcBGKYuWTu/N5d4Xvnjylb/8+P3bn/vi6e//yZ/e/+g+mjvvuXYNO1vVRjGVdVElhTQlinbRtd4RaVtV7LwwE+kSQNPUCoQ4Q12TTgrnW7cU3zjfVYWfnDpZlMeSBO9GVcnQzPCC4gZg2V3DMMFrGMbfPpf/w3etPf7hv7fx1He9b/L+dzw6eff2uvtuWrbX6YgrOVDUB8DiRLGsGU1H2nRB8HZC1Imik7jkwodIQ5d6f+O6Yq9DjleAbEMWekdXEIbjkkCVFH0A+lzweIHxUJ+lUfT1Pqeu1JZlp+H7uoeUy9XBicxKAEbHo2yWLo8c9E5n/vlIIMfNahjEHnScP03O6LB2eKhVy7O4q4N0Q9GEjnp4HRF0tDAjE9AIVWWc7WkOopjHTu6K8B4L7Kzvd3X5Rr92Of4s6X9MMdSS+m/j7TjlbYftcZTFFOLPoEwEx0rsGOwYrnJwawxsFcB6ia5y9ZL51ms3m1svffHkzstfOP7Yxz565/Nfec3fmU3c8ezihuxssaeCfe07X7Ysc1UqHYtnkpZJnRcWnVApS0qXzTv2wBIdswBA27CUjqWpl1I7luly7tvqsj8pD2UyKWRv77ZMp0+OBtUsu2sYJngNw3h74QBU759Or/zDn916z4/+ndn3XL9efvDSBXrHWlFdx7Hf1fvqun3B8lhQz4FlA7SeUXdAK6npIUQhRMLSC69pEI7jJrfB5U2b3gD0+d9s30G2+CKKZF3J8Gan8sfGbzgWNHNtMQw0DQslMOQmYpvCIJWH7i06R/FyHo3I3dJ+yGw4nT8a2KJ8vW8uRsctB/lSCkXeSDCI8FSBlq9MjibwqDeYWPutchTzwkMcQtNKi5X1u5lrnAlZio8VIx8EpCyTO6w25sztDT24MZrAwzpfjnVhIeYRBs3ip2DH4fLSwU0ZWC+B9QJYZ18zLe7cX+7d3uu+8tnPnv7Vn//p/S+/+mp752guB9OC70wvbZxM1tgXWpPqtGo77xyztNJ5Fte11KjvgpAVVZKy6v/2+q4VLdh3LYujWmsi5Tpkd+vFQgvHUjuWjVnVLU6PZTEtfFGw5oJ3d/dFSVvVLM5gGCZ4DcN4+1I9BVz6e09tPvFdP7z2A9//gY33PPaO6r0bpXzXVIqLdOqncihFc6BYHguWS9W2ZWq9ok35X09RAKdOXxcWXfTOLfWidhC3NKw7znLAySFG1v6QTvUPRVjxMs06HFIeOA42IRuO0sz1VV59GT5nMUKWl81F72obQhKPmnX4Esbu7+pg15CPjcNYQN/Q0Dux8eJQyxVqt/qe32y7G2hwa4f1yZKtKEa/IpnicYaNcEPelinvGF5dY5xFDiBxffJQvwaiuE0uCnNHcatZarRgdU4p5G855KIdgQsHKhg0LYA1B2yUwHrZtSrL47pb3rnf3PnUxw9u/dVnDg9eeaX+zOuvLP9iDveVam1tf3e74qpyG0L1mnM0EU9CQgthEt+1KkzCRNrE31/bhh+OibQjKBFp15JK1/mCSbRofRK7NZHWTLpBpIdN7cuCZTYp/a3XT3z1kJP9/btSVY/L+tlmhlzcmuA1DBO8hmG8jV5/zvtjvP79wMM/86EL73r6ma33v/vp6SOPPTJ5784ava+sl5cxp5KOPdojRX0M1AtC3ag2LdAKoxGg80zB8Y1xB6G45CL8W2VYb6wINWj9gove3Y0Li3NRSzREFVT77W9pIUZwe/OGgdwhznIG6YfXoXlBs6UN+QKH0YBWthBiGNRCtiQBYbpv9dR//JzzujROTQs0Etj5kgoAQyxgpfeWs1jCcNvxUg3uVxjHxRXgc6q+tBe8SUxzDOIyzm6g4z6OMLjIwcHlXugSMZwL13eOlR2BSyaaFKBpGRzcrQqYFugKaheiezdfPb370ueOjl5+6filz39q/+Mvv3L65blM7zrV053Ls2IyLaeo1JGHikoHxx6efEediqcYfnaOJbylqT1JR6RMrXZE6joSzyxtC2UiFdd537KUBfuGWNumFgAoHEu9IGUibevaTy8W/vTkWGeV88vj0u+VpUynU9ne3hbgBbzzBYiJXcMwwWsYxrfe61E2CoYKwPRDlzevfvCZ2Xc9832b3/2Od1ff9fBD7uGLm8WlWakP49hfomMif9ChORLUp4rlktA0itqTNp7Q+SB4RYiCCKZ+2K3v800iONWSxfXHybUNWYYUIEh3dBC8aRFGuO2KFxxP568mhEdObvYIUOwETksaaHU9r+rKUouwYCHdw6HjdjzYFXVu78qmhAWBRk0RFHtu+6GvVHU2aOUscxuc297d1qGOLEQKwu0cc+gRpiFD3IvXWFeWBC5RvtyC4yKN9Dhw3z4R758O4tbBFURUOnDJ4IkDpgWwNYlNCiV8wcuDve7o1r3l4tbr81e++tL+H3/2xb2X33h9cWf/fuNRlc3G9lbtqk68Kxi198okyhRmG5kFLSCFkqiS76I4zX6rjkhadV1HjVYAupaUiFSYpG1b9UzimKVrSQrH0lCtbcPCRMpM2i5DdrcsWJpl6U+Pj+WhKyz1UeVHvbvWzGAYJngNw/iWf2067w/2GoCdn6yqzff98O6T7/m+4vu+/wd23vnoExfeu7PhH1sT2qiW7VSOFlMcCNeHgva4Q70AmkbReqDpCG1sgIjLLtTHPRBeg1RMdWea8r5Db1lcgxtTukno6rDJzSexmTTy2em0mJXNUrwrPbLpWkSc1Zhx31U7bPsaD4xhtFBhWPvbV4Nlm8ryGjNCHqXIHFUMQ1+D47qyeQxZFCMbjkNsOxic2RgzoCGz6/qcchowy5odsoEyJWjI3xJRzOOmjymawJUDTQvQxgRYnwCbpaB0zbxFt/A4uXNrcftLn75/5/Of299/9eX5nVtvnNw8PvGvUjF5qVybHpSzVqpqVrF0k86VU+p86Vm5E/Zw5CHep6iCl4JFlUSUKTq8wiSeSKmFqmOvvvNMpC0FQQwA6lvfEmkSu00SuE0jVeH8Yg4UzFIvl1Iyy6ws/RtR7J4cFJLc3ZTdtWYGwzDBaxjGt9frUy6CVx3gi+8F3vFD79996Ad+7OHda08U73r84eI9D19af+zSpl6atKcX6EindNoWetpRcyqoTwXtXNF2ql0LeGHqvKJLjQ+aBLHqkPVFsG7BQ1dDvwEOEEj8mPp1td/uNh5hy1b29lNfaXAtdddS3AQ3uL1JGCJ2CVM2zDZ2Z1eXMsjZWATRsFYX2eKGNKjWi2kecr5APDZGopUGW3lY+8HhHjANw2PpNi41PwwbyzRtL3Nhaxw55j62wBSn45jBDiB2oJLBkwK0VoTs7VqlqErvJ2W79JjffP1077VXjg++9IXjvVdeOrz/ypcOv3T/oPvsyYJfbur6YOti5XYubxeuoImqbqijyokXddx23jWd85470k6UO6SkAsh3UKZOu65UccrMJL7rVB17JlLfkTgmEe5EfPha2zbKRFoDKJika1kcB7HbtY0QkfrCeV4swvWWLCWzlBec3Ll56ssrLA851pf2C6mq6rzsrjUzGIYJXsMwvs1en0YBgOfQT6Ynu5QBTK8A69/9rsuPXH+Erz/91MYTT1zfevfDj+Cxhy/S4xfXJ5c2p7Rd+GYdc2U9AWTu0Z56tHNFsxB0TRTDHeBV+7XHKecLJUrrjSUTvV5DEEE0v0tB2Eou11P0AWPhG93M5LWmwEQUzCsxhj57G+4Y03jQLWwVQ9YwQUGqp2oCYNTVO7RJZKuCaRCyQ5NCvvVtLLyJdeU+UL+gIrQkxKYE7mfihsiD43D7UAlGzjGocqDKAZUDpgzMJsC0BKYOLXF3dNAt7x0sm9t3lsevffn05VuvHH321s36C/fuzl+6/drx3nIBXd/dLDcvrlVcckGi7FVZSxJppVNw68hLh6K/z218CBRKBYAapERQ70mFQqzBd8GxJepUmES6kOElIlXfec8k6pwngrZtq0xQxyxtE+MPTFK0jbTMUjiWFGHgOanbIi3nThbOyenxsVQPOSnus+bu7tdRRWZi1zBM8BqG8W3yOjW67DmAngb0DwC+sSKAAexUwPqPXNu49N7vufzII48W73js4eKJRx/evHblSnVp9xI214r20kSrrVJlxnVX4KSFPwX8XOGXHfxC0bUKaRVdB4hXeK/qoZB+K1xch5xtKQ59vwoJ8i6K4RRjGKIEaQXyIJIlSs1cJY83u2FlSGxc9TVUi/HKFrbxNjKMtqCBBv00NCZIiBEk95eHfmBOE3HAKCqRllkQKxyFDC85gJmJHcExQAUDhQOXQdjStATWJqE1YVoAhWvrBu2yU7/wfr5/vzu49dr89u3b86++cXN+fOvVk/u3Xj0+vH93WaMo9sqquDupihNeczUAuKIgeHXK4rQAkTjuRB0A+A7KZbjfoo48eVVV0q4gD6gnr86TNCHGIJ6g7L34mFdpW8AxCwHquZPwWAwu79KzJ2o1ubqlY78EcK7QZdJyzoItYDkv5PT4WAAgRRnu3r6t1eNZM8OQ3c3fRsEEr2GY4DUM49vzdaqXV8/Gz0/ixw1ATwB6JyDPh+3ESQAXAEoAW9sor25BLj96xa29/3uvXHzyu3Yevf4oP3HtWvHQha1qZ2drbWd7U7cmVbtGdTulZem4BmHeOixb1qVA5gpfC7raw7cK7xXq48CbhGE41dAEEbbBhZRD7xYjdgT32eC+ewG5QIYShLTv1R0cYQXHzuFxDEBWmhiysoj8o4b1u/1q5DSkpugH0kL9mMLFWrE0jBZmzXhUmUYx80Au/A8FwVUMrhg8rYBZAUwdMKkEkwlQFOorJ1K4djGXev9et7e/f7p3d79e3Ll5unfnyyf7r796NL/51aPDvWN/LEpfXSz8lwvvT6cXN2TjwjrWWBwVyh24JE9TUSWvjplIPToV5c4TKdBCtAgPoXOsbUtagHxXqLKXogO6AvAdKTOJEEntO2GqtKNWnQ99uh2gFZF21Cq3pO0EigbwTOI7lhm3ErK7UHHO62nbNRwG11pmKWqW2i2liGuFAWAxd1I6J4U70pOS5RKAgz3W/aKQx53Te727a3EGwzDBaxjGd9Jr1QNfw54D6HkASQTjWeDuXfBjDWjRgmoP2plCFo/A3/gJCH41nFWPgri6AGy9d21798qjk+ub2/7a9YcmW489Otu68vD22qXL1ebOpfLRzU3/+Pqs2Nkop9NJgaLitoJvStRgNATUCtQdULdA4yFNB20UvgGkU2gHeFFVH9shJNv4Jugr0PqMcPyaqg93k4Z1vRyFL6Vu3V6E5h2/Wb8uANYUqeDBmU3ri0lB5ELEAAAXUQizggsHFERcOKBkUMmggoCKgYpC/KAsw8eKw/9K55uOZHHC7XzRzY+XenJw6Of3bzeLvZvH8ztvHJ/cuTm/v3fQvrE8lU/t3Tl6+fad5dEBsFgD5PKVbb68u0VVxZVwM3PiNlSlUjgSeIWSV5UWQr5z7EWVnII6EUdchBiDaliDURToui5GKkiVSBohIUDJd4qihO+gRJ16IvVMwjHC4Ck4uY5JWqqU2za4vWFLm3ZdK45ZktDlhrTlWnznfMHByW2XLMystVuI4zC0BgRnl+lQC8c6KVkOHGtxn3WtLOWmc1rGNcIA8DUEr4ldwzDBaxjGd5LwxXizQ3+9Z58FnZyAFgsQ8DSa5kVq28epLEtt25YuNw2/dlPoNm6n2xYIA3LlBJg8Dmy9c3t795EnN69euja7vH7J7Wzt4PKFi8Wl3QuzjZ1LW7Pti1W1uYHZdKZbhdabhXRrTt3UiZsUCi5UAXRA1wFdrI3oBPAEdJr9W6GeIHGaTqMARhLFyIVuNgDXb11LdQvaPxrKIV9LcdUuOFYmMAEFAy7+r2CgoOFjyXFyjeGVtSPXeaW2U2k7SNu22iwX/vT4oGsO7rft0eFyfnzY7h0etofHh+3x6f329v7t+d279xZ7t24ezQ8bnE7Lop1tTLWsyq5w3ExnJZUT55ikcByjBB2pJ6gyxY1lIHbKokrqScgpNwpSVSIpWKHkxbEWHWkLorLQJHK9J0UBsIc2FOIK4r10BHVMwqLcAuAuiF3lEE3o2vDvuII4iGVV6rpW0r+lC4NqTKSnbeMbF6rG1ilsT+MFae2WwkzqmLQsnOAIWLhjKRyrY9LCkZ4cFHKXWZOzCwC9u7vxguIGkAne8wSuiV7DMMFrGMa36evWeZfRcwCeBvRX4+eJmH+kZ58Fgvh9mgCgaRpq25aeWDnQrCzDqef2i7TZXOOvzqvq9PB+eRMnrAALUG0CRQGUFTBdKzDZ2cDk0vba+qNXtzYu7E42dx9a29i9unVp84JbW9vi2XSq21VBE0K3xtDNkmlWVVyU06IqJ8VkWqGoKiZXkCuKwrEjxwQHgoMok0oQeaE3l2KjAyXrN+lbitNkGptyoSxgiIJVVaXzIt77Ttqu62r4uiXfNujaxtdt0y5axbzzWLSN1L7VxWLp54uj7mT/Xrc8uH263L9/enr/3mJ+/9ZiefewPmwa1wmgSlRXReHh0RUV19O10k+rSsqNyrvCdwrfAkDpCrdspSBRhlNH4FK9c1ooKVPovY2VYB3Cil6noEaVgA5A0Q+apd+XKCgNozF1/aCZ91AUHToqtfDeA0DnQ563Iyh1pC1aTLtKavbeMUmDBo4n0nVtdHhDtKEBQA2Up6SuZemYpK5rLRxLU7PwWnBweUEKzLEg0qp03jEpn5Aui+DqTkonJ5WTXQCfu8/KfFsfd9c1ObtJ7ALA15HfNcFrGCsU9hAYhvEthr6JuD3vMn0+CN2R2F25DW1sQDc2dvXk5IRms5kuFgu6C+CxpqFF2xIAHCyX3HpPF+Uq7e00vDub6e6lsrnIF3VWOakK1p3uUov3veiffx6CFsA/A+FX54xX5ikukf7nEHLEs01gegXlxrrjnbUZb+uE16vSrbvKbU8gF6clVROnPKm4mEyJq8q5snCuKhmuICoKVqKwZSzVMgjgAC2IIKokihAtVg94r9p2wr7x0rYeXeu1rqWtvdS111patC1c07Vai/gTrf1R2+peN5fjo255ugDmC6BmQDYxcZvbU16fTmW2qd1s7bLf3cZyG8AxFWVXt4Wr/KYyZhB1ys4VLAW8TtQzOggckzSqXpRAzKqiJAVEiVVUiYVUWEkV5ES4FXXqHHUAiEUBh8bHoHMHhCaFKG5jSlpaURQFvCcFtyBhBXkVJm1bgCqodiHeAN8pkZPGeYVjj64VIqfiOzhmZYK2TXB0Kwr3retY4Gqpl2FwralZig3u2+tOMUdaKgEAfEJ6yqyz4lgcOy0caXGfdR9AEruTKHbPe9LeOXvmwgSuYXyDTolhGMa3w+sYrX7+3FnhADwb/n1y8sybHm+xWMTLX0TTPNk7wbX3BACXvafjCx1fAbC/7Nz65hZ1otR66Y/rRajshP2akpc18iKEU2DJC52Wzvtl6RfHx9KJkO8mk24mjPk8qHOdkSzmlC8oJkCXUfAQSEPD7pwFYMZMAGAKUA0Sh7kI1mgKZczCFg/BjGpaSkXktzZJK1HmyUXHlXcld6W4opiCq4KlwLRwTpVa7/2kKLhtuorJFcpSlKLcoUAn3jtIy4671rF3HYnGFoMSofYrfCxDNEGVpVBiKbj14tgpO1XyqiwKSvEDUZA6JUVBIWPrVQjqQYouxJuFvPRrfgEolDyFDG5H+YbosBmNqVNqQ5a3IyiB1PtWHJF0yVFuSXgaWyhirVgdj8EETY7uchmus74Wr8Oki9ity0z9x3LOcsqspTuWSemkcKQHjnV/vxDgJnJnFwhRBgDIHd6VSANgQ2uGYYLXMIzv6NeyB+Z+fwXQF+PldwD6WqJ3ELsDTdPQk/l12pZ68Xs1fKxboaYTugKg9kKNV+pkhybrHS/bjmei1ImSFyWvOvoe05lSkKXzKJZntAbAa7h+NVVqvbBMwu2m8XbtqXI5URIJX2+lYqZGRSsqVYkL5U6U+2/k2DMFUVmoUuvFVQixAFRBqpYAtAShiQ+gU268K8gJw4eqr6IoSPxQ0ZUO3wJw4T6H71kC4kmcgjoATgvyGoQugP78o7YgX6adHzGy0AEepC0KOPZC6FShFMQq1BMJUIYYg08xiFbRlkAJUNdpiyCQKXbsogX8hITbVjsm8cwyJWgNgKOby0TqYob4iGotWpbFApjNAFqS1kS6vka6AMBLUqaF1o5Hj8Wkcn45L0ImtziWNJx2/z4rx8zuxDl9fUXsDoL3BWxsQL/GhjUTvIZhgtcwDBO/51+WnN83E7+rordpGgKAJ6PYBQa3FwBa7+kagHo3OLxNFz62Xmit3ebJescAsGw77qI4ncWPfm2NvAwCeCrhtl6UCi/sp+GyzgtXSQCHUgWIKrVlxWUUkBI/liVIVKkT5VJLElUKA1ehbQAV4KVgzsSwKCiJ4SA8ldgVzKrcsTinoCRUVQsCuiBwoQSUUFVyLiyMaxVUIJVNkAiCa4tueEyFKO3oIKFOnBbU5Q96F8RvF4fHPHXCRCqq5JikbaPiY+/Zk7TJVkZ0wAnaUfjILWmDBhzd3D4K0Q6xiI5ZmGp1DckSADPpcknKtEzOa/hdx6G0BS10pkq141HtWMjsnkpVXBJgHycli4tNDHffROwmZxc44+7CBK9hmOA1DMNe277R654rflcFcC5+k9ObO7xtJnwvZoI3xRvW2m1uvSe/pdR5oa3sDvgobpPzuwGgmc54KtI7wZOp0iIYvygqYWZSEaUkblsvPAUgOqHkMBai3JbCokqlKkkJUi0puLk1NZigCvfdqYK4UC5UyTvlAiV5ERYFTZyyF8eK0IwAAOpALjqtyYlNkQTnQ7tBEq7UkQp3gqKEtkpapN9DC/aVeEALdAhDZx2Sg9um28dtZxQ3mBHacFkbogYA4IkktSqgSUEKwDMLUaPABEyNtkRKzdC8AAAFszRUKzBB2zQSRO5SmdYUCLZuekx5JbqwDmARP3enpAvnxPFxELFFEMCHjjSJ3ZJZS+f0pnMa3pSEIbXzxO6VG4OQtTiDYZjgNQzD+KaF768AeDH/+nPAnTtxucU5wvfNRO/F3RBriEKUOn+BtkQoF7zrMuR8+4iDKFXTKYsolV64FeGJKvmJksikd28rBdXxtqUG0VtW2ovRcL3g7pZlFYWrUqkgL8qTSXBwkyzsWig5dYUWQ164DN+raJS8K3oHWFUpCUUtWnJaZN9TmTDOzvrYhEDUaXCAm94J1gJEHVTF+6BPS6i2/c8p7IUIKt3gwAJA1w0Z5tCqEEQxt622WRRBtCKmRh2T1ABcG2rDGqqVaapEdTjmEmiiaA1uLqlMtX/j0A+gzQGmhS5WcroAUM5ZUgsDsIPCHel5YhcAynPqx4Zn4hBjuBIfyzdxd03sGoYJXsMw7HXuG7r+mYaHBzm/i8WCcuELhIhD6z0l0XtG8KoStoHOCyVnd9IJe1ESXaNq4rn1wqUId5VwJRMSDa0FpSpJpeRFGAAmABbx6+m+NQgFwkGcViRaU1mW5EXZibJAKZqf8TolAUCRnNu4AgNjVUVShMvTUgYA8E6YiBQtUBThPiKKz/7GLdDFTGz4OZTKEui6QUz2ji2AAqAuDeXF4TOmYTAtxRPQAOI63x+DSFuClgrybRK8SuKcBwDHjQATUB2+b0P1sASCSGfxOHUmYgEA81AvNmpdSI5urBtLQ2nHjvVyJnJxFyiiyE0xBgBIW9SArzvC8CBxa4LXMEzwGoZhr3ff9PXPiN/nERZZJOH7IMe39Z5aEbpwKYleJS871HlPm6rUbaSMrtBadHdbH2IM7VS488JehKsYW9AJSHRCIb8rPIn3RyqllLcNAnZwYAGgiOLYS8muUPZZXpcIKpoNswGx33dwUBVBoCaxqU2IGwS1FT4voKRakhYNEVWa7kNwnIOPrCuPMXdh2C21JQwKLhyz66CTitR3rXQ8CN6k6JP72kYBnNzb0KhQa7h8AixrEEE7F4bOiEhnM6COIvc8gRtuu4YFLfoYQx5pGNYDn4btaQSdlE5yN/c2AGbWhxEcXQA4r2e3F7oAUoTBxK5hmOA1DMP463y9owd97Uy92bNjpzeJXgB4pG3pZe/p6kj0XqS6bRkAZl0YXutEyG8IiSjNJDYwyIyms/h5jCtMVElirKEU5SWAamVATSulCQBZZrGGClRIyTWAUmtyRcENgDLGHVoARRS4mn1MlV5JtJYIArONl6fjJyc5OLcl9dNiUUyrggrEzG47fB0o0aHrowdtCy0BQjncznetEE1UXOe5gdZR4U+y30PqxwVCDrdlEuZam7rWFAFhJl0SKccaMcyAGYAiNiosAKRFEacA1rPjnxddcExazp0cAUhVYwBwUoWPq9EFAJg4p1/B+Xnd5OoC5uwahglewzCMv9nXwbfU8HCe8E2dvS97T9572hWhjZ0gdOt2m5PTW6+Fr4koVV0UuTILQnc2NDOkOICIUqVKmE6hYcsEMUGrKGIbIq2iUPYiXFZh0GyIRYQIg5TjCEIuZNPXuA0iT0ql9HkDoKrQO6294I6COUUXmCjEDrLvk5zfMISWhskGtzbdLn3sYjQhVISxiCq18bp5L266Ts2DAObVj0nwYg5gDUwLPY2XrwNYxAG0VO22iAI3CePUpwscoXQkhbukjg/05NBJwaF5AQBS+wIAJJHbv0HIxO6qqwuMBtNM7BqGCV7DMIy/8dfEB2Z9z6s1y4XvIzHb+1LT8K7cJOAqNnY67vwF8nKfOr9FokrrItSu+ZDlFaVZcnBFSTQIYFGl2SyKzAXgJ8KSVZlVGlzNVNDrZcFAEMZlFMxOlBsAWpUkdU1TkDbRNi2iKCaaKBO0qWMJ72TI+AKTIFzbRhmk8Rooqoo4y+6m21aTMDyGpgaqCZqmhiOWJH5dFlegGEkYiWYA1NTqmX0S11gCyyngGg7DbLOYq83ELRPpaewzTsI3PaZMpIvYcrHJ1A+hIRO8qXXhlEiZT2KMYRtVUYjjAz10pJODQu4yq3NO3xVF7usr29LOdXS/ttA1sWsYJngNwzDeNsL3TUVvcnoBwPtXyL8GwrVruHCh451YV1a3wkn0Ttc6lpjnTcIrF74AIDrrowyT6VBLlhgcV6UpgjsMADqZkCioUqUa42hAfpskPM8orSxCkdxcx0G45oJ1NUOcC846u14hwqExITmxUKprbYh0iilE45uGeHnTsAALzGazEEMg0vXo6oooJQd3QQvNl2CM8rmRVCWWX8etXC8Mo53oCZNeIGjhLimwj0MmdY7U7bHuF4U8vpLPzUVuYlXsvkkDg4ldwzDBaxiG8bZ5nTx3hfEQcQABz5yb7a29p1f8ayRyla4C2NjpOEUcYgyB1mOuN32DsQBeIxGhtI0tCeBuIjyL119kQnaSCVIfxe+qEOxih69OJkQxIpBsYqZa56o0UZBACZPkwE6IY3dtGppLCyuCeM0F5BKdYxFRSv3B+f0gChvLsECfsQXiQBmRTlSpznO4K8J21Z1NMYT0GKxeDwhZ3P5Y85C/Tf256Wcp3CU95AN1Ll73HuCYNTUvrJWlvNla4MTXkdP9WqLWxK5hmOA1DMN4e4jf51ZWFyfhCwyOLwC0bUv+3GxvcHuTUEu1ZXlnr2xov5FtcH1D7ncQwUrrWEOKQQBBSE6yU/q5GOxEePWHankQjQAgcyWZKs1yFbbiLo8elJUMbb0M0YNZJsixGKIIp5hjPd6neXaMcbxhLYrkB4vdVUe3F7bH4XulHC4AnMTLLsQoRuGCkM1d3Lu4C+Zw+VVcRcmst6Or67LWhVzonufkAm/JzTWhaxgmeA3DMN52r58jx/frcXvbtqVr3tMr3pOI0CUR2rkYOnuD+A2NDrnwfTPx22XubS6Eg4icjSvBYt1W//U1oI+7rqXWgkGspkEvAJDZuB0iMTlHcC4AFMsgnPM8LYBe3C7OcV+H+7mhwOmDRew5gnf1WKcnHNsVBvf2iBB6cgFcZtIiOrgHsVIMAO7ybQWuAQiDaOm2r0WhC3x9rQuZ0H2rYtcEr2GY4DUMw3hbvp6eL3wBnDwzdnuT+E3Ct/WeXhOhqwh1ZUH8hu7eIGh9vtEsiztIHHg7X/CuikFgDcwLXb3uOoDTXGzyqugNX0vrjMfHPEuq96rd2Cle/Rl4pQf3PDGbROtY9B6fKwa9KKVu3LDxzGXHPggObnRvAeA+31XgKjhrWQBCJjeJ2vz45+VzHxBZeDPBaq6uYZjgNQzD+LZ4faX849j1Ha8qTq7vcrkMSyJi1KGTYTkFLgPeK13EReRiN8/+BgErtL6RCeIjJVkL2dlzheeKcM0d0yRw86Gu1TjFg4Rsf7y0leyU1K+PL0ubyo77730yGh47IugOgDQwNnABaYAsP97FTPACwB6A6tD1gvsuwjKIJG5dFk1YFbcPyuMCwMYLL/RfWxG4q4L1rYhXE7qGYYLXMAzjW1r0Aiv9vSfPnC96U6vDtWxbGxBcXwDA7nBA74W8jw5tu3kmAiEilMSdxK9tbgHHR8AOsx6I0A6z+g059++Dy53VLeDoCBgN1B0DqyJ2NVrgeFz5teraOmZlOhxlaINgvYjC7euBY93NBOuIbHVvl0U90tfStrP09TyacPNNRG4udDc2NhS4geTgniN0v9lBMxO6hmGC1zAM49tX/A5xh7H4BYa4g49RhqtZpOGN+HHkAl8U2o7it47id5XcfWWityC0DrJjbA+ucyakmVnXM+F8fJTE5hHOVH7Rjh67oz67exEhZgAAKWowLHO4iZSlBYIbe9V7SoNj19/kXq/mbd9M2Ca+hnv7IIH6VkWriVzDMMFrGIbxbf3ae26XL3C2z3dV/K4eOInh8yIQPonbi29+5/rKrf6Yb57NDbGBs7niVUGdi+oiilvgAg5jjtbtx9gBBwf3PrNez1by5mJ1VbB+vTxI2L5J5vbrEaXfiFg1gWsYJngNwzC+416DzxXBb7ayOEUecnIR7L2n6wDaKELPRCFWKPjsIFjJrO0518+P4S8KXXrAD9j5C5QPiQH3cB+Ac6x5/ODuOTGDryVwV4fFvh7eLJZw461lbb9RwWpC1zBM8BqGYdjr8IME8SjykF22ePrpc4+xmgFOIvit3DnnnHrvKX3ML8sjFe0DRHROLmofjh9vP2BI7EFi9ryBsUQvYvEszsvYniNq30yAfjPC1EStYZjgNQzDMN7ia/PXdn/Hog7PpK89c7b27Ou5A7ng/FpOci6m3cjNPZ+yLLVtW/pa28gGEQt8jSGxb1SAfrPC1IStYZjgNQzDMP4dvz4/8GvPZV9YFcC5G4xnhoUX3yxfr3heFdA554vcIU+7KnDzfz//jYlPE7mGYS+ohmEYxrfga/WbLr14kBP8NXn27JfyvuCvjxewsbEiEm+cf80bb+7EEv7mlzOYuDUME7yGYRjG2/z1m77J278lkrB+iw0Hf1Ni08SrYdgLpmEYhvEd8FpOf4P3461uFCP8uxOlJm4NwzDBaxiGYa/t39Dx3g5C0sSsYRgmeA3DMIy31eu+CVTDMEzwGoZhGN92r/8mcg3DMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzDMAzD+Nvn/we8Tz+oG8LOoQAAAABJRU5ErkJggg==";
document.body.classList.add("page-bg-on");
document.body.style.backgroundImage=`radial-gradient(720px 480px at 12% -6%,rgba(59,130,246,.20),rgba(59,130,246,0) 62%),radial-gradient(680px 520px at 96% 4%,rgba(249,115,22,.16),rgba(249,115,22,0) 60%),radial-gradient(900px 640px at 50% 112%,rgba(56,189,248,.14),rgba(56,189,248,0) 62%),linear-gradient(rgba(243,246,250,.5),rgba(243,246,250,.62)),url(${ATMOS_IMG})`;
document.body.style.backgroundSize="cover,cover,cover,cover,min(900px,90vw)";document.body.style.backgroundPosition="center,center,center,center,center";
document.body.style.backgroundAttachment="fixed";document.body.style.backgroundRepeat="no-repeat";
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const BOARDS={topic:["选题库","#7c3aed"],douyin:["抖音视频","#2563eb"],channels:["微信视频号","#ea580c"],wechat:["微信公众号","#16a34a"],xhs:["小红书视频","#dc2626"]};
const PLATFORMS=["douyin","channels","xhs","wechat"];
const STAGES=["待讨论","已确定","创作中","待审核","待修改","待拍摄/制作","待发布","已发布","待复盘","已完成","暂缓","已淘汰"];
const TRANS={"待讨论":["已确定","暂缓","已淘汰"],"已确定":["创作中","待审核","待修改","待发布","暂缓","已淘汰"],"创作中":["待审核","待修改","待发布","暂缓","已淘汰"],"待审核":["待修改","待拍摄/制作","待发布","暂缓"],"待修改":["创作中","待审核","待发布","暂缓","已淘汰"],"待拍摄/制作":["待审核","待修改","待发布","暂缓"],"待发布":["待审核","待修改","暂缓"],"已发布":["待复盘"],"待复盘":["已完成"],"已完成":[],"暂缓":["待讨论","已确定","创作中","已淘汰"],"已淘汰":["待讨论"]};
const RITEMS=["开头与受众","观点与结构","事实与专业","违禁词与平台合规","涉政及敏感"];
const MFIELDS=[["exposure","曝光"],["plays","播放"],["reads","阅读"],["likes","点赞"],["comments","评论"],["favorites","收藏"],["shares","转发"],["wow","在看"],["new_followers","新增粉丝"],["consultations","咨询量"]];
let D=null,view="dash",board="douyin",detailId=null,includeTest=false,filter={q:"",stage:"",priority:""};
let bossWeekOffset=0; // WEEK_SELECT_V1: 已发布数据视图所选周（0=本周，负数=之前周）
let meetSel={};let meetExpandId=null; // DECIDE_IMMEDIATE_V1 点决定按钮即生效
let meetFilter={q:'',status:'pending',pri:''};
// MEETING_FULL_V1: 选题会整页面状态（生成/进入进行中会议时整页，退出/结束回列表）
let meetingFull=false,exitConfirm=false,meetingDraft=null,exitPending=null; // MEETING_EXIT_V1 未保存退出三选
let topicFilter={q:'',stage:''};
let histOpenId=null,trashOpenId=null; // HISTORY_COLLAPSE_V1 历史会议/回收站默认折叠一行，点击展开纪要
function toast(msg,err){const t=$("#toast");t.textContent=msg;t.className="show"+(err?" err":"");setTimeout(()=>t.className="",3200)}
async function api(path,body){
  const r=await fetch(path,{method:body?"POST":"GET",headers:{"Content-Type":"application/json"},body:body?JSON.stringify(body):undefined});
  const j=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error(j.error||("请求失败 "+r.status));
  return j;
}

// BENCH_EMBED_V1: 对标视频本页弹窗播放（抖音官方播放器），失败降级新页面打开
function closeBenchVideo(){const m=document.getElementById("benchModal");if(m)m.remove();document.removeEventListener("keydown",benchEsc)}
function benchEsc(e){if(e.key==="Escape")closeBenchVideo()}
async function openBenchVideo(id,url){
  closeBenchVideo();
  const m=document.createElement("div");m.id="benchModal";
  m.style.cssText="position:fixed;inset:0;background:rgba(15,23,42,.72);z-index:9999;display:flex;align-items:center;justify-content:center;padding:16px";
  m.innerHTML=`<div style="background:#000;border-radius:16px;overflow:hidden;max-width:min(440px,94vw);width:100%;box-shadow:0 20px 60px rgba(0,0,0,.5)">
    <div style="display:flex;align-items:center;gap:8px;padding:10px 14px;background:#111827;color:#fff">
      <b style="flex:1">▶ 对标视频</b>
      <a href="${esc(url)}" target="_blank" rel="noopener" style="color:#93c5fd;font-size:13px">新页面打开↗</a>
      <button type="button" onclick="closeBenchVideo()" style="background:#374151;color:#fff;border:0;border-radius:999px;padding:4px 14px;cursor:pointer">关闭 ✕</button>
    </div>
    <div id="benchBody" style="aspect-ratio:9/16;max-height:76vh;margin:0 auto;display:flex;align-items:center;justify-content:center;color:#e5e7eb">正在加载播放器…</div>
  </div>`;
  m.addEventListener("click",e=>{if(e.target===m)closeBenchVideo()});
  document.body.appendChild(m);document.addEventListener("keydown",benchEsc);
  try{
    const r=await api("/api/benchmark/embed",{content_id:id});
    const b=document.getElementById("benchBody");if(!b)return;
    b.innerHTML=`<iframe src="${esc(r.embed_url)}" style="width:100%;height:100%;border:0" allowfullscreen allow="autoplay; fullscreen; encrypted-media" referrerpolicy="no-referrer-when-downgrade"></iframe>`;
  }catch(e){
    const b=document.getElementById("benchBody");if(!b)return;
    b.innerHTML=`<div style="padding:24px;text-align:center;line-height:1.8">${esc(e.message)}<br><button type="button" onclick="openBenchVideo(${id},'${esc(url)}')" style="margin:10px 6px 0;background:#2563eb;color:#fff;border:0;border-radius:999px;padding:6px 18px;cursor:pointer">重新加载</button><br><a href="${esc(url)}" target="_blank" rel="noopener" style="color:#93c5fd">点此在新页面打开对标视频↗</a></div>`;
  }
}
let deepLinkDone=false; // MENTION_V1: 企微深链 ?topic=&step= 直达被@流程（登录跳转丢参数时靠本地暂存）
async function load(){D=await api("/api/all");checkNewNotifs(D);render();startNotifyPoll();
  if(!deepLinkDone){deepLinkDone=true;try{
    const q=new URLSearchParams(location.search);
    let tid=q.get("topic"),stp=q.get("step");
    if(!tid){const saved=JSON.parse(localStorage.getItem("mc_deeplink")||"null");
      if(saved&&Date.now()-saved.t<3600000){tid=saved.topic;stp=saved.step}}
    localStorage.removeItem("mc_deeplink");
    if(tid&&byId(+tid)){history.replaceState(null,"","/");gotoMentionStep(+tid,stp||"")}
  }catch(e){}}}
async function act(fn,msg){try{await fn();await load();if(msg)toast(msg)}catch(e){toast(e.message,true)}}
const today=()=>{const d=new Date();return d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0")+"-"+String(d.getDate()).padStart(2,"0")}; // ACTUAL_TIME_V1 本地日期
const addDays=(d,n)=>{const x=new Date(d);x.setDate(x.getDate()+n);return x.toISOString().slice(0,10)};
// WEEK_WED_V1: 统计周为周三~下周二（周三选题会驱动生产周期）；返回 d 所在周的周三
const weekStartWed=d=>{const day=new Date(d.slice(0,10)+"T00:00:00Z").getUTCDay();return addDays(d.slice(0,10),-((day-3+7)%7))};
const contents=()=>D.contents.filter(c=>includeTest||!c.is_test);
// HIST_FEISHU_V1: 飞书历史已选（未进选题会）不计角标/待办/逾期，单独折叠分组
const isHist=c=>!!c&&!!((c.detail||{}).historical_feishu);
const byId=id=>D.contents.find(c=>c.id==id);
// NAV_BADGES_V1: 左侧导航处理角标（红数字，0不显示；处理完对应阶段后自动消失）
const NAV_LABELS={notify:"🔔 通知中心",topics:'<span class="dot" style="background:#7c3aed"></span>选题库',
  meeting:"选题会",workshop:"加工中心",review:"审核中心",publish:"发布与数据"};
const NAV_TITLES={notify:"我的未读通知",topics:"待讨论选题",meeting:"与我相关议程待决定",
  workshop:"我负责制作的加工待处理（已确定/创作中/待修改）",review:"我负责审核的待验收",publish:"我负责录入的待发布 + 数据逾期"};
function navBadge(n){return n>0?`<span class="badge">${n>99?"99+":n}</span>`:""}
// PUBLISH_BADGE_V1 发布与数据角标构成：待发布选题数 + 数据记录逾期数（角标与页内提示条共用）
function publishBadgeParts(src){
  const data=src||D;
  if(!data||!data.contents)return {pendingPublish:0,pendingTopics:[],overdue:[],ignored:[],overdueAll:[]};
  const cs=data.contents.filter(c=>includeTest||!c.is_test);
  const mine=isMetricMine(data);
  const pendingTopics=mine?cs.filter(c=>c.board==="topic"&&c.stage==="待发布"&&!isHist(c)):[];
  const pendingPublish=pendingTopics.length;
  const t=today();
  const overdueAll=(mine?(data.metrics||[]):[]).filter(m=>{
    if(m.recorded_at||m.paused||!m.due_date||!(m.due_date<t))return false;
    const pub=(data.publications||[]).find(x=>x.id===m.publication_id);
    const c=pub&&data.contents.find(x=>x.id===pub.content_id);
    const tp=c&&c.board==="topic"?c:(c&&data.contents.find(x=>x.id===c.parent_id));return !!(c&&(includeTest||!c.is_test)&&!isHist(tp));}).map(m=>{
    const pub=(data.publications||[]).find(x=>x.id===m.publication_id);
    const c=data.contents.find(x=>x.id===pub.content_id);
    const topic=c.board==="topic"?c:(data.contents.find(x=>x.id===c.parent_id&&x.board==="topic")||c);
    return {m,pub,c,topic};})
    .sort((a,b)=>(a.m.due_date||"").localeCompare(b.m.due_date||"")
      ||(a.topic.code||"").localeCompare(b.topic.code||"",undefined,{numeric:true})
      ||a.m.id-b.m.id);
  // READ_SYNC_V1: 已读的逾期不计角标/逾期清单，单独列出可恢复提醒；
  // overdueAll 含已读，供顶部任务小框（任务本身不因已读消失，补录后才消失）
  return {pendingPublish,pendingTopics,overdueAll,
    overdue:overdueAll.filter(o=>!o.m.ignored),
    ignored:overdueAll.filter(o=>o.m.ignored)};
}
// REVIEW_PERM_V1: 审核中心仅管理员/验收角色可进可验收，无权限显示无权限页、不显示验收内容
function canReview(src){const me=((src||D)||{}).current_user||{};return ["管理员","验收"].includes(me.role)}
function vReviewNoPerm(){return `<h2>审核中心</h2><div class="panel" style="text-align:center;padding:48px 20px"><div style="font-size:40px">🔒</div><h3>无权限</h3><p style="color:#64748b">无权限：审核中心仅管理员/验收角色可进入。</p><p><button class="primary" onclick="go('dash')">回运营总工作台</button></p></div>`}
function navCounts(src){
  const data=src||D;
  const zero={notify:0,topics:0,meeting:0,workshop:0,review:0,publish:0};
  if(!data||!data.contents)return zero;
  const cs=data.contents.filter(c=>includeTest||!c.is_test);
  const topics=cs.filter(c=>c.board==="topic");
  const byStage=st=>topics.filter(c=>c.stage===st).length;
  const pendingTopics=byStage("待讨论");
  const pendingAll=cs.filter(c=>c.stage==="待讨论"&&(c.board==="topic"||(c.board==="douyin"&&!c.parent_id))).length;
  const open=(data.meetings||[]).find(m=>m.status==="待开");
  const visibleIds=new Set(cs.map(c=>c.id));
  const me0=data.current_user||{};const seeAll=badgeSeeAll(data);
  const meeting=open?(data.meeting_items||[]).filter(i=>{
    if(i.meeting_id!==open.id||i.decision||!visibleIds.has(i.content_id))return false;
    if(seeAll)return true;
    const c=cs.find(x=>x.id===i.content_id);
    return !!(c&&me0.id&&(c.topic_owner_id==me0.id||c.maker_owner_id==me0.id||c.review_owner_id==me0.id))}).length
    :0;
  const pubParts=publishBadgeParts(data);
  const me=data.current_user||{};
  const notify=(data.notifications||[]).filter(n=>!n.is_read&&(n.owner_id?me.id&&n.owner_id==me.id:n.owner===me.display_name)).length; // NOTIFY_MINE_V1
  const mineStage=(st,key)=>topics.filter(c=>c.stage===st&&!isHist(c)&&(seeAll||(me.id&&(
    c[key]==me.id||(key==="review_owner_id"&&!c[key]&&defaultReviewId()==me.id))))).length;
  // BADGE_WORKSHOP_V1: 新敲定进加工中心即亮角标（已确定/创作中/待修改，制作负责人是我；管理员看全部开关照旧）
  const workshop=topics.filter(c=>["已确定","创作中","待修改"].includes(c.stage)&&!isHist(c)
    &&(seeAll||(me.id&&c.maker_owner_id==me.id))).length;
  return {notify,topics:0,meeting,workshop,
    review:canReview(data)?mineStage("待审核","review_owner_id"):0,publish:pubParts.pendingPublish+pubParts.overdue.length};
}
function updateNavBadges(src){
  const counts=navCounts(src);
  document.querySelectorAll("[data-nav]").forEach(b=>{
    const k=b.dataset.nav;
    if(!(k in counts))return;
    b.innerHTML=(k==="dash"?"🏠 ":(NAV_DOTS[k]?`<span class="dot" style="background:${NAV_DOTS[k]}"></span>`:""))+(NAV_LABELS[k]||"")+navBadge(counts[k]);
    if(NAV_TITLES[k])b.title=NAV_TITLES[k];});
  try{updateFavicon(counts.notify)}catch(e){}
}
const NAV_DOTS={dash:"#0f2a4a",meeting:"#7c3aed",workshop:"#0891b2",review:"#dc2626",publish:"#ea580c",retro:"#475569",resources:"#ca8a04",tools:"#0d9488",settings:"#64748b"};
function navBtn(v,label,count){return `<button data-nav="${v}" title="${NAV_TITLES[v]||""}" class="nav ${view===v?'on':''}" onclick="go('${v}')">${v==="dash"?"🏠 ":`<span class="dot" style="background:${NAV_DOTS[v]||"#94a3b8"}"></span>`}${label}${navBadge(count||0)}</button>`}
function goReview(id){reviewSel.content_id=id;reviewOpenId=id;accSel={};accNotes={};reviewMeeting="";view="review";detailId=null;render();setTimeout(()=>{const el=document.getElementById("accForm");if(el)el.scrollIntoView({behavior:"smooth",block:"start"})},50)}
// READ_SYNC_V1: 顶部任务小框——只数我负责的任务本身，不因通知已读消失；
// 数据逾期补录后、退回重新提交后、待验收验收后、待发布发布后才消失。无任务不显示。
function taskBar(){
  if(!D||!D.contents)return "";
  const nc=navCounts();const parts=publishBadgeParts();
  const items=[
    ["🔴 数据逾期 "+(parts.overdueAll||[]).length+" 条",(parts.overdueAll||[]).length,"publish"],
    ["🛠 加工待处理 "+nc.workshop+" 条",nc.workshop,"workshop"],
    ["⏳ 待验收 "+nc.review+" 条",nc.review,"review"],
    ["🚀 待发布 "+parts.pendingPublish+" 条",parts.pendingPublish,"publish"],
    ["🗓 选题会待决定 "+nc.meeting+" 条",nc.meeting,"meeting"],
  ].filter(x=>x[1]>0);
  if(!items.length)return "";
  return `<div class="taskbar" id="taskBar"><b>📌 我的任务</b>${items.map(x=>
    `<button onclick="go('${x[2]}')">${x[0]} 👉</button>`).join("")}</div>`;
}
// DETAIL_BACK_V1: 详情页返回上级（记录进入前页面）+ 未保存改动三选提示
let detailFrom={view:"workshop",board:null},detailPending=null;
const DETAIL_FROM_LABELS={dash:"运营总工作台",notify:"通知中心",topics:"选题库",meeting:"选题会",workshop:"加工中心",review:"审核中心",publish:"发布与数据",retro:"深度复盘",tools:"常用工具",resources:"提示词库",settings:"设置与备份"};
function detailFromLabel(){const f=detailFrom||{view:"workshop"};
  return f.view==="board"&&BOARDS[f.board]?BOARDS[f.board][0]:(DETAIL_FROM_LABELS[f.view]||"加工中心")}
function detailDirty(){
  if(view!=="detail"||!D||detailId==null)return false;
  const c=byId(detailId);if(!c||!$("#d_title"))return false;
  const v=id=>{const el=$("#"+id);return el?el.value:null};
  const pairs=[["d_title",c.title||""],["d_pri",c.priority||""],["d_dir",c.direction||""],["d_aud",c.audience||""],
    ["d_shoot",c.shoot_date||""],["d_pub",c.publish_date||""],["d_reason",c.pause_reason||""],
    ["d_benchmark_url",(c.detail||{}).benchmark_url||""],["d_final_url",(c.detail||{}).final_url||""],
    ["d_final_code",(c.detail||{}).final_code||""],["d_is_shot",(c.detail||{}).is_shot||""],
    ["d_actual_shot",(c.detail||{}).actual_shot_date||""]];
  for(const [id,orig] of pairs){const cur=v(id);if(cur!=null&&cur!==orig)return true}
  if(v("d_stage"))return true;
  const bs=benchStats(c),num=x=>x==null?"":String(x);
  const bsp=[["bs_digg",bs.digg],["bs_comment",bs.comment],["bs_share",bs.share],["bs_collect",bs.collect],["bs_published",bs.published||""]];
  for(const [id,orig] of bsp){const cur=v(id);if(cur!=null&&cur!==num(orig))return true}
  for(const [k] of DKEYS){const cur=v("d_"+k);if(cur!=null&&cur!==((c.detail||{})[k]||""))return true}
  const t=$("#d_test");if(t&&t.checked!==!!c.is_test)return true;
  if(pickSel.d_topic!=null&&pickSel.d_topic!==(c.topic_owner_id||defaultTopicId()))return true;
  if(pickSel.d_maker!=null&&pickSel.d_maker!==(c.maker_owner_id||defaultMakerId()))return true;
  if(pickSel.d_review!=null&&pickSel.d_review!==(c.review_owner_id||defaultReviewId()))return true;
  return false}
function doDetailPending(){
  const act=detailPending;detailPending=null;
  const el=document.getElementById("detailExitModal");if(el)el.remove();
  if(!act||act.type==="back"){const f=detailFrom||{view:"workshop"};
    view=f.view||"workshop";if(f.board)board=f.board;detailId=null;fromNotify=false;render();window.scrollTo(0,0)}
  else if(act.type==="go"){view=act.v;if(act.b)board=act.b;detailId=null;render();window.scrollTo(0,0)}
  else if(act.type==="detail"){detailId=act.id;view="detail";render();window.scrollTo(0,0)}}
async function openDetailExit(action){
  if(detailDirty()&&!autoSaveConflict&&!(($("#d_stage")||{}).value)){
    clearTimeout(autoSaveT);
    if(await performSaveDetail(detailId,true)){detailPending=action||{type:"back"};doDetailPending();return}
  }
  if(!detailDirty()){detailPending=action||{type:"back"};doDetailPending();return}
  detailPending=action||{type:"back"};
  const old=document.getElementById("detailExitModal");if(old)old.remove();
  const m=document.createElement("div");m.id="detailExitModal";
  m.style.cssText="position:fixed;inset:0;z-index:60;background:rgba(15,23,42,.45);display:flex;align-items:center;justify-content:center;padding:20px";
  m.innerHTML=`<div style="background:#fff;border-radius:14px;max-width:420px;width:100%;padding:24px;box-shadow:0 12px 40px rgba(0,0,0,.3)">
    <h3 style="margin:0 0 10px">有未保存的修改</h3>
    <p style="color:#475569;line-height:1.7;margin:0 0 18px">这条选题的档案改了还没保存。保存后离开，还是不保存直接离开？</p>
    <div style="display:flex;gap:10px;justify-content:flex-end;flex-wrap:wrap">
      <button onclick="cancelDetailExit()" style="font-size:15px;padding:9px 20px">取消，继续编辑</button>
      <button onclick="discardDetailExit()" style="font-size:15px;padding:9px 20px;color:#b91c1c;border-color:#fecaca">不保存直接离开</button>
      <button class="primary" onclick="saveDetailExit()" style="font-size:15px;padding:9px 20px">保存并离开</button>
    </div></div>`;
  document.body.appendChild(m)}
function cancelDetailExit(){detailPending=null;const el=document.getElementById("detailExitModal");if(el)el.remove()}
function discardDetailExit(){doDetailPending();toast("未保存的修改已丢弃")}
async function saveDetailExit(){const ok=await saveDetail(detailId);if(ok)doDetailPending()}
function backFromDetail(){openDetailExit({type:"back"})}
function go(v,b){if(meetingFull&&view==="meeting"&&v!=="meeting")return openExitConfirm({type:"go",v:v,b:b});
  if(view==="detail"&&v!=="detail"&&detailDirty())return openDetailExit({type:"go",v:v,b:b});
  if(v!=="notify")fromNotify=fromNotify&&view==="detail";view=v;if(b)board=b;detailId=null;render();window.scrollTo(0,0)}
function openDetail(id){if(meetingFull&&view==="meeting")return openExitConfirm({type:"detail",id:id});
  if(view==="detail"&&id!==detailId&&detailDirty())return openDetailExit({type:"detail",id:id});
  if(view!=="detail")detailFrom={view:view,board:view==="board"?board:null};
  detailId=id;view="detail";render();window.scrollTo(0,0);restoreDetailDraft(id)}
function render(){try{updateFavicon(unreadCount())}catch(e){}
  if(view==="detail"&&detailId!=null&&D&&byId(detailId)){autoSaveBase={id:detailId,v:String((byId(detailId).detail||{}).autosave_v||"")};autoSaveConflict=false} // AUTOSAVE_V1
  if(!D)return;
  const nc=navCounts();
  const nav=`<div class="side"><div class="brand"><img class="brand-icon" src="${ICON_IMG}" alt=""><img class="wordmark" src="${WORDMARK_IMG}" alt="TEACHER C"></div><h1>新媒体运营中心</h1><p class="sub">${esc((D.current_user||{}).display_name||"管理员")} · ${esc((D.current_user||{}).role||"管理员")}（${esc((D.current_user||{}).username||"admin")}）</p><nav>
  ${navBtn("dash","运营总工作台")}
  <button id="navNotify" data-nav="notify" title="${NAV_TITLES.notify}" class="nav ${view==='notify'?'on':''}" onclick="go('notify')">🔔 通知中心${navBadge(nc.notify)}</button>
  <div class="nav-group nav-group-content"><div class="nav-group-title">内容</div>
  <button data-nav="topics" title="${NAV_TITLES.topics}" class="nav ${view==='topics'?'on':''}" onclick="go('topics')"><span class="dot" style="background:#7c3aed"></span>选题库${navBadge(nc.topics)}</button>
  ${PLATFORMS.map(k=>`<button class="nav ${view==='board'&&board===k?'on':''}" onclick="go('board','${k}')"><span class="dot" style="background:${BOARDS[k][1]}"></span>${BOARDS[k][0]}</button>`).join("")}
  </div>
  <div class="nav-group nav-group-flow"><div class="nav-group-title">流程</div>
  ${navBtn("meeting","选题会",nc.meeting)}${navBtn("workshop","加工中心",nc.workshop)}${navBtn("review","审核中心",nc.review)}${navBtn("publish","发布与数据",nc.publish)}${navBtn("retro","深度复盘")}
  </div>
  <div class="nav-group nav-group-tools"><div class="nav-group-title">工具</div>
  ${navBtn("tools","常用工具")}${navBtn("resources","提示词库")}${navBtn("settings","设置与备份")}
  </div>
  <button class="nav" onclick="logout()">退出登录</button></nav></div>`;
  let body="";
  if(view==="dash")body=vDash();else if(view==="topics")body=vTopics();else if(view==="board")body=vBoard();else if(view==="detail")body=vDetail();
  else if(view==="meeting")body=vMeeting();else if(view==="workshop")body=vWorkshop();else if(view==="review")body=vReview();else if(view==="publish")body=vPublish();
  else if(view==="notify")body=vNotify();else if(view==="retro")body=vRetro();else if(view==="resources")body=vResources();else if(view==="tools")body=vTools();else if(view==="settings")body=vSettings();
  const openMeet=(D.meetings||[]).some(m=>m.status==="待开");
  if(meetingFull&&!openMeet){meetingFull=false;exitConfirm=false}
  if(view==="meeting"&&meetingFull&&openMeet){
    $("#app").innerHTML=`<div class="meeting-full"><div class="main" style="max-width:1100px;margin:0 auto;width:100%">${taskBar()}${body}</div></div>`;
  }else{
    $("#app").innerHTML=`<div class="layout">${nav}<div class="main">${taskBar()}${body}</div></div>`;
  }
  if(view==="detail")document.querySelectorAll(".sec.open textarea").forEach(ta=>autoGrowSec(ta,true));
}
async function logout(){if(meetingFull&&view==="meeting")return openExitConfirm({type:"logout"});
  await api("/api/logout",{});location.reload()}

// DUAL_OWNER_V1: 负责人按账号，名字 chips 点击快速选择（不重渲染，保住已填表单）
// ADMIN_ROUTING_V1: 管理员负责人与通知设置（仅管理员可见）+ 角标按负责人过滤
let routingSel=null;
const ROUTING_TYPES=["退回修改","待核实","提交审核","重新提交","验收通过","撤销验收","会议敲定","已发布","撤销发布","数据待录入","已录入数据"];
const ROUTING_MODE_OPTS=[["maker","制作负责人"],["review","审核负责人"],["topic","选题人"],
  ["review_admin","审核负责人+管理员"],["topic_maker","选题人+制作负责人"],
  ["metric","数据录入负责人"],["boss","C老师"],["account","指定账号"]];
function routingDefaults(){return (D.config||{}).routing_defaults||{}}
function badgeSeeAll(src){const d=src||D;const me=(d&&d.current_user)||{};
  return me.role==="管理员"&&!!((d.config||{}).admin_see_all_badges)}
function isMetricMine(src){const d=src||D;const me=(d&&d.current_user)||{};
  const mid=((d.config||{}).routing_defaults||{}).metric_owner_id;
  return badgeSeeAll(d)||(me.id&&mid&&me.id==mid)}
function routingPanel(){
  const cfg=D.config.admin_routing;if(!cfg)return "";
  if(!routingSel)routingSel=JSON.parse(JSON.stringify(cfg));
  const d=cfg.defaults||{};
  if(pickSel.routing_topic===undefined)pickSel.routing_topic=d.topic_owner_id||0;
  const topicChips=`<span class="chips">`+
    `<button type="button" class="chip ${!pickSel.routing_topic?"on":""}" onclick="pickOwner('routing_topic',0,this)">当前登录人</button>`+
    accounts().map(a=>`<button type="button" class="chip ${pickSel.routing_topic==a.id?"on":""}" onclick="pickOwner('routing_topic',${a.id},this)">${esc(a.display_name)}</button>`).join("")+`</span>`;
  const rows=ROUTING_TYPES.map((t,i)=>{
    const c=routingSel.notify[t]||{mode:"maker",account_id:null,cc_boss:false};
    return `<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:8px 0;border-top:1px solid rgba(148,163,184,.3)">
    <b style="min-width:92px">${t}</b>
    <span style="color:#64748b">推送给</span>
    <select style="max-width:210px" onchange="routingSel.notify['${t}'].mode=this.value">
    ${ROUTING_MODE_OPTS.map(o=>`<option value="${o[0]}" ${c.mode===o[0]?"selected":""}>${o[1]}</option>`).join("")}</select>
    <span style="color:#64748b">指定账号时选</span>${ownerChips("routing_acct_"+i,c.account_id||null,false)}
    <label style="display:flex;align-items:center;gap:5px;cursor:pointer">
    <input type="checkbox" style="width:auto" ${c.cc_boss?"checked":""}
      onchange="routingSel.notify['${t}'].cc_boss=this.checked">抄送C老师</label></div>`}).join("");
  return `<div class="panel"><h3>负责人与通知设置（管理员）</h3>
  <p style="color:#64748b">什么由谁负责、什么消息推送给谁，在这里统一设置，全员生效。改完点保存，新选题和新通知按新设置走；已有选题的负责人不变。</p>
  <h4>默认负责人</h4>
  <div class="row" style="align-items:flex-start;gap:18px;flex-wrap:wrap">
  <div><label>默认选题人</label>${topicChips}</div>
  <div><label>默认制作负责人</label>${ownerChips("routing_maker",d.maker_owner_id,false,true)}</div>
  <div><label>默认审核负责人</label>${ownerChips("routing_review",d.review_owner_id,false,true)}</div>
  <div><label>数据录入负责人</label>${ownerChips("routing_metric",d.metric_owner_id,false)}</div></div>
  <h4 style="margin-top:16px">通知推送设置</h4>
  <p style="color:#64748b">每类通知推送给谁：可按该选题的负责人角色推，也可指定某个账号；抄送C老师可单独开关。</p>
  ${rows}
  <p style="margin-top:12px"><label style="display:flex;align-items:center;gap:6px;cursor:pointer">
  <input type="checkbox" id="routing_see_all" style="width:auto" ${routingSel.admin_see_all_badges?"checked":""}
    onchange="routingSel.admin_see_all_badges=this.checked">
  管理员查看全部角标（默认关：所有人左侧角标只看自己负责的；开了管理员看全部）</label></p>
  <p style="margin-top:8px"><label style="display:flex;align-items:center;gap:6px;cursor:pointer">
  <input type="checkbox" id="routing_wecom_push" style="width:auto" ${routingSel.wecom_push!==false?"checked":""}
    onchange="routingSel.wecom_push=this.checked">
  企业微信推送（默认开：站内通知同步推到企业微信；成员扫码登录一次后自动绑定接收）</label></p>
  <p><button class="primary" onclick="saveRouting()">保存负责人与通知设置</button></p></div>`;
}
async function saveRouting(){
  const notify={};
  ROUTING_TYPES.forEach((t,i)=>{const c=routingSel.notify[t]||{};
    notify[t]={mode:c.mode,account_id:pickSel["routing_acct_"+i]||null,cc_boss:!!c.cc_boss}});
  await act(()=>api("/api/admin-routing",{
    defaults:{topic_owner_id:pickSel.routing_topic||null,
      maker_owner_id:pickSel.routing_maker||null,
      review_owner_id:pickSel.routing_review||null,
      metric_owner_id:pickSel.routing_metric||null},
    notify,admin_see_all_badges:!!routingSel.admin_see_all_badges,
    wecom_push:routingSel.wecom_push!==false}),
    "负责人与通知设置已保存");
  routingSel=null;
  ["routing_topic","routing_maker","routing_review","routing_metric"].forEach(k=>delete pickSel[k]);
  ROUTING_TYPES.forEach((t,i)=>delete pickSel["routing_acct_"+i]);
  render();
}

let pickSel={};
function accounts(){return (D.owner_accounts||[]).filter(a=>a.display_name)}
function acctNameById(id){const a=accounts().find(x=>x.id==id);return a?a.display_name:""}
function topicOwnerName(c){return acctNameById(c.topic_owner_id)||c.owner||"未指定"}
function makerOwnerName(c){return acctNameById(c.maker_owner_id)||"未指定"}
function reviewOwnerName(c){return acctNameById(c.review_owner_id)||acctNameById(defaultReviewId())||"未指定"}
function dualLine(c){return `选题人:${esc(topicOwnerName(c))} · 制作:${esc(makerOwnerName(c))} · 审核:${esc(reviewOwnerName(c))}`}
function defaultMakerId(){const cfgId=routingDefaults().maker_owner_id;
  if(cfgId&&accounts().some(a=>a.id==cfgId))return cfgId;
  const as=accounts();
  return (as.find(a=>a.role==="编辑")||as.find(a=>!a.display_name.includes("C老师")&&!a.display_name.includes("老板"))||as[0]||{}).id||null}
function defaultTopicId(){const cfgId=routingDefaults().topic_owner_id;
  if(cfgId&&accounts().some(a=>a.id==cfgId))return cfgId;
  const me=D.current_user||{};
  if(me.id&&accounts().some(a=>a.id==me.id))return me.id;
  return (accounts()[0]||{}).id||null}
function defaultReviewId(){const cfgId=routingDefaults().review_owner_id;
  if(cfgId&&accounts().some(a=>a.id==cfgId))return cfgId;
  const as=accounts();
  return (as.find(a=>a.role==="管理员"&&!a.display_name.includes("C老师")&&!a.display_name.includes("老板"))
    ||as.find(a=>a.role==="管理员")||as[0]||{}).id||null}
function ownerChips(key,currentId,force,excludeBoss){
  if(force||pickSel[key]==null)pickSel[key]=currentId||null;
  const cur=pickSel[key];
  const list=accounts().filter(a=>!excludeBoss||!(a.display_name.includes("C老师")||a.display_name.includes("老板")));
  if(!list.length)return `<span style="color:#b91c1c">暂无账号，先到设置里开账号</span>`;
  return `<span class="chips" data-key="${key}">`+list.map(a=>
    `<button type="button" class="chip ${cur==a.id?"on":""}" onclick="pickOwner('${key}',${a.id},this)">${esc(a.display_name)}</button>`).join("")+`</span>`;
}
function pickOwner(key,id,el){pickSel[key]=id;
  el.parentElement.querySelectorAll(".chip").forEach(b=>b.classList.remove("on"));el.classList.add("on");
  if(view==="detail"&&key.startsWith("d_"))scheduleAutoSave()} // AUTOSAVE_V1
function dualPickers(prefix,topicId,makerId,force,reviewId){
  return `<div class="row" style="align-items:flex-start;gap:18px">
  <div><label>选题人</label>${ownerChips(prefix+"_topic",topicId,force)}</div>
  <div><label>制作负责人</label>${ownerChips(prefix+"_maker",makerId,force,true)}</div>
  ${reviewId===null?"":`<div><label>审核负责人</label>${ownerChips(prefix+"_review",reviewId||defaultReviewId(),force,true)}</div>`}</div>`;
}
// ATTENDEES_V1: 选题会参会人 = 现有账号姓名多选 chips（默认全选，点击切换，不重渲染保住表单）
// 存姓名列表文本到隐藏域 #m_att，兼容旧文本与未知旧名字保留
let attendeeSel=null;
function parseAttendees(text){
  const list=accounts(),ids=[],unknown=[];
  String(text||"").split(/[、,，\/;；\s]+/).map(x=>x.trim()).filter(Boolean).forEach(tok=>{
    const a=list.find(x=>x.display_name===tok)
      ||list.find(x=>x.display_name.includes(tok)||tok.includes(x.display_name));
    if(a){if(!ids.includes(a.id))ids.push(a.id)}else if(!unknown.includes(tok))unknown.push(tok)});
  return {ids,unknown};
}
function attendeeText(){
  if(!attendeeSel)return "";
  const names=accounts().filter(a=>attendeeSel.ids.includes(a.id)).map(a=>a.display_name);
  return names.concat(attendeeSel.unknown||[]).join("、");
}
function attendeeChips(key,currentText,defaultAll){
  const list=accounts();
  if(!attendeeSel||attendeeSel.key!==key){
    if(defaultAll)attendeeSel={key,ids:list.map(a=>a.id),unknown:[]};
    else{const p=parseAttendees(currentText);attendeeSel={key,ids:p.ids,unknown:p.unknown}}
  }
  if(!list.length)return `<span style="color:#b91c1c">暂无账号，先到设置里开账号</span><input type="hidden" id="m_att" value="">`;
  return `<span class="chips" id="m_att_chips">`+list.map(a=>
    `<button type="button" class="chip ${attendeeSel.ids.includes(a.id)?"on":""}" onclick="toggleAttendee(${a.id},this)">${esc(a.display_name)}</button>`).join("")
    +`</span><input type="hidden" id="m_att" value="${esc(attendeeText())}">`
    +(attendeeSel.unknown&&attendeeSel.unknown.length
      ?`<div class="meta">旧参会人：${esc(attendeeSel.unknown.join("、"))}（非现有账号，保存时保留）</div>`:"");
}
function toggleAttendee(id,el){
  if(!attendeeSel)return;
  const i=attendeeSel.ids.indexOf(id);
  if(i>=0)attendeeSel.ids.splice(i,1);else attendeeSel.ids.push(id);
  el.classList.toggle("on",i<0);
  const h=$("#m_att");if(h)h.value=attendeeText();
}
function attendeesValue(){const el=$("#m_att");return el?el.value.trim():""}
function isMineNotif(n){const me=D.current_user||{};return n.owner_id?!!(me.id&&n.owner_id==me.id):n.owner===me.display_name} // NOTIFY_MINE_V1
function ownerNames(){return [...new Set((D.owner_names||[]).filter(Boolean))]}
function ownerOptions(current){const names=ownerNames();let h=`<option value="" ${!current?"selected":""}>未指定</option>`;h+=names.map(o=>`<option value="${esc(o)}" ${current===o?"selected":""}>${esc(o)}</option>`).join("");if(current&&!names.includes(current))h+=`<option value="${esc(current)}" selected>${esc(current)}（旧）</option>`;return h}

function updateFavicon(n){try{faviconCount=n;
  const c=document.createElement("canvas");c.width=c.height=64;const x=c.getContext("2d");
  x.fillStyle="#ffffff";x.beginPath();x.roundRect(0,0,64,64,14);x.fill();
  if(FAVICON_IMG.complete&&FAVICON_IMG.naturalWidth){x.drawImage(FAVICON_IMG,2,2,60,60)}
  else{x.fillStyle="#f97316";x.font="bold 40px sans-serif";x.textAlign="center";x.textBaseline="middle";x.fillText("C",32,35)}
  if(n>0){x.fillStyle="#dc2626";x.beginPath();x.arc(48,16,15,0,7);x.fill();
    x.fillStyle="#fff";x.font="bold 20px sans-serif";x.fillText(n>9?"9+":n,48,17)}
  let l=document.querySelector('link[rel="icon"]');
  if(!l){l=document.createElement("link");l.rel="icon";document.head.appendChild(l)}
  l.href=c.toDataURL("image/png");
  document.title=(n>0?"("+n+") ":"")+"C老师｜新媒体内容生产与运营管理系统";
}catch(e){}}
function unreadCount(){return (D.notifications||[]).filter(n=>!n.is_read&&isMineNotif(n)).length}
// ---- 通知音效 + 30秒静默轮询（只更新红点/通知数据，不重渲染正在填的表单）----
let audioCtx=null,knownUnread=null,notifyPollTimer=null,polling=false;
function notifySoundOn(){try{return localStorage.getItem("notifySound")!=="off"}catch(e){return true}}
function unlockAudio(){try{if(!audioCtx)audioCtx=new (window.AudioContext||window.webkitAudioContext)();if(audioCtx.state==="suspended")audioCtx.resume()}catch(e){}}
document.addEventListener("pointerdown",unlockAudio);
document.addEventListener("keydown",unlockAudio);
function beep(freq,delay){const t0=audioCtx.currentTime+delay;const o=audioCtx.createOscillator(),g=audioCtx.createGain();
  o.type="sine";o.frequency.value=freq;g.gain.setValueAtTime(0.0001,t0);
  g.gain.exponentialRampToValueAtTime(0.25,t0+0.02);g.gain.exponentialRampToValueAtTime(0.0001,t0+0.32);
  o.connect(g);g.connect(audioCtx.destination);o.start(t0);o.stop(t0+0.35)}
function playNotifySound(urgent){if(!notifySoundOn())return;unlockAudio();if(!audioCtx)return;
  const notes=urgent?[880,880,1175]:[880,660];notes.forEach((f,i)=>beep(f,i*0.2))}
function checkNewNotifs(data){const me=(data||{}).current_user||{};if(!me.display_name)return;
  const mine=((data||{}).notifications||[]).filter(n=>!n.is_read&&(n.owner_id?me.id&&n.owner_id==me.id:n.owner===me.display_name)); // NOTIFY_MINE_V1
  if(knownUnread===null){knownUnread=new Set(mine.map(n=>n.id));return}
  const fresh=mine.filter(n=>!knownUnread.has(n.id));
  knownUnread=new Set(mine.map(n=>n.id));
  if(fresh.length){playNotifySound(fresh.some(n=>n.type==="退回修改"));
    toast("🔔 "+fresh[0].title+(fresh.length>1?" 等 "+fresh.length+" 条新通知":""))}}
function updateNotifyBadge(){updateNavBadges()}
async function pollNotifications(){if(!D||polling)return;polling=true;
  try{const data=await api("/api/all");D.notifications=data.notifications||[];D.sent_notifications=data.sent_notifications||[];
    ["contents","meetings","meeting_items","metrics","publications","topic_logs"].forEach(k=>{if(data[k])D[k]=data[k]});
    checkNewNotifs(data);updateNavBadges();
    const tb=document.getElementById("taskBar"),html=taskBar();
    if(tb&&html)tb.outerHTML=html;else if(tb&&!html)tb.remove();
    else if(!tb&&html){const m=document.querySelector(".main");if(m)m.insertAdjacentHTML("afterbegin",html)}}
  catch(e){}finally{polling=false}}
function startNotifyPoll(){if(notifyPollTimer)return;notifyPollTimer=setInterval(pollNotifications,30000)}
function notifySoundBtn(){return `<button onclick="toggleNotifySound()">${notifySoundOn()?"🔊":"🔇"} 通知音效：${notifySoundOn()?"开":"关"}</button>`}
function toggleNotifySound(){const on=!notifySoundOn();
  try{localStorage.setItem("notifySound",on?"on":"off")}catch(e){}
  render();if(on){unlockAudio();playNotifySound(false);toast("通知音效已开启")}else toast("通知音效已关闭")}
function linkify(t){return esc(t).replace(/(https?:\/\/[^\s<]+)/g,'<a href="$1" target="_blank" rel="noopener" onclick="event.stopPropagation()">$1</a>')}
const NOTIF_COLORS={"退回修改":"#fee2e2;color:#b91c1c","待核实":"#fef3c7;color:#92400e","验收通过":"#dcfce7;color:#15803d","撤销验收":"#ffedd5;color:#9a3412","会议敲定":"#e0e7ff;color:#3730a3","提交审核":"#dbeafe;color:#1d4ed8","重新提交":"#dbeafe;color:#1d4ed8","已发布":"#dcfce7;color:#15803d","撤销发布":"#ffedd5;color:#9a3412","数据待录入":"#ffedd5;color:#c2410c","已录入数据":"#dcfce7;color:#15803d","@提醒":"#ffedd5;color:#c2410c","@无权限提醒":"#fee2e2;color:#b91c1c"};
let fromNotify=false;
async function openNotif(id,cid,type,metricId,mentionStep){fromNotify=true;try{await api("/api/notifications/read",{id})}catch(e){}
  await load();
  if(mentionStep&&cid&&byId(cid)){gotoMentionStep(cid,mentionStep);return}
  if(type==="数据待录入"&&metricId){const m=(D.metrics||[]).find(x=>x.id==metricId);
    const pub=m&&(D.publications||[]).find(x=>x.id===m.publication_id);
    const c=pub&&byId(pub.content_id);
    const topic=c?(c.board==="topic"?c:(byId(c.parent_id)||c)):null;
    if(topic){goOverdueMetric(topic.id,metricId);return}}
  if(!cid||!byId(cid)){view="notify";render();return}
  if(type==="重新提交"||type==="提交审核")goReview(cid);else openDetail(cid)}
async function readAllNotif(){await act(()=>api("/api/notifications/read",{all:true}),"我的通知已全部标已读")} // NOTIFY_MINE_V1
let notifyTab="mine"; // NOTIFY_SENT_V1: mine=我的通知 sent=我发出的（管理员看全部发出的）
function openSentNotif(cid){if(cid&&byId(cid))openDetail(cid)}
function vNotify(){
  // NOTIFY_MINE_V1: 接收人只能看到自己的通知；NOTIFY_SENT_V1: 发送人/管理员可看已读状态
  const me=D.current_user||{};const isAdmin=me.role==="管理员";
  const list=(D.notifications||[]).filter(n=>isMineNotif(n));
  const sent=D.sent_notifications||[];
  const unread=list.filter(n=>!n.is_read).length;
  const sentUnread=sent.filter(n=>!n.is_read).length;
  const tabs=`<div class="row" style="margin-bottom:10px">
  <button class="${notifyTab==='mine'?'primary':''}" onclick="notifyTab='mine';render()">我的通知${unread?`<span class="badge">${unread}</span>`:""}</button>
  <button class="${notifyTab==='sent'?'primary':''}" onclick="notifyTab='sent';render()">${isAdmin?"全部发出的":"我发出的"}${sentUnread?`<span class="badge">${sentUnread}</span>`:""}</button>
  <span style="flex:1"></span>${notifyTab==='mine'?`<span>未读 ${unread} 条</span>${notifySoundBtn()}<button onclick="readAllNotif()">全部标已读</button>`:`<span>对方未读 ${sentUnread} 条</span>`}</div>`;
  if(notifyTab==="sent"){
    return `<h2>🔔 通知中心</h2>
  <p style="color:#64748b">${isAdmin?"全部发出的通知，可看接收人是否已读及已读时间。":"你发出的通知，可看对方是否已读及已读时间。"}</p>
  <div class="panel">${tabs}
  ${sent.length?sent.map(n=>`<div class="notif ${n.is_read?"":"unread"}" onclick="openSentNotif(${n.content_id||"null"})">
    <span class="tag" style="background:${NOTIF_COLORS[n.type]||"#eef2ff;color:#3730a3"}">${esc(n.type)}</span>
    <b>${esc(n.title)}</b> ${n.is_read?'<span class="tag" style="background:#dcfce7;color:#15803d">✓ 已读</span>':'<span class="badge">对方未读</span>'}
    <div class="meta" style="color:#64748b;font-size:13px">接收人 ${esc(n.owner||"未指定")} · 发送人 ${esc(n.sender_name||"系统")} · ${esc(n.created_at||"")}${n.is_read?` · 已读于 ${esc(n.read_at||"（时间未记录）")}`:""}</div>
    </div>`).join("")
    :"<p>暂无发出的通知。你退回、提交审核、敲定选题等动作发出的通知会出现在这里，可看对方已读状态。</p>"}
  </div>`;
  }
  return `<h2>🔔 通知中心</h2>
  <p style="color:#64748b">只显示你自己的通知。验收退回/待核实/通过、撤销验收、选题会敲定会自动通知负责人。正式版将同步推送到企业微信。</p>
  <div class="panel">${tabs}
  ${list.length?list.map(n=>`<div class="notif ${n.is_read?"":"unread"}" onclick="openNotif(${n.id},${n.content_id||"null"},'${esc(n.type||"")}',${n.metric_id||"null"},'${esc(n.mention_step||"")}')">
    <span class="tag" style="background:${NOTIF_COLORS[n.type]||"#eef2ff;color:#3730a3"}">${esc(n.type)}</span>
    <b>${esc(n.title)}</b> ${n.is_read?"":'<span class="badge">未读</span>'}
    <div class="meta" style="color:#64748b;font-size:13px">${n.sender_name?`发送人 ${esc(n.sender_name)} · `:""}${esc(n.created_at||"")}${n.content_id?((n.type==="重新提交"||n.type==="提交审核")?" · 点击去验收 👉":n.type==="数据待录入"?" · 点击去补录 👉":n.mention_step?" · 点击直达被@流程 👉":" · 点击查看选题"):""}</div>
    ${n.body?`<div class="nbody">${linkify(n.body)}</div>`:""}</div>`).join("")
    :"<p>暂无你的通知。验收打回、待核实、通过或选题会敲定后，给你的通知会出现在这里。</p>"}
  </div>`;
}

function bossView(topics,cs,weekStart,weekEnd){
  // WEEK_WED_V1: weekStart/weekEnd 为本周周三~下周二；所选周 = 本周 + bossWeekOffset 周（下拉最近12周）
  const _dates=[...topics.map(c=>c.created_at),...D.publications.map(p=>p.actual_date),...(D.reviews||[]).map(r=>r.created_at),...(D.meetings||[]).map(m=>m.meet_date)].filter(Boolean).map(d=>d.slice(0,10)).sort();
  const _firstWeek=_dates.length?weekStartWed(_dates[0]):weekStart;
  const _maxBack=Math.max(0,Math.round((new Date(weekStart)-new Date(_firstWeek))/604800000));
  bossWeekOffset=Math.max(-_maxBack,Math.min(0,bossWeekOffset||0));
  const selMon=addDays(weekStart,bossWeekOffset*7),selSun=addDays(selMon,6);
  const wkLabel=bossWeekOffset===0?"本周":"该周";
  const inWeek=d=>d&&d.slice(0,10)>=selMon&&d.slice(0,10)<=selSun;
  const weekPubs=D.publications.filter(p=>p.status==="已发布"&&inWeek(p.actual_date));
  const weekOpts=Array.from({length:_maxBack+1},(_,i)=>{const m=addDays(weekStart,-7*i),su=addDays(m,6);
    return `<option value="${-i}" ${bossWeekOffset===-i?"selected":""}>${m} ~ ${su}${i===0?"（本周）":i===1?"（上周）":""}</option>`}).join("");
  const weekBar=`<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:6px 0 10px">
    <button ${bossWeekOffset<=-_maxBack?"disabled":""} onclick="bossWeekOffset=Math.max(-${_maxBack},bossWeekOffset-1);render()">◀ 上一周</button>
    <select style="max-width:300px" onchange="bossWeekOffset=parseInt(this.value);render()">${weekOpts}</select>
    <button ${bossWeekOffset>=0?"disabled":""} onclick="bossWeekOffset=Math.min(0,bossWeekOffset+1);render()">下一周 ▶</button>
    ${bossWeekOffset<0?`<button onclick="bossWeekOffset=0;render()">回到本周</button>`:""}
    <span style="color:#64748b;font-size:13px">查看周：${selMon}（周三）~ ${selSun}（下周二），统计周周三起</span></div>`;
  const latestData=pid=>{const ms=D.metrics.filter(m=>m.publication_id===pid&&m.recorded_at).sort((a,b)=>b.id-a.id);
    return ms.length?(ms[0].data||{}):{}};
  const platRows=PLATFORMS.map(b=>{
    const pubs=D.publications.filter(p=>p.status==="已发布"&&inWeek(p.actual_date)&&byId(p.content_id)&&byId(p.content_id).board===b);
    let plays=0,likes=0,has=false;
    pubs.forEach(p=>{const d=latestData(p.id);
      if(d.plays!=null||d.reads!=null){plays+=(d.plays??d.reads??0);has=true}
      if(d.likes!=null){likes+=d.likes;has=true}});
    return `<tr style="cursor:pointer" onclick="go('board','${b}')"><td><span class="dot" style="background:${BOARDS[b][1]}"></span>${BOARDS[b][0]} 👉</td>
      <td>${wkLabel}已发布 ${pubs.length} 条</td><td>${b==="wechat"?"阅读":"播放"} ${has?fmtN(plays):"—"}</td><td>点赞 ${has?fmtN(likes):"—"}</td></tr>`;
  }).join("");
  // DATA_BOARD_V1: 本周总播放/阅读、总点赞、最佳播放、24h最佳播放（按已填写发布数据，最新记录）
  const playOf=d=>d.plays??d.reads??null;
  let totPlays=0,totLikes=0,hasPlays=false,hasLikes=false,bestWeek=null,best24=null;
  weekPubs.forEach(p=>{const c=byId(p.content_id);if(!c)return;const d=latestData(p.id);const pv=playOf(d);
    if(pv!=null){totPlays+=+pv||0;hasPlays=true;if(!bestWeek||+pv>bestWeek.v)bestWeek={v:+pv,code:c.code,id:c.id,board:c.board,title:c.title}}
    if(d.likes!=null){totLikes+=+d.likes||0;hasLikes=true}
    const m24=D.metrics.filter(m=>m.publication_id===p.id&&m.kind==="24小时"&&m.recorded_at).sort((a,b)=>b.id-a.id)[0];
    const v24=m24?playOf(m24.data||{}):null;
    if(v24!=null&&(!best24||+v24>best24.v))best24={v:+v24,code:c.code,id:c.id,board:c.board,title:c.title}});
  const bestCard=(best,label)=>best?`<div class="card" onclick="openDetail(${best.id})" title="${esc(best.title||"")}"><b>${esc(best.code)}</b><span>${label} · ${best.board==="wechat"?"阅读":"播放"} ${fmtN(best.v)} 👉</span></div>`:`<div class="card"><b>—</b><span>${label}</span></div>`;
  const people=accounts().filter(a=>a.role!=="只读"&&!a.display_name.includes("C老师")&&!a.display_name.includes("老板"));
  const showPeople=people.length?people:accounts().filter(a=>a.role!=="只读");
  const isImported=c=>!!((c.detail||{}).imported_feishu)||isHist(c); // STATS_V2 飞书导入不算手动补充
  const personRows=showPeople.map(a=>{
    const makerBacklog=topics.filter(c=>["已确定","创作中","待修改"].includes(c.stage)&&!isHist(c)&&c.maker_owner_id==a.id).length;
    const reviewBacklog=topics.filter(c=>c.stage==="待审核"&&!isHist(c)&&c.review_owner_id==a.id).length;
    const added=topics.filter(c=>c.topic_owner_id==a.id&&!isImported(c)&&inWeek(c.created_at)).length;
    const decons=topics.filter(c=>(c.detail||{}).deconstruct_by_id==a.id&&inWeek((c.detail||{}).deconstruct_at)).length;
    const scripts=topics.filter(c=>(c.detail||{}).script_by_id==a.id&&inWeek((c.detail||{}).script_at)).length;
    const reviewIds=new Set(D.reviews.filter(r=>(r.reviewer_id?r.reviewer_id==a.id:r.reviewer===a.display_name)&&["通过可发布","退回修改","待核实暂停发布"].includes(r.conclusion)&&inWeek(r.created_at)).map(r=>r.content_id));
    const shots=topics.filter(c=>(c.detail||{}).is_shot&&(((c.detail||{}).shot_by_id&&(c.detail||{}).shot_by_id==a.id)||(!(c.detail||{}).shot_by_id&&c.maker_owner_id==a.id))&&inWeek((c.detail||{}).actual_shot_date)).length;
    const finals=topics.filter(c=>(c.detail||{}).final_by_id==a.id&&inWeek((c.detail||{}).final_at)).length;
    const lastCell=["管理员","验收"].includes(a.role)?`${wkLabel}验收 ${reviewIds.size} 条`:`${wkLabel}拍摄 ${shots} · 成片 ${finals}`;
    return `<tr><td><b>${esc(a.display_name)}</b></td><td>制作积压 ${makerBacklog} 条</td><td>待我验收 ${reviewBacklog} 条</td>
      <td>${wkLabel}补充选题 ${added}</td><td>${wkLabel}拆解 ${decons} · 仿写 ${scripts}</td><td>${lastCell}</td></tr>`;
  }).join("");
  return `<div class="panel" style="border:2px solid #f97316"><h3>📊 已发布数据视图 <span style="font-size:14px;color:#64748b">（${selMon} ~ ${selSun}）</span></h3>
  ${weekBar}
  <div class="cards">
    <div class="card" onclick="go('publish')"><b>${weekPubs.length}</b><span>${wkLabel}发布（四平台合计）👉</span></div>
    <div class="card" onclick="go('review')"><b>${topics.filter(c=>c.stage==="待审核").length}</b><span>当前待验收选题 👉</span></div>
    <div class="card" onclick="go('workshop')"><b>${topics.filter(c=>c.stage==="待修改").length}</b><span>当前退回修改中 👉</span></div>
    <div class="card" onclick="go('topics')"><b>${topics.filter(c=>!((c.detail||{}).imported_feishu)&&!isHist(c)&&inWeek(c.created_at)).length}</b><span>${wkLabel}新增选题（手动）👉</span></div>
  </div>
  <div class="cards">
    <div class="card" onclick="go('publish')"><b>${hasPlays?fmtN(totPlays):"—"}</b><span>${wkLabel}总播放/阅读 👉</span></div>
    <div class="card" onclick="go('publish')"><b>${hasLikes?fmtN(totLikes):"—"}</b><span>${wkLabel}总点赞数 👉</span></div>
    ${bestCard(bestWeek,wkLabel+"最佳播放")}
    ${bestCard(best24,wkLabel+"24h最佳播放")}
  </div>
  <table>${platRows}</table>
  <table style="margin-top:8px"><tr><th>负责人（账号）</th><th>制作积压</th><th>待我验收</th><th>补充选题（${wkLabel}）</th><th>拆解/仿写（${wkLabel}）</th><th>验收 / 拍摄·成片（${wkLabel}）</th></tr>${personRows||'<tr><td colspan="6">暂无账号</td></tr>'}</table>
  <p style="color:#64748b;font-size:13px">分工：选题与审核、视频制作剪辑分别由对应负责人承担；共同补充选题库与拆解仿写。退回通知制作负责人，重新提交优先通知审核负责人。统计周为周三至下周二（周三选题会起）；补充/新增只算手动新增（不含飞书导入批次），拆解/仿写按实际保存人，验收按账号统计并按选题去重，编辑岗显示拍摄/成片；制作积压与待我验收为当前状态。</p></div>`;
}
function vDash(){
  const all=contents(),t=today();
  const cs=all.filter(c=>c.board!=="topic");  // 待办/制作以平台内容为主
  const topics=all.filter(c=>c.board==="topic");
  const monday=weekStartWed(t),sunday=addDays(monday,6); // WEEK_WED_V1 周三~下周二
  const metrics=D.metrics.filter(m=>{const p=D.publications.find(x=>x.id===m.publication_id);const c=p&&byId(p.content_id);const tp=c&&c.board==="topic"?c:(c&&byId(c.parent_id));return c&&(includeTest||!c.is_test)&&!isHist(tp)});
  const dueMetrics=isMetricMine()?metrics.filter(m=>!m.recorded_at&&!m.ignored&&!m.paused&&m.due_date<=t):[];
  const overdue=dueMetrics.filter(m=>m.due_date<t);
  const stats=[
    ["今日待办",cs.filter(c=>(c.shoot_date===t||c.publish_date===t||["待审核","待修改"].includes(c.stage))&&!["已完成","已淘汰"].includes(c.stage)).length,"dash"],
    ["当前已确定选题",topics.filter(c=>c.stage==="已确定"&&!isHist(c)).length+cs.filter(c=>c.board==="douyin"&&!c.parent_id&&["已确定","创作中"].includes(c.stage)).length,"topics"],
    ["制作中",cs.filter(c=>["创作中","待拍摄/制作"].includes(c.stage)).length,"board"],
    ["待验收选题",topics.filter(c=>c.stage==="待审核").length,"review"],
    ["待发布",cs.filter(c=>c.stage==="待发布").length,"publish"],
    [(bossWeekOffset===0?"本周":"该周")+"已发布（周三起）",D.publications.filter(p=>p.status==="已发布"&&p.actual_date>=addDays(monday,bossWeekOffset*7)&&p.actual_date<=addDays(monday,bossWeekOffset*7+6)).length,"publish"],
    ["待记录数据",dueMetrics.length,"publish",overdue.length?`含逾期 ${overdue.length}`:""],
    ["待复盘",cs.filter(c=>c.stage==="待复盘").length,"retro"],
  ];
  const reserve=cs.filter(c=>c.board==="wechat"&&["待发布","已确定","创作中","待审核"].includes(c.stage)&&c.publish_date&&c.publish_date>=t&&c.publish_date<addDays(t,7)).length;
  const topicOf=c=>{const par=c.parent_id?all.find(x=>x.id===c.parent_id):null;return par&&par.board==="topic"?par:c};
  const dedupTopics=list=>{const m=new Map();list.forEach(c=>{const tp=topicOf(c);if(!m.has(tp.id))m.set(tp.id,tp)});return [...m.values()].sort((a,b)=>a.code.localeCompare(b.code,undefined,{numeric:true}))};
  // CAL_DOTS_V1: 发布日历四平台圆点，只显示已发布彩色点，未发布不显示灰点
  const calPlatPublished=(tp,b)=>{const ch=tp.board===b?tp:D.contents.find(c=>c.parent_id===tp.id&&c.board===b);return !!ch&&(["已发布","待复盘","已完成"].includes(ch.stage)||(D.publications||[]).some(x=>x.content_id===ch.id&&x.status==="已发布"))};
  const calDots=tp=>PLATFORMS.filter(b=>calPlatPublished(tp,b)).map(b=>`<span title="${BOARDS[b][0]}已发布" style="display:inline-block;width:11px;height:11px;border-radius:50%;background:${BOARDS[b][1]};margin-left:5px;vertical-align:middle"></span>`).join("");
  // ACTUAL_TIME_V1: 日历优先实际拍摄/发布时间，无实际才显示计划，并标注实际/计划
  const calTopics=dedupTopics(cs);
  const effShoot=tp=>{const a=(tp.detail||{}).actual_shot_date;return a?{d:a.slice(0,10),actual:true}:{d:tp.shoot_date||"",actual:false}};
  const effPub=tp=>{const ds=(D.publications||[]).filter(p=>p.status==="已发布"&&p.actual_date&&D.contents.some(c=>c.id===p.content_id&&c.parent_id===tp.id)).map(p=>p.actual_date.slice(0,10)).sort();
    const a=ds[0]||(((tp.detail||{}).actual_publish_time||"").slice(0,10));return a?{d:a,actual:true}:{d:tp.publish_date||"",actual:false}};
  const calTag=e=>e.actual?'<span class="tag" style="background:#dcfce7;color:#15803d">实际</span>':'<span class="tag" style="background:#f1f5f9;color:#64748b">计划</span>';
  const cal=[];for(let i=0;i<7;i++){const d=addDays(t,i);
    cal.push(`<tr><td>${d}</td><td>${calTopics.filter(c=>effShoot(c).d===d).map(c=>`🎬 <a onclick="openDetail(${c.id})">${esc(c.code)} ${esc(c.title)}</a> ${calTag(effShoot(c))}`).join("<br>")||"—"}</td>
    <td>${calTopics.filter(c=>effPub(c).d===d).map(c=>`<a onclick="openDetail(${c.id})">${esc(c.code)} ${esc(c.title)}</a>${calDots(c)} ${calTag(effPub(c))}`).join("<br>")||"—"}</td></tr>`)}
  const syncParents=[...topics.filter(c=>!["待讨论","已淘汰"].includes(c.stage)&&!isHist(c)),
    ...cs.filter(c=>c.board==="douyin"&&!c.parent_id&&!["待讨论","已淘汰"].includes(c.stage)&&!isHist(c))].slice(0,8); // HIST_FEISHU_SYNC: 飞书历史已选不显示在四平台分发进度
  const syncRows=syncParents.map(p=>`<tr><td><a onclick="openDetail(${p.id})">${esc(p.code)} ${esc(p.title)}</a><br><span class="tag">${p.board==="topic"?"选题":p.stage}</span></td>
    ${PLATFORMS.map(b=>{
      const ch=p.board==="douyin"&&b==="douyin"?p:D.contents.find(c=>c.parent_id===p.id&&c.board===b);
      return `<td>${ch?`<a onclick="openDetail(${ch.id})">${esc(ch.code)}</a><br><span class="tag">${ch.stage}</span>`:'<span style="color:#94a3b8">未加入</span>'}</td>`}).join("")}</tr>`).join("");
  const todos=cs.filter(c=>["待审核","待修改"].includes(c.stage)||(((c.shoot_date&&c.shoot_date<=addDays(t,1))||(c.publish_date&&c.publish_date<=addDays(t,1)))&&!["已完成","已淘汰","已发布"].includes(c.stage)));
  // TODO_DOTS_V1: 待办队列一行一个选题，左侧L编号，右侧四平台发布圆点（未发布灰色）
  const todoMap=new Map();todos.forEach(c=>{const tp=topicOf(c);if(!isHist(tp)&&!todoMap.has(tp.id))todoMap.set(tp.id,tp)});
  const todoTopics=[...todoMap.values()].sort((a,b)=>a.code.localeCompare(b.code,undefined,{numeric:true}));
  const platPublished=(tp,b)=>{const ch=tp.board===b?tp:D.contents.find(c=>c.parent_id===tp.id&&c.board===b);return !!ch&&(["已发布","待复盘","已完成"].includes(ch.stage)||(D.publications||[]).some(x=>x.content_id===ch.id&&x.status==="已发布"))};
  const todoRows=todoTopics.map(tp=>{const dots=PLATFORMS.map(b=>{const pub=platPublished(tp,b);return `<span title="${BOARDS[b][0]}${pub?"已发布":"未发布"}" style="display:inline-block;width:12px;height:12px;border-radius:50%;background:${pub?BOARDS[b][1]:"#cbd5e1"}"></span>`}).join("");
    return `<div onclick="openDetail(${tp.id})" style="display:flex;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid #eef2f7;cursor:pointer;flex-wrap:wrap"><b style="min-width:56px">${esc(tp.code)}</b><span style="flex:1;min-width:160px"><a>${esc(tp.title)}</a> <span class="tag">${tp.stage}</span><br><span style="color:#64748b;font-size:13px">负责人 ${esc(tp.owner||"—")} · 拍摄 ${(tp.detail||{}).actual_shot_date?tp.detail.actual_shot_date+"（实际）":(tp.shoot_date?tp.shoot_date+"（计划）":"—")} · 发布 ${((tp.detail||{}).actual_publish_time?tp.detail.actual_publish_time.slice(0,10)+"（实际）":(tp.publish_date?tp.publish_date+"（计划）":"—"))}</span></span><span style="display:inline-flex;gap:6px;margin-left:auto" aria-label="四平台发布状态">${dots}</span></div>`}).join("");
  const unreadNotifs=(D.notifications||[]).filter(n=>!n.is_read&&isMineNotif(n));
  return `<h2 style="margin:4px 0 14px">运营总工作台</h2>
  ${unreadNotifs.length?`<div class="warn" style="border-color:#93c5fd;background:#eff6ff;cursor:pointer" onclick="go('notify')">🔔 <b>${unreadNotifs.length} 条未读通知</b>：${esc(unreadNotifs[0].title)}${unreadNotifs.length>1?" 等":""}（点击查看通知中心）</div>`:""}
  ${bossView(topics,cs,monday,sunday)}
  <div class="cards">${stats.map(s=>`<div class="card ${s[0]==='待记录数据'&&overdue.length?'red':''}" onclick="go('${s[2]}')"><b>${s[1]}</b><span>${s[0]}${s[3]?"（"+s[3]+"）":""}</span></div>`).join("")}</div>
  <div class="panel"><h3>未来7天拍摄 / 发布日历</h3><p style="color:#64748b;font-size:13px;margin:4px 0 6px">发布圆点：<span style="color:#2563eb">●</span>抖音 <span style="color:#ea580c">●</span>视频号 <span style="color:#dc2626">●</span>小红书 <span style="color:#16a34a">●</span>公众号，只显示已发布；有实际拍摄/发布时间显示实际，无则显示计划</p><table><tr><th>日期</th><th>拍摄</th><th>发布</th><th>操作</th></tr>${cal.join("")}</table></div>
  <div class="panel"><h3>待办队列</h3><p style="color:#64748b;font-size:13px;margin:4px 0 6px">右侧圆点：<span style="color:#2563eb">●</span>抖音 <span style="color:#ea580c">●</span>视频号 <span style="color:#dc2626">●</span>小红书 <span style="color:#16a34a">●</span>公众号，已发布亮色、未发布灰色</p>${todoTopics.length?todoRows:"<p>暂无待办</p>"}
  ${overdue.length?`<p style="color:#b91c1c">数据记录逾期 ${overdue.length} 条，请到「发布与数据」补录。</p>`:""}</div>
  <div class="panel"><h3>四平台分发进度（按选题）</h3><table><tr><th>选题</th><th>抖音</th><th>视频号</th><th>小红书</th><th>公众号</th></tr>${syncRows||'<tr><td colspan="4">暂无</td></tr>'}</table></div>`;
}
function distributedBoards(topicId){return PLATFORMS.filter(b=>D.contents.some(c=>c.parent_id===topicId&&c.board===b))}
function vTopics(){
  let cs=contents().filter(c=>c.board==="topic");
  if(topicFilter.q)cs=cs.filter(c=>(c.title+c.code).includes(topicFilter.q));
  if(topicFilter.stage)cs=cs.filter(c=>c.stage===topicFilter.stage);
  cs.sort((a,b)=>a.code.localeCompare(b.code,undefined,{numeric:true}));
  const allT=contents().filter(c=>c.board==="topic");
  const cnt=st=>allT.filter(c=>c.stage===st).length;
  const shot=allT.filter(c=>["待发布","已发布","待复盘","已完成"].includes(c.stage)).length;
  const toShoot=allT.filter(c=>["已确定","创作中","待审核","待修改","待拍摄/制作"].includes(c.stage)).length;
  return `<h2><span class="dot" style="background:#7c3aed"></span>选题库</h2>
  <p style="color:#64748b">所有选题的源头：先在这里建选题、放对标链接，开选题会敲定后分发到抖音/视频号/小红书/公众号。</p>
  <!-- TOPIC_STATS --><div class="panel" style="padding:10px 14px;display:flex;gap:18px;flex-wrap:wrap;font-size:14px">
    <span>总选题 <b>${allT.length}</b></span>
    <span>待讨论 <b>${cnt("待讨论")}</b></span>
    <span>待拍摄/制作中 <b>${toShoot}</b></span>
    <span>已拍摄 <b>${shot}</b></span>
    <span>已发布 <b>${cnt("已发布")}</b></span>
    <span>暂缓/淘汰 <b>${cnt("暂缓")+cnt("已淘汰")}</b></span>
  </div>
<div class="panel" style="border:2px solid #7c3aed"><h3>📱 手机快速加选题</h3>
  <p style="color:#64748b">刷到对标视频，点分享复制口令，整段粘贴到下面，一键入库并自动抓数据。标题不用填，自动用视频文案。</p>
  <textarea id="q_text" style="min-height:70px" placeholder="粘贴抖音分享口令 / 视频链接"></textarea>
  <div class="row"><select id="q_type" style="max-width:150px">${["L","R","Z","H","G"].map(t=>`<option value="${t}">${t} ${{L:"流量",R:"人设",Z:"专业",H:"获客",G:"公转私"}[t]}</option>`).join("")}</select>
  <select id="q_pri" style="max-width:110px"><option>P0</option><option selected>P1</option><option>P2</option><option>P3</option></select>
  <button class="primary quick-add-btn" style="font-size:16px;padding:10px 24px;flex:1" onclick="quickAdd()">一键加选题</button></div>
  ${dualPickers("q",defaultTopicId(),defaultMakerId(),false,null)}</div>
    <div class="panel"><h3>新增选题（手动填）</h3>
  <div class="grid3"><div><label>标题</label><input id="n_title" placeholder="输入标题"></div>
  <div><label>类型</label><select id="n_type">${["L","R","Z","H","G"].map(t=>`<option value="${t}">${t} ${{L:"流量",R:"人设",Z:"专业",H:"获客",G:"公转私"}[t]}</option>`).join("")}</select></div>
  <div><label>优先级</label><select id="n_pri"><option>P0</option><option selected>P1</option><option>P2</option><option>P3</option></select></div>
  <div><label>内容方向</label><input id="n_dir"></div><div><label>目标受众</label><input id="n_aud"></div>
  <div style="grid-column:1/-1">${dualPickers("n",defaultTopicId(),defaultMakerId(),false,null)}</div>
  <div style="grid-column:1/-1"><label>对标视频链接</label><input id="n_bench" placeholder="粘贴对标视频链接（抖音分享口令也可以，系统会自动提取链接）"></div></div>
  <p><button class="primary" onclick="addTopic()">新增选题（自动编号）</button></p></div>
  <div class="panel"><div class="row">
    <input style="max-width:220px" placeholder="搜索标题/编号" value="${esc(topicFilter.q)}" oninput="topicFilter.q=this.value;render()">
    <select style="max-width:160px" onchange="topicFilter.stage=this.value;render()"><option value="">全部状态</option>${["待讨论","已确定","暂缓","已淘汰"].map(s=>`<option ${topicFilter.stage===s?"selected":""}>${s}</option>`).join("")}</select>
    <span style="color:#64748b">共 ${cs.length} 条</span></div>
  ${cs.map(c=>{const bench=(c.detail||{}).benchmark_url;const dist=distributedBoards(c.id);
    return `<div class="mrow" style="${["已发布","待复盘","已完成"].includes(c.stage)?"border:2px solid #22c55e;background:linear-gradient(135deg,rgba(220,252,231,.95),rgba(240,253,244,.9));box-shadow:0 4px 16px rgba(34,197,94,.18)":""}">
    <div><b>${esc(c.code)}</b><br><span class="tag">${c.priority}</span></div>
    <div><span class="ttl"><a onclick="openDetail(${c.id})">${esc(c.title)}</a></span> ${c.is_test?'<span class="tag test">测试</span>':""}
    ${bench?`<a class="bench" href="javascript:void(0)" onclick="openBenchVideo(${c.id},'${esc(bench)}')">▶ 对标视频</a> <button style="padding:2px 8px;font-size:13px" onclick="fetchBench(${c.id})">抓数据</button>`:'<span style="color:#b91c1c;font-size:13px">无对标链接</span>'}
    ${benchLine(c)?`<div class="meta">${benchLine(c)}</div>`:""}
    <div class="meta">${esc(c.type)} · ${dualLine(c)} · ${esc(c.direction||"")} ${esc(c.audience||"")}</div></div>
    <div style="text-align:right"><span class="tag">${c.stage}</span>
    <div class="meta">${dist.length?dist.map(b=>`<span class="dot" style="background:${BOARDS[b][1]}"></span>${BOARDS[b][0]}`).join(" "):"未分发"}</div>
    <button class="primary" style="margin-top:4px" onclick="openDetail(${c.id})">进入工作台 →</button>
    <button style="padding:2px 8px;color:#b91c1c;margin-top:4px" onclick="delContent(${c.id},'${esc(c.code)} ${esc(c.title)}',true)">删除</button></div>
    </div>`}).join("")||"<p>暂无选题，先在上方新增。</p>"}
  </div>
  <div class="panel" style="padding:10px 14px"><h3 style="margin:0 0 6px;font-size:15px">🕘 最近记录</h3><div style="max-height:120px;overflow-y:auto;font-size:13px" id="topicLogBox">
  ${(D.topic_logs||[]).length?(D.topic_logs||[]).slice(0,30).map(l=>`<p style="margin:6px 0"><span style="color:#64748b">${esc(l.created_at||"")}</span> <b>${esc(l.actor_name||"未指定")}</b> ${esc(l.action||"")} <b>${esc(l.code||"")}</b> ${esc(l.title||"")}${l.note?`<span style="color:#64748b">（${esc(l.note)}）</span>`:""}</p>`).join(""):"<p>暂无记录</p>"}
  </div></div>`;
}
async function quickAdd(){
  const text=$("#q_text").value.trim();
  if(!text)return toast("先粘贴分享口令或链接",true);
  const url=(text.match(/https?:\/\/[^\s，。；、）】]+/)||[])[0]||"";
  let title=text.replace(url,"").replace(/复制此链接.*$/,"").replace(/^\d+\.\d+\s*/,"").trim();
  title=title.replace(/^复制打开抖音，看看]*】/,"").replace(/[#@][^\s#@]+/g,"").replace(/\s*[A-Za-z0-9]{2,}:[\/].*$/,"").trim().slice(0,60);
  await act(async()=>{
    const c=await api("/api/contents",{board:"topic",type:$("#q_type").value,title:title||"待命名选题",
      priority:$("#q_pri").value,topic_owner_id:pickSel.q_topic,maker_owner_id:pickSel.q_maker,review_owner_id:pickSel.q_review,stage:"待讨论",detail:{benchmark_url:url||text}});
    let msg="已加选题 "+c.code;
    if(url){try{const r=await api("/api/benchmark/fetch",{content_id:c.id});
      msg+="，对标点赞"+fmtN(r.stats.digg);
      if((!title||title==="待命名选题")&&r.stats.desc){
        await api("/api/contents",{id:c.id,title:r.stats.desc.replace(/[#@][^\s#@]+/g,"").trim().slice(0,60)||c.title,
          topic_owner_id:pickSel.q_topic,maker_owner_id:pickSel.q_maker,review_owner_id:pickSel.q_review,priority:$("#q_pri").value,detail:{benchmark_url:url,benchmark_stats:JSON.stringify(r.stats)}});
      }}catch(e){msg+="（数据没抓到，可稍后在列表点抓数据）"}}
    toast(msg);
  },null);
}
async function addTopic(){
  await act(async()=>{const c=await api("/api/contents",{board:"topic",type:$("#n_type").value,title:$("#n_title").value,
    priority:$("#n_pri").value,topic_owner_id:pickSel.n_topic,maker_owner_id:pickSel.n_maker,review_owner_id:pickSel.n_review,direction:$("#n_dir").value,audience:$("#n_aud").value,stage:"待讨论",detail:{benchmark_url:$("#n_bench").value}});
    toast("已新增选题 "+c.code)},null);
}
let boardFilter={status:"已发布",meeting:"",q:"",sort:"date"};
function vBoard(){
  const isWx=board==="wechat",playKey=isWx?"reads":"plays",playLabel=isWx?"阅读":"播放";
  const pubOf=cid=>D.publications.filter(p=>p.content_id===cid&&p.status!=="已撤回").sort((a,b)=>b.id-a.id)[0];
  const latestData=pid=>{const ms=D.metrics.filter(m=>m.publication_id===pid&&m.recorded_at).sort((a,b)=>b.id-a.id);
    return ms.length?(ms[0].data||{}):{}};
  const all=contents().filter(c=>c.board===board).map(c=>{
    const pub=pubOf(c.id),d=pub?latestData(pub.id):{};
    const published=(pub&&pub.status==="已发布")||["已发布","待复盘","已完成"].includes(c.stage);
    return {c,pub,d,published,date:(pub&&pub.actual_date)||c.publish_date||"",
      plays:d[playKey]??d.plays??d.reads??null,likes:d.likes??null}});
  const pubList=all.filter(x=>x.published);
  const monday=weekStartWed(today()),sunday=addDays(monday,6); // WEEK_WED_V1 周三~下周二
  const weekCount=pubList.filter(x=>x.date>=monday&&x.date<=sunday).length;
  const withPlays=pubList.filter(x=>x.plays!=null);
  const sumPlays=withPlays.reduce((s,x)=>s+(+x.plays||0),0);
  const sumLikes=pubList.reduce((s,x)=>s+(+x.likes||0),0);
  const avgPlays=withPlays.length?Math.round(sumPlays/withPlays.length):null;
  // 选题会归属（按来源选题）
  const meetById={};D.meetings.forEach(m=>meetById[m.id]=m);
  const knockedByMeeting={},topicMeeting={};
  D.meeting_items.filter(i=>i.decision==="敲定拍摄").forEach(i=>{
    (knockedByMeeting[i.meeting_id]=knockedByMeeting[i.meeting_id]||new Set()).add(i.content_id);
    const m=meetById[i.meeting_id];
    if(m&&(!topicMeeting[i.content_id]||(m.meet_date||"")>=(topicMeeting[i.content_id].meet_date||"")))
      topicMeeting[i.content_id]=m;});
  const meetOpts=D.meetings.filter(m=>knockedByMeeting[m.id]&&knockedByMeeting[m.id].size)
    .sort((a,b)=>(b.meet_date||"").localeCompare(a.meet_date||""));
  if(boardFilter.meeting&&boardFilter.meeting!=="none"&&!meetOpts.some(m=>String(m.id)===boardFilter.meeting))boardFilter.meeting="";
  const q=boardFilter.q.trim().toLowerCase();
  let list=all.filter(x=>{
    if(boardFilter.status==="已发布"&&!x.published)return false;
    if(boardFilter.status==="待发布"&&!(x.c.stage==="待发布"&&!x.published))return false;
    const tid=x.c.parent_id;
    if(boardFilter.meeting==="none"&&tid&&topicMeeting[tid])return false;
    if(boardFilter.meeting&&boardFilter.meeting!=="none"&&!(tid&&knockedByMeeting[boardFilter.meeting]&&knockedByMeeting[boardFilter.meeting].has(tid)))return false;
    if(q&&!x.c.title.toLowerCase().includes(q)&&!x.c.code.toLowerCase().includes(q))return false;
    return true});
  list.sort((a,b)=>boardFilter.sort==="plays"?(b.plays??-1)-(a.plays??-1)
    :boardFilter.sort==="likes"?(b.likes??-1)-(a.likes??-1)
    :(b.date||"").localeCompare(a.date||"")||b.c.id-a.c.id);
  const eligible=contents().filter(c=>c.board==="topic"&&!["暂缓","已淘汰"].includes(c.stage)
    &&!D.contents.some(x=>x.parent_id===c.id&&x.board===board));
  const statCard=(v,label)=>`<div class="card"><b>${v}</b><span>${label}</span></div>`;
  const rows=list.map(x=>{const c=x.c,src=c.parent_id?byId(c.parent_id):null,d=x.d;
    const dataLine=x.published?`<span style="color:#475569">${playLabel} <b>${fmtN(x.plays)}</b> · 点赞 ${fmtN(x.likes)} · 评论 ${fmtN(d.comments??null)} · 转发 ${fmtN(d.shares??null)} · 收藏 ${fmtN(d.favorites??null)}</span>`
      :`<span class="tag">${c.stage}</span>`;
    return `<div class="board-row" style="display:flex;gap:10px;align-items:center;padding:9px 10px;border:${x.published?"2px solid #22c55e":"1px solid #e2e8f0"};border-radius:14px;margin:6px 0;background:${x.published?"linear-gradient(135deg,rgba(220,252,231,.95),rgba(240,253,244,.9))":"#fff"};box-shadow:${x.published?"0 4px 16px rgba(34,197,94,.18)":"none"}">
    <div class="board-main" style="flex:1;min-width:0">
      <div class="board-title">${x.published?'<span class="tag" style="background:#16a34a;color:#fff">✓ 已发布</span> ':""}<a onclick="openDetail(${c.id})"><b>${esc(c.title)}</b></a> <span style="color:#94a3b8;font-size:12px">${esc(c.code)}${src?" · "+esc(src.code):""} · ${esc(c.owner||"—")}</span></div>
      <div style="margin-top:3px;font-size:13px">${x.date?`<span style="color:#64748b">${x.date} 发布 · </span>`:""}${dataLine}</div>
    </div>
    <div class="board-btns" style="display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end">
      ${x.pub&&x.pub.url?`<a href="${esc(x.pub.url)}" target="_blank" rel="noopener"><button>打开链接↗</button></a>`:""}
      ${src?`<button class="primary" onclick="pubOpen=${src.id};pubFilter={status:'',meeting:'',owner:'',q:''};pubGroupOpen={};go('publish')">查看数据 👉</button>`:""}
      <button onclick="openDetail(${c.id})">工作台 →</button>
      <button style="color:#b91c1c;padding:4px 8px;font-size:12px" onclick="delContent(${c.id},'${esc(c.code)}',false)">删除</button>
    </div></div>`}).join("");
  const stBtn=(v,label,n)=>`<button class="${boardFilter.status===v?"sel":""}" onclick="boardFilter.status='${v}';render()">${label}（${n}）</button>`;
  return `<h2><span class="dot" style="background:${BOARDS[board][1]}"></span>${BOARDS[board][0]} · 已发布结果</h2>
  <div class="panel" style="padding:10px 14px;display:flex;gap:18px;flex-wrap:wrap;font-size:14px">
    <span>已发布总数 <b>${pubList.length}</b></span>
    <span>本周发布（周三起 ${monday}~${sunday}） <b>${weekCount}</b></span>
    <span>累计${playLabel} <b>${fmtN(sumPlays||null)}</b></span>
    <span>累计点赞 <b>${fmtN(sumLikes||null)}</b></span>
    <span>平均${playLabel}（有数据） <b>${fmtN(avgPlays)}</b></span>
  </div>
  <div class="panel"><div class="row">
    ${stBtn("已发布","✓ 已发布",pubList.length)}
    ${stBtn("待发布","待发布",all.filter(x=>x.c.stage==="待发布"&&!x.published).length)}
    ${stBtn("","全部",all.length)}
    <select style="max-width:240px" onchange="boardFilter.meeting=this.value;render()">
      <option value="" ${!boardFilter.meeting?"selected":""}>全部选题会</option>
      ${meetOpts.map(m=>`<option value="${m.id}" ${boardFilter.meeting===String(m.id)?"selected":""}>${esc(m.meet_date||"")} 选题会</option>`).join("")}
      <option value="none" ${boardFilter.meeting==="none"?"selected":""}>飞书历史已选（不计提醒）</option>
    </select>
    <input style="max-width:200px" placeholder="搜索标题/编号" value="${esc(boardFilter.q)}" oninput="boardFilter.q=this.value;render()">
    <span style="color:#64748b;font-size:13px">排序</span>
    <button class="${boardFilter.sort==="date"?"sel":""}" onclick="boardFilter.sort='date';render()">发布日期</button>
    <button class="${boardFilter.sort==="plays"?"sel":""}" onclick="boardFilter.sort='plays';render()">按${playLabel}</button>
    <button class="${boardFilter.sort==="likes"?"sel":""}" onclick="boardFilter.sort='likes';render()">按点赞</button>
  </div>
  ${rows||'<p style="color:#64748b">暂无'+(boardFilter.status||"")+'内容</p>'}
  </div>
  <details class="panel" style="padding:10px 16px"><summary style="cursor:pointer;color:#64748b">从选题库选取加入${BOARDS[board][0]}（${eligible.length} 条可加入）</summary>
  ${eligible.length?`<div class="row" style="margin-top:10px"><select id="pick_topic" style="max-width:520px">
    ${eligible.map(c=>`<option value="${c.id}">${esc(c.code)} ${esc(c.title)}（${c.priority} · ${c.stage}）</option>`).join("")}</select>
    <button class="primary" onclick="pickTopic()">加入${BOARDS[board][0]}</button></div>
    <p style="color:#64748b">继承选题的标题、方向、受众、优先级、负责人、对标链接与数据和详情档案；同一选题同一平台只能加一次。新选题请先到「选题库」新增。</p>`
    :`<p>选题库里没有可加入的选题（都已加入本平台，或选题已暂缓/淘汰）。<a onclick="go('topics')">去选题库新增选题</a></p>`}
  </details>`;
}
async function pickTopic(){
  const tid=+$("#pick_topic").value;
  await act(async()=>{const c=await api("/api/sync",{parent_id:tid,board});toast("已加入"+BOARDS[board][0]+" "+c.code)},null);
}
const DKEYS=[["original_script","① 原文案","对标视频的原文案，粘贴在这里"],
["deconstruct","② 深度拆解","受众痛点、开头钩子、观点结构、案例证据、结尾转化、可借鉴与不可复制"],
["viewpoint","③ C老师观点与语料","C老师的真实观点、经历、案例素材（不虚构）"],
["script","④ 仿写脚本 / 文案","按拆解结构仿写，换入C老师观点，不复制原句"],
["cover","⑥ 标题封面简介","标题、封面文案、简介、话题标签"],
["production","⑦ 备注","拍摄安排、素材、剪辑要求及其他备注"]];
// SEC_FOLD_V1: 长文案折叠/展开（原文案/拆解/观点/仿写），textarea始终保留，保存与未保存检测不变
const LONG_KEYS=["original_script","deconstruct","viewpoint","script"];
function secIsLong(v){v=(v||"").trim();return v.length>180||v.split("\n").length>4}
function secSummary(v){v=(v||"").trim();return v?v.slice(0,220):"（未填写，点展开填写）"}
function autoGrowSec(ta,force){if(!ta||getComputedStyle(ta).display==="none")return;ta.style.overflowY="hidden";const len=ta.value.length,lines=(ta.value.match(/\n/g)||[]).length,prevLen=ta._agLen,prevLines=ta._agLines;ta._agLen=len;ta._agLines=lines;
  // TYPING_SCROLL_FIX_V1: 打字时不把输入框压到0测高——页面高度瞬间塌陷会让浏览器拽动右侧滚动条（打一个字滑一下）。
  // 内容只增不减时：装得下就不动、装不下直接长高，全程不塌陷；删除/展开/窗口变化需重测时，测完把滚动位置恢复原样。
  if(!force&&prevLen!=null&&len>=prevLen&&lines>=prevLines){if(ta.scrollHeight>ta.clientHeight){ta.style.minHeight="0px";ta.style.height=Math.max(64,ta.scrollHeight+2)+"px"}}
  else{const y=window.scrollY;ta.style.minHeight="0px";ta.style.height="0px";const h=ta.scrollHeight;ta.style.height=Math.max(64,h+2)+"px";if(window.scrollY!==y)window.scrollTo(0,y)}
  const cnt=document.getElementById("seccnt_"+ta.id.slice(2));if(cnt)cnt.textContent=ta.value.trim()?("共 "+ta.value.trim().length+" 字"):"未填写"}
let secResizeT=null;window.addEventListener("resize",()=>{clearTimeout(secResizeT);secResizeT=setTimeout(()=>document.querySelectorAll(".sec.open textarea").forEach(ta=>autoGrowSec(ta,true)),120)})
function setSecOpen(k,open){
  const sec=document.getElementById("sec_"+k);if(!sec)return;
  sec.classList.toggle("open",open);sec.classList.toggle("folded",!open);
  const btn=document.getElementById("foldbtn_"+k);if(btn)btn.textContent=open?"收起 ▲":"展开全部 ▼";
  const sum=document.getElementById("summary_"+k),ta=document.getElementById("d_"+k);
  if(sum&&ta)sum.textContent=secSummary(ta.value);
  const cnt=document.getElementById("seccnt_"+k);
  if(cnt&&ta)cnt.textContent=ta.value.trim()?("共 "+ta.value.trim().length+" 字"):"未填写";
  if(open&&ta)autoGrowSec(ta,true);
}
function toggleSec(k){const sec=document.getElementById("sec_"+k);if(sec)setSecOpen(k,!sec.classList.contains("open"))}
function expandSec(k){setSecOpen(k,true);const sec=document.getElementById("sec_"+k);if(sec)sec.scrollIntoView({behavior:"smooth"})}
function setAllSec(open){LONG_KEYS.forEach(k=>setSecOpen(k,open))}
function updateStep(k){const ta=document.getElementById("d_"+k),st=document.getElementById("step_"+k);if(!ta||!st)return;const done=ta.value.trim().length>0;st.classList.toggle("done",done);const lb=(DKEYS.find(x=>x[0]===k)||[])[1]||k;st.textContent=(done?"✓ ":"")+lb;updateProgLive()}
// PROG_BAR_V2: 9段浅橙进度条（①-④填写/⑤已拍摄/⑥⑦填写/⑧验收通过/⑨已发布）
const PROG_SHORT=["原文案","深度拆解","C老师观点","仿写","拍摄","标题封面","备注","选题验收","发布与数据"];
const PROG_FULL=["① 原文案","② 深度拆解","③ C老师观点与语料","④ 仿写脚本 / 文案","⑤ 是否已拍摄","⑥ 标题封面简介","⑦ 备注","⑧ 选题验收","⑨ 发布与数据"];
// SHOT_V1: 是否已拍摄（④仿写之后选择，点击即保存，默认未拍摄）
function isShot(c){return !!c&&String((c.detail||{}).is_shot||"")==="1"}
function shotTag(c){return isShot(c)?'<span class="tag" style="background:#dcfce7;color:#15803d">🎬 已拍摄</span>':'<span class="tag" style="background:#f1f5f9;color:#64748b">🎬 未拍摄</span>'}
function shotBlock(c){const shot=isShot(c);const asd=(c.detail||{}).actual_shot_date||"";return `<div class="sec" id="sec_is_shot"><h4>⑤ 🎬 是否已拍摄 <span id="shot_state">${shotTag(c)}</span> ${mentionBtn("is_shot")}</h4>
  <div class="hint">仿写完成后，拍了就点「已拍摄」，点击即保存，实际拍摄日期默认当天、可改；同步到发布与数据和日历（日历优先实际日期）。</div>
  <input type="hidden" id="d_is_shot" value="${shot?"1":""}">
  <div class="row" style="align-items:center;flex-wrap:wrap;gap:8px"><button type="button" data-shot-btn="" class="${shot?"":"primary"}" style="font-size:15px;padding:8px 22px;${shot?"":"font-weight:800"}" onclick="setShot(${c.id},false)">未拍摄</button>
  <button type="button" data-shot-btn="1" class="${shot?"primary":""}" style="font-size:15px;padding:8px 22px;${shot?"font-weight:800":""}" onclick="setShot(${c.id},true)">✓ 已拍摄</button>
  <label style="display:inline-flex;align-items:center;gap:6px">实际拍摄日期 <input type="date" id="d_actual_shot" value="${asd||today()}" style="max-width:170px" onchange="if(document.getElementById('d_is_shot').value==='1')setShot(${c.id},true)"></label>
  ${c.shoot_date?`<span style="color:#64748b;font-size:13px">计划拍摄 ${c.shoot_date}</span>`:""}</div></div>`}
async function setShot(id,val){
  try{clearTimeout(autoSaveT);if(detailDirty()&&!autoSaveConflict)await performSaveDetail(detailId,true); // AUTOSAVE_V1 先存文字再改拍摄状态
    const dateEl=document.getElementById("d_actual_shot");
    const r=await api("/api/contents/shot",{id,is_shot:val?"1":"",actual_shot_date:val?(dateEl?dateEl.value:today()):""});
    const topicId=r.id||id;
    D.contents.forEach(x=>{if(x.id===topicId||x.parent_id===topicId){x.detail=x.detail||{};x.detail.is_shot=r.is_shot;x.detail.actual_shot_date=r.actual_shot_date||"";if(r.autosave_v!=null&&x.id===topicId)x.detail.autosave_v=r.autosave_v}});
    if(r.autosave_v!=null)autoSaveBase={id:detailId,v:String(r.autosave_v)};setAutoSaveState("✓ 已自动保存 "+autoSaveClock(),"#15803d"); // AUTOSAVE_V1
    const inp=document.getElementById("d_is_shot");if(inp)inp.value=r.is_shot;
    if(dateEl)dateEl.value=r.actual_shot_date||today();
    document.querySelectorAll("[data-shot-btn]").forEach(b=>{const on=(b.dataset.shotBtn==="1")===(r.is_shot==="1");b.classList.toggle("primary",on);b.style.fontWeight=on?"800":"400"});
    const st=document.getElementById("shot_state");if(st)st.innerHTML=shotTag(byId(detailId));
    const chip=document.getElementById("step_is_shot");if(chip){chip.classList.toggle("done",r.is_shot==="1");chip.textContent=(r.is_shot==="1"?"✓ ⑤ 🎬 已拍摄":"⑤ 🎬 未拍摄")}
    if(typeof updateProgLive==="function")updateProgLive();
    toast(r.is_shot==="1"?("已标记为已拍摄，实际拍摄日期 "+(r.actual_shot_date||"")):"已标记为未拍摄");
  }catch(e){toast(e.message,true)}
}
function topicProgress(c){
  if(!c)return [false,false,false,false,false,false,false,false,false];
  const topic=(c.board!=="topic"&&c.parent_id&&byId(c.parent_id))?byId(c.parent_id):c;
  const det=c.detail||{};
  const filled=DKEYS.map(([k])=>!!((det[k]||"").trim()));
  const arr=[filled[0],filled[1],filled[2],filled[3],isShot(c)||isShot(topic),filled[4],filled[5]];
  const stage=topic.stage||c.stage||"";
  arr.push(["待发布","已发布","待复盘","已完成"].includes(stage));
  const ids=new Set([topic.id,...D.contents.filter(x=>x.parent_id===topic.id).map(x=>x.id)]);
  arr.push(["已发布","待复盘","已完成"].includes(stage)||(D.publications||[]).some(x=>ids.has(x.content_id)&&x.status==="已发布"));
  return arr;
}
function progressBar(c,live){
  const prog=topicProgress(c);const n=prog.filter(Boolean).length;
  return `<div class="prog8" title="进度 ${n}/9：${PROG_FULL.map((l,i)=>l+(prog[i]?" ✓":"")).join(" · ")}">
  <div class="prog8-row"><div class="prog8-segs">${prog.map((d,i)=>`<div class="prog8-seg ${d?"done":""}" ${live?`id="progseg_${i}"`:""} title="${PROG_FULL[i]}${d?"（已完成）":"（未完成）"}"></div>`).join("")}</div><b class="prog8-count" ${live?'id="prog8_count"':""}>${n}/9</b></div>
  <div class="prog8-labels">${PROG_SHORT.map((l,i)=>`<span class="${prog[i]?"done":""}" ${live?`id="proglabel_${i}"`:""} title="${PROG_FULL[i]}">${l}</span>`).join("")}</div></div>`;
}
function updateProgLive(){
  const c=byId(detailId);if(!c)return;
  const prog=topicProgress(c);
  DKEYS.forEach(([k],i)=>{const ta=document.getElementById("d_"+k);if(ta)prog[i<4?i:i+1]=!!ta.value.trim()});
  const shotInp=document.getElementById("d_is_shot");if(shotInp)prog[4]=shotInp.value==="1";
  prog.forEach((d,i)=>{const seg=document.getElementById("progseg_"+i);if(seg)seg.classList.toggle("done",d);
    const lb=document.getElementById("proglabel_"+i);if(lb)lb.classList.toggle("done",d)});
  const cnt=document.getElementById("prog8_count");if(cnt)cnt.textContent=prog.filter(Boolean).length+"/9";
}

// MENTION_V1: 每步 @账号选人弹窗 + 通知/深链直达步骤
const MENTION_LABELS={original_script:"① 原文案",deconstruct:"② 深度拆解",viewpoint:"③ C老师观点与语料",script:"④ 仿写脚本 / 文案",is_shot:"⑤ 是否已拍摄",cover:"⑥ 标题封面简介",production:"⑦ 备注",review:"⑧ 选题验收",publish:"⑨ 发布与数据"};
function mentionPerm(role,step){return step==="review"?["管理员","验收"].includes(role):["管理员","编辑","验收"].includes(role)}
function mentionBtn(step){return `<button type="button" title="@账号处理这一步" style="padding:2px 10px;font-size:13px;border-radius:999px" onclick="event.stopPropagation();openMention('${step}')">@</button>`}
function closeMention(){const m=document.getElementById("mentionModal");if(m)m.remove()}
function openMention(step){
  closeMention();
  const me=D.current_user||{};
  const list=accounts().filter(a=>a.id!=me.id);
  const m=document.createElement("div");m.id="mentionModal";
  m.style.cssText="position:fixed;inset:0;background:rgba(15,23,42,.55);z-index:9999;display:flex;align-items:center;justify-content:center;padding:16px";
  m.innerHTML=`<div style="background:#fff;border-radius:16px;max-width:min(440px,94vw);width:100%;padding:18px;box-shadow:0 20px 60px rgba(0,0,0,.35)">
    <div style="display:flex;align-items:center;gap:8px"><b style="flex:1">@谁处理 ${esc(MENTION_LABELS[step]||step)}？</b>
    <button type="button" onclick="closeMention()" style="border:0;background:#f1f5f9;border-radius:999px;padding:4px 14px;cursor:pointer">关闭 ✕</button></div>
    <p style="color:#64748b;font-size:13px;margin:8px 0">点账号即发送：对方收到站内通知，绑了企业微信的企微也收到，点开直达这一步。无权限的账号会提醒双方。</p>
    <input id="mention_note" placeholder="留言（选填，如：麻烦今天补完）" style="width:100%;box-sizing:border-box;margin-bottom:12px">
    <div style="display:flex;flex-wrap:wrap;gap:8px">${list.length?list.map(a=>{const ok=mentionPerm(a.role,step);
      return `<button type="button" onclick="sendMention('${step}',${a.id})" style="border-radius:999px;padding:8px 16px;font-size:15px;${ok?"":"opacity:.65"}">@${esc(a.display_name)} <span style="font-size:12px;color:#64748b">${esc(a.role||"")}${ok?"":" · 无权限"}</span></button>`}).join(""):"<span>没有其他账号</span>"}</div></div>`;
  m.addEventListener("click",e=>{if(e.target===m)closeMention()});
  document.body.appendChild(m);
  const inp=document.getElementById("mention_note");if(inp)inp.focus();
}
async function sendMention(step,targetId){
  const note=(document.getElementById("mention_note")||{}).value||"";
  try{const r=await api("/api/contents/mention",{content_id:detailId,step,target_id:targetId,note});
    closeMention();toast(r.message,!r.permitted);
  }catch(e){toast(e.message,true)}
}
function gotoMentionStep(cid,step){
  const c=byId(cid);if(!c)return;
  const me=D.current_user||{};
  if(step==="review"){
    if(!mentionPerm(me.role,"review")){toast("无权限：⑧ 选题验收仅管理员/验收角色可进入，已打开选题工作台",true);openDetail(cid);return}
    goReview(cid);return}
  if(step==="publish"){
    if(!mentionPerm(me.role,"publish")){toast("无权限：只读账号不能处理 ⑨ 发布与数据，已打开选题工作台",true);openDetail(cid);return}
    view="publish";detailId=null;pubFilter={status:"",meeting:"",owner:"",q:c.code||""};pubOpen=cid;pubGroupOpen={};render();
    setTimeout(()=>{const el=document.querySelector("#pub_detail_"+cid);if(el)el.scrollIntoView({behavior:"smooth",block:"center"})},80);return}
  openDetail(cid);
  setTimeout(()=>{
    if(step==="is_shot"){const el=document.getElementById("sec_is_shot");if(el){el.scrollIntoView({behavior:"smooth",block:"center"});el.style.outline="3px solid #fdba74";setTimeout(()=>el.style.outline="",2600)}return}
    if(step&&document.getElementById("sec_"+step)){expandSec(step);
      const el=document.getElementById("sec_"+step);el.style.outline="3px solid #fdba74";setTimeout(()=>el.style.outline="",2600);
      const ta=document.getElementById("d_"+step);if(ta&&mentionPerm(me.role,step))setTimeout(()=>ta.focus(),450)}
  },80);
}
function vDetail(){
  const c=byId(detailId);if(!c)return "<p>内容不存在</p>";
  const children=D.contents.filter(x=>x.parent_id===c.id);
  const parent=c.parent_id?byId(c.parent_id):null;
  const reviews=D.reviews.filter(r=>r.content_id===c.id);
  const prog=topicProgress(c);
  return `<p style="margin:0 0 10px"><button onclick="backFromDetail()" style="font-size:15px;padding:8px 20px">← 返回${detailFromLabel()}</button></p>${returnBanner(c)}
  <h2>${esc(c.code)} ${esc(c.title)} ${c.is_test?'<span class="tag test">测试</span>':""} <span class="autosave-state" style="font-size:13px;font-weight:600;color:#64748b">自动保存已开启，填完停1秒自动存</span></h2>
  ${progressBar(c,true)}
  <div class="steps">${DKEYS.map(([k,label])=>`<span class="step ${((c.detail||{})[k]||"").trim()?"done":""}" id="step_${k}" onclick="expandSec('${k}')">${((c.detail||{})[k]||"").trim()?"✓ ":""}${label}</span>${k==="script"?`<span class="step ${isShot(c)?"done":""}" id="step_is_shot" onclick="document.getElementById('sec_is_shot').scrollIntoView({behavior:'smooth'})">${isShot(c)?"✓ ⑤ 🎬 已拍摄":"⑤ 🎬 未拍摄"}</span>`:""}`).join("")}
  <span class="step ${prog[7]?"done":""}" onclick="go('review')">${prog[7]?"✓ ":""}⑧ 选题验收</span><span class="step ${prog[8]?"done":""}" onclick="go('publish')">${prog[8]?"✓ ":""}⑨ 发布与数据</span></div>
  <p style="color:#64748b">按顺序推进：原文案 → 拆解 → C老师观点 → 仿写 → 是否已拍摄 → 标题封面 → 备注。绿色表示已填写，浅橙色进度条为9步完成情况。</p>
  ${parent?`<p>${parent.board==="topic"?"来源选题":"母视频"}：<a onclick="openDetail(${parent.id})">${esc(parent.code)} ${esc(parent.title)}</a></p>`:""}
  <div class="panel"><div class="grid3">
  <div><label>标题</label><input id="d_title" value="${esc(c.title)}"></div>
  <div style="grid-column:1/-1">${dualPickers("d",c.topic_owner_id||defaultTopicId(),c.maker_owner_id||defaultMakerId(),true,c.review_owner_id||defaultReviewId())}</div>
  <div><label>优先级</label><select id="d_pri">${["P0","P1","P2","P3"].map(p=>`<option ${c.priority===p?"selected":""}>${p}</option>`).join("")}</select></div>
  <div><label>内容方向</label><input id="d_dir" value="${esc(c.direction||"")}"></div>
  <div><label>目标受众</label><input id="d_aud" value="${esc(c.audience||"")}"></div>
  <div><label>当前阶段</label><input value="${c.stage}" disabled></div>
  <div><label>计划拍摄日期</label><input type="date" id="d_shoot" value="${c.shoot_date||""}"></div>
  <div><label>计划发布日期</label><input type="date" id="d_pub" value="${c.publish_date||""}"></div>
  <div><label>推进阶段（仅合法下一步）</label><select id="d_stage"><option value="">保持「${c.stage}」</option>${(TRANS[c.stage]||[]).map(s=>`<option>${s}</option>`).join("")}</select></div>
  </div>
  <label>暂缓/淘汰原因（推进到暂缓或已淘汰时必填）</label><input id="d_reason" value="${esc(c.pause_reason||"")}">
  <label>对标视频链接</label><div class="row"><input id="d_benchmark_url" style="flex:1" placeholder="粘贴对标视频链接" value="${esc((c.detail||{}).benchmark_url||"")}">
  ${(c.detail||{}).benchmark_url?`<button type="button" onclick="openBenchVideo(${c.id},'${esc(c.detail.benchmark_url)}')">▶ 本页播放对标视频</button> <a href="${esc(c.detail.benchmark_url)}" target="_blank" rel="noopener" style="font-size:13px">新页面↗</a>
  <button type="button" onclick="fetchBench(${c.id})">抓取对标数据</button>`:""}</div>
  ${benchLine(c)?`<p>对标数据：<b>${benchLine(c)}</b> <span style="color:#64748b">抓取于 ${esc(benchStats(c).fetched_at||"")}</span></p>`:""}
  <label>成片链接（夸克/百度网盘）</label><div class="row"><input id="d_final_url" style="flex:1" placeholder="粘贴剪辑发的夸克/百度网盘分享链接，或整段分享文本" value="${esc((c.detail||{}).final_url||"")}">
  <input id="d_final_code" style="max-width:170px" placeholder="提取码（选填）" value="${esc((c.detail||{}).final_code||"")}">
  ${(c.detail||{}).final_url?`<a href="${esc(c.detail.final_url)}" target="_blank" rel="noopener"><button type="button">▶ 打开成片↗</button></a>`:""}</div>
  <div class="hint">剪辑把成片放夸克/百度网盘后，把分享链接粘到这里保存；粘整段分享文本会自动提取链接，提取码没填时也会尝试识别。验收人在审核中心点开看片再逐项评。</div>
  <div class="grid3">
  <div><label>对标点赞（可手填）</label><input id="bs_digg" type="number" value="${benchStats(c).digg??""}"></div>
  <div><label>对标评论</label><input id="bs_comment" type="number" value="${benchStats(c).comment??""}"></div>
  <div><label>对标转发</label><input id="bs_share" type="number" value="${benchStats(c).share??""}"></div>
  <div><label>对标收藏</label><input id="bs_collect" type="number" value="${benchStats(c).collect??""}"></div>
  <div><label>对标发布时间</label><input id="bs_published" type="date" value="${benchStats(c).published||""}"></div></div>
  <div class="row" style="margin-top:16px;align-items:center"><span style="color:#64748b;font-size:13px">长文案默认折叠，点标题旁按钮展开看全部：</span>
  <button type="button" onclick="setAllSec(true)">全部展开 ▼</button><button type="button" onclick="setAllSec(false)">全部收起 ▲</button></div>
  ${DKEYS.map(([k,label,hint])=>{const val=(c.detail||{})[k]||"";const isLong=LONG_KEYS.includes(k);const fold=isLong&&secIsLong(val);
    const rows=3;
    return `<div class="sec ${fold?"folded":"open"}" id="sec_${k}"><h4>${label} ${mentionBtn(k)}
    ${isLong?`<button type="button" class="fold-btn" id="foldbtn_${k}" onclick="toggleSec('${k}')">${fold?"展开全部 ▼":"收起 ▲"}</button><span class="sec-cnt" id="seccnt_${k}">${val.trim()?"共 "+val.trim().length+" 字":"未填写"}</span>`:""}
    ${k==="deconstruct"?`<button type="button" onclick="copyPrompt('视频拆解提示词')">复制拆解提示词</button>`:""}
    ${k==="script"?`<button type="button" onclick="copyPrompt('视频仿写提示词')">复制仿写提示词</button> <button type="button" onclick="copyPrompt('原文对照检查')">复制对照检查提示词</button>`:""}
    </h4><div class="hint">${hint}</div>
    ${isLong?`<div class="sec-summary" id="summary_${k}" onclick="toggleSec('${k}')" title="点开看全部">${esc(secSummary(val))}</div>`:""}
    <textarea id="d_${k}" rows="${rows}" oninput="autoGrowSec(this);updateStep('${k}')">${esc(val)}</textarea></div>${k==="script"?shotBlock(c):""}`}).join("")}
  <label><input type="checkbox" id="d_test" style="width:auto" ${c.is_test?"checked":""}> 测试数据</label>
  <div class="sticky"><button class="primary" style="font-size:16px;padding:10px 28px" onclick="saveDetail(${c.id})">保存档案</button>
  <span class="autosave-state" style="font-size:14px;font-weight:700;color:#64748b">自动保存已开启</span>
  <span style="color:#64748b">不用点保存，填完停1秒自动存，关页面不丢；验收通过后改标题/脚本/封面会自动退回待验收</span>
  <button style="color:#b91c1c;margin-left:auto" onclick="delContent(${c.id},'${esc(c.code)} ${esc(c.title)}',${c.board==='topic'})">删除这条</button></div></div>
  ${(c.board==="topic"||c.board==="douyin")?`<div class="panel"><h3>${c.board==="topic"?"分发到平台":"四平台同步（旧结构）"}</h3>
    ${(c.board==="topic"?PLATFORMS:["channels","xhs","wechat"]).map(b=>{const ch=children.find(x=>x.board===b);
      return `<p><span class="dot" style="background:${BOARDS[b][1]}"></span>${BOARDS[b][0]}：
      ${ch?`<a onclick="openDetail(${ch.id})">${esc(ch.code)} ${esc(ch.title)}</a> <span class="tag">${ch.stage}</span>`
          :`<button onclick="syncChild(${c.id},'${b}')">加入${BOARDS[b][0]}${b==="wechat"?"（按当天视频写文章）":""}</button>`}</p>`}).join("")}
  </div>`:""}
  ${c.board==="topic"&&["已确定","创作中"].includes(c.stage)?`<div class="panel" style="border:2px solid #2563eb">
    <h3 style="color:#1d4ed8;margin-top:0">加工完成？提交审核</h3>
    <p style="color:#475569;margin:0 0 10px">${(c.detail||{}).final_url?"成片链接已填，提交后选题进入待审核，审核负责人会收到通知、审核中心角标亮起。":"还没填成片链接：先在上方填夸克/百度网盘分享链接，等自动保存完成再提交审核。"}</p>
    <button class="primary" style="font-size:15px;padding:9px 20px" onclick="submitForReview(${c.id})">提交审核 👉</button></div>`
    :c.board==="topic"&&c.stage==="待审核"?`<div class="panel" style="border:2px solid #93c5fd"><b style="color:#1d4ed8">⏳ 已提交审核，等待验收</b>
    <span style="color:#475569">审核负责人在审核中心验收；退回后这里会出现重新提交。</span></div>`:""}
  ${(()=>{const ri=returnInfo(c);return ri&&!ri.resub?`<div class="panel" style="border:2px solid #dc2626">
    <h3 style="color:#991b1b">修改完成后重新提交验收</h3>
    <div class="row"><input id="rs_note_bottom" placeholder="修改说明（选填，写清改了什么，验收人能看到）" style="flex:1;min-width:220px">
    <button class="primary" style="font-size:15px;padding:9px 20px" onclick="resubmitReview(${ri.topic.id},'rs_note_bottom')">修改完成，重新提交验收 👉</button></div>
    <div style="color:#64748b;font-size:13px;margin-top:6px">先在上方改好，等自动保存完成再点重新提交；审核负责人会收到通知（音效两声）。</div></div>`:""})()}
  <div class="panel"><h3>审核历史</h3>${reviews.length?reviews.map(r=>`<p>${r.created_at} · ${r.gate==="copy"?"旧文案审":r.gate==="final"?"成片验收":"系统"} · <b>${esc(r.conclusion)}</b> ${esc(r.note||"")}</p>`).join(""):"<p>暂无审核记录</p>"}
  <p>${c.board==="topic"&&["待发布","已发布","待复盘","已完成"].includes(c.stage)
    ?`<button style="color:#b91c1c" onclick="revokeReview(${c.id})">撤销验收（打回待验收）</button>`:""}
  <button onclick="go('review')">去选题验收</button> <button onclick="go('publish')">去发布与数据</button></p></div>`;
}
// AUTOSAVE_V1: 加工中心工作台自动保存（C老师实测要求）
// 输入防抖1.2秒自动保存、不刷新页面不打断打字；状态显示保存时间；失败自动重试并提示；
// 带版本号防覆盖他人；关页面/切后台用 sendBeacon 补发；本地草稿兜底恢复。手动「保存档案」保留（含推进阶段）。
let autoSaveT=null,autoSaving=false,autoSaveConflict=false,autoSaveRetry=0,autoSaveBase={id:null,v:""};
function autoSaveClock(){const d=new Date();return [d.getHours(),d.getMinutes(),d.getSeconds()].map(x=>String(x).padStart(2,"0")).join(":")}
function setAutoSaveState(msg,color){document.querySelectorAll(".autosave-state").forEach(el=>{el.textContent=msg;el.style.color=color||"#64748b"})}
function collectDetailPayload(id,includeStage){
  const c=byId(id);if(!c||!$("#d_title"))return null;
  const _bs=benchStats(c);const _num=v=>v===""?null:Number(v);
  const detail={benchmark_url:$("#d_benchmark_url").value,final_url:$("#d_final_url").value,final_code:$("#d_final_code").value,
    is_shot:($("#d_is_shot")?$("#d_is_shot").value:((c.detail||{}).is_shot||"")),
    actual_shot_date:($("#d_is_shot")&&$("#d_is_shot").value==="1"&&$("#d_actual_shot"))?$("#d_actual_shot").value:"",
    actual_publish_time:((c.detail||{}).actual_publish_time||""),
    benchmark_stats:JSON.stringify({..._bs,digg:_num($("#bs_digg").value),comment:_num($("#bs_comment").value),share:_num($("#bs_share").value),collect:_num($("#bs_collect").value),published:$("#bs_published").value})};
  DKEYS.forEach(([k])=>detail[k]=$("#d_"+k).value);
  return {id,title:$("#d_title").value,topic_owner_id:pickSel.d_topic,maker_owner_id:pickSel.d_maker,review_owner_id:pickSel.d_review,
    priority:$("#d_pri").value,direction:$("#d_dir").value,audience:$("#d_aud").value,
    shoot_date:$("#d_shoot").value,publish_date:$("#d_pub").value,
    stage:includeStage?($("#d_stage").value||undefined):undefined,pause_reason:$("#d_reason").value,detail,is_test:$("#d_test").checked};
}
function applySavedContent(saved){
  if(!saved||!D)return;
  const c=byId(saved.id);if(c)Object.assign(c,saved);
  if(saved.board==="topic")D.contents.filter(x=>x.parent_id===saved.id).forEach(ch=>{
    ch.title=saved.title;ch.direction=saved.direction;ch.audience=saved.audience;ch.priority=saved.priority;
    ch.owner=saved.owner;ch.topic_owner_id=saved.topic_owner_id;ch.maker_owner_id=saved.maker_owner_id;ch.review_owner_id=saved.review_owner_id;
    ch.detail={...(ch.detail||{}),...(saved.detail||{})};ch.updated_at=saved.updated_at});
  autoSaveBase={id:saved.id,v:String((saved.detail||{}).autosave_v||"")};
}
function saveDetailDraft(id,payload){
  try{localStorage.setItem("mc_draft_"+id,JSON.stringify({t:Date.now(),base:autoSaveBase.id===id?autoSaveBase.v:"",payload}))}catch(e){}
}
function clearDetailDraft(id){try{localStorage.removeItem("mc_draft_"+id)}catch(e){}}
async function performSaveDetail(id,auto){
  if(autoSaving){if(auto)scheduleAutoSave(900);return false}
  const payload=collectDetailPayload(id,!auto);
  if(!payload)return false;
  if(!payload.title.trim()){setAutoSaveState("⚠ 标题不能为空，未保存","#b91c1c");if(!auto)toast("标题不能为空",true);return false}
  payload.base_autosave_v=(autoSaveBase.id===id?autoSaveBase.v:String((byId(id).detail||{}).autosave_v||""));
  const snap=JSON.stringify({...payload,base_autosave_v:undefined,stage:undefined});
  autoSaving=true;setAutoSaveState(auto?"正在自动保存…":"正在保存…","#b45309");
  try{
    const saved=await api("/api/contents",payload);
    applySavedContent(saved);autoSaveRetry=0;clearDetailDraft(id);
    if(saved&&saved._conflict_warn){setAutoSaveState("⚠ 有人刚修改过，已按当前页面保存 "+autoSaveClock(),"#b45309");toast("提醒：这条刚被其他人修改过，已按当前页面保存")}
    else setAutoSaveState("✓ 已自动保存 "+autoSaveClock(),"#15803d");
    autoSaving=false;
    if(!auto){await load();if(!(saved&&saved._conflict_warn)){setAutoSaveState("✓ 已保存 "+autoSaveClock(),"#15803d");toast("已保存")}return true}
    const nowPayload=collectDetailPayload(id,false);
    if(nowPayload&&JSON.stringify({...nowPayload,stage:undefined})!==snap)scheduleAutoSave(800);
    return true;
  }catch(e){
    autoSaving=false;
    saveDetailDraft(id,payload);
    if(String(e.message||"").includes("保存冲突")){
      setAutoSaveState("⚠ 有人刚修改过，正在重试保存…","#b45309");
      if(auto&&autoSaveRetry<5){autoSaveRetry++;clearTimeout(autoSaveT);
        autoSaveT=setTimeout(()=>performSaveDetail(id,true),800)}
      else if(!auto)toast(e.message,true);
      return false;
    }
    setAutoSaveState("⚠ 自动保存失败："+e.message+"（文字已暂存本机，正在重试）","#b91c1c");
    if(auto&&autoSaveRetry<5){autoSaveRetry++;clearTimeout(autoSaveT);
      autoSaveT=setTimeout(()=>performSaveDetail(id,true),Math.min(3000*autoSaveRetry,12000))}
    else if(!auto)toast(e.message,true);
    return false;
  }
}
function scheduleAutoSave(delay){
  if(view!=="detail"||detailId==null)return;
  if(((D.current_user||{}).role)==="只读"){setAutoSaveState("只读账号不能保存","#b91c1c");return}
  const payload=collectDetailPayload(detailId,false);
  if(payload)saveDetailDraft(detailId,payload);
  setAutoSaveState("有修改，等待自动保存…","#b45309");
  clearTimeout(autoSaveT);
  autoSaveT=setTimeout(()=>{autoSaveRetry=0;performSaveDetail(detailId,true)},delay||1200);
}
async function saveDetail(id){clearTimeout(autoSaveT);autoSaveRetry=0;return performSaveDetail(id,false)}
function flushAutoSaveBeacon(){
  if(view!=="detail"||detailId==null||autoSaving)return false;
  if(((D.current_user||{}).role)==="只读")return false;
  const payload=collectDetailPayload(detailId,false);
  if(!payload||!payload.title.trim())return false;
  payload.base_autosave_v=(autoSaveBase.id===detailId?autoSaveBase.v:String((byId(detailId).detail||{}).autosave_v||""));
  saveDetailDraft(detailId,payload);
  try{return navigator.sendBeacon("/api/contents",new Blob([JSON.stringify(payload)],{type:"application/json"}))}catch(e){return false}
}
function restoreDetailDraft(id){
  let draft=null;try{draft=JSON.parse(localStorage.getItem("mc_draft_"+id)||"null")}catch(e){}
  if(!draft||!draft.payload||Date.now()-draft.t>7*864e5){if(draft)clearDetailDraft(id);return}
  const c=byId(id);if(!c)return;
  const cur=collectDetailPayload(id,false);
  const strip=p=>JSON.stringify({...p,stage:undefined});
  if(cur&&strip(cur)===strip(draft.payload)){clearDetailDraft(id);return}
  const _draftConflict=String(draft.base||"")!==String((c.detail||{}).autosave_v||"");
  const p=draft.payload,d=p.detail||{};
  const set=(eid,v)=>{const el=document.getElementById(eid);if(el&&v!=null)el.value=v};
  set("d_title",p.title);set("d_pri",p.priority);set("d_dir",p.direction);set("d_aud",p.audience);
  set("d_shoot",p.shoot_date);set("d_pub",p.publish_date);set("d_reason",p.pause_reason);
  set("d_benchmark_url",d.benchmark_url);set("d_final_url",d.final_url);set("d_final_code",d.final_code);
  DKEYS.forEach(([k])=>{set("d_"+k,d[k]);updateStep(k)});
  try{const bs=JSON.parse(d.benchmark_stats||"{}");
    set("bs_digg",bs.digg??"");set("bs_comment",bs.comment??"");set("bs_share",bs.share??"");
    set("bs_collect",bs.collect??"");set("bs_published",bs.published||"")}catch(e){}
  const t=$("#d_test");if(t)t.checked=!!p.is_test;
  if(p.topic_owner_id!=null)pickSel.d_topic=p.topic_owner_id;
  if(p.maker_owner_id!=null)pickSel.d_maker=p.maker_owner_id;
  if(p.review_owner_id!=null)pickSel.d_review=p.review_owner_id;
  document.querySelectorAll(".chips[data-key]").forEach(box=>{
    const key=box.dataset.key;if(!key.startsWith("d_"))return;
    box.querySelectorAll(".chip").forEach(b=>{
      const m=(b.getAttribute("onclick")||"").match(/pickOwner\('[^']+',(\d+)/);
      if(m)b.classList.toggle("on",+m[1]==pickSel[key])})});
  toast(_draftConflict?"提醒：这条已被他人更新，已恢复上次修改并按当前页面保存":"已恢复上次未保存的修改，正在自动保存");
  scheduleAutoSave(600);
}
document.addEventListener("input",e=>{
  const t=e.target;if(view!=="detail"||!t||!t.id)return;
  if(/^(d_|bs_)/.test(t.id)&&!["d_stage","d_actual_shot","d_is_shot"].includes(t.id))scheduleAutoSave();
});
document.addEventListener("change",e=>{
  const t=e.target;if(view!=="detail"||!t||!t.id)return;
  if(/^(d_|bs_)/.test(t.id)&&!["d_stage","d_actual_shot","d_is_shot"].includes(t.id))scheduleAutoSave();
});
window.addEventListener("pagehide",()=>{if(detailDirty())flushAutoSaveBeacon()});
document.addEventListener("visibilitychange",()=>{if(document.visibilityState==="hidden"&&detailDirty())flushAutoSaveBeacon()});
function copyText(text,msg){
  const ta=document.createElement("textarea");ta.value=text;ta.style.position="fixed";ta.style.opacity="0";
  document.body.appendChild(ta);ta.focus();ta.select();
  let ok=false;try{ok=document.execCommand("copy")}catch(e){}
  document.body.removeChild(ta);
  if(ok)return toast(msg);
  if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(text).then(()=>toast(msg)).catch(()=>toast("复制失败，请手动选中复制",true))}
  else toast("复制失败，请手动选中复制",true);
}
function copyPrompt(title){const r=D.resources.find(x=>x.title===title);
  if(!r)return toast("提示词库里没有「"+title+"」",true);
  copyText(r.body,"已复制「"+title+"」（来自提示词库），粘贴到AI工具使用")}
function benchStats(c){try{return JSON.parse((c.detail||{}).benchmark_stats||"{}")}catch(e){return{}}}
function fmtN(n){if(n==null)return"—";return n>=10000?(n/10000).toFixed(1).replace(/\.0$/,"")+"万":n}
function benchLine(c){const s=benchStats(c);if(s.digg==null&&s.comment==null)return"";
  return `👍${fmtN(s.digg)} 💬${fmtN(s.comment)} ↗${fmtN(s.share)} ⭐${fmtN(s.collect)}${s.published?" · "+s.published+"发布":""}`}
function finalLine(c){const d=c.detail||{};
  if(!d.final_url)return `<a style="color:#b91c1c;font-size:13px;font-weight:600" onclick="openDetail(${c.id});setTimeout(()=>{const el=document.querySelector('#d_final_url');if(el){el.scrollIntoView({behavior:'smooth',block:'center'});el.focus()}},80)">未上传成片链接，去上传 👉</a>`;
  return `<span class="tag" style="background:#dcfce7">成片已上传</span> <a class="bench" href="${esc(d.final_url)}" target="_blank" rel="noopener">▶ 打开成片↗</a>${d.final_code?` <span class="tag">提取码 ${esc(d.final_code)}</span>`:""}`}

// RETURN_BANNER_V1 退回原因显眼化：最新验收结论为退回/待核实/撤销时三处显示原因
function returnInfo(c){
  if(!c)return null;
  // 平台子内容打开详情时，退回原因挂在对标选题上
  const topic=(c.board!=="topic"&&c.parent_id&&byId(c.parent_id)&&byId(c.parent_id).board==="topic")
    ?byId(c.parent_id):c;
  if(topic.board!=="topic")return null;
  const rvs=(D.reviews||[]).filter(r=>r.content_id===topic.id&&r.gate==="final")
    .sort((a,b)=>b.id-a.id);
  const RETURNED=["退回修改","待核实暂停发布","撤销验收","过审失效"];
  let rv=rvs[0],resub=null;
  if(rv&&rv.conclusion==="重新提交验收"){resub=rv;rv=rvs[1]}
  if(!rv||!RETURNED.includes(rv.conclusion))return null;
  let items=[];try{items=typeof rv.items==="string"?JSON.parse(rv.items||"[]"):(rv.items||[])}catch(e){items=[]}
  if(!Array.isArray(items))items=[];
  const fixes=items.filter(it=>it&&it.result==="需修改").map(it=>({
    label:((it.no?it.no+" ":"")+(it.name||"")).trim(),
    text:((it.suggestion||it.issue||"")+"").trim()}));
  return {topic,rv,fixes,resub};
}
function returnBanner(c){
  const info=returnInfo(c);if(!info)return "";
  const {topic,rv,fixes,resub}=info;
  if(resub){
    const snote=(resub.note||"").trim();
    return `<div role="alert" style="background:#eff6ff;border:2px solid #2563eb;border-radius:12px;padding:14px 16px;margin:0 0 14px">
    <div style="font-size:18px;font-weight:800;color:#1d4ed8">🔄 已重新提交，等待验收</div>
    <div style="color:#1e40af;font-size:13px;margin:4px 0 8px">重新提交时间 ${esc(resub.created_at||"")} · 提交人 ${esc(resub.reviewer||topic.owner||"负责人")} · 上次结论「${esc(rv.conclusion)}」${rv.reviewer?` · 验收人 ${esc(rv.reviewer)}`:""}</div>
    ${snote?`<div style="color:#1e40af;line-height:1.7"><b>修改说明：</b>${esc(snote)}</div>`:""}
    ${fixes.length?`<ul style="margin:6px 0;padding-left:20px;color:#1e40af;line-height:1.7">${fixes.map(f=>`<li><b>× ${esc(f.label)}</b>${f.text?`：${esc(f.text)}`:""}</li>`).join("")}</ul>`:""}
    <div style="color:#1e40af;font-size:13px;margin-top:6px">验收人已收到通知，到「审核中心」验收；通过后本横幅自动消失。</div>
    </div>`;
  }
  const conf={"退回修改":["#fef2f2","#dc2626","#991b1b","⚠️ 验收退回修改"],
    "待核实暂停发布":["#fffbeb","#d97706","#92400e","⏸ 待核实，暂停发布"],
    "撤销验收":["#fff7ed","#ea580c","#9a3412","↩ 验收已撤销，打回待验收"],
    "过审失效":["#fff7ed","#ea580c","#9a3412","↩ 过审失效，打回待验收"]}[rv.conclusion];
  const note=(rv.note||"").trim();
  const fallback={"撤销验收":"手动撤销验收，打回待验收，请处理后重新提交验收。",
    "过审失效":"过审后修改了标题/脚本/封面，验收失效，需重新验收。",
    "待核实暂停发布":"请核实相关事项后重新提交验收。",
    "退回修改":"请按验收意见修改后重新提交验收。"}[rv.conclusion];
  return `<div role="alert" style="background:${conf[0]};border:2px solid ${conf[1]};border-radius:12px;padding:14px 16px;margin:0 0 14px">
  <div style="font-size:18px;font-weight:800;color:${conf[2]}">${conf[3]}${fixes.length?` · ${fixes.length} 项需修改`:""}</div>
  <div style="color:${conf[2]};font-size:13px;margin:4px 0 8px">退回时间 ${esc(rv.created_at||"")} · 结论「${esc(rv.conclusion)}」 · 负责人 ${esc(topic.owner||"未指定")}${rv.reviewer?` · 验收人 ${esc(rv.reviewer)}`:""}</div>
  ${fixes.length?`<ul style="margin:6px 0;padding-left:20px;color:#7f1d1d;line-height:1.7">${fixes.map(f=>`<li><b>× ${esc(f.label)}</b>${f.text?`：${esc(f.text)}`:""}</li>`).join("")}</ul>`:""}
  ${note?`<div style="color:${conf[2]};line-height:1.7"><b>备注：</b>${esc(note)}</div>`:(fixes.length?"":`<div style="color:${conf[2]};line-height:1.7">${fallback}</div>`)}
  <div style="color:${conf[2]};font-size:13px;margin-top:6px">修改完成后点下面重新提交，验收人会收到通知；验收通过后本横幅自动消失。</div>
  <div class="row" style="margin-top:10px"><input id="rs_note_banner" placeholder="修改说明（选填，如：已改核心观点表述，成片链接已更新）" style="flex:1;min-width:220px">
  <button class="primary" style="font-size:15px;padding:9px 20px" onclick="resubmitReview(${topic.id},'rs_note_banner')">修改完成，重新提交验收 👉</button></div>
  </div>`;
}
function returnTag(c){
  const info=returnInfo(c);if(!info)return "";
  const {topic,rv,fixes,resub}=info;
  if(resub){
    const snote=(resub.note||"").trim();
    const ssum=snote.length>50?snote.slice(0,50)+"…":snote;
    return `<div class="meta"><a onclick="openDetail(${topic.id})" title="点击进详情看修改说明"
      style="display:inline-block;background:#dbeafe;color:#1d4ed8;border:1px solid #93c5fd;border-radius:8px;padding:3px 8px;font-weight:700;font-size:13px">🔄 已重新提交 ${(resub.created_at||"").slice(11,16)}${ssum?` · ${esc(ssum)}`:""} 👉</a></div>`;
  }
  const first=fixes.length?fixes[0].label+(fixes[0].text?"："+fixes[0].text:""):(rv.note||"").trim();
  const summary=first.length>70?first.slice(0,70)+"…":first;
  const label=rv.conclusion==="退回修改"?`被退回：${fixes.length}项需修改`
    :rv.conclusion==="待核实暂停发布"?"待核实暂停发布"
    :rv.conclusion==="撤销验收"?"验收已撤销":"过审失效";
  const yellow=rv.conclusion==="待核实暂停发布";
  return `<div class="meta"><a onclick="openDetail(${topic.id})" title="点击进详情看全部退回原因"
    style="display:inline-block;background:${yellow?"#fef3c7":"#fee2e2"};color:${yellow?"#92400e":"#b91c1c"};border:1px solid ${yellow?"#f59e0b":"#fca5a5"};border-radius:8px;padding:3px 8px;font-weight:700;font-size:13px">⚠️ ${label}${summary?` · ${esc(summary)}`:""} 👉</a></div>`;
}

async function fetchBench(id){await act(async()=>{const r=await api("/api/benchmark/fetch",{content_id:id});
  toast("已抓取对标数据：点赞"+fmtN(r.stats.digg)+" 评论"+fmtN(r.stats.comment)+" 转发"+fmtN(r.stats.share))},null)}
async function delContent(id,label,isTopic){
  const msg=isTopic?`删除选题「${label}」？它分发到各平台的内容、审核和发布记录会一起删除，不能恢复。`
                   :`删除「${label}」？它的审核、发布和数据记录会一起删除，不能恢复。`;
  if(!confirm(msg))return;
  await act(()=>api("/api/contents/delete",{id}),"已删除 "+label);
}
async function syncChild(pid,b){await act(()=>api("/api/sync",{parent_id:pid,board:b}),"已加入"+BOARDS[b][0])}

let wsFilter={q:"",board:"",stage:"",owner:"",scope:"week",shot:false}; // WS_WEEK_V1 默认本周（周三~下周二）
let wsGroupOpen={}; // WORKSHOP_WEEK_V1 加工中心按选题会分组的展开状态
function vWorkshop(){
  const workStages=["已确定","创作中","待审核","待修改","待发布"];
  let cs=contents().filter(c=>c.board==="topic"&&["已确定","创作中","待审核","待修改"].includes(c.stage));
  const topics=[];
  if(wsFilter.q)cs=cs.filter(c=>(c.title+c.code).includes(wsFilter.q));
  if(wsFilter.board)cs=cs.filter(c=>D.contents.some(x=>x.parent_id===c.id&&x.board===wsFilter.board));
  if(wsFilter.stage)cs=cs.filter(c=>c.stage===wsFilter.stage);
  if(wsFilter.owner)cs=cs.filter(c=>String(c.topic_owner_id)===wsFilter.owner||String(c.maker_owner_id)===wsFilter.owner||c.owner===wsFilter.owner);
  const stepDone=c=>DKEYS.filter(([k])=>((c.detail||{})[k]||"").trim()).length;
  const nextStep=c=>{const f=DKEYS.find(([k])=>!((c.detail||{})[k]||"").trim());return f?f[1]:"全部完成，去选题验收"};
  const byStage=st=>scopedTopics.filter(c=>c.stage===st).length;
  // WORKSHOP_WEEK_V1: 按选题会分组——归属取最近一次「敲定拍摄」的选题会（与审核中心口径一致）
  const meetById={};(D.meetings||[]).forEach(m=>meetById[m.id]=m);
  const topicMeeting={};
  (D.meeting_items||[]).filter(i=>i.decision==="敲定拍摄").forEach(i=>{
    const m=meetById[i.meeting_id];
    if(m&&(!topicMeeting[i.content_id]||(m.meet_date||"")>=(topicMeeting[i.content_id].meet_date||"")))
      topicMeeting[i.content_id]=m;});
  const meetKey=c=>topicMeeting[c.id]?String(topicMeeting[c.id].id):"none";
  // WS_WEEK_V1: 默认本周统计周（周三~下周二，按选题会日期），可切换全部
  const wkStart=weekStartWed(today()),wkEnd=addDays(wkStart,6);
  const inScope=c=>wsFilter.scope!=="week"||(topicMeeting[c.id]&&(topicMeeting[c.id].meet_date||"")>=wkStart&&(topicMeeting[c.id].meet_date||"")<=wkEnd);
  const scopedTopics=contents().filter(c=>c.board==="topic"&&inScope(c));
  cs=cs.filter(inScope);
  if(wsFilter.shot)cs=cs.filter(c=>!isShot(c));
  cs.sort((a,b)=>{
    const da=topicMeeting[a.id]?(topicMeeting[a.id].meet_date||""):"";
    const db=topicMeeting[b.id]?(topicMeeting[b.id].meet_date||""):"";
    if(da!==db)return db.localeCompare(da);
    return (a.code||"").localeCompare(b.code||"",undefined,{numeric:true});});
  const groupKeys=[];cs.forEach(c=>{const k=meetKey(c);if(!groupKeys.includes(k))groupKeys.push(k)});
  const filtering=!!(wsFilter.q||wsFilter.board||wsFilter.stage||wsFilter.owner||wsFilter.shot);
  const groupOpen=k=>wsGroupOpen[k]!==undefined?wsGroupOpen[k]:(filtering||k===groupKeys[0]);
  const groupHead=k=>{
    const rows=cs.filter(c=>meetKey(c)===k);
    const stageCnt=workStages.map(st=>[st,rows.filter(c=>c.stage===st).length]).filter(x=>x[1])
      .map(x=>x[0]+" "+x[1]).join(" · ");
    const m=k==="none"?null:meetById[k];
    const wk=m&&m.meet_date?weekStartWed(m.meet_date):"";
    const title=m?`📅 ${esc(m.meet_date||"")} 选题会选出`:"飞书历史已选（不计提醒）";
    const sub=m&&wk?`统计周 ${wk}（周三）~ ${addDays(wk,6)}（下周二） · `:"";
    const open=groupOpen(k);
    return `<div style="margin:16px 0 8px;padding:10px 14px;border:1px solid #c7d2fe;border-left:5px solid #4f46e5;border-radius:12px;background:linear-gradient(90deg,#eef2ff,#f8fafc);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
      <div><b style="font-size:15px">${title}</b> <span style="color:#475569;font-size:13px">${sub}共 ${rows.length} 条${stageCnt?" · "+stageCnt:""}</span></div>
      <button style="padding:4px 14px" onclick="wsGroupOpen['${k}']=${open?"false":"true"};render()">${open?"收起 ▲":"展开 ▼"}</button></div>`;};
  const shotCount=scopedTopics.filter(c=>!isShot(c)).length;
  const scopeLabel=wsFilter.scope==="week"?`本周（${wkStart} 周三 ~ ${wkEnd} 下周二）`:"全部";
  return `<h2>加工中心</h2>
  <p style="color:#64748b">按对标选题加工（不按平台重复）：拆解 → C老师观点 → 仿写 → 是否已拍摄 → 标题封面 → 备注，记录保存在选题本身，并自动同步到已分发的各平台内容。当前显示：<b>${scopeLabel}</b>。</p>
  <div class="row" style="margin:8px 0"><button class="${wsFilter.scope==="week"?"primary":""}" style="padding:7px 20px;${wsFilter.scope==="week"?"font-weight:800":""}" onclick="wsFilter.scope='week';render()">本周</button><button class="${wsFilter.scope!=="week"?"primary":""}" style="padding:7px 20px;${wsFilter.scope!=="week"?"font-weight:800":""}" onclick="wsFilter.scope='all';render()">全部</button><span style="color:#64748b;font-size:13px">统计周：周三 ~ 下周二</span></div>
  <div class="cards">${workStages.map(st=>st==="创作中"
    ?`<div class="card" onclick="wsFilter.shot=!wsFilter.shot;render()" title="点击只看待拍摄/取消"><b>${shotCount}</b><span>🎬 待拍摄${wsFilter.shot?"（筛选中）":""}</span></div>`
    :`<div class="card" onclick="wsFilter.stage='${st}';wsFilter.shot=false;render()"><b>${byStage(st)}</b><span>${({"已确定":"✅","待审核":"🔍","待修改":"✏️","待发布":"🚀"}[st]||"")} ${st}</span></div>`).join("")}</div>
  ${topics.length?`<div class="warn">有 ${topics.length} 条已敲定选题还没分发到平台：${topics.map(c=>`<a onclick="openDetail(${c.id})">${esc(c.code)} ${esc(c.title)}</a>`).join("、")}</div>`:""}
  <div class="panel"><div class="row">
    <input style="max-width:220px" placeholder="搜索标题/编号" value="${esc(wsFilter.q)}" oninput="wsFilter.q=this.value;render()">
    <select style="max-width:160px" onchange="wsFilter.board=this.value;render()"><option value="">全部分发状态</option>
      ${PLATFORMS.map(b=>`<option value="${b}" ${wsFilter.board===b?"selected":""}>${BOARDS[b][0]}</option>`).join("")}</select>
    <select style="max-width:160px" onchange="wsFilter.stage=this.value;render()"><option value="">全部加工阶段</option>
      ${workStages.map(st=>`<option ${wsFilter.stage===st?"selected":""}>${st}</option>`).join("")}</select>
    <select style="max-width:160px" onchange="wsFilter.owner=this.value;render()"><option value="">全部负责人（账号）</option>
      ${accounts().map(a=>`<option value="${a.id}" ${wsFilter.owner===String(a.id)?"selected":""}>${esc(a.display_name)}</option>`).join("")}</select>
    <span>共 ${cs.length} 条选题在加工</span></div>
  ${cs.length?cs.map((c,idx)=>{const src=c.parent_id?byId(c.parent_id):null;const done=stepDone(c);
    const k=meetKey(c);
    const head=(idx===0||meetKey(cs[idx-1])!==k)?groupHead(k):"";
    return head+`<div class="mrow"${groupOpen(k)?"":' style="display:none"'}>
    <div><b>${esc(c.code)}</b><br><span class="tag">${c.priority}</span></div>
    <div><span class="ttl">${esc(c.title)}</span> ${topicMeeting[c.id]?`<span class="tag">${esc(topicMeeting[c.id].meet_date||"")} 选题会选出</span>`:'<span class="tag" style="background:#fef3c7;color:#92400e">飞书历史已选（不计提醒）</span>'}
    ${(c.detail||{}).benchmark_url?`<a class="bench" href="javascript:void(0)" onclick="openBenchVideo(${c.id},'${esc(c.detail.benchmark_url)}')">▶ 对标视频</a>`:""}
    ${shotTag(c)}<div class="meta">成片：${finalLine(c)}</div>
    ${returnTag(c)}
    <div class="meta">已分发：${PLATFORMS.map(b=>{const ch=D.contents.find(x=>x.parent_id===c.id&&x.board===b);
      return ch?`<span class="dot" style="background:${BOARDS[b][1]}"></span>${BOARDS[b][0]}(${ch.stage})`:`<span style="color:#94a3b8">${BOARDS[b][0]}未分发</span>`}).join(" · ")}
    · ${dualLine(c)} · 拍摄 ${c.shoot_date||"未定"} · 发布 ${c.publish_date||"未定"}</div>
    ${progressBar(c)}</div>
    <div style="text-align:right"><span class="tag">${c.stage}</span><br>
    <button class="primary" style="margin-top:6px" onclick="openDetail(${c.id})">进入工作台 →</button>
    ${["已确定","创作中","待修改"].includes(c.stage)?`<br><button style="margin-top:6px;border-color:#2563eb;color:#1d4ed8;font-weight:700" onclick="submitForReview(${c.id})">${c.stage==="待修改"?"重新提交审核":"提交审核"} 👉</button>`
      :c.stage==="待审核"?`<br><span class="tag" style="background:#dbeafe;color:#1d4ed8;margin-top:6px;display:inline-block">已提交，等待验收</span>`:""}</div>
    </div>`}).join(""):"<p>暂无符合条件的内容。本周没有时可切换「全部」查看；或先开选题会敲定选题。</p>"}
  </div>`;
}

function vMeeting(){
  const open=D.meetings.find(m=>m.status==="待开");
  const items=open?D.meeting_items.filter(i=>i.meeting_id===open.id):[];
  const decided=items.filter(i=>i.decision);
  const shootList=decided.filter(i=>i.decision==="敲定拍摄").map(i=>byId(i.content_id)).filter(Boolean);
  const history=D.meetings.filter(m=>m.status==="已结束");
  const wdNames=["","周一","周二","周三","周四","周五","周六","周日"];
  const priOrd={P0:0,P1:1,P2:2,P3:3};
  let rows=items.map(i=>({i,c:byId(i.content_id)})).filter(x=>x.c);
  if(meetFilter.status==="pending")rows=rows.filter(x=>!x.i.decision||x.i.id===meetExpandId);
  if(meetFilter.status==="decided")rows=rows.filter(x=>x.i.decision);
  if(meetFilter.pri)rows=rows.filter(x=>x.c.priority===meetFilter.pri);
  if(meetFilter.q)rows=rows.filter(x=>(x.c.title+x.c.code).includes(meetFilter.q));
  rows.sort((a,b)=>(a.i.decision?1:0)-(b.i.decision?1:0)||priOrd[a.c.priority]-priOrd[b.c.priority]);
  const cnt=d=>items.filter(i=>i.decision===d).length;
  const pendingTopics=contents().filter(c=>c.stage==="待讨论"&&(c.board==="topic"||(c.board==="douyin"&&!c.parent_id))).length;
  let h="";
  if(open&&meetingFull){
    h+=`<div style="position:sticky;top:0;z-index:20;display:flex;justify-content:space-between;align-items:center;gap:12px;background:rgba(255,255,255,.96);border:1px solid #e2e8f0;border-radius:12px;padding:10px 16px;margin-bottom:14px;box-shadow:0 2px 10px rgba(15,40,80,.08)">
      <div><b style="font-size:18px">选题会进行中</b> <span style="color:#64748b">${esc(open.title)} · 已决定 ${decided.length}/${items.length} · 决定实时保存</span></div>
      <button onclick="openExitConfirm()" style="color:#b91c1c;border-color:#fecaca;font-size:15px;padding:8px 20px;white-space:nowrap">退出会议</button></div>`;
    if(exitConfirm){
      h+=`<div style="position:fixed;inset:0;z-index:60;background:rgba(15,23,42,.45);display:flex;align-items:center;justify-content:center;padding:20px">
        <div style="background:#fff;border-radius:14px;max-width:420px;width:100%;padding:24px;box-shadow:0 12px 40px rgba(0,0,0,.3)">
        <h3 style="margin:0 0 10px">有未保存的修改</h3>
        <p style="color:#475569;line-height:1.7;margin:0 0 18px">会议日期、参会人或补充纪要改了还没保存（选题决定已实时保存，不受影响）。保存后退出，还是不保存直接退出？</p>
        <div style="display:flex;gap:10px;justify-content:flex-end;flex-wrap:wrap">
          <button onclick="cancelExitMeeting()" style="font-size:15px;padding:9px 20px">取消，继续开会</button>
          <button onclick="discardExitMeeting()" style="font-size:15px;padding:9px 20px;color:#b91c1c;border-color:#fecaca">不保存直接退出</button>
          <button class="primary" onclick="exitMeeting(${open.id})" style="font-size:15px;padding:9px 20px">保存并退出</button>
        </div></div></div>`;
    }
  }else{
    h+=`<h2>选题会</h2>`;
    if(open)h+=`<div class="panel" style="border:2px solid #7c3aed;display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
      <div><b>本场选题会进行中</b> <span style="color:#64748b">${esc(open.title)} · 已决定 ${decided.length}/${items.length}，还剩 ${items.length-decided.length} 条</span></div>
      <button class="primary" style="font-size:16px;padding:10px 28px" onclick="meetingFull=true;exitConfirm=false;exitPending=null;meetingDraft=null;attendeeSel=null;render();window.scrollTo(0,0)">进入会议（整页）👉</button></div>`;
  }
  if(!open){
    h+=`<div class="panel"><h3>生成选题会</h3>
    <p style="color:#64748b">哪天开会哪天生成。生成后，选题库里 ${pendingTopics} 条待讨论选题会自动进入议程，逐条敲定，最后结束会议生成纪要。</p>
    <div class="grid3">
    <div><label>会议日期（默认今天）</label><input type="date" id="m_date" value="${new Date().toISOString().slice(0,10)}"></div>
    <div style="grid-column:span 2"><label>参会人（选现有账号，可多选）</label>${attendeeChips("new","",true)}</div></div>
    <p><button class="primary" style="font-size:16px;padding:10px 28px" onclick="createMeeting()">生成选题会</button></p></div>`;
  }else{
    h+=`<div class="panel"><h3>本场选题会：${open.meet_date}</h3>
    <div class="grid3">
    <div><label>会议日期</label><input type="date" id="m_date" value="${(meetingDraft&&meetingDraft.date)||open.meet_date}"></div>
    <div style="grid-column:span 2"><label>参会人（选现有账号，可多选）</label>${attendeeChips("m"+open.id,(meetingDraft&&meetingDraft.att)||open.attendees||"",false)}</div></div>
    <p><button onclick="saveMeetingDate(${open.id})">保存日期/参会人</button></p></div>`;
  }
  if(open){
    h+=`<div class="panel"><h3>本场议程：${esc(open.title)}（${open.meet_date}）</h3>
    <p>共 <b>${items.length}</b> 条 · 已决定 <b>${decided.length}</b>（敲定 ${cnt("敲定拍摄")} · 下周再议 ${cnt("下周再议")} · 暂缓 ${cnt("暂缓")} · 淘汰 ${cnt("淘汰")}）· 还剩 <b>${items.length-decided.length}</b></p>
    <div class="prog"><i style="width:${items.length?Math.round(decided.length/items.length*100):0}%"></i></div>
    ${items.length-decided.length?`<p><button onclick="bulkNextWeek(${open.id},${items.length-decided.length})">一键下周再议（未决定 ${items.length-decided.length} 条）</button> <span style="color:#64748b">没敲定/暂缓/淘汰的，一键全部下周再议，已决定的不动</span></p>`:""}
    <div class="mtoolbar"><div class="row">
      <input style="max-width:200px" placeholder="搜索标题/编号" value="${esc(meetFilter.q)}" oninput="meetFilter.q=this.value;render()">
      <select style="max-width:130px" onchange="meetFilter.status=this.value;render()">
        <option value="pending" ${meetFilter.status==="pending"?"selected":""}>只看待决定</option>
        <option value="all" ${meetFilter.status==="all"?"selected":""}>全部</option>
        <option value="decided" ${meetFilter.status==="decided"?"selected":""}>只看已决定</option></select>
      <select style="max-width:110px" onchange="meetFilter.pri=this.value;render()"><option value="">全部优先级</option>
        ${["P0","P1","P2","P3"].map(p=>`<option ${meetFilter.pri===p?"selected":""}>${p}</option>`).join("")}</select>
      <span style="color:#64748b">按优先级排序，点「对标视频」在本页弹窗播放</span>
    </div></div>`;
    if(!rows.length)h+=`<p>没有符合条件的选题。${items.length&&decided.length===items.length?'本场已全部决定，<a onclick="meetFilter.status=\'all\';render()">点这里查看全部并改决定</a>':""}</p>`;
    for(const {i,c} of rows){
      const sel=meetSel[i.id]||{};
      const bench=(c.detail||{}).benchmark_url;
      h+=`<div class="mrow ${i.decision?'done':''}">
      <div><b>${esc(c.code)}</b><br><span class="tag">${c.priority}</span></div>
      <div><span class="ttl">${esc(c.title)}</span> ${c.is_test?'<span class="tag test">测试</span>':""}
      ${bench?`<a class="bench" href="javascript:void(0)" onclick="openBenchVideo(${c.id},'${esc(bench)}')">▶ 对标视频</a> <button style="padding:2px 8px;font-size:13px" onclick="fetchBench(${c.id})">抓数据</button>`:'<span style="color:#b91c1c;font-size:13px">无对标链接</span>'}
      ${benchLine(c)?`<div class="meta">${benchLine(c)}</div>`:""}
      <div class="meta">${esc(c.type)} · 负责人 ${esc(c.owner||"—")} · ${esc(c.direction||"")} ${esc(c.audience||"")} · ${c.stage}${i.decision?` · <b>已决定：${i.decision}</b>`:""} · <button class="primary" style="padding:2px 10px" onclick="openDetail(${c.id})">进入工作台 →</button> <button style="padding:2px 8px;color:#b91c1c" onclick="delContent(${c.id},'${esc(c.code)} ${esc(c.title)}',${c.board==='topic'})">删除</button></div></div>
      <div class="mbtns">${["敲定拍摄","下周再议","暂缓","淘汰"].map(d=>
        `<button class="${i.decision===d?'sel':''}" onclick="decideNow(${i.id},'${d}')">${i.decision===d?'✓ ':''}${d}</button>`).join("")}</div>
      </div>`;
      if(i.decision==="敲定拍摄"&&meetExpandId===i.id){
        const childBoards=contents().filter(x=>x.parent_id===c.id).map(x=>x.board);
        h+=`<div style="border:1px solid #86efac;border-radius:10px;padding:12px;margin:-2px 0 10px;background:#f0fdf4"><div class="grid3">
        <div style="grid-column:1/-1"><b style="color:#15803d">✓ 已敲定拍摄，已分发 ${childBoards.length} 个平台</b> <span style="color:#64748b">下面可改负责人/日期/优先级/平台，改完点保存修改；决定本身已生效</span>${dualPickers("mi_"+i.id,c.topic_owner_id||defaultTopicId(),c.maker_owner_id||defaultMakerId(),true,c.review_owner_id||defaultReviewId())}</div>
        <div><label>拍摄日期</label><input type="date" id="mi_shoot_${i.id}" value="${c.shoot_date||nextWeekday(4)}"></div>
        <div><label>发布日期</label><input type="date" id="mi_pub_${i.id}" value="${c.publish_date||nextWeekday(1)}"></div>
        <div><label>优先级</label><select id="mi_pri_${i.id}">${["P0","P1","P2","P3"].map(p=>`<option ${c.priority===p?"selected":""}>${p}</option>`).join("")}</select></div>
        <div><label>分发平台</label><div class="row">${PLATFORMS.map(b=>`<label style="margin:0"><input type="checkbox" class="mi_sync_${i.id}" value="${b}" ${childBoards.includes(b)?"checked":""} style="width:auto"> ${BOARDS[b][0]}</label>`).join("")}</div></div></div>
        <p><button class="primary" onclick="saveKnockEdit(${i.id})">保存修改</button> <button onclick="meetExpandId=null;render()">收起</button></p></div>`;
      }
    }
    h+=`<label>会议补充纪要</label><textarea id="m_notes">${esc(meetingDraft&&meetingDraft.notes!=null?meetingDraft.notes:(open.notes||""))}</textarea>
    <p>${items.length-decided.length?`<button style="font-size:16px;padding:10px 28px" onclick="bulkNextWeek(${open.id},${items.length-decided.length})">一键下周再议（未决定 ${items.length-decided.length} 条）</button> `:""}<button class="primary" style="font-size:16px;padding:10px 28px" onclick="finishMeeting(${open.id})">结束会议并生成纪要</button>
    <span style="color:#64748b">${items.length-decided.length?`还有 ${items.length-decided.length} 条未决定，结束时会提醒确认，未决定的保持待讨论，下次选题会继续`:"议程已全部决定"}</span></p></div>
    <div class="panel"><h3>本周拍摄清单（${shootList.length} 条）</h3>${shootList.length?shootList.map(c=>`<p>🎬 ${c.shoot_date||"—"} <a onclick="openDetail(${c.id})">${esc(c.code)} ${esc(c.title)}</a> ${(c.detail||{}).benchmark_url?`<a class="bench" href="${esc(c.detail.benchmark_url)}" target="_blank" rel="noopener">对标↗</a>`:""} 负责人 ${esc(c.owner)} 发布 ${c.publish_date||"—"}</p>`).join(""):"<p>尚未敲定</p>"}</div>`;
  }
  if(!(open&&meetingFull)){
  // HISTORY_COLLAPSE_V1: 历史会议默认一行框，点击展开完整纪要，再点收起
  h+=`<div class="panel"><h3>历史会议</h3>${history.length?history.map(m=>{
    const mi=(D.meeting_items||[]).filter(i=>i.meeting_id===m.id);
    const dc=d=>mi.filter(i=>i.decision===d).length;
    const parseN=label=>{const mm=(m.minutes||"").match(new RegExp("【"+label+"】\\s*(\\d+)"));return mm?+mm[1]:0};
    const knock=mi.length?dc("敲定拍摄"):parseN("敲定拍摄");
    const nextW=mi.length?dc("下周再议"):parseN("下周再议");
    const hold=mi.length?dc("暂缓"):parseN("暂缓");
    const drop=mi.length?dc("淘汰"):parseN("淘汰");
    const openH=histOpenId===m.id;
    return `<div style="border:1px solid #e2e8f0;border-radius:12px;padding:10px 14px;margin:8px 0;cursor:pointer;background:${openH?"#f8fafc":"#fff"}" onclick="histOpenId=histOpenId===${m.id}?null:${m.id};render()">
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <b>${esc(m.meet_date||"")} ${esc(m.title||"选题会")}</b> ${m.is_test?'<span class="tag test">测试</span>':""}
    <span style="color:#64748b;font-size:13px">敲定 ${knock} · 下周再议 ${nextW} · 暂缓 ${hold} · 淘汰 ${drop}</span>
    <span style="margin-left:auto;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
    <button class="primary" style="padding:4px 14px" onclick="event.stopPropagation();reopenMeeting(${m.id})">重新编辑</button>
    <button style="padding:4px 14px;color:#b91c1c" onclick="event.stopPropagation();deleteMeeting(${m.id})">删除</button>
    <span style="color:#2563eb;font-size:13px;white-space:nowrap">${openH?"收起 ▲":"展开纪要 ▼"}</span></span></div>
    ${openH?`<pre style="margin-top:10px;cursor:text" onclick="event.stopPropagation()">${esc(m.minutes||"（无纪要）")}</pre>`:""}</div>`}).join(""):"<p>暂无</p>"}</div>`;
  const trash=(D.trash||[]).filter(t=>t.kind==="meeting");
  h+=`<div class="panel"><h3>删除记录（回收站）</h3>
  <p style="color:#64748b">删除的历史会议在这里，可以撤回删除恢复到历史会议；彻底删除后不能恢复。删除会议不影响已敲定选题和已分发内容。</p>
  ${trash.length?trash.map(t=>{const m=(t.payload||{}).meeting||{};const items=(t.payload||{}).items||[];
    const dc=d=>items.filter(i=>i.decision===d).length;
    const openT=trashOpenId===t.id;
    return `<div style="border:1px solid #e2e8f0;border-radius:12px;padding:10px 14px;margin:8px 0;cursor:pointer;background:${openT?"#f8fafc":"#fff"}" onclick="trashOpenId=trashOpenId===${t.id}?null:${t.id};render()">
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
    <b>${esc(m.meet_date||"")} ${esc(m.title||"选题会")}</b>
    <span style="color:#64748b;font-size:13px">敲定 ${dc("敲定拍摄")} · 下周再议 ${dc("下周再议")} · 暂缓 ${dc("暂缓")} · 淘汰 ${dc("淘汰")} · 删除时间：${esc(t.deleted_at||"")}</span>
    <span style="margin-left:auto;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
    <button class="primary" style="padding:4px 14px" onclick="event.stopPropagation();restoreMeeting(${t.id})">撤回删除/恢复</button>
    <button style="padding:4px 14px;color:#b91c1c" onclick="event.stopPropagation();purgeTrash(${t.id})">彻底删除</button>
    <span style="color:#2563eb;font-size:13px;white-space:nowrap">${openT?"收起 ▲":"展开纪要 ▼"}</span></span></div>
    ${openT?`<div class="meta" style="margin-top:8px">参会：${esc(m.attendees||"—")} · 议程 ${items.length} 条</div><pre style="margin-top:6px;cursor:text" onclick="event.stopPropagation()">${esc(m.minutes||"（无纪要）")}</pre>`:""}</div>`}).join("")
    :"<p>回收站是空的</p>"}</div>`;
  }
  return h;
}
async function reopenMeeting(id){if(!confirm("重新打开这场选题会编辑？改完决定后再次结束会议，纪要会重新生成。"))return;
  meetFilter.status="all";
  try{await api("/api/meeting/reopen",{meeting_id:id});meetingFull=true;exitConfirm=false;meetingDraft=null;attendeeSel=null;await load();window.scrollTo(0,0);toast("已重新打开，可修改决定")}
  catch(e){toast(e.message,true)}}
async function deleteMeeting(id){const m=D.meetings.find(x=>x.id===id);
  if(!confirm("删除这场历史会议「"+(m?m.title:id)+"」？\n只删会议和议程记录，不影响已敲定选题和已分发内容；删除后可在页面最下面的回收站撤回。"))return;
  await act(()=>api("/api/meetings/delete",{meeting_id:id}),"会议已删除，可在回收站撤回")}
async function restoreMeeting(trashId){await act(()=>api("/api/meetings/restore",{trash_id:trashId}),"已撤回删除，会议回到历史会议")}
async function purgeTrash(trashId){if(!confirm("彻底删除这条删除记录？彻底删除后不能恢复。"))return;
  await act(()=>api("/api/meetings/purge",{trash_id:trashId}),"已彻底删除")}
async function createMeeting(){
  if(!attendeesValue())return toast("请至少选择一位参会人",true);
  try{await api("/api/meeting/create",{meet_date:$("#m_date").value,attendees:attendeesValue()});
    meetingFull=true;exitConfirm=false;meetingDraft=null;attendeeSel=null;await load();window.scrollTo(0,0);toast("选题会已生成，议程已汇集待讨论选题")}
  catch(e){toast(e.message,true)}}
function meetingDirty(){
  // MEETING_EXIT_V1: 只看日期/参会人/补充纪要草稿；决定即时生效不算未保存
  if(!meetingFull||view!=="meeting"||!D)return false;
  const open=(D.meetings||[]).find(m=>m.status==="待开");if(!open)return false;
  const date=($("#m_date")||{}).value,notes=($("#m_notes")||{}).value;
  if(date!=null&&date!==open.meet_date)return true;
  if(notes!=null&&notes!==(open.notes||""))return true;
  const norm=t=>{const p=parseAttendees(t||"");return p.ids.slice().sort((a,b)=>a-b).join(",")+"|"+p.unknown.slice().sort().join(",")};
  if($("#m_att")&&norm(attendeesValue())!==norm(open.attendees||""))return true;
  return false}
function doExitPending(){
  const act=exitPending;exitPending=null;exitConfirm=false;meetingFull=false;meetingDraft=null;attendeeSel=null;
  if(!act||act.type==="exit"){view="meeting";render();window.scrollTo(0,0)}
  else if(act.type==="go")go(act.v,act.b);
  else if(act.type==="detail")openDetail(act.id);
  else if(act.type==="logout")logout()}
function openExitConfirm(action){
  if(!meetingDirty()){exitPending=action||{type:"exit"};doExitPending();return}
  meetingDraft={date:($("#m_date")||{}).value,att:attendeesValue(),notes:($("#m_notes")||{}).value};
  exitPending=action||{type:"exit"};exitConfirm=true;render()}
function cancelExitMeeting(){exitConfirm=false;exitPending=null;render()}
function discardExitMeeting(){doExitPending();toast("未保存的修改已丢弃，会议决定保留")}
async function exitMeeting(mid){
  // 保存并退出：日期/参会人/补充纪要草稿一并保存，失败则留在会议里
  const d=meetingDraft||{date:($("#m_date")||{}).value,att:attendeesValue(),notes:($("#m_notes")||{}).value};
  if(!(d.att||"").trim())return toast("请至少选择一位参会人",true);
  try{await api("/api/meeting/date",{meeting_id:mid,meet_date:d.date,attendees:d.att,notes:d.notes});
    const act=exitPending;exitPending=null;exitConfirm=false;meetingFull=false;meetingDraft=null;attendeeSel=null;
    await load();
    if(!act||act.type==="exit"){view="meeting";render();window.scrollTo(0,0)}
    else if(act.type==="go")go(act.v,act.b);
    else if(act.type==="detail")openDetail(act.id);
    else if(act.type==="logout")logout();
    toast("已保存，会议进度保留，下次继续")}
  catch(e){toast(e.message,true)}}
window.addEventListener("beforeunload",e=>{ // AUTOSAVE_V1 关页面先补发自动保存，不再拦人；冲突/存不了才提示
  if(meetingDirty()){e.preventDefault();e.returnValue="";return}
  if(detailDirty()&&(autoSaveConflict||!flushAutoSaveBeacon())){e.preventDefault();e.returnValue=""}});
async function saveMeetingDate(mid){
  if(!attendeesValue())return toast("请至少选择一位参会人",true);
  await act(()=>api("/api/meeting/date",{meeting_id:mid,meet_date:$("#m_date").value,attendees:attendeesValue()}),"会议日期/参会人已保存")}
function nextWeekday(wd){const d=new Date();let add=(wd-d.getDay()+7)%7;if(add===0)add=7;
  if(wd===1){const thu=(4-d.getDay()+7)%7||7;add=thu+4}
  d.setDate(d.getDate()+add);return d.toISOString().slice(0,10)}
async function decideNow(itemId,decision){
  // DECIDE_IMMEDIATE_V1: 点右侧决定按钮立即生效，无确认步骤
  const item=(D.meeting_items||[]).find(i=>i.id===itemId);if(!item)return;
  const c=byId(item.content_id);
  if(item.decision===decision){
    if(decision==="敲定拍摄"){meetExpandId=meetExpandId===itemId?null:itemId;render()}
    else toast("已决定："+decision+"（点其他决定可改）");
    return}
  const body={item_id:itemId,decision};
  if(decision==="敲定拍摄"){
    body.topic_owner_id=(c&&c.topic_owner_id)||defaultTopicId();
    body.maker_owner_id=(c&&c.maker_owner_id)||defaultMakerId();
    body.review_owner_id=(c&&c.review_owner_id)||defaultReviewId();
    body.shoot_date=(c&&c.shoot_date)||nextWeekday(4);
    body.publish_date=(c&&c.publish_date)||nextWeekday(1);
    body.priority=c?c.priority:"P1";body.sync_targets=PLATFORMS.slice();
  }
  if(decision==="暂缓"||decision==="淘汰"){
    const reason=prompt(decision+"原因（必填）：","");
    if(reason===null)return;
    if(!reason.trim())return toast(decision+"必须填写原因",true);
    body.reason=reason.trim();
  }
  await act(async()=>{await api("/api/meeting/decide",body);
    meetExpandId=decision==="敲定拍摄"?itemId:null},"已决定："+decision+(c?" "+c.code:""));
}
async function saveKnockEdit(itemId){
  const body={item_id:itemId,decision:"敲定拍摄",
    topic_owner_id:pickSel["mi_"+itemId+"_topic"],maker_owner_id:pickSel["mi_"+itemId+"_maker"],review_owner_id:pickSel["mi_"+itemId+"_review"],
    shoot_date:$("#mi_shoot_"+itemId).value,publish_date:$("#mi_pub_"+itemId).value,priority:$("#mi_pri_"+itemId).value,
    sync_targets:[...document.querySelectorAll(".mi_sync_"+itemId+":checked")].map(x=>x.value)};
  await act(()=>api("/api/meeting/decide",body),"修改已保存");
}
function unconfirmedSel(id){return []}
async function bulkNextWeek(id,n){
  // MEETING_NEXTWEEK_V1
  const unc=unconfirmedSel(id);
  if(unc.length&&!confirm(`⚠️ 有${unc.length}条已选未确认：${unc.join("、")}。\n它们还没点「确认」按钮，一键下周再议会把它们也设为下周再议。\n请先取消、去点确认；只有确定不要这些决定时，才点确定继续。`))return;
  if(!confirm(`把未决定的 ${n} 条一键设为「下周再议」吗？已敲定/暂缓/淘汰的不动，未决定的保持待讨论，下次选题会继续。`))return;
  try{const r=await api("/api/meeting/next-week",{meeting_id:id});meetSel={};await load();toast(`已一键下周再议 ${r&&r.count!=null?r.count:n} 条`)}
  catch(e){toast(e.message,true)}}
async function finishMeeting(id){
  // MEETING_END_V1: 未决定只提醒不阻断
  const pending=(D.meeting_items||[]).filter(i=>i.meeting_id===id&&!i.decision).length;
  const uncF=unconfirmedSel(id);
  if(uncF.length&&!confirm(`⚠️ 有${uncF.length}条已选未确认：${uncF.join("、")}。\n它们还没点「确认」按钮，结束会议后仍是未决定。\n请先取消、去点确认；确定放弃这些决定才点确定继续。`))return;
  if(pending&&!confirm(`还有${pending}条未决定，确定结束吗？未决定的保持待讨论，下次选题会继续。`))return;
  try{const r=await api("/api/meeting/finish",{meeting_id:id,notes:$("#m_notes").value});
    meetingFull=false;exitConfirm=false;exitPending=null;meetingDraft=null;attendeeSel=null;await load();window.scrollTo(0,0);
    toast(r&&r.pending?`会议结束，纪要已生成（未决定 ${r.pending} 条，下次继续）`:"会议结束，纪要已生成")}
  catch(e){toast(e.message,true)}}
let reviewSel={content_id:"",gate:"final"};
const ACCEPTANCE=[
["一、内容质量",[["01","核心观点","看完能用一句话概括主张，举例和结论都围绕这一主张展开。"],
["02","内容逻辑","提问有回应，观点有解释，前后无矛盾，删去重复或跑题的段落。"],
["03","黄金前三秒","前3秒点出具体问题、反差或看点，观众能判断继续看会得到什么。"],
["04","内容合规性","无夸大承诺或违规引流。学生姓名、正脸、成绩等已获授权或做遮挡。"]]],
["二、拍摄质量",[["05","画面清晰度","人物面部对焦稳定，展示教材或板书时，手机全屏能看清关键文字。"],
["06","光线与色彩","面部明暗适中，肤色自然，切换镜头时亮度和色温无明显跳变。"],
["07","人物形象","衣着整洁，表情和手势与讲解内容一致，无明显分散注意力的小动作，无扭曲画面。"],
["08","口播表现","发音清楚，英文示范可听清，停顿自然，无明显卡顿、口误或读稿感。"],
["09","收音质量","用手机外放能听清每句话，人声忽大忽小、爆音、回声或杂音均已处理。"]]],
["三、后期制作",[["10","剪辑节奏","无多余停顿、重复镜头或突兀跳切。剪切处不吞字，结尾不截断尾音。"],
["11","字幕质量","中英文拼写、数字及断句正确，字幕与口播同步，未被平台按钮遮挡。"],
["12","素材使用","插图、教材画面与讲解对应，并且无扭曲。"],
["13","音乐与音效","配乐不盖过人声，音效不打断讲解，开头和结尾无突兀起停。"],
["14","视觉包装","字体、配色和标识符合账号样式，重点标注准确，特效不遮挡讲解内容。"]]],
["四、封面与标题",[["15","封面与标题","标题点明看点，成片兑现标题承诺。各平台缩略图中关键文字清晰、完整。"]]]];
const ACC_FLAT=ACCEPTANCE.flatMap(([g,items])=>items.map(([no,name,desc])=>({group:g,no,name,desc})));
let accSel={},accNotes={},reviewBoard="";
let reviewMeeting="",reviewDoneMonth="",reviewDoneQ="",reviewDoneExpand=false;
let accGroupOpen={}; // ACCEPTED_WEEK_V1 已验收按选题会周分组展开状态
let reviewOpenId=null; // REVIEW_COLLAPSE_V1 待验收展开的那一条（默认全折叠）
function setReviewDoneQ(el){reviewDoneQ=el.value;reviewDoneExpand=false;render();const n=document.querySelector("#rv_done_q");if(n){n.focus();try{n.setSelectionRange(n.value.length,n.value.length)}catch(e){}}}
let metricFilter="all",metricOpen=null,metricTouched=false;
let pubFilter={status:"",meeting:"",owner:"",q:""},pubOpen=null;
let pubGroupOpen={}; // PUBLISH_WEEK_V1 发布与数据按选题会周分组展开状态（默认全折叠）
let overviewGroupOpen={}; // OVERVIEW_WEEK_V1 数据总览按统计周分组展开状态（默认全折叠）
function togglePubTopic(id){pubOpen=(pubOpen===id?null:id);render()}
function goOverdueMetric(topicId,metricId){
  view="publish";detailId=null;
  pubFilter={status:"",meeting:"",owner:"",q:""};pubOpen=topicId;pubGroupOpen={};
  metricFilter="all";metricTouched=true;metricOpen=metricId;render(); // READ_SYNC_V1: 已读节点也要能打开补录表单
  setTimeout(()=>{const el=document.querySelector("#mt_form_"+metricId)
    ||document.querySelector("#pub_detail_"+topicId);
    if(el)el.scrollIntoView({behavior:"smooth",block:"center"})},60);}
function goPendingPublish(topicId){
  pubFilter={status:"待发布",meeting:"",owner:"",q:""};pubOpen=topicId;pubGroupOpen={};render();
  setTimeout(()=>{const el=document.querySelector("#pub_detail_"+topicId);
    if(el)el.scrollIntoView({behavior:"smooth",block:"center"})},60);}
function setPubQ(el){pubFilter.q=el.value;pubGroupOpen={};render();const n=document.querySelector("#pub_q");if(n){n.focus();try{n.setSelectionRange(n.value.length,n.value.length)}catch(e){}}}
function toggleMetric(id){metricTouched=true;metricOpen=(metricOpen===id?null:id);render()}
function toggleReview(id){const prev=reviewOpenId;if(prev===id){reviewOpenId=null;render();setTimeout(()=>{const r=document.getElementById("reviewRow_"+id);if(r)r.scrollIntoView({behavior:"smooth",block:"center"})},50);return}reviewOpenId=id;reviewSel.content_id=id;if(prev!==id){accSel={};accNotes={}}render();setTimeout(()=>{const el=document.getElementById("accPanel");if(el)el.scrollIntoView({behavior:"smooth",block:"start"})},50)}
function accToggle(no,val){if(accSel[no]===val)delete accSel[no];else accSel[no]=val;render()}
function accAllPass(){ACC_FLAT.forEach(x=>accSel[x.no]="通过");render()}
function accClear(){accSel={};accNotes={};render()}
function vReview(){
  if(!canReview())return vReviewNoPerm(); // REVIEW_PERM_V1
  // 选题会归属：meeting_items 里 decision=敲定拍摄 的选题，归到该次选题会（多次敲定取最近一次）
  const meetById={};D.meetings.forEach(m=>meetById[m.id]=m);
  const knockedByMeeting={},topicMeeting={};
  D.meeting_items.filter(i=>i.decision==="敲定拍摄").forEach(i=>{
    (knockedByMeeting[i.meeting_id]=knockedByMeeting[i.meeting_id]||new Set()).add(i.content_id);
    const m=meetById[i.meeting_id];
    if(m&&(!topicMeeting[i.content_id]||(m.meet_date||"")>=(topicMeeting[i.content_id].meet_date||"")))
      topicMeeting[i.content_id]=m;});
  const meetOpts=D.meetings.filter(m=>knockedByMeeting[m.id]&&knockedByMeeting[m.id].size)
    .sort((a,b)=>(b.meet_date||"").localeCompare(a.meet_date||""));
  if(reviewMeeting&&reviewMeeting!=="none"&&!meetOpts.some(m=>String(m.id)===reviewMeeting))reviewMeeting="";
  const inWeek=x=>!reviewMeeting?true
    :reviewMeeting==="none"?!topicMeeting[x.id]
    :!!(knockedByMeeting[reviewMeeting]&&knockedByMeeting[reviewMeeting].has(x.id));
  const srcTag=x=>topicMeeting[x.id]
    ?`<span class="tag">${esc(topicMeeting[x.id].meet_date||"")} 选题会</span>`
    :'<span class="tag" style="background:#fef3c7;color:#92400e">飞书历史已选（不计提醒）</span>';
  const queueAll=contents().filter(c=>c.board==="topic"&&c.stage==="待审核"); // 只有加工中心提交审核后才进审核中心
  const queue=queueAll.filter(inWeek);
  const c=queue.find(x=>x.id===reviewOpenId)||null;
  const submitAt=x=>{const rv=D.reviews.filter(r=>r.content_id===x.id&&["提交审核","重新提交验收"].includes(r.conclusion)).sort((a,b)=>b.id-a.id)[0];return rv?rv.created_at:(x.updated_at||"")};
  const accFormHtml=(()=>{if(!c)return "";let f="";
    const vals=Object.values(accSel);
    const nPass=vals.filter(v=>v==="通过").length,nFix=vals.filter(v=>v==="需修改").length,nNa=vals.filter(v=>v==="不适用").length;
    f+=`<div class="panel" id="accPanel" style="margin:8px 0 12px;border:2px solid #93c5fd"><h3>选题验收：${esc(c.code)} ${esc(c.title)} <span class="tag">${c.stage}</span> <button style="float:right;padding:4px 14px" onclick="toggleReview(${c.id})">收起 ▲</button></h3><div class="meta">${dualLine(c)} · 已分发：${distributedBoards(c.id).length?distributedBoards(c.id).map(b=>BOARDS[b][0]).join("、"):"未分发"}</div>${returnTag(c)}
    ${(c.detail||{}).benchmark_url?`<p><a class="bench" href="javascript:void(0)" onclick="openBenchVideo(${c.id},'${esc(c.detail.benchmark_url)}')">▶ 本页播放对标视频</a> <a class="bench" href="${esc(c.detail.benchmark_url)}" target="_blank" rel="noopener">新页面↗</a> ${benchLine(c)}</p>`:""}
    <p>成片（先点开完整看一遍，再逐项评）：${finalLine(c)}</p>
    <p>当前脚本：</p><pre>${esc((c.detail||{}).script||"（空）")}</pre>
    <p style="color:#64748b"><span id="accForm"></span>《短视频发布标准 · 成片验收表 V1.0》：完整播放导出的成片，再用手机预览封面与标题。每项 ✓通过、×需修改、—不适用（再点可取消）。</p>
    <div class="row"><b>已评 ${vals.length}/15</b><span>✓通过 ${nPass}</span><span style="color:#b91c1c">×需修改 ${nFix}</span><span>—不适用 ${nNa}</span>
    <button class="primary" style="font-size:13px;padding:4px 14px" onclick="accAllPass()">✓ 一键全部通过</button> <button style="font-size:13px;padding:4px 14px;color:#b91c1c;border-color:#fca5a5" onclick="accClear()">↩ 一键撤销</button></div>
    <div class="prog"><i style="width:${Math.round(vals.length/15*100)}%"></i></div>`;
    for(const [group,items] of ACCEPTANCE){
      f+=`<h4 style="margin:16px 0 4px">${group}</h4>`;
      for(const [no,name,desc] of items){
        const sel=accSel[no];
        f+=`<div style="border:1px solid ${sel==="需修改"?"#fecaca":"#e2e8f0"};border-radius:10px;padding:10px;margin:8px 0">
        <div class="row" style="justify-content:space-between"><span><b>${no} ${name}</b> <span style="color:#64748b">${desc}</span></span>
        <span class="mbtns">
          <button class="${sel==="通过"?"sel":""}" onclick="accToggle('${no}','通过')">✓ 通过</button>
          <button class="${sel==="需修改"?"sel":""}" style="${sel==="需修改"?"background:#b91c1c;border-color:#b91c1c;color:#fff":""}" onclick="accToggle('${no}','需修改')">× 需修改</button>
          <button class="${sel==="不适用"?"sel":""}" onclick="accToggle('${no}','不适用')">— 不适用</button>
        </span></div>
        ${sel==="需修改"?`<label>修改说明（必填）</label><input value="${esc(accNotes[no]||"")}" oninput="accNotes['${no}']=this.value" placeholder="哪里要改、怎么改">`:""}
        </div>`;
      }
    }
    f+=`<label>发布结论</label><select id="r_conclusion" style="max-width:260px">
      <option ${nFix?"disabled":""}>通过可发布</option><option ${nFix?"selected":""}>退回修改</option><option>待核实暂停发布</option></select>
      ${nFix?'<span style="color:#b91c1c">有×需修改项，不能选通过可发布</span>':""}
    <label>备注</label><input id="r_note">
    <div class="sticky"><button class="primary" style="font-size:16px;padding:10px 28px" onclick="submitReview(${c.id})">提交选题验收</button>
    <span style="color:#64748b">通过后抖音/视频号/小红书子内容同步待发布；公众号不受影响</span></div></div>`;
    return f;})();
  let h=`<h2>审核中心（视频选题验收）</h2>
  <p style="color:#64748b">只有视频需要审核，按对标选题验收一次，抖音/视频号/小红书同步结论；公众号不审核。</p>
  <div class="panel"><div class="row"><b>按选题会筛选</b>
  <select style="max-width:340px" onchange="reviewMeeting=this.value;reviewOpenId=null;accSel={};accNotes={};render()">
    <option value="" ${!reviewMeeting?"selected":""}>全部选题会</option>
    ${meetOpts.map(m=>`<option value="${m.id}" ${reviewMeeting===String(m.id)?"selected":""}>${esc(m.meet_date||"")} 选题会（敲定${knockedByMeeting[m.id].size}条）</option>`).join("")}
    <option value="none" ${reviewMeeting==="none"?"selected":""}>飞书历史已选（不计提醒）</option>
  </select>
  <span style="color:#64748b">${reviewMeeting?"只看该次选题会敲定的选题，待验收与已验收同步筛选":"显示全部选题，每条标注所属选题会"}</span>
  </div></div>
  <div class="panel"><h3>待验收选题（${queue.length}）</h3>
  ${queue.length?queue.map(x=>{const open=c&&x.id===c.id;
    return `<div id="reviewRow_${x.id}" onclick="toggleReview(${x.id})" title="${open?"点击收起验收表":"点击展开验收表"}" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:8px 10px;margin:6px 0;border-radius:12px;cursor:pointer;${open?"border:2px solid #2563eb;background:#eff6ff;box-shadow:0 0 0 3px #bfdbfe":"border:1px solid #e2e8f0;background:#fff"}">
    <b>${esc(x.code)}</b><span class="tag">${x.priority}</span>
    <span class="ttl">${esc(x.title)}</span>
    <span class="meta" style="margin:0">${dualLine(x)} · ${srcTag(x)} · 提交 ${esc(submitAt(x)||"—")}</span>
    <span style="margin-left:auto;white-space:nowrap"><span class="tag">${x.stage}</span>
    <button class="primary" style="padding:4px 14px" onclick="event.stopPropagation();toggleReview(${x.id})">${open?"收起 ▲":"去验收 👉"}</button></span></div>`
    +(open?accFormHtml:"")}).join("")
    :(reviewMeeting?"<p>该选题会下暂无待验收选题（可能已全部验收，见下方已验收区）。</p>":"<p>暂无待验收选题。流程：加工中心填成片链接并点「提交审核」后，选题才会出现在这里做15项成片验收；通过后视频平台同步待发布。</p>")}</div>
  ${(()=>{const rvOf=x=>D.reviews.filter(r=>r.content_id===x.id&&r.gate==="final").sort((a,b)=>b.id-a.id)[0];
    const doneAll=contents().filter(c=>c.board==="topic"&&["待发布","已发布","待复盘","已完成"].includes(c.stage)).filter(inWeek)
      .sort((a,b)=>{const ra=rvOf(a),rb=rvOf(b);
        return ((rb&&rb.created_at)||"").localeCompare((ra&&ra.created_at)||"")||b.id-a.id});
    const months=[...new Set(doneAll.map(x=>{const rv=rvOf(x);return rv?(rv.created_at||"").slice(0,7):""}).filter(Boolean))].sort().reverse();
    if(reviewDoneMonth&&!months.includes(reviewDoneMonth))reviewDoneMonth="";
    const q=reviewDoneQ.trim().toLowerCase();
    const done=doneAll.filter(x=>{const rv=rvOf(x);
      return (!reviewDoneMonth||(rv&&(rv.created_at||"").slice(0,7)===reviewDoneMonth))
        &&(!q||x.title.toLowerCase().includes(q)||x.code.toLowerCase().includes(q))});
    // ACCEPTED_WEEK_V1: 按选题会统计周分组，最新周在上，未归属最后
    const meetKey=x=>topicMeeting[x.id]?String(topicMeeting[x.id].id):"none";
    done.sort((a,b)=>{const da=topicMeeting[a.id]?(topicMeeting[a.id].meet_date||""):"";
      const db=topicMeeting[b.id]?(topicMeeting[b.id].meet_date||""):"";
      if(da!==db)return db.localeCompare(da);
      const ra=rvOf(a),rb=rvOf(b);
      return ((rb&&rb.created_at)||"").localeCompare((ra&&ra.created_at)||"")||b.id-a.id});
    const shown=reviewDoneExpand?done:done.slice(0,20);
    const accGroupKeys=[];shown.forEach(x=>{const k=meetKey(x);if(!accGroupKeys.includes(k))accGroupKeys.push(k)});
    const accFiltering=!!(reviewDoneMonth||q||reviewMeeting);
    const accOpen=k=>accGroupOpen[k]===true; // REVIEW_COLLAPSE_V1 默认全折叠
    const accHead=k=>{const rows=shown.filter(x=>meetKey(x)===k);
      const m=k==="none"?null:meetById[k];
      const wk=m&&m.meet_date?weekStartWed(m.meet_date):"";
      const title=m?`📅 ${esc(m.meet_date||"")} 选题会选出`:"飞书历史已选（不计提醒）";
      const sub=m&&wk?`统计周 ${wk}（周三）~ ${addDays(wk,6)}（下周二） · `:"";
      const open=accOpen(k);
      return `<div onclick="accGroupOpen['${k}']=${open?"false":"true"};render()" title="点击${open?"收起":"展开"}" style="margin:14px 0 8px;padding:10px 14px;border:1px solid #86efac;border-left:5px solid #16a34a;border-radius:12px;background:linear-gradient(90deg,#dcfce7,#f0fdf4);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;cursor:pointer">
      <div><b style="font-size:15px;color:#15803d">${title}</b> <span style="color:#475569;font-size:13px">${sub}共 ${rows.length} 条已验收</span></div>
      <button style="padding:4px 14px" onclick="event.stopPropagation();accGroupOpen['${k}']=${open?"false":"true"};render()">${open?"收起 ▲":"展开 ▼"}</button></div>`};
    return `<div class="panel" style="background:#f0fdf4;border:2px solid #22c55e"><h3 style="color:#15803d">✓ 已验收选题（${done.length}${done.length!==doneAll.length?" / 共"+doneAll.length:""}）</h3>
    <div class="row" style="margin-bottom:8px">
      <select style="max-width:200px" onchange="reviewDoneMonth=this.value;reviewDoneExpand=false;render()">
        <option value="" ${!reviewDoneMonth?"selected":""}>全部验收月份</option>
        ${months.map(mo=>`<option value="${mo}" ${reviewDoneMonth===mo?"selected":""}>${mo} 验收</option>`).join("")}
      </select>
      <input id="rv_done_q" style="max-width:220px" placeholder="搜索已验收标题/编号" value="${esc(reviewDoneQ)}" oninput="setReviewDoneQ(this)">
      <span style="color:#64748b">按验收时间倒序${reviewDoneExpand?"":"，默认只显示最近20条"}</span>
    </div>
    ${shown.length?shown.map((x,idx)=>{const rv=rvOf(x);const k=meetKey(x);const head=(idx===0||meetKey(shown[idx-1])!==k)?accHead(k):"";
      const kids=D.contents.filter(k=>k.parent_id===x.id);
      return head+`<div class="mrow" style="background:#dcfce7;border:1px solid #86efac${accOpen(k)?"":";display:none"}"><div><b>${esc(x.code)}</b><br><span class="tag">${x.priority}</span></div>
      <div><span class="ttl">${esc(x.title)}</span> <span class="tag" style="background:#16a34a;color:#fff;font-weight:700">✓ 已验收</span>
      <div class="meta">验收结论：${rv?esc(rv.conclusion)+" · "+rv.created_at:"—"} · 当前阶段：${x.stage} · ${srcTag(x)}</div>
      <div class="meta">${PLATFORMS.map(b=>{const ch=kids.find(k=>k.board===b);
        return ch?`<span class="dot" style="background:${BOARDS[b][1]}"></span>${BOARDS[b][0]}：${ch.stage}`:`<span style="color:#94a3b8">${BOARDS[b][0]}未分发</span>`}).join(" · ")}</div></div>
      <div style="text-align:right"><button class="primary" onclick="openDetail(${x.id})">详情 👉</button></div></div>`}).join("")
      :"<p>暂无符合条件的已验收选题</p>"}
    ${done.length>20?`<p><button onclick="reviewDoneExpand=!reviewDoneExpand;render()">${reviewDoneExpand?"收起，只看最近20条":"展开全部 "+done.length+" 条"}</button></p>`:""}
    </div>`})()}`;
  return h;
}
// BADGE_WORKSHOP_V1: 加工中心/详情「提交审核」——没填成片链接先引导去填，填了推进待审核并通知审核负责人
async function submitForReview(id){
  if(view==="detail"&&detailId===id){clearTimeout(autoSaveT);
    if(detailDirty()&&!(await performSaveDetail(id,true)))
      return toast("自动保存还没成功，请先点「保存档案」保存后再提交审核",true)} // AUTOSAVE_V1
  const c=byId(id);if(!c)return;
  const inp=document.querySelector("#d_final_url");
  if(!((c.detail||{}).final_url||"").trim()){
    toast("请先填成片链接（夸克/百度网盘）并保存，再提交审核",true);
    if(view!=="detail")openDetail(id);
    setTimeout(()=>{const el=document.querySelector("#d_final_url");
      if(el){el.scrollIntoView({behavior:"smooth",block:"center"});el.focus()}},80);
    return}
  if(!confirm("确认提交审核「"+c.code+" "+c.title+"」？提交后进入待审核，审核负责人会收到通知。"))return;
  await act(()=>api("/api/reviews/submit-for-review",{content_id:id}),
    "已提交审核，审核负责人已收到通知 🔔")}
async function resubmitReview(id,inputId){
  if(view==="detail"){clearTimeout(autoSaveT);
    if(detailDirty()&&!(await performSaveDetail(detailId,true)))
      return toast("自动保存还没成功，请先点「保存档案」保存后再重新提交",true)} // AUTOSAVE_V1
  const note=((document.querySelector("#"+inputId)||{}).value||"").trim();
  if(!confirm("确认修改完成，重新提交验收？验收人会收到通知。"))return;
  await act(()=>api("/api/reviews/resubmit",{content_id:id,note}),"已重新提交验收，验收人已收到通知 🔔")}
async function revokeReview(id){if(!confirm("撤销这条选题的验收？它会回到审核中心待验收，视频平台同步退回。"))return;
  await act(()=>api("/api/reviews/revoke",{content_id:id}),"已撤销验收，已打回待验收")}
async function submitReview(cid){
  if(Object.keys(accSel).length<15)return toast("验收表15项必须逐项评定（已评"+Object.keys(accSel).length+"/15）",true);
  const items=ACC_FLAT.map(x=>({name:x.no+" "+x.name,group:x.group,result:accSel[x.no],issue:accNotes[x.no]||"",suggestion:accNotes[x.no]||""}));
  const bad=items.find(x=>x.result==="需修改"&&!x.suggestion.trim());
  if(bad)return toast("「"+bad.name+"」选了×，必须填修改说明",true);
  if($("#r_conclusion").value==="通过可发布"&&items.some(x=>x.result==="需修改"))
    return toast("有×需修改项，结论不能选通过可发布",true);
  await act(async()=>{await api("/api/reviews",{content_id:cid,gate:"final",items,conclusion:$("#r_conclusion").value,note:$("#r_note").value});
    accSel={};accNotes={};reviewOpenId=null},"选题验收已提交");
}
function vPublish(){
  const t=today();
  const PNAME={douyin:"抖音视频",channels:"微信视频号",xhs:"小红书视频",wechat:"微信公众号"};
  const allTopics=contents().filter(c=>c.board==="topic"&&["已确定","创作中","待审核","待修改","待拍摄/制作","待发布","已发布","待复盘","已完成"].includes(c.stage));
  const childOf=(tid,b)=>D.contents.find(c=>c.parent_id===tid&&c.board===b);
  const pubOf=cid=>D.publications.filter(p=>p.content_id===cid&&p.status!=="已撤回").sort((a,b)=>b.id-a.id)[0];
  const latestData=pid=>{const ms=D.metrics.filter(m=>m.publication_id===pid&&m.recorded_at).sort((a,b)=>b.id-a.id);
    return ms.length?(ms[0].data||{}):{}};
  const approvedOf=x=>{const rv=D.reviews.filter(r=>r.content_id===x.id&&r.gate==="final").sort((a,b)=>b.id-a.id)[0];
    return !!(rv&&rv.conclusion==="通过可发布")};
  const pubsOf=x=>PLATFORMS.map(b=>{const ch=childOf(x.id,b);return {b,ch,pub:ch?pubOf(ch.id):null}});
  const isPublished=x=>x.stage!=="待发布"&&(["已发布","待复盘","已完成"].includes(x.stage)||pubsOf(x).some(o=>o.pub&&o.pub.status==="已发布")); // UNPUBLISH_V1
  const statusOf=x=>isPublished(x)?"已发布":x.stage==="待发布"?"待发布":!approvedOf(x)?"未验收":"计划中";
  const matchStatus=(x,st)=>!st?true:st==="已发布"?isPublished(x)
    :st==="待发布"?x.stage==="待发布"
    :st==="未验收"?!approvedOf(x)&&!isPublished(x)
    :st==="计划中"?pubsOf(x).some(o=>o.pub&&o.pub.status==="计划")&&!isPublished(x):true;
  // 选题会归属（与审核中心一致：敲定拍摄归该次选题会，多次取最近）
  const meetById={};D.meetings.forEach(m=>meetById[m.id]=m);
  const knockedByMeeting={},topicMeeting={};
  D.meeting_items.filter(i=>i.decision==="敲定拍摄").forEach(i=>{
    (knockedByMeeting[i.meeting_id]=knockedByMeeting[i.meeting_id]||new Set()).add(i.content_id);
    const m=meetById[i.meeting_id];
    if(m&&(!topicMeeting[i.content_id]||(m.meet_date||"")>=(topicMeeting[i.content_id].meet_date||"")))
      topicMeeting[i.content_id]=m;});
  const meetOpts=D.meetings.filter(m=>knockedByMeeting[m.id]&&knockedByMeeting[m.id].size)
    .sort((a,b)=>(b.meet_date||"").localeCompare(a.meet_date||""));
  if(pubFilter.meeting&&pubFilter.meeting!=="none"&&!meetOpts.some(m=>String(m.id)===pubFilter.meeting))pubFilter.meeting="";
  const owners=[...new Set([...ownerNames(),...allTopics.map(c=>c.owner).filter(Boolean)])];
  const q=pubFilter.q.trim().toLowerCase();
  const topics=allTopics.filter(x=>matchStatus(x,pubFilter.status)
    &&(!pubFilter.meeting?true:pubFilter.meeting==="none"?!topicMeeting[x.id]
      :!!(knockedByMeeting[pubFilter.meeting]&&knockedByMeeting[pubFilter.meeting].has(x.id)))
    &&(!pubFilter.owner||String(x.topic_owner_id)===pubFilter.owner||String(x.maker_owner_id)===pubFilter.owner||x.owner===pubFilter.owner)
    &&(!q||x.title.toLowerCase().includes(q)||x.code.toLowerCase().includes(q)))
    .sort((a,b)=>{const rank=x=>({"已发布":0,"待发布":1,"计划中":2,"未验收":3}[statusOf(x)]??4);
      const da=topicMeeting[a.id]?(topicMeeting[a.id].meet_date||""):"";
      const db=topicMeeting[b.id]?(topicMeeting[b.id].meet_date||""):"";
      if(da!==db)return db.localeCompare(da);
      return rank(a)-rank(b)||b.id-a.id});
  const countOf=st=>allTopics.filter(x=>matchStatus(x,st)).length;
  // 数据任务 helpers
  const MF_LABEL=Object.fromEntries(MFIELDS);
  const fieldsFor=b=>b==="wechat"?["exposure","reads","wow","favorites","shares","consultations"]
    :["exposure","plays","likes","comments","favorites","shares","new_followers","consultations"];
  const nodeState=m=>m.recorded_at?"已记录":(m.paused?"已暂停":(m.ignored?"已读":(m.due_date<t?"逾期":"待记录")));
  const kindRank=k=>({"24小时":0,"7天":1,"30天":2}[k]??3);
  const topicPubIds=new Set();
  allTopics.forEach(x=>pubsOf(x).forEach(o=>{if(o.pub)topicPubIds.add(o.pub.id)}));
  const pendingMs=D.metrics.filter(m=>topicPubIds.has(m.publication_id)&&!m.recorded_at&&!m.ignored&&!m.paused)
    .sort((a,b)=>a.due_date<b.due_date?-1:1);
  const nPending=pendingMs.length,nOver=pendingMs.filter(m=>m.due_date<t).length;
  const orphanMetricCount=D.metrics.filter(m=>!topicPubIds.has(m.publication_id)).length;
  function metricSection(x){
    const myPubIds=new Set(pubsOf(x).map(o=>o.pub&&o.pub.id).filter(Boolean));
    const myPending=pendingMs.filter(m=>myPubIds.has(m.publication_id));
    const openId=metricTouched?metricOpen:(myPending.length?myPending[0].id:null);
    let hasAny=false;
    const rows=PLATFORMS.map(b=>{
      const ch=childOf(x.id,b);const pub=ch?pubOf(ch.id):null;
      const ms=pub?D.metrics.filter(m=>m.publication_id===pub.id)
        .sort((a,c)=>kindRank(a.kind)-kindRank(c.kind)||a.id-c.id):[];
      if(ms.length)hasAny=true;
      const vis=ms.filter(m=>metricFilter==="all"||(metricFilter==="pending"&&!m.recorded_at&&!m.ignored&&!m.paused)
        ||(metricFilter==="overdue"&&!m.recorded_at&&!m.ignored&&!m.paused&&m.due_date<t));
      if(metricFilter!=="all"&&!vis.length)return "";
      const nodeBtns=vis.length?vis.map(m=>{const st=nodeState(m);
        const style=st==="已记录"?"background:#dcfce7;border-color:#86efac"
          :st==="逾期"?"background:#fee2e2;border-color:#fca5a5;color:#b91c1c;font-weight:700"
          :st==="已读"||st==="已暂停"?"background:#f1f5f9;border-color:#cbd5e1;color:#64748b"
          :"background:#fef3c7;border-color:#fcd34d";
        return `<button style="${style}" onclick="toggleMetric(${m.id})">${m.kind} · ${st}${st!=="已记录"?"（应统计 "+m.due_date+"）":""} ${openId===m.id?"▾":"▸"}</button>`}).join(" ")
        :'<span style="color:#94a3b8">暂无数据任务（确认发布后自动生成）</span>';
      const open=vis.find(m=>m.id===openId);
      const summary=m=>{const d=m.data||{};const parts=fieldsFor(b).filter(k=>d[k]!=null)
        .map(k=>MF_LABEL[k]+" "+fmtN(d[k]));return parts.length?parts.join(" · "):"（无数值）"};
      const form=open?`<div id="mt_form_${open.id}" style="margin:8px 0 4px;padding:10px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px">
        <b>${BOARDS[b][0]} · ${open.kind}</b> <span style="color:#64748b">应统计 ${open.due_date}${open.recorded_at?" · 已记录 "+open.recorded_at:""}</span>
        <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(110px,1fr));gap:8px;margin:8px 0">
        ${fieldsFor(b).map(k=>`<div><label>${MF_LABEL[k]}</label>
          <input type="number" id="mt_${open.id}_${k}" value="${(open.data||{})[k]??""}"></div>`).join("")}
        </div><button class="primary" onclick="saveMetric(${open.id})">保存${open.kind}数据</button>
        <button onclick="toggleMetric(${open.id})">收起</button>
        ${open.recorded_at?"":open.ignored
          ?`<button onclick="ignoreMetric(${open.id},false)">恢复提醒</button> <span style="color:#64748b;font-size:13px">已读：不计角标，顶部任务小框仍显示，补录后消失</span>`
          :`<button onclick="ignoreMetric(${open.id},true)">标为已读</button>`}</div>`:"";
      const recorded=vis.filter(m=>m.recorded_at);
      return `<div style="border-top:1px solid #e2e8f0;padding:10px 0">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px">
        <span><span class="dot" style="background:${BOARDS[b][1]}"></span><b>${BOARDS[b][0]}</b>
        ${ch?`<span class="tag">${esc(ch.code)}</span>`:'<span style="color:#94a3b8">未分发</span>'}
        <span style="color:#64748b;font-size:12px">${b==="douyin"?"自动抓取":b==="wechat"?"官方接口同步":"手动录入"}</span></span>
        ${pub?`<button class="primary" onclick="fetchMetricRow(${pub.id},'${b}')">抓数据</button>`
             :'<span style="color:#94a3b8;font-size:12px">建发布记录后可抓数据</span>'}</div>
        <div style="margin-top:6px;display:flex;flex-wrap:wrap;gap:6px">${nodeBtns}</div>
        ${recorded.map(m=>`<div class="meta">✓ ${m.kind}：${summary(m)}</div>`).join("")}
        ${form}</div>`}).join("");
    return `<h4 style="margin:16px 0 4px">数据记录任务（24小时 / 7天 / 30天）</h4>
    <p style="margin:4px 0"><button class="${metricFilter==="all"?"sel":""}" onclick="metricFilter='all';render()">全部</button>
    <button class="${metricFilter==="pending"?"sel":""}" onclick="metricFilter='pending';render()">待记录（${nPending}）</button>
    <button class="${metricFilter==="overdue"?"sel":""}" onclick="metricFilter='overdue';render()">逾期（${nOver}）</button>
    <span style="color:#64748b;font-size:13px">点节点展开录入；抖音/公众号可抓数据，视频号/小红书手动录入。</span></p>
    ${hasAny&&rows?rows:'<p style="color:#64748b">暂无数据任务（确认发布后自动生成24小时/7天/30天任务）</p>'}`;
  }
  function detailCard(x){
    const bench=(x.detail||{}).benchmark_url;const approved=approvedOf(x);
    const rows=PLATFORMS.map(b=>{
      const ch=childOf(x.id,b);const pub=ch?pubOf(ch.id):null;
      const d=pub?latestData(pub.id):{};
      const dataLine=pub&&Object.keys(d).length?`<div class="meta">最新数据：${b==="wechat"?"阅读":"播放"} ${d.plays??d.reads??"—"} · 点赞 ${d.likes??"—"} · 评论 ${d.comments??"—"} · 收藏 ${d.favorites??"—"} · 转发 ${d.shares??"—"}</div>`:"";
      if(!ch)return `<tr><td><span class="dot" style="background:${BOARDS[b][1]}"></span><b>${BOARDS[b][0]}</b><br><span style="color:#94a3b8">未分发</span></td>
        <td colspan="4" style="color:#64748b">尚未分发到${BOARDS[b][0]}</td>
        <td><button onclick="expandTopic(${x.id})">分发并建记录</button></td></tr>`;
      return `<tr><td><span class="dot" style="background:${BOARDS[b][1]}"></span><b>${BOARDS[b][0]}</b><br>
        <span class="tag">${esc(ch.code)}</span> <span class="tag">${ch.stage}</span>${dataLine}</td>
      <td><input id="tp_account_${x.id}_${b}" value="${esc(pub?pub.account:"主账号")}" style="min-width:80px"></td>
      <td><select id="tp_status_${x.id}_${b}">${["计划","已发布","已撤回"].map(st=>`<option ${pub&&pub.status===st?"selected":""}>${st}</option>`).join("")}</select></td>
      <td><input type="date" id="tp_actual_${x.id}_${b}" value="${pub&&pub.actual_date?pub.actual_date:""}"></td>
      <td><input id="tp_url_${x.id}_${b}" value="${esc(pub?pub.url||"":"")}" placeholder="${PNAME[b]}发布链接（可留空待补）" style="min-width:180px"></td>
      <td style="white-space:nowrap"><button onclick="saveTopicPub(${x.id},'${b}',${ch.id},${pub?pub.id:"null"})">保存</button>
      ${pub&&pub.status==="已发布"?`<button style="color:#b91c1c;border-color:#fca5a5" onclick="unpublishTopic(${x.id},'${b}')">撤销发布</button>`:""}
      ${pub?`<button class="primary" onclick="fetchPub(${pub.id})">抓数据</button> <button onclick="addMetric(${pub.id})">录数据</button>`
           :'<span style="color:#64748b;font-size:12px">保存后可抓/录数据</span>'}</td></tr>`}).join("");
    return `<div id="pub_detail_${x.id}" style="border:2px solid #2563eb;border-radius:12px;padding:12px;margin:2px 0 10px;background:#fff">
    <div class="row" style="justify-content:space-between"><b>${esc(x.code)} 具体数据</b>
    <span>${bench?`<a class="bench" href="javascript:void(0)" onclick="openBenchVideo(${x.id},'${esc(bench)}')">▶ 对标视频</a>`:""} ${finalLine(x)}
    ${approved?'':'<button class="primary" onclick="goReview('+x.id+')">去验收 👉</button>'}</span></div>
    <div style="overflow-x:auto"><table><tr><th>平台</th><th>账号</th><th>发布状态</th><th>实际发布日期</th><th>发布链接</th><th></th></tr>${rows}</table></div>
    <p><label style="display:inline">确认日期</label> <input type="date" id="tp_date_${x.id}" value="${t}" style="max-width:170px;display:inline-block">
    <button class="primary" onclick="confirmTopicAll(${x.id})">一键确认四平台已发布 👉</button>
    ${pubsOf(x).some(o=>o.pub&&o.pub.status==="已发布")?`<button style="color:#b91c1c;border-color:#fca5a5" onclick="unpublishTopic(${x.id})">撤销发布（四平台）</button>`:""}
    <span style="color:#64748b">四平台同日确认，链接各行各填或留空待补。确认后自动生成24小时/7天/30天数据任务。</span></p>
    ${metricSection(x)}
    <p style="text-align:right"><button onclick="togglePubTopic(${x.id})">收起数据 ▴</button></p></div>`;
  }
  const badge=x=>{const st=statusOf(x);
    const style=st==="已发布"?"background:#16a34a;color:#fff;font-weight:700"
      :st==="待发布"?"background:#2563eb;color:#fff;font-weight:700"
      :st==="未验收"?"background:#fef3c7;color:#92400e;font-weight:700"
      :"background:#e0e7ff;color:#3730a3";
    return `<span class="tag" style="${style}">${st==="已发布"?"✓ ":""}${st}</span>`};
  // PUBLISH_WEEK_V1: 按选题会统计周分组版块，默认全折叠只显示组头，筛选/搜索时展开匹配组
  const pubMeetKey=x=>topicMeeting[x.id]?String(topicMeeting[x.id].id):"none";
  const pubFiltering=!!(pubFilter.status||pubFilter.meeting||pubFilter.owner||q);
  const pubGroupIsOpen=k=>pubGroupOpen[k]!==undefined?pubGroupOpen[k]
    :(pubFiltering||(pubOpen!=null&&topics.some(x=>x.id===pubOpen&&pubMeetKey(x)===k)));
  const pubGroupHead=k=>{
    const rows=topics.filter(x=>pubMeetKey(x)===k);
    const m=k==="none"?null:meetById[k];
    const wk=m&&m.meet_date?weekStartWed(m.meet_date):"";
    const title=m?`📅 ${esc(m.meet_date||"")} 选题会选出`:"飞书历史已选（不计提醒）";
    const sub=m&&wk?`统计周 ${wk}（周三）~ ${addDays(wk,6)}（下周二） · `:"";
    const nPub=rows.filter(x=>statusOf(x)==="已发布").length;
    const nPend=rows.filter(x=>statusOf(x)==="待发布").length;
    const open=pubGroupIsOpen(k);
    return `<div onclick="pubGroupOpen['${k}']=${open?"false":"true"};render()" title="点击${open?"收起":"展开"}" style="margin:14px 0 8px;padding:10px 14px;border:1px solid #fed7aa;border-left:5px solid #ea580c;border-radius:12px;background:linear-gradient(90deg,#fff7ed,#f8fafc);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;cursor:pointer">
      <div><b style="font-size:15px;color:#9a3412">${title}</b> <span style="color:#475569;font-size:13px">${sub}共 ${rows.length} 条 · 已发布 ${nPub} · 待发布 ${nPend}</span></div>
      <button style="padding:4px 14px" onclick="event.stopPropagation();pubGroupOpen['${k}']=${open?"false":"true"};render()">${open?"收起 ▲":"展开 ▼"}</button></div>`};
  const compactRows=topics.map((x,idx)=>{
    const os=pubsOf(x);
    const dots=os.map(o=>{const done=o.pub&&o.pub.status==="已发布";
      return `<span title="${BOARDS[o.b][0]}：${o.pub?o.pub.status:(o.ch?"未建记录":"未分发")}" style="display:inline-flex;align-items:center;gap:2px;margin-right:6px;font-size:12px;color:${done?"#15803d":"#94a3b8"}"><span class="dot" style="background:${done?BOARDS[o.b][1]:"#cbd5e1"};${done?"":"opacity:.55"}"></span>${{douyin:"抖",channels:"视",xhs:"红",wechat:"公"}[o.b]}${done?"✓":""}</span>`}).join("");
    const dates=os.map(o=>o.pub&&o.pub.actual_date).filter(Boolean).sort();
    let plays=0,likes=0,hasData=false;
    os.forEach(o=>{if(!o.pub)return;const d=latestData(o.pub.id);
      if(d.plays!=null||d.reads!=null){plays+=(d.plays??d.reads??0);hasData=true}
      if(d.likes!=null){likes+=d.likes;hasData=true}});
    const open=pubOpen===x.id;const pub=isPublished(x);
    const gk=pubMeetKey(x),gOpen=pubGroupIsOpen(gk);
    const head=(idx===0||pubMeetKey(topics[idx-1])!==gk)?pubGroupHead(gk):"";
    return head+`<div class="mrow" style="padding:8px 10px;margin:6px 0;${gOpen?"":"display:none;"}${pub?"background:#f0fdf4;border:1px solid #86efac":open?"border:2px solid #2563eb;background:#eff6ff":""}">
      <div style="min-width:64px"><b>${esc(x.code)}</b><br>${badge(x)}</div>
      <div style="flex:1;min-width:200px"><span class="ttl"><a onclick="openDetail(${x.id})">${esc(x.title)}</a></span>
      <div class="meta">${dots}<span>拍摄 ${(x.detail||{}).actual_shot_date?x.detail.actual_shot_date+"（实际）":(x.shoot_date?x.shoot_date+"（计划）":"—")}</span><span> · 发布 ${dates.length?dates[0]+"（实际）":(x.publish_date?x.publish_date+"（计划）":"—")}</span>
      <span> · ${dualLine(x)}</span>
      ${topicMeeting[x.id]?`<span> · ${esc(topicMeeting[x.id].meet_date||"")} 选题会</span>`:""}
      ${hasData?`<span> · 播放/阅读 <b>${fmtN(plays)}</b> · 点赞 <b>${fmtN(likes)}</b></span>`:'<span style="color:#94a3b8"> · 暂无数据</span>'}</div></div>
      <div style="text-align:right;white-space:nowrap">
      ${!approvedOf(x)&&!pub?`<button onclick="goReview(${x.id})">去验收 👉</button> `:""}
      <button class="primary" onclick="togglePubTopic(${x.id})">${open?"收起数据 ▴":"查看数据 👉"}</button></div></div>
    ${open&&gOpen?detailCard(x):""}`}).join("");
  const orphanRows=D.publications.filter(p=>{const c=byId(p.content_id);
    return c&&!(c.parent_id&&byId(c.parent_id)&&byId(c.parent_id).board==="topic")}).map(p=>{const c=byId(p.content_id);
    return `<tr><td><a onclick="openDetail(${c.id})">${esc(c.code)} ${esc(c.title)}</a></td>
    <td><input id="p_platform_${p.id}" value="${esc(p.platform)}"></td>
    <td><input id="p_account_${p.id}" value="${esc(p.account)}"></td>
    <td><select id="p_status_${p.id}">${["计划","已发布","已撤回"].map(st=>`<option ${p.status===st?"selected":""}>${st}</option>`).join("")}</select></td>
    <td><input type="date" id="p_actual_${p.id}" value="${p.actual_date||""}"></td>
    <td><input id="p_url_${p.id}" value="${esc(p.url||"")}" placeholder="发布链接"></td>
    <td style="white-space:nowrap"><button onclick="savePub(${p.id},${c.id})">保存</button>
    <button class="primary" onclick="fetchPub(${p.id})">抓数据</button> <button onclick="addMetric(${p.id})">录数据</button></td></tr>`}).join("");
  // OVERVIEW_WEEK_V1: 数据总览按统计周（周三~下周二，与其他页面一致）分组，每周一块默认折叠只显示周标题+条数，点击展开
  const ovRow=x=>`<tr><td><a onclick="openDetail(${x.id})">${esc(x.code)} ${esc(x.title)}</a></td>
    ${PLATFORMS.map(b=>{const ch=childOf(x.id,b);const pub=ch?pubOf(ch.id):null;
      if(!pub)return `<td style="color:#94a3b8">${ch?"未建记录":"未分发"}</td>`;
      const d=latestData(pub.id);
      return `<td>${pub.status}<br><span style="color:#64748b;font-size:12px">${b==="wechat"?"阅读":"播放"} ${d.plays??d.reads??"—"} · 赞 ${d.likes??"—"} · 评 ${d.comments??"—"} · 藏 ${d.favorites??"—"} · 转 ${d.shares??"—"} · 粉 ${d.new_followers??"—"} · 咨 ${d.consultations??"—"}</span></td>`}).join("")}</tr>`;
  const ovGroups=[],ovByKey={};
  topics.forEach(x=>{const md=topicMeeting[x.id]&&topicMeeting[x.id].meet_date;
    const k=md?weekStartWed(md):"none";
    if(!ovByKey[k]){ovByKey[k]={k:k,rows:[]};ovGroups.push(ovByKey[k])}
    ovByKey[k].rows.push(x)});
  const overview=ovGroups.map(g=>{
    const open=!!overviewGroupOpen[g.k];
    const title=g.k==="none"?"飞书历史已选（不计提醒）":`📅 统计周 ${g.k}（周三）~ ${addDays(g.k,6)}（下周二）`;
    const head=`<div onclick="overviewGroupOpen['${g.k}']=${open?"false":"true"};render()" title="点击${open?"收起":"展开"}" style="margin:10px 0 6px;padding:10px 14px;border:1px solid #fed7aa;border-left:5px solid #ea580c;border-radius:12px;background:linear-gradient(90deg,#fff7ed,#f8fafc);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;cursor:pointer">
      <div><b style="font-size:15px;color:#9a3412">${title}</b> <span style="color:#475569;font-size:13px">共 ${g.rows.length} 条</span></div>
      <button style="padding:4px 14px" onclick="event.stopPropagation();overviewGroupOpen['${g.k}']=${open?"false":"true"};render()">${open?"收起 ▲":"展开 ▼"}</button></div>`;
    if(!open)return head;
    return head+`<div style="overflow-x:auto"><table><tr><th>对标选题</th>${PLATFORMS.map(b=>`<th>${BOARDS[b][0]}</th>`).join("")}</tr>
    ${g.rows.map(ovRow).join("")}</table></div>`}).join("");
  const chip=(val,label)=>`<button class="${pubFilter.status===val?"primary":""}" onclick="pubFilter.status='${val}';pubGroupOpen={};render()">${label}</button>`;
  const pubParts=publishBadgeParts();
  const badgeTotal=pubParts.pendingPublish+pubParts.overdue.length;
  const allTopicIds=new Set(allTopics.map(x=>x.id));
  const overdueRows=pubParts.overdue.map(o=>{
    const plat=(BOARDS[o.c.board]&&o.c.board!=="topic")?BOARDS[o.c.board][0]:(o.pub.platform||"");
    const canJump=allTopicIds.has(o.topic.id);
    const act=canJump?`goOverdueMetric(${o.topic.id},${o.m.id})`:`openDetail(${o.c.id})`;
    return `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;padding:6px 0;border-top:1px solid rgba(185,28,28,.18)">
      <span><b>${esc(o.topic.code)}</b> ${esc(o.topic.title)}
      <span style="color:#b91c1c">· ${esc(plat)} · ${esc(o.m.kind)}节点 · 应统计 ${esc(o.m.due_date)}，已逾期</span></span>
      <span style="display:flex;gap:6px;flex-wrap:wrap"><button class="primary" onclick="${act}">去补录 👉</button>
      <button onclick="ignoreMetric(${o.m.id},true)">已读</button></span></div>`}).join("");
  const ignoredRows=(pubParts.ignored||[]).map(o=>{
    const plat=(BOARDS[o.c.board]&&o.c.board!=="topic")?BOARDS[o.c.board][0]:(o.pub.platform||"");
    return `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;padding:6px 0;border-top:1px solid rgba(100,116,139,.25)">
      <span style="color:#64748b"><b>${esc(o.topic.code)}</b> ${esc(o.topic.title)}
      · ${esc(plat)} · ${esc(o.m.kind)}节点 · 应统计 ${esc(o.m.due_date)}，已读（仍待补录）</span>
      <button onclick="ignoreMetric(${o.m.id},false)">恢复提醒</button></div>`}).join("");
  const pendingRows=(pubParts.pendingTopics||[]).map(x=>
    `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;padding:6px 0;border-top:1px solid rgba(37,99,235,.18)">
      <span><b>${esc(x.code)}</b> ${esc(x.title)} <span style="color:#1d4ed8">· 已验收，待确认四平台发布</span></span>
      <button class="primary" onclick="goPendingPublish(${x.id})">去发布 👉</button></div>`).join("");
  const ignoredCount=(pubParts.ignored||[]).length;
  const badgeBanner=(badgeTotal||ignoredCount)?`<div class="panel" style="padding:12px 16px;border:2px solid ${pubParts.overdue.length?"#dc2626":pubParts.pendingPublish?"#2563eb":"#94a3b8"};background:${pubParts.overdue.length?"linear-gradient(135deg,rgba(254,226,226,.95),rgba(255,241,242,.92))":pubParts.pendingPublish?"linear-gradient(135deg,rgba(219,234,254,.95),rgba(239,246,255,.92))":"linear-gradient(135deg,rgba(241,245,249,.95),rgba(248,250,252,.92))"}">
    <div style="font-size:16px;font-weight:800;color:${pubParts.overdue.length?"#b91c1c":pubParts.pendingPublish?"#1d4ed8":"#475569"}">
    ${pubParts.overdue.length?"🔴":pubParts.pendingPublish?"⏳":"🔕"} 左侧角标 ${badgeTotal}${badgeTotal?" = "+[pubParts.overdue.length?"数据逾期 "+pubParts.overdue.length+" 条":"",pubParts.pendingPublish?"待发布 "+pubParts.pendingPublish+" 条":""].filter(Boolean).join(" + "):"（逾期已全部已读，仍待补录）"}${ignoredCount?" · 已读 "+ignoredCount+" 条不计角标":""}</div>
    ${pubParts.overdue.length?`<p style="margin:6px 0 2px;color:#7f1d1d">🔴 <b>${pubParts.overdue.length} 条数据已逾期未记录</b>（发布后 24小时 / 7天 / 30天 节点）。点下面任意一条的「去补录」，直接展开对应选题的数据录入处；抖音/公众号可抓数据，视频号/小红书手动录入。已知晓的点「已读」，与通知中心同步；已读后顶部任务小框仍显示，直到补录完成，可恢复提醒。</p>
    <p style="margin:4px 0"><button onclick="ignoreAllOverdue()">一键已读全部逾期（${pubParts.overdue.length} 条）</button></p>
    <div style="max-height:240px;overflow-y:auto;padding-right:4px">${overdueRows}</div>`:""}
    ${pubParts.pendingPublish?`<p style="margin:8px 0 2px;color:#1e3a8a">⏳ <b>${pubParts.pendingPublish} 条选题待发布</b>（已验收、还没确认四平台发布）。</p>${pendingRows}`:""}
    ${ignoredCount?`<details style="margin-top:8px"><summary style="color:#475569;cursor:pointer">✓ 已读 ${ignoredCount} 条（不计角标，仍待补录，点开可恢复提醒）</summary>
    <p style="margin:4px 0"><button onclick="restoreAllIgnored()">全部恢复提醒（${ignoredCount} 条）</button></p>
    <div style="max-height:240px;overflow-y:auto;padding-right:4px">${ignoredRows}</div></details>`:""}
    </div>`:"";
  return `<h2>发布与数据（按对标选题）</h2>
  ${badgeBanner}
  <div class="panel" style="position:sticky;top:0;z-index:5;padding:10px 14px">
    <div class="row" style="flex-wrap:wrap;gap:6px">
    ${chip("","全部（"+allTopics.length+"）")}${chip("已发布","✓ 已发布（"+countOf("已发布")+"）")}${chip("待发布","待发布（"+countOf("待发布")+"）")}${chip("未验收","未验收（"+countOf("未验收")+"）")}${chip("计划中","计划中（"+countOf("计划中")+"）")}
    <select style="max-width:240px" onchange="pubFilter.meeting=this.value;pubGroupOpen={};render()">
      <option value="" ${!pubFilter.meeting?"selected":""}>全部选题会</option>
      ${meetOpts.map(m=>`<option value="${m.id}" ${pubFilter.meeting===String(m.id)?"selected":""}>${esc(m.meet_date||"")} 选题会（敲定${knockedByMeeting[m.id].size}条）</option>`).join("")}
      <option value="none" ${pubFilter.meeting==="none"?"selected":""}>飞书历史已选（不计提醒）</option></select>
    <select style="max-width:160px" onchange="pubFilter.owner=this.value;pubGroupOpen={};render()">
      <option value="" ${!pubFilter.owner?"selected":""}>全部负责人（账号）</option>
      ${accounts().map(a=>`<option value="${a.id}" ${pubFilter.owner===String(a.id)?"selected":""}>${esc(a.display_name)}</option>`).join("")}</select>
    <input id="pub_q" style="max-width:220px" placeholder="搜索标题/编号" value="${esc(pubFilter.q)}" oninput="setPubQ(this)">
    <span style="color:#64748b;font-size:13px">筛选后 ${topics.length} 条 · 按选题会周分组，点组头展开 · 点「查看数据」看具体数据</span></div>
    <details style="margin-top:6px"><summary style="color:#64748b;font-size:13px;cursor:pointer">数据来源说明：抖音自动抓取 · 公众号官方接口同步 · 视频号/小红书手动录入（点开看详情）</summary>
    <table style="margin-top:6px"><tr><th>平台</th><th>数据获取方式</th><th>说明</th></tr>
    <tr><td>抖音</td><td><b style="color:#15803d">自动抓取</b></td><td>填发布链接保存后点「抓数据」，点赞/评论/转发/收藏自动填入</td></tr>
    <tr><td>微信公众号</td><td><b style="color:#15803d">官方接口同步</b></td><td>在「设置与备份」填 AppID/AppSecret 并加 IP 白名单后可自动同步；未配置时手动录入</td></tr>
    <tr><td>微信视频号</td><td><b style="color:#b45309">手动录入</b></td><td>官方不开放单条视频数据接口，点「录数据」从视频号助手后台抄录</td></tr>
    <tr><td>小红书视频</td><td><b style="color:#b45309">手动录入</b></td><td>官方不开放数据接口，点「录数据」从小红书后台抄录</td></tr></table></details>
    <details style="margin-top:4px"><summary style="color:#64748b;font-size:13px;cursor:pointer">新建发布记录（选对标选题，自动展开四平台）</summary>
    <div class="grid3" style="margin-top:6px">
    <div><label>对标选题</label><select id="np_topic">${allTopics.map(c=>`<option value="${c.id}">${esc(c.code)} ${esc(c.title)}（${c.stage}）</option>`).join("")}</select>
    ${allTopics.length?"":'<p style="color:#b91c1c">暂无可选选题：先在选题会敲定选题</p>'}</div>
    <div><label>账号</label><input id="np_account" value="主账号"></div></div>
    <p><button class="primary" onclick="expandTopic(+$('#np_topic').value,$('#np_account').value)">展开四平台发布记录</button>
    <span style="color:#64748b">自动补齐未分发平台并建「计划」记录，已有不重复建。</span></p></details>
  </div>
  <div class="panel" style="padding:8px 14px">
  ${compactRows||'<p>没有符合筛选的选题。流程：选题会敲定 → 加工 → 审核中心验收 → 回到这里一键确认发布。</p>'}
  </div>
  <div class="panel"><h3>数据总览（按选题 · 四平台最新一次记录）</h3>
  <p><button onclick="exportCsv()">导出CSV</button> <span style="color:#64748b">随上方筛选显示 ${topics.length} 条 · 按统计周（周三~下周二）分组，默认折叠，点周标题展开</span></p>
  ${overview||'<p style="color:#64748b">暂无选题</p>'}</div>
  ${orphanRows?`<div class="panel"><details><summary>旧的单条发布记录（非选题分发，${orphanRows.split("<tr>").length-1}条）</summary>
  <div style="overflow-x:auto"><table><tr><th>内容</th><th>平台</th><th>账号</th><th>状态</th><th>实际日期</th><th>链接</th><th></th></tr>${orphanRows}</table></div></details></div>`:""}
  ${orphanMetricCount?`<div class="panel"><p style="color:#64748b">另有 ${orphanMetricCount} 条非选题分发的旧数据任务，未在此显示。</p></div>`:""}`;
}
async function expandTopic(tid,account){await act(()=>api("/api/publications/topic-expand",{topic_id:tid,account:account||"主账号"}),"已展开四平台发布记录")}
async function saveTopicPub(tid,b,cid,pid){const PNAME={douyin:"抖音视频",channels:"微信视频号",xhs:"小红书视频",wechat:"微信公众号"};
  await act(()=>api("/api/publications",{id:pid,content_id:cid,platform:PNAME[b],
  account:$("#tp_account_"+tid+"_"+b).value,status:$("#tp_status_"+tid+"_"+b).value,
  actual_date:$("#tp_actual_"+tid+"_"+b).value,url:$("#tp_url_"+tid+"_"+b).value}),"发布记录已保存")}
async function unpublishTopic(tid,board){ // UNPUBLISH_V1
  const PNAME={douyin:"抖音视频",channels:"微信视频号",xhs:"小红书视频",wechat:"微信公众号"};
  if(!confirm(board?("撤销"+PNAME[board]+"的发布？该平台回到待发布，数据任务暂停，重新确认可再发布。")
                    :"撤销四平台发布？选题回到待发布，绿色已发布样式消失，数据任务暂停，重新一键确认可再发布。"))return;
  await act(()=>api("/api/publications/unpublish",{topic_id:tid,boards:board?[board]:undefined}),
    board?PNAME[board]+"已撤销发布":"已撤销四平台发布，选题回到待发布")}
async function confirmTopicAll(tid){const boards=["douyin","channels","xhs","wechat"];const urls={},accounts={};
  boards.forEach(b=>{const u=$("#tp_url_"+tid+"_"+b),a=$("#tp_account_"+tid+"_"+b);
    if(u)urls[b]=u.value;if(a)accounts[b]=a.value});
  await act(()=>api("/api/publications/topic-publish",{topic_id:tid,boards,
  actual_date:$("#tp_date_"+tid).value,urls,accounts}),"四平台已确认发布，数据任务已生成")}
async function confirmTopicWechat(tid){const u=$("#tp_url_"+tid+"_wechat"),a=$("#tp_account_"+tid+"_wechat"),
  d=$("#tp_actual_"+tid+"_wechat");
  await act(()=>api("/api/publications/topic-publish",{topic_id:tid,boards:["wechat"],
  actual_date:(d&&d.value)||$("#tp_date_"+tid).value,
  urls:{wechat:u?u.value:""},accounts:{wechat:a?a.value:"主账号"}}),"公众号已确认发布，数据任务已生成")}
function exportCsv(){
  const rows=[["编号","标题","平台","状态","实际日期","链接","播放","阅读","点赞","评论","收藏","转发","在看","新增粉丝","咨询量"]];
  for(const p of D.publications){const c=byId(p.content_id);if(!c)continue;
    const ms=D.metrics.filter(m=>m.publication_id===p.id&&m.recorded_at).sort((a,b)=>b.id-a.id);
    const d=ms.length?(ms[0].data||{}):{};
    rows.push([c.code,c.title,p.platform,p.status,p.actual_date||"",p.url||"",d.plays??"",d.reads??"",d.likes??"",d.comments??"",d.favorites??"",d.shares??"",d.wow??"",d.new_followers??"",d.consultations??""])}
  const csv="\ufeff"+rows.map(r=>r.map(x=>'"'+String(x).replace(/"/g,'""')+'"').join(",")).join("\n");
  const a=document.createElement("a");a.href=URL.createObjectURL(new Blob([csv],{type:"text/csv"}));
  a.download="发布数据.csv";a.click();toast("已导出CSV")}
async function addMetric(pid){await act(()=>api("/api/metrics/add",{publication_id:pid}),"已生成数据录入行，在下方填写保存")}
// METRIC_IGNORE_V1: 忽略/恢复数据逾期提醒（全员共享，刷新不丢）
async function ignoreMetric(id,ignored){await act(()=>api("/api/metrics/ignore",{id,ignored}),
  ignored?"已标为已读，通知中心同步已读，不再计入角标（顶部任务小框仍显示，可在提示条恢复提醒）":"已恢复提醒")}
async function ignoreAllOverdue(){if(!confirm("全部标为已读？通知中心同步已读、角标清零；顶部任务小框仍显示逾期任务直到补录，可在提示条「已读」里恢复提醒。"))return;
  await act(()=>api("/api/metrics/ignore",{all_overdue:true,ignored:true}),"已全部标为已读，可在提示条恢复提醒")}
async function restoreAllIgnored(){await act(()=>api("/api/metrics/ignore",{all_ignored:true,ignored:false}),"已恢复全部提醒")}
async function fetchMetricRow(pid,b){if(b==='channels'||b==='xhs')return toast('该平台无公开数据接口，请点节点手动录入',true);await fetchPub(pid)}
async function fetchPub(pid){await act(async()=>{const r=await api("/api/publications/fetch",{id:pid});
  if(r.wechat)return toast("公众号数据已同步到数据任务");
  toast("已抓取：点赞"+fmtN(r.stats.likes)+" 评论"+fmtN(r.stats.comments)+" 转发"+fmtN(r.stats.shares)+" 收藏"+fmtN(r.stats.favorites)+"，已填入数据任务")},null)}
async function savePub(pid,cid){await act(()=>api("/api/publications",{id:pid,content_id:cid,platform:$("#p_platform_"+pid).value,
  account:$("#p_account_"+pid).value,status:$("#p_status_"+pid).value,actual_date:$("#p_actual_"+pid).value,url:$("#p_url_"+pid).value}),"发布记录已保存")}
async function saveMetric(mid){const m=D.metrics.find(x=>x.id===mid);const data={...(m?m.data||{}:{})};
  MFIELDS.forEach(([k])=>{const el=$("#mt_"+mid+"_"+k);if(el)data[k]=el.value===""?null:+el.value});
  metricTouched=true;metricOpen=null;
  await act(()=>api("/api/metrics",{id:mid,data}),"数据已保存")}
const LAYERS=[["feeling","1 主观感受"],["facts","2 客观事实"],["causes","3 背后原因"],["model","4 底层模型/方法论"],["capability","5 能力建设"]];
function vRetro(){
  return `<h2>深度复盘</h2><div class="panel" style="text-align:center;padding:48px 20px"><div style="font-size:40px">🚧</div><h3>正在部署中</h3><p style="color:#64748b">深度复盘正在重新设计：用发布数据决定下周拍什么，敬请期待。</p></div><div style="display:none"><div class="panel"><h3>新建复盘</h3>
  <label>标题</label><input id="rt_title">
  <label>关联内容</label><select id="rt_content"><option value="">不关联</option>${contents().map(c=>`<option value="${c.id}">${esc(c.code)} ${esc(c.title)}</option>`).join("")}</select>
  ${LAYERS.map(([k,l])=>`<label>${l}</label><textarea id="rt_${k}"></textarea>`).join("")}
  <label>改进行动（负责人/截止/验证方式）</label><textarea id="rt_actions"></textarea>
  <p><button class="primary" onclick="addRetro()">保存复盘</button></p></div>
  ${D.retros.map(r=>`<div class="panel"><h3>${esc(r.title)}</h3>
    ${LAYERS.map(([k,l])=>`<p><b>${l}</b><br>${esc((r.layers||{})[k]||"—")}</p>`).join("")}
    <p><b>改进行动</b><br>${esc(r.actions||"—")}</p></div>`).join("")}`;
}
async function addRetro(){const layers={};LAYERS.forEach(([k])=>layers[k]=$("#rt_"+k).value);
  await act(()=>api("/api/retros",{title:$("#rt_title").value,content_id:$("#rt_content").value||null,layers,actions:$("#rt_actions").value}),"复盘已保存")}
function vResources(){
  const sop=D.resources.filter(r=>r.kind==="sop"),mat=D.resources.filter(r=>r.kind==="material");
  const block=r=>`<div class="panel"><h3>${esc(r.title)}</h3>
    <textarea id="res_${r.id}" style="min-height:130px">${esc(r.body)}</textarea>
    <p><button onclick="copyRes(${r.id})">一键复制</button>
    <button onclick="saveRes(${r.id},'${r.kind}')">保存修改</button></p></div>`;
  return `<h2>提示词库</h2>
  <div class="warn">AI生成内容必须人工确认，不得直接视为审核通过或发布。</div>
  <h3>SOP / AI提示词库</h3>${sop.map(block).join("")}
  <h3>素材台账</h3>${mat.map(block).join("")}
  <div class="panel"><h3>新增素材</h3><label>标题</label><input id="mat_title">
  <label>内容（来源/授权/使用范围）</label><textarea id="mat_body"></textarea>
  <p><button class="primary" onclick="addMaterial()">新增素材</button></p></div>`;
}
function copyRes(id){copyText($("#res_"+id).value,"已复制")}
async function saveRes(id,kind){const r=D.resources.find(x=>x.id===id);
  await act(()=>api("/api/resources",{id,kind,title:r.title,body:$("#res_"+id).value}),"已保存")}
async function addMaterial(){await act(()=>api("/api/resources",{kind:"material",title:$("#mat_title").value,body:$("#mat_body").value}),"素材已新增")}
let toolEditId=null;
function vTools(){
  const me=D.current_user||{};const isAdmin=me.role==="管理员";
  const tools=D.tools||[];
  const cats=[...new Set(tools.map(t=>t.category||"常用"))];
  const card=t=>`<div class="tool-card">
    <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px"><b>${esc(t.name)}</b><span class="tag">${esc(t.category||"常用")}</span></div>
    <p style="color:#64748b;margin:8px 0 4px;min-height:20px">${esc(t.description||"")}</p>
    <p style="color:#94a3b8;font-size:12px;margin:0 0 10px;word-break:break-all">${esc(t.url)}</p>
    <div style="display:flex;gap:6px;flex-wrap:wrap">
    <a href="${esc(t.url)}" target="_blank" rel="noopener"><button class="primary">打开 ↗</button></a>
    ${isAdmin?`<button onclick="editTool(${t.id})">编辑</button><button style="color:#b91c1c" onclick="deleteTool(${t.id})">删除</button>`:""}
    </div></div>`;
  const editing=tools.find(t=>t.id===toolEditId);
  return `<h2>常用工具</h2>
  <p style="color:#64748b">团队常用的功能性网站，点「打开」在新窗口访问。${isAdmin?"管理员可新增、编辑、删除，全员共享。":""}</p>
  ${cats.map(cat=>`<h3>${esc(cat)}</h3><div class="tools-grid">${tools.filter(t=>(t.category||"常用")===cat).map(card).join("")}</div>`).join("")||"<p>暂无工具。</p>"}
  ${isAdmin?`<div class="panel"><h3>${editing?"编辑工具":"新增工具"}</h3>
  <div class="grid3"><div><label>名称</label><input id="tool_name" value="${esc(editing?editing.name:"")}" placeholder="如 违禁词检测"></div>
  <div><label>网址</label><input id="tool_url" value="${esc(editing?editing.url:"")}" placeholder="https://..."></div>
  <div><label>分类</label><input id="tool_cat" value="${esc(editing?(editing.category||""):"")}" placeholder="如 合规检测 / 平台后台 / 网盘" list="tool_cats"><datalist id="tool_cats">${cats.map(c=>`<option value="${esc(c)}">`).join("")}</datalist></div></div>
  <label>说明</label><input id="tool_desc" value="${esc(editing?(editing.description||""):"")}" placeholder="一句话说明用途">
  <p><button class="primary" onclick="saveTool()">${editing?"保存修改":"新增工具"}</button>
  ${editing?`<button onclick="toolEditId=null;render()">取消编辑</button>`:""}</p></div>`:""}`;
}
function editTool(id){toolEditId=id;render();window.scrollTo(0,document.body.scrollHeight)}
async function saveTool(){
  const name=$("#tool_name").value.trim(),url=$("#tool_url").value.trim();
  if(!name)return toast("工具名称不能为空",true);
  if(!url)return toast("网址不能为空",true);
  const id=toolEditId;
  await act(()=>api("/api/tools",{id,name,url,category:$("#tool_cat").value,description:$("#tool_desc").value}),id?"工具已保存":"工具已新增");
  toolEditId=null;render();
}
async function deleteTool(id){
  const t=(D.tools||[]).find(x=>x.id===id);
  if(!confirm("删除工具「"+(t?t.name:id)+"」？"))return;
  if(toolEditId===id)toolEditId=null;
  await act(()=>api("/api/tools/delete",{id}),"工具已删除");
}
function vSettings(){
  const me=D.current_user||{};const isAdmin=me.role==="管理员";
  const users=D.users||[];
  const userRows=users.map(u=>`<tr><td>${esc(u.username)}</td><td>${esc(u.display_name||"")}</td><td><span class="tag">${esc(u.role)}</span></td>
    <td>${u.disabled?'<span style="color:#b91c1c">已禁用</span>':"正常"}</td><td>${esc(u.created_at||"")}</td><td>${esc(u.last_login_at||"—")}</td>
    <td style="white-space:nowrap">${String(u.username||"").startsWith("wc_")?"企微登录":`<button onclick="resetUserPw(${u.id},'${esc(u.username)}')">重置密码</button>`}
    <button onclick="toggleUser(${u.id},${u.disabled?0:1})">${u.disabled?"启用":"禁用"}</button>
    ${u.id!==me.id?`<button style="color:#b91c1c;border-color:#fca5a5" onclick="deleteUser(${u.id},'${esc(u.username)}')">删除</button>`:""}</td></tr>`).join("");
  const deletionRows=(D.user_deletions||[]).map(d=>`<tr><td>${esc(d.username||"")}</td><td>${esc(d.display_name||"")}</td><td><span class="tag">${esc(d.role||"")}</span></td>
    <td>${esc(d.deleted_by_name||"")}</td><td>${esc(d.deleted_at||"")}</td>
    <td>${d.restored_at?`已恢复 ${esc(d.restored_at)}${d.restored_by_name?" · "+esc(d.restored_by_name):""}`:`<button class="primary" onclick="restoreUser(${d.id},'${esc(d.username||"")}')">恢复</button>`}</td></tr>`).join("");
  const backups=D.backups||[];const backupInfo=D.backup_info||{};
  const kindLabel={manual:"手动",auto:"自动","pre-restore":"恢复前"};
  const fmtSize=n=>n>=1048576?(n/1048576).toFixed(1)+" MB":n>=1024?(n/1024).toFixed(1)+" KB":n+" B";
  const backupRows=backups.map(b=>`<tr><td>${esc(b.created_at)}</td><td><span class="tag">${kindLabel[b.kind]||esc(b.kind)}</span></td><td>${fmtSize(b.size||0)}</td>
    <td style="white-space:nowrap"><button onclick="location.href='/api/backups/download?name=${encodeURIComponent(b.name)}'">下载</button>
    <button onclick="restoreBackup('${b.name}')">恢复</button>
    <button style="color:#b91c1c" onclick="deleteBackup('${b.name}')">删除</button></td></tr>`).join("");
  return `<h2>设置与备份</h2>
  <div class="panel"><h3>我的账号</h3>
  <p>当前登录：<b>${esc(me.display_name||"")}</b>（${esc(me.username||"")}）· 角色 <span class="tag">${esc(me.role||"")}</span></p>
  ${String(me.username||"").startsWith("wc_")?"<p>已通过企业微信登录，无需设置本站密码。</p>":`<p style="color:#64748b">姓名要和选题负责人一致，通知才会推到你这里。</p>
  <label>我的姓名</label><input id="my_name" value="${esc(me.display_name||"")}">
  <p><button onclick="saveProfile()">保存姓名</button></p>
  <label>修改我的密码</label><input type="password" id="new_pw" placeholder="新密码（至少8位）">
  <p><button onclick="changePw()">修改密码</button></p>`}
  <p>${notifySoundBtn()} <span style="color:#64748b">有新通知时播放提示音（退回修改三声、普通通知两声）；需页面开着，首次打开页面后点一下任意处解锁声音。</span></p></div>
  ${isAdmin?routingPanel()+`<div class="panel"><h3>账号管理（管理员）</h3>
  <div style="overflow-x:auto"><table><tr><th>用户名</th><th>姓名</th><th>角色</th><th>状态</th><th>创建时间</th><th>最近登录</th><th>操作</th></tr>${userRows}</table></div>
  <h4>删除记录</h4>
  ${deletionRows?`<div style="overflow-x:auto"><table><tr><th>用户名</th><th>姓名</th><th>角色</th><th>删除人</th><th>删除时间</th><th>恢复</th></tr>${deletionRows}</table></div>`:"<p style=\"color:#64748b\">暂无删除记录。删除账号后会出现在这里，可点击恢复。</p>"}
  <h4>企业微信成员</h4>
  <p>企业内部在职成员首次登录自动开通只读账号。企微管理员按唯一成员账号指定，本站禁用的账号不能再扫码进入。</p>
  <h4>新建本地账号</h4>
  <div class="grid3"><div><label>用户名（登录用）</label><input id="u_username" placeholder="如 tian"></div>
  <div><label>姓名（与负责人一致）</label><input id="u_display" placeholder="如 张三"></div>
  <div><label>角色</label><select id="u_role"><option>编辑</option><option>验收</option><option>只读</option></select></div></div>
  <label>初始密码（至少8位）</label><input type="password" id="u_pw">
  <p><button class="primary" onclick="createUser()">新建账号</button></p>
  <p style="color:#64748b">编辑可日常操作，验收可做成片验收，只读只能看不能改。旧管理员密码可用用户名 admin（或用户名留空）登录。</p></div>
  <div class="panel"><h3>数据备份（管理员）</h3>
  <div class="warn">每份备份包含数据库快照 + JSON 导出。不含明文密码，但数据库含密码哈希和接口配置，下载后请妥善保管，不要外传。</div>
  <p><button class="primary" onclick="createBackup()">一键备份</button>
  <button onclick="location.href='/api/export'">导出全部数据 JSON</button></p>
  <p style="color:#64748b">仅列出已放入服务器备份目录的文件。每天自动备份一次，保留最近 7 份自动备份；上次自动备份：<b>${esc(backupInfo.last_auto||"尚未自动备份")}</b>。恢复前会自动先备份当前数据。</p>
  ${backups.length?`<div style="overflow-x:auto"><table><tr><th>备份时间</th><th>类型</th><th>大小</th><th>操作</th></tr>${backupRows}</table></div>`:"<p>暂无备份，点「一键备份」生成第一份。</p>"}</div>
  <div class="panel"><h3>公众号数据接口</h3>
  <p style="color:#64748b">接微信官方数据接口自动同步文章阅读/在看/分享/收藏。需先在公众号后台「设置与开发 → 基本配置」把<b>服务器 IP</b> 加入 IP 白名单，并取得 AppID / AppSecret。AppSecret 只保存在服务器，不回显。</p>
  <label>AppID</label><input id="wx_appid" value="${esc(D.config.wx_appid||"")}" placeholder="wx 开头">
  <label>AppSecret</label><input type="password" id="wx_secret" placeholder="${D.config.wx_has_secret?"已保存（留空不修改）":"填写 AppSecret"}">
  <p><button class="primary" onclick="saveWx()">保存配置</button>
  <button onclick="testWx()">测试连接</button>
  <button onclick="syncWx()">同步公众号数据（近7天）</button></p>
  <p id="wx_result" style="color:#64748b"></p></div>`:""}`;
}
async function saveProfile(){await act(()=>api("/api/profile",{display_name:$("#my_name").value}),"姓名已保存")}
async function createUser(){await act(()=>api("/api/users/create",{username:$("#u_username").value,display_name:$("#u_display").value,role:$("#u_role").value,password:$("#u_pw").value}),"账号已创建")}
async function resetUserPw(id,name){const pw=prompt("给账号 "+name+" 设置新密码（至少8位）");if(!pw)return;
  await act(()=>api("/api/users/reset-password",{id,password:pw}),"密码已重置")}
async function toggleUser(id,disabled){if(disabled&&!confirm("禁用这个账号？禁用后不能登录。"))return;
  await act(()=>api("/api/users/toggle",{id,disabled:!!disabled}),disabled?"账号已禁用":"账号已启用")}
async function deleteUser(id,name){if(!confirm("删除账号 "+name+"？删除后不能登录，会进入下方删除记录，可点击恢复。"))return;
  await act(()=>api("/api/users/delete",{id}),"账号已删除，可在删除记录中恢复")}
async function restoreUser(deletionId,name){if(!confirm("恢复账号 "+name+"？恢复后账号正常可用。"))return;
  await act(()=>api("/api/users/restore",{deletion_id:deletionId}),"账号已恢复")}
async function saveWx(){await act(()=>api("/api/wechat/config",{appid:$("#wx_appid").value,secret:$("#wx_secret").value}),"公众号配置已保存")}
async function testWx(){try{const r=await api("/api/wechat/test",{});$("#wx_result").textContent="✅ "+r.msg;toast("连接成功")}
  catch(e){$("#wx_result").textContent="❌ "+e.message;toast(e.message,true)}}
async function syncWx(){try{const r=await api("/api/wechat/sync",{});
  $("#wx_result").textContent=`已同步：匹配 ${r.matched} 篇（接口返回 ${r.articles} 篇）`+(r.unmatched.length?`；未匹配：${r.unmatched.join("、")}`:"");
  toast("公众号数据已同步");await load()}
  catch(e){$("#wx_result").textContent="❌ "+e.message;toast(e.message,true)}}
async function changePw(){try{await api("/api/password",{password:$("#new_pw").value});location.reload()}catch(e){toast(e.message,true)}}
async function createBackup(){await act(()=>api("/api/backups/create",{}),"备份已生成")}
async function deleteBackup(name){if(!confirm("删除这份备份？删除后不能恢复。"))return;
  await act(()=>api("/api/backups/delete",{name}),"备份已删除")}
async function restoreBackup(name){
  if(!confirm("确定要用这份备份恢复？当前数据会被覆盖，恢复前系统会自动先备份当前数据。"))return;
  const word=prompt("再次确认：请输入「恢复」两个字");
  if(word!=="恢复")return toast("已取消恢复",true);
  try{const r=await api("/api/backups/restore",{name,confirm:word});
    toast("已恢复，恢复前数据已备份为 "+r.pre_backup+"，页面即将刷新");
    setTimeout(()=>location.reload(),900)}
  catch(e){toast(e.message,true)}}
function vLogin(msg){
  try{const q=new URLSearchParams(location.search); // MENTION_V1: 登录跳转前暂存深链
    if(q.get("topic"))localStorage.setItem("mc_deeplink",JSON.stringify({topic:q.get("topic"),step:q.get("step")||"",t:Date.now()}))}catch(e){}
  const inWork=/wxwork/i.test(navigator.userAgent);
  const result=new URLSearchParams(location.search).get("wecom");
  const notes=new Map([
    ["ip","正在等待企业微信放行服务器，请稍后再试或使用原账号登录。"],
    ["expired","登录请求已过期或页面不匹配，请重新发起登录。"],
    ["unbound","企业微信已核验身份。本站账号已停用或关联冲突，请联系管理员。"],
    ["denied","请使用本企业已激活且有权访问应用的成员账号。"],
    ["busy","登录人数较多，请稍后重试。"],
    ["unavailable","企业微信登录暂不可用，请稍后再试。"]
  ]);
  if(notes.has(result)){msg=notes.get(result);history.replaceState(null,"","/")}
  const savedUser=localStorage.getItem("mc_remember_username")||"";
  $("#app").innerHTML=`<div class="login-wrap" style="background-image:linear-gradient(rgba(4,24,43,.68),rgba(4,24,43,.78)),url(${ATMOS_IMG})"><div class="login"><div class="brand"><img class="brand-icon" src="${ICON_IMG}" alt=""><img class="wordmark" src="${WORDMARK_IMG}" alt="TEACHER C"></div><h2>新媒体运营中心</h2>
  <p style="color:#64748b">请登录</p>${msg?`<div class="warn">${esc(msg)}</div>`:""}
  <p><button type="button" class="primary" style="width:100%;padding:11px" onclick="location.assign('/api/wecom/${inWork?'start':'scan'}')">${inWork?'使用企业微信进入':'企业微信扫码登录'}</button></p>
  <details><summary style="cursor:pointer;color:#475569">使用原账号登录</summary>
  <form id="loginForm" autocomplete="on">
  <label>用户名</label><input id="username" name="username" autocomplete="username" value="${esc(savedUser)}">
  <label>密码</label><input type="password" id="pw" name="password" autocomplete="current-password">
  <label style="display:flex;align-items:center;gap:6px;font-size:13px;color:#475569;cursor:pointer"><input type="checkbox" id="remember" ${savedUser||localStorage.getItem("mc_remember_username")===null?"checked":""} style="width:auto">记住账号（登录后30天免登录）</label>
  <p><button type="submit" class="primary" style="width:100%;padding:11px">登录</button></p></form></details><p style="text-align:center"><a style="font-size:12px;color:#566575" href="https://beian.miit.gov.cn/" target="_blank" rel="noreferrer">__ICP_FILING__</a></p></div></div>`;
  if(msg&&!result)$("#loginForm").closest("details").open=true;
  $("#loginForm").addEventListener("submit",e=>{e.preventDefault();doLogin()});
}
async function doLogin(){
  const username=$("#username").value.trim();
  try{await api("/api/login",{username,password:$("#pw").value});
    if($("#remember").checked)localStorage.setItem("mc_remember_username",username);
    else localStorage.removeItem("mc_remember_username");
    await load()}
  catch(e){vLogin(e.message)}
}
(async()=>{try{await load()}catch(e){vLogin("")}})();
</script></body></html>"""

# ---------- HTTP ----------
def session_user(handler):
    cookie = SimpleCookie(handler.headers.get("Cookie") or "")
    morsel = cookie.get("__Host-media")
    if not morsel:
        return None
    with LOCK, db() as conn:
        u = db_session_user(conn, morsel.value)
        if u:
            return u
    return None

def check_auth(handler):
    return session_user(handler) is not None

# 企业微信授权登录。凭据及访问令牌仅由隔离进程持有。
import socket
from urllib.parse import urlencode
from contextlib import closing

WC_ORIGIN = SITE_ORIGIN
WC_RETURN = WC_ORIGIN + '/api/wecom/callback'
WC_TTL = 8 * 3600
WC_PENDING = {}
WC_MUTEX = threading.Lock()
WC_AUTH_SLOTS = threading.BoundedSemaphore(8)

def wc_worker(**msg):
    if not WC_AUTH_SLOTS.acquire(blocking=False):
        return {'error':'busy'}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(14)
            sock.connect(os.environ.get('WECOM_SOCKET','/run/tc-media-wecom/id.sock'))
            sock.sendall(json.dumps(msg).encode()+b'\n')
            with sock.makefile('rb') as f:
                reply=json.loads(f.readline(4096))
                return reply if isinstance(reply,dict) else {}
    except Exception:
        return {}
    finally:
        WC_AUTH_SLOTS.release()

def wc_table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS media_wecom (
        subject TEXT UNIQUE NOT NULL, user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE)""")
    # WECOM_PUSH_V1: 原始企业微信 UserID（发应用消息用），扫码登录时保存
    if "userid" not in _table_cols(conn, "media_wecom"):
        conn.execute("ALTER TABLE media_wecom ADD COLUMN userid TEXT")

def _wc_valid_userid(userid):
    return isinstance(userid, str) and 1 <= len(userid) <= 128 and not re.search(r'[\s|]', userid)

def wecom_push_notify(conn, jobs, type_, body):
    """WECOM_PUSH_V1: 站内通知同步推企业微信文本卡片。jobs=[(账号id,标题)]。
    无 UserID 映射（还没扫码补齐）或开关关闭则跳过；异步发送，失败只记日志。"""
    if not jobs:
        return
    if not get_admin_routing(conn).get("wecom_push", True):
        return
    wc_table(conn)
    desc = (body or "").strip()[:400]
    sends = []
    for job in jobs:  # MENTION_V1: job 可带深链 url（选题+步骤）
        uid, title = job[0], job[1]
        url = job[2] if len(job) > 2 and job[2] else WC_ORIGIN + '/'
        jdesc = (job[3] if len(job) > 3 and job[3] else desc)[:400]
        row = conn.execute("SELECT userid FROM media_wecom WHERE user_id=?", (uid,)).fetchone()
        userid = row["userid"] if row else None
        if _wc_valid_userid(userid):
            sends.append((uid, userid, (title or "新媒体运营中心通知")[:120], url, jdesc))
    if not sends:
        return
    def _run():
        for uid, userid, title, url, jdesc in sends:
            try:
                r = wc_worker(op='send', touser=userid, title=title,
                              description=jdesc or title, url=url)
                print(f"[wecom-push] type={type_} acct={uid} result={r.get('ok') or r.get('error') or 'no-reply'}", flush=True)
            except Exception as e:
                print(f"[wecom-push] type={type_} acct={uid} failed={type(e).__name__}", flush=True)
    t = threading.Timer(1.0, _run)
    t.daemon = True
    t.start()

def wc_admins():
    directory=os.environ.get('CREDENTIALS_DIRECTORY')
    if not directory:
        return {}
    with open(os.path.join(directory,'media_roles'),'rb') as f:
        roles=json.load(f)
    if not isinstance(roles,dict) or len(roles)>2 or len(set(roles.values()))!=len(roles):
        raise ValueError('Invalid administrator list')
    if any(not re.fullmatch('[0-9a-f]{64}',k) or not isinstance(v,str) or not v.strip() or len(v)>36 for k,v in roles.items()):
        raise ValueError('Unexpected administrator')
    return roles

def wc_managed(row):
    return (row['username'] or '').lower().startswith('wc_')

def wc_sync_member(conn,subj,display,userid=None):  # WECOM_PUSH_V1
    # The identity worker authenticates an active enterprise member.
    # The role comes only from a server-provisioned credential indexed by the full subject.
    if not re.fullmatch('[a-f0-9]{64}',subj):
        raise ValueError('Bad subject')
    wc_table(conn)
    roles=wc_admins()
    username='wc_'+subj[:26]
    role='管理员' if subj in roles else '只读'
    alias=roles.get(subj)
    if not alias:
        alias=re.sub(r'[^\w\u4e00-\u9fff· .()（）-]','',str(display or ''))[:36].strip()
        if not alias or alias in ('管理员','C老师','admin'):
            alias='企微成员 '+subj[:6]
    mapped=conn.execute('SELECT user_id FROM media_wecom WHERE subject=?',(subj,)).fetchone()
    record=conn.execute('SELECT * FROM users WHERE username=?',(username,)).fetchone()
    if mapped and not record:
        # 已关联到本地账号：企微扫码直接登录该账号，不改名不改角色
        linked=conn.execute('SELECT * FROM users WHERE id=?',(mapped['user_id'],)).fetchone()
        if linked and not linked['disabled']:
            if _wc_valid_userid(userid):
                conn.execute('UPDATE media_wecom SET userid=? WHERE subject=?',(userid,subj))
            return {'id':linked['id']}
        return None
    if mapped and record['id']!=mapped['user_id']:
        return None
    if record:
        if record['password_hash']!='!wecom:'+subj or record['disabled']:
            return None
        uid=record['id']
        if record['role']!=role:
            conn.execute('DELETE FROM sessions WHERE user_id=?',(uid,))
        if record['role']!=role or record['display_name']!=alias:
            conn.execute('UPDATE users SET role=?,display_name=? WHERE id=?',(role,alias,uid))
    else:
        uid=conn.execute('INSERT INTO users(username,display_name,role,password_hash,created_at,disabled) VALUES(?,?,?,?,?,0)',
                         (username,alias,role,'!wecom:'+subj,now())).lastrowid
    if not mapped:
        conn.execute('INSERT INTO media_wecom(subject,user_id,userid) VALUES(?,?,?)',
                     (subj,uid,userid if _wc_valid_userid(userid) else None))
    elif _wc_valid_userid(userid):
        conn.execute('UPDATE media_wecom SET userid=? WHERE subject=?',(userid,subj))
    return {'id':uid}

def wc_init_roles(conn):
    roles=wc_admins()
    for row in conn.execute("SELECT * FROM users WHERE substr(username,1,3)='wc_'"):
        marker=row['password_hash'] or ''
        subject=marker[7:] if marker.startswith('!wecom:') else ''
        if row['role']=='管理员' and subject not in roles:
            conn.execute("UPDATE users SET role='只读' WHERE id=?",(row['id'],))
            conn.execute('DELETE FROM sessions WHERE user_id=?',(row['id'],))
    for subject,label in roles.items():
        wc_sync_member(conn,subject,label)

def wc_redirect(req,where,cookies=()):
    req.send_response(303)
    req.send_header('Location',where)
    req.send_header('Cache-Control','no-store')
    req.send_header('Referrer-Policy','no-referrer')
    for name,value,expires in cookies:
        req.send_header('Set-Cookie',f'__Host-{name}={value}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age={expires}')
    req.send_header('Content-Length','0')
    req.end_headers()

def wc_error(req,reason='unavailable'):
    if reason not in ('expired','unbound','ip','denied','busy'):
        reason='unavailable'
    return wc_redirect(req,'/?wecom='+reason,[('wc','',0)])

def wc_route(req,path):
    if path in ('/api/wecom/start','/api/wecom/scan'):
        if session_user(req):
            return wc_redirect(req,'/')
        cfg=wc_worker(op='check')
        if not re.fullmatch(r'[0-9]{1,20}',str(cfg.get('agent',''))) or not re.fullmatch(r'[a-zA-Z0-9]{8,48}',cfg.get('corp','')):
            return wc_error(req,cfg.get('error'))
        state,nonce=secrets.token_hex(24),secrets.token_hex(24)
        with WC_MUTEX:
            now_m=time.monotonic()
            for old in [k for k,v in WC_PENDING.items() if v[0]<=now_m]:
                del WC_PENDING[old]
            if len(WC_PENDING)>=2048:
                return wc_error(req,'busy')
            WC_PENDING[state]=(now_m+300,nonce)
        q=dict(appid=cfg['corp'],agentid=cfg['agent'],redirect_uri=WC_RETURN,state=state)
        if path.endswith('/start'):
            q.update(response_type='code',scope='snsapi_base')
            url='https://open.weixin.qq.com/connect/oauth2/authorize?'+urlencode(q)+'#wechat_redirect'
        else:
            q.update(login_type='CorpApp')
            url='https://login.work.weixin.qq.com/wwlogin/sso/login/?'+urlencode(q)
        return wc_redirect(req,url,[('wc',nonce,300)])
    if path!='/api/wecom/callback':
        return req.send_json({'error':'不存在'},404)
    try:
        params=parse_qs(urlparse(req.path).query,keep_blank_values=True,max_num_fields=10)
        state,=params.get('state',[])
        code,=params.get('code',[])
        nonce=SimpleCookie(req.headers.get('Cookie') or '')['__Host-wc'].value
        if not (re.fullmatch('[0-9a-f]{48}',state) and re.fullmatch('[0-9a-f]{48}',nonce)
                and re.fullmatch(r'[A-Za-z0-9._~-]{6,512}',code)):
            return wc_error(req,'expired')
    except Exception:
        return wc_error(req,'expired')
    with WC_MUTEX:
        pending=WC_PENDING.get(state)
        valid=pending and pending[0]>time.monotonic() and hmac.compare_digest(pending[1],nonce)
        if valid:
            del WC_PENDING[state]
    if not valid:
        return wc_error(req,'expired')
    reply=wc_worker(op='login',code=code)
    if reply.get('active') is not True:
        return wc_error(req,reply.get('error','denied'))
    subj=reply.get('subject','')
    if not re.fullmatch('[0-9a-f]{64}',subj):
        return wc_error(req,reply.get('error'))
    with LOCK, closing(db()) as conn, conn:
        wc_table(conn)
        user=wc_sync_member(conn,subj,reply.get('display'),reply.get('userid'))  # WECOM_PUSH_V1
        if not user:
            return wc_error(req,'unbound')
        token=secrets.token_urlsafe(32)
        create_db_session(conn,token,user['id'])
        conn.execute('UPDATE sessions SET expires_at=? WHERE token_hash=?',(time.time()+WC_TTL,_token_hash(token)))
    return wc_redirect(req,'/',[('wc','',0),('media',token,WC_TTL)])

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > 2_000_000:
            raise BizError("请求过大")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            obj = json.loads(raw.decode() or "{}")
        except (ValueError,UnicodeError):
            raise BizError("请求格式错误")
        if not isinstance(obj,dict):
            raise BizError("请求格式错误")
        return obj

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/wecom/"):
                return wc_route(self,path)
            if path == "/":
                body = HTML.replace("__ICP_FILING__", _html.escape(ICP_FILING)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/health":
                return self.send_json({"ok": True})
            user = session_user(self)
            _ACTOR.user_id = user.get("id") if user else None  # NOTIFY_SENT_V1
            if not user:
                return self.send_json({"error": "未登录"}, 401)
            with LOCK, db() as conn:
                if path == "/api/all":
                    return self.send_json(all_data(conn, user))
                if path == "/api/export":
                    if user.get("role") != "管理员":
                        return self.send_json({"error": "只有管理员可以导出数据"}, 403)
                    data = all_data(conn, user, include_all_notifications=True)
                    data.pop("users", None); data.pop("user_deletions", None); data.pop("current_user", None); data.pop("owner_names", None); data.pop("owner_accounts", None); data.pop("backups", None); data.pop("backup_info", None)
                    body = json.dumps({"exported_at": now(), **data}, ensure_ascii=False, indent=1).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Disposition", "attachment; filename=media-center-export.json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if path == "/api/backups/download":
                    if user.get("role") != "管理员":
                        return self.send_json({"error": "只有管理员可以下载备份"}, 403)
                    name = parse_qs(urlparse(self.path).query).get("name", [""])[0]
                    try:
                        fpath = _backup_path(name)
                    except BizError as e:
                        return self.send_json({"error": str(e)}, 400)
                    if not os.path.isfile(fpath):
                        return self.send_json({"error": "备份不存在"}, 404)
                    with open(fpath, "rb") as f:
                        body = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Disposition", f"attachment; filename={name}")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
            return self.send_json({"error": "不存在"}, 404)
        except Exception as e:
            return self.send_json({"error": "服务出现异常"}, 500)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if self.headers.get_content_type() != "application/json" or self.headers.get("Origin") not in (None, SITE_ORIGIN, f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
                return self.send_json({"error":"请求来源或格式不正确"},403)
            data = self.read_json()
            if path == "/api/login":
                return self.login(data)
            user = session_user(self)
            _ACTOR.user_id = user.get("id") if user else None  # NOTIFY_SENT_V1
            if not user:
                return self.send_json({"error": "未登录"}, 401)
            if wc_managed(user) and path in ("/api/profile","/api/password","/api/users/wecom"):
                return self.send_json({"error":"企微成员无需设置本站姓名或密码。"},403)
            if user.get("role") == "只读" and path not in ("/api/logout", "/api/password", "/api/profile", "/api/notifications/read"):
                return self.send_json({"error": "只读账号不能修改数据"}, 403)
            if path.startswith("/api/users/") or path.startswith("/api/backups/") or path.startswith("/api/tools") or path in ("/api/wechat/config", "/api/admin-routing"):
                if user.get("role") != "管理员":
                    return self.send_json({"error": "只有管理员可以进行此操作"}, 403)
            if path in ("/api/reviews", "/api/reviews/revoke") and user.get("role") not in ("管理员", "验收"):
                return self.send_json({"error": "无权限：审核中心仅管理员/验收角色可进入"}, 403)  # REVIEW_PERM_V1
            if path == "/api/backups/restore":
                if data.get("confirm") != "恢复":
                    raise BizError("恢复需二次确认")
                with LOCK:
                    return self.send_json(restore_backup(data.get("name")))
            if path == "/api/reviews":
                data.setdefault("reviewer", user.get("display_name") or user.get("username"))
            with LOCK, db() as conn:
                if path == "/api/backups/create":
                    result = create_backup(conn, "manual", user)
                elif path == "/api/backups/delete":
                    result = delete_backup(data.get("name"))
                elif path == "/api/logout":
                    cookie = SimpleCookie(self.headers.get("Cookie", ""))
                    if cookie.get("__Host-media"):
                        SESSIONS.pop(cookie["__Host-media"].value, None)
                        delete_db_session(conn, cookie["__Host-media"].value)
                        conn.commit()
                    return self.send_json({"ok": True}, headers={
                        "Set-Cookie": "__Host-media=; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=0"})
                elif path == "/api/contents":
                    result = save_content(conn, data, user)
                elif path == "/api/contents/shot":
                    result = set_shot(conn, data, user)
                elif path == "/api/contents/mention":  # MENTION_V1
                    result = mention_notify(conn, data, user)
                elif path == "/api/contents/delete":
                    result = delete_content(conn, data.get("id"), user)
                elif path == "/api/metrics/ignore":
                    result = set_metric_ignore(conn, data)
                elif path == "/api/metrics/add":
                    cur = conn.execute("INSERT INTO metrics(publication_id,kind,due_date,data) VALUES(?,?,?,?)",
                                       (data.get("publication_id"), "手动录入", date.today().isoformat(), "{}"))
                    result = {"ok": True, "id": cur.lastrowid}
                elif path == "/api/admin-routing":
                    result = save_admin_routing(conn, data, user)
                elif path == "/api/wechat/config":
                    if data.get("appid") is not None:
                        set_setting(conn, "wx_appid", data["appid"].strip())
                    if (data.get("secret") or "").strip():
                        set_setting(conn, "wx_secret", data["secret"].strip())
                    set_setting(conn, "wx_token", ""); set_setting(conn, "wx_token_exp", "0")
                    result = {"ok": True, "has_secret": bool(get_setting(conn, "wx_secret", ""))}
                elif path == "/api/wechat/test":
                    wx_get_token(conn, force=True)
                    result = {"ok": True, "msg": "连接成功，AppID/AppSecret 与 IP 白名单均正常"}
                elif path == "/api/wechat/sync":
                    result = wechat_sync(conn)
                elif path == "/api/publications/fetch":
                    result = fetch_publication(conn, data.get("id"))
                elif path == "/api/benchmark/fetch":
                    result = fetch_benchmark(conn, data.get("content_id"))
                elif path == "/api/benchmark/embed":
                    result = benchmark_embed(conn, data.get("content_id"))
                elif path == "/api/sync":
                    result = create_sync_child(conn, data.get("parent_id"), data.get("board"))
                elif path == "/api/notifications/read":
                    result = read_notifications(conn, data, user)
                elif path == "/api/reviews/submit-for-review":
                    result = submit_for_review(conn, data, user.get("display_name") or user.get("username"))
                elif path == "/api/reviews/resubmit":
                    result = resubmit_review(conn, data, user.get("display_name") or user.get("username"))
                elif path == "/api/reviews/revoke":
                    result = revoke_review(conn, data.get("content_id"), user)
                elif path == "/api/reviews":
                    result = submit_review(conn, data, user.get("display_name") or user.get("username"), user.get("id"))
                elif path == "/api/publications/topic-publish":
                    result = publish_topic(conn, data)
                elif path == "/api/publications/unpublish":  # UNPUBLISH_V1
                    result = unpublish_topic(conn, data)
                elif path == "/api/publications/topic-expand":
                    result = expand_topic_publications(conn, data)
                elif path == "/api/publications":
                    result = save_publication(conn, data)
                elif path == "/api/metrics":
                    vals = {}
                    for k in METRIC_FIELDS:
                        v = (data.get("data") or {}).get(k)
                        vals[k] = None if v in (None, "") else float(v)
                    ensure_metric_ignore(conn)
                    cur = conn.execute("UPDATE metrics SET data=?, recorded_at=?, ignored=0 WHERE id=?",
                                       (json.dumps(vals), now(), data.get("id")))
                    if cur.rowcount == 0:
                        raise BizError("数据任务不存在")
                    notify_data_entered(conn, metric_id=data.get("id"))  # DATA_ENTERED_V1
                    result = {"ok": True}
                elif path == "/api/meeting/reopen":
                    if conn.execute("SELECT id FROM meetings WHERE status='待开'").fetchone():
                        raise BizError("已有一场未结束的选题会，请先结束它再重新编辑历史会议")
                    conn.execute("UPDATE meetings SET status='待开' WHERE id=?", (data.get("meeting_id"),))
                    result = {"ok": True}
                elif path == "/api/meeting/create":
                    result = create_meeting(conn, data)
                elif path == "/api/meeting/date":
                    md = data.get("meet_date") or date.today().isoformat()
                    cur_att = conn.execute("SELECT attendees FROM meetings WHERE id=?",
                                           (data.get("meeting_id"),)).fetchone()
                    att = normalize_attendees(
                        data.get("attendees"),
                        fallback=None if "attendees" in data else (cur_att["attendees"] if cur_att else None))
                    if data.get("notes") is not None:
                        conn.execute("UPDATE meetings SET meet_date=?, title=?, attendees=?, notes=? WHERE id=? AND status='待开'",
                                     (md, f"{md} 选题会", att,
                                      data.get("notes") or "", data.get("meeting_id")))
                    else:
                        conn.execute("UPDATE meetings SET meet_date=?, title=?, attendees=? WHERE id=? AND status='待开'",
                                     (md, f"{md} 选题会", att, data.get("meeting_id")))
                    set_setting(conn, "meeting_attendees", att)
                    result = {"ok": True, "meet_date": md}
                elif path == "/api/meeting/decide":
                    result = decide_item(conn, data, user)
                elif path == "/api/meeting/next-week":
                    result = bulk_next_week(conn, data.get("meeting_id"), user)
                elif path == "/api/meeting/finish":
                    result = finish_meeting(conn, data.get("meeting_id"), data.get("notes", ""))
                elif path in ("/api/meetings/delete", "/api/meeting/delete"):
                    result = delete_meeting(conn, data.get("meeting_id"))
                elif path in ("/api/meetings/restore", "/api/meeting/restore"):
                    result = restore_meeting(conn, data.get("trash_id"))
                elif path in ("/api/meetings/purge", "/api/meeting/purge"):
                    result = purge_trash(conn, data.get("trash_id"))
                elif path == "/api/config":
                    for k in ("meeting_weekday", "meeting_time", "meeting_attendees"):
                        if data.get(k) not in (None, ""):
                            set_setting(conn, k, str(data[k]))
                    result = {"ok": True}
                elif path == "/api/retros":
                    if not (data.get("title") or "").strip():
                        raise BizError("复盘标题不能为空")
                    cur = conn.execute("INSERT INTO retros(title,content_id,layers,actions,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                                       (data["title"].strip(), data.get("content_id"),
                                        json.dumps(data.get("layers") or {}, ensure_ascii=False),
                                        data.get("actions", ""), now(), now()))
                    result = {"id": cur.lastrowid}
                elif path == "/api/resources":
                    if not (data.get("title") or "").strip():
                        raise BizError("标题不能为空")
                    if data.get("id"):
                        conn.execute("UPDATE resources SET title=?,body=?,updated_at=? WHERE id=?",
                                     (data["title"].strip(), data.get("body", ""), now(), data["id"]))
                        result = {"id": data["id"]}
                    else:
                        cur = conn.execute("INSERT INTO resources(kind,title,body,created_at,updated_at) VALUES(?,?,?,?,?)",
                                           (data.get("kind", "material"), data["title"].strip(), data.get("body", ""), now(), now()))
                        result = {"id": cur.lastrowid}
                elif path == "/api/tools":
                    result = save_tool(conn, data)
                elif path == "/api/tools/delete":
                    result = delete_tool(conn, data.get("id"))
                elif path == "/api/users/wecom":
                    raise BizError("企微成员已改为扫码自动开通。")
                elif path == "/api/users/create":
                    result = create_user(conn, data, user)
                elif path == "/api/users/reset-password":
                    result = reset_user_password(conn, data, user)
                elif path == "/api/users/toggle":
                    result = toggle_user(conn, data, user)
                elif path == "/api/users/delete":
                    result = delete_user(conn, data, user)
                elif path == "/api/users/restore":
                    result = restore_user(conn, data, user)
                elif path == "/api/profile":
                    name = (data.get("display_name") or "").strip()
                    if not name:
                        raise BizError("姓名不能为空")
                    ensure_users(conn)
                    conn.execute("UPDATE users SET display_name=? WHERE id=?", (name, user["id"]))
                    result = {"ok": True}
                elif path == "/api/password":
                    pw = data.get("password") or ""
                    if len(pw) < 8:
                        raise BizError("新密码至少8位")
                    h = hash_password(pw)
                    ensure_users(conn)
                    conn.execute("UPDATE users SET password_hash=? WHERE id=?", (h, user["id"]))
                    conn.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))
                    if user.get("username") == "admin":
                        set_setting(conn, "admin_hash", h)
                    result = {"ok": True}
                else:
                    return self.send_json({"error": "不存在"}, 404)
                conn.commit()
                return self.send_json(result)
        except BizError as e:
            return self.send_json({"error": str(e)}, 400)
        except Exception as e:
            return self.send_json({"error": "服务出现异常"}, 500)

    def login(self, data):
        ip = self.headers.get("X-Real-IP") if self.client_address[0]=="127.0.0.1" else None
        ip = ip or self.client_address[0]
        if len(LOGIN_FAILS)>5000:
            LOGIN_FAILS.clear()
        fails = [t for t in LOGIN_FAILS.get(ip, []) if time.time() - t < 600]
        LOGIN_FAILS[ip] = fails
        if len(fails) >= 8:
            return self.send_json({"error": "登录失败次数过多，请10分钟后再试"}, 429)
        username = (data.get("username") or "").strip()
        pw = data.get("password") or ""
        with LOCK, db() as conn:
            ensure_users(conn)
            admin_row = ensure_admin_user(conn)
            conn.commit()
            row = None
            if username in ("", "admin"):
                stored = get_setting(conn, "admin_hash")
                if not stored and not admin_row:
                    return self.send_json({"error": "管理员密码未初始化：请用 ADMIN_PASSWORD 环境变量首次启动"}, 503)
                if admin_row and not admin_row["disabled"] and verify_password(pw, admin_row["password_hash"] or ""):
                    row = admin_row
            else:
                cand = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
                if cand and not wc_managed(cand) and not cand["disabled"] and verify_password(pw, cand["password_hash"] or ""):
                    row = cand
        if not row:
            fails.append(time.time())
            return self.send_json({"error": "用户名或密码不正确（或账号已禁用）"}, 401)
        LOGIN_FAILS.pop(ip, None)
        token = secrets.token_urlsafe(32)
        with LOCK, db() as conn:
            create_db_session(conn, token, row["id"])
            conn.commit()
        return self.send_json({"ok": True, "user": public_user(row)}, headers={
            "Set-Cookie": f"__Host-media={token}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}"})

if __name__ == "__main__":
    init_db()
    start_auto_backup()
    print(f"media-center listening on {HOST}:{PORT}, data={DATA_DIR}", flush=True)
    if HOST != "127.0.0.1" or PORT < 1024: raise SystemExit("Require local high port")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
