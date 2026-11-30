#!/usr/bin/env python3
"""
wyrmgaze.py - Attack chain graph generator

Action file format — wrap the action in *asterisks*, everything before is
input, everything after is result. Multiple inputs/results supported:

    port 80 | *login* | guest
    guest | *found* | file1 | username
    file1 | *read* | password
    password | username | *ssh login* | root

Node types (optional prefix, drives colour + icon + legend):

    host:10.0.0.5 | *login* | user:guest
    file1 | *read* | cred:password | hash:MD5

Markers:
    name!        a trailing "!" marks a value as the objective (goal)
    *!action*    a "!" after the opening "*" marks a FAILED attempt
    \\*literal*   a backslash escapes an asterisk so the token is data, not an action

Usage:
    python wyrmgaze.py actions.txt                      # all layouts (default)
    python wyrmgaze.py actions.txt --layout horizontal  # one layout
    python wyrmgaze.py actions.txt --layout h,v,graph    # several (aliases ok)
    python wyrmgaze.py actions.txt --theme light         # light theme
    python wyrmgaze.py actions.txt -o out/               # custom output dir
    python wyrmgaze.py actions.txt --no-banner           # skip the dragon
    cat actions.txt | python wyrmgaze.py -               # read from stdin

Honours NO_COLOR and auto-disables the banner when stdout is not a TTY.
"""

import os
import re
import sys
import html
import json
import argparse
import colorsys
from pathlib import Path

# ── node-type styles ─────────────────────────────────────────────────────────
# type -> (hue 0-360, icon)
TYPE_STYLES = {
    "cred":   (45,  "◆"),   # ◆ gold
    "pass":   (45,  "◆"),
    "host":   (210, "■"),   # ■ blue
    "ip":     (210, "■"),
    "svc":    (275, "⬢"),   # ⬢ purple
    "service":(275, "⬢"),
    "user":   (150, "●"),   # ● green
    "hash":   (15,  "#"),        # orange
    "port":   (190, "◉"),   # ◉ cyan
    "file":   (330, "▤"),   # ▤ pink
    "domain": (100, "✦"),   # ✦ lime
    "flag":   (55,  "⚑"),   # ⚑ yellow
}

ACT_HUE_FAIL = 0     # red for failed actions

# ── themes ───────────────────────────────────────────────────────────────────
THEMES = {
    "dark": {
        "bg": "#0e0f15", "strip": "#171a24", "conn": "#5b5d6e",
        "text": "#e9e9f2", "val_text": "#f5f4ff", "lane_text_dim": 0.9,
        "act_fill": "#7d75e0", "act_stroke": "#b2ace8", "act_text": "#f3f2ff",
        "fill_l": 20, "fill_s": 48, "border_l": 62, "mid_l": 72,
    },
    "light": {
        "bg": "#f6f7fb", "strip": "#eceef6", "conn": "#b2b4c0",
        "text": "#1b1b24", "val_text": "#15151c", "lane_text_dim": 0.9,
        "act_fill": "#6f67d6", "act_stroke": "#4a44a0", "act_text": "#ffffff",
        "fill_l": 93, "fill_s": 66, "border_l": 46, "mid_l": 56,
    },
}

FONT      = "Arial, Helvetica, sans-serif"
FONT_MONO = "'JetBrains Mono', 'Fira Code', Consolas, 'DejaVu Sans Mono', monospace"

# shared sizing
DATA_H      = 30
CHAR_W_BOX  = 7.7     # monospace @ 12px
CHAR_W_ACT  = 7.2
BOX_PAD_X   = 16
ACT_RY      = 16
ACT_RX_PAD  = 14
ACT_RX_MIN  = 30

# horizontal layout
H_COL_GAP   = 64
H_PAD_X     = 40
H_PAD_Y_TOP = 48
H_PAD_Y_BOT = 40
H_LANE_H    = 18
H_ARROW_V   = 22
H_NODE_GAP  = 8

# vertical layout
V_ROW_GAP   = 50
V_PAD_X     = 60
V_PAD_Y     = 40
V_ARROW_H   = 30
V_NODE_GAP  = 8
V_LANE_W    = 18

# hybrid layout
MAX_SVG_W   = 1400
H_STRIP_GAP = 80

# graph (deduplicated) layout
G_LAYER_GAP = 90
G_NODE_GAP  = 14
G_PAD       = 48


# ── colour helpers ────────────────────────────────────────────────────────────

def _hsl(h, s, l):
    r, g, b = colorsys.hls_to_rgb((h % 360) / 360.0, l / 100.0, s / 100.0)
    return f"#{int(r*255):02x}{int(g*255):02x}{int(b*255):02x}"

def _hash_hue(key):
    # deterministic hue from the value string; stable between runs
    h = 2166136261
    for ch in key:
        h = (h ^ ord(ch)) * 16777619 & 0xFFFFFFFF
    return h % 360

def value_colors(key, vtype, theme):
    """Return (border, mid, fill) for a value box."""
    t = THEMES[theme]
    hue = TYPE_STYLES[vtype][0] if vtype in TYPE_STYLES else _hash_hue(key)
    border = _hsl(hue, 70, t["border_l"])
    mid    = _hsl(hue, 65, t["mid_l"])
    fill   = _hsl(hue, t["fill_s"], t["fill_l"])
    return border, mid, fill


# ── value metadata ────────────────────────────────────────────────────────────

def parse_token(token):
    """token -> (key, display, vtype, is_goal). key is stable (no goal marker)."""
    is_goal = token.endswith("!")
    core = token[:-1].strip() if is_goal else token
    vtype = None
    display = core
    if ":" in core:
        pre, rest = core.split(":", 1)
        if pre.lower() in TYPE_STYLES and rest:
            vtype = pre.lower()
            display = rest
    return core, display, vtype, is_goal


# ── shared drawing helpers ────────────────────────────────────────────────────

def text_width(label, char_w):
    return len(label) * char_w

def box_width(meta):
    # meta: value-meta dict; width based on rendered label (icon + display)
    label = meta["render"]
    return max(80, int(text_width(label, CHAR_W_BOX) + BOX_PAD_X * 2))

def action_rx(label):
    return max(ACT_RX_MIN, int(text_width(label, CHAR_W_ACT) / 2 + ACT_RX_PAD))

def safe_marker_id(val):
    return "ar_" + "".join(c if c.isalnum() else "_" for c in val)

def esc(s):
    return html.escape(str(s), quote=True)

def arrow_marker(mid, stroke):
    return (f'<marker id="{mid}" viewBox="0 0 10 10" refX="8" refY="5" '
            f'markerWidth="5" markerHeight="5" orient="auto-start-reverse">'
            f'<path d="M2 1L8 5L2 9" fill="none" stroke="{stroke}" '
            f'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>'
            f'</marker>')

def data_box(cx, y, meta, theme, extra_cls="", extra_attr=""):
    t = THEMES[theme]
    border, mid, fill = meta["colors"]
    w  = box_width(meta)
    bx = cx - w / 2
    label = esc(meta["render"])
    tip   = esc(meta["tooltip"])
    opacity = 0.45 if meta.get("dead_end") else 1.0
    dash = ' stroke-dasharray="4 3"' if meta.get("dead_end") else ""
    glow = ' filter="url(#goalglow)"' if meta.get("is_goal") else ""
    sw   = 2.0 if meta.get("is_goal") else (1.6 if meta.get("is_entry") else 0.6)
    cls  = f'node val v-{meta["slug"]} {extra_cls}'.strip()
    attr = (" " + extra_attr) if extra_attr else ""
    return (f'<g class="{cls}" data-val="{esc(meta["key"])}"{attr} opacity="{opacity}">'
            f'<title>{tip}</title>'
            f'<rect x="{bx:.1f}" y="{y:.1f}" width="{w}" height="{DATA_H}" rx="6" '
            f'fill="{fill}" stroke="{border}" stroke-width="{sw}"{dash}{glow}/>'
            f'<text x="{cx:.1f}" y="{y + DATA_H/2:.1f}" text-anchor="middle" '
            f'dominant-baseline="central" font-family="{FONT_MONO}" '
            f'font-size="12" font-weight="500" fill="{t["val_text"]}">'
            f'{label}</text></g>')

def draw_action_ellipse(cx, cy, action, theme, step=None):
    t = THEMES[theme]
    label = action["label"]
    rx = action_rx(label)
    failed = action.get("failed")
    if failed:
        fill   = _hsl(ACT_HUE_FAIL, 55, 22 if theme == "dark" else 90)
        stroke = _hsl(ACT_HUE_FAIL, 70, 55)
        txt    = _hsl(ACT_HUE_FAIL, 80, 80 if theme == "dark" else 35)
        dash   = ' stroke-dasharray="6 3"'
    else:
        fill, stroke, txt, dash = t["act_fill"], t["act_stroke"], t["act_text"], ""
    tip = esc(("FAILED: " if failed else "") + label)
    act_attr = f' data-act="{step - 1}"' if step is not None else ""
    out = [f'<g class="node act"{act_attr}><title>{tip}</title>'
           f'<ellipse cx="{cx:.1f}" cy="{cy:.1f}" rx="{rx}" ry="{ACT_RY}" '
           f'fill="{fill}" stroke="{stroke}" stroke-width="1.4"{dash}/>'
           f'<text x="{cx:.1f}" y="{cy:.1f}" text-anchor="middle" '
           f'dominant-baseline="central" font-family="{FONT}" '
           f'font-size="11" font-weight="500" fill="{txt}">{esc(label)}</text></g>']
    if step is not None:
        bx, by = cx - rx, cy - ACT_RY
        badge_fill = "#1a1a1a" if theme == "dark" else "#ffffff"
        out.append(
            f'<g class="badge"><circle cx="{bx:.1f}" cy="{by:.1f}" r="10" '
            f'fill="{badge_fill}" stroke="{stroke}" stroke-width="1.4"/>'
            f'<text x="{bx:.1f}" y="{by:.1f}" text-anchor="middle" '
            f'dominant-baseline="central" font-family="{FONT}" font-size="10" '
            f'font-weight="700" fill="{stroke}">{step}</text></g>')
    return "".join(out)


# ── parsing ──────────────────────────────────────────────────────────────────

def parse_actions(lines):
    actions = []
    for i, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        parts = [p for p in parts if p]
        action_label = action_idx = None
        failed = False
        for j, p in enumerate(parts):
            # escaped asterisk => literal value, not an action
            if p.startswith("\\*"):
                parts[j] = p[1:]
                continue
            if p.startswith("*") and p.endswith("*") and len(p) > 2:
                if action_label is None:
                    inner = p[1:-1].strip()
                    if inner.startswith("!"):
                        failed = True
                        inner = inner[1:].strip()
                    action_label = inner
                    action_idx   = j
        # strip the escape from any remaining tokens too
        parts = [p[1:] if p.startswith("\\*") else p for p in parts]
        if action_label is None:
            print(f"Warning: no *action* on line {i} — skipping", file=sys.stderr)
            continue
        inputs  = [p for j, p in enumerate(parts) if j < action_idx]
        results = [p for j, p in enumerate(parts) if j > action_idx]
        if not inputs or not results:
            print(f"Warning: line {i} needs at least one input and one result — skipping",
                  file=sys.stderr)
            continue
        actions.append({
            "inputs": inputs, "action": {"label": action_label, "failed": failed},
            "results": results,
        })
    return actions


def build_value_index(actions, theme):
    """Map every value key -> metadata, and attach meta to each action token."""
    meta = {}
    order = []
    produced, consumed = set(), set()

    def ensure(token):
        key, display, vtype, is_goal = parse_token(token)
        if key not in meta:
            icon = TYPE_STYLES[vtype][1] + " " if vtype in TYPE_STYLES else ""
            m = {
                "key": key, "display": display, "vtype": vtype,
                "render": f"{icon}{display}",
                "slug": safe_marker_id(key),
                "is_goal": False, "is_entry": False, "dead_end": False,
            }
            meta[key] = m
            order.append(key)
        if is_goal:
            meta[key]["is_goal"] = True
        return key

    for a in actions:
        a["in_keys"]  = [ensure(t) for t in a["inputs"]]
        a["res_keys"] = [ensure(t) for t in a["results"]]
        produced.update(a["res_keys"])
        consumed.update(a["in_keys"])

    for key, m in meta.items():
        m["is_entry"]  = key not in produced
        m["dead_end"]  = (key in produced and key not in consumed and not m["is_goal"])
        border, mid, fill = value_colors(key, m["vtype"], theme)
        m["colors"] = (border, mid, fill)
        tags = []
        if m["vtype"]:   tags.append(m["vtype"])
        if m["is_entry"]: tags.append("entry point")
        if m["is_goal"]:  tags.append("GOAL")
        if m["dead_end"]: tags.append("dead end")
        m["tooltip"] = m["key"] + (f"  [{', '.join(tags)}]" if tags else "")

    return meta, order


