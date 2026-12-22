# Knowledge Wiki 文档导航

## 负责人入口

**2026-12-23 · 从封版 `c4121d1` 开始看。** 先读下表，再按需展开技术细节。[研发管理规范](01-研发管理规范.md)规定正式规则的归属、负责人参与节点和验收方式。

| 你想查什么 | 直接从这里看 |
|---|---|
| 当前程序怎样工作 | [业务流程图](三期-知识库持续维护与实测/设计文档/02-架构与演示验收.md#业务流程图) · [一次追问的代码路径](三期-知识库持续维护与实测/设计文档/02-架构与演示验收.md#从一次追问看代码怎么走) |
| 集中解疑到底要查哪些问题 | [现行选题决定](三期-知识库持续维护与实测/阶段规划/14-三期需求决策记录.md#建库-29-入库解疑最终口径) → [角色指令](../提示词/v1.1.0/03-集中解疑.md) → [目标数与续接](../backend/wiki/runtime/knowledge.py) → [边界用例](../backend/tests/test_top_ten.py)与[续接用例](../backend/tests/test_review_resume.py) |
| 这次准备改什么 | [十分钟建库技术方案](../openspec/changes/optimize-wiki-performance/design.md)待评审。计时模块仅在隔离副本完成离线验证，未包含在封版中 |
| 怎样判断哪一版有效 | [规则移交与冲突处理](01-研发管理规范.md#哪条规则生效) · [阶段进度与历史记录](三期-知识库持续维护与实测/阶段规划/12-三期执行计划与进度.md) |

### 正式规则入口

建库和问答尚未移交到 [OpenSpec 正式规格](../openspec/specs/)。现阶段先查[三期需求决策](三期-知识库持续维护与实测/阶段规划/14-三期需求决策记录.md)中适用的最新明确决定，再对照[设计](三期-知识库持续维护与实测/设计文档/02-架构与演示验收.md)和[接口契约](../contracts/)。集中解疑的旧“全查”表述已被上表选题决定替代，历史任务恢复要区分原任务规则。移交时按能力在这里替换入口，注明生效版本。

### 性能优化需求确认

2026-12-23 · 优先攻关十份资料从空库点击提交到发布可读不超过十分钟，同步调查问答共用开销。仅评审，未开工。[本次变更](../openspec/changes/optimize-wiki-performance/proposal.md) · [历史耗时](../openspec/changes/optimize-wiki-performance/measurement.md) · [验收场景](../openspec/changes/optimize-wiki-performance/specs/wiki-performance/spec.md) · [任务](../openspec/changes/optimize-wiki-performance/tasks.md)

## 按阶段回查

以下条目保留当时的进度和验证范围。查当前状态请回到[负责人入口](#负责人入口)。

2026-12-20 · [三期建库恢复与压缩](三期-知识库持续维护与实测/设计文档/17-建库全流程断点恢复与上下文自动压缩.md) · [开发任务](三期-知识库持续维护与实测/阶段规划/17-建库恢复与自动压缩开发任务.md) · [复审范围与结论](三期-知识库持续维护与实测/验收记录/三期隔离核验.md#建库恢复与压缩文稿复审) · [多件及文件夹追加](三期-知识库持续维护与实测/设计文档/12-三期持续维护技术设计.md#多件追加与手动多轮构建)。仅同步文稿。

2026-12-20 · [三期设计验收入口](三期-知识库持续维护与实测/设计文档/12-三期持续维护技术设计.md#负责人验收入口) · [官方公开范围和基准](三期-知识库持续维护与实测/设计文档/00-附录-官方参考项目复刻一致性矩阵.md#官方公开范围总览) · [会话整理专项](三期-知识库持续维护与实测/设计文档/13-会话整理专项设计.md) · [待讨论](三期-知识库持续维护与实测/阶段规划/14-三期需求决策记录.md#待负责人讨论)。仅文稿，未放行。

**三期**　[已改了哪里，怎么验收](三期-知识库持续维护与实测/阶段规划/15-三期业务需求与验收场景.md#三期到底改了哪里) · [还没开发的五项需求](三期-知识库持续维护与实测/阶段规划/15-三期业务需求与验收场景.md#下一步开发什么) · [代码和测试位置](三期-知识库持续维护与实测/阶段规划/15-三期业务需求与验收场景.md#代码和测试位置)

建库工具已有离线核验，持续维护设计待负责人审阅，未放行。[执行进度](三期-知识库持续维护与实测/阶段规划/12-三期执行计划与进度.md) · [阶段基线](三期-知识库持续维护与实测/阶段基线清单.md)。下表为冻结版本入口。

2026-12-20 · [项目路线图](00-项目路线图.md) · [二期冻结说明](二期-可观测性与评测优化/冻结说明.md) · [二期任务记录](二期-可观测性与评测优化/阶段规划/07-开发执行计划与进度.md) · [演示启动](../README.md)

| 查什么 | 一期 · 冻结基线 | 二期 · 冻结基线 |
|---|---|---|
| 独立查阅入口 | [一期独立查阅入口](一期-技术方案验证/阶段基线清单.md) | [二期独立查阅入口](二期-可观测性与评测优化/阶段基线清单.md) |
| 系统架构 | [一期系统架构](一期-技术方案验证/设计文档/02-架构与演示验收.md) | [二期系统架构](二期-可观测性与评测优化/设计文档/02-架构与演示验收.md) |
| 接口设计 | [一期接口设计](一期-技术方案验证/设计文档/04-前后端契约与接口设计.md) | [二期接口设计](二期-可观测性与评测优化/设计文档/04-前后端契约与接口设计.md) |
| 接口字段 | [一期接口字段](一期-技术方案验证/接口契约/接口定义.yaml) | [二期接口字段](二期-可观测性与评测优化/接口契约/接口定义.yaml) |
| 应用与评测模型 | [一期应用与评测模型](一期-技术方案验证/模型配置/说明.md) | [二期应用与评测模型](二期-可观测性与评测优化/模型配置/说明.md) |
| 提示词与知识规范 | [一期提示词与知识规范](一期-技术方案验证/智能体提示词/说明.md) | [二期提示词与知识规范](二期-可观测性与评测优化/智能体提示词/说明.md) |
| 交互原型 | [一期交互原型](一期-技术方案验证/交互原型/并购尽调-融合版.html) | [二期交互原型](二期-可观测性与评测优化/交互原型/并购尽调-融合版.html) · [2.1 知识阅读确认稿](二期-可观测性与评测优化/交互原型/银行制度V2-2.1阅读原型.html) |

[一期验收](一期-技术方案验证/设计文档/09-演示数据与验收用例.md) · [首轮报告](一期-技术方案验证/验收记录/银行制度/首轮/银行制度评测报告.html) · [复测清单](一期-技术方案验证/验收记录/银行制度/银行制度评测复测清单.html) · [二期指标](二期-可观测性与评测优化/阶段规划/02-评测体系与指标定义.md) · [问题台账](二期-可观测性与评测优化/阶段规划/06-问题案例与优化台账.md)

## 阶段交付

直接复制整个阶段目录，打开《阶段基线清单》。设计文档与阶段规划各自编号。旧链接按原文件名到对应阶段的设计文档或阶段规划中查找。离线副本保留查阅所需资料，原始运行明细只登记路径和摘要。冻结保护由文件摘要与维护规则提供，未设置操作系统写保护。

程序只读取[运行配置](../config/)、[接口契约](../contracts/)和[评测资源](../benchmarks/)。维护本期设计、规划和原型，运行资源只改源文件。新增类型在[归档脚本](../scripts/stage_snapshot.py)登记来源与阶段位置。真实日志、业务库与私有配置不得随包分发。外部资料和图表渲染器不随包提供。

在仓库根目录执行下列命令。使用项目虚拟环境，导出目录须为仓库外尚不存在的目录。

```powershell
.venv/Scripts/python -m scripts.stage_snapshot docs/一期-技术方案验证
.venv/Scripts/python -m scripts.stage_snapshot docs/二期-可观测性与评测优化
.venv/Scripts/python -m scripts.stage_snapshot docs/二期-可观测性与评测优化 --export (Join-Path $env:TEMP '二期独立查阅包')
```

普通检查对照本期文件摘要，附加实时核对时比对程序资源。导出冻结包只校验并原样复制。工作版导出会更新白名单资源、剥离模型配置注释并重算摘要。核对候选差异、版本清单、未完成项和敏感信息后，才将生成资源与清单同步回工作版。冻结时先写冻结说明并生成最终摘要，保留本机原档，不覆盖历史阶段。创建提交或版本标签需负责人另行授权。

## 本机原档回查

离线索引中的编号对应下表。源码和运行档案依赖本机工作区，编号对应本次分期时的位置。源文件变化后以各期摘要为准。

<details>
<summary>展开原档路径及行号</summary>

- 原档001 [samples/资料说明.md](../samples/资料说明.md) [扩展案例的本地文件](../samples/资料说明.md#扩展案例的本地文件) [现场摘段范围](../samples/资料说明.md#现场摘段范围) [自检记录](../samples/资料说明.md#自检记录)
- 原档002 [AGENTS.md](../AGENTS.md) [L18-L21](../AGENTS.md#L18-L21) [L19](../AGENTS.md#L19) [工作边界](../AGENTS.md#工作边界)
- 原档003 [backend/wiki/model_route.py](../backend/wiki/model_route.py) [L8](../backend/wiki/model_route.py#L8)
- 原档004 [backend/wiki/runtime/gateway.py](../backend/wiki/runtime/gateway.py) [L420](../backend/wiki/runtime/gateway.py#L420)
- 原档005 [backend/tests/test_model_route.py](../backend/tests/test_model_route.py)
- 原档006 [backend/tests/test_runtime_gateway.py](../backend/tests/test_runtime_gateway.py)
- 原档007 [scripts/check_gateway.py](../scripts/check_gateway.py)
- 原档008 [backend/wiki/main.py](../backend/wiki/main.py) [L101-L111](../backend/wiki/main.py#L101-L111) [L37](../backend/wiki/main.py#L37) [L85-L112](../backend/wiki/main.py#L85-L112)
- 原档009 [README.md](../README.md) [本地启动](../README.md#本地启动)
- 原档010 [scripts/check_intake.py](../scripts/check_intake.py)
- 原档011 [backend/tests/test_single_app.py](../backend/tests/test_single_app.py)
- 原档012 [backend/tests/test_role_limits.py](../backend/tests/test_role_limits.py)
- 原档013 [backend/tests/test_file_automation.py](../backend/tests/test_file_automation.py)
- 原档014 [backend/tests/test_build_limits.py](../backend/tests/test_build_limits.py)
- 原档015 [scripts/bank_channel.py](../scripts/bank_channel.py)
- 原档016 [artifacts/evaluations/银行制度14份81题/合成预检-030533/渠道核验.jsonl](../artifacts/evaluations/银行制度14份81题/合成预检-030533/渠道核验.jsonl)
- 原档017 [artifacts/evaluations/银行制度14份81题/合成预检-030533/模型回执.jsonl](../artifacts/evaluations/银行制度14份81题/合成预检-030533/模型回执.jsonl)
- 原档018 [artifacts/evaluations/银行制度14份81题/首轮/模型回执.jsonl](../artifacts/evaluations/银行制度14份81题/首轮/模型回执.jsonl)
- 原档019 [scripts/bank_judge.py](../scripts/bank_judge.py)
- 原档020 [backend/wiki/runtime/markdown_edit.py](../backend/wiki/runtime/markdown_edit.py)
- 原档021 [backend/wiki/runtime/loop.py](../backend/wiki/runtime/loop.py) [L1067](../backend/wiki/runtime/loop.py#L1067) [L172](../backend/wiki/runtime/loop.py#L172) [L350-L360](../backend/wiki/runtime/loop.py#L350-L360) [L422-L453](../backend/wiki/runtime/loop.py#L422-L453) [L613-L647](../backend/wiki/runtime/loop.py#L613-L647) [L617-L645](../backend/wiki/runtime/loop.py#L617-L645)
- 原档022 [backend/wiki/infrastructure/knowledge_store.py](../backend/wiki/infrastructure/knowledge_store.py) [L348](../backend/wiki/infrastructure/knowledge_store.py#L348)
- 原档023 [backend/wiki/runtime](../backend/wiki/runtime)
- 原档024 [scripts/verify.ps1](../scripts/verify.ps1)
- 原档025 [scripts/check_ui.py](../scripts/check_ui.py)
- 原档026 [scripts/check_chat_app.py](../scripts/check_chat_app.py)
- 原档027 [scripts/bank_eval.py](../scripts/bank_eval.py)
- 原档028 [scripts/replay_extraction_reuse.py](../scripts/replay_extraction_reuse.py)
- 原档029 [artifacts/evaluations/银行制度14份81题/首轮](../artifacts/evaluations/银行制度14份81题/首轮)
- 原档030 [scripts/bank_run.py](../scripts/bank_run.py)
- 原档031 [backend/wiki/infrastructure/build_records.py](../backend/wiki/infrastructure/build_records.py)
- 原档032 [backend/wiki/application/build_trail.py](../backend/wiki/application/build_trail.py)
- 原档033 [backend/tests/test_verification.py](../backend/tests/test_verification.py)
- 原档034 [backend/tests/test_build_service.py](../backend/tests/test_build_service.py)
- 原档035 [scripts/bank_continue.py](../scripts/bank_continue.py)
- 原档036 [scripts/bank_trace.py](../scripts/bank_trace.py)
- 原档037 [backend/wiki/domain/record_privacy.py](../backend/wiki/domain/record_privacy.py)
- 原档038 [backend/wiki/infrastructure/material_files.py](../backend/wiki/infrastructure/material_files.py)
- 原档039 [artifacts/evaluations/银行制度14份81题/首轮/中断证据.sha256](../artifacts/evaluations/银行制度14份81题/首轮/中断证据.sha256)
- 原档040 [artifacts/evaluations/银行制度14份81题/首轮/data/runs/r-585ac75f8a20431581d838f87af550dd/records/trace.jsonl](../artifacts/evaluations/银行制度14份81题/首轮/data/runs/r-585ac75f8a20431581d838f87af550dd/records/trace.jsonl) [L1788](../artifacts/evaluations/银行制度14份81题/首轮/data/runs/r-585ac75f8a20431581d838f87af550dd/records/trace.jsonl#L1788)
- 原档041 [artifacts/evaluations/银行制度14份81题/首轮/data/runs/r-585ac75f8a20431581d838f87af550dd/events.jsonl](../artifacts/evaluations/银行制度14份81题/首轮/data/runs/r-585ac75f8a20431581d838f87af550dd/events.jsonl) [L625](../artifacts/evaluations/银行制度14份81题/首轮/data/runs/r-585ac75f8a20431581d838f87af550dd/events.jsonl#L625)
- 原档042 [backend/wiki/runtime/restore_resolved.py](../backend/wiki/runtime/restore_resolved.py)
- 原档043 [artifacts/evaluations/银行制度14份81题/首轮/核查接续/接续记录.json](../artifacts/evaluations/银行制度14份81题/首轮/核查接续/接续记录.json)
- 原档044 [artifacts/evaluations/银行制度14份81题/首轮/核查接续/data/runs/r-585ac75f8a20431581d838f87af550dd/records/trace.jsonl](../artifacts/evaluations/银行制度14份81题/首轮/核查接续/data/runs/r-585ac75f8a20431581d838f87af550dd/records/trace.jsonl) [L2874](../artifacts/evaluations/银行制度14份81题/首轮/核查接续/data/runs/r-585ac75f8a20431581d838f87af550dd/records/trace.jsonl#L2874)
- 原档045 [artifacts/evaluations/银行制度14份81题/首轮/核查接续/整理中断证据.sha256](../artifacts/evaluations/银行制度14份81题/首轮/核查接续/整理中断证据.sha256)
- 原档046 [backend/wiki/infrastructure/chat_repository.py](../backend/wiki/infrastructure/chat_repository.py) [L183](../backend/wiki/infrastructure/chat_repository.py#L183)
- 原档047 [backend/wiki/application/chat_service.py](../backend/wiki/application/chat_service.py) [L237-L252](../backend/wiki/application/chat_service.py#L237-L252) [L99](../backend/wiki/application/chat_service.py#L99)
- 原档048 [backend/wiki/infrastructure/page_manifest.py](../backend/wiki/infrastructure/page_manifest.py)
- 原档049 [backend/wiki/runtime/files.py](../backend/wiki/runtime/files.py) [L1117-L1133](../backend/wiki/runtime/files.py#L1117-L1133) [L1117-L1150](../backend/wiki/runtime/files.py#L1117-L1150) [L1191-L1215](../backend/wiki/runtime/files.py#L1191-L1215) [L409-L464](../backend/wiki/runtime/files.py#L409-L464) [L465-L500](../backend/wiki/runtime/files.py#L465-L500) [L548-L610](../backend/wiki/runtime/files.py#L548-L610)
- 原档050 [backend/tests/test_material_intake.py](../backend/tests/test_material_intake.py)
- 原档051 [scripts/contract_types.py](../scripts/contract_types.py)
- 原档052 [frontend/src/api/contracts.ts](../frontend/src/api/contracts.ts)
- 原档053 [artifacts/evaluations/银行制度14份81题/首轮/中断核对.json](../artifacts/evaluations/银行制度14份81题/首轮/中断核对.json)
- 原档054 [backend/tests/test_finish_feedback.py](../backend/tests/test_finish_feedback.py)
- 原档055 [backend/tests/test_restore_resolved.py](../backend/tests/test_restore_resolved.py)
- 原档056 [backend/tests/test_edit_range_feedback.py](../backend/tests/test_edit_range_feedback.py)
- 原档057 [backend/wiki/runtime/schema.py](../backend/wiki/runtime/schema.py)
- 原档058 [backend/tests/test_knowledge_shared.py](../backend/tests/test_knowledge_shared.py) [L171](../backend/tests/test_knowledge_shared.py#L171)
- 原档059 [backend/wiki/runtime/inquiry_answer.py](../backend/wiki/runtime/inquiry_answer.py) [L14](../backend/wiki/runtime/inquiry_answer.py#L14)
- 原档060 [backend/tests/test_inquiry_runtime.py](../backend/tests/test_inquiry_runtime.py)
- 原档061 [frontend/src/chat.ts](../frontend/src/chat.ts) [L686](../frontend/src/chat.ts#L686)
- 原档062 [backend/wiki/runtime/batch_draft.py](../backend/wiki/runtime/batch_draft.py) [L77-L105](../backend/wiki/runtime/batch_draft.py#L77-L105)
- 原档063 [backend/wiki/runtime/batch_diagnostic.py](../backend/wiki/runtime/batch_diagnostic.py)
- 原档064 [backend/tests/test_batch_draft.py](../backend/tests/test_batch_draft.py)
- 原档065 [backend/wiki/domain/preparation.py](../backend/wiki/domain/preparation.py) [L16-L32](../backend/wiki/domain/preparation.py#L16-L32) [L265-L291](../backend/wiki/domain/preparation.py#L265-L291)
- 原档066 [backend/wiki/runtime/knowledge_pages.py](../backend/wiki/runtime/knowledge_pages.py) [L128-L155](../backend/wiki/runtime/knowledge_pages.py#L128-L155) [L163-L215](../backend/wiki/runtime/knowledge_pages.py#L163-L215) [L163-L217](../backend/wiki/runtime/knowledge_pages.py#L163-L217) [L90-L108](../backend/wiki/runtime/knowledge_pages.py#L90-L108)
- 原档067 [backend/wiki/application/material_intake.py](../backend/wiki/application/material_intake.py)
- 原档068 [samples/mappings](../samples/mappings)
- 原档069 [samples/扩展案例/十份短版审阅/中英定位.json](../samples/扩展案例/十份短版审阅/中英定位.json)
- 原档070 [frontend/tests/reading.test.mjs](../frontend/tests/reading.test.mjs)
- 原档071 [scripts/ui_fixture.py](../scripts/ui_fixture.py)
- 原档072 [artifacts/verification/自然回答与独立对照1216/界面核对/check.py](../artifacts/verification/自然回答与独立对照1216/界面核对/check.py)
- 原档073 [artifacts/verification/自然回答与独立对照1216/界面核对/原型-1440.png](../artifacts/verification/自然回答与独立对照1216/界面核对/原型-1440.png)
- 原档074 [artifacts/verification/自然回答与独立对照1216/界面核对/原型-390.png](../artifacts/verification/自然回答与独立对照1216/界面核对/原型-390.png)
- 原档075 [artifacts/verification/自然回答与独立对照1216/界面核对/正式界面-1440.png](../artifacts/verification/自然回答与独立对照1216/界面核对/正式界面-1440.png)
- 原档076 [artifacts/verification/自然回答与独立对照1216/界面核对/正式界面-390.png](../artifacts/verification/自然回答与独立对照1216/界面核对/正式界面-390.png)
- 原档077 [scripts/check_samples.py](../scripts/check_samples.py)
- 原档078 [backend/tests/test_builtin_materials.py](../backend/tests/test_builtin_materials.py)
- 原档079 [backend/tests/test_inquiry_tools.py](../backend/tests/test_inquiry_tools.py)
- 原档080 [backend/tests/test_build_funds.py](../backend/tests/test_build_funds.py)
- 原档081 [backend/tests/test_runtime.py](../backend/tests/test_runtime.py) [L894](../backend/tests/test_runtime.py#L894)
- 原档082 [backend/tests/test_build_graph.py](../backend/tests/test_build_graph.py) [L157-L162](../backend/tests/test_build_graph.py#L157-L162) [L162](../backend/tests/test_build_graph.py#L162)
- 原档083 [backend/tests/test_fragment_limits.py](../backend/tests/test_fragment_limits.py)
- 原档084 [backend/tests/test_knowledge.py](../backend/tests/test_knowledge.py) [L428](../backend/tests/test_knowledge.py#L428)
- 原档085 [samples/扩展案例/十份短版审阅/中文/06-并购委托书.md](../samples/扩展案例/十份短版审阅/中文/06-并购委托书.md) [L53](../samples/扩展案例/十份短版审阅/中文/06-并购委托书.md#L53)
- 原档086 [samples/扩展案例/十份短版审阅/中文/08-交割公告.md](../samples/扩展案例/十份短版审阅/中文/08-交割公告.md) [L7](../samples/扩展案例/十份短版审阅/中文/08-交割公告.md#L7)
- 原档087 [backend/tests/test_contract.py](../backend/tests/test_contract.py)
- 原档088 [backend/tests/test_chat_service.py](../backend/tests/test_chat_service.py)
- 原档089 [backend/tests/test_reading.py](../backend/tests/test_reading.py)
- 原档090 [backend/tests/test_concurrent_budget.py](../backend/tests/test_concurrent_budget.py)
- 原档091 [backend/tests/test_markdown_edits.py](../backend/tests/test_markdown_edits.py)
- 原档092 [backend/tests/test_page_rendering.py](../backend/tests/test_page_rendering.py)
- 原档093 [backend/tests/test_candidate_rollback.py](../backend/tests/test_candidate_rollback.py)
- 原档094 [artifacts/verification/串行联调1215/第十四次/verify14.py](../artifacts/verification/串行联调1215/第十四次/verify14.py)
- 原档095 [artifacts/verification/串行联调1215/平台余额.py](../artifacts/verification/串行联调1215/平台余额.py)
- 原档096 [artifacts/verification/串行联调1215/第十四次/verify14_resume.py](../artifacts/verification/串行联调1215/第十四次/verify14_resume.py)
- 原档097 [artifacts/verification/串行联调1215/第十四次/实测补启动/构建详情.json](../artifacts/verification/串行联调1215/第十四次/实测补启动/构建详情.json)
- 原档098 [artifacts/verification/串行联调1215/第十四次/实测补启动/平台核验.json](../artifacts/verification/串行联调1215/第十四次/实测补启动/平台核验.json)
- 原档099 [backend/tests/test_deferred_links.py](../backend/tests/test_deferred_links.py)
- 原档100 [backend/tests/test_partial_review.py](../backend/tests/test_partial_review.py)
- 原档101 [artifacts/verification/恢复与部分核查1215/正式入口-合成构建报告.png](../artifacts/verification/恢复与部分核查1215/正式入口-合成构建报告.png)
- 原档102 [artifacts/verification/恢复与部分核查1215/正式入口-合成部分核查双侧问答.png](../artifacts/verification/恢复与部分核查1215/正式入口-合成部分核查双侧问答.png)
- 原档103 [artifacts/verification/恢复与部分核查1215/正式入口-合成部分核查清单.png](../artifacts/verification/恢复与部分核查1215/正式入口-合成部分核查清单.png)
- 原档104 [artifacts/verification/恢复与部分核查1215/正式入口部分核查.log](../artifacts/verification/恢复与部分核查1215/正式入口部分核查.log)
- 原档105 [artifacts/verification/恢复与部分核查1215/正式入口部分核查复验.log](../artifacts/verification/恢复与部分核查1215/正式入口部分核查复验.log)
- 原档106 [artifacts/verification/恢复与部分核查1215/后端全量终验.log](../artifacts/verification/恢复与部分核查1215/后端全量终验.log)
- 原档107 [artifacts/verification/恢复与部分核查1215/改动后前端全量.log](../artifacts/verification/恢复与部分核查1215/改动后前端全量.log)
- 原档108 [artifacts/verification/恢复与部分核查1215/网关离线用例.log](../artifacts/verification/恢复与部分核查1215/网关离线用例.log)
- 原档109 [artifacts/verification/恢复与部分核查1215/浏览器全量.log](../artifacts/verification/恢复与部分核查1215/浏览器全量.log)
- 原档110 [artifacts/verification/恢复与部分核查1215/浏览器双侧问答.log](../artifacts/verification/恢复与部分核查1215/浏览器双侧问答.log)
- 原档111 [artifacts/verification/串行联调1215/第十五次/启动前模拟.log](../artifacts/verification/串行联调1215/第十五次/启动前模拟.log)
- 原档112 [artifacts/verification/串行联调1215/第十五次/verify15.py](../artifacts/verification/串行联调1215/第十五次/verify15.py)
- 原档113 [artifacts/verification/串行联调1215/第十五次/实测/构建详情.json](../artifacts/verification/串行联调1215/第十五次/实测/构建详情.json)
- 原档114 [artifacts/verification/串行联调1215/第十五次/实测/运行.log](../artifacts/verification/串行联调1215/第十五次/实测/运行.log) [L376](../artifacts/verification/串行联调1215/第十五次/实测/运行.log#L376)
- 原档115 [artifacts/verification/串行联调1215/第十五次/实测/隔离/runs/r-ad423a079fc34b3a929060032fdf395b/records/trace.jsonl](../artifacts/verification/串行联调1215/第十五次/实测/隔离/runs/r-ad423a079fc34b3a929060032fdf395b/records/trace.jsonl) [L368](../artifacts/verification/串行联调1215/第十五次/实测/隔离/runs/r-ad423a079fc34b3a929060032fdf395b/records/trace.jsonl#L368) [L580](../artifacts/verification/串行联调1215/第十五次/实测/隔离/runs/r-ad423a079fc34b3a929060032fdf395b/records/trace.jsonl#L580)
- 原档116 [artifacts/verification/串行联调1215/第十五次/离线撤销核对.log](../artifacts/verification/串行联调1215/第十五次/离线撤销核对.log)
- 原档117 [artifacts/verification/串行联调1215/第十五次/实测/用量.jsonl](../artifacts/verification/串行联调1215/第十五次/实测/用量.jsonl)
- 原档118 [artifacts/verification/串行联调1215/第十五次/实测/平台核验.json](../artifacts/verification/串行联调1215/第十五次/实测/平台核验.json)
- 原档119 [artifacts/verification/串行联调1215/第十五次/关闭后核账.json](../artifacts/verification/串行联调1215/第十五次/关闭后核账.json)
- 原档120 [artifacts/verification/局部编辑与回执复用1216/实测/工具轨迹.jsonl](../artifacts/verification/局部编辑与回执复用1216/实测/工具轨迹.jsonl) [L48](../artifacts/verification/局部编辑与回执复用1216/实测/工具轨迹.jsonl#L48) [L77](../artifacts/verification/局部编辑与回执复用1216/实测/工具轨迹.jsonl#L77) [L80](../artifacts/verification/局部编辑与回执复用1216/实测/工具轨迹.jsonl#L80)
- 原档121 [artifacts/verification/局部编辑与回执复用1216/实测已解决/工具轨迹.jsonl](../artifacts/verification/局部编辑与回执复用1216/实测已解决/工具轨迹.jsonl) [L3](../artifacts/verification/局部编辑与回执复用1216/实测已解决/工具轨迹.jsonl#L3)
- 原档122 [artifacts/verification/局部编辑与回执复用1216/实测已解决/解疑结果.json](../artifacts/verification/局部编辑与回执复用1216/实测已解决/解疑结果.json)
- 原档123 [artifacts/verification/局部编辑与回执复用1216/实测/结束.json](../artifacts/verification/局部编辑与回执复用1216/实测/结束.json)
- 原档124 [artifacts/verification/局部编辑与回执复用1216/实测已解决/结束.json](../artifacts/verification/局部编辑与回执复用1216/实测已解决/结束.json)
- 原档125 [artifacts/verification/局部编辑与回执复用1216/末次余额快照.json](../artifacts/verification/局部编辑与回执复用1216/末次余额快照.json)
- 原档126 [backend/tests/test_shared_edit_access.py](../backend/tests/test_shared_edit_access.py)
- 原档127 [artifacts/verification/自然回答与独立对照1216/实测/复核.json](../artifacts/verification/自然回答与独立对照1216/实测/复核.json)
- 原档128 [artifacts/verification/局部编辑与回执复用1216/十份余题/检索轨迹.jsonl](../artifacts/verification/局部编辑与回执复用1216/十份余题/检索轨迹.jsonl) [L35](../artifacts/verification/局部编辑与回执复用1216/十份余题/检索轨迹.jsonl#L35)
- 原档129 [artifacts/verification/自然回答与独立对照1216/实测/检索轨迹.jsonl](../artifacts/verification/自然回答与独立对照1216/实测/检索轨迹.jsonl) [L104](../artifacts/verification/自然回答与独立对照1216/实测/检索轨迹.jsonl#L104)
- 原档130 [artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471/wiki/relations/relations-d0003.md](../artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471/wiki/relations/relations-d0003.md) [L18](../artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471/wiki/relations/relations-d0003.md#L18)
- 原档131 [artifacts/verification/自然回答与独立对照1216/检索核对.json](../artifacts/verification/自然回答与独立对照1216/检索核对.json)
- 原档132 [artifacts/verification/自然回答与独立对照1216/实测/页面问答/012/raw.json](../artifacts/verification/自然回答与独立对照1216/实测/页面问答/012/raw.json) [L11](../artifacts/verification/自然回答与独立对照1216/实测/页面问答/012/raw.json#L11)
- 原档133 [artifacts/verification/串行联调1215/第十七次/remaining17.py](../artifacts/verification/串行联调1215/第十七次/remaining17.py) [L83](../artifacts/verification/串行联调1215/第十七次/remaining17.py#L83)
- 原档134 [artifacts/verification/局部编辑与回执复用1216/retrieval20.py](../artifacts/verification/局部编辑与回执复用1216/retrieval20.py) [L29](../artifacts/verification/局部编辑与回执复用1216/retrieval20.py#L29)
- 原档135 [artifacts/verification/自然回答与独立对照1216/实测/问答失败定位.jsonl](../artifacts/verification/自然回答与独立对照1216/实测/问答失败定位.jsonl) [L1](../artifacts/verification/自然回答与独立对照1216/实测/问答失败定位.jsonl#L1)
- 原档136 [artifacts/verification/自然回答与独立对照1216/复测后平台核对.json](../artifacts/verification/自然回答与独立对照1216/复测后平台核对.json)
- 原档137 [artifacts/verification/自然回答与独立对照1216/问答定向回归.log](../artifacts/verification/自然回答与独立对照1216/问答定向回归.log) [L37](../artifacts/verification/自然回答与独立对照1216/问答定向回归.log#L37)
- 原档138 [artifacts/verification/自然回答与独立对照1216/知识回答与原文对照.png](../artifacts/verification/自然回答与独立对照1216/知识回答与原文对照.png)
- 原档139 [artifacts/verification/自然回答与独立对照1216/知识查证与独立对照.png](../artifacts/verification/自然回答与独立对照1216/知识查证与独立对照.png)
- 原档140 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/data/runs/r-585ac75f8a20431581d838f87af550dd/wiki](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/data/runs/r-585ac75f8a20431581d838f87af550dd/wiki)
- 原档141 [artifacts/evaluations/银行制度14份81题/首轮/构建提交.json](../artifacts/evaluations/银行制度14份81题/首轮/构建提交.json)
- 原档142 [artifacts/evaluations/银行制度14份81题/首轮/核查接续/中断核对.json](../artifacts/evaluations/银行制度14份81题/首轮/核查接续/中断核对.json)
- 原档143 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/接续记录.json](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/接续记录.json)
- 原档144 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/data/runs/r-585ac75f8a20431581d838f87af550dd/report.json](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/data/runs/r-585ac75f8a20431581d838f87af550dd/report.json)
- 原档145 [artifacts/evaluations/银行制度14份81题/首轮/核查接续/实际接续代码](../artifacts/evaluations/银行制度14份81题/首轮/核查接续/实际接续代码)
- 原档146 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/执行代码](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/执行代码)
- 原档147 [artifacts/evaluations/银行制度14份81题/首轮/构建发布独立复核.json](../artifacts/evaluations/银行制度14份81题/首轮/构建发布独立复核.json)
- 原档148 [artifacts/evaluations/银行制度14份81题/首轮/离线回归.log](../artifacts/evaluations/银行制度14份81题/首轮/离线回归.log)
- 原档149 [artifacts/evaluations/银行制度14份81题/首轮/核查接续/接续离线回归.log](../artifacts/evaluations/银行制度14份81题/首轮/核查接续/接续离线回归.log)
- 原档150 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/整理回归.log](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/整理回归.log)
- 原档151 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/整理类型复核.log](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/整理类型复核.log)
- 原档152 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/执行摘要.json](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/执行摘要.json)
- 原档153 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/问答结果.jsonl](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/问答结果.jsonl)
- 原档154 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/独立判卷/判前冻结.json](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/独立判卷/判前冻结.json)
- 原档155 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/独立判卷/判卷进度.jsonl](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/独立判卷/判卷进度.jsonl)
- 原档156 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/独立判卷/乙/VER-056.json](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/独立判卷/乙/VER-056.json)
- 原档157 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/独立判卷/甲/LR-013.json](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/独立判卷/甲/LR-013.json)
- 原档158 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/逐题/LR-013.json](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/逐题/LR-013.json)
- 原档159 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/逐题/LR-034.json](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/逐题/LR-034.json)
- 原档160 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/逐题/LR-049.json](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/逐题/LR-049.json)
- 原档161 [artifacts/evaluations/银行制度14份81题/首轮/原库与评测包比对.json](../artifacts/evaluations/银行制度14份81题/首轮/原库与评测包比对.json)
- 原档162 [artifacts/evaluations/银行制度14份81题/首轮/报告核验-1366.png](../artifacts/evaluations/银行制度14份81题/首轮/报告核验-1366.png)
- 原档163 [artifacts/evaluations/银行制度14份81题/首轮/报告核验-390.png](../artifacts/evaluations/银行制度14份81题/首轮/报告核验-390.png)
- 原档164 [backend/tests/test_inquiry_observation.py](../backend/tests/test_inquiry_observation.py)
- 原档165 [backend/tests/test_bank_trace.py](../backend/tests/test_bank_trace.py)
- 原档166 [backend/tests/test_inquiry_preview.py](../backend/tests/test_inquiry_preview.py)
- 原档167 [frontend/tests/chat-recovery.test.mjs](../frontend/tests/chat-recovery.test.mjs)
- 原档168 [frontend/tests/receipt-recovery.test.mjs](../frontend/tests/receipt-recovery.test.mjs)
- 原档169 [scripts/test_bank_run.py](../scripts/test_bank_run.py)
- 原档170 [启动演示.cmd](../启动演示.cmd) [L6](../启动演示.cmd#L6)
- 原档171 [.gitattributes](../.gitattributes)
- 原档172 [.gitignore](../.gitignore)
- 原档173 [artifacts/evaluations/银行制度14份81题/首轮/构建状态.json](../artifacts/evaluations/银行制度14份81题/首轮/构建状态.json)
- 原档174 [artifacts/evaluations/银行制度14份81题/首轮/核查接续](../artifacts/evaluations/银行制度14份81题/首轮/核查接续)
- 原档175 [artifacts/evaluations/银行制度14份81题/首轮/核查接续/构建状态.json](../artifacts/evaluations/银行制度14份81题/首轮/核查接续/构建状态.json)
- 原档176 [artifacts/evaluations/银行制度14份81题/首轮/整理接续/data/runs/r-585ac75f8a20431581d838f87af550dd](../artifacts/evaluations/银行制度14份81题/首轮/整理接续/data/runs/r-585ac75f8a20431581d838f87af550dd)
- 原档177 [artifacts/verification/自然回答与独立对照1216/交接核对.json](../artifacts/verification/自然回答与独立对照1216/交接核对.json)
- 原档178 [artifacts/verification/自然回答与独立对照1216/临时前端/index.html](../artifacts/verification/自然回答与独立对照1216/临时前端/index.html)
- 原档179 [artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471](../artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471)
- 原档180 [artifacts/verification/自然回答与独立对照1216/实测前发布库.sha256](../artifacts/verification/自然回答与独立对照1216/实测前发布库.sha256)
- 原档181 [artifacts/verification/自然回答与独立对照1216/问答变更前正式文件.sha256](../artifacts/verification/自然回答与独立对照1216/问答变更前正式文件.sha256)
- 原档182 [artifacts/verification/自然回答与独立对照1216/设计冻结.sha256](../artifacts/verification/自然回答与独立对照1216/设计冻结.sha256)
- 原档183 [artifacts/verification/局部编辑与回执复用1216/检索核对.json](../artifacts/verification/局部编辑与回执复用1216/检索核对.json) [L29](../artifacts/verification/局部编辑与回执复用1216/检索核对.json#L29)
- 原档184 [artifacts/verification/局部编辑与回执复用1216/十份余题/页面问答/009/wiki.json](../artifacts/verification/局部编辑与回执复用1216/十份余题/页面问答/009/wiki.json) [L11](../artifacts/verification/局部编辑与回执复用1216/十份余题/页面问答/009/wiki.json#L11)
- 原档185 [artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471/wiki/metrics/metrics-d0004.md](../artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471/wiki/metrics/metrics-d0004.md) [L19](../artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471/wiki/metrics/metrics-d0004.md#L19)
- 原档186 [artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471/text/d0004.txt](../artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471/text/d0004.txt) [L21](../artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471/text/d0004.txt#L21)
- 原档187 [artifacts/verification/局部编辑与回执复用1216/resume20.py](../artifacts/verification/局部编辑与回执复用1216/resume20.py)
- 原档188 [artifacts/verification/局部编辑与回执复用1216/修订页问答/构建详情.json](../artifacts/verification/局部编辑与回执复用1216/修订页问答/构建详情.json) [L77](../artifacts/verification/局部编辑与回执复用1216/修订页问答/构建详情.json#L77)
- 原档189 [artifacts/verification/局部编辑与回执复用1216/修订页问答/检索轨迹.jsonl](../artifacts/verification/局部编辑与回执复用1216/修订页问答/检索轨迹.jsonl) [L2](../artifacts/verification/局部编辑与回执复用1216/修订页问答/检索轨迹.jsonl#L2)
- 原档190 [artifacts/verification/局部编辑与回执复用1216/主体查读/检索轨迹.jsonl](../artifacts/verification/局部编辑与回执复用1216/主体查读/检索轨迹.jsonl) [L4](../artifacts/verification/局部编辑与回执复用1216/主体查读/检索轨迹.jsonl#L4)
- 原档191 [artifacts/verification/局部编辑与回执复用1216/检索后平台复核022133.json](../artifacts/verification/局部编辑与回执复用1216/检索后平台复核022133.json)
- 原档192 [artifacts/verification/局部编辑与回执复用1216/设计冻结.sha256](../artifacts/verification/局部编辑与回执复用1216/设计冻结.sha256)
- 原档193 [artifacts/verification/串行联调1215/第十七次/实测复核.log](../artifacts/verification/串行联调1215/第十七次/实测复核.log)
- 原档194 [artifacts/verification/串行联调1215/第十七次/实测/构建详情.json](../artifacts/verification/串行联调1215/第十七次/实测/构建详情.json)
- 原档195 [artifacts/verification/串行联调1215/第十七次/提取完成快照/阶段记录.json](../artifacts/verification/串行联调1215/第十七次/提取完成快照/阶段记录.json)
- 原档196 [artifacts/verification/串行联调1215/第十七次/核查完成快照/阶段记录.json](../artifacts/verification/串行联调1215/第十七次/核查完成快照/阶段记录.json)
- 原档197 [artifacts/verification/串行联调1215/第十七次/查看本次知识库.cmd](../artifacts/verification/串行联调1215/第十七次/查看本次知识库.cmd)
- 原档198 [artifacts/replays/纠错与批次复用1216/第十七次只读入口.log](../artifacts/replays/纠错与批次复用1216/第十七次只读入口.log)
- 原档199 [artifacts/replays/纠错与批次复用1216/第十七次对照页核验.log](../artifacts/replays/纠错与批次复用1216/第十七次对照页核验.log)
- 原档200 [artifacts/verification/串行联调1215/第十七次/结束后复核.json](../artifacts/verification/串行联调1215/第十七次/结束后复核.json)
- 原档201 [artifacts/verification/串行联调1215/第十七次/两侧用时与状态.csv](../artifacts/verification/串行联调1215/第十七次/两侧用时与状态.csv)
- 原档202 [artifacts/replays/纠错与批次复用1216/第十六次复用合并查读.log](../artifacts/replays/纠错与批次复用1216/第十六次复用合并查读.log)
- 原档203 [backend/tests/test_extraction_reuse.py](../backend/tests/test_extraction_reuse.py)
- 原档204 [artifacts/replays/纠错与批次复用1216/设计冻结.sha256](../artifacts/replays/纠错与批次复用1216/设计冻结.sha256)
- 原档205 [artifacts/verification/串行联调1215/第十六次/启动前模拟.log](../artifacts/verification/串行联调1215/第十六次/启动前模拟.log)
- 原档206 [artifacts/verification/串行联调1215/第十六次/实测复核.log](../artifacts/verification/串行联调1215/第十六次/实测复核.log)
- 原档207 [artifacts/verification/串行联调1215/第十六次/查看已发布知识库.cmd](../artifacts/verification/串行联调1215/第十六次/查看已发布知识库.cmd)
- 原档208 [artifacts/verification/串行联调1215/第十六次/只读入口复验.log](../artifacts/verification/串行联调1215/第十六次/只读入口复验.log)
- 原档209 [artifacts/replays/保留已提交写入1216/改动前第十五次原始失败.log](../artifacts/replays/保留已提交写入1216/改动前第十五次原始失败.log)
- 原档210 [artifacts/replays/保留已提交写入1216/第十五次回放终验.log](../artifacts/replays/保留已提交写入1216/第十五次回放终验.log)
- 原档211 [scripts/replay_shared_retry.py](../scripts/replay_shared_retry.py)
- 原档212 [artifacts/replays/保留已提交写入1216/后端最终全量.log](../artifacts/replays/保留已提交写入1216/后端最终全量.log)
- 原档213 [artifacts/replays/保留已提交写入1216/前端回归.log](../artifacts/replays/保留已提交写入1216/前端回归.log)
- 原档214 [artifacts/replays/保留已提交写入1216/网关离线.log](../artifacts/replays/保留已提交写入1216/网关离线.log)
- 原档215 [artifacts/reports/三公告技术演示-离线包.zip](../artifacts/reports/三公告技术演示-离线包.zip)
- 原档216 [backend/wiki/runtime/knowledge_editor.py](../backend/wiki/runtime/knowledge_editor.py) [L125-L126](../backend/wiki/runtime/knowledge_editor.py#L125-L126) [L147-L151](../backend/wiki/runtime/knowledge_editor.py#L147-L151) [L186-L209](../backend/wiki/runtime/knowledge_editor.py#L186-L209) [L213-L247](../backend/wiki/runtime/knowledge_editor.py#L213-L247) [L289-L296](../backend/wiki/runtime/knowledge_editor.py#L289-L296) [L289-L340](../backend/wiki/runtime/knowledge_editor.py#L289-L340) [L289-L347](../backend/wiki/runtime/knowledge_editor.py#L289-L347)
- 原档217 [data/runs/r-859bd3edd46343d49c31146147e2a7ed/wiki/open_questions/d0006.md](../data/runs/r-859bd3edd46343d49c31146147e2a7ed/wiki/open_questions/d0006.md) [L15-L20](../data/runs/r-859bd3edd46343d49c31146147e2a7ed/wiki/open_questions/d0006.md#L15-L20)
- 原档218 [data/runs/r-859bd3edd46343d49c31146147e2a7ed/pages.json](../data/runs/r-859bd3edd46343d49c31146147e2a7ed/pages.json) [L2490-L2513](../data/runs/r-859bd3edd46343d49c31146147e2a7ed/pages.json#L2490-L2513)
- 原档219 [artifacts/verification/托管验收/新版1214/qa03-题3/1-wiki.json](../artifacts/verification/托管验收/新版1214/qa03-题3/1-wiki.json) [L9](../artifacts/verification/托管验收/新版1214/qa03-题3/1-wiki.json#L9)
- 原档220 [backend/wiki/domain/plan.py](../backend/wiki/domain/plan.py) [L60-L99](../backend/wiki/domain/plan.py#L60-L99)
- 原档221 [backend/wiki/application/build_service.py](../backend/wiki/application/build_service.py) [L209-L222](../backend/wiki/application/build_service.py#L209-L222) [L246-L271](../backend/wiki/application/build_service.py#L246-L271)
- 原档222 [data/runs/r-859bd3edd46343d49c31146147e2a7ed/report.json](../data/runs/r-859bd3edd46343d49c31146147e2a7ed/report.json) [L6-L7](../data/runs/r-859bd3edd46343d49c31146147e2a7ed/report.json#L6-L7)
- 原档223 [backend/wiki/runtime/knowledge_files.py](../backend/wiki/runtime/knowledge_files.py) [L77-L107](../backend/wiki/runtime/knowledge_files.py#L77-L107)
- 原档224 [openspec/changes/build-chinese-wiki-demo/specs/wiki-build/spec.md](../openspec/changes/build-chinese-wiki-demo/specs/wiki-build/spec.md)
- 原档225 [openspec/changes/build-chinese-wiki-demo/specs/wiki-inquiry/spec.md](../openspec/changes/build-chinese-wiki-demo/specs/wiki-inquiry/spec.md)
- 原档226 [artifacts/replays/纠错与批次复用1216/纠错与收尾定向.log](../artifacts/replays/纠错与批次复用1216/纠错与收尾定向.log)
- 原档227 [benchmarks/银行制度14份81题/仅正文-Markdown-14份](../benchmarks/银行制度14份81题/仅正文-Markdown-14份)

</details>
