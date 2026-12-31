from __future__ import annotations

import os

from aiohttp import web
from homeassistant import data_entry_flow
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized
import voluptuous as vol
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import area_registry, entity_registry, device_registry
from homeassistant.helpers import issue_registry, translation
from homeassistant.util.yaml import load_yaml

from .const import DOMAIN, LOG_FILE
from .utils import log, reload_all, reload_domain, restart
from . import config_api
from . import energy as energy_mod
from .ha_client import connect as _ha_connect
from . import helper_entries
from . import helpers as helpers_mod
from . import lovelace as lovelace_mod
from . import registry as registry_mod
from . import history as history_mod
from . import stats as stats_mod
from . import hacs as hacs_mod
from . import labels as labels_mod
from . import todo as todo_mod
from . import calendars as calendars_mod
from . import backups as backups_mod


CREATE_SCHEMA = vol.Schema(
    {
        vol.Required("id"): cv.string,
        vol.Required("name"): cv.string,
        vol.Optional("description", default=""): cv.string,
        vol.Required("trigger"): list,
        vol.Optional("condition", default=[]): list,
        vol.Required("action"): list,
        vol.Optional("mode", default="single"): cv.string,
    }
)


def _require_admin(request) -> None:
    """Every endpoint changes configuration, so mirror HA's own config API:
    the bearer token must belong to an administrator."""
    if not request["hass_user"].is_admin:
        raise Unauthorized()


def _bearer(request) -> str | None:
    """The caller's access token, for what is done as that user."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return token if scheme == "Bearer" else None


class AutomationApiView(HomeAssistantView):
    url = "/api/automation_api/automations"
    name = "api:automation_api:automations"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)

        query_id = request.query.get("id")
        if query_id and not query_id.startswith("automation."):
            query_id = f"automation.{query_id}"

        states = hass.states.async_all("automation")
        items = []
        for st in states:
            if query_id and st.entity_id != query_id:
                continue
            attrs = dict(st.attributes)
            items.append(
                {
                    "entity_id": st.entity_id,
                    "id": st.entity_id.split(".", 1)[1],
                    "name": attrs.get("friendly_name"),
                    "state": st.state,
                    "last_triggered": attrs.get("last_triggered"),
                    "attributes": attrs,
                }
            )

        if query_id:
            if not items:
                return self.json({"error": "not found"}, status_code=404)
            return self.json(items[0])

        return self.json({"items": items})

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)

        try:
            data = await request.json()
        except Exception:
            return self.json({"error": "invalid json"}, status_code=400)
        try:
            data = CREATE_SCHEMA(data)
        except vol.Invalid as e:
            return self.json({"error": f"invalid payload: {e}"}, status_code=400)

        await log(hass, f"HTTP create/update id={data.get('id')}")
        try:
            await config_api.save(
                hass,
                _bearer(request),
                "automation",
                data["id"],
                {
                    "alias": data["name"],
                    "description": data["description"],
                    "trigger": data["trigger"],
                    "condition": data["condition"],
                    "action": data["action"],
                    "mode": data["mode"],
                },
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", "id": data.get("id")})

    async def delete(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)

        automation_id = request.query.get("id")
        if not automation_id:
            return self.json({"error": "missing id"}, status_code=400)

        await log(hass, f"HTTP delete id={automation_id}")
        try:
            removed = await config_api.delete(
                hass, _bearer(request), "automation", automation_id
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if not removed:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "id": automation_id})


class AutomationApiTriggerView(HomeAssistantView):
    url = "/api/automation_api/trigger"
    name = "api:automation_api:trigger"

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)

        try:
            data = await request.json()
        except Exception:
            data = {}

        automation_id = data.get("id") or request.query.get("id")
        if not automation_id:
            return self.json({"error": "missing id"}, status_code=400)
        if not automation_id.startswith("automation."):
            automation_id = f"automation.{automation_id}"

        await log(hass, f"HTTP trigger entity_id={automation_id}")
        try:
            await hass.services.async_call(
                "automation", "trigger", {"entity_id": automation_id, "skip_condition": True}, blocking=True
            )
        except Exception:
            return self.json({"error": "automation not found or trigger failed"}, status_code=404)
        return self.json({"status": "ok", "entity_id": automation_id})


class AutomationApiAreasView(HomeAssistantView):
    url = "/api/automation_api/areas"
    name = "api:automation_api:areas"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)

        reg = area_registry.async_get(hass)
        items = [
            {"id": a.id, "name": a.name}
            for a in reg.async_list_areas()
        ]
        return self.json({"items": items})


class AutomationApiEntitiesView(HomeAssistantView):
    url = "/api/automation_api/entities"
    name = "api:automation_api:entities"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)

        domain = request.query.get("domain")
        area_name = request.query.get("area")
        search = (request.query.get("search") or "").lower()

        ar = area_registry.async_get(hass)
        er = entity_registry.async_get(hass)
        dr = device_registry.async_get(hass)

        area_id = None
        if area_name:
            for a in ar.async_list_areas():
                if a.name.lower() == area_name.lower():
                    area_id = a.id
                    break
            else:
                known = ", ".join(sorted(a.name for a in ar.async_list_areas()))
                return self.json(
                    {"error": f"unknown area: {area_name}; known areas: {known}"},
                    status_code=400,
                )

        items = []
        for e in er.entities.values():
            # Disabled: nothing to read or control. The registry view lists these.
            if e.disabled_by:
                continue
            if domain and not e.entity_id.startswith(domain + "."):
                continue

            effective_area_id = e.area_id
            if not effective_area_id and e.device_id:
                # dr.devices.get() calls report_usage per lookup on HA 2026.x,
                # which made this loop take seconds.
                dev = dr.async_get(e.device_id)
                if dev:
                    effective_area_id = dev.area_id

            if area_id and effective_area_id != area_id:
                continue
            # The name Home Assistant shows; an entity can be without a state.
            state = hass.states.get(e.entity_id)
            name = state.name if state else e.name or e.original_name
            if search and search not in (name or "").lower() and search not in e.entity_id.lower():
                continue
            items.append({
                "entity_id": e.entity_id,
                "name": name,
                "state": state.state if state else None,
                "area_id": effective_area_id,
            })
        return self.json({"items": items})


class AutomationApiYamlView(HomeAssistantView):
    url = "/api/automation_api/automations_yaml"
    name = "api:automation_api:automations_yaml"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)

        query_id = request.query.get("id")
        if query_id and query_id.startswith("automation."):
            query_id = query_id.split(".", 1)[1]

        path = hass.config.path("automations.yaml")

        def _load():
            data = load_yaml(path) or []
            if isinstance(data, dict):
                return data.get("automation", [])
            return data

        items = await hass.async_add_executor_job(_load)

        if query_id:
            for it in items:
                if it.get("id") == query_id:
                    return self.json(it)
            return self.json({"error": "not found"}, status_code=404)

        return self.json({"items": items})


class AutomationApiLogView(HomeAssistantView):
    url = "/api/automation_api/log"
    name = "api:automation_api:log"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)

        path = hass.config.path(LOG_FILE)
        if not path or not await hass.async_add_executor_job(os.path.exists, path):
            return self.json({"error": "not found"}, status_code=404)
        return web.FileResponse(path, headers={"Content-Type": "text/plain; charset=utf-8"})


class _AuthedView(HomeAssistantView):
    """Base view with a JSON-body helper; auth is HA's own (bearer token, admin)."""

    async def _json_body(self, request):
        try:
            data = await request.json()
        except Exception:
            return None, self.json({"error": "invalid json"}, status_code=400)
        return data, None


