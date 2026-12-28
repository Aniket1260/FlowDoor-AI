import json

from app.config import Settings
from app.db.client import InMemoryRepository
from app.services.job_search import get_profile


def test_defaults_merge_existing_boards_and_removal_persists(tmp_path):
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text("target_ats_boards:\n  greenhouse: [customboard]\n", encoding="utf-8")
    cfg = Settings(_env_file=None, profile_yaml_path=str(profile_path))
    repo = InMemoryRepository()
    repo.set_bot_state("job_search_boards", json.dumps({"greenhouse": ["customboard"]}))
    boards = get_profile(cfg, repo)["target_ats_boards"]
    assert "cloudflare" in boards["greenhouse"]
    assert "customboard" in boards["greenhouse"]
    assert "Visa" in boards["smartrecruiters"]
    boards["greenhouse"].remove("cloudflare")
    repo.set_bot_state("job_search_boards", json.dumps(boards))
    assert "cloudflare" not in get_profile(cfg, repo)["target_ats_boards"]["greenhouse"]
