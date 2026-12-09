"""
grab_ticket.py - 定时抢票：等下一个 7:00 / 11:30 / 17:00 卡点并发兑换
依赖同目录 hz_common.py。

抢票要点：
1. 踩点：信任 ECS 系统时钟（NTP 同步，偏差 <1ms），offset 恒 0，不做校准
2. 免建连：距目标 5 秒时并发预热 N 条连接，整点每一发都直接复用
   （现场新建一条连接约 60ms，多线程同时新建 130~200ms，第 2 发起会严重晚发）
3. 错峰齐发：N 发按 40ms 阶梯射出，各发独立跟随「活动还未开始」
4. 结果以卡券记录为准：高峰期响应可超过读超时，超时的那一发在服务端可能
   已经兑换成功，抢后直接查卡券记录判定本场真实结果
5. 积分预检：积分不够兑配置的券种时，自动降档改抢买得起的最高档

环境变量（可选）：
  HANGGONG_EXCHANGE_ID[_{ACC}]  券种：9=2元 10=4元 11=6元（默认 11）
  HANGGONG_COUNT          抢购次数 1~20（空 = 早场 5 次、其他档位 3 次）
  HANGGONG_NO_FALLBACK    置 1 关闭「积分不够自动降档」
  HANGGONG_DUP_FOLLOW_S   「请勿重复提交/正在兑换中」只在 T0 后该秒数内跟随（默认 3）
  HANGGONG_MAX_WAIT_S     档位前最长等待秒数（默认 60）
  HANGGONG_FIRE_LEAD_MS   发射提前量毫秒（默认 80）

用法：
  python3 grab_ticket.py          定时模式：锁定下一档位（7:00/11:30/17:00），
                                  卡点等待后发射（青龙定时任务用）
  python3 grab_ticket.py now      立即模式：跳过等待直接发射（手动补抢/
                                  链路验证用）
"""

import os
import sys
import time
import itertools
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from hz_common import (HzApiError, exchange_once, log_print,
                       query_user_info, resolve_ses_id, session)

LOGIN_NAME, ACC = None, os.environ.get("HANGGONG_ACC", "")
SES_FALLBACK = os.environ.get(f"HANGGONG_SES_ID_{ACC}", "")
EXCHANGE_ID = os.environ.get("HANGGONG_EXCHANGE_ID", "11")
RUN_COUNT_ENV = os.environ.get("HANGGONG_COUNT", "")   # 显式配置优先；空 = 按档位自动
RUN_COUNT = 3
TIME_SLEEP = float(os.environ.get("HANGGONG_SLEEP", "0.2"))
FIRE_LEAD_MS = int(os.environ.get("HANGGONG_FIRE_LEAD_MS", "80"))

RUN_COUNT = max(1, min(RUN_COUNT, 20))
TIME_SLEEP = max(TIME_SLEEP, 0.15)

# 券种 → 所需积分。1 积分 = 1 元：签到日志实测兑换 4 元券扣 4 分、6 元券扣 6 分
AWARD_COST = {"9": 2, "10": 4, "11": 6}
AWARD_NAME = {"9": "2元", "10": "4元", "11": "6元"}
# 积分不够兑配置的券种时自动降档改抢买得起的最高档（HANGGONG_NO_FALLBACK=1 关闭）
NO_FALLBACK = os.environ.get("HANGGONG_NO_FALLBACK", "") == "1"
# 「请勿重复提交 / 正在兑换中」只在 T0 后这么多个秒内值得跟随重发
DUP_FOLLOW_WINDOW_S = float(os.environ.get("HANGGONG_DUP_FOLLOW_S", "3"))
LATE_GRACE_MS = 3000          # 刚过整点这么多毫秒内仍立即开抢
LATE_REPORT_MS = 600_000      # 过点 10 分钟内启动都算「本场启动晚了」，提示原因
WARM_URL = "https://app.hzgh.org.cn"


