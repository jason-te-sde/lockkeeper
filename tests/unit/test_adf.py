from lockkeeper.jira.adf import to_adf, to_text
from lockkeeper.jira.model import JSON


def test_round_trip_keeps_unicode_and_blocks() -> None:
    text = "é line one\nline two\n\nsecond 🙂"
    doc = to_adf(text)
    assert doc["type"] == "doc"
    assert doc["version"] == 1
    assert to_text(doc) == text


def test_hard_break_inside_a_paragraph() -> None:
    doc = to_adf("a\nb")
    content = doc["content"]
    assert isinstance(content, list)
    assert len(content) == 1
    para = content[0]
    assert isinstance(para, dict)
    assert para["content"] == [
        {"type": "text", "text": "a"},
        {"type": "hardBreak"},
        {"type": "text", "text": "b"},
    ]


def test_empty_text_is_a_valid_empty_doc() -> None:
    assert to_adf("") == {"type": "doc", "version": 1, "content": []}
    assert to_text(to_adf("")) == ""


def test_to_text_reads_mention_code_block_and_nested_list() -> None:
    doc: JSON = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "ping "},
                    {
                        "type": "mention",
                        "attrs": {"id": "x"},
                        "content": [{"type": "text", "text": "@Ana"}],
                    },
                ],
            },
            {"type": "codeBlock", "content": [{"type": "text", "text": "print(1)"}]},
            {
                "type": "bulletList",
                "content": [
                    {
                        "type": "listItem",
                        "content": [
                            {"type": "paragraph", "content": [{"type": "text", "text": "outer"}]},
                            {
                                "type": "bulletList",
                                "content": [
                                    {
                                        "type": "listItem",
                                        "content": [
                                            {
                                                "type": "paragraph",
                                                "content": [{"type": "text", "text": "inner"}],
                                            }
                                        ],
                                    }
                                ],
                            },
                        ],
                    }
                ],
            },
        ],
    }
    out = to_text(doc)
    assert out.index("ping") < out.index("@Ana") < out.index("print(1)")
    assert out.index("print(1)") < out.index("outer") < out.index("inner")


def test_to_text_of_non_doc_is_empty() -> None:
    assert to_text(None) == ""
    assert to_text("plain") == ""
