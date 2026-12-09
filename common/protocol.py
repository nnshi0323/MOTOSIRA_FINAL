"""
MOTOSIRA — MQTT message formats (one place, used by the Pi, mock device and dashboard).

motosira/audio   device -> PC   MFCC features of every 3 s window of one recording (+ signal metrics)
motosira/recording device -> PC the recorded sound itself (16-bit WAV, base64) so the mechanic can listen
motosira/result  PC -> device   classification result for that capture
motosira/ack     device -> PC   end-to-end latency measured on the device
motosira/command PC -> device   {"action": "start"|"stop", "target": "inmp441"|"mock", ...}
motosira/status  device -> PC   heartbeat every 3 s; "online": false is the MQTT last will
"""
import base64
import time
import uuid

PROTOCOL_VERSION = 4


def audio_message(device, source, bike, analysis, feature_ms, rpm=None, request_id=None,
                  simulated_condition=None):
    """analysis = audio.analyze_recording(...): one feature vector per 3 s window."""
    return {
        "v": PROTOCOL_VERSION,
        "capture_id": uuid.uuid4().hex,
        "request_id": request_id,
        "device": device,
        "source": source,                       # "inmp441" (real) or "mock" (simulated)
        "bike": bike,
        "windows": [[round(float(v), 5) for v in w] for w in analysis["windows"]],
        "duration_s": analysis["duration_s"],
        "signal_quality": analysis["signal_quality"],
        "quality_reason": analysis["quality_reason"],
        "snr_db": analysis["snr_db"],
        "peak_dbfs": analysis["peak_dbfs"],
        "envelope": analysis["envelope"],
        "rpm": rpm,
        "feature_ms": int(feature_ms),
        "captured_at": time.time(),
        "simulated_condition": simulated_condition,
    }


def recording_message(device, capture_id, wav_bytes):
    return {"v": PROTOCOL_VERSION, "capture_id": capture_id, "device": device, "format": "wav",
            "audio_b64": base64.b64encode(wav_bytes).decode("ascii")}


def status_message(device, source, online=True, mic="ok", busy=False, bike=None, extra=None):
    msg = {"v": PROTOCOL_VERSION, "device": device, "source": source, "online": online,
           "mic": mic, "busy": busy, "bike": bike, "ts": time.time()}
    if extra:
        msg.update(extra)
    return msg


def offline_will(device, source):
    return {"v": PROTOCOL_VERSION, "device": device, "source": source, "online": False, "ts": None}
