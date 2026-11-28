"""Individual chat message bubble — minimal, full-width.

Bubbles span the full width of the transcript and are left- or
right-aligned inside it. No avatars, no shadows, soft rounded
surfaces in the project's dark-minimal palette.
"""

import html
import re

from qgis.PyQt.QtCore import QCoreApplication, QEvent, QSize, Qt, QPropertyAnimation, QEasingCurve
from qgis.PyQt.QtGui import QFont, QKeySequence
from qgis.PyQt.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QMenu,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .downloadable import HoverDownloadButton, save_text, _safe_name
from .formatting import TABLE_RE, md_table_rows
from .theme import (
    fs,
    menu_qss,
    mono_font,
    MONO_STACK,
    sans_family,
    DOCK_SURFACE as _SURFACE,
    DOCK_SURFACE_2 as _SURFACE_2,
    DOCK_BORDER as _BORDER,
    DOCK_BORDER_SOFT as _BORDER_SOFT,
    DOCK_TEXT as _TEXT,
    DOCK_TEXT_2 as _TEXT_2,
    DOCK_TEXT_3 as _TEXT_3,
    DOCK_DANGER as _DANGER,
    DOCK_BLUE as _BLUE,
)

# ── One Dark palette (carbon.sh default theme) ─────────────────────────

# ── One Dark palette (carbon.sh default theme) ─────────────────────────
_SYN_BG = "#151515"
_SYN_CHROME = "#191919"
_SYN_BORDER = "#2c2c2c"
_SYN_TEXT = "#abb2bf"
_SYN_CMT = "#7f848e"   # comments — italic gray
_SYN_STR = "#98c379"   # strings  — green
_SYN_KW = "#c678dd"   # keywords — purple
_SYN_NUM = "#d19a66"   # numbers  — orange
_SYN_FN = "#61afef"   # functions/builtins — blue
_SYN_CONST = "#56b6c2"   # true/false/None — cyan

# Keyword sets for syntax highlighting
_PY_KW = frozenset({
    'False', 'None', 'True', 'and', 'as', 'assert', 'async', 'await',
    'break', 'class', 'continue', 'def', 'del', 'elif', 'else', 'except',
    'finally', 'for', 'from', 'global', 'if', 'import', 'in', 'is',
    'lambda', 'nonlocal', 'not', 'or', 'pass', 'raise', 'return', 'self',
    'try', 'while', 'with', 'yield',
})
_PY_BUILTIN = frozenset({
    'bool', 'bytes', 'dict', 'enumerate', 'filter', 'float', 'frozenset',
    'getattr', 'hasattr', 'input', 'int', 'isinstance', 'issubclass', 'len',
    'list', 'map', 'max', 'min', 'next', 'object', 'open', 'print', 'range',
    'reversed', 'set', 'setattr', 'sorted', 'str', 'sum', 'super', 'tuple',
    'type', 'vars', 'zip',
})
_JS_KW = frozenset({
    'async', 'await', 'break', 'case', 'catch', 'class', 'const', 'continue',
    'debugger', 'default', 'delete', 'do', 'else', 'export', 'extends',
    'false', 'finally', 'for', 'from', 'function', 'if', 'import', 'in',
    'instanceof', 'let', 'new', 'null', 'of', 'return', 'static', 'super',
    'switch', 'this', 'throw', 'true', 'try', 'typeof', 'undefined', 'var',
    'void', 'while', 'yield',
})
_GENERIC_KW = frozenset({
    'if', 'else', 'for', 'while', 'return', 'class', 'function', 'import',
    'export', 'const', 'let', 'var', 'def', 'async', 'await', 'true',
    'false', 'null', 'True', 'False', 'None', 'in', 'is', 'not', 'and',
    'or', 'new', 'this', 'try', 'catch', 'finally', 'throw', 'yield',
    'from', 'pass', 'break', 'continue', 'static', 'public', 'private',
    'protected', 'extends', 'void', 'type', 'interface', 'package',
})


