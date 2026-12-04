"""Artifact Generator tool: render editable documents from a JSON spec and version them append-only.

The ``artifact_versions.spec`` JSONB is the source of truth; the rendered
``.pptx``/``.docx``/``.xlsx``/``.pdf``/``.html`` is derived. ``create_artifact`` stores
v1, ``edit_artifact`` applies an RFC 7386 merge-patch to the current spec and
appends a version, ``rewrite_artifact`` replaces the spec wholesale and appends
a version. Rendering runs a FIXED program in the sandbox that reads the spec as
DATA (``json.loads``) — spec values are never interpolated into the program, so
a spec string containing code/quotes is rendered as literal text, not executed.
"""

from __future__ import annotations

import copy
import json
import logging
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from docsgpt.agents.tools.artifact_ref import resolve_artifact_id
from docsgpt.agents.tools.action_contracts import contract, obj, scalar, with_contracts
from docsgpt.agents.tools.base import Tool
from docsgpt.core.settings import settings
from docsgpt.sandbox.artifacts_capture import (
    QuotaExceeded,
    append_artifact_version,
    persist_new_artifact,
)
from docsgpt.sandbox.manifest import PDF_FONTS
from docsgpt.sandbox.sandbox_creator import SandboxCreator
from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
from docsgpt.storage.db.session import db_readonly

logger = logging.getLogger(__name__)

try:
    import jsonschema
except Exception:  # pragma: no cover - jsonschema is a declared dependency
    jsonschema = None  # type: ignore[assignment]

# Per-kind output metadata: artifact ``kind`` + produced file extension + mime.
_KIND_INFO: Dict[str, Dict[str, str]] = {
    "presentation": {
        "kind": "presentation",
        "ext": "pptx",
        "mime": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    },
    "document": {
        "kind": "document",
        "ext": "docx",
        "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    },
    "spreadsheet": {
        "kind": "spreadsheet",
        "ext": "xlsx",
        "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    },
    "pdf": {
        "kind": "document",
        "ext": "pdf",
        "mime": "application/pdf",
    },
    "html": {
        "kind": "html",
        "ext": "html",
        "mime": "text/html",
    },
}

def _block(block_type: str, required: Tuple[str, ...] = (), **properties: Any) -> Dict[str, Any]:
    """A docx block schema: ``type`` fixed to ``block_type`` plus its own properties."""
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {"type": {"const": block_type}, **properties},
        "required": ["type", *required],
    }


# Inline formatting for the docx kind. A run is a plain string or an object;
# formatting is data the schema checks, never markup to parse, so literal
# ``*``/``_``/``[`` in legal text can never turn into formatting.
_DOCX_RUN = {
    "anyOf": [
        {"type": "string"},
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "text": {"type": "string"},
                "bold": {"type": "boolean"},
                "italic": {"type": "boolean"},
                "underline": {"type": "boolean"},
                "strike": {"type": "boolean"},
                "code": {"type": "boolean"},
                "link": {"type": "string", "pattern": "^(https?://|mailto:)"},
            },
            "required": ["text"],
        },
    ]
}
_DOCX_TEXT = {"text": {"type": "string"}, "runs": {"type": "array", "items": {"$ref": "#/$defs/run"}}}
_DOCX_ALIGN = {"type": "string", "enum": ["left", "center", "right", "justify"]}
# A table cell: a scalar (numbers are common in schedules and price tables) or
# formatted text with an alignment.
_DOCX_CELL = {
    "anyOf": [
        {"type": ["string", "number", "boolean", "null"]},
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {**_DOCX_TEXT, "align": _DOCX_ALIGN},
        },
    ]
}
# A list item: a string, or text/runs with an optional nested ``items`` list
# (numbered lists nest as 1., 1.1., 1.1.1.).
_DOCX_ITEM = {
    "anyOf": [
        {"type": "string"},
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {**_DOCX_TEXT, "items": {"type": "array", "items": {"$ref": "#/$defs/item"}}},
        },
    ]
}
_DOCUMENT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "$defs": {"run": _DOCX_RUN, "item": _DOCX_ITEM, "cell": _DOCX_CELL},
    "properties": {
        "title": {"type": "string"},
        # The original shape; still accepted and rendered as before.
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "heading": {"type": "string"},
                    "paragraphs": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "blocks": {
            "type": "array",
            "items": {
                "oneOf": [
                    _block(
                        "heading", **_DOCX_TEXT, level={"type": "integer", "minimum": 1, "maximum": 6},
                        align=_DOCX_ALIGN,
                    ),
                    _block("paragraph", **_DOCX_TEXT, style={"type": "string"}, align=_DOCX_ALIGN),
                    _block(
                        "list",
                        ("items",),
                        items={"type": "array", "items": {"$ref": "#/$defs/item"}},
                        ordered={"type": "boolean"},
                        start={"type": "integer", "minimum": 0},
                    ),
                    _block(
                        "table",
                        ("rows",),
                        headers={"type": "array", "items": {"$ref": "#/$defs/cell"}},
                        rows={"type": "array", "items": {"type": "array", "items": {"$ref": "#/$defs/cell"}}},
                        widths={"type": "array", "items": {"type": "number", "exclusiveMinimum": 0}},
                        style={"type": "string"},
                    ),
                    _block("quote", **_DOCX_TEXT, style={"type": "string"}, align=_DOCX_ALIGN),
                    _block("code", ("text",), text={"type": "string"}),
                    _block("page_break"),
                ],
            },
        },
    },
    "anyOf": [{"required": ["sections"]}, {"required": ["blocks"]}],
}