def extract_anchor_offsets(results):
    """从扫描样本提取秒界锚点偏移（纯函数，可单测）。

    results: [(本地 epoch 毫秒中点, Date 秒值), ...] 已按时间排序。
    返回 (offsets 列表, 日志行列表)。跨秒异常锚点（相邻跳变间隔偏离
    1000ms 超过 ±100）剔除。
    """
    jumps = []   # [(S_new_epoch_ms, 边界对应本地 epoch ms)]
    for i in range(1, len(results)):
        s_prev, s_curr = results[i - 1][1], results[i][1]
        if s_curr != s_prev:
            boundary_local = (results[i - 1][0] + results[i][0]) / 2
            jumps.append((s_curr * 1000, boundary_local))

    log_lines = [f"扫描样本 {len(results)} 个，捕获跳变 {len(jumps)} 次"]
    if not jumps:
        return [], log_lines

    offsets = [jumps[0][0] - jumps[0][1]]
    for i in range(1, len(jumps)):
        span = jumps[i][0] - jumps[i - 1][0]
        if not (900 <= span <= 1100):
            log_lines.append(f"  跳变间隔 {span:.0f}ms 异常，剔除该锚点")
            continue
        offsets.append(jumps[i][0] - jumps[i][1])
    return offsets, log_lines


