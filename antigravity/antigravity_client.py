"""Client for Antigravity Desktop Language Server, agentapi CLI, and local transcripts."""

from collections import OrderedDict
import ipaddress
import json
import os
import stat
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from telegram_content import public_item

if os.name == "nt":
    import win32file
    import winbridge

DEFAULT_PROJECTS_DIR = Path.home() / ".gemini/config/projects"
DEFAULT_BRAIN_DIR = Path.home() / ".gemini/antigravity/brain"
DEFAULT_AGENTAPI_BIN = Path.home() / ".gemini/antigravity/bin" / ("agentapi.exe" if os.name == "nt" else "agentapi")
IDLE_EMPTY_GRACE_SECONDS = 12.0
MAX_RPC_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_RPC_ERROR_BYTES = 64 * 1024
MAX_LIST_PAGES = 50
MAX_TRANSCRIPT_CACHE_ENTRIES = 128
MAX_TRANSCRIPT_CACHE_FILE_BYTES = 16 * 1024 * 1024
MAX_TRANSCRIPT_LINE_BYTES = 4 * 1024 * 1024


class _RejectRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects so CSRF headers are never forwarded to another location."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Redirect blocked ({code})",
            headers,
            fp,
        )


class AntigravityError(Exception):
    """Error raised when Antigravity LS, agentapi, or state lookup fails."""

    def __init__(self, message, *, status_code=None, not_found=False, uncertain=False):
        super().__init__(message)
        self.status_code = status_code
        self.not_found = bool(not_found)
        self.uncertain = bool(uncertain)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _format_questions(tool_call):
    """Format verified public ask_question payload items as plain text."""
    fallback = "Open Antigravity Desktop to review and answer the question."
    if not public_item(tool_call):
        return fallback
    args = tool_call.get("args")
    questions = args.get("questions") if isinstance(args, dict) else None
    if isinstance(questions, str):
        try:
            questions = json.loads(questions)
        except (ValueError, RecursionError):
            if questions.lstrip().startswith(("[", "{")):
                return fallback
            questions = [questions]
    if not isinstance(questions, list) or not questions:
        return "The agent asked a question in Antigravity Desktop."

    blocks = []
    multi = len(questions) > 1
    for idx, item in enumerate(questions, 1):
        if isinstance(item, str):
            blocks.append(f"{idx}. {item.strip()}" if multi else item.strip())
            continue
        if not isinstance(item, dict):
            continue
        if not public_item(item):
            return fallback
        prompt = item.get("question") or item.get("prompt") or item.get("text") or ""
        prompt = str(prompt).strip()
        header = f"{idx}. {prompt}" if (multi and prompt) else (prompt or f"Question {idx}")
        lines = [header]
        options = item.get("options") or []
        if isinstance(options, list):
            for opt_idx, opt in enumerate(options, 1):
                if isinstance(opt, dict):
                    label = str(opt.get("label") or opt.get("title") or opt.get("value") or "").strip()
                    desc = str(opt.get("description") or "").strip()
                    line = f"  {opt_idx}) {label}" + (f" — {desc}" if desc else "")
                else:
                    line = f"  {opt_idx}) {str(opt).strip()}"
                if line.strip():
                    lines.append(line)
        blocks.append("\n".join(lines))

    body = "\n\n".join(block for block in blocks if block.strip())
    if not body:
        body = "The agent asked a question in Antigravity Desktop."
    return (
        f"{body}\n\n"
        "Answer the question in Antigravity Desktop. Updates will resume here after you answer."
    )


