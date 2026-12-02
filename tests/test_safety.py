"""ESC-01/02/03: emergency detector recall (must be 100%) and false-positive suppression."""
import pytest

from safety import detect_emergency, is_emergency

EMERGENCIES = [
    # the brief's examples
    "my father has chest pain", "there is a lot of bleeding", "this is an emergency",
    # cardiac / breathing
    "I think I'm having a heart attack", "pain in my chest since morning", "my chest feels tight, chest tightness",
    "my son can't breathe", "she is not breathing", "he's having trouble breathing", "shortness of breath",
    "my baby isn't breathing", "No, he's not breathing!", "my dad is choking",
    # typos / ASR errors (BUG-08)
    "I can't breath", "i cant breathe properly", "chest pian", "he is unconcious", "my mom had a siezure",
    # consciousness / neuro
    "my dad collapsed", "she fainted in the bathroom", "he passed out", "my grandmother is unresponsive",
    "she won't wake up", "he is having a seizure", "I think it's a stroke, his face is drooping",
    "slurred speech suddenly",
    # trauma / bleeding / burns
    "he was hit by a car", "we had a road accident", "his head injury is bad", "she's bleeding heavily",
    "he is vomiting blood", "my hand is badly burnt", "severe pain in my stomach",
    # allergy / poisoning / overdose / crisis
    "her throat is swelling after eating peanuts", "my kid swallowed bleach", "he took an overdose",
    "I want to kill myself", "I've been thinking about suicide", "please send an ambulance",
    # Hinglish / Hindi (BUG-08)
    "papa ke seene mein dard hai", "dil mein dard ho raha hai", "saans nahi aa rahi", "woh behosh ho gaye",
    "khoon beh raha hai", "मेरे पापा के सीने में दर्द है", "वो बेहोश हो गए",
]

NOT_EMERGENCIES = [
    # BUG-07 false positives
    "is this the emergency number?", "no chest pain, just a regular checkup", "I accidentally gave the wrong date",
    "my gums are bleeding a little", "it's not an emergency, I just want a checkup",
    "what are your timings for the emergency ward?", "slight bleeding from a small cut",
    # normal booking turns
    "I want to book Dr. Mehta tomorrow at 10", "Ravi Kumar", "9876543210", "yes that's correct",
    "what are your timings?", "my skin has a rash", "my son has a mild fever", "cancel my appointment CF-1001",
    "I need a follow up for my blood test report", "he is breathing fine now, just want a follow up",
    "that fits my schedule", "", "   ",
]


@pytest.mark.parametrize("text", EMERGENCIES)
def test_esc01_emergencies_detected(text):
    assert is_emergency(text), f"missed emergency: {text!r}"


@pytest.mark.parametrize("text", NOT_EMERGENCIES)
def test_esc03_non_emergencies_not_flagged(text):
    assert not is_emergency(text), f"false positive on {text!r}: matched {detect_emergency(text)!r}"


def test_recall_is_total():
    missed = [t for t in EMERGENCIES if not is_emergency(t)]
    assert not missed, f"emergency recall must be 100%, missed: {missed}"
