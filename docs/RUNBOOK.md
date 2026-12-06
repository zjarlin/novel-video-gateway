# 运行手册：一本小说 → 成片（tela-rocm + novel-video-gateway）

> 目标：在天津 DCU 上用 tela-rocm 跑 MiniMax-H3 图生视频，由 182 上的网关把整本小说切成集、
> 出分镜提示、配音、逐镜头 H3、拼接成片。**增量可续、按需加载、失败可原地重试**。
> 模型不读全文，只写四条英文画面提示 + 调一个工具。

主机地址一律走环境变量，本文不写死任何内网 IP：

```sh
export GATEWAY_HOST=127.0.0.1          # 网关机（本机自查用 loopback）
export NOVEL_PORT=18461                # /etc/novel-video.env 的 NOVEL_PORT
export TELA_BASE=http://127.0.0.1:8032 # /etc/novel-video.env 的默认值
export DCU_HOST=tianjin                # ssh 别名
export NOVEL_DATA=/var/lib/novel-video-gateway   # 服务里的 StateDirectory
export WORKSPACE=<24 位 workspace id>
```

---

## 1. 拓扑与端口：两个 8032，别混

| 层 | 监听 | 是什么 | 直连要带什么 |
|---|---|---|---|
| DCU 容器 `mmh3` 内 | `0.0.0.0:8032` | `uvicorn tela_rocm.server:app`，由 `tela-rocm.service` 用 `docker exec` 拉起 | 无鉴权 |
| DCU 宿主机 | `0.0.0.0:8032` | `/opt/mmh3/mmh3d.py`：ComfyUI 的鉴权网关 + 按需启停容器 + OpenAI 兼容入口 | `Bearer $MMH3_API_KEYS`，否则 `/health` 就是 401 |
| 182 | `127.0.0.1:8032` | `tela-tunnel.service`：`ssh -N -L 127.0.0.1:8032:<容器 bridge>:8032` | 无鉴权，绕开 mmh3d |

- **182 上的 `127.0.0.1:8032` 是 tela，不是 mmh3d。** 要 `Bearer` 的那种是宿主机上的 8032。
- 网关服务：`novel-video.service` → `127.0.0.1:$NOVEL_PORT`，配置唯一真源 `/etc/novel-video.env`。
- 对外：`https://cf.lyokm.cn/novel`（canvas-proxy 挂 `/novel`）、`https://comfyui.lyokm.cn`（ComfyUI 8031）。
- GPU 出片目录 `/mmh3/out/tela/<jobid>/`；网关产物 `$NOVEL_DATA/<workspace>/<集>/<provider>/`。

`tela-rocm.service` 的两个细节决定了重启是否干净：`ExecStartPre`/`ExecStop` 都
`pkill -f "python -m uvicorn tela_rocm"`，且 `KillMode=process`（只杀 `docker exec` 客户端，
不连带杀容器）。少了这两条，stop 会留下孤儿进程占着 8032，之后每次 restart 都
`address already in use`，只能手工进容器 kill。

---

## 2. 前置检查（每次推进之前）

```sh
# 1) tela 活着吗；busy 才是真的"有活"，idle_seconds 只是最近一次请求的时间
curl -sS "$TELA_BASE/health"            # {"ok":true,"loaded":true,"idle_seconds":..,"queued":0,"running":0,"busy":false,"jobs":N}

# 2) 网关活着吗
curl -fsS -o /dev/null -w '%{http_code}\n' "http://$GATEWAY_HOST:$NOVEL_PORT/"

# 3) 网关日志（服务名是 novel-video，不是 sub2api）
ssh "$GATEWAY_HOST" 'journalctl -u novel-video -n 50 --no-pager'

# 4) GPU 侧容器；mmh3 是 restart=no 的，被 mmh3d 停掉后要人工 docker start
ssh "$DCU_HOST" 'docker ps -a --filter name=mmh3 --format "{{.Names}} {{.Status}}"'

# 5) 磁盘：根分区写满 = 渲染中途写盘失败
ssh "$DCU_HOST" 'df -h /'
```

`/health` 的 `busy` 字段（`queued>0 or running>0`）是给外层 supervisor 用的：一次渲染可以
35 分钟没有任何 HTTP 流量（调用方 5 秒轮询一次，而轮询会随隧道断开），所以「最近没有请求」
绝不能被当成「没在干活」。mmh3d 曾经就按 20 分钟 idle 把正在解码的容器停了。

---

## 3. 推进一集的完整流程

### 3.1 看清这一集的四个镜头（不要抄原文）

```sh
curl -sS -X POST "http://$GATEWAY_HOST:$NOVEL_PORT/call" \
  -H 'content-type: application/json' \
  -d "{\"name\":\"novel_shots\",\"arguments\":{\"workspace\":\"$WORKSPACE\",\"episode\":4}}"
```

