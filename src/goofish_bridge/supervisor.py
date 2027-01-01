"""Windows spawn 进程监督与主进程唯一数据库写入循环。"""

from __future__ import annotations

import contextlib
import logging
import math
import multiprocessing
import queue
import random
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from goofish_bridge import account_admin
from goofish_bridge.account import AccountPaths, bound_uid, instance_lock, validate_uid
from goofish_bridge.account_worker import RECONNECT_OVERLAP_SECONDS, worker_main
from goofish_bridge.ai_client import AiSettings, AiSettingsReloader
from goofish_bridge.auto_reply import AutoReplier
from goofish_bridge.config import feishu_enabled, reply_ttl
from goofish_bridge.feishu_adapter import FeishuRuntime
from goofish_bridge.knowledge import KNOWLEDGE_FILE, KnowledgeLoader
from goofish_bridge.lifecycle import RuntimeEvidence
from goofish_bridge.monitor_selection import load_selection
from goofish_bridge.router import route_card_operator, route_operator
from goofish_bridge.store import HUMAN_WAIT_SECONDS, REPLY_INTERVAL_SECONDS, Store
from goofish_cli.core.sign import generate_mid, generate_uuid

# 账号进程依次启动的间隔秒数，避免同时请求比特本地接口。
WORKER_START_INTERVAL = 2
# 账号进程退出后重启前的随机等待秒数范围；比特一时忙时立即重启多半再次失败。
WORKER_RESTART_DELAY = (10, 15)
WORKER_RESTART_LIMIT = 3
# 账号在线持续这么久（秒）后清零重启次数；重启上限只针对连续异常。
WORKER_STABLE_SECONDS = 300
# 设置页要求重新连接后，等账号进程自行退出的最长秒数，超时强制结束。
RECONNECT_STOP_SECONDS = 20
# 单条事件或单轮调度失败时可隔离的异常；身份冲突（IdentityConflictError）除外，仍让消息桥停止。
RECOVERABLE_ERRORS = (sqlite3.Error, ValueError, KeyError, TypeError, OSError, queue.Full)
# Cython 不支持 except 里的星号展开，先合并成常量。
FINAL_SEND_ERRORS = (TimeoutError, *RECOVERABLE_ERRORS)
# 主循环每 50 毫秒调度一次，自动发货的查库每账号间隔这么多秒。
AUTO_SHIP_CHECK_SECONDS = 5
_auto_ship_checked = {}

log = logging.getLogger("goofish_bridge")


class IdentityConflictError(ValueError):
    """子进程身份与主进程绑定冲突，可能串号；必须停止整个消息桥。"""


def stagger_starts(keys, now):
    """按账号顺序排定启动时间，每个间隔 WORKER_START_INTERVAL 秒。"""
    return {key: now + index * WORKER_START_INTERVAL for index, key in enumerate(keys)}


def pop_due(schedule, now):
    """取出已到启动时间的账号，按排定先后返回。"""
    due = sorted((at, key) for key, at in schedule.items() if at <= now)
    for _, key in due:
        del schedule[key]
    return [key for _, key in due]


