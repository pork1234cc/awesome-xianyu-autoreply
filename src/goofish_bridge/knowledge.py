"""店铺知识库：数据目录的“知识库.md”，全部账号共用，AI 回复时参考。

按 Markdown 标题切段：第一个标题之前的内容和标题末尾写“（常驻）”的段每次都带上；
全文不超过 FULL_LOAD_CHARS 时整份放进提示词，超过时只给 AI 目录，由 AI 调用工具按需读取。
<!-- --> 注释不计入，模板里的写法说明不会被 AI 当成店铺知识。
界面“导入”把 .md / .txt / .docx 的内容追加到末尾，追加前备份原文件。"""

from __future__ import annotations

import io
import logging
import re
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

KNOWLEDGE_FILE = "知识库.md"
# 知识库页采纳的问答写在这一段。
FAQ_TITLE = "常见问题"
IMPORT_TYPES = (".md", ".txt", ".docx")
# Word 里可能带图片，上传上限放宽；图片不导入。
MAX_IMPORT_BYTES = 10 * 1024 * 1024
# docx 解压后单个 XML 的上限，防止压缩炸弹。
_MAX_XML_BYTES = 30 * 1024 * 1024
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_HEADING_STYLE = re.compile(r"heading\s*([1-9])")
# 整份带上的上限：不超过时不必查目录，省一次模型调用，也不会漏读。
FULL_LOAD_CHARS = 3000
# 读入上限，超出部分截掉并记日志。
MAX_CHARS = 20000
# 一次最多读取的段数。
MAX_READ_SECTIONS = 3
PINNED_MARK = "（常驻）"

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)

TEMPLATE = """<!--
店铺知识库：全部闲鱼账号共用，AI 回复买家时参考这里的内容，保存后下一条回复即生效。
这段注释不会给 AI 看，可以删掉。

写法：
- 每个主题用一个标题开头，例如“# 发货”“# 退换”“# 常见问题”，标题下面写具体内容。
- 标题末尾写“（常驻）”的段落每次回复都会带上，适合放店铺基本规则，例如“# 店铺规则（常驻）”。
- 某个商品特有的信息写在“商品资料”里，这里只写全店通用的内容；两边不一致时以商品资料为准。
- 只写真实情况，AI 会照着回答买家。
-->
"""

log = logging.getLogger("goofish_bridge")


@dataclass(frozen=True)
class Section:
    title: str
    body: str

    @property
    def pinned(self) -> bool:
        return self.title.endswith(PINNED_MARK)

    def render(self) -> str:
        return f"## {self.title}\n{self.body}" if self.title else self.body


@dataclass(frozen=True)
class Knowledge:
    sections: tuple[Section, ...] = ()

    @classmethod
    def parse(cls, text: str) -> Knowledge:
        """标题按层级拼成“退换 / 质量问题”这样的完整标题；只有标题没有正文的段不保留。"""
        sections, path, title, lines = [], [], "", []

        def flush():
            body = "\n".join(lines).strip()
            if body:
                sections.append(Section(title, body))

        for line in _COMMENT.sub("", text or "").splitlines():
            match = _HEADING.match(line)
            if not match:
                lines.append(line)
                continue
            flush()
            level, name = len(match.group(1)), match.group(2)
            path = path[:level - 1] + [name]
            title, lines = " / ".join(path), []
        flush()
        return cls(tuple(sections))

    @property
    def size(self) -> int:
        return sum(len(section.render()) for section in self.sections)

    @property
    def full_load(self) -> bool:
        return self.size <= FULL_LOAD_CHARS

    def render_all(self) -> str:
        return "\n\n".join(section.render() for section in self.sections)

    def render_pinned(self) -> str:
        return "\n\n".join(section.render() for section in self.sections if not section.title or section.pinned)

    def catalog(self) -> list[str]:
        """可按需读取的段落标题（常驻段已带上，不列出）。"""
        return [section.title for section in self.sections if section.title and not section.pinned]

    def lookup(self, titles) -> list[Section]:
        """按标题取段：先完全相同，再互相包含（AI 可能只写了标题的一部分）；最多 MAX_READ_SECTIONS 段。"""
        candidates = [s for s in self.sections if s.title and not s.pinned]
        found = []
        for raw in titles or ():
            wanted = str(raw).strip()
            if not wanted:
                continue
            match = next((s for s in candidates if s.title == wanted), None) or next(
                (s for s in candidates if wanted in s.title or s.title in wanted), None)
            if match and match not in found:
                found.append(match)
            if len(found) >= MAX_READ_SECTIONS:
                break
        return found


