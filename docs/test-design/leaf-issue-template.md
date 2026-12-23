# 标准 6 段式自包含叶子 Issue 模板

> **用途**：规范 `gpBlockchain/ckb-py-integration-test`（目标主分支 `rewrite/blackbox-v2`）所有叶子 Issue 的编写格式，确保**分析类**与**实现类**叶子 Issue 严格分离、范围清晰、上下文自包含，且可由任意独立开发者或并行 Agent 无失真执行。  
> **使用纪律**：创建叶子 Issue 时直接复制下方对应模板，补全所有 `<占位符>`，**严禁在 Issue 或产出文件中写入任何本机绝对路径**（统一使用仓库相对路径或 GitHub 仓库/commit 引用）。

---

## 模板 A：分析类叶子 Issue（`[X.Y.Z][Analysis]`）

> 适用场景：单接口分析卡、域级总图、配置矩阵分析、基础设施架构设计等纯文档分析交付（不改 Python 测试代码）。

```markdown
<!-- 建议标题格式：[2.A.2][Analysis] <method_or_topic> 源码级黑盒测试分析定稿并落仓 -->
<!-- 建议标签：analysis, <domain-label> -->

## 1. 所属父 Issue 与前置依赖

- **Parent**：#<parent-issue-id>
- **所属状态域**：<域 1 规范链域 / 域 2 交易池域 / 域 3 Indexer 域 / 域 4 Net RPC 与多节点同步管控域 / 域 5 订阅域>
- **Blocked by**：<无 / #<blocking-issue-id>（说明依赖其何种产出）>

## 2. 冻结基线

- **CKB 源码基线**：`nervosnetwork/ckb@develop`（`<commit-sha>`） / `v0.211.0`
- **测试仓目标分支**：`gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2`（当前基线 `<commit-sha>`）
- **方法论版本**：`docs/test-design/methodology.md`

## 3. 范围边界（In Scope / Out of Scope）

- **In Scope**：
  - 按 `docs/test-design/methodology.md` 标准 7 模块结构完成 `<目标接口/专题>` 源码级黑盒分析并落仓：
    - 完整入参 7 类通用类型边界（`<ABBR>-IN-*`）+ 协议帧边界 + 校验优先级；
    - 完整出参 Schema、线编码、三维真值矩阵与独立 Oracle（`<ABBR>-OUT-*`）；
    - `4.0` 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表；
    - `4.1` Tx Size（`512_000` / `512_001` / 夹缝大 tx）与 Block Size（`597_000` / `597_001` / `1_500` proposals）尺度边界专项（`<ABBR>-SC-*`），显式标注 Producer；
    - `4.2` 状态流转 / Reorg / 持久性 / 并发 / 多传输层（`<ABBR>-ST-*`）与 `4.3` `ckb.toml` 配置联动（`<ABBR>-CFG-*`）；
    - 存量覆盖 Gap Analysis、合并场景组（`FG-*`）100% 反向映射与 L0/L1/L2 分级方案；
    - 源码与文档差异、规格模糊点与风险提示。
  - **允许新增/修改的文件白名单**：
    - `docs/test-design/rpc/<method_name>.md`（或指定文档路径）
- **Out of Scope**：
  - 不修改任何 Python 测试代码与 `framework/`；
  - 不承接 Layer 3 底层 P2P 协议消息/状态机/畸形帧分析（归属 Rust 仓 `ckb-acceptance-tests`）；
  - 不向 `upstream`（`nervosnetwork/ckb-py-integration-test`）推送或提 PR。

## 4. 覆盖产出清单

- 交付文档：`docs/test-design/rpc/<method_name>.md`
- 原子测试点类别：`<ABBR>-IN-*`、`<ABBR>-OUT-*`、`<ABBR>-SC-*`、`<ABBR>-ST-*`、`<ABBR>-CFG-*`
- 挂钩跨接口不变量：`INV-<DOMAIN>-*`（列出具体编号）
- 挂钩黄金闭环 / 共享夹具：`E2E-*` / `<FixtureName>`

## 5. 必读上下文

- `docs/test-design/methodology.md`（方法论总纲与标准 7 模块结构）
- `docs/test-design/decisions.tsv`（项目架构决策台账）
- `docs/test-design/rpc/get_transaction.md`（首张终版单接口分析卡样板）
- `docs/test-design/domains/<domain-doc>.md`（如已落仓）
- CKB 源码关键入口：`rpc/src/module/<module>.rs`、`util/jsonrpc-types/src/...`、对应模块业务逻辑文件

## 6. 完成定义（DoD）

- [ ] 7 大模块 + `4.0` 参数联动邻接矩阵 + `4.1` 尺度边界专项全部齐全，无占位符
- [ ] 所有源码结论均直接核验自冻结基线并标注精确文件路径与行号（`correct` / `prove-it-works`）
- [ ] 原子测试点总数、存量覆盖统计（已覆盖 + 部分覆盖 + 未覆盖 == 总数）、各 `FG-*` 分组加总及 L0/L1/L2 统计 100% 算术自洽（`explain-the-number`）
- [ ] 已显式标注所属状态域、挂钩 `INV-*` 不变量与共享夹具映射
- [ ] 无本机绝对路径泄露，无 `.DS_Store` / 临时文件混入
- [ ] 若存在关键架构/规格取舍，已同步追加记录至 `docs/test-design/decisions.tsv`
- [ ] 推送分支至 `origin` 并向 `gpBlockchain/ckb-py-integration-test` 的 `rewrite/blackbox-v2` 提交独立小 PR，正文包含 `Closes #<this-issue-id>`
```

---

## 模板 B：实现类叶子 Issue（`[X.Y.Z][Impl]`）

> 适用场景：测试底座/夹具/对账器建设，或依据已合入分析卡将指定 `FG-*` 场景组落地为可执行 pytest 自动化测试。

```markdown
<!-- 建议标题格式：[2.B.1][Impl] 落地 get_transaction FG-01/FG-02 黑盒测试套件 -->
<!-- 建议标签：implementation, <domain-label>, <L0/L1/L2> -->

