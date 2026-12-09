"""
MOTOSIRA — Dashboard PC server (Flask + Socket.IO + MQTT).

    python dashboard/app.py          then open http://localhost:5000

* receives MFCC features from the Pi (REAL) or the simulated device (DEMO) over MQTT
* classifies with the model that matches the audio source (real audio is NEVER
  judged by the DEMO model), stores the session, sends the result back
* the dashboard's START button asks the active device to capture
* PDF report per session, CSV export of all sessions
* two roles (auth.py): mechanic = simple diagnose/history/report pages, developer = system, model and raw data.
  Role checks are on the server, and Socket.IO events go to per-role rooms.
"""
import base64
import csv
import io
import json
import os
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402  (loads .env first)
from flask import Flask, Response, jsonify, redirect, render_template, request, send_file, session, url_for  # type: ignore  # noqa: E402
from flask_socketio import SocketIO, join_room  # type: ignore  # noqa: E402

import auth  # noqa: E402
import database as db  # noqa: E402
from common.classifier import ModelStore, model_paths, reliability_of, severity_of  # noqa: E402
from common.mqtt import Link  # noqa: E402
from reports import build_pdf  # noqa: E402

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY") or "motosira-dev-key"
socketio = SocketIO(app, async_mode="threading", cors_allowed_origins="*")

STATE_FILE = os.path.join(config.LOG_DIR, "dashboard_state.json")
TARGET_OF_MODE = {"real": "inmp441", "mock": "mock"}
store = ModelStore()
devices = {}                     # device id -> last status message (+ last_seen)
state = {"mode": config.DEFAULT_MODE if config.DEFAULT_MODE in config.MODES else "mock",
         "bike": config.PRIMARY_MODEL}


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            saved = json.load(fh)
        if saved.get("mode") in config.MODES:
            state["mode"] = saved["mode"]
        if saved.get("bike") in config.MOTORCYCLE_MODELS:
            state["bike"] = saved["bike"]
    except (OSError, ValueError):
        pass


