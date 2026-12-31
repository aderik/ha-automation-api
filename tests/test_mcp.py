"""Self-check for the MCP endpoint. Runs without Home Assistant installed:

    python3 tests/test_mcp.py

Home Assistant, aiohttp and voluptuous are replaced by mocks, so this covers
the JSON-RPC layer, the generated tool schemas and the in-process dispatch to
the REST views — not Home Assistant itself.
"""

import asyncio
from contextlib import asynccontextmanager
import importlib.abc
import importlib.machinery
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

STUBBED = ("homeassistant", "aiohttp", "voluptuous", "probatio")


class _StubFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path, target=None):
        if name.split(".")[0] in STUBBED:
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
        return None

    def create_module(self, spec):
        return MagicMock(name=spec.name)

    def exec_module(self, module):
        pass


class FakeView:
    def json(self, result, status_code=200):
        return SimpleNamespace(body=json.dumps(result).encode(), status=status_code)


class Unauthorized(Exception):
    pass


class HomeAssistantError(Exception):
    pass


sys.meta_path.insert(0, _StubFinder())
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import homeassistant.components.http  # noqa: E402
import homeassistant.exceptions  # noqa: E402
import homeassistant.helpers.json  # noqa: E402

homeassistant.components.http.HomeAssistantView = FakeView
homeassistant.exceptions.Unauthorized = Unauthorized
homeassistant.exceptions.HomeAssistantError = HomeAssistantError
homeassistant.helpers.json.json_dumps = json.dumps

from custom_components.automation_api import mcp  # noqa: E402


HASS = MagicMock()  # the hass every request gets; tests hang fakes on it


def rpc(method, params=None, *, admin=True, notification=False, query=None):
    msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if not notification:
        msg["id"] = 1
    request = MagicMock()
    request.app = {"hass": HASS}
    request.query = query or {}
    request.json = AsyncMock(return_value=msg)
    request.__getitem__.return_value = SimpleNamespace(is_admin=admin, id="user-1")
    request.headers = {"Authorization": "Bearer t0ken"}
    resp = asyncio.run(mcp.McpView().post(request))
    return json.loads(resp.body) if isinstance(resp, SimpleNamespace) else resp


def call(tool, /, **arguments):
    result = rpc("tools/call", {"name": tool, "arguments": arguments})["result"]
    return result["isError"], result["content"][0]["text"]