## 1. 所属父 Issue 与前置依赖

- **Parent**：#<parent-issue-id>
- **所属状态域**：<域 1 / 域 2 / 域 3 / 域 4 / 域 5>
- **Blocked by**：#<analysis-issue-id>（对应分析卡已合并）；#<foundation-issue-id>（如依赖 `RPCClient.call_raw`/`call_full` 或共享夹具）

## 2. 冻结基线

- **依据分析卡**：`docs/test-design/rpc/<method_name>.md`（已合入 `rewrite/blackbox-v2` 的 `<commit-sha>`）
- **目标测试仓分支**：`gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2`
- **实跑验证目标 CKB 版本**：`v0.211.0`（或当前环境指定 `ckb` 二进制版本，用例中严禁硬编码版本号）

## 3. 范围边界（In Scope / Out of Scope）

- **In Scope**：
  - 落地分析卡中指定的场景组：`<FG-01, FG-02, ...>`；
  - 精确覆盖下方「覆盖产出清单」列出的全部原子测试点 ID，并在用例 docstring / pytest marker 中逐一反标原子点 ID；
  - 优先复用共享轻夹具与域级对账器，替换/清理对应的冗余重型旧夹具（`subtract-before-you-add`）；
  - 严格标注回归分级 marker（`@pytest.mark.l0` / `l1` / `l2`）。
  - **允许新增/修改的文件白名单**：
    - `test_cases/<subdir>/test_<name>.py`
    - `<其他明确白名单文件，如有>`
- **Out of Scope**：
  - 不修改白名单之外的测试文件与无关 `framework/` 模块；
  - 不新增分析卡未登记的越界测试逻辑（若实跑发现源码行为偏差，先修正分析卡或提单对齐，再改断言）；
  - 不向 `upstream`（`nervosnetwork/ckb-py-integration-test`）推送或提 PR。

## 4. 覆盖产出清单

- **落地测试文件**：`test_cases/<subdir>/test_<name>.py`
- **覆盖场景组**：`<FG-XX>`（共 `<N>` 个原子测试点）
- **精确原子测试点 ID 列表**：`<ABBR>-IN-01..NN`、`<ABBR>-OUT-01..NN`、`<ABBR>-SC-01..NN` 等（必须与分析卡完全一致）
- **挂钩对账器 / 不变量**：`INV-<DOMAIN>-01..NN`
- **回归分级**：`L0 Smoke` / `L1 Core` / `L2 Full`

## 5. 必读上下文

- `docs/test-design/methodology.md`（方法论总纲与耗时/分级治理规范）
- `docs/test-design/rpc/<method_name>.md`（本实现任务唯一需求基线）
- `docs/test-design/decisions.tsv`（历史架构与规格决策）
- `framework/rpc.py`、`framework/test_node.py` 与相关共享夹具/对账器文件

## 6. 完成定义（DoD）

- [ ] 仅通过黑盒接口（配置/CLI/RPC/多节点）驱动与断言，不耦合内部实现（`test-behavior-not-implementation`）
- [ ] 全部目标原子测试点均已实现并精确反标 ID，覆盖计数与分析卡 100% 一致（`sequence-verifiable-units` / `explain-the-number`）
- [ ] 使用独立公式 Oracle 与域级对账器断言，杜绝 `> 0` 弱断言或循环自证
- [ ] 节点夹具满足耗时预算（只读参数化毫秒级复用轻节点；无重型 1100 块集群滥用）
- [ ] 提供真实本地实跑 `pytest` 命令、退出码、通过用例数与耗时日志作为证据（`prove-it-works`）
- [ ] 无本机绝对路径泄露，无残留调试打印/临时文件/`.DS_Store`，通过代码风格检查
- [ ] 推送分支至 `origin` 并向 `gpBlockchain/ckb-py-integration-test` 的 `rewrite/blackbox-v2` 提交独立小 PR，正文包含 `Closes #<this-issue-id>`
```
