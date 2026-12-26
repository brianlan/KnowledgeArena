# KnowledgeArena 已确认规则

## 内容、架构与账号

- 系统供管理员本人和少量学生使用，默认单机部署。界面支持简体中文和英文即时切换，默认简体中文；登录前保存在浏览器 Cookie，首次登录继承后随账号同步。切换语言时保留录音、对战倒计时、反馈抽屉和表单输入。学习材料、题干、答案与解释保持材料原语言。
- 管理员创建学生账号，学生用用户名和密码登录。排行榜和邀请列表展示昵称，个人学习统计默认仅本人可见。
- 数据采用三层模型：**`Item`（学习条目） → `Target`（子考点） → `Card`（不可变版本化学习卡）**。一个学习条目属于一个知识集，知识集可带多个标签；所有学生可查看全部非归档学习条目。支持三种条目类型：
  - `knowledge`（知识点）：管理员录入正文（可选标题）后，后台 `decompose` 任务由模型拆解为 1–4 个面向小学五年级至初一的核心子考点并生成初始 `cloze` 学习卡。
  - `passage`（诗词／节选）：按句确定性拆分为背诵子考点并立即生成 `cloze` 卡；可选结构化 `attribution`（`author`、`period`、`source`，每字段最多 120 字符），生成独立的出处子考点。
  - `classical`（古文，类别 `古诗词` 或 `文言文`）：通过结构化 `translation` + `comprehension` YAML／JSON 导入。首版生成 7 类子考点：`gloss`（`cloze`）、`unit_translation`（`open_qa`）、`note`（`open_qa`，需模型润色）、`key_detail`（`open_qa`）、`theme`（`open_qa`）、`character`（`open_qa`）与 `misconception`（`open_qa`，需模型润色）。除 `note`、`misconception` 外其余子考点导入即就绪；`structure` 与 `takeaways` 保存在条目 `payload` 中供未来扩展，首版不生成子考点。
- 网页支持逐行粘贴知识点、保留换行的诗词／节选正文框，以及上传 UTF-8 CSV、JSON 或 YAML 文件（上传文件顶层可为映射对象或数组）。API `POST /api/v1/items/import` 支持 `application/json` 和 `application/yaml`（含 `application/x-yaml`、`text/yaml`），请求体须为映射对象（含 `items` 数组或单篇 `classical` 映射）。请求体／上传文件上限为 4 MiB（Django 内存请求上限 9 MiB），单次最多 1,000 条。命令行 `manage.py import_classical` 支持单个合并 YAML、`final/` 目录或成对的 `translations/` + `comprehension/` 目录。
- `classical` 按 `(collection, kind, source_id)` 执行幂等 upsert，并按稳定的子考点 `key` 对齐：
  - 若 `key` 存在且子考点规格及条目渲染语境均未改变，保留原有 `Card` 与个人 FSRS `Progress`。
  - 若子考点规格变更，或条目渲染语境（如标题、原文、出处、`context_note`、`full_translation` 等）变更，则刷新 `Card` 并递增版本，同时保留该 `key` 下的 `Progress`。
  - **注意**：`Progress` 按 `key` 而非语义内容绑定；若调整了按序号编址的条目顺序（如 `detail:0`、`detail:1`），同一 `key` 对应的内容会随之变化。
  - 从新文件移除的子考点标记归档，历史统计保留。
  - 若同知识集内已存在**相同古文正文但 `source_id` 不同**，导入会报冲突（HTTP 409）并回滚，不会跳过。
  - `knowledge`（去除首尾空白）与 `passage`（保留首尾空白与换行）在同知识集、同类型下重复正文跳过；允许跨类型存在相同正文。
- 管理员可预览单个条目的全部子考点、归档或恢复单个子考点，或通过 `manage.py refresh_cards` 批量重生成学习卡；传入 `--redecompose` 时，`passage`／`classical` 同步重算子考点（仅在需要重新渲染时为 `note`／`misconception` 入队 `card` 任务，未变更且已有有效卡的子考点不会重新入队），`knowledge` 入队异步 `decompose` 任务。
- 出题默认使用 MiniMax 的 `MiniMax-M3.1-Flash`（`https://api.minimax.cn/v1/chat/completions`，`MINIMAX_API_KEY`）。未显式设置 `CARD_REASONING_EFFORT` 时，若 `CARD_MODEL_URL` 或 `CARD_MODEL` 包含 `minimax`（不区分大小写）则默认发送 `reasoning_effort=max`，否则省略；设为空字符串可显式省略。语音判题默认使用阶跃星辰的 `stepaudio-3-chat-preview`（`https://api.stepfun.com/v1/chat/completions`，`STEPFUN_API_KEY`）。

