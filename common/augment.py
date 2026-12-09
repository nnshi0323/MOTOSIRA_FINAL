"""
MOTOSIRA - background-noise augmentation of REAL clips (training only).

Why: the model was trained on clean recordings. Any real microphone (INMP441), speaker, room or
workshop adds background noise, and a model that never heard noise tends to answer "normal".
Each noisy copy is a REAL clip + synthetic background noise (white / pink / brown / hum) at a random
signal-to-noise ratio. No fault sound is invented. Copies are kept in the SAME group as their source
recording, so they never leak into a test set, and they are used for TRAINING only.
Disclose this in the paper: "N real clips, each with K noise-augmented copies".
"""
import numpy as np

import config

TRAIN_SNR_DB = (0, 5, 10, 15, 20, 25)     # noise level relative to the clip's RMS
TEST_SNR_DB = 10                          # fixed level used to report noise robustness


def _colored(rng, n, kind):
    w = rng.normal(0, 1, n)
    if kind == "white":
        return w
    f = np.fft.rfft(w)
    k = np.arange(len(f), dtype=np.float64)
    k[0] = 1
    f = f / np.sqrt(k) if kind == "pink" else f / k          # pink ~ 1/f power, brown ~ 1/f^2
    return np.fft.irfft(f, n)


def load_noise_bank(folder):
    """REAL background noise recorded with the INMP441 (e.g. 20 s with nothing playing / engine off).
    Put the WAV files in raw_data/_ambient/ and train with --noise-dir raw_data/_ambient."""
    import os
    from common import audio
    bank = [audio.load_wav(os.path.join(folder, f)) for f in sorted(os.listdir(folder)) if f.lower().endswith(".wav")]
    return [b for b in bank if len(b) >= config.SAMPLE_RATE]


def add_background_noise(x, snr_db, rng, bank=None):
    """x: mono float32 clip. Returns the clip plus background noise at snr_db: a slice of a REAL
    noise recording if a bank is given, otherwise synthetic noise."""
    n = len(x)
    if bank:
        src = bank[int(rng.integers(len(bank)))]
        start = int(rng.integers(0, max(1, len(src) - n))) if len(src) > n else 0
        nz = np.resize(src[start:start + n], n).astype(np.float64)
        nz = (nz - nz.mean()) / (np.std(nz) + 1e-12)
        sig = float(np.sqrt(np.mean(np.square(x)))) + 1e-9
        return (np.asarray(x, dtype=np.float32) + nz * sig / (10 ** (snr_db / 20))).astype(np.float32)
    kind = rng.choice(["white", "pink", "brown", "mix"])
    if kind == "mix":
        a, b = _colored(rng, n, "white"), _colored(rng, n, "pink")
        nz = 0.5 * a / np.std(a) + 0.5 * b / np.std(b)
    else:
        nz = _colored(rng, n, kind)
    nz = nz / (np.std(nz) + 1e-12)
    if rng.random() < 0.3:                                    # mains hum
        t = np.arange(n) / config.SAMPLE_RATE
        nz = nz + 0.6 * np.sin(2 * np.pi * 50 * t) + 0.3 * np.sin(2 * np.pi * 100 * t)
        nz = nz / (np.std(nz) + 1e-12)
    sig = float(np.sqrt(np.mean(np.square(x)))) + 1e-9
    return (np.asarray(x, dtype=np.float32) + nz * sig / (10 ** (snr_db / 20))).astype(np.float32)
