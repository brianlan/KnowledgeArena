# KnowledgeArena

面向电脑和手机浏览器的语音学习与双人抢答应用。顶部可随时切换简体中文或 English，默认简体中文。登录后语言偏好随账号同步，学习材料、题目、答案和解释使用原文语言。管理员组织知识集并导入材料，学生通过填空、口答和间隔复习学习，也可以参加邀请赛和匹配赛。[首版规则](docs/v1-rules.md) · [Stitch 设计稿](.stitch/designs/training-room.png)

## 核心功能

- **双语界面与共享题库**：全站支持简体中文与 English 即时切换（未登录保留在浏览器 Cookie，登录后随账号同步）；学习条目分为知识点（`knowledge`）和诗词／节选（`passage`），题干、答案与解释保持材料原语言。
- **FSRS 间隔复习自学**：可选单轮题量（1 至 100 题，默认 20 题），按到期优先抽取，不足时从未学条目中随机补足并打乱顺序；卡片正面仅展示知识集、类型与题干（隐藏条目标题防止泄题），背面揭晓各空答案、解释与条目标题；支持 **跳过（Skip）**、**忘记了（Forgot）**、**语音作答（Speak）** 以及录音中随时取消重录。
- **双人实时语音抢答 PK**：支持定向邀请与共享知识集交集随机匹配；开赛时临时独立生成对战题目（不参照当前自学卡），生成 2 道题（1 题或 2 题局按实际题量）后双方即可准备，其余题目在准备与对战期间继续生成；连续三次失败的题会被跳过，全部任务结束后按实际完成的题结算；知识点出题聚焦小学五年级至初一核心考点，单概念严格 1 空、成组考点最多 3 空，示例仅作辅助理解不入题；每题限时 30 秒、揭晓 7 秒，支持生成等待自动续题、提交前取消重录、掉线重连与后台超时结算。
- **语音判题与半对罚时机制**：语音判题支持声学同音字词容错并拦截明显错误词汇；知识点对战启用软判题（捕获核心含义但仅略去次要细节的空判为 `partial`，整题含至少一空 `partial` 且无 `incorrect` 时记为半对并加罚 3 秒），先手半对时本轮保留最多 3 秒（不超过 30 秒截止）的反超窗口；诗词／节选对战仍须全部空完整正确才得分。
- **个人统计与排行**：训练室首页展示今日待复习数、近 7 天练习量、口答正确率与累计奖牌；排行榜按学生累计奖牌数降序排列。

## 启动

需要 Docker 与支持可选 `env_file` 的 Compose。首次部署时，复制环境配置并填入两个模型密钥。已导出的同名环境变量也可供 Compose 使用。

```sh
cp -n .env.example .env
docker compose up --build -d
docker compose exec web python manage.py createsuperuser
```