def handle_worker_event(store, event, channels, test_customer=None):
    key, uid, payload = event["account"], event["uid"], event["payload"]
    if store.account(key)["expected_uid"] != uid:
        raise IdentityConflictError("子进程账号 UID 与主进程绑定冲突")
    kind = event["kind"]
    if kind == "incoming":
        if payload.get("account_key") != key or payload.get("account_uid") != uid:
            raise IdentityConflictError("子进程事件信封与消息账号不一致")
        if not test_customer or payload.get("customer_uid") == test_customer:
            store.ingest(payload)
    elif kind == "state":
        store.state(key, payload["state"], payload.get("error", ""))
    elif kind == "notice":
        account = store.account(key)
        text = str(payload)
        if any(word in text for word in ("补拉", "历史", "会话", "上限", "缺口")):
            # 历史同步告警只写日志，避免在飞书对话框制造运行噪声。
            logging.getLogger("goofish_bridge").warning("账号 %s 历史同步提示：%s", account["name"], text)
        else:
            store.notice(f"worker:{key}:{event['id']}", f"{account['name']}：{text}")
    elif kind == "sync":
        store.sync_result(key, uid, payload["cid"], payload["complete"], payload["gap"], payload.get("checkpoint"))
    elif kind == "result":
        task = store.task(payload["task_id"])
        if task is None:
            raise ValueError("结果事件对应的回复任务不存在")
        if task["account_key"] != key or task["account_uid"] != uid:
            raise IdentityConflictError("结果事件不属于该账号任务")
        store.finish_reply(payload["task_id"], payload["state"], payload["message_id"], payload["error"])
    elif kind == "buyer_reads":
        store.record_buyer_reads(key, uid, payload)
    elif kind == "takeover":
        if payload.get("source_message_id") and isinstance(payload.get("text"), str):
            store.record_app_reply(key, uid, payload["cid"], payload["source_message_id"], payload["text"])
        else:
            store.mark_manual(key, uid, payload["cid"], "闲鱼App人工回复")
    elif kind == "history_reply":
        # 补拉历史中本人发的消息只补录显示，不触发人工接管。
        store.record_history_reply(key, uid, payload["cid"], payload["source_message_id"], payload["text"],
                                   payload["source_time"], image_url=payload.get("image_url") or "",
                                   item_card=payload.get("item_card"))
    elif kind == "session_item":
        store.set_chat_item(key, uid, payload["cid"], payload["item_id"], payload.get("title", ""),
                            payload.get("pic", ""))
    elif kind == "session_order":
        # 只记录订单号供手动发货带出；不涉及消息正文，测试模式照常写入。
        store.record_chat_order(key, uid, payload["cid"], payload["order_id"],
                                payload.get("item_id", ""), payload.get("source", ""))
    elif kind == "account_avatar":
        # 本店头像与闲鱼昵称供界面显示，按账号编号与 UID 写入。
        store.set_account_avatar(key, uid, payload.get("url", ""), payload.get("nickname", ""))
    elif kind == "consign_result":
        shipment = store.shipment(payload["shipment_id"])
        if shipment is None:
            raise ValueError("发货结果对应的发货请求不存在")
        if shipment["account_key"] != key or shipment["account_uid"] != uid:
            raise IdentityConflictError("发货结果不属于该账号")
        store.finish_shipment(payload["shipment_id"], payload["state"], payload.get("error", ""),
                              payload.get("note", ""))
    else:
        raise ValueError("未知子进程事件类型")
    if event["durable"]:
        channels[key].put({"kind": "committed", "id": event["id"]}, timeout=3)


def _ack(channels, item):
    """确认子进程的持久事件；确认失败时子进程等待超时后自行重连。"""
    try:
        channels[item["account"]].put({"kind": "committed", "id": item["id"]}, timeout=3)
    except (KeyError, queue.Full):
        log.warning("账号 %s 事件确认未送达", item.get("account"))


def drain_worker_events(store, events, channels, test_customer=None, limit=100):
    """处理子进程事件；单条失败只影响该条，不让其他账号停止。

    写库失败不确认，子进程超时后重连并重放；数据或逻辑错误重放也不会成功，记日志后确认放行。"""
    for _ in range(limit):
        try:
            item = events.get_nowait()
        except queue.Empty:
            return
        try:
            handle_worker_event(store, item, channels, test_customer)
        except IdentityConflictError:
            raise
        except sqlite3.Error as exc:
            log.error("账号 %s 的 %s 事件写库失败，等待子进程重放：%s", item.get("account"), item.get("kind"), exc)
        except RECOVERABLE_ERRORS as exc:
            log.error("账号 %s 的 %s 事件处理失败，已跳过：%s", item.get("account"), item.get("kind"), exc)
            if item.get("durable"):
                _ack(channels, item)


def drain_local_events(store, local_events, binding, ttl, limit=100, keys=None):
    """处理飞书事件；被业务规则拒绝时提示本人并确认，写库失败不确认，由飞书超时重投。keys 为本次运行的账号。"""
    for _ in range(limit):
        try:
            local = local_events.get_nowait()
        except queue.Empty:
            return
        if local["kind"] == "feishu_error":
            print(f"飞书连接异常：{local['error']}。", flush=True)
            continue
        try:
            if local["kind"] == "operator":
                route_operator(store, local["raw"], binding, ttl=ttl, keys=keys)
            else:
                route_card_operator(store, local["raw"], binding, ttl=ttl)
        except sqlite3.Error as exc:
            log.error("飞书回复写库失败，等待飞书重投：%s", exc)
            continue
        except RECOVERABLE_ERRORS as exc:
            log.error("飞书回复未提交：%s", exc)
            local["error"] = str(exc)
            event_id = (local["raw"].get("header") or {}).get("event_id") or uuid4().hex
            with contextlib.suppress(sqlite3.Error):
                store.notice(f"operator-error:{event_id}", f"回复未提交：{exc}")
        local["committed"].set()


