import json
import stat

import httpx
import pytest
import yaml

from conftest import INTERRUPT

AGENTS = "projects/alpha__proj_a/agents"


def test_projects_export_everything_across_pages(run):
    assert run("projects") == 0, run.stderr
    manifest = run.manifest
    assert manifest["complete"] is True and manifest["errors"] == []
    assert manifest["counts"] == {
        "agent-profiles": 1,
        "agents": 5,  # the archived one is left out
        "cron-triggers": 5,
        "machines": 1,
        "memory-files": 4,
        "memory-stores": 1,
        "model-grants": 1,
        "model-provider-configs": 1,
        "models": 1,
        "projects": 2,
        "secrets": 1,
        "skills": 1,
    }
    alpha = run.out / "projects/alpha__proj_a"
    assert len(json.loads((alpha / "cron-triggers.json").read_text())["data"]) == 5
    store = alpha / "memory-stores/notes__mst_1/files"
    assert (store / "deep/er/d.bin").read_bytes() == b"\x00\xff"
    assert (store / "c.md").read_bytes() == b"charlie"
    assert json.loads((alpha / "skills/s__skl_1.json").read_text())["skill_md"] == "# s"
    assert (run.out / "org/models/prov__mpc_1.json").exists()
    assert all((run.out / item["path"]).exists() for item in manifest["items"])


def test_definitions_for_every_config_shape(run):
    assert run("projects") == 0, run.stderr
    agents = run.out / AGENTS
    assert (agents / "twin__agt_1/config.yaml").read_text() == run.api.yaml_source  # verbatim
    from_json = yaml.safe_load((agents / "twin__agt_2/config.yaml").read_text())
    assert from_json == {"instruction": "from json"}
    flat = yaml.safe_load((agents / "flat__agt_3/config.yaml").read_text())
    assert flat == {"instruction": "flat one", "model": {"name": "m"}}
    assert (agents / "child__agt_4/config.yaml").read_text() == "instruction: generated\n"
    assert (agents / "twin__agt_1/config.record.json").exists()
    assert (agents / "twin__agt_1/config.compiled.json").exists()
    profile = run.out / "projects/alpha__proj_a/agent-profiles/twin__aprf_1"
    assert yaml.safe_load((profile / "config.yaml").read_text()) == {"instruction": "from json"}


def test_same_names_never_collide(run):
    run.api.projects.append({"id": "proj_c", "name": "Alpha"})
    assert run("projects") == 0, run.stderr
    assert run.dirs("projects/*") == ["alpha__proj_a", "alpha__proj_c", "beta__proj_b"]
    assert {"twin__agt_1", "twin__agt_2"} <= set(run.dirs(f"{AGENTS}/*"))


def test_files_and_directories_are_private(run):
    run.out.mkdir(mode=0o755)
    assert run("projects") == 0, run.stderr
    for path in [run.out, *run.out.rglob("*")]:
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600), path


def test_archived_and_subagents(run):
    assert run("agents", "--project", "Alpha") == 0, run.stderr
    assert run.dirs(f"{AGENTS}/*") == ["child__agt_4", "flat__agt_3", "twin__agt_1", "twin__agt_2"]
    run.out = run.tmp / "all"
    assert run("agents", "--project", "proj_a", "--include-archived") == 0
    assert "old__agt_5" in run.dirs(f"{AGENTS}/*")
    run.out = run.tmp / "by-name"
    assert run("agents", "--agent", "Old") == 2
    assert "--include-archived" in run.stderr and not run.out.exists()
    assert run("agents", "--agent", "agt_5") == 0
    assert run.dirs(f"{AGENTS}/*") == ["old__agt_5"]


def test_name_and_id_resolution(run):
    assert run("agents", "--org", "Acme", "--project", "Beta", "--agent", "Solo", org=False) == 0
    assert run.dirs("projects/*/agents/*") == ["solo__agt_6"]
    assert run.dirs("projects/*") == ["beta__proj_b"]


def test_ambiguous_and_unknown_names_list_candidates(run):
    assert run("agents", "--agent", "Twin") == 2
    assert "ambiguous" in run.stderr and "agt_1" in run.stderr and "agt_2" in run.stderr
    assert run("projects", "--project", "Gamma") == 2
    assert "unknown project" in run.stderr and "proj_a" in run.stderr and "proj_b" in run.stderr
    assert run("projects", "--org", "Nobody", org=False) == 2
    assert "org_two" in run.stderr
    assert not run.out.exists()


