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

Local mode requests four separate images, then concatenates four narrated 512x768 segments. GPT mode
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