# Tight per-kind JSON schemas. ``additionalProperties: false`` keeps specs minimal
# and rejects stray keys before any rendering happens.
_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "presentation": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "title": {"type": "string"},
            "slides": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "title": {"type": "string"},
                        "bullets": {"type": "array", "items": {"type": "string"}},
                        "notes": {"type": "string"},
                    },
                },
            },
        },
        "required": ["slides"],
    },
    "document": _DOCUMENT_SCHEMA,
    "spreadsheet": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "sheets": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "name": {"type": "string"},
                        "rows": {
                            "type": "array",
                            "items": {"type": "array", "items": {}},
                        },
                    },
                    "required": ["rows"],
                },
            },
        },
        "required": ["sheets"],
    },
    "pdf": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "title": {"type": "string"},
            "blocks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "type": {"type": "string", "enum": ["heading", "paragraph"]},
                        "text": {"type": "string"},
                        # ``level`` is legal on an html heading and the synopsis
                        # lists both block shapes side by side, so models carry
                        # it over. Rejecting it cost the whole spec.
                        "level": {"type": "integer", "minimum": 1, "maximum": 3},
                    },
                    "required": ["type", "text"],
                },
            },
        },
        "required": ["blocks"],
    },
    "html": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "title": {"type": "string"},
            "blocks": {
                "type": "array",
                "items": {
                    "oneOf": [
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "type": {"const": "heading"},
                                "text": {"type": "string"},
                                "level": {"type": "integer", "minimum": 1, "maximum": 3},
                            },
                            "required": ["type", "text"],
                        },
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "type": {"const": "paragraph"},
                                "text": {"type": "string"},
                            },
                            "required": ["type", "text"],
                        },
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "type": {"const": "list"},
                                "ordered": {"type": "boolean"},
                                "items": {"type": "array", "items": {"type": "string"}},
                            },
                            "required": ["type", "items"],
                        },
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "type": {"const": "table"},
                                "headers": {"type": "array", "items": {"type": "string"}},
                                "rows": {
                                    "type": "array",
                                    "items": {"type": "array", "items": {"type": "string"}},
                                },
                            },
                            "required": ["type", "rows"],
                        },
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "type": {"const": "code"},
                                "text": {"type": "string"},
                            },
                            "required": ["type", "text"],
                        },
                    ],
                },
            },
        },
        "required": ["blocks"],
    },
}

# Compact per-kind spec shapes surfaced in the tool metadata. Without this the
# model has only the validation errors to reverse-engineer the schema from and
# brute-forces spec shapes call after call. Keep in sync with ``_SCHEMAS``
# (guarded by a test that checks every schema key appears here).
_SPEC_SYNOPSIS = (
    "Exact spec shape per kind (no other keys are accepted): "
    'presentation {"title"?, "slides": [{"title"?, "bullets"?: [str], "notes"?}]} · '
    'document {"title"?, "blocks": [...]} where each block is '
    '{"type": "heading", "text"|"runs", "level"?: 1-6, "align"?} | '
    '{"type": "paragraph", "text"|"runs", "style"?: Word style name, "align"?: left|center|right|justify} | '
    '{"type": "list", "items": [item], "ordered"?: bool, "start"?: int} | '
    '{"type": "table", "rows": [[cell]], "headers"?: [cell], "widths"?: [relative number per column], "style"?} | '
    '{"type": "quote", "text"|"runs"} | {"type": "code", "text"} | {"type": "page_break"}; '
    'runs: [str | {"text", "bold"?, "italic"?, "underline"?, "strike"?, "code"?, "link"?: https URL}]; '
    'item: str | {"text"|"runs", "items"?: [item]} (Word numbers ordered items 1., 1.1., 1.1.1. by nesting; '
    'never type clause numbers into the text); '
    'cell: str | number | {"text"|"runs", "align"?}; '
    'the older {"sections": [{"heading"?, "paragraphs"?: [str]}]} still renders · '
    'spreadsheet {"sheets": [{"name"?, "rows": [[cell, ...]]}]} · '
    'pdf {"title"?, "blocks": [{"type": "heading"|"paragraph", "text", "level"?: 1-3}]} · '
    'html {"title"?, "blocks": [...]} where each block is '
    '{"type": "heading", "text", "level"?: 1-3} | {"type": "paragraph", "text"} | '
    '{"type": "list", "items": [str], "ordered"?: bool} | '
    '{"type": "table", "rows": [[str]], "headers"?: [str]} | {"type": "code", "text"}'
)


