"""店铺知识库：按标题切段、常驻段、注释不计入、按标题查找、编码兼容、修改后自动重读与导入。"""

import io
import logging
import os
import zipfile

import pytest

from goofish_bridge import knowledge
from goofish_bridge.knowledge import (
    FULL_LOAD_CHARS,
    TEMPLATE,
    Knowledge,
    KnowledgeLoader,
    ensure_file,
)

SAMPLE = """店铺只卖自用闲置。

# 店铺规则（常驻）
不议价太多，诚心要可小刀。

# 发货
拍下 24 小时内发，默认中通。

# 退换
## 质量问题
收到有问题拍照联系，可退。
## 不想要了
二手不退不换。

# 空标题
"""


def test_parse_splits_by_heading_with_parent_path():
    parsed = Knowledge.parse(SAMPLE)
    assert [s.title for s in parsed.sections] == ["", "店铺规则（常驻）", "发货", "退换 / 质量问题", "退换 / 不想要了"]
    # 第一个标题之前的内容和“（常驻）”段每次都带上，不出现在目录里。
    assert parsed.render_pinned() == "店铺只卖自用闲置。\n\n## 店铺规则（常驻）\n不议价太多，诚心要可小刀。"
    assert parsed.catalog() == ["发货", "退换 / 质量问题", "退换 / 不想要了"]
    assert "## 发货\n拍下 24 小时内发" in parsed.render_all()


def test_comments_and_template_are_not_knowledge():
    assert Knowledge.parse(TEMPLATE).sections == ()
    assert Knowledge.parse("<!-- 说明\n# 示例\n假内容 -->\n# 发货\n当天发").render_all() == "## 发货\n当天发"
    assert Knowledge.parse("").sections == () and Knowledge.parse(None).sections == ()


def test_full_load_threshold():
    assert Knowledge.parse(SAMPLE).full_load
    big = Knowledge.parse("# 甲\n" + "字" * FULL_LOAD_CHARS)
    assert not big.full_load


def test_lookup_exact_then_partial_and_limit():
    parsed = Knowledge.parse(SAMPLE + "\n# 发票\n不开发票\n# 自提\n不支持自提\n")
    assert [s.title for s in parsed.lookup(["发货"])] == ["发货"]
    # AI 只写了部分标题也能找到；常驻段、不存在的标题和重复标题不计入。
    assert [s.title for s in parsed.lookup(["质量", "店铺规则（常驻）", "不存在", "发货", "发货"])] == [
        "退换 / 质量问题", "发货"]
    assert len(parsed.lookup(["发货", "发票", "自提", "退换 / 不想要了"])) == knowledge.MAX_READ_SECTIONS
    assert parsed.lookup(None) == [] and parsed.lookup(["", " "]) == []


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gbk"])
def test_read_text_accepts_notepad_encodings(tmp_path, encoding):
    path = tmp_path / "知识库.md"
    path.write_bytes("# 发货\n当天发".encode(encoding))
    assert knowledge.read_text(path) == "# 发货\n当天发"


def test_read_text_truncates_oversized_file(tmp_path, caplog):
    path = tmp_path / "知识库.md"
    path.write_bytes(("字" * (knowledge.MAX_CHARS + 10)).encode("utf-8"))
    with caplog.at_level(logging.WARNING, logger="goofish_bridge"):
        assert len(knowledge.read_text(path)) == knowledge.MAX_CHARS
    assert "超出部分未使用" in caplog.text


def test_ensure_file_writes_template_once(tmp_path):
    path = ensure_file(tmp_path)
    assert path.name == "知识库.md" and path.read_bytes() == TEMPLATE.encode("utf-8")
    path.write_bytes("# 发货\n当天发".encode())
    ensure_file(tmp_path)
    assert path.read_text(encoding="utf-8") == "# 发货\n当天发"


def write(path, text, stamp):
    # 显式设置修改时间，避免连续写入落在同一时间戳上。
    path.write_bytes(text.encode("utf-8"))
    os.utime(path, ns=(stamp, stamp))


def test_loader_follows_file_changes(tmp_path, monkeypatch, caplog):
    path = tmp_path / "知识库.md"
    loader = KnowledgeLoader(path)
    assert loader.current().sections == ()
    write(path, "# 发货\n当天发", 1_000_000_000)
    with caplog.at_level(logging.INFO, logger="goofish_bridge"):
        first = loader.current()
    assert first.catalog() == ["发货"] and "知识库已加载：1 段" in caplog.text
    # 文件未变时不重读。
    monkeypatch.setattr(knowledge, "read_text", lambda path: pytest.fail("文件未变不应重读"))
    assert loader.current() is first
    monkeypatch.undo()
    write(path, "# 发货\n次日发", 2_000_000_000)
    assert "次日发" in loader.current().render_all()
    path.unlink()
    assert loader.current().sections == ()


def test_loader_keeps_last_content_when_read_fails(tmp_path, monkeypatch, caplog):
    path = tmp_path / "知识库.md"
    write(path, "# 发货\n当天发", 1_000_000_000)
    loader = KnowledgeLoader(path)
    old = loader.current()

    def locked(path):
        raise PermissionError("locked")

    write(path, "# 发货\n次日发", 2_000_000_000)
    monkeypatch.setattr(knowledge, "read_text", locked)
    with caplog.at_level(logging.WARNING, logger="goofish_bridge"):
        assert loader.current() is old
    assert "知识库读取失败" in caplog.text
    # 文件可读后再取一次即更新（失败时不记修改时间）。
    monkeypatch.undo()
    assert "次日发" in loader.current().render_all()