class AntigravityClient:
    """ConnectRPC + agentapi + local JSON/JSONL client for Antigravity Desktop."""

    def __init__(
        self,
        ls_address=None,
        csrf_token=None,
        agentapi_exe=None,
        projects_dir=None,
        brain_dir=None,
    ):
        raw_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "") if ls_address is None else ls_address
        self.ls_address = str(raw_addr).strip().rstrip("/")
        self.csrf_token = (
            os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "") if csrf_token is None else str(csrf_token)
        )
        raw_exe = os.environ.get("ANTIGRAVITY_AGENTAPI_EXE", "") if agentapi_exe is None else agentapi_exe
        self.agentapi_exe = str(raw_exe).strip()
        self.projects_dir = Path(projects_dir) if projects_dir is not None else DEFAULT_PROJECTS_DIR
        self.brain_dir = Path(brain_dir) if brain_dir is not None else DEFAULT_BRAIN_DIR
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _RejectRedirectHandler(),
        )
        self._transcript_cache = OrderedDict()

    def _scrub_secret(self, text):
        if not isinstance(text, str):
            return ""
        if self.csrf_token:
            return text.replace(self.csrf_token, "[redacted]")
        return text

    def _base_url(self):
        if not self.ls_address:
            raise AntigravityError("ANTIGRAVITY_LS_ADDRESS is not configured")
        url = (
            self.ls_address
            if self.ls_address.startswith(("http://", "https://"))
            else f"http://{self.ls_address}"
        )
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise AntigravityError("ANTIGRAVITY_LS_ADDRESS must be a valid loopback URL or host:port")
        if parsed.username is not None or parsed.password is not None:
            raise AntigravityError("ANTIGRAVITY_LS_ADDRESS must not include credentials")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise AntigravityError("ANTIGRAVITY_LS_ADDRESS must not include path, query, or fragment")
        host = parsed.hostname.lower()
        if host != "localhost":
            try:
                ip = ipaddress.ip_address(host)
            except ValueError:
                raise AntigravityError("ANTIGRAVITY_LS_ADDRESS must target loopback") from None
            if not ip.is_loopback:
                raise AntigravityError("ANTIGRAVITY_LS_ADDRESS must target loopback")
        return url.rstrip("/")

    def _rpc(self, method, body, timeout=35):
        url = f"{self._base_url()}/product.v1.ConversationService/{method}"
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf_token,
        }
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:
                raw_body = response.read(MAX_RPC_RESPONSE_BYTES + 1)
                if len(raw_body) > MAX_RPC_RESPONSE_BYTES:
                    raise AntigravityError(f"{method} response exceeded size limit")
                payload = json.loads(raw_body.decode("utf-8"))
        except urllib.error.HTTPError as error:
            raw_err = ""
            err_json = {}
            try:
                raw_err = error.read(MAX_RPC_ERROR_BYTES).decode("utf-8", errors="replace")
                parsed = json.loads(raw_err)
                if isinstance(parsed, dict):
                    err_json = parsed
            except (OSError, ValueError, RecursionError):
                pass
            finally:
                error.close()
            code = err_json.get("code")
            not_found = (error.code == 404) or (code == "not_found")
            if isinstance(error.reason, str) and error.reason.startswith("Redirect blocked"):
                raw_detail = error.reason
            else:
                raw_detail = err_json.get("message") or raw_err.strip() or f"HTTP {error.code}"
            detail = self._scrub_secret(str(raw_detail))[:200]
            raise AntigravityError(
                f"{method} failed: {detail}",
                status_code=error.code,
                not_found=not_found,
            ) from None
        except (urllib.error.URLError, OSError, ValueError, RecursionError, TimeoutError) as error:
            raise AntigravityError(f"{method} failed: {type(error).__name__}") from None

        if not isinstance(payload, dict):
            raise AntigravityError(f"{method} returned non-object payload")
        if payload.get("code") == "not_found" and not any(
            key in payload for key in ("id", "conversation", "conversations")
        ):
            msg = self._scrub_secret(str(payload.get("message") or f"{method}: not found"))[:200]
            raise AntigravityError(msg, not_found=True)
        return payload

    def _scan_projects(self):
        """Return (public_projects, project_names_by_id, sidecar_project_ids)."""
        projects = []
        names = {}
        sidecar_ids = set()
        if not self.projects_dir.is_dir():
            return projects, names, sidecar_ids

        for path in sorted(self.projects_dir.glob("*.json")):
            try:
                if os.name == "nt":
                    winbridge.verify_path(path)
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            proj_id = data.get("id")
            if not isinstance(proj_id, str) or not proj_id.strip():
                continue
            proj_id = proj_id.strip()
            if "sidecar" in data:
                sidecar_ids.add(proj_id)
                continue
            raw_name = data.get("name")
            name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "Antigravity project"
            folders = []
            project_resources = data.get("projectResources")
            resources = (
                project_resources.get("resources")
                if isinstance(project_resources, dict)
                else None
            )
            if isinstance(resources, list):
                for res in resources:
                    if not isinstance(res, dict):
                        continue
                    uri = res.get("folderUri")
                    if not uri and isinstance(res.get("gitFolder"), dict):
                        uri = res["gitFolder"].get("folderUri")
                    if isinstance(uri, str) and uri.strip():
                        folders.append(uri.strip())
            names[proj_id] = name
            projects.append({"id": proj_id, "name": name, "folders": folders})

        projects.sort(key=lambda item: (item["name"].casefold(), item["id"]))
        return projects, names, sidecar_ids

    def list_projects(self):
        """List non-sidecar Antigravity projects sorted case-insensitively by name."""
        projects, _, _ = self._scan_projects()
        return projects

    @staticmethod
    def _normalize_conversation(conv, project_names):
        if not isinstance(conv, dict):
            raise AntigravityError("Invalid conversation payload")
        conv_id = conv.get("id")
        if not isinstance(conv_id, str) or not conv_id.strip():
            raise AntigravityError("Conversation payload missing id")
        conv_id = conv_id.strip()
        metadata = conv.get("metadata") if isinstance(conv.get("metadata"), dict) else {}
        annotations = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
        state = conv.get("state") if isinstance(conv.get("state"), dict) else {}

        raw_project_id = metadata.get("projectId")
        project_id = raw_project_id.strip() if isinstance(raw_project_id, str) else ""
        project_name = project_names.get(project_id, "No project") if project_id else "No project"

        raw_title = annotations.get("title") if isinstance(annotations.get("title"), str) else ""
        title = raw_title.strip() or "Antigravity chat"

        raw_parent_id = metadata.get("parentConversationId")
        parent_conversation_id = raw_parent_id.strip() if isinstance(raw_parent_id, str) else ""

        run_state = state.get("runState") if isinstance(state.get("runState"), str) else ""
        update_time = state.get("updateTime") if isinstance(state.get("updateTime"), str) else ""
        return {
            "conversation_id": conv_id,
            "project_id": project_id,
            "project_name": project_name,
            "parent_conversation_id": parent_conversation_id,
            "title": title,
            "run_state": run_state,
            "update_time": update_time,
        }

    def list_conversations(self, project_id=None, max_items=100):
        """List non-archived, non-sidecar top-level conversations via ConversationService."""
        if max_items <= 0:
            return []
        _, project_names, sidecar_ids = self._scan_projects()
        results = []
        seen_ids = set()
        seen_tokens = set()
        page_token = ""
        pages = 0

        while len(results) < max_items and pages < MAX_LIST_PAGES:
            pages += 1
            body = {"pageSize": 100, "includeArchived": False}
            if project_id:
                body["projectId"] = project_id
            if page_token:
                body["pageToken"] = page_token
            payload = self._rpc("ListConversations", body)
            raw_list = payload.get("conversations")
            if not isinstance(raw_list, list) or not raw_list:
                break
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                raw_conv_id = item.get("id")
                if not isinstance(raw_conv_id, str):
                    continue
                conv_id = raw_conv_id.strip()
                if not conv_id or conv_id in seen_ids:
                    continue
                metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                item_project_id = metadata.get("projectId")
                if isinstance(item_project_id, str) and item_project_id.strip() in sidecar_ids:
                    continue
                raw_parent_id = metadata.get("parentConversationId")
                if isinstance(raw_parent_id, str) and raw_parent_id.strip():
                    continue
                seen_ids.add(conv_id)
                results.append(self._normalize_conversation(item, project_names))
                if len(results) >= max_items:
                    break
            next_token = payload.get("nextPageToken")
            if not isinstance(next_token, str) or not next_token or next_token in seen_tokens:
                break
            seen_tokens.add(next_token)
            page_token = next_token

        return results

    def get_conversation(self, conversation_id):
        """Fetch and normalize a single conversation by ID."""
        payload = self._rpc("GetConversation", {"conversationId": conversation_id})
        conv = payload.get("conversation") if isinstance(payload.get("conversation"), dict) else payload
        _, project_names, _ = self._scan_projects()
        return self._normalize_conversation(conv, project_names)

    def create_conversation(self, project_id, title=None, model=None):
        """Create an idle conversation in the given project without sending a prompt."""
        body = {"projectId": project_id}
        if title:
            body["title"] = title
        if model:
            body["model"] = model
        payload = self._rpc("CreateConversation", body)
        conv = payload.get("conversation") if isinstance(payload.get("conversation"), dict) else payload
        if isinstance(conv, dict) and isinstance(conv.get("id"), str) and conv["id"]:
            _, project_names, _ = self._scan_projects()
            return self._normalize_conversation(conv, project_names)
        conv_id = payload.get("conversationId") or (conv.get("conversationId") if isinstance(conv, dict) else None)
        if isinstance(conv_id, str) and conv_id:
            return self.get_conversation(conv_id)
        raise AntigravityError("CreateConversation returned unexpected payload")

    def _windows_agentapi(self):
        executable = Path(self.agentapi_exe) if self.agentapi_exe else DEFAULT_AGENTAPI_BIN
        try:
            drive = executable.drive
            if (not executable.is_absolute() or len(drive) != 2 or not drive[0].isascii()
                    or not drive[0].isalpha() or drive[1] != ":"
                    or executable.suffix.casefold() != ".exe"
                    or win32file.GetDriveType(drive + "\\") != win32file.DRIVE_FIXED):
                raise OSError("Unsafe agentapi path")
            winbridge.verify_path(executable)
            if executable.is_file():
                return executable
        except OSError:
            pass
        raise AntigravityError("Antigravity agentapi.exe is unavailable. Open or repair Antigravity Desktop.")

    def validate_sidecar(self):
        self._base_url()
        self._windows_agentapi()

    def send_message_as_user(self, conversation_id, text):
        """Send a user message into an existing Antigravity conversation via agentapi."""
        if (
            not isinstance(conversation_id, str)
            or not conversation_id.strip()
            or conversation_id.startswith("-")
        ):
            raise AntigravityError("Invalid conversation_id")
        options = {}
        if os.name == "nt":
            self._base_url()
            executable = self._windows_agentapi()
            argv = [str(executable)]
            if self.agentapi_exe:
                argv.append("agentapi")
            argv.extend(("send-message", "--as-user", conversation_id, text))
            options = {"cwd": executable.parent, "creationflags": subprocess.CREATE_NO_WINDOW,
                       "encoding": "utf-8", "errors": "replace"}
        elif self.agentapi_exe:
            argv = [self.agentapi_exe, "agentapi", "send-message", "--as-user", conversation_id, text]
        else:
            argv = [str(DEFAULT_AGENTAPI_BIN), "send-message", "--as-user", conversation_id, text]
        env = None
        ls_override = bool(self.ls_address) and self.ls_address != os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        csrf_override = bool(self.csrf_token) and self.csrf_token != os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        if ls_override or csrf_override:
            env = os.environ.copy()
            if ls_override:
                env["ANTIGRAVITY_LS_ADDRESS"] = self.ls_address
            if csrf_override:
                env["ANTIGRAVITY_CSRF_TOKEN"] = self.csrf_token
        try:
            result = subprocess.run(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=30,
                check=False,
                env=env,
                **options,
            )
        except subprocess.TimeoutExpired:
            raise AntigravityError("agentapi send-message timed out", uncertain=True) from None
        except OSError:
            raise AntigravityError("agentapi could not be started") from None

        if result.returncode != 0:
            raise AntigravityError(f"agentapi exited with status {result.returncode}")

        out = (result.stdout or "").strip()
        if not out:
            return {}
        try:
            parsed = json.loads(out)
        except ValueError:
            return {"raw": out}
        return parsed if isinstance(parsed, dict) else {"result": parsed}

    def _transcript_dir(self, conversation_id):
        if (
            not isinstance(conversation_id, str)
            or not conversation_id
            or conversation_id in (".", "..")
            or "/" in conversation_id
            or "\\" in conversation_id
            or "\x00" in conversation_id
            or (os.name == "nt" and ":" in conversation_id)
            or conversation_id.strip() != conversation_id
        ):
            raise AntigravityError("Invalid conversation_id")
        candidate = self.brain_dir / conversation_id / ".system_generated" / "logs"
        if os.name == "nt":
            try:
                winbridge.verify_path(candidate)
            except OSError:
                raise AntigravityError("Invalid conversation_id path") from None
        base = self.brain_dir.resolve()
        target = candidate.resolve()
        if not target.is_relative_to(base):
            raise AntigravityError("Invalid conversation_id path")
        return target

    @staticmethod
    def _stat_sig(path):
        try:
            if os.name == "nt":
                winbridge.verify_path(path)
            st = os.lstat(path)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def transcript_signature(self, conversation_id):
        """Return lightweight lstat signatures for transcript.jsonl and transcript_full.jsonl."""
        try:
            logs_dir = self._transcript_dir(conversation_id)
        except AntigravityError:
            return None
        return (
            self._stat_sig(logs_dir / "transcript.jsonl"),
            self._stat_sig(logs_dir / "transcript_full.jsonl"),
        )

    @staticmethod
    def _open_nofollow(path):
        if os.name == "nt":
            winbridge.verify_path(path)
            flags = os.O_RDONLY | os.O_BINARY
        else:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError("Transcript is not a regular file")
            return os.fdopen(fd, "r", encoding="utf-8", errors="replace"), st
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    @staticmethod
    def _iter_bounded_lines(handle, max_chars=MAX_TRANSCRIPT_LINE_BYTES):
        while True:
            line = handle.readline(max_chars + 1)
            if not line:
                break
            if len(line) > max_chars:
                if not line.endswith("\n"):
                    while True:
                        chunk = handle.readline(65536)
                        if not chunk or chunk.endswith("\n"):
                            break
                continue
            yield line

    def _read_transcript(self, conversation_id):
        try:
            path = self._transcript_dir(conversation_id) / "transcript.jsonl"
        except AntigravityError:
            return []
        pre_sig = self._stat_sig(path)
        if pre_sig is None:
            self._transcript_cache.pop(conversation_id, None)
            return []
        cached = self._transcript_cache.get(conversation_id)
        if cached is not None and cached[0] == pre_sig:
            self._transcript_cache.move_to_end(conversation_id)
            return list(cached[1])

        steps_by_index = {}
        try:
            handle, st = self._open_nofollow(path)
            with handle:
                for line in self._iter_bounded_lines(handle):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(obj, dict) and _is_int(obj.get("step_index")):
                        steps_by_index[obj["step_index"]] = obj
        except OSError:
            return []

        steps = [steps_by_index[idx] for idx in sorted(steps_by_index)]
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        if st.st_size <= MAX_TRANSCRIPT_CACHE_FILE_BYTES:
            self._transcript_cache[conversation_id] = (sig, steps)
            self._transcript_cache.move_to_end(conversation_id)
            while len(self._transcript_cache) > MAX_TRANSCRIPT_CACHE_ENTRIES:
                self._transcript_cache.popitem(last=False)
        else:
            self._transcript_cache.pop(conversation_id, None)
        return list(steps)

    def last_step_index(self, conversation_id):
        """Return the highest integer step_index in transcript.jsonl, or -1."""
        steps = self._read_transcript(conversation_id)
        if not steps:
            return -1
        return max(step["step_index"] for step in steps)

    def _load_full_steps(self, conversation_id, target_step_indices):
        """Return latest matching step dicts from transcript_full.jsonl in a single pass."""
        wanted = {idx for idx in (target_step_indices or ()) if _is_int(idx)}
        if not wanted:
            return {}
        try:
            path = self._transcript_dir(conversation_id) / "transcript_full.jsonl"
        except AntigravityError:
            return {}
        if self._stat_sig(path) is None:
            return {}
        matches = {}
        try:
            handle, _ = self._open_nofollow(path)
            with handle:
                for line in self._iter_bounded_lines(handle):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(obj, dict):
                        idx = obj.get("step_index")
                        if _is_int(idx) and idx in wanted:
                            matches[idx] = obj
        except OSError:
            return {}
        return matches

    def _load_full_step(self, conversation_id, target_step_index):
        """Return the latest matching step dict from transcript_full.jsonl, or None."""
        return self._load_full_steps(conversation_id, (target_step_index,)).get(target_step_index)

    @staticmethod
    def _is_field_truncated(step, field_name):
        truncated = step.get("truncated_fields")
        return isinstance(truncated, list) and field_name in truncated

    @staticmethod
    def _has_tool_name(tool_calls, name):
        return any(isinstance(tc, dict) and tc.get("name") == name for tc in tool_calls)

    def _resolve_tool_calls(self, step, full_steps):
        if self._is_field_truncated(step, "tool_calls"):
            full = full_steps.get(step["step_index"])
            if isinstance(full, dict) and isinstance(full.get("tool_calls"), list):
                return full["tool_calls"]
        tool_calls = step.get("tool_calls")
        return tool_calls if isinstance(tool_calls, list) else []

    def _step_content(self, conversation_id, step):
        content = step.get("content") if isinstance(step.get("content"), str) else ""
        if self._is_field_truncated(step, "content"):
            full = self._load_full_step(conversation_id, step["step_index"])
            if isinstance(full, dict) and isinstance(full.get("content"), str) and full["content"]:
                return full["content"]
        return content

    def _step_tool_calls(self, conversation_id, step):
        tool_calls = step.get("tool_calls")
        if self._is_field_truncated(step, "tool_calls"):
            full = self._load_full_step(conversation_id, step["step_index"])
            if isinstance(full, dict) and isinstance(full.get("tool_calls"), list):
                return full["tool_calls"]
        return tool_calls if isinstance(tool_calls, list) else []

    def _match_user_step(self, conversation_id, user_steps, sent_text):
        needle = sent_text.strip() if isinstance(sent_text, str) else ""
        if not needle:
            return user_steps[0] if user_steps else None
        for step in user_steps:
            raw_content = step.get("content")
            if isinstance(raw_content, str) and needle in raw_content:
                return step
        truncated_indices = [
            step["step_index"] for step in user_steps if self._is_field_truncated(step, "content")
        ]
        if truncated_indices:
            full_steps = self._load_full_steps(conversation_id, truncated_indices)
            for step in user_steps:
                if not self._is_field_truncated(step, "content"):
                    continue
                full = full_steps.get(step["step_index"])
                full_content = full.get("content") if isinstance(full, dict) else ""
                if isinstance(full_content, str) and needle in full_content:
                    return step
        return None

    def find_matching_user_step(self, conversation_id, baseline_step, sent_text):
        """Find the first USER_INPUT step after baseline_step matching sent_text, or None."""
        steps = [
            step
            for step in self._read_transcript(conversation_id)
            if step["step_index"] > baseline_step
        ]
        user_steps = [step for step in steps if step.get("type") == "USER_INPUT"]
        if not user_steps:
            return None
        return self._match_user_step(conversation_id, user_steps, sent_text)

    def _extract_final_from(self, conversation_id, user_step_index, candidates):
        for step in reversed(candidates):
            content = self._step_content(conversation_id, step)
            if isinstance(content, str) and content.strip():
                return (
                    "final",
                    {
                        "step_index": step["step_index"],
                        "user_step_index": user_step_index,
                        "text": content.strip(),
                    },
                )
        return None

    def _step_has_ask_question(self, conversation_id, step, full_steps=None):
        if self._is_field_truncated(step, "tool_calls"):
            if full_steps is not None:
                calls = self._resolve_tool_calls(step, full_steps)
            else:
                calls = self._step_tool_calls(conversation_id, step)
            return self._has_tool_name(calls, "ask_question")
        tool_calls = step.get("tool_calls")
        return isinstance(tool_calls, list) and self._has_tool_name(tool_calls, "ask_question")

    def proactive_baseline(self, conversation_id):
        """Return current user step, highest step index, and existing ask_question steps."""
        steps = self._read_transcript(conversation_id)
        truncated_tc_indices = [
            step["step_index"]
            for step in steps
            if step.get("type") == "PLANNER_RESPONSE" and self._is_field_truncated(step, "tool_calls")
        ]
        full_steps = self._load_full_steps(conversation_id, truncated_tc_indices)
        last_user_step = -1
        last_step_index = -1
        question_steps = set()
        for step in steps:
            idx = step["step_index"]
            if idx > last_step_index:
                last_step_index = idx
            step_type = step.get("type")
            if step_type == "USER_INPUT" and idx > last_user_step:
                last_user_step = idx
            elif step_type == "PLANNER_RESPONSE" and self._step_has_ask_question(
                conversation_id, step, full_steps=full_steps
            ):
                question_steps.add(idx)
        return {
            "last_user_step": last_user_step,
            "last_step_index": last_step_index,
            "question_steps": sorted(question_steps),
        }

    def inspect_proactive_turn(
        self,
        conversation_id,
        run_state,
        last_notified_user_step=-1,
        notified_question_steps=(),
    ):
        """Inspect latest user turn for proactive question or completion alerts."""
        steps = self._read_transcript(conversation_id)
        user_steps = [step for step in steps if step.get("type") == "USER_INPUT"]
        if not user_steps:
            return ("none", None)

        user_step_index = user_steps[-1]["step_index"]
        turn_window = [step for step in steps if step["step_index"] > user_step_index]

        truncated_tc_indices = [
            step["step_index"]
            for step in turn_window
            if step.get("type") == "PLANNER_RESPONSE" and self._is_field_truncated(step, "tool_calls")
        ]
        full_steps = self._load_full_steps(conversation_id, truncated_tc_indices)

        notified = set(notified_question_steps or ())
        latest_q_step = None
        for step in turn_window:
            if step.get("type") == "PLANNER_RESPONSE" and self._step_has_ask_question(
                conversation_id, step, full_steps=full_steps
            ):
                latest_q_step = step

        if latest_q_step is not None:
            q_step_idx = latest_q_step["step_index"]
            has_later_planner = any(
                step.get("type") == "PLANNER_RESPONSE" and step["step_index"] > q_step_idx
                for step in turn_window
            )
            if (
                q_step_idx not in notified
                and not has_later_planner
                and run_state != "RUN_STATE_IDLE"
            ):
                full_calls = self._resolve_tool_calls(latest_q_step, full_steps)
                latest_q_call = {}
                for tc in full_calls:
                    if isinstance(tc, dict) and tc.get("name") == "ask_question":
                        latest_q_call = tc
                formatted = _format_questions(latest_q_call)
                return (
                    "question",
                    {
                        "step_index": q_step_idx,
                        "user_step_index": user_step_index,
                        "text": formatted,
                    },
                )

        if user_step_index <= last_notified_user_step:
            return ("none", None)
        if run_state != "RUN_STATE_IDLE":
            return ("running", {"user_step_index": user_step_index})

        for step in turn_window:
            if step.get("type") == "GENERIC" and step.get("status") == "RUNNING":
                prev_planner = None
                for candidate in turn_window:
                    if candidate["step_index"] >= step["step_index"]:
                        break
                    if candidate.get("type") == "PLANNER_RESPONSE":
                        prev_planner = candidate
                if prev_planner is not None:
                    prev_calls = self._resolve_tool_calls(prev_planner, full_steps)
                    if prev_calls and all(
                        isinstance(tc, dict) and tc.get("name") == "schedule"
                        for tc in prev_calls
                    ):
                        continue
                return ("running", {"user_step_index": user_step_index})

        planner_done = [
            step
            for step in turn_window
            if step.get("type") == "PLANNER_RESPONSE" and step.get("status") == "DONE"
        ]
        preferred = self._extract_final_from(
            conversation_id,
            user_step_index,
            [step for step in planner_done if not step.get("tool_calls")],
        )
        if preferred is not None:
            return preferred

        fallback = self._extract_final_from(conversation_id, user_step_index, planner_done)
        if fallback is not None:
            return fallback

        return ("none", None)

    def extract_turn_reply(
        self,
        conversation_id,
        baseline_step,
        sent_text,
        run_state,
        notified_question_steps=(),
        idle_since=None,
        now=None,
    ):
        """Correlate a dispatched user prompt with its transcript turn and extract reply or question."""
        steps = [step for step in self._read_transcript(conversation_id) if step["step_index"] > baseline_step]
        user_steps = [step for step in steps if step.get("type") == "USER_INPUT"]
        if not user_steps:
            return ("pending", None)

        matched_user = self._match_user_step(conversation_id, user_steps, sent_text)
        if matched_user is None:
            matched_user = user_steps[0]

        user_step_index = matched_user["step_index"]
        next_user_step_index = None
        for step in user_steps:
            if step["step_index"] > user_step_index:
                next_user_step_index = step["step_index"]
                break

        window = [
            step
            for step in steps
            if step["step_index"] > user_step_index
            and (next_user_step_index is None or step["step_index"] < next_user_step_index)
        ]

        truncated_tc_indices = [
            step["step_index"]
            for step in window
            if step.get("type") == "PLANNER_RESPONSE" and self._is_field_truncated(step, "tool_calls")
        ]
        full_steps = self._load_full_steps(conversation_id, truncated_tc_indices)

        notified = set(notified_question_steps or ())
        latest_q_step = None
        latest_q_call = None
        for step in window:
            if step.get("type") != "PLANNER_RESPONSE":
                continue
            tool_calls = self._resolve_tool_calls(step, full_steps)
            for tc in tool_calls:
                if isinstance(tc, dict) and tc.get("name") == "ask_question":
                    latest_q_step = step
                    latest_q_call = tc

        if latest_q_step is not None:
            q_step_idx = latest_q_step["step_index"]
            has_later_planner = any(
                step.get("type") == "PLANNER_RESPONSE" and step["step_index"] > q_step_idx
                for step in window
            )
            if (
                next_user_step_index is None
                and run_state != "RUN_STATE_IDLE"
                and not has_later_planner
                and q_step_idx not in notified
            ):
                full_calls = self._resolve_tool_calls(latest_q_step, full_steps)
                for tc in full_calls:
                    if isinstance(tc, dict) and tc.get("name") == "ask_question":
                        latest_q_call = tc
                formatted = _format_questions(latest_q_call)
                return (
                    "question",
                    {
                        "step_index": q_step_idx,
                        "user_step_index": user_step_index,
                        "text": formatted,
                    },
                )

        turn_done = (next_user_step_index is not None) or (run_state == "RUN_STATE_IDLE")
        if not turn_done:
            return ("pending", {"user_step_index": user_step_index})

        planner_done = [
            step
            for step in window
            if step.get("type") == "PLANNER_RESPONSE" and step.get("status") == "DONE"
        ]

        preferred = self._extract_final_from(
            conversation_id,
            user_step_index,
            [step for step in planner_done if not step.get("tool_calls")],
        )
        if preferred is not None:
            return preferred

        fallback = self._extract_final_from(conversation_id, user_step_index, planner_done)
        if fallback is not None:
            return fallback

        if idle_since is not None and now is not None and (now - idle_since) >= IDLE_EMPTY_GRACE_SECONDS:
            return ("empty", {"user_step_index": user_step_index})

        return ("pending", {"user_step_index": user_step_index})
