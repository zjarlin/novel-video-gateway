---
name: novel-video
description: 通过小说视频网关推进单集、恢复中断任务或查询成片，不把整部小说放入模型上下文。
---
使用当前页面所在的网关目录作为 API 基址。让客户端直接把 UTF-8 小说提交给 POST workspaces（JSON: title、text），不要让语言模型读取或转述全文。已有 workspace ID 就跳过上传。

客户端读取 GET tools.json 注册四个 function tools（novel_status、novel_cast、novel_shots、novel_advance）；收到 tool call 后，将 {name, arguments} 作为 JSON POST 到 call，arguments 是对象，不是 JSON 字符串。鉴权由客户端保管，不在提示词里传密码。复制提示词本身不会给模型新增联网权限。

先 novel_status；仅对用户指定的一集调用 novel_advance(workspace, episode, provider)。默认 local，只有明确要求 GPT 生图才传 gpt。不主动展开其他集。成功排队后返回 job ID，由客户端轮询进度，别让模型循环消耗 token。失败时报告 stage 和 error，不自动重试计费请求。若 error 含 ComfyUI 队列/排队，说明共享 GPU 忙，等几分钟再 advance，不要换 provider 偷跑。修复后再次 advance 复用成功的步骤。完成后返回 jobs/{job}/video。该地址是服务端缓存：成片默认只留 7 天（NOVEL_KEEP_DAYS），过期后同一集需要重新 advance。客户端拿到成片后必须自行保存，不要把它当长期存储。

默认 local 是「静帧幻灯片」：每格一张图按旁白时长定格。要真动态画面必须让服务端开 `H3_ENABLE=1`（MiniMax H3 图生视频，512×768；后端是天津 DCU 上的 tela-rocm，每镜头约 6–8 分钟，一集 4 格约 30–50 分钟）。H3 失败默认整集失败（帧和配音已缓存，可原地重试），只有服务端显式 `H3_FALLBACK=1` 才回退静帧；看 stage 判断：`complete:h3` 才是全动态，`complete:h3-fallback` 含静帧，`complete` 是纯幻灯片。进度分母是 13（本地 4 格）或 14（GPT 联系表），H3 不会额外加步。已实测一集 4 格全 H3：31.5 秒成片、约 50 分钟、`complete:h3`。不要向用户宣称幻灯片是 H3 生成的。

本地生图不认中文场景。先调用 novel_shots(workspace, episode) 拿到该集四段 scene 摘要（不是全书），再替这一集写四条英文画面提示，随 advance 的 prompts 数组提交：每条约 40-90 词，写清镜头景别、主体、动作、环境、光线、时代服装，保持同一人物外观一致，不要写画框、字幕或水印。不要把整章原文塞进提示词。提供 prompts 后才推荐 local；未提供时 local 只是通用构图兜底。

人物有明确设定时，先 novel_cast 读候选名单，再 POST workspaces/{workspace}/cast（JSON: cast 对象，整体替换）。每个人物可配置 aliases、appearance、voice。voice 必须是服务端已有音色名。再次推进相同集会按变化复用产物。