# ── link discovery (most-recent-producer only) ────────────────────────────────

def find_links(actions):
    links = []
    for ic, a in enumerate(actions):
        for v in a["in_keys"]:
            rc = None
            for k in range(ic - 1, -1, -1):
                if v in actions[k]["res_keys"]:
                    rc = k
                    break
            if rc is not None:
                links.append((v, rc, ic))
    links = list(dict.fromkeys(links))          # dedupe, keep order
    adjacent     = [l for l in links if l[2] == l[1] + 1]
    non_adjacent = [l for l in links if l[2] != l[1] + 1]
    return adjacent, non_adjacent

def assign_lanes(non_adjacent):
    """Greedy interval colouring, sorted by source for fewer lanes."""
    lane_slots, slot_ends = {}, []
    for link in sorted(non_adjacent, key=lambda l: (l[1], l[2])):
        val, rc, ic = link
        assigned = None
        for s, end in enumerate(slot_ends):
            if end < rc:
                assigned = s
                slot_ends[s] = ic
                break
        if assigned is None:
            assigned = len(slot_ends)
            slot_ends.append(ic)
        lane_slots[link] = assigned
    return lane_slots, len(slot_ends)


def key_of(meta, key):
    return meta[key]

def assign_interval_lanes(intervals):
    """Greedy interval colouring for arbitrary (key, start, end) spans.
    Returns {interval: lane_index}, lane_count. Fewer lanes by sorting on start."""
    lanes, ends = {}, []
    for it in sorted(intervals, key=lambda x: (x[1], x[2])):
        _, s, e = it
        assigned = None
        for idx, end in enumerate(ends):
            if end < s:
                assigned = idx; ends[idx] = e; break
        if assigned is None:
            assigned = len(ends); ends.append(e)
        lanes[it] = assigned
    return lanes, len(ends)


# ── interactive layer (tooltips already inline; this adds hover highlight) ─────

def interactive_defs(theme):
    style = (
        "<style>"
        ".node{transition:opacity .12s ease,filter .12s ease;cursor:default;}"
        "svg.dimmed .node{opacity:.18;}"
        "svg.dimmed .node.hl{opacity:1;}"
        ".node.hl rect{stroke-width:2.4;}"
        ".node:hover{filter:brightness(1.25);}"
        "</style>"
    )
    script = (
        "<script><![CDATA["
        "(function(){var s=document.querySelector('svg');"
        "function group(v){return s.querySelectorAll('[data-val=\"'+CSS.escape(v)+'\"]');}"
        "s.querySelectorAll('[data-val]').forEach(function(n){"
        "n.addEventListener('mouseenter',function(){var v=n.getAttribute('data-val');"
        "s.classList.add('dimmed');group(v).forEach(function(e){e.classList.add('hl');});});"
        "n.addEventListener('mouseleave',function(){s.classList.remove('dimmed');"
        "s.querySelectorAll('.hl').forEach(function(e){e.classList.remove('hl');});});});"
        "})();"
        "]]></script>"
    )
    return style, script

def goal_glow_filter():
    return ('<filter id="goalglow" x="-30%" y="-30%" width="160%" height="160%">'
            '<feDropShadow dx="0" dy="0" stdDeviation="3" flood-color="#ffd24a" '
            'flood-opacity="0.9"/></filter>')


# ── legend ────────────────────────────────────────────────────────────────────

def build_legend(meta, theme, x, y, max_w):
    used_types = []
    for m in meta.values():
        if m["vtype"] and m["vtype"] not in used_types:
            used_types.append(m["vtype"])
    has_entry = any(m["is_entry"] for m in meta.values())
    has_goal  = any(m["is_goal"] for m in meta.values())
    has_dead  = any(m["dead_end"] for m in meta.values())
    t = THEMES[theme]
    items = []
    for vt in used_types:
        border, mid, fill = value_colors("", vt, theme)
        icon = TYPE_STYLES[vt][1]
        items.append((f"{icon} {vt}", fill, border, None))
    if has_entry: items.append(("entry point", t["bg"], t["conn"], "entry"))
    if has_goal:  items.append(("★ goal", t["bg"], "#ffd24a", "goal"))
    if has_dead:  items.append(("dead end", t["bg"], t["conn"], "dead"))
    if not items:
        return [], 0
    parts = []
    cx = x
    cy = y
    sw = 14
    for label, fill, border, kind in items:
        dash = ' stroke-dasharray="4 3"' if kind == "dead" else ""
        swid = "2" if kind in ("entry", "goal") else "1"
        parts.append(f'<rect x="{cx:.1f}" y="{cy-sw/2:.1f}" width="{sw}" height="{sw}" '
                     f'rx="3" fill="{fill}" stroke="{border}" stroke-width="{swid}"{dash}/>')
        parts.append(f'<text x="{cx+sw+5:.1f}" y="{cy:.1f}" dominant-baseline="central" '
                     f'font-family="{FONT}" font-size="11" fill="{t["text"]}">{esc(label)}</text>')
        cx += sw + 10 + len(label) * 7.0 + 14
    return parts, 1


# ── HORIZONTAL layout ────────────────────────────────────────────────────────

def h_col_width(a, meta):
    rx  = action_rx(a["action"]["label"])
    bws = [box_width(meta[k]) for k in a["in_keys"] + a["res_keys"]]
    return max(rx * 2, max(bws))

def h_col_layout(a, graph_top):
    n_in        = len(a["in_keys"])
    inputs_h    = n_in * DATA_H + (n_in - 1) * H_NODE_GAP
    y_act_mid   = graph_top + inputs_h + H_ARROW_V + ACT_RY
    y_res_start = y_act_mid + ACT_RY + H_ARROW_V
    return inputs_h, y_act_mid, y_res_start

def generate_horizontal(actions, meta, theme):
    adjacent, non_adjacent = find_links(actions)
    lane_slots, num_lanes = assign_lanes(non_adjacent)
    graph_top = H_PAD_Y_TOP + num_lanes * H_LANE_H

    col_widths = [h_col_width(a, meta) for a in actions]
    col_cx = []
    x = H_PAD_X
    for cw in col_widths:
        col_cx.append(x + cw / 2)
        x += cw + H_COL_GAP

    max_bottom = 0
    for a in actions:
        _, _, y_res_start = h_col_layout(a, graph_top)
        n_res  = len(a["res_keys"])
        bottom = y_res_start + n_res * DATA_H + (n_res - 1) * H_NODE_GAP
        max_bottom = max(max_bottom, bottom)

    svg_w = max(680, int(x - H_COL_GAP + H_PAD_X))
    svg_h = max_bottom + H_PAD_Y_BOT + 26   # room for legend
    t = THEMES[theme]

    defs = ["<defs>", goal_glow_filter(), arrow_marker("ar", t["conn"])]
    seen_m = set()
    for val, rc, ic in adjacent + non_adjacent:
        mid = safe_marker_id(val)
        if mid not in seen_m:
            defs.append(arrow_marker(mid, meta[val]["colors"][0])); seen_m.add(mid)
    defs.append("</defs>")
    parts = defs[:]

    # per-column fan-out offset so same-column links don't stack
    col_link_i = {}
    for val, rc, ic in non_adjacent:
        color = meta[val]["colors"][0]; mid = safe_marker_id(val)
        slot  = lane_slots[(val, rc, ic)]
        lane_y = graph_top - (slot + 1) * H_LANE_H + H_LANE_H // 2
        _, _, y_res_start_rc = h_col_layout(actions[rc], graph_top)
        y_src_top = y_res_start_rc + actions[rc]["res_keys"].index(val) * (DATA_H + H_NODE_GAP)
        inp_idx   = actions[ic]["in_keys"].index(val)
        y_dst_mid = graph_top + inp_idx * (DATA_H + H_NODE_GAP) + DATA_H / 2
        off = (col_link_i.get(rc, 0) - 0.5) * 10
        col_link_i[rc] = col_link_i.get(rc, 0) + 1
        fx = col_cx[rc] + off
        tx = col_cx[ic]
        x_dst = tx - box_width(meta[val]) / 2 - 4
        parts.append(
            f'<path class="edge" data-val="{esc(val)}" d="M{fx:.1f},{y_src_top:.1f} L{fx:.1f},{lane_y:.1f} '
            f'Q{fx:.1f},{lane_y-6:.1f} {fx+6:.1f},{lane_y:.1f} '
            f'L{tx-6:.1f},{lane_y:.1f} Q{tx:.1f},{lane_y:.1f} {tx:.1f},{lane_y+6:.1f} '
            f'L{tx:.1f},{y_dst_mid:.1f} L{x_dst:.1f},{y_dst_mid:.1f}" '
            f'fill="none" stroke="{color}" stroke-width="1.2" '
            f'stroke-dasharray="6 3" marker-end="url(#{mid})"/>')
        parts.append(f'<text x="{(fx+tx)/2:.1f}" y="{lane_y-4:.1f}" text-anchor="middle" '
                     f'font-family="{FONT_MONO}" font-size="10" fill="{color}">{esc(val)}</text>')

    for val, rc, ic in adjacent:
        color = meta[val]["colors"][0]; mid = safe_marker_id(val)
        _, _, y_res_start_rc = h_col_layout(actions[rc], graph_top)
        y_from = y_res_start_rc + actions[rc]["res_keys"].index(val) * (DATA_H + H_NODE_GAP) + DATA_H / 2
        y_to   = graph_top + actions[ic]["in_keys"].index(val) * (DATA_H + H_NODE_GAP) + DATA_H / 2
        x1 = col_cx[rc] + box_width(meta[val]) / 2
        x2 = col_cx[ic] - box_width(meta[val]) / 2 - 4
        parts.append(f'<line class="edge" data-val="{esc(val)}" x1="{x1:.1f}" y1="{y_from:.1f}" '
                     f'x2="{x2:.1f}" y2="{y_to:.1f}" '
                     f'stroke="{color}" stroke-width="1.5" stroke-dasharray="5 3" '
                     f'marker-end="url(#{mid})"/>')

    for i, a in enumerate(actions):
        x = col_cx[i]
        ca = f'class="conn" data-act="{i}"'
        inputs_h, y_act_mid, y_res_start = h_col_layout(a, graph_top)
        parts.append(f'<line {ca} x1="{x:.1f}" y1="{graph_top+inputs_h:.1f}" '
                     f'x2="{x:.1f}" y2="{y_act_mid-ACT_RY-2:.1f}" '
                     f'stroke="{t["conn"]}" stroke-width="1" marker-end="url(#ar)"/>')
        parts.append(f'<line {ca} x1="{x:.1f}" y1="{y_act_mid+ACT_RY:.1f}" '
                     f'x2="{x:.1f}" y2="{y_res_start-2:.1f}" '
                     f'stroke="{t["conn"]}" stroke-width="1" marker-end="url(#ar)"/>')
        for j, k in enumerate(a["in_keys"]):
            y = graph_top + j * (DATA_H + H_NODE_GAP)
            parts.append(data_box(x, y, meta[k], theme, extra_attr=f'data-act="{i}"'))
            if j < len(a["in_keys"]) - 1:
                parts.append(f'<line {ca} x1="{x:.1f}" y1="{y+DATA_H:.1f}" x2="{x:.1f}" '
                             f'y2="{y+DATA_H+H_NODE_GAP:.1f}" stroke="{t["conn"]}" stroke-width="0.5"/>')
        parts.append(draw_action_ellipse(x, y_act_mid, a["action"], theme, step=i + 1))
        for j, k in enumerate(a["res_keys"]):
            y = y_res_start + j * (DATA_H + H_NODE_GAP)
            parts.append(data_box(x, y, meta[k], theme, extra_attr=f'data-act="{i}"'))
            if j < len(a["res_keys"]) - 1:
                parts.append(f'<line {ca} x1="{x:.1f}" y1="{y+DATA_H:.1f}" x2="{x:.1f}" '
                             f'y2="{y+DATA_H+H_NODE_GAP:.1f}" stroke="{t["conn"]}" stroke-width="0.5"/>')

    leg, _ = build_legend(meta, theme, H_PAD_X, svg_h - 12, svg_w)
    parts.extend(leg)
    return svg_w, svg_h, parts


