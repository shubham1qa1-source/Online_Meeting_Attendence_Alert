"""
Meet Keyword Alert (Windows)
Listens to whatever your PC is playing (Google Meet audio), transcribes it
offline with Whisper, and plays a VERY LOUD ringtone when a keyword like
"attendance" is spoken.

Install:  pip install faster-whisper pyaudiowpatch numpy pycaw
          (pycaw is optional - it lets the alarm force system volume to 100%)
Run:      python meet_alert.py
"""
import os
import tempfile
import threading
import time
import tkinter as tk
import wave
from tkinter import scrolledtext

import numpy as np
import pyaudiowpatch as pyaudio
import winsound
from faster_whisper import WhisperModel

MODEL_SIZE = "base"      # "tiny" = faster, "small" = more accurate
WINDOW_SEC = 8           # audio length sent to the model each time
STEP_SEC = 4             # how often we transcribe (overlap catches split words)
COOLDOWN_SEC = 12        # don't re-trigger for the same mention

ALARM_SEC = 15           # how long the ringtone rings (or until you press Silence)
FORCE_MAX_VOLUME = True  # set Windows volume to 100% + unmute while ringing (needs pycaw)
RESTORE_VOLUME = True    # put the old volume back when the alarm ends
CUSTOM_RINGTONE = ""     # optional: path to your own .wav file, e.g. r"C:\Users\you\ring.wav"

DEFAULT_KEYWORDS = (
    "attendance, attendence, attendense, mark attendance, "
    "roll number, roll no, role number, role no, roll call, "
    "present sir, present madam, present mam, present ma'am, "
    "72, seventy two, seventy-two, roll 72, "
    "shubham, shubam, shubhum, subham, "
    "hazri, haazri"
)


# ---------- ringtone generation ----------
def build_ringtone(path):
    """Create a loud classic phone-style trill ringtone (2 rings + pause) as a WAV file."""
    sr = 44100

    def tone(freq, dur):
        t = np.arange(int(sr * dur)) / sr
        # fundamental + harmonics = harsh, piercing, attention-grabbing
        w = (np.sin(2 * np.pi * freq * t)
             + 0.5 * np.sin(2 * np.pi * 2 * freq * t)
             + 0.33 * np.sin(2 * np.pi * 3 * freq * t)
             + 0.2 * np.sin(2 * np.pi * 5 * freq * t))
        w /= np.abs(w).max()
        fade = int(sr * 0.004)  # tiny fade to avoid clicks
        w[:fade] *= np.linspace(0, 1, fade)
        w[-fade:] *= np.linspace(1, 0, fade)
        return w

    def trill(total_dur, f1=1568, f2=2093, step=0.06):
        parts, elapsed, flip = [], 0.0, False
        while elapsed < total_dur:
            parts.append(tone(f2 if flip else f1, step))
            flip = not flip
            elapsed += step
        return np.concatenate(parts)

    def silence(dur):
        return np.zeros(int(sr * dur))

    ring = np.concatenate([trill(0.7), silence(0.12), trill(0.7), silence(0.7)])
    # soft-clip drive -> much louder perceived volume without ugly digital clipping
    ring = np.tanh(3.0 * ring) / np.tanh(3.0)
    pcm = (ring * 32767 * 0.98).astype(np.int16)

    with wave.open(path, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sr)
        f.writeframes(pcm.tobytes())


RINGTONE_PATH = os.path.join(tempfile.gettempdir(), "meet_alert_ringtone.wav")


# ---------- system volume (optional, via pycaw) ----------
def get_volume_interface():
    from pycaw.pycaw import AudioUtilities
    dev = AudioUtilities.GetSpeakers()
    if hasattr(dev, "EndpointVolume"):  # newer pycaw
        return dev.EndpointVolume
    from ctypes import POINTER, cast
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import IAudioEndpointVolume
    iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(iface, POINTER(IAudioEndpointVolume))