def test_org_from_environment_or_listed(run, monkeypatch):
    assert run("projects", org=False) == 2
    assert "org_one" in run.stderr and "org_two" in run.stderr and not run.out.exists()
    monkeypatch.setenv("OMNARA_ORG_ID", "org_one")
    assert run("projects", org=False) == 0


def test_non_empty_out_is_refused(run):
    run.out.mkdir()
    (run.out / "old.txt").write_text("old")
    assert run("projects") == 2
    assert "not an empty directory" in run.stderr and run.api.requests == []
    assert [p.name for p in run.out.iterdir()] == ["old.txt"]


def test_default_out_directory(run):
    assert run("agents", out=False) == 0
    assert len(list(run.tmp.glob("omnara-export-*T*Z/manifest.json"))) == 1


def test_unsafe_memory_paths_are_rejected(run):
    bad = ["/etc/evil", "../evil", "a/../../evil", "a\\..\\evil", ""]
    run.api.extra_entries = [{"path": p, "type": "file"} for p in bad]
    run.api.extra_entries.append({"path": "..", "type": "directory"})
    assert run("projects") == 1
    assert len(run.manifest["errors"]) == 6
    assert run.manifest["counts"]["memory-files"] == 4
    assert not list(run.tmp.rglob("evil"))
    downloaded = [u.params["path"] for u in run.api.requests if u.path.endswith("/file")]
    assert sorted(downloaded) == sorted(run.api.files)


def test_partial_failure_exits_1_and_says_so(run):
    run.api.fail["/agent-configs/acfg_json"] = [403]
    run.api.fail["/cron-triggers"] = [403]
    assert run("projects") == 1
    assert "INCOMPLETE" in run.stderr and "agt_2" in run.stderr
    manifest = run.manifest
    assert manifest["complete"] is False
    assert {e["status"] for e in manifest["errors"]} == {403}
    assert len(manifest["errors"]) == 4  # agent and profile config, cron triggers of both projects
    listing = json.loads((run.out / "projects/alpha__proj_a/cron-triggers.json").read_text())
    assert listing["complete"] is False
    assert (run.out / AGENTS / "twin__agt_2/agent.json").exists()
    assert (run.out / AGENTS / "twin__agt_1/config.yaml").exists()


def test_retries_are_bounded_and_selective(run):
    run.api.fail["/agents/agt_1"] = [429, 503, 200]
    assert run("agents", "--agent", "agt_1") == 0, run.stderr
    assert len(run.sleeps) == 2
    run.sleeps.clear()
    run.out = run.tmp / "second"
    run.api.fail["/agents/agt_1"] = [424]
    assert run("agents", "--agent", "agt_1") == 1
    assert len(run.sleeps) == 3


def test_auth_failure_exits_3_with_nothing_written(run):
    run.api.fail["/orgs"] = [401]
    assert run("projects") == 3
    assert not run.out.exists() and run.sleeps == []


@pytest.mark.parametrize(("failure", "where"), [(401, "run aborted"), (INTERRUPT, "run interrupted")])
def test_stopping_midway_still_finalises_the_manifest(run, failure, where):
    run.api.fail["/agents/agt_2"] = [failure]
    assert run("projects") == 1
    manifest = run.manifest
    assert manifest["complete"] is False and manifest["finished_at"]
    assert [e["where"] for e in manifest["errors"]] == [where]
    assert manifest["counts"]["agents"] == 1 and len(manifest["items"]) == sum(manifest["counts"].values())
    assert not any("proj_b/cron-triggers" in u.path for u in run.api.requests)


@pytest.mark.parametrize("cursor", ["missing", 7, False, ""])
def test_a_malformed_cursor_is_not_the_last_page(run, cursor):
    run.api.cursor_override = {"next_cursor": cursor}
    assert run("projects") == 3
    assert "next_cursor" in run.stderr and not run.out.exists()


def test_token_is_redacted_from_error_code_and_message(run):
    run.api.fail["/cron-triggers"] = [403]
    assert run("projects") == 1  # the run fixture checks output and files for the token
    assert run.manifest["errors"][0]["code"] == "boom [token]"