# ── VERTICAL layout ──────────────────────────────────────────────────────────

def v_row_height(a):
    n_in  = len(a["in_keys"]); n_res = len(a["res_keys"])
    h_in  = n_in  * DATA_H + (n_in  - 1) * V_NODE_GAP
    h_res = n_res * DATA_H + (n_res - 1) * V_NODE_GAP
    return max(h_in, h_res, ACT_RY * 2)

def v_row_layout(a, y_top):
    row_h   = v_row_height(a)
    cy      = y_top + row_h / 2
    n_in    = len(a["in_keys"])
    h_in    = n_in * DATA_H + (n_in - 1) * V_NODE_GAP
    in_y0   = cy - h_in / 2
    n_res   = len(a["res_keys"])
    h_res   = n_res * DATA_H + (n_res - 1) * V_NODE_GAP
    res_y0  = cy - h_res / 2
    return row_h, cy, in_y0, res_y0

def generate_vertical(actions, meta, theme):
    n = len(actions)
    adjacent, non_adjacent = find_links(actions)
    lane_slots, num_lanes = assign_lanes(non_adjacent)

    max_in_box  = max(box_width(meta[k]) for a in actions for k in a["in_keys"])
    max_res_box = max(box_width(meta[k]) for a in actions for k in a["res_keys"])
    max_act_rx  = max(action_rx(a["action"]["label"]) for a in actions)

    lane_area   = V_PAD_X + num_lanes * V_LANE_W
    in_cx       = lane_area + max_in_box / 2
    ellipse_cx  = in_cx + max_in_box / 2 + V_ARROW_H + max_act_rx
    res_cx      = ellipse_cx + max_act_rx + V_ARROW_H + max_res_box / 2
    t = THEMES[theme]
    svg_w = max(680, int(res_cx + max_res_box / 2 + V_PAD_X))

    row_tops = []
    y = V_PAD_Y
    for a in actions:
        row_tops.append(y)
        y += v_row_height(a) + V_ROW_GAP
    svg_h = y - V_ROW_GAP + V_PAD_Y + 26

    defs = ["<defs>", goal_glow_filter(), arrow_marker("ar", t["conn"])]
    seen_m = set()
    for val, rc, ic in adjacent + non_adjacent:
        mid = safe_marker_id(val)
        if mid not in seen_m:
            defs.append(arrow_marker(mid, meta[val]["colors"][0])); seen_m.add(mid)
    defs.append("</defs>")
    parts = defs[:]

    for val, rc, ic in non_adjacent:
        color  = meta[val]["colors"][0]; mid = safe_marker_id(val)
        slot   = lane_slots[(val, rc, ic)]
        lane_x = V_PAD_X + slot * V_LANE_W + V_LANE_W // 2
        _, _, _, res_y0_rc = v_row_layout(actions[rc], row_tops[rc])
        res_idx  = actions[rc]["res_keys"].index(val)
        y_src    = res_y0_rc + res_idx * (DATA_H + V_NODE_GAP) + DATA_H / 2
        x_src    = res_cx - box_width(meta[val]) / 2            # from the RESULT box
        _, _, in_y0_ic, _ = v_row_layout(actions[ic], row_tops[ic])
        inp_idx  = actions[ic]["in_keys"].index(val)
        y_dst    = in_y0_ic + inp_idx * (DATA_H + V_NODE_GAP) + DATA_H / 2
        x_dst    = in_cx - box_width(meta[val]) / 2
        parts.append(
            f'<path class="edge" data-val="{esc(val)}" d="M{x_src:.1f},{y_src:.1f} L{lane_x+6:.1f},{y_src:.1f} '
            f'Q{lane_x:.1f},{y_src:.1f} {lane_x:.1f},{y_src+(6 if y_dst>y_src else -6):.1f} '
            f'L{lane_x:.1f},{y_dst+(-6 if y_dst>y_src else 6):.1f} '
            f'Q{lane_x:.1f},{y_dst:.1f} {lane_x+6:.1f},{y_dst:.1f} '
            f'L{x_dst:.1f},{y_dst:.1f}" '
            f'fill="none" stroke="{color}" stroke-width="1.2" stroke-dasharray="6 3" '
            f'marker-end="url(#{mid})"/>')
        mid_y = (y_src + y_dst) / 2
        parts.append(
            f'<text x="{lane_x - 3:.1f}" y="{mid_y:.1f}" text-anchor="end" '
            f'font-family="{FONT_MONO}" font-size="10" fill="{color}">{esc(val)}</text>')

    for val, rc, ic in adjacent:
        color = meta[val]["colors"][0]; mid = safe_marker_id(val)
        _, _, _, res_y0_rc = v_row_layout(actions[rc], row_tops[rc])
        res_idx  = actions[rc]["res_keys"].index(val)
        y_from   = res_y0_rc + res_idx * (DATA_H + V_NODE_GAP) + DATA_H / 2
        x_from   = res_cx + box_width(meta[val]) / 2
        _, _, in_y0_ic, _ = v_row_layout(actions[ic], row_tops[ic])
        inp_idx  = actions[ic]["in_keys"].index(val)
        y_to     = in_y0_ic + inp_idx * (DATA_H + V_NODE_GAP) + DATA_H / 2
        x_to     = in_cx - box_width(meta[val]) / 2 - 4
        parts.append(
            f'<path class="edge" data-val="{esc(val)}" d="M{x_from:.1f},{y_from:.1f} '
            f'C{x_from+40:.1f},{y_from:.1f} {x_to-40:.1f},{y_to:.1f} '
            f'{x_to:.1f},{y_to:.1f}" '
            f'fill="none" stroke="{color}" stroke-width="1.5" stroke-dasharray="5 3" '
            f'marker-end="url(#{mid})"/>')

    for i, a in enumerate(actions):
        row_h, cy, in_y0, res_y0 = v_row_layout(a, row_tops[i])
        ca = f'class="conn" data-act="{i}"'
        x_arr_from  = in_cx + max_in_box / 2
        x_arr_to    = ellipse_cx - action_rx(a["action"]["label"]) - 2
        x_arr_from2 = ellipse_cx + action_rx(a["action"]["label"])
        x_arr_to2   = res_cx - max_res_box / 2 - 2
        parts.append(f'<line {ca} x1="{x_arr_from:.1f}" y1="{cy:.1f}" x2="{x_arr_to:.1f}" y2="{cy:.1f}" '
                     f'stroke="{t["conn"]}" stroke-width="1" marker-end="url(#ar)"/>')
        parts.append(f'<line {ca} x1="{x_arr_from2:.1f}" y1="{cy:.1f}" x2="{x_arr_to2:.1f}" y2="{cy:.1f}" '
                     f'stroke="{t["conn"]}" stroke-width="1" marker-end="url(#ar)"/>')
        for j, k in enumerate(a["in_keys"]):
            y = in_y0 + j * (DATA_H + V_NODE_GAP)
            parts.append(data_box(in_cx, y, meta[k], theme, extra_attr=f'data-act="{i}"'))
        parts.append(draw_action_ellipse(ellipse_cx, cy, a["action"], theme, step=i + 1))
        for j, k in enumerate(a["res_keys"]):
            y = res_y0 + j * (DATA_H + V_NODE_GAP)
            parts.append(data_box(res_cx, y, meta[k], theme, extra_attr=f'data-act="{i}"'))
        if i < n - 1:
            sep_y = row_tops[i] + row_h + V_ROW_GAP / 2
            parts.append(f'<line x1="{V_PAD_X:.1f}" y1="{sep_y:.1f}" '
                         f'x2="{svg_w - V_PAD_X:.1f}" y2="{sep_y:.1f}" '
                         f'stroke="{t["conn"]}" stroke-width="0.3" stroke-dasharray="2 6"/>')

    leg, _ = build_legend(meta, theme, V_PAD_X, svg_h - 12, svg_w)
    parts.extend(leg)
    return svg_w, svg_h, parts


# ── HYBRID layout ────────────────────────────────────────────────────────────