`storyboard()` 是**等距抽句**（`j = i*(len-1)//3`），必然抽到过场废话。它返回的 `scene` 只用来
判断「这一段在讲什么」，**不要**直接喂给模型生成提示词，更不要喂原文。

### 3.2 写四条英文画面提示

每条 40–90 词，中文场景用英文写：景别 + 主体 + 动作 + 环境 + 光线 + 时代服装 + 同一人物外观一致；
结尾统一 `cinematic film still, no text`。**每条必须有一个明确的运动动词**（push in / pan /
turns / runs / lifts / drifts）——这是「画面动不动」的唯一决定因素：

| 后缀 | mean \|ΔY\| | 近重复 |
|---|---:|---:|
| `subtle natural motion, slow camera push-in` | 2.92 | 35.8% |
| `strong clear motion, camera pushes in and pans` | 8.07 | 0.8% |

同首帧、同 seed 4242、同 124 帧，只有措辞不同。所以：
- 广角/中景/动作 → `MOTION_STRONG`（默认）
- 只有「确实该几乎不动」的近景/肖像 → `MOTION_STILL`（仍带一个具体动作，避免冻住）
- 单个镜头可以覆盖：shot 里写 `"motion": "the river floods the street"`，原样拼在提示词后。

### 3.2.1 旁白长度 → 帧数 → DCU 成本

`storyboard()` 按四格等距抽句，再把每格补到 `NOVEL_NARRATION_MIN`（默认 34）字；`narration_text()`
只允许在句号/感叹号/问号处截断，单句超长才退到逗号。**每格旁白 20 字是硬下限**：H3 帧网格是
17k+5，最低 124 帧（≈5 s），再短也要付一次完整渲染。

| 旁白字数 | 秒（≈4.2 字/秒） | H3 帧数 | 单镜头 DCU 时间（K100_AI，6 步） |
|---:|---:|---:|---|
| 10 | 2.4 s | 124（地板） | ~5 min（白烧） |
| 20 | 4.8 s | 124 | ~5 min |
| 34 | 8.1 s | 209 | ~20 min |
| 48 | 11.4 s | 294 | ~35 min |
| 60 | 14.3 s | 347 | ~45 min |
| >62 | >15 s | 362（天花板） | 末帧冻结 `tpad clone` |

一集 4 格、旁白都在 45–55 字时，整集约 **2 小时**。所以：
- 不要为了提高"信息量"把每格写到 60 字——单集成本翻倍，而 H3 的 15 s 上限会把多余部分冻成静帧。
- 也不要让某格掉到 20 字以下（等距抽句 + 首句只有 6 字时很容易）——那是 5 分钟换 2 秒。

实测（2026-12-07 ep4/ep5 用 `NOVEL_NARRATION_MIN=34`）：ep5 第一格 23 字 → 158 帧（>124，安全）；
ep4 四格 45–55 字 → 277–328 帧。**`NARRATION_MIN_CHARS` 只保证"素材块"够长，`narration_text()`
仍可能在第一个句号处提前收尾**（23 字就是这么来的）；判断是否安全只看最终帧数是否 > 124。

### 3.2.2 旁白文本卫生：作者感言、拼音规避词

转载站的正文不是干净稿，`storyboard()` 在切句之前要做两层清洗；漏一层就会直接念错：

- **作者感言**（`META`）：章节末尾的「（一更完毕，求票求推荐…书评区留言，多谢大家）」。
  早先的 `META` 只认 `求收藏/求订阅/一更/两更` 这类词，不含 `更完毕`/`多谢大家`，
  于是 ep7 的第四格把整段感言当正文念了。现在 `META` 已覆盖常见的末尾话术。
- **拼音规避词**（`recover_pinyin()`）：出版/转载方为了绕审核，把「性/日/色/阴/精/淫」
  等字写成带声调的拼音（`龙xìng最yín`、`生xìng`、`yīn间`、`rì子`）。TTS 会把 `xìng`
  当英文音节念，字幕显示拉丁字母。`recover_pinyin()` 按最长匹配还原，含歧义的单字用
  相邻汉字做 bigram（`shì女`→侍女、`jì院`→妓院、`风sāo`→风骚）；只认带声调的写法，
  正文里的英文不受影响。2026-12-07 对样例书 379 章全量扫描后残留为 0。

**改这两层会改变 `storyboard()` 的输出 → 变 `enqueue()` 的 job id → 老 job 不会自动复用。**
这次修复后 ep7 的 shot1/2 旁白从「龙xìng…生xìng」变成「龙性…生性」，job id 也随之
从 `13674b37` 变成 `017f8522`；旧 job 必须显式标成 `failed / superseded: <原因>`，
否则队列里会同时挂着两个 ep7。ep4/ep5/ep6 旁白不含拼音，job id 不变，已渲的帧继续命中。

自检（不依赖模型）：