def _extract_fenced_code_blocks(text: str) -> list:
    """Return raw fenced-code block bodies from markdown text."""
    if not text:
        return []
    return [
        html.unescape(match.group(2))
        for match in re.finditer(r"```([^\n]*)\n(.*?)```", text, flags=re.DOTALL)
    ]


def _copy_to_clipboard(text: str) -> None:
    QApplication.clipboard().setText(text or "")


_ZWSP = "\u200b"
# A run is text with no space in it; inline tags (syntax-colour spans, <code>, <a>) do not end one.
# Matching every run (not only long ones) keeps a match from ever starting inside a tag.
_RUN_RE = re.compile(r"(?:<[^>]+>|&[#\w]+;|[^\s<&\u200b])+")
_RUN_PIECE_RE = re.compile(r"(<[^>]+>)|([_,;=.:/?|()\-])|(&[#\w]+;|[^<&])")


def _soften(markup: str) -> str:
    """Let long unbroken tokens (paths, hashes, WKT) wrap instead of being clipped.

    Adds zero-width spaces to the rendered HTML only (after separators, else every 12
    characters), so the raw text the Copy actions use stays clean. Idempotent: a softened
    run no longer counts as long.
    """
    def _run(m):
        run = m.group(0)
        if len(run) < 25:
            return run
        pieces = _RUN_PIECE_RE.findall(run)
        if sum(1 for tag, _sep, _char in pieces if not tag) < 25:
            return run
        out, since = [], 0
        for tag, sep, char in pieces:
            out.append(tag or sep or char)
            if tag:
                continue
            since = 0 if sep else since + 1
            if sep or since == 12:
                out.append(_ZWSP)
                since = 0
        return "".join(out)

    return _RUN_RE.sub(_run, markup)


def _plain_html(text: str) -> str:
    """User / error / tool text shown literally: indentation kept, long tokens may wrap."""
    return f'<div style="white-space:pre-wrap;">{_soften(html.escape(text))}</div>'


def _selection_text(label) -> str:
    """The label's mouse selection as plain text: no soft-wrap marks, real newlines."""
    return label.selectedText().replace(_ZWSP, "").replace("\u2029", "\n").replace("\u2028", "\n")


class SelectableLabel(QLabel):
    """Transcript text label: clean Ctrl+C, link targets on hover, and cheap size queries.

    Every QLabel.heightForWidth() / sizeHint() call lays the whole rich-text document out
    again (sizeHint() at several trial widths), and the layouts ask many times per frame.
    The answers are cached per width until the text changes. A label whose width the bubble
    has fixed reports its height at that width, not at Qt's wider trial width, which is too
    short as soon as the text wraps.
    """

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self._heights = {}
        # A markdown link's label can differ from its target: show where it really goes.
        self.linkHovered.connect(self._show_link_target)

    def _show_link_target(self, url: str) -> None:
        # Plain text stays on one line; a long or odd target is escaped and allowed to wrap.
        plain = len(url) <= 90 and "<" not in url
        self.setToolTip(url if plain else f"<qt>{html.escape(_soften(url))}</qt>")

    def setText(self, text: str) -> None:
        self._heights = {}
        super().setText(text)

    def changeEvent(self, event):
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._heights = {}
        super().changeEvent(event)

    def heightForWidth(self, width: int) -> int:
        height = self._heights.get(width)
        if height is None:
            height = self._heights[width] = super().heightForWidth(width)
        return height

    def sizeHint(self):
        width = self.minimumWidth()
        if width > 0 and width == self.maximumWidth():
            return QSize(width, self.heightForWidth(width))
        return super().sizeHint()

    def minimumSizeHint(self):
        return self.sizeHint() if self.minimumWidth() == self.maximumWidth() else super().minimumSizeHint()

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Copy) and self.hasSelectedText():
            _copy_to_clipboard(_selection_text(self))
            return
        super().keyPressEvent(event)


