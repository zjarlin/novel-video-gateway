#!/usr/bin/env python3
"""film_metrics.py — read-only QC metrics for generated mp4 clips.

Computes, with ffmpeg/ffprobe only (numpy optional, pure-Python fallback):

  1. duplicate frames
       - pixel-identical consecutive pairs        (sha256 of decoded rgb24 bytes)
       - repeated hashes anywhere in the file     (same exact picture at different times)
       - near-duplicate consecutive pairs         (mean |dY| < 1.5/255, full resolution)
  2. motion
       - mean / median / p10 / p90 of |dY| per interval (0-255 luma scale)
       - stalled intervals : |dY| < 0.5 * median(|dY|)   [undefined if median == 0]
       - flat intervals    : |dY| < 0.25/255             [the frozen-clip detector]
  3. lag-L autocorrelation (default L=17)
       PRIMARY ("motion energy", reproduces docs/BENCHMARKS.md):
           d_t = mean|Y[t+1] - Y[t]| over the full frame; Pearson corr(d_t, d_t+L)
           -> ep880 (pre-tiling decode) 0.65, 124-frame current i2v 0.83
       ALSO reported (different definitions, useful cross-checks):
           - phase-averaged motion energy: split t by t % L, lag-1 corr inside
             each phase, then average
           - luma-mean series: Pearson of frame-mean luma at lag L
           - frame vectors: per-frame 32x32 block-mean luma vectors, each frame
             mean-subtracted; (a) pooled Pearson over all (t, t+L) elements,
             (b) mean per-pair Pearson, (c) L-phase average
  4. ffprobe basics: duration, frame counts, fps, resolution, bitrate, codec

Usage:
    python3 film_metrics.py VIDEO.mp4
    python3 film_metrics.py a.mp4 b.mp4 c.mp4            # batch QC table + per-file
    python3 film_metrics.py VIDEO.mp4 --json-only | jq .
    python3 film_metrics.py VIDEO.mp4 --out /tmp/report.json
    python3 film_metrics.py VIDEO.mp4 --scan 40          # AC for lags 1..40
    python3 film_metrics.py VIDEO.mp4 --fail-on-issues   # CI gate, exit 1 on problems
    python3 film_metrics.py --definitions                # metric definitions only

Implementation notes:
  * frames are decoded with `-noautorotate -fps_mode passthrough` (falls back to
    the older `-vsync passthrough/0` spellings on old ffmpeg): nothing is
    duplicated or dropped, and the raw frame size always equals ffprobe's WxH.
  * "exact" duplicates are byte-identical decoded rgb24 planes, not compressed
    packet sizes; a yuv420p clip decoded twice gives the same hashes.
  * luma is ffmpeg's Rec.601 gray plane when numpy is absent, and the integer
    Rec.601 matrix on rgb24 otherwise; the two agree to mean 1.6/255, max 11/255 on a real episode (the residual
    is chroma weight, not a decode difference; |dY| statistics agree to <1%).
  * `--no-numpy` runs a two-pass pure-Python path (hash pass + gray pass) and
    takes about 10 s for a 238-frame 512x768 clip instead of ~1 s.
  * a constant time series has undefined Pearson correlation; we report 1.0 and
    set `degenerate: true` (identical signals are perfectly correlated), which
    for a frozen clip is the desired answer. Near-static clips also flag the
    primary AC as `n/a` because the delta series is then pure noise.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time


# --------------------------------------------------------------------------- tools
def _resolve_tool(env_var: str, names, nix_patterns):
    v = os.environ.get(env_var)
    if v:
        return v
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    for pat in nix_patterns:
        for p in sorted(glob.glob(pat)):
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    return None


def resolve_ffmpeg():
    return _resolve_tool(
        "FFMPEG",
        ["ffmpeg"],
        ["/nix/store/*-ffmpeg-*-bin/bin/ffmpeg", "/nix/store/*ffmpeg*/bin/ffmpeg"],
    )


def resolve_ffprobe():
    return _resolve_tool(
        "FFPROBE",
        ["ffprobe"],
        ["/nix/store/*-ffmpeg-*-bin/bin/ffprobe", "/nix/store/*ffmpeg*/bin/ffprobe"],
    )


def try_numpy():
    """Return (numpy, note). Autodiscovers a nix-store numpy of the same ABI."""
    try:
        import numpy  # noqa: F401

        return numpy, "import"
    except Exception:
        pass
    major, minor = sys.version_info.major, sys.version_info.minor
    ver = "python%d.%d" % (major, minor)
    pats = [
        "/nix/store/*-%s-numpy-*/lib/%s/site-packages" % (ver, ver),
        "/nix/store/*%s-numpy-*/lib/%s/site-packages" % (ver, ver),
    ]
    for pat in pats:
        for site in sorted(glob.glob(pat)):
            if not os.path.isdir(os.path.join(site, "numpy")):
                continue
            sys.path.insert(0, site)
            try:
                import numpy
                return numpy, "sys.path:" + site
            except Exception:
                sys.path.remove(site)
    return None, "unavailable"


# --------------------------------------------------------------------------- probe
def ffprobe_json(ffprobe: str, path: str):
    cmd = [
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_streams", "-show_format", path,
    ]
    out = subprocess.check_output(cmd, stderr=subprocess.PIPE)
    return json.loads(out)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def probe_video(ffprobe: str, path: str):
    meta = ffprobe_json(ffprobe, path)
    streams = meta.get("streams") or []
    vid = None
    for s in streams:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            vid = s
            break
    if vid is None:
        raise SystemExit("film_metrics: no video stream in %s" % path)
    fmt = meta.get("format") or {}
    info = {
        "width": _int(vid.get("width")),
        "height": _int(vid.get("height")),
        "codec": vid.get("codec_name"),
        "profile": vid.get("profile"),
        "pix_fmt": vid.get("pix_fmt"),
        "r_frame_rate": vid.get("r_frame_rate"),
        "avg_frame_rate": vid.get("avg_frame_rate"),
        "nb_frames_meta": _int(vid.get("nb_frames")),
        "duration": _num(vid.get("duration")) or _num(fmt.get("duration")),
        "bit_rate": _int(vid.get("bit_rate")) or _int(fmt.get("bit_rate")),
        "format": fmt.get("format_name"),
        "size_bytes": _int(fmt.get("size")),
        "rotation": None,
    }
    for sd in vid.get("side_data_list") or []:
        if "rotation" in sd:
            info["rotation"] = sd.get("rotation")
    if info["width"] is None or info["height"] is None:
        raise SystemExit("film_metrics: cannot determine frame size of %s" % path)
    return info


def parse_fps(rate):
    if not rate:
        return None
    if "/" in rate:
        a, b = rate.split("/", 1)
        try:
            a, b = float(a), float(b)
        except ValueError:
            return None
        return a / b if b else None
    return _num(rate)


# --------------------------------------------------------------------------- numpy helpers
def _block_bins(g, n):
    """Contiguous bin edges splitting [0, N) into g bins."""
    return [(i * n) // g for i in range(g)], [((i + 1) * n) // g for i in range(g)]


def block_mean_py(y, h, w, grid):
    """Exact contiguous block mean of a gray bytes plane (bins may differ by 1 px)."""
    g = max(1, min(grid, h, w))
    rows, cols = _block_bins(g, h), _block_bins(g, w)
    out = []
    for i in range(g):
        r0, r1 = rows[0][i], rows[1][i]
        for j in range(g):
            c0, c1 = cols[0][j], cols[1][j]
            tot = 0
            for r in range(r0, r1):
                base = r * w
                tot += sum(y[base + c0: base + c1])
            out.append(tot / float((r1 - r0) * (c1 - c0)))
    return out


def block_mean_np(np, y, grid):
    """Exact block mean of a 2-D uint8 array into grid x grid float32 (bins are
    contiguous, possibly unequal by +-1 px when the size is not divisible)."""
    h, w = y.shape
    g = max(1, min(grid, h, w))
    rs, re = _block_bins(g, h)
    cs, ce = _block_bins(g, w)
    a = y.astype(np.float32)
    s = np.add.reduceat(a, rs, axis=0)
    s = np.add.reduceat(s, cs, axis=1)
    cnt = np.asarray([re[i] - rs[i] for i in range(g)], dtype=np.float32)[:, None]
    cnt = cnt * np.asarray([ce[i] - cs[i] for i in range(g)], dtype=np.float32)[None, :]
    return (s / cnt).astype(np.float32)


def luma_np(np, data, h, w):
    a = np.frombuffer(data, dtype=np.uint8).reshape(h, w, 3)
    # Rec.601 integer luma, 0-255 scale (same family as ffmpeg's gray plane;
    # measured max |diff| 6/255 vs `-pix_fmt gray`, mean 1.6).
    y = (
        a[:, :, 0].astype(np.uint16) * 77
        + a[:, :, 1].astype(np.uint16) * 150
        + a[:, :, 2].astype(np.uint16) * 29
    ) >> 8
    return y.astype(np.uint8)


def luma_py(data, h, w):
    out = bytearray(h * w)
    for i, j in zip(range(0, len(data), 3), range(h * w)):
        out[j] = (data[i] * 77 + data[i + 1] * 150 + data[i + 2] * 29) >> 8
    return bytes(out)


# --------------------------------------------------------------------------- statistics helpers
def pearson_np(np, x, y):
    x = np.asarray(x, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    if x.size < 2 or y.size < 2:
        return None, True
    x = x - x.mean()
    y = y - y.mean()
    den = math.sqrt(float((x * x).sum()) * float((y * y).sum()))
    if den == 0.0:
        return 1.0, True
    return float((x * y).sum() / den), False


def pearson_py(x, y):
    n = len(x)
    if n < 2:
        return None, True
    mx = sum(x) / n
    my = sum(y) / n
    sxy = sxx = syy = 0.0
    for a, b in zip(x, y):
        da = a - mx
        db = b - my
        sxy += da * db
        sxx += da * da
        syy += db * db
    if sxx == 0.0 or syy == 0.0:
        return 1.0, True
    return sxy / math.sqrt(sxx * syy), False


def autocorr(series, lag, np):
    if len(series) <= lag:
        return {"value": None, "degenerate": True, "reason": "series shorter than lag"}
    a = series[:-lag]
    b = series[lag:]
    if np is not None:
        v, deg = pearson_np(np, a, b)
    else:
        v, deg = pearson_py(list(a), list(b))
    return {"value": None if v is None else round(v, 4), "degenerate": deg}


def _std(values):
    n = len(values)
    if n < 2:
        return 0.0
    m = sum(values) / n
    return math.sqrt(sum((v - m) ** 2 for v in values) / n)


def pct(num, den):
    return None if not den else round(100.0 * num / den, 1)


# --------------------------------------------------------------------------- decode pass
def decode_pass(ffmpeg, path, w, h, max_frames, want_gray, np_mod, grid, progress,
                hash_only=False):
    """One decode pass.

    Returns dict with:
      hashes   : list[bytes]           sha256 of rgb24 frames
      deltas   : list[float]           mean |luma[t+1]-luma[t]|  (0-255)
      vectors  : list[list[float]]     grid x grid luma vectors (block mean / NN)
      n        : int
      partial  : int                   trailing partial frame bytes (should be 0)
      seconds  : float
      stderr   : str
    """
    if want_gray and not hash_only:
        pix = "gray"
        frame_bytes = w * h
    else:
        pix = "rgb24"
        frame_bytes = w * h * 3

    base = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-noautorotate", "-i", path,
            "-map", "0:v:0", "-an", "-sn", "-dn"]
    out = ["-f", "rawvideo", "-pix_fmt", pix]
    if max_frames:
        out += ["-frames:v", str(max_frames)]
    attempts = [["-fps_mode", "passthrough"], ["-vsync", "passthrough"], ["-vsync", "0"], []]

    last_err = ""
    for fps_flags in attempts:
        cmd = base + fps_flags + out + ["-"]
        t0 = time.time()
        with tempfile.TemporaryFile() as errf:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, bufsize=1 << 20)
            hashes = []
            deltas = []
            vectors = []
            n = 0
            partial = 0
            prev = None
            while True:
                data = proc.stdout.read(frame_bytes)
                if not data:
                    break
                if len(data) < frame_bytes:
                    partial = len(data)
                    break
                n += 1
                if not want_gray:
                    hashes.append(hashlib.sha256(data).digest())
                if hash_only:
                    pass
                elif np_mod is not None:
                    y = luma_np(np_mod, data, h, w) if not want_gray else np_mod.frombuffer(data, dtype=np_mod.uint8).reshape(h, w)
                    yi = y.astype(np_mod.int16)
                    if prev is not None:
                        deltas.append(float(np_mod.abs(yi - prev).mean()))
                    prev = yi
                    if grid:
                        vectors.append(block_mean_np(np_mod, y, grid))
                else:
                    y = data if want_gray else luma_py(data, h, w)
                    if prev is not None:
                        deltas.append(sum(map(abs, map(int.__sub__, y, prev))) / float(len(y)))
                    prev = y
                    if grid:
                        vectors.append(block_mean_py(y, h, w, grid))
                if progress and n % progress == 0:
                    print("  ... %d frames" % n, file=sys.stderr)
            proc.stdout.close()
            rc = proc.wait()
            errf.seek(0)
            last_err = errf.read().decode("utf-8", "replace").strip()

        # A broken/legacy ffmpeg rejects -fps_mode: retry with older spellings.
        if n == 0 and ("fps_mode" in last_err or "vsync" in last_err):
            continue
        if n == 0 and max_frames == 0:
            break
        return {
            "hashes": hashes,
            "deltas": deltas,
            "vectors": vectors,
            "n": n,
            "partial": partial,
            "seconds": round(time.time() - t0, 2),
            "stderr": last_err,
            "returncode": rc,
            "fps_flags": fps_flags,
        }
    return {
        "hashes": [], "deltas": [], "vectors": [], "n": 0, "partial": 0,
        "seconds": 0.0, "stderr": last_err, "returncode": -1, "fps_flags": None,
    }


# --------------------------------------------------------------------------- metric core
def duplicate_stats(hashes):
    counts = {}
    first = {}
    for i, h in enumerate(hashes):
        counts[h] = counts.get(h, 0) + 1
        first.setdefault(h, []).append(i)
    eq = [hashes[i] == hashes[i + 1] for i in range(len(hashes) - 1)]
    consec = sum(eq)
    groups = [(h, c) for h, c in counts.items() if c > 1]
    groups.sort(key=lambda hc: (-hc[1], first[hc[0]][0]))
    repeated_frames = sum(c for _, c in groups)
    excess = sum(c - 1 for _, c in groups)
    pairs = sum(c * (c - 1) // 2 for _, c in groups)
    top = [
        {"hash": h.hex()[:16], "count": c, "frames": first[h][:20] + (["..."] if c > 20 else [])}
        for h, c in groups[:10]
    ]
    return {
        "consecutive_identical_pairs": consec,
        "consecutive_identical_pct": pct(consec, max(0, len(hashes) - 1)),
        "longest_identical_run": longest_run(eq),
        "distinct_repeated_hashes": len(groups),
        "repeated_hash_frames": repeated_frames,
        "excess_copies": excess,
        "repeated_hash_pairs": pairs,
        "top_groups": top,
    }


def longest_run(flags):
    best = run = 0
    for f in flags:
        run = run + 1 if f else 0
        best = max(best, run)
    return best


def motion_stats(deltas, near_threshold, stall_fraction, flat_threshold=0.25):
    if not deltas:
        return {
            "mean_abs_delta": None, "median_abs_delta": None, "p10": None, "p90": None,
            "near_threshold": near_threshold, "near_duplicate_pairs": 0,
            "near_duplicate_pct": None, "stall_fraction": stall_fraction,
            "stalled_intervals": None, "stalled_pct": None, "intervals": 0,
            "longest_stall_run": 0, "longest_near_duplicate_run": 0,
            "flat_threshold": flat_threshold, "flat_intervals": 0,
            "flat_pct": None, "longest_flat_run": 0,
        }
    s_ = sorted(deltas)
    n = len(s_)

    def q(p):
        k = (n - 1) * p
        lo = int(math.floor(k))
        hi = int(math.ceil(k))
        if lo == hi:
            return s_[lo]
        return s_[lo] + (s_[hi] - s_[lo]) * (k - lo)

    med = q(0.5)
    near_flags = [d < near_threshold for d in deltas]
    near = sum(near_flags)
    # The documented stall rule compares against the median. If the median is
    # exactly zero (a frozen or slideshow clip) "below half the median" is an
    # empty set, so report null instead of a misleading 0% and rely on the
    # flat-interval counters below.
    if med > 0:
        stall_flags = [d < stall_fraction * med for d in deltas]
        stall = sum(stall_flags)
        stall_longest = longest_run(stall_flags)
    else:
        stall_flags = []
        stall = None
        stall_longest = 0
    flat_flags = [d < flat_threshold for d in deltas]
    flat = sum(flat_flags)
    return {
        "mean_abs_delta": round(sum(deltas) / n, 3),
        "median_abs_delta": round(med, 3),
        "p10": round(q(0.10), 3),
        "p90": round(q(0.90), 3),
        "near_threshold": near_threshold,
        "near_duplicate_pairs": near,
        "near_duplicate_pct": pct(near, n),
        "stall_fraction": stall_fraction,
        "stalled_intervals": stall,
        "stalled_pct": None if stall is None else pct(stall, n),
        "longest_stall_run": stall_longest,
        "longest_near_duplicate_run": longest_run(near_flags),
        "flat_threshold": flat_threshold,
        "flat_intervals": flat,
        "flat_pct": pct(flat, n),
        "longest_flat_run": longest_run(flat_flags),
        "intervals": n,
    }


def stall_runs(deltas, stall_fraction, flat_threshold, limit=5, min_run=1):
    """Contiguous spans of intervals below ``stall_fraction`` x median, longest first.

    A stall *percentage* cannot distinguish "the sampler took half a second to leave the
    conditioning frame" from "the shot froze for 1.3 s at 2.3 s". Measured on ep4: shot3's
    42 stalls include one 23-interval run at 0.42-1.38 s and shot4's 32 stalls are a single
    run at 2.33-3.67 s -- the second one is a visible freeze, the first is the i2v head.
    Reporting the spans makes that difference readable without another script.
    """
    if not deltas:
        return []
    ordered = sorted(deltas)
    n = len(ordered)
    med = ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2.0
    if med <= 0:
        return []
    threshold = float(stall_fraction) * med
    runs = []
    i = 0
    while i < len(deltas):
        if deltas[i] < threshold:
            j = i
            while j + 1 < len(deltas) and deltas[j + 1] < threshold:
                j += 1
            if j - i + 1 >= min_run:
                runs.append({"start_interval": i, "end_interval": j,
                             "intervals": j - i + 1})
            i = j + 1
        else:
            i += 1
    runs.sort(key=lambda r: (-r["intervals"], r["start_interval"]))
    return runs[:limit]


def steady_state_motion(deltas, fps, skip_seconds, near_threshold, stall_fraction, flat_threshold=0.25):
    """The same motion statistics after dropping the first ``skip_seconds`` of the clip.

    An i2v clip starts *on* the conditioning frame: the sampler needs a moment to break
    the still, so the first few intervals are legitimately near-zero even when the rest of
    the shot moves well. Measured on 2026-12-07: ep4 shot3 has a mean |dY| of 7.76 with a
    20.2% stall figure, but the first 0.5 s alone carries 8.3% of the stalls; ep3 shot1
    reports 2.5% overall and 25% in its first 12 intervals. Judging a shot by the raw
    window therefore measures how fast the sampler leaves the keyframe, not whether the
    shot moves.

    This is reported *alongside* the untouched statistics, never instead of them:
    ``motion`` stays exactly what docs/BENCHMARKS.md defines.
    """
    if not deltas or not fps or skip_seconds <= 0:
        return None
    skip = min(len(deltas) - 1, int(round(float(fps) * skip_seconds)))
    if skip <= 0:
        return None
    tail = deltas[skip:]
    if len(tail) < 2:
        return None
    out = motion_stats(tail, near_threshold, stall_fraction, flat_threshold)
    out["stall_runs"] = stall_runs(tail, stall_fraction, flat_threshold)
    out["skipped_intervals"] = skip
    out["skipped_seconds"] = round(skip / float(fps), 3)
    return out


def vector_autocorr(vectors, lag, np_mod):
    """Auxiliary lag-L stats on per-frame downsampled luma vectors.

    (a) pooled Pearson over every (t, t+lag) vector element after removing each
        frame's own mean brightness;
    (b) mean of the per-frame-pair Pearson coefficients;
    (c) L-phase average: within each phase r = t % L compare consecutive frames
        (this catches a pattern that repeats once per L frames).
    """
    out = {"pooled_pearson": None, "pair_mean_pearson": None, "phase_avg_pearson": None,
           "degenerate": True, "pairs": 0}
    n = len(vectors)
    if n <= lag + 1:
        out["reason"] = "too few frames"
        return out
    if np_mod is not None:
        M = np_mod.stack([np_mod.asarray(v, dtype=np_mod.float64) for v in vectors])
        M = M.reshape(n, -1)
        M = M - M.mean(axis=1, keepdims=True)
        pv, pdeg = pearson_np(np_mod, M[:-lag].reshape(-1), M[lag:].reshape(-1))
        cs = []
        deg_any = pdeg
        for t in range(n - lag):
            c, dg = pearson_np(np_mod, M[t], M[t + lag])
            deg_any = deg_any or dg
            if c is not None:
                cs.append(c)
    else:
        flat = [[float(x) for x in v] for v in vectors]
        dim = len(flat[0])
        centered = []
        for v in flat:
            m = sum(v) / dim
            centered.append([x - m for x in v])
        a, b = [], []
        for t in range(n - lag):
            a.extend(centered[t])
            b.extend(centered[t + lag])
        pv, pdeg = pearson_py(a, b)
        cs = []
        deg_any = pdeg
        for t in range(n - lag):
            c, dg = pearson_py(centered[t], centered[t + lag])
            deg_any = deg_any or dg
            if c is not None:
                cs.append(c)
    # (c) L-phase average
    phases = []
    for r in range(lag):
        idx = list(range(r, n, lag))
        if len(idx) < 3:
            continue
        if np_mod is not None:
            c, _ = pearson_np(np_mod, M[idx[:-1]].reshape(-1), M[idx[1:]].reshape(-1))
        else:
            aa, bb = [], []
            for k in range(len(idx) - 1):
                aa.extend(centered[idx[k]])
                bb.extend(centered[idx[k + 1]])
            c, _ = pearson_py(aa, bb)
        if c is not None:
            phases.append(c)

    out.update({
        "pooled_pearson": None if pv is None else round(pv, 4),
        "pair_mean_pearson": round(sum(cs) / len(cs), 4) if cs else None,
        "phase_avg_pearson": round(sum(phases) / len(phases), 4) if phases else None,
        "degenerate": deg_any,
        "pairs": n - lag,
        "dim": int(np_mod.asarray(vectors[0]).size) if np_mod is not None else len(vectors[0]),
    })
    return out


def phase_autocorr_scalar(series, lag, np_mod):
    if len(series) < lag + 2:
        return None
    vals = []
    for r in range(lag):
        seg = series[r::lag]
        if len(seg) < 3:
            continue
        if np_mod is not None:
            c, _ = pearson_np(np_mod, seg[:-1], seg[1:])
        else:
            c, _ = pearson_py(seg[:-1], seg[1:])
        if c is not None:
            vals.append(c)
    return round(sum(vals) / len(vals), 4) if vals else None


# --------------------------------------------------------------------------- report
DOC_BASELINES = {
    "old_decode_ep880": {
        "label": "pre-tiling decode, 238 frames (docs/BENCHMARKS.md ep880.mp4)",
        "consecutive_identical_pairs": 0,
        "near_duplicate_pairs": 75,
        "near_duplicate_pct": 31.6,
        "distinct_repeated_hashes": 54,
        "stalled_pct": 22.0,
        "motion_energy_ac17": 0.65,
    },
    "current_i2v_124f": {
        "label": "current code, 124-frame i2v (docs/BENCHMARKS.md)",
        "distinct_repeated_hashes": 0,
        "stalled_pct": 5.0,
        "motion_energy_ac17": 0.83,
    },
}


def motion_energy_at(scan, lag):
    for x in scan:
        if x["lag"] == lag:
            return x["motion_energy"]
    return None


def period_peak(scan, min_lag=8, margin=0.05, min_value=0.6):
    """Return the lag of a credible repeating pattern, or None.

    A 2D-sampled luma series alternates odd/even lags (measured on ep4 shot1: lag 1 = 0.67,
    2 = 0.88, 3 = 0.59, 4 = 0.87, ... 17 = 0.28, 18 = 0.51), so "the biggest value in the
    scan" is almost always a parity artifact. A real repeat must be a local maximum against
    *same-parity* neighbours two lags away, at a lag a viewer could see repeating (>= 8), and
    by a margin that is not noise.
    """
    vals = [x for x in scan if x.get("motion_energy") is not None]
    cand = [x for x in vals if x["lag"] >= min_lag]
    if not cand:
        return None
    best = max(cand, key=lambda x: x["motion_energy"])
    neighbours = [x["motion_energy"] for x in vals
                  if abs(x["lag"] - best["lag"]) == 2]
    if len(neighbours) < 2:
        return None
    if best["motion_energy"] < min_value:
        # A "peak" at 0.23 that happens to exceed its neighbours by noise is not a repeat.
        return None
    if best["motion_energy"] > max(neighbours) + margin:
        return best["lag"]
    return None


def assess(metrics):
    """Return (problems, notes). Problems are things a producer must look at;
    notes are informative fingerprints that are not necessarily defects."""
    problems, notes = [], []
    dup = metrics["duplicates"]
    mo = metrics["motion"]
    ac = metrics["autocorr"]
    if metrics["frames"]["decoded"] == 0:
        return ["decode-failed"], notes
    mean_d = mo["mean_abs_delta"] or 0.0

    if metrics["frames"].get("limited_by_flag"):
        notes.append("first-%d-frames-only" % metrics["frames"]["decoded"])
    if metrics["frames"]["truncated"]:
        problems.append("truncated-input(%d/%s frames decoded)" % (
            metrics["frames"]["decoded"], metrics["frames"]["expected_meta"]))
    if metrics["frames"]["partial_tail_bytes"]:
        notes.append("partial-tail(%d bytes)" % metrics["frames"]["partial_tail_bytes"])
    if metrics["decode_stderr_tail"]:
        notes.append("decoder-stderr")

    if mean_d < 0.5:
        problems.append("near-static(mean |dY| %.3f/255)" % mean_d)
    if dup["consecutive_identical_pairs"] > 0:
        problems.append("identical-consecutive-frames(%d pairs, longest run %d)" % (
            dup["consecutive_identical_pairs"],
            dup.get("longest_identical_run") or dup["consecutive_identical_pairs"]))
    if dup["distinct_repeated_hashes"] > 0:
        problems.append("repeated-frames(%d distinct hashes, %d excess copies)" % (
            dup["distinct_repeated_hashes"], dup["excess_copies"]))
    steady = metrics.get("motion_steady")
    fps = metrics["frames"].get("fps") or 0
    mid_freeze = None
    for run in (mo.get("stall_runs") or []):
        start_s = run["start_interval"] / float(fps) if fps else 0.0
        length_s = run["intervals"] / float(fps) if fps else 0.0
        # A freeze that starts after the i2v head and runs for >= 1 s is something a viewer
        # sees: ep4 shot4 held 32 intervals from 2.33 s to 3.67 s. The head (first 0.5 s) is
        # the sampler leaving the conditioning frame and is handled by motion_steady.
        if start_s >= 0.5 and length_s >= 1.0:
            mid_freeze = (start_s, start_s + length_s, run["intervals"])
            break
    if mid_freeze is not None:
        problems.append("mid-freeze(%.2fs-%.2fs, %d intervals below %.1fx median; a "
                        "freeze-then-jump, not slow motion)" % (
                            mid_freeze[0], mid_freeze[1], mid_freeze[2], mo["stall_fraction"]))
    if mo["stalled_pct"] is not None and mo["stalled_pct"] > 15.0 and mid_freeze is None:
        # An i2v clip starts on the conditioning frame, so a slow first half-second is the
        # sampler leaving the keyframe, not a frozen shot. If the stall figure collapses
        # once that head is dropped, say so instead of asking a producer to re-render.
        if steady and steady.get("stalled_pct") is not None and steady["stalled_pct"] <= 5.0:
            notes.append("head-stalls(%.1f%% overall vs %.1f%% after the first %.1f s; the "
                         "i2v sampler leaving its keyframe, not a freeze)" % (
                             mo["stalled_pct"], steady["stalled_pct"], steady["skipped_seconds"]))
        else:
            problems.append("stalls(%.1f%% of intervals below 0.5*median, longest run %d)" % (
                mo["stalled_pct"], mo["longest_stall_run"]))
    if mo["median_abs_delta"] == 0.0:
        notes.append("median-|dY|-is-0(%.1f%% of intervals are flat); stall metric undefined" % (
            mo["flat_pct"] or 0.0))
    if (mo["flat_pct"] or 0.0) > 40.0 and dup["consecutive_identical_pairs"] == 0:
        problems.append("flat-intervals(%.1f%% below %.2f/255, longest run %d)" % (
            mo["flat_pct"], mo["flat_threshold"], mo["longest_flat_run"]))
    if (mo["near_duplicate_pct"] is not None and mo["near_duplicate_pct"] > 15.0
            and mean_d > 3.0 and mo["longest_near_duplicate_run"] >= 2):
        problems.append("near-duplicates(%.1f%% < %.1f/255, longest run %d)" % (
            mo["near_duplicate_pct"], mo["near_threshold"], mo["longest_near_duplicate_run"]))
    elif (mo["near_duplicate_pct"] or 0.0) > 50.0 and 0.5 <= mean_d <= 3.0:
        notes.append("subtle-motion(mean |dY| %.2f, so the %.1f/255 near-dup threshold fires "
                     "on genuine slow motion; not a defect)" % (mean_d, mo["near_threshold"]))

    v = ac.get("motion_energy")
    if v is not None and mean_d >= 0.5:
        lag = ac["lag"]
        scan = metrics.get("scan") or []
        scan_peak = period_peak(scan, lag)
        # No --scan means no evidence either way: say nothing rather than guess.
        is_peak = bool(scan) and scan_peak is not None and scan_peak == lag
        if is_peak and 0.70 <= v <= 0.92:
            notes.append("period-%d(ac=%.3f; a local peak, one VAE temporal chunk)" % (lag, v))
        elif is_peak and v > 0.92:
            notes.append("strong-period-%d(ac=%.3f; near-looping)" % (lag, v))
        elif scan_peak is not None and scan_peak != lag:
            notes.append("period-peak-at-%d(ac=%.3f)" % (
                scan_peak, motion_energy_at(scan, scan_peak)))
        elif v > 0.60:
            notes.append("slow-swing(ac%d=%.3f, decaying monotonically -- one sustained rise "
                         "and fall, i.e. freeze-then-jump; a swing, not a period)" % (lag, v))

    if not problems:
        problems.append("ok")
    return problems, notes


def build_report(path, ffmpeg, ffprobe, args, np_mod, np_note):
    probe = probe_video(ffprobe, path)
    w, h = probe["width"], probe["height"]
    stderrs = []
    partial = 0
    gray_seconds = None

    if np_mod is not None:
        # One rgb24 pass gives exact-pixel hashes *and* exact luma deltas.
        main = decode_pass(ffmpeg, path, w, h, args.max_frames, False, np_mod,
                           args.grid, args.progress)
        hashes = main["hashes"]
        deltas = main["deltas"]
        vectors = main["vectors"]
        n = main["n"]
        partial = main["partial"]
        seconds = main["seconds"]
        fps_flags = main.get("fps_flags")
        stderrs.append(main["stderr"])
    else:
        # Pure Python: hash the rgb24 pass, then a cheap gray pass for luma.
        hpass = decode_pass(ffmpeg, path, w, h, args.max_frames, False, None,
                            0, args.progress, hash_only=True)
        hashes = hpass["hashes"]
        gpass = decode_pass(ffmpeg, path, w, h, args.max_frames, True, None,
                            args.grid, args.progress)
        n = len(hashes)
        if gpass["n"] != n:
            hashes = hashes[: gpass["n"]]
            n = gpass["n"]
        deltas = gpass["deltas"][: max(0, n - 1)]
        vectors = gpass["vectors"][:n]
        partial = max(hpass["partial"], gpass["partial"])
        seconds = round(hpass["seconds"] + gpass["seconds"], 2)
        gray_seconds = gpass["seconds"]
        fps_flags = gpass.get("fps_flags")
        stderrs.extend([hpass["stderr"], gpass["stderr"]])

    stderr = "\n".join(x for x in stderrs if x).strip()

    dup = duplicate_stats(hashes)
    mo = motion_stats(deltas, args.near_threshold, args.stall_fraction, args.flat_threshold)
    mo["stall_runs"] = stall_runs(deltas, args.stall_fraction, args.flat_threshold)
    fps_val = (parse_fps(probe["avg_frame_rate"]) or parse_fps(probe["r_frame_rate"]) or 0) or None
    steady = steady_state_motion(deltas, fps_val, args.skip_head, args.near_threshold,
                                 args.stall_fraction, args.flat_threshold)

    lag = args.lag
    ac_motion = autocorr(deltas, lag, np_mod)
    if vectors:
        if np_mod is not None:
            luma_means = [float(np_mod.mean(v)) for v in vectors]
        else:
            luma_means = [float(sum(vec)) / len(vec) for vec in vectors]
        ac_mean = autocorr(luma_means, lag, np_mod)
        vac = vector_autocorr(vectors, lag, np_mod)
    else:
        luma_means = []
        ac_mean = {"value": None, "degenerate": True, "reason": "no vectors"}
        vac = {"pooled_pearson": None, "pair_mean_pearson": None,
               "phase_avg_pearson": None, "degenerate": True, "reason": "no vectors"}

    metrics = {
        "file": os.path.abspath(path),
        "probe": probe,
        "frames": {
            "decoded": n,
            "expected_meta": probe["nb_frames_meta"],
            "truncated": bool(probe["nb_frames_meta"] and n and n < probe["nb_frames_meta"]
                              and not args.max_frames),
            "limited_by_flag": bool(args.max_frames),
            "partial_tail_bytes": partial,
            "fps": round(parse_fps(probe["avg_frame_rate"]) or parse_fps(probe["r_frame_rate"]) or 0, 3) or None,
        },
        "duplicates": dup,
        "motion": mo,
        "motion_steady": steady,
        "autocorr": {
            "lag": lag,
            "primary": "motion_energy",
            "motion_energy": ac_motion["value"],
            "motion_energy_degenerate": ac_motion["degenerate"],
            "motion_energy_meaningful": (mo["mean_abs_delta"] or 0.0) >= 0.5,
            "motion_energy_std": round(_std(deltas), 4),
            "luma_mean_std": round(_std(luma_means), 4),
            "luma_mean_meaningful": _std(luma_means) >= 0.02,
            "motion_energy_phase_avg": phase_autocorr_scalar(deltas, lag, np_mod),
            "luma_mean": ac_mean["value"],
            "luma_mean_degenerate": ac_mean["degenerate"],
            "frame_vector_grid": args.grid,
            "frame_vector_pooled": vac.get("pooled_pearson"),
            "frame_vector_pair_mean": vac.get("pair_mean_pearson"),
            "frame_vector_phase_avg": vac.get("phase_avg_pearson"),
            "frame_vector_degenerate": vac.get("degenerate", True),
        },
        "scan": None,
        "baselines": DOC_BASELINES,
        "runtime": {
            "seconds_decode": seconds,
            "seconds_decode_gray": gray_seconds,
            "numpy": np_mod is not None,
            "numpy_source": np_note,
            "fps_mode": fps_flags,
        },
        "decode_stderr_tail": stderr[-1200:] if stderr else "",
    }

    if args.scan:
        scan = []
        for l in range(1, args.scan + 1):
            if len(deltas) <= l:
                break
            v = autocorr(deltas, l, np_mod)
            scan.append({"lag": l, "motion_energy": v["value"]})
        metrics["scan"] = scan

    problems, notes = assess(metrics)
    metrics["flags"] = problems
    metrics["notes"] = notes
    return metrics


def fmt(v, nd=3):
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return ("%%.%df" % nd) % v
    return str(v)


def print_batch(reports):
    hdr = ("%-34s %5s %5s %6s %6s %6s %6s %6s  %s" % (
        "file", "frms", "dupH", "cons", "near", "stall", "|dY|", "ac%d" % (reports[0]["autocorr"]["lag"]), "flags"))
    print("batch summary (%d files)" % len(reports))
    print(hdr)
    print("-" * len(hdr))
    for m in reports:
        name = os.path.basename(m["file"])
        if len(name) > 34:
            name = name[:31] + "..."
        ac = m["autocorr"]
        print("%-34s %5d %5d %5d %5s %5s %6s %6s  %s" % (
            name,
            m["frames"]["decoded"],
            m["duplicates"]["distinct_repeated_hashes"],
            m["duplicates"]["consecutive_identical_pairs"],
            fmt(m["motion"]["near_duplicate_pct"], 1),
            fmt(m["motion"]["stalled_pct"], 1),
            fmt(m["motion"]["mean_abs_delta"], 2),
            fmt(ac["motion_energy"], 2),
            ("ok" if m["flags"] == ["ok"] else "ISSUES"),
        ))


def print_human(m):
    p = m["probe"]
    f = m["frames"]
    d = m["duplicates"]
    mo = m["motion"]
    ac = m["autocorr"]
    rt = m["runtime"]
    fps = f["fps"]
    print("== %s" % m["file"])
    print("probe    : %sx%s %s %s %s fps | %s frames (meta %s)%s | %s s | %s bps" % (
        p["width"], p["height"], p["codec"], p["pix_fmt"], fmt(fps, 3),
        f["decoded"], f["expected_meta"], " TRUNCATED" if f["truncated"] else "",
        fmt(p["duration"], 3), p["bit_rate"]))
    print("decode   : %.2fs%s%s" % (
        rt["seconds_decode"],
        " + gray pass %.2fs" % rt["seconds_decode_gray"] if rt["seconds_decode_gray"] else "",
        " (numpy)" if rt["numpy"] else " (pure python)",
    ))
    print("duplicates:")
    print("  consecutive identical pairs : %d / %d intervals (%s%%), longest run %d" % (
        d["consecutive_identical_pairs"], max(0, f["decoded"] - 1),
        fmt(d["consecutive_identical_pct"], 1), d["longest_identical_run"]))
    print("  exact repeated hashes       : %d distinct hash(es), %d frame occurrences, %d excess copies, %d pairs anywhere" % (
        d["distinct_repeated_hashes"], d["repeated_hash_frames"], d["excess_copies"], d["repeated_hash_pairs"]))
    print("  near-duplicate pairs        : %d / %d (%s%%) below %s/255, longest run %d" % (
        mo["near_duplicate_pairs"], mo["intervals"], fmt(mo["near_duplicate_pct"], 1),
        mo["near_threshold"], mo["longest_near_duplicate_run"]))
    print("motion:")
    print("  |dY| mean %s  median %s  p10 %s  p90 %s   (0-255 scale)" % (
        fmt(mo["mean_abs_delta"]), fmt(mo["median_abs_delta"]), fmt(mo["p10"]), fmt(mo["p90"])))
    if mo["stalled_intervals"] is None:
        print("  stalled intervals           : n/a (median |dY| = 0, stall metric undefined)")
    else:
        print("  stalled intervals           : %d / %d (%s%%) below %s x median, longest run %d" % (
            mo["stalled_intervals"], mo["intervals"], fmt(mo["stalled_pct"], 1), mo["stall_fraction"],
            mo["longest_stall_run"]))
    print("  flat intervals              : %d / %d (%s%%) below %.2f/255, longest run %d" % (
        mo["flat_intervals"], mo["intervals"], fmt(mo["flat_pct"], 1),
        mo["flat_threshold"], mo["longest_flat_run"]))
    print("autocorr @ lag %d:" % ac["lag"])
    me = fmt(ac["motion_energy"])
    me_tag = ""
    if not ac.get("motion_energy_meaningful", True):
        me_tag = "  [n/a: near-static, use frame vectors]"
    elif ac["motion_energy_degenerate"]:
        me_tag = "  [degenerate series]"
    print("  motion energy (documented)  : %s  (std %s luma units)%s" % (me, fmt(ac.get("motion_energy_std")), me_tag))
    print("  phase-averaged              : %s" % fmt(ac["motion_energy_phase_avg"]))
    print("  luma-mean series            : %s  (std %s luma units%s)" % (
        fmt(ac["luma_mean"]), fmt(ac.get("luma_mean_std"), 2),
        "; flat, ill-conditioned" if not ac.get("luma_mean_meaningful", True) else ""))
    print("  frame vectors %dx%d          : pooled %s | pair-mean %s | phase-avg %s" % (
        ac["frame_vector_grid"], ac["frame_vector_grid"],
        fmt(ac["frame_vector_pooled"]), fmt(ac["frame_vector_pair_mean"]), fmt(ac["frame_vector_phase_avg"])))
    if m.get("scan"):
        top = sorted([x for x in m["scan"] if x["motion_energy"] is not None],
                     key=lambda x: -x["motion_energy"])[:5]
        print("  lag scan top-5              : %s" % ", ".join("L%d=%s" % (x["lag"], fmt(x["motion_energy"], 2)) for x in top))
    print("flags    : %s" % ", ".join(m["flags"]))
    if m.get("notes"):
        print("notes    : %s" % ", ".join(m["notes"]))
    if d["top_groups"]:
        print("top repeated hashes (first groups):")
        for g in d["top_groups"][:5]:
            print("  %s x%d frames=%s" % (g["hash"], g["count"], g["frames"][:12]))
    if m["decode_stderr_tail"]:
        tail = m["decode_stderr_tail"].splitlines()[-4:]
        print("decode stderr (tail): %s" % " | ".join(tail))


def print_definitions():
    print(__doc__ or "")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Read-only duplicate/motion/lag-17 metrics for generated mp4 clips.",
        epilog="Definitions: run with --definitions",
    )
    ap.add_argument("video", nargs="*", help="input mp4 (read-only); pass several for a batch QC table")
    ap.add_argument("--json", action="store_true",
                    help="emit the JSON document (default: on; this flag is explicit/kept for compatibility)")
    ap.add_argument("--json-only", action="store_true", help="print only JSON (for jq)")
    ap.add_argument("--no-json", action="store_true", help="print only the human report")
    ap.add_argument("--out", metavar="FILE", help="also write the JSON document to FILE")
    ap.add_argument("--lag", type=int, default=17, help="autocorrelation lag in frames (default 17)")
    ap.add_argument("--grid", type=int, default=32, help="frame-vector grid size (default 32)")
    ap.add_argument("--near-threshold", type=float, default=1.5,
                    help="near-duplicate threshold in 0-255 luma units (default 1.5)")
    ap.add_argument("--stall-fraction", type=float, default=0.5,
                    help="an interval stalls below this fraction of the median (default 0.5)")
    ap.add_argument("--flat-threshold", type=float, default=0.25,
                    help="an interval is 'flat' below this many 0-255 luma units (default 0.25)")
    ap.add_argument("--max-frames", type=int, default=None, help="stop after N frames")
    ap.add_argument("--scan", type=int, default=0, metavar="N", help="also compute lags 1..N")
    ap.add_argument("--progress", type=int, default=0, metavar="N", help="progress every N frames on stderr")
    ap.add_argument("--no-numpy", action="store_true", help="force the pure-Python path")
    ap.add_argument("--definitions", action="store_true", help="print metric definitions and exit")
    ap.add_argument("--fail-on-issues", action="store_true",
                    help="exit 1 if any input is flagged with a problem (for CI)")
    ap.add_argument("--skip-head", type=float, default=0.5, metavar="SEC",
                    help="also report motion after dropping the first SEC seconds (i2v needs a "
                         "moment to leave the conditioning frame; default 0.5, 0 disables)")
    ap.add_argument("--stable-json", action="store_true",
                    help="zero timing fields so repeated runs of the same input are byte-identical")
    args = ap.parse_args(argv)

    if args.definitions:
        print_definitions()
        return 0
    if not args.video:
        ap.error("at least one input video is required (see --definitions)")

    videos = args.video
    for v in videos:
        if not os.path.isfile(v):
            raise SystemExit("film_metrics: no such file: %s" % v)

    ffmpeg = resolve_ffmpeg()
    ffprobe = resolve_ffprobe()
    if not ffmpeg or not ffprobe:
        raise SystemExit(
            "film_metrics: ffmpeg/ffprobe not found. Set FFMPEG=... FFPROBE=... or add them to PATH.")

    np_mod, np_note = try_numpy()
    if args.no_numpy:
        np_mod, np_note = None, "disabled by --no-numpy"
    elif np_mod is not None and np_note != "import":
        print("note: numpy discovered at %s (not on sys.path; installed via sys.path)" % np_note,
              file=sys.stderr)

    reports = []
    t0 = time.time()
    for v in videos:
        m = build_report(v, ffmpeg, ffprobe, args, np_mod, np_note)
        m["runtime"]["seconds_total"] = round(time.time() - t0, 2)
        reports.append(m)

    if args.stable_json:
        for m in reports:
            m["runtime"]["seconds_decode"] = None
            m["runtime"]["seconds_decode_gray"] = None
            m["runtime"]["seconds_total"] = None
    batch = len(reports) > 1
    doc_obj = reports if batch else reports[0]
    doc = json.dumps(doc_obj, indent=2, ensure_ascii=False, sort_keys=False)

    if args.json_only:
        print(doc)
    else:
        if batch:
            print_batch(reports)
            print()
        for m in reports:
            print_human(m)
            print()
        if not args.no_json:
            print("--- JSON ---")
            print(doc)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(doc + "\n")

    if args.fail_on_issues:
        bad = [m for m in reports if m["flags"] != ["ok"]]
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