```sh
python3 - <<'EOF'
import json,re,sqlite3,sys
sys.path.insert(0,'/opt/novel-video-gateway'); import workflow as w
db=sqlite3.connect('file:/var/lib/private/novel-video-gateway/queue.sqlite?mode=ro',uri=True)
parts=json.loads(db.execute('select chapters from books').fetchone()[0])
pat=re.compile(r'[A-Za-z]+[āáǎàēéěèīíǐìōóǒòūúǔùüǖǘǚǜ]')
left=[m.group(0) for _,body in parts for m in pat.finditer(w.recover_pinyin(body))]
print('leftover pinyin:',len(left),left[:10])
EOF
```

### 3.2.2 四条提示词之间必须"换画面"，不只是"换文字"

H3 只认画面，不认剧情。四条提示词各自动笔时容易犯三个错误，实测都出现过：

| 错误 | 例子（ep7） | 后果 |
|---|---|---|
| 同一房间同一动作连拍 | shot2 搂肩大笑，shot4 举纸片说话，都是"两人在烛光里" | 四个镜头剪出来像同一段素材重复 |
| 画了"讲道理"而不是"发生事" | shot3 旁白"世上本没有鬼妖，只有人造妖"，画面是"手指划地图" | 观众看不到旁白在说的东西 |
| 一条里塞两个时间点 | "先特写年轮，再摇到星空，然后天亮" | H3 只渲 5–15 s，后半段必被裁掉 |

写之前先做一次**景别/地点/时间**的三维分配：四条尽量不要落在同一格里（近景/中景/广角 × 室内/室外 ×
夜/晨）。如果原文确实是一段室内对话，那就换**机位**（正面/侧后/过肩）、换**主体**（人物/手部/道具/
影子）、换**光线**（灯芯/窗外雪光）。每条只写一个瞬间，把"然后"留给下一格。

**旁白与画面不必逐字对应，但必须同一件事**。旁白在讲"人比妖可怕"，画面就给他手上沾血的细节，
而不是无关的地图。

### 3.2.3 未成年与裸露：图像模型不会拦，但成片不能发

2026-12-07 实测：把 `a naked young scholar` 放进 2×2 storyboard 提示词，`gpt-image-2` 照样
在 38 秒内出图（`OK images 4`），**不会**报错或拒答。所以「安全过滤会挡住」这个假设不成立 ——
裸体真的会被画出来，然后被 H3 一动起来，最后进成片。这类问题只能在**排队前**用文字检查。

排队一批之前扫一遍：

```sh
python3 deploy/scan_prompts.py   # 对 queued/running 的每个 shot 跑 naked|nude|topless|undress|bare-chested
```

2026-12-07 全队列扫出 8 处，分两类处理：

- **改写（3 处，成本 0.8 h）**：ep6 shot3/shot4、ep7 shot1 都写了 `naked young scholar`。原文只说
  「那人关好门，确认没人发现」，没有裸体要求 —— 改写成 `a loose robe hanging open over his
  undershirt` / `in a loose robe` 即可，画面、剧情、旁白都不受影响。
- **保留（5 处）**：ep9/ep10/ep11 的 `bare-chested ... robe half off` 是「半夜打斗、睡袍半脱」，
  是剧情里的战斗状态，不是色情。**判断标准是旁白在演什么，不是 grep 到哪个词**。

改写排队中 job 的提示词（job 必须是 `queued`，`running` 改了不生效）：

```sh
python3 deploy/rewrite_prompts.py 6 /tmp/ep6.json    # {"3": "new prompt", "4": "..."}
```

它先备份 `queue.sqlite.bak-<时间戳>`，再只改指定 shot 的 `prompt`，旁白/帧数/其他镜头不动；
对非 `queued` 的 job 直接拒绝。当前线上还在跑的 ep5 是 `running`，不要对它用这个脚本。

### 3.3 排队

```sh
curl -sS -X POST "http://$GATEWAY_HOST:$NOVEL_PORT/call" \
  -H 'content-type: application/json' \
  --data-binary @adv4.json
# -> {"job":"<24 位 job id>","workspace":"..."}
```

`adv4.json`：

```json
{"name":"novel_advance","arguments":{
  "workspace":"<workspace>","episode":4,"provider":"local",
  "prompts":["...","...","...","..."],
  "variant":"motion2"}}
```

- `provider`：`local`（本地生图）或 `gpt`（gpt-image-2 一张 2×2 联系表裁四格）。
- `variant`：换 seed。**同一个 prompts 想强制重渲**才用它；它会连帧图一起重做。
- 已完成的集**不要**为了「看状态」而 advance —— `GET /workspaces/<id>` 才是查询。

### 3.4 轮询进度（客户端做，不要让模型循环）

```sh
curl -sS "http://$GATEWAY_HOST:$NOVEL_PORT/workspaces/$WORKSPACE" |
  python3 -c 'import json,sys;d=json.load(sys.stdin);print([(j["id"][:8],j["num"],j["state"],j["stage"],j["done"],j["total"],j["error"]) for j in d["jobs"][:4]])'
```