def _build_code_context_menu(parent, code_blocks: list, copy_message: str = "", selection: str = ""):
    """Build an opaque context menu for copying the selection, code blocks or the message text."""
    menu = QMenu(parent)
    menu.setStyleSheet(menu_qss())
    title = menu.addAction(
        QCoreApplication.translate("MessageBubble", "Code block")
        if code_blocks else QCoreApplication.translate("MessageBubble", "Message")
    )
    title.setEnabled(False)

    for index, code in enumerate(code_blocks):
        label = (
            QCoreApplication.translate("MessageBubble", "Copy code")
            if len(code_blocks) == 1
            else QCoreApplication.translate("MessageBubble", "Copy code block {number}").format(number=index + 1)
        )
        action = menu.addAction(label)
        action.triggered.connect(lambda _checked=False, c=code: _copy_to_clipboard(c))

    if copy_message:
        if code_blocks:
            menu.addSeparator()
        action = menu.addAction(QCoreApplication.translate("MessageBubble", "Copy message"))
        action.triggered.connect(lambda _checked=False, t=copy_message: _copy_to_clipboard(t))
    if selection:
        action = menu.addAction(QCoreApplication.translate("MessageBubble", "Copy selection"))
        action.triggered.connect(lambda _checked=False, t=selection: _copy_to_clipboard(t))
    return menu


def _show_code_context_menu(parent, label, pos, text: str):
    blocks = _extract_fenced_code_blocks(text)
    selection = _selection_text(label) if label.hasSelectedText() else ""
    if not blocks and not text and not selection:
        return
    menu = _build_code_context_menu(parent, blocks, copy_message=text, selection=selection)
    menu.exec(label.mapToGlobal(pos))


def _highlight_code(body: str, lang: str) -> str:
    """Apply One Dark syntax coloring to an html-escaped code body.

    Unescape → match raw text → re-escape non-slot segments → restore slots.
    This avoids &quot; / &lt; confusion when matching string literals.
    """
    import html as _h

    raw = _h.unescape(body)
    slots: list = []

    def save(raw_text: str, color: str, italic: bool = False) -> str:
        i = len(slots)
        st = f"color:{color};"
        if italic:
            st += "font-style:italic;"
        slots.append(f'<span style="{st}">{_h.escape(raw_text)}</span>')
        # Wrap digits in letters so \b word-boundary can't match inside the marker
        return f"\x01S{i:06d}E\x01"

    # 1. Triple-quoted strings (Python)
    raw = re.sub(
        r'(""".*?"""|\'\'\'.*?\'\'\')',
        lambda m: save(m.group(0), _SYN_STR),
        raw, flags=re.DOTALL,
    )

    # 2. Comments — language-aware
    _HASH_LANGS = {'python', 'py', 'bash', 'sh', 'shell', 'r', 'yaml', 'toml', 'ruby'}
    _SLASH_LANGS = {'javascript', 'js', 'typescript', 'ts', 'java', 'c', 'cpp',
                    'go', 'rust', 'kotlin', 'swift', 'css', 'scss', 'sql'}
    if lang in _HASH_LANGS:
        raw = re.sub(r'(#[^\n]*)', lambda m: save(m.group(0), _SYN_CMT, italic=True), raw)
    elif lang in _SLASH_LANGS:
        raw = re.sub(r'(//[^\n]*)', lambda m: save(m.group(0), _SYN_CMT, italic=True), raw)
        raw = re.sub(r'(/\*.*?\*/)', lambda m: save(m.group(0), _SYN_CMT, italic=True), raw, flags=re.DOTALL)
    else:
        raw = re.sub(r'(#[^\n]*|//[^\n]*)', lambda m: save(m.group(0), _SYN_CMT, italic=True), raw)

    # 3. Double-quoted strings
    raw = re.sub(r'("(?:[^"\\\\]|\\\\.)*")', lambda m: save(m.group(0), _SYN_STR), raw)

    # 4. Single-quoted strings (min 2 chars, avoids contractions)
    raw = re.sub(r"('(?:[^'\\\\\n]|\\\\.){1,300}')", lambda m: save(m.group(0), _SYN_STR), raw)

    # 5. Numbers (hex, float, int, scientific)
    raw = re.sub(
        r'\b(0x[0-9a-fA-F]+|\d+\.?\d*(?:[eE][+-]?\d+)?)\b',
        lambda m: save(m.group(0), _SYN_NUM),
        raw,
    )

    # 6. Keyword / builtin sets
    if lang in ('python', 'py'):
        kw, bi = _PY_KW, _PY_BUILTIN
    elif lang in ('javascript', 'js', 'typescript', 'ts'):
        kw, bi = _JS_KW, frozenset()
    else:
        kw, bi = _GENERIC_KW, frozenset()

    # 6a. Function calls — color name blue unless it's a keyword
    def _fn_call(m):
        w = m.group(1)
        if w in kw:
            return m.group(0)
        return save(w, _SYN_FN) + '('

    raw = re.sub(r'\b([A-Za-z_]\w*)\s*\(', _fn_call, raw)

    # 6b. Keywords and builtins (remaining words)
    def _kw_sub(m):
        w = m.group(0)
        if w in kw:
            return save(w, _SYN_KW)
        if w in bi:
            return save(w, _SYN_FN)
        return w

    raw = re.sub(r'\b[A-Za-z_]\w*\b', _kw_sub, raw)

    # 7. Re-escape plain text, preserve slot markers intact
    _SLOT_RE = re.compile(r'(\x01S\d{6}E\x01)')
    parts = _SLOT_RE.split(raw)
    out = "".join(
        p if _SLOT_RE.fullmatch(p) else _h.escape(p, quote=False)
        for p in parts
    )

    # 8. Restore slots
    for i, s in enumerate(slots):
        out = out.replace(f"\x01S{i:06d}E\x01", s)

    return out


