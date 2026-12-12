"""
ffmpeg template engine - the two-way sync core.

The GUI edits EITHER structured fields OR the full command text; both stay in
sync at all times (spec requirement):
  * fields -> command : build_command(opts)     (deterministic renderer)
  * command -> fields : parse_command(cmd)      (tolerant parser; unknown flags
                        are preserved in extra_input / extra_output so nothing
                        the user typed is ever lost)

The two directions have to meet at a fixed point: a command that is looked at
(fields -> text -> fields -> text) must not grow. That is why the renderer and
the parser agree on one rule - the pairs listed in RESILIENT_INPUT_OPTS and
_OWNED_OUT are ours, not the user's, so the parser consumes them and the
renderer skips any it finds already set in the raw extra args (an explicit
`-reconnect 0` or `-mpegts_flags +discont_start` therefore wins, and neither
direction duplicates it).

The DS918+-validated command from the spec is exactly reproducible here (see
tests/test_ffmpeg_templates.py). The VAAPI presets are tuned for the Intel iHD
driver on Apollo Lake (J3455):

  * `-low_power 1` selects the fixed-function H.264 encoder
    (VAEntrypointEncSliceLP) - faster and far cheaper than the EU path, and
    it is exactly the entrypoint the iHD driver advertises for H.264 on the
    DS918+ (see vainfo below).
  * `-rc_mode CQP|VBR|CBR|...` makes rate control explicit (ffmpeg's VAAPI
    encoder aliases are uppercase). VAAPI's "AUTO" mode is undocumented and
    driver-dependent; without an explicit mode `-b:v`/`-maxrate` are not
    guaranteed to be honoured the same way across driver versions. The shipped
    templates ask for **CQP** - constant quantiser, so picture quality is
    pinned and the bitrate floats with the content - and a QP only means
    something beside `-global_quality`, which is emitted in that mode.
  * `-async_depth 4` keeps more frames in flight, raising throughput and
    cutting time-to-first-frame.

The command text contains the literal placeholder `<url>`; the stream manager
substitutes the real input before spawning.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field, asdict

# Canonical (16:9) pixel sizes per resolution label.
RESOLUTIONS = {
    "360p": (640, 360), "480p": (854, 480), "576p": (1024, 576),
    "720p": (1280, 720), "1080p": (1920, 1080), "1440p": (2560, 1440),
    "2160p": (3840, 2160),
}
ASPECTS = {"4:3": 4 / 3, "16:9": 16 / 9, "21:9": 21 / 9}
VIDEO_CODECS = ["copy", "libx264", "libx265", "h264_vaapi", "hevc_vaapi", "h264_qsv", "hevc_qsv"]
AUDIO_CODECS = ["copy", "aac", "ac3", "mp2", "mp3", "none"]
HW_CHOICES = ["none", "vaapi", "qsv"]
# What happens to subtitle streams in a transcoded pipe (see build_command):
#   drop  - no subtitles in the output (safe default; the TS/HLS pipe cannot
#           carry SRT/ASS/PGS at all)
#   dvb   - keep BITMAP subtitles as a DVB track in the output TS (PGS/DVD/DVB
#           re-encode bitmap->bitmap; text sources are auto-dropped at spawn).
#           Hardware-safe by design: the subtitle track is demuxed and
#           re-encoded independently of the video, so the VAAPI/QSV pipeline
#           (hw decode -> scale_vaapi/qsv -> hw encode) is untouched. There is
#           deliberately NO burn-in mode: rendering text into the picture
#           needs CPU video frames (libass overlay), which would defeat
#           hardware-only transcoding.
#   keep  - copy EVERY subtitle track as-is into a MATROSKA output (text
#           SRT/ASS *and* bitmap). MPEG-TS cannot carry text subtitles at all
#           and ffmpeg cannot render text->bitmap without burning it into the
#           picture (= CPU), so the only hardware-only way to deliver VOD /
#           series subtitles is to change the CONTAINER, not the pipeline.
#           Requires output_format="matroska"; on mpegts/hls the renderer
#           degrades it to dvb (the only thing that container can carry).
#           Consumers: exteplayer3 on Enigma2 (service ref 5002), VLC, Kodi.
SUB_MODES = ("drop", "dvb", "keep")
# Container of the rendered output. mpegts/hls go through the byte pipe as
# before; matroska is the subtitle-capable container for VOD and series.
OUTPUT_FORMATS = ("mpegts", "hls", "matroska")
# VAAPI rate-control modes (h264_vaapi/hevc_vaapi). ffmpeg's encoder aliases
# are uppercase (see `ffmpeg -h encoder=h264_vaapi`). "AUTO" = let the driver
# choose; everything else is passed through as-is so the command stays honest.
RC_MODES = ["AUTO", "CQP", "CBR", "VBR", "ICQ", "QVBR", "AVBR"]
# VAAPI encoders that understand -low_power/-rc_mode/-async_depth.
VAAPI_ENCODERS = ("h264_vaapi", "hevc_vaapi", "vp8_vaapi", "vp9_vaapi")
# Selectable extra video filters (the `vf_preset` field): literal ffmpeg
# snippets spliced FIRST into the -vf chain (before scale/fps/setsar), so a
# deinterlacer sees full-size fields and a flag fix precedes any processing.
# They exist for fault-finding (e.g. "audio plays, picture stays black" on an
# Enigma2 box): each preset isolates one suspect - interlaced source, 10-bit
# pixels, wrong field flags, broken surface handling - and the Demo buttons
# run it against a real source in ~2 s. `none` renders nothing, so every
# template stored before this field existed builds byte-identical commands.
# A preset carries one snippet per decode path ("" = not applicable there and
# rendered as nothing, with an option_warnings note - never a filter ffmpeg
# would choke on). `cpu` pulls video frames through the CPU (download +
# re-upload around a software filter): a diagnostic, not a daily driver.
# `doubles` outputs one frame per FIELD (bob): 25i becomes 50p, so it wants
# FPS 50 (or src) - with FPS 25 the fps filter halves it straight back.
@dataclass(frozen=True)
class VFPreset:
    id: str
    label: str      # dropdown text (mirrored in app/templates/ffmpeg.html)
    hint: str       # one-line fault-finding guidance (GUI tooltip)
    vaapi: str      # snippet when hw_accel=vaapi ("" = needs other decoding)
    qsv: str        # snippet when hw_accel=qsv
    sw: str         # snippet when hw_accel=none (software frames)
    cpu: bool = False
    doubles: bool = False


VF_PRESETS: tuple[VFPreset, ...] = (
    VFPreset("none",
             "None (default, current behaviour)",
             "no extra filter - the command is byte-identical to previous versions",
             "", "", ""),
    # --- VAAPI-native deinterlacers (stay on the GPU; the DS918+ path) ---
    VFPreset("deint-vaapi-frame",
             "Deinterlace (VAAPI, frame rate kept)",
             "GPU deinterlace, 25i stays 25p - first choice for interlaced live TV",
             "deinterlace_vaapi=rate=frame", "", ""),
    VFPreset("deint-vaapi-auto",
             "Deinterlace (VAAPI, interlaced frames only)",
             "as above, but progressive frames pass through untouched (mixed content)",
             "deinterlace_vaapi=rate=frame:auto=1", "", ""),
    VFPreset("deint-vaapi-field",
             "Deinterlace bob (VAAPI, double frame rate)",
             "GPU bob: 25i becomes 50p - set FPS 50 (or src) to keep it",
             "deinterlace_vaapi=rate=field", "", "", doubles=True),
    VFPreset("deint-vaapi-bob",
             "Deinterlace bob, pinned algorithm (VAAPI mode=bob)",
             "as above but pins the bob algorithm instead of the driver default",
             "deinterlace_vaapi=mode=bob:rate=field", "", "", doubles=True),
    VFPreset("deint-vaapi-motion",
             "Deinterlace motion-adaptive (VAAPI)",
             "pins the motion-adaptive algorithm at frame rate (best single-rate quality on Intel)",
             "deinterlace_vaapi=mode=motion_adaptive:rate=frame", "", ""),
    # --- QSV deinterlacers (stay on the GPU) ---
    VFPreset("deint-qsv-advanced",
             "Deinterlace advanced (QSV)",
             "GPU advanced (motion-adaptive) deinterlace for Quick Sync templates",
             "", "vpp_qsv=deinterlace=2", ""),
    VFPreset("deint-qsv-bob",
             "Deinterlace bob (QSV)",
             "GPU bob deinterlace for Quick Sync templates (double frame rate)",
             "", "vpp_qsv=deinterlace=1", "", doubles=True),
    # --- software deinterlacers (CPU round-trip on GPU templates) ---
    VFPreset("yadif-frame",
             "Deinterlace yadif (CPU, frame rate kept)",
             "reference software deinterlacer; on GPU templates frames are downloaded and re-uploaded",
             "hwdownload,format=yuv420p,yadif=mode=send_frame:parity=auto,hwupload",
             "hwdownload,format=yuv420p,yadif=mode=send_frame:parity=auto,hwupload",
             "yadif=mode=send_frame:parity=auto", cpu=True),
    VFPreset("yadif-bob",
             "Deinterlace yadif bob (CPU, double frame rate)",
             "software bob: 25i becomes 50p - set FPS 50 (or src) to keep it",
             "hwdownload,format=yuv420p,yadif=mode=send_field:parity=auto,hwupload",
             "hwdownload,format=yuv420p,yadif=mode=send_field:parity=auto,hwupload",
             "yadif=mode=send_field:parity=auto", cpu=True, doubles=True),
    VFPreset("bwdif-frame",
             "Deinterlace bwdif (CPU, frame rate kept)",
             "higher-quality software deinterlacer (motion-weighted); CPU round-trip on GPU templates",
             "hwdownload,format=yuv420p,bwdif=mode=send_frame:parity=auto,hwupload",
             "hwdownload,format=yuv420p,bwdif=mode=send_frame:parity=auto,hwupload",
             "bwdif=mode=send_frame:parity=auto", cpu=True),
    VFPreset("bwdif-bob",
             "Deinterlace bwdif bob (CPU, double frame rate)",
             "software bob, motion-weighted: 25i becomes 50p - set FPS 50 (or src) to keep it",
             "hwdownload,format=yuv420p,bwdif=mode=send_field:parity=auto,hwupload",
             "hwdownload,format=yuv420p,bwdif=mode=send_field:parity=auto,hwupload",
             "bwdif=mode=send_field:parity=auto", cpu=True, doubles=True),
    # --- pipeline / signalling diagnostics ---
    VFPreset("hw-roundtrip",
             "GPU download/upload round-trip (no-op test)",
             "frames go to the CPU and back unchanged: if THIS breaks the picture, surface handling is the fault",
             "hwdownload,hwupload", "hwdownload,hwupload", "", cpu=True),
    VFPreset("pixfmt-420p",
             "Force 8-bit 4:2:0 (10-bit/HDR sources)",
             "converts through 8-bit yuv420p: isolates 10-bit/odd-pixel-format rejections",
             "hwdownload,format=yuv420p,hwupload",
             "hwdownload,format=yuv420p,hwupload", "", cpu=True),
    VFPreset("setfield-prog",
             "Force progressive flag",
             "marks frames progressive without touching pixels: isolates wrong interlace signalling",
             "setfield=mode=prog", "setfield=mode=prog", "setfield=mode=prog"),
    VFPreset("setfield-tff",
             "Force top-field-first flag",
             "marks frames top-field-first: pair with a deinterlacer when parity detection misfires",
             "setfield=mode=tff", "setfield=mode=tff", "setfield=mode=tff"),
    VFPreset("null",
             "Null (filter-graph sanity check)",
             "passes frames through untouched: if THIS breaks the picture, filter insertion itself is the fault",
             "null", "null", "null"),
)
VF_PRESET_IDS = frozenset(p.id for p in VF_PRESETS)


def vf_preset_by_id(preset_id: str) -> VFPreset | None:
    for p in VF_PRESETS:
        if p.id == preset_id:
            return p
    return None


def vf_snippet(preset_id: str, hw_accel: str) -> str:
    """Literal -vf snippet for (preset, decode path); "" when the id is unknown
    or the preset does not apply there (the renderer then emits nothing and
    option_warnings() says why)."""
    p = vf_preset_by_id(preset_id)
    if p is None:
        return ""
    if hw_accel == "vaapi":
        return p.vaapi
    if hw_accel == "qsv":
        return p.qsv
    return p.sw


def vf_preset_needs(preset_id: str) -> str:
    """Human-readable decode path a preset needs ("" = works everywhere)."""
    p = vf_preset_by_id(preset_id)
    if p is None or p.id == "none":
        return ""
    if p.vaapi and not p.qsv and not p.sw:
        return "VAAPI decoding"
    if p.qsv and not p.vaapi and not p.sw:
        return "Quick Sync (QSV) decoding"
    if (p.vaapi or p.qsv) and not p.sw:
        return "GPU decoding (VAAPI or Quick Sync)"
    return ""


def _split_filter_chain(vf: str) -> list[str]:
    """Split a -vf value on unescaped commas (filter arguments may escape theirs)."""
    return [s for s in re.split(r"(?<!\\),", vf) if s]


def _vf_preset_segments() -> list[tuple[tuple[str, ...], str]]:
    """Every known snippet as (segments, preset id), longest first, so a wrapped
    chain (hwdownload,...,yadif,...,hwupload) wins over its bare core."""
    out: list[tuple[tuple[str, ...], str]] = []
    for p in VF_PRESETS:
        for snip in dict.fromkeys((p.vaapi, p.qsv, p.sw)):
            if snip:
                out.append((tuple(_split_filter_chain(snip)), p.id))
    out.sort(key=lambda e: -len(e[0]))
    return out


_VF_PRESET_SEGMENTS = _vf_preset_segments()

# -vf segments the renderer owns: scale (any spelling/args), fps, the SAR
# normaliser and the software pixel-format pin. Anything else in a recognised
# chain is either a known preset snippet or a foreign filter the next fields
# pass will not reproduce (the parser warns about those).
_OWNED_VF_NAMES = {"scale_vaapi", "scale_qsv", "scale", "fps", "setsar", "format"}


def _match_vf_preset(vf: str) -> tuple[str | None, list[str]]:
    """Find a known preset snippet inside a -vf chain.

    Returns (preset id or None, unknown filter segments). Owned segments are
    ignored; subtitles= is ignored here too (it has its own warning).
    """
    segs = _split_filter_chain(vf)
    found: str | None = None
    rest = segs
    for wanted, pid in _VF_PRESET_SEGMENTS:
        n = len(wanted)
        for i in range(len(segs) - n + 1):
            if tuple(segs[i:i + n]) == wanted:
                found = pid
                rest = segs[:i] + segs[i + n:]
                break
        if found is not None:
            break
    unknown = [s for s in rest
               if s.split("=", 1)[0] not in _OWNED_VF_NAMES and "subtitles=" not in s]
    return found, unknown
# The shipped reference preset (kept as a built-in, but NOT the fallback
# default - that role belongs to the redirect preset now).
REFERENCE_PRESET_NAME = "VAAPI 720p ~1M (DS918+ reference)"
# The "redirect" preset is NOT an ffmpeg command: assigning it to a channel
# makes the stream path 302 the player straight to the panel's CDN (the old
# global proxy/redirect switch, moved into a per-channel template). It is ALSO
# the default template: an item without an explicit template assignment is
# redirected instead of being proxied through ffmpeg.
REDIRECT_PRESET_NAME = "Redirect (bypass ffmpeg)"
REDIRECT_COMMAND = "@redirect"
PASSTHROUGH_PRESET_NAME = "Pass-through proxy (bypass ffmpeg)"
PASSTHROUGH_COMMAND = "@passthrough"
COPY_PRESET_NAME = "Copy / passthrough (no transcode)"
# Enigma2 (Vu+ / OpenPLi) presets. Keep the historical names: the seeder
# matches built-ins by name and rewriting them would orphan templates already
# assigned on playlists.
#
# VOD/series MUST be Matroska with subs=keep. MPEG-TS cannot carry SRT/ASS, and
# `-c:s dvbsub` on a VAAPI transcode is what produced the "no data within 25s
# -> 502" failure on the box (PGS/text -> dvbsub never emits a first byte).
# A live Matroska pipe is audio-only on exteplayer3; StreamManager rewrites
# that muxer to MPEG-TS when the input is live, so assigning a VOD MKV
# template to a live channel still gets a picture.
E2_VOD_REMUX_PRESET_NAME = "Enigma2 VOD - remux + subtitles (MKV)"
E2_VOD_TRANSCODE_PRESET_NAME = "Enigma2 VOD - VAAPI 1080p H.264 + AC3 + subtitles (MKV)"
E2_DUO2_LIVE_PRESET_NAME = "Vu+ Duo2 live (Enigma2 / H.264 1080p MPEG-TS)"
URL_PLACEHOLDER = "<url>"

# Input options an HLS *playlist* needs and a plain stream does not. ffmpeg
# refuses a .m3u8 whose segments are reached over a protocol outside the
# whitelist ("Protocol not on whitelist") and rejects the fMP4/init segments
# that Ministra panels like to reference ("EXT-X-MAP ... not allowed"), so a
# perfectly valid portal link dies before a single byte is read. Added by
# StreamManager only when the resolved link actually is a playlist, and never
# over a user's own flag (an explicit -protocol_whitelist in the template
# always wins).
HLS_PROTOCOL_WHITELIST = "file,http,https,tcp,tls,crypto"
HLS_ALLOWED_EXTENSIONS = "ALL"
HLS_INPUT_OPTS = ["-protocol_whitelist", HLS_PROTOCOL_WHITELIST,
                  "-allowed_extensions", HLS_ALLOWED_EXTENSIONS]


# The resilience flags build_command() adds to every transcoding input. The
# parser consumes them (they are re-rendered from the fields, so keeping them in
# extra_input would duplicate them on every sync pass), but a *different* value
# typed into the command text is kept verbatim: it is the user's override, and
# the renderer then steps aside for it.
RESILIENT_INPUT_OPTS = (
    ("-rw_timeout", "10000000"),
    ("-reconnect", "1"),
    ("-reconnect_at_eof", "1"),
    ("-reconnect_streamed", "1"),
    ("-reconnect_delay_max", "5"),
    ("-fflags", "+genpts+discardcorrupt"),
    ("-err_detect", "ignore_err"),
)
# Same for the container options the renderer picks from `output_format` alone.
_HLS_OUTPUT_OPTS = (("-hls_time", "6"), ("-hls_list_size", "6"),
                    ("-hls_flags", "delete_segments+append_list"),
                    ("-flush_packets", "1"))
# Packet flushing is important for Enigma2 receivers: do not leave the
# receiver waiting behind FFmpeg's output buffer, regardless of container.
_MPEGTS_OUTPUT_OPTS = (("-flush_packets", "1"),)
# Matroska over a pipe is a NON-SEEKABLE output: `-live 1` tells the muxer not
# to go back and patch cues/duration at the end (it cannot), which is exactly
# the streaming mode exteplayer3 & friends read.
_MKV_OUTPUT_OPTS = (("-live", "1"), ("-flush_packets", "1"))
# Annex-B conversion is implied by mpegts+copy (AVCC in MP4/MKV is otherwise
# a black screen on Enigma2). Owned so parse->build does not duplicate it.
_OWNED_OUT = {"-mpegts_flags": "+resend_headers",
              "-bsf:v": "h264_mp4toannexb",
              **dict(_HLS_OUTPUT_OPTS),
              **dict(_MKV_OUTPUT_OPTS), **dict(_MPEGTS_OUTPUT_OPTS)}
# Output targets the renderer writes itself; a leftover one is not an extra arg.
_OWNED_TARGETS = ("pipe:1", "<out_dir>/index.m3u8")


def _join_tokens(tokens: list[str]) -> str:
    """Preserve quoted values without changing the familiar generated command."""
    return " ".join(shlex.quote(t) if not t or any(c.isspace() or c in "\\\"'" for c in t)
                    else t for t in tokens)


def _tokens(raw: str | None) -> list[str]:
    """shlex for the 'does the template already set this flag?' tests - tolerant,
    because an unbalanced quote in a half-typed command must not raise here."""
    try:
        return shlex.split(raw or "")
    except ValueError:
        return (raw or "").split()


_STRUCTURED_OUTPUT_FLAGS = {
    "-vf", "-map", "-c", "-codec", "-c:v", "-vcodec", "-c:a",
    "-acodec", "-c:s", "-scodec", "-an", "-sn", "-dn", "-f",
}


def _is_option(token: str) -> bool:
    # Negative numeric values (e.g. -flush_packets -1) are not option names.
    return token.startswith("-") and not re.fullmatch(r"-\d+(?:\.\d+)?", token)


def _safe_extra_tokens(raw: str | None, side: str) -> tuple[list[str], list[str]]:
    """Return extra option tokens only when they have an option at the front.

    ``extra_input``/``extra_output`` are escape hatches for flags the structured
    editor does not know. They are *not* a second positional-argument list. A
    stale two-way parse can leave the value of ``-vf`` or ``-map`` behind after
    consuming the flag; blindly appending that value turns it into an output
    filename (the exact ``scale_vaapi=...`` failure seen in production).

    We keep valid arbitrary flag/value text, including half-typed values while
    the editor is being used, but reject a list that starts with a bare value.
    The caller reports the warning; the renderer fails safe by omitting it.
    """
    text = (raw or "").strip()
    if not text:
        return [], []
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        return [], [f"{side} flags ignored: unbalanced quotes ({exc})"]
    if not tokens:
        return [], []
    if not tokens[0].startswith("-"):
        return [], [f"{side} flags ignored: first token {tokens[0]!r} is not an option"]
    if side == "extra output":
        owned = next((token for token in tokens if token in _STRUCTURED_OUTPUT_FLAGS), None)
        if owned is not None:
            return [], [f"extra output flags ignored: {owned} is owned by structured fields"]
    # An option may consume one value; any later bare token is orphaned. This
    # deliberately errs on the safe side for unknown/private FFmpeg flags: a
    # command with an extra positional output is worse than an omitted custom
    # flag, and the final argv validator remains the last line of defence.
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if not token.startswith("-"):
            return [], [f"{side} flags ignored: orphan token {token!r}"]
        if token in _NO_VALUE_FLAGS:
            i += 1
        elif i + 1 < len(tokens) and not _is_option(tokens[i + 1]):
            i += 2
        else:
            i += 1
    return tokens, []


def extra_option_warnings(opts: FFmpegOptions) -> list[str]:
    """Warnings for unsafe raw extra-option fields.

    Kept separate from ``option_warnings`` so API callers can use the same
    guard before saving a template and the field renderer can use it before
    appending anything to a command.
    """
    out: list[str] = []
    for raw, side in ((opts.extra_input, "extra input"),
                      (opts.extra_output, "extra output")):
        _tokens_out, warnings = _safe_extra_tokens(raw, side)
        out.extend(warnings)
    return out


# Flags which are allowed to consume one following token as their value when
# validating the final argv. Unknown flags use the same one-value convention,
# which covers custom filters, metadata and private FFmpeg options without
# pretending to understand every FFmpeg release.
_NO_VALUE_FLAGS = {
    "-an", "-dn", "-sn", "-re", "-y", "-n", "-nostdin", "-shortest",
    "-copyts", "-start_at_zero", "-genpts", "-benchmark", "-hide_banner",
}
_REQUIRED_VALUE_FLAGS = {
    "-i", "-rw_timeout", "-reconnect", "-reconnect_at_eof", "-reconnect_streamed",
    "-reconnect_delay_max", "-fflags", "-err_detect", "-init_hw_device",
    "-hwaccel", "-hwaccel_device", "-hwaccel_output_format", "-user_agent",
    "-headers", "-referer", "-protocol_whitelist", "-allowed_extensions", "-timeout",
    "-vf", "-map", "-c", "-codec", "-c:v", "-vcodec", "-c:a", "-acodec",
    "-c:s", "-scodec", "-b:v", "-maxrate", "-bufsize", "-global_quality", "-q:v",
    "-g", "-r", "-profile:v", "-level", "-b:a", "-ac", "-ar", "-low_power",
    "-rc_mode", "-async_depth", "-f", "-preset", "-metadata", "-bsf:v",
    "-bsf:v:0", "-mpegts_flags", "-flush_packets", "-max_interleave_delta",
    "-hls_time", "-hls_list_size", "-hls_flags", "-live", "-t",
}


def argv_validation_errors(args: list[str]) -> list[str]:
    """Find malformed option/value structure in an FFmpeg argv.

    FFmpeg permits one final output target, normally ``pipe:1`` here. Before
    that target every non-option token must be the value of the option directly
    before it. The input side is checked too because runtime-added reconnect,
    hardware and identity flags can be malformed independently. This catches
    an orphaned filter/map value before a subprocess is launched, rather than
    letting FFmpeg interpret it as a filename and return rc=234.
    """
    if not args:
        return ["empty ffmpeg argv"]
    try:
        input_idx = max(i for i, token in enumerate(args) if token == "-i")
    except ValueError:
        return ["ffmpeg argv has no -i input"]
    errors: list[str] = []
    if input_idx + 1 >= len(args) or args[input_idx + 1].startswith("-"):
        errors.append("-i has no input value")
    if len(args) <= input_idx + 2:
        errors.append("ffmpeg argv has no output target")
        return errors

    # Validate the input-option region too. Runtime-added reconnect, hardware
    # and identity arguments live here; a missing value must not reach exec just
    # because the output side happens to look well formed.
    from ..config import FFMPEG_BIN
    i = 1 if args[0] == FFMPEG_BIN or args[0] == "ffmpeg" or args[0].endswith("/ffmpeg") else 0
    while i < input_idx:
        token = args[i]
        if not token.startswith("-"):
            errors.append(f"bare input token {token!r} before -i")
            i += 1
            continue
        if token in _NO_VALUE_FLAGS:
            i += 1
            continue
        if token in _REQUIRED_VALUE_FLAGS \
                and (i + 1 >= input_idx or _is_option(args[i + 1])):
            errors.append(f"input option {token!r} has no value")
            i += 1
            continue
        if i + 1 < input_idx and not _is_option(args[i + 1]):
            i += 2
        else:
            i += 1

    target = args[-1]
    if target.startswith("-") and target != "-":
        errors.append(f"final output target {target!r} is an option")
    i = input_idx + 2
    end = len(args) - 1
    while i < end:
        token = args[i]
        if token.startswith("-"):
            missing_value = (token in _REQUIRED_VALUE_FLAGS
                             and (i + 1 >= end or _is_option(args[i + 1])))
            if missing_value:
                errors.append(f"output option {token!r} has no value")
                i += 1
            elif token in _NO_VALUE_FLAGS:
                i += 1
            elif i + 1 >= end:
                # Unknown build-specific switches can be valueless. Known
                # options requiring a value were already checked above.
                i += 1
            # A following option means this option is a custom no-value flag.
            elif _is_option(args[i + 1]):
                i += 1
            else:
                i += 2
            continue
        errors.append(f"bare output token {token!r} before final target {target!r}")
        i += 1
    return errors


def template_command_errors(command: str, *, require_placeholder: bool = True) -> list[str]:
    """Validate a stored template's token shape without running FFmpeg."""
    cmd = (command or "").strip()
    if cmd in (REDIRECT_COMMAND, PASSTHROUGH_COMMAND):
        return []
    if not cmd:
        return ["empty command"]
    if not cmd.startswith("ffmpeg"):
        return ["command must start with ffmpeg"]
    if require_placeholder and URL_PLACEHOLDER not in cmd:
        return [f"command must contain {URL_PLACEHOLDER}"]
    try:
        args = shlex.split(cmd)
    except ValueError as exc:
        return [f"unbalanced quotes: {exc}"]
    return argv_validation_errors(args)