def _module_renderer(module_file: str, entry: str, extra_args: str = "") -> str:
    """Return a renderer program that runs a sibling module's ``entry`` in its own namespace.

    The module's source goes in as a string literal and runs in a fresh dict,
    so its helpers never land in the session kernel that ``run_code`` shares.
    Braces are doubled so the template survives ``str.format``.

    Args:
        module_file: The renderer module next to this one (``artifact_pdf.py``).
        entry: Its function taking ``(spec_path, out_path, ...)``.
        extra_args: Python source of further arguments, already a literal.

    Returns:
        A ``str.format`` template taking ``spec_path`` and ``out_path``.
    """
    source = Path(__file__).with_name(module_file).read_text(encoding="utf-8")
    namespace = "_docsgpt_" + module_file.removesuffix(".py")

    def literal(value: str) -> str:
        return value.replace("{", "{{").replace("}", "}}")

    tail = f", {literal(extra_args)}" if extra_args else ""
    return (
        f"{namespace} = {{{{'__name__': 'docsgpt_{module_file.removesuffix('.py')}'}}}}\n"
        "try:\n"
        f"    exec(compile({literal(repr(source))}, {module_file!r}, 'exec'), {namespace})\n"
        f"    {namespace}[{entry!r}]({{spec_path!r}}, {{out_path!r}}{tail})\n"
        "finally:\n"
        f"    del {namespace}\n"
    )


def _pdf_renderer() -> str:
    """Return the pdf renderer program: ``artifact_pdf.py`` with the image's font table.

    The font table is the manifest's ``PDF_FONTS``; the sandbox looks the files up.

    Returns:
        A ``str.format`` template taking ``spec_path`` and ``out_path``.
    """
    return _module_renderer("artifact_pdf.py", "render_pdf_spec", repr([dict(entry) for entry in PDF_FONTS]))


# FIXED renderer programs. Each reads ``spec.json`` from the workspace as DATA
# and writes ``out.<ext>``. The spec is NEVER string-interpolated into the
# program; ``{spec_path}``/``{out_path}`` are server-controlled path literals.
_RENDERERS: Dict[str, str] = {
    "presentation": (
        "import json\n"
        "from pptx import Presentation\n"
        "from pptx.util import Pt\n"
        "spec = json.load(open({spec_path!r}))\n"
        "prs = Presentation()\n"
        "blank = prs.slide_layouts[6]\n"
        "title_only = prs.slide_layouts[5]\n"
        "for s in spec.get('slides', []):\n"
        "    slide = prs.slides.add_slide(title_only)\n"
        "    slide.shapes.title.text = str(s.get('title', '') or '')\n"
        "    bullets = s.get('bullets') or []\n"
        "    if bullets:\n"
        "        left = top = Pt(72)\n"
        "        width = prs.slide_width - Pt(144)\n"
        "        height = prs.slide_height - Pt(216)\n"
        "        box = slide.shapes.add_textbox(left, Pt(150), width, height)\n"
        "        tf = box.text_frame\n"
        "        tf.word_wrap = True\n"
        "        for i, b in enumerate(bullets):\n"
        "            para = tf.paragraphs[0] if i == 0 else tf.add_paragraph()\n"
        "            para.text = str(b)\n"
        "    notes = s.get('notes')\n"
        "    if notes:\n"
        "        slide.notes_slide.notes_text_frame.text = str(notes)\n"
        "prs.save({out_path!r})\n"
    ),
    "document": _module_renderer("artifact_docx.py", "render_docx_spec"),
    "spreadsheet": (
        "import json\n"
        "from openpyxl import Workbook\n"
        "spec = json.load(open({spec_path!r}))\n"
        # Formula-injection guard: spec content is model / prompt-injection
        # controlled, so neutralize string cells openpyxl would treat as a live
        # formula (leading =,+,-,@ or a control char) by quote-prefixing them.
        "def _safe_cell(c):\n"
        "    if c is None:\n"
        "        return ''\n"
        "    if isinstance(c, str) and c[:1] in ('=', '+', '-', '@', chr(9), chr(13), chr(10)):\n"
        '        return "\'" + c\n'
        "    return c\n"
        "wb = Workbook()\n"
        "wb.remove(wb.active)\n"
        "for idx, sheet in enumerate(spec.get('sheets', [])):\n"
        "    name = str(sheet.get('name') or ('Sheet%d' % (idx + 1)))[:31]\n"
        "    ws = wb.create_sheet(title=name)\n"
        "    for row in (sheet.get('rows') or []):\n"
        "        ws.append([_safe_cell(c) for c in row])\n"
        "if not wb.sheetnames:\n"
        "    wb.create_sheet(title='Sheet1')\n"
        "wb.save({out_path!r})\n"
    ),
    "pdf": _pdf_renderer(),
    "html": (
        "import json\n"
        "import html\n"
        "spec = json.load(open({spec_path!r}))\n"
        "def esc(value):\n"
        "    return html.escape('' if value is None else str(value))\n"
        "parts = []\n"
        "title = spec.get('title')\n"
        "if title:\n"
        "    parts.append('<h1>' + esc(title) + '</h1>')\n"
        "for block in spec.get('blocks', []):\n"
        "    kind = block.get('type')\n"
        "    if kind == 'heading':\n"
        "        level = block.get('level') or 2\n"
        "        try:\n"
        "            level = int(level)\n"
        "        except (TypeError, ValueError):\n"
        "            level = 2\n"
        "        level = min(max(level, 1), 3) + 1\n"
        "        parts.append('<h%d>%s</h%d>' % (level, esc(block.get('text', '')), level))\n"
        "    elif kind == 'paragraph':\n"
        "        parts.append('<p>' + esc(block.get('text', '')) + '</p>')\n"
        "    elif kind == 'list':\n"
        "        tag = 'ol' if block.get('ordered') else 'ul'\n"
        "        items = ''.join('<li>' + esc(i) + '</li>' for i in (block.get('items') or []))\n"
        "        parts.append('<%s>%s</%s>' % (tag, items, tag))\n"
        "    elif kind == 'table':\n"
        "        rows_html = []\n"
        "        headers = block.get('headers')\n"
        "        if headers:\n"
        "            cells = ''.join('<th>' + esc(h) + '</th>' for h in headers)\n"
        "            rows_html.append('<thead><tr>' + cells + '</tr></thead>')\n"
        "        body = []\n"
        "        for row in (block.get('rows') or []):\n"
        "            cells = ''.join('<td>' + esc(c) + '</td>' for c in row)\n"
        "            body.append('<tr>' + cells + '</tr>')\n"
        "        rows_html.append('<tbody>' + ''.join(body) + '</tbody>')\n"
        "        parts.append('<table>' + ''.join(rows_html) + '</table>')\n"
        "    elif kind == 'code':\n"
        "        parts.append('<pre><code>' + esc(block.get('text', '')) + '</code></pre>')\n"
        # CSS braces are doubled so the outer ``_RENDERERS[kind].format(...)`` leaves them literal.
        "css = (\n"
        "    'body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;'\n"
        "    'line-height:1.6;color:#1a1a1a;max-width:800px;margin:0 auto;padding:24px}}'\n"
        "    'h1,h2,h3,h4{{line-height:1.25;margin:1.2em 0 0.5em}}'\n"
        "    'table{{border-collapse:collapse;width:100%;margin:1em 0}}'\n"
        "    'th,td{{border:1px solid #d0d0d0;padding:6px 10px;text-align:left}}'\n"
        "    'th{{background:#f5f5f5}}'\n"
        "    'pre{{background:#f5f5f5;padding:12px;border-radius:6px;overflow:auto}}'\n"
        "    'code{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}}'\n"
        ")\n"
        "doc = (\n"
        '    \'<!doctype html><html lang="en"><head><meta charset="utf-8">\'\n'
        '    \'<meta name="viewport" content="width=device-width,initial-scale=1">\'\n'
        "    '<title>' + esc(title or 'Report') + '</title>'\n"
        "    '<style>' + css + '</style></head><body>'\n"
        "    + ''.join(parts) + '</body></html>'\n"
        ")\n"
        "open({out_path!r}, 'w', encoding='utf-8').write(doc)\n"
    ),
}


