"""Read and fill web forms in a Playwright page.

`extract_fields` tags every visible form control with a `data-jt` id and returns a compact
description (label, type, options, required, current value). The LLM maps answers to these ids;
`fill_field` writes one value back. Works for plain HTML forms and for the common custom
widgets (react-select / ARIA comboboxes, listbox buttons, Yes/No button groups).
"""
from __future__ import annotations

import logging
import re
from difflib import SequenceMatcher
from typing import Any, Optional

log = logging.getLogger(__name__)

EXTRACT_JS = r"""
() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const txt = el => el ? clean(el.innerText || el.textContent) : '';
  const visible = el => {
    if (!el || !el.isConnected) return false;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  let n = window.__jtN || 0;
  const tag = el => { if (!el.dataset.jt) el.dataset.jt = 'f' + (++n); return el.dataset.jt; };
  const deepAll = (sel, root = document, out = []) => {
    out.push(...root.querySelectorAll(sel));
    for (const h of root.querySelectorAll('*')) if (h.shadowRoot) deepAll(sel, h.shadowRoot, out);
    return out;
  };
  const rootOf = el => el.getRootNode && el.getRootNode().querySelector ? el.getRootNode() : document;
  const byIdIn = (el, id) => id ? (rootOf(el).getElementById ? rootOf(el).getElementById(id) : rootOf(el).querySelector('#' + CSS.escape(id))) || document.getElementById(id) : null;
  const byId = id => id ? document.getElementById(id) : null;
  const ownLabel = el => {
    let t = '';
    if (el.id) { const l = rootOf(el).querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) t = txt(l); }
    if (!t && el.getAttribute('aria-labelledby'))
      t = el.getAttribute('aria-labelledby').split(/\s+/).map(i => txt(byIdIn(el, i))).join(' ');
    if (!t && el.getAttribute('aria-label')) t = clean(el.getAttribute('aria-label'));
    if (!t) { const l = el.closest('label'); if (l) t = txt(l); }
    return t;
  };
  const contextLabel = (el, skip) => {
    let p = el.parentElement;
    for (let i = 0; i < 6 && p && p !== document.body; i++, p = p.parentElement) {
      const lg = p.querySelector(':scope > legend, :scope > label, :scope > [class*="label" i], :scope > h3, :scope > h4, :scope > p');
      if (lg && txt(lg) && !(skip || []).includes(txt(lg))) return txt(lg);
      let t = txt(p);
      for (const s of skip || []) t = t.replace(s, ' ');
      t = clean(t);
      if (t && t.length < 400) return t;
    }
    return '';
  };
  const description = el => {
    const ids = (el.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
    return clean(ids.map(i => txt(byId(i))).join(' ')).slice(0, 300);
  };
  const required = el => el.required || el.getAttribute('aria-required') === 'true' ||
    /\*\s*$/.test(ownLabel(el)) || /\*\s*$/.test(contextLabel(el));

  const out = [];
  const groups = {};
  const controls = deepAll(
    'input, select, textarea, [role="combobox"], button[aria-haspopup="listbox"], [contenteditable="true"]');
  for (const el of controls) {
    const type = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['password', 'hidden', 'submit', 'button', 'image', 'reset', 'search'].includes(type) || /password|one-time-code/i.test(el.autocomplete || '')) continue;
    if (el.closest('[aria-hidden="true"]') && type !== 'file') continue;
    if (type !== 'file' && !visible(el) && !(['radio', 'checkbox'].includes(type) && visible(el.closest('label') || el.parentElement))) continue;
    if (el.tagName === 'INPUT' && el.getAttribute('role') !== 'combobox' && el.closest('[role="combobox"]')) continue;
    if (type === 'radio' || type === 'checkbox') {
      const container = el.closest('fieldset, [role="radiogroup"], [role="group"]');
      const optLabel = ownLabel(el) || clean(el.value);
      const ctxl = container ? '' : contextLabel(el.closest('label') || el, [optLabel]).slice(0, 120);
      const key = type + ':' + (el.name || (container ? tag(container) : (ctxl ? 'ctx:' + ctxl : tag(el))));
      if (!groups[key]) {
        groups[key] = { id: tag(el), kind: type, options: [], required: required(el), _el: el, _container: container };
        out.push(groups[key]);
      }
      if (!groups[key].options.some(o => o.id === tag(el) || (o.label === optLabel && optLabel)))
        groups[key].options.push({ id: tag(el), label: optLabel, checked: el.checked });
      continue;
    }
    const f = { id: tag(el), required: required(el) };
    if (el.tagName === 'SELECT') {
      f.kind = 'select';
      f.options = [...el.options].filter(o => clean(o.text)).map(o => ({ label: clean(o.text), value: o.value }));
      const so = el.selectedOptions[0];
      f.value = so && so.value !== '' && !/^(select|choose|bitte wählen|auswählen|please select|-+)/i.test(clean(so.text)) ? clean(so.text) : '';
    } else if (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-haspopup') === 'listbox') {
      f.kind = 'combobox';
      let shown = '';
      const box = el.closest('[class*="select__control" i], [class*="control" i], [class*="select" i]');
      if (box) { const sv = box.querySelector('[class*="single-value" i], [class*="singleValue" i], [class*="multi-value" i]'); if (sv) shown = txt(sv); }
      f.value = clean(shown || el.value || (el.tagName !== 'INPUT' ? txt(el) : ''));
      if (/^(select|choose|bitte wählen|auswählen|please select|-+)/i.test(f.value)) f.value = '';
    } else if (type === 'file') {
      f.kind = 'file';
      f.accept = el.accept || '';
      f.value = el.files && el.files.length ? el.files[0].name : '';
    } else if (el.tagName === 'TEXTAREA' || el.isContentEditable) {
      f.kind = 'textarea';
      f.value = clean(el.value || txt(el)).slice(0, 200);
    } else {
      f.kind = ['email', 'tel', 'url', 'number', 'date', 'password'].includes(type) ? type : 'text';
      f.value = clean(el.value).slice(0, 200);
    }
    f.label = ownLabel(el) || contextLabel(el) || clean(el.placeholder) || clean(el.name);
    const generic = /^(attach|upload( file)?|browse|choose( a)? file|datei( auswählen| hochladen)?|hochladen|select file|attach attach)?$/i;
    if (type === 'file' && (generic.test(f.label) || /not supported|svg|drag (and|&) drop|drop files/i.test(f.label))) {
      let found = '';
      for (let p = el.parentElement, i = 0; p && i < 7 && !found; p = p.parentElement, i++) {
        for (const c of p.querySelectorAll('[class*="label" i], [id*="label" i], label, legend, h3, h4')) {
          const t = txt(c);
          if (t && !generic.test(t) && !/attach|dropbox|google drive|enter manually/i.test(t) && t.length < 120) { found = t; break; }
        }
      }
      const hint = clean([el.id, el.name].filter(Boolean).join(' ')).replace(/[_-]+/g, ' ');
      f.label = clean((found || f.label || 'File upload') + (hint ? ` [${hint}]` : ''));
    }
    if (el.placeholder && !f.label.includes(el.placeholder)) f.placeholder = clean(el.placeholder);
    if (el.name) f.name = el.name;
    if (el.getAttribute('autocomplete')) f.autocomplete = el.getAttribute('autocomplete');
    const d = description(el); if (d) f.help = d;
    out.push(f);
  }
  for (const g of Object.values(groups)) {
    const skip = g.options.map(o => o.label);
    g.label = g._container ? (txt(g._container.querySelector('legend')) || ownLabel(g._container) || contextLabel(g.options.length ? g._el : g._container, skip))
                           : contextLabel(g._el, skip);
    if (g.kind === 'checkbox' && g.options.length === 1 && (!g.label || g.label === g.options[0].label)) {
      g.label = g.options[0].label;
    }
    delete g._el; delete g._container;
  }
  // Yes/No style button groups (Ashby and others): 2-4 sibling buttons inside one question block.
  // Innermost box first; outer boxes holding the same buttons are skipped. Tracked per extraction so a
  // second read of the page (after filling) still reports the group and its selected answer.
  const grouped = new Set();
  for (const box of [...document.querySelectorAll('div, fieldset')].reverse()) {
    const btns = [...box.querySelectorAll('button')].filter(visible);
    if (btns.length < 2 || btns.length > 4) continue;
    const labels = btns.map(b => txt(b));
    if (!labels.every(l => /^(yes|no|ja|nein|true|false|maybe|vielleicht)$/i.test(l))) continue;
    if (btns.some(b => grouped.has(b))) continue;
    btns.forEach(b => grouped.add(b));
    const g = { id: tag(box), kind: 'buttons', required: true,
                options: btns.map(b => ({ id: tag(b), label: txt(b), checked: b.getAttribute('aria-pressed') === 'true' || /active|selected/i.test(b.className) })) };
    g.label = contextLabel(box, labels);
    out.push(g);
  }
  window.__jtN = n;
  for (const f of out) if (f.label) f.label = f.label.slice(0, 300);
  return out;
}
"""