电脑打开 [本机应用](http://localhost:8765)。登录管理员账号后，在 **管理（Manage）** 创建学生和知识集、导入材料。在 **管理条目与出题任务（Manage items & jobs）** 可以查看出题状态、预览卡片、重生成、修改或归档条目。修改账号密码可运行 `docker compose exec web python manage.py changepassword USERNAME`。如果修改了 `.env` 中的 API 密钥或其他环境变量，执行 `docker compose up -d` 即可重建受影响容器并保留现有数据卷。

程序由 Django Web 进程和独立出题 worker 组成，数据保存在命名卷 `arena_data`。SQLite 事务把入队和导入作为一次写入；worker（默认 3 个工作线程）在事务外调用模型，并校验任务版本后发布卡片，同时负责推进已超时的对战房间。适用于首版单机、小规模使用。Web 与 worker 应共用同一个本地数据卷。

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

## 管理员批量导入

网页支持逐行粘贴知识点、保留原始换行的诗词／节选，以及 UTF-8 CSV。CSV 列为 `type,text,title,collection`，其中 `title` 可空（去除首尾空白后最多 240 字符），`collection` 缺省时使用网页当前选中的知识集 ID；CSV 文件上限 4 MB，多行字段需用双引号包围。每次导入上限为 1,000 条（请求体上限 9 MiB）。重复正文在同一知识集内跳过（`knowledge` 去除首尾空白、`passage` 保留首尾空白与换行）；格式错误会给出行号，整批回滚。

脚本使用 `POST /api/v1/items/import`。管理员在服务器 `.env` 配置一个高熵 `ARENA_IMPORT_TOKEN`，重新创建 Web 容器后生效。令牌仅用于写入导入接口。知识集 ID 可在管理员登录后访问 `GET /api/library` 从响应的 `collections` 数组中查看。以下示例假定知识集 ID 为 1，调用者已导出同一枚令牌：

```sh
curl -fsS http://localhost:8765/api/v1/items/import \
  -H "Authorization: Bearer $ARENA_IMPORT_TOKEN" \
  -H 'Content-Type: application/json' \
  --data-binary @- <<'JSON'
{
  "collection": 1,
  "items": [
    {"type": "knowledge", "text": "Water forms from diatomic hydrogen and diatomic oxygen."},
    {"type": "passage", "title": "早发白帝城", "text": "朝辞白帝彩云间，千里江陵一日还。\n两岸猿声啼不住，轻舟已过万重山。"}
  ]
}
JSON
```

响应为 `{"added": 2, "skipped": 0}`。每行也可单独指定 `collection`。成功入队后 worker 自动生成卡片，模型出错会重试，连续三次失败后可在管理页重新生成。刷新成功时才替换旧卡，保留个人复习进度。

### 批量刷新学习卡

提示词或题库规则升级后，可通过 `refresh_cards` 批量为在用条目入队重生成（默认仅针对未归档的 `knowledge` 条目，新卡生成并校验成功前会保留旧卡）：

```sh
# 预览全部在用 knowledge 条目，不写入数据库
docker compose exec web python manage.py refresh_cards --dry-run --all

# 小范围试跑指定条目或按知识集刷新
docker compose exec web python manage.py refresh_cards --item 42 --item 43
docker compose exec web python manage.py refresh_cards --collection 地理常识

# 确认无误后刷新全部在用 knowledge 条目（也可传 --kind passage 或 --kind all）
docker compose exec web python manage.py refresh_cards --all
```

预览时请使用与正式执行相同的筛选参数；`--all` 批量刷新建议在无学生对战时执行（复习出题与 PK 题目共用后台 3 个 worker 线程并按入队顺序处理，大批量任务可能延后新开对局出题，但现有学习卡仍可正常复习）。

## 模型、录音与提示词评测

| 用途 | 默认模型 | 密钥 | 可覆盖配置 |
| --- | --- | --- | --- |
| 自学与 PK 出题 | MiniMax-M3.1-Flash | MINIMAX_API_KEY | CARD_MODEL_URL、CARD_MODEL、CARD_MODEL_KEY、CARD_REASONING_EFFORT |
| 语音判题 | stepaudio-3-chat-preview | STEPFUN_API_KEY | VOICE_MODEL_URL、VOICE_MODEL、VOICE_MODEL_KEY |

模型配置使用上述提供商兼容的 Chat Completions 接口。未显式设置 `CARD_REASONING_EFFORT` 时，使用 MiniMax 出题模型会默认发送 `reasoning_effort=max`，切换为其他提供商或将其设为空字符串时会省略该字段。语音适配器发送单声道 PCM WAV，只在内存中处理录音，保存逐空结果和评级；录音判完即弃，唯一例外是学生显式提交判题类反馈并附带录音时，SHA-256 校验一致后存入数据卷 `feedback_audio/` 供管理员调试（详见[首版规则](docs/v1-rules.md#用户反馈)）。配置 `MODEL_PROXY` 可为模型请求指定 HTTP 代理；容器内的代理地址须能从容器访问。另有 `QUICK_SECONDS`（默认 10 秒）、`EXTRA_BLANK_SECONDS`（默认 5 秒）和 `ARENA_TIME_ZONE`（默认 `Asia/Shanghai`）可在 `.env` 中配置。

### 导出用户反馈

`manage.py export_feedback` 把用户反馈快照导出为 UTF-8 JSONL，并把判题录音一并复制到独立目录，供离线迭代判题与出题提示词：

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

命令在 stdout 打印导出条数、复制的录音数和按原因统计；某条记录引用的录音在磁盘上缺失时会在 stderr 警告，并以 `audio_missing_on_disk: true` 继续导出其余记录。

导出内容包含学生标识与判题快照，属私密数据：请把 `--output` 指向全新的空目录，放在非共享、非 Web 服务的位置。命令以仅所有者可访问的权限（目录 `0700`、文件 `0600`）创建输出；目标目录已存在时必须为空且仅所有者可访问，否则拒绝写入，也不会删除或替换旧导出。对同一目录的并发导出只会成功一次（`feedback.jsonl` 独占创建），其余导出会被拒绝且不影响已成功的导出。

PK 的 Stop & submit 会结束采样，将录音的 SHA-256 摘要发送给服务器登记停录时刻，再上传录音。服务器校验内容与摘要一致，并按计入知识点半对 `+3 秒` 罚时后的等效时刻结算（详见[首版规则](docs/v1-rules.md#对战)）。每题最多一分。先手判题尚未返回或处于半对反超窗口时，本轮会等待。揭晓结束而下一题仍在生成时，房间停留在当前题并显示「正在生成下一题…」，题目可用后自动继续并重新给予完整 30 秒。刷新比赛页可重连到当前回合；后台 worker 也会推进已超时的对局并结算实际完成的回合。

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
"$PY" manage.py test
"$PY" manage.py makemigrations --check --dry-run
ruff check .
git diff --check
```

如已安装 Python Playwright，可运行 `ARENA_TEST_BROWSER=/path/to/chrome "$PY" manage.py test`，在 Chromium 的电脑和手机视口验证语言切换、表单草稿、自学防泄题卡片正反面、录音取消重录以及带软判题 `+3s` 罚时的双人对战流程。

回归测试覆盖语言偏好、访问权限、幂等导入、批量刷新与换版、可配置抽题与 FSRS、同音字词判题、语音判题故障、匹配交集、半对罚时与结算路径、奖牌以及断线／超时结算；测试使用独立数据库及模拟模型，无需模型额度。
