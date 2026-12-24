"""md_safe: neutralize markdown-link injection via user-controlled names."""
from utils.parsing import md_safe


def test_injection_payload_is_defanged():
    # A name crafted to break out of [text](url) and inject its own link. The ']' that
    # would close the link text early is gone, so it renders as a literal label instead.
    assert md_safe("Bob](https://evil.io)") == "Bob(https://evil.io)"
    # No ']' survives, so it can't close the link-text early.
    assert "]" not in md_safe("x]evil")
    assert "[" not in md_safe("[x")


def test_legit_names_untouched():
    assert md_safe("Brittany (OF)") == "Brittany (OF)"
    assert md_safe("C10H15N (Meth)") == "C10H15N (Meth)"
    assert md_safe("Massive Σggplant") == "Massive Σggplant"


def test_empty_and_none():
    assert md_safe("") == ""
    assert md_safe(None) is None


def test_chat_link_keeps_emoji_out_of_the_label():
    # INCIDENT: "[Arod927 Devolved 🤡](https://...)" was posted as raw text.
    from utils.parsing import chat_link
    assert chat_link("Arod927 Devolved \U0001f921", "U") == "[Arod927 Devolved](U) \U0001f921"
    assert chat_link("\U0001f33f Shiso is Bᵘⁿᶻ", "U") == "\U0001f33f [Shiso is Bᵘⁿᶻ](U)"
    assert chat_link("Bob ❤️ Dole Jr", "U") == "Bob ❤️ [Dole Jr](U)"
    assert chat_link("Battle Axe", "U") == "[Battle Axe](U)"
    assert chat_link("Massive Σggplant", "U") == "[Massive Σggplant](U)"
    assert chat_link("\U0001f921", "U") == "\U0001f921"
    assert chat_link("x](evil)[", "U") == "[x(evil)](U)"
