"""
title: Better Banners
author: Classic298
author_url: https://github.com/Classic298
funding_url: https://github.com/Classic298
version: 1.0.8
required_open_webui_version: 0.11.3
description: Shows the banners from Open WebUI's admin Banners settings in every chat, at the top of the page or right above the message input. Users can collapse the banners into a small pill and dismiss the dismissible ones, and both choices are remembered. Banner edits reach open tabs live, in each user's language. Inspired by Broadcast Toasts by G30.
"""

import asyncio
import hashlib
import json
import logging
import re
import uuid
from pathlib import Path
from typing import Any, Literal, Optional

from open_webui.utils.json_codec import JSONCodec
from pydantic import BaseModel, Field

# ===========================================================================
# Live reload broadcast
# ---------------------------------------------------------------------------
# Each load publishes over Redis; a peer whose cached code differs from the
# database re-executes it. register(app) is yours and must be idempotent; gate
# each producer on reload_active(app).
# ===========================================================================
RELOAD_STATE_ATTR = "_owui_live_reload"  # {key: {active, exec_id, listener, impl}}
# Bump when the listener changes: a newer copy replaces a running listener.
RELOAD_IMPL_VERSION = 3
RELOAD_EXEC_ID = uuid.uuid4().hex  # new on every exec of this source
# Open WebUI runs each function as module "function_<id>_<hex>" (older: "function_<id>").
RELOAD_FUNCTION_ID = re.sub(r"_[0-9a-f]{32}$", "", __name__.removeprefix("function_"))

reload_log = logging.getLogger("owui-live-reload")
# asyncio only keeps weak references to tasks.
reload_tasks: set = set()


def reload_state(app: Any) -> dict:
    registry = getattr(app.state, RELOAD_STATE_ATTR, None)
    if not isinstance(registry, dict):
        registry = {}
        app.state.__setattr__(RELOAD_STATE_ATTR, registry)
    return registry.setdefault(ASSET_KEY, {})


def reload_active(app: Any) -> bool:
    return bool(reload_state(app).get("active"))


def reload_channel(key: Optional[str] = None) -> str:
    from open_webui.env import REDIS_KEY_PREFIX

    return f"{REDIS_KEY_PREFIX}:live-reload:{key or ASSET_KEY}"


def reload_mark_loaded(app: Any) -> None:
    register(app)
    state = reload_state(app)
    state["active"] = True
    state["exec_id"] = RELOAD_EXEC_ID


async def reload_publish(app: Any, active: bool, key: Optional[str] = None) -> None:
    redis = getattr(app.state, "redis", None)
    if redis is None:
        return
    try:
        await redis.publish(
            reload_channel(key),
            JSONCodec.dumps({"active": active, "exec_id": RELOAD_EXEC_ID}),
        )
    except Exception as e:
        reload_log.warning("[%s] publish failed: %s", ASSET_KEY, type(e).__name__)


async def reload_ensure_listener(app: Any) -> None:
    state = reload_state(app)
    listener = state.get("listener")
    if listener is not None:
        # True: an older copy is still subscribing; it gets replaced on a later event.
        if listener is True or state.get("impl", 0) >= RELOAD_IMPL_VERSION:
            return
        listener.cancel()
    redis = getattr(app.state, "redis", None)
    if redis is None:
        return

    from types import SimpleNamespace

    from open_webui.models.functions import Functions
    from open_webui.utils.plugin import (
        get_function_module_from_cache,
        get_functions_cache,
    )

    async def listen():
        delay = 1
        while True:
            pubsub = redis.pubsub()
            connected_at = None
            try:
                await pubsub.subscribe(reload_channel())
                connected_at = asyncio.get_running_loop().time()
                async for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue
                    payload = JSONCodec.loads(message["data"])
                    if not payload["active"]:
                        state["active"] = False
                        state["disabled"] = True
                        continue
                    exec_id = payload.get("exec_id")
                    if state.get("active") and exec_id and exec_id == state.get("exec_id"):
                        continue
                    state["disabled"] = False
                    was_active = state.get("active")
                    # Enable broadcasts arrive before is_active commits; bootstrap trusts this flag.
                    state["active"] = True
                    context = SimpleNamespace(app=app)
                    if not was_active:
                        # Force a fresh exec so its bootstrap registers again.
                        get_functions_cache(context).pop(RELOAD_FUNCTION_ID, None)
                    try:
                        function_module, _, _ = await get_function_module_from_cache(
                            context, RELOAD_FUNCTION_ID
                        )
                        # Peers never see a valves save; re-read them like Open WebUI's dispatch does.
                        if hasattr(function_module, "Valves"):
                            valves = await Functions.get_function_valves_by_id(
                                RELOAD_FUNCTION_ID
                            )
                            try:
                                function_module.valves = function_module.Valves(
                                    **(valves or {})
                                )
                            except Exception as e:
                                reload_log.warning(
                                    "[%s] invalid stored valves, using defaults: %s",
                                    ASSET_KEY,
                                    type(e).__name__,
                                )
                                function_module.valves = function_module.Valves()
                    except Exception as e:
                        reload_log.warning(
                            "[%s] reload from db failed: %s",
                            ASSET_KEY,
                            type(e).__name__,
                        )
            except Exception as e:
                # Only a link that held for a minute starts a new outage; flaps don't.
                now = asyncio.get_running_loop().time()
                if connected_at is not None and now - connected_at > 60:
                    delay = 1
                if delay == 1:
                    reload_log.warning(
                        "[%s] listener failed: %s, retrying until Redis is back",
                        ASSET_KEY,
                        type(e).__name__,
                    )
            finally:
                try:
                    await pubsub.aclose()
                except Exception:
                    pass
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    state["listener"] = asyncio.create_task(listen())
    state["impl"] = RELOAD_IMPL_VERSION


def reload_bootstrap() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def bootstrap():
        try:
            from open_webui.main import app
            from open_webui.models.functions import Functions

            own = await Functions.get_function_by_id(RELOAD_FUNCTION_ID)
            # Loading a disabled function (e.g. for its valves) must not switch it on.
            if own is None or not (own.is_active or reload_active(app)):
                return
            reload_mark_loaded(app)
            await reload_ensure_listener(app)
            await reload_publish(app, True)
        except Exception as e:
            reload_log.warning("[%s] bootstrap failed: %s", ASSET_KEY, type(e).__name__)

    task = loop.create_task(bootstrap())
    reload_tasks.add(task)
    task.add_done_callback(reload_tasks.discard)