def _render_md_table(match) -> str:
    """Convert a markdown table to a bounded overflow-safe monospace block.

    QLabel's rich-text table layout can let wide cells paint over later columns.
    A preformatted block keeps each row as one clipped/overflowing line instead
    of asking Qt to solve column layout.
    """
    raw = match.group(0)
    rows = md_table_rows(html.unescape(raw))
    if not rows:
        return raw

    cols = max(len(row) for row in rows)
    widths = []
    for i in range(cols):
        widths.append(max(len(row[i]) if i < len(row) else 0 for row in rows))

    def fmt_row(row: list) -> str:
        padded = []
        for i in range(cols):
            value = row[i] if i < len(row) else ""
            padded.append(value.ljust(widths[i]))
        return "  ".join(padded).rstrip()

    rendered_lines = [fmt_row(rows[0])]
    rendered_lines.append("  ".join("-" * max(3, w) for w in widths).rstrip())
    rendered_lines.extend(fmt_row(row) for row in rows[1:])
    table_text = "\n".join(rendered_lines)

    pre_style = (
        f"margin:0; color:{_TEXT_2}; font-size:{fs(12)}px; line-height:145%; "
        f"font-family:{MONO_STACK}; white-space:pre;"
    )
    return (
        f'<table width="100%" cellspacing="0" cellpadding="0" '
        f'style="background:{_SURFACE_2}; margin:8px 0; border:1px solid {_BORDER};">'
        f'<tr><td style="padding:8px 10px;"><pre style="{pre_style}">{html.escape(table_text)}</pre></td></tr>'
        f'</table>'
    )


_CODE_SPAN_RE = re.compile(r"`([^`]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
# Runs on html-escaped text: stop at an escaped quote or angle bracket.
_URL_RE = re.compile(r"https?://(?:(?!&(?:quot|lt|gt|#x27);)\S)+")
# Emphasis must hug its text, so "a * b * c", "x ** 2" and "*.shp, *.gpkg" stay literal.
_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC_RE = re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])")
_STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_LIST_ITEM_RE = re.compile(r"(?m)^([ \t]*)([-*]|\d+\.) (.+)$")


