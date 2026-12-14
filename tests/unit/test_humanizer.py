import asyncio
import io
import zipfile

from src import humanizer as hz

SLOP = (
    "In today's fast-paced digital landscape, it's important to note that businesses must leverage "
    "cutting-edge tools. Furthermore, AI plays a crucial role in growth — a testament to innovation. "
    "Let's delve into the 3 key benefits, which cost $4,500 per year. Visit https://example.com for more."
)


def test_scan_finds_the_tells():
    names = {p.name for p in hz.scan(SLOP)}
    assert {"landscape", "important_to_note", "buzzwords", "transitions", "crucial_role", "tapestry",
            "delve", "em_dash"} <= names
    assert hz.scan("we went to the shop and got some bread, then came home.") == []


def test_slop_score_drops_for_plain_text():
    assert hz.slop_score(SLOP) > 10
    assert hz.slop_score("we went to the shop and got bread. it was cold out.") == 0


def test_check_guards_numbers_links_and_length():
    assert hz.check(SLOP, None) == "it was empty."
    assert "4,500" in hz.check(SLOP, SLOP.replace("4,500", "4500"))
    assert "link" in hz.check(SLOP, SLOP.replace("https://example.com", "the site"))
    assert "dropped" in hz.check(SLOP, "3 4,500 https://example.com")
    assert hz.check(SLOP, SLOP) is None


def test_polish_removes_mechanical_tells():
    out = hz.polish(
        "Here's the rewritten text:\nCertainly! Here you go.\nWe utilize it — in order to win. "
        "It is important to note that 2020–2021 was “good”.\nI hope this helps!"
    )
    assert out == 'We use it, to win. 2020-2021 was "good".'


def test_chunking_keeps_everything():
    text = "\n\n".join(f"Paragraph {i}. " + "word " * 120 for i in range(10))
    chunks = hz.chunk_text(text, size=1000)
    assert all(len(c) <= 1000 for c in chunks)
    assert "".join(chunks).replace("\n", "").replace(" ", "") == text.replace("\n", "").replace(" ", "")


def test_docx_text_extraction():
    xml = ('<w:document><w:body><w:p><w:r><w:t>Hello</w:t></w:r><w:r><w:t xml:space="preserve"> world'
           '</w:t></w:r></w:p><w:p><w:r><w:t>Tom &amp; Jerry</w:t></w:r></w:p></w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
    assert hz.docx_to_text(buf.getvalue()) == "Hello world\n\nTom & Jerry"


def test_chunk_falls_back_to_original_when_rewrite_loses_facts(monkeypatch):
    calls = []

    async def fake(chunk, problems, examples, **kwargs):
        calls.append(kwargs.get("feedback", ""))
        return "a short rewrite with no numbers"

    monkeypatch.setattr(hz, "fetch_humanized_text", fake)
    text, rewritten = asyncio.run(hz.humanize_chunk(SLOP))
    assert not rewritten and len(calls) == 2 and "numbers" in calls[1]
    assert "4,500" in text and "https://example.com" in text


def test_chunk_uses_good_rewrite(monkeypatch):
    good = ("Businesses need newer tools now. AI helps them grow, which shows how fast things move. "
            "Here are the 3 main benefits, at $4,500 a year. More at https://example.com, if you want "
            "the full list and some detail on each one.")

    async def fake(chunk, problems, examples, **kwargs):
        assert any("delve" in p for p in problems)
        return good

    monkeypatch.setattr(hz, "fetch_humanized_text", fake)
    assert asyncio.run(hz.humanize_chunk(SLOP)) == (good, True)