class _EditorItemView(_AuthedView):
    """A script or a scene, through the config API of its editor."""

    domain: str

    def _entity_id(self, hass: HomeAssistant, item_id: str) -> str | None:
        raise NotImplementedError

    async def get(self, request, item_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            config = await config_api.get(hass, _bearer(request), self.domain, item_id)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if config is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json(config)

    async def put(self, request, item_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP create/update {self.domain} {item_id}")
        try:
            await config_api.save(hass, _bearer(request), self.domain, item_id, data)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json(
            {"status": "ok", "id": item_id, "entity_id": self._entity_id(hass, item_id)}
        )

    async def delete(self, request, item_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        await log(hass, f"HTTP delete {self.domain} {item_id}")
        try:
            removed = await config_api.delete(
                hass, _bearer(request), self.domain, item_id
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if not removed:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "id": item_id})


class ScriptItemView(_EditorItemView):
    url = "/api/automation_api/scripts/{item_id}"
    name = "api:automation_api:script"
    domain = "script"

    def _entity_id(self, hass: HomeAssistant, item_id: str) -> str | None:
        return f"script.{item_id}"


class SceneItemView(_EditorItemView):
    url = "/api/automation_api/scenes/{item_id}"
    name = "api:automation_api:scene"
    domain = "scene"

    def _entity_id(self, hass: HomeAssistant, item_id: str) -> str | None:
        # Home Assistant names the entity after the scene, not after its id
        return entity_registry.async_get(hass).async_get_entity_id(
            "scene", "homeassistant", item_id
        )


class HelpersListView(_AuthedView):
    url = "/api/automation_api/helpers/{domain}"
    name = "api:automation_api:helpers:list"

    async def get(self, request, domain):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            items = await helpers_mod.list_helpers(hass, _bearer(request), domain)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"items": items})

    async def post(self, request, domain):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        await log(hass, f"HTTP create helper {domain}")
        try:
            item = await helpers_mod.create_helper(hass, _bearer(request), domain, data)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", "domain": domain, "helper": item})