def generate_hybrid(actions, meta, theme):
    n = len(actions)
    t = THEMES[theme]

    def strip_width(idxs):
        total = H_PAD_X * 2
        for i in idxs:
            total += h_col_width(actions[i], meta) + H_COL_GAP
        return total - H_COL_GAP

    strips, current = [], []
    for i in range(n):
        candidate = current + [i]
        if current and strip_width(candidate) > MAX_SVG_W:
            strips.append(current); current = [i]
        else:
            current = candidate
    if current:
        strips.append(current)

    strip_col_cx, strip_graph_top, strip_heights = [], [], []
    y_cursor = H_PAD_Y_TOP
    for idxs in strips:
        col_cx_s, x = [], H_PAD_X
        for i in idxs:
            cw = h_col_width(actions[i], meta)
            col_cx_s.append(x + cw / 2); x += cw + H_COL_GAP
        graph_top_s = y_cursor
        max_bottom = 0
        for gi in idxs:
            _, _, y_res_start = h_col_layout(actions[gi], graph_top_s)
            n_res  = len(actions[gi]["res_keys"])
            bottom = y_res_start + n_res * DATA_H + (n_res - 1) * H_NODE_GAP
            max_bottom = max(max_bottom, bottom)
        strip_col_cx.append(col_cx_s); strip_graph_top.append(graph_top_s)
        strip_heights.append(max_bottom - graph_top_s)
        y_cursor = max_bottom + H_STRIP_GAP

    svg_h_base = y_cursor - H_STRIP_GAP + H_PAD_Y_BOT + 26
    adjacent, non_adjacent = find_links(actions)

    def find_strip(gi):
        for s, idxs in enumerate(strips):
            if gi in idxs:
                return s, idxs.index(gi)
        return None, None

    within_adj, cross_strip_adj = [], []
    for val, rc, ic in adjacent:
        s_rc, _ = find_strip(rc); s_ic, _ = find_strip(ic)
        if s_rc == s_ic: within_adj.append((val, rc, ic))
        else:            cross_strip_adj.append((val, rc, ic, s_rc, s_ic))
    non_adj_links = list(non_adjacent)

    lane_slots, num_lanes = assign_lanes(non_adj_links)
    lane_offset = num_lanes * H_LANE_H + H_PAD_X
    strip_col_cx = [[cx + lane_offset for cx in row] for row in strip_col_cx]

    content_w = max(strip_width(idxs) for idxs in strips) if strips else MAX_SVG_W
    svg_w = max(680, int(min(MAX_SVG_W, content_w) + lane_offset))
    svg_h = svg_h_base

    defs = ["<defs>", goal_glow_filter(), arrow_marker("ar", t["conn"])]
    seen_m = set()
    all_links = ([(v, rc, ic) for v, rc, ic in within_adj] +
                 [(v, rc, ic) for v, rc, ic, _, _ in cross_strip_adj] +
                 [(v, rc, ic) for v, rc, ic in non_adj_links])
    for val, rc, ic in all_links:
        mid = safe_marker_id(val)
        if mid not in seen_m:
            defs.append(arrow_marker(mid, meta[val]["colors"][0])); seen_m.add(mid)
    defs.append("</defs>")
    parts = defs[:]

    # strip backgrounds FIRST so links stay on top
    for s, idxs in enumerate(strips):
        gt = strip_graph_top[s]
        parts.append(f'<rect x="0" y="{gt - 12:.1f}" width="{svg_w}" '
                     f'height="{strip_heights[s] + 24:.1f}" rx="0" '
                     f'fill="{t["strip"]}" opacity="0.6"/>')

    for val, rc, ic in within_adj:
        color = meta[val]["colors"][0]; mid = safe_marker_id(val)
        s_rc, local_rc = find_strip(rc); s_ic, local_ic = find_strip(ic)
        gt = strip_graph_top[s_rc]
        _, _, y_res_start_rc = h_col_layout(actions[rc], gt)
        y_from = y_res_start_rc + actions[rc]["res_keys"].index(val) * (DATA_H + H_NODE_GAP) + DATA_H / 2
        y_to   = gt + actions[ic]["in_keys"].index(val) * (DATA_H + H_NODE_GAP) + DATA_H / 2
        x1 = strip_col_cx[s_rc][local_rc] + box_width(meta[val]) / 2
        x2 = strip_col_cx[s_ic][local_ic] - box_width(meta[val]) / 2 - 4
        parts.append(f'<line class="edge" data-val="{esc(val)}" x1="{x1:.1f}" y1="{y_from:.1f}" '
                     f'x2="{x2:.1f}" y2="{y_to:.1f}" '
                     f'stroke="{color}" stroke-width="1.5" stroke-dasharray="5 3" '
                     f'marker-end="url(#{mid})"/>')

    for val, rc, ic, s_rc, s_ic in cross_strip_adj:
        color = meta[val]["colors"][0]; mid = safe_marker_id(val)
        local_rc = strips[s_rc].index(rc); local_ic = strips[s_ic].index(ic)
        gt_rc = strip_graph_top[s_rc]
        _, _, y_res_start_rc = h_col_layout(actions[rc], gt_rc)
        y_from = y_res_start_rc + actions[rc]["res_keys"].index(val) * (DATA_H + H_NODE_GAP) + DATA_H / 2
        fx = strip_col_cx[s_rc][local_rc]
        gt_ic = strip_graph_top[s_ic]
        y_to  = gt_ic + actions[ic]["in_keys"].index(val) * (DATA_H + H_NODE_GAP) + DATA_H / 2
        tx = strip_col_cx[s_ic][local_ic]
        gap_y = gt_ic - H_STRIP_GAP / 2
        parts.append(
            f'<path class="edge" data-val="{esc(val)}" d="M{fx:.1f},{y_from:.1f} L{fx:.1f},{gap_y:.1f} '
            f'L{tx:.1f},{gap_y:.1f} L{tx:.1f},{y_to:.1f}" '
            f'fill="none" stroke="{color}" stroke-width="1.5" stroke-dasharray="5 3" '
            f'marker-end="url(#{mid})"/>')
        parts.append(f'<text x="{(fx+tx)/2:.1f}" y="{gap_y - 4:.1f}" text-anchor="middle" '
                     f'font-family="{FONT_MONO}" font-size="10" fill="{color}">{esc(val)}</text>')

    for val, rc, ic in non_adj_links:
        color  = meta[val]["colors"][0]; mid = safe_marker_id(val)
        slot   = lane_slots[(val, rc, ic)]
        s_rc, local_rc = find_strip(rc); s_ic, local_ic = find_strip(ic)
        gt_rc = strip_graph_top[s_rc]
        _, _, y_res_start_rc = h_col_layout(actions[rc], gt_rc)
        res_idx   = actions[rc]["res_keys"].index(val)
        y_src_top = y_res_start_rc + res_idx * (DATA_H + H_NODE_GAP)
        fx = strip_col_cx[s_rc][local_rc]
        gt_ic = strip_graph_top[s_ic]
        inp_idx   = actions[ic]["in_keys"].index(val)
        y_dst_mid = gt_ic + inp_idx * (DATA_H + H_NODE_GAP) + DATA_H / 2
        tx = strip_col_cx[s_ic][local_ic]
        x_left = lane_offset - (slot + 1) * H_LANE_H + H_LANE_H // 2
        parts.append(
            f'<path class="edge" data-val="{esc(val)}" d="M{fx:.1f},{y_src_top:.1f} L{x_left:.1f},{y_src_top:.1f} '
            f'L{x_left:.1f},{y_dst_mid:.1f} L{tx - box_width(meta[val])/2:.1f},{y_dst_mid:.1f}" '
            f'fill="none" stroke="{color}" stroke-width="1.2" stroke-dasharray="6 3" '
            f'marker-end="url(#{mid})"/>')
        mid_y = (y_src_top + y_dst_mid) / 2
        parts.append(f'<text x="{x_left - 3:.1f}" y="{mid_y:.1f}" text-anchor="end" '
                     f'font-family="{FONT_MONO}" font-size="10" fill="{color}">{esc(val)}</text>')

    for s, idxs in enumerate(strips):
        gt = strip_graph_top[s]
        for local_i, gi in enumerate(idxs):
            a = actions[gi]
            x = strip_col_cx[s][local_i]
            ca = f'class="conn" data-act="{gi}"'
            inputs_h, y_act_mid, y_res_start = h_col_layout(a, gt)
            parts.append(f'<line {ca} x1="{x:.1f}" y1="{gt+inputs_h:.1f}" '
                         f'x2="{x:.1f}" y2="{y_act_mid-ACT_RY-2:.1f}" '
                         f'stroke="{t["conn"]}" stroke-width="1" marker-end="url(#ar)"/>')
            parts.append(f'<line {ca} x1="{x:.1f}" y1="{y_act_mid+ACT_RY:.1f}" '
                         f'x2="{x:.1f}" y2="{y_res_start-2:.1f}" '
                         f'stroke="{t["conn"]}" stroke-width="1" marker-end="url(#ar)"/>')
            for j, k in enumerate(a["in_keys"]):
                y = gt + j * (DATA_H + H_NODE_GAP)
                parts.append(data_box(x, y, meta[k], theme, extra_attr=f'data-act="{gi}"'))
            parts.append(draw_action_ellipse(x, y_act_mid, a["action"], theme, step=gi + 1))
            for j, k in enumerate(a["res_keys"]):
                y = y_res_start + j * (DATA_H + H_NODE_GAP)
                parts.append(data_box(x, y, meta[k], theme, extra_attr=f'data-act="{gi}"'))

    leg, _ = build_legend(meta, theme, H_PAD_X, svg_h - 12, svg_w)
    parts.extend(leg)
    return svg_w, svg_h, parts


# ── GRAPH (deduplicated) layout ───────────────────────────────────────────────

def _step_tracks(actions, order_keys, group="consumer"):
    """Ordered sequence of tracks, by STEP. Each track is ('act', i) or
    ('val', [keys]); every value appears exactly once.

    group="consumer": a value sits just before the step that first consumes it
        (tight timeline — used by the horizontal graph).
    group="producer": a value sits just after the step that produces it, so an
        action's whole output set lands on one level right below it and its
        entry inputs on one level right above it (used by the tree)."""
    placed, tracks, n = set(), [], len(actions)
    produced = set()
    for a in actions:
        produced.update(a["res_keys"])
    for i, a in enumerate(actions):
        if group == "producer":
            ni = [k for k in a["in_keys"] if k not in produced and k not in placed]
        else:
            ni = [k for k in a["in_keys"] if k not in placed]
        for k in ni:
            placed.add(k)
        if ni:
            tracks.append(("val", ni))
        tracks.append(("act", i))
        rr = []
        for k in a["res_keys"]:
            keep = (k not in placed and k not in rr)
            if group == "consumer":
                keep = keep and not any(k in actions[j]["in_keys"] for j in range(i + 1, n))
            if keep:
                rr.append(k)
        for k in rr:
            placed.add(k)
        if rr:
            tracks.append(("val", rr))
    leftover = [k for k in order_keys if k not in placed]
    if leftover:
        tracks.append(("val", leftover))
    return tracks

def _dag_edges(actions):
    edges = []
    for i, a in enumerate(actions):
        an = f"a:{i}"
        for k in a["in_keys"]:
            edges.append((f"v:{k}", an, k))
        for k in a["res_keys"]:
            if k not in a["in_keys"]:
                edges.append((an, f"v:{k}", k))
    return edges

def _barycentre(tracks_items, pos, nbr, horizontal):
    """A few sweeps reordering within each track by neighbour mean position."""
    for sweep in range(6):
        seq = range(len(tracks_items)) if sweep % 2 == 0 else range(len(tracks_items) - 1, -1, -1)
        for ti in seq:
            ids = tracks_items[ti]
            if len(ids) > 1:
                ids.sort(key=lambda nid: (
                    sum(pos[m] for m in nbr.get(nid, []) if m in pos) /
                    max(1, len([m for m in nbr.get(nid, []) if m in pos]))
                    if any(m in pos for m in nbr.get(nid, [])) else pos.get(nid, 0)))
                tracks_items[ti] = ids
        yield                      # caller repacks positions after each full sweep

def generate_graph(actions, meta, theme):
    """Deduplicated and STEP-ORDERED left-to-right: every value drawn once, a
    later step always to the right of an earlier one. Long reuse edges route
    through a top gutter so they never cross the trunk."""
    t = THEMES[theme]
    order_keys = list(meta)
    tracks = _step_tracks(actions, order_keys)
    GAP_Y, COL_GAP, LANE = 14, 66, H_LANE_H

    col_items = [[f"a:{tr[1]}"] if tr[0] == "act" else [f"v:{k}" for k in tr[1]] for tr in tracks]
    def is_act(nid): return nid[0] == "a"
    def nw(nid): return action_rx(actions[int(nid[2:])]["action"]["label"]) * 2 if is_act(nid) \
        else box_width(meta[nid[2:]])
    def nh(nid): return ACT_RY * 2 if is_act(nid) else DATA_H
    colof = {}
    for ci, ids in enumerate(col_items):
        for nid in ids:
            colof[nid] = ci

    edges = _dag_edges(actions)
    longs = [(e, colof[e[0]], colof[e[1]]) for e in edges if colof[e[1]] - colof[e[0]] >= 2]
    lane_map, num_lanes = assign_interval_lanes(longs)
    top_gutter = num_lanes * LANE + (12 if num_lanes else 0)

    nbr = {}
    for u, v, _val in edges:
        nbr.setdefault(u, []).append(v); nbr.setdefault(v, []).append(u)

    col_x, x = [], G_PAD
    for ids in col_items:
        w = max(nw(i) for i in ids); col_x.append(x + w / 2); x += w + COL_GAP
    svg_w = int(x - COL_GAP + G_PAD)
    cx = {nid: col_x[colof[nid]] for nid in colof}

    graph_top = G_PAD + 10 + top_gutter
    col_h = [sum(nh(i) for i in ids) + GAP_Y * (len(ids) - 1) for ids in col_items]
    max_h = max(col_h) if col_h else 100
    ypos = {}
    def layout_y():
        for ci, ids in enumerate(col_items):
            y = graph_top + (max_h - col_h[ci]) / 2
            for nid in ids:
                ypos[nid] = y + nh(nid) / 2; y += nh(nid) + GAP_Y
    layout_y()
    for _ in _barycentre(col_items, ypos, nbr, horizontal=True):
        layout_y()
    svg_h = int(graph_top + max_h + G_PAD + 26)

    defs = ["<defs>", goal_glow_filter(), arrow_marker("ar", t["conn"])]
    seen_m = set()
    for _u, _v, val in edges:
        mid = safe_marker_id(val)
        if mid not in seen_m:
            defs.append(arrow_marker(mid, meta[val]["colors"][0])); seen_m.add(mid)
    defs.append("</defs>")
    parts = defs[:]

    for e in edges:
        u, v, val = e; color = meta[val]["colors"][0]; mid = safe_marker_id(val)
        if colof[v] - colof[u] >= 2:                       # long -> top gutter
            lane = lane_map[(e, colof[u], colof[v])]
            ly = G_PAD + 10 + lane * LANE + LANE / 2
            x1, yt = cx[u], ypos[u] - nh(u) / 2
            x2, yb = cx[v], ypos[v] - nh(v) / 2 - 4
            parts.append(
                f'<path class="edge" data-val="{esc(val)}" data-u="{esc(u)}" data-v="{esc(v)}" '
                f'd="M{x1:.1f},{yt:.1f} L{x1:.1f},{ly+6:.1f} Q{x1:.1f},{ly:.1f} {x1+6:.1f},{ly:.1f} '
                f'L{x2-6:.1f},{ly:.1f} Q{x2:.1f},{ly:.1f} {x2:.1f},{ly+6:.1f} L{x2:.1f},{yb:.1f}" '
                f'fill="none" stroke="{color}" stroke-width="1.2" stroke-dasharray="6 3" '
                f'marker-end="url(#{mid})"/>')
            parts.append(f'<text x="{(x1+x2)/2:.1f}" y="{ly-3:.1f}" text-anchor="middle" '
                         f'font-family="{FONT_MONO}" font-size="9" fill="{color}">{esc(val)}</text>')
        else:                                              # short -> direct
            x1, y1 = cx[u] + nw(u) / 2, ypos[u]
            x2, y2 = cx[v] - nw(v) / 2 - 4, ypos[v]
            mx = (x1 + x2) / 2
            parts.append(
                f'<path class="edge" data-val="{esc(val)}" data-u="{esc(u)}" data-v="{esc(v)}" '
                f'd="M{x1:.1f},{y1:.1f} C{mx:.1f},{y1:.1f} {mx:.1f},{y2:.1f} {x2:.1f},{y2:.1f}" '
                f'fill="none" stroke="{color}" stroke-width="1.5" marker-end="url(#{mid})"/>')

    for i, a in enumerate(actions):
        an = f"a:{i}"
        parts.append(draw_action_ellipse(cx[an], ypos[an], a["action"], theme, step=i + 1))
    for ids in col_items:
        for nid in ids:
            if not is_act(nid):
                parts.append(data_box(cx[nid], ypos[nid] - DATA_H / 2, meta[nid[2:]], theme))

    leg, _ = build_legend(meta, theme, G_PAD, svg_h - 12, svg_w)
    parts.extend(leg)
    return svg_w, svg_h, parts


