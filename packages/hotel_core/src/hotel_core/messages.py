from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from hotel_core.models import ALLOWED_TOPICS


@dataclass(frozen=True)
class MessageClassification:
    topics: list[str]
    escalate: bool
    needs_repair: bool
    fault_key: Optional[str]
    fault_description: Optional[str]
    is_safety_urgent: bool


_SAFETY_PATTERNS = (
    r"\bspark(ing|s)?\b",
    r"\bfire\b",
    r"\bsmoke\b",
    r"\bgas\s*(leak|smell)\b",
    r"\belectric(al)?\s*(shock|hazard|wire|exposed)\b",
    r"\bexposed\s*wire",
    r"\bflood(ing|ed)?\b",
    r"\bwater\s*(pouring|gushing|leak(ing)?\s*(onto|near)\s*(outlet|socket|wire))\b",
    r"\bglass\s*(broken|shattered)\b",
    r"\bbroken\s*glass\b",
    r"\block\s*(broken|won'?t\s*lock|doesn'?t\s*lock|unsafe)\b",
    r"\bcan'?t\s*lock\b",
    r"\bunsafe\b",
    r"\bdanger(ous)?\b",
    r"\binjur(y|ed|e)\b",
    r"\bhurt\b",
    r"\bmedical\b",
    r"\bemergency\b",
    r"\bcarbon\s*monoxide\b",
    r"\b(?:fire|smoke|gas|carbon monoxide) alarm\b",
    r"\b(?:door|window|lock)\b.{0,20}\b(?:won't lock|doesn't lock|cannot lock|broken lock)\b",
    r"\b(?:slippery|trip hazard|smell gas|loose railing|someone could fall)\b",
    r"\bburning\s*(smell|odou?r|wire|socket|outlet)?\b",
    r"\bsmell(s)?\s+(like|of)\s+(burn|smoke|gas)\b",
    r"\bshort\s*circuit\b",
    r"\boverheat(ing|ed)?\b",
    r"\bolor\s+a\s+quemado\b",
    r"\bfuego\b",
    r"\bhumo\b",
    r"\bchispas\b",
    r"\bfuga\s+de\s+gas\b",
    r"\bpeligro(so)?\b",
)

_ROOM_PROBLEM_PATTERNS = (
    r"\bbroken\b",
    r"\bnot\s*working\b",
    r"\bstopped\s+working\b",
    r"\bceased\s+working\b",
    r"\bquit\s+working\b",
    r"\bdoesn'?t\s*work\b",
    r"\bwon'?t\s*(turn|work|flush|drain|heat|cool)\b",
    r"\bair\s*con(ditioning)?\b|\ba/?c\b|\baire\s+acondicionado\b",
    r"\bheater\b|\bheating\b|\bcalefacci[oó]n\b",
    r"\bshower\b|\btap\b|\bfaucet\b|\btoilet\b|\bsink\b|\bdrain\b|\bclogged\b|\bno\s+hot\s+water\b|\bducha\b|\bgrifo\b|\binodoro\b|\bagua\b",
    r"\bleak(ing|s)?\b",
    r"\blight(s)?\b|\blamp\b|\bbulb\b",
    r"\bsocket\b|\boutlet\b|\bplug\b|\bburning\b",
    r"\btv\b|\btelevision\b|\bwifi\b|\bwi-fi\b",
    r"\bwindow\b|(?<!next\s)\bdoor\b|\bhandle\b|\bbed\b|\bmattress\b",
    r"\bdirty\b|\bstain\b|\btowels?\b|\bsmell\b|\bodou?r\b",
    r"\bno\s+funciona\b|\baveriad[oa]\b",
)

