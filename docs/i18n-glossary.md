# 个性化学习助手 · 汉化术语对照表

> 本文档为项目中所有中英对照文本的统一参考，确保术语一致、译法规范。新增或修改 UI 文本时请参照此表。`personal-os.*` 仅作为旧数据 schema / 文件名兼容标识，面向用户的产品名统一为“个性化学习助手”。

## 一、产品与品牌

| English | 简体中文 | 说明 |
|---------|---------|------|
| Personalized Learning Assistant | 个性化学习助手 | 产品名称 |
| Local Correction Chat Box | 本地修正聊天框 | 核心入口 |
| 1:1 correction chat | 1 对 1 修正聊天框 | 第一屏核心模块 |
| local-first personalized learning assistant | 本地优先·个性化学习助手 | 完整定位 |
| correction loop · local memory · tool receipts | 修正闭环 · 本地记忆 · 工具收据 | 品牌标语 |
| Personal OS | Personal OS | 旧称，仅在历史说明或兼容字段中出现 |

## 二、核心概念

| English | 简体中文 | 说明 |
|---------|---------|------|
| capture / raw capture | 待整理记录 | 已保存但未复盘的原始聊天记录 |
| tool receipt | 工具收据 | 服务端自动执行本地工具后生成的凭证 |
| memory / local memory | 本地记忆 / 记忆 | 从 captures、tasks、library、trainingExamples 中检索的上下文 |
| memory context | 记忆上下文 | 某轮对话检索到的相关记忆集合 |
| training example / training sample | 训练样本 | 用户复盘后标记保留的对话样本 |
| task | 任务 | Task Inbox 中的待办项 |
| Task Inbox | 任务收件箱 | 由聊天自动创建的任务列表 |
| agenda / schedule | 日程 | 当天的结构化时间安排 |
| daily review | 日终复盘 | 结束当天时对未整理记录的批量审核 |
| review queue | 复盘队列 | 待逐条判断保留/丢弃的记录列表 |
| library / knowledge import | 资料库 / 知识导入 | 用户通过 URL 或手工导入的外部资料 |
| behavior pattern | 行为模式 | 从历史样本中归纳的用户习惯规律 |
| signal | 行为信号 | 用户每次对话中体现的偏好特征标签 |
| local-first | 本地优先 | 核心隐私原则：数据保存在本机，不上传 |
| correction loop | 修正闭环 | 用户纠正 AI，AI 记录并改进后续回答 |
| learning calibration | 学习校准 | 根据纠正、错题、计划和历史样本调整学习方式 |

## 三、UI 状态与标签

| English | 简体中文 | 说明 |
|---------|---------|------|
| checking | 检测中 | AI 连接状态检测中 |
| loading | 加载中 | 数据/界面加载中 |
| AI proxy online | AI 代理在线 | AI 接口可用 |
| local fallback | 本地回退 | AI 不可用，使用本地离线回复 |
| 0 messages | 0 条消息 | 消息计数 |
| 0 samples · 0 raw | 0 条样本 · 0 条待整理 | 状态概览 |
| 0 open | 0 条待处理 | 待处理任务计数 |

### 工具状态

| English | 简体中文 |
|---------|---------|
| completed | 已完成 |
| created | 已创建 |
| empty | 无结果 |
| needs_confirmation | 待确认 |

### 任务状态

| English | 简体中文 |
|---------|---------|
| open | 待处理 |
| done | 已完成 |
| deleted | 已删除 |

### 优先级

| English | 简体中文 |
|---------|---------|
| high | 高优先 |
| medium | 中优先 |
| normal | 普通 |

### 匹配度

| English | 简体中文 |
|---------|---------|
| score X | 匹配度 X |

### 元数据标签

| English | 简体中文 |
|---------|---------|
| memory X | 记忆 X |
| next X | 下一步 X |
| due X | 截止 X |

## 四、面板与操作

