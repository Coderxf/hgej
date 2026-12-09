# Server_Scripts - 服务器脚本（签到 / 抢票）

部署在阿里云服务器青龙面板上的定时任务：

| 脚本 | 功能 |
|---|---|
| `daily_task.py` | 每日签到：前置积分 → 登录 → 签到×3 → 评论 → 积分对比 |
| `grab_ticket.py` | 定时抢票：卡 7:00 / 11:30 / 17:00 档位错峰齐发兑换 |
| `query_accounts.py` | 管理员查看全部账户 / 设备 / 会话（`VERIFY=1` 逐个校验） |
| `test_grab_ticket.py` | 单元测试（零外部依赖，0.05s 跑完） |

共用 `hz_common.py`（加解密 / 签名 / 凭据中心 / IPv4 优先解析）。

## 凭据动态化

```bash
export HANGGONG_CRED_API="https://hgej.777713.xyz"
```

脚本启动时按 `HANGGONG_USER_ID_{ACC}`（唯一键）到凭据中心拉取该账户的最新
ses_id 和**真实设备 UA**（安卓 App / 网页版登录时自动上报）。ses_id 过期后
任意一端重登即可，无需改服务器配置。

不配 `HANGGONG_CRED_API` 时回退读 `HANGGONG_SES_ID_{ACC}`（传统方式，需手工维护）。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `HANGGONG_ACC` | — | 账户后缀（如 `fff`/`kong`），脚本读 `HANGGONG_USER_ID_{ACC}` |
| `HANGGONG_EXCHANGE_ID_{ACC}` | 11 | 账户级券种：9=2元 10=4元 11=6元（如孔 `=10`） |
| `HANGGONG_COUNT` | 早场 5 / 其他 3 | 每场发数，1~20 |
| `HANGGONG_NO_FALLBACK` | 关 | 置 `1` 关闭「积分不够自动降档」 |
| `HANGGONG_DUP_FOLLOW_S` | 3 | 「请勿重复提交/正在兑换中」只在 T0 后该秒数内跟随重发 |
| `HANGGONG_MAX_WAIT_S` | 60 | 档位前最长等待秒数，超过即跳过（不挂长等待） |
| `HANGGONG_FIRE_LEAD_MS` | 80 | 首发发射提前量 |
| `HANGGONG_V` | 3.1.7 | App 版本号 |

## 抢票流程（一场）

1. **窗口判定**：只在档位前 ≤60s 到档位后 3s 内执行；已过点或离档位还远直接
   退出并说明原因，不发任何请求
2. **凭据 + 会话校验**：顺带拿到当前积分
3. **积分预检**：1 积分 = 1 元，6 元券要 6 分。买不起就提前降档改抢买得起的
   最高档（4 元 → 2 元），不浪费一场
4. **距档位 5 秒**：并发预热 N 条连接（N = 发数）。现场新建一条连接约 60ms，
   多线程同时新建 130~200ms，只预热 1 条时第 2 发起全部严重晚发
5. **发射**：T0−80ms 起，每 40ms 一发；收到「活动还未开始」按阶梯间隔重发，
   咬住晚于整点的放券时刻，上限 T0+60s
6. **抢后确认**：直接查卡券记录判定本场是否真的拿到券。高峰期一发响应要
   12~40 秒，超过 20 秒读超时的那一发在服务端可能已经成功——以记录为准，
   不以响应文案为准

日志结尾固定一行结论：

```
【本场结果】✔ 已获得 绿色出行6元抵扣券 ×1（2026-12-10 07:00:13 入账）
【本场结果】○ 本场未获得；今日已兑换过（2026-12-10 07:00:13 入账）
【本场结果】✘ 未获得券（券被抢光 / 积分不足 / 今日兑换次数已用完）
```

## 定时任务注意事项

- **提前 20~35 秒启动**，别只提前 2~3 秒：凭据拉取 + 会话校验高峰时能吃掉
  10 秒，太贴近档位会被拖过点
- **青龙面板同时运行的任务数有上限（默认 4 个）**。同一档位触发超过 4 个任务
  时，多出的要等前面的任务整个跑完（40 秒以上）才启动，必然过点。要么在面板
  调大任务并发数，要么减少同一档位同时触发的任务数。日志出现「本场档位 … 已过
  N 秒」且定时本身早于档位，就是这个原因
- 实名用户每天最多兑换 1 次；认证会员 2 次
- 抵扣券按面额从高到低核销，乘车金额低于面额的部分作废，券种按需配置

## 部署与测试

```bash
# 本地：上传
scp Server_Scripts/hz_common.py Server_Scripts/daily_task.py \
    Server_Scripts/grab_ticket.py aliyun:/root/qinglong/data/scripts/

# 服务器：清理旧字节码后在容器内跑单元测试
ssh aliyun 'rm -rf /root/qinglong/data/scripts/__pycache__ && \
  docker exec -w /ql/data/scripts qinglong_web_1 python3 -m unittest test_grab_ticket'

# 手动补抢（立即发射，跳过档位等待）
docker exec -w /ql/data/scripts qinglong_web_1 task hgejfff.py now
```

单元测试须在 `Server_Scripts` 目录下运行（`python -m unittest test_grab_ticket`），
在仓库根目录会报 `ModuleNotFoundError` 的假失败。