_JSON_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool}


def _branch_for(instance: Any, branch: Any) -> bool:
    """Whether ``instance`` is the value a ``oneOf``/``anyOf`` branch is about.

    A block branch is picked by its fixed ``type`` (``{"type": {"const": ...}}``),
    any other branch by its JSON type, so the error reported is the one from
    the branch the model meant rather than jsonschema's "not valid under any
    of the given schemas".
    """
    if not isinstance(branch, dict):
        return False
    const = ((branch.get("properties") or {}).get("type") or {}).get("const")
    if const is not None:
        return isinstance(instance, dict) and instance.get("type") == const
    expected = _JSON_TYPES.get(branch.get("type")) if isinstance(branch.get("type"), str) else None
    return expected is not None and isinstance(instance, expected)


def explain_validation_error(error: Any) -> str:
    """The most specific message for a spec validation error, with where it is in the spec.

    Args:
        error: The ``jsonschema.ValidationError`` raised for the spec.

    Returns:
        The message, ending with ``(at blocks/3/rows/0)`` when the error is
        inside the spec rather than at its root.
    """
    while error.validator in ("oneOf", "anyOf") and error.context:
        branches = error.validator_value if isinstance(error.validator_value, list) else []
        instance = error.instance
        consts = [((b.get("properties") or {}).get("type") or {}).get("const") for b in branches if isinstance(b, dict)]
        if isinstance(instance, dict) and any(consts) and instance.get("type") not in consts:
            known = ", ".join(str(c) for c in consts if c)
            return _at(error, f"unknown block type {instance.get('type')!r}; expected one of {known}")
        if all(isinstance(b, dict) and set(b) == {"required"} for b in branches):
            names = " or ".join(repr(b["required"][0]) for b in branches if b.get("required"))
            return _at(error, f"one of {names} is required")
        matching = [i for i, b in enumerate(branches) if _branch_for(instance, b)]
        sub = [e for e in error.context if e.schema_path and e.schema_path[0] in matching[:1]]
        if not sub:
            break
        error = jsonschema.exceptions.best_match(sub)
    return _at(error, error.message)


def _at(error: Any, message: str) -> str:
    path = "/".join(str(p) for p in error.absolute_path)
    return f"{message} (at {path})" if path else message


