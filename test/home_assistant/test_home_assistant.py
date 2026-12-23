"""The ``vad2mqtt`` program, an MQTT broker and Home Assistant. The microphone is a WAV file."""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
import uuid
import wave
from pathlib import Path

import numpy as np
import pytest

if not os.environ.get("TESTBED_HA"):
    pytest.skip("set TESTBED_HA to run the tests against a Home Assistant testbed", allow_module_level=True)

HA = os.environ["TESTBED_HA"]
CONTROL = os.environ.get("TESTBED_CONTROL", "http://127.0.0.1:8099")
MQTT_PORT = os.environ.get("TESTBED_MQTT_PORT", "1883")
SPEECH = Path(__file__).with_name("speech.wav")

# the program, with a sound card that plays a WAV file again and again
PROGRAM = """
import sys, threading, time, types, wave
import numpy as np

class InputStream:
    def __init__(self, samplerate, blocksize, callback, **_):
        self.rate, self.size, self.callback = samplerate, blocksize, callback
        self.closed = threading.Event()

    def play(self):
        position = 0
        while not self.closed.wait(self.size / self.rate):
            with wave.open(sys.argv[1]) as wav:
                sound = np.frombuffer(wav.readframes(wav.getnframes()), np.int16)
            block = np.take(sound, range(position, position + self.size), mode="wrap")
            position += self.size
            try:
                self.callback((block / 32768).astype(np.float32)[:, None], self.size, None, None)
            except StopIteration:
                return

    def __enter__(self):
        threading.Thread(target=self.play, daemon=True).start()

    def __exit__(self, *_):
        self.closed.set()

sys.modules["sounddevice"] = types.SimpleNamespace(
    InputStream=InputStream, PortAudioError=OSError, CallbackStop=StopIteration, query_devices=list)
from vad2mqtt.__main__ import main
main()
"""


def http(url, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10) as reply:
        return json.loads(reply.read())


def eventually(read, check, seconds=30):
    end = time.monotonic() + seconds
    while not check(value := read()) and time.monotonic() < end:
        time.sleep(0.2)
    assert check(value), value


class Microphone:
    """What the program hears. A constant level has a known loudness in dBFS."""

    def __init__(self, path):
        self.path = path

    def play(self, samples):
        new = self.path.with_suffix(".new")
        with wave.open(str(new), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(16000)
            wav.writeframes(samples.astype(np.int16).tobytes())
        new.replace(self.path)

    def speech(self):
        with wave.open(str(SPEECH)) as wav:
            self.play(np.frombuffer(wav.readframes(wav.getnframes()), np.int16))

    def level(self, amplitude):
        self.play(np.full(16000, amplitude * 32768))


class Bridge:
    def __init__(self, path):
        self.name = f"e2e{uuid.uuid4().hex[:8]}"
        self.token = http(CONTROL + "/token")["token"]
        self.microphone = Microphone(path / "microphone.wav")
        self.log = path / "program.log"
        self.process = None

    def start(self):
        env = os.environ | {
            "MQTT_HOST": "127.0.0.1", "MQTT_PORT": MQTT_PORT, "MQTT_CLIENT_ID": self.name,
            "MQTT_TOPIC_PREFIX": self.name, "DEVICE_NAME": self.name, "DEVICE_ID": self.name,
            "PUBLISH_INTERVAL": "1", "NOISE_LEVEL_INTERVAL": "1"}
        with open(self.log, "w") as log:
            self.process = subprocess.Popen([sys.executable, "-c", PROGRAM, str(self.microphone.path)],
                                            env=env, stdout=log, stderr=log)

    def stop(self):
        self.process.send_signal(signal.SIGTERM)
        try:
            self.process.wait(20)
        finally:
            self.process.kill()

    def entity(self, label):
        # Home Assistant can put the device name in front of an entity name that starts with it
        names = (f"{self.name} {label}", f"{self.name} {self.name} {label}")
        found = [s for s in http(f"{HA}/api/states", self.token) if s["attributes"].get("friendly_name") in names]
        return found[0] if found else {"entity_id": "", "state": None, "attributes": {}}

    def state(self, label):
        return self.entity(label)["state"]

    def device(self, label, attribute):
        template = f"{{{{ device_attr('{self.entity(label)['entity_id']}', '{attribute}') }}}}"
        request = urllib.request.Request(f"{HA}/api/template", json.dumps({"template": template}).encode(),
                                         {"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(request, timeout=10) as reply:
            return reply.read().decode()


@pytest.fixture
def bridge(tmp_path):
    bridge = Bridge(tmp_path)
    yield bridge
    if bridge.process:
        bridge.stop()


@pytest.mark.parametrize("label, unit, device_class", [
    ("VAD Probability", "%", None),
    ("VAD Model", None, None),
    ("Noise Level", "dB", "sound_pressure"),
    ("Speech Detected", None, "sound"),
])
def test_the_entities(bridge, label, unit, device_class):
    bridge.microphone.level(0.1)
    bridge.start()
    eventually(lambda: bridge.state(label), lambda state: state not in (None, "unknown"))
    attributes = bridge.entity(label)["attributes"]
    assert attributes.get("unit_of_measurement") == unit
    assert attributes.get("device_class") == device_class
    assert bridge.device(label, "name") == bridge.name
    assert bridge.device(label, "manufacturer") == "TigreGotico"
    assert bridge.device(label, "model") == "VAD2MQTT"


@pytest.mark.xfail(strict=True, reason="each entity name holds the device name, so Home Assistant shows it twice")
def test_the_device_name_shows_once(bridge):
    bridge.microphone.level(0.1)
    bridge.start()
    eventually(lambda: bridge.entity("VAD Probability")["attributes"].get("friendly_name"), lambda name: name)
    assert bridge.entity("VAD Probability")["attributes"]["friendly_name"] == f"{bridge.name} VAD Probability"


def test_speech_and_then_silence(bridge):
    bridge.microphone.speech()
    bridge.start()
    eventually(lambda: bridge.state("Speech Detected"), lambda state: state == "on")
    eventually(lambda: bridge.state("VAD Model"), lambda state: state == "ovos-vad-plugin-silero")
    bridge.microphone.level(0)
    eventually(lambda: bridge.state("Speech Detected"), lambda state: state == "off")
    eventually(lambda: bridge.state("VAD Probability"), lambda state: float(state) < 50)


def test_the_noise_level_follows_the_microphone(bridge):
    # 20 * log10(0.1) is -20 dBFS, and 20 * log10(0.01) is -40 dBFS
    bridge.microphone.level(0.1)
    bridge.start()
    eventually(lambda: bridge.state("Noise Level"), lambda state: state == "-20.0")
    bridge.microphone.level(0.01)
    eventually(lambda: bridge.state("Noise Level"), lambda state: state == "-40.0")