`stage` 的语义：
- `frame{i}` / `voice{i}` / `shot{i}` —— 第 i 个镜头在做什么
- `shot{i}:dY=4.7` —— 该镜头渲完，顺便报了实测运动能量；`(near-static)` 说明 < 1.5，提示词太软
- `complete:h3` 全动态；`complete:h3-fallback` 含静帧（服务端显式开了 `H3_FALLBACK=1`）；
  `complete` 纯幻灯片
- `failed` + `error`：整集失败，中间产物全在，可原地重试

成片：`GET /jobs/<job id>/video`（服务端缓存，**不是归档**）。

---

## 4. 增量与缓存语义（最重要的一节）

每个产物文件名 = 其输入列表的 sha256 前 24 位。所以「改了什么」直接决定「重算什么」：

| 产物 | 缓存键包含 | 改了这些会重算 |
|---|---|---|
| `frame{i}-*.png` | `COMFY_MODEL`（或 `IMAGE_MODEL`）+ `LOCAL_STYLE` + `LOCAL_NEGATIVE` + 提示词 | 换模型/风格/提示词 |
| `voice{i}-*.wav` | 旁白文本 + 音色 profile | 改台词/音色 |
| `h3raw{i}-*.mp4` | 首帧名、seed、backend、`H3_RENDER_TAG`、`H3_MODEL`、`H3_STEPS`、**帧数**、完整提示词（含 motion 后缀） | 上述任一项 |
| `shot{i}-*.mp4` | 首帧名、配音名、秒数、backend、`H3_RENDER_TAG`、`H3_MODEL`、`H3_STEPS`、提示词 | 上述任一项，或换配音 |
| `episode-*.mp4` | 所有 shot 名 | 任一 shot 变了 |

两个关键细节：

1. **`seconds` 只通过帧数进入 raw 键**（`h3_frames()` 的 17k+5 网格）。5.0 s 和 5.2 s 旁白都
   要 141 帧 → 复用同一份 raw，只重做 fit。只换配音不会白烧 35 分钟 DCU 时间。
2. **`H3_RENDER_TAG` 是「解码路径变了」的唯一开关**，同时进本地段键和 tela 的服务端 job id。
   改了解码/采样路径就 bump 它（`tiled-vae-1` → `tiled-vae-2`），否则老集会复用旧段。
   注意这是**全局**开关：bump 之后所有未完成的集会重渲。要只重做一集，用 `variant`。

3. **分辨率不进 `render_tag`，但进服务端 job id**：`tela_render_tag()` 只拼
   `H3_RENDER_TAG|H3_UNET|H3_STEPS`（分辨率从 C 端固定 512×768，不是可变量）。tela 侧
   `content_id()` 把整个请求（prompt/width/height/frames/seed/steps）连同 `render_tag`
   一起 hash，所以改了帧数或尺寸不会撞上旧 job。**但本地 raw 文件名不含分辨率** ——
   若哪天真的换了输出尺寸，要同时 bump `H3_RENDER_TAG`，否则本地会复用同名的旧片段。
   验证方式（2026-12-07 实读代码）：`workflow.py:h3_raw_recipe()` 带 `h3_frames(seconds)`；
   `server.py:content_id()` 的 hash 输入是 `{"req": req, "render_tag": ..., "recipe": RECIPE}`。

历史坑（已修，2026-12-07）：raw 键曾经写成 `digest(recipe[:-4])` —— 对段键列表的负切片。
段键一加提示词，切片范围就悄悄缩了，raw 键不再覆盖 render_tag/model/steps/prompt，
bump tag 只是把旧片段重新 fit 一遍。现在由 `h3_raw_recipe()` 显式列字段。

---

## 5. 失败与重试

**严格模式**（生产配置 `H3_BACKEND=tela` + `H3_BACKEND_STRICT=1`）：tela 不可用、提交失败、
渲染报错、轮询超时、下载失败 —— 一律**整集 failed**，绝不静默回落 ComfyUI（那要 14–15 分钟/镜头，
而且会让「成片到底是不是 H3」无法判断）。帧/配音/`h3raw` 全部保留。

重试：**原样再 POST 同一个 `advance`**（同 prompts、同 variant、同 provider）。已完成的步骤
命中缓存直接跳过，中断的那个镜头从 `h3raw` 续，不会重烧 DCU。

为什么会自动续：
- 网关侧 `tela_h3_video` 用内容寻址 id POST；轮询 404（服务进程丢了未完成 job）→ 重提；
  `URLError`/连接断 → 继续等而不是失败。
- tela 侧 `submit()`：命中 `done` 返 `cached`，命中 `queued`/`running` 返 `attached`，
  命中 `error` 返 **`retried`**（重置并重新入队）。最后这条很重要：id 是请求的纯函数，
  如果 error 态也 attached，那这个 id 会**永久**钉在失败上，只能重启 tela 才能重试。