def serves_original_file(command: str | None) -> bool:
    """True when a local file should be sent as-is (no ffmpeg).

    Redirect is a CDN 302 for portal streams; on disk that means 'give the
    player the original container'. Copy/passthrough is the same idea without
    remuxing to MPEG-TS. Anything that actually transcodes still goes through
    ffmpeg.
    """
    cmd = (command or "").strip()
    if not cmd or cmd in (REDIRECT_COMMAND, PASSTHROUGH_COMMAND):
        return True
    try:
        toks = shlex.split(cmd)
    except ValueError:
        return False
    vcodec = acodec = None
    i = 0
    while i < len(toks):
        t = toks[i]
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        if t in ("-c:v", "-vcodec") and nxt:
            vcodec = nxt
            i += 2
            continue
        if t in ("-c:a", "-acodec") and nxt:
            acodec = nxt
            i += 2
            continue
        if t in ("-c", "-codec") and nxt:
            vcodec = acodec = nxt
            i += 2
            continue
        if t == "-an":
            acodec = "none"
            i += 1
            continue
        i += 1
    if vcodec is None:
        return False
    return vcodec == "copy" and (acodec or "copy") in ("copy", "none")


def target_size(resolution: str, aspect: str) -> tuple[int, int] | None:
    """Preset/custom even pixel size; None = source size or invalid input."""
    if resolution == "source":
        return None
    dimensions = re.fullmatch(r"(\d+)x(\d+)", resolution or "")
    if dimensions:
        w, h = map(int, dimensions.groups())
    else:
        if resolution in RESOLUTIONS:
            _, h = RESOLUTIONS[resolution]
        else:
            height = re.fullmatch(r"(\d+)p", resolution or "")
            if not height:
                return None
            h = int(height[1])
        ratio = re.fullmatch(r"([1-9]\d{0,2}):([1-9]\d{0,2})", aspect or "")
        a = int(ratio[1]) / int(ratio[2]) if ratio else ASPECTS.get(aspect, 16 / 9)
        w = int(round(h * a / 2) * 2)
    return (w, h) if all(16 <= n <= 8192 and n % 2 == 0 for n in (w, h)) else None


