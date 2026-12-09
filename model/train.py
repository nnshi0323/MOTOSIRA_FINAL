"""
MOTOSIRA — Random Forest training and evaluation (thesis Obj. 3; methodology [105], [122])

    python model/train.py --mode real     # REAL recordings in model/training_data/
    python model/train.py --mode mock     # SIMULATED dataset in model/mock_data/ (demo only)

Dataset layout:  <data dir>/<class>/<motorcycle_slug>/*.wav   (3-second clips)

What it does
  1. Extracts features with common/audio.py — the SAME code the Pi uses live.
  2. Holds out a TEST set split BY SOURCE RECORDING when every class has >= 2 recordings
     (clips from one recording never appear in both train and test). Otherwise it holds out
     the LAST 25% (in time) of each recording with a 1-clip gap, and labels the result optimistic.
  3. Tunes Random Forest hyper-parameters with cross-validation using the same kind of split,
     scored by macro-F1. Also runs leave-one-recording-out for classes with several recordings.
  4. Reports accuracy, per-class precision/recall/F1 and a confusion matrix,
     in aggregate AND per motorcycle model; saves a PNG for the slides.
  5. Refits the tuned model on all data and saves it to model/trained/<mode>/.
"""
import argparse
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # type: ignore

import config
from common import audio
from common.classifier import model_paths
from common import augment


def group_of(stem, label, slug):
    """Clips cut from the same source recording share a group id."""
    # e.g. "normal_20260825132535_004"      -> "20260825132535"
    #      "aug_normal_20260825132535_004_02" -> "20260825132535"  (same group as its source)
    #      "knocking_pi_20261001_101500_003"  -> "pi_20261001_101500"
    s, prev = stem, None
    while s != prev:
        prev = s
        for prefix in ("aug_", "mock_", f"{label}_"):
            if s.startswith(prefix):
                s = s[len(prefix):]
        if re.search(r"_\d{1,3}$", s):          # clip / augmentation index (1–3 digits)
            s = re.sub(r"_\d{1,3}$", "", s)
    return f"{slug}/{s}"


def clip_no(stem):
    """Clip index inside its source recording (for aug_ files: the SOURCE clip's index)."""
    nums = re.findall(r"_(\d{1,3})(?=_|$)", stem)
    if not nums:
        return 0
    return int(nums[-2]) if stem.startswith("aug_") and len(nums) >= 2 else int(nums[-1])


def load_dataset(mode, noise_copies=0, noise_bank=None):
    """Returns X, y, groups, bikes, files, clipnos and (if noise_copies > 0) a dict with the
    noise-augmented TRAINING copies (Xa, src = index of the source clip) and one noisy version of
    every clip at a fixed SNR (Xn) used only to report noise robustness on held-out clips."""
    root = config.DATA_DIRS[mode]
    rng = np.random.default_rng(42)
    Xa, src, Xn = [], [], []
    X, y, groups, bikes, files, clipnos = [], [], [], [], [], []
    for label in config.CLASSES:
        for slug in sorted(config.SLUG_TO_MODEL):
            folder = os.path.join(root, label, slug)
            if not os.path.isdir(folder):
                continue
            wavs = sorted(f for f in os.listdir(folder) if f.lower().endswith(".wav"))
            for i, name in enumerate(wavs):
                path = os.path.join(folder, name)
                try:
                    clip = audio.load_wav(path)
                    feats = audio.analyze(clip)["features"]
                    if noise_copies:
                        extra = [audio.analyze(augment.add_background_noise(
                            clip, float(rng.choice(augment.TRAIN_SNR_DB)), rng, noise_bank))["features"]
                            for _ in range(noise_copies)]
                        noisy_test = audio.analyze(augment.add_background_noise(clip, augment.TEST_SNR_DB, rng, noise_bank))["features"]
                except Exception as exc:
                    print(f"  skipped {path}: {exc}")
                    continue
                if noise_copies:
                    Xa += extra
                    src += [len(X)] * len(extra)
                    Xn.append(noisy_test)
                X.append(feats)
                y.append(label)
                groups.append(group_of(os.path.splitext(name)[0], label, slug))
                bikes.append(config.SLUG_TO_MODEL[slug])
                files.append(os.path.relpath(path, config.BASE_DIR))
                clipnos.append(clip_no(os.path.splitext(name)[0]))
                if (i + 1) % 50 == 0:
                    print(f"  {label}/{slug}: {i + 1}/{len(wavs)}")
    out = (np.array(X), np.array(y), np.array(groups), np.array(bikes), files, np.array(clipnos))
    if noise_copies:
        return out + ({"Xa": np.array(Xa), "src": np.array(src), "Xn": np.array(Xn)},)
    return out + (None,)