def on_worker_exit(store, key, restart_counts, pending_starts, now, reconnect=False):
    """账号进程退出：派发中的任务记结果未知；未超连续重启上限则排定重启，超过时在账号状态中说明原因。

    reconnect 为本人要求重新连接，立即重启且不计入连续重启次数。"""
    store.fail_dispatching_replies(key, "账号进程退出")
    store.fail_dispatching_shipments(key, "账号进程退出，发货结果待确认")
    if reconnect:
        pending_starts[key] = now
        return
    if restart_counts[key] < WORKER_RESTART_LIMIT:
        restart_counts[key] += 1
        pending_starts[key] = now + random.uniform(*WORKER_RESTART_DELAY)
        store.state(key, "STOPPED", "账号进程退出")
        return
    log.error("账号 %s 连续异常退出 %s 次，停止自动重启", key, WORKER_RESTART_LIMIT)
    store.state(key, "STOPPED", f"账号进程连续异常退出 {WORKER_RESTART_LIMIT} 次，已停止自动重启；"
                                "请检查比特窗口登录状态后重新启动")


def clear_circuit(root, key):
    """删除账号的风控熔断记录，重新连接后不用再等熔断冷却；只在该账号进程未运行时调用。"""
    AccountPaths(root, key).file("circuit.json").unlink(missing_ok=True)


def take_reconnects(store, root, keys, processes, stops, reconnecting, restart_counts, pending_starts, now):
    """取出设置页的重连请求并清零连续重启次数：运行中的账号发停止信号，记下强制结束的期限；
    未运行的（含等待重启和已停止自动重启的）清除熔断后立即排定启动。不在本次监控中的账号忽略。"""
    for key in store.take_reconnect_requests():
        if key not in keys or key in reconnecting:
            continue
        log.info("账号 %s 按本人要求重新连接", key)
        restart_counts[key] = 0
        if key in processes:
            stops[key].set()
            reconnecting[key] = now + RECONNECT_STOP_SECONDS
        else:
            clear_circuit(root, key)
            pending_starts[key] = now


def track_stability(store, key, restart_counts, online_since, now):
    """账号持续在线满 WORKER_STABLE_SECONDS 后清零重启次数。"""
    if store.account(key)["state"] != "ONLINE":
        online_since.pop(key, None)
        return
    since = online_since.setdefault(key, now)
    if restart_counts[key] and now - since >= WORKER_STABLE_SECONDS:
        restart_counts[key] = 0


def purge_if_due(store):
    """距上次清理满一天时按会话清理超出保留天数的数据；数据库异常只记日志，下次检查再试，不影响收发。"""
    try:
        if not store.purge_due():
            return None
        counts = store.purge_expired()
    except sqlite3.Error as exc:
        log.error("自动清理异常：%s", type(exc).__name__)
        return None
    log.info("自动清理完成：%s", counts or "没有过期数据")
    return counts


def queue_auto_shipments(store, key, test_customer=None, now=None):
    """账号总开关开着时，把该自动发货的订单排进发货队列；测试模式只发测试客户的订单。"""
    now = time.monotonic() if now is None else now
    if now - _auto_ship_checked.get(key, -math.inf) < AUTO_SHIP_CHECK_SECONDS:
        return
    _auto_ship_checked[key] = now
    if not store.auto_ship_enabled(key):
        return
    for order in store.auto_ship_orders(key):
        if test_customer and order["customer_uid"] != test_customer:
            continue
        try:
            store.request_shipment(key, order["cid"], order["order_id"], order["trade_text"], source="auto")
            log.info("账号 %s 自动发货排队：订单 %s", key, order["order_id"])
        except ValueError as exc:
            log.warning("账号 %s 自动发货未排队：订单 %s %s", key, order["order_id"], exc)


