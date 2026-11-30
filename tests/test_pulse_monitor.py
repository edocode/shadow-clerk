"""PulseAudioBackend のモニター選び（pactl の出力から、デフォルト Sink のモニターを選ぶ）

実行: uv run python tests/test_pulse_monitor.py
"""
from __future__ import annotations

from shadow_clerk._daemon_audio_backends import pick_monitor_source

SOURCES = "\n".join([
    "59\talsa_output.pci-0000_c4_00.1.HiFi__HDMI4__sink.monitor\tPipeWire\ts32le 2ch 48000Hz\tSUSPENDED",
    "63\talsa_output.usb-acme_headset-02.iec958-stereo.monitor\tPipeWire\ts32le 2ch 48000Hz\tRUNNING",
    "64\talsa_input.usb-acme_headset-02.mono-fallback\tPipeWire\ts16le 1ch 48000Hz\tRUNNING",
])


def test_prefers_default_sink_monitor() -> None:
    assert pick_monitor_source(SOURCES, "alsa_output.usb-acme_headset-02.iec958-stereo") \
        == "alsa_output.usb-acme_headset-02.iec958-stereo.monitor"


def test_falls_back_to_first_monitor() -> None:
    first = "alsa_output.pci-0000_c4_00.1.HiFi__HDMI4__sink.monitor"
    assert pick_monitor_source(SOURCES, "") == first
    assert pick_monitor_source(SOURCES, "gone") == first


def test_no_monitor() -> None:
    assert pick_monitor_source("64\talsa_input.usb-acme_headset-02.mono-fallback\tPipeWire", "x") is None
    assert pick_monitor_source("", "x") is None


if __name__ == "__main__":
    test_prefers_default_sink_monitor()
    test_falls_back_to_first_monitor()
    test_no_monitor()
    print("OK")