def print_balance(y, bikes, groups):
    print("\nDataset (clips / source recordings) — target ~%d clips per cell:" %
          config.DATASET_TARGET_PER_CLASS_PER_MODEL)
    head = f"  {'class':<15}" + "".join(f"{m[:20]:>24}" for m in config.MOTORCYCLE_MODELS)
    print(head)
    for label in config.CLASSES:
        row = f"  {label:<15}"
        for m in config.MOTORCYCLE_MODELS:
            mask = (y == label) & (bikes == m)
            row += f"{f'{int(mask.sum())} / {len(set(groups[mask]))}':>24}"
        print(row)


def _order(idx, clipnos):
    return sorted(idx, key=lambda i: clipnos[i])


def blocked_split(groups, clipnos, test_frac=0.25, purge=1):
    """Time-blocked split: the last test_frac of every recording is the test set; `purge`
    clips just before it are dropped from training so neighbouring (overlap-free but
    acoustically near-identical) clips do not leak across the boundary."""
    tr, te = [], []
    for g in sorted(set(groups)):
        idx = _order(np.where(groups == g)[0], clipnos)
        n_te = max(1, int(round(len(idx) * test_frac)))
        cut = len(idx) - n_te
        te += idx[cut:]
        tr += idx[:max(0, cut - purge)]
    return np.array(tr), np.array(te)


def blocked_folds(groups, clipnos, k=4, purge=1):
    """k contiguous-in-time folds per recording, with a purge gap on both sides."""
    folds = []
    for f in range(k):
        tr, te = [], []
        for g in sorted(set(groups)):
            idx = _order(np.where(groups == g)[0], clipnos)
            n = len(idx)
            lo, hi = n * f // k, n * (f + 1) // k
            te += idx[lo:hi]
            tr += idx[:max(0, lo - purge)] + idx[min(n, hi + purge):]
        if te and tr:
            folds.append((np.array(tr), np.array(te)))
    return folds


def make_plan(y, groups, clipnos):
    """Grouped split when every class has >= 2 source recordings; otherwise time-blocked
    (optimistic) and say so loudly."""
    from sklearn.model_selection import StratifiedGroupKFold  # type: ignore
    min_groups = min(len(set(groups[y == c])) for c in set(y))
    if min_groups >= 2:
        k = min(5, min_groups)
        tr, te = next(StratifiedGroupKFold(n_splits=k, shuffle=True, random_state=42).split(np.zeros(len(y)), y, groups))
        inner_k = min(5, min(len(set(groups[tr][y[tr] == c])) for c in set(y[tr])))
        inner = list(StratifiedGroupKFold(n_splits=max(2, inner_k), shuffle=True, random_state=42)
                     .split(np.zeros(len(tr)), y[tr], groups[tr]))
        return {"method": "grouped by recording", "short": "grouped by recording",
                "note": "Test clips come from recordings the model never saw in training.",
                "train": tr, "test": te, "inner": inner}
    tr, te = blocked_split(groups, clipnos)
    inner = blocked_folds(groups[tr], clipnos[tr], k=4, purge=1)
    note = ("OPTIMISTIC: at least one class has only ONE source recording, so the test set is the last 25% "
            "(in time) of each recording, with a 1-clip gap. Same engine, same session, same microphone "
            "placement as training - this does NOT prove the model works on a different recording. "
            "Record more separate sessions per class before reporting accuracy.")
    print("\n  WARNING: " + note)
    return {"method": "time-blocked (optimistic)", "short": "time-blocked, optimistic", "note": note,
            "train": tr, "test": te, "inner": inner}