def save_state():
    os.makedirs(config.LOG_DIR, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(state, fh)


# ─────────────────────────────── MQTT side ───────────────────────────────
def on_audio(msg):
    source = msg.get("source")
    mode = config.SOURCE_TO_MODE.get(source)
    wins = msg.get("windows")
    ok = (isinstance(wins, list) and 1 <= len(wins) <= 200
          and all(isinstance(w, list) and len(w) == config.N_FEATURES for w in wins))
    if mode is None or not ok:
        print(f"[dashboard] ignored malformed audio message from {msg.get('device')}")
        return
    t0 = time.time()
    out = store.classify_windows(mode, wins)
    pc_ms = int((time.time() - t0) * 1000)
    label = out["label"] if out else None
    conf = out["confidence"] if out else None
    probs = out["probabilities"] if out else {}
    agreement = out["agreement"] if out else None
    reliability = reliability_of(conf, agreement) if out else None
    sev = severity_of(label) if label else {"level": None, "text": ""}
    row = {
        "created_at": time.time(), "capture_id": msg.get("capture_id") or uuid.uuid4().hex,
        "device": msg.get("device"), "source": source, "mode": mode,
        "bike": msg.get("bike") if msg.get("bike") in config.MOTORCYCLE_MODELS else state["bike"],
        "classification": label, "confidence": conf, "severity": sev["level"], "probabilities": probs,
        "signal_quality": msg.get("signal_quality"), "quality_reason": msg.get("quality_reason"),
        "snr_db": msg.get("snr_db"), "peak_dbfs": msg.get("peak_dbfs"), "rpm": msg.get("rpm"),
        "feature_ms": msg.get("feature_ms"), "pc_ms": pc_ms, "e2e_ms": None,
        "model_trained": int(out is not None), "simulated_condition": msg.get("simulated_condition"),
        "envelope": msg.get("envelope") or [], "duration_s": msg.get("duration_s"),
        "windows_total": len(wins), "agreement": agreement, "breakdown": out["breakdown"] if out else {},
        "reliability": reliability, "has_recording": 0,
    }
    row_id = db.insert(row)
    low = bool(conf is not None and conf < config.CONFIDENCE_WARN)
    result = {"id": row_id, "capture_id": row["capture_id"], "device": row["device"], "mode": mode,
              "classification": label, "confidence": conf, "severity": sev["level"],
              "severity_text": sev["text"], "probabilities": probs, "pc_ms": pc_ms,
              "model_trained": out is not None, "low_confidence": low, "reliability": reliability,
              "breakdown": row["breakdown"], "windows_total": len(wins),
              "note": "" if out else f"{config.MODE_LABELS[mode]} model not trained yet"}
    link.publish(config.TOPIC_RESULT, result)
    full = db.get(row_id) if row_id else dict(row, id=None, time=time.strftime("%Y-%m-%d %H:%M:%S"))
    socketio.emit("result", dict(full, severity_text=sev["text"], low_confidence=low), to="developer")
    socketio.emit("result", dict(mech_row(full), severity_text=sev["text"], low_confidence=low), to="mechanic")
    print(f"[dashboard] #{row_id} {row['device']} ({config.MODE_LABELS[mode]}) {row['bike']}: "
          f"{(label or 'NOT CLASSIFIED').upper()} {'' if conf is None else f'{conf:.0%}'} "
          f"{len(wins)} windows, signal={row['signal_quality']} pc={pc_ms}ms")


def recording_path(capture_id):
    safe = "".join(ch for ch in str(capture_id) if ch.isalnum() or ch in "-_")
    return os.path.join(config.RECORDINGS_DIR, f"{safe}.wav") if safe else None


def prune_recordings():
    """Keep the recordings folder under RECORDINGS_MAX_MB by deleting the oldest files."""
    try:
        files = sorted((os.path.join(config.RECORDINGS_DIR, f) for f in os.listdir(config.RECORDINGS_DIR)
                        if f.endswith(".wav")), key=os.path.getmtime)
    except OSError:
        return
    total = sum(os.path.getsize(f) for f in files)
    limit = config.RECORDINGS_MAX_MB * 1024 * 1024
    while files and total > limit:
        victim = files.pop(0)
        total -= os.path.getsize(victim)
        cid = os.path.splitext(os.path.basename(victim))[0]
        os.remove(victim)
        row = db.find_by_capture(cid)
        if row:
            db.clear_recording(row["id"])


def on_recording(msg):
    """The recorded sound arrives just after the result. Save it so the mechanic can listen."""
    path = recording_path(msg.get("capture_id"))
    try:
        data = base64.b64decode(msg.get("audio_b64") or "", validate=True)
    except (ValueError, TypeError):
        data = b""
    if not path or data[:4] != b"RIFF" or len(data) > 40 * 1024 * 1024:
        print(f"[dashboard] ignored bad recording from {msg.get('device')}")
        return
    os.makedirs(config.RECORDINGS_DIR, exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    row_id = db.set_recording(msg["capture_id"])
    prune_recordings()
    if row_id:
        socketio.emit("recording", {"id": row_id}, to="developer")
        socketio.emit("recording", {"id": row_id}, to="mechanic")
    print(f"[dashboard] recording saved for #{row_id} ({len(data) / 1024:.0f} KB)")


def on_ack(msg):
    if msg.get("id") and msg.get("e2e_ms") is not None:
        db.set_e2e(msg["id"], msg["e2e_ms"])
        socketio.emit("ack", {"id": msg["id"], "e2e_ms": msg["e2e_ms"]}, to="developer")


def on_status(msg):
    dev = msg.get("device")
    if not dev:
        return
    was = bool(devices.get(dev, {}).get("recording"))
    devices[dev] = dict(msg, last_seen=time.time() if msg.get("online", True) else 0)
    socketio.emit("devices", device_list(), to="developer")
    if bool(msg.get("recording")) != was:
        socketio.emit("state", mechanic_state(), to="mechanic")
    if msg.get("event") == "error":     # the device could not record / analyse: tell the people waiting
        socketio.emit("device_error", {"msg": str(msg.get("msg") or "The device reported an error.")}, to="mechanic")
        socketio.emit("device_error", {"msg": str(msg.get("msg") or "The device reported an error.")}, to="developer")


def device_list():
    now = time.time()
    out = []
    for dev, s in sorted(devices.items()):
        online = bool(s.get("online", True)) and now - s.get("last_seen", 0) < 10
        out.append({"device": dev, "source": s.get("source"), "online": online, "mic": s.get("mic"),
                    "busy": s.get("busy"), "recording": bool(s.get("recording")), "edge_model": s.get("edge_model"), "rpm_sensor": s.get("rpm_sensor")})
    return out


def on_link_state(up):
    socketio.emit("broker", {"connected": up}, to="developer")


link = Link("dashboard", subscriptions={config.TOPIC_AUDIO: on_audio, config.TOPIC_ACK: on_ack,
                                        config.TOPIC_STATUS: on_status, config.TOPIC_RECORDING: on_recording},
            on_state=on_link_state)


def housekeeping():
    """Pick up newly trained models; refresh device online/offline status for each role."""
    last_mech = None
    while True:
        before = {m: store.available(m) for m in config.MODES}
        store.reload_if_changed()
        if before != {m: store.available(m) for m in config.MODES}:
            push_state()
        socketio.emit("devices", device_list(), to="developer")
        ms = mechanic_state()
        if ms != last_mech:                     # only when something a mechanic sees has changed
            last_mech = ms
            socketio.emit("state", ms, to="mechanic")
        time.sleep(3)


def push_state():
    socketio.emit("state", public_state(), to="developer")
    socketio.emit("state", mechanic_state(), to="mechanic")


def public_state():
    """DEVELOPER view: everything technical."""
    return {"role": "developer", "mode": state["mode"], "bike": state["bike"], "modes": config.MODE_LABELS,
            "bikes": config.MOTORCYCLE_MODELS, "classes": config.CLASS_LABELS,
            "severity": config.SEVERITY, "models": {m: store.info(m) for m in config.MODES},
            "broker": {"connected": link.connected, "host": config.MQTT_BROKER, "port": config.MQTT_PORT},
            "devices": device_list(), "latency_target_ms": config.LATENCY_TARGET_MS,
            "confidence_warn": config.CONFIDENCE_WARN, "duration_s": config.DURATION,
            "min_record_s": config.MIN_RECORD_S, "max_record_s": config.MAX_RECORD_S}


def mechanic_state():
    """MECHANIC view: only what is needed to run a diagnosis. No broker, latency, SNR, model metrics."""
    mode = state["mode"]
    info = store.info(mode)
    target = TARGET_OF_MODE[mode]
    devs = [d for d in device_list() if d["source"] == target and d["online"]]
    if not link.connected:
        issue = "The system is not connected. Ask the developer to start it."
    elif not devs:
        issue = "The recording device is not connected. Check it is switched on."
    elif devs[0].get("mic") not in ("ok", None):
        issue = "The microphone is not working. Check the microphone wiring."
    elif not info["trained"]:
        issue = "The diagnosis model is not ready yet. Ask the developer."
    else:
        issue = ""
    return {"role": "mechanic", "mode": mode, "demo": mode == "mock", "bike": state["bike"],
            "recording": bool(devs and devs[0].get("recording")), "min_record_s": config.MIN_RECORD_S,
            "max_record_s": config.MAX_RECORD_S,
            "bikes": config.MOTORCYCLE_MODELS, "classes": config.CLASS_LABELS, "severity": config.SEVERITY,
            "ready": not issue, "issue": issue,
            "cannot_detect": [c for c in info.get("classes_missing", [])] if info["trained"] else [],
            "confidence_warn": config.CONFIDENCE_WARN}


def state_for(role):
    return public_state() if role == "developer" else mechanic_state()


MECH_FIELDS = ("id", "time", "bike", "mode", "classification", "severity", "signal_quality",
               "quality_reason", "model_trained", "duration_s", "has_recording")


def mech_row(r):
    """A diagnosis as a mechanic may see it (no SNR/peak/latency/probabilities/device internals)."""
    out = {k: r.get(k) for k in MECH_FIELDS}
    out["demo"] = r.get("mode") == "mock"
    out["reliability"] = r.get("reliability") or reliability_of(r.get("confidence"), None)   # a word, not a %
    out["low_confidence"] = bool(r.get("confidence") is not None and r.get("confidence") < config.CONFIDENCE_WARN)
    return out


def view_of(rec, role):
    return rec if role == "developer" else mech_row(rec)


# ─────────────────────────────── web side ───────────────────────────────
DEV = auth.role_required("developer")
ANY = auth.role_required()


@socketio.on("connect")
def ws_connect():
    role = auth.current_role()
    if not role:
        return False                              # not logged in: refuse the socket
    join_room(role)


@app.route("/favicon.ico")
def favicon():
    return "", 204


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        user = request.form.get("username", "").strip()
        role = auth.check(user, request.form.get("password", ""))
        if role:
            session.clear()
            session["user"], session["role"] = user, role
            return redirect(url_for("index"))
        error = "Invalid username or password."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@ANY
def index():
    role = auth.current_role()
    return render_template("developer.html" if role == "developer" else "mechanic.html", user=session.get("user"))


@app.route("/api/state")
@ANY
def api_state():
    return jsonify(state_for(auth.current_role()))


@app.route("/api/mode", methods=["POST"])
@DEV
def api_mode():
    mode = (request.get_json(silent=True) or {}).get("mode")
    if mode not in config.MODES:
        return jsonify({"error": "unknown mode"}), 400
    state["mode"] = mode
    save_state()
    push_state()
    return jsonify(public_state())


@app.route("/api/bike", methods=["POST"])
@ANY
def api_bike():
    bike = (request.get_json(silent=True) or {}).get("bike")
    if bike not in config.MOTORCYCLE_MODELS:
        return jsonify({"error": "unknown motorcycle"}), 400
    state["bike"] = bike
    save_state()
    push_state()
    return jsonify({"bike": bike})


def _active_device(role):
    """Returns (device_or_None, error_response_or_None) for the device of the active mode."""
    target = TARGET_OF_MODE[state["mode"]]
    online = [d for d in device_list() if d["source"] == target and d["online"]]
    if not link.connected:
        err = ("MQTT broker not connected — start start_broker.bat" if role == "developer"
               else "The system is not connected. Ask the developer to start it.")
        return None, (jsonify({"ok": False, "error": err}), 503)
    if not online:
        if role == "developer":
            who = "Raspberry Pi (run ./run_pi.sh on the Pi)" if target == "inmp441" else \
                "simulated device (run start_mock_pi.bat)"
            err = f"No {who} online."
        else:
            err = "The recording device is not connected. Check it is switched on."
        return None, (jsonify({"ok": False, "error": err}), 409)
    return online[0], None


@app.route("/api/record/start", methods=["POST"])
@ANY
def api_record_start():
    """START: the device records until the mechanic presses STOP (or MAX_RECORD_S)."""
    role = auth.current_role()
    data = request.get_json(silent=True) or {}
    dev, err = _active_device(role)
    if err:
        return err
    if dev.get("recording") or dev.get("busy"):
        return jsonify({"ok": False, "error": "A recording is already in progress."}), 409
    # Only the developer may choose what the DEMO device simulates.
    simulate = data.get("simulate") if (role == "developer" and data.get("simulate") in ["random"] + config.CLASSES) \
        else "random"
    cmd = {"action": "start", "target": TARGET_OF_MODE[state["mode"]], "bike": state["bike"],
           "simulate": simulate, "request_id": uuid.uuid4().hex}
    link.publish(config.TOPIC_COMMAND, cmd)
    return jsonify({"ok": True, "request_id": cmd["request_id"], "min_s": config.MIN_RECORD_S,
                    "max_s": config.MAX_RECORD_S})


@app.route("/api/record/stop", methods=["POST"])
@ANY
def api_record_stop():
    role = auth.current_role()
    dev, err = _active_device(role)
    if err:
        return err
    link.publish(config.TOPIC_COMMAND, {"action": "stop", "target": TARGET_OF_MODE[state["mode"]]})
    return jsonify({"ok": True})


@app.route("/api/recording/<int:row_id>.wav")
@ANY
def api_recording(row_id):
    """The sound the mechanic recorded. Mechanics: active mode only; developer: all."""
    role = auth.current_role()
    rec = db.get(row_id)
    if not rec or (role != "developer" and rec["mode"] != state["mode"]):
        return jsonify({"error": "not found"}), 404
    path = recording_path(rec["capture_id"])
    if not rec.get("has_recording") or not path or not os.path.exists(path):
        return jsonify({"error": "No recording is stored for this diagnosis."}), 404
    return send_file(path, mimetype="audio/wav", conditional=True, max_age=0,
                     download_name=f"motosira_recording_{row_id}.wav",
                     as_attachment=request.args.get("download") == "1")


def _mode_filter(role):
    """Mechanics only ever see the active mode's sessions; developers can ask for either."""
    if role != "developer":
        return state["mode"]
    mode = request.args.get("mode")
    return mode if mode in config.MODES else None


@app.route("/api/history")
@ANY
def api_history():
    role = auth.current_role()
    rows = db.recent(min(int(request.args.get("limit", 50)), 500), _mode_filter(role))
    return jsonify([view_of(r, role) for r in rows])


@app.route("/api/stats")
@ANY
def api_stats():
    role = auth.current_role()
    if role == "developer":
        return jsonify({m: db.stats(m) for m in config.MODES})
    st = db.stats(state["mode"])
    return jsonify({state["mode"]: {"total": st["total"], "by_class": st["by_class"]}})


@app.route("/api/diagnosis/<int:row_id>")
@ANY
def api_diagnosis(row_id):
    role = auth.current_role()
    rec = db.get(row_id)
    if not rec or (role != "developer" and rec["mode"] != state["mode"]):
        return jsonify({"error": "not found"}), 404
    return jsonify(view_of(rec, role))


@app.route("/api/report/<int:row_id>.pdf")
@ANY
def api_report(row_id):
    role = auth.current_role()
    rec = db.get(row_id)
    if not rec or (role != "developer" and rec["mode"] != state["mode"]):
        return jsonify({"error": "not found"}), 404
    pdf = build_pdf(rec, store.info(rec["mode"]), technical=(role == "developer"))
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": f"attachment; filename=motosira_report_{row_id}.pdf"})


@app.route("/api/export.csv")
@ANY
def api_export():
    role = auth.current_role()
    mode = _mode_filter(role)
    buf = io.StringIO()
    w = csv.writer(buf)
    if role == "developer":
        cols = ["id", "time", "mode", "source", "device", "bike", "classification", "confidence", "severity",
                "signal_quality", "quality_reason", "snr_db", "peak_dbfs", "rpm", "feature_ms", "pc_ms", "e2e_ms",
                "duration_s", "windows_total", "agreement", "reliability", "simulated_condition"]
    else:
        cols = ["id", "time", "bike", "classification", "reliability", "severity", "signal_quality", "duration_s"]
    w.writerow(cols)
    for r in db.all_rows(mode):
        if role != "developer":
            r = mech_row(r)
        w.writerow([r.get(c) if r.get(c) is not None else "" for c in cols])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=motosira_sessions.csv"})


@app.route("/api/model/<mode>/confusion.png")
@DEV
def api_confusion(mode):
    path = model_paths(mode)["confusion_png"] if mode in config.MODES else ""
    if not path or not os.path.exists(path):
        return jsonify({"error": "no confusion matrix — train this model first"}), 404
    return send_file(path, mimetype="image/png")


@app.route("/api/model/<mode>/metrics")
@DEV
def api_metrics(mode):
    path = model_paths(mode)["metrics"] if mode in config.MODES else ""
    if not path or not os.path.exists(path):
        return jsonify({"error": "not trained"}), 404
    with open(path, encoding="utf-8") as fh:
        m = json.load(fh)
    m.pop("test_files", None)
    return jsonify(m)


def main():
    db.init_db()
    load_state()
    link.start()
    threading.Thread(target=housekeeping, daemon=True).start()
    print("=== MOTOSIRA Dashboard ===")
    for m in config.MODES:
        i = store.info(m)
        print(f"  {config.MODE_LABELS[m]:<18} model: " + (f"trained {i['trained_at']} ({', '.join(i['classes'])})"
                                                          if i["trained"] else "NOT TRAINED"))
    print(f"  Active mode: {config.MODE_LABELS[state['mode']]}   Broker: {config.MQTT_BROKER}:{config.MQTT_PORT}")
    print(f"  Open http://localhost:{config.DASHBOARD_PORT}")
    for role, (user, _h) in auth.ACCOUNTS.items():
        print(f"  {role:<9} login: {user}   (password in .env)")
    socketio.run(app, host="0.0.0.0", port=config.DASHBOARD_PORT, debug=False, use_reloader=False,
                 allow_unsafe_werkzeug=True)


if __name__ == "__main__":
    main()