## 出题与口答判题

- 题型策略统一收口在 `arena/content.py`，支持两种题型格式：
  - `cloze`（填空题）：含 1–3 个 `___` 空位，记录 `prompt`、`answers`、`explanation`。知识点单个概念严格 1 空、成组关联考点最多 3 空，不从辅助理解的「例子」出题；`passage` 从原文连续字词、短语或整句挖空；`classical` 的 `gloss` 挖 1 空考查词义并在背面附 `pinyin`、`note`。
  - `open_qa`（简答／口述题）：不含 `___`，记录 `prompt`、`reference`、`key_points`、`explanation`，用于古文的译文与理解维度。
- 判题模式由 `policy_for(kind, format, dimension=...)` 决定：
  - `knowledge` 与 `classical` 的 `cloze` 使用 `semantic_cloze`：接受等义口答与无法区分的同音字词，仅抓住核心含义而遗漏次要细节判 `partial`，明显错误词汇判 `incorrect`。
  - `passage` 的 `recitation` 使用 `verbatim`：考查原文措辞和顺序，标点与停顿不计错，接受同音字；整句中错字（如「万」读作「千」）判 `partial`，单字挖空答错判 `incorrect`。
  - `passage` 的 `attribution` 使用 `exact_term`：准确考查作者、朝代或出处。
  - 所有 `open_qa` 题目使用 `open_qa`：对照参考答案和要点进行口述语义判题，返回 `complete`、`partial` 或 `incorrect`。

## 自学

- 学生可选择一个、多个或全部知识集，也可在折叠的条目选择器中进一步缩小到指定条目。题库页提供「学习此条目」链接跳至自学设置页并预选该条目（不会在管理页自动开局）。
- 卡片正面显示知识集、类型与题干；`knowledge` 与 `passage` 隐藏条目标题防止泄题，`classical` 保留篇名提供语境。背面显示答案／参考要点、解释以及（对隐藏标题的类型）条目标题。
- 选定范围内先抽到期 `Target`（按到期时间升序），不足题量（默认 20，范围 1–100）时从新 `Target` 按父 `Item` 轮转补足，最后打乱本轮顺序。
- Skip 直接进入下一题且保持未揭晓，不产生评级、不改排期、不计正确率。Forgot 翻面并记 A。Speak 提交语音判题后展示答案和解释；平台或判题故障时可重试，保留本次机会。
- 服务器默认不持久化判题录音：仅在判题时内存处理，判完丢弃；浏览器会临时保留当前录音以便学生附加到判题类反馈中。提交判题类反馈并附带录音时，服务器校验 SHA-256 摘要一致后写入数据卷 `feedback_audio/` 供管理员离线调试。
- **答题用时从卡片展示算至结束录音**（不仅限录音时长）。FSRS 按 `(student, Target)` 独立记录复习进度。`cloze` 快速阈值 T 为 `QUICK_SECONDS + (空数 - 1) × EXTRA_BLANK_SECONDS`（默认 10s + 5s/额外空）；`open_qa` 快速阈值 T 为 `OPEN_QA_QUICK_SECONDS`（默认 15s）。

| 评级 | 标签 | 判定 | FSRS |
| --- | --- | --- | --- |
| A | Needs a refresh | 学生显式选择 Forgot | Again |
| B | Needs practice | 语音作答中至少一单元错误或漏答 | Again |
| C | Partial recall | 无错误或漏答，至少一单元部分正确 | Again |
| D | Correct recall | 全部完整且用时超过 T | Good |
| E | Quick recall | 全部完整且用时小于或等于 T | Easy |

## 对战

