# 变更流投影交接台

面向账务投影维护员和消费方交接负责人。订单、行项目和账户归属在一个源事务里改变。消费者从事务出箱读取原子版本，维护不同语义的地区币种聚合。切换订阅前独立核对来源和投影，不完整事务、旧世代证明及消费水位回退都有可复现的拒绝路径。

## 运行

Python 3.11+ 标准库和 SQLite，直接在项目根目录执行。

```sh
python -B -m outboxdesk --db bills.sqlite demo
python -B -m outboxdesk --db bills.sqlite audit
python -B -m unittest discover -s tests -v
```

A/B/C/D 四地区 USD 的受众披露验收批次可在**空库**独立运行并审计重放：

```sh
python -B -m outboxdesk --db disclosure.sqlite run fixtures/disclosure_acceptance.json
python -B -m outboxdesk --db disclosure.sqlite audit
```

批次包含第一份 `A+B`、`B+C` 公共报告、被阻断的 `A+C` 申请、两个独立明细授权后的真实 `A+C` 产物、更正 A 并重 build proof 后的跨切点引用判定，以及退回/重发拒绝；其中 6 条命令为预期业务拒绝，`audit` 对全部收据做确定性重放与逐表对比。

| 命令组 | 操作与可观察决定 | 持久对象 |
| --- | --- | --- |
| `outbox` | `open` / `begin` / `fragment` 接受源证，`commit` / `abort` 决定事务可见性，`reverse-tip` 追加补偿事务 | 源头、捕获、分片、源映像、提交链 |
| `projection` | `open` / `advance` 消费有身份的提交版本，`seal` / `fork` / `rewind` 封存、分叉或退回消费者映像 | 分支、封存快照、分叉和退回历史 |
| `handoff` | `verify` 独立复核，`subscribe` / `deliver` 绑定实际订阅及水位，`grant` / `switch` 交接读取权 | 核验、订阅、授权、切换、交付记录 |
| `disclosure` | `audience` 开立受众，`grant` 按受众+精确切点批准地区明细（`business_reviewer` / `data_owner` 独立授权），`analyze`  cumulative 线性推断预检，`publish` 发布可公开切片，`read` / `verify` 按原稿回读并对照 proof 重算 | 受众、地区明细授权、发布产物、已发精确切片事实 |

可在同一空库逐段运行 `run fixtures/outbox.json`、`run fixtures/projection.json` 和 `run fixtures/handoff.json`。`<组> inspect` 查看当前业务状态。单命令 `<组> <操作> --id <收据> --input <JSON 文件>` 接受 fixture 对应的 `args`。`run` 接受结构为 `{"id":"…","op":"组.操作","args":{…}}` 的命令数组。失败命令保留收据，已回滚业务写入。条件改变后要用新的收据 ID 重新尝试。`audit` 在全新的数据库重放命令、验证收据哈希并逐表对比。

## 账务含义与交接规则

- 源事务可以乱序收到带序号的分片，但只有基版本匹配、片数完整、逐条 before-image 匹配、最终三表引用闭合时才提交。每次提交都有源、事务 ID、父哈希、版本号及变化清单。补偿只接受指向当前头部的完整身份，按相反顺序写另一个原子事务。
- `gross-v1` 汇总未作废订单的商品金额。`net-v2` 只汇总已过账订单并减去行折扣。币种按订单计，地区由账户表确定。迁移行项目或变更账户地区会撤销受影响订单的旧贡献，并依据事务最终映像重新计入。快照跨版本分叉时用基线三表重新计算。
- 证明独立从出箱版本零读取到精确切点，用批量汇总算法重建订单贡献和各地区币种的金额及计数。证明绑定分支、映像、源版本和分支世代。回退后即使再消费到同一源版本，仍须重核验。分支有订阅时禁止回退。
- 保水位交接要求目标版本覆盖已交付水位。替换交接需要消费方预先同意和对账负责人的独立授权，可在较早且已核验的版本发出整份替换视图。切换增加订阅世代，旧交付请求随即失效。

### 受众切片发布与累计披露约束（`disclosure`）

- `disclosure` 是独立于 `handoff` 整份交付的受众发布入口：一次发布只绑定一个已核验 proof、一种币种、至多四个地区；切片由地区集合构成（如 `A+B`、`B+C`、`A+C`），金额不由调用方给出，而是从 proof 切点的出箱前缀独立重算（复用 `handoff.reference`，并核对 `source_basis`）。
- 受众只有组合汇总批准时，`publish` / `analyze` 会把**该受众已收到的全部同币种确切切片**与本次新切片合并成线性方程组，用分数高斯消元判断哪些 `(地区, 切点)` 单域数额被唯一确定。只要存在受众在该精确切点未获明细授权的确定变量，发布即被拒绝（原因列出如 `A@rev1`）；`analyze` 同时给出最少抑制的新切片集合作为缩减建议。隐藏列或只看单份报告的分组数不参与判定。
- 地区明细授权 `disclosure.grant` 由 `business_reviewer`（业务审定方）或 `data_owner`（数据负责人）独立签发，每条授权只属于一个受众、一个 proof 精确源切点（记录 revision 与 `source_basis`）和明确地区列表；授权不跨受众、不跨切点借用。获得授权后，合并方程组中对应单域视为可披露，`publish` 落盘的产物可用 `disclosure.verify` 从原 proof 重算核验，`disclosure.read` 永远按发布原稿回读。
- 更正后重建 proof 属于新切点：不同切点的同一地区是不同线性变量（`(region, cut_basis)`），不会把被更正的 `A@rev1=10000` 与 `A@rev2=12000` 强并为同一点。新报告若显式引用可对照的同一金额事实（如引用旧的 `pub-1.bc`），引擎必须先按两个切点独立重算、确认地区集合与金额一致，且仅对金额未变的组成地区（B、C）建立跨切点相等约束；随后仍合并该受众全部已发精确事实做判定，既不按 proof ID 各算各的，也不自动合并变化地区。
- 发布历史只追加：发布 ID 重复即拒绝，模块不提供删除或覆盖入口；`projection.rewind` 仍受 `handoff` 订阅水位围栏保护，退回、重放、重核验不能清空已成立的发布产物。`tests/test_disclosure_views.py` 用 A/B/C/D 四地区 USD 合计覆盖三次本地验收，并在结尾用 `Desk.audit` 重放内部原交付与两个发布产物。

这套合成系统支持单源串行提交、三张示例表、整份视图交付与两种具体记账口径。投影采用 SQLite 内的 JSON 映像及索引结果，适合离线小数据集。证明重扫源前缀，实际业务用户身份和生产数据库连接均由系统外部负责。