async def reload_on_event(
    app: Any, event: Optional[dict], event_name: Optional[str]
) -> None:
    await reload_ensure_listener(app)
    state = reload_state(app)

    subject_id = ((event or {}).get("subject") or {}).get("id")
    asset_withdraw_deleted(app, event, event_name)
    if event_name == "function.deleted" and subject_id:
        # Its own listeners on other containers switch its fragment off.
        await reload_publish(app, False, f"function_{subject_id}")

    is_own = subject_id == RELOAD_FUNCTION_ID
    # function.disable_started/enable_started: old names up to Open WebUI 0.13.5, remove them in a future version.
    if is_own and event_name in ("function.disabling", "function.disable_started"):
        state["active"] = False
        state["disabled"] = True
        await reload_publish(app, False)
        return
    if is_own and event_name in ("function.enabling", "function.enable_started"):
        state["disabled"] = False
    elif state.get("disabled"):
        # Events read the function list before is_active commits and still arrive.
        return
    if is_own and event_name in ("function.valves_updated", "function.updated"):
        await reload_publish(app, True)

    current = state.get("active") and state.get("exec_id") == RELOAD_EXEC_ID
    if current and event_name != "system.startup.completed":
        return
    reload_mark_loaded(app)
    await reload_publish(app, True)


# =========================== end live reload block =========================


# ===========================================================================
# Shared static-asset registry
# --- KEEP BYTE-IDENTICAL IN EVERY PLUGIN THAT USES IT ----------------------
# ---------------------------------------------------------------------------
# Each plugin publishes a fragment into one app.state registry and the route
# composes them per request, so load order is irrelevant. Per-process: each
# container serves what it has loaded.
#
# Contract:
#   * ASSET_REGISTRY_ATTR, ASSET_ROUTE_ATTR, the entry shape and the paths are
#     the interop surface. The route owner's copy serves everyone.
#   * Fragments are keyed by the plugin's module name (ASSET_KEY), which Open
#     WebUI keeps unique per install.
#   * Lower `order` composes first (default 0).
#   * Producers run on the event loop for every request, 304s included: return
#     a prebuilt string, no I/O, no locks.
#   * Return "" to withdraw. A deleted plugin never sees its own deletion; any
#     other plugin calling asset_withdraw_deleted() drops its fragments.
#   * Inline fragments only: <script src> / @import lands after hydration.
# ===========================================================================
LOADER_PATH = "/static/loader.js"
CUSTOM_CSS_PATH = "/static/custom.css"
SHARED_ASSET_TYPES = {
    LOADER_PATH: "application/javascript; charset=utf-8",
    CUSTOM_CSS_PATH: "text/css; charset=utf-8",
}
ASSET_REGISTRY_ATTR = "_owui_static_fragments"  # {path: {key: entry}}
ASSET_ROUTE_ATTR = "_owui_shared_asset"  # set to the path the route serves
ASSET_IMPL_ATTR = "_owui_shared_asset_impl"  # implementation version of the route
# Bump on any behaviour change: the newest copy takes over the route.
ASSET_IMPL_VERSION = 5
# "function_<id>" or "tool_<id>"; newer Open WebUI adds a random "_<hex>".
ASSET_KEY = re.sub(r"^((?:function|tool)_.+?)_[0-9a-f]{32}$", r"\1", __name__)

# Warn once per (path, key, exception type): compose runs on every page load.
_ASSET_WARNED: set = set()


def asset_fragments(app: Any, path: str) -> dict:
    registry = getattr(app.state, ASSET_REGISTRY_ATTR, None)
    if not isinstance(registry, dict):
        registry = {}
        app.state.__setattr__(ASSET_REGISTRY_ATTR, registry)
    bucket = registry.get(path)
    if not isinstance(bucket, dict):
        bucket = {}
        registry[path] = bucket
    return bucket


def asset_sort_key(item):
    """(order, key); a non-int order falls back to 0 so it cannot break sorted()."""
    key, entry = item
    try:
        order = int(entry.get("order", 0))
    except (TypeError, ValueError):
        order = 0
    return (order, key)


def asset_withdraw_deleted(app: Any, event: Any, event_name: Any) -> None:
    """Drop a deleted plugin's fragments; call it from your event handler."""
    if event_name not in ("function.deleted", "tool.deleted"):
        return
    kind = event_name.split(".")[0]
    subject_id = ((event or {}).get("subject") or {}).get("id")
    for bucket in getattr(app.state, ASSET_REGISTRY_ATTR, {}).values():
        bucket.pop(f"{kind}_{subject_id}", None)


def asset_strip_block(content: str, start_marker: str, end_marker: str) -> str:
    """Remove every marker-wrapped block, leaving other content untouched."""
    while start_marker in content:
        start = content.find(start_marker)
        end = content.find(end_marker, start)
        if end == -1:
            # No end marker: the block was appended last, so drop to EOF.
            content = content[:start]
            break
        end += len(end_marker)
        if content[end : end + 1] == "\n":
            end += 1
        content = content[:start] + content[end:]
    return content


def asset_compose(app: Any, path: str) -> str:
    """Disk file plus every registered fragment, in (order, key) order."""
    import logging

    try:
        from open_webui.env import STATIC_DIR

        target = Path(STATIC_DIR) / path.rsplit("/", 1)[-1]
        body = (
            ""
            if (target.is_symlink() or not target.is_file())
            else target.read_text(encoding="utf-8")
        )
    except Exception:
        body = ""

    ordered = sorted(asset_fragments(app, path).items(), key=asset_sort_key)
    # A bare newline lets one fragment run into the next: "a\n(b)" is a call.
    separator = "\n;\n" if path == LOADER_PATH else "\n\n"
    # Strip first: an older file-writing build may have left a block on disk.
    for _key, entry in ordered:
        body = asset_strip_block(body, entry["start"], entry["end"])
    body = body.rstrip()

    for key, entry in ordered:
        try:
            block = (entry["js"]() or "").strip()
        except Exception as exc:
            mark = (path, key, type(exc).__name__)
            if mark not in _ASSET_WARNED:
                if len(_ASSET_WARNED) > 256:
                    _ASSET_WARNED.clear()
                _ASSET_WARNED.add(mark)
                logging.getLogger("owui-shared-assets").warning(
                    "fragment %r failed for %s - it will be omitted",
                    key,
                    path,
                    exc_info=True,
                )
            continue
        if block:
            body = (body + separator if body else "") + block
    return body + "\n" if body else ""


