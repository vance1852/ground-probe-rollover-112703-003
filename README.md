# 低功耗积水探头的分批换版与有效值守台

这是一个 Python 3.11 标准库本地项目，面向探头真实的睡眠、6 秒接收窗、延迟到达、断链缓存、短码碰撞和配置生效读回。它同时提供：

- 证据账本：按 `reported` 生效界限、段号、`sample_id`、完整 `rev` 和短码解释遥测；
- 值班口径：片区最长无有效观测时间、等效探头、覆盖时间线段和采样空缺；
- 告警保管：旧版 continuous 与新版 consecutive 分别判定，换版间隙不默认解除旧告警；
- 换版审批：按片区/设备、配置和接收窗生成条件批准，暂缓设备明确等待哪台设备的哪项证据；
- 模拟探头：可完成配置下发、部分 staged、ACK 丢失、`reported` 读回、换版后遥测、断链缓存和重新入网先冲旧缓存；
- 本地 JSON HTTP API 与无依赖网页值班台。

## 快速开始

```bash
python3 desk.py                 # 输出回放末端的中文值班报告
python3 desk.py --at 250        # 查看某个场站秒的历史状态
python3 desk.py --json          # 完整可查询 JSON 快照
python3 demo.py                 # 进程内演示条件批准、窗口下发和遥测回收
python3 -m unittest discover -s tests -v
```

启动值班台：

```bash
python3 desk.py --listen 8765
# 或继续使用原入口；旧 /devices、/events 和 transport-only POST /commands 契约保留
python3 bench.py --listen 8765
```

浏览器打开 <http://127.0.0.1:8765/>。常用接口：

```bash
curl 'http://127.0.0.1:8765/api/snapshot?at=362'
curl 'http://127.0.0.1:8765/api/alerts?at=362'
curl 'http://127.0.0.1:8765/api/gaps?area=west&open=1&at=362'
curl 'http://127.0.0.1:8765/api/coverage?area=west&at=362'
curl 'http://127.0.0.1:8765/api/issues?at=362'
```

状态默认保存在进程内；需要跨重启续办时加 `--state state.json`。

也可以把本项目作为独立接入程序连接原始回放台（另一个终端先运行 `python3 bench.py --listen 8765`）：

```bash
python3 desk.py --upstream http://127.0.0.1:8765 --at 362
python3 desk.py --listen 8800 --upstream http://127.0.0.1:8765 --poll
```

上游 `POST /commands` 仍是 transport-only；是否真正生效只由后续 `staged`/`reported`/样本证据判定。需要可交互的模拟探头时，使用本工作台自己的 `/api/migrations` 与 `/api/sim/*`。

## 下次换版怎么办

在网页左侧表单操作，或调用：

```bash
curl -X POST http://127.0.0.1:8765/api/migrations \
  -H 'Content-Type: application/json' \
  -d '{
    "at": 250,
    "area": "west",
    "profile": "water-50",
    "order": "R8",
    "auto_stagger": false,
    "windows": {"P1": 400, "P2": 410}
  }'
```

返回的 `decision` 可能是：

- `approved`：本批窗口和覆盖闸门均可执行；
- `conditionally_approved`：首台可下发，后续设备暂缓，`gate`/`waiting_for` 说明在等的证据；
- `held`：片区已经超过 `max_gap`，必须先取得新有效观测或完成人工巡看；
- `rejected`：例如把不属于 `west` 等效清单的 P3 当作 west 的完整替代。

推进内置模拟探头：

```bash
curl -X POST http://127.0.0.1:8765/api/sim/advance \
  -H 'Content-Type: application/json' \
  -d '{"to": 406}'

curl -X POST http://127.0.0.1:8765/api/migrations/R8/release \
  -H 'Content-Type: application/json' -d '{"at": 406}'

curl -X POST http://127.0.0.1:8765/api/sim/advance \
  -H 'Content-Type: application/json' \
  -d '{"to": 416}'
```

若建单时设置 `"auto_stagger": true`（默认），收到首台的 `reported` 加换版后有效采样后，闸门会自动释放下一台。若片区已经超过 `max_gap`，系统不会把远程换版当成覆盖恢复；可先记录人工巡看完成，再在 release 请求中附巡逻依据：