def leave_one_recording_out(best, X, y, groups, aug=None):
    """For classes with >= 2 recordings: hold out each recording in turn, train on the rest,
    report recall on the held-out recording. This is the honest 'new recording' check."""
    from sklearn.base import clone  # type: ignore
    multi = [c for c in set(y) if len(set(groups[y == c])) >= 2]
    if not multi or sum(len(set(groups[y == c])) for c in multi) > 40:
        return []
    out = []
    for c in sorted(multi):
        for g in sorted(set(groups[y == c])):
            m = groups == g
            if len(set(y[~m])) < 2:
                continue
            Xt, yt = X[~m], y[~m]
            if aug is not None:                       # noisy copies of the TRAINING recordings only
                keep = ~m[aug["src"]]
                Xt = np.vstack([Xt, aug["Xa"][keep]])
                yt = np.concatenate([yt, y[aug["src"]][keep]])
            est = clone(best).fit(Xt, yt)
            pred = est.predict(X[m])
            row = {"class": str(c), "recording": str(g), "clips": int(m.sum()),
                   "recall": round(float((pred == c).mean()), 4)}
            if aug is not None:
                row["recall_noisy_10db"] = round(float((est.predict(aug["Xn"][m]) == c).mean()), 4)
            out.append(row)
    return out