class HelperItemView(_AuthedView):
    url = "/api/automation_api/helpers/{domain}/{helper_id}"
    name = "api:automation_api:helper"

    async def get(self, request, domain, helper_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            item = await helpers_mod.get_helper(
                hass, _bearer(request), domain, helper_id
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if item is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json(item)

    async def put(self, request, domain, helper_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        await log(hass, f"HTTP update helper {domain}/{helper_id}")
        try:
            item = await helpers_mod.update_helper(
                hass, _bearer(request), domain, helper_id, data
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if item is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "domain": domain, "helper": item})

    async def delete(self, request, domain, helper_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        await log(hass, f"HTTP delete helper {domain}/{helper_id}")
        try:
            removed = await helpers_mod.delete_helper(
                hass, _bearer(request), domain, helper_id
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if not removed:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "domain": domain, "id": helper_id})


class _HelperEntriesView(_AuthedView):
    """Helpers kept as config entries of `domain`: list and create."""

    domain: str

    def _matches(self, item: dict, kind: str | None) -> bool:
        return True

    async def get(self, request, kind=None):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        items = [
            item
            for item in helper_entries.list_entries(hass, self.domain)
            if self._matches(item, kind)
        ]
        return self.json({"items": items})

    async def post(self, request, kind=None):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        await log(hass, f"HTTP create {self.domain} helper {kind or ''}".rstrip())
        try:
            item = await helper_entries.create_entry(hass, self.domain, data, kind)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", **item})


class _HelperEntryView(_AuthedView):
    """One helper kept as a config entry of `domain`."""

    domain: str

    def _matches(self, item: dict, kind: str | None) -> bool:
        return True

    async def get(self, request, entry_id, kind=None):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        item = helper_entries.get_entry(hass, self.domain, entry_id)
        if item is None or not self._matches(item, kind):
            return self.json({"error": "not found"}, status_code=404)
        return self.json(item)

    async def put(self, request, entry_id, kind=None):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        item = helper_entries.get_entry(hass, self.domain, entry_id)
        if item is None or not self._matches(item, kind):
            return self.json({"error": "not found"}, status_code=404)
        await log(hass, f"HTTP update {self.domain} helper {entry_id}")
        try:
            item = await helper_entries.update_entry(hass, self.domain, entry_id, data)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", **item})

    async def delete(self, request, entry_id, kind=None):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        item = helper_entries.get_entry(hass, self.domain, entry_id)
        if item is None or not self._matches(item, kind):
            return self.json({"error": "not found"}, status_code=404)
        await log(hass, f"HTTP delete {self.domain} helper {entry_id}")
        await helper_entries.delete_entry(hass, self.domain, entry_id)
        return self.json({"status": "ok", "entry_id": entry_id})


def _is_template_type(item: dict, ttype: str | None) -> bool:
    return item["config"].get("template_type") == ttype


class TemplateListView(_HelperEntriesView):
    url = "/api/automation_api/template/{kind}"
    name = "api:automation_api:template:list"
    domain = "template"
    _matches = staticmethod(_is_template_type)


class TemplateItemView(_HelperEntryView):
    url = "/api/automation_api/template/{kind}/{entry_id}"
    name = "api:automation_api:template:item"
    domain = "template"
    _matches = staticmethod(_is_template_type)


class HistoryStatsListView(_HelperEntriesView):
    url = "/api/automation_api/history_stats"
    name = "api:automation_api:history_stats:list"
    domain = "history_stats"


class HistoryStatsItemView(_HelperEntryView):
    url = "/api/automation_api/history_stats/{entry_id}"
    name = "api:automation_api:history_stats:item"
    domain = "history_stats"


class ReloadView(_AuthedView):
    url = "/api/automation_api/reload"
    name = "api:automation_api:reload"

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        domains = body.get("domains") if isinstance(body, dict) else None
        if domains:
            if not isinstance(domains, list):
                return self.json({"error": "'domains' must be a list"}, status_code=400)
            results = {}
            for d in domains:
                results[d] = await reload_domain(hass, d)
            return self.json({"status": "ok", "results": results})
        ok = await reload_all(hass)
        return self.json({"status": "ok" if ok else "failed", "method": "reload_all"})


class RestartView(_AuthedView):
    url = "/api/automation_api/restart"
    name = "api:automation_api:restart"

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        await log(hass, "HTTP restart requested")
        hass.async_create_task(restart(hass))
        return self.json({"status": "scheduled"})


# --- Lovelace dashboards -------------------------------------------------

class LovelaceDashboardsView(_AuthedView):
    url = "/api/automation_api/lovelace/dashboards"
    name = "api:automation_api:lovelace:dashboards"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            items = await lovelace_mod.list_dashboards(hass)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"items": items})

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        url_path = data.get("url_path")
        title = data.get("title")
        if not url_path or not title:
            return self.json(
                {"error": "'url_path' and 'title' are required"},
                status_code=400,
            )
        await log(hass, f"HTTP create dashboard {url_path}")
        try:
            created = await lovelace_mod.create_dashboard(
                hass,
                _bearer(request),
                url_path=url_path,
                title=title,
                icon=data.get("icon"),
                show_in_sidebar=bool(data.get("show_in_sidebar", True)),
                require_admin=bool(data.get("require_admin", False)),
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        except Exception as e:
            return self.json({"error": f"create failed: {e}"}, status_code=500)
        return self.json({"status": "ok", "dashboard": created})


class LovelaceDashboardItemView(_AuthedView):
    url = "/api/automation_api/lovelace/dashboards/{url_path}"
    name = "api:automation_api:lovelace:dashboard"

    async def patch(self, request, url_path):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP update dashboard {url_path}")
        try:
            updated = await lovelace_mod.update_dashboard(
                hass, _bearer(request), url_path, data
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        except Exception as e:
            return self.json({"error": f"update failed: {e}"}, status_code=500)
        return self.json({"status": "ok", "dashboard": updated})

    async def delete(self, request, url_path):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        await log(hass, f"HTTP delete dashboard {url_path}")
        try:
            removed = await lovelace_mod.delete_dashboard(
                hass, _bearer(request), url_path
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if not removed:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "url_path": url_path})


class LovelaceConfigView(_AuthedView):
    url = "/api/automation_api/lovelace/config/{url_path}"
    name = "api:automation_api:lovelace:config"

    async def get(self, request, url_path):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            cfg = await lovelace_mod.get_config(hass, url_path)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if cfg is None:
            return self.json({"error": "not found"}, status_code=404)
        if _bool_query(request, "hash"):
            return self.json(
                {"config_hash": lovelace_mod.config_hash(cfg), "config": cfg}
            )
        return self.json(cfg)

    def _stale(self, e: lovelace_mod.StaleConfig):
        return self.json(
            {"error": str(e), "config_hash": e.current_hash}, status_code=409
        )

    async def put(self, request, url_path):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP overwrite dashboard config {url_path}")
        try:
            await lovelace_mod.set_config(
                hass, url_path, data, request.query.get("config_hash")
            )
        except lovelace_mod.StaleConfig as e:
            return self._stale(e)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        except Exception as e:
            return self.json({"error": f"save failed: {e}"}, status_code=500)
        return self.json(
            {
                "status": "ok",
                "url_path": url_path,
                "config_hash": lovelace_mod.config_hash(data),
            }
        )

    async def patch(self, request, url_path):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP patch dashboard config {url_path}")
        try:
            result = await lovelace_mod.patch_config(
                hass, url_path, data.get("patch"), data.get("config_hash")
            )
        except lovelace_mod.StaleConfig as e:
            return self._stale(e)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", "url_path": url_path, **result})


class LovelaceResourcesView(_AuthedView):
    url = "/api/automation_api/lovelace/resources"
    name = "api:automation_api:lovelace:resources"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            items = await lovelace_mod.list_resources(hass, _bearer(request))
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"items": items})

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP create dashboard resource {data.get('url')}")
        try:
            item = await lovelace_mod.create_resource(
                hass, _bearer(request), data.get("url"), data.get("type")
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", "resource": item})


class LovelaceResourceItemView(_AuthedView):
    url = "/api/automation_api/lovelace/resources/{resource_id}"
    name = "api:automation_api:lovelace:resource"

    async def patch(self, request, resource_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP update dashboard resource {resource_id}")
        try:
            item = await lovelace_mod.update_resource(
                hass, _bearer(request), resource_id, data.get("url"), data.get("type")
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if item is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "resource": item})

    async def delete(self, request, resource_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        await log(hass, f"HTTP delete dashboard resource {resource_id}")
        try:
            removed = await lovelace_mod.delete_resource(
                hass, _bearer(request), resource_id
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if not removed:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "resource_id": resource_id})


class LovelaceViewView(_AuthedView):
    url = "/api/automation_api/lovelace/view/{url_path}"
    name = "api:automation_api:lovelace:view:append"

    async def post(self, request, url_path):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP append view to {url_path}")
        try:
            result = await lovelace_mod.append_view(hass, url_path, data)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        except Exception as e:
            return self.json({"error": f"append view failed: {e}"}, status_code=500)
        return self.json({"status": "ok", **result})


class LovelaceViewItemView(_AuthedView):
    url = "/api/automation_api/lovelace/view/{url_path}/{view_index}"
    name = "api:automation_api:lovelace:view:item"

    async def put(self, request, url_path, view_index):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            idx = int(view_index)
        except ValueError:
            return self.json({"error": "view_index must be int"}, status_code=400)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP replace view {url_path}/{idx}")
        try:
            result = await lovelace_mod.replace_view(hass, url_path, idx, data)
        except (ValueError, IndexError) as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", **result})

    async def delete(self, request, url_path, view_index):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            idx = int(view_index)
        except ValueError:
            return self.json({"error": "view_index must be int"}, status_code=400)
        await log(hass, f"HTTP delete view {url_path}/{idx}")
        try:
            result = await lovelace_mod.delete_view(hass, url_path, idx)
        except (ValueError, IndexError) as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", **result})


class LovelaceCardView(_AuthedView):
    url = "/api/automation_api/lovelace/card/{url_path}/{view_index}"
    name = "api:automation_api:lovelace:card:append"

    async def post(self, request, url_path, view_index):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            vidx = int(view_index)
        except ValueError:
            return self.json({"error": "view_index must be int"}, status_code=400)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP append card {url_path}/{vidx}")
        try:
            result = await lovelace_mod.append_card(hass, url_path, vidx, data)
        except (ValueError, IndexError) as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", **result})


class LovelaceCardItemView(_AuthedView):
    url = "/api/automation_api/lovelace/card/{url_path}/{view_index}/{card_index}"
    name = "api:automation_api:lovelace:card:item"

    async def put(self, request, url_path, view_index, card_index):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            vidx = int(view_index)
            cidx = int(card_index)
        except ValueError:
            return self.json({"error": "indices must be int"}, status_code=400)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP replace card {url_path}/{vidx}/{cidx}")
        try:
            result = await lovelace_mod.replace_card(
                hass, url_path, vidx, cidx, data
            )
        except (ValueError, IndexError) as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", **result})

    async def delete(self, request, url_path, view_index, card_index):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            vidx = int(view_index)
            cidx = int(card_index)
        except ValueError:
            return self.json({"error": "indices must be int"}, status_code=400)
        await log(hass, f"HTTP delete card {url_path}/{vidx}/{cidx}")
        try:
            result = await lovelace_mod.delete_card(hass, url_path, vidx, cidx)
        except (ValueError, IndexError) as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", **result})


# --- Entity / Device / Config-entries registries ------------------------

def _bool_query(request, name):
    v = request.query.get(name)
    if v is None:
        return None
    return v.lower() in ("1", "true", "yes")


class EntityRegistryListView(_AuthedView):
    url = "/api/automation_api/entity_registry"
    name = "api:automation_api:entity_registry:list"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        items = await registry_mod.list_entities(
            hass,
            domain=request.query.get("domain"),
            platform=request.query.get("platform"),
            device_id=request.query.get("device_id"),
            area_id=request.query.get("area_id"),
            config_entry_id=request.query.get("config_entry_id"),
            disabled=_bool_query(request, "disabled"),
            label=request.query.get("label"),
        )
        return self.json({"items": items})


class EntityRegistryItemView(_AuthedView):
    url = "/api/automation_api/entity_registry/{entity_id}"
    name = "api:automation_api:entity_registry:item"

    async def get(self, request, entity_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        item = await registry_mod.get_entity(hass, entity_id)
        if item is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json(item)

    async def patch(self, request, entity_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP update entity_registry {entity_id}")
        try:
            updated = await registry_mod.update_entity(hass, entity_id, data)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        except Exception as e:
            return self.json({"error": f"update failed: {e}"}, status_code=500)
        if updated is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json(updated)

    async def delete(self, request, entity_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        await log(hass, f"HTTP delete entity_registry {entity_id}")
        removed = await registry_mod.delete_entity(hass, entity_id)
        if not removed:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "entity_id": entity_id})


class DeviceRegistryListView(_AuthedView):
    url = "/api/automation_api/device_registry"
    name = "api:automation_api:device_registry:list"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        items = await registry_mod.list_devices(
            hass,
            area_id=request.query.get("area_id"),
            manufacturer=request.query.get("manufacturer"),
            model=request.query.get("model"),
            integration=request.query.get("integration"),
            config_entry_id=request.query.get("config_entry_id"),
            disabled=_bool_query(request, "disabled"),
            label=request.query.get("label"),
        )
        return self.json({"items": items})


class DeviceRegistryItemView(_AuthedView):
    url = "/api/automation_api/device_registry/{device_id}"
    name = "api:automation_api:device_registry:item"

    async def get(self, request, device_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        item = await registry_mod.get_device(hass, device_id)
        if item is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json(item)

    async def patch(self, request, device_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(data, dict):
            return self.json({"error": "body must be a dict"}, status_code=400)
        await log(hass, f"HTTP update device_registry {device_id}")
        try:
            updated = await registry_mod.update_device(hass, device_id, data)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        except Exception as e:
            return self.json({"error": f"update failed: {e}"}, status_code=500)
        if updated is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json(updated)

    async def delete(self, request, device_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        await log(hass, f"HTTP delete device_registry {device_id}")
        removed = await registry_mod.delete_device(hass, device_id)
        if not removed:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "device_id": device_id})


class ConfigEntryListView(_AuthedView):
    url = "/api/automation_api/config_entries"
    name = "api:automation_api:config_entries:list"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        items = await registry_mod.list_config_entries(
            hass, domain=request.query.get("domain")
        )
        return self.json({"items": items})


class ConfigEntryItemView(_AuthedView):
    url = "/api/automation_api/config_entries/{entry_id}"
    name = "api:automation_api:config_entries:item"

    async def get(self, request, entry_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        item = await registry_mod.get_config_entry(hass, entry_id)
        if item is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json(item)

    async def delete(self, request, entry_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        await log(hass, f"HTTP delete config_entry {entry_id}")
        try:
            ok = await registry_mod.remove_config_entry(hass, entry_id)
        except Exception as e:
            return self.json({"error": f"remove failed: {e}"}, status_code=500)
        if not ok:
            return self.json({"error": "not found or remove failed"}, status_code=404)
        return self.json({"status": "ok", "entry_id": entry_id})


class HistoryView(_AuthedView):
    url = "/api/automation_api/history"
    name = "api:automation_api:history"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)

        entity_id_param = request.query.get("entity_id")
        if not entity_id_param:
            return self.json({"error": "missing entity_id"}, status_code=400)
        entity_ids = [e.strip() for e in entity_id_param.split(",") if e.strip()]
        if not entity_ids:
            return self.json({"error": "missing entity_id"}, status_code=400)

        try:
            start_time, end_time = history_mod.parse_time_window(
                start=request.query.get("start"),
                end=request.query.get("end"),
                hours=request.query.get("hours"),
                days=request.query.get("days"),
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)

        significant = _bool_query(request, "significant") or False
        minimal = _bool_query(request, "minimal")
        if minimal is None:
            minimal = True
        no_attributes = _bool_query(request, "no_attributes")
        if no_attributes is None:
            no_attributes = True

        try:
            items = await history_mod.fetch_history(
                hass,
                _bearer(request),
                entity_ids=entity_ids,
                start_time=start_time,
                end_time=end_time,
                significant=significant,
                minimal=minimal,
                no_attributes=no_attributes,
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)

        return self.json(
            {
                "start": start_time.isoformat(),
                "end": end_time.isoformat(),
                "counts": {eid: len(v) for eid, v in items.items()},
                "items": items,
            }
        )


def _list_query(request, name: str) -> list[str]:
    """A comma-separated query parameter as a list."""
    return [part.strip() for part in (request.query.get(name) or "").split(",") if part.strip()]


def _window(request):
    return history_mod.parse_time_window(
        start=request.query.get("start"),
        end=request.query.get("end"),
        hours=request.query.get("hours"),
        days=request.query.get("days"),
    )


def _limit(request, default: int, name: str = "limit") -> int:
    try:
        limit = int(request.query.get(name, default))
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None
    if limit < 1:
        raise ValueError(f"{name} must be at least 1")
    return limit


class StatisticsListView(_AuthedView):
    url = "/api/automation_api/statistics"
    name = "api:automation_api:statistics:list"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            items = await stats_mod.list_statistics(
                hass,
                _bearer(request),
                search=request.query.get("search"),
                kind=request.query.get("type"),
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"items": items})


class StatisticsDataView(_AuthedView):
    url = "/api/automation_api/statistics/data"
    name = "api:automation_api:statistics:data"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        period = request.query.get("period", "day")
        try:
            # "energy:Wh,volume:L" -> {"energy": "Wh", "volume": "L"}
            units = dict(pair.split(":", 1) for pair in _list_query(request, "units"))
            start, end = stats_mod.window(
                period,
                start=request.query.get("start"),
                end=request.query.get("end"),
                hours=request.query.get("hours"),
                days=request.query.get("days"),
            )
            result = await stats_mod.get_statistics(
                hass,
                _bearer(request),
                statistic_ids=_list_query(request, "statistic_ids"),
                start=start,
                end=end,
                period=period,
                types=_list_query(request, "types") or None,
                units=units or None,
                max_rows=_limit(request, stats_mod.DEFAULT_MAX_ROWS, "max_rows"),
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json(result)


class _StatisticsWriteView(_AuthedView):
    """A change to the statistics; it only describes itself unless the body
    holds `"dry_run": false`."""

    what: str

    async def _run(self, hass, token, body: dict, dry_run: bool) -> dict:
        raise NotImplementedError

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        body, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(body, dict) or not isinstance(body.get("statistic_id"), str):
            return self.json({"error": "missing statistic_id"}, status_code=400)
        dry_run = body.get("dry_run", True) is not False
        if not dry_run:
            await log(hass, f"HTTP {self.what} statistics {body['statistic_id']}")
        try:
            result = await self._run(hass, _bearer(request), body, dry_run)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok", **result})


class StatisticsAdjustView(_StatisticsWriteView):
    url = "/api/automation_api/statistics/adjust_sum"
    name = "api:automation_api:statistics:adjust_sum"
    what = "adjust sum of"

    async def _run(self, hass, token, body: dict, dry_run: bool) -> dict:
        return await stats_mod.adjust_sum(
            hass,
            token,
            statistic_id=body["statistic_id"],
            start_time=body.get("start_time"),
            adjustment=body.get("adjustment"),
            unit=body.get("unit"),
            dry_run=dry_run,
        )


class StatisticsImportView(_StatisticsWriteView):
    url = "/api/automation_api/statistics/import"
    name = "api:automation_api:statistics:import"
    what = "import"

    async def _run(self, hass, token, body: dict, dry_run: bool) -> dict:
        return await stats_mod.import_rows(
            hass,
            token,
            statistic_id=body["statistic_id"],
            stats=body.get("stats"),
            dry_run=dry_run,
        )


class TraceListView(_AuthedView):
    url = "/api/automation_api/traces/{domain}"
    name = "api:automation_api:traces:list"

    async def get(self, request, domain):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            items = await history_mod.list_traces(
                hass, _bearer(request), domain, request.query.get("item_id")
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"items": items})


class TraceItemView(_AuthedView):
    url = "/api/automation_api/traces/{domain}/{item_id}/{run_id}"
    name = "api:automation_api:traces:item"

    async def get(self, request, domain, item_id, run_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            trace = await history_mod.get_trace(
                hass, _bearer(request), domain, item_id, run_id
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if trace is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json(trace)


class LogbookView(_AuthedView):
    url = "/api/automation_api/logbook"
    name = "api:automation_api:logbook"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            limit = _limit(request, 200)
            start_time, end_time = _window(request)
            events = await history_mod.fetch_logbook(
                hass,
                _bearer(request),
                start_time=start_time,
                end_time=end_time,
                entity_ids=_list_query(request, "entity_id") or None,
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json(
            {
                "start": start_time.isoformat(),
                "end": end_time.isoformat(),
                "total": len(events),
                # the latest ones, when there are more than fit
                "items": events[-limit:],
            }
        )


class SystemLogView(_AuthedView):
    url = "/api/automation_api/system_log"
    name = "api:automation_api:system_log"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            limit = _limit(request, 50)
            entries = await history_mod.fetch_system_log(
                hass,
                _bearer(request),
                level=request.query.get("level"),
                search=request.query.get("search"),
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"total": len(entries), "items": entries[:limit]})


class ConfigEntryActionView(_AuthedView):
    url = "/api/automation_api/config_entries/{entry_id}/{action}"
    name = "api:automation_api:config_entries:action"

    async def post(self, request, entry_id, action):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        await log(hass, f"HTTP config_entry action {entry_id} {action}")
        if action == "reconfigure":
            # the integration's own flow; answer it through /config_flows
            try:
                step = await registry_mod.start_reconfigure_flow(hass, entry_id)
            except ValueError as e:
                return self.json({"error": str(e)}, status_code=400)
            except Exception as e:
                return self.json({"error": f"reconfigure failed: {e}"}, status_code=500)
            if step is None:
                return self.json({"error": "not found"}, status_code=404)
            return self.json(step)
        try:
            if action == "disable":
                ok = await registry_mod.disable_config_entry(
                    hass, entry_id, disable=True
                )
            elif action == "enable":
                ok = await registry_mod.disable_config_entry(
                    hass, entry_id, disable=False
                )
            elif action == "reload":
                ok = await registry_mod.reload_config_entry(hass, entry_id)
            else:
                return self.json(
                    {"error": f"unknown action: {action}"}, status_code=400
                )
        except Exception as e:
            return self.json({"error": f"{action} failed: {e}"}, status_code=500)
        if not ok:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "entry_id": entry_id, "action": action})


async def _run_flow(view, coro):
    """Await a flow step and map flow errors to HTTP status codes."""
    try:
        return view.json(await coro)
    except (data_entry_flow.UnknownHandler, data_entry_flow.UnknownFlow) as e:
        return view.json(
            {"error": f"not found: {e or type(e).__name__}"}, status_code=404
        )
    except data_entry_flow.InvalidData as e:
        return view.json(
            {"error": "invalid user_input", "errors": e.schema_errors},
            status_code=400,
        )
    except data_entry_flow.UnknownStep as e:
        return view.json({"error": f"invalid user_input: {e}"}, status_code=400)
    except Exception as e:
        return view.json({"error": f"flow failed: {e}"}, status_code=500)


class ConfigFlowListView(_AuthedView):
    url = "/api/automation_api/config_flows"
    name = "api:automation_api:config_flows:list"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        return self.json({"items": await registry_mod.list_config_flows(hass)})

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        body, err = await self._json_body(request)
        if err:
            return err
        domain = body.get("domain") if isinstance(body, dict) else None
        if not domain:
            return self.json({"error": "missing domain"}, status_code=400)
        await log(hass, f"HTTP start config_flow {domain}")
        return await _run_flow(self, registry_mod.start_config_flow(hass, domain))


class ConfigFlowItemView(_AuthedView):
    url = "/api/automation_api/config_flows/{flow_id}"
    name = "api:automation_api:config_flows:item"

    async def post(self, request, flow_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            body = await request.json()
        except Exception:  # no body: re-show the current step
            body = None
        user_input = body.get("user_input") if isinstance(body, dict) else None
        await log(hass, f"HTTP continue config_flow {flow_id}")
        return await _run_flow(
            self, registry_mod.continue_config_flow(hass, flow_id, user_input)
        )

    async def delete(self, request, flow_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        await log(hass, f"HTTP abort config_flow {flow_id}")
        try:
            await registry_mod.abort_config_flow(hass, flow_id)
        except data_entry_flow.UnknownFlow:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "flow_id": flow_id})


class HacsRepositoriesView(_AuthedView):
    url = "/api/automation_api/hacs/repositories"
    name = "api:automation_api:hacs:repositories"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            limit = int(request.query.get("limit", 25))
        except ValueError:
            return self.json({"error": "limit must be an integer"}, status_code=400)
        try:
            items = await hacs_mod.search(
                hass,
                _bearer(request),
                query=request.query.get("query"),
                category=request.query.get("category"),
                installed=_bool_query(request, "installed"),
                sort=request.query.get("sort"),
                limit=limit,
            )
        except hacs_mod.HacsError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"items": items})


class MatterCommissionView(_AuthedView):
    url = "/api/automation_api/matter/commission"
    name = "api:automation_api:matter:commission"

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        body, err = await self._json_body(request)
        if err:
            return err
        code = body.get("code") if isinstance(body, dict) else None
        if not isinstance(code, str) or not code.strip():
            return self.json({"error": "missing code"}, status_code=400)
        await log(hass, "HTTP matter commission")
        try:
            result = await registry_mod.commission_matter(
                hass,
                _bearer(request),
                code,
                network_only=body.get("network_only", True) is not False,
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        except Exception as e:
            return self.json({"error": f"commission failed: {e}"}, status_code=500)
        return self.json(result)


class RepairsView(_AuthedView):
    """Read-only list of open repair issues (the Repairs panel)."""

    url = "/api/automation_api/repairs"
    name = "api:automation_api:repairs"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        reg = issue_registry.async_get(hass)
        issues = [e for e in reg.issues.values() if e.active]
        lang = hass.config.language or "en"
        try:
            strings = await translation.async_get_translations(
                hass, lang, "issues", integrations={e.domain for e in issues}
            )
        except Exception:
            strings = {}

        def _text(e, part):
            raw = strings.get(
                f"component.{e.domain}.issues.{e.translation_key}.{part}"
            )
            if raw is None:
                return None
            try:
                return raw.format(**(e.translation_placeholders or {}))
            except Exception:
                return raw

        items = [
            {
                "domain": e.domain,
                "issue_id": e.issue_id,
                "title": _text(e, "title"),
                "description": _text(e, "description"),
                "severity": getattr(e.severity, "value", e.severity),
                "breaks_in_ha_version": e.breaks_in_ha_version,
                "is_fixable": e.is_fixable,
                "learn_more_url": e.learn_more_url,
                "translation_key": e.translation_key,
                "translation_placeholders": e.translation_placeholders,
                "created": e.created.isoformat() if e.created else None,
                "data": e.data,
            }
            for e in issues
        ]
        return self.json({"items": items})


class NotificationsView(_AuthedView):
    """Read-only list of active persistent notifications (the bell menu)."""

    url = "/api/automation_api/notifications"
    name = "api:automation_api:notifications"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            async with _ha_connect(hass, _bearer(request), ValueError) as send:
                found = await send("persistent_notification/get")
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        items = [
            {
                "notification_id": n.get("notification_id"),
                "title": n.get("title"),
                "message": n.get("message"),
                "created_at": n.get("created_at"),
            }
            for n in found
        ]
        return self.json({"items": items})


class StatisticsMetadataView(_AuthedView):
    """Read the metadata of statistics, or update the stored unit of one (the
    Repairs "Repareren" button for a changed unit): the recorder rewrites
    unit_of_measurement WITHOUT deleting history. Both go through the
    recorder's own websocket commands, as the caller."""

    url = "/api/automation_api/statistics/metadata"
    name = "api:automation_api:statistics:metadata"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            items = await stats_mod.get_metadata(
                hass, _bearer(request), _list_query(request, "statistic_ids") or None
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"items": items})

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        body, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(body, dict) or "statistic_id" not in body or "unit_of_measurement" not in body:
            return self.json(
                {"error": "statistic_id and unit_of_measurement are required"},
                status_code=400,
            )

        statistic_id = body["statistic_id"]
        unit = body["unit_of_measurement"]
        unit_class = body.get("unit_class")
        await log(hass, f"HTTP update statistics metadata {statistic_id} -> {unit} ({unit_class})")
        try:
            await stats_mod.update_unit(
                hass, _bearer(request), statistic_id, unit, unit_class
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json(
            {"status": "ok", "statistic_id": statistic_id, "unit_of_measurement": unit}
        )


class EnergyPrefsView(_AuthedView):
    """The energy dashboard settings (Settings > Dashboards > Energy), through
    the energy/get_prefs, energy/validate and energy/save_prefs websocket
    commands, as the caller."""

    url = "/api/automation_api/energy"
    name = "api:automation_api:energy"

    async def get(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        try:
            return self.json(await energy_mod.read(hass, _bearer(request)))
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        body, err = await self._json_body(request)
        if err:
            return err
        if not isinstance(body, dict):
            return self.json({"error": "body must be an object"}, status_code=400)
        unknown = set(body) - set(energy_mod.KEYS) - {"dry_run", "config_hash"}
        update = {k: body[k] for k in energy_mod.KEYS if body.get(k) is not None}
        if unknown or not update:
            return self.json(
                {"error": f"pass one or more of {list(energy_mod.KEYS)}"},
                status_code=400,
            )
        dry_run = bool(body.get("dry_run"))
        if not dry_run:
            await log(hass, f"HTTP energy prefs update {sorted(update)}")
        try:
            result = await energy_mod.save(
                hass, _bearer(request), update, body.get("config_hash"), dry_run
            )
        except energy_mod.StalePrefs as e:
            return self.json(
                {"error": str(e), "config_hash": e.current_hash}, status_code=409
            )
        except ValueError as e:
            return self.json({"error": f"invalid: {e}"}, status_code=400)
        return self.json(result)


class LabelsView(_AuthedView):
    url = "/api/automation_api/labels"
    name = "api:automation_api:labels"

    async def get(self, request):
        _require_admin(request)
        return self.json({"items": labels_mod.list_labels(request.app["hass"])})

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        await log(hass, "HTTP create label")
        try:
            return self.json({"status": "ok", "label": labels_mod.create_label(hass, data)})
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)


class LabelItemView(_AuthedView):
    url = "/api/automation_api/labels/{label_id}"
    name = "api:automation_api:label"

    async def put(self, request, label_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        await log(hass, f"HTTP update label {label_id}")
        try:
            label = labels_mod.update_label(hass, label_id, data)
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if label is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "label": label})

    async def delete(self, request, label_id):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        await log(hass, f"HTTP delete label {label_id}")
        if not labels_mod.delete_label(hass, label_id):
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"status": "ok", "label_id": label_id})