def decode_text(data: bytes) -> str:
    """记事本等编辑器可能存为带 BOM 的 UTF-8 或 GBK，都能读。"""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gbk", errors="replace")


def read_text(path: Path) -> str:
    text = decode_text(Path(path).read_bytes())
    if len(text) > MAX_CHARS:
        log.warning("知识库超过 %d 字，超出部分未使用", MAX_CHARS)
        text = text[:MAX_CHARS]
    return text


def ensure_file(root: Path) -> Path:
    """不存在时写入模板（只含注释，AI 读到的仍是空知识库）。"""
    path = Path(root) / KNOWLEDGE_FILE
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(TEMPLATE.encode("utf-8"))
    return path


def _read_xml(archive: zipfile.ZipFile, name: str):
    if archive.getinfo(name).file_size > _MAX_XML_BYTES:
        raise ValueError("Word 文件内容过大，请拆分后再导入")
    return ElementTree.fromstring(archive.read(name))


def _style_levels(styles) -> dict[str, int]:
    """段落样式 ID → 标题级别。中文版 Word 的样式 ID 可能是“1”“2”，按内部名称（heading 1）或大纲级别判断。"""
    levels = {}
    for style in styles.iter(f"{_W}style"):
        style_id = style.get(f"{_W}styleId")
        name_node = style.find(f"{_W}name")
        name = (name_node.get(f"{_W}val") if name_node is not None else "") or ""
        outline = style.find(f"{_W}pPr/{_W}outlineLvl")
        match = _HEADING_STYLE.fullmatch(name.strip().lower())
        if match:
            levels[style_id] = int(match.group(1))
        elif name.strip().lower() == "title":
            levels[style_id] = 1
        elif outline is not None and (outline.get(f"{_W}val") or "").isdigit() and int(outline.get(f"{_W}val")) < 9:
            levels[style_id] = int(outline.get(f"{_W}val")) + 1
    return levels


def _paragraph_text(paragraph) -> str:
    parts = []
    for node in paragraph.iter():
        if node.tag == f"{_W}t":
            parts.append(node.text or "")
        elif node.tag == f"{_W}tab":
            parts.append("\t")
        elif node.tag in (f"{_W}br", f"{_W}cr"):
            parts.append("\n")
    return "".join(parts).strip()


def _paragraph_line(paragraph, levels: dict[str, int]) -> str:
    text = _paragraph_text(paragraph)
    if not text:
        return ""
    props = paragraph.find(f"{_W}pPr")
    level = 0
    if props is not None:
        style = props.find(f"{_W}pStyle")
        level = levels.get(style.get(f"{_W}val"), 0) if style is not None else 0
        outline = props.find(f"{_W}outlineLvl")
        if outline is not None and (outline.get(f"{_W}val") or "").isdigit() and int(outline.get(f"{_W}val")) < 9:
            level = int(outline.get(f"{_W}val")) + 1
        if not level and props.find(f"{_W}numPr") is not None:
            return f"- {text}"
    if level:
        return f"\n{'#' * min(level, 6)} {' '.join(text.split())}"
    return text