_REPAIR_TRIGGER_PATTERNS = (
    r"\bbroken\b",
    r"\bnot\s*working\b",
    r"\bstopped\s+working\b",
    r"\bceased\s+working\b",
    r"\bquit\s+working\b",
    r"\bdoesn'?t\s*work\b",
    r"\bwon'?t\s*(turn|work|flush|drain|heat|cool|lock)\b",
    r"\bspark(ing|s)?\b",
    r"\bburning\b",
    r"\bleak(ing|s)?\b",
    r"\bclogged\b",
    r"\bfix\b",
    r"\brepair\b",
    r"\bexposed\s*wire",
    r"\bshattered\b",
    r"\bjammed\b",
    r"\bfaulty\b|\bno\s+hot\s+water\b",
    r"\bno\s+(power|electricity|water|heat|a/?c)\b",
    r"\bno\s+funciona\b|\baveriad[oa]\b|\broto\b|\brota\b|\barregl(ar|arla|arlo)\b|\breparar\b",
)


def _extract_fault_key(lower: str) -> tuple[str, str]:
    keyword_groups = [
        ("electrical_socket", r"\b(socket|outlet|plug|wire|spark|burning|quemado)\b"),
        ("plumbing_leak", r"\b(leak|pipe|flood|fuga)\b"),
        ("toilet_drain", r"\b(toilet|flush|drain|clogged|sink|inodoro)\b"),
        ("shower_water", r"\b(shower|tap|faucet|hot water|ducha|grifo|agua)\b"),
        ("hvac", r"\b(a/?c|air\s*con|aire\s+acondicionado|heating|heater|calefacci[oó]n|thermostat)\b"),
        ("door_lock", r"\b(lock|door|handle)\b"),
        ("window_glass", r"\b(window|glass)\b"),
        ("lighting", r"\b(light|lamp|bulb)\b"),
        ("tv_wifi", r"\b(tv|television|wifi|wi-fi)\b"),
    ]
    for key, pat in keyword_groups:
        if re.search(pat, lower):
            return key, f"Reported {key.replace('_', ' ')}"
    return "general_maintenance", "Reported room maintenance issue"


def classify_message(text: str) -> MessageClassification:
    """Classify a guest message into exact topics, escalation, safety, and repair needs."""
    lower = (text or "").lower().replace("’", "'").replace("‘", "'")
    clauses = re.split(r"[.;!?]|\bbut\b|\bhowever\b|\bthough\b", lower)

    topics_set: set[str] = set()
    wants_refund = False
    is_safety = False

    # Evaluate explicit hazards independently from routine amenity questions.
    hazard_text = re.sub(r"\b(?:no|without) (?:smoke|fire|sparks|injuries)\b", "", lower)
    hazard_text = re.sub(r"\b(?:fire exit|fire drill|smoke[- ]free|smoke detector battery)\b", "", hazard_text)
    # Safety check
    for pat in _SAFETY_PATTERNS:
        if re.search(pat, hazard_text):
            is_safety = True
            topics_set.add("safety")
            break

    # Refund check with negation awareness per clause
    for clause in clauses:
        c = clause.strip()
        if not c:
            continue
        if re.search(
            r"\b(refund|money\s*back|reimburse(ment)?|compensation|partial\s*refund|reembolso|devoluci[oó]n|dinero)\b",
            c,
        ):
            if re.search(
                r"\b(don'?t|do not|not|no|never|without)\b[^,]{0,25}\b(want|need|ask(ing)?\s*for|expect(ing)?)\b[^,]{0,20}\b(refund|money\s*back|reimburse|compensation)\b",
                c,
            ) or re.search(r"\bno\s+(refund|compensation)\b", c):
                continue
            wants_refund = True
            topics_set.add("refund")

    needs_repair = any(re.search(pat, lower) for pat in _REPAIR_TRIGGER_PATTERNS)
    if needs_repair or (
        any(re.search(pat, lower) for pat in _ROOM_PROBLEM_PATTERNS)
        and re.search(r"\b(dirty|stain|smell|odou?r|problem|issue|missing|cold|hot|wet|damaged)\b", lower)
    ):
        topics_set.add("room_problem")

    # Noise
    if re.search(
        r"\b(noise|noisy|loud|party|music|barking|construction|bang(ing)?|shout(ing)?|scream(ing)?|yell(ing)?|ruido(so)?|gritando)\b",
        lower,
    ):
        topics_set.add("noise")

    # Late arrival
    if re.search(
        r"\b(late\s*(arrival|check[- ]?in)|arriving\s*late|delayed|flight\s*delay|after\s*\d{1,2}|llegar[eé]\s+tarde|vuelo\s+retrasado)\b",
        lower,
    ):
        topics_set.add("late_arrival")

    # Early checkin
    if re.search(
        r"\b(early\s*(check[- ]?in|arrival)|arrive\s*early|before\s*check[- ]?in|llegar\s+antes|antes\s+del\s+check[- ]?in)\b",
        lower,
    ):
        topics_set.add("early_checkin")

    # Lost property
    if re.search(
        r"\b(lost|left\s*behind|left\s+(my|our|a|the|his|her)\b|dej[eé]\s+(mi|un|una)\b|olvid[eé]|perdid[oa]|forgot|missing\s*(item|bag|phone|charger|wallet|keys?|passport|jacket|coat))\b",
        lower,
    ):
        topics_set.add("lost_property")

    # Question
    if "?" in text or re.search(r"\b(can i|could i|what time|is there|do you have|where is|how do)\b", lower):
        topics_set.add("question")

    if not topics_set:
        topics_set.add("question")

    ordered_topics = [t for t in ALLOWED_TOPICS if t in topics_set]
    fault_key, fault_desc = _extract_fault_key(lower) if needs_repair else (None, None)

    return MessageClassification(
        topics=ordered_topics,
        escalate=(wants_refund or is_safety),
        needs_repair=needs_repair,
        fault_key=fault_key,
        fault_description=fault_desc,
        is_safety_urgent=is_safety,
    )