- 定向邀请支持指定知识集与可选具体条目（`items`）及题量；随机匹配仍按双方所选知识集的交集计算可用范围（不包含 `items`），题量须同时满足双方接受的区间。
- 配对或接受邀请后，由覆盖率调度器直接从范围内的就绪 `Target` 抽取当前有效 `Card` 快照，进入 **Ready Check（`ready`）**（不在对局中临时调用模型出题，也不产生 `duel` 出题任务）。双方均点击准备后进入 **3 秒开赛倒计时**，再开始第 1 题。
- **覆盖率抽题优先级**：统计范围涵盖已有非空 `outcome` 且**任一方玩家参与过**的历史回合（不仅限于该固定两人之间的交手）。组题时按暴露次数升序优先选取未见过／暴露最少的 `Target`，并在同一暴露层级内按父 `Item` 均衡挑选（当某个条目剩余未见子考点耗尽时，由其余条目补足），同一局不重复 `Target`；最终整批题目会随机打乱播放顺序，因此未见子考点保证优先入选，不保证排在重复子考点之前播放。若范围内就绪子考点数量不足则拒绝入局。
- （兼容提示：旧版本遗留的 `ready` 空题回合会在开赛或推进时自动跳过，全部为空则安全取消房间。）
- 每题限时 30 秒，每人一次机会。服务器收到停录信号（Stop & submit）的顺序决定先后，上传音频和模型判题用时不计入抢答顺序。对战成绩独立于个人 FSRS 进度。
- **软判题与半对罚时**：`knowledge` 与 `classical`（含 `cloze` 和 `open_qa`）允许软判题——全 `complete` 为全对；无 `incorrect` 且含 `partial` 记为半对，提交时刻加罚 3 秒作为等效完成时刻；存在 `incorrect` 则未答对。先手半对且对手未提交时，本轮保留最多 3 秒（不超过 30 秒截止）的反超窗口；等效时刻更早者得分（同刻全对优先），无人更早时半对一方仍得 1 分。`passage`（含 `recitation` 与 `attribution`）必须全部单元 `complete` 才得分，`partial` 视作未答对。双方均未有效作答时各得 0 分。
- 归属确定后双方同时进入 7 秒揭晓倒计时（末题为结算倒计时）。任一方打开反馈抽屉即暂停倒计时，**双方各自拥有每题 60 秒的个人暂停额度**（两人都暂停时页面等待较晚到期的那一方）；双方均解除暂停后进入 3 秒继续缓冲，再切换下一题或进入赛后回顾页。额度用尽会自动恢复。
- 掉线可重连，原倒计时继续，错过回合按未答；平台或模型故障先重试，仍无法判定则该题作废，整场无有效题则取消不发奖牌。总分高者得 1 枚奖牌，平局各得 0 枚。

## 用户反馈

- 学习卡正面、背面及对战揭晓页／赛后回顾页提供按题型动态过滤的零输入预设反馈，共 **7 个预设原因**：
  - **题目问题（通用）**：`trivial_point`（考点不关键不重要）
  - **题目问题（仅 `cloze`）**：`too_many_blanks`（空数太多）、`blank_too_long`（一个空里需要填的内容过多）
  - **题目问题（仅 `open_qa`）**：`unclear_question`（问题表述不清楚）、`answer_too_long`（参考答案太长难以口述）
  - **判题问题（两类题型通用）**：`correct_marked_wrong`（答对但判我错）、`partial_should_be_correct`（答对一半也应该算我对）
- 反馈仅用于离线改进题目与判题质量，不改变本次评级、得分或 FSRS 排期。跨题型提交非法原因会被服务端拒绝（HTTP 400）。
- 已提交过的原因按学生和学习卡（或对战回合）去重；若本次提交的原因全部已被报告过，返回 HTTP 409。
- 题目类反馈在学习卡正背面均可提交，不接收录音。判题类反馈须先有一次已语音判题的作答（自学评级非 A，或对战本方已判分），可附带经 SHA-256 摘要校验的 WAV 录音写入数据卷 `feedback_audio/`，仅管理员可在反馈审核页播放或通过 `manage.py export_feedback` 批量导出。
- 反馈快照冻结保存 `target`（`id`、`key`、`dimension`、`question_format`）、题面与判题元数据。管理员在反馈审核页可按场景、类别、原因和状态筛选并标记已处理或重新打开。导出包包含私密数据，仅可导出至私密（`0700`／`0600`）、非共享、非 Web 服务的全新空目录。

## 个人统计与排行

- 首页显示今日待复习的就绪非归档 `Target` 数量、最近 7 天练习量、口答正确率和累计奖牌。自学口答正确率为 D、E 次数之和除以有效语音作答次数；Forgot 单列，Skip 不计作答。
- 排行榜展示所有学生的累计奖牌，按奖牌数降序排列，同奖牌数并列。