def save_confusion_png(cm, labels, title, path):
    import matplotlib  # type: ignore
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt  # type: ignore
    fig, ax = plt.subplots(figsize=(6.4, 5.4), dpi=150)
    ax.imshow(cm, cmap="Oranges")
    names = [config.CLASS_LABELS.get(l, l) for l in labels]
    ax.set_xticks(range(len(labels)), names, rotation=30, ha="right")
    ax.set_yticks(range(len(labels)), names)
    ax.set_xlabel("Predicted")
    ax.set_ylabel("Actual (ground truth)")
    ax.set_title(title, fontsize=10)
    top = cm.max() if cm.size else 1
    for i in range(cm.shape[0]):
        for j in range(cm.shape[1]):
            ax.text(j, i, str(cm[i, j]), ha="center", va="center",
                    color="white" if cm[i, j] > top / 2 else "black", fontsize=12)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def train(mode, noise_aug=0, noise_dir=None):
    import joblib  # type: ignore
    import sklearn  # type: ignore
    import librosa  # type: ignore
    from sklearn.ensemble import RandomForestClassifier  # type: ignore
    from sklearn.metrics import accuracy_score, classification_report, confusion_matrix  # type: ignore
    from sklearn.model_selection import GridSearchCV  # type: ignore
    from sklearn.pipeline import Pipeline  # type: ignore
    from sklearn.preprocessing import StandardScaler  # type: ignore

    synthetic = mode == "mock"
    print(f"=== MOTOSIRA training — {config.MODE_LABELS[mode]} ===")
    if synthetic:
        print("NOTE: SIMULATED dataset. Metrics demonstrate the pipeline only — never report them as results.")
    print(f"Loading {os.path.relpath(config.DATA_DIRS[mode], config.BASE_DIR)} ...")
    t0 = time.time()
    if mode == "mock":
        noise_aug = 0                      # the DEMO dataset is simulated; never mix the two ideas
    bank = augment.load_noise_bank(noise_dir) if (noise_dir and noise_aug) else None
    if noise_aug:
        print("Noise augmentation: " + (f"REAL noise from {noise_dir} ({len(bank)} recordings)" if bank else "SYNTHETIC noise (no --noise-dir)"))
    X, y, groups, bikes, files, clipnos, aug = load_dataset(mode, noise_aug, bank)
    if len(X) == 0:
        print("\nNo clips found.")
        if mode == "mock":
            print("Run:  python tools/generate_mock_dataset.py")
        else:
            print("Put raw recordings in raw_data/<class>/<motorcycle_slug>/ and run:")
            print("      python tools/prepare_dataset.py")
        return 1
    print(f"Feature extraction: {len(X)} clips in {time.time() - t0:.1f}s")
    print_balance(y, bikes, groups)

    present = [c for c in config.CLASSES if c in set(y)]
    if len(present) < 2:
        print(f"\nOnly one class has data ({present}). A classifier needs at least two classes;")
        print("a one-class model would answer that class for EVERY sound. No model saved.")
        print("Record real fault clips (knocking / misfire / valve_ticking), then re-run.")
        return 1
    counts = Counter(y)
    if min(counts.values()) < 5:
        print(f"\nEvery class needs at least 5 clips (have {dict(counts)}). No model saved.")
        return 1
    missing = [c for c in config.CLASSES if c not in present]
    if missing:
        print(f"\nNOTE: no data yet for {missing}. This model can only answer {present}.")

    plan = make_plan(y, groups, clipnos)
    train_idx, test_idx = plan["train"], plan["test"]
    split_method = plan["method"]
    Xtr, ytr, gtr = X[train_idx], y[train_idx], groups[train_idx]
    Xte, yte, bte = X[test_idx], y[test_idx], bikes[test_idx]
    print(f"\nSplit: {split_method}; train {len(train_idx)} clips, test {len(test_idx)} clips")

    # Noise-augmented copies: TRAINING rows only (never in a test set; grouped with their source).
    if aug is not None:
        in_train = np.isin(aug["src"], train_idx)
        Xa_tr = aug["Xa"][in_train]
        ya_tr = y[aug["src"][in_train]]
        pos = {int(g_): i for i, g_ in enumerate(train_idx)}
        src_pos = np.array([pos[int(s_)] for s_ in aug["src"][in_train]])
        Xfit = np.vstack([Xtr, Xa_tr])
        yfit = np.concatenate([ytr, ya_tr])
        n_tr = len(Xtr)
        inner = []
        for a_, b_ in plan["inner"]:
            sel = np.isin(src_pos, a_)
            inner.append((np.concatenate([a_, n_tr + np.where(sel)[0]]), b_))
        print(f"Noise augmentation: +{len(Xa_tr)} noisy copies of the training clips ({noise_aug} per clip, "
              f"SNR {min(augment.TRAIN_SNR_DB)}-{max(augment.TRAIN_SNR_DB)} dB). Test clips stay clean.")
    else:
        Xfit, yfit, inner = Xtr, ytr, plan["inner"]

    pipe = Pipeline([("scale", StandardScaler()),
                     ("rf", RandomForestClassifier(class_weight="balanced", random_state=42, n_jobs=-1))])
    grid = {"rf__n_estimators": [150, 300], "rf__max_depth": [None, 16], "rf__min_samples_leaf": [1, 3]}
    search = GridSearchCV(pipe, grid, cv=inner, scoring="f1_macro", n_jobs=1)
    print(f"Hyper-parameter tuning: 8 settings x {len(inner)}-fold CV ...")
    search.fit(Xfit, yfit)
    print(f"  best: {search.best_params_}  (CV macro-F1 {search.best_score_:.3f})")

    best = search.best_estimator_
    pred = best.predict(Xte)
    acc = accuracy_score(yte, pred)
    labels = [c for c in present if c in set(yte) | set(pred)]
    report = classification_report(yte, pred, labels=labels,
                                   target_names=[config.CLASS_LABELS[c] for c in labels],
                                   zero_division=0, output_dict=True)
    cm = confusion_matrix(yte, pred, labels=labels)
    per_bike = {}
    for m in config.MOTORCYCLE_MODELS:
        mask = bte == m
        if mask.any():
            per_bike[m] = {"test_clips": int(mask.sum()),
                           "accuracy": round(float(accuracy_score(yte[mask], pred[mask])), 4)}

    print(f"\nTEST accuracy (held-out): {acc:.2%}")
    print(classification_report(yte, pred, labels=labels,
                                target_names=[config.CLASS_LABELS[c] for c in labels], zero_division=0))
    print("Confusion matrix (rows = actual, cols = predicted):", [config.CLASS_LABELS[c] for c in labels])
    print(cm)
    for m, v in per_bike.items():
        print(f"  {m:<22} accuracy {v['accuracy']:.2%} on {v['test_clips']} test clips")

    noisy_acc = None
    if aug is not None:
        noisy_acc = round(float(accuracy_score(yte, best.predict(aug["Xn"][test_idx]))), 4)
        print(f"\nNoise robustness: test accuracy on the same held-out clips with {augment.TEST_SNR_DB} dB "
              f"background noise added: {noisy_acc:.2%}  (clean: {acc:.2%})")
    loro = leave_one_recording_out(best, X, y, groups, aug)
    if loro:
        print("\nLeave-one-recording-out (train on the other recordings, test on the unseen one):")
        for r in loro:
            extra = f", with noise {r['recall_noisy_10db']:.0%}" if "recall_noisy_10db" in r else ""
            print(f"  {config.CLASS_LABELS[r['class']]:<15} {r['recording']:<42} recall {r['recall']:.0%}{extra} ({r['clips']} clips)")
    else:
        print("\nLeave-one-recording-out: skipped (no class has 2+ recordings, or too many recordings to run quickly).")

    # Final model: tuned settings, refit on ALL data
    final = search.best_estimator_.set_params()
    if aug is not None:
        final.fit(np.vstack([X, aug["Xa"]]), np.concatenate([y, y[aug["src"]]]))
    else:
        final.fit(X, y)

    p = model_paths(mode)
    os.makedirs(p["dir"], exist_ok=True)
    joblib.dump(final, p["model"])
    title = f"MOTOSIRA {'DEMO (SIMULATED DATA)' if synthetic else 'REAL DATA'} — test acc {acc:.1%}\n({plan['short']})"
    save_confusion_png(cm, labels, title, p["confusion_png"])
    meta = {
        "mode": mode, "synthetic": synthetic, "trained_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "classes": [str(c) for c in final.classes_], "n_samples": int(len(X)),
        "n_recordings": int(len(set(groups))), "n_features": int(X.shape[1]),
        "test_accuracy": round(float(acc), 4), "cv_accuracy": round(float(search.best_score_), 4),
        "cv_metric": "macro F1", "split_method": split_method, "evaluation_note": plan["note"],
        "classes_missing": missing, "best_params": search.best_params_,
        "noise_augmentation": {"copies_per_clip": noise_aug, "snr_db": list(augment.TRAIN_SNR_DB),
                               "noise_types": ("REAL recorded noise from " + str(noise_dir)) if bank else "SYNTHETIC white/pink/brown/hum added to REAL clips (training only)",
                               "test_accuracy_with_10db_noise": noisy_acc} if aug is not None else None,
        "feature_config": {"sample_rate": config.SAMPLE_RATE, "duration_s": config.DURATION,
                           "n_mfcc": config.N_MFCC, "stats": "mean+std", "lowpass_hz": config.LOWPASS_CUTOFF_HZ},
        "versions": {"scikit-learn": sklearn.__version__, "librosa": librosa.__version__,
                     "numpy": np.__version__},
        "counts": {f"{c}|{m}": int(((y == c) & (bikes == m)).sum())
                   for c in config.CLASSES for m in config.MOTORCYCLE_MODELS},
    }
    with open(p["meta"], "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    with open(p["metrics"], "w", encoding="utf-8") as fh:
        json.dump({"test_accuracy": acc, "report": report, "confusion_matrix": cm.tolist(),
                   "labels": labels, "per_motorcycle": per_bike, "split": split_method,
                   "leave_one_recording_out": loro, "test_accuracy_with_10db_noise": noisy_acc, "test_files": [files[i] for i in test_idx]},
                  fh, indent=2)
    print(f"\nSaved: {os.path.relpath(p['dir'], config.BASE_DIR)}/ (model.joblib, meta.json, "
          f"metrics.json, confusion_matrix.png)")
    print("The dashboard picks up the new model automatically within a few seconds.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Train the MOTOSIRA Random Forest")
    ap.add_argument("--mode", choices=config.MODES, required=True,
                    help="real = your recordings; mock = simulated demo dataset")
    ap.add_argument("--noise-aug", type=int, default=0,
                    help="noisy copies of each REAL training clip (default 0 = off). Use together with "
                         "--noise-dir (real INMP441 noise). Synthetic noise alone was NOT shown to help on unseen noise.")
    ap.add_argument("--noise-dir", default=None, help="folder of REAL background-noise WAVs recorded with the INMP441")
    a = ap.parse_args()
    sys.exit(train(a.mode, a.noise_aug, a.noise_dir))