# ---------- 导入 ----------
NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
# 中文版 Word 的标题样式 ID 是“1”“2”，内部名称仍是 heading 1；“a3”靠大纲级别算标题。
STYLES = (f'<w:styles {NS}>'
          '<w:style w:type="paragraph" w:styleId="1"><w:name w:val="heading 1"/></w:style>'
          '<w:style w:type="paragraph" w:styleId="2"><w:name w:val="heading 2"/></w:style>'
          '<w:style w:type="paragraph" w:styleId="a3"><w:name w:val="自定义标题"/>'
          '<w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
          '<w:style w:type="paragraph" w:styleId="a"><w:name w:val="Normal"/></w:style>'
          '</w:styles>')


def para(text, style="", numbered=False):
    props = (f'<w:pStyle w:val="{style}"/>' if style else "") + ("<w:numPr/>" if numbered else "")
    return f'<w:p>{f"<w:pPr>{props}</w:pPr>" if props else ""}<w:r><w:t>{text}</w:t></w:r></w:p>'


def make_docx(body, styles=STYLES):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", f"<w:document {NS}><w:body>{body}<w:sectPr/></w:body></w:document>")
        if styles:
            archive.writestr("word/styles.xml", styles)
    return buffer.getvalue()


def test_docx_headings_lists_tables_and_content_controls():
    body = (para("发货", "1") + para("拍下 48 小时内发货。", "a") + para("偏远地区", "2")
            + para("新疆西藏不包邮", numbered=True) + para("售后", "a3")
            + '<w:p><w:r><w:t xml:space="preserve">收到有问题</w:t><w:tab/><w:t>拍照联系</w:t></w:r></w:p>'
            + "<w:tbl><w:tr><w:tc>" + para("问题") + "</w:tc><w:tc>" + para("回答") + "</w:tc></w:tr>"
            + "<w:tr><w:tc>" + para("能自提吗") + "</w:tc><w:tc>" + para("不支持") + "</w:tc></w:tr>"
            + "<w:tr><w:tc>" + para("") + "</w:tc></w:tr></w:tbl>"
            + "<w:sdt><w:sdtContent>" + para("控件里的文字") + "</w:sdtContent></w:sdt>" + para(""))
    assert knowledge.docx_to_markdown(make_docx(body)) == (
        "# 发货\n拍下 48 小时内发货。\n\n## 偏远地区\n- 新疆西藏不包邮\n\n# 售后\n收到有问题\t拍照联系\n"
        "问题 | 回答\n能自提吗 | 不支持\n控件里的文字")
    # 没有样式表时都按正文处理。
    assert knowledge.docx_to_markdown(make_docx(para("发货", "1"), styles="")) == "发货"


@pytest.mark.parametrize("data", [b"not a zip", make_docx("", styles="")[:20]], ids=["not-zip", "truncated"])
def test_docx_unreadable_is_reported(data):
    with pytest.raises(ValueError, match="docx"):
        knowledge.docx_to_markdown(data)


def test_import_appends_with_backup(tmp_path):
    path = tmp_path / "知识库.md"
    path.write_bytes("# 发货\n当天发\n".encode())
    result = knowledge.import_file(tmp_path, "售后说明.docx", make_docx(para("售后", "1") + para("七天无理由")),
                                   now=1_764_000_000)
    assert result == {"sections": 1}
    assert path.read_text(encoding="utf-8") == "# 发货\n当天发\n\n# 售后\n七天无理由\n"
    backups = list((tmp_path / "backups").iterdir())
    assert [b.name.startswith("知识库-") for b in backups] == [True]
    assert backups[0].read_text(encoding="utf-8") == "# 发货\n当天发\n"


def test_import_text_without_heading_uses_file_name(tmp_path):
    # 没有知识库文件时先建模板；GBK 的 txt 也能读；开头没有标题时用文件名作标题，不并入原最后一段。
    result = knowledge.import_file(tmp_path, "常见 问题.txt", "能自提吗？不支持。\r\n可以开发票吗？不能。".encode("gbk"))
    text = (tmp_path / "知识库.md").read_text(encoding="utf-8")
    assert result == {"sections": 1} and text.startswith("<!--")
    assert text.endswith("# 常见 问题\n能自提吗？不支持。\n可以开发票吗？不能。\n")
    assert Knowledge.parse(text).catalog() == ["常见 问题"]


@pytest.mark.parametrize(("name", "data", "message"), [
    ("说明.doc", b"x", "只支持"), ("说明.pdf", b"x", "只支持"),
    ("空.txt", "  <!-- 只有注释 -->\n# 只有标题\n".encode(), "没有可导入的文字"),
    ("大.md", ("# 甲\n" + "字" * knowledge.MAX_CHARS).encode(), "精简"),
    ("巨.md", b"x" * (knowledge.MAX_IMPORT_BYTES + 1), "10 MiB"),
], ids=["doc", "pdf", "empty", "too-many-chars", "too-big"])
def test_import_rejects_and_leaves_file_untouched(tmp_path, name, data, message):
    path = tmp_path / "知识库.md"
    path.write_bytes(b"# A\nB\n")
    with pytest.raises(ValueError, match=message):
        knowledge.import_file(tmp_path, name, data)
    assert path.read_bytes() == b"# A\nB\n" and not (tmp_path / "backups").exists()