def dispatch_account(store, key, channel, test_customer=None):
    """账号在线时派发一条发货请求和一条到时的回复；未交给账号进程的任务确定未发出，直接记失败。"""
    account = store.account(key)
    if account["state"] != "ONLINE":
        return
    queue_auto_shipments(store, key, test_customer)
    # “无需物流”发货（本人提交或自动发货），每账号同一时间只派发一条。
    shipment = store.claim_shipment(key)
    if shipment:
        try:
            channel.put({"kind": "consign", "task": shipment}, timeout=3)
        except queue.Full:
            store.finish_shipment(shipment["id"], "FAILED", "账号进程繁忙，未发货，请重新提交")
    if time.time() - account["last_send"] < REPLY_INTERVAL_SECONDS:
        return
    task = store.claim_reply(key, generate_mid(), generate_uuid())
    if not task:
        return
    if test_customer and task["customer_uid"] != test_customer:
        store.finish_reply(task["task_id"], "FAILED", error="测试模式禁止其他客户")
        return
    try:
        channel.put({"kind": "send", "task": task}, timeout=3)
    except queue.Full:
        store.finish_reply(task["task_id"], "FAILED", error="账号进程繁忙，未发送")


def run(config, keys, stop_file="stop.request", test_customer=None, duration=None):
    bridge = config.raw["bridge"]
    if (bridge.get("auto_retry_unknown_send") is not False
            or bridge.get("reply_mode") != "direct_parent_only"
            or bridge.get("write_rpm_per_account") != 60 // REPLY_INTERVAL_SECONDS):
        raise ValueError("要求只接受直接引用、每账号每 5 秒 1 次（每分钟 12 次）、未知不重发")
    # 单实例锁复用文件锁机制，不提前占用任何账号目录。
    with instance_lock(config.root), RuntimeEvidence(config.root) as evidence:
        from goofish_bridge.account_sync import sync_accounts_with_details

        config, details = sync_accounts_with_details(config)
        if keys is None:
            # 只启动勾选窗口对应的账号；取消勾选的账号保留数据但不启动。
            selected = set(load_selection(config.root))
            keys = [a["key"] for a in config.raw["accounts"]
                    if AccountPaths(config.root, a["key"]).file("binding.json").exists()
                    and a.get("bitbrowser_profile_id") in selected]
        if not keys:
            raise ValueError("没有可启动的已绑定账号，请在设置页勾选要监控的比特窗口，并确认窗口已登录闲鱼")
        for key in keys:
            config.account(key)
        return _run_locked(config, keys, stop_file, test_customer, duration, evidence, details)


def synchronize(config):
    """使用与启动相同的锁，仅同步本地账号。"""
    from goofish_bridge.account_sync import sync_accounts

    with instance_lock(config.root):
        return sync_accounts(config)


def build_auto_replier(config, store, executor):
    """调度总是创建；是否回复由界面按账号开关决定（默认关闭）。

    消息桥不写入规则；内置常见咨询规则由桌面界面服务启动时写入（Store.ensure_builtin_rules）。"""
    auto = config.raw.get("auto_reply") or {}
    human_wait = float(auto.get("human_wait_seconds", HUMAN_WAIT_SECONDS))
    # 需小于待回复消息的最长等待（300 秒），否则人工优先会话的消息会先被判为超时。
    if not 1 <= human_wait < 300:
        raise ValueError("auto_reply.human_wait_seconds 需在 1 到 299 秒之间")
    settings = AiSettings.from_config(config.raw)
    return AutoReplier(store, settings, executor,
                       ttl=reply_ttl(config.raw),
                       quiet_seconds=float(auto.get("quiet_seconds", 5)), human_wait=human_wait,
                       reloader=AiSettingsReloader(config.raw, config.root / ".env", settings),
                       knowledge=KnowledgeLoader(config.root / KNOWLEDGE_FILE))


def start_feishu(config, local_events):
    """feishu.enabled 为假时不连接飞书，返回 None；本地界面与自动回复独立工作。"""
    if not feishu_enabled(config.raw):
        return None
    runtime = FeishuRuntime(config, local_events)
    runtime.start()
    return runtime


def _run_locked(config, keys, stop_file, test_customer, duration, evidence=None,
                bitbrowser_details=None):
    # 启动同步查到的窗口详情只交给首次启动的账号进程；重启时凭据可能已过时，按原窗口完整读取。
    bitbrowser_details = dict(bitbrowser_details or {})
    ctx = multiprocessing.get_context("spawn")
    events = ctx.Queue(maxsize=512)
    local_events = queue.Queue(maxsize=256)
    # 每个账号单独的停止信号，重新连接时只停该账号；整体退出时全部发出。
    channels, processes, stops = {}, {}, {}
    # 等待退出后立即重启的账号：{账号编号: 强制结束期限}。
    reconnecting = {}
    reconnect_since = {}
    restart_counts = dict.fromkeys(keys, 0)
    online_since = {}
    db_path = config.root / config.raw["app"]["database"]
    if test_customer:
        db_path = config.root / "bridge-test.sqlite"
    store = Store.for_config(db_path.resolve(), config.raw)
    runtime = None
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="feishu-send")
    ai_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="ai-reply")
    replier = None
    next_auto_tick = next_purge_check = next_reconnect_check = 0.0
    sending = None
    started = time.time()
    online_notice_sent = False
    stop_path = (config.root / stop_file).resolve()
    old_stop_mtime = stop_path.stat().st_mtime if stop_path.exists() else 0
    try:
        if not test_customer:
            # 补完上次中断的账号删除，释放编号；测试库不对应正式账号目录，跳过。
            account_admin.clear_deleted(config.root, store)
        for key in keys:
            paths = AccountPaths(config.root, key)
            uid = bound_uid(paths)
            validate_uid(config, paths, uid)
            store.bind_account(key, uid, config.account(key)["name"])
        store.recover()
        # 上次运行留下的重连请求作废，本次启动本来就会重新连接全部账号。
        store.take_reconnect_requests()
        runtime = start_feishu(config, local_events)
        if runtime is None:
            print("飞书已关闭，只用本地界面与自动回复。", flush=True)

        poll_phases = {key: index / len(keys) for index, key in enumerate(keys)}

        def start_worker(key):
            channels[key] = ctx.Queue(maxsize=128)
            stops[key] = ctx.Event()
            # 同步天数内活跃的会话才补拉；会话内从保留天数下限补拉完整消息，入库时另有同样的过滤。
            initial = {"monitor_start": store.history_floor(), "message_floor": store.message_floor(),
                       "positions": store.sync_positions(key), "poll_phase": poll_phases[key],
                       "reconnect_since": reconnect_since.pop(key, None),
                       "bitbrowser_detail": bitbrowser_details.pop(key, None), "own_avatar_due": store.own_avatar_due(key)}
            process = ctx.Process(target=worker_main, name=f"goofish-{key}",
                                  args=(str(config.root), key, channels[key], events, stops[key], initial))
            process.start()
            processes[key] = process

        replier = build_auto_replier(config, store, ai_executor)
        pending_starts = stagger_starts(keys, time.monotonic())
        for key in pop_due(pending_starts, time.monotonic()):
            start_worker(key)
        print(f"消息桥已启动：{', '.join(keys)}；请等待账号 ONLINE。按 Ctrl+C 安全退出。", flush=True)
        enabled = [key for key in keys if store.auto_reply_enabled(key)]
        print(f"自动回复已开启 {len(enabled)}/{len(keys)} 个账号（在界面中按账号开关）"
              + ("，含 AI" if replier.settings.enabled else "，仅关键词与默认回复"), flush=True)
        if replier.settings.notice:
            print(replier.settings.notice, flush=True)
        ttl = reply_ttl(config.raw)
        while True:
            if duration and time.time() - started >= duration:
                break
            if stop_path.exists() and stop_path.stat().st_mtime > old_stop_mtime:
                break
            try:
                if evidence:
                    evidence.update(processes=processes.values(),
                                    accounts=[{"key": key, "state": store.account(key)["state"]} for key in keys],
                                    feishu_online=bool(runtime and runtime.online.is_set()),
                                    feishu_enabled=runtime is not None)
                drain_worker_events(store, events, channels, test_customer)
                if runtime:
                    drain_local_events(store, local_events, runtime.binding, ttl, keys=keys)
                if not online_notice_sent and all(store.account(key)["state"] == "ONLINE" for key in keys):
                    names = "、".join(store.account(key)["name"] for key in keys)
                    store.notice(f"runtime:online:{int(started)}", f"服务已就绪：{names}在线。")
                    online_notice_sent = True
                if time.monotonic() >= next_auto_tick:
                    next_auto_tick = time.monotonic() + 1
                    try:
                        replier.tick()
                    except (sqlite3.Error, ValueError) as exc:
                        # 自动回复异常不中断人工回复链路；只记录异常类型。
                        log.error("自动回复调度异常：%s", type(exc).__name__)
                store.expire()
                if time.monotonic() >= next_purge_check:
                    # 每小时看一次是否到了每日清理时间；上次清理时间存库，重启不会重复清理。
                    next_purge_check = time.monotonic() + 3600
                    purge_if_due(store)
                if time.monotonic() >= next_reconnect_check:
                    next_reconnect_check = time.monotonic() + 1
                    take_reconnects(store, config.root, keys, processes, stops, reconnecting, restart_counts,
                                    pending_starts, time.monotonic())
                for key in pop_due(pending_starts, time.monotonic()):
                    start_worker(key)
                for key, process in list(processes.items()):
                    if process.exitcode is not None:
                        processes.pop(key)
                        # 手动重连和异常重启会换进程。只让退出的账号复查这段时间的会话。
                        reconnect_since[key] = time.time() - RECONNECT_OVERLAP_SECONDS
                        online_since.pop(key, None)
                        reconnect = reconnecting.pop(key, None) is not None
                        if reconnect:
                            clear_circuit(config.root, key)
                        on_worker_exit(store, key, restart_counts, pending_starts, time.monotonic(), reconnect)
                        continue
                    if key in reconnecting:
                        # 等待退出期间不再派发任务，免得刚派出就因进程退出记为结果未知。
                        if time.monotonic() >= reconnecting[key]:
                            log.warning("账号 %s 重新连接时 %s 秒内未退出，强制结束", key, RECONNECT_STOP_SECONDS)
                            reconnecting[key] = math.inf
                            process.terminate()
                        continue
                    track_stability(store, key, restart_counts, online_since, time.monotonic())
                    dispatch_account(store, key, channels[key], test_customer)
                if sending and sending[0].done():
                    (future, delivery_id), sending = sending, None
                    state, message_id, error = future.result()
                    store.finish_outbox(delivery_id, state, message_id, error)
                if sending is None and runtime and runtime.online.is_set():
                    delivery = store.claim_outbox()
                    if delivery:
                        sending = (executor.submit(runtime.send, delivery), delivery["delivery_id"])
            except IdentityConflictError:
                raise
            except RECOVERABLE_ERRORS:
                # 单轮调度失败（如数据库被桌面界面短暂锁住）记录后继续，不让全部账号下线。
                log.exception("主循环调度异常，1 秒后继续")
                time.sleep(1)
            time.sleep(0.05)
    except KeyboardInterrupt:
        print("正在停止账号进程并保存任务状态……", flush=True)
    finally:
        for stop in stops.values():
            stop.set()
        deadline = time.monotonic() + 20
        while any(p.is_alive() for p in processes.values()) and time.monotonic() < deadline:
            try:
                item = events.get(timeout=0.2)
                handle_worker_event(store, item, channels, test_customer)
            except queue.Empty:
                pass
            except (sqlite3.Error, OSError, ValueError, queue.Full):
                # 持久化失败也必须继续关闭已启动进程，不能因清理阶段再次写库失败而遗留发送者。
                break
        for process in processes.values():
            if process.is_alive():
                process.terminate()
            process.join(timeout=5)
        if sending:
            try:
                state, message_id, error = sending[0].result(timeout=35)
                store.finish_outbox(sending[1], state, message_id, error)
            except FINAL_SEND_ERRORS:
                # 收尾阶段记录失败也要继续关闭飞书与数据库；未记终态的投递由下次启动的 recover 处理。
                log.exception("飞书投递结果未能记录")
        executor.shutdown(wait=True)
        # 未完成的 AI 结果不再入队；对应消息未决策，重启后五分钟内仍可处理，超龄记 STALE。
        ai_executor.shutdown(wait=False, cancel_futures=True)
        if runtime:
            runtime.close()
        try:
            store.recover()
            print(store.status_text(keys), flush=True)
        finally:
            store.close()
            # 停止请求已处理完，不在数据目录留下残留文件；下次启动按修改时间判断，删不掉也不影响。
            with contextlib.suppress(OSError):
                stop_path.unlink(missing_ok=True)