def main():
    # initialize: echo a supported protocol version, fall back otherwise
    init = rpc("initialize", {"protocolVersion": "2025-03-26"})["result"]
    assert init["protocolVersion"] == "2025-03-26"
    assert init["capabilities"] == {"tools": {}}
    assert (
        rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"]
        == mcp.DEFAULT_PROTOCOL_VERSION
    )

    # notifications get 202 and no body
    rpc("notifications/initialized", notification=True)
    mcp.web.Response.assert_called_with(status=202)

    # tools/list: all tools, schemas derived from the signatures
    tools = {t["name"]: t for t in rpc("tools/list")["result"]["tools"]}
    assert len(tools) == 102, len(tools)
    # everyday tools lead the list, and the instructions name each of them
    assert tuple(tools)[: len(mcp.CORE_TOOLS)] == mcp.CORE_TOOLS
    assert all(name in init["instructions"] for name in mcp.CORE_TOOLS)
    # ?tools=core: only the everyday tools, listed and callable
    core = {"query": {"tools": "core"}}
    listed = [t["name"] for t in rpc("tools/list", **core)["result"]["tools"]]
    assert tuple(listed) == mcp.CORE_TOOLS, listed
    told = rpc("initialize", **core)["result"]["instructions"]
    assert "list_entities" in told and "other tools" not in told, told
    assert "other tools" in init["instructions"]
    refused = rpc("tools/call", {"name": "delete_automation"}, **core)["error"]
    assert refused["code"] == -32602 and "delete_automation" in refused["message"], refused
    areas_call = rpc("tools/call", {"name": "list_areas"}, **core)
    assert "result" in areas_call, areas_call
    # a typo must not hand out every tool
    for method in ("initialize", "tools/list", "tools/call"):
        typo = rpc(method, {"name": "list_areas"}, query={"tools": "cor"})
        assert "core" in typo["error"]["message"], typo
    # models copy the example: "40%" sent as brightness 40 is 16%
    for name in ("call_service", "bulk_control"):
        assert re.search(r"brightness_pct\W+40", tools[name]["description"]), name
    schema = tools["create_dashboard"]["inputSchema"]
    assert schema["required"] == ["url_path", "title"]
    assert schema["properties"]["show_in_sidebar"] == {"type": "boolean"}
    assert schema["properties"]["icon"] == {"type": "string"}
    schema = tools["replace_dashboard_view"]["inputSchema"]
    assert schema["properties"]["view_index"] == {"type": "integer"}
    assert schema["properties"]["view"] == {"type": "object"}
    schema = tools["upsert_helper"]["inputSchema"]
    assert schema["required"] == ["domain", "config"], schema
    assert schema["properties"]["helper_id"] == {"type": "string"}
    assert schema["properties"]["config"] == {"type": "object"}
    assert tools["list_entities"]["inputSchema"]["properties"]["domain"] == {"type": "string"}
    assert not {"get_managed_package", "upsert_notify_group"} & tools.keys()
    # installing and removing is the store's job, with the user in front of it
    assert not {"hacs_download", "hacs_remove"} & tools.keys() and "hacs_search" in tools
    schema = tools["get_operation_status"]["inputSchema"]
    assert schema["required"] == ["operation_ids"] and schema["properties"] == {
        "operation_ids": {"type": "array"},
        "timeout_seconds": {"type": "number"},
    }, schema
    assert tools["list_areas"]["description"].startswith("List every area")

    mcp.views.log = AsyncMock()

    # input helpers are ordinary UI helpers: made, changed and removed through
    # the websocket commands of their integration, as the caller
    from custom_components.automation_api import helpers

    stored, helper_sent = {}, []

    @asynccontextmanager
    async def fake_helpers(hass, token, error):
        async def command(type_, **fields):
            helper_sent.append((token, type_, dict(fields)))
            domain, command = type_.split("/")
            items = stored.setdefault(domain, {})
            if command == "list":
                return list(items.values())
            if command == "create":
                if "name" not in fields:
                    raise error("required key not provided @ data['name'] (invalid_format)")
                item = {**fields, "id": fields["name"].lower().replace(" ", "_")}
            else:
                item = {**fields, "id": fields.pop(f"{domain}_id")}
                item.pop(f"{domain}_id")
                if command == "delete":
                    del items[item["id"]]
                    return None
            items[item["id"]] = item
            return item

        yield command

    helpers._connect = fake_helpers
    helpers.er = SimpleNamespace(
        async_get=lambda hass: SimpleNamespace(
            async_get_entity_id=lambda domain, platform, unique_id: f"{domain}.{unique_id}"
        )
    )

    # tools/call goes through the REST view: path args, body, JSON result
    is_error, text = call("upsert_helper", domain="input_boolean", config={"name": "Bell On"})
    assert not is_error, text
    bell = {"name": "Bell On", "id": "bell_on", "entity_id": "input_boolean.bell_on"}
    assert json.loads(text) == {"status": "ok", "domain": "input_boolean", "helper": bell}
    assert helper_sent[-1] == ("t0ken", "input_boolean/create", {"name": "Bell On"})
    assert call("list_helpers", domain="input_boolean") == (
        False,
        json.dumps({"items": {"bell_on": bell}}),
    )
    assert json.loads(call("get_helper", domain="input_boolean", helper_id="bell_on")[1]) == bell

    # a 4xx from the view becomes a tool error
    is_error, text = call("list_helpers", domain="bogus")
    assert is_error and "HTTP 400" in text and "unsupported helper domain" in text
    is_error, text = call("upsert_helper", domain="input_boolean", config={"icon": "mdi:bell"})
    assert is_error and "HTTP 400" in text and "required key" in text, text
    is_error, text = call("upsert_helper", domain="input_boolean", config={"name": "n", "id": "x"})
    assert is_error and "leave out 'id'" in text, text
    is_error, text = call("upsert_helper", domain="input_boolean", config={"name": "n", "type": "x"})
    assert is_error and "['type'] are not fields" in text, text

    # with an id the helper gets a full new config; one read back from the
    # list may be sent as it came
    is_error, text = call(
        "upsert_helper", domain="input_boolean", helper_id="bell_on",
        config={**bell, "name": "Bell", "icon": "mdi:bell"},
    )
    assert not is_error and json.loads(text)["helper"]["icon"] == "mdi:bell", text
    assert helper_sent[-1][1:] == (
        "input_boolean/update",
        {"input_boolean_id": "bell_on", "name": "Bell", "icon": "mdi:bell"},
    ), helper_sent[-1]
    is_error, text = call("upsert_helper", domain="input_boolean", helper_id="nope", config={"name": "n"})
    assert is_error and "HTTP 404" in text, text
    assert call("delete_helper", domain="input_boolean", helper_id="bell_on")[0] is False
    assert stored["input_boolean"] == {}
    is_error, text = call("delete_helper", domain="input_boolean", helper_id="bell_on")
    assert is_error and "HTTP 404" in text, text

    # automations and scripts are saved through the config API of their
    # editors, as the caller; this integration writes no YAML
    from custom_components.automation_api import config_api

    saved, requests = {"automation": {}, "script": {}, "scene": {}}, []

    async def fake_request(hass, token, error, method, path, body=None):
        requests.append((token, method, path, body))
        domain, key = path.split("/")[3], path.split("/")[5]
        items = saved[domain]
        if method == "POST":
            if body.get("mode") == "bogus":
                return 400, {"message": "Message malformed: bad mode"}
            items[key] = body
        elif key not in items:
            return (400 if method == "DELETE" else 404), {"message": "Resource not found"}
        elif method == "GET":
            return 200, items[key]
        else:
            del items[key]
        return 200, {"result": "ok"}

    config_api._request = fake_request
    HASS.services.async_call = AsyncMock()
    # voluptuous is a stub here: stand in for the defaults of the schema
    mcp.views.CREATE_SCHEMA = lambda data: {"description": "", "condition": [], "mode": "single", **data}

    is_error, text = call(
        "create_or_update_automation", id="a1", name="A",
        trigger=[{"trigger": "sun", "event": "sunset"}], action=[{"action": "light.turn_on"}],
    )
    assert not is_error and json.loads(text) == {"status": "ok", "id": "a1"}, text
    assert requests[-1] == (
        "t0ken",
        "POST",
        "/api/config/automation/config/a1",
        {
            "alias": "A", "description": "",
            "trigger": [{"trigger": "sun", "event": "sunset"}], "condition": [],
            "action": [{"action": "light.turn_on"}], "mode": "single",
        },
    ), requests[-1]
    # loaded on return: the config API itself only reloads in the background
    HASS.services.async_call.assert_awaited_with(
        "automation", "reload", {"id": "a1"}, blocking=True
    )
    is_error, text = call(
        "create_or_update_automation", id="a2", name="B", trigger=[], action=[], mode="bogus"
    )
    assert HASS.services.async_call.await_count == 1
    assert is_error and "Message malformed: bad mode (HTTP 400)" in text, text
    assert call("delete_automation", automation_id="a1")[0] is False and not saved["automation"]
    assert [r[1] for r in requests[-2:]] == ["GET", "DELETE"], requests[-2:]
    is_error, text = call("delete_automation", automation_id="a1")
    assert is_error and "HTTP 404" in text, text

    script = {"alias": "S", "sequence": [{"action": "light.turn_off"}]}
    is_error, text = call("create_or_update_script", script_id="s1", config=script)
    assert not is_error and json.loads(text)["entity_id"] == "script.s1", text
    assert requests[-1] == ("t0ken", "POST", "/api/config/script/config/s1", script)
    HASS.services.async_call.assert_awaited_with("script", "reload", {}, blocking=True)
    assert json.loads(call("get_script", script_id="s1")[1]) == script
    is_error, text = call("get_script", script_id="nope")
    assert is_error and "HTTP 404" in text, text
    assert call("delete_script", script_id="s1")[0] is False and not saved["script"]
    asyncio.run(config_api.get(HASS, "t", "script", "a/b"))
    assert requests[-1][2] == "/api/config/script/config/a%2Fb", requests[-1]

    # scenes go the same way; their entity id comes from the registry, since
    # Home Assistant names the entity after the scene and not after its id
    registry_stub = mcp.views.entity_registry
    mcp.views.entity_registry = SimpleNamespace(
        async_get=lambda hass: SimpleNamespace(
            async_get_entity_id=lambda domain, platform, unique_id: (
                "scene.movie_night" if (domain, platform, unique_id) == ("scene", "homeassistant", "m1") else None
            )
        )
    )
    scene = {"name": "Movie night", "entities": {"light.tv": {"state": "on", "brightness": 80}}}
    is_error, text = call("create_or_update_scene", scene_id="m1", config=scene)
    assert not is_error and json.loads(text) == {
        "status": "ok", "id": "m1", "entity_id": "scene.movie_night",
    }, text
    assert requests[-1] == ("t0ken", "POST", "/api/config/scene/config/m1", scene)
    HASS.services.async_call.assert_awaited_with("scene", "reload", {}, blocking=True)
    assert json.loads(call("get_scene", scene_id="m1")[1]) == scene
    assert call("delete_scene", scene_id="m1")[0] is False and not saved["scene"]
    is_error, text = call("delete_scene", scene_id="m1")
    assert is_error and "HTTP 404" in text, text
    mcp.views.entity_registry = registry_stub

    # template entities and history_stats sensors are config entries: made
    # with the config flow of their integration, changed with its options flow
    from custom_components.automation_api import helper_entries

    class Invalid(Exception):
        pass

    helper_entries.vol.Invalid = Invalid
    helper_entries.er = SimpleNamespace(
        async_get=lambda hass: None,
        async_entries_for_config_entry=lambda registry, entry_id: [
            SimpleNamespace(entity_id=f"sensor.of_{entry_id}")
        ],
    )

    class Marker:
        """A key of a schema, as voluptuous wraps it."""

        def __init__(self, schema):
            self.schema = schema

    def form(*fields, required=()):
        schema = SimpleNamespace(schema={Marker(f): None for f in fields})
        return {"type": "form", "data_schema": schema, "required": required}

    # domain -> the steps of its config flow and of its options flow
    FLOWS = {
        "template": (
            [
                {"type": "menu", "menu_options": ["binary_sensor", "sensor"]},
                form("name", "state", "unit_of_measurement", required=("name", "state")),
            ],
            [form("state", "unit_of_measurement", required=("state",))],
        ),
        "history_stats": (
            [
                form("name", "entity_id", "type", required=("entity_id",)),
                form("entity_id", "start", "end", "duration"),
            ],
            [form("entity_id", "start", "end", "duration")],
        ),
    }
    entries, aborted = {}, []

    class Flows:
        """A flow manager that walks the steps above."""

        def __init__(self, options):
            self.options = options

        def _show(self):
            if self.at == len(self.steps):
                if self.options:
                    self.entry.options = self.data
                else:
                    self.entry = SimpleNamespace(
                        entry_id=f"e{len(entries) + 1}", domain=self.domain,
                        title=self.data.get("name"), options=self.data,
                    )
                    entries[self.entry.entry_id] = self.entry
                return {"type": "create_entry", "result": self.entry}
            return {**self.steps[self.at], "flow_id": "f1", "errors": self.errors}

        async def async_init(self, handler, context):
            self.entry = entries.get(handler)
            self.domain = self.entry.domain if self.options else handler
            self.steps = FLOWS[self.domain][self.options]
            self.at, self.data, self.errors = 0, {}, None
            if self.options:
                # an options form replaces its own fields and keeps the rest
                asked = {marker.schema for marker in self.steps[0]["data_schema"].schema}
                self.data = {k: v for k, v in self.entry.options.items() if k not in asked}
            return self._show()

        async def async_configure(self, flow_id, answer):
            step = self.steps[self.at]
            if step["type"] == "menu":
                self.data["template_type"] = answer["next_step_id"]
            else:
                if missing := [f for f in step["required"] if f not in answer]:
                    raise Invalid(f"required key not provided: {missing}")
                if answer.get("state") == "bad":
                    self.errors = {"state": "invalid_template"}
                    return self._show()
                self.data.update(answer)
            self.at += 1
            return self._show()

        def async_abort(self, flow_id):
            aborted.append(flow_id)

    async def remove(entry_id):
        del entries[entry_id]

    HASS.config_entries = SimpleNamespace(
        flow=Flows(False),
        options=Flows(True),
        async_entries=lambda domain: [e for e in entries.values() if e.domain == domain],
        async_get_entry=entries.get,
        async_remove=remove,
    )

    is_error, text = call(
        "upsert_template_entity", template_type="sensor",
        config={"name": "Days", "state": "{{ 1 }}", "unit_of_measurement": "d"},
    )
    assert not is_error, text
    assert json.loads(text) == {
        "status": "ok", "entry_id": "e1", "title": "Days",
        "config": {
            "template_type": "sensor", "name": "Days", "state": "{{ 1 }}",
            "unit_of_measurement": "d",
        },
        "entities": ["sensor.of_e1"],
    }, text
    refused = lambda **kw: call("upsert_template_entity", **kw)
    # what the flow refuses is reported, its flow aborted, nothing left behind
    is_error, text = refused(template_type="bogus", config={"name": "n", "state": "s"})
    assert is_error and "type must be one of ['binary_sensor', 'sensor']" in text, text
    is_error, text = refused(template_type="sensor", config={"name": "n"})
    assert is_error and "required key not provided: ['state']" in text, text
    is_error, text = refused(template_type="sensor", config={"name": "n", "state": "bad"})
    assert is_error and "invalid config" in text and "invalid_template" in text, text
    assert aborted == ["f1"] * 3, aborted
    is_error, text = refused(
        template_type="sensor", config={"name": "n", "state": "s", "attributes": {}}
    )
    assert is_error and "['attributes'] are not fields" in text, text
    assert list(entries) == ["e1"], entries

    # a change replaces the options; a field the options form lacks is
    # refused before anything is saved
    is_error, text = refused(template_type="sensor", entry_id="e1", config={"state": "{{ 2 }}"})
    changed = {"template_type": "sensor", "name": "Days", "state": "{{ 2 }}"}
    assert not is_error and json.loads(text)["config"] == changed, text
    is_error, text = refused(template_type="sensor", entry_id="e1", config={"name": "X", "state": "s"})
    assert is_error and "['name'] cannot be changed" in text, text
    assert entries["e1"].options == changed and len(aborted) == 4
    is_error, text = refused(template_type="sensor", entry_id="nope", config={"state": "s"})
    assert is_error and "HTTP 404" in text, text
    # the type is part of the address
    is_error, text = refused(template_type="binary_sensor", entry_id="e1", config={"state": "s"})
    assert is_error and "HTTP 404" in text, text
    assert len(json.loads(call("list_template_entities", template_type="sensor")[1])["items"]) == 1
    assert json.loads(call("list_template_entities", template_type="binary_sensor")[1]) == {"items": []}

    # a flow of several forms: each gets the fields it asks for
    is_error, text = call(
        "upsert_history_stats_sensor",
        config={"name": "Rain", "entity_id": "binary_sensor.rain", "type": "time",
                "end": "{{ now() }}", "duration": {"hours": 2}},
    )
    assert not is_error and json.loads(text)["entry_id"] == "e2", text
    assert entries["e2"].options == {
        "name": "Rain", "entity_id": "binary_sensor.rain", "type": "time",
        "end": "{{ now() }}", "duration": {"hours": 2},
    }, entries["e2"].options
    assert [i["entry_id"] for i in json.loads(call("list_history_stats_sensors")[1])["items"]] == ["e2"]
    # an entry of another integration is not a history_stats sensor
    is_error, text = call("get_history_stats_sensor", entry_id="e1")
    assert is_error and "HTTP 404" in text, text
    assert call("delete_history_stats_sensor", entry_id="e2")[0] is False and "e2" not in entries
    is_error, text = call("delete_history_stats_sensor", entry_id="e2")
    assert is_error and "HTTP 404" in text, text
    assert call("delete_template_entity", template_type="sensor", entry_id="e1")[0] is False
    assert not entries

    # query args: None dropped, booleans survive the string round-trip
    real_list_entities = mcp.views.registry_mod.list_entities
    mcp.views.registry_mod.list_entities = AsyncMock(return_value=[])
    assert call("list_registry_entities", platform="tuya", disabled=False)[0] is False
    kwargs = mcp.views.registry_mod.list_entities.await_args.kwargs
    assert kwargs["platform"] == "tuya"
    assert kwargs["disabled"] is False
    assert kwargs["domain"] is None
    mcp.views.registry_mod.list_entities = real_list_entities

    # config flows: body reaches the view, missing domain is rejected
    mcp.views.registry_mod.start_config_flow = AsyncMock(
        return_value={"type": "form", "flow_id": "f1"}
    )
    assert call("start_config_flow", domain="met") == (
        False,
        json.dumps({"type": "form", "flow_id": "f1"}),
    )
    assert mcp.views.registry_mod.start_config_flow.await_args.args[1] == "met"
    is_error, text = call("start_config_flow", domain="")
    assert is_error and "missing domain" in text

    # flow results are made JSON-safe: schema serialised, entry -> entry_id
    from custom_components.automation_api import registry
    import probatio

    probatio.to_field_list = MagicMock(return_value=[{"name": "host"}])
    form = registry._flow_result_to_dict(
        {"type": "form", "data_schema": object(), "context": {"source": "user"}}
    )
    assert form == {"type": "form", "data_schema": [{"name": "host"}]}, form
    assert registry._flow_result_to_dict({"type": "menu", "data_schema": None})[
        "data_schema"
    ] == []
    done = registry._flow_result_to_dict(
        {
            "type": "create_entry",
            "result": SimpleNamespace(entry_id="e1"),
            "data": {"password": "x"},
            "title": "Met",
        }
    )
    assert done == {"type": "create_entry", "entry_id": "e1", "title": "Met"}, done

    # HACS / Marketplace: search only, with the page of each repository in
    # the store, where the user installs or removes it
    from custom_components.automation_api import hacs

    def row(full_name, installed=False, stars=1, last_updated=None, category="integration"):
        return {
            "id": str(len(rows) + 100), "full_name": full_name, "name": full_name,
            "category": category, "domain": "x", "description": "",
            "installed": installed, "installed_version": None,
            "available_version": "v1", "pending_upgrade": False, "stars": stars,
            "downloads": 0, "last_updated": last_updated, "topics": [],
        }

    rows, sent, tokens, fail = [], [], [], {}

    @asynccontextmanager
    async def fake_connect(hass, token, error):
        """A store that answers its list command from `rows`."""
        tokens.append(token)

        async def command(type_, **fields):
            sent.append((type_, fields))
            if type_ in fail:
                raise error(fail[type_])
            assert type_.endswith("/repositories/list"), type_  # nothing else is ever sent
            wanted = fields.get("categories")
            return [dict(r) for r in rows if not wanted or r["category"] in wanted]

        yield command

    hacs._connect = fake_connect
    set_up = {"hacs"}
    fake_hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_entries=lambda d: [1] if d in set_up else []),
    )

    def run(coro):
        try:
            return asyncio.run(coro)
        except hacs.HacsError as e:
            return e

    from custom_components.automation_api import ha_client

    async def without_token():
        async with ha_client.connect(fake_hass, None, hacs.HacsError):
            pass

    assert "access token" in str(run(without_token()))
    assert not hasattr(hacs, "download") and not hasattr(hacs, "remove")

    rows.append(row("e/f", category="plugin"))
    rows.append(row("A/b", installed=True))
    found = run(hacs.search(fake_hass, "t", query="E/F"))
    assert [r["full_name"] for r in found] == ["e/f"] and "topics" not in found[0], found
    # on HACS the page of a repository is in its own panel
    assert found[0]["url"] == "/hacs/repository/100", found
    assert sent[-1] == ("hacs/repositories/list", {})
    names = lambda **kw: [r["full_name"] for r in run(hacs.search(fake_hass, "t", **kw))]
    assert names(category="plugin") == ["e/f"]
    assert sent[-1] == ("hacs/repositories/list", {"categories": ["plugin"]}), sent[-1]
    assert names(installed=True) == ["A/b"] and names(query="a/B") == ["A/b"]
    rows[:] = []
    rows.append(row("b/old", stars=9, last_updated="2025-01-01T00:00:00Z"))
    rows.append(row("a/new", stars=1, last_updated="2026-09-01T00:00:00Z"))
    rows.append(row("c/none", stars=5))
    assert names() == ["b/old", "c/none", "a/new"]
    assert names(sort="last_updated") == ["a/new", "b/old", "c/none"]
    assert names(sort="name") == ["a/new", "b/old", "c/none"]
    assert names(limit=1) == ["b/old"]
    assert "invalid sort" in str(run(hacs.search(fake_hass, "t", sort="bogus")))

    # Marketplace (2026.11+): preferred over HACS; its refusals are passed on
    set_up.add("marketplace")
    rows.append(row("M/p"))
    found = run(hacs.search(fake_hass, "t", query="m/p"))
    assert found[0]["url"] == f"/marketplace/repository/{found[0]['id']}", found
    assert sent[-1] == ("marketplace/repositories/list", {})
    fail["marketplace/repositories/list"] = "not loaded (not_loaded)"
    assert "not_loaded" in str(run(hacs.search(fake_hass, "t")))
    fail.clear()
    set_up.clear()
    assert "neither" in str(run(hacs.search(fake_hass, "t")))

    # the views and tools hand the store the bearer token of the request
    HASS.config_entries = SimpleNamespace(
        async_entries=lambda domain: [1] if domain == "marketplace" else []
    )
    is_error, text = call("hacs_search", query="M/P")
    listed = json.loads(text)
    assert not is_error and listed["items"][0]["full_name"] == "M/p", text
    assert list(listed) == ["items"] and listed["items"][0]["url"].startswith("/marketplace/repository/")
    assert tokens[-1] == "t0ken", tokens[-1]

    # Lovelace: dashboards are created, updated and deleted by Lovelace itself,
    # through its websocket commands; their config through its live objects
    import homeassistant.components.lovelace.const as lovelace_const

    from custom_components.automation_api import lovelace

    lovelace_const.DOMAIN = "lovelace"

    class Dashboard:
        """What Lovelace keeps per dashboard."""

        def __init__(self, config, mode="storage", saved=None):
            self.config, self.mode, self.saved = config, mode, saved

        async def async_load(self, force):
            if self.saved is None:
                raise RuntimeError("no config yet")
            return self.saved

        async def async_save(self, config):
            self.saved = config

    live = {
        None: Dashboard(None, saved={"views": []}),
        "from-yaml": Dashboard({"url_path": "from-yaml", "title": "Y"}, mode="yaml"),
    }
    lovelace_sent, resources = [], []

    @asynccontextmanager
    async def fake_lovelace(hass, token, error):
        async def command(type_, **fields):
            lovelace_sent.append((token, type_, dict(fields)))
            if type_.startswith("lovelace/resources/"):
                command = type_.removeprefix("lovelace/resources/")
                if command == "list":
                    return [dict(r) for r in resources]
                if command == "create":
                    resources.append({"id": f"r{len(resources) + 1}", "url": fields["url"], "type": fields["res_type"]})
                    return resources[-1]
                found = [r for r in resources if r["id"] == fields["resource_id"]]
                if not found:
                    raise error(f"Unable to find resource_id {fields['resource_id']} (not_found)")
                if command == "delete":
                    resources.remove(found[0])
                    return None
                found[0].update({"url": fields.get("url", found[0]["url"]), "type": fields.get("res_type", found[0]["type"])})
                return found[0]
            command = type_.removeprefix("lovelace/dashboards/")
            if command == "create":
                if "-" not in fields["url_path"]:
                    raise error("Url path needs to contain a hyphen (-) (invalid_format)")
                item = {**fields, "id": fields["url_path"].replace("-", "_"), "mode": "storage"}
                live[fields["url_path"]] = Dashboard(item)
                return item
            dashboard_id = fields.pop("dashboard_id")
            dashboard = next(
                d for d in live.values() if d.config and d.config.get("id") == dashboard_id
            )
            if command == "update":
                dashboard.config = {**dashboard.config, **fields}
                return dashboard.config
            del live[dashboard.config["url_path"]]
            return None

        yield command

    lovelace._connect = fake_lovelace
    lovelace_hass = SimpleNamespace(data={"lovelace": SimpleNamespace(dashboards=live)})

    def lv(coro):
        try:
            return asyncio.run(coro)
        except ValueError as e:
            return e

    assert "hyphen" in str(lv(lovelace.create_dashboard(lovelace_hass, "t", "garden", "Garden")))
    created = lv(lovelace.create_dashboard(lovelace_hass, "t", "my-garden", "Garden", icon="mdi:sprout"))
    assert created["id"] == "my_garden", created
    assert lovelace_sent[-1] == (
        "t",
        "lovelace/dashboards/create",
        {
            "url_path": "my-garden", "title": "Garden", "icon": "mdi:sprout",
            "show_in_sidebar": True, "require_admin": False,
        },
    ), lovelace_sent[-1]
    # usable at once: Lovelace registered it, no restart and no storage file
    assert lv(lovelace.append_view(lovelace_hass, "my-garden", {"title": "V"})) == {"view_index": 0}
    assert live["my-garden"].saved == {"views": [{"title": "V"}]}
    listed = {d["url_path"]: d for d in lv(lovelace.list_dashboards(lovelace_hass))}
    assert listed["default"]["title"] == "Overview" and listed["from-yaml"]["mode"] == "yaml"
    assert listed["my-garden"]["title"] == "Garden" and listed["my-garden"]["icon"] == "mdi:sprout"

    updated = lv(lovelace.update_dashboard(lovelace_hass, "t", "my-garden", {"title": "G2"}))
    assert updated["title"] == "G2" and live["my-garden"].config["title"] == "G2"
    assert lovelace_sent[-1][1:] == (
        "lovelace/dashboards/update",
        {"dashboard_id": "my_garden", "title": "G2"},
    ), lovelace_sent[-1]
    update = lambda url_path, changes: str(
        lv(lovelace.update_dashboard(lovelace_hass, "t", url_path, changes))
    )
    assert "cannot change ['id']" in update("my-garden", {"id": "x"})
    assert "default dashboard" in update("default", {"title": "x"})
    assert "not a storage dashboard" in update("from-yaml", {"title": "x"})
    assert "not found" in update("no-such", {"title": "x"})

    assert lv(lovelace.get_config(lovelace_hass, "no-such")) is None
    assert "not found" in str(lv(lovelace.set_config(lovelace_hass, "no-such", {"views": []})))
    assert "'yaml' mode" in str(lv(lovelace.set_config(lovelace_hass, "from-yaml", {"views": []})))

    assert "default dashboard" in str(lv(lovelace.delete_dashboard(lovelace_hass, "t", "default")))
    assert lv(lovelace.delete_dashboard(lovelace_hass, "t", "my-garden")) is True
    assert "my-garden" not in live and lovelace_sent[-1][2] == {"dashboard_id": "my_garden"}
    assert lv(lovelace.delete_dashboard(lovelace_hass, "t", "my-garden")) is False

    # the views hand Lovelace the bearer token of the request
    is_error, text = call("create_dashboard", url_path="via-mcp", title="M")
    assert not is_error and json.loads(text)["dashboard"]["id"] == "via_mcp", text
    assert lovelace_sent[-1][0] == "t0ken", lovelace_sent[-1]

    # a patch changes any part of a config and leaves the rest alone
    base = {
        "views": [
            {"title": "Home", "path": "home", "type": "sections",
             "sections": [{"cards": [{"type": "tile", "entity": "light.a"}]}, {"cards": []}]},
            {"title": "Old", "cards": [{"type": "markdown", "content": "x"}], "a/b": {"~": 1}},
        ]
    }
    patched = lovelace.apply_patch(base, [
        {"op": "test", "path": "/views/0/path", "value": "home"},
        {"op": "replace", "path": "/views/0/title", "value": "Thuis"},
        {"op": "add", "path": "/views/0/sections/1/cards/-", "value": {"type": "tile", "entity": "light.b"}},
        {"op": "add", "path": "/views/0/sections/0/cards/0", "value": {"type": "heading"}},
        {"op": "add", "path": "/views/0/icon", "value": "mdi:home"},
        {"op": "replace", "path": "/views/1/a~1b/~0", "value": 2},
        {"op": "remove", "path": "/views/1/cards/0"},
    ])
    assert patched["views"][0]["title"] == "Thuis" and patched["views"][0]["icon"] == "mdi:home"
    assert patched["views"][0]["sections"][1]["cards"] == [{"type": "tile", "entity": "light.b"}]
    assert [c["type"] for c in patched["views"][0]["sections"][0]["cards"]] == ["heading", "tile"]
    assert patched["views"][1]["cards"] == [] and patched["views"][1]["a/b"] == {"~": 2}
    assert base["views"][0]["title"] == "Home" and len(base["views"][1]["cards"]) == 1  # untouched
    for operations, message in (
        ([], "must be a list"),
        ([{"op": "move", "path": "/views/0"}], "operation 0: 'op' must be"),
        ([{"op": "add", "path": "/views/0/title"}], "needs a 'value'"),
        ([{"op": "replace", "path": "views/0", "value": 1}], "must start with '/'"),
        ([{"op": "replace", "path": "/views/9/title", "value": 1}], "nothing at '/views/9/title'"),
        ([{"op": "replace", "path": "/views/0/nope", "value": 1}], "nothing at '/views/0/nope'"),
        ([{"op": "remove", "path": "/views/2"}], "nothing at '/views/2'"),
        ([{"op": "add", "path": "/views/3", "value": {}}], "nothing at '/views/3'"),
        ([{"op": "replace", "path": "/views/-", "value": {}}], "nothing at '/views/-'"),
        ([{"op": "add", "path": "/views/0/title/x", "value": 1}], "nothing at '/views/0/title/x'"),
        ([{"op": "test", "path": "/views/1", "value": {"title": "Other"}}], "the value at '/views/1' is not as tested"),
        ([{"op": "replace", "path": "/views/0/title", "value": "A"},
          {"op": "test", "path": "/views/0/path", "value": "other"}], "operation 1: the value at '/views/0/path' is not as tested"),
    ):
        try:
            lovelace.apply_patch(base, operations)
        except ValueError as e:
            assert message in str(e), (operations, str(e))
        else:
            raise AssertionError(f"accepted {operations}")
    assert lovelace.apply_patch(base, [{"op": "add", "path": "/views/2", "value": {"title": "New"}}])["views"][2] == {"title": "New"}

    # through the tools: read with a hash, patch, and refuse a stale change
    HASS.data = {"lovelace": SimpleNamespace(dashboards=live)}
    live["my-dash"] = Dashboard({"id": "my_dash", "url_path": "my-dash", "title": "D"}, saved=json.loads(json.dumps(base)))
    read_dash = lambda **kw: json.loads(call("get_dashboard_config", url_path="my-dash", **kw)[1])
    assert read_dash() == base
    with_hash = read_dash(with_hash=True)
    assert with_hash["config"] == base and len(with_hash["config_hash"]) == 16, with_hash
    is_error, text = call(
        "patch_dashboard_config", url_path="my-dash", config_hash=with_hash["config_hash"],
        patch=[{"op": "add", "path": "/views/0/sections/1/cards/-", "value": {"type": "tile", "entity": "light.b"}}],
    )
    result = json.loads(text)
    assert not is_error and result["changed"] is True and result["config_hash"] != with_hash["config_hash"], text
    assert live["my-dash"].saved["views"][0]["sections"][1]["cards"] == [{"type": "tile", "entity": "light.b"}]
    assert result["config_hash"] == read_dash(with_hash=True)["config_hash"]
    # the hash of the earlier read is stale now: nothing is saved
    kept = json.dumps(live["my-dash"].saved)
    is_error, text = call(
        "patch_dashboard_config", url_path="my-dash", config_hash=with_hash["config_hash"],
        patch=[{"op": "replace", "path": "/views/0/title", "value": "Stale"}],
    )
    assert is_error and "HTTP 409" in text and result["config_hash"] in text, text
    is_error, text = call("set_dashboard_config", url_path="my-dash", config={"views": []},
                          config_hash=with_hash["config_hash"])
    assert is_error and "HTTP 409" in text and json.dumps(live["my-dash"].saved) == kept, text
    # a patch that fails halfway or changes nothing saves nothing
    is_error, text = call("patch_dashboard_config", url_path="my-dash", patch=[
        {"op": "replace", "path": "/views/0/title", "value": "Half"},
        {"op": "remove", "path": "/views/7"},
    ])
    assert is_error and "operation 1" in text and json.dumps(live["my-dash"].saved) == kept, text
    stored = live["my-dash"].saved
    same = json.loads(call("patch_dashboard_config", url_path="my-dash",
                           patch=[{"op": "replace", "path": "/views/0/title", "value": "Home"}])[1])
    assert same["changed"] is False and same["config_hash"] == result["config_hash"], same
    assert live["my-dash"].saved is stored  # not saved again
    is_error, text = call("patch_dashboard_config", url_path="my-dash", patch=[{"op": "remove", "path": "/views"}])
    assert is_error and "must contain a 'views' list" in text, text
    is_error, text = call("patch_dashboard_config", url_path="nope", patch=[{"op": "remove", "path": "/views/0"}])
    assert is_error and "not found" in text, text
    saved = json.loads(call("set_dashboard_config", url_path="my-dash", config={"views": []},
                            config_hash=result["config_hash"])[1])
    assert saved["config_hash"] == read_dash(with_hash=True)["config_hash"] and live["my-dash"].saved == {"views": []}

    # resources: the files of custom cards, through Lovelace's own commands
    made = json.loads(call("create_dashboard_resource", url="/local/card/card.js")[1])
    assert made == {"status": "ok", "resource": {"id": "r1", "url": "/local/card/card.js", "type": "module"}}, made
    assert lovelace_sent[-1] == ("t0ken", "lovelace/resources/create", {"url": "/local/card/card.js", "res_type": "module"})
    assert json.loads(call("list_dashboard_resources")[1]) == {"items": [made["resource"]]}
    changed = json.loads(call("update_dashboard_resource", resource_id="r1", url="/local/card/card.js?v=2")[1])
    assert changed["resource"]["url"].endswith("?v=2") and changed["resource"]["type"] == "module", changed
    assert lovelace_sent[-1][2] == {"resource_id": "r1", "url": "/local/card/card.js?v=2"}
    for tool_name, arguments, message in (
        ("create_dashboard_resource", {"url": "/x.css", "resource_type": "stylesheet"}, "'type' must be one of"),
        ("create_dashboard_resource", {"url": ""}, "non-empty string"),
        ("update_dashboard_resource", {"resource_id": "r1"}, "give a 'url' or a 'type'"),
        ("update_dashboard_resource", {"resource_id": "nope", "url": "/y.js"}, "HTTP 404"),
        ("delete_dashboard_resource", {"resource_id": "nope"}, "HTTP 404"),
    ):
        is_error, text = call(tool_name, **arguments)
        assert is_error and message in text, (tool_name, text)
    assert call("delete_dashboard_resource", resource_id="r1")[0] is False and resources == []

    # config entries: of the data of another integration only the address is
    # shown, and nothing in it is ever changed; a change goes through the
    # integration's own reconfigure flow
    import homeassistant.config_entries as ha_config_entries

    ha_config_entries.SOURCE_RECONFIGURE = "reconfigure"
    entry_obj = SimpleNamespace(
        entry_id="e1", domain="twinkly", title="T", source="user",
        state="setup_retry", disabled_by=None, supports_reconfigure=True,
        data={"host": "10.0.0.1", "token": "secret"},
    )
    fake_ce = MagicMock()
    fake_ce.async_get_entry.side_effect = lambda entry_id: entry_obj if entry_id == "e1" else None
    fake_ce.flow.async_init = AsyncMock(
        return_value={"type": "form", "flow_id": "f9", "step_id": "reconfigure", "data_schema": None}
    )
    ha = SimpleNamespace(config_entries=fake_ce)
    item = asyncio.run(registry.get_config_entry(ha, "e1"))
    assert item["host"] == "10.0.0.1" and item["supports_reconfigure"] is True, item
    assert "secret" not in json.dumps(item), item
    assert not hasattr(registry, "set_config_entry_host")
    step = asyncio.run(registry.start_reconfigure_flow(ha, "e1"))
    assert step == {"type": "form", "flow_id": "f9", "step_id": "reconfigure", "data_schema": []}, step
    fake_ce.flow.async_init.assert_awaited_with(
        "twinkly",
        context={"source": "reconfigure", "entry_id": "e1", "show_advanced_options": True},
    )
    fake_ce.async_update_entry.assert_not_called()
    assert asyncio.run(registry.start_reconfigure_flow(ha, "nope")) is None
    entry_obj.supports_reconfigure = False
    try:
        asyncio.run(registry.start_reconfigure_flow(ha, "e1"))
    except ValueError as e:
        assert "has no reconfigure step" in str(e), e
    else:
        raise AssertionError("started a reconfigure flow the integration does not have")
    assert fake_ce.flow.async_init.await_count == 1
    # through the tool: the step, a refusal, an unknown entry
    kept_entries = HASS.config_entries
    HASS.config_entries = fake_ce
    is_error, text = call("reconfigure_config_entry", entry_id="e1")
    assert is_error and "HTTP 400" in text and "no reconfigure step" in text, text
    entry_obj.supports_reconfigure = True
    is_error, text = call("reconfigure_config_entry", entry_id="e1")
    assert not is_error and json.loads(text)["flow_id"] == "f9", text
    is_error, text = call("reconfigure_config_entry", entry_id="nope")
    assert is_error and "HTTP 404" in text, text
    HASS.config_entries = kept_entries
    assert "set_config_entry_host" not in tools and "reconfigure_config_entry" in tools

    # matter commission: the pairing code goes to Matter's own websocket
    # command, as the caller; the answer names the devices that joined
    matter_sent, joined = [], {}

    def device(device_id, name, domain="matter"):
        return SimpleNamespace(id=device_id, name=name, name_by_user=None, identifiers={(domain, device_id)})

    devices = [device("d0", "Old plug"), device("z1", "Zigbee lamp", "zha")]

    @asynccontextmanager
    async def fake_matter(hass, token, error):
        async def command(type_, **fields):
            matter_sent.append((token, type_, fields))
            if fields["code"] == "00000000000":
                raise error("Commissioning failed (1)")
            joined["pending"] = device("d1", "New bulb")
            return None

        yield command

    async def tick(seconds):  # Home Assistant registers the device a moment later
        if "pending" in joined:
            # and a device of another integration happens to appear as well
            devices.extend([joined.pop("pending"), device("z2", "Zigbee plug", "zha")])

    registry._connect = fake_matter
    registry.asyncio = SimpleNamespace(sleep=tick)
    registry._device_registry = lambda hass: SimpleNamespace(devices=tuple(devices))
    fake_ce.async_loaded_entries.return_value = ["matter-entry"]
    assert asyncio.run(registry.commission_matter(ha, "tok", " 1234-567 8901 ")) == {
        "status": "ok", "devices": [{"id": "d1", "name": "New bulb"}],
    }
    assert matter_sent[-1] == ("tok", "matter/commission", {"code": "12345678901", "network_only": True})
    registry._NEW_DEVICE_WAIT = 1
    again = asyncio.run(registry.commission_matter(ha, "tok", "MT:Y.K90-Q000KA0648G00", False))
    assert matter_sent[-1][2] == {"code": "MT:Y.K90-Q000KA0648G00", "network_only": False}
    assert again["devices"] == [{"id": "d1", "name": "New bulb"}] or again["devices"] == [], again
    for code, loaded, message in (("00000000000", ["e"], "Commissioning failed"), ("12345678901", [], "not set up")):
        fake_ce.async_loaded_entries.return_value = loaded
        try:
            asyncio.run(registry.commission_matter(ha, "tok", code))
        except ValueError as e:
            assert message in str(e), e
        else:
            raise AssertionError(f"commissioned {code}")
    is_error, text = call("commission_matter", code=" ")
    assert is_error and "missing code" in text

    # device iteration: old mapping registry and the 2026.x entry view
    assert list(registry._iter_devices(SimpleNamespace(devices={"d1": "dev1"}))) == ["dev1"]
    assert list(registry._iter_devices(SimpleNamespace(devices=("dev1",)))) == ["dev1"]

    # repairs: active issues only, title/description translated and filled in
    from datetime import datetime

    issue = SimpleNamespace(
        domain="sensor", issue_id="units_changed_x", translation_key="units_changed",
        translation_placeholders={"statistic_id": "sensor.x"}, active=True,
        severity=SimpleNamespace(value="warning"), breaks_in_ha_version=None,
        is_fixable=False, learn_more_url=None, created=datetime(2026, 11, 13), data=None,
    )
    gone = SimpleNamespace(**{**vars(issue), "issue_id": "old", "active": False})
    mcp.views.issue_registry.async_get = lambda h: SimpleNamespace(issues={1: issue, 2: gone})
    mcp.views.translation.async_get_translations = AsyncMock(return_value={
        "component.sensor.issues.units_changed.title": "Unit of {statistic_id} changed",
        "component.sensor.issues.units_changed.description": "Bad {missing}",
    })
    is_error, text = call("list_repairs")
    (item,) = json.loads(text)["items"]
    assert not is_error and item["issue_id"] == "units_changed_x"
    assert item["title"] == "Unit of sensor.x changed"
    assert item["description"] == "Bad {missing}"  # unknown placeholder: raw text
    assert item["severity"] == "warning"

    # notifications: read with the websocket command of the bell menu
    @asynccontextmanager
    async def fake_notifications(hass, token, error):
        async def command(type_, **fields):
            assert (token, type_) == ("t0ken", "persistent_notification/get"), (token, type_)
            return [{"notification_id": "n1", "title": None, "message": "Login failed",
                     "created_at": "2026-11-13T00:00:00+00:00", "status": "unread"}]

        yield command

    mcp.views._ha_connect = fake_notifications
    is_error, text = call("list_notifications")
    assert json.loads(text)["items"] == [
        {"notification_id": "n1", "title": None, "message": "Login failed",
         "created_at": "2026-11-13T00:00:00+00:00"}
    ], text

    # energy prefs: read, validated and saved by the energy integration,
    # through its own websocket commands; only the passed lists change
    from custom_components.automation_api import energy

    stored_prefs, energy_sent = {}, []

    @asynccontextmanager
    async def fake_energy(hass, token, error):
        async def command(type_, **fields):
            energy_sent.append((token, type_, fields))
            if type_ == "energy/get_prefs":
                if not stored_prefs:
                    raise error("No prefs (not_found)")
                return dict(stored_prefs)
            if type_ == "energy/validate":
                return {"energy_sources": [], "device_consumption": []}
            if type_ == "energy/info":
                return {"cost_sensors": {}, "solar_forecast_domains": ["forecast_solar"]}
            assert type_ == "energy/save_prefs", type_
            for source in fields.get("energy_sources", []):
                if source.get("type") not in ("grid", "solar"):
                    raise error("expected type to be one of grid, solar (invalid_format)")
            stored_prefs.update({"energy_sources": [], "device_consumption": [], **stored_prefs, **fields})
            return dict(stored_prefs)

        yield command

    energy._connect = fake_energy
    HASS.config.currency = "EUR"
    HASS.config_entries = SimpleNamespace(async_entries=lambda: [
        SimpleNamespace(entry_id="f1", domain="forecast_solar", title="Roof"),
        SimpleNamespace(entry_id="x1", domain="met", title="Weather"),
    ])
    prefs = json.loads(call("get_energy_prefs")[1])
    # nothing set up yet reads as empty lists, not as an error
    assert prefs["prefs"] == {"energy_sources": [], "device_consumption": [], "device_consumption_water": []}
    assert prefs["currency"] == "EUR" and prefs["solar_forecast_entries"] == [
        {"entry_id": "f1", "domain": "forecast_solar", "title": "Roof"}
    ], prefs
    h = prefs["config_hash"]
    saves = lambda: [m for m in energy_sent if m[1] == "energy/save_prefs"]
    device = [{"stat_consumption": "sensor.d"}]
    is_error, text = call("set_energy_prefs", config_hash=h, device_consumption=device, dry_run=True)
    dry = json.loads(text)
    assert not is_error and dry["status"] == "dry_run" and dry["changed"] == ["device_consumption"], text
    assert dry["prefs"]["device_consumption"] == device and not saves()
    is_error, text = call("set_energy_prefs", config_hash=h, device_consumption=device)
    assert not is_error and json.loads(text)["prefs"]["device_consumption"] == device, text
    assert saves() == [("t0ken", "energy/save_prefs", {"device_consumption": device})]
    assert json.loads(text)["config_hash"] == json.loads(call("get_energy_prefs")[1])["config_hash"]
    is_error, text = call("set_energy_prefs", config_hash=h, device_consumption=[])
    assert is_error and "HTTP 409" in text and "changed since" in text, text  # h is stale now
    assert len(saves()) == 1
    now_hash = json.loads(call("get_energy_prefs")[1])["config_hash"]
    is_error, text = call("set_energy_prefs", config_hash=now_hash, energy_sources=[{"type": "bogus"}])
    assert is_error and "expected type" in text and "HTTP 400" in text, text
    is_error, text = call("set_energy_prefs", config_hash=now_hash)
    assert is_error and "pass one or more" in text, text

    # bad arguments are a tool error, not a transport error
    is_error, text = call("get_helper", nope=1)
    assert is_error and "TypeError" in text

    # protocol errors
    assert rpc("tools/call", {"name": "nope"})["error"]["code"] == -32602
    assert rpc("resources/list")["error"]["code"] == -32601

    # admin only
    try:
        rpc("tools/list", admin=False)
    except Unauthorized:
        pass
    else:
        raise AssertionError("non-admin was not rejected")

    # what happened: traces, the logbook and the system log are read with
    # Home Assistant's own websocket commands, as the caller
    from datetime import datetime, timedelta, timezone

    from custom_components.automation_api import history

    NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    history.dt_util = SimpleNamespace(
        utcnow=lambda: NOW, parse_datetime=datetime.fromisoformat, as_utc=lambda value: value
    )
    asked = []

    @asynccontextmanager
    async def fake_history(hass, token, error):
        async def command(type_, **fields):
            asked.append((token, type_, fields))
            if type_ == "history/history_during_period":
                return {
                    "sensor.temp": [
                        {"s": "20.5", "a": {"unit_of_measurement": "°C"}, "lu": NOW.timestamp() - 3600},
                        {"s": "21.0", "lu": NOW.timestamp() - 60, "lc": NOW.timestamp() - 120},
                    ]
                }
            if type_ == "trace/list":
                return [
                    {"run_id": "old", "item_id": "a1", "timestamp": {"start": "2026-11-26T08:00:00+00:00"}},
                    {"run_id": "new", "item_id": "a1", "timestamp": {"start": "2026-11-26T09:00:00+00:00"}},
                ]
            if type_ == "trace/get":
                if fields["run_id"] == "gone":
                    raise error("The trace could not be found (not_found)")
                return {"run_id": fields["run_id"], "trace": {"trigger/0": [{"path": "trigger/0"}]}}
            if type_ == "logbook/get_events":
                return [{"entity_id": f"light.l{i}", "state": "on", "when": NOW.timestamp() - 60 + i} for i in range(5)]
            if type_ == "system_log/list":
                return [
                    {"name": "homeassistant.core", "message": ["first line", "second line"], "level": "ERROR",
                     "source": ["core.py", 2962], "timestamp": NOW.timestamp() - 10, "exception": "Traceback: boom",
                     "count": 2, "first_occurred": NOW.timestamp() - 100},
                    {"name": "custom.thing", "message": ["slow update"], "level": "WARNING", "source": ["x.py", 1],
                     "timestamp": NOW.timestamp() - 5, "exception": "", "count": 1, "first_occurred": NOW.timestamp() - 5},
                ]
            raise AssertionError(type_)

        yield command

    history._connect = fake_history

    def read(tool_name, **arguments):
        is_error, text = call(tool_name, **arguments)
        assert not is_error, text
        return json.loads(text)

    # state history: the recorder's own command, its short form spelled out
    hist = read("get_history", entity_id="sensor.temp, sensor.none", hours=2)
    assert asked[-1] == ("t0ken", "history/history_during_period", {
        "start_time": "2026-11-26T10:00:00+00:00", "end_time": "2026-11-26T12:00:00+00:00",
        "entity_ids": ["sensor.temp", "sensor.none"], "significant_changes_only": False,
        "minimal_response": True, "no_attributes": True,
    }), asked[-1]
    assert hist["counts"] == {"sensor.temp": 2, "sensor.none": 0}, hist
    assert hist["items"]["sensor.temp"] == [
        {"state": "20.5", "last_changed": "2026-11-26T11:00:00+00:00"},
        {"state": "21.0", "last_changed": "2026-11-26T11:58:00+00:00"},
    ], hist["items"]
    full = read("get_history", entity_id="sensor.temp", minimal=False, no_attributes=False, significant=True)
    assert asked[-1][2]["significant_changes_only"] is True and asked[-1][2]["minimal_response"] is False
    assert full["items"]["sensor.temp"] == [
        {"state": "20.5", "last_changed": "2026-11-26T11:00:00+00:00",
         "last_updated": "2026-11-26T11:00:00+00:00", "attributes": {"unit_of_measurement": "°C"}},
        {"state": "21.0", "last_changed": "2026-11-26T11:58:00+00:00",
         "last_updated": "2026-11-26T11:59:00+00:00"},
    ], full["items"]

    # traces: by the id of the automation, or by its entity id
    HASS.states = SimpleNamespace(
        get={"automation.living_room": SimpleNamespace(attributes={"id": "a1"})}.get
    )
    runs = read("list_traces", item_id="automation.living_room")["items"]
    assert [r["run_id"] for r in runs] == ["new", "old"], runs
    assert asked[-1][1:] == ("trace/list", {"domain": "automation", "item_id": "a1"})
    read("list_traces", item_id="a1")
    assert asked[-1][2] == {"domain": "automation", "item_id": "a1"}
    read("list_traces", domain="script", item_id="script.water")
    assert asked[-1][2] == {"domain": "script", "item_id": "water"}
    read("list_traces")
    assert asked[-1][2] == {"domain": "automation"}
    is_error, text = call("list_traces", domain="scene")
    assert is_error and "domain must be one of" in text, text
    assert read("get_trace", item_id="living_room", run_id="new")["trace"] == {"trigger/0": [{"path": "trigger/0"}]}
    assert asked[-1][2] == {"domain": "automation", "item_id": "a1", "run_id": "new"}
    is_error, text = call("get_trace", item_id="a1", run_id="gone")
    assert is_error and "HTTP 404" in text, text

    book = read("get_logbook", entity_id="light.l1,light.l2", hours=1, limit=2)
    assert book["total"] == 5 and [e["entity_id"] for e in book["items"]] == ["light.l3", "light.l4"], book
    assert book["items"][-1]["when"] == "2026-11-26T11:59:04+00:00", book["items"][-1]
    assert asked[-1][2] == {
        "start_time": "2026-11-26T11:00:00+00:00", "end_time": "2026-11-26T12:00:00+00:00",
        "entity_ids": ["light.l1", "light.l2"],
    }, asked[-1]
    assert "entity_ids" not in (read("get_logbook"), asked[-1][2])[1]
    is_error, text = call("get_logbook", limit=0)
    assert is_error and "limit must be at least 1" in text, text

    log = read("get_system_log")
    assert log["total"] == 2 and [e["level"] for e in log["items"]] == ["WARNING", "ERROR"], log
    assert log["items"][1] == {
        "level": "ERROR", "logger": "homeassistant.core", "message": "first line\nsecond line",
        "exception": "Traceback: boom", "source": "core.py:2962", "count": 2,
        "first_occurred": "2026-11-26T11:58:20+00:00", "last_occurred": "2026-11-26T11:59:50+00:00",
    }, log["items"][1]
    assert log["items"][0]["exception"] is None
    assert [e["logger"] for e in read("get_system_log", level="error")["items"]] == ["homeassistant.core"]
    assert [e["logger"] for e in read("get_system_log", search="BOOM")["items"]] == ["homeassistant.core"]
    newest = read("get_system_log", limit=1)
    assert newest["total"] == 2 and [e["level"] for e in newest["items"]] == ["WARNING"], newest

    # long-term statistics: read as compact tables in local time, and two
    # tools that repair them, which only describe the change unless told to
    from zoneinfo import ZoneInfo

    from custom_components.automation_api import stats

    AMS = ZoneInfo("Europe/Amsterdam")

    def parse(text):
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None

    stats.dt_util = SimpleNamespace(
        utcnow=lambda: NOW,
        parse_datetime=parse,
        parse_date=lambda text: None,
        as_utc=lambda t: (t.replace(tzinfo=AMS) if t.tzinfo is None else t).astimezone(timezone.utc),
        as_local=lambda t: t.astimezone(AMS),
        utc_from_timestamp=lambda seconds: datetime.fromtimestamp(seconds, timezone.utc),
    )
    H = 3600_000
    ms = lambda text: int(stats.parse_time(text, "t").timestamp() * 1000)
    METADATA = {
        "sensor.gas": {
            "statistic_id": "sensor.gas", "source": "recorder", "name": None, "has_sum": True,
            # stored in another unit than it is shown in
            "has_mean": False, "mean_type": 0, "unit_class": "volume",
            "statistics_unit_of_measurement": "ft³", "display_unit_of_measurement": "m³",
        },
        "sensor.temp": {
            "statistic_id": "sensor.temp", "source": "recorder", "name": "Temp", "has_sum": False,
            "has_mean": True, "mean_type": 1, "unit_class": "temperature",
            "statistics_unit_of_measurement": "°C", "display_unit_of_measurement": "°C",
        },
    }
    # the hourly rows the recorder holds for sensor.gas: start -> state, sum
    gas = {ms("2026-11-20T10:00") + i * H: {"state": 100.0 + i, "sum": 50.0 + i} for i in range(8)}
    recorder, pending = [], []  # commands sent; writes the recorder still has to do

    def hourly(start, end, types):
        rows, previous = [], None
        for at in sorted(gas):
            row = {"start": at, "end": at + H, **gas[at]}
            row["change"] = None if previous is None else row["sum"] - previous
            previous = row["sum"]
            if start <= at < end:
                rows.append({k: v for k, v in row.items() if k in ("start", "end", *types)})
        return rows

    @asynccontextmanager
    async def fake_recorder(hass, token, error):
        async def command(type_, **fields):
            recorder.append((token, type_, fields))
            if type_ == "recorder/list_statistic_ids":
                return list(METADATA.values())
            if type_ == "recorder/get_statistics_metadata":
                wanted = fields.get("statistic_ids")
                return [m for i, m in METADATA.items() if not wanted or i in wanted]
            if type_ == "recorder/statistics_during_period":
                if pending:  # the recorder works through its queue between reads
                    pending.pop(0)()
                if fields["period"] == "hour":
                    start, end = ms(fields["start_time"]), ms(fields["end_time"])
                    return {"sensor.gas": hourly(start, end, fields["types"])}
                day = ms("2026-11-01T00:00")
                return {
                    i: [
                        {"start": day + n * 24 * H, "end": day + (n + 1) * 24 * H,
                         "change": 1.23456 + n, "sum": 10 + n, "state": None}
                        for n in range(3)
                    ]
                    for i in fields["statistic_ids"]
                }
            if type_ == "recorder/update_statistics_metadata":
                return None
            if type_ == "recorder/adjust_sum_statistics":
                def adjust():
                    for at in gas:
                        if at >= ms(fields["start_time"]):
                            gas[at]["sum"] += fields["adjustment"]
                pending.extend([lambda: None, adjust])
                return None
            if type_ == "recorder/import_statistics":
                def write():
                    for row in fields["stats"]:
                        gas[ms(row["start"])] = {k: row[k] for k in ("state", "sum") if k in row}
                pending.extend([lambda: None, write])
                return None
            raise AssertionError(type_)

        yield command

    stats._connect = fake_recorder

    async def no_wait(seconds):
        pass

    stats.asyncio = SimpleNamespace(sleep=no_wait)

    listed = read("list_statistics", search="GAS", statistic_type="sum")["items"]
    assert listed == [
        {"statistic_id": "sensor.gas", "name": None, "unit": "m³", "unit_class": "volume",
         "source": "recorder", "has_sum": True, "mean_type": 0}
    ], listed
    assert recorder[-1] == ("t0ken", "recorder/list_statistic_ids", {"statistic_type": "sum"})
    assert len(read("list_statistics")["items"]) == 2
    is_error, text = call("list_statistics", statistic_type="bogus")
    assert is_error and "HTTP 400" in text, text
    assert read("get_statistics_metadata", statistic_ids=["sensor.temp"])["items"] == [METADATA["sensor.temp"]]
    assert recorder[-1][2] == {"statistic_ids": ["sensor.temp"]}
    assert len(read("get_statistics_metadata")["items"]) == 2 and recorder[-1][2] == {}

    # the stored unit of a statistic: the recorder's own command, which
    # answers when it is done
    is_error, text = call("update_statistic_unit", statistic_id="sensor.gas",
                          unit_of_measurement="m³", unit_class="volume")
    assert not is_error and json.loads(text)["status"] == "ok", text
    assert recorder[-1] == ("t0ken", "recorder/update_statistics_metadata", {
        "statistic_id": "sensor.gas", "unit_of_measurement": "m³", "unit_class": "volume",
    }), recorder[-1]
    call("update_statistic_unit", statistic_id="sensor.gas", unit_of_measurement="kWh")
    assert "unit_class" not in recorder[-1][2], recorder[-1]

    # get_statistics: a table per id, local times, three decimals; the window
    # starts at the start of its period on the local clock
    table = read("get_statistics", statistic_ids=["sensor.gas", "sensor.other"], start="2026-11-01T14:30", end="2026-11-04")
    assert recorder[-1][2] == {
        "start_time": "2026-10-31T23:00:00+00:00", "end_time": "2026-11-03T23:00:00+00:00",
        "statistic_ids": ["sensor.gas", "sensor.other"], "period": "day",
        "types": ["change", "sum", "state"],
    }, recorder[-1]
    assert table["period"] == "day" and table["start"] == "2026-11-01T00:00:00+01:00", table
    assert table["truncated"] is False and "next_start" not in table
    assert table["statistics"]["sensor.gas"] == {
        "columns": ["start", "change", "sum", "state"],
        "rows": [
            ["2026-11-01T00:00:00+01:00", 1.235, 10, None],
            ["2026-11-02T00:00:00+01:00", 2.235, 11, None],
            ["2026-11-03T00:00:00+01:00", 3.235, 12, None],
        ],
    }, table["statistics"]["sensor.gas"]
    # a page holds whole periods for every id; the next one starts where it ends
    page = read("get_statistics", statistic_ids=["sensor.gas", "sensor.other"], days=3, max_rows=4,
                types=["change"], units={"volume": "L"})
    assert page["truncated"] is True and page["next_start"] == "2026-11-03T00:00:00+01:00", page
    assert [len(t["rows"]) for t in page["statistics"].values()] == [2, 2]
    assert page["statistics"]["sensor.other"]["columns"] == ["start", "change"]
    assert recorder[-1][2]["units"] == {"volume": "L"} and recorder[-1][2]["types"] == ["change"]
    for arguments, message in (
        ({"statistic_ids": ["sensor.gas"], "period": "decade"}, "period must be one of"),
        ({"statistic_ids": ["sensor.gas"], "types": ["average"]}, "unknown types ['average']"),
        ({"statistic_ids": [], "days": 1}, "missing statistic_ids"),
        ({"statistic_ids": ["sensor.gas"], "start": "yesterday"}, "could not parse 'start'"),
        ({"statistic_ids": ["sensor.gas"], "period": "5minute", "start": "2000-01-01"}, "use a shorter"),
    ):
        is_error, text = call("get_statistics", **arguments)
        assert is_error and message in text, (arguments, text)
    # the window follows the local clock, also across a change of the clocks
    floor = lambda period, text: stats.window(period, start=text)[0].astimezone(AMS).isoformat()
    assert floor("hour", "2026-11-26T12:34:56") == "2026-11-26T12:00:00+01:00"
    assert floor("5minute", "2026-11-26T12:34:56") == "2026-11-26T12:30:00+01:00"
    assert floor("week", "2026-11-26T12:34") == "2026-11-23T00:00:00+01:00"  # a Monday
    assert floor("month", "2026-07-15") == "2026-07-01T00:00:00+02:00"
    assert floor("year", "2026-07-15") == "2026-01-01T00:00:00+01:00"
    start, end = stats.window("hour", start="2026-03-29", end="2026-03-30")
    assert (end - start) == timedelta(hours=23)  # summer time starts
    start, end = stats.window("hour", start="2026-10-25", end="2026-10-26")
    assert (end - start) == timedelta(hours=25)
    assert stats.window("month")[0] == stats._floor(NOW - timedelta(days=365), "month")

    # adjust_statistic_sum: a dry run by default, showing the hours around it
    def writes():
        return [r for r in recorder if r[1] in ("recorder/adjust_sum_statistics", "recorder/import_statistics")]

    plan = read("adjust_statistic_sum", statistic_id="sensor.gas", start_time="2026-11-20T13:00", adjustment=-10)
    assert plan["dry_run"] is True and plan["unit"] == "m³" and not writes(), plan
    assert plan["before"] == {
        "columns": ["start", "state", "sum", "change"],
        "rows": [
            ["2026-11-20T11:00:00+01:00", 101.0, 51.0, 1.0],
            ["2026-11-20T12:00:00+01:00", 102.0, 52.0, 1.0],
            ["2026-11-20T13:00:00+01:00", 103.0, 53.0, 1.0],
            ["2026-11-20T14:00:00+01:00", 104.0, 54.0, 1.0],
            ["2026-11-20T15:00:00+01:00", 105.0, 55.0, 1.0],
            ["2026-11-20T16:00:00+01:00", 106.0, 56.0, 1.0],
        ],
    }, plan["before"]
    # from that hour on every sum shifts; only that hour's own use changes
    assert [r[2:] for r in plan["after_calculated"]["rows"]] == [
        [51.0, 1.0], [52.0, 1.0], [43.0, -9.0], [44.0, 1.0], [45.0, 1.0], [46.0, 1.0],
    ], plan["after_calculated"]
    read_back = [r for r in recorder if r[1] == "recorder/statistics_during_period"][-1][2]
    assert read_back["units"] == {"volume": "m³"} and read_back["period"] == "hour", read_back
    for arguments, message in (
        ({"statistic_id": "sensor.gas", "start_time": "2026-11-20T13:30", "adjustment": 1}, "start of an hour"),
        ({"statistic_id": "sensor.temp", "start_time": "2026-11-20T13:00", "adjustment": 1}, "has no sum"),
        ({"statistic_id": "sensor.nope", "start_time": "2026-11-20T13:00", "adjustment": 1}, "there is no statistic"),
        ({"statistic_id": "sensor.gas", "start_time": "2026-11-20T13:00", "adjustment": True}, "must be a number"),
    ):
        is_error, text = call("adjust_statistic_sum", **arguments)
        assert is_error and message in text and not writes(), (arguments, text)
    in_litres = read("adjust_statistic_sum", statistic_id="sensor.gas", start_time="2026-11-20T13:00",
                     adjustment=1, unit="L")
    assert in_litres["unit"] == "L" and recorder[-1][2]["units"] == {"volume": "L"}, in_litres
    done = read("adjust_statistic_sum", statistic_id="sensor.gas", start_time="2026-11-20T13:00",
                adjustment=-10, dry_run=False)
    # in the unit the statistic is shown in, which Home Assistant converts
    assert writes()[-1] == (
        "t0ken", "recorder/adjust_sum_statistics",
        {"statistic_id": "sensor.gas", "start_time": "2026-11-20T12:00:00+00:00",
         "adjustment": -10, "adjustment_unit_of_measurement": "m³"},
    ), writes()[-1]
    # read back once the recorder has got to it
    assert done["applied"] is True and done["after"] == plan["after_calculated"], done
    assert done["before"] == plan["before"]
    far = read("adjust_statistic_sum", statistic_id="sensor.gas", start_time="2027-01-01T00:00",
               adjustment=1, dry_run=False)
    assert far["applied"] is None and far["before"]["rows"] == [], far

    # import_statistics: only rows of an existing statistic, checked first
    written_before = len(writes())
    rows_in = [
        {"start": "2026-11-20T15:00", "state": 205.0, "sum": 46.5},
        {"start": "2026-11-20T16:00:00+01:00", "state": 206.0, "sum": 48.0},
    ]
    plan = read("import_statistics", statistic_id="sensor.gas", stats=rows_in)
    # rows go in as they are, in the unit the statistic is stored in
    assert plan["dry_run"] is True and plan["unit"] == "ft³" and len(writes()) == written_before
    assert "stored in ft³ but shown in m³" in plan["unit_note"] and "{'volume': 'ft³'}" in plan["unit_note"]
    read_back = [r for r in recorder if r[1] == "recorder/statistics_during_period"][-1][2]
    assert read_back["units"] == {"volume": "ft³"}, read_back
    assert plan["rows"] == {
        "columns": ["start", "old_state", "old_sum", "new_state", "new_sum"],
        "rows": [
            ["2026-11-20T15:00:00+01:00", 105.0, 45.0, 205.0, 46.5],
            ["2026-11-20T16:00:00+01:00", 106.0, 46.0, 206.0, 48.0],
        ],
    }, plan["rows"]
    # the next hour keeps its sum (47): the last imported hour is 2 off
    assert plan["warning"]["difference"] == 2.0, plan
    assert "start_time 2026-11-20T17:00:00+01:00, adjustment 2.0" in plan["warning"]["message"]
    same = read("import_statistics", statistic_id="sensor.gas",
                stats=[{"start": "2026-11-20T16:00", "state": 1.0, "sum": 46.0}])
    assert "warning" not in same, same
    new_hours = [{"start": "2026-11-20T18:00", "sum": 60.0}, {"start": "2026-11-20T19:00", "sum": 61.0}]
    assert "warning" not in read("import_statistics", statistic_id="sensor.gas", stats=new_hours)
    for bad, message in (
        ([], "must be a list"),
        ([{"state": 1}], "needs a 'start'"),
        ([{"start": "2026-11-20T15:30", "sum": 1}], "not the start of an hour"),
        ([{"start": "2026-11-20T16:00", "sum": 1}, {"start": "2026-11-20T15:00", "sum": 2}], "in order of time"),
        ([{"start": "2026-11-20T15:00", "sum": 2}, {"start": "2026-11-20T16:00", "sum": 1}], "sum decreases"),
        ([{"start": "2026-11-20T15:00", "sum": 2, "mean": 1}], "not ['mean']"),
        ([{"start": "2026-11-20T15:00"}], "neither state nor sum"),
        ([{"start": "2026-11-20T15:00", "sum": "2"}], "must be a number"),
    ):
        is_error, text = call("import_statistics", statistic_id="sensor.gas", stats=bad, dry_run=False)
        assert is_error and message in text and len(writes()) == written_before, (bad, text)
    is_error, text = call("import_statistics", statistic_id="sensor.nope", stats=rows_in, dry_run=False)
    assert is_error and "there is no statistic 'sensor.nope'" in text and len(writes()) == written_before
    done = read("import_statistics", statistic_id="sensor.gas", stats=rows_in, dry_run=False)
    assert done["imported"] == 2 and done["written"] is True and done["warning"]["difference"] == 2.0, done
    assert writes()[-1][2] == {
        # what the recorder stores goes back as it is
        "metadata": {
            "statistic_id": "sensor.gas", "source": "recorder", "name": None, "has_sum": True,
            "unit_of_measurement": "ft³", "unit_class": "volume", "mean_type": 0,
        },
        "stats": [
            {"start": "2026-11-20T14:00:00+00:00", "state": 205.0, "sum": 46.5},
            {"start": "2026-11-20T15:00:00+00:00", "state": 206.0, "sum": 48.0},
        ],
    }, writes()[-1]
    assert gas[ms("2026-11-20T16:00")] == {"state": 206.0, "sum": 48.0}
    # an hour that had no row: only a sum above the next hour's is a jump
    gap = lambda total: read("import_statistics", statistic_id="sensor.gas",
                             stats=[{"start": "2026-11-20T09:00", "sum": total}])
    assert "warning" not in gap(40.0) and gap(40.0)["rows"]["rows"][0][1:3] == [None, None]
    assert gap(55.0)["warning"]["difference"] == 5.0
    # only "dry_run": false writes
    before_count = len(writes())
    call("import_statistics", statistic_id="sensor.gas", stats=rows_in, dry_run=None)
    assert len(writes()) == before_count

    # operations: service calls whose effect can be read back afterwards
    from custom_components.automation_api import operations

    contexts = iter(range(1000))
    clock = [100]
    operations.Context = lambda user_id: SimpleNamespace(id=next(contexts), user_id=user_id)
    operations.dt_util = SimpleNamespace(utcnow=lambda: clock[0])
    operations.SupportsResponse = SimpleNamespace(NONE="none")

    world, made, slow = {}, [], {"light.slow"}
    areas = {"garden": ["light.g1", "light.g2"]}

    def write(entity_id, state, context):
        clock[0] += 1
        world[entity_id] = SimpleNamespace(
            entity_id=entity_id, state=state, context=context, last_updated=clock[0]
        )

    async def fake_service(domain, service, data, blocking, context, return_response):
        made.append((domain, service, data))
        if service == "explode":
            raise ValueError("boom")
        if service == "untargeted":  # voluptuous, as Home Assistant words it
            raise ValueError("at least one of [<TargetKey.ENTITY_ID: 'entity_id'>] is required")
        named = data.get("entity_id") or []
        named = named.split(",") if isinstance(named, str) else named
        for entity_id in [e.strip() for e in named] + areas.get(data.get("area_id"), []):
            if entity_id not in slow:  # a slow device answers after the call
                write(entity_id, "on" if service == "turn_on" else "off", context)
        return {"answer": 42} if return_response else None

    HASS.data = {}
    HASS.services = SimpleNamespace(
        async_call=fake_service,
        has_service=lambda domain, service: service != "no_such",
        supports_response=lambda domain, service: "only" if service == "ask" else "none",
    )
    HASS.states = SimpleNamespace(async_all=lambda: list(world.values()), get=world.get)

    def status(*ids, timeout=0):
        is_error, text = call("get_operation_status", operation_ids=list(ids), timeout_seconds=timeout)
        assert not is_error, text
        return json.loads(text)["operations"]

    is_error, text = call(
        "call_service", domain="light", service="turn_on", data={"entity_id": "light.a"}
    )
    first = json.loads(text)
    assert not is_error and first["status"] == "ok" and first["response"] is None, text
    assert status(first["operation_id"]) == [
        {
            "operation_id": first["operation_id"], "domain": "light", "service": "turn_on",
            "status": "completed", "error": None,
            "entities": [{"entity_id": "light.a", "state": "on", "changed": True}],
        }
    ]
    assert json.loads(call("call_service", domain="x", service="ask")[1])["response"] == {"answer": 42}

    # several calls at once: each is reported, a failing one stops nothing
    is_error, text = call(
        "bulk_control",
        operations=[
            {"domain": "light", "service": "turn_off", "data": {"entity_id": "light.a, light.b"}},
            {"domain": "light", "service": "explode", "data": {"entity_id": "light.c"}},
            {"service": "turn_on"},
            {"domain": "light", "service": "turn_on", "data": {"area_id": "garden"}},
            {"domain": "light", "service": "turn_on", "data": {"entity_id": ["light.slow"]}},
        ],
    )
    bulk = json.loads(text)
    assert not is_error and bulk["status"] == "failed", text
    off, exploded, invalid, garden, slow_one = bulk["results"]
    assert [r["status"] for r in bulk["results"]] == ["ok", "failed", "failed", "ok", "ok"]
    assert "boom" in exploded["error"] and invalid["operation_id"] is None, bulk
    assert world["light.a"].state == "off" and world["light.b"].state == "off"
    by_id = {
        o["operation_id"]: o
        for o in status(off["operation_id"], exploded["operation_id"], garden["operation_id"],
                        slow_one["operation_id"], "nope")
    }
    assert by_id[off["operation_id"]]["status"] == "completed"
    assert [e["entity_id"] for e in by_id[off["operation_id"]]["entities"]] == ["light.a", "light.b"]
    failed = by_id[exploded["operation_id"]]
    assert failed["status"] == "failed" and "boom" in failed["error"], failed
    assert failed["entities"] == [{"entity_id": "light.c", "state": None, "changed": False}]
    # entities reached through an area are found by the context of the call
    assert by_id[garden["operation_id"]]["status"] == "completed"
    assert [e["entity_id"] for e in by_id[garden["operation_id"]]["entities"]] == ["light.g1", "light.g2"]
    assert by_id["nope"] == {"operation_id": "nope", "status": "unknown"}
    # a named entity that has not followed yet: unconfirmed, until it does
    assert by_id[slow_one["operation_id"]]["status"] == "unconfirmed"
    assert by_id[slow_one["operation_id"]]["entities"] == [
        {"entity_id": "light.slow", "state": None, "changed": False}
    ]
    naps = []

    async def nap(seconds):
        naps.append(seconds)
        if len(naps) == 3:  # the device answers, without the context of the call
            write("light.slow", "on", SimpleNamespace(id="its own"))

    operations.asyncio = SimpleNamespace(sleep=nap, gather=asyncio.gather)
    assert status(slow_one["operation_id"], timeout=0.5)[0]["status"] == "unconfirmed"
    assert len(naps) == 2, naps
    late = status(slow_one["operation_id"], timeout=30)[0]
    assert late["status"] == "completed" and late["entities"][0]["state"] == "on", late
    assert len(naps) == 3, naps

    # a failing single call is a tool error that names its operation
    is_error, text = call("call_service", domain="light", service="explode")
    assert is_error and "boom" in text and "operation_id" in text, text
    is_error, text = call("call_service", domain="light", service="no_such")
    assert is_error and "the service light.no_such does not exist" in text, text
    # `entity_id` is a parameter of its own: hidden in `data`, small models
    # leave it out. It may still be in `data`.
    props = tools["call_service"]["inputSchema"]["properties"]
    assert list(props) == ["domain", "service", "entity_id", "data"], props
    made.clear()
    settings = {"brightness_pct": 40}
    call("call_service", domain="light", service="turn_on", entity_id="light.a", data=settings)
    call(
        "bulk_control",
        operations=[{"domain": "light", "service": "turn_on", "entity_id": "light.a", "data": settings}],
    )
    assert [m[2] for m in made] == [{"brightness_pct": 40, "entity_id": "light.a"}] * 2, made
    assert settings == {"brightness_pct": 40}
    # without a target, the error says what to do next
    is_error, text = call("call_service", domain="light", service="untargeted")
    assert is_error and "list_entities" in text, text
    # one after the other, in the given order
    made.clear()
    call(
        "bulk_control", parallel=False,
        operations=[{"domain": "a", "service": "turn_on"}, {"domain": "b", "service": "turn_on"}],
    )
    assert [m[0] for m in made] == ["a", "b"], made
    # only the latest operations are remembered
    operations._KEPT = 2
    kept = json.loads(call("call_service", domain="a", service="turn_on")[1])["operation_id"]
    assert status(first["operation_id"])[0]["status"] == "unknown"
    assert status(kept)[0]["status"] == "completed" and len(HASS.data["automation_api"]["operations"]) == 2

    # labels live in Home Assistant's own label registry
    from custom_components.automation_api import labels

    class FakeLabels:
        def __init__(self):
            self.labels = {}

        def async_list_labels(self):
            return list(self.labels.values())

        def async_get_label(self, label_id):
            return self.labels.get(label_id)

        def async_create(self, name, **fields):
            label_id = name.lower().replace(" ", "_")
            if label_id in self.labels:
                raise ValueError(f"The name {name} ({label_id}) is already in use")
            label = SimpleNamespace(
                label_id=label_id, name=name,
                **{"color": None, "icon": None, "description": None, **fields},
            )
            self.labels[label_id] = label
            return label

        def async_update(self, label_id, **fields):
            vars(self.labels[label_id]).update(fields)
            return self.labels[label_id]

        def async_delete(self, label_id):
            del self.labels[label_id]

    label_registry = FakeLabels()
    labels.lr = SimpleNamespace(async_get=lambda hass: label_registry)
    is_error, text = call("upsert_label", config={"name": " Low Battery ", "color": "red"})
    low = {"label_id": "low_battery", "name": "Low Battery", "color": "red", "icon": None, "description": None}
    assert not is_error and json.loads(text) == {"status": "ok", "label": low}, text
    for bad, why in (
        ({"color": "red"}, "needs a 'name'"),
        ({"name": "x", "colour": "red"}, "not ['colour']"),
        ({"name": "Low Battery"}, "already in use"),
    ):
        is_error, text = call("upsert_label", config=bad)
        assert is_error and "HTTP 400" in text and why in text, text
    # with an id only the given fields change
    is_error, text = call("upsert_label", label_id="low_battery", config={"icon": "mdi:battery"})
    assert not is_error and json.loads(text)["label"] == {**low, "icon": "mdi:battery"}, text
    assert "HTTP 404" in call("upsert_label", label_id="nope", config={"icon": "mdi:tag"})[1]
    assert json.loads(call("list_labels")[1])["items"] == [{**low, "icon": "mdi:battery"}]

    # which entities and devices carry a label is kept on the entity and device
    from custom_components.automation_api import registry

    class entry(SimpleNamespace):
        def __getattr__(self, name):  # whatever the test did not set
            return None

    lamp = entry(entity_id="light.lamp", labels={"low_battery"})
    entity_updates = []

    def update_entity(entity_id, **changes):
        entity_updates.append((entity_id, changes))
        lamp.labels = changes.get("labels", lamp.labels)
        return lamp

    kept_registries = registry._entity_registry, registry._device_registry
    registry._label_registry = lambda hass: label_registry
    registry._entity_registry = lambda hass: SimpleNamespace(
        entities={"light.lamp": lamp, "light.other": entry(entity_id="light.other", labels=set())},
        async_get=lambda entity_id: lamp if entity_id == "light.lamp" else None,
        async_update_entity=update_entity,
    )
    found = json.loads(call("list_registry_entities", label="low_battery")[1])["items"]
    assert [e["entity_id"] for e in found] == ["light.lamp"] and found[0]["labels"] == ["low_battery"], found
    is_error, text = call("update_registry_entity", entity_id="light.lamp", changes={"labels": []})
    assert not is_error and json.loads(text)["labels"] == [], text
    assert entity_updates == [("light.lamp", {"labels": set()})], entity_updates
    # a label has to exist, and the list is a list
    for bad, why in ((["nope"], "there is no label ['nope']"), ("low_battery", "must be a list")):
        is_error, text = call("update_registry_entity", entity_id="light.lamp", changes={"labels": bad})
        assert is_error and "HTTP 400" in text and why in text, text
    assert len(entity_updates) == 1

    hub = entry(id="d1", labels=set(), config_entries=set(), identifiers=set(), connections=set())
    device_updates = []
    registry._device_registry = lambda hass: SimpleNamespace(
        devices={"d1": hub},
        async_get=lambda device_id: hub if device_id == "d1" else None,
        async_update_device=lambda device_id, **changes: device_updates.append(changes) or hub,
    )
    assert call("update_device", device_id="d1", changes={"labels": ["low_battery"]})[0] is False
    assert device_updates == [{"labels": {"low_battery"}}], device_updates
    assert json.loads(call("list_devices", label="low_battery")[1])["items"] == []
    registry._entity_registry, registry._device_registry = kept_registries

    assert call("delete_label", label_id="low_battery")[0] is False and not label_registry.labels
    assert "HTTP 404" in call("delete_label", label_id="low_battery")[1]

    # zones, counters and timers are storage collections like the input helpers
    helper_sent.clear()
    is_error, text = call("upsert_zone", config={"name": "Work", "latitude": 52.1, "longitude": 5.1})
    assert not is_error and json.loads(text)["helper"]["entity_id"] == "zone.work", text
    assert helper_sent[-1][1] == "zone/create"
    is_error, text = call("upsert_zone", zone_id="work", config={"radius": 250})
    assert not is_error, text
    assert helper_sent[-1][1:] == ("zone/update", {"zone_id": "work", "radius": 250}), helper_sent[-1]
    assert list(json.loads(call("list_zones")[1])["items"]) == ["work"]
    assert call("delete_zone", zone_id="work")[0] is False and stored["zone"] == {}
    assert "HTTP 404" in call("delete_zone", zone_id="work")[1]
    for domain in ("counter", "timer", "schedule"):
        assert call("upsert_helper", domain=domain, config={"name": "N"})[0] is False
        assert helper_sent[-1][1] == f"{domain}/create"

    # to-do lists: items are read over the websocket, as the caller, and
    # changed with the services of the todo integration
    from custom_components.automation_api import todo

    todo_items = [
        {"uid": "u1", "summary": "Milk", "status": "needs_action"},
        {"uid": "u2", "summary": "Bread", "status": "completed"},
    ]
    todo_sent, todo_calls = [], []

    @asynccontextmanager
    async def fake_todo(hass, token, error):
        async def command(type_, **fields):
            todo_sent.append((token, type_, fields))
            if fields["entity_id"] != "todo.shopping":
                raise error("Entity not found (not_found)")
            return {"items": todo_items}

        yield command

    async def todo_service(domain, service, data, blocking, context):
        todo_calls.append((domain, service, data, blocking, context))
        if data.get("item") == "ghost" or data.get("item") == ["ghost"]:
            raise HomeAssistantError("Unable to find to-do list item: ghost")

    todo._connect = fake_todo
    todo.Context = lambda user_id: f"context of {user_id}"
    todo.HomeAssistantError = HomeAssistantError
    HASS.states.get = lambda entity_id: (
        "a state" if entity_id in ("todo.shopping", "light.lamp", "calendar.family", "calendar.gone") else None
    )
    HASS.services.async_call = todo_service

    found = json.loads(call("get_todo_items", entity_id="todo.shopping")[1])
    assert found == {"entity_id": "todo.shopping", "items": todo_items}, found
    assert todo_sent[-1] == ("t0ken", "todo/item/list", {"entity_id": "todo.shopping"})
    open_items = json.loads(call("get_todo_items", entity_id="todo.shopping", status="needs_action")[1])
    assert [i["uid"] for i in open_items["items"]] == ["u1"]
    assert "HTTP 400" in call("get_todo_items", entity_id="todo.shopping", status="done")[1]
    assert "HTTP 404" in call("get_todo_items", entity_id="todo.nope")[1]

    assert call("add_todo_item", entity_id="todo.shopping", item="Eggs", due_date="2026-12-01") == (
        False, json.dumps({"status": "ok"}),
    )
    assert todo_calls[-1] == (
        "todo", "add_item",
        {"entity_id": "todo.shopping", "item": "Eggs", "due_date": "2026-12-01"},
        True, "context of user-1",
    ), todo_calls[-1]
    assert call("update_todo_item", entity_id="todo.shopping", item="u1", status="completed")[0] is False
    assert todo_calls[-1][1:3] == (
        "update_item", {"entity_id": "todo.shopping", "item": "u1", "status": "completed"},
    ), todo_calls[-1]
    assert call("remove_todo_item", entity_id="todo.shopping", item="u1")[0] is False
    assert todo_calls[-1][1:3] == ("remove_item", {"entity_id": "todo.shopping", "item": ["u1"]})
    made_calls = len(todo_calls)
    for tool, arguments, why in (
        ("add_todo_item", {"entity_id": "todo.shopping", "item": " "}, "HTTP 400"),
        ("update_todo_item", {"entity_id": "todo.shopping", "item": "u1"}, "give something to change"),
        ("update_todo_item", {"entity_id": "todo.shopping", "item": "u1", "status": "done"}, "status must be"),
        ("add_todo_item", {"entity_id": "todo.nope", "item": "x"}, "HTTP 404"),
        # a light is not a to-do list, whatever its state
        ("remove_todo_item", {"entity_id": "light.lamp", "item": "x"}, "HTTP 404"),
    ):
        is_error, text = call(tool, **arguments)
        assert is_error and why in text, (tool, text)
    assert len(todo_calls) == made_calls
    # what the list refuses is the caller's mistake
    is_error, text = call("remove_todo_item", entity_id="todo.shopping", item="ghost")
    assert is_error and "HTTP 400" in text and "Unable to find" in text, text

    # calendars: events are read over REST and changed over the websocket,
    # both as the caller
    from datetime import datetime, timedelta, timezone

    from custom_components.automation_api import calendars

    calendar_requests, calendar_sent = [], []
    party = {"summary": "Party", "start": "2026-12-01T10:00:00+01:00", "end": "2026-12-01T11:00:00+01:00"}

    async def fake_calendar_request(hass, token, error, method, path, body=None):
        calendar_requests.append((token, method, path))
        if "calendar.family" not in path:
            return 404, {"message": "Entity not found"}
        return 200, [
            {
                "summary": "Party", "uid": "e1", "location": None,
                "start": {"dateTime": party["start"]}, "end": {"dateTime": party["end"]},
            },
            {"summary": "Day off", "start": {"date": "2026-12-02"}, "end": {"date": "2026-12-03"}},
        ]

    @asynccontextmanager
    async def fake_calendar(hass, token, error):
        async def command(type_, **fields):
            calendar_sent.append((token, type_, fields))
            if fields["entity_id"] == "calendar.nope":
                raise error("Entity not found (not_found)")
            if fields["entity_id"] == "calendar.holidays":
                raise error("Calendar does not support event creation (not_supported)")

        yield command

    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    calendars._request = fake_calendar_request
    calendars._connect = fake_calendar
    calendars.parse_time = lambda value, name: datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
    calendars.dt_util = SimpleNamespace(utcnow=lambda: now, as_local=lambda value: value)

    found = json.loads(call("get_calendar_events", entity_id="calendar.family")[1])
    assert found == {
        "entity_id": "calendar.family",
        "start": now.isoformat(),
        "end": (now + timedelta(days=7)).isoformat(),
        # as an event is written: plain times, nothing that is not set
        "events": [
            {**party, "uid": "e1"},
            {"summary": "Day off", "start": "2026-12-02", "end": "2026-12-03"},
        ],
    }, found
    assert calendar_requests[-1] == (
        "t0ken", "GET",
        "/api/calendars/calendar.family?start=2026-11-28T12%3A00%3A00%2B00%3A00&end=2026-12-05T12%3A00%3A00%2B00%3A00",
    ), calendar_requests[-1]
    call("get_calendar_events", entity_id="calendar.family", start="2026-12-01", days=0.5)
    assert calendar_requests[-1][2].endswith("start=2026-12-01T00%3A00%3A00%2B00%3A00&end=2026-12-01T12%3A00%3A00%2B00%3A00")
    for arguments, why in (
        ({"entity_id": "calendar.nope"}, "HTTP 404"),
        ({"entity_id": "calendar.gone"}, "HTTP 404: "),
        ({"entity_id": "light.lamp"}, "must be a calendar entity"),
        ({"entity_id": "calendar.family", "start": "2026-12-02", "end": "2026-12-01"}, "'end' must be after"),
    ):
        is_error, text = call("get_calendar_events", **arguments)
        assert is_error and why in text, text

    # only a calendar that exists is asked for its events
    assert [r[2].split("?")[0].rsplit("/", 1)[1] for r in calendar_requests] == [
        "calendar.family", "calendar.family", "calendar.gone",
    ], calendar_requests

    assert call("create_calendar_event", entity_id="calendar.family", event=party)[0] is False
    sent_party = {"summary": "Party", "dtstart": party["start"], "dtend": party["end"]}
    assert calendar_sent[-1] == (
        "t0ken", "calendar/event/create", {"entity_id": "calendar.family", "event": sent_party},
    ), calendar_sent[-1]
    assert call(
        "update_calendar_event", entity_id="calendar.family", uid="e1",
        event={**party, "summary": "Big party"}, recurrence_id="20261201T090000Z",
    )[0] is False
    assert calendar_sent[-1][1:] == (
        "calendar/event/update",
        {
            "entity_id": "calendar.family", "uid": "e1",
            "event": {**sent_party, "summary": "Big party"}, "recurrence_id": "20261201T090000Z",
        },
    ), calendar_sent[-1]
    assert call("delete_calendar_event", entity_id="calendar.family", uid="e1")[0] is False
    assert calendar_sent[-1][1:] == ("calendar/event/delete", {"entity_id": "calendar.family", "uid": "e1"})
    sent = len(calendar_sent)
    for bad, why in (
        ({"summary": "No times"}, "an event needs ['start', 'end']"),
        ({**party, "colour": "red"}, "not ['colour']"),
    ):
        is_error, text = call("create_calendar_event", entity_id="calendar.family", event=bad)
        assert is_error and "HTTP 400" in text and why in text, text
    assert len(calendar_sent) == sent
    assert "HTTP 404" in call("create_calendar_event", entity_id="calendar.nope", event=party)[1]
    is_error, text = call("create_calendar_event", entity_id="calendar.holidays", event=party)
    assert is_error and "HTTP 400" in text and "does not support event creation" in text, text

    # backups: listed and made by the backup integration, as the caller
    from custom_components.automation_api import backups

    def stored_backup(backup_id, date, **fields):
        return {
            "backup_id": backup_id, "name": backup_id.title(), "date": date,
            "agents": {"backup.local": {"size": 10, "protected": False}},
            "homeassistant_included": True, "homeassistant_version": "2026.11.3",
            "database_included": True, "addons": [], "folders": [],
            "with_automatic_settings": None, "failed_agent_ids": [], **fields,
        }

    backup_store = {
        "state": "idle",
        "last_action_event": None,
        "backups": [
            stored_backup("old", "2026-11-01T04:00:00+01:00"),
            stored_backup(
                "new", "2026-11-20T04:00:00+01:00", with_automatic_settings=True,
                agents={"backup.local": {"size": 10, "protected": True}, "cloud.cloud": {"size": 30, "protected": True}},
            ),
        ],
    }
    backup_sent, backup_naps, outcome = [], [], {"state": "completed", "after": 2}

    @asynccontextmanager
    async def fake_backups(hass, token, error):
        async def command(type_, **fields):
            backup_sent.append((token, type_, fields))
            if type_ == "backup/agents/info":
                return {"agents": [{"agent_id": "backup.local", "name": "local"}, {"agent_id": "cloud.cloud", "name": "cloud"}]}
            if type_ == "backup/info":
                return {**backup_store, "backups": list(backup_store["backups"])}
            if backup_store["state"] != "idle":
                raise error("Backup manager busy: create_backup (home_assistant_error)")
            backup_store["state"] = "create_backup"
            return {"backup_job_id": "job1"}

        yield command

    async def backup_nap(seconds):
        backup_naps.append(seconds)
        if len(backup_naps) == outcome["after"]:  # the backup manager finishes
            backup_store["state"] = "idle"
            backup_store["last_action_event"] = {"state": outcome["state"], "reason": outcome.get("reason")}
            if outcome["state"] == "completed":
                backup_store["backups"].append(stored_backup("fresh", "2026-11-30T12:00:00+01:00"))

    backups._connect = fake_backups
    backups.asyncio = SimpleNamespace(sleep=backup_nap)

    found = json.loads(call("list_backups")[1])
    assert [b["backup_id"] for b in found["backups"]] == ["new", "old"], found
    assert found["backups"][0] == {
        "backup_id": "new", "name": "New", "date": "2026-11-20T04:00:00+01:00", "size": 30,
        "agent_ids": ["backup.local", "cloud.cloud"], "protected": True,
        "homeassistant_included": True, "homeassistant_version": "2026.11.3",
        "database_included": True, "addons": [], "folders": [], "automatic": True,
        "failed_agent_ids": [],
    }, found["backups"][0]
    assert found["state"] == "idle" and [a["agent_id"] for a in found["agents"]] == ["backup.local", "cloud.cloud"]
    assert backup_sent[0] == ("t0ken", "backup/info", {})

    # without waiting the answer is the job; by default the backup stays local
    is_error, text = call("create_backup", name="Before change", include_database=False)
    assert not is_error and json.loads(text) == {"status": "started", "backup_job_id": "job1"}, text
    assert backup_sent[-1] == (
        "t0ken", "backup/generate",
        {"agent_ids": ["backup.local"], "include_database": False, "name": "Before change"},
    ), backup_sent[-1]
    assert not backup_naps
    # one at a time: what the backup manager refuses is a 400
    is_error, text = call("create_backup")
    assert is_error and "HTTP 400" in text and "Backup manager busy" in text, text

    # waiting: the new backup once the manager is idle again
    backup_store["state"] = "idle"
    is_error, text = call("create_backup", automatic=True, name="ignored", wait_seconds=30)
    done = json.loads(text)
    assert not is_error and done["status"] == "completed" and done["backup"]["backup_id"] == "fresh", text
    assert backup_sent[-3][1:] == ("backup/generate_with_automatic_settings", {}), backup_sent[-3]
    assert backup_naps == [2, 2], backup_naps
    # a backup that fails says why
    backup_naps.clear()
    outcome.update(state="failed", reason="upload_failed", after=1)
    failed = json.loads(call("create_backup", agent_ids=["cloud.cloud"], wait_seconds=30)[1])
    assert failed == {"status": "failed", "backup_job_id": "job1", "reason": "upload_failed"}, failed
    assert backup_sent[-2][2] == {"agent_ids": ["cloud.cloud"], "include_database": True}, backup_sent[-2]
    # not done within the wait: still started; the wait is capped
    backup_naps.clear()
    outcome["after"] = 10**6
    slow = json.loads(call("create_backup", wait_seconds=5)[1])
    assert slow == {"status": "started", "backup_job_id": "job1"} and backup_naps == [2, 2, 2], backup_naps
    backup_store["state"] = "idle"
    backup_naps.clear()
    call("create_backup", wait_seconds=10**6)
    assert sum(backup_naps) == backups.MAX_WAIT, sum(backup_naps)
    backup_store["state"] = "idle"

    started = len([s for s in backup_sent if "generate" in s[1]])
    post = lambda body: asyncio.run(  # noqa: E731 - the REST body, past the tool's own arguments
        backups.create_backup(HASS, "t0ken", body)
    )
    for bad, why in (
        ({"agent_ids": ["nope.nope"]}, "must be one or more of ['backup.local', 'cloud.cloud']"),
        ({"automatic": True, "name": "x"}, "takes all its settings"),
        ({"password": "secret"}, "a backup takes"),
        ({"include_database": "no"}, "true or false"),
        ({"wait_seconds": "long"}, "must be a number"),
    ):
        try:
            post(bad)
        except ValueError as e:
            assert why in str(e), e
        else:
            raise AssertionError(f"{bad} was accepted")
    assert len([s for s in backup_sent if "generate" in s[1]]) == started

    # list_entities: finds an entity by the name Home Assistant shows, and an
    # unknown area is an error instead of every entity there is
    def entry(entity_id, name=None, original_name=None, area_id=None, device_id=None,
              disabled_by=None):
        return SimpleNamespace(
            entity_id=entity_id, name=name, original_name=original_name,
            area_id=area_id, device_id=device_id, disabled_by=disabled_by,
        )

    registered = [
        entry("light.a1", original_name="Ceiling", device_id="d1"),
        entry("light.b2", name="Desk lamp", original_name="Bulb", area_id="office"),
        entry("sensor.c3", original_name="Power"),  # enabled, but no state (yet)
        entry("sensor.d4"),
        entry("sensor.e5", original_name="Power today", disabled_by="user"),
        entry("light.f6", original_name="Old lamp", area_id="office", disabled_by="integration"),
    ]
    states = {
        "light.a1": SimpleNamespace(name="Hue Ceiling", state="on"),
        "light.b2": SimpleNamespace(name="Desk lamp", state="off"),
    }
    views = mcp.views
    kept = views.area_registry, views.entity_registry, views.device_registry
    areas = [
        SimpleNamespace(id="dining", name="Dining room"),
        SimpleNamespace(id="office", name="Office"),
    ]
    views.area_registry = MagicMock()
    views.area_registry.async_get.return_value.async_list_areas.return_value = areas
    views.entity_registry = MagicMock()
    views.entity_registry.async_get.return_value.entities = {
        e.entity_id: e for e in registered
    }
    views.device_registry = MagicMock()
    views.device_registry.async_get.return_value.async_get = {
        "d1": SimpleNamespace(area_id="dining")
    }.get

    def entities(**query):
        request = MagicMock(query=query)
        request.__getitem__.return_value = SimpleNamespace(is_admin=True)
        request.app = {"hass": SimpleNamespace(states=states)}
        resp = asyncio.run(views.AutomationApiEntitiesView().get(request))
        return resp.status, json.loads(resp.body)

    def names(**query):
        return {e["entity_id"]: e["name"] for e in entities(**query)[1]["items"]}

    assert names() == {
        "light.a1": "Hue Ceiling",
        "light.b2": "Desk lamp",
        "sensor.c3": "Power",
        "sensor.d4": None,
    }, names()
    # with the state, so one call answers "are the lights on?"
    assert {e["entity_id"]: e["state"] for e in entities()[1]["items"]} == {
        "light.a1": "on", "light.b2": "off", "sensor.c3": None, "sensor.d4": None,
    }
    assert list(names(search="hue ceil")) == ["light.a1"]
    assert list(names(search="POWER")) == ["sensor.c3"]
    assert list(names(search="b2")) == ["light.b2"]
    # a disabled entity cannot be read or controlled, so it is never listed
    assert list(names(area="office")) == ["light.b2"]
    assert names(search="e5") == {}
    assert list(names(area="dining ROOM", domain="light")) == ["light.a1"]
    status, body = entities(area="Kitchen")
    assert status == 400 and "Dining room, Office" in body["error"], body
    views.area_registry, views.entity_registry, views.device_registry = kept

    # get_state: one entity as before, several separated by commas
    known = {
        i: SimpleNamespace(as_dict=lambda i=i: {"entity_id": i, "state": "on"})
        for i in ("light.a1", "light.b2")
    }
    ctx = SimpleNamespace(hass=SimpleNamespace(states=known))

    def state_of(entity_id):
        return asyncio.run(mcp.get_state(ctx, entity_id))

    assert state_of("light.a1") == {"entity_id": "light.a1", "state": "on"}
    several = state_of("light.a1, light.b2,light.gone")
    assert [e["entity_id"] for e in several["items"]] == ["light.a1", "light.b2"]
    assert several["not_found"] == ["light.gone"], several
    for missing in ("light.gone", "light.gone,light.lost", "", ","):
        try:
            state_of(missing)
        except LookupError as e:
            assert "entity not found" in str(e), e
        else:
            raise AssertionError(f"{missing!r} was found")

    print("ok")


if __name__ == "__main__":
    main()
