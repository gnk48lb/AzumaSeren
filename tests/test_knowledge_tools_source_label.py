"""app/tools/knowledge_tools.py 来源标签脱敏测试（原生 pytest，共享道）。

专家的虚拟文件系统里没有知识库文件，返回给模型的上下文只能展示文件名 `[来源：<文件名>]`，
不能包含 Windows 反斜杠或目录段；内部读文件用的 `_data_file` 保持原样。
"""

from app import config
from app.tools import knowledge_tools


def _hit(
    source_path: str,
    *,
    text: str = "茶叶蛋做法",
    chunk_id: str = "c1",
    content_type: str = "text",
    image_path: str = "",
):
    return {
        "id": chunk_id,
        "entity": {
            "text": text,
            "source_path": source_path,
            "chunk_id": chunk_id,
            "content_type": content_type,
            "image_path": image_path,
        },
    }


def test_build_context_shows_only_filename_for_backslash_source_path():
    docs, _images = knowledge_tools._build_context(
        [(0.9, _hit(r"source\recipes\茶叶蛋.md", text="五香茶叶蛋", chunk_id="c1"))]
    )
    assert docs == ["[来源：茶叶蛋.md] (c1): 五香茶叶蛋"]
    assert "\\" not in docs[0]
    assert "source" not in docs[0]
    assert "recipes" not in docs[0]


def test_build_context_normalizes_various_source_path_formats():
    hits = [
        (0.9, _hit("dir/sub/guide.md", text="a", chunk_id="c1")),
        (0.8, _hit(r"C:\Users\demo\secret\note.txt", text="b", chunk_id="c2")),
        (0.7, _hit("dir/sub/", text="c", chunk_id="c3")),
        (0.6, _hit("", text="d", chunk_id="c4")),
    ]
    docs, _images = knowledge_tools._build_context(hits)
    assert docs == [
        "[来源：guide.md] (c1): a",
        "[来源：note.txt] (c2): b",
        "[来源：sub] (c3): c",
        "(c4): d",
    ]
    for doc in docs:
        assert "\\" not in doc
        assert "dir" not in doc
        assert "secret" not in doc
        assert "C:" not in doc


def test_rag_output_hides_directory_segments_and_warns_not_readable(monkeypatch):
    hit = _hit(r"source\recipes\茶叶蛋.md", text="先煮鸡蛋再敲裂")
    monkeypatch.setattr(knowledge_tools, "get_client", lambda: object())
    monkeypatch.setattr(knowledge_tools, "execute_hybrid_search", lambda q, c, coll: [hit])
    monkeypatch.setattr(knowledge_tools, "rerank_candidates", lambda q, cands, hs, top_k=3: [(0.9, h) for h in hs])
    monkeypatch.setattr(config, "RAG_MIN_RERANK_SCORE", 0.1)
    monkeypatch.setattr(config, "ENABLE_QUERY_TRANSFORM", False)

    out = knowledge_tools.rag.invoke({"query": "茶叶蛋"})
    assert isinstance(out, str)
    assert out == "[来源：茶叶蛋.md] (c1): 先煮鸡蛋再敲裂"
    assert "\\" not in out
    assert "source" not in out
    assert "recipes" not in out
    assert "read_file" in knowledge_tools.rag.description
    assert "来源文件名只用于说明出处" in knowledge_tools.rag.description
