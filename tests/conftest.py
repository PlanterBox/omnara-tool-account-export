"""A fake Omnara API with synthetic data, served through httpx.MockTransport."""

import hashlib
import json

import httpx
import pytest

from omnara_utils import cli

TOKEN = "test-token-do-not-write"
WHEN = "2030-01-01T00:00:00Z"
ORG = "org_one"
INTERRUPT = 0  # in FakeApi.fail: the user presses Ctrl-C during this request


def config(ident, **fields):
    return {
        "id": ident,
        "org_id": ORG,
        "project_id": "proj_a",
        "created_at": WHEN,
        "effective_definition_hash": "h",
        "compiled_definition": {"instruction": "compiled"},
        **fields,
    }


def agent(ident, name, config_id, **fields):
    return {"id": ident, "name": name, "state": "active", "current_config_id": config_id, **fields}


class FakeApi:
    """Serves two-row pages, so every list longer than that is paginated."""

    page_size = 2
    cursor_override: dict = {}  # replaces next_cursor in list responses; "missing" drops it

    def __init__(self):
        self.methods: list[str] = []
        self.requests: list[httpx.URL] = []
        self.alter: dict = {}  # path suffix -> function(normal response) giving the answer instead
        self.fail: dict[str, list[int]] = {}  # path suffix -> statuses to answer first (all, if one)
        self.orgs = [{"id": ORG, "name": "Acme"}, {"id": "org_two", "name": "Other"}]
        self.projects = [{"id": "proj_a", "name": "Alpha"}, {"id": "proj_b", "name": "Beta"}]
        self.agents = {
            "proj_a": [
                agent("agt_1", "Twin", "acfg_yaml"),
                agent("agt_2", "Twin", "acfg_json"),
                agent("agt_3", "Flat", "acfg_flat"),
                agent("agt_4", "Child", "acfg_bare", parent_agent_id="agt_3"),
                agent("agt_5", "Old", "acfg_yaml", state="archived"),
            ],
            "proj_b": [agent("agt_6", "Solo", "acfg_yaml")],
        }
        self.yaml_source = "# kept\ninstruction: Say yes\nmodel:\n  name: m\nflag: on\n"
        self.configs = {
            "acfg_yaml": config("acfg_yaml", source=self.yaml_source, source_format="yaml"),
            "acfg_json": config(
                "acfg_json", source=json.dumps({"instruction": "from json"}), source_format="json"
            ),
            "acfg_flat": config("acfg_flat", instruction="flat one", model={"name": "m"}),
            "acfg_bare": config("acfg_bare"),
        }
        self.lists = {
            "agent-profiles": [{"id": "aprf_1", "name": "Twin", "current_config_id": "acfg_json"}],
            "cron-triggers": [{"id": f"cron_{i}", "name": f"c{i}"} for i in range(5)],
            "integrations": [],
            "secrets": [{"secret": {"id": "sec_1", "name": "k", "payload_keys": ["value"]}}],
            "model-grants": [{"grant": {"id": "pmog_1"}}],
            "machine-grants": [],
            "machine-pool-grants": [],
            "skills": [{"skill": {"id": "skl_1", "name": "s"}}],
            "memory-stores": [{"id": "mst_1", "name": "notes"}],
        }
        self.org_lists = {
            "model-provider-configs": [{"id": "mpc_1", "name": "prov"}],
            "model-provider-configs/mpc_1/models": [{"id": "mdl_1", "name": "m"}],
            "machines": [{"id": "mch_1", "display_name": "box"}],
            "machine-pools": [],
        }
        self.files = {"a.md": b"alpha", "b.md": b"bravo", "c.md": b"charlie", "deep/er/d.bin": b"\x00\xff"}
        self.extra_entries: list[dict] = []

    def page(self, rows, params):
        start = int(params.get("cursor", 0))
        end = start + self.page_size
        body = {"data": rows[start:end], "next_cursor": str(end) if end < len(rows) else None}
        body |= self.cursor_override
        if body["next_cursor"] == "missing":
            del body["next_cursor"]
        return httpx.Response(200, json=body)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.methods.append(request.method)
        self.requests.append(request.url)
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert request.headers["User-Agent"].startswith("omnara-utils/")
        path = request.url.path.removeprefix("/v1")
        params = dict(request.url.params)
        for suffix, statuses in self.fail.items():
            if path.endswith(suffix) and statuses:
                status = statuses[0] if len(statuses) == 1 else statuses.pop(0)
                if status == INTERRUPT:
                    raise KeyboardInterrupt
                if status != 200:
                    body = {"code": f"boom {TOKEN}", "error": f"failed {TOKEN}"}
                    return httpx.Response(status, json=body)
        response = self.route(path.strip("/").split("/"), params)
        for suffix, change in self.alter.items():
            if path.endswith(suffix):
                return change(response)
        return response

    def route(self, parts, params):
        missing = httpx.Response(404, json={"code": "not_found", "error": "not found"})
        if parts == ["orgs"]:
            return httpx.Response(200, json={"data": self.orgs})
        rest = parts[2:]
        if rest == ["projects"]:
            return self.page(self.projects, params)
        if rest[0] == "skills":
            return httpx.Response(200, json={"id": rest[1], "skill_md": "# s", "files": []})
        if rest[0] != "projects":
            key = "/".join(rest)
            return self.page(self.org_lists[key], params) if key in self.org_lists else missing
        project, rest = rest[1], rest[2:]
        agents = self.agents.get(project, [])
        if rest == ["agents"]:
            rows = [
                a
                for a in agents
                if (params.get("include_archived") == "true" or a["state"] != "archived")
                and (params.get("include_subagents") == "true" or "parent_agent_id" not in a)
            ]
            return self.page(rows, params)
        if rest[0] == "agents":
            found = next(a for a in agents if a["id"] == rest[1])
            return httpx.Response(200, json={"agent": found, "machine_ids": [], "mcp_connections": []})
        if rest[0] == "agent-configs":
            if rest[2:] == ["generated-source"]:
                return httpx.Response(200, json={"source": "instruction: generated\n"})
            return httpx.Response(200, json=self.configs[rest[1]])
        if rest[0] == "memory-stores" and len(rest) == 3:
            return self.memory(rest[2], params)
        rows = self.lists[rest[0]] if project == "proj_a" else []
        return self.page(rows, params)

    def memory(self, what, params):
        if what == "file":
            data = self.files.get(params["path"], b"evil")
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
            return httpx.Response(200, content=data, headers={"X-Omnara-File-Digest": digest})
        folder = params.get("path", "")
        prefix = folder + "/" if folder else ""
        entries = {}
        for path in self.files:
            if path.startswith(prefix):
                head, sep, _ = path[len(prefix) :].partition("/")
                entries[head] = {"path": prefix + head, "type": "directory" if sep else "file"}
        extra = [] if folder else self.extra_entries
        return self.page([entries[k] for k in sorted(entries)] + extra, params)


class Run:
    def __init__(self, tmp_path, capsys):
        self.tmp, self.capsys = tmp_path, capsys
        self.api = FakeApi()
        self.out = tmp_path / "export"
        self.sleeps: list[float] = []

    def __call__(self, *args, out=True, org=True):
        argv = list(args)
        if org:
            argv += ["--org", ORG]
        if out:
            argv += ["--out", str(self.out)]
        code = cli.main(argv, transport=httpx.MockTransport(self.api), sleep=self.sleeps.append)
        captured = self.capsys.readouterr()
        self.stdout, self.stderr = captured.out, captured.err
        assert TOKEN not in self.stdout + self.stderr
        return code

    @property
    def manifest(self):
        return json.loads((self.out / "manifest.json").read_text())

    def dirs(self, pattern):
        return sorted(p.name for p in self.out.glob(pattern))


@pytest.fixture
def run(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OMNARA_TOKEN", TOKEN)
    monkeypatch.delenv("OMNARA_API", raising=False)
    monkeypatch.delenv("OMNARA_ORG_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    instance = Run(tmp_path, capsys)
    yield instance
    assert set(instance.api.methods) <= {"GET"}
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert TOKEN.encode() not in path.read_bytes()