CAPTCHA_JS = r"""
() => {
  const visible = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 30 && r.height > 30 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
  for (const f of document.querySelectorAll('iframe')) {
    const src = f.src || '';
    if (/recaptcha\/api2\/bframe|recaptcha\/enterprise\/bframe|hcaptcha\.com.*(challenge|frame=challenge)|challenges\.cloudflare\.com/.test(src) && visible(f)) return src.split('?')[0];
    if (/size=invisible/.test(src)) continue;
    if (/captcha-delivery\.com|datadome/.test(src) && visible(f)) return 'datadome';
    if (/recaptcha\/(api2|enterprise)\/anchor|hcaptcha\.com.*checkbox/.test(src) && visible(f)) return 'checkbox:' + src.split('?')[0];
  }
  const t = (document.body.innerText || '').slice(0, 5000);
  if (/verify (that )?you are (a )?human|are you a robot|ich bin kein roboter|bestätigen sie, dass sie ein mensch sind/i.test(t)) return 'text';
  return '';
}
"""

BUTTONS_JS = r"""
() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const visible = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  let n = window.__jtB || 0;
  const out = [];
  const deepAll = (sel, root = document, out = []) => {
    out.push(...root.querySelectorAll(sel));
    for (const h of root.querySelectorAll('*')) if (h.shadowRoot) deepAll(sel, h.shadowRoot, out);
    return out;
  };
  for (const el of deepAll('button, input[type=submit], input[type=button], a[role=button], [role=button], a')) {
    if (!visible(el)) continue;
    const t = clean(el.innerText || el.value || el.getAttribute('aria-label'));
    if (!t || t.length > 60) continue;
    if (!el.dataset.jtb) el.dataset.jtb = 'b' + (++n);
    out.push({ id: el.dataset.jtb, text: t, type: (el.getAttribute('type') || '').toLowerCase(),
               tag: el.tagName.toLowerCase(), disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
               href: el.tagName === 'A' ? el.href : '',
               action: el.form ? (el.hasAttribute('formaction') ? el.formAction : el.form.action) : '',
               target: el.tagName === 'A' ? el.target : (el.hasAttribute('formtarget') ? el.formTarget : (el.form && el.form.target) || '') });
  }
  window.__jtB = n;
  return out;
}
"""