| English | 简体中文 | 说明 |
|---------|---------|------|
| End Day | 结束今天 | 顶部按钮 |
| Export JSONL | 导出 JSONL | 顶部按钮 |
| Send | 发送 | 聊天输入区发送按钮 |
| Save Focus | 保存主线 | 今日主线保存按钮 |
| Add Agenda | 添加日程 | 日程添加按钮 |
| Read URL / Import URL | 读取 URL | URL 导入按钮 |
| Save Manual Import | 保存手工导入 | 手工资料保存按钮 |
| Done | 完成 | 任务完成按钮 |
| Reopen | 重新打开 | 重新打开已完成任务 |
| Delete | 删除 | 删除任务 |
| Keep as Training Sample | 保留为训练样本 | 复盘保留按钮 |
| Discard | 丢弃 | 复盘丢弃按钮 |

### 面板标题

| English | 简体中文 |
|---------|---------|
| AI Workflow | AI 工作流 |
| Tool Receipts | 工具收据 |
| Local Memory Evidence | 本地记忆证据 |
| Task Inbox | 任务收件箱 |
| Today & Schedule | 今天和日程 |
| Knowledge Import | 知识导入 |
| Review Queue | 复盘队列 |
| Training Data | 训练数据 |
| Calibration Evidence | 个性化依据 |
| Next Practice | 下一步练习 |

## 五、默认日程项目

| English | 简体中文 |
|---------|---------|
| Morning planning | 早晨规划 |
| Deep work block | 深度工作时段 |
| Daily review | 日终复盘 |

## 六、助手风格标签

| English | 简体中文 |
|---------|---------|
| chief-of-staff | 幕僚长风格 |
| schedule-aware | 日程感知 |
| behavior-pattern-aware | 行为模式感知 |
| evidence-first | 证据优先 |
| privacy-preserving | 隐私保护 |

## 七、系统提示与错误信息

| English | 简体中文 | 说明 |
|---------|---------|------|
| local-first personal operating assistant | 本地优先·个性化学习助手 | 助手模式描述；英文保留为旧兼容语义 |
| personalized learning correction assistant | 个性化学习修正助手 | 当前系统提示定位 |
| Recovered from unreadable state file | 从无法读取的状态文件恢复 | 异常恢复日志 |
| Updated local schedule | 已更新本地日程 | 日程变更记录 |
| Created task | 已创建任务 | 任务创建记录 |
| Manual import | 手工导入 | 手工导入默认标题 |
| Review X raw captures from today | 复盘今天的 X 条待整理记录 | 日终复盘任务标题 |
| Imported local AI chat samples | 已导入本地 AI 聊天样本 | 聊天导入记录 |
| Kair validation preference | Kair 验证偏好 | 验证种子记忆 |
| [truncated_for_training_sample] | [因训练样本长度限制已截断] | 训练样本截断标记 |

### 错误信息

| English | 简体中文 |
|---------|---------|
| message is required | message 不能为空 |
| url is required | url 不能为空 |
| content is required | content 不能为空 |
| captureId is required | captureId 不能为空 |
| title is required | title 不能为空 |
| taskId is required | taskId 不能为空 |
| capture not found | 未找到该条记录 |
| task not found | 未找到该任务 |
| unsupported task action | 不支持的操作 |
| invalid JSON body | 无效的 JSON 请求体 |
| only http/https URL is supported | 仅支持 http/https URL |

## 八、文档术语

| English | 简体中文 | 说明 |
|---------|---------|------|
| Prompt Validation Checklist | 提示词行为验证清单 | 文档标题 |
| raw capture | 待整理记录 | 文档上下文中的术语 |
| Product Requirements Document | 产品需求文档 | PRD |
| requirement ID / RID | 需求编号 | 持续维护需求时使用的稳定编号 |

## 九、导入工具描述

| English | 简体中文 |
|---------|---------|
| Import local Codex, Claude, and Cursor chats as Personal OS samples. | 导入本地 Codex、Claude 和 Cursor 聊天记录作为个性化学习样本。 |

---

> **翻译原则**：
> 1. 术语一致性 — 同一概念全文使用同一译名
> 2. 口语化 — 面向个人用户，使用自然中文表达
> 3. 技术名词保留 — 工具名、API 路径、JSON 字段保持原文
> 4. 去 UI 化 — 避免"点击""按钮""界面"等 UI 术语
> 5. 短句优先 — 遵循"本地优先·个性化学习助手"的简洁风格
> 
> **更新日期**: 2026-06-20
> **适用范围**: index.html / server.py / scripts/*.py / docs/*.md