# ── TREE (compact vertical) layout ────────────────────────────────────────────

def _layered_dag(actions):
    """Shared builder: unique value nodes + action nodes, longest-path layers,
    barycenter ordering. Orientation-agnostic."""
    succ, pred, nodes = {}, {}, set()

    def add_edge(u, v, val):
        nodes.add(u); nodes.add(v)
        succ.setdefault(u, []).append((v, val))
        pred.setdefault(v, []).append((u, val))

    for i, a in enumerate(actions):
        an = f"a:{i}"; nodes.add(an); ins = set(a["in_keys"])
        for k in a["in_keys"]:
            add_edge(f"v:{k}", an, k)
        for k in a["res_keys"]:
            if k in ins:
                continue
            add_edge(an, f"v:{k}", k)

    layer = {n: 0 for n in nodes}
    for _ in range(len(nodes) + 1):
        changed = False
        for u in nodes:
            for v, _val in succ.get(u, []):
                if layer[v] < layer[u] + 1:
                    layer[v] = layer[u] + 1; changed = True
        if not changed:
            break

    layers = {}
    for n in nodes:
        layers.setdefault(layer[n], []).append(n)
    max_layer = max(layers) if layers else 0
    order = {L: sorted(layers[L]) for L in layers}
    pos = {}
    def reindex():
        for L in order:
            for idx, n in enumerate(order[L]):
                pos[n] = idx
    reindex()
    for _ in range(6):
        for L in range(1, max_layer + 1):
            if L not in order:
                continue
            order[L].sort(key=lambda n: (
                sum(pos[u] for u, _ in pred.get(n, []) if u in pos) /
                max(1, len([u for u, _ in pred.get(n, []) if u in pos]))
                if pred.get(n) else pos.get(n, 0)))
            for idx, n in enumerate(order[L]):
                pos[n] = idx
        reindex()
    return nodes, succ, pred, layer, max_layer, order

def generate_tree(actions, meta, theme):
    """Compact top-down tree ordered by STEP: a later step is never above an
    earlier one, every value is drawn once, and long reuse edges route down a
    left gutter instead of crossing the trunk."""
    t = THEMES[theme]
    order_keys = list(meta)
    tracks = _step_tracks(actions, order_keys, group="producer")
    GAP_X, GAP_Y, LANE = 18, 24, 16

    row_items = [[f"a:{tr[1]}"] if tr[0] == "act" else [f"v:{k}" for k in tr[1]] for tr in tracks]
    def is_act(nid): return nid[0] == "a"
    def nw(nid): return action_rx(actions[int(nid[2:])]["action"]["label"]) * 2 if is_act(nid) \
        else box_width(meta[nid[2:]])
    def nh(nid): return ACT_RY * 2 if is_act(nid) else DATA_H
    rowof = {}
    for ri, ids in enumerate(row_items):
        for nid in ids:
            rowof[nid] = ri

    edges = _dag_edges(actions)
    longs = [(e, rowof[e[0]], rowof[e[1]]) for e in edges if rowof[e[1]] - rowof[e[0]] >= 2]
    lane_map, num_lanes = assign_interval_lanes(longs)
    left_gutter = num_lanes * LANE + (12 if num_lanes else 0)

    nbr = {}
    for u, v, _val in edges:
        nbr.setdefault(u, []).append(v); nbr.setdefault(v, []).append(u)

    row_y, y = [], G_PAD + 10
    for ids in row_items:
        h = max(nh(x) for x in ids)
        row_y.append(y + h / 2); y += h + GAP_Y
    svg_h = int(y - GAP_Y + G_PAD + 30)

    pad_left = G_PAD + left_gutter
    row_w = [sum(nw(x) for x in ids) + GAP_X * (len(ids) - 1) for ids in row_items]
    max_w = max(row_w) if row_w else 200
    svg_w = int(pad_left + max_w + G_PAD)

    cx = {}
    def pack(ri, ids):
        x = pad_left + (max_w - (sum(nw(i) for i in ids) + GAP_X * (len(ids) - 1))) / 2
        for nid in ids:
            w = nw(nid); cx[nid] = x + w / 2; x += w + GAP_X
    for ri, ids in enumerate(row_items):
        pack(ri, ids)
    for _ in _barycentre(row_items, cx, nbr, horizontal=False):
        for ri, ids in enumerate(row_items):
            pack(ri, ids)
    ypos = {nid: row_y[rowof[nid]] for nid in rowof}

    defs = ["<defs>", goal_glow_filter(), arrow_marker("ar", t["conn"])]
    seen_m = set()
    for _u, _v, val in edges:
        mid = safe_marker_id(val)
        if mid not in seen_m:
            defs.append(arrow_marker(mid, meta[val]["colors"][0])); seen_m.add(mid)
    defs.append("</defs>")
    parts = defs[:]

    for e in edges:
        u, v, val = e; color = meta[val]["colors"][0]; mid = safe_marker_id(val)
        if rowof[v] - rowof[u] >= 2:                       # long -> left gutter
            lane = lane_map[(e, rowof[u], rowof[v])]
            lx = G_PAD + lane * LANE + LANE / 2
            x1, y1 = cx[u] - nw(u) / 2, ypos[u]
            x2, y2 = cx[v] - nw(v) / 2 - 4, ypos[v]
            parts.append(
                f'<path class="edge" data-val="{esc(val)}" data-u="{esc(u)}" data-v="{esc(v)}" '
                f'd="M{x1:.1f},{y1:.1f} L{lx+6:.1f},{y1:.1f} Q{lx:.1f},{y1:.1f} {lx:.1f},{y1+6:.1f} '
                f'L{lx:.1f},{y2-6:.1f} Q{lx:.1f},{y2:.1f} {lx+6:.1f},{y2:.1f} L{x2:.1f},{y2:.1f}" '
                f'fill="none" stroke="{color}" stroke-width="1.2" stroke-dasharray="6 3" '
                f'marker-end="url(#{mid})"/>')
        else:                                              # short -> direct
            x1, y1 = cx[u], ypos[u] + nh(u) / 2
            x2, y2 = cx[v], ypos[v] - nh(v) / 2 - 4
            my = (y1 + y2) / 2
            parts.append(
                f'<path class="edge" data-val="{esc(val)}" data-u="{esc(u)}" data-v="{esc(v)}" '
                f'd="M{x1:.1f},{y1:.1f} C{x1:.1f},{my:.1f} {x2:.1f},{my:.1f} {x2:.1f},{y2:.1f}" '
                f'fill="none" stroke="{color}" stroke-width="1.5" marker-end="url(#{mid})"/>')

    for i, a in enumerate(actions):
        an = f"a:{i}"
        parts.append(draw_action_ellipse(cx[an], ypos[an], a["action"], theme, step=i + 1))
    for ids in row_items:
        for nid in ids:
            if not is_act(nid):
                parts.append(data_box(cx[nid], ypos[nid] - DATA_H / 2, meta[nid[2:]], theme))

    leg, _ = build_legend(meta, theme, G_PAD, svg_h - 12, svg_w)
    parts.extend(leg)
    return svg_w, svg_h, parts


# ── SVG wrapper ───────────────────────────────────────────────────────────────

def wrap_svg(svg_w, svg_h, parts, theme, interactive=True):
    t = THEMES[theme]
    extra = ""
    if interactive:
        style, script = interactive_defs(theme)
        extra = style
        tail = script
    else:
        tail = ""
    return (f'<svg width="{svg_w}" height="{svg_h}" viewBox="0 0 {svg_w} {svg_h}" '
            f'xmlns="http://www.w3.org/2000/svg" style="background:{t["bg"]}">\n'
            f'{extra}'
            f'<rect width="{svg_w}" height="{svg_h}" fill="{t["bg"]}"/>\n'
            + "\n".join(parts) + f"\n{tail}\n</svg>")


# ── markdown ───────────────────────────────────────────────────────────────────

def generate_markdown(actions, meta, order, layouts_files):
    def disp_list(keys):
        return ", ".join(meta[k]["key"] for k in keys)

    w_inputs = max(len("inputs"),  max(len(disp_list(a["in_keys"]))  for a in actions))
    w_action = max(len("action"),  max(len(a["action"]["label"])     for a in actions))
    w_results= max(len("results"), max(len(disp_list(a["res_keys"])) for a in actions))

    header = f"| # | {'inputs'.ljust(w_inputs)} | {'action'.ljust(w_action)} | {'results'.ljust(w_results)} |"
    sep    = f"|---|{'-'*(w_inputs+2)}|{'-'*(w_action+2)}|{'-'*(w_results+2)}|"
    rows = []
    for i, a in enumerate(actions, 1):
        act = a["action"]["label"] + (" (failed)" if a["action"]["failed"] else "")
        rows.append(f"| {i} | {disp_list(a['in_keys']).ljust(w_inputs)} | "
                    f"{act.ljust(w_action)} | {disp_list(a['res_keys']).ljust(w_results)} |")

    graph_sections = [f"### {layout.capitalize()}\n\n![]({fn})" for layout, fn in layouts_files]

    entries = [meta[k]["key"] for k in order if meta[k]["is_entry"]]
    goals   = [meta[k]["key"] for k in order if meta[k]["is_goal"]]
    deads   = [meta[k]["key"] for k in order if meta[k]["dead_end"]]
    fails   = [f"{i+1}. {a['action']['label']}" for i, a in enumerate(actions) if a["action"]["failed"]]

    obs = ["## Observations", ""]
    obs.append(f"- **Entry points:** {', '.join(entries) if entries else '—'}")
    obs.append(f"- **Objective(s):** {', '.join(goals) if goals else '—'}")
    obs.append(f"- **Dead ends:** {', '.join(deads) if deads else '—'}")
    obs.append(f"- **Failed attempts:** {', '.join(fails) if fails else '—'}")

    return "\n".join([
        "# Pentest Graph", "",
        f"**Actions:** {len(actions)}", "",
        "## Graphs", "",
        "\n\n".join(graph_sections), "",
        *obs, "",
        "## Actions", "",
        header, sep, *rows, "",
    ])


# ── writeup ───────────────────────────────────────────────────────────────────

def _narrative(a):
    ins = ", ".join(f"`{k}`" for k in a["in_keys"]) or "the prior findings"
    res = ", ".join(f"`{k}`" for k in a["res_keys"])
    act = a["action"]["label"]
    if a["action"]["failed"]:
        return (f"Attempted **{act}** using {ins}. The attempt was unsuccessful "
                f"and yielded no usable access — recorded here as a tried-and-failed "
                f"branch of the chain.")
    return f"Starting from {ins}, performed **{act}**, which produced {res}."

