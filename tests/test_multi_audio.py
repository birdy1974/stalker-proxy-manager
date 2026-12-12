"""Audio tracks survive generated FFmpeg output for both receiver containers."""
import shutil
import shlex
import subprocess

import pytest

from app.services.ffmpeg_templates import FFmpegOptions, build_command


def test_generated_audio_map_is_optional_and_all_track():
    for fmt in ("mpegts", "matroska"):
        for codec in ("copy", "aac", "ac3"):
            cmd = build_command(FFmpegOptions(hw_accel="none", video_codec="copy",
                                               audio_codec=codec, output_format=fmt))
            assert "-map 0:a?" in cmd
            assert "-map 0:a:0?" not in cmd
    assert "-an" in build_command(FFmpegOptions(audio_codec="none"))


@pytest.mark.parametrize("container", ["mpegts", "matroska"])
@pytest.mark.parametrize("codec", ["copy", "aac"])
def test_ffmpeg_reproduces_all_audio_languages(tmp_path, container, codec):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    src = tmp_path / "source.mkv"
    dst = tmp_path / ("out.ts" if container == "mpegts" else "out.mkv")
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=5:duration=1",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
        "-f", "lavfi", "-i", "sine=frequency=880:duration=1",
        "-map", "0:v", "-map", "1:a", "-map", "2:a",
        "-c:v", "libx264", "-c:a", "aac",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=nld",
        str(src)], check=True, capture_output=True)
    command = shlex.split(build_command(FFmpegOptions(
        hw_accel="none", video_codec="copy", audio_codec=codec,
        output_format=container)))
    # Input reconnect options are for HTTP; keep the actual generated output
    # arguments and test them against a local synthetic source.
    output_args = command[command.index("-i") + 2:-1]
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                    *output_args, str(dst)], check=True, capture_output=True)
    result = subprocess.run([ffmpeg, "-hide_banner", "-i", str(dst)], capture_output=True, text=True)
    audio = [line for line in result.stderr.splitlines() if "Audio:" in line]
    assert len(audio) == 2, result.stderr
    assert any("(eng)" in line for line in audio)
    assert any("(nld)" in line for line in audio)


def test_optional_audio_map_accepts_video_only(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    src, dst = tmp_path / "silent.mkv", tmp_path / "silent-out.mkv"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc2=size=64x64:rate=5:duration=1", "-c:v", "libx264",
                    str(src)], check=True, capture_output=True)
    command = shlex.split(build_command(FFmpegOptions(
        hw_accel="none", video_codec="copy", audio_codec="copy", output_format="matroska")))
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                    *command[command.index("-i") + 2:-1], str(dst)],
                   check=True, capture_output=True)
    assert dst.stat().st_size > 0