```bash
curl -X POST http://127.0.0.1:8765/api/patrols \
  -H 'Content-Type: application/json' \
  -d '{"area":"west","at":370,"result":"normal","valid_for_s":1000}'

# 或在 release body 中直接带 "patrol": {"area":"west","valid_for_s":1000}
```

空间不等效、未知配置等策划域负例在 HTTP 层返回 `200` 且 `"decision":"rejected"`，便于值班台直接展示；Python 函数 `plan_migration` 则抛出 `OperationError`。

模拟弱网/丢回复：

```bash
curl -X POST http://127.0.0.1:8765/api/sim/behavior \
  -H 'Content-Type: application/json' \
  -d '{"device":"P4","ack_lost":true}'

curl -X POST http://127.0.0.1:8765/api/sim/link \
  -H 'Content-Type: application/json' \
  -d '{"device":"P2","up":false,"at":370}'
```

断链期间采样进入设备缓冲区；调用 `/api/sim/link` 恢复或 `/api/sim/rejoin` 重新入网时，会先把旧缓冲样本以 `arrived` 时间冲回证据账本。

## 解释规则

1. `reported` 是只读确定生效界限，按 `(segment, after_sample)` 解释：同段 `sample_id <= after_sample` 属于旧界限，`> after_sample` 属于新 `rev`。
2. 新机型样本中的完整 `rev` 在设备声明时可依赖；旧机型只有 `segment + code`。`code` 碰撞（本场景 water-40/water-50 都是 7）必须由唯一生效界限消除歧义。
3. `staged.fields` 只证明缓存了哪些字段，不证明完整配置已生效。缺少阈值、采样周期、模式或模式参数时，换版状态只能是 partial/awaiting。
4. 迟到样本使用 `at` 作为物理采样时间、`arrived` 作为值班台知道证据的时间。历史 `?at=T` 会同时执行证据可见性回放；后续 `reported` 可以按界限追溯解释旧样本。
5. 只有 `interpretation.status == "confirmed"` 且口径在政策表中存在的观测，才计入值班覆盖和告警累计。冲突/歧义会进入 `/api/issues`；候选口径仍保留，因此“在所有可能口径下都超阈/都未超阈”的旧判断仍可服务。
6. continuous 要求同口径、采样序号连续、时间间隔不超过 `sample_s`，且持续超阈达到 `duration_s`；consecutive 只累计同口径、同段且采样序号相邻的已确认超阈观测。
7. 片区覆盖以 `policy.areas.<area>.equivalents` 为准，并同时满足空间等效和观测年龄 `<= max_gap`。P3 属于 `west-edge`，不属于 `west` 的两台等效探头，因此“P3 在线”不能结束 west 的暂缓或巡看状态。
8. 既有 `A-18` 不会因为提出 R7、出现 staged、配置口径变化或时间流逝而自动解除。只有出现新口径下可证实的告警 episode，或最新已证实观测足以支持解除/更新，才给出对应的 `update_supported` / `clearance_supported`；否则保持 `active_retained`。

## 随库场景的当前结论（362s）

- `east`：P4 有 362s 的已证实 water-50 观测，`max_gap=130`，保护至 492s。
- `west`：P1 最新有效观测在 215s，P2 在 108s；到 315s 后超过 100s 承诺。362s 必须安排人工巡看。
- `west-edge`：同样在 335s 后超过 120s 承诺；P3 最新观测停在 90s。
- R7：P1、P4 已有匹配 order 的 `reported` 和换版后样本；P2 没有 R7 的 staged/report，仍在等窗口投递与生效读回。
- A-18：P1 已证实切到 water-50，但旧 continuous 与新 consecutive 语义不同，且跨界限采样序号缺少 8；最新 49mm 仍高于旧阈值 40mm，故原告警保留。

## 代码结构

- `watchdesk/kernel.py`：无 IO 证据解释、覆盖/空缺/告警/换版证据引擎；
- `watchdesk/operations.py`：命令、条件批准、闸门和告警处置；
- `watchdesk/simulator.py`：确定性模拟探头；
- `watchdesk/server.py`：JSON HTTP API 与静态值班台服务；
- `web/index.html`：单页值班台；
- `desk.py` / `demo.py`：CLI 与端到端演示；
- `bench.py`：保留原回放台函数和测试契约，`--listen` 现在启动完整工作台。