def build_writeup(actions, meta, order, title):
    entries = [meta[k]["key"] for k in order if meta[k]["is_entry"]]
    goals   = [meta[k]["key"] for k in order if meta[k]["is_goal"]]
    deads   = [meta[k]["key"] for k in order if meta[k]["dead_end"]]

    md = [f"# {title} — Attack Chain Writeup", "",
          "_Generated by wyrmgaze. Fill in the Notes under each step with commands, "
          "output, and screenshots._", "",
          "## Summary", "",
          f"- **Entry point(s):** {', '.join(entries) if entries else '—'}",
          f"- **Objective(s):** {', '.join(goals) if goals else '—'}",
          f"- **Dead ends:** {', '.join(deads) if deads else '—'}",
          f"- **Steps:** {len(actions)}", "",
          "## Attack path", ""]
    for i, a in enumerate(actions, 1):
        arrow = " ✗" if a["action"]["failed"] else ""
        md.append(f"{i}. **{a['action']['label']}**{arrow}: "
                  f"{', '.join(a['in_keys'])} → {', '.join(a['res_keys'])}")
    md += ["", "## Steps", ""]

    # Each step is a real Markdown block — written once, used both for the
    # standalone writeup file and (rendered client-side) for the viewer panel.
    sections_md = []
    for i, a in enumerate(actions, 1):
        tag = " (failed)" if a["action"]["failed"] else ""
        sec = [
            f"### Step {i}: {a['action']['label']}{tag}",
            "",
            f"**Inputs:** {', '.join('`'+k+'`' for k in a['in_keys'])}  ",
            f"**Results:** {', '.join('`'+k+'`' for k in a['res_keys'])}",
            "",
            _narrative(a),
            "",
            "> _Notes: add the exact command, tooling, and output here._",
        ]
        section = "\n".join(sec)
        sections_md.append(section)
        md.append(section)
        md.append("")

    md += ["## Observations", "",
           f"- **Entry points:** {', '.join(entries) if entries else '—'}",
           f"- **Objective(s):** {', '.join(goals) if goals else '—'}",
           f"- **Dead ends (unexplored leads):** {', '.join(deads) if deads else '—'}", ""]
    return {"markdown": "\n".join(md), "sections": sections_md}


# ── interactive HTML ────────────────────────────────────────────────────────────

def _prefix_svg_ids(svg, prefix):
    """Namespace all id="" and url(#) references so several SVGs can share one
    HTML document without id collisions (markers, filters)."""
    svg = re.sub(r'id="([^"]+)"', lambda m: f'id="{prefix}{m.group(1)}"', svg)
    svg = re.sub(r'url\(#([^)"\']+)\)', lambda m: f'url(#{prefix}{m.group(1)})', svg)
    return svg

def build_graph_data(actions, meta, order):
    adj, radj = {}, {}
    for a in actions:
        for iv in a["in_keys"]:
            for rv in a["res_keys"]:
                if rv == iv:
                    continue
                adj.setdefault(iv, [])
                radj.setdefault(rv, [])
                if rv not in adj[iv]:
                    adj[iv].append(rv)
                if iv not in radj[rv]:
                    radj[rv].append(iv)
    acts = [{"in": a["in_keys"], "res": a["res_keys"],
             "label": a["action"]["label"], "failed": a["action"]["failed"]}
            for a in actions]
    vals = {k: {"display": meta[k]["key"], "type": meta[k]["vtype"] or "",
                "entry": meta[k]["is_entry"], "goal": meta[k]["is_goal"],
                "dead": meta[k]["dead_end"]} for k in order}
    return {"adj": adj, "radj": radj, "actions": acts, "values": vals}