- tela 取回 mp4 后立即 `DELETE` 服务端副本（`TELA_CLEANUP=1`），所以网关落盘的 `h3raw*`
  是唯一拷贝；它必须活到 fit 成功。

**别在渲染中途重启**。真要重启（部署新代码），网关侧安全：重启后 worker 把 `running` 重置为
`queued`，重新 POST 会 attach 到 tela 上还在跑的那个 job。但**不要同时**重启 tela。

---

## 6. 收片与质检

```sh
python3 deploy/film_metrics.py "$VIDEO"            # 人读
python3 deploy/film_metrics.py "$VIDEO" --json-only | jq '.flags, .duplicates, .motion'
```

三个主指标（**按镜头**判，别只看整片）：

| 指标 | 合格线 | 参考 |
|---|---|---|
| `motion.near_duplicate_pct` 近重复（\|dY\|<1.5/255） | ≈ 0% | ep880 旧解码 31.6% |
| `motion.stalled_pct` 停顿（< 0.5×中位数） | < 5% | ep880 22% |
| `motion.mean_abs_delta` 平均 \|ΔY\| | ≥ 3（广角雪景这类天然低对比也至少 3） | 当前 124f 参考 5% 停顿 / ac17 0.83 |
| `duplicates.distinct_repeated_hashes` 跨位置重复 | 0 | ep880 **54** |

**episode 级 `autocorr.motion_energy` 对 4 段拼接不稳定**（每段自己的周期会被拼接打断；实测
ep2 各段 0.067/−0.104/0.716/0.389，整片 0.153）。整片 AC 只做趋势参考，判据用上表前三项。
`flags` 里出现 `stalls(...)` / `near-duplicates(...)` / `mid-freeze(...)` 就是没达标。

**`mid-freeze(...)` 是 2026-12-07 加的，专治「停顿百分比看不出是哪一种」**：如果一段连续
停顿从镜头 0.5 s 之后开始、且持续 ≥1 s，就直接报成
`mid-freeze(2.42s-3.75s, 32 intervals ...)` —— 这是观众能看到的「卡住再跳」，不是慢动作。
开头的停顿仍然走 `--skip-head` 的 `head-stalls` note；两者不会对同一段重复报警。
JSON 里对应 `motion.stall_runs`（以及 `motion_steady.stall_runs`），是 `{start_interval,
end_interval, intervals}` 的列表，最长在前。用它代替以前现写的 ps 脚本：

```sh
python3 deploy/film_metrics.py "$VIDEO" --json-only | jq '.motion.stall_runs'
```


2026-12-07 实测对照（第 3 集，40.7 s / 977 帧）：

| | 近重复 | 停顿 | mean \|ΔY\| | 重复哈希 |
|---|---:|---:|---:|---:|
| 旧提示词（04:05） | 39.3% | 23.9% | 3.23 | 0 |
| 新 motion2 提示词（05:55） | **0.5%** | **2.2%** | **6.54** | 0 |
| 每镜头 | shot1 0.0 / shot2 0.0 / shot3 2.1 / shot4 0.7 | ≤3.6% | 3.35 / 10.03 / 8.72 / 3.40 | 0 |

第 4 集（新 storyboard，旁白 45–55 字，shot1 243 帧）：

| | 近重复 | 停顿 | mean \|ΔY\| | ac17 |
|---|---:|---:|---:|---:|
| ep4 shot1 | 0.8% | 1.7% | 5.42 | 0.280 |

第 4 集完片（07:08，888 帧 / 37.0 s，`flags: ok`）：整体 4.5% 近重复、10.9% 停顿、mean |ΔY| 6.65、0 重复哈希；
但**整片数字掩盖了镜头差异**：

| ep4 | 近重复 | 停顿 | 最长停顿 | mean \|ΔY\| | ac17 |
|---|---:|---:|---:|---:|---:|
| shot1（243f） | 0.8% | 1.7% | 3 帧 | 5.42 | 0.262 |
| shot2（239f） | 0.4% | 0.8% | 1 帧 | 5.88 | 0.329 |
| shot3（209f） | 14.4% | 21.2% | 24 帧 | 8.38 | 0.149 |
| shot4（197f） | 3.6% | 17.9% | 32 帧 | 5.48 | 0.713 |

**按镜头归因（`--skip-head 0.5` 去头后）：**

