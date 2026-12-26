# KnowledgeArena

面向电脑和手机浏览器的语音学习与双人抢答应用。顶部可随时切换简体中文或 English，默认简体中文。登录后语言偏好随账号同步，学习材料、题目、答案和解释使用原文语言。管理员组织知识集并导入材料，学生围绕子考点（`Target`）进行到期优先复习、按父条目轮转新题以及注重覆盖率的实时语音抢答 PK。[已确认规则](docs/v1-rules.md) · [领域词典](CONTEXT.md) · [Stitch 设计稿](.stitch/designs/training-room.png)

## 核心功能

- **三层模型与三种知识类型**：采用 **`Item`（学习条目）→ `Target`（子考点）→ `Card`（不可变版本化学习卡）** 架构，支持知识点（`knowledge`）、诗词／节选（`passage`，可选 `attribution` 出处子考点）和古文（`classical`：`古诗词`／`文言文`，由 `translation` + `comprehension` 结构化导入，覆盖词义、译句、注释、细节、主旨、人物与常见误区 7 类维度）。
- **填空与口述双题型**：除 1–3 空填空题（`cloze`）外，古文译句与理解采用无挖空口述题（`open_qa`），使用独立的快速回想阈值 `OPEN_QA_QUICK_SECONDS`（默认 15 秒；答题用时从卡片展示算至结束录音）；反馈抽屉按题型提供对应的预设原因。
- **FSRS 间隔复习与单篇自学**：FSRS 按 `(学生, Target)` 独立记录进度；范围支持多选知识集，也可展开选择器缩小到单篇条目（题库页提供预选该条目的跳转链接）。选定范围内到期优先，新题按父条目轮转补足并打乱顺序（默认 20 题，1–100 题可选）；`knowledge` 与 `passage` 正面隐藏条目标题防泄题，`classical` 保留篇名提供语境。
- **覆盖率优先双人 PK**：支持定向邀请（知识集 + 可选条目范围）与随机匹配（知识集交集）。配对或接受邀请后直接从就绪 `Card` 快照组题并进入 Ready Check，双方均准备后经 3 秒倒计时开赛（不在对局中临时调用模型出题）。抽题按已有结果且任一方玩家参与过的历史暴露次数优先选取未见子考点，同层级按父条目均衡挑选，再随机打乱播放顺序；`knowledge` 与 `classical` 支持软判题（半对 `+3 秒` 罚时与反超窗口），`passage`（含背诵与出处）须全部单元完全正确才得分。
- **个人统计、反馈与排行**：训练室首页展示今日待复习子考点数量、近 7 天练习量、口答正确率与累计奖牌；反馈抽屉支持 7 个零输入预设原因、按卡／回合去重（重复全选返回 409）及可选判题录音存证；排行榜按累计奖牌降序排列。

## 启动

需要 Docker 与支持可选 `env_file` 的 Compose。首次部署时，复制环境配置并填入两个模型密钥。已导出的同名环境变量也可供 Compose 使用。

```sh
cp -n .env.example .env
docker compose up --build -d
docker compose exec web python manage.py createsuperuser
```