class App:
    def __init__(self, root):
        self.root = root
        root.title("Meet Keyword Alert")
        root.geometry("520x480")

        tk.Label(root, text="Keywords (comma separated). Add your own roll number / name too:").pack(
            anchor="w", padx=10, pady=(10, 0))
        self.kw_var = tk.StringVar(value=DEFAULT_KEYWORDS)
        tk.Entry(root, textvariable=self.kw_var).pack(fill="x", padx=10, pady=4)

        row = tk.Frame(root)
        row.pack(fill="x", padx=10, pady=6)
        self.start_btn = tk.Button(row, text="Start listening", command=self.start, width=16)
        self.start_btn.pack(side="left")
        self.stop_btn = tk.Button(row, text="Stop listening", command=self.stop, width=16, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        self.silence_btn = tk.Button(row, text="Silence alarm", command=self.silence, bg="#ffcccc")
        self.silence_btn.pack(side="right")
        tk.Button(row, text="Test alarm", command=self.alarm).pack(side="right", padx=6)

        self.status = tk.Label(root, text="Idle", fg="gray")
        self.status.pack(anchor="w", padx=10)

        self.log = scrolledtext.ScrolledText(root, state="disabled", wrap="word")
        self.log.pack(fill="both", expand=True, padx=10, pady=10)
        self.log.tag_config("hit", foreground="red", font=("Segoe UI", 10, "bold"))

        self.running = False
        self.alarm_on = False
        self.buf = np.zeros(0, dtype=np.float32)
        self.buf_lock = threading.Lock()
        self.model = None
        self.last_alarm = 0

        # prepare ringtone file once
        self.ringtone = CUSTOM_RINGTONE if CUSTOM_RINGTONE and os.path.exists(CUSTOM_RINGTONE) else RINGTONE_PATH
        if self.ringtone == RINGTONE_PATH:
            try:
                build_ringtone(RINGTONE_PATH)
            except Exception as e:
                self.write(f"Could not build ringtone: {e}", "hit")

    # ---------- UI helpers ----------
    def write(self, text, tag=None):
        def _do():
            self.log.config(state="normal")
            self.log.insert("end", text + "\n", tag)
            self.log.see("end")
            self.log.config(state="disabled")
        self.root.after(0, _do)

    def set_status(self, text, color="gray"):
        self.root.after(0, lambda: self.status.config(text=text, fg=color))

    # ---------- control ----------
    def start(self):
        if self.running or (getattr(self, "thread", None) and self.thread.is_alive()):
            self.write("Still shutting down the previous session, wait 5 seconds and try again.")
            return
        self.running = True
        self.start_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        self.silence()
        self.start_btn.config(state="normal")
        self.stop_btn.config(state="disabled")
        self.set_status("Stopped")

    def silence(self):
        self.alarm_on = False
        try:
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass

    # ---------- alarm ----------
    def alarm(self):
        if self.alarm_on:
            return
        self.alarm_on = True

        def _ring():
            vol, old_vol, old_mute = None, None, None
            com_ready = False
            if FORCE_MAX_VOLUME:
                try:
                    import comtypes
                    comtypes.CoInitialize()
                    com_ready = True
                    vol = get_volume_interface()
                    old_vol = vol.GetMasterVolumeLevelScalar()
                    old_mute = vol.GetMute()
                    vol.SetMute(0, None)
                    vol.SetMasterVolumeLevelScalar(1.0, None)
                except Exception:
                    vol = None  # pycaw missing/failed -> just play at current volume

            try:
                winsound.PlaySound(self.ringtone,
                                   winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP)
                end = time.time() + ALARM_SEC
                while self.alarm_on and time.time() < end:
                    time.sleep(0.1)
            finally:
                try:
                    winsound.PlaySound(None, winsound.SND_PURGE)
                except Exception:
                    pass
                self.alarm_on = False
                if vol is not None and RESTORE_VOLUME:
                    try:
                        vol.SetMasterVolumeLevelScalar(old_vol, None)
                        vol.SetMute(old_mute, None)
                    except Exception:
                        pass
                if com_ready:
                    try:
                        import comtypes
                        comtypes.CoUninitialize()
                    except Exception:
                        pass

        threading.Thread(target=_ring, daemon=True).start()

    # ---------- main loop ----------
    def run(self):
        try:
            if self.model is None:
                self.set_status("Loading speech model (first time downloads ~150 MB)...", "orange")
                self.model = WhisperModel(MODEL_SIZE, device="cpu", compute_type="int8")

            pa = pyaudio.PyAudio()
            wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_out = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])

            # try the default speakers' loopback first, then every other loopback device
            candidates = []
            for lb in pa.get_loopback_device_info_generator():
                if default_out["name"] in lb["name"]:
                    candidates.insert(0, lb)
                else:
                    candidates.append(lb)
            if not candidates:
                raise RuntimeError("No loopback audio device found.")

            cfg = {"rate": 48000, "channels": 2}

            def callback(in_data, frame_count, time_info, status):
                data = np.frombuffer(in_data, dtype=np.int16).astype(np.float32) / 32768.0
                if cfg["channels"] > 1:
                    data = data.reshape(-1, cfg["channels"]).mean(axis=1)
                n_out = int(len(data) * 16000 / cfg["rate"])
                if n_out > 0:
                    data = np.interp(np.linspace(0, len(data) - 1, n_out),
                                     np.arange(len(data)), data).astype(np.float32)
                    with self.buf_lock:
                        self.buf = np.concatenate([self.buf, data])[-16000 * WINDOW_SEC:]
                return (in_data, pyaudio.paContinue)

            stream, dev, last_err = None, None, None
            for cand in candidates:
                for ch in dict.fromkeys([int(cand["maxInputChannels"]), 2, 1]):
                    for rt in dict.fromkeys([int(cand["defaultSampleRate"]), 48000, 44100]):
                        cfg["rate"], cfg["channels"] = rt, ch
                        try:
                            stream = pa.open(format=pyaudio.paInt16, channels=ch, rate=rt,
                                             frames_per_buffer=1024, input=True,
                                             input_device_index=cand["index"],
                                             stream_callback=callback)
                            dev = cand
                            break
                        except Exception as e:
                            last_err = e
                    if stream:
                        break
                if stream:
                    break
            if stream is None:
                pa.terminate()
                raise RuntimeError(f"Could not open any loopback device. Last error: {last_err}")

            self.set_status(f"Listening to: {dev['name']}", "green")
            self.write("Listening... play the Meet audio through your normal speakers/headphones.")

            while self.running:
                time.sleep(STEP_SEC)

                # while the ringtone plays, ignore audio (it would be captured by loopback too)
                if self.alarm_on:
                    with self.buf_lock:
                        self.buf = np.zeros(0, dtype=np.float32)
                    continue

                with self.buf_lock:
                    audio = self.buf.copy()
                if len(audio) < 16000 * 2 or np.abs(audio).max() < 0.01:
                    continue  # silence
                segments, _ = self.model.transcribe(audio, language="en", vad_filter=True,
                                                    beam_size=1, condition_on_previous_text=False)
                text = " ".join(s.text for s in segments).strip()
                if not text:
                    continue
                low = text.lower()
                keywords = [k.strip().lower() for k in self.kw_var.get().split(",") if k.strip()]
                hits = [k for k in keywords if k in low]
                if hits and time.time() - self.last_alarm > COOLDOWN_SEC:
                    self.last_alarm = time.time()
                    self.write(f"[ALERT: {', '.join(hits)}] {text}", "hit")
                    self.alarm()
                else:
                    self.write(text)

            stream.stop_stream()
            stream.close()
            pa.terminate()
        except Exception as e:
            self.write(f"Error: {e}", "hit")
            self.set_status("Error", "red")
            self.running = False
            self.root.after(0, lambda: (self.start_btn.config(state="normal"),
                                        self.stop_btn.config(state="disabled")))


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
