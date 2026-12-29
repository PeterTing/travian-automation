"""Phase 0 diagnostics for the add-target flow (read-only capture, no behavior change)."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_SECRET_KEY_RE = re.compile(
    r"(?i)(cookie|token|auth|passw|secret|session|csrf|checksum|nonce|api[_-]?key|chat[_-]?id|email|login)"
)
_SECRET_PAIR_RE = re.compile(
    r"(?i)((?:cookie|token|auth\w*|passw\w*|secret|session\w*|csrf\w*|checksum|nonce|api[_-]?key|chat[_-]?id)"
    r"[\"']?\s*[:=]\s*[\"']?)([^\"'&;,\s}]+)"
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_IPV4_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_BODY_LIMIT = 600


def redact(text: Any, limit: int = _BODY_LIMIT) -> str:
    """Strip secrets/cookies/emails/IPs from captured text and truncate it."""
    s = "" if text is None else str(text)
    s = _SECRET_PAIR_RE.sub(lambda m: m.group(1) + "[REDACTED]", s)
    s = _EMAIL_RE.sub("[EMAIL]", s)
    s = _IPV4_RE.sub("[IP]", s)
    s = s.replace("\n", " ").replace("\r", " ")
    if len(s) > limit:
        s = s[:limit] + f"...(+{len(s) - limit})"
    return s


def redact_url(url: Any) -> str:
    try:
        parts = urlsplit(str(url or ""))
        query = [
            (k, "[REDACTED]" if _SECRET_KEY_RE.search(k) else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        ]
        clean = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
    except Exception:
        clean = str(url or "")
    return redact(clean, 300)


_FORM_STATE_JS = r"""() => {
    const visible = (el) => {
        if (!el) return false;
        const st = window.getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden') return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 || r.height > 0;
    };
    const dialogs = [...document.querySelectorAll('.dialogWrapper, .dialogV2, .dialog, [role=dialog]')];
    const withXY = dialogs.filter((d) => d.querySelector('input[name="x"]') && d.querySelector('input[name="y"]'));
    const dlg = withXY.find(visible) || withXY[0] || dialogs.find(visible) || null;
    const out = {url: location.href, dialog_count: dialogs.length, dialog_visible: !!(dlg && visible(dlg))};
    const vname = document.querySelector('#villageNameField, .villageInput, #sidebarBoxVillagelist .active .name, .dropdown.active .name');
    out.current_village = vname ? (vname.value || vname.textContent || '').trim() : null;
    const vid = document.querySelector('#sidebarBoxVillagelist .active[data-did], .villageList .active [data-did], [data-did].active');
    out.current_village_did = vid ? vid.getAttribute('data-did') : null;
    if (!dlg) return out;
    out.dialog_text = (dlg.innerText || '').trim().slice(0, 600);
    const fields = {};
    for (const el of dlg.querySelectorAll('input, select, textarea')) {
        const key = el.name || el.id || el.className || el.tagName;
        if (/passw|token|cookie/i.test(key)) { fields[key] = '[REDACTED]'; continue; }
        if (el.tagName === 'SELECT') {
            const opt = el.options[el.selectedIndex];
            fields[key] = {value: el.value, text: opt ? (opt.textContent || '').trim() : null,
                           options: el.options.length, disabled: !!el.disabled};
        } else if (el.type === 'checkbox' || el.type === 'radio') {
            fields[key] = {value: el.value, checked: !!el.checked, disabled: !!el.disabled};
        } else if (el.type === 'hidden' && /passw|token|cookie/i.test(key)) {
            fields[key] = '[REDACTED]';
        } else {
            fields[key] = {value: el.value, disabled: !!el.disabled, visible: visible(el)};
        }
    }
    out.fields = fields;
    out.buttons = [...dlg.querySelectorAll('button, input[type=submit]')].map((b) => ({
        cls: b.className, text: (b.innerText || b.value || '').trim().slice(0, 40),
        disabled: !!b.disabled, type: b.getAttribute('type'),
    })).slice(0, 12);
    return out;
}"""

_MESSAGES_JS = r"""() => {
    const visible = (el) => {
        if (!el) return false;
        const st = window.getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden') return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 || r.height > 0;
    };
    const sel = '.dialogWrapper, .dialogV2, .dialog, [role=dialog], .error, .errorMessage, .alert, .toast, '
        + '[class*=toast], [class*=Toast], [class*=notification], [class*=Notification], .warning';
    const out = [];
    for (const el of document.querySelectorAll(sel)) {
        const t = (el.innerText || '').trim();
        if (!t) continue;
        out.push({cls: String(el.className || '').slice(0, 80), visible: visible(el), text: t.slice(0, 400)});
        if (out.length >= 12) break;
    }
    return out;
}"""


class AddTargetDiag:
    """Collects modal fields, messages, network traffic and a screenshot around one add-target save.

    Every method swallows its own errors so diagnostics can never change the add flow.
    """

    def __init__(self, page, list_id: int, list_name: str, x: int, y: int, unit: str | None, troops: int, active: bool):
        self.page = page
        self.meta = {
            "list_id": int(list_id),
            "list_name": str(list_name),
            "x": int(x),
            "y": int(y),
            "unit": unit,
            "troops": troops,
            "active": bool(active),
        }
        self.requests: list[dict] = []
        self.responses: list[dict] = []
        self.navs: list[str] = []
        self.native_dialogs: list[dict] = []
        self.page_errors: list[str] = []
        self.before_save: dict = {}
        self.after_save_form: dict = {}
        self.after_save_msgs: list = []
        self.pre_reload_form: dict = {}
        self.pre_reload_msgs: list = []
        self.screenshot: str | None = None
        self.pre_reload_done = False
        self.attached = False
        self.emitted = False
        self._handlers: list[tuple[str, Any]] = []
        self.started = time.time()

    # ---- listeners -------------------------------------------------------
    def _on_request(self, req):
        try:
            rtype = getattr(req, "resource_type", "")
            method = getattr(req, "method", "")
            if rtype not in ("xhr", "fetch", "document") and method != "POST":
                return
            if len(self.requests) >= 30:
                return
            self.requests.append({
                "t": round(time.time() - self.started, 2),
                "type": rtype,
                "method": method,
                "url": redact_url(getattr(req, "url", "")),
                "post": redact(getattr(req, "post_data", None), 400),
            })
        except Exception:
            pass

    def _on_response(self, resp):
        try:
            req = resp.request
            rtype = getattr(req, "resource_type", "")
            method = getattr(req, "method", "")
            if rtype not in ("xhr", "fetch", "document") and method != "POST":
                return
            if len(self.responses) >= 30:
                return
            body = ""
            try:
                body = resp.text()
            except Exception as exc:
                body = f"<body unavailable: {type(exc).__name__}>"
            self.responses.append({
                "t": round(time.time() - self.started, 2),
                "type": rtype,
                "method": method,
                "status": getattr(resp, "status", None),
                "url": redact_url(getattr(resp, "url", "")),
                "body": redact(body),
            })
        except Exception:
            pass

    def _on_nav(self, frame):
        try:
            if frame == self.page.main_frame and len(self.navs) < 10:
                self.navs.append(f"{round(time.time() - self.started, 2)}s {redact_url(frame.url)}")
        except Exception:
            pass

    def _on_dialog(self, dialog):
        # Playwright auto-dismisses native dialogs when nobody listens; keep that behavior.
        try:
            self.native_dialogs.append({"type": dialog.type, "message": redact(dialog.message, 300)})
        except Exception:
            pass
        try:
            dialog.dismiss()
        except Exception:
            pass

    def _on_page_error(self, err):
        try:
            if len(self.page_errors) < 10:
                self.page_errors.append(redact(err, 200))
        except Exception:
            pass

    def attach(self) -> None:
        for event, handler in (
            ("request", self._on_request),
            ("response", self._on_response),
            ("framenavigated", self._on_nav),
            ("dialog", self._on_dialog),
            ("pageerror", self._on_page_error),
        ):
            try:
                self.page.on(event, handler)
                self._handlers.append((event, handler))
            except Exception:
                pass
        self.attached = True

    def detach(self) -> None:
        for event, handler in self._handlers:
            try:
                self.page.remove_listener(event, handler)
            except Exception:
                pass
        self._handlers = []
        self.attached = False

    # ---- snapshots -------------------------------------------------------
    def _eval(self, js):
        try:
            return self.page.evaluate(js)
        except Exception as exc:
            return {"eval_error": type(exc).__name__}

    def capture_before_save(self) -> None:
        res = self._eval(_FORM_STATE_JS)
        self.before_save = res if isinstance(res, dict) else {"value": str(res)[:200]}

    def capture_after_save(self) -> None:
        res = self._eval(_FORM_STATE_JS)
        self.after_save_form = res if isinstance(res, dict) else {"value": str(res)[:200]}
        msgs = self._eval(_MESSAGES_JS)
        self.after_save_msgs = msgs if isinstance(msgs, list) else [msgs]

    def capture_pre_reload(self) -> None:
        """Snapshot modal/error text and a screenshot. Must run before any reload.

        Only the first call is kept, so a later call after a reload cannot overwrite it.
        """
        if self.pre_reload_done:
            return
        self.pre_reload_done = True
        res = self._eval(_FORM_STATE_JS)
        self.pre_reload_form = res if isinstance(res, dict) else {"value": str(res)[:200]}
        msgs = self._eval(_MESSAGES_JS)
        self.pre_reload_msgs = msgs if isinstance(msgs, list) else [msgs]
        try:
            # travian/automations/add_target_diag.py -> repo root (travian.store is shadowed at runtime)
            ROOT = Path(__file__).resolve().parents[2]

            out_dir = Path(ROOT) / "data" / "add_diag"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = out_dir / f"{stamp}_{self.meta['list_id']}_{self.meta['x']}_{self.meta['y']}.png"
            self.page.screenshot(path=str(path), full_page=False)
            self.screenshot = str(path)
        except Exception as exc:
            self.screenshot = f"<screenshot failed: {type(exc).__name__}>"

    def emit(self, outcome: str) -> None:
        if self.emitted:
            return
        self.emitted = True
        try:
            payload = {
                "outcome": outcome,
                **self.meta,
                "before_save": self.before_save,
                "after_save": {"form": self.after_save_form, "messages": self.after_save_msgs},
                "pre_reload": {"form": self.pre_reload_form, "messages": self.pre_reload_msgs},
                "requests": self.requests,
                "responses": self.responses,
                "main_frame_navigations": self.navs,
                "native_dialogs": self.native_dialogs,
                "page_errors": self.page_errors,
                "screenshot": self.screenshot,
            }
            text = json.dumps(payload, ensure_ascii=False, default=str)
            print(f"dead_farm: add_diag {redact(text, 12000)}", flush=True)
        except Exception as exc:
            print(f"dead_farm: add_diag emit failed {type(exc).__name__}", flush=True)
        finally:
            self.detach()