def docx_to_markdown(data: bytes) -> str:
    """只取文字：标题样式转为“# 标题”，编号或项目符号段落转为“- ”，表格每行各格用“ | ”连接；图片忽略。"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            document = _read_xml(archive, "word/document.xml")
            styles = _read_xml(archive, "word/styles.xml") if "word/styles.xml" in names else None
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError) as exc:
        raise ValueError("无法读取这个 Word 文件，请确认是 .docx 格式（旧版 .doc 需先另存为 .docx）") from exc
    levels = _style_levels(styles) if styles is not None else {}
    lines = []

    def walk(node):
        for child in node:
            if child.tag == f"{_W}p":
                lines.append(_paragraph_line(child, levels))
            elif child.tag == f"{_W}tbl":
                for row in child.findall(f"{_W}tr"):
                    cells = [" ".join(filter(None, (_paragraph_text(p) for p in cell.iter(f"{_W}p"))))
                             for cell in row.findall(f"{_W}tc")]
                    if any(cells):
                        lines.append(" | ".join(cells))
            elif child.tag != f"{_W}sectPr":
                # 内容控件等容器里也可能有段落。
                walk(child)

    body = document.find(f"{_W}body")
    walk(body if body is not None else document)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def import_file(root: Path, name: str, data: bytes, now: float | None = None) -> dict:
    """把导入文件的内容追加到知识库末尾，返回导入的段数。

    开头没有标题时以文件名作标题，避免导入内容并入原知识库的最后一段；
    追加后超过 MAX_CHARS 时拒绝导入；写入前把原文件备份到数据目录 backups。"""
    suffix = Path(name).suffix.lower()
    if suffix not in IMPORT_TYPES:
        raise ValueError("只支持导入 .md、.txt、.docx 文件")
    if len(data) > MAX_IMPORT_BYTES:
        raise ValueError("文件超过 10 MiB，请拆分后再导入")
    text = docx_to_markdown(data) if suffix == ".docx" else decode_text(data).replace("\r\n", "\n").strip()
    if not Knowledge.parse(text).sections:
        raise ValueError("文件里没有可导入的文字")
    first = next(line for line in text.splitlines() if line.strip())
    if not _HEADING.match(first):
        title = " ".join(Path(name).stem.split()) or "导入内容"
        text = f"# {title}\n{text}"
    path = ensure_file(root)
    current = decode_text(path.read_bytes())
    merged = f"{current.rstrip()}\n\n{text}\n"
    if len(merged) > MAX_CHARS:
        raise ValueError(f"导入后知识库超过 {MAX_CHARS} 字，请精简后再导入")
    _backup(root, path, now)
    path.write_bytes(merged.encode("utf-8"))
    return {"sections": len(Knowledge.parse(text).sections)}


def _backup(root: Path, path: Path, now: float | None) -> None:
    """改写知识库前把原文件复制到数据目录 backups。"""
    backups = Path(root) / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() if now is None else now))
    (backups / f"知识库-{stamp}.md").write_bytes(path.read_bytes())


def add_faq(root: Path, question: str, answer: str, now: float | None = None) -> None:
    """把一条问答加到“# 常见问题”段末尾（没有这一段就在文件末尾新建）；写入前备份原文件。"""
    question, answer = " ".join(question.split()), " ".join(answer.split())
    if not question or not answer:
        raise ValueError("问题和答案都要填写")
    path = ensure_file(root)
    lines = decode_text(path.read_bytes()).replace("\r\n", "\n").rstrip("\n").split("\n")
    entry = f"- 问：{question} 答：{answer}"
    start = next((i for i, line in enumerate(lines)
                  if (m := _HEADING.match(line)) and m.group(2).strip() == FAQ_TITLE), None)
    if start is None:
        lines += ["", f"# {FAQ_TITLE}", entry]
    else:
        level = len(_HEADING.match(lines[start]).group(1))
        end = next((i for i in range(start + 1, len(lines))
                    if (m := _HEADING.match(lines[i])) and len(m.group(1)) <= level), len(lines))
        # 插在本段最后一行内容之后，不把段尾空行挤到条目前面。
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        lines.insert(end, entry)
    text = "\n".join(lines) + "\n"
    if len(text) > MAX_CHARS:
        raise ValueError(f"知识库已超过 {MAX_CHARS} 字，请先精简后再采纳")
    _backup(root, path, now)
    path.write_bytes(text.encode("utf-8"))


class KnowledgeLoader:
    """跟踪知识库文件：修改时间变化才重读，保存后下一条回复即用新内容，无需重启服务。
    文件不存在视为空知识库；读取失败时沿用上次内容并记录原因。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.mtime = None
        self.knowledge = Knowledge()

    def _mtime(self):
        try:
            return self.path.stat().st_mtime_ns
        except OSError:
            return None

    def current(self) -> Knowledge:
        mtime = self._mtime()
        if mtime == self.mtime:
            return self.knowledge
        try:
            knowledge = Knowledge.parse(read_text(self.path)) if mtime is not None else Knowledge()
        except OSError as exc:
            log.warning("知识库读取失败，沿用上次内容：%s", type(exc).__name__)
            return self.knowledge
        self.mtime = mtime
        if knowledge != self.knowledge:
            log.info("知识库已加载：%d 段，%d 字%s", len(knowledge.sections), knowledge.size,
                     "，整份带上" if knowledge.full_load else "，按需读取")
        self.knowledge = knowledge
        return self.knowledge