def generate_html(actions, meta, order, chosen, theme, title, writeup):
    t = THEMES[theme]
    panes, tabs = [], []
    for i, layout in enumerate(chosen):
        svg_w, svg_h, parts = GENERATORS[layout](actions, meta, theme)
        svg = wrap_svg(svg_w, svg_h, parts, theme, interactive=False)
        svg = _prefix_svg_ids(svg, f"{layout}_")
        active = " active" if i == 0 else ""
        tabs.append(f'<button class="tab{active}" data-pane="{layout}">{layout}</button>')
        panes.append(
            f'<div class="pane{active}" data-layout="{layout}" '
            f'data-w="{svg_w}" data-h="{svg_h}"><div class="viewport">{svg}</div></div>')

    graph = build_graph_data(actions, meta, order)
    data_json = json.dumps(graph, ensure_ascii=False)
    steps_json = json.dumps(writeup["sections"], ensure_ascii=False)

    css = ("""
*{box-sizing:border-box}
html,body{margin:0;height:100%;font-family:__FONT__;background:__BG__;color:__TEXT__}
header{display:flex;flex-wrap:wrap;gap:10px;align-items:center;padding:10px 16px;
  border-bottom:1px solid __CONN__;position:sticky;top:0;background:__BG__;z-index:5}
h1{font-size:15px;margin:0 14px 0 0;font-weight:600;letter-spacing:.3px}
.tabs{display:flex;gap:4px;flex-wrap:wrap}
.tab{background:transparent;color:__TEXT__;border:1px solid __CONN__;border-radius:6px;
  padding:5px 12px;font-size:12px;cursor:pointer;text-transform:capitalize;opacity:.7}
.tab:hover{opacity:1}
.tab.active{background:__ACT__;color:#fff;border-color:__ACT__;opacity:1}
.spacer{flex:1}
#search{background:transparent;color:__TEXT__;border:1px solid __CONN__;border-radius:6px;
  padding:6px 10px;font-size:12px;min-width:170px;font-family:__MONO__}
.btn{background:transparent;color:__TEXT__;border:1px solid __CONN__;border-radius:6px;
  padding:6px 10px;font-size:12px;cursor:pointer}
.btn:hover{border-color:__ACT__}
.hint{font-size:11px;opacity:.55;margin-left:4px}
#stage{height:calc(100% - 52px);display:flex}
#stage.side{flex-direction:row}
#stage.bottom{flex-direction:column}
#graphwrap{flex:1 1 auto;position:relative;min-width:0;min-height:0}
.pane{display:none;position:absolute;inset:0}
.pane.active{display:block}
.viewport{width:100%;height:100%;overflow:hidden;cursor:grab}
.viewport.grabbing{cursor:grabbing}
.viewport svg{transform-origin:0 0;user-select:none}
/* perf: no transitions / filters on nodes; plain opacity toggles only */
.node{cursor:pointer}
.edge{opacity:.82}
svg.dimmed .node{opacity:.34}
svg.dimmed .node.hl{opacity:1}
svg.dimmed .edge{opacity:.2}
svg.dimmed .edge.hl{opacity:.95}
svg.dimmed .conn{opacity:.18}
svg.dimmed .conn.hl{opacity:.95}
.node.hl rect{stroke-width:2.6}
#resizer{display:none;flex:0 0 7px;background:transparent;z-index:4}
#stage.side #resizer{cursor:col-resize}
#stage.bottom #resizer{cursor:row-resize}
#resizer::after{content:"";display:block;background:__CONN__;opacity:.4;border-radius:3px}
#stage.side #resizer::after{width:3px;height:40px;margin:40vh auto}
#stage.bottom #resizer::after{height:3px;width:40px;margin:2px auto}
#resizer:hover::after{opacity:1;background:__ACT__}
#writeup{flex:0 0 0;width:0;height:0;overflow:auto;background:__STRIP__}
#stage.side #writeup.open{border-left:1px solid __CONN__}
#stage.bottom #writeup.open{border-top:1px solid __CONN__}
.wpad{padding:16px 18px}
.wempty{opacity:.5;font-size:13px}
#writeup>.wpad>h2{font-size:13px;text-transform:uppercase;letter-spacing:.6px;opacity:.6;margin:0 0 10px}
.wclose{float:right;cursor:pointer;opacity:.6;border:none;background:none;color:__TEXT__;font-size:16px}
/* rendered markdown */
#wbody h1,#wbody h2,#wbody h3,#wbody h4{margin:14px 0 8px;line-height:1.3}
#wbody h1{font-size:18px}#wbody h2{font-size:16px;text-transform:none;letter-spacing:0;opacity:1}
#wbody h3{font-size:15px}#wbody h4{font-size:13px}
#wbody p{font-size:13px;line-height:1.6;margin:10px 0}
#wbody ul,#wbody ol{font-size:13px;line-height:1.6;margin:8px 0;padding-left:20px}
#wbody li{margin:3px 0}
#wbody a{color:__ACT__}
#wbody img{max-width:100%;height:auto;border-radius:6px;margin:8px 0;display:block}
#wbody hr{border:none;border-top:1px solid __CONN__;margin:14px 0}
#wbody code{font-family:__MONO__;font-size:12px;background:__BG__;border:1px solid __CONN__;
  border-radius:4px;padding:1px 5px}
#wbody pre{background:__BG__;border:1px solid __CONN__;border-radius:8px;padding:10px 12px;
  overflow:auto;margin:10px 0}
#wbody pre code{border:none;padding:0;background:none;font-size:12px;line-height:1.5;white-space:pre}
#wbody blockquote{margin:10px 0;padding:8px 12px;border-left:3px solid __ACT__;
  background:__BG__;font-size:12px;opacity:.85;border-radius:0 6px 6px 0}
#wbody blockquote p{margin:0}
.wnav{display:flex;gap:8px;margin-top:18px}
.wnav button{flex:1}
"""
        .replace("__FONT__", FONT).replace("__MONO__", FONT_MONO)
        .replace("__BG__", t["bg"]).replace("__TEXT__", t["text"])
        .replace("__CONN__", t["conn"]).replace("__ACT__", t["act_fill"])
        .replace("__STRIP__", t["strip"]))

    js = (r"""
const DATA = __DATA__;
const STEPS = __STEPS__;
const panes = [...document.querySelectorAll('.pane')];
const BOTTOM = new Set(['horizontal','graph']);   // panel goes under these; beside the rest
let sel = null;          // current {keys:Set, acts:Set}
let curStep = -1;

function activePane(){return document.querySelector('.pane.active');}
function activeLayout(){const p=activePane();return p?p.dataset.layout:'';}
const stage=document.getElementById('stage');
const wrap=document.getElementById('writeup');
const rez=document.getElementById('resizer');
let psize={side:360,bottom:0};   // px; bottom 0 => default 46% of stage height
function isBottom(){return stage.classList.contains('bottom');}
function applyPanelSize(){
  const open=wrap.classList.contains('open');
  if(!open){wrap.style.flexBasis='0px';wrap.style.width='0';wrap.style.height='0';
    rez.style.display='none';return;}
  rez.style.display='block';
  if(isBottom()){const h=psize.bottom||Math.round(stage.clientHeight*0.46);
    wrap.style.flexBasis=h+'px';wrap.style.height=h+'px';wrap.style.width='auto';}
  else{wrap.style.flexBasis=psize.side+'px';wrap.style.width=psize.side+'px';wrap.style.height='auto';}
}
function setMode(layout){stage.classList.remove('side','bottom');
  stage.classList.add(BOTTOM.has(layout)?'bottom':'side');applyPanelSize();}
// drag the divider to resize the preview; size persists across pan/zoom/steps
rez.addEventListener('mousedown',e=>{e.preventDefault();
  function mv(ev){const r=stage.getBoundingClientRect();
    if(isBottom()){psize.bottom=Math.max(140,Math.min(r.height-120,r.bottom-ev.clientY));}
    else{psize.side=Math.max(240,Math.min(r.width-220,r.right-ev.clientX));}
    applyPanelSize();fit(activePane());}
  function up(){window.removeEventListener('mousemove',mv);window.removeEventListener('mouseup',up);}
  window.addEventListener('mousemove',mv);window.addEventListener('mouseup',up);});

// ----- pan + zoom -----
function setupPanZoom(pane){
  const vp=pane.querySelector('.viewport'), svg=pane.querySelector('svg');
  let scale=1,tx=0,ty=0,drag=false,sx=0,sy=0,moved=false;
  function apply(){svg.style.transform='translate('+tx+'px,'+ty+'px) scale('+scale+')';}
  pane._fit=function(){const bw=vp.clientWidth,w=+pane.dataset.w;
    scale=Math.min(1,(bw-40)/w);tx=20;ty=20;apply();};
  vp.addEventListener('wheel',e=>{e.preventDefault();
    const r=vp.getBoundingClientRect(),mx=e.clientX-r.left,my=e.clientY-r.top;
    const f=e.deltaY<0?1.12:1/1.12,ns=Math.min(8,Math.max(0.08,scale*f));
    tx=mx-(mx-tx)*(ns/scale);ty=my-(my-ty)*(ns/scale);scale=ns;apply();},{passive:false});
  vp.addEventListener('mousedown',e=>{if(e.target.closest('.node'))return;
    drag=true;moved=false;sx=e.clientX-tx;sy=e.clientY-ty;vp.classList.add('grabbing');
    window.addEventListener('mousemove',move);window.addEventListener('mouseup',up);});
  function move(e){if(Math.abs(e.clientX-tx-sx)+Math.abs(e.clientY-ty-sy)>3)moved=true;
    tx=e.clientX-sx;ty=e.clientY-sy;apply();}
  function up(){drag=false;vp.classList.remove('grabbing');
    window.removeEventListener('mousemove',move);window.removeEventListener('mouseup',up);
    if(!moved)clearAll();}   // a real click on empty space clears; a drag does NOT
}
function fit(pane){if(pane&&pane._fit)pane._fit();}
panes.forEach(setupPanZoom);

// ----- tabs -----
document.querySelectorAll('.tab').forEach(tab=>{
  tab.addEventListener('click',()=>{
    document.querySelectorAll('.tab').forEach(t=>t.classList.remove('active'));
    panes.forEach(p=>{p.classList.remove('active');
      const s=p.querySelector('svg');s.classList.remove('dimmed');
      p.querySelectorAll('.hl').forEach(n=>n.classList.remove('hl'));});
    tab.classList.add('active');
    activePaneSet(tab.dataset.pane);
  });
});
function activePaneSet(layout){
  const p=document.querySelector('.pane[data-layout="'+layout+'"]');
  p.classList.add('active');setMode(layout);fit(p);paint();  // re-apply selection to new pane
}

// ----- chain maths -----
function chain(key){const seen=new Set([key]);
  (function d(k){(DATA.adj[k]||[]).forEach(n=>{if(!seen.has(n)){seen.add(n);d(n);}});})(key);
  (function u(k){(DATA.radj[k]||[]).forEach(n=>{if(!seen.has(n)){seen.add(n);u(n);}});})(key);
  return seen;}
function actsOnChain(set){const on=new Set();
  DATA.actions.forEach((a,i)=>{if(a.in.some(x=>set.has(x))&&a.res.some(x=>set.has(x)))on.add(i);});
  return on;}

// paint only the ACTIVE pane (big perf win vs touching every pane)
function paint(){
  const pane=activePane();if(!pane)return;const svg=pane.querySelector('svg');
  if(!sel){svg.classList.remove('dimmed');
    pane.querySelectorAll('.hl').forEach(n=>n.classList.remove('hl'));return;}
  svg.classList.add('dimmed');
  pane.querySelectorAll('.node').forEach(n=>{
    const v=n.getAttribute('data-val'),a=n.getAttribute('data-act');
    const on=(v&&sel.keys.has(v))||(a!==null&&sel.acts.has(+a));
    if(on)n.classList.add('hl');else n.classList.remove('hl');});
  pane.querySelectorAll('.edge').forEach(el=>{
    const v=el.getAttribute('data-val');
    if(v&&sel.keys.has(v))el.classList.add('hl');else el.classList.remove('hl');});
  pane.querySelectorAll('.conn').forEach(el=>{
    const a=el.getAttribute('data-act');
    if(a!==null&&sel.acts.has(+a))el.classList.add('hl');else el.classList.remove('hl');});
}
function clearAll(){sel=null;curStep=-1;
  document.querySelectorAll('svg').forEach(s=>s.classList.remove('dimmed'));
  document.querySelectorAll('.hl').forEach(n=>n.classList.remove('hl'));
  const s=document.getElementById('search');if(s)s.value='';closeWriteup();}

// map a value/action to its writeup step
function stepForVal(v){
  for(let i=DATA.actions.length-1;i>=0;i--)if(DATA.actions[i].res.includes(v))return i;
  for(let i=0;i<DATA.actions.length;i++)if(DATA.actions[i].in.includes(v))return i;
  return -1;}

function selectVal(v){const set=chain(v);sel={keys:set,acts:actsOnChain(set)};paint();
  showStep(stepForVal(v));}
function selectAct(ai){const a=DATA.actions[ai];let set=new Set();
  a.in.concat(a.res).forEach(k=>chain(k).forEach(x=>set.add(x)));
  sel={keys:set,acts:actsOnChain(set)};paint();showStep(ai);}

// ----- minimal, dependency-free markdown renderer (headings, code, images,
//       lists, blockquotes, links, bold/italic/inline-code) -----
function mdInline(s){
  const codes=[];
  s=s.replace(/`([^`]+)`/g,(m,c)=>{codes.push('<code>'+c+'</code>');return '\u0001'+(codes.length-1)+'\u0001';});
  s=s.replace(/!\[([^\]]*)\]\(([^)]+)\)/g,'<img alt="$1" src="$2">');
  s=s.replace(/\[([^\]]+)\]\(([^)]+)\)/g,'<a href="$2" target="_blank" rel="noopener">$1</a>');
  s=s.replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>').replace(/__([^_]+)__/g,'<strong>$1</strong>');
  s=s.replace(/(^|[^*])\*([^*\s][^*]*?)\*/g,'$1<em>$2</em>');
  s=s.replace(/\u0001(\d+)\u0001/g,(m,i)=>codes[+i]);
  return s;
}
function mdToHtml(md){
  const esc=s=>s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  const blocks=[];
  md=md.replace(/```[^\n]*\n([\s\S]*?)```/g,(m,c)=>{
    blocks.push('<pre><code>'+esc(c.replace(/\n$/,''))+'</code></pre>');
    return '\u0000'+(blocks.length-1)+'\u0000';});
  let html='',list=null;
  const close=()=>{if(list){html+='</'+list+'>';list=null;}};
  for(let line of md.split('\n')){
    const ph=line.trim().match(/^\u0000(\d+)\u0000$/);
    if(ph){close();html+=blocks[+ph[1]];continue;}
    if(!line.trim()){close();continue;}
    let h=line.match(/^(#{1,6})\s+(.*)$/);
    if(h){close();const n=h[1].length;html+='<h'+n+'>'+mdInline(esc(h[2]))+'</h'+n+'>';continue;}
    if(/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)){close();html+='<hr>';continue;}
    let bq=line.match(/^>\s?(.*)$/);
    if(bq){close();html+='<blockquote><p>'+mdInline(esc(bq[1]))+'</p></blockquote>';continue;}
    let ol=line.match(/^\s*\d+\.\s+(.*)$/), ul=line.match(/^\s*[-*]\s+(.*)$/);
    if(ol){if(list!=='ol'){close();html+='<ol>';list='ol';}html+='<li>'+mdInline(esc(ol[1]))+'</li>';continue;}
    if(ul){if(list!=='ul'){close();html+='<ul>';list='ul';}html+='<li>'+mdInline(esc(ul[1]))+'</li>';continue;}
    close();html+='<p>'+mdInline(esc(line.replace(/ {2,}$/,'')))+'</p>';
  }
  close();return html;
}

// ----- writeup panel -----
const wbody=document.getElementById('wbody');
function showStep(i){
  if(i<0||i>=STEPS.length){return;}curStep=i;
  wbody.innerHTML=mdToHtml(STEPS[i])+
    '<div class="wnav"><button class="btn" id="wprev">← prev</button>'+
    '<button class="btn" id="wnext">next →</button></div>';
  wrap.classList.add('open');applyPanelSize();fit(activePane());
  document.getElementById('wprev').onclick=()=>gotoStep(curStep-1);
  document.getElementById('wnext').onclick=()=>gotoStep(curStep+1);
}
function gotoStep(i){if(i<0||i>=STEPS.length)return;
  const a=DATA.actions[i];let set=new Set();
  a.in.concat(a.res).forEach(k=>chain(k).forEach(x=>set.add(x)));
  sel={keys:set,acts:actsOnChain(set)};paint();showStep(i);}
function closeWriteup(){wrap.classList.remove('open');applyPanelSize();fit(activePane());}
document.getElementById('wclose').addEventListener('click',()=>{closeWriteup();});

// ----- interactions -----
document.addEventListener('click',e=>{const node=e.target.closest('.node');if(!node)return;
  const v=node.getAttribute('data-val');if(v){selectVal(v);return;}
  const ai=node.getAttribute('data-act');if(ai!==null)selectAct(+ai);});
document.getElementById('reset').addEventListener('click',clearAll);

// ----- hover a node to isolate its direct inputs/outputs, on every layout.
//       graph/tree: use edge endpoints (deduped). timeline layouts: an action
//       lights its whole column; a value lights every occurrence of it + links.
function nodeIdOf(el){
  if(el.classList.contains('act'))return 'a:'+el.getAttribute('data-act');
  const v=el.getAttribute('data-val');return v!==null?'v:'+v:null;}
function nodeById(pane,id){
  if(id.slice(0,2)==='a:')return pane.querySelector('[data-act="'+id.slice(2)+'"]');
  return [...pane.querySelectorAll('.node.val')].find(n=>n.getAttribute('data-val')===id.slice(2));}
function hoverEnter(el){
  const pane=activePane(),svg=pane.querySelector('svg');
  const dedup=['graph','tree'].includes(activeLayout());
  svg.classList.add('dimmed');
  pane.querySelectorAll('.hl').forEach(n=>n.classList.remove('hl'));
  if(dedup){
    const id=nodeIdOf(el);if(!id){svg.classList.remove('dimmed');return;}
    el.classList.add('hl');
    pane.querySelectorAll('.edge').forEach(ed=>{
      const u=ed.getAttribute('data-u'),v=ed.getAttribute('data-v');
      if(u===id||v===id){ed.classList.add('hl');
        const other=nodeById(pane,u===id?v:u);if(other)other.classList.add('hl');}});
  }else{
    const ai=el.getAttribute('data-act');
    if(el.classList.contains('act')&&ai!==null){      // hover action -> its column
      pane.querySelectorAll('[data-act="'+ai+'"]').forEach(n=>n.classList.add('hl'));
    }else{                                             // hover value -> its flow
      const v=el.getAttribute('data-val');if(v===null){svg.classList.remove('dimmed');return;}
      pane.querySelectorAll('[data-val]').forEach(n=>{
        if(n.getAttribute('data-val')===v)n.classList.add('hl');});
    }
  }
}
function hoverLeave(){paint();}
panes.forEach(p=>p.querySelectorAll('.node').forEach(n=>{
  n.addEventListener('mouseenter',()=>hoverEnter(n));
  n.addEventListener('mouseleave',hoverLeave);}));
document.addEventListener('keydown',e=>{if(e.key==='Escape')clearAll();
  if(curStep>=0&&e.key==='ArrowRight')gotoStep(curStep+1);
  if(curStep>=0&&e.key==='ArrowLeft')gotoStep(curStep-1);});

const search=document.getElementById('search');
search.addEventListener('input',()=>{const q=search.value.trim().toLowerCase();
  const pane=activePane(),svg=pane.querySelector('svg');
  if(!q){if(!sel)svg.classList.remove('dimmed');paint();return;}
  sel=null;svg.classList.add('dimmed');
  pane.querySelectorAll('.node').forEach(n=>{const v=n.getAttribute('data-val');
    if(v&&v.toLowerCase().includes(q))n.classList.add('hl');else n.classList.remove('hl');});});

window.addEventListener('resize',()=>{applyPanelSize();fit(activePane());});
setMode(activeLayout());
fit(activePane());
"""
        .replace("__DATA__", data_json).replace("__STEPS__", steps_json))

    return (
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        f"<title>{esc(title)}</title>\n<style>{css}</style>\n</head>\n<body>\n"
        "<header>\n"
        f"<h1>\U0001f409 {esc(title)}</h1>\n"
        "<div class=\"tabs\">" + "".join(tabs) + "</div>\n"
        "<div class=\"spacer\"></div>\n"
        "<input id=\"search\" placeholder=\"search values…\" autocomplete=\"off\">\n"
        "<button class=\"btn\" id=\"reset\">reset</button>\n"
        "<span class=\"hint\">click a node → trace chain + show writeup · scroll zoom · drag pan</span>\n"
        "</header>\n"
        "<div id=\"stage\">\n"
        "<div id=\"graphwrap\">\n" + "\n".join(panes) + "\n</div>\n"
        "<div id=\"resizer\"></div>\n"
        "<aside id=\"writeup\"><div class=\"wpad\">"
        "<button class=\"wclose\" id=\"wclose\" title=\"close\">×</button>"
        "<h2>Writeup</h2><div id=\"wbody\"><div class=\"wempty\">"
        "Click any node to show its step.</div></div>"
        "</div></aside>\n"
        "</div>\n"
        f"<script>\n{js}\n</script>\n</body>\n</html>"
    )


