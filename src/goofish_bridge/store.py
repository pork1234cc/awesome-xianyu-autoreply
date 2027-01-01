"""主进程独占的业务持久化：固定映射、原子任务和保守恢复。"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from goofish_bridge import reply_rules
from goofish_bridge.messages import (
    CARD_SUMMARIES,
    PRICE,
    is_item_id,
    is_notice,
    is_order_id,
    item_pic_url,
    order_role,
    order_stage,
    strip_markup,
)

REPLY_INTERVAL_SECONDS = 5
MANUAL_PAUSE_SECONDS = 1800
# 界面关闭本会话自动回复：暂停截止时间记为 9999-12-31，直到手动打开（resume_chat）才恢复。
PAUSE_FOREVER = 253402300799.0
# 人工优先：会话有过人工回复后，买家新消息先等 HUMAN_WAIT_SECONDS，期间无人回复再自动回复。
HUMAN_WAIT_SECONDS = 30
# 防循环兜底：同一会话 AUTO_LOOP_WINDOW 秒内同一内容已自动回复 AUTO_LOOP_LIMIT 次，再出现只跳过该条；不同内容不限。
AUTO_LOOP_WINDOW = 600
AUTO_LOOP_LIMIT = 8
HISTORY_DAYS = 3
HISTORY_DAYS_MAX = 90
# 会话内消息保留天数（可选 7/30/90，默认 7，天数过长补拉过多易触发风控）：补拉与入库的最早时间，也是按会话清理的界线；同步天数只决定拉哪些会话。
RETENTION_DAYS = 7
RETENTION_CHOICES = (7, 30, 90)
# 自动清理：两次清理的最短间隔秒数；每个事务删除的会话数。
PURGE_INTERVAL = 86400
PURGE_BATCH = 200
# 不是买家昵称的通用通知标题（reminderTitle），会话列表选名时排在最后。2026-11-23 正式库补拉消息实见。
GENERIC_NICKNAMES = ("你有一条新消息",)
CUSTOMER_FLAGS = ("", "red", "orange", "yellow", "green", "blue", "purple")
CUSTOMER_NOTE_MAX = 200
# 与界面账号状态文字一致（static/app.js LABELS.account）。
ACCOUNT_STATE_LABELS = {"ONLINE": "在线", "STARTING": "启动中", "RECONNECTING": "重连中",
                        "AUTH_REFRESHING": "认证恢复中", "AUTH_REQUIRED": "需检查登录",
                        "RISK_PAUSED": "风控暂停", "STOPPED": "已停止"}
# 本店头像与闲鱼昵称：查过超过该秒数，下次账号进程启动时重查（很少变，拉长以少调平台接口）。
OWN_AVATAR_REFRESH_SECONDS = 30 * 86400
# AI 没答上时回复里的说法（提示词要求回答“我确认一下稍后回复您”，模型可能略改）。
KB_UNANSWERED_MARKS = ("确认一下", "确认下", "稍后回复", "核实一下")
# 一次整理最多交给 AI 的原始问答数，取最近的。
KB_MAX_CANDIDATES = 150


DELIVERY_TEXT_MAX = 200
# 自动发货只看这段时间内收到的付款卡片，程序停了很久后补拉到的旧订单不自动发。
AUTO_SHIP_WINDOW = 86400


def _delivery_text(text):
    """发货说明去掉首尾空白；平台长度上限未实测，先限 200 字。"""
    text = (text or "").strip()
    if len(text) > DELIVERY_TEXT_MAX:
        raise ValueError(f"发货说明不超过 {DELIVERY_TEXT_MAX} 字")
    return text


def _buyer_at(alias=""):
    """买家消息排序时间：实时消息用本机收到时间（与我方回复同一时钟），补拉历史用服务器时间。"""
    p = f"{alias}." if alias else ""
    return f"CASE WHEN {p}offline=0 THEN {p}received_at ELSE COALESCE({p}source_time,{p}received_at) END"


def _awaiting_reply(chat):
    """会话待回复（界面角标）：买家有非系统提示消息，晚于打开会话、未读功能启用，且晚于我方最近一次成功回复
    （本程序发送成功或闲鱼 App 人工回复）。chat 为带会话四元组的表别名，并需 LEFT JOIN chat_state s。"""
    c = chat
    return f"""EXISTS(SELECT 1 FROM inbox_messages n
      WHERE n.account_key={c}.account_key AND n.account_uid={c}.account_uid AND n.cid={c}.cid
        AND n.customer_uid={c}.customer_uid AND n.parse_state='OK' AND NOT is_notice(n.text)
        AND n.received_at > MAX(COALESCE(s.read_at,0), COALESCE((SELECT CAST(value AS REAL)
          FROM runtime_flags WHERE name='unread_since'),0))
        AND {_buyer_at("n")} > MAX(
          COALESCE((SELECT MAX(r.created_at) FROM reply_tasks r
            WHERE r.account_key={c}.account_key AND r.account_uid={c}.account_uid AND r.cid={c}.cid
              AND r.customer_uid={c}.customer_uid AND r.state='SERVER_ACCEPTED'),0),
          COALESCE((SELECT MAX(p.created_at) FROM app_replies p
            WHERE p.account_key={c}.account_key AND p.account_uid={c}.account_uid AND p.cid={c}.cid),0)))"""


def check_history_days(days):
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= HISTORY_DAYS_MAX:
        raise ValueError(f"历史消息同步天数需为 1～{HISTORY_DAYS_MAX} 的整数")


def check_retention_days(days):
    if isinstance(days, bool) or not isinstance(days, int) or days not in RETENTION_CHOICES:
        raise ValueError("消息保留天数只能为 7、30 或 90")


def check_sync_days(history_days, retention_days):
    """设置页一起保存两个天数：各自合法，且保留天数不少于同步天数（否则发现的会话内容已被清理）。"""
    check_history_days(history_days)
    check_retention_days(retention_days)
    if retention_days < history_days:
        raise ValueError("消息保留天数不能少于历史消息同步天数")


# 业务库结构版本（PRAGMA user_version）；管理探针与发布清单引用此值。
SCHEMA_VERSION = 4


class Store:
    def __init__(self, path: Path, manual_pause_seconds: float = MANUAL_PAUSE_SECONDS, feishu_enabled: bool = True):
        self.manual_pause_seconds = manual_pause_seconds
        # 关闭飞书时没有程序投递 feishu_outbox，所有写入点直接跳过，避免无限堆积。
        self.feishu_enabled = feishu_enabled
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("is_notice", 1, is_notice, deterministic=True)
        # 旧库已存的卡片正文可能带 HTML 标签，界面显示时再清理一次（新消息入库前已清理）。
        self.db.create_function("strip_markup", 1, strip_markup, deterministic=True)
        self.db.create_function("order_stage", 1, order_stage, deterministic=True)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if not 0 <= version <= SCHEMA_VERSION:
            raise ValueError("数据库版本不兼容，拒绝降级或覆盖")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS accounts (
          account_key TEXT PRIMARY KEY, expected_uid TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'STOPPED', last_activity REAL, last_send REAL DEFAULT 0,
          monitor_start REAL NOT NULL, error TEXT NOT NULL DEFAULT '',
          -- 闲鱼昵称：账号上线查本店头像时一并取得；取得后 name 改为昵称，之前 name 为比特窗口名。
          nickname TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS inbox_messages (
          id TEXT PRIMARY KEY, account_key TEXT NOT NULL REFERENCES accounts(account_key),
          account_uid TEXT NOT NULL, cid TEXT NOT NULL, customer_uid TEXT NOT NULL,
          source_message_id TEXT, source_time REAL, received_at REAL NOT NULL,
          customer_name TEXT NOT NULL, text TEXT NOT NULL, message_type TEXT NOT NULL,
          parse_state TEXT NOT NULL, offline INTEGER NOT NULL DEFAULT 0
        );
        CREATE UNIQUE INDEX IF NOT EXISTS inbox_source ON inbox_messages
          (account_key,account_uid,cid,source_message_id) WHERE source_message_id IS NOT NULL;
        CREATE TABLE IF NOT EXISTS feishu_outbox (
          delivery_id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE NOT NULL,
          kind TEXT NOT NULL, inbox_message_id TEXT REFERENCES inbox_messages(id),
          reply_task_id TEXT, target_message_id TEXT, card_key TEXT, text TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'QUEUED',
          created_at REAL NOT NULL, feishu_message_id TEXT UNIQUE, error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS reply_tasks (
          task_id TEXT PRIMARY KEY, feishu_reply_message_id TEXT UNIQUE NOT NULL,
          event_id TEXT NOT NULL, account_key TEXT NOT NULL REFERENCES accounts(account_key),
          account_uid TEXT NOT NULL, cid TEXT NOT NULL, customer_uid TEXT NOT NULL,
          text TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
          state TEXT NOT NULL, request_id TEXT, client_uuid TEXT, server_message_id TEXT,
          error TEXT NOT NULL DEFAULT '', card_key TEXT
        );
        CREATE TABLE IF NOT EXISTS feishu_cards (
          card_key TEXT PRIMARY KEY, account_key TEXT NOT NULL REFERENCES accounts(account_key),
          account_uid TEXT NOT NULL, cid TEXT NOT NULL, customer_uid TEXT NOT NULL,
          customer_name TEXT NOT NULL, message_id TEXT UNIQUE, transcript TEXT NOT NULL,
          expanded INTEGER NOT NULL DEFAULT 0,
          updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sync_state (
          account_key TEXT NOT NULL REFERENCES accounts(account_key), account_uid TEXT NOT NULL,
          cid TEXT NOT NULL, watermark REAL NOT NULL, complete INTEGER NOT NULL DEFAULT 0,
          gap TEXT NOT NULL DEFAULT '', PRIMARY KEY(account_key,account_uid,cid)
        );
        -- 自动回复规则只新增独立表，不改 user_version，旧版本仍可打开同一数据库。
        CREATE TABLE IF NOT EXISTS keyword_rules (
          rule_id TEXT PRIMARY KEY, scope TEXT NOT NULL CHECK(scope IN ('global','account','item')),
          account_key TEXT NOT NULL DEFAULT '', item_id TEXT NOT NULL DEFAULT '',
          keywords TEXT NOT NULL, match_mode TEXT NOT NULL DEFAULT 'contains', reply TEXT NOT NULL,
          enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS default_replies (
          scope TEXT NOT NULL CHECK(scope IN ('global','account','item')),
          account_key TEXT NOT NULL DEFAULT '', item_id TEXT NOT NULL DEFAULT '', reply TEXT NOT NULL,
          once_per_chat INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 1,
          updated_at REAL NOT NULL, PRIMARY KEY(scope,account_key,item_id)
        );
        CREATE TABLE IF NOT EXISTS default_reply_records (
          account_key TEXT NOT NULL, account_uid TEXT NOT NULL, cid TEXT NOT NULL, replied_at REAL NOT NULL,
          PRIMARY KEY(account_key,account_uid,cid)
        );
        CREATE TABLE IF NOT EXISTS chat_state (
          account_key TEXT NOT NULL, account_uid TEXT NOT NULL, cid TEXT NOT NULL,
          item_id TEXT NOT NULL DEFAULT '', bargain_count INTEGER NOT NULL DEFAULT 0,
          paused_until REAL NOT NULL DEFAULT 0, pause_reason TEXT NOT NULL DEFAULT '',
          updated_at REAL NOT NULL, manual_at REAL NOT NULL DEFAULT 0, manual_reason TEXT NOT NULL DEFAULT '',
          item_title TEXT NOT NULL DEFAULT '', read_at REAL NOT NULL DEFAULT 0,
          PRIMARY KEY(account_key,account_uid,cid)
        );
        CREATE TABLE IF NOT EXISTS chat_notes (
          account_key TEXT NOT NULL REFERENCES accounts(account_key) ON DELETE CASCADE,
          account_uid TEXT NOT NULL, cid TEXT NOT NULL, customer_uid TEXT NOT NULL,
          flag TEXT NOT NULL, note TEXT NOT NULL,
          PRIMARY KEY(account_key,account_uid,cid,customer_uid)
        );
        CREATE TABLE IF NOT EXISTS app_replies (
          account_key TEXT NOT NULL, account_uid TEXT NOT NULL, cid TEXT NOT NULL, source_message_id TEXT NOT NULL,
          text TEXT NOT NULL, created_at REAL NOT NULL, image_url TEXT NOT NULL DEFAULT '',
          PRIMARY KEY(account_key,account_uid,source_message_id)
        );
        CREATE INDEX IF NOT EXISTS app_replies_chat ON app_replies(account_key,account_uid,cid,created_at);
        -- 回执可能先于发送确认或 App 消息到达，独立保存，不改回复任务的终态。
        CREATE TABLE IF NOT EXISTS buyer_reads (
          account_key TEXT NOT NULL REFERENCES accounts(account_key) ON DELETE CASCADE,
          account_uid TEXT NOT NULL, cid TEXT NOT NULL, message_id TEXT NOT NULL, received_at REAL NOT NULL,
          PRIMARY KEY(account_key,account_uid,cid,message_id)
        ) WITHOUT ROWID;
        -- 主循环每 50ms 轮询任务和飞书投递队列，长期运行后避免全表扫描。
        CREATE INDEX IF NOT EXISTS reply_tasks_due ON reply_tasks(state,expires_at);
        CREATE INDEX IF NOT EXISTS reply_tasks_account ON reply_tasks(account_key,state);
        CREATE INDEX IF NOT EXISTS reply_tasks_server ON reply_tasks(account_key,account_uid,server_message_id);
        CREATE INDEX IF NOT EXISTS feishu_outbox_queue ON feishu_outbox(state,created_at);
        -- 删除消息时外键检查按此查引用；没有索引时每删一条消息都要扫全表。
        CREATE INDEX IF NOT EXISTS feishu_outbox_inbox ON feishu_outbox(inbox_message_id);
        CREATE TABLE IF NOT EXISTS item_notes (
          item_id TEXT PRIMARY KEY, account_key TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
          price TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL,
          description TEXT NOT NULL DEFAULT '', description_at REAL NOT NULL DEFAULT 0
        );
        -- 知识库待补充：点“整理”时由 AI 从没答上的问题和本人回复中整理出的问答建议，本人采纳或忽略。
        -- target 为 knowledge（写入知识库）或 item（写入 item_id 的商品资料）；asked 为被问次数。
        CREATE TABLE IF NOT EXISTS kb_suggestions (
          id INTEGER PRIMARY KEY AUTOINCREMENT, target TEXT NOT NULL CHECK(target IN ('knowledge','item')),
          item_id TEXT NOT NULL DEFAULT '', question TEXT NOT NULL, answer TEXT NOT NULL DEFAULT '',
          asked INTEGER NOT NULL DEFAULT 1, conflict TEXT NOT NULL DEFAULT '',
          state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','adopted','ignored')),
          created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runtime_flags (
          name TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS auto_reply_log (
          inbox_message_id TEXT PRIMARY KEY REFERENCES inbox_messages(id), account_key TEXT NOT NULL,
          cid TEXT NOT NULL, decision TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
          rule_id TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL
        );
        -- 会话里识别到的订单号，只供本人手动发货时带出，不触发发货。
        CREATE TABLE IF NOT EXISTS chat_orders (
          account_key TEXT NOT NULL, account_uid TEXT NOT NULL, order_id TEXT NOT NULL, cid TEXT NOT NULL,
          item_id TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
          first_seen_at REAL NOT NULL, updated_at REAL NOT NULL,
          PRIMARY KEY(account_key,account_uid,order_id)
        );
        CREATE INDEX IF NOT EXISTS chat_orders_chat ON chat_orders(account_key,account_uid,cid,updated_at);
        -- 按商品记录聊天主图、标题和同步主图。同步字段在下方统一追加，兼容旧库。
        CREATE TABLE IF NOT EXISTS item_pics (
          item_id TEXT PRIMARY KEY, pic_url TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
          updated_at REAL NOT NULL
        );
        -- 本人手动发起的“无需物流”发货：每个订单一行，失败或结果未知时由本人重新提交。
        CREATE TABLE IF NOT EXISTS shipments (
          id TEXT PRIMARY KEY, account_key TEXT NOT NULL, account_uid TEXT NOT NULL, order_id TEXT NOT NULL,
          cid TEXT NOT NULL DEFAULT '', state TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
          note TEXT NOT NULL DEFAULT '', requested_at REAL NOT NULL, dispatched_at REAL NOT NULL DEFAULT 0,
          finished_at REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
          UNIQUE(account_key,account_uid,order_id)
        );
        """)
        inbox_columns = {row[1] for row in self.db.execute("PRAGMA table_info(inbox_messages)")}
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(sync_state)")}
        outbox_columns = {row[1] for row in self.db.execute("PRAGMA table_info(feishu_outbox)")}
        reply_columns = {row[1] for row in self.db.execute("PRAGMA table_info(reply_tasks)")}
        card_columns = {row[1] for row in self.db.execute("PRAGMA table_info(feishu_cards)")}
        chat_columns = {row[1] for row in self.db.execute("PRAGMA table_info(chat_state)")}
        account_columns = {row[1] for row in self.db.execute("PRAGMA table_info(accounts)")}
        log_columns = {row[1] for row in self.db.execute("PRAGMA table_info(auto_reply_log)")}
        app_reply_columns = {row[1] for row in self.db.execute("PRAGMA table_info(app_replies)")}
        item_columns = {row[1] for row in self.db.execute("PRAGMA table_info(item_notes)")}
        pic_columns = {row[1] for row in self.db.execute("PRAGMA table_info(item_pics)")}
        shipment_columns = {row[1] for row in self.db.execute("PRAGMA table_info(shipments)")}
        with self.db:
            # 卡片快照独立于会话当前商品。旧消息只有会话商品 ID，不能据此把文字或订单变成商品卡片。
            for table, fields in (("inbox_messages", inbox_columns), ("reply_tasks", reply_columns),
                                  ("app_replies", app_reply_columns)):
                if "item_card" not in fields:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN item_card TEXT NOT NULL DEFAULT ''")
            if "listed" not in item_columns:
                self.db.execute("ALTER TABLE item_notes ADD COLUMN listed INTEGER NOT NULL DEFAULT 0")
            # 商品同步地址和实际写入缓存的地址分开保存，下载失败仍可使用旧图并在下次重试。
            for column in ("sync_pic", "cached_url", "cache_version"):
                if column not in pic_columns:
                    self.db.execute(f"ALTER TABLE item_pics ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            if "checkpoint" not in columns:
                self.db.execute("ALTER TABLE sync_state ADD COLUMN checkpoint REAL NOT NULL DEFAULT 0")
            if "target_message_id" not in outbox_columns:
                self.db.execute("ALTER TABLE feishu_outbox ADD COLUMN target_message_id TEXT")
            if "card_key" not in outbox_columns:
                self.db.execute("ALTER TABLE feishu_outbox ADD COLUMN card_key TEXT")
            if "card_key" not in reply_columns:
                self.db.execute("ALTER TABLE reply_tasks ADD COLUMN card_key TEXT")
            if "expanded" not in card_columns:
                self.db.execute("ALTER TABLE feishu_cards ADD COLUMN expanded INTEGER NOT NULL DEFAULT 0")
            if "message_type" not in reply_columns:
                self.db.execute("ALTER TABLE reply_tasks ADD COLUMN message_type TEXT NOT NULL DEFAULT 'text'")
            if "image_key" not in reply_columns:
                self.db.execute("ALTER TABLE reply_tasks ADD COLUMN image_key TEXT NOT NULL DEFAULT ''")
            # 自动回复只追加带默认值的列，旧版本仍可读写；自动任务的 feishu_reply_message_id 存 auto: 幂等键。
            if "source" not in reply_columns:
                self.db.execute("ALTER TABLE reply_tasks ADD COLUMN source TEXT NOT NULL DEFAULT 'feishu'")
            if "inbox_message_id" not in reply_columns:
                self.db.execute("ALTER TABLE reply_tasks ADD COLUMN inbox_message_id TEXT")
            # 图片来源（空值即旧版飞书引用）与来源内标识，见 media.IMAGE_SOURCES。
            if "image_source" not in reply_columns:
                self.db.execute("ALTER TABLE reply_tasks ADD COLUMN image_source TEXT NOT NULL DEFAULT ''")
            if "image_ref" not in reply_columns:
                self.db.execute("ALTER TABLE reply_tasks ADD COLUMN image_ref TEXT NOT NULL DEFAULT ''")
            if "item_id" not in inbox_columns:
                self.db.execute("ALTER TABLE inbox_messages ADD COLUMN item_id TEXT NOT NULL DEFAULT ''")
            if "order_id" not in inbox_columns:
                self.db.execute("ALTER TABLE inbox_messages ADD COLUMN order_id TEXT NOT NULL DEFAULT ''")
            if "manual_at" not in chat_columns:
                self.db.execute("ALTER TABLE chat_state ADD COLUMN manual_at REAL NOT NULL DEFAULT 0")
            if "manual_reason" not in chat_columns:
                self.db.execute("ALTER TABLE chat_state ADD COLUMN manual_reason TEXT NOT NULL DEFAULT ''")
            if "image_url" not in inbox_columns:
                self.db.execute("ALTER TABLE inbox_messages ADD COLUMN image_url TEXT NOT NULL DEFAULT ''")
                # 旧库的客户图片地址只存在飞书投递队列里，补回到消息上供界面显示。
                self.db.execute("""UPDATE inbox_messages SET image_url=COALESCE((SELECT o.text FROM feishu_outbox o
                  WHERE o.inbox_message_id=inbox_messages.id AND o.kind='CUSTOMER_IMAGE'
                    AND o.text LIKE 'https://img.alicdn.com/%' LIMIT 1),'') WHERE message_type='image'""")
            if "item_title" not in chat_columns:
                self.db.execute("ALTER TABLE chat_state ADD COLUMN item_title TEXT NOT NULL DEFAULT ''")
            if "item_at" not in chat_columns:
                self.db.execute("ALTER TABLE chat_state ADD COLUMN item_at REAL NOT NULL DEFAULT 0")
                self.db.execute("UPDATE chat_state SET item_at=updated_at WHERE item_id NOT IN ('','0')")
            if "item_shared" not in chat_columns:
                self.db.execute("ALTER TABLE chat_state ADD COLUMN item_shared INTEGER NOT NULL DEFAULT 0")
            if "read_at" not in chat_columns:
                self.db.execute("ALTER TABLE chat_state ADD COLUMN read_at REAL NOT NULL DEFAULT 0")
            # 旧版删除账号只把账号行标记为删除（deleted_at），列保留供下方补删旧标记行。
            if "deleted_at" not in account_columns:
                self.db.execute("ALTER TABLE accounts ADD COLUMN deleted_at REAL NOT NULL DEFAULT 0")
            if "deleted_uid" not in account_columns:
                self.db.execute("ALTER TABLE accounts ADD COLUMN deleted_uid TEXT NOT NULL DEFAULT ''")
            # 本店头像：供界面账号栏与聊天气泡显示，空串表示没有或还没查到；avatar_at 为最近一次查到的时间，
            # 超过 OWN_AVATAR_REFRESH_SECONDS 才重查（0 表示还没查过）。
            if "avatar_url" not in account_columns:
                self.db.execute("ALTER TABLE accounts ADD COLUMN avatar_url TEXT NOT NULL DEFAULT ''")
            if "avatar_at" not in account_columns:
                self.db.execute("ALTER TABLE accounts ADD COLUMN avatar_at REAL NOT NULL DEFAULT 0")
                # 升级前已查到头像的账号按刚查过计，升级后启动不再查一遍。
                self.db.execute("UPDATE accounts SET avatar_at=? WHERE avatar_url!=''", (time.time(),))
            # 2026-11-26 去掉买家头像（批量查买家主页触发平台验证），旧库的买家头像表一并删除。
            self.db.execute("DROP TABLE IF EXISTS customer_avatars")
            # 记录页删除只隐藏：决策行是“已处理”的凭据，真删会让调度器重新决策或补记 STALE。
            if "hidden_at" not in log_columns:
                self.db.execute("ALTER TABLE auto_reply_log ADD COLUMN hidden_at REAL NOT NULL DEFAULT 0")
            # 本人在闲鱼 App 发的图片：补拉历史取到的图片地址，供聊天记录显示；旧记录不回填。
            if "image_url" not in app_reply_columns:
                self.db.execute("ALTER TABLE app_replies ADD COLUMN image_url TEXT NOT NULL DEFAULT ''")
            # 闲鱼描述：同步商品时从详情页读取，与本人手写的资料（notes）分开存；description_at 为 0 表示还没读过。
            if "description" not in item_columns:
                self.db.execute("ALTER TABLE item_notes ADD COLUMN description TEXT NOT NULL DEFAULT ''")
            if "description_at" not in item_columns:
                self.db.execute("ALTER TABLE item_notes ADD COLUMN description_at REAL NOT NULL DEFAULT 0")
            # 发货说明：无需物流发货时随订单发给买家（如网盘链接），不进 AI 上下文。
            if "delivery_text" not in item_columns:
                self.db.execute("ALTER TABLE item_notes ADD COLUMN delivery_text TEXT NOT NULL DEFAULT ''")
            if "trade_text" not in shipment_columns:
                self.db.execute("ALTER TABLE shipments ADD COLUMN trade_text TEXT NOT NULL DEFAULT ''")
            # 自动发货：商品开关（须填发货说明）与发货记录来源（manual / auto）。
            if "auto_ship" not in item_columns:
                self.db.execute("ALTER TABLE item_notes ADD COLUMN auto_ship INTEGER NOT NULL DEFAULT 0")
            if "source" not in shipment_columns:
                self.db.execute("ALTER TABLE shipments ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
            # 未读标记从首次启用时算起，之前的旧会话一律视为已读，避免升级后全部置顶。
            self.db.execute("INSERT OR IGNORE INTO runtime_flags(name,value,updated_at) VALUES('unread_since',?,?)",
                            (str(time.time()), time.time()))
            # 旧备注没有 cid，按升级时已有的可信会话各保留一份。标记与复制同事务，避免重启后恢复已删备注。
            if self.db.execute("""INSERT OR IGNORE INTO runtime_flags(name,value,updated_at)
              SELECT 'chat_notes_migrated','1',? FROM sqlite_master
              WHERE type='table' AND name='customer_notes'""", (time.time(),)).rowcount:
                self.db.execute("""INSERT OR IGNORE INTO chat_notes(account_key,account_uid,cid,customer_uid,flag,note)
                  SELECT DISTINCT i.account_key,i.account_uid,i.cid,i.customer_uid,c.flag,c.note
                  FROM inbox_messages i JOIN customer_notes c
                    ON c.account_key=i.account_key AND c.account_uid=i.account_uid AND c.customer_uid=i.customer_uid
                  JOIN accounts a ON a.account_key=i.account_key AND a.expected_uid=i.account_uid
                  WHERE i.parse_state='OK'""")
            self.db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            # 2026-12-19 起删除账号连账号行一起删除、编号可复用；旧版留下的删除标记行在此补删数据和账号行。
            for (key,) in self.db.execute("SELECT account_key FROM accounts WHERE deleted_at>0").fetchall():
                self._purge_account_locked(key)
                self.db.execute("DELETE FROM accounts WHERE account_key=?", (key,))

    @classmethod
    def for_config(cls, path: Path, raw: dict) -> Store:
        """按配置打开数据库：人工暂停时长与飞书开关。主进程与桌面界面共用，避免两边参数不一致。"""
        from goofish_bridge.config import feishu_enabled

        auto = raw.get("auto_reply") or {}
        return cls(path, manual_pause_seconds=float(auto.get("manual_pause_minutes", 30)) * 60,
                   feishu_enabled=feishu_enabled(raw))

    def close(self):
        self.db.close()

    def bind_account(self, key, uid, name, now=None):
        existing = self.db.execute("SELECT expected_uid FROM accounts WHERE account_key=?", (key,)).fetchone()
        if existing and existing[0] != uid:
            raise ValueError("业务库账号 UID 不一致，禁止改绑及发送旧任务")
        with self.db:
            # 已取得闲鱼昵称的账号不再用比特窗口名覆盖显示名称。
            self.db.execute("""INSERT INTO accounts(account_key,expected_uid,name,monitor_start)
              VALUES(?,?,?,?) ON CONFLICT(account_key) DO UPDATE SET
                name=CASE WHEN accounts.nickname<>'' THEN accounts.nickname ELSE excluded.name END""",
                            (key, uid, name, now if now is not None else time.time()))

    def _notice(self, key, text, kind="NOTICE", inbox=None, reply=None):
        if not self.feishu_enabled:
            return
        self.db.execute("""INSERT OR IGNORE INTO feishu_outbox
          (delivery_id,idempotency_key,kind,inbox_message_id,reply_task_id,text,created_at)
          VALUES(?,?,?,?,?,?,?)""", (uuid4().hex, key, kind, inbox, reply, text, time.time()))

    def _card_key(self, account_key, account_uid, cid, customer_uid):
        return f"{account_key}:{account_uid}:{cid}:{customer_uid}"

    def _card_payload(self, card):
        entries = card["entries"][-12:] if card.get("expanded") else card["entries"][-4:]
        payload = {"account_name": card["account_name"],
                   "customer_name": card["customer_name"], "expanded": bool(card.get("expanded")),
                   "entries": [{key: value for key, value in entry.items()
                                if key in {"speaker", "text", "status"}} for entry in entries]}
        title, price = self._card_item_locked(card.get("card_key"))
        payload.update({k: v for k, v in (("item_title", title), ("item_price", price)) if v})
        return json.dumps(payload, ensure_ascii=False)

    def _card_item_locked(self, card_key):
        """卡片显示的会话商品：标题依次取商品资料、会话记下的闲鱼标题、商品主图记录；价格只取商品资料。"""
        row = self.db.execute("""SELECT n.title, s.item_title, p.title, n.price FROM feishu_cards c
          JOIN chat_state s ON s.account_key=c.account_key AND s.account_uid=c.account_uid AND s.cid=c.cid
          LEFT JOIN item_notes n ON n.item_id=s.item_id LEFT JOIN item_pics p ON p.item_id=s.item_id
          WHERE c.card_key=? AND s.item_id!=''""", (card_key,)).fetchone() if card_key else None
        if not row:
            return "", ""
        return next((t for t in row[:3] if t), ""), row[3] or ""

    def _refresh_chat_cards_locked(self, key, uid, cid):
        """会话商品变了：未发出的卡片任务改写内容，已发出的卡片排一次原地更新。"""
        rows = self.db.execute("SELECT * FROM feishu_cards WHERE account_key=? AND account_uid=? AND cid=?",
                               (key, uid, cid)).fetchall()
        for row in rows:
            card = {"card_key": row["card_key"], "account_name": self.account(key)["name"],
                    "customer_name": row["customer_name"], "entries": json.loads(row["transcript"]),
                    "message_id": row["message_id"], "expanded": row["expanded"]}
            pending = self.db.execute("""UPDATE feishu_outbox SET text=? WHERE card_key=? AND state='QUEUED'
              AND kind IN ('CUSTOMER_CARD','CUSTOMER_CARD_UPDATE')""", (self._card_payload(card), row["card_key"]))
            if not pending.rowcount and row["message_id"]:
                self._queue_card_locked(card)

    def _queue_card_locked(self, card, inbox_id=None):
        if not self.feishu_enabled:
            return
        kind = "CUSTOMER_CARD_UPDATE" if card.get("message_id") else "CUSTOMER_CARD"
        payload = self._card_payload(card)
        self.db.execute("""INSERT INTO feishu_outbox
          (delivery_id,idempotency_key,kind,inbox_message_id,target_message_id,card_key,text,created_at)
          VALUES(?,?,?,?,?,?,?,?)""", (uuid4().hex, f"card:{card['card_key']}:{uuid4().hex}", kind,
                                      inbox_id, card.get("message_id"), card["card_key"], payload, time.time()))

    def _card_queued_locked(self, card_key):
        """是否排过建卡任务（任何状态）。失败的由 recover 重建、结果未知的不重发，均沿用原卡片路径；
        从未排过的是飞书关闭期间只存本地的卡片。"""
        return self.db.execute("SELECT 1 FROM feishu_outbox WHERE card_key=? AND kind='CUSTOMER_CARD' LIMIT 1",
                               (card_key,)).fetchone() is not None

    def _repair_cardless_reminders_locked(self):
        """旧版本在飞书重新开启后只排提醒、不建卡片，提醒永远等不到原卡片：按会话补建卡片，提醒并入卡片。"""
        if not self.feishu_enabled:
            return
        cards = self.db.execute("""SELECT * FROM feishu_cards c WHERE message_id IS NULL AND EXISTS (
          SELECT 1 FROM feishu_outbox o WHERE o.card_key=c.card_key AND o.state='QUEUED'
            AND o.kind='CUSTOMER_REMINDER')""").fetchall()
        for card in cards:
            if self._card_queued_locked(card["card_key"]):
                continue
            # 最新一条卡住的入站消息作为建卡来源，与入库时建卡一致。
            latest = self.db.execute("""SELECT inbox_message_id FROM feishu_outbox
              WHERE card_key=? AND state='QUEUED' AND kind='CUSTOMER_REMINDER'
              ORDER BY created_at DESC, rowid DESC LIMIT 1""", (card["card_key"],)).fetchone()[0]
            self._queue_card_locked({"card_key": card["card_key"],
                                      "account_name": self.account(card["account_key"])["name"],
                                      "customer_name": card["customer_name"],
                                      "entries": json.loads(card["transcript"]), "message_id": None,
                                      "expanded": card["expanded"]}, latest)
            self.db.execute("""UPDATE feishu_outbox SET state='SUPPRESSED',error='已并入补建的客户卡片'
              WHERE card_key=? AND state='QUEUED' AND kind='CUSTOMER_REMINDER'""", (card["card_key"],))

    def _reminder_text(self, account_name, customer_name, text):
        return f"闲鱼账号：{account_name}\n客户昵称：{customer_name}\n新消息：{text}"

    def _queue_reminder_locked(self, card_key, inbox_id, account_name, customer_name, text):
        if not self.feishu_enabled:
            return
        self.db.execute("""INSERT INTO feishu_outbox
          (delivery_id,idempotency_key,kind,inbox_message_id,card_key,text,created_at)
          VALUES(?,?,'CUSTOMER_REMINDER',?,?,?,?)""",
                        (uuid4().hex, f"reminder:{inbox_id}", inbox_id, card_key,
                          self._reminder_text(account_name, customer_name, text), time.time()))

    def _queue_customer_image_locked(self, card_key, inbox_id, image_url):
        if not self.feishu_enabled:
            return
        self.db.execute("""INSERT OR IGNORE INTO feishu_outbox
          (delivery_id,idempotency_key,kind,inbox_message_id,card_key,text,created_at)
          VALUES(?,?,'CUSTOMER_IMAGE',?,?,?,?)""",
                        (uuid4().hex, f"customer-image:{inbox_id}", inbox_id,
                         card_key, image_url, time.time()))

    def _enrich_card_locked(self, existing, event, account):
        """补齐同源卡片正文；更新未投递内容，已投递摘要只补发一次正文。"""
        if event.get("message_type") != "card" or not event["text"]:
            return
        inbox_id = existing["id"]
        if existing["parse_state"] == "OK" and is_order_id(event.get("order_id")):
            if existing["order_id"] and existing["order_id"] != event["order_id"]:
                return
            if not existing["order_id"]:
                self.db.execute("UPDATE inbox_messages SET order_id=? WHERE id=?", (event["order_id"], inbox_id))
        if event["text"] in CARD_SUMMARIES:
            return
        if existing["text"] == event["text"]:
            if existing["message_type"] == "text_or_summary":
                self.db.execute("UPDATE inbox_messages SET message_type='card' WHERE id=?", (inbox_id,))
            return
        if existing["message_type"] == "card":
            # 只允许同源卡片向后推进，补拉到的旧副本不能重开已关闭或已发货的订单。
            old, new = order_stage(existing["text"]), order_stage(event["text"])
            transitions = {
                "待付款": {"待刀成", "待确认", "待发货", "已关闭"},
                "待刀成": {"待确认", "待发货", "退款中", "已关闭"},
                "待确认": {"待发货", "退款中", "已关闭"},
                "待发货": {"已发货", "交易成功", "退款中", "已关闭"},
                "退款中": {"已关闭"},
            }
            if new not in transitions.get(old, ()):
                return
        elif existing["message_type"] not in {"text_or_summary", "unsupported"}:
            return
        self.db.execute("UPDATE inbox_messages SET text=?,message_type='card' WHERE id=?",
                        (event["text"], inbox_id))
        if existing["parse_state"] != "OK":
            text = f"{account['name']}：收到无法验证路由的消息，暂不能回复。\n消息：{event['text']}"
            pending = self.db.execute("""UPDATE feishu_outbox SET text=?
              WHERE inbox_message_id=? AND kind='ANOMALY' AND state='QUEUED'""", (text, inbox_id))
            if not pending.rowcount:
                self._notice(f"card-content:{inbox_id}", text, "ANOMALY", inbox_id)
            return
        card_key = self._card_key(existing["account_key"], existing["account_uid"],
                                  existing["cid"], existing["customer_uid"])
        card = self.db.execute("SELECT * FROM feishu_cards WHERE card_key=?", (card_key,)).fetchone()
        if not card:
            return
        entries = json.loads(card["transcript"])
        matches = [entry for entry in entries if entry.get("inbox_message_id") == inbox_id]
        if not matches:
            # 旧会话没有源记录标识，仅在唯一匹配时替换，避免改错相同摘要。
            matches = [entry for entry in entries if entry.get("speaker") == "客户"
                       and not entry.get("inbox_message_id") and entry.get("text") == existing["text"]]
        if len(matches) == 1:
            matches[0].update(text=event["text"], inbox_message_id=inbox_id)
        self.db.execute("UPDATE feishu_cards SET transcript=?,updated_at=? WHERE card_key=?",
                        (json.dumps(entries, ensure_ascii=False), time.time(), card_key))
        pending = self.db.execute("""SELECT delivery_id,kind FROM feishu_outbox
          WHERE inbox_message_id=? AND state='QUEUED'
            AND kind IN ('CUSTOMER_CARD','CUSTOMER_CARD_UPDATE','CUSTOMER_REMINDER')""", (inbox_id,)).fetchall()
        reminder = self._reminder_text(account["name"], existing["customer_name"], event["text"])
        for delivery in pending:
            text = reminder if delivery["kind"] == "CUSTOMER_REMINDER" else self._card_payload({
                "card_key": card_key, "account_name": account["name"], "customer_name": card["customer_name"],
                "expanded": card["expanded"], "entries": entries,
            })
            self.db.execute("UPDATE feishu_outbox SET text=? WHERE delivery_id=?",
                            (text, delivery["delivery_id"]))
        if not pending and self.feishu_enabled:
            self.db.execute("""INSERT OR IGNORE INTO feishu_outbox
              (delivery_id,idempotency_key,kind,inbox_message_id,card_key,text,created_at)
              VALUES(?,?,'CUSTOMER_REMINDER',?,?,?,?)""",
                            (uuid4().hex, f"card-content:{inbox_id}", inbox_id,
                             card_key, reminder, time.time()))

    def _append_card_locked(self, card_key, speaker, text, status=""):
        row = self.db.execute("SELECT * FROM feishu_cards WHERE card_key=?", (card_key,)).fetchone()
        if not row:
            return
        try:
            entries = json.loads(row["transcript"])
        except (TypeError, json.JSONDecodeError):
            entries = []
        entries.append({"speaker": speaker, "text": text, **({"status": status} if status else {})})
        self.db.execute("UPDATE feishu_cards SET transcript=?,updated_at=? WHERE card_key=?",
                        (json.dumps(entries, ensure_ascii=False), time.time(), card_key))

    def notice(self, key, text):
        with self.db:
            self._notice(key, text)

    def account(self, key):
        row = self.db.execute("SELECT * FROM accounts WHERE account_key=?", (key,)).fetchone()
        if not row:
            raise ValueError("账号未初始化")
        return dict(row)

    def active_account_keys(self):
        return [row[0] for row in self.db.execute("SELECT account_key FROM accounts ORDER BY account_key")]

    def delete_account(self, key, now=None):
        """删除账号行及该账号的会话等全部数据，返回删除前尚未发出的回复和发货数量；编号之后可复用。"""
        account = self.account(key)
        with self.db:
            replies = self.db.execute("SELECT count(*) FROM reply_tasks WHERE account_key=? AND state='QUEUED'",
                                      (key,)).fetchone()[0]
            shipments = self.db.execute("SELECT count(*) FROM shipments WHERE account_key=? AND state='QUEUED'",
                                        (key,)).fetchone()[0]
            self._purge_account_locked(key)
            self.db.execute("DELETE FROM accounts WHERE account_key=?", (key,))
        return {"name": account["name"], "cancelled_replies": replies, "cancelled_shipments": shipments}

    def _purge_account_locked(self, key):
        """删除账号的会话、回复与发货记录、飞书卡片与待投递消息，以及该账号专属的规则、默认回复和商品资料。
        与账号无关的通知和商品主图不动。"""
        self.db.execute("""DELETE FROM feishu_outbox
          WHERE inbox_message_id IN (SELECT id FROM inbox_messages WHERE account_key=?)
             OR reply_task_id IN (SELECT task_id FROM reply_tasks WHERE account_key=?)
             OR card_key IN (SELECT card_key FROM feishu_cards WHERE account_key=?)""", (key, key, key))
        # 决策与飞书投递引用消息，先删。
        self.db.execute("DELETE FROM auto_reply_log WHERE account_key=? OR inbox_message_id IN "
                        "(SELECT id FROM inbox_messages WHERE account_key=?)", (key, key))
        for table in ("inbox_messages", "reply_tasks", "feishu_cards", "sync_state", "default_reply_records",
                      "chat_state", "app_replies", "chat_orders", "shipments", "keyword_rules", "default_replies",
                      "item_notes"):
            self.db.execute(f"DELETE FROM {table} WHERE account_key=?", (key,))
        self.db.execute("DELETE FROM runtime_flags WHERE name IN (?,?)", (f"auto_reply_on:{key}", f"auto_ship_on:{key}"))

    def state(self, key, state, error=""):
        current = self.account(key)
        with self.db:
            self.db.execute("UPDATE accounts SET state=?,last_activity=?,error=? WHERE account_key=?",
                            (state, time.time(), error, key))
            if current["state"] != state:
                logging.getLogger("goofish_bridge").info("账号 %s 状态 %s，错误类型 %s", key, state, error)
                if state not in {"STARTING", "ONLINE", "AUTH_REFRESHING"}:
                    labels = {"RECONNECTING": "正在重连",
                              "AUTH_REQUIRED": "消息接口认证恢复失败，自动重试，间隔逐步延长到 1 小时；若一直失败，请检查原比特窗口是否需要登录或验证",
                              "RISK_PAUSED": "风控暂停", "STOPPED": "已停止"}
                    label = labels.get(state, state)
                    self._notice(f"state:{key}:{uuid4().hex}",
                                 f"{current['name']}：{label}" + (f"（{error}）" if error else ""))

    def ingest(self, event: dict) -> str | None:
        account = self.account(event["account_key"])
        if event["account_uid"] != account["expected_uid"]:
            raise ValueError("入站账号身份与数据库绑定不符")
        if event.get("customer_uid") == event["account_uid"]:
            return None
        source_time = event.get("source_time")
        # 超出保留天数的历史消息不入库；以本机收到时间为基准，补拉旧会话也一样拦下。
        if source_time is not None and source_time < self.message_floor(event["received_at"]):
            return None
        valid = all(event.get(k) for k in ("cid", "customer_uid", "source_message_id"))
        valid = valid and event.get("parse_state") == "OK"
        inbox_id = uuid4().hex
        snapshot = json.dumps(event["item_card"], ensure_ascii=False) if valid and event.get("item_card") else ""
        with self.db:
            cursor = self.db.execute("""INSERT OR IGNORE INTO inbox_messages
            (id,account_key,account_uid,cid,customer_uid,source_message_id,source_time,received_at,
             customer_name,text,message_type,parse_state,offline,item_id,image_url,order_id,item_card)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (inbox_id, event["account_key"], event["account_uid"], event.get("cid", ""),
               event.get("customer_uid", ""), event.get("source_message_id") or None,
               source_time, event["received_at"], event.get("customer_name") or "昵称未知",
               event["text"], event["message_type"], "OK" if valid else "ERROR", int(event.get("offline", False)),
               event.get("item_id") or "", (event.get("image_url") or "") if valid else "",
               event["order_id"] if valid and event["message_type"] == "card" and is_order_id(event.get("order_id")) else "",
               snapshot))
            if cursor.rowcount and valid and event.get("item_id"):
                self._message_item_locked(event)
            if not cursor.rowcount:
                if (valid and (event.get("image_url") or event.get("item_id"))) or event.get("message_type") == "card":
                    existing = self.db.execute("""SELECT * FROM inbox_messages WHERE account_key=?
                      AND account_uid=? AND cid=? AND source_message_id=?""",
                                               (event["account_key"], event["account_uid"],
                                                event["cid"], event["source_message_id"])).fetchone()
                    if (existing and existing["parse_state"] == ("OK" if valid else "ERROR")
                            and existing["customer_uid"] == event["customer_uid"]):
                        if valid and event.get("image_url"):
                            card_key = self._card_key(event["account_key"], event["account_uid"],
                                                      event["cid"], event["customer_uid"])
                            self.db.execute("UPDATE inbox_messages SET message_type='image',image_url=? WHERE id=?",
                                            (event["image_url"], existing["id"]))
                            self._queue_customer_image_locked(card_key, existing["id"], event["image_url"])
                        self._enrich_card_locked(existing, event, account)
                        # 同一条推送的摘要可能只有会话原商品，完整卡片中的宝贝优先。
                        confirmed = (snapshot and not existing["order_id"] and event["message_type"] == "card"
                                     and existing["message_type"] in ("text_or_summary", "unsupported"))
                        if snapshot and not existing["order_id"] and (confirmed or not existing["item_card"]):
                            self.db.execute("UPDATE inbox_messages SET item_card=? WHERE id=?", (snapshot, existing["id"]))
                        if valid and event.get("item_id") and (confirmed or existing["item_id"] in ("", "0", event["item_id"])):
                            if existing["item_id"] != event["item_id"]:
                                self.db.execute("UPDATE inbox_messages SET item_id=? WHERE id=?",
                                                (event["item_id"], existing["id"]))
                            self._message_item_locked(event)
                return None
            customer_name = event.get("customer_name") or "客户"
            # 账号接入前或早于同步天数的历史只入库供本地会话页显示，不推飞书卡片、提醒或异常通知。
            history_only = source_time is not None and source_time < max(
                account["monitor_start"], self.history_floor(event["received_at"]))
            if valid and not history_only:
                card_key = self._card_key(event["account_key"], event["account_uid"],
                                          event["cid"], event["customer_uid"])
                card_row = self.db.execute("SELECT * FROM feishu_cards WHERE card_key=?", (card_key,)).fetchone()
                if card_row:
                    entries = json.loads(card_row["transcript"])
                    message_id = card_row["message_id"]
                else:
                    entries, message_id = [], None
                    self.db.execute("""INSERT INTO feishu_cards
                      (card_key,account_key,account_uid,cid,customer_uid,customer_name,transcript,updated_at)
                      VALUES(?,?,?,?,?,?,?,?)""", (card_key, event["account_key"], event["account_uid"],
                        event["cid"], event["customer_uid"], customer_name, "[]", time.time()))
                entries.append({"speaker": "客户", "text": event["text"], "inbox_message_id": inbox_id})
                self.db.execute("UPDATE feishu_cards SET customer_name=?,transcript=?,updated_at=? WHERE card_key=?",
                                (customer_name, json.dumps(entries, ensure_ascii=False), time.time(), card_key))
                # 提醒须引用原卡片；飞书关闭期间只存本地、从未建卡的会话改为补建卡片。
                if card_row and (message_id or self._card_queued_locked(card_key)):
                    self._queue_reminder_locked(card_key, inbox_id, account["name"], customer_name, event["text"])
                else:
                    self._queue_card_locked({"card_key": card_key, "account_name": account["name"],
                                              "customer_name": customer_name, "entries": entries,
                                              "message_id": message_id,
                                              "expanded": card_row["expanded"] if card_row else 0}, inbox_id)
                if event.get("image_url"):
                    self._queue_customer_image_locked(card_key, inbox_id, event["image_url"])
            elif not valid and not history_only:
                self._notice(f"inbox:{inbox_id}",
                             f"{account['name']}：收到无法验证路由的消息，暂不能回复。\n消息：{event['text']}",
                             "ANOMALY", inbox_id)
            if valid and source_time is not None:
                self.db.execute("""INSERT INTO sync_state(account_key,account_uid,cid,watermark)
                  VALUES(?,?,?,?) ON CONFLICT(account_key,account_uid,cid)
                  DO UPDATE SET watermark=MAX(watermark,excluded.watermark)""",
                                (event["account_key"], event["account_uid"], event["cid"], source_time))
        return inbox_id

    def receive_reply(self, event: dict, ttl=600, now=None):
        now = time.time() if now is None else now
        previous = self.db.execute("SELECT * FROM reply_tasks WHERE feishu_reply_message_id=?",
                                   (event["message_id"],)).fetchone()
        if previous:
            return dict(previous)
        target = self.db.execute("""SELECT i.* FROM feishu_outbox o JOIN inbox_messages i
           ON i.id=o.inbox_message_id WHERE o.feishu_message_id=? AND o.kind IN ('CUSTOMER','CUSTOMER_CARD','CUSTOMER_REMINDER','CUSTOMER_IMAGE')
           AND o.state='SERVER_ACCEPTED' AND i.parse_state='OK'""", (event["parent_id"],)).fetchone()
        if not target:
            # 旧 schema 更新可能改为重建卡片；当前卡片映射同样是已确认的固定路由。
            target = self.db.execute("SELECT * FROM feishu_cards WHERE message_id=?",
                                     (event["parent_id"],)).fetchone()
        if not target:
            # 连续回复引用上一条本人消息时，复用已冻结路由，不依赖上一条的发送结果。
            target = self.db.execute("SELECT * FROM reply_tasks WHERE feishu_reply_message_id=?",
                                     (event["parent_id"],)).fetchone()
        if not target:
            self.notice(f"reject:{event['message_id']}", "无法找到直接引用的原客户消息，未发送。请引用机器人转发的原客户消息。")
            return None
        # 已删除账号只读：与本地回复一致，旧卡片的引用回复不入队。
        account = self.account(target["account_key"])
        if target["account_uid"] != account["expected_uid"]:
            raise ValueError("引用目标账号绑定已变更，拒绝发送")
        created = event["create_time"] / 1000
        if created > now + 30:
            self.notice(f"reject:{event['message_id']}", "消息时间异常，未发送，请重新引用提交。")
            return None
        state = "EXPIRED" if created + ttl <= now else "QUEUED"
        task = uuid4().hex
        card = self.db.execute("""SELECT card_key FROM feishu_cards
          WHERE account_key=? AND account_uid=? AND cid=? AND customer_uid=?""",
                              (target["account_key"], target["account_uid"], target["cid"], target["customer_uid"])).fetchone()
        with self.db:
            self.db.execute("""INSERT INTO reply_tasks
              (task_id,feishu_reply_message_id,event_id,account_key,account_uid,cid,customer_uid,
               text,created_at,expires_at,state,card_key,message_type,image_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (task, event["message_id"], event.get("event_id", ""), target["account_key"],
                             target["account_uid"], target["cid"], target["customer_uid"], event["text"],
                             created, created + ttl, state, card["card_key"] if card else None,
                             event.get("message_type", "text"), event.get("image_key", "")))
            if state != "QUEUED":
                self._receipt(task, state)
            else:
                self._manual_locked(target["account_key"], target["account_uid"], target["cid"],
                                    "飞书人工回复", now)
        return self.task(task)

    def receive_card_reply(self, event, ttl=600, now=None):
        """通过卡片消息 ID 定位客户，不要求引用消息。"""
        now = time.time() if now is None else now
        text = (event.get("text") or "").strip()
        if not text or len(text) > reply_rules.MAX_REPLY_LENGTH:
            self.notice(f"card-reject:{event['message_id']}",
                        f"回复内容为空或超过 {reply_rules.MAX_REPLY_LENGTH} 字符，未发送。")
            return None
        previous = self.db.execute("SELECT * FROM reply_tasks WHERE feishu_reply_message_id=?",
                                   (event["message_id"],)).fetchone()
        if previous:
            return dict(previous)
        card = self.db.execute("SELECT * FROM feishu_cards WHERE message_id=?", (event["card_message_id"],)).fetchone()
        if not card:
            self.notice(f"card-reject:{event['message_id']}", "卡片已失效，请等待新的客户消息卡片。")
            return None
        account = self.account(card["account_key"])
        if card["account_uid"] != account["expected_uid"]:
            raise ValueError("卡片目标账号绑定已变更，拒绝发送")
        created = event.get("create_time", now)
        state = "EXPIRED" if created + ttl <= now else "QUEUED"
        task = uuid4().hex
        with self.db:
            self.db.execute("""INSERT INTO reply_tasks
              (task_id,feishu_reply_message_id,event_id,account_key,account_uid,cid,customer_uid,
               text,created_at,expires_at,state,card_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (task, event["message_id"], event.get("event_id", ""), card["account_key"],
                             card["account_uid"], card["cid"], card["customer_uid"], text,
                             created, created + ttl, state, card["card_key"]))
            if state != "QUEUED":
                self._append_card_locked(card["card_key"], "系统", text, "已过期，未发送")
                self._receipt(task, state)
            else:
                self._manual_locked(card["account_key"], card["account_uid"], card["cid"], "飞书人工回复", now)
        return self.task(task)

    def set_card_view(self, card_message_id, expanded):
        """切换卡片展示范围，不改变本地完整会话记录。"""
        with self.db:
            row = self.db.execute("SELECT * FROM feishu_cards WHERE message_id=?", (card_message_id,)).fetchone()
            if not row:
                return False
            value = int(bool(expanded))
            self.db.execute("UPDATE feishu_cards SET expanded=?,updated_at=? WHERE card_key=?",
                            (value, time.time(), row["card_key"]))
            self._queue_card_locked({"card_key": row["card_key"],
                                     "account_name": self.account(row["account_key"])["name"],
                                     "customer_name": row["customer_name"],
                                     "entries": json.loads(row["transcript"]),
                                     "message_id": row["message_id"], "expanded": value})
        return True

    def task(self, task):
        row = self.db.execute("SELECT * FROM reply_tasks WHERE task_id=?", (task,)).fetchone()
        return dict(row) if row else None

    def _receipt(self, task, state):
        # 正常排队和发送成功只记本地，避免逐句回执打断详情页中的连续回复。
        if state not in {"FAILED", "UNKNOWN", "EXPIRED"}:
            return
        row = self.task(task)
        labels = {"FAILED": "发送失败", "UNKNOWN": "结果待确认",
                  "EXPIRED": "已过期，未发送"}
        card = self.db.execute("SELECT customer_name FROM feishu_cards WHERE card_key=?",
                               (row["card_key"],)).fetchone()
        prefix = (f"闲鱼账号：{self.account(row['account_key'])['name']}\n"
                  f"客户昵称：{card['customer_name'] if card else '客户'}\n")
        detail = f"\n原因：{row['error']}" if row["message_type"] == "image" and row["error"] else ""
        self._notice(f"receipt:{task}:{state}",
                     f"{prefix}回复：{row['text']}\n状态：{labels[state]}{detail}",
                     "RECEIPT", reply=task)

    def recover(self):
        with self.db:
            for row in self.db.execute("SELECT task_id FROM reply_tasks WHERE state='DISPATCHING'").fetchall():
                self.db.execute("UPDATE reply_tasks SET state='UNKNOWN' WHERE task_id=?", (row[0],))
                self._receipt(row[0], "UNKNOWN")
            self.db.execute("UPDATE feishu_outbox SET state='UNKNOWN' WHERE state='DISPATCHING'")
            self._repair_cardless_reminders_locked()
            # 发货请求可能已到达平台，不自动重发；由本人确认后重新提交。
            self.db.execute("""UPDATE shipments SET state='UNKNOWN',error='服务重启，发货结果待确认'
              WHERE state='DISPATCHING'""")
            # 保留旧回执记录，但升级后不再投递尚未发出的正常状态通知。
            self.db.execute("""UPDATE feishu_outbox SET state='SUPPRESSED',error='正常回复状态已改为静默'
              WHERE state='QUEUED' AND kind='RECEIPT'
                AND (idempotency_key LIKE 'receipt:%:SERVER_ACCEPTED'
                     OR idempotency_key LIKE 'receipt:%:QUEUED')""")
            # 历史同步告警只保存在本地日志，不再向飞书展示；清理旧版本遗留的待发送提示。
            self.db.execute("""UPDATE feishu_outbox SET state='FAILED', error='历史同步提示已按展示策略抑制'
               WHERE state='QUEUED' AND kind='NOTICE'
                 AND (text LIKE '%历史%' OR text LIKE '%补拉%' OR text LIKE '%会话%')""")
            # 重启不刷新现有卡片，防止客户端未提交草稿被覆盖。
            self.db.execute("""UPDATE feishu_outbox SET state='FAILED',error='重启后请主动刷新卡片'
              WHERE kind='CUSTOMER_CARD_UPDATE' AND inbox_message_id IS NULL AND state='QUEUED'""")
            # 只恢复明确失败的首次建卡；未知投递不重发，避免重复建卡。
            for row in self.db.execute("SELECT * FROM feishu_cards WHERE message_id IS NULL").fetchall():
                pending = self.db.execute("""SELECT 1 FROM feishu_outbox
                  WHERE card_key=? AND kind IN ('CUSTOMER_CARD','CUSTOMER_CARD_UPDATE')
                    AND state IN ('QUEUED','DISPATCHING','UNKNOWN','SERVER_ACCEPTED') LIMIT 1""", (row["card_key"],)).fetchone()
                failed = self.db.execute("""SELECT inbox_message_id FROM feishu_outbox
                  WHERE card_key=? AND kind='CUSTOMER_CARD' AND state='FAILED'
                  ORDER BY created_at,rowid LIMIT 1""", (row["card_key"],)).fetchone()
                if not pending and failed:
                    self._queue_card_locked({"card_key": row["card_key"],
                                             "account_name": self.account(row["account_key"])["name"],
                                             "customer_name": row["customer_name"],
                                             "entries": json.loads(row["transcript"]),
                                             "message_id": row["message_id"], "expanded": row["expanded"]},
                                            failed["inbox_message_id"])
            self.db.execute("UPDATE accounts SET state='STOPPED'")

    def expire(self, now=None):
        now = time.time() if now is None else now
        with self.db:
            for row in self.db.execute("SELECT task_id FROM reply_tasks WHERE state='QUEUED' AND expires_at<=?", (now,)).fetchall():
                self.db.execute("UPDATE reply_tasks SET state='EXPIRED' WHERE task_id=?", (row[0],))
                self._receipt(row[0], "EXPIRED")

    def claim_reply(self, key, request_id, client_uuid, now=None):
        now = time.time() if now is None else now
        account = self.account(key)
        if account["state"] != "ONLINE" or now - account["last_send"] < REPLY_INTERVAL_SECONDS:
            return None
        busy = self.db.execute("SELECT 1 FROM reply_tasks WHERE account_key=? AND state='DISPATCHING'", (key,)).fetchone()
        if busy:
            return None
        row = self.db.execute("""SELECT * FROM reply_tasks WHERE account_key=? AND account_uid=?
           AND state='QUEUED' AND expires_at>? ORDER BY created_at,rowid LIMIT 1""",
                              (key, account["expected_uid"], now)).fetchone()
        if not row:
            return None
        with self.db:
            self.db.execute("UPDATE reply_tasks SET state='DISPATCHING',request_id=?,client_uuid=? WHERE task_id=?",
                            (request_id, client_uuid, row["task_id"]))
            self.db.execute("UPDATE accounts SET last_send=? WHERE account_key=?", (now, key))
        return self.task(row["task_id"])

    def finish_reply(self, task, state, message_id="", error=""):
        if state not in {"SERVER_ACCEPTED", "UNKNOWN", "FAILED", "EXPIRED"}:
            raise ValueError("无效回复终态")
        with self.db:
            before = self.db.execute("SELECT * FROM reply_tasks WHERE task_id=? AND state='DISPATCHING'",
                                    (task,)).fetchone()
            cursor = self.db.execute("""UPDATE reply_tasks SET state=?,server_message_id=?,error=?
               WHERE task_id=? AND state='DISPATCHING'""", (state, message_id, error, task))
            if cursor.rowcount:
                if before and before["card_key"]:
                    labels = {"SERVER_ACCEPTED": "发送成功", "FAILED": "发送失败",
                              "UNKNOWN": "结果待确认", "EXPIRED": "已过期，未发送"}
                    self._append_card_locked(before["card_key"], "我方", before["text"], labels[state])
                self._receipt(task, state)
                logging.getLogger("goofish_bridge").info("回复任务终态：%s", state)

    def claim_outbox(self):
        row = self.db.execute("""SELECT o.* FROM feishu_outbox o
          LEFT JOIN feishu_cards c ON c.card_key=o.card_key
           WHERE o.state='QUEUED' AND (o.kind NOT IN ('CUSTOMER_REMINDER','CUSTOMER_IMAGE')
             OR c.message_id IS NOT NULL)
          ORDER BY o.created_at,o.rowid LIMIT 1""").fetchone()
        if not row:
            return None
        delivery = dict(row)
        with self.db:
            card = self.db.execute("SELECT * FROM feishu_cards WHERE card_key=?",
                                   (row["card_key"],)).fetchone()
            # 兼容升级前排队的入站卡片更新及重复建卡，投递时固定引用当前原卡片。
            if card and card["message_id"] and row["inbox_message_id"] and row["kind"] in {
                    "CUSTOMER_CARD", "CUSTOMER_CARD_UPDATE", "CUSTOMER_REMINDER"}:
                inbox = self.db.execute("SELECT * FROM inbox_messages WHERE id=?",
                                        (row["inbox_message_id"],)).fetchone()
                delivery.update(kind="CUSTOMER_REMINDER", target_message_id=card["message_id"],
                                text=self._reminder_text(self.account(inbox["account_key"])["name"],
                                                         inbox["customer_name"], inbox["text"]))
                self.db.execute("UPDATE feishu_outbox SET kind=?,target_message_id=?,text=? WHERE delivery_id=?",
                                 (delivery["kind"], delivery["target_message_id"], delivery["text"], row["delivery_id"]))
            elif card and card["message_id"] and row["kind"] == "CUSTOMER_IMAGE":
                delivery["target_message_id"] = card["message_id"]
                self.db.execute("UPDATE feishu_outbox SET target_message_id=? WHERE delivery_id=?",
                                (card["message_id"], row["delivery_id"]))
            self.db.execute("UPDATE feishu_outbox SET state='DISPATCHING' WHERE delivery_id=?", (row["delivery_id"],))
        return delivery

    def finish_outbox(self, delivery, state, message_id=None, error=""):
        if state not in {"SERVER_ACCEPTED", "UNKNOWN", "FAILED"}:
            raise ValueError("无效飞书终态")
        with self.db:
            row = self.db.execute("SELECT * FROM feishu_outbox WHERE delivery_id=? AND state='DISPATCHING'",
                                  (delivery,)).fetchone()
            if state == "SERVER_ACCEPTED" and not message_id and not (
                    row and row["kind"] == "CUSTOMER_CARD_UPDATE" and row["target_message_id"]):
                raise ValueError("飞书接受回包必须包含 message_id")
            stored_message_id = None if row and row["kind"] == "CUSTOMER_CARD_UPDATE" else (
                message_id or (row["target_message_id"] if row and row["kind"] == "CUSTOMER_CARD" else None))
            self.db.execute("""UPDATE feishu_outbox SET state=?,feishu_message_id=?,error=?
               WHERE delivery_id=? AND state='DISPATCHING'""",
                              (state, stored_message_id, error, delivery))
            if row and row["kind"] == "CUSTOMER_IMAGE" and state in {"FAILED", "UNKNOWN"}:
                inbox = self.db.execute("SELECT * FROM inbox_messages WHERE id=?",
                                        (row["inbox_message_id"],)).fetchone()
                account_name = self.account(inbox["account_key"])["name"] if inbox else "闲鱼账号"
                if state == "FAILED":
                    text = f"{account_name}：客户图片转发失败（{error}），请到闲鱼查看原图。"
                else:
                    text = f"{account_name}：客户图片投递结果待确认，请先核对飞书，不要重复发送。"
                self._notice(f"customer-image-error:{delivery}", text, "NOTICE", row["inbox_message_id"])
            if row and row["kind"] in {"CUSTOMER_CARD", "CUSTOMER_CARD_UPDATE"} and state == "SERVER_ACCEPTED":
                current_message_id = message_id or row["target_message_id"]
                self.db.execute("UPDATE feishu_cards SET message_id=?,updated_at=? WHERE card_key=?",
                                (current_message_id, time.time(), row["card_key"]))

    def sync_positions(self, key):
        return [dict(r) for r in self.db.execute("SELECT * FROM sync_state WHERE account_key=?", (key,))]

    def sync_result(self, key, uid, cid, complete, gap, checkpoint=None):
        account = self.account(key)
        with self.db:
            self.db.execute("""INSERT INTO sync_state(account_key,account_uid,cid,watermark,complete,gap)
              VALUES(?,?,?,?,?,?) ON CONFLICT(account_key,account_uid,cid)
              DO UPDATE SET complete=excluded.complete,gap=excluded.gap""",
                            (key, uid, cid, account["monitor_start"], int(complete), gap))
            if complete:
                # 同一会话可能已有更新的实时推送入库，检查点只到本次完整历史覆盖的位置。
                self.db.execute("""UPDATE sync_state SET checkpoint=MAX(checkpoint,MIN(watermark,COALESCE(?,watermark)))
                  WHERE account_key=? AND account_uid=? AND cid=?""", (checkpoint, key, uid, cid))
            if gap:
                logging.getLogger("goofish_bridge").warning(
                    "账号 %s 历史同步未完整：%s", account["name"], gap)

    def status_text(self, keys=None):
        """飞书“状态”回复：只列本次运行的账号（未给出时列全部账号），显示闲鱼昵称与中文状态。"""
        rows = self.db.execute("SELECT account_key,name,state FROM accounts ORDER BY account_key")
        accounts = [f"{r['name']}：{ACCOUNT_STATE_LABELS.get(r['state'], r['state'])}" for r in rows
                    if keys is None or r["account_key"] in keys]
        pending = self.db.execute("SELECT count(*) FROM reply_tasks WHERE state IN ('QUEUED','DISPATCHING')").fetchone()[0]
        errors = self.db.execute("SELECT count(*) FROM reply_tasks WHERE state IN ('UNKNOWN','FAILED','EXPIRED')").fetchone()[0]
        unknown_outbox = self.db.execute("SELECT count(*) FROM feishu_outbox WHERE state IN ('UNKNOWN','FAILED')").fetchone()[0]
        return "\n".join(accounts + [f"待发送回复：{pending}", f"异常回复：{errors}", f"异常飞书投递：{unknown_outbox}"])

    def _keyword_rule_values(self, scope, keywords, reply, account_key, item_id, match_mode):
        scope, account_key, item_id = reply_rules.normalize_scope(scope, account_key, item_id)
        if match_mode not in reply_rules.MATCH_MODES:
            raise ValueError("匹配方式只能是 contains 或 exact")
        if account_key:
            self.account(account_key)
        return (scope, account_key, item_id,
                json.dumps(reply_rules.normalize_keywords(keywords), ensure_ascii=False),
                match_mode, reply_rules.normalize_reply(reply))

    def _insert_keyword_rule_locked(self, values, enabled, now):
        rule_id = uuid4().hex
        self.db.execute("""INSERT INTO keyword_rules
          (rule_id,scope,account_key,item_id,keywords,match_mode,reply,enabled,created_at,updated_at)
          VALUES(?,?,?,?,?,?,?,?,?,?)""", (rule_id, *values, int(bool(enabled)), now, now))
        return rule_id

    def save_keyword_rule(self, scope, keywords, reply, account_key="", item_id="",
                          match_mode="contains", enabled=True, rule_id=None, now=None):
        """新增或修改关键词规则；修改保留创建时间，使同长度关键词的先后顺序稳定。"""
        values = self._keyword_rule_values(scope, keywords, reply, account_key, item_id, match_mode)
        now = time.time() if now is None else now
        with self.db:
            if rule_id:
                cursor = self.db.execute("""UPDATE keyword_rules SET scope=?,account_key=?,item_id=?,
                  keywords=?,match_mode=?,reply=?,enabled=?,updated_at=? WHERE rule_id=?""",
                                         (*values, int(bool(enabled)), now, rule_id))
                if not cursor.rowcount:
                    raise ValueError("关键词规则不存在")
            else:
                rule_id = self._insert_keyword_rule_locked(values, enabled, now)
        return self.keyword_rule(rule_id)

    def _keyword_rule_row(self, row):
        rule = dict(row)
        rule.update(keywords=json.loads(rule["keywords"]), enabled=bool(rule["enabled"]))
        return rule

    def keyword_rule(self, rule_id):
        row = self.db.execute("SELECT * FROM keyword_rules WHERE rule_id=?", (rule_id,)).fetchone()
        if not row:
            raise ValueError("关键词规则不存在")
        return self._keyword_rule_row(row)

    def keyword_rules(self):
        return [self._keyword_rule_row(row) for row in
                self.db.execute("SELECT * FROM keyword_rules ORDER BY created_at,rowid")]

    def delete_keyword_rule(self, rule_id):
        with self.db:
            return bool(self.db.execute("DELETE FROM keyword_rules WHERE rule_id=?", (rule_id,)).rowcount)

    def save_default_reply(self, scope, reply, account_key="", item_id="", once_per_chat=True,
                           enabled=True, now=None):
        """每个范围目标只有一条默认回复，重复保存即覆盖。"""
        scope, account_key, item_id = reply_rules.normalize_scope(scope, account_key, item_id)
        reply = reply_rules.normalize_reply(reply, allow_empty=False)
        if account_key:
            self.account(account_key)
        with self.db:
            self.db.execute("""INSERT INTO default_replies
              (scope,account_key,item_id,reply,once_per_chat,enabled,updated_at) VALUES(?,?,?,?,?,?,?)
              ON CONFLICT(scope,account_key,item_id) DO UPDATE SET reply=excluded.reply,
                once_per_chat=excluded.once_per_chat,enabled=excluded.enabled,updated_at=excluded.updated_at""",
                            (scope, account_key, item_id, reply, int(bool(once_per_chat)), int(bool(enabled)),
                             time.time() if now is None else now))
        return next(d for d in self.default_replies()
                    if (d["scope"], d["account_key"], d["item_id"]) == (scope, account_key, item_id))

    def default_replies(self):
        rows = self.db.execute("SELECT * FROM default_replies ORDER BY scope,account_key,item_id")
        return [{**dict(row), "once_per_chat": bool(row["once_per_chat"]), "enabled": bool(row["enabled"])}
                for row in rows]

    def delete_default_reply(self, scope, account_key="", item_id=""):
        with self.db:
            return bool(self.db.execute("DELETE FROM default_replies WHERE scope=? AND account_key=? AND item_id=?",
                                        (scope, account_key, item_id)).rowcount)

    def default_reply_used(self, account_key, account_uid, cid):
        return self.db.execute("""SELECT 1 FROM default_reply_records
          WHERE account_key=? AND account_uid=? AND cid=?""", (account_key, account_uid, cid)).fetchone() is not None

    def ensure_builtin_rules(self, now=None):
        """内置常见咨询规则只写入一次，以 runtime_flags.builtin_rules_seeded 为标记，用户删除后不再补回。

        已有任何规则时只打标记不写入；返回写入的关键词规则数。"""
        if self.db.execute("SELECT 1 FROM runtime_flags WHERE name='builtin_rules_seeded'").fetchone():
            return 0
        now = time.time() if now is None else now
        empty = not (self.db.execute("SELECT 1 FROM keyword_rules LIMIT 1").fetchone()
                     or self.db.execute("SELECT 1 FROM default_replies LIMIT 1").fetchone())
        with self.db:
            self.db.execute("INSERT INTO runtime_flags(name,value,updated_at) VALUES('builtin_rules_seeded','1',?)",
                            (now,))
            if not empty:
                return 0
            for offset, rule in enumerate(reply_rules.COMMON_KEYWORD_RULES):
                values = self._keyword_rule_values("global", rule["keywords"], rule["reply"], "", "",
                                                   rule["match_mode"])
                # 递增创建时间，保持模板中的先后顺序。
                self._insert_keyword_rule_locked(values, True, now + offset / 1000)
            default = reply_rules.COMMON_DEFAULT_REPLY
            self.db.execute("""INSERT INTO default_replies
              (scope,account_key,item_id,reply,once_per_chat,enabled,updated_at) VALUES('global','','',?,?,1,?)""",
                            (default["reply"], int(default["once_per_chat"]), now))
        return len(reply_rules.COMMON_KEYWORD_RULES)

    def _chat_state(self, key, uid, cid):
        row = self.db.execute("SELECT * FROM chat_state WHERE account_key=? AND account_uid=? AND cid=?",
                              (key, uid, cid)).fetchone()
        return dict(row) if row else {"item_id": "", "bargain_count": 0, "paused_until": 0, "pause_reason": "",
                                      "manual_at": 0, "manual_reason": "", "item_title": "", "read_at": 0}

    def _pause_locked(self, key, uid, cid, reason, now, seconds=None):
        until = now + (self.manual_pause_seconds if seconds is None else seconds)
        self.db.execute("""INSERT INTO chat_state(account_key,account_uid,cid,paused_until,pause_reason,updated_at)
          VALUES(?,?,?,?,?,?) ON CONFLICT(account_key,account_uid,cid) DO UPDATE SET
            paused_until=MAX(paused_until,excluded.paused_until),pause_reason=excluded.pause_reason,
            updated_at=excluded.updated_at""", (key, uid, cid, until, reason, now))

    def _manual_locked(self, key, uid, cid, reason, now):
        self.db.execute("""INSERT INTO chat_state(account_key,account_uid,cid,manual_at,manual_reason,updated_at)
          VALUES(?,?,?,?,?,?) ON CONFLICT(account_key,account_uid,cid) DO UPDATE SET
            manual_at=MAX(manual_at,excluded.manual_at),manual_reason=excluded.manual_reason,
            updated_at=excluded.updated_at""", (key, uid, cid, now, reason, now))

    def mark_manual(self, key, uid, cid, reason, now=None):
        """人工回复（App、飞书、本地界面）：会话进入人工优先，此后买家消息先等人工回复，超时再自动回复。"""
        with self.db:
            self._manual_locked(key, uid, cid, reason, time.time() if now is None else now)

    def record_buyer_reads(self, key, uid, reads):
        """只记首次收到的已读证据。历史重叠和推送重放不能刷新会话时间或回退状态。"""
        now = time.time()
        with self.db:
            self.db.executemany("""INSERT INTO buyer_reads(account_key,account_uid,cid,message_id,received_at)
              VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING""",
                                ((key, uid, cid, mid, now) for cid, mid in reads))

    def record_app_reply(self, key, uid, cid, source_message_id, text, now=None):
        """本人在闲鱼 App 发的回复：标记人工优先，并保存正文供界面聊天记录和 AI 上下文使用；按源消息 ID 去重。

        本程序发出的回复被服务端回推时（账号进程重启后内存回显记录已丢失），按服务端消息 ID 识别并跳过。"""
        now = time.time() if now is None else now
        with self.db:
            if source_message_id and self.db.execute("""SELECT 1 FROM reply_tasks WHERE account_key=? AND account_uid=?
              AND server_message_id=?""", (key, uid, source_message_id)).fetchone():
                return False
            self._manual_locked(key, uid, cid, "闲鱼App人工回复", now)
            return bool(self.db.execute("""INSERT OR IGNORE INTO app_replies
              (account_key,account_uid,cid,source_message_id,text,created_at) VALUES(?,?,?,?,?,?)""",
                                        (key, uid, cid, source_message_id, (text or "")[:reply_rules.MAX_REPLY_LENGTH], now)).rowcount)

    def record_history_reply(self, key, uid, cid, source_message_id, text, source_time, now=None, image_url="",
                             item_card=None):
        """补拉历史中本人发的消息：只入库供聊天记录和 AI 上下文显示，不标人工优先；时间取消息时间以便与买家消息交替排序。

        图片带 image_url；实时推送已按摘要“[图片]”记下的同一条消息，在此补上图片地址。"""
        now = time.time() if now is None else now
        if not text or not source_message_id or source_time < self.message_floor(now):
            return False
        with self.db:
            # 本程序发出的回复已在 reply_tasks 中显示，按服务端消息 ID 跳过，避免重复。
            if self.db.execute("""SELECT 1 FROM reply_tasks WHERE account_key=? AND account_uid=?
              AND server_message_id=?""", (key, uid, source_message_id)).fetchone():
                return False
            snapshot = json.dumps(item_card, ensure_ascii=False) if item_card else ""
            if snapshot:
                self.db.execute("""UPDATE app_replies SET item_card=?,text=? WHERE account_key=? AND account_uid=?
                  AND cid=? AND source_message_id=? AND item_card=''""",
                                (snapshot, text, key, uid, cid, source_message_id))
            if image_url:
                self.db.execute("""UPDATE app_replies SET image_url=? WHERE account_key=? AND account_uid=?
                  AND source_message_id=? AND image_url=''""", (image_url, key, uid, source_message_id))
            return bool(self.db.execute("""INSERT OR IGNORE INTO app_replies
              (account_key,account_uid,cid,source_message_id,text,created_at,image_url,item_card) VALUES(?,?,?,?,?,?,?,?)""",
                                        (key, uid, cid, source_message_id, text[:reply_rules.MAX_REPLY_LENGTH], source_time,
                                         image_url, snapshot)).rowcount)

    def pause_chat(self, key, uid, cid, reason, now=None, seconds=None, forever=False):
        """界面手动暂停：彻底暂停该会话自动回复，默认 manual_pause_seconds；多次暂停取较晚的截止时间。

        forever 为界面关闭本会话自动回复：截止时间记为 PAUSE_FOREVER，直到打开（resume_chat）。"""
        now = time.time() if now is None else now
        with self.db:
            self._pause_locked(key, uid, cid, reason, now, PAUSE_FOREVER - now if forever else seconds)

    def resume_chat(self, key, uid, cid, now=None):
        with self.db:
            self.db.execute("""UPDATE chat_state SET paused_until=0,pause_reason='',manual_at=0,manual_reason='',
              updated_at=?
              WHERE account_key=? AND account_uid=? AND cid=?""", (time.time() if now is None else now, key, uid, cid))

    def chat_paused(self, key, uid, cid, now=None):
        return self._chat_state(key, uid, cid)["paused_until"] > (time.time() if now is None else now)

    def _message_item_locked(self, event):
        self._set_chat_item_locked(event["account_key"], event["account_uid"], event["cid"], event["item_id"],
                                   event.get("item_title", ""), event.get("item_pic", ""),
                                   event.get("source_time") or event["received_at"], bool(event.get("item_shared")))

    def set_chat_item(self, key, uid, cid, item_id, title="", pic="", now=None):
        """会话激活带来的商品与消息商品共用写入逻辑。"""
        if not is_item_id(item_id):
            raise ValueError("商品 ID 只能是 1～20 位数字")
        with self.db:
            self._set_chat_item_locked(key, uid, cid, item_id, title, pic, time.time() if now is None else now, False)

    def _set_chat_item_locked(self, key, uid, cid, item_id, title, pic, at, shared):
        previous = self._chat_state(key, uid, cid)
        # 补拉顺序可能与发送顺序相反。只按商品时间比较，已读和人工接管也会改 updated_at。
        if at < previous.get("item_at", 0):
            return
        title = (title or "").strip()[:200]
        pic = pic if isinstance(pic, str) and len(pic) <= 2048 and pic.startswith("https://") else ""
        new_title = title
        if previous["item_id"] == item_id:
            title = title or previous["item_title"]
            shared = shared and bool(previous.get("item_shared"))
        self.db.execute("""INSERT INTO chat_state(account_key,account_uid,cid,item_id,item_title,item_at,item_shared,updated_at)
          VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(account_key,account_uid,cid) DO UPDATE SET
            item_id=excluded.item_id,item_title=excluded.item_title,item_at=excluded.item_at,
            item_shared=excluded.item_shared,updated_at=excluded.updated_at""",
                        (key, uid, cid, item_id, title, at, int(shared), time.time()))
        if pic or new_title:
            self.db.execute("""INSERT INTO item_pics(item_id,pic_url,title,updated_at) VALUES(?,?,?,?)
              ON CONFLICT(item_id) DO UPDATE SET
                pic_url=CASE WHEN excluded.pic_url!='' THEN excluded.pic_url ELSE pic_url END,
                title=CASE WHEN excluded.title!='' THEN excluded.title ELSE title END,
                updated_at=excluded.updated_at WHERE item_pics.updated_at<=excluded.updated_at""",
                            (item_id, pic, new_title, at))
        if (previous["item_id"], previous["item_title"]) != (item_id, title):
            self._refresh_chat_cards_locked(key, uid, cid)

    def item_pics(self, item_ids):
        """按商品 ID 取已记录的主图与标题：{item_id: {"pic": ..., "title": ...}}，没有记录的商品不出现。"""
        ids = sorted({i for i in item_ids if isinstance(i, str) and i})[:50]
        if not ids:
            return {}
        rows = self.db.execute(f"""SELECT item_id,pic_url,title,sync_pic,cache_version FROM item_pics
          WHERE item_id IN ({','.join('?' * len(ids))})""", ids)
        return {r["item_id"]: {"pic": r["pic_url"], "title": r["title"]} |
                {k: r[k] for k in ("sync_pic", "cache_version") if r[k]} for r in rows}

    def item_image_sources(self):
        """同步地址和上次成功下载的地址，按商品 ID 批量读取。"""
        rows = self.db.execute("SELECT item_id,sync_pic,cached_url FROM item_pics WHERE sync_pic<>''")
        return {row[0]: (row[1], row[2]) for row in rows}

    def set_account_avatar(self, key, uid, url, nickname="", now=None):
        """记录本店头像与闲鱼昵称及查询时间；只更新 UID 一致且未删除的账号，非 https 或超长地址记为空。

        昵称非空时同时写入显示名称 name；为空（没取到）时保留原名称和已有昵称。"""
        url = url if isinstance(url, str) and len(url) <= 2048 and url.startswith("https://") else ""
        nickname = nickname.strip() if isinstance(nickname, str) and len(nickname.strip()) <= 50 else ""
        with self.db:
            self.db.execute("""UPDATE accounts SET avatar_url=?, avatar_at=?, nickname=COALESCE(NULLIF(?,''),nickname),
              name=COALESCE(NULLIF(?,''),name) WHERE account_key=? AND expected_uid=?""",
                            (url, time.time() if now is None else now, nickname, nickname, key, uid))

    def own_avatar_due(self, key, now=None):
        """账号进程启动时是否查本店头像：还没查过或查过超过 OWN_AVATAR_REFRESH_SECONDS。"""
        now = time.time() if now is None else now
        row = self.db.execute("SELECT avatar_at FROM accounts WHERE account_key=?", (key,)).fetchone()
        return row is None or not row[0] or row[0] < now - OWN_AVATAR_REFRESH_SECONDS

    def record_chat_order(self, key, uid, cid, order_id, item_id="", source="", now=None):
        """记录会话中识别到的订单号；同一订单重复出现只刷新时间，已知商品 ID 不被空值覆盖。"""
        if not is_order_id(order_id):
            raise ValueError("订单号只能是 6～25 位数字")
        item_id = item_id if is_item_id(item_id) else ""
        now = time.time() if now is None else now
        with self.db:
            self.db.execute("""INSERT INTO chat_orders(account_key,account_uid,order_id,cid,item_id,source,
                first_seen_at,updated_at) VALUES(?,?,?,?,?,?,?,?)
              ON CONFLICT(account_key,account_uid,order_id) DO UPDATE SET
                item_id=CASE WHEN excluded.item_id!='' THEN excluded.item_id ELSE item_id END,
                updated_at=excluded.updated_at""",
                            (key, uid, order_id, cid, item_id, str(source or "")[:20], now, now))

    def _order_groups(self, key, uid, cid=None, *, since=None):
        """一次读取订单和对应卡片。仅会话内唯一订单可沿用无单号的状态，旧库多单不猜归属。"""
        params = (key, uid) if cid is None else (key, uid, cid)
        scope = "" if cid is None else " AND o.cid=?"
        rows = self.db.execute(f"""SELECT o.cid,o.order_id,o.item_id,o.source,o.first_seen_at,o.updated_at,
                 s.state AS shipment_state
          FROM chat_orders o LEFT JOIN shipments s USING(account_key,account_uid,order_id)
          WHERE o.account_key=? AND o.account_uid=?{scope}
          ORDER BY o.first_seen_at DESC,o.updated_at DESC""", params)
        groups = {}
        for row in rows:
            groups.setdefault(row["cid"], {})[row["order_id"]] = dict(row)
        if not groups:
            return
        # 用平台时间比较同一订单的状态，补拉时较早的卡片可能最后才入库。
        if since is not None:
            # 自动发货只查最近有付款的会话，仍要纳入同会话的旧订单判断是否多单待发。
            scope += """ AND o.cid IN (SELECT cid FROM inbox_messages WHERE account_key=? AND account_uid=?
                AND COALESCE(source_time,received_at)>=? AND parse_state='OK'
                AND (message_type='card' OR is_notice(text)) AND order_stage(text)='待发货')"""
            params = (*params, key, uid, since)
        cards = self.db.execute(f"""SELECT o.cid,o.order_id,o.customer_uid,o.text,o.source_time,
                 COALESCE(o.source_time,o.received_at) AS at
          FROM inbox_messages o WHERE o.account_key=? AND o.account_uid=?{scope}
            AND o.parse_state='OK' AND (o.message_type='card' OR is_notice(o.text))
          ORDER BY at,o.rowid""", params)
        unresolved, roles = {}, {}
        for card in cards:
            chat = card["cid"]
            if chat not in groups:
                continue
            if since is not None and (role := order_role(card["text"])):
                roles[chat] = role
            if not (stage := order_stage(card["text"])):
                continue
            orders = groups[chat]
            number = card["order_id"]
            if not number and len(orders) == 1:
                number = next(iter(orders))
            if number not in orders:
                # 卡片与单号分别入库。缺少对应订单，或多单有更新的无单号提示，暂停推断。
                unresolved[chat] = card["at"]
                continue
            order = orders[number]
            # 卡片已按时间升序排列。拍下时间与最新状态分开保留，补拉接收时间不能当作下单时间。
            if (card["source_time"] or 0) > 0:
                order.setdefault("first_card_at", card["source_time"])
                if stage == "待付款":
                    order.setdefault("ordered_at", card["source_time"])
            order.update(stage=stage, at=card["at"], customer_uid=card["customer_uid"])
        for chat, by_number in groups.items():
            if since is not None and roles.get(chat) != "seller":
                continue
            orders = list(by_number.values())
            for order in orders:
                if order["shipment_state"] == "DONE" and order.get("stage") not in ("交易成功", "退款中", "已关闭"):
                    order["stage"] = "已发货"
            ready = [o for o in orders if o.get("stage") == "待发货"]
            default = ""
            if len(ready) == 1 and ready[0]["at"] > unresolved.get(chat, -1):
                default = ready[0]["order_id"]
                orders.sort(key=lambda o: o["order_id"] != default)
            elif len(orders) == 1 and chat not in unresolved:
                default = orders[0]["order_id"]
            for order in ready:
                if order["at"] <= unresolved.get(chat, -1):
                    # 无法判断后来那张退款或发货卡属于哪一单，不再展示过时的待发货标记。
                    order.pop("stage")
            yield chat, orders, default

    def order_options(self, key, uid, cid):
        """订单栏展示逐单状态，只有明确的默认单号才允许自动填入。"""
        _, rows, default = next(self._order_groups(key, uid, cid), (cid, [], ""))
        fields = ("order_id", "item_id", "source", "first_seen_at", "updated_at", "stage",
                  "ordered_at", "first_card_at")
        return {"orders": [{k: row[k] for k in fields if k in row} for row in rows],
                "default_order_id": default}

    def chat_orders(self, key, uid, cid):
        return self.order_options(key, uid, cid)["orders"]

    def chat_role(self, key, uid, cid):
        """本账号在会话里是卖家还是买家：取最近一张能判断身份的订单卡片（messages.order_role），没有返回空串。"""
        rows = self.db.execute(f"""SELECT text FROM inbox_messages
          WHERE account_key=? AND account_uid=? AND cid=? AND parse_state='OK' AND (message_type='card' OR is_notice(text))
          ORDER BY {_buyer_at()} DESC, rowid DESC""", (key, uid, cid))
        return next((role for role in (order_role(r[0]) for r in rows) if role), "")

    def auto_ship_orders(self, key, now=None):
        """只取可唯一定位、24 小时内待发货且从未尝试过发货的订单。"""
        uid = self.account(key)["expected_uid"]
        since = (time.time() if now is None else now) - AUTO_SHIP_WINDOW
        notes = dict(self.db.execute("""SELECT item_id,delivery_text FROM item_notes
          WHERE auto_ship=1 AND delivery_text<>'' AND account_key IN ('',?)""", (key,)))
        if not notes:
            return []
        fallback = dict(self.db.execute("""SELECT cid,item_id FROM chat_state
          WHERE account_key=? AND account_uid=? AND item_shared=0""", (key, uid)))
        result = []
        for chat, orders, default in self._order_groups(key, uid, since=since):
            order = orders[0]
            if (not default or order.get("stage") != "待发货" or order["at"] < since
                    or order["shipment_state"] is not None):
                continue
            item = order["item_id"] or (fallback.get(chat) if len(orders) == 1 else "")
            if item in notes:
                result.append({"cid": chat, "customer_uid": order["customer_uid"], "order_id": default,
                               "trade_text": notes[item]})
        return result

    def _shipment_block(self, key, uid, cid, order_id, source):
        """提交和派发前都检查。不能用另一个订单的状态阻止本单发货。"""
        known = self.db.execute("SELECT cid FROM chat_orders WHERE account_key=? AND account_uid=? AND order_id=?",
                                (key, uid, order_id)).fetchone()
        if known and known[0] != cid:
            return "该订单不属于当前会话，请核对订单号"
        if not cid:
            return ""
        if self.chat_role(key, uid, cid) == "buyer":
            return "这个会话里你是买家，不能发货"
        options = self.order_options(key, uid, cid)
        target = next((o for o in options["orders"] if o["order_id"] == order_id), {})
        stage = target.get("stage", "")
        if not known:
            # 卡片先于会话订单事件入库，手动输入单号也要检查已收到的卡片。
            row = self.db.execute("""SELECT order_stage(text) FROM inbox_messages
              WHERE account_key=? AND account_uid=? AND cid=? AND order_id=? AND parse_state='OK'
                AND message_type='card' AND order_stage(text)!=''
              ORDER BY COALESCE(source_time,received_at) DESC,rowid DESC LIMIT 1""",
                                  (key, uid, cid, order_id)).fetchone()
            stage = row[0] if row else ""
        if stage in ("退款中", "已关闭", "已发货", "交易成功"):
            return f"该订单{stage}，请在闲鱼核对订单状态和订单号"
        if source == "auto" and (options["default_order_id"] != order_id or stage != "待发货"):
            return "无法确认待发货订单，请手动核对订单号"
        return ""

    _SHIPMENT_FIELDS = ("id,account_key,account_uid,order_id,cid,state,error,note,"
                        "requested_at,dispatched_at,finished_at,attempts,trade_text,source")
    SHIPMENT_FINAL = frozenset({"DONE", "FAILED", "UNKNOWN", "RISK"})

    def _shipment_row(self, row):
        return dict(zip(self._SHIPMENT_FIELDS.split(","), row, strict=True)) if row else None

    def shipment(self, shipment_id):
        return self._shipment_row(self.db.execute(
            f"SELECT {self._SHIPMENT_FIELDS} FROM shipments WHERE id=?", (shipment_id,)).fetchone())

    def request_shipment(self, key, cid, order_id, trade_text="", now=None, source="manual"):
        """提交“无需物流”发货，trade_text 为发货说明，source 为 manual（本人）或 auto（自动发货）。进行中或已发货
        的订单拒绝重复提交；失败、未知、风控后可重新提交。会话卡片显示本账号是买家时拒绝（2026-12-19 买家号
        曾提交成功并显示“已发货”）。"""
        if not is_order_id(order_id):
            raise ValueError("订单号只能是 6～25 位数字")
        if source not in ("manual", "auto"):
            raise ValueError("发货来源未知")
        trade_text = _delivery_text(trade_text)
        uid, now = self.account(key)["expected_uid"], time.time() if now is None else now
        if reason := self._shipment_block(key, uid, cid, order_id, source):
            raise ValueError(reason)
        with self.db:
            row = self.db.execute("SELECT id,state FROM shipments WHERE account_key=? AND account_uid=? AND order_id=?",
                                  (key, uid, order_id)).fetchone()
            if row is None:
                shipment_id = uuid4().hex
                self.db.execute("""INSERT INTO shipments(id,account_key,account_uid,order_id,cid,state,requested_at,
                  trade_text,source) VALUES(?,?,?,?,?,'QUEUED',?,?,?)""",
                                (shipment_id, key, uid, order_id, cid or "", now, trade_text, source))
            elif row[1] in ("QUEUED", "DISPATCHING"):
                raise ValueError("该订单正在发货，请等待结果")
            elif row[1] == "DONE":
                raise ValueError("该订单已发货")
            else:
                shipment_id = row[0]
                self.db.execute("""UPDATE shipments SET state='QUEUED',error='',note='',cid=?,requested_at=?,
                  dispatched_at=0,finished_at=0,trade_text=?,source=? WHERE id=?""",
                                (cid or "", now, trade_text, source, shipment_id))
        return self.shipment(shipment_id)

    def claim_shipment(self, key, now=None):
        """每账号同一时间只派发一条发货请求。"""
        now = time.time() if now is None else now
        with self.db:
            if self.db.execute("SELECT 1 FROM shipments WHERE account_key=? AND state='DISPATCHING' LIMIT 1",
                               (key,)).fetchone():
                return None
            row = self.db.execute("""SELECT id,account_uid,cid,order_id,source FROM shipments WHERE account_key=? AND state='QUEUED'
              ORDER BY requested_at LIMIT 1""", (key,)).fetchone()
            if row is None:
                return None
            if reason := self._shipment_block(key, row["account_uid"], row["cid"], row["order_id"], row["source"]):
                self.db.execute("""UPDATE shipments SET state='FAILED',error=?,finished_at=?
                  WHERE id=? AND state='QUEUED'""", (reason, now, row["id"]))
                return None
            self.db.execute("""UPDATE shipments SET state='DISPATCHING',dispatched_at=?,attempts=attempts+1
              WHERE id=?""", (now, row[0]))
        return self.shipment(row[0])

    def finish_shipment(self, shipment_id, state, error="", note="", now=None):
        """只接受派发中的请求的结果；重复或迟到的结果忽略。"""
        if state not in self.SHIPMENT_FINAL:
            raise ValueError("发货结果状态未知")
        now = time.time() if now is None else now
        with self.db:
            self.db.execute("""UPDATE shipments SET state=?,error=?,note=?,finished_at=?
              WHERE id=? AND state='DISPATCHING'""", (state, str(error or "")[:200], str(note or "")[:200],
                                                     now, shipment_id))

    def fail_dispatching_replies(self, key, error):
        """账号进程退出时，派发中的回复可能已到达平台，记为结果未知，不重发。"""
        rows = self.db.execute("SELECT task_id FROM reply_tasks WHERE account_key=? AND state='DISPATCHING'",
                               (key,)).fetchall()
        for row in rows:
            self.finish_reply(row[0], "UNKNOWN", error=error)

    def fail_dispatching_shipments(self, key, error):
        """账号进程退出时，派发中的请求可能已到达平台，记为结果未知。"""
        with self.db:
            self.db.execute("""UPDATE shipments SET state='UNKNOWN',error=?,finished_at=?
              WHERE account_key=? AND state='DISPATCHING'""", (error, time.time(), key))

    def shipments(self, key, cid="", limit=50):
        sql = f"SELECT {self._SHIPMENT_FIELDS} FROM shipments WHERE account_key=?"
        args = [key]
        if cid:
            sql, args = sql + " AND cid=?", args + [cid]
        rows = self.db.execute(sql + " ORDER BY requested_at DESC LIMIT ?", (*args, limit)).fetchall()
        return [self._shipment_row(r) for r in rows]

    def save_customer_note(self, key, uid, cid, customer_uid, flag, note):
        """只更新右键点中的会话，清理过期消息时保留该会话的标记。"""
        chat = (key, uid, cid, customer_uid)
        if not all(isinstance(value, str) and value.strip() for value in chat):
            raise ValueError("会话信息不完整，请刷新后重试")
        if flag not in CUSTOMER_FLAGS:
            raise ValueError("请选择有效的旗标颜色")
        if not isinstance(note, str) or any(c in note for c in "\r\n\0"):
            raise ValueError("备注请填写单行文字")
        note = note.strip()
        if len(note) > CUSTOMER_NOTE_MAX:
            raise ValueError(f"备注最多 {CUSTOMER_NOTE_MAX} 字")
        with self.db:
            target = self.db.execute("""SELECT 1 FROM inbox_messages i
              JOIN accounts a ON a.account_key=i.account_key AND a.expected_uid=i.account_uid
              WHERE i.account_key=? AND i.account_uid=? AND i.cid=? AND i.customer_uid=?
                AND i.parse_state='OK' LIMIT 1""", chat).fetchone()
            if not target:
                raise ValueError("会话已变更，请刷新后重试")
            if not flag and not note:
                self.db.execute("""DELETE FROM chat_notes
                  WHERE account_key=? AND account_uid=? AND cid=? AND customer_uid=?""", chat)
                return
            self.db.execute("""INSERT INTO chat_notes(account_key,account_uid,cid,customer_uid,flag,note)
              VALUES(?,?,?,?,?,?) ON CONFLICT(account_key,account_uid,cid,customer_uid) DO UPDATE SET
                flag=excluded.flag,note=excluded.note""", (*chat, flag, note))

    def mark_chat_read(self, key, uid, cid, now=None):
        """桌面界面打开会话即视为已读；只前移，不因较早的请求回退。"""
        now = time.time() if now is None else now
        with self.db:
            self.db.execute("""INSERT INTO chat_state(account_key,account_uid,cid,read_at,updated_at)
              VALUES(?,?,?,?,?) ON CONFLICT(account_key,account_uid,cid) DO UPDATE SET
                read_at=MAX(read_at,excluded.read_at),updated_at=excluded.updated_at""", (key, uid, cid, now, now))

    def delivery_item(self, key, uid, cid):
        """只有平台关联的商品可用于订单缺少商品号时的发货说明。"""
        state = self._chat_state(key, uid, cid)
        return "" if state.get("item_shared") else state["item_id"]

    def chat_item(self, key, uid, cid):
        return self._chat_state(key, uid, cid)["item_id"]

    def bargain_count(self, key, uid, cid):
        return self._chat_state(key, uid, cid)["bargain_count"]

    def chat_context(self, key, uid, cid, limit=10, since=0):
        """买家消息、已被服务端接受的我方文字回复与本人在闲鱼 App 的回复，按时间排序取 since 之后最近 limit 条；系统提示不计入。"""
        # 实时消息用本机收到时间，与我方回复的本机创建时间同一时钟；补拉历史才用服务器时间（两者曾相差约 29 秒）。
        rows = self.db.execute(f"""
          SELECT * FROM (
            SELECT 'buyer' AS role, text, {_buyer_at()} AS at FROM inbox_messages
              WHERE account_key=? AND account_uid=? AND cid=? AND parse_state='OK' AND item_card='' AND NOT is_notice(text)
            UNION ALL
            SELECT 'seller', text, created_at FROM reply_tasks
              WHERE account_key=? AND account_uid=? AND cid=? AND state='SERVER_ACCEPTED' AND message_type='text'
            UNION ALL
            SELECT 'seller', text, created_at FROM app_replies
              WHERE account_key=? AND account_uid=? AND cid=? AND item_card='' AND NOT is_notice(text))
          WHERE at>=? ORDER BY at""", (key, uid, cid, key, uid, cid, key, uid, cid, since)).fetchall()
        return [{"role": row["role"], "text": row["text"]} for row in rows][-limit:] if limit else []

    def _log_auto_reply_locked(self, inbox, decision, detail="", rule_id="", now=None):
        return self.db.execute("""INSERT OR IGNORE INTO auto_reply_log
          (inbox_message_id,account_key,cid,decision,detail,rule_id,created_at) VALUES(?,?,?,?,?,?,?)""",
                               (inbox["id"], inbox["account_key"], inbox["cid"], decision, detail, rule_id,
                                time.time() if now is None else now)).rowcount

    def pending_auto_replies(self, now=None, quiet_seconds=5, max_age=300, human_wait=HUMAN_WAIT_SECONDS):
        """返回静默期已过的各会话最新实时消息；同会话较早消息记为 SUPERSEDED，超龄消息记为 STALE。

        系统提示（is_notice）直接记为 SYSTEM_NOTICE，也不会顶替同会话里的买家消息。
        人工回复过的会话静默期改为 human_wait；消息之后已有人工回复则记 HUMAN_REPLIED。
        补拉消息（轻量通知后按 ID 补正文）发送于账号接入后且在 max_age 内的也算实时；接入前历史与积压不回复。"""
        now = time.time() if now is None else now
        # 补拉消息按实际消息时间参与连发合并，静默期仍从本机收齐消息时算起。
        rows = self.db.execute(f"""SELECT i.*, COALESCE(s.manual_at,0) AS manual_at,
          {_buyer_at("i")} AS buyer_at FROM inbox_messages i
          JOIN accounts a ON a.account_key=i.account_key
          LEFT JOIN auto_reply_log l ON l.inbox_message_id=i.id
          LEFT JOIN chat_state s ON s.account_key=i.account_key AND s.account_uid=i.account_uid AND s.cid=i.cid
          WHERE l.inbox_message_id IS NULL AND i.parse_state='OK'
            AND (i.offline=0 OR (i.source_time>=a.monitor_start AND i.source_time>=?))
          ORDER BY buyer_at,i.received_at,i.rowid""", (now - max_age,)).fetchall()
        latest = {}
        with self.db:
            for row in rows:
                chat = (row["account_key"], row["account_uid"], row["cid"], row["customer_uid"])
                if row["received_at"] < now - max_age:
                    self._log_auto_reply_locked(row, "skipped", "STALE", now=now)
                    continue
                if row["item_card"] or is_notice(row["text"]):
                    self._log_auto_reply_locked(row, "skipped", "SYSTEM_NOTICE", now=now)
                    continue
                if chat in latest:
                    self._log_auto_reply_locked(latest[chat], "skipped", "SUPERSEDED", now=now)
                latest[chat] = row
            ready = []
            for row in latest.values():
                if row["manual_at"] >= row["buyer_at"]:
                    self._log_auto_reply_locked(row, "skipped", "HUMAN_REPLIED", now=now)
                elif row["received_at"] <= now - (human_wait if row["manual_at"] else quiet_seconds):
                    ready.append(dict(row))
        return ready

    def skip_auto_reply(self, inbox_id, reason, now=None):
        with self.db:
            inbox = self.db.execute("SELECT * FROM inbox_messages WHERE id=?", (inbox_id,)).fetchone()
            return bool(inbox and self._log_auto_reply_locked(inbox, "skipped", reason, now=now))

    def enqueue_auto_reply(self, inbox_id, segments, decision, detail="", rule_id="", bargain_round=0,
                           ttl=600, now=None):
        """同一事务内再次检查接管与新消息后入队；每条入站消息只决策一次，重复调用返回空列表。"""
        if decision not in {"keyword", "ai", "bargain_limit", "default"}:
            raise ValueError("无效自动回复来源")
        if any(not text.strip() or len(text) > reply_rules.MAX_REPLY_LENGTH for text in segments):
            raise ValueError("自动回复分段为空或过长")
        now = time.time() if now is None else now
        with self.db:
            inbox = self.db.execute(f"SELECT *, {_buyer_at()} AS buyer_at FROM inbox_messages WHERE id=? AND parse_state='OK'",
                                    (inbox_id,)).fetchone()
            if not inbox:
                raise ValueError("入站消息不存在或路由未验证")
            if inbox["account_uid"] != self.account(inbox["account_key"])["expected_uid"]:
                raise ValueError("入站账号身份与数据库绑定不符")
            if self.db.execute("SELECT 1 FROM auto_reply_log WHERE inbox_message_id=?", (inbox_id,)).fetchone():
                return []
            key, uid, cid = inbox["account_key"], inbox["account_uid"], inbox["cid"]
            newer = self.db.execute(f"""SELECT 1 FROM inbox_messages WHERE account_key=? AND account_uid=?
              AND cid=? AND customer_uid=? AND parse_state='OK' AND id<>? AND item_card='' AND NOT is_notice(text)
              AND ({_buyer_at()},received_at,rowid) > (?,?,(SELECT rowid FROM inbox_messages WHERE id=?))
              LIMIT 1""", (key, uid, cid, inbox["customer_uid"], inbox_id, inbox["buyer_at"],
                           inbox["received_at"], inbox_id)).fetchone()
            state = self._chat_state(key, uid, cid)
            if state["paused_until"] > now:
                self._log_auto_reply_locked(inbox, "skipped", "PAUSED", now=now)
                return []
            if state["manual_at"] >= inbox["buyer_at"]:
                # AI 生成期间本人已人工回复，不再自动补发。
                self._log_auto_reply_locked(inbox, "skipped", "HUMAN_REPLIED", now=now)
                return []
            if newer:
                self._log_auto_reply_locked(inbox, "skipped", "SUPERSEDED", now=now)
                return []
            repeated = self.db.execute("""SELECT COUNT(DISTINCT t.inbox_message_id) FROM reply_tasks t
              JOIN inbox_messages m ON m.id=t.inbox_message_id
              WHERE t.account_key=? AND t.account_uid=? AND t.cid=? AND t.source='auto' AND t.created_at>?
                AND m.text=?""", (key, uid, cid, now - AUTO_LOOP_WINDOW, inbox["text"])).fetchone()[0]
            if segments and repeated >= AUTO_LOOP_LIMIT:
                self._log_auto_reply_locked(inbox, "skipped", "LOOP_GUARD", now=now)
                logging.getLogger("goofish_bridge").warning("自动回复防循环：%s 同一内容重复过多，已跳过", key)
                return []
            self._log_auto_reply_locked(inbox, decision, detail if segments else (detail or "命中但不回复"),
                                        rule_id, now)
            card = self.db.execute("""SELECT card_key FROM feishu_cards
              WHERE account_key=? AND account_uid=? AND cid=? AND customer_uid=?""",
                                   (key, uid, cid, inbox["customer_uid"])).fetchone()
            tasks = []
            for index, text in enumerate(segments):
                task = uuid4().hex
                self.db.execute("""INSERT INTO reply_tasks
                  (task_id,feishu_reply_message_id,event_id,account_key,account_uid,cid,customer_uid,text,
                   created_at,expires_at,state,card_key,source,inbox_message_id)
                  VALUES(?,?,'',?,?,?,?,?,?,?,'QUEUED',?,'auto',?)""",
                                (task, f"auto:{inbox_id}:{index}", key, uid, cid, inbox["customer_uid"], text,
                                 now + index / 1000, now + ttl, card["card_key"] if card else None, inbox_id))
                tasks.append(task)
            if tasks and decision == "default":
                self.db.execute("INSERT OR IGNORE INTO default_reply_records VALUES(?,?,?,?)", (key, uid, cid, now))
            if tasks and bargain_round:
                self.db.execute("""INSERT INTO chat_state(account_key,account_uid,cid,bargain_count,updated_at)
                  VALUES(?,?,?,?,?) ON CONFLICT(account_key,account_uid,cid) DO UPDATE SET
                    bargain_count=MAX(bargain_count,excluded.bargain_count),updated_at=excluded.updated_at""",
                                (key, uid, cid, bargain_round, now))
        return tasks

    def list_chats(self, account_key="", limit=100, name="", since=0, *, allowed_keys=None):
        """各会话最近一条可信买家消息，附带账号名、接管截止时间、会话商品和最近一次自动回复决策。

        last_text/last_at：会话最新一条消息，不分买家卖家；我方消息（本程序发送成功的回复、闲鱼 App 回复与补拉的
        本人历史消息，与 chat_transcript 同一时间口径）晚于买家消息时显示我方消息并加“我：”，列表按它排序。
        unread：待回复（_awaiting_reply）——打开会话（mark_chat_read）后又收到非系统提示的买家消息，且我方还没有
        成功回复；待回复会话排在最前。
        since：只返回最近一条买家消息不早于该时间的会话；name：按买家昵称模糊匹配。
        只列未删除账号；单店筛选也受 allowed_keys 限制。None 表示不限制，空集合不返回任何会话。
        customer_name：闲鱼系统卡片以买家 UID 推送、发送人名称是卡片标题（如“快给ta一个评价吧～”），补拉的消息
        偶见通用标题“你有一条新消息”（GENERIC_NICKNAMES）。非卡片消息中依次优先：非通用标题、买家手打消息、
        实时推送（补拉的名称只作兜底）、最近收到；没有非卡片消息时用最近一条消息的名称。
        order_stage：会话最近一张可识别的订单卡片或摘要（messages.order_stage）给出的状态；本程序“无需物流”
        发货成功且晚于该卡片时记为已发货。同一会话多笔订单只看最新的。只有买家会话（有会话商品或买家手打消息）
        显示，纯通知会话（如“工作台通知”，2026-11-23 正式库无商品、无手打消息）不显示；买家会话从未出现过
        可识别的订单卡片时记为“待下单”（只咨询、未拍下，与闲鱼 App 会话筛选一致）。"""
        pattern = "%" + name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        keys = self.active_account_keys() if allowed_keys is None else allowed_keys
        if account_key:
            keys = [account_key] if account_key in keys else []
        if not keys:
            return []
        rows = self.db.execute(f"""
          WITH visible AS (
            SELECT account_key,expected_uid FROM accounts WHERE account_key IN (SELECT value FROM json_each(?))),
          stages AS (
            SELECT account_key, account_uid, cid, order_stage(text) AS stage, {_buyer_at()} AS at, rowid AS rid
              FROM inbox_messages
              WHERE parse_state='OK' AND (message_type='card' OR is_notice(text)) AND (account_key,account_uid) IN visible
            UNION ALL
            SELECT account_key, account_uid, cid, '已发货', finished_at, rowid FROM shipments
              WHERE state='DONE' AND cid!='' AND (account_key,account_uid) IN visible),
          latest_stage AS (
            SELECT account_key, account_uid, cid, stage, ROW_NUMBER() OVER (
                PARTITION BY account_key,account_uid,cid ORDER BY at DESC, rid DESC) AS rank
              FROM stages WHERE stage!=''),
          buyer_names AS (
            SELECT account_key, account_uid, cid, customer_uid, customer_name,
                   MAX(typed) OVER (PARTITION BY account_key,account_uid,cid,customer_uid) AS has_typed,
                   ROW_NUMBER() OVER (PARTITION BY account_key,account_uid,cid,customer_uid
                     ORDER BY generic, typed DESC, offline, received_at DESC, rid DESC) AS rank
              FROM (SELECT *, rowid AS rid, NOT is_notice(text) AS typed,
                           customer_name IN (SELECT value FROM json_each(?)) AS generic FROM inbox_messages
                WHERE parse_state='OK' AND message_type!='card' AND (account_key,account_uid) IN visible)),
          latest AS (
            SELECT i.*, ROW_NUMBER() OVER (PARTITION BY account_key,account_uid,cid,customer_uid
                                           ORDER BY {_buyer_at("i")} DESC, received_at DESC, rowid DESC) AS rank
              FROM inbox_messages i WHERE parse_state='OK' AND (account_key,account_uid) IN visible),
          own AS (
            SELECT account_key, account_uid, cid, customer_uid, text, created_at AS at, rowid AS rid FROM reply_tasks
              WHERE state='SERVER_ACCEPTED' AND (account_key,account_uid) IN visible
            UNION ALL
            SELECT account_key, account_uid, cid, NULL, text, created_at, -rowid FROM app_replies
              WHERE (account_key,account_uid) IN visible),
          own_latest AS (
            SELECT l.id AS inbox_id, o.text, o.at, ROW_NUMBER() OVER (
                PARTITION BY l.id ORDER BY o.at DESC, o.rid DESC) AS rank
              FROM latest l JOIN own o ON o.account_key=l.account_key AND o.account_uid=l.account_uid
                AND o.cid=l.cid AND (o.customer_uid IS NULL OR o.customer_uid=l.customer_uid)
              WHERE l.rank=1)
          SELECT m.account_key, m.account_uid, m.cid, m.customer_uid,
                 COALESCE(b.customer_name, m.customer_name) AS customer_name,
                 COALESCE(c.flag,'') AS customer_flag, COALESCE(c.note,'') AS customer_note,
                 CASE WHEN r.at>{_buyer_at("m")} THEN '我：' || r.text
                      WHEN m.message_type='card' THEN strip_markup(m.text) ELSE m.text END AS last_text,
                 CASE WHEN r.at>{_buyer_at("m")} THEN r.at ELSE {_buyer_at("m")} END AS last_at,
                 a.name AS account_name,
                 COALESCE(s.item_id,'') AS item_id,
                 COALESCE(NULLIF(n.title,''),NULLIF(s.item_title,''),p.title,'') AS item_title,
                 COALESCE(s.paused_until,0) AS paused_until, COALESCE(s.pause_reason,'') AS pause_reason,
                 COALESCE(s.manual_at,0) AS manual_at, COALESCE(s.manual_reason,'') AS manual_reason,
                 COALESCE(l.decision,'') AS decision, COALESCE(l.detail,'') AS detail,
                 CASE WHEN COALESCE(s.item_id,'')!='' OR b.has_typed THEN COALESCE(o.stage,'待下单') ELSE '' END
                   AS order_stage,
                 {_awaiting_reply("m")} AS unread
          FROM latest m
          JOIN accounts a ON a.account_key=m.account_key
          LEFT JOIN chat_notes c ON c.account_key=m.account_key AND c.account_uid=m.account_uid
            AND c.cid=m.cid AND c.customer_uid=m.customer_uid
          LEFT JOIN own_latest r ON r.inbox_id=m.id AND r.rank=1
          LEFT JOIN chat_state s ON s.account_key=m.account_key AND s.account_uid=m.account_uid AND s.cid=m.cid
          LEFT JOIN item_notes n ON n.item_id=s.item_id
          LEFT JOIN item_pics p ON p.item_id=s.item_id
          LEFT JOIN auto_reply_log l ON l.inbox_message_id=m.id
          LEFT JOIN latest_stage o ON o.account_key=m.account_key AND o.account_uid=m.account_uid AND o.cid=m.cid
            AND o.rank=1
          LEFT JOIN buyer_names b ON b.account_key=m.account_key AND b.account_uid=m.account_uid AND b.cid=m.cid
            AND b.customer_uid=m.customer_uid AND b.rank=1
          WHERE m.rank=1 AND m.received_at>=?
            AND (?='' OR COALESCE(b.customer_name, m.customer_name) LIKE ? ESCAPE '\\')
          ORDER BY unread DESC, last_at DESC LIMIT ?""",
                               (json.dumps(list(keys)), json.dumps(GENERIC_NICKNAMES, ensure_ascii=False),
                                since, name, pattern, limit)).fetchall()
        return [dict(row) for row in rows]

    def unread_counts(self, since=0, *, allowed_keys=None):
        """各未删除账号的待回复会话数（只含有待回复的账号），供界面账号栏角标；口径与时间范围同 list_chats。"""
        keys = self.active_account_keys() if allowed_keys is None else allowed_keys
        if not keys:
            return {}
        rows = self.db.execute(f"""
          WITH latest AS (
            SELECT account_key, account_uid, cid, customer_uid, MAX(received_at) AS last_at
              FROM inbox_messages WHERE parse_state='OK' AND account_key IN (SELECT value FROM json_each(?))
              GROUP BY account_key, account_uid, cid, customer_uid)
          SELECT l.account_key, count(*) FROM latest l
          JOIN accounts a ON a.account_key=l.account_key AND a.expected_uid=l.account_uid
          LEFT JOIN chat_state s ON s.account_key=l.account_key AND s.account_uid=l.account_uid AND s.cid=l.cid
          WHERE l.last_at>=? AND {_awaiting_reply("l")}
          GROUP BY l.account_key""", (json.dumps(list(keys)), since)).fetchall()
        return dict(rows)

    def chat_transcript(self, key, cid, customer_uid, limit=200):
        """买家消息（含自动回复决策）、全部来源的我方回复任务与闲鱼 App 人工回复（source=app），按时间排序取最近 limit 条。"""
        row = self.db.execute("SELECT expected_uid FROM accounts WHERE account_key=?", (key,)).fetchone()
        # 刚删除的账号界面可能还在刷新它的会话，返回空记录。
        if row is None:
            return []
        uid = row[0]
        rows = self.db.execute(f"""
          SELECT 'buyer' AS role, CASE WHEN i.message_type='card' THEN strip_markup(i.text) ELSE i.text END AS text,
                 {_buyer_at("i")} AS at, i.message_type, '' AS source, '' AS state,
                 '' AS error, COALESCE(l.decision,'') AS decision, COALESCE(l.detail,'') AS detail,
                 i.image_url, '' AS image_source, '' AS image_ref, i.item_card, 0 AS buyer_read
            FROM inbox_messages i LEFT JOIN auto_reply_log l ON l.inbox_message_id=i.id
            WHERE i.account_key=? AND i.account_uid=? AND i.cid=? AND i.customer_uid=? AND i.parse_state='OK'
          UNION ALL
          SELECT 'seller', text, created_at, message_type, source, state, error, '', '', '', image_source, image_ref, item_card,
                 t.state='SERVER_ACCEPTED' AND r.message_id IS NOT NULL
            FROM reply_tasks t LEFT JOIN buyer_reads r ON r.account_key=t.account_key AND r.account_uid=t.account_uid
              AND r.cid=t.cid AND r.message_id=t.server_message_id
            WHERE t.account_key=? AND t.account_uid=? AND t.cid=? AND t.customer_uid=?
          UNION ALL
          SELECT 'seller', text, created_at, CASE WHEN item_card<>'' THEN 'item' WHEN image_url<>'' THEN 'image'
                 ELSE 'text' END, 'app', '', '', '', '', image_url, '', '', item_card, r.message_id IS NOT NULL
            FROM app_replies a LEFT JOIN buyer_reads r ON r.account_key=a.account_key AND r.account_uid=a.account_uid
              AND r.cid=a.cid AND r.message_id=a.source_message_id
            WHERE a.account_key=? AND a.account_uid=? AND a.cid=?
              -- 历史或回推可能先于发送确认到达，确认后同一服务端消息仅显示发送任务。
              AND NOT EXISTS (SELECT 1 FROM reply_tasks t WHERE t.account_key=a.account_key
                AND t.account_uid=a.account_uid AND t.server_message_id=a.source_message_id
                AND t.cid=a.cid)
          ORDER BY at""", (key, uid, cid, customer_uid, key, uid, cid, customer_uid, key, uid, cid)).fetchall()
        messages = [dict(row) for row in rows[-limit:]] if limit > 0 else []
        cards = []
        for message in messages:
            message["buyer_read"] = bool(message["buyer_read"])
            snapshot = message.pop("item_card")
            if snapshot:
                message["item_card"] = json.loads(snapshot)
                cards.append(message["item_card"])
        # 商品缺少的字段按消息自己的 ID 一次补齐，不能用右侧当前会话的商品。
        ids = sorted({card["item_id"] for card in cards})
        if ids:
            details = {r["id"]: r for r in self.db.execute(f"""
                WITH wanted(id) AS (VALUES {','.join(['(?)'] * len(ids))})
                SELECT id, COALESCE(NULLIF(n.title,''),p.title,'') AS title, n.price,
                       p.pic_url AS pic,p.sync_pic,p.cache_version
                FROM wanted LEFT JOIN item_notes n ON n.item_id=id LEFT JOIN item_pics p ON p.item_id=id""", ids)}
            for card in cards:
                detail = details[card["item_id"]]
                for field in ("title", "price", "pic"):
                    if not card.get(field) and detail[field]:
                        card[field] = detail[field]
                if not card.get("pic") or card["pic"] == detail["sync_pic"]:
                    for field in ("sync_pic", "cache_version"):
                        if detail[field]:
                            card[field] = detail[field]
        return messages

    def share_items(self, key, item_id=None):
        """只提供最近一次成功同步仍在售的本账号商品，排除手填资料及发货信息。"""
        self.account(key)
        rows = self.db.execute("""SELECT n.item_id,n.title,n.price,COALESCE(p.sync_pic,'') AS pic,
          COALESCE(p.cache_version,'') AS cache_version FROM item_notes n LEFT JOIN item_pics p ON p.item_id=n.item_id
          WHERE n.account_key=? AND n.listed=1 AND n.title<>'' AND n.price<>''
            AND (? IS NULL OR n.item_id=?) ORDER BY n.updated_at DESC,n.item_id""", (key, item_id, item_id))
        return [dict(row) for row in rows]

    def enqueue_item_reply(self, key, cid, customer_uid, item_id, ttl=600, now=None):
        if not is_item_id(item_id) or not item_id.strip("0"):
            raise ValueError("商品 ID 无效")
        items = self.share_items(key, item_id)
        if not items:
            raise ValueError("该账号的在售列表里没有此商品，请重新同步")
        card = items[0]
        card.pop("cache_version")
        card["pic"] = item_pic_url(card["pic"])
        return self._enqueue_local(key, cid, customer_uid, "[商品卡片] " + card["title"], ttl, now,
                                   message_type="item", item_card=json.dumps(card, ensure_ascii=False))

    def enqueue_local_reply(self, key, cid, customer_uid, text, ttl=600, now=None):
        """本地界面人工回复：只允许回复已有可信买家消息的会话，入队后暂停该会话自动回复。"""
        text = (text or "").strip()
        if not text or len(text) > reply_rules.MAX_REPLY_LENGTH:
            raise ValueError(f"回复内容为空或超过 {reply_rules.MAX_REPLY_LENGTH} 字符")
        return self._enqueue_local(key, cid, customer_uid, text, ttl, now)

    def enqueue_image_reply(self, key, cid, customer_uid, source, ref, ttl=600, now=None):
        """本地界面图片回复；source 为 media.IMAGE_SOURCES 中的来源（当前 local），ref 为来源内标识。"""
        if source not in {"local", "feishu"} or not isinstance(ref, str) or not ref or len(ref) > 200:
            raise ValueError("图片来源或标识无效")
        return self._enqueue_local(key, cid, customer_uid, "[图片]", ttl, now,
                                   message_type="image", image_source=source, image_ref=ref)

    def active_image_refs(self):
        """仍在排队或发送中的本地图片标识，清理暂存图片时保留。"""
        return {row[0] for row in self.db.execute("""SELECT image_ref FROM reply_tasks
          WHERE image_source='local' AND state IN ('QUEUED','DISPATCHING')""")}

    def _enqueue_local(self, key, cid, customer_uid, text, ttl, now, message_type="text", image_source="",
                       image_ref="", item_card=""):
        now = time.time() if now is None else now
        uid = self.account(key)["expected_uid"]
        with self.db:
            known = self.db.execute("""SELECT 1 FROM inbox_messages WHERE account_key=? AND account_uid=?
              AND cid=? AND customer_uid=? AND parse_state='OK' LIMIT 1""", (key, uid, cid, customer_uid)).fetchone()
            if not known:
                raise ValueError("会话不存在或路由未验证，不能回复")
            card = self.db.execute("""SELECT card_key FROM feishu_cards
              WHERE account_key=? AND account_uid=? AND cid=? AND customer_uid=?""",
                                   (key, uid, cid, customer_uid)).fetchone()
            task = uuid4().hex
            self.db.execute("""INSERT INTO reply_tasks
              (task_id,feishu_reply_message_id,event_id,account_key,account_uid,cid,customer_uid,text,
               created_at,expires_at,state,card_key,source,message_type,image_source,image_ref,item_card)
              VALUES(?,?,'',?,?,?,?,?,?,?,'QUEUED',?,'local',?,?,?,?)""",
                            (task, f"local:{task}", key, uid, cid, customer_uid, text, now, now + ttl,
                             card["card_key"] if card else None, message_type, image_source, image_ref, item_card))
            self._manual_locked(key, uid, cid, "本地界面人工回复", now)
        return self.task(task)

    def _set_account_switch(self, prefix, account_key, enabled, now, allowed_keys):
        if not isinstance(account_key, str):
            raise ValueError("账号格式错误")
        keys = [self.account(account_key)["account_key"]] if account_key else self.active_account_keys()
        if allowed_keys is not None:
            keys = [key for key in keys if key in allowed_keys]
            if not keys:
                raise ValueError("当前没有可操作的店铺，请核对监控窗口")
        now = time.time() if now is None else now
        with self.db:
            self.db.executemany("""INSERT INTO runtime_flags(name,value,updated_at) VALUES(?,?,?)
              ON CONFLICT(name) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                                [(f"{prefix}:{key}", "1" if enabled else "0", now) for key in keys])

    def _account_switch(self, prefix, account_key):
        row = self.db.execute("SELECT value FROM runtime_flags WHERE name=?", (f"{prefix}:{account_key}",)).fetchone()
        return bool(row and row[0] == "1")

    def set_auto_reply_enabled(self, account_key, enabled, now=None, *, allowed_keys=None):
        """按账号开启或关闭自动回复，账号编号为空表示允许范围内全部账号；默认关闭，之后新增的账号同样默认关闭。

        桌面界面写入，调度器每次决策前读取，无需重启。旧版的 auto_reply_paused:* 标记不再读取。"""
        self._set_account_switch("auto_reply_on", account_key, enabled, now, allowed_keys)

    def auto_reply_enabled(self, account_key):
        return self._account_switch("auto_reply_on", account_key)

    def set_auto_ship_enabled(self, account_key, enabled, now=None, *, allowed_keys=None):
        """按账号开启或关闭自动发货（总开关），账号编号为空表示允许范围内全部账号；默认关闭。"""
        self._set_account_switch("auto_ship_on", account_key, enabled, now, allowed_keys)

    def auto_ship_enabled(self, account_key):
        return self._account_switch("auto_ship_on", account_key)

    def request_reconnect(self, account_key, now=None):
        """本人在设置页要求账号重新连接；主进程每秒取走请求，只重启该账号进程。"""
        key = self.account(account_key)["account_key"]
        now = time.time() if now is None else now
        with self.db:
            self.db.execute("""INSERT INTO runtime_flags(name,value,updated_at) VALUES(?,'1',?)
              ON CONFLICT(name) DO UPDATE SET updated_at=excluded.updated_at""", (f"reconnect:{key}", now))

    def take_reconnect_requests(self):
        """取出并清除全部重连请求，返回账号编号列表。"""
        with self.db:
            names = [row[0] for row in self.db.execute(
                "SELECT name FROM runtime_flags WHERE name LIKE 'reconnect:%' ORDER BY name")]
            self.db.execute("DELETE FROM runtime_flags WHERE name LIKE 'reconnect:%'")
        return [name.removeprefix("reconnect:") for name in names]

    def history_days(self):
        """历史消息同步天数，桌面设置页写入；入库过滤每次读取，无需重启。"""
        row = self.db.execute("SELECT value FROM runtime_flags WHERE name='history_days'").fetchone()
        return int(row[0]) if row else HISTORY_DAYS

    def set_history_days(self, days, now=None):
        check_history_days(days)
        now = time.time() if now is None else now
        with self.db:
            self.db.execute("""INSERT INTO runtime_flags(name,value,updated_at) VALUES('history_days',?,?)
              ON CONFLICT(name) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                            (str(days), now))

    def history_floor(self, now=None):
        """会话下限：当前减同步天数，只拉最近活跃在此之后的会话；更早的消息入库但不推飞书。"""
        now = time.time() if now is None else now
        return now - self.history_days() * 86400

    def message_floor(self, now=None):
        """消息下限：当前减保留天数，会话内补拉与入库的最早时间；新账号首次接入也同步接入前的消息。"""
        now = time.time() if now is None else now
        return now - self.retention_days() * 86400

    def retention_days(self):
        row = self.db.execute("SELECT value FROM runtime_flags WHERE name='retention_days'").fetchone()
        return int(row[0]) if row else RETENTION_DAYS

    def set_retention_days(self, days, now=None):
        check_retention_days(days)
        now = time.time() if now is None else now
        with self.db:
            self.db.execute("""INSERT INTO runtime_flags(name,value,updated_at) VALUES('retention_days',?,?)
              ON CONFLICT(name) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                            (str(days), now))

    def purge_due(self, now=None):
        """距上次清理满 PURGE_INTERVAL 才再清理；从未清理过的立即清理。"""
        now = time.time() if now is None else now
        row = self.db.execute("SELECT value FROM runtime_flags WHERE name='purged_at'").fetchone()
        return row is None or now - float(row[0]) >= PURGE_INTERVAL

    def purge_expired(self, now=None):
        """按会话清理：最后一条消息（买家消息、回复任务、App 回复）早于保留期的会话连同全部内容删除；
        没有消息的会话看其余记录的时间。有排队中或发送中的回复、发货的会话跳过。
        不属于会话的通知、发货、头像和商品主图另按时间清理。返回各表删除行数，chats 为删除的会话数。"""
        now = time.time() if now is None else now
        cutoff = self.message_floor(now)
        chats = self.db.execute("""
          SELECT k,u,c FROM (
            SELECT k,u,c,MAX(CASE WHEN src='m' THEN t END) AS mt,MAX(t) AS ot,MAX(busy) AS busy FROM (
              SELECT account_key k,account_uid u,cid c,COALESCE(source_time,received_at) t,'m' src,0 busy
                FROM inbox_messages
              UNION ALL SELECT account_key,account_uid,cid,created_at,'m',state IN ('QUEUED','DISPATCHING')
                FROM reply_tasks
              UNION ALL SELECT account_key,account_uid,cid,created_at,'m',0 FROM app_replies
              UNION ALL SELECT account_key,account_uid,cid,received_at,'o',0 FROM buyer_reads
              UNION ALL SELECT account_key,account_uid,cid,requested_at,'o',state IN ('QUEUED','DISPATCHING')
                FROM shipments WHERE cid!=''
              UNION ALL SELECT account_key,account_uid,cid,updated_at,'o',0 FROM chat_state
              UNION ALL SELECT account_key,account_uid,cid,watermark,'o',0 FROM sync_state
              UNION ALL SELECT account_key,account_uid,cid,updated_at,'o',0 FROM feishu_cards
              UNION ALL SELECT account_key,account_uid,cid,replied_at,'o',0 FROM default_reply_records
              UNION ALL SELECT account_key,account_uid,cid,updated_at,'o',0 FROM chat_orders)
            GROUP BY k,u,c)
          WHERE COALESCE(mt,ot)<? AND busy=0""", (cutoff,)).fetchall()
        counts = {"chats": len(chats)}

        def deleted(table, cursor):
            counts[table] = counts.get(table, 0) + cursor.rowcount

        # 分批提交，避免长时间占住写锁影响实时入库；每批会话放进临时表，按集合删除，各表每批只扫一遍。
        self.db.execute("CREATE TEMP TABLE IF NOT EXISTS purge_chats(k TEXT,u TEXT,c TEXT,PRIMARY KEY(k,u,c))")
        in_batch = "(account_key,account_uid,cid) IN (SELECT k,u,c FROM purge_chats)"
        for start in range(0, len(chats), PURGE_BATCH):
            with self.db:
                self.db.execute("DELETE FROM purge_chats")
                self.db.executemany("INSERT INTO purge_chats VALUES(?,?,?)",
                                    [tuple(chat) for chat in chats[start:start + PURGE_BATCH]])
                # 决策与飞书投递引用消息、回复和卡片，先删。
                deleted("feishu_outbox", self.db.execute(f"""DELETE FROM feishu_outbox
                  WHERE inbox_message_id IN (SELECT id FROM inbox_messages WHERE {in_batch})
                     OR reply_task_id IN (SELECT task_id FROM reply_tasks WHERE {in_batch})
                     OR card_key IN (SELECT card_key FROM feishu_cards WHERE {in_batch})"""))
                deleted("auto_reply_log", self.db.execute(f"""DELETE FROM auto_reply_log
                  WHERE inbox_message_id IN (SELECT id FROM inbox_messages WHERE {in_batch})"""))
                for table in ("inbox_messages", "reply_tasks", "app_replies", "buyer_reads", "feishu_cards", "shipments",
                              "chat_state", "sync_state", "default_reply_records", "chat_orders"):
                    deleted(table, self.db.execute(f"DELETE FROM {table} WHERE {in_batch}"))
        with self.db:
            # 通知类投递不引用任何消息、回复或卡片；飞书关闭时会一直排队，派发中的除外都按时间删。
            deleted("feishu_outbox", self.db.execute("""DELETE FROM feishu_outbox
              WHERE inbox_message_id IS NULL AND reply_task_id IS NULL AND card_key IS NULL
                AND created_at<? AND state!='DISPATCHING'""", (cutoff,)))
            deleted("shipments", self.db.execute("""DELETE FROM shipments
              WHERE cid='' AND requested_at<? AND state NOT IN ('QUEUED','DISPATCHING')""", (cutoff,)))
            deleted("item_pics", self.db.execute("""DELETE FROM item_pics
              WHERE updated_at<? AND sync_pic='' AND item_id NOT IN (SELECT item_id FROM chat_state)""", (cutoff,)))
            self.db.execute("""INSERT INTO runtime_flags(name,value,updated_at) VALUES('purged_at',?,?)
              ON CONFLICT(name) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                            (str(now), now))
        return {table: count for table, count in counts.items() if count}

    def save_item_note(self, item_id, notes, title="", account_key="", price="", now=None, delivery_text="",
                       auto_ship=False):
        """本地商品资料库：手填或“同步商品”写入，AI 回答商品问题时作为唯一商品信息来源；不调用任何闲鱼接口。

        价格只存数字（元）；价格、资料与发货说明至少填一项。发货说明只在无需物流发货时带出，不给 AI；
        自动发货须先填发货说明，实物商品不能开。"""
        item_id, title = (item_id or "").strip(), (title or "").strip()
        price, notes = (price or "").strip(), (notes or "").strip()
        delivery_text = _delivery_text(delivery_text)
        if auto_ship and not delivery_text:
            raise ValueError("开启自动发货要先填写发货说明")
        if not is_item_id(item_id):
            raise ValueError("商品 ID 必须为 1～20 位数字")
        if price and not PRICE.fullmatch(price):
            raise ValueError("价格只能填数字，最多两位小数")
        if not price and not notes and not delivery_text:
            raise ValueError("价格、资料和发货说明至少填写一项")
        if len(notes) > reply_rules.MAX_REPLY_LENGTH:
            raise ValueError(f"商品资料不超过 {reply_rules.MAX_REPLY_LENGTH} 字符")
        if len(title) > 100:
            raise ValueError("商品标题不超过 100 字符")
        if account_key:
            self.account(account_key)
        with self.db:
            self._upsert_item_note(item_id, account_key, title, price, notes, time.time() if now is None else now)
            self.db.execute("UPDATE item_notes SET delivery_text=?,auto_ship=? WHERE item_id=?",
                            (delivery_text, int(bool(auto_ship)), item_id))
        return self.item_note(item_id)

    def _upsert_item_note(self, item_id, account_key, title, price, notes, now):
        self.db.execute("""INSERT INTO item_notes(item_id,account_key,title,price,notes,updated_at)
          VALUES(?,?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET account_key=excluded.account_key,
            listed=CASE WHEN account_key=excluded.account_key THEN listed ELSE 0 END,
            title=excluded.title,price=excluded.price,notes=excluded.notes,updated_at=excluded.updated_at""",
                        (item_id, account_key, title, price, notes, now))

    def sync_listed_items(self, account_key, items, now=None, descriptions=None, image_versions=None):
        """“同步商品”入库：写入标题、价格与所属账号，资料不动（新商品资料为空）；
        descriptions {商品 ID: 闲鱼描述} 为本次读到的描述，写入 description 并记读取时间。
        返回新增与标题、价格或账号有变化的条数，以及写入描述的条数。"""
        self.account(account_key)
        now = time.time() if now is None else now
        descriptions = descriptions or {}
        image_versions = image_versions or {}
        added = updated = described = 0
        with self.db:
            self.db.execute("UPDATE item_notes SET listed=0 WHERE account_key=? AND listed=1", (account_key,))
            existing = {r["item_id"]: r for r in self.db.execute(
                "SELECT item_id,title,price,account_key,notes FROM item_notes")}
            for item in items:
                title = item.title[:100]
                old = existing.get(item.item_id)
                changed = old is None or (old["title"], old["price"], old["account_key"]) != (title, item.price, account_key)
                if changed:
                    if old is None:
                        added += 1
                    else:
                        updated += 1
                    self._upsert_item_note(item.item_id, account_key, title, item.price,
                                           old["notes"] if old else "", now)
                if item.pic_url:
                    version = image_versions.get(item.item_id, "")
                    self.db.execute("""INSERT INTO item_pics(item_id,updated_at,sync_pic,cached_url,cache_version)
                      VALUES(?,0,?,?,?) ON CONFLICT(item_id) DO UPDATE SET sync_pic=excluded.sync_pic,
                        cached_url=COALESCE(NULLIF(excluded.cached_url,''),cached_url),
                        cache_version=COALESCE(NULLIF(excluded.cache_version,''),cache_version)
                      WHERE sync_pic<>excluded.sync_pic OR excluded.cache_version<>''""",
                                    (item.item_id, item.pic_url, item.pic_url if version else "", version))
                if item.item_id in descriptions:
                    described += 1
                    self.db.execute("UPDATE item_notes SET description=?,description_at=? WHERE item_id=?",
                                    (descriptions[item.item_id], now, item.item_id))
            self.db.executemany("UPDATE item_notes SET listed=1 WHERE item_id=? AND account_key=?",
                                [(item.item_id, account_key) for item in items])
        return {"total": len(items), "added": added, "updated": updated, "described": described}

    def item_sync_state(self):
        """同步前的商品资料库现状 {商品 ID: (标题, 价格, 是否读过描述)}，用于判断哪些商品要读描述。"""
        return {row[0]: (row[1], row[2], row[3] > 0)
                for row in self.db.execute("SELECT item_id,title,price,description_at FROM item_notes")}

    def item_note(self, item_id):
        row = self.db.execute("SELECT * FROM item_notes WHERE item_id=?", (item_id,)).fetchone()
        return dict(row) if row else None

    def item_notes(self):
        return [dict(row) for row in self.db.execute("""SELECT n.*,COALESCE(p.pic_url,'') AS pic,
          COALESCE(p.sync_pic,'') AS sync_pic,COALESCE(p.cache_version,'') AS cache_version
          FROM item_notes n LEFT JOIN item_pics p ON p.item_id=n.item_id ORDER BY n.updated_at DESC,n.item_id""")]

    def item_prices(self, item_ids):
        """按商品 ID 取商品资料里的价格：{item_id: price}，没有资料或价格为空的商品不出现。"""
        ids = sorted({i for i in item_ids if isinstance(i, str) and i})[:50]
        if not ids:
            return {}
        rows = self.db.execute(f"SELECT item_id,price FROM item_notes WHERE price<>'' AND item_id IN "
                               f"({','.join('?' * len(ids))})", ids).fetchall()
        return {r[0]: r[1] for r in rows}

    def item_delivery_texts(self, item_ids):
        """按商品 ID 取发货说明：{item_id: 发货说明}，没填的商品不出现。"""
        ids = sorted({i for i in item_ids if isinstance(i, str) and i})[:50]
        if not ids:
            return {}
        rows = self.db.execute(f"SELECT item_id,delivery_text FROM item_notes WHERE delivery_text<>'' AND item_id IN "
                               f"({','.join('?' * len(ids))})", ids).fetchall()
        return {r[0]: r[1] for r in rows}

    def delete_item_note(self, item_id):
        with self.db:
            return bool(self.db.execute("DELETE FROM item_notes WHERE item_id=?", (item_id,)).rowcount)

    def append_item_note(self, item_id, text, now=None):
        """知识库页采纳的商品问答追加到该商品资料末尾；还没有资料的商品新建一条（只有资料）。"""
        note = self.item_note(item_id)
        notes = f"{note['notes']}\n{text}".strip() if note else text.strip()
        if len(notes) > reply_rules.MAX_REPLY_LENGTH:
            raise ValueError(f"追加后商品资料超过 {reply_rules.MAX_REPLY_LENGTH} 字，请先到商品资料里精简")
        if note:
            with self.db:
                self.db.execute("UPDATE item_notes SET notes=?,updated_at=? WHERE item_id=?",
                                (notes, time.time() if now is None else now, item_id))
            return self.item_note(item_id)
        return self.save_item_note(item_id, notes, now=now)

    # ---------- 知识库待补充 ----------
    def kb_candidates(self, since, until, limit=KB_MAX_CANDIDATES):
        """整理知识库的原始材料（只读），按时间取最近 limit 条：

        - unanswered：AI 回了“确认一下”之类、没答上的买家问题；
        - answered：本人亲手回复（本程序、飞书、闲鱼 App 的文字回复），配上同会话回复前 30 分钟内买家最后一条文字消息，
          同一问题的多条回复合并。"""
        unclear = " OR ".join("t.text LIKE ?" for _ in KB_UNANSWERED_MARKS)
        rows = self.db.execute(f"""
          SELECT 'unanswered' AS kind, i.text AS question, '' AS answer, l.created_at AS at,
                 COALESCE(NULLIF(i.item_id,''), s.item_id, '') AS item_id
          FROM auto_reply_log l JOIN inbox_messages i ON i.id=l.inbox_message_id
          LEFT JOIN chat_state s ON s.account_key=i.account_key AND s.account_uid=i.account_uid AND s.cid=i.cid
          WHERE l.decision='ai' AND l.created_at>? AND l.created_at<=?
            AND EXISTS(SELECT 1 FROM reply_tasks t WHERE t.inbox_message_id=l.inbox_message_id AND ({unclear}))""",
                               (since, until, *(f"%{mark}%" for mark in KB_UNANSWERED_MARKS))).fetchall()
        candidates = [dict(row) for row in rows]
        replies = self.db.execute(f"""
          SELECT r.text, r.at, (SELECT i.id FROM inbox_messages i
              WHERE i.account_key=r.account_key AND i.account_uid=r.account_uid AND i.cid=r.cid
                AND i.parse_state='OK' AND i.message_type IN ('text','text_or_summary') AND NOT is_notice(i.text)
                AND {_buyer_at('i')} BETWEEN r.at-1800 AND r.at
              ORDER BY {_buyer_at('i')} DESC LIMIT 1) AS question_id
          FROM (SELECT account_key,account_uid,cid,text,created_at AS at FROM reply_tasks
                  WHERE source IN ('local','feishu') AND state='SERVER_ACCEPTED' AND message_type='text'
                    AND created_at>? AND created_at<=?
                UNION ALL
                SELECT account_key,account_uid,cid,text,created_at FROM app_replies
                  WHERE image_url='' AND item_card='' AND text<>'[图片]' AND NOT is_notice(text) AND created_at>? AND created_at<=?) r
          ORDER BY r.at""", (since, until, since, until)).fetchall()
        answers: dict[str, list] = {}
        for row in replies:
            if row["question_id"]:
                answers.setdefault(row["question_id"], []).append((row["at"], row["text"]))
        if answers:
            ids = list(answers)
            questions = self.db.execute(f"""SELECT i.id, i.text, COALESCE(NULLIF(i.item_id,''), s.item_id, '') AS item_id
              FROM inbox_messages i LEFT JOIN chat_state s
                ON s.account_key=i.account_key AND s.account_uid=i.account_uid AND s.cid=i.cid
              WHERE i.id IN ({','.join('?' * len(ids))})""", ids).fetchall()
            for question in questions:
                parts = answers[question["id"]]
                candidates.append({"kind": "answered", "question": question["text"], "item_id": question["item_id"],
                                   "answer": "\n".join(text for _, text in parts), "at": parts[-1][0]})
        candidates.sort(key=lambda c: c["at"])
        return candidates[-limit:]

    def kb_harvest_at(self):
        """上次整理到的时间；从未整理过时为 0。"""
        row = self.db.execute("SELECT value FROM runtime_flags WHERE name='kb_harvest_at'").fetchone()
        return float(row[0]) if row else 0.0

    def set_kb_harvest_at(self, at):
        with self.db:
            self.db.execute("""INSERT INTO runtime_flags(name,value,updated_at) VALUES('kb_harvest_at',?,?)
              ON CONFLICT(name) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""", (str(at), at))

    def kb_suggestions(self):
        """待审的建议，被问次数多的在前；商品建议带上商品标题。"""
        rows = self.db.execute("""SELECT k.*, COALESCE(n.title,'') AS item_title FROM kb_suggestions k
          LEFT JOIN item_notes n ON n.item_id=k.item_id
          WHERE k.state='pending' ORDER BY k.asked DESC, k.updated_at DESC, k.id""").fetchall()
        return [dict(row) for row in rows]

    def kb_suggestion(self, suggestion_id):
        row = self.db.execute("SELECT * FROM kb_suggestions WHERE id=?", (suggestion_id,)).fetchone()
        return dict(row) if row else None

    def kb_known_questions(self, limit=300):
        """待审和已忽略的问题，整理时告诉 AI 不要重复提出。"""
        return [row[0] for row in self.db.execute(
            "SELECT question FROM kb_suggestions WHERE state IN ('pending','ignored') ORDER BY updated_at DESC LIMIT ?",
            (limit,))]

    def add_kb_suggestions(self, suggestions, now=None):
        """写入整理出的建议；与待审建议问题相同（同归属）的合并：次数相加，原答案为空时用新答案。返回新增条数。"""
        now = time.time() if now is None else now
        added = 0
        with self.db:
            for s in suggestions:
                same = self.db.execute("""SELECT id,answer FROM kb_suggestions
                  WHERE state='pending' AND target=? AND item_id=? AND question=?""",
                                       (s["target"], s["item_id"], s["question"])).fetchone()
                if same:
                    self.db.execute("""UPDATE kb_suggestions SET asked=asked+?, answer=CASE WHEN answer='' THEN ?
                      ELSE answer END, conflict=CASE WHEN ?<>'' THEN ? ELSE conflict END, updated_at=? WHERE id=?""",
                                    (s["asked"], s["answer"], s["conflict"], s["conflict"], now, same["id"]))
                    continue
                self.db.execute("""INSERT INTO kb_suggestions(target,item_id,question,answer,asked,conflict,
                  state,created_at,updated_at) VALUES(?,?,?,?,?,?,'pending',?,?)""",
                                (s["target"], s["item_id"], s["question"], s["answer"], s["asked"], s["conflict"],
                                 now, now))
                added += 1
        return added

    def close_kb_suggestion(self, suggestion_id, state, now=None):
        """采纳（adopted）或忽略（ignored）一条待审建议；已处理过的返回 False。"""
        if state not in {"adopted", "ignored"}:
            raise ValueError("状态不正确")
        with self.db:
            return bool(self.db.execute("UPDATE kb_suggestions SET state=?,updated_at=? WHERE id=? AND state='pending'",
                                        (state, time.time() if now is None else now, suggestion_id)).rowcount)

    def recent_decisions(self, limit=100, since=0):
        """记录页：未隐藏且不早于 since 的决策，最新在前。"""
        rows = self.db.execute("""SELECT l.*, a.name AS account_name, i.customer_name, i.text
          FROM auto_reply_log l JOIN inbox_messages i ON i.id=l.inbox_message_id
          JOIN accounts a ON a.account_key=l.account_key
          WHERE l.hidden_at=0 AND l.created_at>=?
          ORDER BY l.created_at DESC, l.rowid DESC LIMIT ?""", (since, limit)).fetchall()
        return [dict(row) for row in rows]

    def hide_decisions(self, inbox_message_id="", now=None):
        """从记录页隐藏一条决策；编号为空表示隐藏当前全部。会话聊天记录里的决策照常显示。"""
        now = time.time() if now is None else now
        with self.db:
            if inbox_message_id:
                return self.db.execute("UPDATE auto_reply_log SET hidden_at=? WHERE inbox_message_id=? AND hidden_at=0",
                                       (now, inbox_message_id)).rowcount
            return self.db.execute("UPDATE auto_reply_log SET hidden_at=? WHERE hidden_at=0", (now,)).rowcount
