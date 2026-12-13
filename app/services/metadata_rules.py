"""
YouTube metadata limits, Shorts eligibility and pre-publish policy checks.

There is no API for "shadow bans". What the app can do is keep uploads inside
YouTube's documented limits and warn about patterns its policies penalise.
"""

from __future__ import annotations

import re
from typing import Iterable, List, Optional

TITLE_MAX = 100
DESCRIPTION_MAX_BYTES = 5000
TAGS_MAX_CHARS = 500
SHORTS_MAX_SECONDS = 180
# YouTube ignores every hashtag on a video that carries more than 60.
HASHTAG_HARD_LIMIT = 60
HASHTAG_SOFT_LIMIT = 15
UPLOADS_PER_DAY_DEFAULT = 100  # videos.insert calls per Google Cloud project


def clean_title(title: Optional[str]) -> str:
    text = re.sub(r"[<>]", "", title or "").strip()
    return text[:TITLE_MAX].strip() or "Untitled Video"


def clean_description(description: Optional[str]) -> str:
    text = re.sub(r"[<>]", "", description or "")
    encoded = text.encode("utf-8")
    if len(encoded) > DESCRIPTION_MAX_BYTES:
        text = encoded[:DESCRIPTION_MAX_BYTES].decode("utf-8", "ignore")
    return text


def clean_tags(tags: Iterable[str]) -> List[str]:
    """Keep tags within YouTube's 500-character total (quotes and commas count)."""
    result: List[str] = []
    seen = set()
    used = 0
    for tag in tags or []:
        tag = re.sub(r"[<>,]", "", str(tag)).strip()
        if not tag or tag.lower() in seen:
            continue
        cost = len(tag) + (2 if " " in tag else 0) + (1 if result else 0)
        if used + cost > TAGS_MAX_CHARS:
            continue
        seen.add(tag.lower())
        result.append(tag)
        used += cost
    return result


def short_problem(width: Optional[int], height: Optional[int], duration: Optional[float]) -> Optional[str]:
    """Why this video would not be a Short, or None if it qualifies."""
    if not width or not height or not duration:
        return "Its size and length are unknown."
    if width > height:
        return f"It is horizontal ({width}x{height}); Shorts must be vertical or square."
    if duration > SHORTS_MAX_SECONDS:
        return f"It is {int(duration)} seconds long; Shorts can be at most 3 minutes."
    return None


def check_text(title: str, description: str, tags: List[str]) -> List[str]:
    """Warnings about metadata that hurts reach or breaks limits."""
    warnings = []
    if len(title or "") > TITLE_MAX:
        warnings.append(f"Title is over {TITLE_MAX} characters and will be cut.")
    if re.search(r"[<>]", f"{title}{description}"):
        warnings.append("The characters < and > are not allowed and will be removed.")
    letters = [c for c in (title or "") if c.isalpha()]
    if len(letters) > 12 and sum(c.isupper() for c in letters) / len(letters) > 0.7:
        warnings.append("Title is mostly capital letters, which reads as clickbait.")
    hashtags = re.findall(r"(?<!\w)#\w+", f"{title} {description}")
    if len(hashtags) > HASHTAG_HARD_LIMIT:
        warnings.append(f"More than {HASHTAG_HARD_LIMIT} hashtags: YouTube will ignore all of them.")
    elif len(hashtags) > HASHTAG_SOFT_LIMIT:
        warnings.append(f"{len(hashtags)} hashtags looks like spam; 3 to 5 relevant ones are enough.")
    if len(tags) != len(clean_tags(tags)):
        warnings.append("Some tags are repeated or exceed the 500-character total and will be dropped.")
    return warnings