def asset_register(
    app: Any, path: str, start: str, end: str, producer, order: int = 0
) -> None:
    """Publish a fragment and ensure the route exists. Idempotent."""
    from starlette.responses import Response
    from starlette.routing import Mount, Route

    asset_fragments(app, path)[ASSET_KEY] = {
        "start": start,
        "end": end,
        "js": producer,
        "order": order,
    }

    for existing in app.routes:
        if getattr(existing, ASSET_ROUTE_ATTR, None) != path:
            continue
        if getattr(existing, ASSET_IMPL_ATTR, 0) >= ASSET_IMPL_VERSION:
            return  # an equal or newer implementation already owns the route
        break  # ours is newer - fall through and replace it

    # Fragments live on app.state, so replacing the route loses nothing.
    app.routes[:] = [r for r in app.routes if getattr(r, "path", "") != path]
    media_type = SHARED_ASSET_TYPES.get(path, "text/plain; charset=utf-8")

    async def serve_asset(request):
        content = asset_compose(app, path)
        etag = (
            '"owui-'
            # Cache validator only; a bare md5() raises on FIPS hosts.
            + hashlib.md5(
                (path + "\x00" + content).encode("utf-8"), usedforsecurity=False
            ).hexdigest()
            + '"'
        )
        # no-cache, not no-store: no-store would disable the 304 below.
        headers = {
            "Cache-Control": "no-cache, must-revalidate, private",
            "ETag": etag,
        }
        # Gzipping proxies send the tag back weakened to W/"...".
        if request.headers.get("if-none-match", "").removeprefix("W/") == etag:
            return Response(status_code=304, headers=headers)
        # Starlette only adds charset for text/*.
        return Response(content, media_type=media_type, headers=headers)

    insert_at = len(app.routes)
    for position, existing in enumerate(app.routes):
        if isinstance(existing, Mount) and getattr(existing, "name", "") == "static":
            insert_at = position
            break
    shared = Route(path, serve_asset, methods=["GET"])
    setattr(shared, ASSET_ROUTE_ATTR, path)
    setattr(shared, ASSET_IMPL_ATTR, ASSET_IMPL_VERSION)
    app.routes.insert(insert_at, shared)


# =========================== end shared asset block ========================


SOCKET_EVENT = "owui:better-banners"
BANNERS_UPDATED_EVENT = "config.banners.updated"
LOADER_BLOCK_START = "// owui-better-banners:start"
LOADER_BLOCK_END = "// owui-better-banners:end"