class _ListEntityView(_AuthedView):
    """Base of the to-do and calendar views: run the change and turn what
    the list or calendar refuses into a 400, a missing one into a 404."""

    async def _change(self, request, what: str, change, body: bool = True):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data = None
        if body:
            data, err = await self._json_body(request)
            if err:
                return err
        await log(hass, f"HTTP {what}")
        try:
            await change(hass, data)
        except LookupError:
            return self.json({"error": "not found"}, status_code=404)
        except ValueError as e:
            if str(e).endswith("(not_found)"):
                return self.json({"error": "not found"}, status_code=404)
            return self.json({"error": str(e)}, status_code=400)
        return self.json({"status": "ok"})


class TodoItemsView(_ListEntityView):
    url = "/api/automation_api/todo/{entity_id}/items"
    name = "api:automation_api:todo:items"

    async def get(self, request, entity_id):
        _require_admin(request)
        try:
            items = await todo_mod.list_items(
                request.app["hass"], _bearer(request), entity_id, request.query.get("status")
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if items is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"entity_id": entity_id, "items": items})

    async def post(self, request, entity_id):
        user_id = request["hass_user"].id
        return await self._change(
            request,
            f"add to-do item {entity_id}",
            lambda hass, data: todo_mod.add_item(hass, user_id, entity_id, data),
        )


