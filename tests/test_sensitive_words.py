from pathlib import Path

from contract_review_app.sensitive_words import catalog_from_file


def test_sensitive_word_file_catalog(tmp_path: Path) -> None:
    path = tmp_path / "words.json"
    path.write_text(
        '{"terms":[{"keyword":"绝对禁止","risk_type":"test"}]}', encoding="utf-8"
    )
    catalog = catalog_from_file(path)
    payload = catalog.load()
    assert payload["status"] == "SUCCESS"
    assert payload["merged_keyword_count"] == 1
    assert payload["detection_items"][0]["keywords"] == "绝对禁止"
