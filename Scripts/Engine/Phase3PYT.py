import os
import sys
import json
import math
import subprocess
import re

_PTS_RE = re.compile(r'pts_time:([0-9.]+)')

# ==============================================================================
# WORKER TRANSNET
# ==============================================================================
if "--worker" in sys.argv:
    import warnings
    warnings.filterwarnings("ignore")
    import numpy as np
    import torch
    import ffmpeg
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from transnetv2_pytorch import TransNetV2

    INPUT_H, INPUT_W = 27, 48

    def get_first_frame_pts(video_path, start_sec, ffmpeg_bin):
        ffmpeg_exe = os.path.join(ffmpeg_bin, "ffmpeg.exe")
        cmd = [
            ffmpeg_exe, "-hide_banner", "-nostats",
            "-ss", str(start_sec), "-i", video_path,
            "-copyts", "-vf", "showinfo", "-loglevel", "info",
            "-frames:v", "1", "-f", "null", "-"
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=10)
            m = _PTS_RE.search(result.stderr.decode(errors="replace"))
            if m:
                return float(m.group(1))
        except Exception:
            pass
        return None

    def extract_frames_segment(video_path, start_sec, end_sec, fps, ffmpeg_bin):
        duration = end_sec - start_sec
        if duration <= 0:
            return np.empty((0, INPUT_H, INPUT_W, 3), dtype=np.uint8), round(start_sec * fps)

        def _extract():
            raw = ffmpeg.input(video_path, ss=start_sec, t=duration)\
                .output('pipe:', format='rawvideo', pix_fmt='rgb24',
                        s=f'{INPUT_W}x{INPUT_H}', vsync='0', threads=1)\
                .run(capture_stdout=True, capture_stderr=True)[0]
            n = len(raw) // (INPUT_H * INPUT_W * 3)
            return np.frombuffer(raw, np.uint8).reshape([n, INPUT_H, INPUT_W, 3])

        def _pts():
            return get_first_frame_pts(video_path, start_sec, ffmpeg_bin)

        with ThreadPoolExecutor(max_workers=2) as tp:
            f_frames = tp.submit(_extract)
            f_pts = tp.submit(_pts)
            try:
                frames = f_frames.result()
                pts_val = f_pts.result()
            except Exception:
                return np.empty((0, INPUT_H, INPUT_W, 3), dtype=np.uint8), round(start_sec * fps)

        start_frame = round(pts_val * fps) if pts_val is not None else round(start_sec * fps)
        return frames, start_frame

    def main_worker():
        video_path = sys.argv[2]
        segments_json = sys.argv[3]
        output_pred_file = sys.argv[4]
        fps = float(sys.argv[5])
        ffmpeg_bin = sys.argv[6]

        with open(segments_json, "r", encoding="utf-8") as f:
            segments = json.load(f)

        num_workers = min(os.cpu_count() or 1, len(segments)) if segments else 1
        extracted = [None] * len(segments)

        def _worker(idx, s, e):
            for attempt in (1, 2):
                try:
                    frames, start_f = extract_frames_segment(video_path, s, e, fps, ffmpeg_bin)
                    return idx, frames, start_f
                except Exception:
                    if attempt == 2:
                        return idx, np.empty((0, INPUT_H, INPUT_W, 3), dtype=np.uint8), round(s * fps)

        with ThreadPoolExecutor(max_workers=num_workers) as executor:
            futures = [executor.submit(_worker, i, s, e) for i, (s, e) in enumerate(segments)]
            for i, future in enumerate(as_completed(futures), 1):
                idx, frames, start_f = future.result()
                extracted[idx] = (frames, start_f)
                pct = int((i / len(segments)) * 40)
                print(f"Extraction: {pct}%", flush=True)

        print("START_PYSCENE", flush=True)

        device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
        model = TransNetV2(device=device)
        model.eval()

        VALID, MARGIN = 300, 100
        pred_dict = {}

        for frames, start_f in extracted:
            n_frames = frames.shape[0]
            if n_frames == 0:
                continue

            single_pred = np.empty(n_frames, dtype=np.float32)
            all_pred = np.empty(n_frames, dtype=np.float32)

            pos = 0
            while pos < n_frames:
                end = min(n_frames, pos + VALID)
                lo, hi = max(0, pos - MARGIN), min(n_frames, end + MARGIN)
                batch = torch.from_numpy(frames[lo:hi][np.newaxis, ...]).to(device)
                with torch.no_grad():
                    p_single, p_all = model.predict_raw(batch)
                single_pred[pos:end] = p_single.squeeze().cpu().numpy()[pos - lo: pos - lo + (end - pos)]
                all_pred[pos:end] = p_all.squeeze().cpu().numpy()[pos - lo: pos - lo + (end - pos)]
                pos = end

            comb_pred = np.maximum(single_pred, all_pred)

            for local_idx in range(n_frames):
                p_cut = float(single_pred[local_idx])
                p_comb = float(comb_pred[local_idx])
                if p_comb >= 0.10 or p_cut >= 0.10:
                    global_f = start_f + local_idx
                    if global_f not in pred_dict or p_comb > pred_dict[global_f][1]:
                        pred_dict[global_f] = (round(p_cut, 3), round(p_comb, 3))

        with open(output_pred_file, "w", encoding="utf-8") as f:
            json.dump(pred_dict, f)

        print("TRANSNET_DONE", flush=True)
        sys.exit(0)

    if __name__ == '__main__':
        main_worker()