class TodoItemView(_ListEntityView):
    url = "/api/automation_api/todo/{entity_id}/items/{item}"
    name = "api:automation_api:todo:item"

    async def put(self, request, entity_id, item):
        user_id = request["hass_user"].id
        return await self._change(
            request,
            f"update to-do item {entity_id}",
            lambda hass, data: todo_mod.update_item(hass, user_id, entity_id, item, data),
        )

    async def delete(self, request, entity_id, item):
        user_id = request["hass_user"].id
        return await self._change(
            request,
            f"remove to-do item {entity_id}",
            lambda hass, data: todo_mod.remove_item(hass, user_id, entity_id, item),
            body=False,
        )


def _occurrence(request) -> dict:
    return {
        key: request.query.get(key) for key in ("recurrence_id", "recurrence_range")
    }


class CalendarEventsView(_ListEntityView):
    url = "/api/automation_api/calendars/{entity_id}/events"
    name = "api:automation_api:calendar:events"

    async def get(self, request, entity_id):
        _require_admin(request)
        try:
            found = await calendars_mod.list_events(
                request.app["hass"],
                _bearer(request),
                entity_id,
                start=request.query.get("start"),
                end=request.query.get("end"),
                days=request.query.get("days"),
            )
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        if found is None:
            return self.json({"error": "not found"}, status_code=404)
        return self.json({"entity_id": entity_id, **found})

    async def post(self, request, entity_id):
        token = _bearer(request)
        return await self._change(
            request,
            f"create calendar event {entity_id}",
            lambda hass, data: calendars_mod.create_event(hass, token, entity_id, data),
        )


