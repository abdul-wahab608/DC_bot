"""/humanize: rewrite AI-sounding text so it reads like a person wrote it.

Pipeline per chunk:
  1. scan()     - local pattern library finds the AI tells actually present (the "local RAG": only the
                  matching rules and before/after examples are sent to the model, nothing else)
  2. Gemini     - rewrites the chunk with those targeted instructions
  3. check()    - guardrails: numbers, links and length must survive, no chatbot preamble.
                  One retry with the failure reason; if it still fails, the chunk keeps its original wording
  4. polish()   - deterministic cleanup of tells the model left behind (em dashes, curly quotes, filler phrases)
"""

import asyncio
import html
import io
import re
import statistics
import zipfile
from dataclasses import dataclass

import discord
from discord import app_commands

try:
    from api_helpers import fetch_humanized_text
    from logging_config import get_logger
except ImportError:
    from .api_helpers import fetch_humanized_text
    from .logging_config import get_logger

logger = get_logger(__name__)

MAX_INPUT_CHARS = 12000
MAX_FILE_BYTES = 300_000
CHUNK_CHARS = 1800
_CONCURRENT_CHUNKS = 2


@dataclass(frozen=True)
class Pattern:
    name: str
    regex: re.Pattern
    advice: str
    example: tuple[str, str] | None = None


def _p(name: str, pattern: str, advice: str, example: tuple[str, str] | None = None) -> Pattern:
    return Pattern(name, re.compile(pattern, re.IGNORECASE | re.MULTILINE), advice, example)


# The pattern library. Each entry: what to look for, what to tell the model, and one human before/after.
PATTERNS: list[Pattern] = [
    _p("delve", r"\bdelv(e|es|ed|ing)\b", "Replace 'delve' with plain words (look at, get into, dig into).",
       ("Let's delve into the results.", "Here's what the results show.")),
    _p("landscape", r"\b(ever[- ]evolving|fast[- ]paced|rapidly changing|digital) (landscape|world|age|era)\b|"
       r"\bin today'?s (world|age|era|society)\b",
       "Cut the 'in today's fast-paced world' scene-setting. Start with the actual point.",
       ("In today's fast-paced digital landscape, security matters.", "Security matters more than it used to.")),
    _p("tapestry", r"\b(tapestry|realm|testament to|beacon|symphony|treasure trove|cornerstone)\b",
       "Remove decorative metaphors (tapestry, realm, testament to, beacon, cornerstone). Say it literally.",
       ("The festival is a testament to the city's rich tapestry of cultures.",
        "The festival shows how many cultures live in the city.")),
    _p("buzzwords", r"\b(leverag(e|es|ed|ing)|utiliz(e|es|ed|ing)|utilis(e|es|ed|ing)|facilitat(e|es|ed|ing)|"
       r"seamless(ly)?|robust|cutting[- ]edge|game[- ]chang(er|ing)|synerg(y|ies)|empower(s|ed|ing)?|"
       r"streamlin(e|es|ed|ing)|holistic|paradigm|innovative|pivotal|unparalleled)\b",
       "Swap corporate buzzwords for plain words (use, help, smooth, strong, new, key).",
       ("We leverage cutting-edge tools to streamline workflows.", "We use newer tools so the work goes faster.")),
    _p("journey", r"\b(embark(s|ed|ing)? on|navigat(e|es|ed|ing) the (complexities|challenges|world)|"
       r"unlock(s|ed|ing)? (the|your) (potential|power)|journey)\b",
       "Drop the 'embark on a journey / unlock potential / navigate complexities' framing.",
       ("Embark on a journey to unlock your full potential.", "Start getting better at it.")),
    _p("important_to_note", r"\b(it'?s|it is) (important|worth|crucial|essential) (to note|noting|to remember|to "
       r"understand) that\b|\bit should be noted that\b",
       "Delete 'it's important to note that' and just state the point.",
       ("It's important to note that the deadline is Friday.", "The deadline is Friday.")),
    _p("crucial_role", r"\bplays? an? (crucial|vital|pivotal|key|significant|important) role\b",
       "Replace 'plays a crucial role in' with what it actually does.",
       ("Sleep plays a crucial role in memory.", "Sleep helps you remember things.")),
    _p("transitions", r"(^|[.!?]\s+)(moreover|furthermore|additionally|in addition|consequently|thus|hence),",
       "Don't start sentences with Moreover / Furthermore / Additionally. Join the ideas naturally or just start.",
       ("Furthermore, the app is free.", "The app is also free.")),
    _p("conclusion", r"(^|\n)\s*(in conclusion|in summary|to sum up|overall|ultimately|all in all),",
       "Remove the 'In conclusion,' signpost. End on the last real point.",
       ("In conclusion, the plan works.", "So the plan works.")),
    _p("not_only", r"\bnot only\b.{1,80}\bbut also\b|\b(it'?s|it is|this is) not (just|only|merely) .{1,60}, "
       r"(it'?s|it is|but)\b",
       "Rewrite 'not only X but also Y' and 'it's not just X, it's Y' as a direct statement.",
       ("It's not just a tool, it's a revolution.", "It's a useful tool.")),
    _p("chatbot", r"^\s*(certainly|absolutely|of course|great question|sure)[!,.]|\bI hope this helps\b|"
       r"\b(let me know|feel free to (ask|reach out))\b|\bas an ai\b",
       "Remove chatbot leftovers (Certainly!, I hope this helps, feel free to ask)."),
    _p("hedging", r"\b(arguably|it can be argued that|in many ways|to some extent|generally speaking|"
       r"it is (widely|generally) (believed|accepted))\b",
       "Cut vague hedging. Commit to the claim or drop it."),
    _p("vague_intensifiers", r"\b(truly|incredibly|remarkably|profoundly|immensely|significantly|"
       r"vibrant|bustling|nestled|intricate|meticulous(ly)?)\b",
       "Cut empty intensifiers and travel-brochure adjectives (truly, vibrant, bustling, nestled, meticulous)."),
    _p("em_dash", r"—|\s--\s", "Replace em dashes with commas, full stops or brackets."),
]

