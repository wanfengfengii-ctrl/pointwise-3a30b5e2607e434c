# 候签片返听试录

编务台上的候签片是一份样本已确定、从未签发的试听，以编务台的 `audition_id` 为准。每份试听只登记一单，撤成或不合格后也不能另开同试听的新单。`station_id` 指录音台用原 `/stations` 取得的台位号。两端的正整数号只在各自库内识别。

## 编务台办理

| 请求 | JSON 字段或查询参数 | 办理结果 |
| --- | --- | --- |
| `POST /film-trials` | `request_id, audition_id, station_id` | 登记单号和阶段，登记本身不交单 |
| `POST /film-trials/offer` | `request_id, trial_id` | 交单给指定录音台，确认该台已领妥后返回 200 |
| `POST /film-trials/cancel` | `request_id, trial_id` | 确认可撤时返回 200，撤成后该单不得实送或签片 |
| `GET /film-trials?trial_id=N` | 查询参数 `trial_id` | 当前阶段和编务已核实的依据及首执，查询不续办 |

上述成功响应包含 `trial_id, audition_id, station_id, phase, cutoff, evidence, receipt`。阶段用 `registered`（已登记）、`pending`（交单或撤办尚未核定）、`ready`（已领妥）、`cancelled`（撤成）、`failed`（已核定顶格）或 `issued`（已首签）。`cutoff` 对全服务统一取 `offer`（签出不可撤的领单）或 `playout`（录音台首次实送）。登记后可以在截止前申请撤办。在 `playout` 口径下，已领妥而未实送的单仍可撤办，未获录音台核定时返回 202。成功撤办意味着该单过去及今后均不会产生有效实送。

`evidence` 在整段封条未核实前为空，核实后至少包含 `trial_id, audition_id, station_id, run_id, seal_id, start, stop, actual, meter`。`receipt` 在首签前为空，首签后为原成片首执。原 `POST /films` 受理当前试听的签片请求，可核回试录；证据欠缺返回 202，已撤或具名整段封条存在 `-10` 或 `10` 表头值返回 409。这些返回均无新成片或首执。顶格的不合格结论可查。合格时仍交付原候签片，`POST /films` 的成功响应和原 `GET /films?film_id=N` 在原 `film`、`receipt` 上附 `evidence`。同一登记试听成功首签后，其他签片请求号返回 409。首签与查回均保留原试听的出处。

## 录音台办理

领妥后，`POST /trial-runs` 接收 `request_id, trial_id`，用候签试听的整段样本、原半开区间和零生效偏移实送，回执包含 `trial_id, audition_id, run, readback`。其中 `run` 至少包含 `id, station_id, start, stop`，`readback` 包含 `run_id, start, stop, samples`。已领妥的单在编务台停机时也能实送。每单只产生一个任次，已知撤成或已用单上的新实送返回 409，录音台未见过的单号返回 404。

沿用原 `/meter-simulations`、`/takes` 与 `/seals`。具名试录的 `POST /takes` 所申报的试录范围必须覆盖候签片的整个原区间，范围不符返回 409，原任次仍可用来开全段试录。首次交样和 `PATCH /takes` 可以分段，原规则决定何时封条齐备。具名封条以原 `provenance` 的 `station_id`、`run_id` 和新增的 `trial_id`、`audition_id` 标明实际来源。普通封条可照常形成，即使范围、实送和表头都与具名试录一致，也不能用来准印。旧封条及旧成片的 JSON 契约仍沿用 README.md。

新请求沿用 README.md 的 JSON 对象及正整数身份格式。结构错误返回 400，未知引用返回 404，冲突或已知失格返回 409，尚待核实时返回 202。受理后可凭同号同参续办。已成功的请求在失答或重开后同号同参返回原成功响应，成功号改参返回 409。后来查单所得的阶段可以比原操作响应更新。已首签成片的复领无需再次联络录音台。

## 本地请求示例

在编务台于 `[5,6)` 以底声 `[0]` 和表头 `[1]` 封出原试录，换底 `[3]` 得候签试听 `[4]`。用录音台的台位号登记。此时用 `POST /films` 请求签片，得到 202。在录音台以普通底声 `[4]`、人声 `[3]` 试录，实送为 `[4]`、表头为 `[7]`，封出普通封条后签片仍为 202。领单后停掉编务台，按单实送，以同样的人声试录并封条。恢复编务后，用原签片请求取得 `[4]`、具名证据和一份首执。另一次使用新试听的试录中，以人声 `[6]` 得 `[10]`，核回后签片应返回 409，交班册没有该片的首执。

在尚未领单时撤办，随后交单不能使试录重新可办。另用一张单，让录音台领妥但丢掉确认。实送尚未发生时，按公布的截止口径核对该单是否仍可撤。若实送先成立且丢掉成功响应，重开录音台后重投原请求仍取得同一任次，撤办不能成功。录到半段时可查欠据，补齐后用同一任次封录。签片后重开编务台并停掉录音台，按成片号仍可读回相同成片、证据和首执。

## 运行夹具

`python3 -B trial_lab.py serve --port 8765` 启动两个独立的原服务实例，打印 `desk` 与 `recorder` 两个地址。子进程沿用 `release.closeout serve`，可从 `WORKSHOP_TRIAL_ROLE` 识别本端，从 `WORKSHOP_TRIAL_PEER` 取得另一端 HTTP 地址。两端的状态各自存入启动参数指定的库。可在测试中使用 `Lab.stop` 和 `Lab.start` 使一端独立停机和重开。`Lab.drop_response` 丢弃其后匹配指定路径的首次成功 POST 响应，请求本身仍到达服务。环回代理的 `/lab-ready` 只供启动检查。

`.pointwise-runtime.json` 登记本服务的 `start`、`readiness_path`、`verify` 和 `demo` 命令，`setup` 当前为空。夹具当前演练及断言两端各自的普通业务。交付时让 `verify` 也核对具名试录的签片、顶格以及断联撤办边界，让 `demo` 展示真实请求所得的试录与签片依据。保留完整原回归，原工作日演示仍可用 `python3 -B -m release.closeout demo` 单独运行。