class CalendarEventItemView(_ListEntityView):
    url = "/api/automation_api/calendars/{entity_id}/events/{uid}"
    name = "api:automation_api:calendar:event"

    async def put(self, request, entity_id, uid):
        token = _bearer(request)
        return await self._change(
            request,
            f"update calendar event {entity_id}",
            lambda hass, data: calendars_mod.update_event(
                hass, token, entity_id, uid, data, **_occurrence(request)
            ),
        )

    async def delete(self, request, entity_id, uid):
        token = _bearer(request)
        return await self._change(
            request,
            f"delete calendar event {entity_id}",
            lambda hass, data: calendars_mod.delete_event(
                hass, token, entity_id, uid, **_occurrence(request)
            ),
            body=False,
        )


class BackupsView(_AuthedView):
    url = "/api/automation_api/backups"
    name = "api:automation_api:backups"

    async def get(self, request):
        _require_admin(request)
        try:
            found = await backups_mod.list_backups(request.app["hass"], _bearer(request))
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)
        return self.json(found)

    async def post(self, request):
        hass: HomeAssistant = request.app["hass"]
        _require_admin(request)
        data, err = await self._json_body(request)
        if err:
            return err
        await log(hass, "HTTP create backup")
        try:
            return self.json(await backups_mod.create_backup(hass, _bearer(request), data))
        except ValueError as e:
            return self.json({"error": str(e)}, status_code=400)


