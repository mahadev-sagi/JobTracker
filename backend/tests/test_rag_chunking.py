import pytest
from src.rag.chunking import chunk_text, clean_email_body


def test_empty_and_whitespace():
    assert chunk_text("") == []
    assert chunk_text("  \n\n \t\n") == []


def test_invalid_target():
    with pytest.raises(ValueError):
        chunk_text("x", target=0)


def test_short_text_single_chunk():
    assert chunk_text("Hello there.") == ["Hello there."]


def test_paragraphs_packed_up_to_target():
    paras = ["word " * 40 for _ in range(10)]  # ~200 chars each
    text = "\n\n".join(p.strip() for p in paras)
    chunks = chunk_text(text, target=500, overlap=0)
    assert len(chunks) > 1
    assert all(c.strip() and len(c) <= 500 for c in chunks)
    # without overlap nothing is lost
    assert sum(c.count("word") for c in chunks) == 400


def test_long_paragraph_split_on_sentences_with_overlap():
    sentences = [f"Sentence number {i} is here." for i in range(60)]
    chunks = chunk_text(" ".join(sentences), target=300, overlap=60)
    assert len(chunks) > 3
    for prev, cur in zip(chunks, chunks[1:], strict=False):
        tail = cur.split("\n\n")[0]
        assert tail in prev  # overlap taken from the previous chunk
        assert 0 < len(tail) <= 60
    assert all(len(c) <= 300 + 60 + 2 for c in chunks)
    # no mid-sentence cut: every chunk ends at a sentence end
    assert all(c.endswith(".") for c in chunks)


def test_unbroken_text_hard_split():
    chunks = chunk_text("x" * 2000, target=800, overlap=100)
    assert all(c for c in chunks)
    assert len(chunks) >= 3


def test_no_empty_chunks_with_ragged_input():
    text = "\n\n\n\nA\n\n   \n\nB " + "c" * 900 + "\n\n"
    assert all(c.strip() for c in chunk_text(text, target=100, overlap=20))


GMAIL_REPLY = """Hi Sam,

Thanks for applying. We would like to schedule a call on Tuesday.

Best,
Pat

On Mon, Mar 3, 2025 at 9:14 AM Sam Lee <sam@example.com> wrote:
> I applied for the Backend role.
> Looking forward to hearing from you.
"""

GMAIL_WRAPPED = """Sounds good, see you then.

On Tue, Mar 4, 2025 at 10:00 AM Recruiting Team at Acme Corporation
<recruiting@acme.example.com> wrote:

> Please confirm.
"""

OUTLOOK_REPLY = """Thank you, we received your application.

From: Sam Lee <sam@example.com>
Sent: Monday, March 3, 2025 9:14 AM
To: Recruiting <jobs@acme.example.com>
Subject: Backend Engineer

I applied for the role.
"""

OUTLOOK_ORIGINAL = """Interview confirmed for Friday.

-----Original Message-----
From: Sam
Sent: yesterday
Body that must go
"""

SIGNATURE = """We have decided to move forward with other candidates.

--
Pat Recruiter
Acme Inc.
"""


def test_gmail_reply_stripped():
    out = clean_email_body(GMAIL_REPLY)
    assert "schedule a call on Tuesday" in out
    assert "wrote:" not in out and "applied for" not in out and ">" not in out


def test_gmail_wrapped_attribution():
    assert clean_email_body(GMAIL_WRAPPED) == "Sounds good, see you then."


def test_outlook_header_block_stripped():
    assert clean_email_body(OUTLOOK_REPLY) == "Thank you, we received your application."


def test_original_message_stripped():
    assert clean_email_body(OUTLOOK_ORIGINAL) == "Interview confirmed for Friday."


def test_signature_and_mobile_stripped():
    assert clean_email_body(SIGNATURE).endswith("other candidates.")
    assert "Pat" not in clean_email_body(SIGNATURE)
    assert clean_email_body("Yes!\n\nSent from my iPhone") == "Yes!"


def test_plain_mention_of_on_kept():
    text = "On Monday we will call you.\nFrom: the team, thanks."
    assert clean_email_body(text) == text


def test_crlf_handled():
    assert clean_email_body("Hi\r\n\r\n> quoted\r\nBye") == "Hi\n\nBye"
