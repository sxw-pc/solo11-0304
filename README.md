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

## 仓库封签和订单出库

`packing receive` 用 lot、sku 和 quantity 收取同种货物。`packing pack` 用 run、sku、inputs 与 outputs（容器编号到实际件数的映射）留下守恒封签。一个来料批可分次投入，改包必须开启整箱。封签记录每次投出数量及实物箱号，现场流程只保存总件数。已经用尽的批次、已经开启或出库的箱子不能再投入。

`dispatch ship` 用 dispatch、carton、branch、proof、line 扣除整箱实物并实际记出库。需要当前 net-v2 对账和已过账订单行。同一源订单行上之前已出数量必须计入限制。两组都有 inspect，独立 audit 重放封签、来源和出库。

## 质量停发与逐箱复核

`quality open` 用 event 与 lot 为一个待查来料批（必须是已收料 lot）开立质量事件，货品由 lot 派生；改包不会另造待查批。`quality scan` 由扫描员按 `scan`、event、container、count 上报某只原实物箱在封签时留档的确切坏批件数；即使该箱后来已拆开（available 为 0 或已改包/出库），证据仍绑定原箱号。扫描计数不得超过箱内件数，并且把该等式加入整条封签链的守恒网络后必须仍存在整数实物分配；互相矛盾的扫描拒绝且不写入，已认定的旧扫描继续有效。

质量负责人（authority 必须为 `quality_owner`）有两条签发路线：`quality stop` 签发全线停发令，从待查 lot 经封签图可追到的所有箱子在 `quality lift` 解除前一律不得出库，已有证据证明零坏批也不例外；`quality review` 批准逐箱复核权后，`dispatch ship` 对每只箱求解满足历次进出数量与全部有效扫描的分配，只有在所有相容分配中坏批件数最大值为 0 的箱子才放行，存在任何含坏批的相容分配即拒绝。`quality verdict` 只读返回 reachable、line_stop、review、max_bad 与 release 判定。放行按新箱实际能包含的货物每次重判，不复制旧箱安全标签；合并 V+Z 封出的新箱按链上守恒重新证明。质量门在订单净账与已过账行检查之后、订单剩余件数限制之前执行；已按复核实际出库的单据只追加、不改写，重开 SQLite 后仍按原出库号读出原数量。`quality inspect` 查看事件、签发令与扫描；质量命令也以 `packing.quality-open`、`packing.quality-stop`、`packing.quality-lift`、`packing.quality-review`、`packing.scan` 别名登记在封签账下。`tests/test_quality_hold.py` 用两条签发路线、连续改包/补扫/矛盾拒绝、订单扩容与重开库复验上述规则，并调用独立 audit。