def merge_patch(target: Any, patch: Any) -> Any:
    """Apply an RFC 7386 JSON Merge Patch to ``target`` and return the result."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    if not isinstance(target, dict):
        target = {}
    result = copy.deepcopy(target)
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merge_patch(result.get(key), value)
    return result


def _apply_spec_append(spec: Dict[str, Any], spec_append: Dict[str, Any]) -> Dict[str, Any]:
    """Concatenate items onto the spec's top-level lists (blocks/sections/slides/sheets).

    RFC 7386 merge-patch replaces arrays wholesale, so "add a section" via
    spec_patch silently wipes the existing ones unless the model resends the
    full array. spec_append is the safe additive path: each key must name a
    list (absent counts as empty) and its items are appended in order.
    Returns {"spec": merged} or {"error": message}.
    """
    result = copy.deepcopy(spec)
    for key, items in spec_append.items():
        if not isinstance(items, list):
            return {"error": f"spec_append[{key!r}] must be a list of items to append."}
        current = result.get(key, [])
        if not isinstance(current, list):
            return {"error": f"spec_append target {key!r} is not a list in the current spec."}
        result[key] = current + copy.deepcopy(items)
    return {"spec": result}


class ArtifactGeneratorTool(Tool):
    """Artifact
    Create, edit, and version documents - slides, docs, sheets, PDF, HTML.
    """

    def __init__(self, tool_config: Optional[Dict[str, Any]] = None, user_id: Optional[str] = None) -> None:
        """Bind the tool to the invoker and its conversation/run-scoped sandbox session."""
        self.config: Dict[str, Any] = tool_config or {}
        self.user_id: Optional[str] = user_id
        self.tool_id: Optional[str] = self.config.get("tool_id")
        self.conversation_id: Optional[str] = self.config.get("conversation_id")
        self.workflow_run_id: Optional[str] = self.config.get("workflow_run_id")
        self.message_id: Optional[str] = self.config.get("message_id")
        self._last_artifact_id: Optional[str] = None
        self._last_filename: Optional[str] = None
        self._last_ref: Optional[str] = None
        self._last_version: Optional[int] = None
        self._last_title: Optional[str] = None

    # ------------------------------------------------------------------
    # Tool ABC
    # ------------------------------------------------------------------
    action_contracts = {
        "create_artifact": contract(
            obj(
                {
                    "status": scalar("string", enum=["ok", "error"]),
                    "artifact_id": scalar("string"),
                    "ref": scalar("string", "The artifact's short ref in this conversation, like A2."),
                    "version": scalar("integer"),
                    "filename": scalar("string"),
                    "mime_type": scalar("string"),
                    "size": scalar("integer", "Bytes."),
                    "error": scalar("string"),
                },
                required=["status"],
            ),
            read_only=False,
        ),
        "edit_artifact": contract(
            obj(
                {
                    "status": scalar("string", enum=["ok", "error"]),
                    "artifact_id": scalar("string"),
                    "ref": scalar("string", "The artifact's short ref in this conversation, like A2."),
                    "version": scalar("integer"),
                    "filename": scalar("string"),
                    "mime_type": scalar("string"),
                    "size": scalar("integer", "Bytes."),
                    "error": scalar("string"),
                },
                required=["status"],
            ),
            read_only=False,
        ),
        "rewrite_artifact": contract(
            obj(
                {
                    "status": scalar("string", enum=["ok", "error"]),
                    "artifact_id": scalar("string"),
                    "ref": scalar("string", "The artifact's short ref in this conversation, like A2."),
                    "version": scalar("integer"),
                    "filename": scalar("string"),
                    "mime_type": scalar("string"),
                    "size": scalar("integer", "Bytes."),
                    "error": scalar("string"),
                },
                required=["status"],
            ),
            read_only=False,
        ),
    }

    def get_actions_metadata(self) -> List[Dict[str, Any]]:
        """Return JSON metadata describing the create/edit/rewrite actions for tool schemas."""
        kinds = sorted(_KIND_INFO.keys())
        actions = [
            {
                "name": "create_artifact",
                "description": (
                    "Render a new editable document from a JSON spec and store it as version 1. "
                    "The spec is the source of truth; the rendered file is derived. The response "
                    "carries a short ref (like `A1`) you can pass to edit_artifact/rewrite_artifact.\n"
                    "Use this whenever the user asks for a document, slide deck, spreadsheet, PDF "
                    "or HTML file: it gives them a downloadable, versioned file. Never paste a "
                    "whole file into the chat instead, and never claim a file was produced unless "
                    "this tool returned a ref.\n"
                    "The file is surfaced to the user as a download button the moment this call "
                    "returns: name it in your answer and say it is ready, but do NOT write a link "
                    "or path to it. Any URL you write for it is dead and reads to the user as a "
                    "failed download.\n"
                    "Do NOT use it for a short snippet the user only wants to read inline, or to "
                    "change a file you already made — use edit_artifact for that. To convert an "
                    "existing file, or to build a file from data with code (charts, analysis results), "
                    "use run_code when it is available."
                ),
                "active": True,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": kinds,
                            "description": (
                                "Document kind to render; `html` is an inline-rendered, versionable HTML report."
                            ),
                        },
                        "title": {"type": "string", "description": "Optional artifact title."},
                        "spec": {"type": "object", "description": _SPEC_SYNOPSIS},
                    },
                    "required": ["kind", "spec"],
                },
            },
            {
                "name": "edit_artifact",
                "description": (
                    "Apply a JSON merge-patch (RFC 7386) and/or append items to the current spec, "
                    "re-render, and append a new version. Preferred for small, targeted changes. "
                    "CAUTION: an array in spec_patch REPLACES the whole existing array — to add "
                    "slides/sections/blocks/sheets while keeping the existing ones, use spec_append."
                ),
                "active": True,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": "string",
                            "description": "Artifact to edit; accepts the short ref like `A1` "
                            "returned by a previous artifact action, or the full artifact id.",
                        },
                        "spec_patch": {
                            "type": "object",
                            "description": "RFC 7386 merge-patch; null values delete keys; arrays "
                            "replace the existing array wholesale.",
                        },
                        "spec_append": {
                            "type": "object",
                            "description": "Additive edit: {key: [items]} appends items to the "
                            'spec\'s top-level list, e.g. {"blocks": [{"type": "heading", "text": '
                            '"Risks"}]} keeps existing blocks and adds these after them.',
                        },
                    },
                    "required": ["id"],
                },
            },
            {
                "name": "rewrite_artifact",
                "description": (
                    "Replace the spec wholesale, re-render, and append a new version. "
                    "Use when the document is rewritten end to end; prefer edit_artifact "
                    "for targeted changes so the version history stays readable."
                ),
                "active": True,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "id": {
                            "type": "string",
                            "description": "Artifact to rewrite; accepts the short ref like `A1` "
                            "returned by a previous artifact action, or the full artifact id.",
                        },
                        "spec": {"type": "object", "description": f"Replacement spec. {_SPEC_SYNOPSIS}"},
                    },
                    "required": ["id", "spec"],
                },
            },
        ]
        return with_contracts(actions, self.action_contracts)

    def get_config_requirements(self) -> Dict[str, Any]:
        """Return configuration requirements (none beyond the deployment sandbox backend)."""
        return {}

    def get_artifact_id(self, action_name: str, **kwargs: Any) -> Optional[str]:
        """Return the produced artifact id so the UI artifact rail lights up."""
        return self._last_artifact_id

    def get_artifacts(self, action_name: str, **kwargs: Any) -> List[Dict[str, Any]]:
        """Return the produced artifact with its filename and ref, for the UI.

        ``ref`` is the model-facing handle (``A1``); the UI needs it to resolve
        a ref the model typed into its answer back to this artifact.
        """
        if not self._last_artifact_id:
            return []
        entry: Dict[str, Any] = {
            "id": self._last_artifact_id,
            "filename": self._last_filename,
            "ref": self._last_ref,
        }
        if self._last_version is not None:
            entry["version"] = self._last_version
        if self._last_title:
            entry["title"] = self._last_title
        return [entry]

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------
    def execute_action(self, action_name: str, **kwargs: Any) -> Dict[str, Any]:
        """Dispatch a create/edit/rewrite action."""
        self._last_artifact_id = None
        self._last_filename = None
        self._last_ref = None
        self._last_version = None
        self._last_title = None
        if not self.user_id:
            return {"status": "error", "error": "artifact_generator requires a valid user_id."}
        if self.conversation_id is None and self.workflow_run_id is None:
            return {"status": "error", "error": "artifact_generator requires a conversation_id or workflow_run_id."}
        if jsonschema is None:
            return {"status": "error", "error": "jsonschema is required for spec validation."}
        if action_name == "create_artifact":
            return self._create(**kwargs)
        if action_name == "edit_artifact":
            return self._edit(**kwargs)
        if action_name == "rewrite_artifact":
            return self._rewrite(**kwargs)
        return {"status": "error", "error": f"unknown action: {action_name}"}

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _create(self, **kwargs: Any) -> Dict[str, Any]:
        """Validate, render, and persist a new artifact at version 1."""
        kind = kwargs.get("kind")
        title = kwargs.get("title")
        if kind not in _KIND_INFO:
            return {"status": "error", "error": f"unsupported kind: {kind!r}; expected one of {sorted(_KIND_INFO)}."}
        spec, valid = self._validate(kind, kwargs.get("spec"))
        if valid is not None:
            return valid
        if not (isinstance(title, str) and title.strip()):
            # Some models put the title only inside the spec; it still names the file.
            spec_title = spec.get("title")
            title = spec_title if isinstance(spec_title, str) and spec_title.strip() else None

        rendered = self._render(kind, spec)
        if rendered.get("error"):
            return {"status": "error", "error": rendered["error"]}

        info = _KIND_INFO[kind]
        filename = self._filename(title, kind)
        try:
            ref = persist_new_artifact(
                user_id=self.user_id,
                kind=info["kind"],
                data=rendered["data"],
                filename=filename,
                mime_type=info["mime"],
                title=title,
                conversation_id=self.conversation_id,
                workflow_run_id=self.workflow_run_id,
                message_id=self.message_id,
                spec=spec,
                produced_by=self._produced_by("create_artifact", kind),
            )
        except QuotaExceeded as exc:
            return {"status": "error", "error": str(exc)}
        if ref is None:
            return {"status": "error", "error": "failed to persist artifact."}
        self._last_artifact_id = ref["artifact_id"]
        self._last_filename = ref.get("filename")
        self._last_ref = ref.get("ref")
        self._last_version = ref.get("version")
        self._last_title = title if isinstance(title, str) and title.strip() else None
        return {"status": "ok", **ref}

    def _edit(self, **kwargs: Any) -> Dict[str, Any]:
        """Merge-patch and/or list-append the current spec, re-render, and append a version."""
        # Same stringification as ``spec``: these are declared ``{"type":
        # "object"}`` and sent without ``strict`` too, so a model that
        # stringifies one stringifies all three.
        spec_patch = self._coerce_spec(kwargs.get("spec_patch"))
        spec_append = self._coerce_spec(kwargs.get("spec_append"))
        if spec_patch is None and spec_append is None:
            return {"status": "error", "error": "edit_artifact needs spec_patch and/or spec_append."}
        if spec_patch is not None and not isinstance(spec_patch, dict):
            return {"status": "error", "error": "spec_patch must be a JSON object (merge-patch)."}
        if spec_append is not None and not isinstance(spec_append, dict):
            return {"status": "error", "error": "spec_append must be a JSON object of {key: [items]}."}
        loaded = self._load_current(kwargs.get("id"))
        if loaded.get("error"):
            return {"status": "error", "error": loaded["error"]}
        new_spec = merge_patch(loaded["spec"], spec_patch) if spec_patch else dict(loaded["spec"] or {})
        if spec_append:
            appended = _apply_spec_append(new_spec, spec_append)
            if "error" in appended:
                return {"status": "error", "error": appended["error"]}
            new_spec = appended["spec"]
        return self._reversion(
            loaded["artifact_id"], loaded["kind"], new_spec, "edit_artifact", loaded.get("title")
        )

    def _rewrite(self, **kwargs: Any) -> Dict[str, Any]:
        """Replace the spec wholesale, re-render, and append a version."""
        spec = kwargs.get("spec")
        loaded = self._load_current(kwargs.get("id"))
        if loaded.get("error"):
            return {"status": "error", "error": loaded["error"]}
        return self._reversion(
            loaded["artifact_id"], loaded["kind"], spec, "rewrite_artifact", loaded.get("title")
        )

    def _reversion(
        self, artifact_id: str, kind: str, spec: Any, action: str, title: Optional[str] = None
    ) -> Dict[str, Any]:
        """Validate the new spec, re-render, and append the next version of an existing artifact."""
        spec, valid = self._validate(kind, spec)
        if valid is not None:
            return valid
        rendered = self._render(kind, spec)
        if rendered.get("error"):
            return {"status": "error", "error": rendered["error"]}
        info = _KIND_INFO[kind]
        # Keep the original artifact's download name across versions (v2 of "Q3 Deck"
        # must stay "Q3 Deck.pptx", not a generic "artifact.pptx").
        filename = self._filename(title, kind)
        try:
            ref = append_artifact_version(
                user_id=self.user_id,
                artifact_id=artifact_id,
                data=rendered["data"],
                filename=filename,
                mime_type=info["mime"],
                spec=spec,
                produced_by=self._produced_by(action, kind),
                conversation_id=self.conversation_id,
                workflow_run_id=self.workflow_run_id,
            )
        except QuotaExceeded as exc:
            return {"status": "error", "error": str(exc)}
        if ref is None:
            return {"status": "error", "error": "failed to persist artifact version."}
        self._last_artifact_id = ref["artifact_id"]
        self._last_filename = ref.get("filename")
        self._last_ref = ref.get("ref")
        self._last_version = ref.get("version")
        self._last_title = title if isinstance(title, str) and title.strip() else None
        return {"status": "ok", **ref}

    # ------------------------------------------------------------------
    # Spec / render helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _coerce_spec(spec: Any) -> Any:
        """Parse a JSON-encoded spec string into the object the schemas expect.

        ``spec`` is declared ``{"type": "object"}`` in the action metadata, but
        tool definitions go out without ``strict`` (many ``openai_compatible``
        endpoints reject it, and the schemas are not strict-conformant), so
        nothing makes a model honour that. Weaker models — DeepSeek-V4-Flash
        most of all — send ``"spec": "{\"blocks\": [...]}"`` instead. Rejecting
        that outright taught the model the artifact tool was broken and sent it
        off to hand-write a renderer through ``code_executor``.

        Args:
            spec: The spec as received from the tool call.

        Returns:
            The parsed object when ``spec`` is a JSON string encoding one,
            otherwise ``spec`` unchanged so the caller still rejects it.
        """
        if not isinstance(spec, str):
            return spec
        try:
            parsed = json.loads(spec)
        except (TypeError, ValueError):
            return spec
        return parsed if isinstance(parsed, dict) else spec

    def _validate(self, kind: str, spec: Any) -> Tuple[Any, Optional[Dict[str, Any]]]:
        """Validate ``spec`` for ``kind``, returning ``(spec, error_payload)``.

        The coerced spec comes back with the verdict so a caller cannot
        validate one value and then render another: returning only the error
        left the caller holding the original, and a stringified spec that
        passed validation here would be written to spec.json as a JSON
        *string*, which the renderer cannot read.

        Args:
            kind: Artifact kind, a key of ``_SCHEMAS``.
            spec: The spec as received, possibly JSON-encoded.

        Returns:
            ``(coerced_spec, None)`` when valid, else ``(coerced_spec, error)``.
        """
        spec = self._coerce_spec(spec)
        if not isinstance(spec, dict):
            return spec, {"status": "error", "error": "spec must be a JSON object."}
        try:
            jsonschema.validate(spec, _SCHEMAS[kind])
        except jsonschema.ValidationError as exc:
            return spec, {"status": "error", "error": f"invalid {kind} spec: {explain_validation_error(exc)}"}
        return spec, None

    def _load_current(self, raw_id: Any) -> Dict[str, Any]:
        """Resolve a short ref/uuid to its parent-scoped artifact and current-version spec for edit/rewrite."""
        if not isinstance(raw_id, str) or not raw_id.strip():
            return {"error": "id is required."}
        try:
            with db_readonly() as conn:
                repo = ArtifactsRepository(conn)
                # A ref (A1/A2/...) resolves to an id within this parent only; the
                # resolved id is then re-checked through the parent-scoped gate so a
                # ref can never reach another tenant.
                artifact_id = resolve_artifact_id(
                    repo,
                    raw_id.strip(),
                    conversation_id=self.conversation_id,
                    workflow_run_id=self.workflow_run_id,
                )
                if artifact_id is None:
                    return {"error": f"artifact {raw_id} not found in this conversation/run."}
                artifact = repo.get_artifact_in_parent(
                    artifact_id,
                    conversation_id=self.conversation_id,
                    workflow_run_id=self.workflow_run_id,
                )
                if artifact is None:
                    return {"error": f"artifact {raw_id} not found in this conversation/run."}
                version = repo.get_version(artifact_id, artifact["current_version"])
        except Exception:
            logger.exception("artifact_generator: failed to load artifact")
            return {"error": f"failed to load artifact {raw_id}."}
        if not version or version.get("spec") is None:
            return {"error": f"artifact {raw_id} has no editable spec."}
        kind = self._kind_for(artifact, version)
        if kind is None:
            return {"error": f"artifact {raw_id} is not a spec-rendered document."}
        return {
            "artifact_id": artifact_id,
            "kind": kind,
            "spec": version["spec"],
            "title": artifact.get("title"),
        }

    @staticmethod
    def _kind_for(artifact: Dict[str, Any], version: Dict[str, Any]) -> Optional[str]:
        """Resolve the spec kind from ``produced_by`` (preferred) or the version mime type."""
        produced = version.get("produced_by")
        if isinstance(produced, dict):
            spec_kind = produced.get("spec_kind")
            if spec_kind in _KIND_INFO:
                return spec_kind
        mime = version.get("mime_type") or ""
        for spec_kind, info in _KIND_INFO.items():
            if info["mime"] == mime:
                return spec_kind
        return None

    def _render(self, kind: str, spec: Any) -> Dict[str, Any]:
        """Run the fixed renderer in the sandbox and return the produced file bytes."""
        # Callers reach here with the spec ``_validate`` handed back, which is
        # already coerced. Kept as a cheap guard for direct callers: it is an
        # ``isinstance`` check, not a re-parse, once the value is a dict.
        spec = self._coerce_spec(spec)
        session_id = self._resolve_session_id()
        if session_id is None:
            return {"error": "artifact_generator requires a conversation_id or workflow_run_id."}

        token = uuid.uuid4().hex
        token_dir = f"artifacts/{token}"
        spec_path = f"{token_dir}/spec.json"
        out_path = f"{token_dir}/out.{_KIND_INFO[kind]['ext']}"
        program = _RENDERERS[kind].format(spec_path=spec_path, out_path=out_path)
        timeout = float(settings.SANDBOX_EXEC_TIMEOUT)

        manager = SandboxCreator.get_manager()
        try:
            manager.open(session_id, ttl=timeout)
        except Exception as exc:
            logger.exception("artifact_generator: failed to open sandbox session")
            return {"error": f"sandbox unavailable: {type(exc).__name__}: {exc}"}
        try:
            # The spec rides in as a JSON file the program ``json.load``s; it is
            # never interpolated into the program, so its contents stay data.
            manager.put_file(session_id, spec_path, json.dumps(spec).encode("utf-8"))
            result = manager.exec(session_id, program, timeout=timeout)
            if not result.ok:
                detail = (
                    f"{result.error_name}: {result.error_value}"
                    if result.error_name
                    else (result.error_value or "render failed")
                )
                return {"error": f"render failed: {detail}"}
            data = manager.get_file(session_id, out_path)
        except Exception as exc:
            logger.exception("artifact_generator: render failed")
            return {"error": f"render failed: {type(exc).__name__}: {exc}"}
        finally:
            # Drop this render's scratch dir, but do NOT close the session: it is the
            # shared conversation/run session that code_executor keeps warm between
            # calls. A render is self-contained (it builds a document from the artifact
            # spec, not from prior kernel state) and does not own that session -- its
            # lifecycle belongs to the manager's TTL reaper / the conversation.
            manager.remove_path(session_id, token_dir)
        if not data:
            return {"error": "renderer produced an empty file."}
        return {"data": data}

    # ------------------------------------------------------------------
    # Misc helpers
    # ------------------------------------------------------------------
    def _produced_by(self, action: str, kind: str) -> Dict[str, Any]:
        """Build the ``produced_by`` provenance record, carrying the spec kind for re-editing."""
        return {
            "tool": "artifact_generator",
            "action": action,
            "spec_kind": kind,
            "tool_id": self.tool_id,
        }

    @staticmethod
    def _filename(title: Optional[str], kind: str) -> str:
        """Derive a download filename from a title (or a generic stem) plus the kind extension."""
        if kind == "html":
            return "report.html"
        stem = (title or "artifact").strip() or "artifact"
        return f"{stem}.{_KIND_INFO[kind]['ext']}"

    def _resolve_session_id(self) -> Optional[str]:
        """Derive the sandbox session id from the bound conversation/run; sanitize to the gateway charset."""
        raw = self.conversation_id or self.workflow_run_id
        if not raw:
            return None
        sanitized = "".join(c if c.isalnum() or c in "-_" else "-" for c in str(raw))
        return sanitized or None