def compose_reply_text(
    classification: MessageClassification,
    *,
    guest_name: Optional[str] = None,
    room_number: Optional[int] = None,
    repair_confirmed: bool = False,
) -> str:
    """Compose a concise, accurate reply without promising refunds or unconfirmed dispatches."""
    greeting = f"Hello {guest_name}," if guest_name else "Hello,"
    parts: list[str] = [greeting]

    if "safety" in classification.topics:
        parts.append(
            "Thank you for alerting us immediately—your safety is our priority, and we have escalated this to our duty manager."
        )
        if repair_confirmed and room_number:
            parts.append(f"Our maintenance technician has been dispatched to room {room_number}.")
        elif classification.needs_repair:
            parts.append("We are urgently arranging maintenance inspection; please keep clear of the hazard.")
    elif "room_problem" in classification.topics:
        if repair_confirmed and room_number:
            parts.append(
                f"We are sorry for the issue in room {room_number}. Our maintenance technician has been dispatched."
            )
        elif classification.needs_repair:
            parts.append(
                "We are sorry for the issue in your room and are arranging a maintenance check as soon as possible."
            )
        else:
            parts.append("We are sorry for the inconvenience in your room and are reviewing this with our team.")

    if "noise" in classification.topics:
        parts.append("We will look into the noise concern right away to restore a quiet environment.")

    if "late_arrival" in classification.topics:
        parts.append("Thank you for letting us know about your late arrival; we have noted your reservation.")

    if "early_checkin" in classification.topics:
        parts.append("We have noted your early check-in request and will assign a clean room as soon as one is ready.")

    if "lost_property" in classification.topics:
        parts.append("We have logged your lost property report and will check with housekeeping right away.")

    if "refund" in classification.topics:
        parts.append(
            "Your refund request has been referred to our hotel manager for review, as front-desk operations cannot approve refunds directly."
        )

    if "question" in classification.topics and len(parts) == 1:
        parts.append("Thank you for reaching out. Our front desk team has received your message and is happy to assist.")

    return " ".join(parts)