def async_register_http(hass: HomeAssistant):
    hass.http.register_view(AutomationApiView)
    hass.http.register_view(AutomationApiTriggerView)
    hass.http.register_view(AutomationApiAreasView)
    hass.http.register_view(AutomationApiEntitiesView)
    hass.http.register_view(AutomationApiYamlView)
    hass.http.register_view(AutomationApiLogView)
    hass.http.register_view(ScriptItemView)
    hass.http.register_view(SceneItemView)
    hass.http.register_view(HelpersListView)
    hass.http.register_view(HelperItemView)
    hass.http.register_view(TemplateListView)
    hass.http.register_view(TemplateItemView)
    hass.http.register_view(HistoryStatsListView)
    hass.http.register_view(HistoryStatsItemView)
    hass.http.register_view(ReloadView)
    hass.http.register_view(RestartView)
    hass.http.register_view(LovelaceDashboardsView)
    hass.http.register_view(LovelaceDashboardItemView)
    hass.http.register_view(LovelaceConfigView)
    hass.http.register_view(LovelaceResourcesView)
    hass.http.register_view(LovelaceResourceItemView)
    hass.http.register_view(LovelaceViewView)
    hass.http.register_view(LovelaceViewItemView)
    hass.http.register_view(LovelaceCardView)
    hass.http.register_view(LovelaceCardItemView)
    hass.http.register_view(EntityRegistryListView)
    hass.http.register_view(EntityRegistryItemView)
    hass.http.register_view(DeviceRegistryListView)
    hass.http.register_view(DeviceRegistryItemView)
    hass.http.register_view(ConfigEntryListView)
    hass.http.register_view(ConfigEntryItemView)
    hass.http.register_view(ConfigEntryActionView)
    hass.http.register_view(ConfigFlowListView)
    hass.http.register_view(ConfigFlowItemView)
    hass.http.register_view(HacsRepositoriesView)
    hass.http.register_view(MatterCommissionView)
    hass.http.register_view(RepairsView)
    hass.http.register_view(NotificationsView)
    hass.http.register_view(StatisticsMetadataView)
    hass.http.register_view(EnergyPrefsView)
    hass.http.register_view(HistoryView)
    hass.http.register_view(StatisticsListView)
    hass.http.register_view(StatisticsDataView)
    hass.http.register_view(StatisticsAdjustView)
    hass.http.register_view(StatisticsImportView)
    hass.http.register_view(TraceListView)
    hass.http.register_view(TraceItemView)
    hass.http.register_view(LogbookView)
    hass.http.register_view(SystemLogView)
    hass.http.register_view(LabelsView)
    hass.http.register_view(LabelItemView)
    hass.http.register_view(TodoItemsView)
    hass.http.register_view(TodoItemView)
    hass.http.register_view(CalendarEventsView)
    hass.http.register_view(CalendarEventItemView)
    hass.http.register_view(BackupsView)