def test_nothing_exported_exits_3(run):
    run.api.fail["/agents"] = [403]
    assert run("agents") == 3
    assert run.manifest["complete"] is False


def test_missing_token_and_insecure_base(run, monkeypatch):
    monkeypatch.setenv("OMNARA_API", "http://example.com/v1")
    assert run("projects") == 2
    monkeypatch.delenv("OMNARA_API")
    monkeypatch.delenv("OMNARA_TOKEN")
    assert run("projects") == 3
    assert "no token" in run.stderr


def answer(**body):
    return lambda response: httpx.Response(200, json=body)


@pytest.mark.parametrize("digest", [None, "sha256:" + "0" * 64])
def test_memory_file_needs_a_matching_digest(run, digest):
    headers = {"X-Omnara-File-Digest": digest} if digest else {}
    run.api.alter["/memory-stores/mst_1/file"] = lambda r: httpx.Response(200, content=b"?", headers=headers)
    assert run("projects") == 1
    assert len(run.manifest["errors"]) == 4 and "digest" in run.manifest["errors"][0]["message"]
    assert not list(run.out.glob("projects/*/memory-stores/*/files/**/*.md"))
    assert "memory-files" not in run.manifest["counts"]


@pytest.mark.parametrize("source", ["", "{}", "- a list", "just text"])
def test_generated_source_must_be_a_non_empty_mapping(run, source):
    run.api.alter["/generated-source"] = answer(source=source)
    assert run("agents", "--agent", "agt_4") == 1
    assert not (run.out / AGENTS / "child__agt_4/config.yaml").exists()


@pytest.mark.parametrize("source_format", ["yaml", "json"])
def test_empty_definition_is_an_error(run, source_format):
    run.api.configs["acfg_yaml"] |= {"source": "{}", "source_format": source_format}
    assert run("agents", "--agent", "agt_1") == 1
    assert not (run.out / AGENTS / "twin__agt_1/config.yaml").exists()


@pytest.mark.parametrize(
    "detail",
    [
        {"agent": {"id": "agt_2"}, "mcp_connections": []},
        {"agent": {"id": "agt_1", "current_config_id": "acfg_yaml"}},
    ],
)
def test_wrong_agent_detail_is_not_saved_or_counted(run, detail):
    run.api.alter["/agents/agt_1"] = answer(**detail)
    assert run("agents", "--agent", "agt_1") == 1
    assert not list(run.out.rglob("agent.json"))
    assert "agents" not in run.manifest["counts"]


def test_wrong_skill_detail_is_not_saved(run):
    run.api.alter["/skills/skl_1"] = answer()
    assert run("projects") == 1
    assert not list(run.out.glob("projects/*/skills/*.json"))


def test_an_agent_without_a_config_is_complete(run):
    del run.api.agents["proj_a"][0]["current_config_id"]
    assert run("agents", "--agent", "agt_1") == 0, run.stderr
    assert [p.name for p in (run.out / AGENTS / "twin__agt_1").iterdir()] == ["agent.json"]
    item = next(i for i in run.manifest["items"] if i["type"] == "agents")
    assert item["config"] is None


def test_a_late_listing_failure_keeps_the_listed_agents(run):
    run.api.fail["/proj_a/agents"] = [200, 403]
    assert run("agents", "--project", "proj_a") == 1
    assert run.dirs(f"{AGENTS}/*") == ["twin__agt_1", "twin__agt_2"]
    assert run.manifest["complete"] is False
    run.out = run.tmp / "selected"
    run.api.fail["/proj_a/agents"] = [200, 403]
    assert run("agents", "--project", "proj_a", "--agent", "agt_1") == 3
    assert not run.out.exists()


def test_out_filled_while_listing_is_refused(run):
    def fill(response):
        run.out.mkdir(exist_ok=True)
        (run.out / "old.txt").write_text("old")
        return response

    run.api.alter["/agents"] = fill
    assert run("agents") == 2
    assert [p.name for p in run.out.iterdir()] == ["old.txt"]


@pytest.mark.parametrize("port", ["bad", "99999"])
def test_bad_api_port_is_a_usage_error(run, monkeypatch, port):
    monkeypatch.setenv("OMNARA_API", f"https://example.invalid:{port}/v1")
    assert run("projects") == 2
    assert run.api.requests == []
