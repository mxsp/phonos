#!/usr/bin/env python3
"""Download the voice models baked into the Phonos Voice image and check their SHA-256.

Runs once at image build time (``docker build``); the container itself needs no network.
Usage: ``python fetch_models.py <folder>``.
"""

from __future__ import annotations

import hashlib
import os
import sys
import urllib.request

KOKORO = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
PIPER = "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0"

# (url, sha256).  Kokoro-82M v1.0: Apache-2.0 weights (hexgrad/Kokoro-82M), int8 ONNX export by kokoro-onnx (MIT).
# Piper voices (rhasspy/piper-voices, MIT): Thorsten-Voice dataset CC0, LJ Speech dataset public domain.
FILES = [
    (f"{KOKORO}/kokoro-v1.0.int8.onnx", "6e742170d309016e5891a994e1ce1559c702a2ccd0075e67ef7157974f6406cb"),
    (f"{KOKORO}/voices-v1.0.bin", "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"),
    (f"{PIPER}/de/de_DE/thorsten/high/de_DE-thorsten-high.onnx",
     "9df1c43c61149ef9b39e618e2b861fbe41e1fcea9390b2dac62e8761573ea4f1"),
    (f"{PIPER}/de/de_DE/thorsten/high/de_DE-thorsten-high.onnx.json",
     "6de734444e4c3f9e33b7ebe2746dbc19b71e85f613e79c65acf623200b99a76a"),
    (f"{PIPER}/de/de_DE/thorsten/medium/de_DE-thorsten-medium.onnx",
     "7e64762d8e5118bb578f2eea6207e1a35a8e0c30595010b666f983fc87bb7819"),
    (f"{PIPER}/de/de_DE/thorsten/medium/de_DE-thorsten-medium.onnx.json",
     "974adee790533adb273a1ac88f49027d2a1b8f0f2cf4905954a4791e79264e85"),
    (f"{PIPER}/en/en_US/ljspeech/medium/en_US-ljspeech-medium.onnx",
     "6f52a751e2349abe7a76735eb09dc1875298c77ea2342ffd2fef79ff81b87f22"),
    (f"{PIPER}/en/en_US/ljspeech/medium/en_US-ljspeech-medium.onnx.json",
     "141d612cc0a95ed7efc1ca936b845c2364967f2e9217c5dbfcf69fc4d6c65860"),
]


def fetch(url: str, sha256: str, folder: str) -> str:
    name = url.rsplit("/", 1)[-1]
    target = os.path.join(folder, name)
    digest = hashlib.sha256()
    partial = target + ".part"
    with urllib.request.urlopen(url, timeout=120) as response, open(partial, "wb") as out:
        while True:
            block = response.read(1 << 20)
            if not block:
                break
            digest.update(block)
            out.write(block)
    if digest.hexdigest() != sha256:
        os.remove(partial)
        raise SystemExit(f"{name}: SHA-256 mismatch (got {digest.hexdigest()}, expected {sha256})")
    os.replace(partial, target)
    return name


def main(folder: str) -> None:
    os.makedirs(folder, exist_ok=True)
    for url, sha256 in FILES:
        print("fetched", fetch(url, sha256, folder), flush=True)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/opt/phonos/models")
