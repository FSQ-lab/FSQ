# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""VLC settings and reference SSIM/MFCC-DTW/perceptual video metrics."""

from __future__ import annotations

from pathlib import Path

from rule_support import BlockedRule, optional

CONFIG_RULES = {
    "check_qt_bgcone": ("qt-bgcone", "1", "expected_qt_bgcone"),
    "check_qt_max_volume": ("qt-max-volume", "125", "expected_qt_max_volume"),
    "check_qt_minimal_view": ("qt-minimal-view", "0", "expected_qt_minimal_view"),
    "check_qt_video_resize": ("qt-video-autoresize", "0", "qt-video-autoresize"),
    "check_global_key_play_pause": ("global-key-play-pause", "0", "expected_global_key_play_pause"),
    "check_one_instance_when_started_from_file": ("one-instance-when-started-from-file", "1", "expected_one_instance_when_started_from_file"),
}
METRICS = set(CONFIG_RULES) | {"check_qt_slider_colours", "is_vlc_recordings_folder", "compare_images", "compare_audios", "compare_videos"}


def metric(kind, actual, expected, options):
    if kind in CONFIG_RULES or kind in {"check_qt_slider_colours", "is_vlc_recordings_folder"}:
        lines = Path(actual).read_bytes().decode("utf-8").split("\n")
        if kind == "is_vlc_recordings_folder":
            for line in lines:
                if not line.startswith("#") and line.strip() and "input-record-path" in line:
                    return int(line.split("=")[-1].strip() == expected["recording_file_path"])
            return 0
        key, value, expected_key = CONFIG_RULES.get(kind, ("qt-slider-colours", "153;210;153;20;210;20;255;199;15;245;39;29", "expected_qt_slider_colours"))
        for line in lines:  # Reference deliberately also matches commented settings.
            if key + "=" in line or (kind == "check_qt_slider_colours" and key in line):
                value = line.split("=")[-1].strip()
                if kind == "check_global_key_play_pause":
                    value = "1" if value else "0"
        if kind == "check_qt_slider_colours" and expected["type"] == "blackish":
            values = [int(v) for v in value.split(";")]
            return int(all(all(v < 100 for v in rgb) for rgb in zip(values[0::3], values[1::3], values[2::3], strict=False)))
        target = expected[expected_key]
        return int(value == (str(target) if isinstance(target, int) else target))
    if kind == "compare_images":
        if not actual or not expected:
            return 0
        image, np = optional("PIL.Image"), optional("numpy")
        a, b = image.open(actual).convert("L"), image.open(expected).convert("L")
        size = min(a.size, b.size)
        return optional("skimage.metrics").structural_similarity(np.array(a.resize(size, image.Resampling.LANCZOS)), np.array(b.resize(size, image.Resampling.LANCZOS)))
    if kind == "compare_audios":
        if not actual or not expected:
            return 0
        librosa = optional("librosa")

        def features(path):
            signal, rate = librosa.load(path)
            return librosa.util.normalize(librosa.feature.mfcc(y=signal, sr=rate), axis=1).T

        a, b = features(actual), features(expected)
        distance, _ = optional("fastdtw").fastdtw(a, b, dist=optional("scipy.spatial.distance").cosine)
        return 1 / (1 + distance)
    if kind == "compare_videos":
        cv, image, hashes = optional("cv2"), optional("PIL.Image"), optional("imagehash")
        a, b = cv.VideoCapture(actual), cv.VideoCapture(expected)
        checked = mismatched = 0
        limit, threshold = options.get("max_frames_to_check", 100), options.get("threshold", 5)
        try:
            while checked < limit:
                ra, fa = a.read()
                rb, fb = b.read()
                if not ra or not rb:
                    return ra == rb
                ha = hashes.phash(image.fromarray(cv.cvtColor(fa, cv.COLOR_BGR2RGB)))
                hb = hashes.phash(image.fromarray(cv.cvtColor(fb, cv.COLOR_BGR2RGB)))
                checked += 1
                mismatched += ha - hb > threshold
                if mismatched > threshold:
                    return False
            return True
        finally:
            a.release()
            b.release()
    raise BlockedRule("media_metric_not_implemented:" + kind)