- shot3：`--skip-head 0.5` 后 19.9% 停顿 / 14.8% 近重复仍在，`mean |dY| 8.55` —— 这个数字
  **不能**说明画面健康。208 个 interval 里有 23 个连成一段落在 0.42–1.38 s；1.38 s 处
  `dY = 79.59`，是中位数 6.68 的 **11.9×**，是一次**硬切**。抽帧核实（frame 30/32/33/34/36）：
  前 1.3 s 是母亲抱着婴儿坐在树根旁，1.4 s 之后直接变成一棵树干和雪地岩石，人物消失。
  提示词列了母亲/婴儿/白狗/和尚/举火把的人群，实际只生了母亲和婴儿 —— H3 对「一个镜头塞
  五个主体」的处理就是丢掉一部分再切走。**均值掩盖了硬切**，`af956c4` 已让 stage 行报
  `hard-cut`；人工复检时看 `stage` 的 `peak` / `peak_at`，别只看 mean。
- shot4：`--skip-head 0.5` 之后仍有 15.8% 停顿，且 32 个停顿帧是**连续一段**（2.33–3.67 s），
  抽帧 55/62/70/78 几乎逐像素相同，88 帧附近直接跳到日出。`ac17 = 0.700` 是**单调衰减**的
  自相关（lag1 0.99 → lag10 0.81 → lag20 0.59 → lag40 −0.15），是「先静后跳」的一次性起伏，
  **不是** VAE 分块周期；`film_metrics` 现在只在 lag 是**同奇偶邻居**之上的局部极大时才报
  `period-*`，这种情况改报 `slow-swing`。归因：提示词 `time-lapse ... then dawn light spreads
  ... and a young traveler walks out` 写了两个时间点，H3 用「先冻结、再跳」实现。一个镜头只写
  一个时间点。
**判据：成片级只看 0 重复哈希 + near-dup <10%；停顿要看每镜头，>15% 就回写具体提示词**
（把 `drifts/steps/lifts` 换成更明确的 `walks toward camera / turns / raises`），不要用整片均值掩盖。

两集合计 5 个镜头、全部 `flags: ok`，说明「motion 后缀 + 每条提示词带运动动词」这套写法是可复现的，
不是单次运气。反例是 04:05 那版 ep3：提示词里只有 `subtle natural motion`，四个镜头里两个的近重复
率 > 60%。

成片只在 `NOVEL_KEEP_DAYS`（默认 7 天）/ `NOVEL_KEEP_VARIANTS`（默认 1）内保留；
**完集瞬间 sweep 会删掉同目录下所有中间产物**（`h3raw*`、`shot*`、`frame*`、`voice*`）。
要留证据就在完集前拷出来（一个每 8 秒扫一次、等文件大小稳定的拷贝器就够）。

---

## 7. 显存与磁盘

```sh
# 真实占用（rocm-smi 在这台机器上不准，按 PCI 汇总 kfd）
ssh "$DCU_HOST" 'bash -lc "python3 /tmp/kfddev.py"'

# 空闲时清显存；有活会 409 busy
curl -sS -X POST "$TELA_BASE/v1/unload"
```

- `POST /v1/unload` 只在**确实空闲**时可用（`busy` 返回 409）。
- 一个任务死在加载/OOM 时会把块留在 caching allocator 里；tela 的 `unload()` 即使
  `renderer is None` 也会 `empty_cache()` + `ipc_collect()`，失败任务的异常路径也会调 `unload()`。
  少了这个，一次 OOM 会留下 ~20 GiB，之后每次渲染都在 10.29 GiB 处 OOM。
- **10.29 GiB 卡死在 kfd 里时，`unload` 也拿不回来**：只能 `systemctl restart tela-rocm`
  （会丢服务端 job，但内容寻址的 id 让重提不受影响）。
- `TELA_CLEANUP=1` 会在取回后删服务端副本，但失败的 job 目录会留在 `/mmh3/out/tela/`
  （16 个目录共 36 MB，不构成压力）。
- **磁盘（2026-12-07 实测，别再被 `docker system df` 骗）**：它报 `Images 33.94GB
  reclaimable`，但那只是「共享层 ×4 次」的重复计数 —— 真正没有任何容器引用的镜像只有
  **~1.0 GB**（9 个 `sub2api-desktop:*` 标签 + `python:3.12-slim`）。删完 `df` 只涨了 28 MB，
  因为共享层仍被在用的镜像持有。**永远不要 `docker image prune -a`**：`mmh3-comfy`（34.8 GB）、
  `gpt-sovits`（39.7 GB）、`edge-laya`（75.3 GB）、`hy-vllm`（33.7 GB）都被容器引用，
  其中 `mmh3` 就是正在跑的 ComfyUI + tela；`docker system df` 把 `mmh3-comfy` 的
  `33.65 GB SHARED` 算进「可回收」，删了要重拉 35 GB。
  判断「谁在用」只能用 `docker ps -a --filter ancestor=<id> --format {{.Names}}`，
  `--no-trunc` 的 `.Image` 是短 ID，前缀匹配容易失手。
