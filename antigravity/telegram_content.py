"""Build bounded, plain-text Telegram messages from verified user-visible content."""

import re
import unicodedata
from urllib.parse import unquote, urlsplit

DEFAULT_TITLE = "Codex chat"
NOTIFICATION_LIMIT = 1500
REPLY_LIMIT = 3500
INPUT_LIMIT = 32768
OPEN_CODEX = "See the Codex chat for details."
PROVIDERS = {"Codex", "Claude", "Antigravity"}

NOTIFICATION_TEXT = {
    "completed": "Task completed. See the Codex chat for details.",
    "decision": "Open the Codex chat to review the question.",
}
NOTIFICATION_HEADER = {
    "completed": ("✅", "Done"),
    "decision": ("❓", "Reply needed"),
}
GENERIC_TITLES = {
    "codex", "codex chat", "chat codex", "new chat", "untitled", "untitled chat",
    # Localized defaults are recognized in input from existing chats.
    "\u0447\u0430\u0442 codex",
    "\u043d\u043e\u0432\u044b\u0439 \u0447\u0430\u0442",
    "\u0431\u0435\u0437 \u043d\u0430\u0437\u0432\u0430\u043d\u0438\u044f",
}

SECRET = re.compile(
    r"\b(?:bearer|basic)\s+[\w+/=.-]{8,}"
    r"|\b(?:[\w.-]*(?:token|passwd|password|secret|api[_ -]?key|private[_ -]?key|credential)[\w.-]*"
    r"|\u043f\u0430\u0440\u043e\u043b\u044c|\u0442\u043e\u043a\u0435\u043d"
    r"|\u0441\u0435\u043a\u0440\u0435\u0442"
    r"|\u043a\u043b\u044e\u0447 \u0434\u043e\u0441\u0442\u0443\u043f\u0430|authorization|cookie"
    r"|session[_ -]?id)"
    r"[\"']?\s*(?:[:=]|\bis\b)\s*[^\s,;]+"
    r"|\b(?:gh[pousr]_|github_pat_|xox[baprs]-|sk[-_]|AIza|AKIA|ASIA|hf_|ya29\.|npm_)"
    r"[\w.-]{8,}"
    r"|\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"
    r"|\b\d{6,}:[\w-]{20,}"
    r"|\b[A-Za-z0-9+/=_-]{44,}\b",
    re.IGNORECASE,
)
SECRET_WORD = re.compile(
    r"\b(?:password|passwd|credentials?|passphrase|api[_ -]?keys?|private[_ -]?keys?|"
    r"bearer|access[_ -]?token|\u043f\u0430\u0440\u043e\u043b\w*|\u0442\u043e\u043a\u0435\u043d\w*"
    r"|\u0441\u0435\u043a\u0440\u0435\u0442\w*)\b",
    re.IGNORECASE,
)
SECRET_BLOCK = re.compile(
    r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)",
    re.IGNORECASE | re.DOTALL,
)
HIDDEN_BLOCK = re.compile(
    r"<(analysis|think|reasoning|tool(?:[_-](?:call|result|output))?|system|developer|"
    r"oai-mem-citation|codex_delegation|source_thread_id|input)(?![\w-])[^>]*>.*?(?:</\1\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
DUMP_START = re.compile(
    r"^(?:[\[{]$|traceback\s*\(|(?:tool output|tool result|stderr|stdout|analysis|reasoning|"
    r"command output|chunk ID|chain of thought)\s*:|(?:\{\s*)?[\x22']?(?:command|arguments|"
    r"recipient_name|tool_call|tool_result|analysis|hidden_reasoning)[\x22']?\s*[:=])",
    re.IGNORECASE,
)
DUMP_LINE = re.compile(
    r"^(?:[$%>]|(?:cd|curl|ssh|sudo|python3?|bash|zsh|export|setenv|git)\s+\S|"
    r"(?:DEBUG|TRACE|ERROR|WARN|INFO)\s*[:\[]|\[?(?:19|20)\d\d-\d\d-\d\d[T ]\d\d:|"
    r"(?:def|class|import|from|function|const|let|return)\s+\w+.*[=:{;(]|"
    r"(?:\+\+\+ |--- |@@ |diff --git )|(?:\[|\{)\s*[\"'{\[])",
    re.IGNORECASE,
)
LOCAL_PATH = re.compile(
    r"(?<![\w/])(?:(?:file|codex|sandbox|vscode(?:-insiders)?|plugin|app|smb)://[^\s)`>]+|"
    r"[A-Za-z]:[/\\][^\s)`>]+|\\\\[^\s)`>]+|"
    r"(?:~|\$HOME)/[^\s)`>]+|/(?:[\w.-]+/)+[^\s)`>]+|"
    r"/(?:Users|home|private|tmp|var|etc|Volumes|opt|mnt|root|Applications)/[^\s)`>]+)",
    re.IGNORECASE,
)
LINK = re.compile(
    r"!?\[([^\]\r\n]{1,200})\]\((?:<([^>\r\n]+)>|([^\s)]+))\)"
    r"|(?<![\w])https?://[^\s<>`]+",
    re.IGNORECASE,
)
PUBLIC_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
PRIVATE_HOST = re.compile(
    r"(?:^|\.)(?:localhost|local|localdomain|internal|intranet|lan|corp|test|example|invalid|onion)"
    r"(?:\.|$)|(?:^|\.)(?:gitlab|bls|xwiki|svn|testbot)\."
)
PROMPT_START = re.compile(
    r"^(?:please|can you|could you|would you|i need you|i want you|you are|"
    r"\u043f\u043e\u0436\u0430\u043b\u0443\u0439\u0441\u0442\u0430"
    r"|\u043c\u043e\u0436\u0435\u0448\u044c(?: \u043b\u0438)?"
    r"|\u043c\u043e\u0436\u0435\u0442(?:\u0435)? \u043b\u0438|\u043f\u0440\u043e\u0432\u0435\u0440\u044c"
    r"|\u043f\u0440\u043e\u0432\u0435\u0440\u044c\u0442\u0435|\u0441\u0434\u0435\u043b\u0430\u0439"
    r"|\u0441\u0434\u0435\u043b\u0430\u0439\u0442\u0435|"
    r"\u043d\u0430\u0439\u0434\u0438|\u043d\u0430\u0439\u0434\u0438\u0442\u0435"
    r"|\u0438\u0441\u043f\u043e\u043b\u044c\u0437\u0443\u0439|\u0438\u0441\u043f\u0440\u0430\u0432\u044c"
    r"|\u0440\u0430\u0441\u0441\u043a\u0430\u0436\u0438|\u043d\u0430\u043f\u0438\u0448\u0438"
    r"|\u0434\u043e\u0431\u0430\u0432\u044c|\u043e\u0442\u043a\u0440\u043e\u0439"
    r"|\u043c\u043d\u0435 \u043d\u0443\u0436\u043d\u043e)\b",
    re.IGNORECASE,
)


def _normalized(value):
    return "".join(
        char for char in unicodedata.normalize("NFC", value)
        if char in "\n\r\t" or unicodedata.category(char) not in {"Cc", "Cf", "Cs"}
    )


def _sensitive(value):
    # Check both the display text and tokens made from compatibility characters.
    check = unicodedata.normalize("NFKC", value)
    return bool(SECRET.search(check))


def safe_title(title, *, max_length=60):
    if not isinstance(title, str) or len(title) > max_length or len(title.splitlines()) != 1:
        return DEFAULT_TITLE
    display = " ".join(_normalized(title).split())
    if (
        not display or display.casefold() in GENERIC_TITLES or _sensitive(display)
        or SECRET_WORD.search(display) or LOCAL_PATH.search(display) or PROMPT_START.match(display)
        or any(mark in display for mark in ("<", ">", "://", "\\", "/", "`"))
    ):
        return DEFAULT_TITLE
    return display


def _public_url(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (
            parts.scheme not in {"https", "http"} or not host or not PUBLIC_HOST.fullmatch(host)
            or PRIVATE_HOST.search(host) or parts.username is not None or parts.port is not None
        ):
            return ""
        decoded_path = unquote(parts.path)
        decoded_fragment = unquote(parts.fragment)
        if (
            _sensitive(decoded_path + "#" + decoded_fragment)
            or SECRET_WORD.search(decoded_path + "#" + decoded_fragment)
            or LOCAL_PATH.search(decoded_fragment)
            or re.search(r"/(?:Users|home|private|tmp|var|etc|Volumes|root)/", decoded_path, re.I)
        ):
            return ""
    except ValueError:
        return ""
    # Query strings may carry opaque invitation, download, or authentication tokens.
    return parts._replace(query="").geturl()


PRIVATE_FLAGS = (
    "hidden", "isHidden", "is_hidden", "isSubagent", "is_subagent",
    "secret", "isSecret", "is_secret", "internal", "isInternal", "is_internal",
    "approval", "isApproval", "is_approval", "requiresApproval", "requires_approval",
)


def public_item(item):
    """Reject protected content anywhere in a parsed native item."""
    if not isinstance(item, dict):
        return False
    pending = [item]
    while pending:
        value = pending.pop()
        if isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, dict):
            if (
                value.get("visibility") not in (None, "user", "public")
                or value.get("type") in ("approval", "requestApproval", "request_approval")
                or any(value.get(flag) is not None and value[flag] is not False for flag in PRIVATE_FLAGS)
            ):
                return False
            pending.extend(value.values())
    return True


def _body(text, *, question=False, input_limit=INPUT_LIMIT):
    if not isinstance(text, str) or not text:
        return "", False
    if len(text) > input_limit:
        return "", True
    if "\x00" in text or any(unicodedata.category(char) == "Cs" for char in text):
        return "", True
    text = _normalized(text)
    text, hidden = HIDDEN_BLOCK.subn("", text)
    text, private_keys = SECRET_BLOCK.subn("", text)
    omitted = bool(hidden or private_keys)
    lines = []
    fence = ""
    for line in text.splitlines():
        stripped = line.strip()
        marker = stripped[:3]
        if marker in {"```", "~~~"}:
            if not fence:
                fence = marker
            elif marker == fence:
                fence = ""
            omitted = True
            continue
        if fence:
            continue
        if DUMP_START.match(stripped):
            omitted = True
            break
        if DUMP_LINE.match(stripped) or line.startswith(("\t", "    ")):
            omitted = True
            continue

        def clean_link(match):
            nonlocal omitted
            label, quoted, plain = match.groups()
            url = quoted or plain
            suffix = ""
            if url is None:
                raw = match[0]
                url = raw.rstrip(".,;!?)]")
                suffix = raw[len(url):]
            public = _public_url(url)
            omitted |= public != url
            if label and ("://" in label or label == public):
                label = None
            if label and public:
                return f"{label} — {public}"
            return (public or label or "") + suffix

        # A rendered link can separate a sensitive label from its value with a URL.
        label_text = LINK.sub(lambda match: match[1] or "[link]", stripped)
        label_text = label_text.replace("`", "").replace("*", "").replace("__", "")
        if _sensitive(label_text):
            omitted = True
            continue
        stripped = LINK.sub(clean_link, stripped)
        stripped, paths = LOCAL_PATH.subn("[local path]", stripped)
        omitted |= bool(paths)
        stripped = re.sub(r"^#{1,6}\s+", "", stripped)
        stripped = re.sub(r"(?<!\S)(?:\*\*([^*]+)\*\*|__([^_]+)__(?=\W|$))",
                          lambda match: match[1] or match[2], stripped)
        stripped = stripped.replace("`", "").strip()
        if DUMP_START.match(stripped):
            omitted = True
            break
        if _sensitive(stripped) or (question and SECRET_WORD.search(stripped)):
            omitted = True
            continue
        if stripped or (lines and lines[-1]):
            lines.append(stripped)
    body = "\n".join(lines).strip()
    return (body if any(char.isalnum() for char in body.replace("[local path]", "")) else ""), omitted


def _format(title, event_type, text, limit, provider, *, input_limit=INPUT_LIMIT):
    if provider not in PROVIDERS:
        raise ValueError("Unsupported notification provider")
    icon, status = NOTIFICATION_HEADER[event_type]
    display = safe_title(title)
    if display == DEFAULT_TITLE:
        display = f"{provider} chat"
    header = f"{icon} {display} · {status}\n\n"
    fallback = header + NOTIFICATION_TEXT[event_type].replace("Codex", provider)
    body, omitted = _body(text, question=event_type == "decision", input_limit=input_limit)
    if not body:
        return fallback
    footer = "\n\n" + OPEN_CODEX.replace("Codex", provider)
    if limit is None:
        return header + body + (footer if omitted else "")
    budget = limit - len(header)
    if omitted or len(body) > budget:
        budget -= len(footer)
        if len(body) > budget:
            cut = body[:budget - 1]
            boundary = max(cut.rfind(" "), cut.rfind("\n"))
            body = (cut[:boundary].rstrip() + "…") if boundary > 0 else ""
        if not body:
            return fallback
        body += footer
    return header + body


def format_notification(title, event_type, text, *, provider="Codex"):
    return _format(title, event_type, text, NOTIFICATION_LIMIT, provider)


def format_reply(title, text, *, decision=False, provider="Codex"):
    return _format(title, "decision" if decision else "completed", text, REPLY_LIMIT, provider)


def format_multipart_reply(title, text, *, decision=False, provider="Codex", input_limit=INPUT_LIMIT):
    # The caller's transport splits the result, so the shared presentation limit is unnecessary.
    return _format(title, "decision" if decision else "completed", text, None, provider,
                   input_limit=input_limit)


def decision_text(questions):
    if not isinstance(questions, list) or not questions:
        return None
    parts = []
    for question in questions:
        if not public_item(question):
            return None
        prompt = question.get("question", question.get("title"))
        if not isinstance(prompt, str) or not prompt.strip():
            return None
        options = question.get("options")
        if options is None:
            options = []
        if not isinstance(options, list):
            return None
        lines = [prompt]
        for option in options:
            label = option.get("label") if isinstance(option, dict) else option
            if isinstance(label, str) and label.strip():
                lines.append("• " + label)
        parts.append("\n".join(lines))
    return "\n\n".join(parts)
