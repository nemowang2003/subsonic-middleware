"""Convert NetEase LRC lyrics to the OpenSubsonic response format."""

import re

TIMESTAMP = re.compile(r"\[([0-9]{1,6}):([0-5][0-9])(?:[.:]([0-9]{1,3}))?\]")
METADATA = re.compile(r"\[([a-z]+):([^\]]*)\]", re.IGNORECASE)


def structured_lyrics(lrc):
    synced_lines = []
    plain_lines = []
    offset = None
    for row in lrc.lstrip("\ufeff").splitlines():
        row = row.strip()
        if not row:
            continue
        if tag := METADATA.fullmatch(row):
            if tag[1].lower() == "offset" and re.fullmatch(r"[+-]?[0-9]{1,9}", tag[2].strip()):
                offset = int(tag[2])
            continue

        timestamps = []
        while match := TIMESTAMP.match(row):
            minutes, seconds, fraction = match.groups(default="")
            start = (int(minutes) * 60 + int(seconds)) * 1000 + int(fraction.ljust(3, "0"))
            timestamps.append(start)
            row = row[match.end():].lstrip()
        if timestamps:
            synced_lines.extend({"start": start, "value": row} for start in timestamps)
        else:
            plain_lines.append({"value": row})

    if any(line["value"] for line in synced_lines):
        synced_lines.sort(key=lambda line: line["start"])
        lyrics = {"lang": "und", "synced": True, "line": synced_lines}
        if offset is not None:
            lyrics["offset"] = offset
        return [lyrics]
    if plain_lines:
        return [{"lang": "und", "synced": False, "line": plain_lines}]
    return []