_FILLER_SWAPS = [
    (r"\bin order to\b", "to"),
    (r"\bdue to the fact that\b", "because"),
    (r"\bat this point in time\b", "now"),
    (r"\ba (wide|vast) (range|array|variety) of\b", "many"),
    (r"\ba myriad of\b", "many"),
    (r"\butiliz(e|es|ed|ing)\b", None),
    (r"\b(it'?s|it is) (important|worth|crucial|essential) (to note|noting) that\s+", ""),
    (r"\bit should be noted that\s+", ""),
]
_UTILIZE = {"e": "use", "es": "uses", "ed": "used", "ing": "using"}
_CHATBOT_LINES = re.compile(
    r"^\s*(certainly|absolutely|of course|sure|great question)[!,.].*$|"
    r"^.*\b(I hope this helps|feel free to (ask|reach out)|let me know if you (need|have|want))\b.*$",
    re.IGNORECASE | re.MULTILINE,
)
_PREAMBLE = re.compile(r"^\s*(here(?:'s| is) (the|a|your) (rewritten|revised|humani[sz]ed)[^\n]*|"
                       r"(rewritten|revised) (text|version):?)\s*\n", re.IGNORECASE)
_NUMBER = re.compile(r"\d+(?:[.,:/]\d+)*")
_URL = re.compile(r"https?://[^\s<>\"')\]]*[^\s<>\"')\].,;:!?]")  # trailing punctuation isn't part of the link
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def scan(text: str) -> list[Pattern]:
    """Library patterns present in text, plus a synthetic one when sentence lengths are too uniform."""
    hits = [p for p in PATTERNS if p.regex.search(text)]
    if _too_uniform(text):
        hits.append(Pattern("uniform", re.compile("$^"),
                            "Sentences are all about the same length. Mix short punchy ones with longer ones."))
    return hits


def _too_uniform(text: str) -> bool:
    lengths = [len(s.split()) for s in _SENTENCE_SPLIT.split(text) if len(s.split()) > 2]
    if len(lengths) < 5:
        return False
    return statistics.pstdev(lengths) / (statistics.mean(lengths) or 1) < 0.35


def slop_score(text: str) -> float:
    """AI-pattern matches per 100 words (lower is more human)."""
    words = max(1, len(text.split()))
    matches = sum(len(p.regex.findall(text)) for p in PATTERNS)
    return round(100 * matches / words, 1)