SUBMIT_RE = re.compile(
    r"^(submit( application)?|apply( now)?|send( application)?|bewerbung (absenden|senden|abschicken)|"
    r"jetzt bewerben|absenden|senden|abschicken|bewerben|finish|complete application|submit your application)$", re.I)
NEXT_RE = re.compile(r"^(next|continue|weiter|fortfahren|save and continue|speichern und (fortfahren|weiter)|next step|nächster schritt)$", re.I)
APPLY_RE = re.compile(
    r"^(apply|apply now|apply for this job|apply for this position|apply manually|i'm interested|"
    r"jetzt bewerben|bewerben|zur bewerbung|online bewerben|hier bewerben|bewerbung starten|apply on company site|"
    r"auf unternehmenswebsite bewerben|auf firmenwebsite bewerben)$", re.I)
SUCCESS_RE = re.compile(
    r"(thank(s| you) for (your )?(applying|application)\b|(?:your|this) application (?:has been |was )(received|submitted|sent)|"
    r"we('ve| have) received your application|you (?:have )?successfully applied|"
    r"vielen dank für (ihre|deine) bewerbung|bewerbung (wurde )?(erfolgreich )?(versendet|übermittelt|eingegangen|abgeschickt)|"
    r"danke für (ihre|deine) bewerbung)", re.I)


def extract_fields(page: Any) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    for frame in _frames(page):
        try:
            got = frame.evaluate(EXTRACT_JS)
        except Exception as e:  # noqa: BLE001 - cross-origin / detached frames
            log.debug("extract failed in frame: %s", e)
            continue
        for f in got:
            f["frame"] = _frame_key(page, frame)
        fields += got
    fields = [f for f in merge_groups(fields) if not _is_hidden_toggle(f)]
    for f in fields:
        if f["kind"] == "combobox" and not f.get("options"):
            f["options"] = combobox_options(page, f)
    return fields


def _is_hidden_toggle(f: dict[str, Any]) -> bool:
    """The checkbox behind a Yes/No button pair (the buttons field covers it)."""
    return (f["kind"] == "checkbox" and [o["label"] for o in f.get("options") or []] == ["on"]
            and bool(re.fullmatch(r"(yes no|ja nein)?", (f.get("label") or "").lower())))


