# Novel Video Gateway

Self-hosted HTTP service that turns a UTF-8 novel into four-shot narrated episode previews and keeps every
episode resumable. No text LLM is required by the gateway itself: a free/cheap text model only has to write
four English picture prompts and call one tool; queueing, caching, TTS, image generation and encoding are
deterministic Python.

The deterministic planner samples four positions in each chapter. It is an extractive baseline, not a
semantic screenplay writer, and character attribution is heuristic. Supply a cast dictionary for reliable
aliases, appearance and configured GPT-SoVITS reference voices. Unattributed narration uses the narrator.

## Requirements

Python 3.10+, ffmpeg with libx264, a GPT-SoVITS v1 synthesis endpoint, and either a ComfyUI
DiffusersLoader pipeline or an OpenAI-compatible Images endpoint.

Environment: `NOVEL_PORT`, `NOVEL_DATA`, `TTS_BASE`; for local images `COMFY_BASE`, `COMFY_KEY`,
`COMFY_MODEL`; for GPT images `IMAGE_BASE` (including `/v1`), `IMAGE_KEY`, `IMAGE_MODEL`.
`COMFY_WAIT_SECONDS` (default 900) bounds how long one image waits in the ComfyUI queue;
`COMFY_BUSY_SECONDS` (default 0 = off) fails fast when the upstream queue already has that many
running+pending tasks, which is useful on a shared GPU. `NOVEL_STATUS_LIMIT` caps status rows (default 300).
`VOICE_PROFILES` optionally maps voice names to provider reference parameters. Run
`python3 gateway.py` (one process per data directory). It listens only on loopback; put it behind an
authenticated reverse proxy that strips the mount prefix. All authenticated users share one project space.

## HTTP API

Upload via the page, or:

```sh
POST /workspaces                       {"title":"Book","text":"..."}
GET  /workspaces/{id}                  # compact progress; never returns the novel text
GET  /workspaces/{id}/shots?episode=1  # four scene/narration/cast summaries for prompt writing
POST /workspaces/{id}/advance          {"episode":1,"provider":"local","prompts":["...","...","...","..."]}
POST /workspaces/{id}/cast             {"cast":{"乔子目":{"aliases":[],"appearance":"...","voice":"narrator"}}}
POST /call                             {"name":"novel_status","arguments":{"workspace":"..."}}
POST /call                             {"name":"novel_shots","arguments":{"workspace":"...","episode":1}}
GET  /jobs/{id}/video
GET  /skill                            # copyable skill text
GET  /tools.json                       # OpenAI tool-call schema
GET  /pilot                            # rendered comparison gallery
```

`provider` is `local` (ComfyUI/NoobAI) or `gpt` (OpenAI-compatible images, explicit opt-in and billable).
`prompts` is optional but strongly recommended for `local`: exactly four English strings, one per shot.
Without them the local path has no usable English scene description and falls back to a generic
period-drama composition; Chinese scene text is deliberately never fed to SDXL because it degrades into
abstract ink splatter. With prompts, the text model only needs the workspace id and four short strings —
never the novel body, so tool calls stay cheap. GPT mode works without prompts, but prompts also improve
storyboard panel control.

### Motion (MiniMax H3 image-to-video)

By default every shot is a still image held for the narration length: the episode is a slideshow, **not**
AI-generated motion. Set `H3_ENABLE=1` to turn each still into a real image-to-video clip with MiniMax H3
before encoding. Two interchangeable backends exist and are selected with `H3_BACKEND`:

- `tela` (default) — `tela-rocm`, the plain-PyTorch ROCm/DCU port (https://github.com/zjarlin/tela-rocm),
  driven over its HTTP job API. Variables: `TELA_BASE` (default `http://127.0.0.1:8032`),
  `TELA_WAIT_SECONDS` (default 3600), `TELA_CLEANUP` (default 1: `DELETE` each server-side job after the
  mp4 is fetched), optional `TELA_START` (shell command that boots the service on demand),
  `H3_BACKEND_STRICT=1` to fail instead of silently falling through to ComfyUI when tela is down.
- `comfy` — the original ComfyUI graph on the same GPU host. Variables: `COMFY_BASE`, `COMFY_KEY`,
  `H3_MODEL` (int8 pruned UNet), `H3_WAIT_SECONDS`, `H3_BUSY_SECONDS`, `COMFY_CFG`.

Common variables: `H3_ENABLE` (default off), `H3_MAX_SECONDS` (default 15), `H3_STEPS` (default 6 with the
4-step turbo LoRA), `H3_FALLBACK` (default off).
`H3_RENDER_TAG` (default `tiled-vae-1`) is part of the segment cache key; bump it after changing the
decode path so an existing episode regenerates instead of reusing segments built by the old renderer. Narration is clamped to 124–362 frames on the model's
17k+5 grid; narration longer than that is frozen on the last frame (`tpad clone`) to fit.

**Budget on the DCU.** A shot's length follows its narration, so the 60-character narration cap the
planner uses lands at 311 frames — and 311 frames is about **35 minutes** end to end on the K100_AI
(123 s DiT reload, ~1800 s for the 6 steps, ~197 s for the tiled VAE decode), against ~103 s for
124 frames. `TELA_WAIT_SECONDS` must therefore be well above one hour (7200 is the current setting);
the default 3600 will kill a shot that is already decoding. A four-shot episode costs roughly two
hours, and `H3_MAX_SECONDS` only bounds the *upper* end.

**A dead render poisons the board.** After an OOM or timeout that unwinds mid-forward, tela can keep
~10.3 GiB in `kfd` while reporting `allocated 0.0`; `POST /v1/unload` returns `unloaded: true` but does
not release it, so every following shot OOMs. Check free VRAM before a batch and restart the unit if it
is not ~41 GiB:

```bash
docker exec -i mmh3 env HIP_VISIBLE_DEVICES=0 python -c \
  'import torch; f,t=torch.cuda.mem_get_info(); print(f/2**30)'
systemctl restart tela-rocm        # only when the number is low
```

**The motion wording is the difference between "moving" and "a still that flickers".** H3 renders
what the sentence asks for. One keyframe, seed 4242, 124 frames, same everything else:

| suffix | mean \|dY\| | near-duplicate pairs |
|---|---:|---:|
| `subtle natural motion, slow camera push-in` | 2.92 | 35.8% |
| `strong clear motion, the camera pushes in and pans` | 8.07 | 0.8% |

`motion_suffix()` picks the wording per shot (close-ups hold, everything else moves), and a shot
may carry `"motion": "..."` to override it. Each clip's own mean |dY| is reported in the job stage
(`shot2:dY=4.7`), so a too-static prompt is visible while the episode runs, not only at the end.
A wide landscape under "subtle" reads as a frozen frame even though no two frames are identical.

**A restart must not cost a shot.** `tela_h3_video` posts a content-addressed job, so a retry
after a dropped connection, or after `systemctl restart novel-video`, attaches to the render in
progress or downloads a finished one instead of starting over. `H3_RENDER_TAG` travels with the
request as `render_tag` and is part of the server-side id, so bump it when the decode path
changes. Verified on 2026-12-07: a 311-frame shot finished on the DCU at 01:41 and the same shot
was re-rendered from scratch at 01:54 because the gateway had restarted at 01:49 with nothing
recording the job id.

**QC the finished episode** with `deploy/film_metrics.py` (duplicate-frame hashes, mean |Δy|, lag-17
autocorrelation). It reproduces the reference numbers in tela-rocm's `docs/BENCHMARKS.md`; run it
before publishing, since a silent fallback to stills or a stale segment both show up immediately.
`COMFY_STYLE` overrides the local still style string (default is a photorealistic film-still style);
the style participates in the frame cache key, so changing it invalidates old frames/segments — use a new
`variant` instead of expecting the old cache to be reused.
**A failing H3 shot fails the episode** and keeps its frame/voice cache for a cheap retry; only
`H3_FALLBACK=1` silently substitutes a still, and those segments use a separate cache key plus a
`complete:h3-fallback` stage so a later strict retry regenerates them.
Finished episodes report `stage=complete:h3` (pure H3) or `complete:h3-fallback` (some stills) instead of
the plain `complete` used by the slideshow path.

Cost on 1x Hygon K100_AI (42 GB free), 512x768, 6 steps, wall clock through the job API:
124-frame text-to-video 190.7 s; 141-frame i2v 374.9 s including a 128 s cold DiT load. A 124-frame i2v
run measured 485 s while another process was sharing the board, so treat 375 s as the clean number.
That is roughly 3–7 minutes per shot instead of the 14–15 minutes the ComfyUI graph needed, and the
tiled VAE decode removes the 16 px grid that used to make motion read as "frozen".
Episode MP4s are a server-side cache, not archival storage. A sweep runs hourly (and on `POST /sweep`):
finished jobs lose every intermediate frame/audio/segment, only the newest `NOVEL_KEEP_VARIANTS` (default 1)
MP4 per (book, episode, provider) is kept, and MP4s older than `NOVEL_KEEP_DAYS` (default 7) are deleted with
`jobs.file` cleared. Queued/running/failed jobs keep their intermediates for resume. Download the video and
store it yourself; after expiry the episode must be regenerated.

A single background worker persists the queue in SQLite (`state=queued/running/complete/failed`,
`done/total/stage`). Every artifact is named by the digest of its inputs and atomically renamed from
`.partial`, so a failed or restarted episode reuses completed images/audio/segments. Restart resets
`running` to `queued`. Repeated `advance` calls with identical inputs are idempotent. Changing source text
creates a new workspace; cast or prompt changes keep the workspace and produce new cache variants (old
variants are kept on disk). A crash after the provider accepts a request but before the local artifact
commits can repeat that single request. Do not delete individual cache files while a job is active; back up
the whole data directory together.

Local mode requests four separate images, then concatenates four narrated 512x768 segments; with
`H3_ENABLE=1` each segment is a generated video clip rather than a held still. GPT mode
requests one 2×2 storyboard image per episode, crops four panels, synthesizes four narration clips and
encodes the MP4. GPT mode never silently falls back to another image model. Querying progress never
triggers a paid request.

## Skill / tool calling

The page shows the skill text with a copy button; `GET /skill` and `GET /tools.json` expose the same
content. Route function calls to `POST /call` as
`{"name":"novel_advance","arguments":{"workspace":"…","episode":1,"provider":"local","prompts":[…]}}`,
then poll `GET /workspaces/{id}` from the client. The model should not loop on status; let the client poll
and only call the gateway again on failure or for the next episode. Fetch `GET /jobs/{id}/video` after
completion.

## Deploy

`deploy/install.sh` installs the systemd unit and restarts the service on the target host (root required,
`/etc/novel-video.env` must already exist). `deploy/novel-video.service` runs the gateway as a DynamicUser
with `StateDirectory=novel-video-gateway`, so data lands in `/var/lib/private/novel-video-gateway`.
`deploy/canvas-proxy.js` is the mount used by the canvas app to expose `/novel` behind its Basic auth.