def check(original: str, rewritten: str | None) -> str | None:
    """Guardrails. Returns a failure reason, or None when the rewrite is safe to use."""
    if not rewritten or not rewritten.strip():
        return "it was empty."
    if rewritten.startswith(("gemini blocked this reply:", "local guard blocked this reply:")):
        return "it was blocked."
    missing_numbers = set(_NUMBER.findall(original)) - set(_NUMBER.findall(rewritten))
    if missing_numbers:
        return f"these numbers were lost or changed: {', '.join(sorted(missing_numbers)[:5])}."
    missing_urls = set(_URL.findall(original)) - set(_URL.findall(rewritten))
    if missing_urls:
        return "a link was lost or changed."
    ratio = len(rewritten.split()) / max(1, len(original.split()))
    if ratio < 0.55:
        return "it dropped too much of the content. Keep every point, only change the wording."
    if ratio > 1.6:
        return "it added too much. Don't add new content."
    return None


def polish(text: str) -> str:
    """Deterministic cleanup after the model: preamble, chatbot lines, em dashes, curly quotes, filler phrases."""
    text = _PREAMBLE.sub("", text, count=1)
    text = _CHATBOT_LINES.sub("", text)
    text = re.sub(r"(?<=\d)\s*—\s*(?=\d)", "-", text)
    text = re.sub(r"\s*—\s*", ", ", text)
    text = re.sub(r"(?<=\d)–(?=\d)", "-", text)
    text = text.translate(str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"}))
    for pattern, replacement in _FILLER_SWAPS:
        if replacement is None:
            text = re.sub(pattern, lambda m: _keep_case(m.group(0), _UTILIZE[m.group(1).lower()]), text,
                          flags=re.IGNORECASE)
        else:
            text = re.sub(pattern, lambda m, r=replacement: _keep_case(m.group(0), r), text, flags=re.IGNORECASE)
    text = re.sub(r"(^|[.!?]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), text)
    text = re.sub(r",\s*,", ",", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _keep_case(found: str, replacement: str) -> str:
    return replacement[:1].upper() + replacement[1:] if found[:1].isupper() and replacement else replacement


def chunk_text(text: str, size: int = CHUNK_CHARS) -> list[str]:
    """Split on paragraphs (then sentences for huge paragraphs) into chunks of at most ~size chars."""
    pieces: list[str] = []
    for para in re.split(r"\n\s*\n", text.strip()):
        if len(para) <= size:
            pieces.append(para)
            continue
        current = ""
        for sentence in _SENTENCE_SPLIT.split(para):
            if current and len(current) + len(sentence) + 1 > size:
                pieces.append(current)
                current = sentence
            else:
                current = f"{current} {sentence}".strip()
        if current:
            pieces.append(current)

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if current and len(current) + len(piece) + 2 > size:
            chunks.append(current)
            current = piece
        else:
            current = f"{current}\n\n{piece}" if current else piece
    if current:
        chunks.append(current)
    return chunks


def docx_to_text(data: bytes) -> str:
    """Plain text of a .docx, one paragraph per line (no extra dependency: reads word/document.xml)."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        xml = zf.read("word/document.xml").decode("utf-8", errors="ignore")
    paragraphs = []
    for para in re.split(r"</w:p>", xml):
        para = re.sub(r"<w:tab/>", "\t", para)
        para = re.sub(r"<w:br/>", "\n", para)
        runs = re.findall(r"<w:t(?:\s[^>]*)?>(.*?)</w:t>", para, flags=re.DOTALL)
        line = html.unescape("".join(runs)).strip()
        if line:
            paragraphs.append(line)
    return "\n\n".join(paragraphs)


async def humanize_chunk(chunk: str, tone: str = "keep") -> tuple[str, bool]:
    """Returns (text, rewritten). Falls back to the polished original when the model fails the guardrails twice."""
    hits = scan(chunk)
    problems = [p.advice for p in hits]
    examples = [p.example for p in hits if p.example][:4]
    feedback = ""
    for attempt in range(2):
        out = await fetch_humanized_text(
            chunk, problems, examples, tone=tone, feedback=feedback, temperature=0.9 if attempt == 0 else 0.6
        )
        out = polish(out) if out else out
        reason = check(chunk, out)
        if reason is None:
            return out, True
        feedback = f"The rewrite failed a check because {reason}"
        logger.info("humanize chunk rejected", extra={"attempt": attempt + 1, "reason": reason})
    return polish(chunk), False


async def humanize(text: str, tone: str = "keep") -> tuple[str, dict]:
    chunks = chunk_text(text)
    semaphore = asyncio.Semaphore(_CONCURRENT_CHUNKS)

    async def run(chunk: str) -> tuple[str, bool]:
        async with semaphore:
            return await humanize_chunk(chunk, tone)

    results = await asyncio.gather(*(run(c) for c in chunks))
    output = "\n\n".join(r[0] for r in results)
    stats = {
        "chunks": len(chunks),
        "kept_original": sum(1 for r in results if not r[1]),
        "score_before": slop_score(text),
        "score_after": slop_score(output),
    }
    return output, stats


_TONE_CHOICES = [
    app_commands.Choice(name="Keep original tone", value="keep"),
    app_commands.Choice(name="Casual", value="casual"),
    app_commands.Choice(name="Professional", value="professional"),
    app_commands.Choice(name="Academic", value="academic"),
]


def setup_humanizer_commands(bot) -> None:
    """Register /humanize."""
    busy: set[int] = set()

    @bot.tree.command(name="humanize", description="Rewrite AI-sounding text so it reads like a person wrote it")
    @app_commands.describe(
        text="Paste the text (or attach a file instead)",
        file="A .txt, .md or .docx file",
        tone="Tone of the rewrite",
        public="Post the result in the channel instead of only showing it to you",
    )
    @app_commands.choices(tone=_TONE_CHOICES)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=False)
    async def humanize_cmd(
        interaction: discord.Interaction,
        text: str | None = None,
        file: discord.Attachment | None = None,
        tone: app_commands.Choice[str] | None = None,
        public: bool = False,
    ):
        ephemeral = not public
        if interaction.user.id in busy:
            await interaction.response.send_message("Still working on your last one, hold on.", ephemeral=True)
            return
        if not text and not file:
            await interaction.response.send_message("Paste some text or attach a .txt, .md or .docx file.",
                                                    ephemeral=True)
            return

        source = text or ""
        suffix = "txt"
        if file:
            name = file.filename.lower()
            if not name.endswith((".txt", ".md", ".docx")):
                await interaction.response.send_message("Only .txt, .md and .docx files work.", ephemeral=True)
                return
            if file.size > MAX_FILE_BYTES:
                await interaction.response.send_message("That file is too big (300 KB max).", ephemeral=True)
                return
        await interaction.response.defer(ephemeral=ephemeral, thinking=True)
        busy.add(interaction.user.id)
        try:
            if file:
                data = await file.read()
                if file.filename.lower().endswith(".docx"):
                    source = docx_to_text(data)
                else:
                    source = data.decode("utf-8", errors="ignore")
                    suffix = "md" if file.filename.lower().endswith(".md") else "txt"
            source = source.strip()
            if len(source.split()) < 15:
                await interaction.followup.send("Give me at least a few sentences to work with.", ephemeral=True)
                return
            if len(source) > MAX_INPUT_CHARS:
                await interaction.followup.send(
                    f"That's {len(source):,} characters. The limit is {MAX_INPUT_CHARS:,}, so split it up.",
                    ephemeral=True,
                )
                return

            result, stats = await humanize(source, tone.value if tone else "keep")
            summary = f"AI-pattern score: {stats['score_before']} -> {stats['score_after']} per 100 words"
            if stats["kept_original"]:
                summary += (f" · {stats['kept_original']}/{stats['chunks']} part(s) kept close to the original "
                            "because the rewrite changed facts")
            logger.info("humanize done", extra={"user_id": interaction.user.id, "chars": len(source), **stats})

            if len(result) + len(summary) < 1900:
                await interaction.followup.send(f"{result}\n\n-# {summary}", ephemeral=ephemeral)
            else:
                out = discord.File(io.BytesIO(result.encode("utf-8")), filename=f"humanized.{suffix}")
                await interaction.followup.send(f"-# {summary}", file=out, ephemeral=ephemeral)
        except Exception:
            logger.exception("humanize failed")
            await interaction.followup.send("Something broke while rewriting that. Try again in a bit.",
                                            ephemeral=True)
        finally:
            busy.discard(interaction.user.id)