# ==============================================================================
# Orchestrator
# ==============================================================================
import threading
from scenedetect import open_video, SceneManager
from scenedetect.detectors import AdaptiveDetector
import pysrt
from concurrent.futures import ThreadPoolExecutor, as_completed

PROJECT_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ENGINE_PYTHON = os.path.join(PROJECT_PATH, "engine", "python.exe")
FFMPEG_BIN = os.path.join(PROJECT_PATH, "ffmpeg", "bin")

TOLERANCE_FRAMES = 2
MOTION_FLOOR = 0.11
RECALL_THRESHOLD = 0.50
TRANSITION_SPAN = 14
DEDUP_GAP = 8


def video_is_vfr(video_path):
    ffprobe_exe = os.path.join(FFMPEG_BIN, "ffprobe.exe")
    try:
        r = subprocess.run([ffprobe_exe, "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "packet=pts_time", "-of", "csv=p=0", video_path],
                           capture_output=True, text=True, timeout=600)
        pts = sorted(float(x) for x in r.stdout.split() if x.strip() not in ("", "N/A"))
    except Exception as e:
        print(f"VFR check skipped ({e}): constant frame rate assumed", flush=True)
        return False
    if len(pts) < 100:
        return False

    step = (pts[-1] - pts[0]) / (len(pts) - 1)
    tol = max(0.002, 0.10 * step)
    off = 0
    for a, b in zip(pts, pts[1:]):
        d = b - a
        if d <= tol:
            continue
        k = round(d / step)
        if k < 1 or abs(d - k * step) > tol:
            off += 1
    return off >= 24


def get_segments_to_analyze(srt_path, min_gap=5.0, margin=1.0):
    subs = pysrt.open(srt_path, encoding='utf-8')
    if not subs:
        return []
    segments = []
    current_start = max(0, subs[0].start.ordinal / 1000 - margin * 2)
    last_end = subs[0].end.ordinal / 1000

    for i in range(1, len(subs)):
        current_sub = subs[i]
        gap = (current_sub.start.ordinal / 1000) - (subs[i-1].end.ordinal / 1000)
        if gap >= min_gap:
            segments.append((current_start, subs[i-1].end.ordinal / 1000 + margin))
            current_start = current_sub.start.ordinal / 1000 - margin
        last_end = current_sub.end.ordinal / 1000

    segments.append((current_start, last_end + margin))
    return segments


def _process_pyscene_segment_once(args):
    segment, video_path, fps = args
    start_time, end_time = segment
    try:
        video = open_video(video_path)
        video.seek(max(0, start_time - 0.5))
        sm = SceneManager()
        sm.add_detector(AdaptiveDetector(adaptive_threshold=3, min_content_val=20))
        sm.detect_scenes(video, end_time=end_time + 0.5)

        cuts = []
        for scene in sm.get_scene_list():
            s_sec = scene[0].seconds
            if start_time <= s_sec <= end_time:
                cuts.append((scene[0].frame_num, s_sec))
        return cuts
    except Exception as e:
        print(f"Error processing segment {start_time}-{end_time}: {e}")
        return None


def run_pyscene_segment(args):
    cuts = _process_pyscene_segment_once(args)
    if cuts is None:
        print(f"Retrying segment {args[0][0]}-{args[0][1]}...", flush=True)
        cuts = _process_pyscene_segment_once(args)
    return cuts if cuts is not None else []


def export_srt(frame_cuts, time_dict, output_path, fps, use_pts=False):
    def frame_to_timecode(frame, fps):
        if math.isclose(fps, 24000/1001, rel_tol=1e-5):
            total_milliseconds = round((frame * 1000 * 1001) / 24000)
        elif math.isclose(fps, 23.810, rel_tol=1e-5):
            total_milliseconds = round(frame * 1000 / 23.810)
        elif math.isclose(fps, 24.0, rel_tol=1e-5):
            total_milliseconds = round(frame * 1000 / 24)
        elif math.isclose(fps, 24.794, rel_tol=1e-5):
            total_milliseconds = round(frame * 1000 / 24.794)
        elif math.isclose(fps, 25000/1001, rel_tol=1e-5):
            total_milliseconds = round((frame * 1000 * 1001) / 25000)
        elif math.isclose(fps, 25.0, rel_tol=1e-5):
            total_milliseconds = round(frame * 1000 / 25)
        elif math.isclose(fps, 30000/1001, rel_tol=1e-5):
            total_milliseconds = round((frame * 1000 * 1001) / 30000)
        elif math.isclose(fps, 30.0, rel_tol=1e-5):
            total_milliseconds = round(frame * 1000 / 30)
        elif math.isclose(fps, 15.0, rel_tol=1e-5):
            total_milliseconds = round(frame * 1000 / 15.0)
        elif math.isclose(fps, 60000/1001, rel_tol=1e-5):
            total_milliseconds = round((frame * 1000 * 1001) / 60000)
        else:
            total_milliseconds = round(frame * 1000 / fps)

        hrs = total_milliseconds // 3600000
        mins = (total_milliseconds % 3600000) // 60000
        secs = (total_milliseconds % 60000) // 1000
        millis = total_milliseconds % 1000
        return f"{hrs:02}:{mins:02}:{secs:02},{millis:03}"

    def seconds_to_timecode(seconds):
        total_milliseconds = round(seconds * 1000)
        hrs = total_milliseconds // 3600000
        mins = (total_milliseconds % 3600000) // 60000
        secs = (total_milliseconds % 60000) // 1000
        millis = total_milliseconds % 1000
        return f"{hrs:02}:{mins:02}:{secs:02},{millis:03}"

    def get_sec(f):
        return time_dict.get(f, f / fps)

    with open(output_path, 'w', encoding='utf-8') as f:
        for i, f_start in enumerate(frame_cuts):
            if use_pts:
                start_tc = seconds_to_timecode(get_sec(f_start))
                if i < len(frame_cuts) - 1:
                    end_tc = seconds_to_timecode(get_sec(frame_cuts[i + 1]))
                else:
                    end_tc = seconds_to_timecode(get_sec(f_start) + 2.0)
            else:
                start_tc = frame_to_timecode(f_start, fps)
                if i < len(frame_cuts) - 1:
                    end_tc = frame_to_timecode(frame_cuts[i + 1], fps)
                else:
                    end_tc = frame_to_timecode(f_start + int(fps * 2), fps)
            f.write(f"{i+1}\n{start_tc} --> {end_tc}\nScene {i+1}\n\n")


def apply_offset(input_path, output_path, offset_sec):
    subs = pysrt.open(input_path, encoding='utf-8')
    ms = int(offset_sec * 1000)
    for s in subs:
        s.start.ordinal += ms
        s.end.ordinal += ms
    subs.save(output_path, encoding='utf-8')


def main():
    video_path = os.environ.get("AUTOSUB_PHASE3_VIDEO")
    if not video_path or not os.path.isfile(video_path):
        handshake_path = os.path.join(PROJECT_PATH, ".asr_pipeline_paths.json")
        video_path = None
        try:
            with open(handshake_path, "r", encoding="utf-8") as f:
                video_path = json.load(f).get("video_path")
        except Exception:
            pass
        if not video_path or not os.path.isfile(video_path):
            mkv_files = [f for f in os.listdir(PROJECT_PATH) if f.endswith('.mkv')]
            if not mkv_files:
                raise FileNotFoundError("No .mkv video found.")
            video_path = os.path.join(PROJECT_PATH, mkv_files[0])

    srt_path = os.environ.get("AUTOSUB_PHASE3_SRT") or os.path.join(PROJECT_PATH, "adjusted_Sub.srt")
    if not os.path.exists(srt_path):
        raise FileNotFoundError(f"File not found: {srt_path}")

    output_dir = os.environ.get("AUTOSUB_PHASE3_OUTPUT") or PROJECT_PATH


    v = open_video(video_path)
    fps = float(v.frame_rate)
    segments = get_segments_to_analyze(srt_path, min_gap=5.0, margin=1.0)
    print(f"Frame rate: {fps:.3f} fps | Segments: {len(segments)}")

    tmp_segments = os.path.join(PROJECT_PATH, ".tmp_segments.json")
    tmp_preds = os.path.join(PROJECT_PATH, ".tmp_transnet_preds.json")
    with open(tmp_segments, "w", encoding="utf-8") as f:
        json.dump(segments, f)

    worker_cmd = [
        ENGINE_PYTHON, os.path.abspath(__file__), "--worker",
        video_path, tmp_segments, tmp_preds, str(fps), FFMPEG_BIN
    ]
    worker_env = os.environ.copy()
    worker_env["PYTHONUNBUFFERED"] = "1"
    worker_env["PATH"] = FFMPEG_BIN + os.pathsep + worker_env.get("PATH", "")

    worker_proc = subprocess.Popen(worker_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=worker_env)

    pyscene_cuts = []
    pyscene_time_dict = {}
    pyscene_thread = None

    def run_pyscene_parallel():
        nonlocal pyscene_cuts, pyscene_time_dict
        all_cuts = []
        threads = min(os.cpu_count() or 1, len(segments)) if segments else 1
        args_list = [(seg, video_path, fps) for seg in segments]

        with ThreadPoolExecutor(max_workers=threads) as executor:
            futures = [executor.submit(run_pyscene_segment, arg) for arg in args_list]
            for i, fut in enumerate(as_completed(futures), 1):
                res = fut.result()
                all_cuts.extend(res)
                pct = 40 + int((i / len(segments)) * 50)
                print(f"Analysis: {pct}%", flush=True)

        for fn, sec in all_cuts:
            pyscene_time_dict[fn] = sec
            pyscene_cuts.append(fn)
        pyscene_cuts = sorted(list(set(pyscene_cuts)))

    for line in worker_proc.stdout:
        line_clean = line.strip()
        if "Extraction:" in line_clean:
            print(line_clean, flush=True)
        elif line_clean == "START_PYSCENE":
            print("TransNet on GPU -> Starting PySceneDetect on CPU", flush=True)
            pyscene_thread = threading.Thread(target=run_pyscene_parallel)
            pyscene_thread.start()

    worker_proc.wait()
    if pyscene_thread:
        pyscene_thread.join()

    transnet_preds = {}
    if os.path.exists(tmp_preds):
        with open(tmp_preds, "r", encoding="utf-8") as f:
            transnet_preds = {int(k): tuple(v) for k, v in json.load(f).items()}

    for tmp in (tmp_segments, tmp_preds):
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

    # ==============================================================================
    # 7. FILTERING LOGIC
    # ==============================================================================

    # Scene di margine: prima del primo sub / dopo l'ultimo sub.
    _subs_anchor = pysrt.open(srt_path, encoding='utf-8')
    if _subs_anchor:
        _first_sub_f = round(_subs_anchor[0].start.ordinal / 1000 * fps)
        _last_sub_f = round(_subs_anchor[-1].end.ordinal / 1000 * fps)
    else:
        _first_sub_f = -1
        _last_sub_f = 10**9
    margin_cuts = {f for f in pyscene_cuts if f < _first_sub_f or f > _last_sub_f}
    pyscene_cuts = [f for f in pyscene_cuts if f not in margin_cuts]

    # PASSO 1: validazione PyScene
    confirmed_pyscene = set()
    rejected_pyscene = set()
    for f in pyscene_cuts:
        window = [transnet_preds.get(f + offset, (0.0, 0.0))[0]
                  for offset in range(-TOLERANCE_FRAMES, TOLERANCE_FRAMES + 1)]
        max_transnet = max(window) if window else 0.0
        if max_transnet >= MOTION_FLOOR:
            confirmed_pyscene.add(f)
        else:
            rejected_pyscene.add(f)

    # PASSO 2: cluster TransNet
    strong_frames = {f for f, (p_cut, _) in transnet_preds.items()
                     if p_cut >= RECALL_THRESHOLD}
    strong_sorted = sorted(strong_frames)

    clusters = []
    if strong_sorted:
        cs = strong_sorted[0]
        cl = strong_sorted[0]
        for f in strong_sorted[1:]:
            if f - cl <= TOLERANCE_FRAMES:
                cl = f
            else:
                clusters.append((cs, cl))
                cs = f
                cl = f
        clusters.append((cs, cl))

    # PASSO 3: ripristina PyScene scartati con cluster TransNet
    restored_pyscene = set()
    for f in rejected_pyscene:
        has_nearby_cluster = any(
            abs(ce - f) <= TRANSITION_SPAN or abs(cs - f) <= TRANSITION_SPAN
            for (cs, ce) in clusters
        )
        if has_nearby_cluster:
            restored_pyscene.add(f)

    validated_pyscene = confirmed_pyscene | restored_pyscene

    # PASSO 4: coppie protette solo per gap 8-14
    transition_pairs = set()
    for f in validated_pyscene:
        exits_after = [ce + 1 for (cs, ce) in clusters
                       if DEDUP_GAP <= ce + 1 - f <= TRANSITION_SPAN]
        if exits_after:
            transition_pairs.add((f, min(exits_after)))

    # PASSO 5: costruzione final_frames
    final_frames = set(validated_pyscene)
    for (cs, ce) in clusters:
        exit_frame = ce + 1
        has_pyscene = any(abs(exit_frame - f) <= TRANSITION_SPAN
                          for f in validated_pyscene)
        if not has_pyscene:
            # Condizione 1: diff max dentro il cluster
            max_diff_cluster = max(
                (transnet_preds.get(f, (0.0, 0.0))[1]
                 - transnet_preds.get(f, (0.0, 0.0))[0]
                 for f in range(cs, ce + 1)),
                default=0.0
            )
            # Condizione 2: diff max e conta frame high-comb in finestra ±5
            max_diff_window = 0.0
            high_comb_count = 0
            for f in range(cs - 5, ce + 6):
                p_cut, p_comb = transnet_preds.get(f, (0.0, 0.0))
                d = p_comb - p_cut
                if d > max_diff_window:
                    max_diff_window = d
                if p_comb >= 0.40:
                    high_comb_count += 1
            is_transition = (max_diff_cluster >= 0.10) or \
                            (max_diff_window >= 0.80 and high_comb_count >= 8)
            if is_transition:
                continue
        if not any(abs(exit_frame - existing) <= TOLERANCE_FRAMES
                   for existing in final_frames):
            final_frames.add(exit_frame)

    # PASSO 6: dedup
    sorted_frames = sorted(final_frames)
    cleaned_frames = []
    for f in sorted_frames:
        if not cleaned_frames:
            cleaned_frames.append(f)
            continue
        diff = f - cleaned_frames[-1]
        if diff > DEDUP_GAP:
            cleaned_frames.append(f)
        elif (cleaned_frames[-1], f) in transition_pairs:
            cleaned_frames.append(f)
        elif cleaned_frames[-1] not in validated_pyscene and f in validated_pyscene:
            cleaned_frames[-1] = f
    cleaned_frames = sorted(set(cleaned_frames) | margin_cuts)

    use_pts = video_is_vfr(video_path)
    if use_pts:
        print("Variable frame rate video: scene times taken from the real frame times", flush=True)

    raw_srt = os.path.join(output_dir, "scene_timestamps.srt")
    adj_srt = os.path.join(output_dir, "scene_timestamps_adjusted.srt")
    export_srt(cleaned_frames, pyscene_time_dict, raw_srt, fps, use_pts=use_pts)

    offset = -0.020 if abs(fps - 23.976) < 0.001 else 0.0
    apply_offset(raw_srt, adj_srt, offset)

    n_pyscene = sum(1 for f in cleaned_frames if f in validated_pyscene)
    n_transnet = len(cleaned_frames) - n_pyscene
    print("Analysis: 100%", flush=True)
    print(f"Scenes confirmed after filter: {len(cleaned_frames)} "
          f"(PyScene: {n_pyscene}, TransNet: {n_transnet})")
    print(f"File saved: scene_timestamps_adjusted.srt (Offset: {offset:.3f}s)")


if __name__ == '__main__':
    main()