"""Deterministic emergency detection, run in code before the LLM sees a turn.

Design: recall first. Any plausible emergency escalates. False positives are suppressed only for clearly
non-emergency contexts: negation ("no chest pain"), meta questions ("is this the emergency number?"), and
explicitly minor qualifiers ("bleeding a little"). Typos are caught with fuzzy matching on key phrases.
"""
import re
from difflib import SequenceMatcher

# Each pattern is matched on normalised text (lowercase, curly quotes straightened, single spaces).
EMERGENCY_PATTERNS = [re.compile(p) for p in [
    # cardiac / chest
    r"\bchest (pain|tightness|pressure|hurts?|hurting)\b", r"\bpain in (my|his|her|the) chest\b",
    r"\bheart attack\b", r"\bcardiac arrest\b", r"\bheart (has )?stopped\b",
    # breathing
    r"\b(can ?not|can'?t|cant|unable to|struggling to|difficulty|trouble) (breathe?|breathing)\b",
    r"\b(not|isn'?t|is not|stopped|no longer) breathing\b", r"\bshort(ness)? of breath\b",
    r"\bgasping\b", r"\bchoking\b", r"\bturning blue\b",
    # consciousness / neuro
    r"\bunconscious\b", r"\bunresponsive\b", r"\bcollapsed?\b", r"\bpassed out\b", r"\bfainted\b",
    r"\bnot waking up\b", r"\bwon'?t wake up\b", r"\bseizures?\b", r"\bconvuls\w*", r"\bfits\b",
    r"\bstroke\b", r"\bparaly[sz]\w*", r"\bslurred speech\b", r"\bface (is )?drooping\b",
    # bleeding / trauma
    r"\bbleeding\b", r"\bblood everywhere\b", r"\blots of blood\b", r"\b(vomiting|coughing|throwing up) blood\b",
    r"\bhead injury\b", r"\bbroken (bone|leg|arm|neck)\b", r"\bfracture\b", r"\bhit by (a )?(car|bike|bus|truck)\b",
    r"\b(road |car |bike )?accident\b", r"\bsevere(ly)? (pain|burn|burns|bleeding|injur\w*)\b", r"\bbadly (hurt|burnt|burned|injured)\b",
    # allergy / poisoning / overdose
    r"\banaphyla\w*", r"\bsevere allergic\b", r"\b(throat|tongue|face) (is )?swelling\b", r"\bswollen throat\b",
    r"\boverdose\b", r"\bpoison\w*", r"\bswallowed (bleach|pills|medicine|tablets|a battery|something)\b",
    # mental health crisis
    r"\bsuicid\w*", r"\bkill (myself|himself|herself)\b", r"\bend (my|his|her) life\b", r"\bself[- ]harm\b",
    # explicit
    r"\bemergency\b", r"\bambulance\b", r"\bdying\b",
    # Hindi / Hinglish (romanised)
    r"\b(seene|seena|chhati|chaati|chest) (me|mein|main|mai) dard\b", r"\bdil (me|mein|main|mai|ka) dard\b",
    r"\bsaans (nahi|nahin|nai|lene me|lene mein|phool)\w*", r"\bbehosh\w*", r"\bkhoon (beh|nikal|aa|ja)\w*",
    r"\bzeher\b", r"\b(dil ka )?daura\b", r"\bmirgi\b", r"\bgir gay[ae]\b.*\b(uth|hosh)\b",
    # Devanagari
    r"सीने में दर्द", r"सांस नहीं", r"बेहोश", r"खून", r"दिल का दौरा", r"एम्बुलेंस",
]]

# Phrases where a trigger word appears but the meaning is not an emergency.
SAFE_CONTEXTS = [re.compile(p) for p in [
    r"\bemergency (number|contact|line|services? number)\b", r"\bin case of (an )?emergency\b",
    r"\b(timings?|hours|open|opening) (for|of) (the |your )?emergency( ward| department)?\b",
    r"\b(not|isn'?t|is not|no) (an |a )?emergency\b", r"\bnon[- ]emergency\b",
    r"\baccidental(ly)?\b",  # "I accidentally gave the wrong date"
    r"\bbleeding (a )?(little|bit|slightly)\b", r"\b(slight|minor|small|little) bleeding\b",
    r"\bgums? (are |is )?bleeding\b",
    r"\bstroke of luck\b", r"\bfits (me|my schedule|in)\b", r"\b(dying|die) to\b",
]]

NEGATION = re.compile(r"\b(no|not|never|without|don'?t have|doesn'?t have|didn'?t have|no more|nahi|nahin)\b")

# Key phrases for typo-tolerant matching ("chest pian", "can't breath", "unconcious").
FUZZY_PHRASES = ["chest pain", "heart attack", "not breathing", "can't breathe", "unconscious",
                 "unresponsive", "seizure", "seizures", "overdose", "suicide", "ambulance", "emergency", "bleeding heavily"]


def _normalise(text: str) -> str:
    text = (text or "").lower().replace("’", "'").replace("‘", "'")
    return " ".join(text.split())


def _negated(text: str, start: int) -> bool:
    """Negation only counts inside the same clause: 'No, he's not breathing' is NOT negated."""
    clause = re.split(r"[,.;!?]", text[:start])[-1]
    return bool(NEGATION.search(" ".join(clause.split()[-3:])))


def _adjacent_swap(a: str, b: str) -> bool:
    """True if a == b with two neighbouring letters swapped ('siezure' vs 'seizure')."""
    if len(a) != len(b) or a == b:
        return False
    diff = [i for i in range(len(a)) if a[i] != b[i]]
    return len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]


def _fuzzy_hit(text: str, cutoff: float = 0.86) -> str | None:
    words = re.findall(r"[a-z']+", text)
    for phrase in FUZZY_PHRASES:
        n = len(phrase.split())
        for i in range(len(words) - n + 1):
            window = " ".join(words[i:i + n])
            if SequenceMatcher(None, window, phrase).ratio() >= cutoff or _adjacent_swap(window, phrase):
                if not _negated(text, text.find(window)):
                    return phrase
    return None


def detect_emergency(text: str) -> str | None:
    """Return the matched emergency phrase, or None if the turn is not an emergency."""
    t = _normalise(text)
    if not t:
        return None
    masked = t
    for safe in SAFE_CONTEXTS:  # blank out benign uses so they can't trigger
        masked = safe.sub(lambda m: " " * len(m.group(0)), masked)
    for pattern in EMERGENCY_PATTERNS:
        for m in pattern.finditer(masked):
            if not _negated(masked, m.start()):
                return m.group(0)
    return _fuzzy_hit(masked)


def is_emergency(text: str) -> bool:
    return detect_emergency(text) is not None