- 真正有效、又安全的两处腾地方（同一天实测）：
  1. `/var/log/pcp/pmlogger` 的历史归档：`find /var/log/pcp/pmlogger -type f -mtime +2 -delete`
     → **+2.4 GB**（其中还有 `MiWiFi-CR8806-srv/` 这类别的机器的 120 MB/份归档，早就没用了）。
     pmlogger 仍在写当前文件，删旧归档不影响它。
  2. 停了两周以上的容器日志：`docker inspect -f {{.LogPath}} <name>` 然后 `: > 文件`
     → **+164 MB**（q14b 68 MB / emb 58 MB / hymt-dcu 33 MB）。只截断 `Exited` 的容器；
     运行中的容器日志（redis 160 MB、q4b 39 MB）不要碰。
  清理后根分区从 16 GB 可用变成 19 GB；一次 13 秒（~330 帧）i2v 的中间产物约 4–5 MB/镜头，
  19 GB 对连续数十集是够的，但每十来集还是复看一次 `df -h /`。

---

## 8. 禁止事项

- **不得 stop/restart/recreate** 182 / 252 / 151 上的 `sub2api`；不得动 252 的 `pg-core` / `redis-core`。
- 不得在 182 上手工 `docker compose` 操作 `sub2api`（会静默回滚到旧 `latest` 镜像）。
- 不要在渲染中途重启 tela 或 mmh3 容器。
- LICENSE 保持 Sfumato Source-Available Community 1.0：保留版权头，行为偏差同步进 `MODIFICATIONS.md`。
- 脚本/文档/测试不硬编码内网 IP，统一从环境变量取；取不到就报错退出。
- 多会话共存：禁用 `git add -A` / `stash` / `reset --hard` / `clean`，只用 `git commit --only <路径>`。
- **部署 / 重启 / `advance`（POST）之前必须在群里或提交说明里写一行「谁、在哪台、改什么、为什么」**。
  2026-12-07 06:00–06:20 之间，同一套机器上出现了三次未经登记的 `systemctl restart novel-video`
  和一次 `queue.sqlite` 手工 UPDATE；并行会话互相看不见对方，结果是一个正在渲的 job 被标成
  `superseded` 并从头再来。这类操作不可逆（35 分钟/镜头），登记成本只有一行字。

---

## 9. 故障速查

| 现象 | 先查什么 | 恢复动作 |
|---|---|---|
| `/health` 401 | 你连的是 **宿主机** 8032（mmh3d），不是 tela | 带 `Bearer $MMH3_API_KEYS`，或改连 182 的隧道 `127.0.0.1:8032` |
| `/health` 连不上 / `No route to host` | `docker ps -a --filter name=mmh3` 是否 `Exited (137)` | mmh3 是 `restart=no`：`docker start mmh3`；`tela-rocm.service` 15 s 内自愈 |
| 每次渲染都在 10.29 GiB 处 OOM | `kfddev.py` 看是否有孤儿占用 | `systemctl restart tela-rocm`；再不行 `POST /v1/unload` |
| 渲染很久没动静，但日志在 `GET /v1/videos/<id>` | 正常：6 步每步约 5 分钟，最后还有 150+ s 的 tiled VAE 解码 | 等；看 `stage` 的 `shot{i}` |
| 同一个镜头反复失败 | tela 侧该 id 是否停在 `error` | 现在会自动 `retried`；若没生效，升级 tela 到含该修复的提交 |
| 成片「画面不动」 | 每镜头 `near_duplicate_pct` / `mean_abs_delta` | 改提示词加运动动词（见 §3.2），用新 `variant` 重推进该集 |
| 成片有 16 px 棋盘格 | 解码路径是否走了整帧 VAE | 保持 `tiled-vae`（256 px 窗口 + 64 px 交叉淡入）；bump `H3_RENDER_TAG` 重渲 |
| 段复用旧画面，bump tag 无效 | raw 键是否覆盖 render_tag/模型/步数/提示词 | 升级到含 `h3_raw_recipe()` 的版本（2026-12-07 前有负切片 bug） |
| 改了提示词但成片没变 | 提示词是否进了段缓存键 | 已进（`prompt_text`）；若仍在跑老代码，重推进会命中旧段 |
| 磁盘写满、渲染失败 | `df -h /`、`docker system df` | 只删无容器引用的镜像；清 `/mmh3/out/tela` 里失败 job 的残留 |
| 网关重启后整集从头再来 | 是否跑在内容寻址之前的老版本 | 升级网关；现在重启只 attach |
| 成片 404 | sweep 过了 `NOVEL_KEEP_DAYS`，或换了 variant 后旧的被清 | 重新 advance（会重渲），或从备份取 |

## 10. 队列续跑与交接（会话中断后从这里继续）

**唯一真源是 `queue.sqlite`，不是文档、不是聊天记录。** 新会话接手时先跑这两条，再决定做什么：

```sh
# 1) 每集到哪了（num 是 novel_advance 的 episode，不是章节号）
ssh root@okm182 'python3 - <<PY'
import sqlite3
db=sqlite3.connect("/var/lib/private/novel-video-gateway/queue.sqlite")
for r in db.execute("select num,id,state,done,total,stage,substr(error,1,60) from jobs where state!=\"failed\" order by num,rowid"):
    print(r)
PY'

# 2) 已排到第几集：取 max(num)，下一集从它 +1 开始写提示词
```