@dataclass
class FFmpegOptions:
    """Structured state behind one template (mirrors ffmpeg_templates table)."""
    hw_accel: str = "vaapi"                 # none | vaapi | qsv
    device: str = "/dev/dri/renderD128"     # DS918+ render node
    resolution: str = "720p"
    aspect: str = "16:9"
    video_codec: str = "h264_vaapi"
    # Bitrate numbers are tuned for EXTERNAL (internet) streaming, not LAN: the
    # encoder is kept near a constant rate (maxrate ~= bitrate + 10% so spikes
    # cannot underrun a weak download link) and carries a ~2-second VBV buffer
    # (bufsize = 2x bitrate) so brief congestion is absorbed instead of stalling
    # the player. See default_presets() for the per-resolution values.
    # They are the rate-driven knobs, so build_command() renders them for
    # VBR/CBR/... and NOT for -rc_mode CQP: a constant-QP encoder sets its own
    # bitrate from the quantiser and would ignore them. They stay in the
    # template's fields, because flipping the mode back restores the tuning.
    video_bitrate: str = "1000k"
    maxrate: str = "1100k"
    bufsize: str = "2000k"
    fps: str = "25"
    gop: str = "50"
    profile: str = "high"
    level: str = "4.1"
    vf_preset: str = "none"            # extra video filter, first in -vf (see VF_PRESETS)
    low_power: bool = True           # h264_vaapi: use EncSliceLP (fixed-function)
    rc_mode: str = "CQP"             # VAAPI rate control: AUTO|CQP|CBR|VBR|ICQ|QVBR|AVBR
    # Quality for CQP/ICQ/QVBR; "" or "AUTO" deliberately omits the flag.
    global_quality: str = "26"
    async_depth: str = "4"           # VAAPI frames in flight (throughput / startup)
    audio_codec: str = "aac"
    audio_bitrate: str = "128k"
    audio_channels: str = "2"
    audio_rate: str = "48000"
    output_format: str = "mpegts"           # mpegts | hls
    subs: str = "drop"                      # drop | dvb (see SUB_MODES)
    extra_input: str = ""                   # appended after built-in input flags
    extra_output: str = ""                  # appended before -f <format>