# ── banner ─────────────────────────────────────────────────────────────────────

def _print_banner(dragon_color=None):
    R = dragon_color if dragon_color else "\033[31m"
    Y = "\033[33m"
    X = "\033[0m"
    lines = [
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣀⡤⢴⣾⠟⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⡤⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⡤⠴⠚⠉⢀⡴⠋⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⡤⣾⠟⠀⠀⣀⣤⣾⣿⣟⣁⠤⠴⠒⠋⠉⠀⠀⢀⣠⠞⠉⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣠⠴⢚⣁⣴⠧⠔⢚⣹⠿⠟⠛⠉⠁⠀⠀⠀⠀⠀⢀⣠⠖⠋⠀⠀⠀⠀⠄⠀⠀⠀⠀⠀⠀⣀⣀⣀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣀⣠⠴⠚⣩⠔⠋⠉⠀⠀⠐⠊⠉⠀⢀⠀⠀⠀⠀⠀⠀⢀⣠⠔⠛⠛⠋⠉⠉⠉⠉⠉⠉⠉⠉⠉⠉⣉⡭⠟⠛⠉⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⡤⠞⠋⣟⡡⠶⠛⠒⠚⠉⠀⠀⠀⠀⠀⠀⡰⠋⠀⠀⠀⠀⢠⡖⠉⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣀⡤⠴⠒⠉⠁⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣀⡤⠖⠋⣀⣴⣋⠥⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣠⠞⠀⣀⠤⠖⠒⠒⠿⢤⣀⡀⠀⠀⠀⠀⠀⣠⠴⠚⠛⠓⠦⠤⢤⣀⣀⣀⡀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⢠⡖⠋⠀⣠⠖⠋⠁⠀⠀⠀⢀⡀⠀⠀⠀⠀⢀⣀⠤⠞⠁⠀⠉⠀⠀⠀⠀⢀⣀⣀⠀⠉⠙⠒⠦⢴⣋⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣈⣭⠽⠿⠟⠓⠀⠀⠀",
    ]
    eye_lines = [
        "⠀⠀⠀⠀⠀⠀⠀⢀⣸⣧⠀⢸⡁⠀⠀⣠⣴⣲⣶⡏⠀⢀⡠⠖⠊⠉⠀⠀⠀⠀⠀⠀⠀⣼⡟⠉⠁⠀⠈⠉⠉⠒⠲⢤⣀⠈⠙⠲⢤⣀⣀⡤⠴⠶⠯⣅⣀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⣀⣠⡴⠒⠉⠁⠀⢀⡤⠛⠓⠋⠙⠻⠿⠋⢀⡴⠋⢀⡤⠒⠒⠤⣄⣠⡀⠀⠀⠀⣯⠙⠦⣄⠀⠀⠀⠀⠀⠀⠀⠈⠙⠲⠤⣀⣈⣉⣓⣦⣄⡀⠀⠀⠉⠓⠦⣄⡀⠀⠀⠀",
    ]
    rest = [
        "⠀⠀⣰⣿⡟⢠⣿⣙⡓⢦⡅⠀⠀⠀⠀⣀⡤⠤⢴⠋⣸⡟⡏⠀⠀⠀⠀⠀⠙⠁⠀⠀⠀⠘⣷⠤⣈⠑⠦⣄⠀⠀⠀⠀⠀⠀⣠⣶⣚⠉⠁⠀⢈⣉⢭⣷⡶⠔⠒⠒⠚⠛⠓⠀⠀",
        "⠀⣼⣿⠟⢀⣴⠋⢁⡖⠉⢀⡤⠖⡒⠉⢁⣄⣀⣾⠖⣇⣷⣇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣼⠀⠈⠑⠦⣀⠙⢦⡀⠀⣄⣠⡟⠳⣝⣦⠀⠀⠀⠙⠦⡈⠓⢤⡀⠀⠀⠀⠀⠀⠀",
        "⣼⣟⢉⣤⢸⣇⣀⣈⡀⠀⢀⣤⢰⣷⡤⣾⢻⣙⣟⣷⡟⠉⠉⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣰⢿⠀⠀⠀⠀⠈⠳⠄⠘⢦⡀⢻⠁⠀⠀⠙⢷⡘⢦⣀⠀⠈⢦⡀⠙⢦⡀⠀⠀⠀⠀",
        "⣧⣿⣿⣧⡾⣏⢹⣿⣹⣿⣿⣇⢸⡿⣇⣿⡼⠻⠏⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣴⠃⠈⡆⠀⠀⠀⠀⠀⠀⠘⢦⠹⣾⠀⠀⠀⠀⠀⠑⠀⠈⠉⠲⣼⣿⣦⣄⠹⣄⠀⠀⠀",
        "⠈⢿⣿⣟⣧⠘⢾⣮⢿⣿⢿⡟⢿⠟⠉⠛⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣠⠞⠹⡄⠀⡇⠀⢀⡤⠖⠒⠲⠤⣄⣳⣼⣇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠈⠻⣿⣯⡙⢾⣆⠀⠀",
        "⠀⠀⣻⢯⠛⠅⢀⡄⠀⠀⠀⠀⠀⠀⠀⠀⢀⡤⠀⣀⣀⣀⠀⠀⠀⠀⠀⠀⣠⣞⡁⠀⠀⢇⠀⣇⡴⠋⠀⠀⠀⠀⠀⠀⠈⠻⣿⡆⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠈⢻⡻⣄⠉⢧⡀",
        "⠀⢠⡇⠀⠙⡶⠃⠀⢀⡖⠀⢰⠀⢠⢶⣴⡿⠚⠛⠻⢥⣉⠉⠓⠲⠦⠴⠚⠉⠀⠉⠙⢦⣸⠀⡿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠘⣿⡄⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠁⠈⢧⡀⠀",
        "⠀⣸⠀⢀⡠⢿⠀⠀⡼⣧⠀⡼⢷⡾⠀⠙⠃⠀⠀⠀⠀⠉⠳⣦⡀⠀⠀⠀⠀⠀⠀⠀⠀⣯⣸⠃⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠘⣿⡄⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠳⡀",
        "⠀⣇⡴⠋⠀⢸⢀⡼⠁⠈⠻⠃⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠻⢦⡀⠀⠀⠀⠀⠀⠀⣿⠇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠉⢳⡀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠹",
        "⠀⠋⠀⠀⠀⠘⡟⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠙⢦⣄⠀⠀⠀⢰⡟⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢧⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
        "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠈⣛⢦⣤⣈⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠘⡆⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    ]
    B, NL = chr(92), chr(10)
    logo = (
        " __    __ _   _ _ __  _ __ ___ _   _  __ _  __ _  ____  __" + NL +
        " " +B+B+" "+B+B+"/"+B+"/ /| | | || '__|  '_ ` _ "+B+" | | |/ _` |/ _` ||_  / / _ "+B + NL +
        "  "+B+" /"+B+" / | |_| || |   | | | | | || |_| (_| | (_| | / / |  __/" + NL +
        "   "+B+"/"+B+"/   "+B+"__, ||_|   |_| |_| |_| "+B+"__, |"+B+"__,_|"+B+"__,_|/___|"+B+"___|" + NL +
        "            |___/                     |___/" + NL +
        "      [ pentest action graph generator ]"
    )
    print(R + NL.join(lines))
    eye1 = '⣠⣴⣲⣶⡏'
    eye2 = '⠋⠙⠻⠿⠋'
    def color_eye(line, eye):
        idx = line.find(eye)
        if idx < 0: return R + line
        return R + line[:idx] + Y + eye + R + line[idx+len(eye):]
    print(color_eye(eye_lines[0], eye1))
    print(color_eye(eye_lines[1], eye2))
    print(R + NL.join(rest) + X)
    print(R + logo + X)


# ── main ───────────────────────────────────────────────────────────────────────

LAYOUT_ALIASES = {
    "h": "horizontal", "horizontal": "horizontal",
    "v": "vertical",   "vertical": "vertical",
    "hy": "hybrid",    "hybrid": "hybrid",
    "g": "graph",      "graph": "graph", "dedup": "graph",
    "t": "tree",       "tree": "tree",
}
GENERATORS = {
    "horizontal": generate_horizontal,
    "vertical":   generate_vertical,
    "hybrid":     generate_hybrid,
    "graph":      generate_graph,
    "tree":       generate_tree,
}
ALL_LAYOUTS = ["horizontal", "vertical", "hybrid", "graph", "tree"]

def main():
    parser = argparse.ArgumentParser(description="wyrmgaze - pentest action graph generator")
    parser.add_argument("input", nargs="?", default="-", help="Input file or '-' for stdin")
    COLORS = {
        "red": "\033[31m", "green": "\033[32m", "blue": "\033[34m",
        "magenta": "\033[35m", "cyan": "\033[36m", "white": "\033[37m",
    }
    parser.add_argument("--color", default="red", choices=COLORS.keys(),
                        help="Dragon banner color (default: red)")
    parser.add_argument("--theme", default="dark", choices=THEMES.keys(),
                        help="Graph theme: dark (default) or light")
    parser.add_argument("--layout", default="all",
                        help="Comma list: horizontal,vertical,hybrid,graph or all "
                             "(aliases h,v,hy,g). Default: all")
    parser.add_argument("-o", "--outdir", default=None,
                        help="Output directory (default: folder named after input stem)")
    parser.add_argument("--no-banner", action="store_true", help="Do not print the banner")
    parser.add_argument("--no-interactive", action="store_true",
                        help="Omit hover/tooltip script from SVGs")
    parser.add_argument("--no-html", action="store_true",
                        help="Do not emit the interactive HTML viewer")
    args = parser.parse_args()

    if args.input == "-":
        lines = sys.stdin.read().splitlines()
        stem  = "graph"
    else:
        lines = Path(args.input).read_text(encoding="utf-8").splitlines()
        stem  = Path(args.input).stem

    actions = parse_actions(lines)
    if not actions:
        print("No valid actions found.", file=sys.stderr)
        sys.exit(1)

    meta, order = build_value_index(actions, args.theme)

    # resolve layouts
    if args.layout.strip().lower() == "all":
        chosen = list(ALL_LAYOUTS)
    else:
        chosen = []
        for tok in args.layout.split(","):
            tok = tok.strip().lower()
            if not tok:
                continue
            name = LAYOUT_ALIASES.get(tok)
            if not name:
                print(f"Unknown layout '{tok}' — skipping", file=sys.stderr)
                continue
            if name not in chosen:
                chosen.append(name)
    if not chosen:
        print("No valid layouts selected.", file=sys.stderr)
        sys.exit(1)

    out_dir = Path(args.outdir) if args.outdir else Path(stem)
    out_dir.mkdir(parents=True, exist_ok=True)

    # banner: honour NO_COLOR and non-TTY
    no_color = bool(os.environ.get("NO_COLOR"))
    is_tty   = sys.stdout.isatty()
    if not args.no_banner and is_tty:
        _print_banner(None if no_color else COLORS[args.color])

    print(f"  output dir : {out_dir}/")
    print(f"  actions    : {len(actions)}")
    print(f"  theme      : {args.theme}")
    print()

    interactive = not args.no_interactive
    layouts_files = []
    for layout in chosen:
        svg_w, svg_h, parts = GENERATORS[layout](actions, meta, args.theme)
        svg_path = out_dir / f"{stem}_{layout}.svg"
        svg_path.write_text(wrap_svg(svg_w, svg_h, parts, args.theme, interactive),
                            encoding="utf-8")
        layouts_files.append((layout, svg_path.name))
        print(f"  [{layout}] svg : {svg_path}")

    md_path = out_dir / f"{stem}.md"
    md_path.write_text(generate_markdown(actions, meta, order, layouts_files),
                       encoding="utf-8")
    print(f"  [markdown]  md  : {md_path}")

    writeup = build_writeup(actions, meta, order, stem)
    writeup_path = out_dir / f"{stem}_writeup.md"
    writeup_path.write_text(writeup["markdown"], encoding="utf-8")
    print(f"  [writeup]   md  : {writeup_path}")

    if not args.no_html:
        html_path = out_dir / f"{stem}.html"
        html_path.write_text(
            generate_html(actions, meta, order, chosen, args.theme, stem, writeup),
            encoding="utf-8")
        print(f"  [html]      htm : {html_path}")
    print()


if __name__ == "__main__":
    main()
