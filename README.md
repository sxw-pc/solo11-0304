# 变更流投影交接台

面向账务投影维护员和消费方交接负责人。订单、行项目和账户归属在一个源事务里改变。消费者从事务出箱读取原子版本，维护不同语义的地区币种聚合。切换订阅前独立核对来源和投影，不完整事务、旧世代证明及消费水位回退都有可复现的拒绝路径。

## 运行

Python 3.11+ 标准库和 SQLite，直接在项目根目录执行。

```sh
python -B -m outboxdesk --db bills.sqlite demo
python -B -m outboxdesk --db bills.sqlite audit
python -B -m unittest discover -s tests -v
```

| 命令组 | 操作与可观察决定 | 持久对象 |
| --- | --- | --- |
| `outbox` | `open` / `begin` / `fragment` 接受源证，`commit` / `abort` 决定事务可见性，`reverse-tip` 追加补偿事务 | 源头、捕获、分片、源映像、提交链 |
| `projection` | `open` / `advance` 消费有身份的提交版本，`seal` / `fork` / `rewind` 封存、分叉或退回消费者映像 | 分支、封存快照、分叉和退回历史 |
| `handoff` | `verify` 独立复核，`subscribe` / `deliver` 绑定实际订阅及水位，`grant` / `switch` 交接读取权 | 核验、订阅、授权、切换、交付记录 |

可在同一空库逐段运行 `run fixtures/outbox.json`、`run fixtures/projection.json` 和 `run fixtures/handoff.json`。`<组> inspect` 查看当前业务状态。单命令 `<组> <操作> --id <收据> --input <JSON 文件>` 接受 fixture 对应的 `args`。`run` 接受结构为 `{"id":"…","op":"组.操作","args":{…}}` 的命令数组。失败命令保留收据，已回滚业务写入。条件改变后要用新的收据 ID 重新尝试。`audit` 在全新的数据库重放命令、验证收据哈希并逐表对比。

## 账务含义与交接规则

- 源事务可以乱序收到带序号的分片，但只有基版本匹配、片数完整、逐条 before-image 匹配、最终三表引用闭合时才提交。每次提交都有源、事务 ID、父哈希、版本号及变化清单。补偿只接受指向当前头部的完整身份，按相反顺序写另一个原子事务。
- `gross-v1` 汇总未作废订单的商品金额。`net-v2` 只汇总已过账订单并减去行折扣。币种按订单计，地区由账户表确定。迁移行项目或变更账户地区会撤销受影响订单的旧贡献，并依据事务最终映像重新计入。快照跨版本分叉时用基线三表重新计算。
- 证明独立从出箱版本零读取到精确切点，用批量汇总算法重建订单贡献和各地区币种的金额及计数。证明绑定分支、映像、源版本和分支世代。回退后即使再消费到同一源版本，仍须重核验。分支有订阅时禁止回退。
- 保水位交接要求目标版本覆盖已交付水位。替换交接需要消费方预先同意和对账负责人的独立授权，可在较早且已核验的版本发出整份替换视图。切换增加订阅世代，旧交付请求随即失效。

这套合成系统支持单源串行提交、三张示例表、整份视图交付与两种具体记账口径。投影采用 SQLite 内的 JSON 映像及索引结果，适合离线小数据集。证明重扫源前缀，实际业务用户身份和生产数据库连接均由系统外部负责。

## 银行收款台

`remittance issue` 接收 collection、branch、proof、order。仅凭有效的净应收核验证明，用银行引用收取一张订单的正数净额。每份单独发送的收款指令记 3 分银行费用，签发时冻结缴款人、币种和应收。一个来源中的订单只能签发一次。

`remittance issue-batch` 接收 collection（批次前缀）、branch、proof、orders（1–8 个订单）、mode、terms，把同一来源、同一缴款账户、同一币种的一组未签发订单按付款条款拆成**最少的实际引用**；每个引用仍是一行 `collections`、一笔 3 分费用，引用号为 `<collection>#<序号>`，关联订单与冻结款额写入 `collection_items`。`remittance plan` 只按当前已核对净账给出最少引用方案（并附“按金额顺序放进第一个无歧义引用”贪心方案的引用数对照），不写业务表。

- `mode=immediate`（逐张即时核销）：每个合并引用的订单金额必须子集和两两不同（无歧义）。到账金额一旦等于某组未结订单的合计，该名单仅凭金额唯一确定，`remittance receive` 立即对组内订单逐张写 `writeoffs` 并把 `collection_items.state` 置为 settled。例如 20/30/50 因 50=30+20 不能同绑一个引用，最少发 2 张（旧逐张入口为 3 张、9 分费）；20/30/60 可发 1 张，60 合法折扣为 50 后变为 20/30/50，最优数由 1 变 2；10/10/20/20/30/30 的顺序首-fit 贪心发 4 张，精确最优为 3 张。
- `mode=group-release`（整组解付）：须先用 `remittance accept-terms`（terms、payer、currency）登记付款人签过的整组解付条款，且条款覆盖本组缴款人与币种。此授权允许即时合同无法签发的组合（如 20/30/50 合为一张 100 分引用）。整组收足前到账只计入 `collections.escrow_cents` 托管余额，不核销任何订单；最后一笔使 `paid_cents=issued_cents` 的到账才在同一 credit 下逐单结清整组。

`remittance receive` 接收 credit、collection、payer、currency、cents。银行到账标记 credit 全库唯一：同一 credit 重试（含重开库后用新收据重放）返回 duplicate 且不重复清偿；同一 credit 改投其他引用或载荷不一致按身份冲突拒绝；单笔可以部分清偿旧格式单订单指令（如 30 分引用分 20+10 两次到账，收足才核销）。合并即时引用要求到账金额命中唯一整单组，合组引用按托管/整组规则履约；超额到账一律拒绝。签发后引用关联的订单、款额和核销记录按原指令继续履约，之后的源折扣、归户或重新对账只影响新的签发选择，不会改动已冻结金额或重发已签发订单。`remittance inspect` 可读引用、关联订单、已入账/托管额、银行到账回执与逐单核销记录。独立审计（`audit` 与测试内 `desk.audit()`）重放全部收据哈希并逐表对比，包含收款与核销账。

验收测试：`python -B -m unittest discover -s tests -v`（含 `tests/test_remittance.py` 旧入口兼容与 `tests/test_batch_remittance.py` 全部合单场景的 SQLite 状态断言）；CLI 端到端示例见 `fixtures/remittance.json`，可 `python -B -m outboxdesk --db bills.sqlite run fixtures/remittance.json` 后执行 `audit`。
