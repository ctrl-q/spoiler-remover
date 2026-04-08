# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "assemblyai==0.43.1",
#     "httpx[socks]",
#     "openai==1.101.0",
# ]
# ///
import logging
import os
import re
import shutil
import subprocess
import sys
from datetime import timedelta
from tempfile import mkstemp
from typing import Iterable

import assemblyai as aai
from openai import DefaultHttpxClient, OpenAI

logging.basicConfig(
    format="{asctime} [{levelname}] {name}: {message}",
    style="{",
)
logger = logging.getLogger(__name__)
logger.setLevel(os.getenv("LOGLEVEL", "INFO"))


def to_wav(video_path: str) -> str:
    fd, temp_file = mkstemp(suffix=".wav")
    os.close(fd)
    logger.info(f"Converting {video_path} to {temp_file}")
    subprocess.run(["ffmpeg", "-i", video_path, "-y", temp_file], check=True)
    return temp_file


def get_spoiler_ids(
    full_transcript: str,
    team1: str,
    team2: str,
    other_match_team1: str | None,
    other_match_team2: str | None,
    third_match_team1: str | None = None,
    third_match_team2: str | None = None,
) -> Iterable[int]:
    logger.info(f"Getting spoiler IDs")

    message = (
        OpenAI(http_client=DefaultHttpxClient(trust_env=False))
        .chat.completions.create(
            model=os.environ["OPENAI_MODEL"],
            messages=[
                {
                    "role": "user",
                    "content": f"Here is an SRT of a soccer match between {team1} and {team2} Return the IDs of all the sentences where the commentators are talking about {(f'the match between {other_match_team1} and {other_match_team2}') if (other_match_team1 and other_match_team2) else '_other current matches_'} {(f'or the match between {third_match_team1} and {third_match_team2}' if (third_match_team1 and third_match_team2) else '')}. Do not worry about past or future matches. Output only one ID per line. Output the IDs only!\n\n## SRT\n\n{full_transcript}",
                }
            ],
        )
        .choices[0]
        .message.content
    )
    if message:
        for line in message.split("\n"):
            for line in line.split(","):
                line = line.replace(" ", "")
                if line.isdigit():
                    yield int(line)


def to_timestamps(
    spoiler_ids: Iterable[int], transcript: str
) -> Iterable[tuple[int, int]]:
    def to_seconds(time: str) -> int:
        hours, minutes, seconds_and_millis = time.split(":")
        seconds, _ = seconds_and_millis.split(",")
        return int(hours) * 3600 + int(minutes) * 60 + int(seconds)

    lines = transcript.split("\n")
    # Add the previous and next transcript just to mute any context around the spoiler
    all_spoiler_ids = sum([[id_, id_ + 1, id_ - 1] for id_ in spoiler_ids], list[int]())
    all_spoiler_ids = sorted(set(all_spoiler_ids))
    while all_spoiler_ids:
        next_spoiler_id = all_spoiler_ids.pop(0)
        _spoiler_id, timestamp, *_ = lines[lines.index(str(next_spoiler_id)) :]
        start, end = map(to_seconds, timestamp.split(" --> "))
        # round milliseconds down for start and up for end
        yield start - 1, end + 1


def to_timecode(milliseconds: int) -> str:
    formatted_timestamp = str(timedelta(milliseconds=milliseconds))
    zero_padded = re.sub(r"^(\d):", r"0\1:", formatted_timestamp)
    dots_replaced = zero_padded.replace(".", ",")
    milliseconds_trimmed = re.sub(r"(,\d{3}).*", r"\1", dots_replaced)
    return milliseconds_trimmed


def to_srt(wav_path: str) -> str:
    logger.info(f"Getting transcript for {wav_path}")
    paragraphs = (
        aai.Transcriber(client=aai.Client(settings=aai.Settings(http_timeout=300)))
        .transcribe(wav_path)
        .get_paragraphs()
    )
    return "\n\n".join(
        f"{i + 1}\n{to_timecode(paragraph.start)} --> {to_timecode(paragraph.end)}\n{paragraph.text}"
        for i, paragraph in enumerate(paragraphs)
    )


def mute_spoilers(video_path: str, spoiler_srt: str) -> str:
    def to_seconds(time: str) -> int:
        hours, minutes, seconds_and_millis = time.split(":")
        if "," in seconds_and_millis:
            seconds, _ = seconds_and_millis.split(",")
        else:
            seconds = seconds_and_millis
        return int(hours) * 3600 + int(minutes) * 60 + int(seconds)

    logger.info("Muting spoilers")
    mute_filters = list[str]()
    for line in spoiler_srt.splitlines():
        if " --> " in line:
            start, end = map(to_seconds, line.split(" --> "))
            mute_filters.append(f"volume=enable='between(t,{start},{end})':volume=0")

    video_file_name, ext = os.path.splitext(video_path)
    output_path = f"{video_file_name}.unspoiled{ext}"

    subprocess.run(
        [
            "ffmpeg",
            "-i",
            video_path,
            "-af",
            ",".join(mute_filters),
            "-c:v",
            "copy",
            "-y",
            output_path,
        ],
        check=True,
    )
    return output_path


def keep_spoilers_only(
    spoiler_ids: Iterable[int], transcript: str, video_path: str
) -> str:
    srt = ""
    lines = transcript.split("\n")
    # Add the previous and next transcript just to mute any context around the spoiler
    all_spoiler_ids = sum([[id_, id_ + 1, id_ - 1] for id_ in spoiler_ids], list[int]())
    all_spoiler_ids = sorted(set(all_spoiler_ids))
    while all_spoiler_ids:
        next_spoiler_id = all_spoiler_ids.pop(0)
        spoiler_id, timestamp, *_ = lines[lines.index(str(next_spoiler_id)) :]
        srt += spoiler_id + "\n" + timestamp + "\n" + "[SPOILER]" + "\n\n"
    video_file_name, _ = os.path.splitext(video_path)
    with open(f"{video_file_name}.srt", "w") as f:
        f.write(srt)
    return srt


def main(
    video_path: str,
    team1: str,
    team2: str,
    other_match_team1: str | None = None,
    other_match_team2: str | None = None,
    third_match_team1: str | None = None,
    third_match_team2: str | None = None,
):
    wav_path = to_wav(video_path)
    try:
        srt = to_srt(wav_path)
        spoiler_ids = sorted(
            get_spoiler_ids(srt, team1, team2, other_match_team1, other_match_team2, third_match_team1, third_match_team2)
        )
        spoiler_srt = keep_spoilers_only(spoiler_ids, srt, video_path)
        if spoiler_srt:
            mute_spoilers(video_path, spoiler_srt)
        else:
            video_file_name, ext = os.path.splitext(video_path)
            output_path = f"{video_file_name}.unspoiled{ext}"
            shutil.copy(video_path, output_path)

    finally:
        os.unlink(wav_path)


if __name__ == "__main__":
    main(*sys.argv[1:8])
