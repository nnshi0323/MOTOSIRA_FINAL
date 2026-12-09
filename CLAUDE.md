# MOTOSIRA — handoff for Claude Code

Capstone (Team 16, Holy Angel University, BS CpE). Raspberry Pi 4 + INMP441 (I2S mic) + Waveshare 3.5" LCD records engine
sound, extracts MFCC, and a Random Forest classifies it: Normal / Knocking / Misfire / Valve Ticking.
Primary bike: Honda TMX 125 Alpha (also Rusi Macho 125, Suzuki Smash Carb). Dashboard PC: Flask + Socket.IO + MQTT + SQLite.

## Rules from the team (do not break)
- No fabricated/fake data. Augmenting REAL recordings is OK. `synthesize_anomalies.py` was rejected: keep it out.
- NO fake mic. `FakeMic` / `--fake-mic` was removed on request; never re-add or suggest it. Test the Pi with the real INMP441 only.
- Real mic audio is judged ONLY by the REAL model. DEMO is simulated and must always be labelled.
- Never use the words "smart" or "intelligent" in the system name or text.
- Fault identification only: NO "Suggested Repair".
- Never commit `.env`, `venv/`, or `.wav` files.
- Be honest about what is and is not tested.

## Current state
- REAL model (`model/trained/real/`): Normal 73 clips/9 recordings, Misfire 96/1, Valve ticking 133/2. NO Knocking data, so it cannot recognise Knocking.
- Test accuracy 90.9% is OPTIMISTIC (misfire has one recording). Unseen-recording recall: normal ~94%, valve ticking 55-89%.
- Trained on PHONE-recorder audio, not the INMP441. Expect a gap; retrain with INMP441 clips (`pi_side/collect.py`).
- Dashboard has two server-enforced roles (`dashboard/auth.py`): mechanic (Diagnose/History/Help, no technical internals) and
  developer (System, Test capture, Model & dataset, Sessions). Accounts in `.env`: MOTOSIRA_MECHANIC_* / MOTOSIRA_DEVELOPER_*.
  Socket.IO events go to per-role rooms. Role tests were run with a fake device only.
- Recording: the mechanic presses START then STOP (4 s min, `MOTOSIRA_MAX_RECORD_S` default 120 s). `common/audio.py:analyze_recording` cuts 3 s windows (same rule as training); `ModelStore.classify_windows` averages probabilities (+ agreement). Mechanics see a High/Medium/Low reliability word, never a % (developer/CSV keep %).
- Playback: Pi sends the WAV on `motosira/recording` after the result; dashboard saves it to `dashboard/recordings/<capture_id>.wav` (git-ignored) and serves `/api/recording/<id>.wav` (mechanic: active mode only). DB upgrades in place (new columns).
- Pi commands are `start`/`stop` (`/api/record/start|stop`); the old `capture` action and `/api/capture` are gone. Protocol version 4.
- 2026-12-09 speaker test (TMX misfire/valve ticking played to the INMP441) -> system said Normal. Cause: noise fragility (see docs/TRAINING_GUIDE.md). Synthetic-noise augmentation (`--noise-aug`) did NOT generalise to unseen noise, so it is OFF by default; REAL INMP441 noise (`--noise-dir raw_data/_ambient`) is the plan. `tools/test_recording.py` = offline accuracy check on a WAV (not a mic substitute).
- NOT tested: real Pi + INMP441 end to end, MQTT broker path, LCD app. Pi SSH timed out earlier (network unresolved).

## Pipeline (one shared code path: `common/audio.py`)
48 kHz stereo S32_LE (left ch) -> >>8 -> resample 22,050 Hz -> DC removal -> 4th-order Butterworth LP 8 kHz -> 40 MFCC
mean+std = 80 features -> sklearn Pipeline (StandardScaler + RandomForest, class_weight=balanced) -> confidence -> severity (0..3).
Training clips: 3 s, skip first 0.5 s; dropped only if clipped, silent, or >=12 dB below the recording's median (engine off).
Live SNR is only an operator warning, NOT a training filter.

## Hardware / network
- Pi overlay `dtoverlay=googlevoicehat-soundcard` (card `sndrpigooglevoi`). Wiring: VDD->pin1 (3.3V), GND->pin6, SCK->pin12, WS->pin35, SD->pin38, L/R->GND (pin9).
- Laptop 192.168.100.8, Pi 192.168.100.40, user `motosira_thesis`. Use a phone hotspot at school.
- MQTT topics `motosira/audio|result|command|status|ack|recording`; Mosquitto (`mosquitto/motosira.conf`) via `start_broker.bat` as admin.
- Pinned versions: see `requirements-pc.txt` / `requirements-pi.txt` (+ lock files). paho-mqtt 2.x (Callback API v2).

## Commands
- Windows PowerShell: `setup_pc.bat`, `start_broker.bat` (admin), `start_dashboard.bat`, `train_real.bat`, `train_demo.bat`
- Data: `python tools/prepare_dataset.py [--redo]`, `python tools/dataset_status.py`, `python model/train.py --mode real|mock`
- Pi: `./setup_pi.sh`, `./run_pi.sh`, `python pi_side/mic_test.py`
- Checks: `python tools/check_connections.py`

## Next steps (in order)
1. Pi: `arecord -l` shows the INMP441 card; `mic_test.py` reacts to sound; fix wiring/overlay if not.
2. Fix Pi<->laptop network (ping/SSH), run broker + dashboard + `run_pi.sh`, do one REAL diagnosis.
3. Record INMP441 clips per class (incl. Knocking, more misfire sessions), `prepare_dataset.py --redo`, retrain, report honestly.
4. Change default passwords in `.env` before the defense.

The user (Kyle) works fast, in Taglish, and wants exact step-by-step commands tagged laptop vs Pi and PowerShell vs Admin PowerShell vs Browser.
