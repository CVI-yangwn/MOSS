import os

from moss.services import rules


def test_default_rules_path_is_repo_canonical_store():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert rules.RULES_PATH == os.path.join(repo_root, "data", "rules", "rules.jsonl")


def test_rule_match_and_outcome_close_reuse_loop(tmp_path, monkeypatch):
    store = tmp_path / "rules.jsonl"
    monkeypatch.setattr(rules, "RULES_PATH", str(store))

    created = rules.add_rule(
        pattern="publish local visualization web service dashboard",
        strategy="use an unused 8xxx port and hostname -i",
        source="test",
        confidence=0.8,
        tags=["paddlejob", "web-service"],
    )

    matched = rules.match_rules("start a paddlejob visualization service")
    assert [item["id"] for item in matched] == [created["id"]]
    before = created["usage_count"]
    assert rules.record_outcome(created["id"], success=True)
    updated = rules.get_rule(created["id"])
    assert updated["usage_count"] == before + 1
    assert updated["last_used"]


def test_legacy_migration_keeps_only_high_confidence_rules(tmp_path, monkeypatch):
    canonical = tmp_path / "canonical.jsonl"
    legacy = tmp_path / "legacy.jsonl"
    legacy.write_text(
        '{"id":"good","pattern":"specific verified fix","strategy":"do the verified thing","confidence":0.9,"tags":["ops"],"active":true}\n'
        '{"id":"raw","pattern":"User corrected: something","strategy":"raw transcript","confidence":0.6,"active":true}\n'
    )
    monkeypatch.setattr(rules, "RULES_PATH", str(canonical))

    result = rules.migrate_legacy_store(str(legacy))

    assert result == {"found": 2, "imported": 1, "duplicates": 0, "skipped": 1}
    imported = rules.load_all()
    assert [item["id"] for item in imported] == ["good"]
    assert "legacy-store-migration" in imported[0]["tags"]