BANNER_CSS = r"""
#owui-better-banners{--obb-enter-y:-10px;--obb-collapse-y:-14px;--obb-surface:color-mix(in oklab,var(--color-base-0,#fff) 80%,transparent);--obb-text:var(--color-base-700,#1f2937);--obb-muted:var(--color-base-500,#6b7280);--obb-hover:rgba(0,0,0,.06);display:flex;flex-direction:column;gap:6px;box-sizing:border-box;overflow-y:auto;overscroll-behavior:contain;scrollbar-width:thin}
html.dark #owui-better-banners{--obb-surface:color-mix(in oklab,color-mix(in oklab,var(--color-base-850,#171717) 55%,var(--color-base-900,#171717)) 90%,transparent);--obb-text:var(--color-base-100,#f3f4f6);--obb-muted:var(--color-base-400,#9ca3af);--obb-hover:rgba(255,255,255,.08)}
#owui-better-banners[data-position="top"]{flex:none;width:100%;max-width:58rem;max-height:40vh;margin:calc(3rem - 4px) auto 0;padding:4px 8px}
#owui-better-banners[data-position="bottom"]{--obb-enter-y:10px;--obb-collapse-y:14px;width:100%;max-height:40vh;margin:-4px 0 4px;padding:4px 0}
.obb-banner,.obb-pill{pointer-events:auto;background:linear-gradient(color-mix(in srgb,var(--obb-accent) 10%,transparent),color-mix(in srgb,var(--obb-accent) 10%,transparent)),var(--obb-surface);-webkit-backdrop-filter:blur(18px) saturate(1.4);backdrop-filter:blur(18px) saturate(1.4);box-shadow:0 6px 20px -12px rgba(0,0,0,.25);color:var(--obb-text);font-size:.8125rem}
.obb-banner{box-sizing:border-box;flex:none;position:relative;display:flex;align-items:flex-start;gap:10px;padding:8px 6px 8px 12px;border-radius:16px;border:1px solid color-mix(in srgb,var(--obb-accent) 24%,transparent);line-height:1.5;text-align:left}
.obb-banner:not(:has(.obb-actions)){padding-right:12px}
.obb-info{--obb-accent:#3b82f6}.obb-success{--obb-accent:#22c55e}.obb-warning{--obb-accent:#f59e0b}.obb-error{--obb-accent:#ef4444}
.obb-icon{flex:none;width:16px;height:16px;margin-top:2px;color:var(--obb-accent)}
.obb-body{flex:1;min-width:0;cursor:default}
.obb-title{font-weight:600}
.obb-content{max-height:var(--obb-max-height,160px);overflow-y:auto;overflow-wrap:anywhere;scrollbar-width:thin}
.obb-content ul,.obb-content ol{margin:2px 0;padding-left:20px}
.obb-content ul{list-style:disc}.obb-content ol{list-style:decimal}
.obb-content a{color:inherit;text-decoration:underline;text-underline-offset:2px}
.obb-content code{font-size:.75rem;padding:1px 5px;border-radius:6px;background:var(--obb-hover)}
.obb-actions{flex:none;display:flex;gap:2px;margin:-2px 0}
.obb-button{display:flex;align-items:center;justify-content:center;width:24px;height:24px;padding:0;border:0;border-radius:8px;background:transparent;color:var(--obb-muted);cursor:pointer}
.obb-button:hover{background:var(--obb-hover);color:var(--obb-text)}
.obb-button:focus-visible{outline:2px solid var(--obb-accent);outline-offset:1px}
.obb-button svg{width:14px;height:14px}
.obb-pill{position:sticky;z-index:1;flex:none;align-self:center;display:inline-flex;align-items:center;gap:8px;height:30px;padding:0 10px 0 12px;border-radius:999px;border:1px solid color-mix(in srgb,var(--obb-accent) 30%,transparent);font:inherit;line-height:1;cursor:pointer}
.obb-pill:hover{border-color:color-mix(in srgb,var(--obb-accent) 60%,transparent)}
.obb-pill:focus-visible{outline:2px solid var(--obb-accent);outline-offset:2px}
.obb-dot{width:8px;height:8px;border-radius:50%;background:var(--obb-accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--obb-accent) 25%,transparent)}
.obb-count{min-width:18px;padding:2px 6px;border-radius:999px;background:color-mix(in srgb,var(--obb-accent) 18%,transparent);font-size:.75rem;font-weight:600;font-variant-numeric:tabular-nums;text-align:center}
.obb-pill svg{width:14px;height:14px;color:var(--obb-muted)}
.obb-chevron{display:flex;transition:transform .2s cubic-bezier(.22,1,.36,1)}
#owui-better-banners[data-position="top"] .obb-pill[aria-expanded="true"] .obb-chevron,#owui-better-banners[data-position="bottom"] .obb-pill[aria-expanded="false"] .obb-chevron{transform:rotate(180deg)}
#owui-better-banners[data-position="top"] .obb-pill{top:0}
#owui-better-banners[data-position="bottom"] .obb-pill{bottom:0}
.obb-pill.obb-absorb{animation:obb-absorb .18s ease-out}
.obb-pill.obb-release{animation:obb-release .16s ease-out}
.obb-banner.obb-enter{animation:obb-in .22s cubic-bezier(.22,1,.36,1) backwards;animation-delay:var(--obb-delay,0ms)}
.obb-pill.obb-enter{animation:obb-pop .24s cubic-bezier(.34,1.56,.64,1)}
.obb-banner.obb-leave{animation:obb-out .16s ease-out forwards}
.obb-collapsing{overflow:hidden;will-change:height,opacity,transform;transition:height .2s cubic-bezier(.22,1,.36,1),padding .2s cubic-bezier(.22,1,.36,1),margin .2s cubic-bezier(.22,1,.36,1),border-width .2s cubic-bezier(.22,1,.36,1),opacity .15s ease-out,transform .2s cubic-bezier(.22,1,.36,1);transition-delay:var(--obb-delay,0ms)}
.obb-collapsed{height:0!important;padding-top:0;padding-bottom:0;border-width:0;opacity:0;transform:translateY(var(--obb-collapse-y)) scale(.92)}
#owui-better-banners[data-position="top"] .obb-collapsed{margin-top:-6px}
#owui-better-banners[data-position="bottom"] .obb-collapsed{margin-bottom:-6px}
@keyframes obb-in{from{opacity:0;transform:translateY(var(--obb-enter-y)) scale(.94)}to{opacity:1;transform:none}}
@keyframes obb-out{to{opacity:0;transform:scale(.92)}}
@keyframes obb-pop{from{opacity:0;transform:scale(.8)}to{opacity:1;transform:none}}
@keyframes obb-absorb{0%{transform:scale(1)}40%{transform:scale(.95)}75%{transform:scale(1.03)}100%{transform:scale(1)}}
@keyframes obb-release{0%{transform:scale(1)}40%{transform:scale(.94)}100%{transform:scale(1)}}
@media (prefers-reduced-motion:reduce){.obb-banner.obb-enter,.obb-pill.obb-enter,.obb-banner.obb-leave,.obb-pill.obb-absorb,.obb-pill.obb-release{animation-duration:.01ms;animation-delay:0s}.obb-collapsing,.obb-chevron{transition-duration:.01ms;transition-delay:0s}}
"""