def coerce_options(base: dict | None) -> dict:
    """Keep only the keys FFmpegOptions really has, and give each the type it
    declares. Both /build and /parse take a raw JSON dict from the browser, and
    an API client may well post `{"video_bitrate": 4000}` or `{"low_power":
    "false"}` - build_command does string work on every one of these fields, so
    the normalising happens once, here, at the boundary. `low_power` keeps its
    own rule because bool("false") is True."""
    out: dict = {}
    for k, v in (base.items() if isinstance(base, dict) else ()):
        if k not in FFmpegOptions.__dataclass_fields__ or v is None:
            continue
        if k == "low_power":
            out[k] = v if isinstance(v, bool) else (
                str(v).strip().lower() not in ("", "0", "false", "off", "no"))
        elif k == "subs":
            # a stale "burn" (removed: software-only) degrades to drop
            out[k] = str(v).strip().lower() if str(v).strip().lower() in SUB_MODES else "drop"
        elif k == "output_format":
            fmt = str(v).strip().lower()
            # "mkv" is what people type; the muxer is called matroska
            fmt = "matroska" if fmt == "mkv" else fmt
            out[k] = fmt if fmt in OUTPUT_FORMATS else "mpegts"
        elif k == "vf_preset":
            # unknown ids are kept (the GUI shows them as custom values);
            # build_command renders nothing for them and option_warnings says so
            out[k] = str(v).strip().lower() or "none"
        else:
            out[k] = v if isinstance(v, str) else str(v)
    return out