def _inline_spans(safe: str) -> str:
    """Inline code, links, bold, italic and strike-through on html-escaped text.

    Code spans and URLs are set aside first, so a ``*`` or ``~`` inside them
    (QGIS expressions, file globs) is never read as emphasis and dropped.
    """
    kept = []

    def _keep(markup: str) -> str:
        kept.append(markup)
        return f"\x02{len(kept) - 1}\x02"

    def _link(url: str, label: str) -> str:
        return _keep(f'<a href="{url}" style="color:{_BLUE};">{label}</a>')

    def _bare_url(m):
        url = m.group(0).rstrip(".,:!?)*")
        if url.endswith("://"):
            return m.group(0)
        return _link(url, url) + m.group(0)[len(url):]

    safe = _CODE_SPAN_RE.sub(
        lambda m: _keep(
            f'<code style="background:{_SURFACE_2}; color:{_TEXT}; '
            f'border:1px solid {_BORDER}; '
            f'border-radius:3px; padding:1px 4px; font-family:{MONO_STACK}; '
            f'font-size:{fs(11.5)}px;">{m.group(1)}</code>'
        ),
        safe,
    )
    safe = _MD_LINK_RE.sub(lambda m: _link(m.group(2), m.group(1)), safe)
    safe = _URL_RE.sub(_bare_url, safe)
    safe = _BOLD_RE.sub(r"<b>\1</b>", safe)
    safe = _ITALIC_RE.sub(r"<i>\1</i>", safe)
    safe = _STRIKE_RE.sub(r"<s>\1</s>", safe)
    return re.sub(r"\x02(\d+)\x02", lambda m: kept[int(m.group(1))], safe)


