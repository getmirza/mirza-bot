from __future__ import annotations

import argparse
import json
import wave
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).parent
MANIFEST = ROOT / "manifest.json"


def load_manifest() -> dict[str, object]:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def audio_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as handle:
        return handle.getnframes() / handle.getframerate()


def validate() -> list[str]:
    manifest = load_manifest()
    errors: list[str] = []
    samples = manifest.get("samples", [])
    if not isinstance(samples, list) or not samples:
        return ["manifest has no samples; add Persian audio and references first"]
    for sample in samples:
        if not isinstance(sample, dict):
            errors.append("sample must be an object")
            continue
        sample_id = str(sample.get("id", "unknown"))
        audio = ROOT / str(sample.get("audio", ""))
        reference = ROOT / str(sample.get("reference", ""))
        if not audio.is_file():
            errors.append(f"{sample_id}: missing audio {audio}")
            continue
        if not reference.is_file() or not reference.read_text(encoding="utf-8").strip():
            errors.append(f"{sample_id}: missing non-empty reference")
        try:
            seconds = audio_seconds(audio)
            if not 300 <= seconds <= 600:
                errors.append(f"{sample_id}: duration {seconds:.1f}s is outside 300-600s")
        except (wave.Error, EOFError) as exc:
            errors.append(f"{sample_id}: invalid WAV: {exc}")
    return errors


def run(providers: list[str]) -> None:
    errors = validate()
    if errors:
        raise SystemExit("\n".join(errors))
    raise SystemExit("provider adapters are intentionally not run until credentials and sample metadata are verified")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["validate", "run"])
    parser.add_argument("--providers", default="")
    args = parser.parse_args()
    if args.command == "validate":
        errors = validate()
        if errors:
            raise SystemExit("\n".join(errors))
        print("manifest valid")
        return
    run([item for item in args.providers.split(",") if item])


if __name__ == "__main__":
    main()