# --------------------------------------------------------------------------- #
#  fields -> command
# --------------------------------------------------------------------------- #
def build_command(opts: FFmpegOptions, ffmpeg_bin: str = "ffmpeg") -> str:
    """Render the complete ffmpeg command (with <url> placeholder)."""
    c: list[str] = [ffmpeg_bin]

    # ---- resilient input flags (portal streams drop/stall all the time) ----
    own_in, _input_warnings = _safe_extra_tokens(opts.extra_input, "extra input")
    for flag, val in RESILIENT_INPUT_OPTS:
        if flag not in own_in:
            c += [flag, val]

    transcode = opts.video_codec != "copy"
    # ---- hardware init (only needed when actually transcoding) -------------
    if transcode and opts.hw_accel == "vaapi":
        c += ["-init_hw_device", f"vaapi=intel:{opts.device}", "-hwaccel", "vaapi",
              "-hwaccel_device", "intel", "-hwaccel_output_format", "vaapi"]
    elif transcode and opts.hw_accel == "qsv":
        c += ["-init_hw_device", f"qsv=hw:{opts.device}", "-hwaccel", "qsv",
              "-hwaccel_device", "hw", "-hwaccel_output_format", "qsv"]

    if opts.extra_input.strip():
        safe_input, _input_warnings = _safe_extra_tokens(opts.extra_input, "extra input")
        c += safe_input

    c += ["-i", URL_PLACEHOLDER]

    # one normalised lookup: a stale or hand-edited row may carry anything
    mode = opts.subs if opts.subs in SUB_MODES else "drop"
    container = opts.output_format if opts.output_format in OUTPUT_FORMATS else "mpegts"
    mkv = container == "matroska"
    # keep = "copy every subtitle track", which only a container that can hold
    # text subtitles can honour. Asked for on mpegts/hls it degrades to dvb -
    # the bitmap-only mode that container CAN carry - instead of rendering a
    # command that aborts at the muxer ("subrip is not supported by mpegts").
    if mode == "keep" and not mkv:
        mode = "dvb"

    # ---- video filter chain ------------------------------------------------
    if transcode:
        size = target_size(opts.resolution, opts.aspect)
        filters: list[str] = []
        # Selectable extra filter (fault-finding bank): spliced FIRST so a
        # deinterlacer sees full-size fields and a flag fix precedes any
        # processing. Unknown ids and decode-path mismatches render nothing
        # (option_warnings says so) - never a filter ffmpeg would choke on.
        extra = vf_snippet(opts.vf_preset, opts.hw_accel)
        if extra:
            filters.append(extra)
        if opts.hw_accel == "vaapi":
            if size:
                filters.append(f"scale_vaapi=w={size[0]}:h={size[1]}:format=nv12")
            else:
                filters.append("scale_vaapi=format=nv12")
            if opts.fps:
                filters.append(f"fps={opts.fps}")
        elif opts.hw_accel == "qsv":
            if size:
                filters.append(f"scale_qsv=w={size[0]}:h={size[1]}:format=nv12")
            if opts.fps:
                filters.append(f"fps={opts.fps}")
        else:  # software
            if size:
                filters.append(f"scale={size[0]}:{size[1]}")
            if opts.fps:
                filters.append(f"fps={opts.fps}")
            filters.append("format=yuv420p")
        filters.append("setsar=1")      # neutral SAR honours the aspect choice
        c += ["-vf", ",".join(filters)]

    # ---- stream mapping (first video + all optional audio tracks + subtitles per mode)
    # Subtitles in a transcoded MPEG-TS/HLS pipe are the exception, not the
    # rule: the pipe can only carry DVB bitmap subs, and carrying them at all
    # is an explicit opt-in (`subs` field: dvb). Everything else drops them
    # (-sn) - a subtitle track that cannot be encoded aborts ffmpeg before the
    # first output byte (the old "templates do not work for VOD" failure):
    #   * text subs (SRT/ASS/SSA)  -> text->bitmap dvbsub re-encode aborts at
    #     output init ("Subtitle encoding currently only possible from text to
    #     text or bitmap to bitmap"), and the mpegts muxer rejects subrip/ass
    #     outright;
    #   * bitmap subs (PGS/vobsub) -> there is no bitmap->DVB converter in
    #     ffmpeg, the encode fails the same way.
    # dvb is hardware-safe: the track is demuxed and re-encoded independently
    # of the video, so -hwaccel/-hwaccel_output_format keep applying to the
    # video alone. StreamManager re-checks every dvb mapping at spawn time
    # against the real source (probe) so a text-only source degrades to -sn
    # instead of killing the stream.
    c += ["-map", "0:v:0"]
    c += ["-map", "0:a?"] if opts.audio_codec != "none" else ["-an"]
    if mode in ("dvb", "keep"):
        # optional map: a source without any subtitle track keeps playing
        c += ["-map", "0:s?"]
    c += ["-dn"]
    if mode == "drop":
        c += ["-sn"]

    # ---- video encoder ------------------------------------------------------
    c += ["-c:v", opts.video_codec]
    rc = (opts.rc_mode or "").upper()
    # -rc_mode is a VAAPI tuning: libx264 and the QSV encoder do not know the
    # flag at all, so for them the bitrate knobs stay in charge whatever the
    # template's rate-control field says. Only where the mode is honoured can it
    # make the rate flags redundant.
    from .ffmpeg_applicability import disabled_parameters
    inactive = disabled_parameters(opts)
    if transcode:
        # The same dependency rules drive the editor and command, including
        # quality-based modes and CBR's conditional maxrate/buffer fallback.
        if "video_bitrate" not in inactive and opts.video_bitrate:
            c += ["-b:v", opts.video_bitrate]
        if "maxrate" not in inactive and opts.maxrate:
            c += ["-maxrate", opts.maxrate]
        if "bufsize" not in inactive and opts.bufsize:
            c += ["-bufsize", opts.bufsize]
        # profile/level only make sense for h.264-family encoders
        if opts.video_codec in ("libx264", "h264_vaapi", "h264_qsv"):
            if opts.profile:
                c += ["-profile:v", opts.profile]
            if opts.level:
                c += ["-level", opts.level]
        if opts.gop:
            c += ["-g", opts.gop]
        if opts.fps:
            c += ["-r", opts.fps]
        # VAAPI tuning (Intel iHD driver; DS918+ Apollo Lake). low_power is
        # emitted only for h264_vaapi: on this silicon H.264 is the only codec
        # with a fixed-function LP entrypoint (hevc_vaapi -low_power would fail).
        if opts.video_codec in VAAPI_ENCODERS:
            if opts.video_codec == "h264_vaapi" and opts.low_power:
                c += ["-low_power", "1"]
            if rc and rc != "AUTO":
                c += ["-rc_mode", rc]
            if "global_quality" not in inactive and str(opts.global_quality or "") not in ("", "AUTO"):
                c += ["-global_quality", str(opts.global_quality)]
            if opts.async_depth:
                c += ["-async_depth", opts.async_depth]

    # ---- audio encoder ------------------------------------------------------
    if opts.audio_codec != "none":
        c += ["-c:a", opts.audio_codec]
        if opts.audio_codec != "copy":
            if "audio_bitrate" not in inactive and opts.audio_bitrate:
                c += ["-b:a", opts.audio_bitrate]
            if opts.audio_channels:
                c += ["-ac", opts.audio_channels]
            if opts.audio_rate:
                c += ["-ar", opts.audio_rate]

    # ---- subtitles ----------------------------------------------------------
    # dvb: bitmap (PGS/DVD/DVB) -> DVB subtitles in the output TS. A remux
    # template (video copy) carries already-DVB tracks as-is instead of
    # re-encoding; text-only sources are degraded to -sn at spawn time by the
    # probe gate. The tiny bitmap re-encode runs on the CPU in every case
    # (no GPU does dvbsub), but it is a few kbit/s of palletised bitmap - the
    # VIDEO pipeline stays 100% hardware.
    if mode == "dvb":
        c += ["-c:s", "copy" if opts.video_codec == "copy" else "dvbsub"]
    elif mode == "keep":
        # Matroska carries SRT/ASS/PGS/DVB as they are: a byte copy, no encoder,
        # no CPU video frames - the VAAPI/QSV video pipeline above is untouched.
        c += ["-c:s", "copy"]

    if opts.extra_output.strip():
        safe_output, _output_warnings = _safe_extra_tokens(opts.extra_output, "extra output")
        c += safe_output

    # ---- output -------------------------------------------------------------
    own_out, _output_warnings = _safe_extra_tokens(opts.extra_output, "extra output")
    if container == "matroska":
        c += ["-f", "matroska"]
        for flag, val in _MKV_OUTPUT_OPTS:
            if flag not in own_out:
                c += [flag, val]
        c += ["pipe:1"]
    elif container == "hls":
        c += ["-f", "hls"]
        for flag, val in _HLS_OUTPUT_OPTS:
            if flag not in own_out:
                c += [flag, val]
        c += ["<out_dir>/index.m3u8"]
    else:
        # H.264 in MP4/MKV is length-prefixed (AVCC). The MPEG-TS demuxer on
        # Enigma2 wants start-code prefixed NAL units (Annex-B); without the
        # bitstream filter a copy remux plays audio and a black picture.
        if not transcode and "-bsf:v" not in own_out:
            c += ["-bsf:v", "h264_mp4toannexb"]
        c += ["-f", "mpegts"]
        if "-mpegts_flags" not in own_out:
            c += ["-mpegts_flags", _OWNED_OUT["-mpegts_flags"]]
        for flag, val in _MPEGTS_OUTPUT_OPTS:
            if flag not in own_out:
                c += [flag, val]
        c += ["pipe:1"]
    return _join_tokens(c)


