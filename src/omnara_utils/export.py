"""What gets exported, and where it lands. A failed item is recorded and the rest carry on."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import yaml

from .api import ApiError, Client
from .files import check_id, dir_name, safe_target, write_bytes, write_json

# Fields of an agent config record that are not part of the definition.
ENVELOPE = {
    "id",
    "org_id",
    "project_id",
    "created_at",
    "effective_definition_hash",
    "instruction_hash",
    "source",
    "source_format",
    "compiled_definition",
}
# Project lists saved as they are: (endpoint, key under which a row nests the resource).
PROJECT_LISTS = (
    ("cron-triggers", None),
    ("integrations", None),
    ("secrets", "secret"),  # metadata only: the API never returns secret values
    ("model-grants", "grant"),
    ("machine-grants", "grant"),
    ("machine-pool-grants", "grant"),
)


class Exporter:
    def __init__(self, client: Client, org: dict, out: Path):
        self.client, self.org, self.out = client, org, out
        self.org_path = f"/orgs/{check_id(org['id'])}"
        self.items: list[dict] = []
        self.errors: list[dict] = []
        self.counts: Counter[str] = Counter()

    @contextmanager
    def attempt(self, where: str):
        """Record a failure of one item. A rejected token ends the run."""
        try:
            yield
        except ApiError as exc:
            if exc.status == 401:
                raise
            self.errors.append({"where": where, "status": exc.status, "code": exc.code, "message": str(exc)})
        except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError) as exc:
            self.errors.append({"where": where, "message": f"{type(exc).__name__}: {exc}"[:300]})

    def record(self, kind: str, resource: dict, path: Path) -> dict:
        item = {
            "type": kind,
            "id": resource.get("id"),
            "name": resource.get("name") or resource.get("display_name"),
            "path": str(path.relative_to(self.out)),
        }
        self.counts[kind] += 1
        self.items.append(item)
        return item

    def rows(self, where: str, path: str, params: dict | None = None) -> tuple[list[dict], bool]:
        """A whole list, or as much as could be read and False."""
        rows: list[dict] = []
        with self.attempt(where):
            for row in self.client.pages(path, params):
                rows.append(row)
            return rows, True
        return rows, False

    def save_list(
        self, kind: str, directory: Path, path: str, nested: str | None = None, name: str | None = None
    ) -> list[dict]:
        target = directory / f"{name or kind}.json"
        rows, complete = self.rows(str(target.relative_to(self.out)), path)
        with self.attempt(str(target.relative_to(self.out))):
            write_json(target, {"complete": complete, "data": rows})
            for row in rows:
                self.record(kind, row[nested] if nested else row, target)
        return rows

    def org_metadata(self) -> None:
        """What configs refer to by name: providers and models, machines, pools."""
        directory = self.out / "org"
        with self.attempt("org/org.json"):
            write_json(directory / "org.json", self.org)
        providers = self.save_list(
            "model-provider-configs", directory, f"{self.org_path}/model-provider-configs"
        )
        for provider in providers:
            with self.attempt(f"models of provider {provider.get('id')}"):
                name = dir_name(provider.get("name"), provider["id"])
                path = f"{self.org_path}/model-provider-configs/{provider['id']}/models"
                self.save_list("models", directory / "models", path, name=name)
        self.save_list("machines", directory, f"{self.org_path}/machines")
        self.save_list("machine-pools", directory, f"{self.org_path}/machine-pools")

    def project_dir(self, project: dict) -> Path:
        return self.out / "projects" / dir_name(project.get("name"), project["id"])

    def project_path(self, project: dict) -> str:
        return f"{self.org_path}/projects/{check_id(project['id'])}"

    def project_record(self, project: dict) -> None:
        with self.attempt(f"project {project.get('id')}"):
            target = self.project_dir(project) / "project.json"
            write_json(target, project)
            self.record("projects", project, target)

    def agent(self, project: dict, listed: dict) -> None:
        with self.attempt(f"agent {listed.get('id')}"):
            directory = self.project_dir(project) / "agents" / dir_name(listed.get("name"), listed["id"])
            base = self.project_path(project)
            detail = self.client.json(f"{base}/agents/{listed['id']}")
            agent = detail["agent"]
            if agent["id"] != listed["id"] or not isinstance(detail.get("mcp_connections"), list):
                raise ValueError("the agent detail has another id or no mcp_connections")
            write_json(directory / "agent.json", detail)
            item = self.record("agents", agent, directory)
            if agent.get("current_config_id") is None:  # optional in the API: nothing to export
                item["config"] = None
                return
            with self.attempt(f"config of agent {listed['id']}"):
                self.config(base, agent["current_config_id"], directory)

    def profile(self, project: dict, profile: dict) -> None:
        with self.attempt(f"agent profile {profile.get('id')}"):
            directory = self.project_dir(project) / "agent-profiles"
            directory /= dir_name(profile.get("name"), profile["id"])
            write_json(directory / "profile.json", profile)
            self.record("agent-profiles", profile, directory)
            self.config(self.project_path(project), profile.get("current_config_id"), directory)

    def config(self, project_path: str, config_id, directory: Path) -> None:
        """config.record.json (as served), config.compiled.json and the definition as config.yaml."""
        path = f"{project_path}/agent-configs/{check_id(config_id)}"
        record = self.client.json(path)
        write_json(directory / "config.record.json", record)
        if record.get("compiled_definition") is not None:
            write_json(directory / "config.compiled.json", record["compiled_definition"])
        source = record.get("source")
        text = None  # set when there is YAML to keep exactly: re-serialising could change values
        if isinstance(source, str) and source.strip():
            if record.get("source_format") == "json":
                definition = json.loads(source)
            else:
                text, definition = source, yaml.safe_load(source)
        elif record.get("instruction"):
            definition = {key: value for key, value in record.items() if key not in ENVELOPE}
        else:
            text = self.client.json(f"{path}/generated-source")["source"]
            definition = yaml.safe_load(text)
        if not isinstance(definition, dict) or not definition:
            raise ValueError("the config definition is not a non-empty mapping")
        if text is None:
            text = yaml.safe_dump(definition, sort_keys=False, allow_unicode=True, width=100)
        write_bytes(directory / "config.yaml", text.encode())

    def project(self, project: dict, agents: list[dict]) -> None:
        self.project_record(project)
        with self.attempt(f"project {project.get('id')}"):
            directory = self.project_dir(project)
            base = self.project_path(project)
            for agent in agents:
                self.agent(project, agent)
            profiles, _ = self.rows(f"agent profiles of {project['id']}", f"{base}/agent-profiles")
            for profile in profiles:
                self.profile(project, profile)
            for kind, nested in PROJECT_LISTS:
                self.save_list(kind, directory, f"{base}/{kind}", nested)
            for row in self.save_list("skills", directory, f"{base}/skills", "skill"):
                with self.attempt(f"skill in project {project['id']}"):
                    self.skill(row["skill"], directory)
            for store in self.save_list("memory-stores", directory, f"{base}/memory-stores"):
                with self.attempt(f"memory store {store.get('id')}"):
                    self.memory_store(base, store, directory)

    def skill(self, skill: dict, directory: Path) -> None:
        """The single read adds SKILL.md and the file list; the API serves no other file contents."""
        full = self.client.json(f"{self.org_path}/skills/{check_id(skill['id'])}")
        if full.get("id") != skill["id"]:
            raise ValueError(f"the skill detail does not carry the id {skill['id']}")
        write_json(directory / "skills" / f"{dir_name(skill.get('name'), skill['id'])}.json", full)

    def memory_store(self, project_path: str, store: dict, directory: Path) -> None:
        directory = directory / "memory-stores" / dir_name(store.get("name"), store["id"])
        write_json(directory / "store.json", store)
        base = f"{project_path}/memory-stores/{store['id']}"
        pending, seen = [""], {""}
        while pending:
            folder = pending.pop()
            where = f"memory store {store['id']} folder {folder!r}"
            entries, _ = self.rows(where, f"{base}/files", {"path": folder} if folder else None)
            for entry in entries:
                with self.attempt(f"memory store {store['id']} entry {entry.get('path')!r}"):
                    path = entry["path"]
                    target = safe_target(directory / "files", path)
                    if entry["type"] == "directory":
                        if path not in seen:
                            seen.add(path)
                            pending.append(path)
                        continue
                    response = self.client.get(f"{base}/file", {"path": path})
                    actual = "sha256:" + hashlib.sha256(response.content).hexdigest()
                    if response.headers.get("X-Omnara-File-Digest") != actual:
                        raise ValueError("the server's file digest is missing or does not match the bytes")
                    write_bytes(target, response.content)
                    self.record("memory-files", {"name": path}, target)
