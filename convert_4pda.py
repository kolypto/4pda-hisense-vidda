import re
from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

ROOT = Path(__file__).resolve().parent
POST = re.compile(rb'<div class="printpost">')
VOID = set(
    "area base br col embed hr img input link meta param source track wbr".split()
)
SKIP = {"edit", "post-edit-reason", "no-print"}
SPACE = re.compile(r"\s+")


@dataclass
class Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)


class PostParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("div")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        if self.stack:
            node = Node(tag, dict(attrs))
            self.stack[-1].children.append(node)
            if tag not in VOID:
                self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.stack:
            self.stack[-1].children.append(data)


def plain(node):
    if isinstance(node, str):
        return node
    return "".join(map(plain, node.children))


def escape(text):
    return re.sub(r"([\\`*_\[\]<>|~])", r"\\\1", text).replace("&", "&amp;")


def destination(base, value):
    if not value:
        return None
    try:
        url = urljoin(base, value.strip())
        if urlsplit(url).scheme.lower() not in {
            "http",
            "https",
            "mailto",
            "ftp",
            "magnet",
        }:
            return None
    except ValueError:
        return None
    return quote(url, safe=":/?#[]@!$&'()*+,;=%")


def render(node, base, in_link=False, stats=None):
    if isinstance(node, str):
        return escape(SPACE.sub(" ", node))
    tag = node.tag
    classes = set((node.attrs.get("class") or "").split())
    if classes & SKIP or tag in {"script", "style"}:
        return ""
    if tag == "br":
        return "\n"
    if tag == "img":
        label = escape(SPACE.sub(" ", node.attrs.get("alt") or "").strip()) or "Image"
        if "smile" in classes or in_link:
            return label
        url = destination(base, node.attrs.get("src"))
        if url:
            stats["links"] += 1
            return f"[{label}](<{url}>)"
        return label
    if tag in {"ul", "ol"}:
        lines = []
        for item in node.children:
            if isinstance(item, Node) and item.tag == "li":
                prefix = "- " if tag == "ul" else "1. "
                text = render(item, base, in_link, stats).strip()
                if text:
                    lines.append(prefix + text.replace("\n", "\n" + " " * len(prefix)))
        return "\n\n" + "\n".join(lines) + "\n\n" if lines else ""
    text = "".join(
        render(child, base, in_link or tag == "a", stats) for child in node.children
    )
    if tag == "a" and not in_link:
        url = destination(base, node.attrs.get("href"))
        if url:
            stats["links"] += 1
            label = SPACE.sub(" ", text).strip() or escape(url)
            return f"[{label}](<{url}>)"
    if tag in {"b", "strong", "i", "em", "del"} and text.strip() and "\n" not in text:
        mark = {"b": "**", "strong": "**", "i": "*", "em": "*", "del": "~~"}[tag]
        return (
            text[: len(text) - len(text.lstrip())]
            + mark
            + text.strip()
            + mark
            + text[len(text.rstrip()) :]
        )
    if "quote" in classes or "code" in classes:
        return (
            "\n\n"
            + "\n".join(
                "> " + line.strip() if line.strip() else ">"
                for line in text.strip().split("\n")
            )
            + "\n\n"
        )
    if tag == "td":
        return text if not text.strip() else text + " "
    if tag in {"div", "p", "table", "tr", "blockquote"}:
        return "\n" + text + "\n" if text.strip() else ""
    return text


def body_markdown(node, base, stats):
    text = render(node, base, stats=stats).strip("\n")
    lines = [line.rstrip() for line in text.split("\n")]
    # Отступы вложенных списков сохраняем, пробелы из HTML-разметки убираем.
    lines = [
        line if line.startswith(("  ", "   ")) and line.strip() else line.lstrip()
        for line in lines
    ]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip("\n")
    # Два пробела сохраняют одиночный перенос при отображении Markdown.
    return re.sub(r"([^\n])\n(?=[^\n])", r"\1  \n", text)


def convert_thread(directory, output):
    pages = sorted(directory.glob("*.html"), key=lambda path: int(path.stem))
    if not pages:
        raise ValueError(f"No HTML pages in {directory}")
    stats = Counter()
    hashes = {}
    openings = set()
    records = []
    for path in pages:
        raw = path.read_bytes()
        hashes[path] = sha256(raw).digest()
        preamble, *blocks = POST.split(raw)
        if not blocks or len(blocks) != raw.count(b'class="printpost"'):
            raise ValueError(f"Unrecognized posts in {path.name}")
        base_match = re.search(rb'<base\s+href="(https?://[^"]+)"', preamble, re.I)
        if not base_match:
            raise ValueError(f"No absolute base URL in {path.name}")
        base = base_match[1].decode("ascii")
        stats["source_posts"] += len(blocks)
        for index, block in enumerate(blocks):
            parser = PostParser()
            parser.feed(block.decode("cp1251"))
            parser.close()
            elements = [
                child for child in parser.root.children if isinstance(child, Node)
            ]
            if (
                parser.stack
                or len(elements) != 2
                or [node.tag for node in elements] != ["h4", "div"]
            ):
                raise ValueError(
                    f"Unexpected post structure in {path.name}, block {index + 1}"
                )
            header, body = elements
            nick_positions = [
                i
                for i, child in enumerate(header.children)
                if isinstance(child, Node) and child.tag == "b"
            ]
            if len(nick_positions) != 1:
                raise ValueError(
                    f"Missing or ambiguous nickname in {path.name}, block {index + 1}"
                )
            nick_position = nick_positions[0]
            nick_node = header.children[nick_position]
            date_nodes = header.children[nick_position + 1 :]
            nick = SPACE.sub(" ", plain(nick_node)).strip()
            date = SPACE.sub(" ", "".join(map(plain, date_nodes))).strip()
            if not nick or not re.fullmatch(r".+, \d{2}:\d{2}", date):
                raise ValueError(
                    f"Invalid post metadata in {path.name}, block {index + 1}"
                )
            if index == 0:
                fingerprint = sha256(block).digest()
                if fingerprint in openings:
                    stats["repeated_openings"] += 1
                    continue
                openings.add(fingerprint)
            message = body_markdown(body, base, stats)
            stats["empty_bodies"] += not message
            records.append(
                f"### {escape(nick)}\n\n{escape(date)}\n\n{message}".rstrip()
            )
    data = ("\n\n---\n\n".join(records) + "\n").encode("utf-8")
    if len(records) != stats["source_posts"] - stats["repeated_openings"]:
        raise ValueError(f"Post count mismatch for {directory.name}")
    written = output.write_bytes(data)
    if written != len(data) or output.stat().st_size != written:
        raise OSError(f"Output size mismatch for {output.name}")
    for path, digest in hashes.items():
        if sha256(path.read_bytes()).digest() != digest:
            raise OSError(f"Source changed: {path.name}")
    print(
        f"{output.relative_to(ROOT)}: {len(pages)} pages, {stats['source_posts']} raw posts, "
        f"{stats['repeated_openings']} repeated openings, {len(records)} written, "
        f"{stats['empty_bodies']} empty bodies, {stats['links']} links, {written} bytes; source hashes unchanged"
    )


if __name__ == "__main__":
    output_dir = ROOT / "4pda-markdown"
    output_dir.mkdir(exist_ok=True)
    for thread in ("c5", "c3", "c2"):
        convert_thread(ROOT / "4pda-html" / thread, output_dir / f"{thread}.md")