def upgrade_generated_audio_map(command: str) -> str:
    """Upgrade the legacy generated first-audio map, not manual commands."""
    return re.sub(r"(?<!\S)-map\s+0:a:0\?(?=\s|$)", "-map 0:a?", command)


def mpegts_copy_command(ffmpeg_bin: str = "ffmpeg") -> str:
    """Remux any file to MPEG-TS (copy + Annex-B) for Enigma2 / live players.

    Used when a local item is requested as `.ts` but its template is the
    redirect marker (which is not an ffmpeg command). Subtitles are dropped:
    a text track in an MP4 would abort the mpegts muxer.
    """
    return build_command(FFmpegOptions(
        hw_accel="none", video_codec="copy", audio_codec="copy",
        resolution="source", output_format="mpegts", subs="drop",
    ), ffmpeg_bin)


def option_warnings(opts: FFmpegOptions) -> list[str]:
    """Field combinations that are legal but do not mean what they say.

    build_command() silently resolves them (it has to render *something*), so
    this is what the GUI shows beside the command instead of letting the user
    believe a template keeps subtitles it cannot keep.
    """
    out: list[str] = []
    out.extend(extra_option_warnings(opts))
    if opts.video_codec != "copy":
        if opts.video_codec.endswith("_vaapi") and opts.hw_accel != "vaapi":
            out.append("VAAPI encoding normally requires VAAPI decoding/frames; choose Hardware = VAAPI or use a manual upload filter")
        elif opts.video_codec.endswith("_qsv") and opts.hw_accel != "qsv":
            out.append("QSV encoding normally requires Quick Sync frames; choose Hardware = QSV or use a manual upload filter")
        elif opts.video_codec in ("libx264", "libx265") and opts.hw_accel != "none":
            out.append("CPU encoding needs CPU frames: choose Hardware = none or use a manual download filter")
    if opts.video_codec.startswith("h264_") and opts.profile in ("high10", "high422", "high444"):
        out.append("this H.264 profile needs special pixel formats and hardware support; use main/high with the NV12 hardware pipeline")
    if opts.subs == "keep" and opts.output_format != "matroska":
        out.append("subtitles \"copy all\" needs Output = Matroska; MPEG-TS/HLS "
                   "cannot carry text subtitles, so the command renders the "
                   "bitmap-only DVB mode instead")
    if opts.subs == "keep" and opts.output_format == "matroska" \
            and opts.audio_codec == "mp2":
        out.append("MP2 audio in Matroska plays on few set-top boxes; "
                   "AC3 or AAC is the safer choice")
    vf = opts.vf_preset or "none"
    if vf not in ("none", "") and vf not in VF_PRESET_IDS:
        out.append(f"unknown video filter preset '{opts.vf_preset}' ignored "
                   f"(pick a Video filter in the template editor)")
    elif vf not in ("none", ""):
        p = vf_preset_by_id(vf)
        label = p.label if p else vf
        if opts.video_codec == "copy":
            out.append(f"video filter '{label}' needs re-encoded video and is "
                       f"ignored for copy/passthrough")
        elif not vf_snippet(vf, opts.hw_accel):
            out.append(f"video filter '{label}' needs {vf_preset_needs(vf)}; "
                       f"ignored on {opts.hw_accel or 'software'} decoding")
        else:
            if p.cpu and opts.hw_accel != "none":
                out.append(f"video filter '{label}' pulls video frames through "
                           f"the CPU (download + re-upload): expect CPU load - "
                           f"a diagnostic, not a daily driver")
            if p.doubles and (opts.fps or "") in ("24", "25", "30"):
                out.append(f"video filter '{label}' outputs one frame per field "
                           f"(25i becomes 50p) but FPS {opts.fps} halves it back; "
                           f"use FPS 50 (or src) for full 50p")
    return out


# --------------------------------------------------------------------------- #
#  command -> fields   (tolerant; keeps unknown flags)
# --------------------------------------------------------------------------- #
_KNOWN_WITH_VALUE = {
    "-b:v": "video_bitrate", "-maxrate": "maxrate", "-bufsize": "bufsize",
    # both spellings of the QP: the generic codec option (what build_command
    # renders) and the per-stream alias a user pastes in. One GUI field.
    "-global_quality": "global_quality", "-q:v": "global_quality",
    "-g": "gop", "-r": "fps", "-profile:v": "profile", "-level": "level",
    "-b:a": "audio_bitrate", "-ac": "audio_channels", "-ar": "audio_rate",
}

_OWNED_IN = dict(RESILIENT_INPUT_OPTS)

# numeric rc_mode spellings (ffmpeg -h encoder=h264_vaapi) -> names
_RC_NUM = {"0": "AUTO", "1": "CQP", "2": "CBR", "3": "VBR",
           "4": "ICQ", "5": "QVBR", "6": "AVBR"}


def _rc_name(value: str) -> str:
    """Normalise a -rc_mode argument (accepts 'VBR', 'vbr', and its int '3')."""
    v = value.strip()
    if v in _RC_NUM:
        return _RC_NUM[v]
    up = v.upper()
    return up if up in RC_MODES else (up or "AUTO")