LOADER_SCRIPT = r"""
(function () {
  'use strict';
  if (window.__owuiBetterBanners) return;
  window.__owuiBetterBanners = true;

  var CFG = __CONFIG__;
  var CSS = __CSS__;
  var COLLAPSED_KEY = 'owui-better-banners:collapsed';
  // Open WebUI's own key, so dismissals carry over in both directions.
  var DISMISSED_KEY = 'dismissedBannerIds';
  var FRAME = '42["' + CFG.event + '"';
  var SYNC_SPREAD_MS = 2000;
  var COLLAPSE_MS = 200;
  var LEAVE_MS = 200;
  var STAGGER_MS = 25;
  var LEVEL_ORDER = ['success', 'info', 'warning', 'error'];
  var ICONS = {
    info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5"/><path d="M12 8h.01"/>',
    success: '<circle cx="12" cy="12" r="9"/><path d="m8.5 12.5 2.5 2.5 4.5-5"/>',
    warning: '<path d="M10.3 4.2 2.6 17.6a2 2 0 0 0 1.7 3h15.4a2 2 0 0 0 1.7-3L13.7 4.2a2 2 0 0 0-3.4 0Z"/><path d="M12 10v4"/><path d="M12 17h.01"/>',
    error: '<circle cx="12" cy="12" r="9"/><path d="m9.5 9.5 5 5"/><path d="m14.5 9.5-5 5"/>'
  };
  var CHEVRON = '<path d="m6 9 6 6 6-6"/>';
  var CLOSE = '<path d="M6 6l12 12"/><path d="M18 6 6 18"/>';
  var MEGAPHONE = '<path d="m3 11 18-5v12L3 14v-3z"/><path d="M11.6 16.8a3 3 0 1 1-5.8-1.6"/>';

  var banners = [];
  var root = null;
  var placeQueued = false;
  var lastRenderKey = '';
  var collapseTimer = null;
  var anchored = false;
  var wasInChat = false;
  var needsSync = true;
  var activeSync = null;
  var syncAgain = false;
  var syncTimer = null;
  var lastToken = null;

  function token() {
    try { return localStorage.getItem('token') || ''; } catch (e) { return ''; }
  }

  function readJson(key, fallback) {
    try {
      var value = JSON.parse(localStorage.getItem(key) || 'null');
      return value && typeof value === 'object' ? value : fallback;
    } catch (e) {
      return fallback;
    }
  }

  function writeJson(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (e) {}
  }

  function svg(paths) {
    return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + paths + '</svg>';
  }

  // Same lookup as Open WebUI's resolveLocalizedString: exact locale, then its base language.
  function localized(banner, field) {
    var lang = (document.documentElement.getAttribute('lang') || '').trim();
    var base = lang.split('-')[0];
    var candidates = base && base !== lang ? [lang, base] : lang ? [lang] : [];
    for (var i = 0; i < candidates.length; i++) {
      var entry = banner.i18n && banner.i18n[candidates[i]];
      var value = entry && entry[field];
      if (typeof value === 'string' && value.trim()) return value;
    }
    return typeof banner[field] === 'string' ? banner[field] : '';
  }

  function fingerprint(banner) {
    var text = JSON.stringify([banner.type, banner.title || '', banner.content, banner.i18n || null]);
    var hash = 5381;
    for (var i = 0; i < text.length; i++) hash = ((hash << 5) + hash + text.charCodeAt(i)) | 0;
    return (hash >>> 0).toString(36);
  }

  function isSafeUrl(url) {
    return /^(https?:\/\/|mailto:|\/(?!\/))/i.test(url);
  }

  function appendLink(target, href, label) {
    var link = document.createElement('a');
    link.href = href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.textContent = label;
    target.appendChild(link);
  }

  function appendInline(target, text) {
    var pattern = /\*\*([^*]+)\*\*|\*([^*\s][^*]*)\*|`([^`]+)`|\[([^\]]+)\]\(((?:[^()\s]|\([^()\s]*\))+)\)|https?:\/\/[^\s<>"']+/g;
    var last = 0;
    var match;
    while ((match = pattern.exec(text))) {
      var raw = match[0];
      var isBareUrl = /^https?:/.test(raw);
      if (isBareUrl) {
        raw = raw.replace(/[.,;:!?]+$/, '');
        while (raw.slice(-1) === ')' && raw.split('(').length < raw.split(')').length) raw = raw.slice(0, -1);
        pattern.lastIndex = match.index + raw.length;
      }
      if (match.index > last) target.appendChild(document.createTextNode(text.slice(last, match.index)));
      var bold = match[1];
      var italic = match[2];
      if (bold || italic) {
        var emphasis = document.createElement(bold ? 'strong' : 'em');
        appendInline(emphasis, bold || italic);
        target.appendChild(emphasis);
      } else if (match[3]) {
        var code = document.createElement('code');
        code.textContent = match[3];
        target.appendChild(code);
      } else if (match[4]) {
        if (isSafeUrl(match[5])) appendLink(target, match[5], match[4]);
        else target.appendChild(document.createTextNode(match[4]));
      } else {
        appendLink(target, raw, raw);
      }
      last = match.index + raw.length;
    }
    if (last < text.length) target.appendChild(document.createTextNode(text.slice(last)));
  }

  var HTML_TAGS = /^(A|ABBR|B|BLOCKQUOTE|BR|CODE|DEL|DETAILS|DIV|EM|H[1-6]|HR|I|IMG|LI|MARK|OL|P|PRE|S|SMALL|SPAN|STRONG|SUB|SUMMARY|SUP|TABLE|TBODY|TD|TH|THEAD|TR|U|UL)$/;
  var HTML_DROPPED = /^(SCRIPT|STYLE|IFRAME|OBJECT|EMBED|TEMPLATE|NOSCRIPT|SVG|MATH|FORM|INPUT|BUTTON|TEXTAREA|SELECT|LINK|META|BASE)$/;

  function isSafeImageUrl(url) {
    if (!url || /[\x00-\x1f\\]/.test(url)) return false;
    var trimmed = url.trim();
    if (/^(https?:\/\/|\/(?!\/))/i.test(trimmed)) return true;
    if (/^data:image\/(png|jpe?g|gif|webp|avif);base64,[a-z0-9+/=\s]+$/i.test(trimmed)) return true;
    var svg = /^data:image\/svg\+xml(?:;charset=[^;,]+)?(;base64)?,([\s\S]+)$/i.exec(trimmed);
    if (!svg) return false;
    try {
      var decoded = svg[1] ? atob(svg[2].replace(/\s+/g, '')) : decodeURIComponent(svg[2]);
      return !/<script\b|<foreignobject\b|javascript:|\bon[a-z]+\s*=/i.test(decoded);
    } catch (e) {
      return false;
    }
  }

  function isSafeStyle(style) {
    if (!style || /expression|javascript:|vbscript:|@import/i.test(style)) return false;
    var safe = true;
    var stripped = style.replace(
      /url\s*\(\s*(?:'((?:\\.|[^'\\])*)'|"((?:\\.|[^"\\])*)"|([^)\s'"]+))\s*\)/gi,
      function (_, single, doubleQuoted, bare) {
        if (!isSafeImageUrl(single || doubleQuoted || bare || '')) safe = false;
        return '';
      }
    );
    return safe && !/url\s*\(/i.test(stripped);
  }

  // Same idea as Open WebUI's DOMPurify pass: keep formatting and inline styles, drop anything that can run or load code.
  function appendSafeHtml(target, source) {
    Array.prototype.forEach.call(source.childNodes, function (node) {
      if (node.nodeType === 3) {
        target.appendChild(document.createTextNode(node.nodeValue));
        return;
      }
      if (node.nodeType !== 1 || HTML_DROPPED.test(node.tagName)) return;
      if (!HTML_TAGS.test(node.tagName)) {
        appendSafeHtml(target, node);
        return;
      }
      var clean = document.createElement(node.tagName.toLowerCase());
      var style = node.getAttribute('style');
      if (style && isSafeStyle(style)) clean.setAttribute('style', style);
      ['title', 'class', 'colspan', 'rowspan', 'alt', 'width', 'height'].forEach(function (name) {
        if (node.hasAttribute(name)) clean.setAttribute(name, node.getAttribute(name));
      });
      if (node.tagName === 'A') {
        var href = node.getAttribute('href') || '';
        if (isSafeUrl(href)) {
          clean.href = href;
          clean.target = '_blank';
          clean.rel = 'noopener noreferrer';
        }
      }
      if (node.tagName === 'IMG') {
        var src = node.getAttribute('src') || '';
        if (!isSafeImageUrl(src)) return;
        clean.src = src;
      }
      appendSafeHtml(clean, node);
      target.appendChild(clean);
    });
  }

  function renderContent(target, text) {
    // Like Open WebUI, banners written in HTML render as HTML, with line breaks kept.
    if (/<[a-z][^>]*>/i.test(text)) {
      var parsed = new DOMParser().parseFromString(String(text).replace(/\r?\n/g, '<br>'), 'text/html');
      appendSafeHtml(target, parsed.body);
    } else {
      renderMarkdown(target, text);
    }
  }

  function renderMarkdown(target, text) {
    var list = null;
    var needsBreak = false;
    String(text).replace(/\r\n/g, '\n').split('\n').forEach(function (line) {
      var item = /^\s*(?:[-*+]|(\d+)[.)])\s+(.*)$/.exec(line);
      if (item) {
        var listTag = item[1] ? 'OL' : 'UL';
        if (!list || list.tagName !== listTag) {
          list = document.createElement(listTag);
          target.appendChild(list);
        }
        var li = document.createElement('li');
        appendInline(li, item[2]);
        list.appendChild(li);
        needsBreak = false;
        return;
      }
      list = null;
      if (needsBreak) target.appendChild(document.createElement('br'));
      var heading = /^\s*#{1,6}\s+(.*)$/.exec(line);
      if (heading) {
        var strong = document.createElement('strong');
        appendInline(strong, heading[1]);
        target.appendChild(strong);
      } else {
        appendInline(target, line);
      }
      needsBreak = true;
    });
  }

  function dismissedIds() {
    var ids = readJson(DISMISSED_KEY, []);
    return Array.isArray(ids) ? ids : [];
  }

  function collapsedMap() {
    return readJson(COLLAPSED_KEY, {});
  }

  function visibleBanners() {
    var dismissed = dismissedIds();
    return banners.filter(function (banner) {
      return dismissed.indexOf(banner.id) === -1;
    });
  }

  function isAuthPage() {
    return location.pathname === '/auth' || location.pathname.lastIndexOf('/auth/', 0) === 0;
  }

  function anchor() {
    if (isAuthPage()) return null;
    var chatNav = document.querySelector('#new-chat-button ~ nav');
    if (!chatNav) return null;
    var pane = document.getElementById('chat-pane');
    var inChat = pane && (pane.querySelector('#chat-conversation') || location.pathname.lastIndexOf('/c/', 0) === 0);
    if (!inChat) return null;
    if (CFG.position === 'top') {
      // In the page flow, so the chat moves down instead of hiding under the banners.
      return { parent: pane, before: pane.firstChild === root ? root.nextSibling : pane.firstChild };
    }
    var input = document.getElementById('message-input-container');
    var form = input && input.closest('form');
    return form && form.parentNode ? { parent: form.parentNode, before: form } : null;
  }

  function ensureRoot() {
    if (root) return;
    root = document.createElement('div');
    root.id = 'owui-better-banners';
    root.setAttribute('role', 'region');
    root.setAttribute('aria-label', 'Announcements');
    root.dataset.position = CFG.position;
    root.style.setProperty('--obb-max-height', CFG.maxHeight + 'px');
  }

  function place() {
    placeQueued = false;
    var target = anchor();
    var hasTarget = Boolean(target);
    var enteringChat = hasTarget && !wasInChat;
    wasInChat = hasTarget;
    var current = token();
    var tokenChanged = current !== lastToken;
    lastToken = current;
    if (!target || tokenChanged) cancelSync();
    if (isAuthPage() || tokenChanged) {
      needsSync = true;
      if (banners.length) {
        banners = [];
        render();
      }
    }
    if (target && (tokenChanged || (enteringChat && needsSync))) sync();
    var hasContent = Boolean(target && root && root.childNodes.length);
    // Pick up dismissals made in Open WebUI's own banners in this tab.
    if (hasContent && !anchored) {
      render();
      hasContent = Boolean(root.childNodes.length);
    }
    anchored = hasContent;
    if (!hasContent) {
      if (root && root.parentNode) {
        root.parentNode.removeChild(root);
        root.querySelectorAll('.obb-enter').forEach(function (element) { element.classList.remove('obb-enter'); });
      }
      return;
    }
    var input = CFG.position === 'top' && document.getElementById('message-input-container');
    var inputColumn = input && input.closest('.mx-auto');
    // Widescreen widens the input's column, so the top banners follow it.
    if (inputColumn) root.style.maxWidth = inputColumn.classList.contains('max-w-full') ? 'none' : '';
    var misplaced = root.parentNode !== target.parent || (target.before && root.nextSibling !== target.before);
    if (misplaced) target.parent.insertBefore(root, target.before);
  }

  function schedulePlace() {
    if (placeQueued) return;
    placeQueued = true;
    requestAnimationFrame(place);
  }

  function isCollapsed(visible) {
    var map = collapsedMap();
    return visible.length > 0 && visible.every(function (banner) {
      return map[banner.id] === fingerprint(banner);
    });
  }

  function staggerFromPill(elements, reverse) {
    elements.forEach(function (element, index) {
      var distance = CFG.position === 'top' ? index : elements.length - 1 - index;
      if (reverse) distance = elements.length - 1 - distance;
      element.style.setProperty('--obb-delay', distance * STAGGER_MS + 'ms');
    });
  }

  function replayAnimation(element, className) {
    element.classList.remove('obb-enter', 'obb-absorb', 'obb-release');
    void element.offsetHeight;
    element.classList.add(className);
    element.addEventListener('animationend', function () { element.classList.remove(className); }, { once: true });
  }

  function collapseAll() {
    var visible = visibleBanners();
    if (!visible.length) return;
    var pill = root.querySelector('.obb-pill');
    clearTimeout(collapseTimer);
    var map = {};
    visible.forEach(function (banner) { map[banner.id] = fingerprint(banner); });
    writeJson(COLLAPSED_KEY, map);
    lastRenderKey = renderKey(visible, true);
    updatePill(pill, visible, true);
    replayAnimation(pill, 'obb-absorb');
    var elements = root.querySelectorAll('.obb-banner');
    staggerFromPill(elements, true);
    // Keep the target height of an expand still running, so reversing it again opens fully.
    var heights = Array.prototype.map.call(elements, function (element) {
      return element.style.height || element.offsetHeight + 'px';
    });
    elements.forEach(function (element, index) {
      element.classList.remove('obb-enter');
      element.style.height = heights[index];
      element.classList.add('obb-collapsing');
    });
    void root.offsetHeight;
    elements.forEach(function (element) { element.classList.add('obb-collapsed'); });
    collapseTimer = setTimeout(function () {
      elements.forEach(function (element) { element.remove(); });
    }, COLLAPSE_MS + Math.max(0, elements.length - 1) * STAGGER_MS);
  }

  function expandAll() {
    var visible = visibleBanners();
    if (!visible.length) return;
    var pill = root.querySelector('.obb-pill');
    clearTimeout(collapseTimer);
    writeJson(COLLAPSED_KEY, {});
    lastRenderKey = renderKey(visible, false);
    updatePill(pill, visible, false);
    replayAnimation(pill, 'obb-release');
    var elements = root.querySelectorAll('.obb-banner');
    if (!elements.length) {
      elements = visible.map(bannerElement);
      if (CFG.position === 'top') pill.after.apply(pill, elements);
      else pill.before.apply(pill, elements);
      var heights = elements.map(function (element) { return element.offsetHeight + 'px'; });
      elements.forEach(function (element, index) {
        element.style.height = heights[index];
        element.classList.add('obb-collapsed');
      });
      void root.offsetHeight;
    }
    staggerFromPill(elements, false);
    elements.forEach(function (element) {
      element.classList.add('obb-collapsing');
      element.classList.remove('obb-collapsed');
    });
    collapseTimer = setTimeout(function () {
      elements.forEach(function (element) {
        element.classList.remove('obb-collapsing');
        element.style.height = '';
      });
    }, COLLAPSE_MS + Math.max(0, elements.length - 1) * STAGGER_MS);
  }

  function dismiss(banner, element) {
    var remaining = banners.map(function (b) { return b.id; });
    var ids = [banner.id].concat(dismissedIds()).filter(function (id) {
      return remaining.indexOf(id) !== -1;
    });
    writeJson(DISMISSED_KEY, ids);
    // Start the fade from wherever a running entrance left it.
    element.style.opacity = getComputedStyle(element).opacity;
    element.classList.remove('obb-enter');
    element.classList.add('obb-leave');
    setTimeout(function () {
      element.remove();
      var visible = visibleBanners();
      if (visible.length) {
        var pill = root.querySelector('.obb-pill');
        var collapsed = pill.getAttribute('aria-expanded') !== 'true';
        lastRenderKey = renderKey(visible, collapsed);
        updatePill(pill, visible, collapsed);
      } else if (!root.querySelector('.obb-banner')) {
        // Wait for any other banner still fading out before clearing the stack.
        render();
      }
      schedulePlace();
    }, LEAVE_MS);
  }

  function button(className, paths, label) {
    var el = document.createElement('button');
    el.type = 'button';
    el.className = 'obb-button ' + className;
    el.setAttribute('aria-label', label);
    el.title = label;
    el.innerHTML = svg(paths);
    return el;
  }

  function bannerLevel(banner) {
    return ICONS[banner.type] ? banner.type : 'info';
  }

  function bannerElement(banner) {
    var level = bannerLevel(banner);
    var element = document.createElement('div');
    element.className = 'obb-banner obb-' + level;
    element.dataset.id = banner.id;

    var icon = document.createElement('span');
    icon.className = 'obb-icon';
    icon.innerHTML = svg(ICONS[level]);
    element.appendChild(icon);

    var body = document.createElement('div');
    body.className = 'obb-body';
    var title = localized(banner, 'title').trim();
    if (title) {
      var heading = document.createElement('div');
      heading.className = 'obb-title';
      heading.textContent = title;
      body.appendChild(heading);
    }
    var content = document.createElement('div');
    content.className = 'obb-content';
    renderContent(content, localized(banner, 'content'));
    body.appendChild(content);
    element.appendChild(body);

    if (banner.dismissible) {
      var actions = document.createElement('div');
      actions.className = 'obb-actions';
      var close = button('obb-close', CLOSE, 'Dismiss');
      close.addEventListener('click', function () { dismiss(banner, element); });
      actions.appendChild(close);
      element.appendChild(actions);
    }
    return element;
  }

  function updatePill(pill, visible, collapsed) {
    var pillLevel = visible.map(bannerLevel).reduce(function (highest, level) {
      return LEVEL_ORDER.indexOf(level) > LEVEL_ORDER.indexOf(highest) ? level : highest;
    });
    var label = (collapsed ? 'Expand all (' : 'Collapse all (') + visible.length + ')';
    LEVEL_ORDER.forEach(function (level) { pill.classList.remove('obb-' + level); });
    pill.classList.add('obb-' + pillLevel);
    pill.setAttribute('aria-label', label);
    pill.setAttribute('aria-expanded', String(!collapsed));
    pill.title = label;
    pill.querySelector('.obb-count').textContent = visible.length;
  }

  function pillElement(visible, collapsed) {
    var pill = document.createElement('button');
    pill.type = 'button';
    pill.className = 'obb-pill';
    pill.innerHTML = '<span class="obb-dot"></span>' + svg(MEGAPHONE) + '<span class="obb-count"></span>' +
      '<span class="obb-chevron">' + svg(CHEVRON) + '</span>';
    updatePill(pill, visible, collapsed);
    pill.addEventListener('click', function () {
      if (pill.getAttribute('aria-expanded') === 'true') collapseAll();
      else expandAll();
    });
    return pill;
  }

  function renderKey(visible, collapsed) {
    return JSON.stringify([collapsed, document.documentElement.getAttribute('lang'), visible]);
  }

  function render() {
    ensureRoot();
    var visible = visibleBanners();
    var collapsed = isCollapsed(visible);
    // Skip identical re-renders so a routine sync does not replay the entrance animation.
    var key = renderKey(visible, collapsed);
    if (key === lastRenderKey) return;
    lastRenderKey = key;
    // Forget an old collapse once the stack is open, or dismissing the banner that reopened it re-collapses it.
    if (visible.length && !collapsed) writeJson(COLLAPSED_KEY, {});
    var elements = collapsed ? [] : visible.map(bannerElement);
    staggerFromPill(elements);
    if (visible.length) {
      var pill = pillElement(visible, collapsed);
      if (CFG.position === 'top') elements.unshift(pill);
      else elements.push(pill);
    }
    elements.forEach(function (element) {
      element.classList.add('obb-enter');
      element.addEventListener('animationend', function () { element.classList.remove('obb-enter'); });
    });
    root.replaceChildren.apply(root, elements);
    schedulePlace();
  }

  function clearSyncTimer() {
    if (syncTimer) {
      clearTimeout(syncTimer);
      syncTimer = null;
    }
  }

  function cancelSync() {
    clearSyncTimer();
    syncAgain = false;
    if (activeSync) {
      var pending = activeSync;
      activeSync = null;
      pending.abort();
    }
  }

  function sync() {
    needsSync = true;
    if (!anchor()) {
      cancelSync();
      return;
    }
    clearSyncTimer();
    if (activeSync) {
      syncAgain = true;
      return;
    }
    var currentSync = new AbortController();
    activeSync = currentSync;
    var auth = token();
    fetch('/api/v1/configs/banners', {
      headers: auth ? { Authorization: 'Bearer ' + auth } : {},
      credentials: 'same-origin',
      cache: 'no-store',
      signal: currentSync.signal
    })
      .then(function (res) {
        if (activeSync !== currentSync || !anchor()) return null;
        if (res.status === 401) {
          cancelSync();
          if (banners.length) {
            banners = [];
            render();
          }
          return null;
        }
        return res.ok ? res.json() : null;
      })
      .then(function (data) {
        if (activeSync !== currentSync || !anchor() || !Array.isArray(data)) return;
        needsSync = Boolean(syncAgain || syncTimer);
        banners = data;
        render();
      })
      .catch(function () {})
      .then(function () {
        if (activeSync !== currentSync) return;
        activeSync = null;
        if (syncAgain) {
          syncAgain = false;
          sync();
        }
      });
  }

  // Spread over a short window so an edit does not hit the server with every tab at once.
  function scheduleSync() {
    if (syncTimer) return;
    needsSync = true;
    syncTimer = setTimeout(function () {
      syncTimer = null;
      sync();
    }, Math.floor(Math.random() * SYNC_SPREAD_MS));
  }

  function onFrame(evt) {
    var raw = evt.data;
    if (typeof raw === 'string' && raw.lastIndexOf(FRAME, 0) === 0) scheduleSync();
  }

  // Plugins get no handle on the app's socket, so hook WebSocket to hear the change signal.
  function hookSocket() {
    var proto = window.WebSocket.prototype;
    var listen = proto.addEventListener;
    var connectedBefore = false;

    function watch(ws) {
      if (String(ws.url).indexOf('socket.io') === -1) return;
      listen.call(ws, 'message', onFrame);
      // The first connection comes with the page load, which already fetched.
      listen.call(ws, 'open', function () {
        if (connectedBefore) scheduleSync();
        connectedBefore = true;
      });
    }

    // engine.io sets onmessage right after onopen, before the socket connects.
    var desc = Object.getOwnPropertyDescriptor(proto, 'onmessage');
    Object.defineProperty(proto, 'onmessage', {
      configurable: true,
      enumerable: desc.enumerable,
      get: desc.get,
      set: function (fn) {
        watch(this);
        desc.set.call(this, fn);
      }
    });
  }

  function start() {
    lastToken = token();
    place();
    new MutationObserver(schedulePlace).observe(document.body, { childList: true, subtree: true });
    new MutationObserver(function () { if (banners.length) render(); })
      .observe(document.documentElement, { attributes: true, attributeFilter: ['lang'] });
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden) scheduleSync();
    });
    window.addEventListener('storage', function (evt) {
      if (evt.key === DISMISSED_KEY || evt.key === COLLAPSED_KEY) render();
    });
    if (CFG.resync > 0) {
      setInterval(function () { if (!document.hidden) sync(); }, CFG.resync * 1000);
    }
  }

  var style = document.createElement('style');
  style.textContent = CSS;
  document.head.appendChild(style);
  hookSocket();
  start();
})();
"""