def merge_groups(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Join neighbour checkbox/radio fields that belong to the same question."""
    out: list[dict[str, Any]] = []
    for f in fields:
        prev = out[-1] if out else None
        if (prev and f["kind"] in ("checkbox", "radio") and prev["kind"] == f["kind"]
                and prev.get("label") and prev.get("label") == f.get("label") and prev.get("frame") == f.get("frame")):
            prev["options"] += [o for o in f["options"] if o["id"] not in {x["id"] for x in prev["options"]}]
            prev["required"] = prev["required"] or f["required"]
            continue
        out.append(f)
    return out


def _frames(page: Any) -> list[Any]:
    frames = [page.main_frame]
    for fr in page.frames:
        if fr is page.main_frame:
            continue
        url = fr.url or ""
        if any(x in url for x in ("greenhouse.io", "lever.co", "ashbyhq.com", "personio", "smartrecruiters",
                                  "workable", "myworkdayjobs", "successfactors", "join.com", "softgarden")):
            frames.append(fr)
    return frames


def _frame_key(page: Any, frame: Any) -> str:
    return "" if frame is page.main_frame else frame.url


def frame_for(page: Any, key: str) -> Any:
    if not key:
        return page.main_frame
    for fr in page.frames:
        if fr.url == key:
            return fr
    return page.main_frame


def loc(page: Any, field: dict[str, Any], jt: Optional[str] = None) -> Any:
    return frame_for(page, field.get("frame", "")).locator(f'[data-jt="{jt or field["id"]}"]')


def combobox_options(page: Any, field: dict[str, Any], limit: int = 60) -> list[dict[str, str]]:
    """Open a custom dropdown, read its options, close it again."""
    el = loc(page, field)
    fr = frame_for(page, field.get("frame", ""))
    try:
        el.scroll_into_view_if_needed(timeout=3000)
        el.click(timeout=3000)
        page.wait_for_timeout(350)
        opts = fr.evaluate(
            """() => [...document.querySelectorAll('[role=option], [class*="option" i][id*="option" i]')]
                 .filter(o => o.getBoundingClientRect().height > 0)
                 .map(o => (o.innerText || o.textContent || '').replace(/\\s+/g,' ').trim()).filter(Boolean)"""
        )
        page.keyboard.press("Escape")
        page.wait_for_timeout(150)
    except Exception as e:  # noqa: BLE001
        log.debug("combobox options failed: %s", e)
        return []
    seen: list[str] = []
    for o in opts:
        if o not in seen:
            seen.append(o)
    if len(seen) > limit:
        return [{"label": o} for o in seen[:limit]] + [{"label": f"... {len(seen) - limit} more (type to search)"}]
    return [{"label": o} for o in seen]


def best_option(options: list[str], value: str) -> Optional[int]:
    """Index of the option that best matches value (exact, then contains, then fuzzy ≥ 0.6)."""
    v = value.strip().lower()
    low = [o.strip().lower() for o in options]
    if v in low:
        return low.index(v)
    for i, o in enumerate(low):
        if o and (o.startswith(v) or v.startswith(o)):
            return i
    for i, o in enumerate(low):
        if o and (v in o or o in v):
            return i
    scores = [SequenceMatcher(None, v, o).ratio() for o in low]
    if scores and max(scores) >= 0.6:
        return scores.index(max(scores))
    return None


def fill_field(page: Any, field: dict[str, Any], value: Any, files: dict[str, str]) -> Optional[str]:
    """Write one value. Return None when done, or a short error text."""
    kind = field["kind"]
    el = loc(page, field)
    try:
        if kind == "file":
            path = files.get(str(value))
            if not path:
                return f"no file for {value!r}"
            el.set_input_files(path, timeout=5000)
        elif kind in ("text", "email", "tel", "url", "number", "textarea", "date"):
            try:
                el.scroll_into_view_if_needed(timeout=3000)
            except Exception:  # noqa: BLE001 - fill() scrolls by itself
                pass
            if el.evaluate("e => e.isContentEditable"):
                el.click()
                page.keyboard.press("Control+A")
                page.keyboard.type(str(value))
            else:
                el.fill(str(value), timeout=5000)
            el.dispatch_event("change")
            el.evaluate("e => e.blur && e.blur()")
        elif kind == "select":
            labels = [o["label"] for o in field.get("options") or []]
            i = best_option(labels, str(value))
            if i is None:
                return f"no option like {value!r}"
            el.select_option(value=field["options"][i]["value"], timeout=5000)
        elif kind == "combobox":
            return _fill_combobox(page, field, str(value))
        elif kind in ("radio", "checkbox", "buttons"):
            wanted = value if isinstance(value, list) else [value]
            opts = field.get("options") or []
            labels = [o["label"] for o in opts]
            if kind == "checkbox" and len(opts) == 1 and isinstance(value, (bool, str)) and str(value).lower() in ("true", "false", "yes", "no", "ja", "nein"):
                on = str(value).lower() in ("true", "yes", "ja")
                target = loc(page, field, opts[0]["id"])
                if target.is_checked() != on:
                    _click_choice(page, field, opts[0]["id"])
                return None
            for w in wanted:
                i = best_option(labels, str(w))
                if i is None:
                    return f"no option like {w!r}"
                _click_choice(page, field, opts[i]["id"])
        else:
            return f"unknown field kind {kind}"
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {str(e).splitlines()[0][:160]}"
    return None


def _click_choice(page: Any, field: dict[str, Any], jt: str) -> None:
    target = loc(page, field, jt)
    try:
        target.scroll_into_view_if_needed(timeout=2000)
    except Exception:  # noqa: BLE001
        pass
    try:
        if field["kind"] == "buttons":
            target.click(timeout=2500)
        else:
            target.check(timeout=2500)
        return
    except Exception:  # noqa: BLE001 - styled inputs: click the label, then a plain DOM click
        pass
    lab = frame_for(page, field.get("frame", "")).locator(f'label:has([data-jt="{jt}"])')
    try:
        if lab.count():
            lab.first.click(timeout=2500)
            if field["kind"] == "buttons" or target.is_checked():
                return
    except Exception:  # noqa: BLE001
        pass
    target.evaluate("e => e.click()")
    if field["kind"] != "buttons" and not target.is_checked():
        raise RuntimeError("the option did not get selected")


def _fill_combobox(page: Any, field: dict[str, Any], value: str) -> Optional[str]:
    el = loc(page, field)
    fr = frame_for(page, field.get("frame", ""))
    el.scroll_into_view_if_needed(timeout=3000)
    el.click(timeout=3000)
    is_input = el.evaluate("e => e.tagName === 'INPUT'")
    if is_input:
        el.fill("", timeout=2000)
        page.keyboard.type(value[:40], delay=20)
    page.wait_for_timeout(600)
    options = fr.locator("[role=option]")
    texts = [t.strip() for t in options.all_inner_texts()]
    i = best_option(texts, value) if texts else None
    if i is None:
        if is_input and texts:
            page.keyboard.press("Enter")
            return None
        page.keyboard.press("Escape")
        return f"no option like {value!r}"
    options.nth(i).click(timeout=3000)
    page.wait_for_timeout(200)
    return None


def find_captcha(page: Any) -> str:
    for frame in [page.main_frame] + [f for f in page.frames if f is not page.main_frame]:
        try:
            hit = frame.evaluate(CAPTCHA_JS)
        except Exception:  # noqa: BLE001
            continue
        if hit and not hit.startswith("checkbox:"):
            return hit
        if hit:
            return hit
    return ""


def buttons(page: Any) -> list[dict[str, Any]]:
    out = []
    for frame in _frames(page):
        try:
            for b in frame.evaluate(BUTTONS_JS):
                b["frame"] = _frame_key(page, frame)
                out.append(b)
        except Exception:  # noqa: BLE001
            continue
    return out


def click_button(page: Any, b: dict[str, Any]) -> None:
    frame_for(page, b.get("frame", "")).locator(f'[data-jtb="{b["id"]}"]').first.click(timeout=8000)


def find_button(page: Any, pattern: re.Pattern[str]) -> Optional[dict[str, Any]]:
    cands = [b for b in buttons(page) if pattern.match(b["text"]) and not b["disabled"]]
    # Prefer real buttons over links, and submit types.
    cands.sort(key=lambda b: (b["tag"] == "a", b["type"] != "submit"))
    return cands[0] if cands else None


def page_text(page: Any, limit: int = 6000) -> str:
    try:
        return (page.inner_text("body") or "")[:limit]
    except Exception:  # noqa: BLE001
        return ""


def visible_errors(page: Any) -> list[str]:
    js = r"""() => [...document.querySelectorAll('[role=alert], [aria-invalid=true], .error, .errors, .err, [class*="error" i], [class*="invalid-feedback" i]')]
      .filter(e => e.getBoundingClientRect().height > 0)
      .map(e => (e.innerText || e.getAttribute('aria-label') || '').replace(/\s+/g,' ').trim())
      .filter(t => t && t.length < 200)"""
    out: list[str] = []
    for frame in _frames(page):
        try:
            out += frame.evaluate(js)
        except Exception:  # noqa: BLE001
            pass
    return list(dict.fromkeys(out))[:10]


def urlsplit_host(url: str) -> str:
    from urllib.parse import urlsplit

    return (urlsplit(url or "").hostname or "").lower()