def _list_items(safe: str) -> str:
    """``- item`` / ``* item`` / ``1. item`` lines → indented rows; two spaces of indent is one level."""
    def _item(m):
        depth = min(len(m.group(1).replace("\t", "  ")) // 2, 4)
        marker = "•" if m.group(2) in "-*" else m.group(2)
        return (
            f'<div style="margin:2px 0 2px {14 + 14 * depth}px; color:{_TEXT};">'
            f'<span style="color:{_TEXT_3};">{marker}&nbsp;&nbsp;</span>{m.group(3)}</div>'
        )

    return _LIST_ITEM_RE.sub(_item, safe)


def _md_to_html(text: str, lead: bool = True) -> str:
    """Convert a small subset of Markdown to HTML, safe for QLabel RichText.

    ``lead=False`` is for text that continues an answer in a further label: Qt applies the
    wrapper's line height to the first block only, so only the answer's opening block gets it.

    Processing order:
    1. html.escape the whole string so < > & are safe.
    2. Extract and replace code blocks (```...```) with placeholders to
       protect their content from further substitution.
    3. Apply inline patterns (bold, italic, inline code, headings, list items).
    4. Convert remaining newlines to <br>.
    5. Restore code block placeholders.
    """
    safe = html.escape(text)

    code_blocks = []

    def _save_code_block(m):
        body = m.group(2)
        lang = (m.group(1) or "").strip().lower()

        highlighted = _highlight_code(body, lang)

        header = (
            f'<tr><td style="background:{_SYN_CHROME}; padding:5px 12px;">'
            f'<span style="color:{_SYN_CMT}; font-family:{MONO_STACK}; font-size:{fs(10)}px;">'
            f'{lang.upper() or "CODE"}</span></td></tr>'
        )
        rendered = (
            f'<table width="100%" cellspacing="0" cellpadding="0" '
            f'style="background:{_SYN_BG}; margin:8px 0; border:1px solid {_SYN_BORDER};">'
            f'{header}'
            f'<tr><td style="padding:10px 12px;">'
            f'<pre style="margin:0; font-family:{MONO_STACK}; font-size:{fs(12)}px; '
            f'line-height:150%; color:{_SYN_TEXT}; white-space:pre-wrap;">{highlighted}</pre>'
            f'</td></tr></table>'
        )
        placeholder = f"\x00CODE{len(code_blocks)}\x00"
        code_blocks.append(rendered)
        return placeholder

    safe = re.sub(r"```([^\n]*)\n(.*?)```", _save_code_block, safe, flags=re.DOTALL)

    table_blocks = []

    def _save_table_block(m):
        rendered = _render_md_table(m)
        placeholder = f"\x00TABLE{len(table_blocks)}\x00"
        table_blocks.append(rendered)
        return placeholder

    # Markdown tables must be protected before inline-code conversion. Otherwise
    # a table cell containing `code` becomes literal <code style=...> text inside
    # the preformatted table block.
    safe = TABLE_RE.sub(_save_table_block, safe)

    # Headings — inline bold, not block dividers; keeps prose flow natural
    safe = re.sub(
        r"(?m)^### (.+)$",
        lambda m: (f'<div style="color:{_TEXT}; font-size:{fs(13)}px; font-weight:600; '
                   f'margin:10px 0 2px 0;">{m.group(1)}</div>'),
        safe,
    )
    safe = re.sub(
        r"(?m)^## (.+)$",
        lambda m: (f'<div style="color:{_TEXT}; font-size:{fs(14.5)}px; font-weight:600; '
                   f'margin:12px 0 4px 0;">{m.group(1)}</div>'),
        safe,
    )
    safe = re.sub(
        r"(?m)^# (.+)$",
        lambda m: (f'<div style="color:{_TEXT}; font-size:{fs(16)}px; font-weight:600; '
                   f'margin:12px 0 4px 0;">{m.group(1)}</div>'),
        safe,
    )

    # Block quote lines and horizontal rules.
    safe = re.sub(
        r"(?m)^&gt; ?(.*)$",
        lambda m: (
            f'<div style="margin:2px 0 2px 4px; color:{_TEXT_2};">'
            f'<span style="color:{_TEXT_3};">│&nbsp;</span>{m.group(1)}</div>'
        ),
        safe,
    )
    safe = re.sub(
        r"(?m)^ {0,3}(?:-{3,}|\*{3,}|_{3,})[ \t]*$",
        f'<div style="margin:8px 0; font-size:1px; background-color:{_BORDER};">&nbsp;</div>',
        safe,
    )

    safe = _inline_spans(_list_items(safe))

    safe = _wrap_loose_text(safe)

    for i, block in enumerate(code_blocks):
        safe = safe.replace(f"\x00CODE{i}\x00", block)
    for i, block in enumerate(table_blocks):
        safe = safe.replace(f"\x00TABLE{i}\x00", block)

    # Wrap in prose container for consistent line-height and font
    return _soften(
        f'<div style="{"line-height:160%; " if lead else ""}font-size:{fs(13)}px; color:{_TEXT};'
        f' font-family:{sans_family()};">'
        f'{safe}</div>'
    )


_BLOCK_RE = re.compile(r"(<div[^>]*>.*?</div>|\x00(?:CODE|TABLE)\d+\x00)", re.DOTALL)


def _wrap_loose_text(safe: str) -> str:
    """Put every run of text between blocks into its own ``<p>``.

    Qt rich text glues loose text onto the preceding block ("HeadingText"),
    and a ``<br>`` beside a block renders as a full blank line — so blocks
    keep their own margins and the text between them becomes paragraphs.
    The divs produced above are never nested, so a lazy match is enough.
    """
    out = []
    for i, seg in enumerate(_BLOCK_RE.split(safe)):
        if i % 2:
            out.append(seg)
            continue
        # A blank line starts a new paragraph; "<br><br>" would leave a full empty line.
        for para in re.split(r"\n\s*\n", seg.strip("\n")):
            if para.strip():
                out.append(f'<p style="margin:0 0 8px 0;">{para.strip(chr(10)).replace(chr(10), "<br>")}</p>')
    # The last paragraph's bottom margin would only pad the end of the message.
    if out and out[-1].startswith('<p style="margin:0 0 8px 0;">'):
        out[-1] = out[-1].replace("margin:0 0 8px 0;", "margin:0;", 1)
    return "".join(out)


def _count_complete_fenced_blocks(text: str) -> int:
    """Count complete fenced code blocks (both opening and closing ``` present)."""
    if not text:
        return 0
    return len(re.findall(r"```[^\n]*\n.*?```", text, re.DOTALL))


def _count_complete_tables(text: str) -> int:
    """Count complete markdown tables (at least 2 |…| rows)."""
    if not text:
        return 0
    return len(re.findall(r"(?m)(?:^\|[^\n]*\n){2,}(?:^\|[^\n]*)?", text))


class MessageBubble(QFrame):
    """A single message bubble with alignment and optional markdown rendering."""

    def __init__(
        self,
        text: str,
        sender_name: str = "",
        is_user: bool = False,
        is_error: bool = False,
        is_tool: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.text = text
        self.sender_name = sender_name
        self.is_user = is_user
        self.is_error = is_error
        self.is_tool = is_tool
        # Streaming optimization: keep last-processed state to avoid O(N²) md.
        self._last_text = ""
        self._last_html = ""
        # Auto-format: switch to full _md_to_html once a complete fenced block/table appears.
        self._auto_format = False
        self._build_ui()
        self._animate_entrance()

    def _build_ui(self):
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        if self.is_error:
            bg_color = "#2a1c1f"
            text_color = _DANGER
            border_color = "#4a2a30"
            border_radius = "10px"
        elif self.is_tool:
            bg_color = _SURFACE
            text_color = _TEXT_2
            border_color = _BORDER_SOFT
            border_radius = "10px"
        elif self.is_user:
            bg_color = _SURFACE_2
            text_color = _TEXT
            border_color = _SURFACE_2
            border_radius = "14px"
        else:
            bg_color = "transparent"
            text_color = _TEXT
            border_color = "transparent"
            border_radius = "0px"

        self.setStyleSheet(f"""
            MessageBubble {{
                background-color: {bg_color};
                border: 1px solid {border_color};
                border-radius: {border_radius};
                padding: 0px;
            }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 9, 14, 9)
        layout.setSpacing(0)

        initial_html = _plain_html(self.text) if self.text else ""

        self.text_label = SelectableLabel(initial_html)
        self.text_label.setWordWrap(True)
        self.text_label.setMinimumWidth(0)  # allow label to shrink to viewport width
        self.text_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.text_label.setTextFormat(Qt.TextFormat.RichText)
        self.text_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextBrowserInteraction | Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.text_label.setOpenExternalLinks(True)
        self.text_label.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.text_label.customContextMenuRequested.connect(self._show_context_menu)

        font = QFont()
        font.setPixelSize(fs(13))
        if self.is_tool:
            font = mono_font(12)
        self.text_label.setFont(font)
        family = MONO_STACK if self.is_tool else sans_family()
        self.text_label.setStyleSheet(f"""QLabel {{
            color: {text_color};
            background: transparent;
            border: none;
            font-family: {family};
            font-size: {fs(12 if self.is_tool else 13)}px;
        }}""")

        layout.addWidget(self.text_label)

        # Hover-to-download for agent answers: save the response as Markdown.
        if not self.is_user and not self.is_tool:
            HoverDownloadButton(
                self, self._save, tooltip=QCoreApplication.translate("MessageBubble", "Save response (.md)")
            )

    def _save(self):
        text = self.text or self._last_text or ""
        return save_text(self, text, _safe_name(text.split("\n", 1)[0], "response", ".md"))

    def _show_context_menu(self, pos):
        text = self.text or self._last_text or ""
        _show_code_context_menu(self, self.text_label, pos, text)

    def _animate_entrance(self):
        # Only animate bubbles that have text at creation (user msgs, errors, tool msgs).
        # Streaming agent bubbles start empty — skip animation to avoid flicker during
        # token delivery and the double-fade when finalize_text is called.
        if not self.text:
            return

        opacity_effect = QGraphicsOpacityEffect(self)
        opacity_effect.setOpacity(0.0)
        self.setGraphicsEffect(opacity_effect)

        self._entrance_anim = QPropertyAnimation(opacity_effect, b"opacity", self)
        self._entrance_anim.setDuration(160)
        self._entrance_anim.setStartValue(0.0)
        self._entrance_anim.setEndValue(1.0)
        self._entrance_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        # Drop the effect once faded in: a bubble that keeps one is painted from a cached pixmap
        # and can come up blank after it was scrolled out of view and back.
        self._entrance_anim.finished.connect(self._clear_entrance_effect)
        self._entrance_anim.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def _clear_entrance_effect(self):
        try:
            self.setGraphicsEffect(None)
        except RuntimeError:  # bubble already deleted
            pass

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        if hasattr(self, "text_label") and self.layout():
            m = self.layout().contentsMargins()
            inner_w = width - m.left() - m.right()
            if inner_w > 0:
                lh = self.text_label.heightForWidth(inner_w)
                if lh > 0:
                    return lh + m.top() + m.bottom()
        return -1

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Fix label render width so word-wrap displays correctly.
        # No updateGeometry() here — hasHeightForWidth handles layout sizing.
        if hasattr(self, "text_label") and self.layout():
            m = self.layout().contentsMargins()
            w = event.size().width() - m.left() - m.right()
            if w > 0:
                self.text_label.setFixedWidth(w)

    def set_text(self, text: str):
        self.text = text
        self.text_label.setText(_plain_html(text))

    def set_streaming_text(self, text: str):
        """Streaming path — delta-only markdown + cursor, auto-promotes to full.

        Uses fast delta-only rendering until a complete fenced code block or
        markdown table arrives, then switches to full _md_to_html() so syntax
        highlighting and table formatting appear live during the stream.
        """
        cursor = f'<span style="color:{_TEXT_3};font-weight:300;">|</span>'

        # Auto-promote: once we see a complete fenced block or table, switch to
        # full markdown rendering so syntax highlighting and tables appear live.
        if not self._auto_format:
            blocks = _count_complete_fenced_blocks(text)
            tables = _count_complete_tables(text)
            if blocks > 0 or tables > 0:
                self._auto_format = True

        if self._auto_format:
            # Full render — the text changes are incremental, re-parsing is fine.
            self._last_text = text
            self._last_html = _md_to_html(text) if text else ""
            self.text_label.setText(self._last_html + cursor)
            return

        # Fast delta path — only the new text needs markdown processing.
        delta = text[len(self._last_text):]
        self._last_text = text
        if not delta:
            self.text_label.setText(self._last_html + cursor)
            return

        html_delta = html.escape(delta)

        processed = _inline_spans(_list_items(html_delta)).replace("\n", "<br>")
        self._last_html += processed
        self.text_label.setText(self._last_html + cursor)

    def finalize_text(self, text: str):
        """Stream end — full markdown render, cursor removed, geometry updated."""
        self.text = text
        # Reset streaming state so a later set_streaming_text starts fresh.
        self._last_text = ""
        self._last_html = ""
        self._auto_format = False
        if not self.is_user and not self.is_tool and not self.is_error:
            self.text_label.setText(_md_to_html(text))
        else:
            self.text_label.setText(_plain_html(text))


class MessageContainer(QWidget):
    """Container for a bubble with optional sender label.

    - User messages: right-aligned pill (max 280px).
    - Agent / tool / error messages: left-aligned, full width.
    """

    def __init__(
        self,
        text: str,
        sender_name: str = "",
        is_user: bool = False,
        is_error: bool = False,
        is_tool: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self._is_user = is_user
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 0, 16, 0)
        outer.setSpacing(2)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)

        self.bubble = MessageBubble(text, sender_name, is_user, is_error, is_tool)

        if is_user:
            self.bubble.setMaximumWidth(440)
            self.bubble.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Minimum)
            row.addStretch(1)
            row.addWidget(self.bubble)
        else:
            self.bubble.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
            row.addWidget(self.bubble)

        outer.addLayout(row)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._is_user:
            # A left gutter keeps user and agent bubbles apart when the dock is narrower than the 440 px cap.
            self.bubble.setMaximumWidth(max(120, min(440, int((event.size().width() - 32) * 0.85))))

    def set_streaming_text(self, text: str):
        self.bubble.set_streaming_text(text)

    def finalize_text(self, text: str):
        self.bubble.finalize_text(text)