def phase_scan_offset(max_seconds=2.6):
    """秒跳变扫描校准（毫秒级）。

    原理：HTTP Date 头只有秒级精度（生成时刻向下取整），单次采样残余
    误差 ±0.5s 无法通过加中点消除。改为密集观测 Date **跳秒瞬间**：
    每个响应的 Date 值从 S 变为 S+1 时，其生成时刻恰好跨入服务器
    第 S+1 秒边界——该边界对应的本地时刻即服务器时钟与本地时钟的
    相位锚点（误差 ≈ 响应间隔/2 + RTT 对称性偏差）。
    4 线程并发密集采样，响应超时收紧至 3s（防慢响应拖垮扫描节奏）。

    返回 (offset_ms, spread_ms) 或 None（样本不足/多锚点极差>150ms
    判定为锚点污染——污染偏移会让卡点偏移数百秒，必须弃用回退）。
    """
    import threading

    results = []            # [(本地epoch毫秒中点, date_second)]
    lock = threading.Lock()
    stop = threading.Event()
    BASE_URL_SCAN = "https://app.hzgh.org.cn"

    def sampler():
        from email.utils import parsedate_to_datetime
        while not stop.is_set():
            try:
                e0 = time.time() * 1000
                r = session.get(BASE_URL_SCAN, timeout=(2, 3), verify=True)
                e1 = time.time() * 1000
                dh = r.headers.get("Date")
                if dh:
                    sec = int(parsedate_to_datetime(dh).timestamp())
                    with lock:
                        results.append(((e0 + e1) / 2, sec))   # epoch 毫秒
            except Exception:
                pass

    threads = [threading.Thread(target=sampler, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(max_seconds)
    stop.set()
    for t in threads:
        t.join(timeout=4)

    results.sort()
    if len(results) < 30:
        log_lines = [f"跳变扫描样本不足（{len(results)}）"]
        for line in log_lines:
            log_print(line)
        return None

    offsets, log_lines = extract_anchor_offsets(results)
    for line in log_lines:
        log_print(line)
    if not offsets:
        return None

    offset_ms = sum(offsets) / len(offsets)
    spread = (max(offsets) - min(offsets)) if len(offsets) > 1 else 0
    log_print(f"有效锚点 {len(offsets)} 个，偏移 {offset_ms:+.0f}ms（多锚点极差 {spread:.0f}ms）")
    if spread > 150:
        log_print("  ⚠️ 多锚点极差超 150ms，判定锚点污染，弃用扫描结果回退快速校准")
        return None
    return offset_ms, spread


def fast_sync_offset():
    """快速 Date 采样校准（秒级精度 ±0.5s，含截断中点补偿）。
    用于距档位窗口较近、无法承担完整扫描耗时的场景。"""
    best = None
    from email.utils import parsedate_to_datetime
    for i in range(3):
        try:
            start = time.monotonic()
            session.get("https://app.hzgh.org.cn", timeout=(8, 20), verify=True)
            rtt_ms = (time.monotonic() - start) * 1000
            resp = session.get("https://app.hzgh.org.cn", timeout=(8, 20), verify=True)
            date_header = resp.headers.get("Date")
            if not date_header:
                continue
            server_ms = parsedate_to_datetime(date_header).timestamp() * 1000
            server_ms += rtt_ms / 2 + 500
            offset_s = (server_ms - time.time() * 1000) / 1000.0
            log_print(f"  快速采样{i + 1}: RTT {rtt_ms:.0f}ms 偏移 {offset_s * 1000:+.0f}ms")
            if best is None or rtt_ms < best[0]:
                best = (rtt_ms, offset_s)
        except Exception as e:
            log_print(f"  采样{i + 1}失败: {e.__class__.__name__}")
    if best is None:
        log_print("服务器时间同步失败，使用本地时间")
        return 0.0, 80.0, 0
    rtt_ms, offset_s = best
    log_print(f"快速校准采用最优样本: RTT {rtt_ms:.0f}ms，本地偏移 {offset_s * 1000:+.0f}ms")
    return offset_s, rtt_ms / 2, rtt_ms


def get_next_run_time(now=None):
    """下一个抢券档位：7:00 / 11:30 / 17:00，超过 17:00 取明天 7:00。
    now 可注入（单测用），缺省取当前时间。"""
    now = now or datetime.now()
    today = now.date()
    for h, m in [(7, 0), (11, 30), (17, 0)]:
        t = datetime.combine(today, datetime.strptime(f"{h:02d}:{m:02d}", "%H:%M").time())
        if now < t:
            return t
    return datetime.combine(today + timedelta(days=1), datetime.strptime("07:00", "%H:%M").time())


def judge_window(now, max_wait_ms):
    """档位窗口判定（纯函数，可单测）：只处理"当前时刻周围"的档位，不挂长等待。

    返回 (状态, 相关档位, 距该档位毫秒)：
      "run"  —— 档位前 ≤max_wait_ms，或刚过点 ≤LATE_GRACE_MS（宽限内立即开抢）
      "late" —— 最近档位已过 LATE_GRACE_MS~LATE_REPORT_MS：任务启动晚于档位，
                放券数秒内即空，抢不到，跳过
      "far"  —— 距下一档位超过 max_wait_ms（如中午手动执行）：跳过退出
    """
    last = None
    for day in (now.date() - timedelta(days=1), now.date()):
        for h, m in [(7, 0), (11, 30), (17, 0)]:
            t = datetime.combine(day, datetime.strptime(f"{h:02d}:{m:02d}", "%H:%M").time())
            if t <= now:
                last = t
    late_ms = (now - last).total_seconds() * 1000
    if late_ms <= LATE_GRACE_MS:
        return "run", last, -late_ms
    if late_ms <= LATE_REPORT_MS:
        return "late", last, late_ms
    nxt = get_next_run_time(now)
    delta_ms = (nxt - now).total_seconds() * 1000
    return ("run" if delta_ms <= max_wait_ms else "far"), nxt, delta_ms


def pick_affordable_tier(exchange_id, balance):
    """积分不够兑当前券种时，改挑买得起的最高档券种（纯函数，可单测）。

    balance 为 None / 本来就够 / 连最低档都买不起时，原样返回 exchange_id。
    """
    cost = AWARD_COST[exchange_id]
    if balance is None or balance >= cost:
        return exchange_id
    for tier in ("11", "10", "9"):
        if cost > AWARD_COST[tier] <= balance:
            return tier
    return exchange_id


def find_award_since(records, since):
    """从 OL83 卡券记录里挑出领取时间不早于 since 的券，按领取时间升序（纯函数）。

    create_time 形如 "2026-05-20 11:30:00"；解析不了的记录忽略。
    """
    hits = []
    for r in records or []:
        try:
            created = datetime.strptime(str((r or {}).get("create_time"))[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if created >= since:
            hits.append(r)
    return sorted(hits, key=lambda r: r.get("create_time") or "")


def next_wait_ms(diff_ms):
    """卡点等待梯度（纯函数，可单测）。

    diff_ms = 距目标的服务器时间毫秒数，返回本轮应休眠的毫秒数。
    梯度与 diff 同单位（毫秒）——11-21 事故教训：毫秒判定配秒级休眠
    导致 sleep(300) 卡死整场（25s 被当成 25h）。
    """
    if diff_ms > 3_600_000:
        return 300_000
    if diff_ms > 600_000:
        return 60_000
    if diff_ms > 60_000:
        return 30_000
    if diff_ms > 2_000:
        return 500
    return 10


def warm_connections(n):
    """并发预热 n 条 TCP/TLS 连接，返回 (成功条数, 总耗时ms)。

    实测（容器内）：复用连接发一个请求约 7ms；现场新建一条约 60ms（DNS 15ms +
    urllib3 1.26 每条连接各自加载一遍系统 CA 28ms + TLS 握手），多个线程同时
    新建时这些 CPU 开销在 GIL 上排队，被放大到 130~200ms。只预热 1 条再 5 并发：
    [11, 13, 110, 127, 131]ms；预热 5 条再 5 并发：[10, 10, 11, 12, 14]ms。
    超时收紧到 1.5s+1.5s：最坏 3 秒就放手，不会把整点发射拖晚。
    """
    def _touch(_):
        try:
            session.get(WARM_URL, timeout=(1.5, 1.5), verify=True)
            return True
        except Exception:
            return False

    t0 = time.monotonic()
    if n <= 1:
        ok = 1 if _touch(0) else 0
    else:
        with ThreadPoolExecutor(max_workers=n) as ex:
            ok = sum(ex.map(_touch, range(n)))
    return ok, (time.monotonic() - t0) * 1000


def wait_until_target(target, offset_s, fire_lead_ms, warm_n=1):
    """按系统时钟卡点等待。

    - 距目标 5 秒时并发预热 warm_n 条连接（齐发每一发一条），整点全部免建连。
      必须临近整点才预热：服务器 keep-alive 空闲 15~20 秒就断，任务一启动
      （提前 25~35 秒）就预热的话到整点早已失效，连第 1 发都得现场建连
    - 剩余 fire_lead_ms 时直接返回：由调用方立刻发射
    返回 (是否等到, 实际提前量ms)。
    """
    warmed = False
    while True:
        now_ms = (time.time() + offset_s) * 1000
        diff_ms = target.timestamp() * 1000 - now_ms
        if diff_ms <= fire_lead_ms:
            return True, max(0, -diff_ms)   # 实际提前发射了多少
        if not warmed and diff_ms <= 5000:
            ok_n, cost_ms = warm_connections(warm_n)
            if ok_n:
                log_print(f"连接预热完成（{ok_n}/{warm_n} 条，{cost_ms:.0f}ms），整点齐发免建连")
            else:
                log_print(f"连接预热失败（{cost_ms:.0f}ms），整点将现场建连")
            warmed = True
        time.sleep(next_wait_ms(diff_ms) / 1000)


def _is_transient(msg):
    """瞬时失败（超时/网关 5xx）：值得立即补试一次"""
    m = msg.lower()
    return ("readtimeout" in m or "connecttimeout" in m or "sockettimeout" in m
            or "http 50" in m)


def exchange_with_retry():
    """单次抢票目标：超时/5xx 自动补试一次（1 秒后），业务失败（如被抢光）不重试。
    返回 (结果dict或None, 最终错误或None)。"""
    last_err = None
    for attempt in range(2):
        try:
            return exchange_once(LOGIN_NAME, USER_ID, SES_ID, EXCHANGE_ID), None
        except HzApiError as e:
            last_err = str(e)
            if attempt == 0 and _is_transient(last_err):
                log_print("瞬时失败（超时/网关过载），1 秒后补试...")
                time.sleep(1)
                continue
            return None, last_err
    return None, last_err


def fetch_award_records(award_type):
    """OL83 查询当前券种的卡券记录（第一页）。返回记录列表，接口失败返回 None。

    注意响应里的 num_2/num_4/num_6 恒为 "0"（抓包样本里有 6 元券记录时
    num_6 仍是 0），不能当"可用张数"用；可用的是 list 里的记录本身。
    """
    try:
        from hz_common import signed_post
        d = signed_post(
            "/unionApp/interf/front/OL/OL83",
            {
                "login_name": LOGIN_NAME, "user_id": USER_ID, "ses_id": SES_ID,
                "use_state": "1", "award_type": award_type,
                "page_size": 20, "page_num": 1,
            },
        )
        if d.get("result") != "0":
            return None
        return d.get("list") or []
    except Exception:
        return None


def report_result(target, shots):
    """抢后确认 + 本场结果汇总：以卡券记录为准，而不是以响应文案为准。

    高峰期（尤其 07:00）一发响应要 12~40 秒，超过 20 秒读超时的发在本地记成
    「超时」，但服务端照样处理完了——同账户稍后的场次回「每天最多兑换1次」
    就是实证。所以打完直接查卡券记录，看本场有没有新入账的券。
    """
    award_type = str(int(EXCHANGE_ID) - 8)   # 9→1(2元) 10→2(4元) 11→3(6元)
    msgs = [s[3] for s in shots]
    won_msg = any("兑换成功" in m for m in msgs)
    capped = any("每天最多兑换" in m for m in msgs)
    lack = any(("积分不足" in m or "积分不够" in m) for m in msgs)
    # 结果未定的发（超时 / 仍在服务端处理中）：服务端可能还在排队，多查两次
    pending = not won_msg and any(
        _is_transient(m) or "正在兑换中" in m or "请勿重复提交" in m for m in msgs)
    since = (target - timedelta(minutes=3)) if target else datetime.now() - timedelta(minutes=15)
    day_start = datetime.combine(since.date(), datetime.min.time())

    run_hits, day_hits, queried = [], [], False
    for _ in range(3 if pending else 1):
        records = fetch_award_records(award_type)
        if records is not None:
            queried = True
            run_hits = find_award_since(records, since)
            day_hits = find_award_since(records, day_start)
            if run_hits or not pending:
                break
        time.sleep(6)

    if not queried:
        log_print("【本场结果】未能确认：卡券记录查询失败，请以 App 内「我的优惠券」为准")
    elif run_hits:
        first = run_hits[0]
        default_name = f"绿色出行{AWARD_NAME.get(EXCHANGE_ID, '')}抵扣券"
        log_print(f"【本场结果】✔ 已获得 {first.get('exchange_name') or default_name}"
                  f" ×{len(run_hits)}（{first.get('create_time')} 入账）")
    elif won_msg:
        log_print("【本场结果】✔ 响应为兑换成功（卡券记录暂未同步，以 App 内「我的优惠券」为准）")
    elif day_hits:
        log_print(f"【本场结果】○ 本场未获得；今日已兑换过（{day_hits[0].get('create_time')} 入账）")
    else:
        reason = "积分不足" if lack else ("今日兑换次数已用完" if capped else "券被抢光")
        log_print(f"【本场结果】✘ 未获得券（{reason}）")


def should_follow(text):
    """跟随判定（纯函数，可单测）：响应是否值得继续重发。

    跟随（仍在游戏中）：活动还未开始 / 请勿重复提交（另一发在处理中，
    去重窗口会清）/ 正在兑换中（已进兑换排队，结果未定）。
    终止（确定性结果）：兑换成功 / 被抢光 / 积分不足 / 每日限额 / 请先登录。
    """
    t = (text or "")
    return any(k in t for k in ("还未开始", "未开始", "尚未开始", "请勿重复提交", "正在兑换中"))


def is_not_started(text):
    """兼容保留：仅判断「活动还未开始」类"""
    t = (text or "").lower()
    return "还未开始" in t or "未开始" in t


def should_follow_after(text, elapsed_s):
    """带时刻的跟随判定（纯函数，可单测）：该响应在 T0 后 elapsed_s 秒还值不值得重发。

    - 「活动还未开始」：响应快、服务器空闲，说明放券晚于整点，任何时刻都跟随，
      咬住放券瞬间（11-30 早场放券晚 16 秒，靠第 16 次跟随命中）
    - 「请勿重复提交 / 正在兑换中」：另一发在服务端处理中，只有游戏刚开始
      （T0 后 DUP_FOLLOW_WINDOW_S 内）重发才有意义。高峰期这类响应本身
      16~20 秒才回来，券早已抢光，三周日志里这种重发 0 次命中
    - 其余（兑换成功 / 被抢光 / 本轮已抢完 / 积分不足 / 每日限额 / 失效）：终态
    """
    if not should_follow(text):
        return False
    if is_not_started(text):
        return True
    return elapsed_s < DUP_FOLLOW_WINDOW_S


def job(target, offset_s):
    """错峰齐发：RUN_COUNT 发按 40ms 阶梯错开射出（各发独立跟随）。

    实战结论：齐发可命中 2 发；串行等上一发完成（高峰 3~30s 排队）
    再发射，后续发全部落在窗口外基本无希望。
    错峰而非同毫秒齐射：完全同时的请求会挤进同一个处理槽触发
    「请勿重复提交」去重，错开几十毫秒让每发各占独立处理位，
    总展开 ~80ms 仍稳落在整点突发窗口内。
    跟随模式：收到「活动还未开始」按阶梯间隔重发，咬住延迟放券时刻
    （17:00 场实测放券晚于整点 2 秒+），上限 T0+60s。
    target=None（now 立即模式）时不做相对目标计时与跟随，只记录发射序与耗时。"""
    shots = []   # [(序, 相对目标ms, 耗时ms, 结果文本)]
    target_ms = target.timestamp() * 1000 if target else None
    lock = __import__("threading").Lock()
    seq = itertools.count(start=1)
    stagger_s = 0.04   # 每发错峰 40ms

    def run_worker():
        n = next(seq)
        time.sleep((n - 1) * stagger_s)   # 错峰阶梯
        attempt = 0
        while True:
            send_local = time.time() * 1000
            rel_ms = ((send_local + offset_s * 1000) - target_ms) if target_ms else 0
            data, err = exchange_with_retry()
            cost_ms = time.time() * 1000 - send_local
            msg = (data.get("msg") or "无响应") if err is None else f"失败: {err}"
            attempt += 1
            with lock:
                shots.append((n, rel_ms, cost_ms, msg))
                rel_txt = f"发送于目标{rel_ms:+.0f}ms " if target_ms else ""
                extra = f"（第{attempt}次尝试）" if attempt > 1 else ""
                log_print(f"[{n}/{RUN_COUNT}] {rel_txt}耗时{cost_ms:.0f}ms → {msg}{extra}")
            if not target_ms:
                return
            elapsed_s = ((time.time() * 1000 + offset_s * 1000) - target_ms) / 1000
            # 终止：确定性结果 / 过 T0+60s / 另一发处理中且已过开局窗口
            if not should_follow_after(msg, elapsed_s) or elapsed_s > 60:
                if should_follow(msg) and elapsed_s <= 60:
                    log_print(f"[{n}/{RUN_COUNT}] 另一发仍在服务端处理中，已过 "
                              f"T0+{elapsed_s:.1f}s，重发无意义——本发停止")
                return
            # 跟随重发阶梯：放券后 2 秒内高概率区间 250ms 快跟随，之后 500ms；
            # 各发相位错开 (n-1)*167ms，避免三发周期性同时重发撞「请勿重复提交」去重
            gap = 0.25 if elapsed_s < 2 else 0.5
            gap += (n - 1) * 0.167
            why = "活动未开始" if is_not_started(msg) else "另一发处理中"
            log_print(f"{why}，{gap * 1000:.0f}ms 后跟随重试...")
            time.sleep(gap)

    def worker():
        try:
            run_worker()
        except Exception as e:   # 单发意外异常不能带走整场的统计与结果确认
            with lock:
                log_print(f"本发异常: {e.__class__.__name__}: {e}")

    log_print(f"开抢：{RUN_COUNT} 发齐发（含跟随）")
    with ThreadPoolExecutor(max_workers=RUN_COUNT) as ex:
        futures = [ex.submit(worker) for _ in range(RUN_COUNT)]
        for f in futures:
            f.result()

    log_print("—— 本场统计（按发射序） ——")
    for (n, rel, cost, msg) in sorted(shots):
        rel_txt = f" 目标{rel:+.0f}ms" if target_ms else ""
        log_print(f"第{n}发:{rel_txt} 耗时{cost:.0f}ms → {msg}")
    report_result(target, shots)
    log_print("抢票任务完成")


def parse_integral(value):
    """U005 的 remain_integral 转整数（纯函数，可单测）；缺失/非数字返回 None。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _remain_desc(delta_ms):
    return (f"{delta_ms // 3600000}h{(delta_ms % 3600000) // 60000:02d}m"
            if delta_ms >= 3600000 else f"{delta_ms / 1000:.0f}s")


def late_message(slot, late_ms):
    """档位已过的退出说明：点明「任务启动晚了」及其常见原因（纯函数，可单测）。"""
    return (
        f"本场档位 {slot} 已过 {late_ms / 1000:.0f} 秒，抢不到——跳过。\n"
        "任务启动晚于档位。定时本身早于档位却晚启动，多半是被青龙排队了：面板同时"
        "运行的任务数有上限（默认 4 个），超出的任务要等前面的任务整个跑完才启动。"
        "可调大面板的任务并发数，或减少同一档位同时触发的任务数。"
    )


def far_message(target, delta_ms, max_wait_s):
    return (
        f"距下一档位 {target} 还有 {_remain_desc(delta_ms)}，不在可执行窗口"
        f"（档位前 ≤{max_wait_s}s）——跳过，不挂长等待。\n"
        f"手动提前触发请在该档位前 {max_wait_s}s 内运行；需要立即发射请用 now 参数"
    )


def main():
    global LOGIN_NAME, USER_ID, SES_ID

    login_name, acc = None, os.environ.get("HANGGONG_ACC", "")
    if acc:
        login_name = os.environ.get(f"HANGGONG_USER_ID_{acc}", "")
    login_name = login_name or os.environ.get("HANGGONG_USER_ID") or os.environ.get("HANGGONG_USER_ID_kong") or ""
    if not login_name:
        raise SystemExit("缺少账户标识：请配置 HANGGONG_ACC + HANGGONG_USER_ID_{ACC} 或 HANGGONG_USER_ID")
    LOGIN_NAME = login_name
    USER_ID = login_name

    # 券种：账户级覆盖（HANGGONG_EXCHANGE_ID_{ACC}）> 全局 env > 默认 6 元
    global EXCHANGE_ID
    EXCHANGE_ID = (os.environ.get(f"HANGGONG_EXCHANGE_ID_{acc}")
                   or os.environ.get("HANGGONG_EXCHANGE_ID")
                   or "11")
    if EXCHANGE_ID not in ("9", "10", "11"):
        raise SystemExit(f"券种 ID 非法: {EXCHANGE_ID}（仅 9=2元 10=4元 11=6元）")
    log_print(f"本账户券种: {EXCHANGE_ID}（{AWARD_NAME[EXCHANGE_ID]}）")

    now_mode = "now" in sys.argv[1:]
    max_wait_s = int(os.environ.get("HANGGONG_MAX_WAIT_S", "60"))
    # 窗口判定前置：一启动就已过点 / 离档位还远，直接退出，不白打凭据与校验请求
    if not now_mode:
        state, slot, ms = judge_window(datetime.now(), max_wait_s * 1000)
        if state == "late":
            raise SystemExit(late_message(slot, ms))
        if state == "far":
            raise SystemExit(far_message(slot, ms, max_wait_s))

    ses_id, source, ua = resolve_ses_id(login_name, SES_FALLBACK, acc)
    SES_ID = ses_id

    # 采用账户上报的真实设备 UA（与登录设备一致），替代脚本内置 UA 池
    if ua:
        session.headers.update({"User-Agent": ua})
        log_print("已采用账户上报的真实设备 UA")

    log_print("校验会话...")
    info = None
    val_err = None
    for attempt in range(3):   # 峰值期上游偶发超时/5xx：校验重试而非直接放弃整场
        try:
            info = query_user_info(LOGIN_NAME, SES_ID)
            val_err = None
            break
        except HzApiError as e:
            val_err = str(e)
            if attempt < 2 and _is_transient(val_err):
                log_print(f"校验瞬时失败（{val_err}），1 秒后重试（{attempt + 1}/3）...")
                time.sleep(1)
                continue
            break
    if info is None:
        raise SystemExit(
            f"会话校验失败: {val_err}\n"
            "请在安卓 App 或网页版重新登录该手机号，凭据会自动同步"
        )
    if info.get("result") != "0":
        raise SystemExit("会话已失效，请在安卓 App 或网页版重新登录该手机号")
    log_print(f"会话有效（来源: {source}），用户: {info.get('name') or '未知'}")

    # 积分预检：会话校验的 U005 顺带返回当前积分，不额外发请求。
    # 6 元券要 6 分，而签到每天只进 4~8 分——低积分账户隔三差五「积分不足」
    # 白打一场（12-06、12-09 曹理德）。买不起就提前改抢买得起的最高档
    balance = parse_integral(info.get("remain_integral"))
    if balance is not None:
        need = AWARD_COST[EXCHANGE_ID]
        log_print(f"当前积分: {balance}（{AWARD_NAME[EXCHANGE_ID]}券需 {need} 分）")
        tier = EXCHANGE_ID if NO_FALLBACK else pick_affordable_tier(EXCHANGE_ID, balance)
        if tier != EXCHANGE_ID:
            log_print(f"积分不够兑 {AWARD_NAME[EXCHANGE_ID]}券 → 自动降档改抢 "
                      f"{AWARD_NAME[tier]}券（需 {AWARD_COST[tier]} 分）")
            EXCHANGE_ID = tier
        elif balance < need:
            why = ("已设置 HANGGONG_NO_FALLBACK，不降档" if NO_FALLBACK
                   else f"连 {AWARD_NAME['9']}券都不够")
            log_print(f"⚠️ 积分 {balance} 不够兑 {AWARD_NAME[EXCHANGE_ID]}券（需 {need} 分），"
                      f"且{why}——本场大概率「积分不足」")

    # now 立即模式：跳过档位等待直接发射（手动补抢/链路验证）
    if now_mode:
        log_print("【立即模式】跳过档位等待，直接发射")
        job(None, 0.0)
        return

    # 窗口复判：凭据拉取 + 会话校验可能耗时数秒，把本来在窗口内的启动拖过了点
    # - 档位前 ≤ MAX_WAIT_S（定时任务提前 20~35s 启动的等待量）→ 等待并执行
    # - 刚过点 ≤3s → 宽限内立即开抢；过点更多一律跳过（放券数秒内即空）
    state, target, delta_ms = judge_window(datetime.now(), max_wait_s * 1000)
    if state == "late":
        raise SystemExit(late_message(target, delta_ms))
    if state == "far":
        raise SystemExit(far_message(target, delta_ms, max_wait_s))

    # 次数按档位区分：早场 07:00 竞争最激烈（峰值响应 13~41s）默认 5 次，
    # 其他档位 3 次；显式配置 HANGGONG_COUNT 时以 env 为准
    global RUN_COUNT
    if RUN_COUNT_ENV:
        RUN_COUNT = max(1, min(int(RUN_COUNT_ENV), 20))
    elif target.hour == 7:
        RUN_COUNT = 5
    else:
        RUN_COUNT = 3

    # 时间策略（2026-12-03 定稿）：**兑换第一优先，校准彻底移除**
    #
    # ECS 系统时钟由阿里云内网 NTP 同步（实测偏差 <1ms），与杭工服务器同城机房。
    # 此前的 Date 头校准（秒级截断采样噪声 ±0.5s）和跳变扫描（拥堵时
    # 2.6+4+重扫最长 10s+）不但没有提升精度，反而：
    #   - 串行阻塞启动流程，峰值时吃掉 25s 预算越过档位 → 整场跳过
    #   - 偏移样本噪声导致发射偏早/偏晚 0.5~1s
    # 结论：offset 恒为 0，直接信任系统时钟发射
    offset_s = 0.0

    if delta_ms < 0:
        log_print(f"已过整点 {-delta_ms:.0f}ms，宽限内立即开抢")
    lead = FIRE_LEAD_MS   # 80ms
    log_print(f"发射提前量 {lead:.0f}ms（系统时钟直发，无校准）")
    # 齐发每一发都要有一条预热好的连接，否则第 2 发起全在现场建连、晚发 130ms+
    ok, actual_lead = wait_until_target(target, offset_s, lead, warm_n=RUN_COUNT)
    if not ok:
        return
    log_print(f"开抢（实际提前 {actual_lead:.0f}ms 发射）")
    job(target, offset_s)


if __name__ == "__main__":
    main()