电脑打开 [本机应用](http://localhost:8765)。登录管理员账号后，在 **管理（Manage）** 创建学生和知识集、导入材料。在 **管理条目与出题任务（Manage items & jobs）** 可以查看出题状态、展开条目查看／归档／恢复单个子考点、预览卡片、重生成、修改或归档条目。修改账号密码可运行 `docker compose exec web python manage.py changepassword USERNAME`。如果修改了 `.env` 中的 API 密钥或其他环境变量（如 `OPEN_QA_QUICK_SECONDS`），执行 `docker compose up -d` 即可重建受影响容器并保留现有数据卷。

程序由 Django Web 进程和独立出题 worker 组成，数据保存在命名卷 `arena_data`。SQLite 事务把入队和导入作为一次写入；worker（默认 3 个工作线程）在事务外调用模型处理知识点拆解（`decompose`）和需要润色的学习卡任务（`card`），并校验版本后发布卡片，同时负责推进已超时的对战房间。适用于单机、小规模使用；Web 与 worker 应共用同一个本地数据卷。

## 手机与局域网 HTTPS

手机的浏览器需要受信任的 HTTPS 地址和麦克风权限。本机的 `localhost` 可以直接录音。在局域网使用内置 Caddy 配置时：

1. 在 `.env` 中将 `ARENA_LAN_IP` 设为服务器的局域网 IPv4，将该地址加入 `ALLOWED_HOSTS`，并设置 `TRUST_HTTPS_PROXY=1`。
2. 启动 LAN profile，并导出此实例的公开根证书。

   ```sh
   docker compose --profile lan up -d
   docker compose cp lan:/data/caddy/pki/authorities/local/root.crt knowledgearena-lan-ca.crt
   ```

3. 在测试手机上安装并信任该证书，连接同一局域网，访问 `https://服务器局域网IP:8766`。iOS 安装描述文件后需在证书信任设置中启用完全信任。使用学校已有的受信任 HTTPS 域名时，可直接将现有反向代理接到 Web 端口，将域名加入 `ALLOWED_HOSTS`，由代理覆盖 `X-Forwarded-Proto` 并启用 `TRUST_HTTPS_PROXY=1`。纯 HTTPS 部署可设置 `HTTPS_ONLY=1`。

### 通过两个 ZeroTier 地址远程访问

在服务器的 `.env` 中将 `ARENA_REMOTE_IP_1` 和 `ARENA_REMOTE_IP_2` 设为两张 ZeroTier 网卡的 IPv4，把两者加入 `ALLOWED_HOSTS`。设置 `TRUST_HTTPS_PROXY=1`、`COMPOSE_FILE=compose.yaml:compose.remote.yaml` 和 `COMPOSE_PROFILES=lan`，然后运行 `docker compose up -d`。

远程设备加入其中一个 ZeroTier 网络，信任上节导出的同一份根证书，即可打开 `https://对应的ZeroTier地址/`。两个入口使用标准 TCP 443 端口。迁移主机时按新主机的网卡地址更新配置。

## 批量导入与命令行工具

网页支持逐行粘贴知识点、保留原始换行的诗词／节选（可选 `author`／`period`／`source` 出处信息，每项最多 120 字符），以及上传 UTF-8 `.csv`、`.json`、`.yaml`／`.yml` 文件（JSON／YAML 上传文件顶层可为映射对象或数组）。CSV 列为 `type,text,title,collection`，其中 `title` 和 `collection` 可空（缺省时使用网页当前选中的知识集 ID），多行字段需用双引号包围。上传文件与 API 请求体上限为 **4 MiB**（Django 内存请求上限 9 MiB），单次最多 1,000 条。语法错误直接拒绝，校验错误会附带行号并整批回滚。

### API 导入（JSON 与 YAML）

脚本使用 `POST /api/v1/items/import`。先在服务器 `.env` 配置高熵 `ARENA_IMPORT_TOKEN` 并重建 Web 容器，同时在**调用方 shell 中导出同一枚 `ARENA_IMPORT_TOKEN`**。接口支持 `Content-Type: application/json` 与 `Content-Type: application/yaml`（含 `application/x-yaml`、`text/yaml`），请求体须为映射对象（含 `items` 数组或单篇 `classical` 映射）。知识集 ID 可从管理员登录后的 `GET /api/library` 获取。

JSON 示例（含 `knowledge` 与带 `attribution` 的 `passage`）：

```sh
curl -fsS http://localhost:8765/api/v1/items/import \
  -H "Authorization: Bearer $ARENA_IMPORT_TOKEN" \
  -H 'Content-Type: application/json' \
  --data-binary @- <<'JSON'
{
  "collection": 1,
  "items": [
    {"type": "knowledge", "text": "Water forms from diatomic hydrogen and diatomic oxygen."},
    {
      "type": "passage",
      "title": "早发白帝城",
      "text": "朝辞白帝彩云间，千里江陵一日还。\n两岸猿声啼不住，轻舟已过万重山。",
      "attribution": {"author": "李白", "period": "唐"}
    }
  ]
}
JSON
```

YAML 示例（单篇 `classical` 合并格式，可省略 `type` 由 `translation` + `comprehension` 自动推断；也可放入 `items` 数组批量导入）：

```sh
curl -fsS http://localhost:8765/api/v1/items/import \
  -H "Authorization: Bearer $ARENA_IMPORT_TOKEN" \
  -H 'Content-Type: application/yaml' \
  --data-binary @- <<'YAML'
collection: 1
type: classical
source_id: poem_demo_01
category: 古诗词
title: 夜泊江畔
attribution:
  author: 周行
  period: 唐
translation:
  units:
    - id: 1
      original: 江月照孤舟，风清夜色幽。
      translation: 江上的明月照着孤单的小船，清风吹拂，夜色清幽。
      glosses:
        - term: 孤舟
          meaning: 孤单的小船
comprehension:
  theme:
    core_message: 抒发江上独行的孤寂与清幽之感。
YAML
```

响应包含条目与子考点变更统计：

```json
{"added": 1, "updated": 0, "skipped": 0, "targets_added": 3, "targets_updated": 0, "targets_archived": 0}
```

同一知识集内 `classical` 按 `source_id` 执行幂等 upsert，并按稳定 `key` 对齐：规格与条目语境均未变的子考点保留 `Card` 与个人 FSRS 进度；规格或条目渲染语境变更的子考点换卡并保留该 `key` 的进度（重排基于下标的细节会改变 `key` 所指内容）；新增的确定性子考点立即就绪，移除的子考点归档；`note` 与 `misconception` 由 worker 异步生成并校验后发布。若同知识集已存在相同古文正文但 `source_id` 不同，接口会返回 HTTP 409 冲突。

### 命令行导入古文（`import_classical`）

`manage.py import_classical` 支持单个合并 YAML、`final/` 目录，或包含 `translations/` 与 `comprehension/` 子目录的成对目录。默认 Compose 仅挂载 `/data` 到 `web` 容器，执行前请先将 YAML 文件复制到数据卷（例如 `docker compose cp` 到 `/data/classical`）或挂载对应目录，再传容器内可读路径：

```sh
# 预览导入或幂等同步差异，不写入数据库（新知识集名会在正式导入时自动创建）
docker compose exec web python manage.py import_classical /data/classical --collection 五年级古文 --dry-run

# 正式导入（成对目录如存在未配对文件，默认报错；可加 --skip-unpaired 跳过并警告）
docker compose exec web python manage.py import_classical /data/classical --collection 五年级古文 --skip-unpaired
```

### 批量刷新与重新拆解（`refresh_cards`）

`refresh_cards` **必须指定筛选条件**（`--all`、`--collection` 或 `--item`）；`--kind` 仅用于过滤类型（可选 `knowledge`／`passage`／`classical`／`all`，默认 `knowledge`）。传入 `--redecompose` 时，`passage`／`classical` 同步重算子考点（仅在需要重新渲染时为 `note`／`misconception` 入队 `card` 任务，未变更且已有有效卡的子考点不会重新入队），`knowledge` 入队异步 `decompose` 任务：

```sh
# 预览全部在用 knowledge 条目，不写入数据库
docker compose exec web python manage.py refresh_cards --dry-run --all

# 指定条目、知识集或类型过滤
docker compose exec web python manage.py refresh_cards --item 42 --item 43
docker compose exec web python manage.py refresh_cards --collection 地理常识 --kind all

# 重新拆解指定类型条目（新卡或新结果校验通过前保留旧卡）
docker compose exec web python manage.py refresh_cards --collection 五年级古文 --kind classical --redecompose
```

`--all` 不可与 `--collection` 或 `--item` 同时使用。大批量刷新或重拆解建议在无学生对战时执行，以免延后后台其他出题任务（现有就绪学习卡仍可正常用于自学和开赛 PK）。

## 模型、环境变量与评测工具

| 用途 | 默认模型 | 密钥 | 可覆盖配置 |
| --- | --- | --- | --- |
| 拆解与出题 | MiniMax-M3.1-Flash | MINIMAX_API_KEY | CARD_MODEL_URL、CARD_MODEL、CARD_MODEL_KEY、CARD_REASONING_EFFORT |
| 语音判题 | stepaudio-3-chat-preview | STEPFUN_API_KEY | VOICE_MODEL_URL、VOICE_MODEL、VOICE_MODEL_KEY |

模型配置使用上述提供商兼容的 Chat Completions 接口。未显式设置 `CARD_REASONING_EFFORT` 时，只要 `CARD_MODEL_URL` 或 `CARD_MODEL` 包含 `minimax`（不区分大小写）就默认发送 `reasoning_effort=max`，否则省略；设为空字符串可显式省略。语音适配器发送单声道 PCM WAV，服务器默认不持久化判题录音（仅在内存中判完即弃）；浏览器临时保留当前录音以便学生附加到判题类反馈中，提交后经 SHA-256 校验一致才写入数据卷 `feedback_audio/` 供管理员调试（详见[已确认规则](docs/v1-rules.md#用户反馈)）。

常用定时与运行环境变量（Compose 部署写入 `.env` 后重建容器生效）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `QUICK_SECONDS` | `10` | `cloze` 单空快速回想阈值（秒，自卡片展示算至停录） |
| `EXTRA_BLANK_SECONDS` | `5` | `cloze` 每增加一空追加的快速回想阈值（秒） |
| `OPEN_QA_QUICK_SECONDS` | `15` | `open_qa` 口述题快速回想阈值（秒，自卡片展示算至停录） |
| `ARENA_TIME_ZONE` | `Asia/Shanghai` | 统计与导出的本地时区 |
| `MODEL_PROXY` | 空 | 为模型请求指定 HTTP 代理 |

### 导出用户反馈

`manage.py export_feedback` 把用户反馈快照导出为 UTF-8 JSONL，并把判题录音一并复制到独立目录（支持 `question`／`grading` 共 7 个预设原因，见[已确认规则](docs/v1-rules.md#用户反馈)）：

```sh
PY=/home/rlan/anaconda3/envs/mykik_py311/bin/python
# 导出全部反馈（feedback.jsonl）与可用录音（audio/）
"$PY" manage.py export_feedback --output .data/feedback-export

# 组合筛选：对战场景、待处理、判题类、2026-12-01 起（含）；--no-audio 只导 JSONL 不复制录音
"$PY" manage.py export_feedback --output /tmp/feedback-export --scene duel \
  --status open --category grading --reason correct_marked_wrong --since 2026-12-01 --no-audio

# 生产容器内导出（写入数据卷，可用 docker compose cp 取回）
docker compose exec web python manage.py export_feedback --output /data/feedback-export
```

命令在 stdout 打印导出条数、复制的录音数和按原因统计；某条记录引用的录音在磁盘上缺失时会在 stderr 警告，并以 `audio_missing_on_disk: true` 继续导出其余记录。导出内容包含学生标识与判题快照，属私密数据：**请将 `--output` 指向非共享、非 Web 服务的全新空目录**；命令以仅所有者可访问的权限（目录 `0700`、文件 `0600`）创建输出，已有目录须为空且仅所有者可访问。

### 知识点出题基准评测

仓库内置知识点出题基准集 `benchmarks/knowledge_cards.json` 与评测脚本 `scripts/eval_card_prompts.py`，用于离线校验或在线对比新旧出题提示词：

```sh
PY=/home/rlan/anaconda3/envs/mykik_py311/bin/python
# 离线校验基准样例的合规性与多样性
"$PY" scripts/eval_card_prompts.py --mode offline

# 在线对比少量样例的真实模型出题效果
"$PY" scripts/eval_card_prompts.py --mode live --runs 1 --limit 3

# 从 SQLite 数据文件只读导出在用 knowledge 条目用于整理基准集
"$PY" scripts/eval_card_prompts.py --export-sqlite .data/arena.sqlite3 --output .data/exported-items.json
```

## 数据迁移

迁移前暂停写入，然后归档卷。备份包含账号、哈希后的密码、复习进度、卡片版本、待处理任务、比赛记录、用户反馈快照与判题录音，以及 Django 会话密钥。

```sh
docker compose stop web worker
docker compose run --rm --no-deps -T --entrypoint tar web -C /data -czf - . > arena-data.tgz
docker compose up -d
```

将归档和环境配置安全地拷到新服务器，在**新的空数据卷**中恢复，再启动并迁移数据库：

```sh
docker compose build web
docker compose run --rm --no-deps -T --entrypoint tar web -C /data -xzf - < arena-data.tgz
docker compose up -d
```

使用局域网 HTTPS 时，Caddy 的签发密钥单独保存在 `lan_tls` 卷中。迁移此卷可保留设备已有的信任关系；重新签发时需在设备上信任新的根证书。

## 本地开发与验证

```sh
PY=/home/rlan/anaconda3/envs/mykik_py311/bin/python
"$PY" -m pip install -r requirements.txt
"$PY" manage.py migrate
"$PY" manage.py createsuperuser
"$PY" manage.py runserver 127.0.0.1:8000
# 另一个终端使用同一解释器与相同的模型环境变量
"$PY" manage.py worker
```

本地运行使用 `.data/`，也可以用 `ARENA_DATA` 指向独立目录。Django 本地进程读取已导出的环境变量，Compose 从 shell 和 `.env` 读取配置。

```sh
"$PY" manage.py test -v 2
"$PY" manage.py makemigrations --check --dry-run
"$PY" scripts/eval_card_prompts.py --mode offline
ruff check .
git diff --check
```

如已安装 Python Playwright，可运行 `ARENA_TEST_BROWSER=/path/to/chrome "$PY" manage.py test arena.test_language -v 2`（或全量 `manage.py test -v 2`），在 Chromium 的电脑和手机视口验证双语切换、古文与 `open_qa` 学习／对战、单篇条目范围选择、子考点管理、上传错误本地化以及带软判题 `+3s` 罚时的双人对战流程。

回归测试覆盖三层架构与无损迁移、语言偏好、访问权限、YAML／JSON／CSV 幂等导入、批量刷新与重拆解、覆盖率调度与 FSRS、同音字词与 `exact_term`／`verbatim`／`open_qa` 判题、匹配交集、半对罚时与结算路径、奖牌、格式感知反馈以及断线／超时结算；测试使用独立数据库及模拟模型，无需模型额度。