def register(app: Any) -> None:
    # Up to 1.0.2 the key was "better-banners": drop that fragment, wake its listeners.
    asset_fragments(app, LOADER_PATH).pop("better-banners", None)
    task = asyncio.create_task(reload_publish(app, True, "better-banners"))
    reload_tasks.add(task)
    task.add_done_callback(reload_tasks.discard)
    asset_register(
        app,
        LOADER_PATH,
        LOADER_BLOCK_START,
        LOADER_BLOCK_END,
        lambda: Event.instance._loader_fragment() if reload_active(app) else "",
    )


class Event:
    class Valves(BaseModel):
        position: Literal["top", "bottom"] = Field(
            default="top",
            description="Where banners appear: at the top of the chat, or right above the message input.",
        )
        max_height_px: int = Field(
            default=160,
            ge=60,
            le=600,
            description="Tallest a single expanded banner gets before its text scrolls.",
        )
        resync_interval_seconds: int = Field(
            default=300,
            ge=0,
            le=3600,
            description="How often each open tab re-reads the banners on its own, as a backstop for a live update it missed. 0 turns it off.",
        )

    _fragment_cache: Optional[tuple[tuple, str]] = None
    instance: Optional["Event"] = None

    def __init__(self):
        self.valves = self.Valves()
        Event.instance = self
        reload_bootstrap()

    def _loader_fragment(self) -> str:
        valves = self.valves
        cache_key = (
            valves.position,
            valves.max_height_px,
            valves.resync_interval_seconds,
        )
        if Event._fragment_cache and Event._fragment_cache[0] == cache_key:
            return Event._fragment_cache[1]
        config = json.dumps(
            {
                "event": SOCKET_EVENT,
                "position": valves.position,
                "maxHeight": valves.max_height_px,
                "resync": valves.resync_interval_seconds,
            }
        )
        script = (
            LOADER_SCRIPT.strip()
            .replace("__CONFIG__", config)
            .replace("__CSS__", json.dumps(BANNER_CSS.strip()))
        )
        fragment = f"{LOADER_BLOCK_START}\n{script}\n{LOADER_BLOCK_END}"
        Event._fragment_cache = (cache_key, fragment)
        return fragment

    async def event(
        self,
        event: Optional[dict] = None,
        __event_name__: str = "",
        __app__: Any = None,
        **kwargs,
    ) -> None:
        await reload_on_event(__app__, event, __event_name__)

        if __event_name__ == BANNERS_UPDATED_EVENT:
            from open_webui.socket.main import sio

            await sio.emit(SOCKET_EVENT, {})