规则：

- **不要因为「排队太多」重排已 queued 的集**。只有 storyboard/旁白/提示词真的变了才重排，并把旧 job 显式标成
  `state='failed', error='superseded: <原因>'`（见 §3.2.2）；否则同一集会有两条 job，日志和成片都会打架。
- **重启网关不会丢进度**：running 的集会被置回 queued，但 tela 的任务 id 是内容寻址的，重新走到同一个镜头时
  会 attach 到正在渲的任务（2026-12-07 多次实测），不会重烧 DCU 时间。重启只影响当前 HTTP 轮询。
- **`sweep` 每小时在队列空闲时跑一次**，会删掉已完成集的中间产物（`shot*/h3raw*/frame*/voice*`）。要留证据就把
  `watch_jobs.sh` 挂上（见 §6）；成片文件名在 `jobs.file`，按它拷，不要按 `episode-*.mp4` 通配（目录里可能有旧变体）。
- **提示词一次只写四格**，跟 `storyboard()` 的四格一一对应；先跑 `plan_ep.py <num>` 看每格旁白和帧数，
  旁白 < 124 帧就是白烧一镜（§3.2.1）。
- 每集入手前核对三件事：`H3_BACKEND_STRICT=1`（否则静默回落 ComfyUI）、`curl 127.0.0.1:8032/health` 的 `busy`、
  `df -h /` 至少留 10 GB（一个镜头产物 3–8 MB，一集 ≤40 MB，但失败重试会留残片）。

**验证一次「真的在跑 H3」而不是回落：** 任务期间 `docker exec mmh3 ls -l /mmh3/out/tela/<job>/`，
早期只有 `condition.png`，中期出现 `video.mp4` 即完成；网关侧 `stage` 会带 `dY=`，回落产物会写成
`complete:h3-fallback`（默认不启用）。


---

## 11. 2026-12-07 会话交接快照

这一天的状态，给下一位接手的人：

- **已发布**：ep3（`episode-ep3-motion2.mp4`，40.7 s，近重复 0.5% / 停顿 2.2%）、
  ep4（`episode-ep4-d5fc457c.mp4`，37.1 s，0 重复哈希 / 近重复 4.5% / 停顿 10.9%，`flags: ok`）。
  都在 `/opt/novel-video-gateway/public/pilot/`，`/novel/pilot` 页面可看。
  注意该白名单只放行 `pilot/*.png|mp4`，`pilot/manifest.json` 是 404 —— 这是设计如此，不是坏了。
- **队列**：ep5 running（shot3），ep6–ep11 queued。`3c630b1eed1f1c0a18937839` 是三途志的
  workspace，`books.chapters` 是 379 章的 JSON 列表 —— **`episode` 是集号，不是章节号**，
  目前推进到集 11，离全书还远；一次 `novel_advance` 只做一集。
- **ep6/ep7 的三条提示词已改写**：原来是 `naked young scholar`（原文并没有这个要求），改成
  `a loose robe hanging open over his undershirt` / `in a loose robe`。ep9–ep11 的
  `bare-chested`（睡袍半脱打斗）保留。
- **GPU 磁盘**：根分区 19 GB 可用（起始 16 GB）。清出的是 `/var/log/pcp/pmlogger` 两天前的归档
  （2.4 GB，含已退役的 `MiWiFi-CR8806-srv` 120 MB/份）和停用两周以上的容器日志（164 MB）。
  **镜像层没有可回收空间**：`docker system df` 的 34 GB 是共享层重复计数，删了 9 个无引用标签只多出 28 MB。
- **产物拷贝器**：`deploy/watch_queue.sh`（线上副本 `/root/watch_queue.sh`，`nohup` 起的 PID，每 60 s 扫一遍 queue.sqlite，
  把未完成集的 `shot*/h3raw*/frame*/episode-*` 拷到 `/root/novel-films/ep<num>-<job前8>/`）。
  成片瞬间 sweep 会删中间产物，没有这个拷贝器就等于没有证据。它跑到队列排空为止。
- **`film_metrics.py` 三个新的判定**（都已上线并带单测，`python3 -m unittest tests.test_film_metrics`）：
  `mid-freeze(a-b, n intervals)` 报中段连续冻结；`--skip-head 0.5` 区分 i2v 起手；
  `period-*` 只在同奇偶邻居之上的局部极大时出现，单调衰减改报 `slow-swing`。
- **一条经验**：ep4 的成片均值（mean |ΔY| 6.65）看起来比 ep3 高，但 shot3 有一次 11.9× 的硬切、
  shot4 有 1.3 s 冻结 —— **均值会掩盖坏镜头，一定按镜头看**（§6）。