def parse_command(cmd: str, base: dict | None = None) -> dict:
    """
    Parse a full ffmpeg command back into structured options.
    Returns {"options": {...}, "warnings": [..]} - never raises.

    `base` is the option set to start from - the fields of the template the
    command came from. It matters because a command cannot express everything:
    no `-rc_mode` is either AUTO or the shipped default, and a CQP command
    carries no bitrate at all *by design*. Starting from the dataclass defaults
    there would rewrite a field the user never touched (an AUTO template
    flipped to CQP, a 2500k row quietly downgraded to 1000k), so the GUI hands
    in its own form state and only what the text mentions is overwritten.
    """
    opts = FFmpegOptions(**coerce_options(base))
    # Without a stored field value, absence of -r/fps means source timing,
    # not the new-template default of 25 FPS, and absence of -low_power means
    # the standard encoder, not the new-template low-power default. Keep
    # explicit base values for partial parsing (e.g. dormant tuning on a
    # copy template).
    if "fps" not in (base or {}):
        opts.fps = ""
    if "low_power" not in (base or {}):
        opts.low_power = False
    warnings: list[str] = []
    try:
        toks = shlex.split(cmd)
    except ValueError as exc:
        return {"options": asdict(opts), "warnings": [f"unbalanced quotes: {exc}"]}

    i = 1 if toks and ("ffmpeg" in toks[0]) else 0
    input_side = True
    unhandled_in: list[str] = []
    unhandled_out: list[str] = []
    sub_map = False          # a -map ...:s... spec was seen (dvb intent)
    sub_codec = None         # -c:s/-scodec value seen in the output section
    sn_seen = False          # an explicit -sn was seen
    while i < len(toks):
        t = toks[i]
        if t == "-i":
            input_side = False
            i += 2                     # skip the url token itself
            continue
        if input_side:
            if t == "-init_hw_device" and i + 1 < len(toks):
                spec = toks[i + 1]
                if spec.startswith("vaapi"):
                    opts.hw_accel = "vaapi"
                    if ":" in spec:
                        opts.device = spec.split(":", 1)[1]
                elif spec.startswith("qsv"):
                    opts.hw_accel = "qsv"
                    if ":" in spec:
                        opts.device = spec.split(":", 1)[1].replace("hw:", "") or opts.device
                i += 2
                continue
            if t in ("-hwaccel", "-hwaccel_device", "-hwaccel_output_format"):
                i += 2
                continue
            if t in _OWNED_IN or t.startswith("-reconnect"):
                # consume the flag *and* its value - skipping the flag alone left
                # the value orphaned, and an orphan "1" in extra_input comes back
                # as a real token on the next render (six of them, per pass)
                nxt = toks[i + 1] if i + 1 < len(toks) else None
                owned = _OWNED_IN.get(t)
                if nxt is None:
                    i += 1
                elif owned is not None and nxt == owned:
                    i += 2
                else:
                    unhandled_in += [t, nxt]
                    i += 2
                continue
            unhandled_in.append(t)
            i += 1
            continue

        # -------- output side --------
        if t == "-vf" and i + 1 < len(toks):
            vf = toks[i + 1]
            m = None
            for scale in ("scale_vaapi", "scale_qsv", "scale"):
                if scale not in vf:
                    continue
                # A plain `scale=` is the software path's own signature. Reading it
                # as "unknown" left hw_accel on the dataclass default (vaapi), so
                # re-syncing a libx264 template put the whole -init_hw_device
                # block and a scale_vaapi filter back into a command that had
                # neither - i.e. the CPU fallback quietly asked for a GPU.
                opts.hw_accel = {"scale_vaapi": "vaapi", "scale_qsv": "qsv"}.get(scale, "none")
                m = True
                wh = re.search(rf"{scale}=(?:w=)?(\d+)(?::h=|:|x)(\d+)", vf)
                if wh:
                    w, h = int(wh.group(1)), int(wh.group(2))
                    # Keep an exact custom size; never round it back to an unrelated
                    # 16:9 preset when switching from command to structured fields.
                    if target_size(opts.resolution, opts.aspect) != (w, h):
                        aspect = next((k for k in ASPECTS
                                       if target_size(f"{h}p", k) == (w, h)), None)
                        resolution = next((k for k, (_, vh) in RESOLUTIONS.items() if vh == h), None)
                        if aspect and resolution:
                            opts.resolution, opts.aspect = resolution, aspect
                        else:
                            opts.resolution = f"{w}x{h}"
                break
            fm = re.search(r"fps=(\d+(?:\.\d+)?(?:/\d+)?)", vf)
            if fm:
                opts.fps = fm.group(1)
            preset, unknown_filters = _match_vf_preset(vf)
            if preset is not None:
                opts.vf_preset = preset
            elif m is not None or "format" in vf:
                # A recognised chain without a known extra filter honestly
                # reads as none: unlike -rc_mode, the -vf text IS the whole
                # filter state, so there is nothing for the base to keep (and
                # deleting the filter from the command text resets the field).
                opts.vf_preset = "none"
            # else: a wholly foreign -vf (kept as-is below); the base value
            # stands, because the text says nothing about our presets.
            if "subtitles=" in vf:
                # burn-in was removed (software-only: libass needs CPU video
                # frames). The filter is dropped from the rendered command and
                # flagged, not silently kept in extra_output - a filter that
                # reads <url> would break the shlex-quoted substitution.
                warnings.append("subtitles= burn filter dropped: software-only, "
                                "hardware-only transcoding is supported")
            elif m is None and "format" not in vf:
                warnings.append(f"unrecognised video filter kept as-is: {vf}")
                unhandled_out += ["-vf", vf]
            else:
                for u in unknown_filters:
                    warnings.append(
                        f"unrecognised video filter '{u}' is not a Video-filter "
                        f"preset and will not survive the next fields pass")
            i += 2
            continue
        if t == "-map":
            nxt = toks[i + 1] if i + 1 < len(toks) else None
            if nxt is not None and ":s" in nxt:
                sub_map = True            # a subtitle stream is mapped in
            i += 2
            continue
        if t == "-an":
            opts.audio_codec = "none"
            i += 1
            continue
        if t == "-sn":
            sn_seen = True          # verdict comes at the end (order-independent)
            i += 1
            continue
        if t in ("-dn",):
            i += 1
            continue
        if t in ("-c:s", "-scodec") and i + 1 < len(toks):
            sub_codec = toks[i + 1]
            i += 2
            continue
        if t == "-c:v" and i + 1 < len(toks):
            opts.video_codec = toks[i + 1]
            if opts.video_codec == "copy":
                opts.hw_accel = "none"
                # nothing scales a passthrough, and the command says so by having
                # no scale filter: record that instead of the 720p this dataclass
                # happens to default to (which the next render would then deny)
                opts.resolution = "source"
            i += 2
            continue
        if t == "-low_power" and i + 1 < len(toks):
            opts.low_power = toks[i + 1] not in ("0", "false", "off", "no")
            i += 2
            continue
        if t == "-rc_mode" and i + 1 < len(toks):
            opts.rc_mode = _rc_name(toks[i + 1])
            i += 2
            continue
        if t == "-async_depth" and i + 1 < len(toks):
            opts.async_depth = toks[i + 1]
            i += 2
            continue
        if t == "-c:a" and i + 1 < len(toks):
            opts.audio_codec = toks[i + 1]
            i += 2
            continue
        if t in _OWNED_OUT and i + 1 < len(toks):
            nxt = toks[i + 1]
            i += 2
            if nxt != _OWNED_OUT[t]:
                unhandled_out += [t, nxt]      # the user's own container flag
            continue
        if t in _KNOWN_WITH_VALUE and i + 1 < len(toks):
            setattr(opts, _KNOWN_WITH_VALUE[t], toks[i + 1])
            i += 2
            continue
        if t == "-f" and i + 1 < len(toks):
            fmt = "matroska" if toks[i + 1] == "mkv" else toks[i + 1]
            opts.output_format = fmt if fmt in OUTPUT_FORMATS else "mpegts"
            i += 2
            continue
        unhandled_out.append(t)
        i += 1

    raw_in = _join_tokens([x for x in unhandled_in if x != URL_PLACEHOLDER])
    raw_out = _join_tokens([x for x in unhandled_out if x not in _OWNED_TARGETS])
    safe_in, in_warnings = _safe_extra_tokens(raw_in, "extra input")
    safe_out, out_warnings = _safe_extra_tokens(raw_out, "extra output")
    opts.extra_input = _join_tokens(safe_in)
    opts.extra_output = _join_tokens(safe_out)
    warnings.extend(in_warnings + out_warnings)
    # Subtitle verdict, order-independent (build_command emits -map and -sn in
    # its own order; a hand-written command may use any): a subtitle map or
    # codec without -sn means "keep as DVB", an explicit -sn alone means drop.
    # Nothing mentioned -> the base keeps its value (partial-parse rule).
    if (sub_map or sub_codec is not None) and not sn_seen:
        # Same maps, different meaning per container: copying subtitles into a
        # Matroska output is the "keep everything" mode, into an MPEG-TS output
        # it can only ever be the bitmap (DVB) one.
        opts.subs = "keep" if opts.output_format == "matroska" else "dvb"
    elif sn_seen:
        opts.subs = "drop"
    return {"options": asdict(opts), "warnings": warnings}


