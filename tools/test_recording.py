"""
MOTOSIRA - OFFLINE accuracy check of the REAL model on a recording file.

This does NOT use the microphone, the Pi, MQTT or the dashboard, and saves nothing: it only
reads a WAV file, cuts it into 3 s windows (same rule as training), classifies each window
with the REAL model and prints the result. Use it to measure how the model does on a
recording it was NOT trained on.

    python tools/test_recording.py "C:\\path\\engine.wav" --expect valve_ticking
    python tools/test_recording.py a.wav b.wav --expect normal      # several files, same true label

--expect (normal | misfire | valve_ticking | knocking) is the TRUE condition of the recording; with it
the script reports window accuracy. The recording must not be one of the files used for training,
otherwise the number is optimistic.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from common import audio
from common.classifier import ModelStore, reliability_of


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--expect", choices=config.CLASSES, help="the TRUE condition of the recording(s)")
    ap.add_argument("--mode", default="real", choices=config.MODES)
    a = ap.parse_args()
    store = ModelStore()
    if not store.available(a.mode):
        sys.exit(f"No {a.mode} model trained.")
    known = store.info(a.mode)["classes"]
    if a.expect and a.expect not in known:
        print(f"NOTE: the {a.mode} model was never trained on '{a.expect}' - it cannot get it right.\n")
    total = right = 0
    for path in a.files:
        rec = audio.load_wav(path)
        an = audio.analyze_recording(rec)
        out = store.classify_windows(a.mode, an["windows"])
        print(f"{os.path.basename(path)}: {an['duration_s']} s, {an['n_windows']} windows, signal {an['signal_quality']}")
        print(f"  combined result : {out['label']}  (mean probability {out['confidence']:.0%}, "
              f"agreement {out['agreement']:.0%}, reliability {reliability_of(out['confidence'], out['agreement'])})")
        print(f"  window votes    : {out['breakdown']}")
        if a.expect:
            n = sum(1 for lab in out["window_labels"] if lab == a.expect)
            total += len(out["window_labels"]); right += n
            print(f"  correct windows : {n}/{len(out['window_labels'])} = {n / len(out['window_labels']):.0%}   "
                  f"whole recording: {'CORRECT' if out['label'] == a.expect else 'WRONG'}")
    if a.expect and total:
        print(f"\nOVERALL window accuracy: {right}/{total} = {right / total:.0%}")


if __name__ == "__main__":
    main()