# --------------------------------------------------------------------------- #
#  Presets inserted at first boot
# --------------------------------------------------------------------------- #
def default_presets() -> list[dict]:
    # Rate control for external (internet) streaming: maxrate stays ~10% above
    # the target so bitrate spikes cannot underrun a weak viewer link, while
    # bufsize = 2x bitrate (~2 seconds of VBV) absorbs short-lived congestion
    # instead of freezing the player. The VAAPI presets ship on CQP (a fixed QP:
    # quality never dips on a hard scene, whatever the network does) with those
    # bitrate numbers still filled in - flip the template to VBR or CBR and the
    # tuning above is what you get back, no retyping.
    mk = lambda name, **kw: {**asdict(FFmpegOptions(**kw)), "name": name}   # noqa: E731
    # Bound demux analysis on latency-oriented Enigma2 presets. One megabyte /
    # one second is ample for ordinary MP4/MKV/TS headers while avoiding the
    # multi-second default analysis wait on slow disks and portal VOD links.
    fast_input = "-analyzeduration 1000000 -probesize 1000000"
    # Every template ships subs="dvb" (hardware-safe BITMAP subtitle
    # passthrough): the subtitle track is demuxed and re-encoded independently
    # of the video, so the hw decode->scale->encode pipeline stays untouched,
    # and the spawn-time gate degrades text-only sources to -sn instead of
    # dying. Copy carries already-DVB tracks with -c:s copy; the Dreambox gets
    # exactly the DVB subs its Enigma2 GUI understands.
    presets = [
        mk(REFERENCE_PRESET_NAME, low_power=True, async_depth="4", subs="dvb"),
        mk("VAAPI 1080p ~2.5M", resolution="1080p", video_bitrate="2500k",
           maxrate="2750k", bufsize="5000k", low_power=True, async_depth="4",
           subs="dvb"),
        # No -rc_mode for QSV: h264_qsv drives rate control through its own
        # options (-global_quality/-extbrc) and rejects the VAAPI flag, so
        # build_command keeps this tuning inside VAAPI_ENCODERS. The field says
        # CQP anyway, so the row, the GUI and every other template agree.
        mk("QSV 720p ~1M", hw_accel="qsv", video_codec="h264_qsv", subs="dvb"),
        # -preset veryfast: without it libx264 runs "medium", which needs 2-3x
        # the CPU for a live stream (the optimisation advisor flags exactly that).
        mk("Software 720p ~1.2M (libx264)", hw_accel="none", video_codec="libx264",
           video_bitrate="1200k", maxrate="1300k", bufsize="2400k", subs="dvb",
           extra_output="-preset veryfast"),
        mk(COPY_PRESET_NAME, hw_accel="none", video_codec="copy",
           audio_codec="copy", resolution="source", extra_input=fast_input,
           subs="dvb"),
        # --- Enigma2 / Vu+ Duo2 --------------------------------------------
        # VOD + series as Matroska so text subtitles survive on exteplayer3
        # (service 5002). MPEG-TS has no slot for SRT/ASS, and dvbsub on a
        # VAAPI transcode is the 502/no-data failure.
        #  * remux  - copy into MKV, every subtitle track copied;
        #  * VAAPI  - 4K/HEVC rescue: standard-encoder GPU H.264 High@4.1
        #             1080p VBR + AC3, subtitles copied beside the GPU path.
        # Enigma2 templates deliberately keep VAAPI low-power off and use VBR;
        # the copy row stores the same fields even though they are inactive
        # until its codec is changed away from copy.
        mk(E2_VOD_REMUX_PRESET_NAME, hw_accel="none", video_codec="copy",
           audio_codec="copy", resolution="source", extra_input=fast_input,
           rc_mode="VBR", low_power=False,
           output_format="matroska", subs="keep"),
        mk(E2_VOD_TRANSCODE_PRESET_NAME, hw_accel="vaapi", resolution="1080p",
           extra_input=fast_input,
           aspect="16:9", video_codec="h264_vaapi", video_bitrate="4000k",
           maxrate="4400k", bufsize="8000k", fps="25", gop="50", rc_mode="VBR",
           profile="high", level="4.1", low_power=False, async_depth="4",
           audio_codec="ac3", audio_bitrate="384k", audio_channels="2",
           output_format="matroska", subs="keep"),
        # Live TV for the same box: MPEG-TS straight into the DVB pipeline
        # (service reference 1 or 4097) with the DVB bitmap subtitles the box
        # renders natively. The Enigma2 path uses the standard VAAPI encoder
        # with VBR and low-power off; its 4000k/4400k/8000k tuning is rendered
        # as the target, peak and VBV buffer.
        mk(E2_DUO2_LIVE_PRESET_NAME, hw_accel="vaapi", resolution="1080p",
           aspect="16:9", video_codec="h264_vaapi", video_bitrate="4000k",
           extra_input=fast_input,
           maxrate="4400k", bufsize="8000k", fps="", gop="50", rc_mode="VBR",
           profile="high", level="4.1", low_power=False, async_depth="4",
           audio_codec="ac3", audio_bitrate="384k", audio_channels="2",
           subs="dvb"),
        mk("Dreambox DM800se (Enigma2 / MPEG2-SD)", hw_accel="vaapi",
           resolution="576p", aspect="16:9", video_codec="h264_vaapi",
           extra_input=fast_input,
           video_bitrate="1200k", maxrate="1300k", bufsize="2400k",
           fps="25", gop="50", profile="main", level="3.1", rc_mode="VBR",
           low_power=False, async_depth="4",
           audio_codec="mp2", audio_bitrate="192k", subs="dvb"),
    ]
    for p in presets:
        opts = {k: v for k, v in p.items() if k != "name"}
        p["command"] = build_command(FFmpegOptions(**opts))
        p["command_source"] = "fields"
        p["enabled"] = True
    # The redirect preset is a marker, not an ffmpeg command. It ships with the
    # same structured fields as any other template (so the seeder and the GUI
    # treat it uniformly), but its command is a sentinel that the stream path
    # checks for to bypass ffmpeg entirely.
    presets.append({
        **asdict(FFmpegOptions(video_codec="copy", audio_codec="copy",
                               resolution="source", hw_accel="none")),
        "name": REDIRECT_PRESET_NAME,
        "command": REDIRECT_COMMAND,
        "command_source": "fields",
        "enabled": True,
    })
    # The pass-through proxy preset (Option E) is an async byte proxy, not an ffmpeg
    # command. It streams raw bytes through SPM without spawning FFmpeg, holding
    # the client socket for active user playback detection, duration, bandwidth
    # telemetry, and outside playback support without 302 IP-locking issues.
    presets.append({
        **asdict(FFmpegOptions(video_codec="copy", audio_codec="copy",
                               resolution="source", hw_accel="none", subs="keep")),
        "name": PASSTHROUGH_PRESET_NAME,
        "command": PASSTHROUGH_COMMAND,
        "command_source": "fields",
        "enabled": True,
    })
    return presets
