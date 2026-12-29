"""Dispatch authenticated Telegram requests through the native Codex App tools."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys

if os.name == "nt":
    import winbridge

from native_content import decision_text, format_reply, public_item, safe_title
from native_queue import Queue, STATE
from telegram_transport import OWNER_ID, require_configuration

HISTORY = Path.home() / ".codex/thread_history_1.sqlite"
ACTIVATION_KEY = "telegram_dispatch_activation"
DELIVERY_PREFIX = "<codex_delegation>\n"
QUESTION_HEADING = "Reply needed"
_PROMPT_VARIANT = "en-v1"

# These literals match history for claims made before prompt variants were recorded.
_LEGACY_QUESTION_HEADING = "\u041d\u0443\u0436\u0435\u043d \u043e\u0442\u0432\u0435\u0442"
_LEGACY_PROMPT = (
    "\u0421\u043e\u043e\u0431\u0449\u0435\u043d\u0438\u0435 "
    "\u0432\u043b\u0430\u0434\u0435\u043b\u044c\u0446\u0430 \u0438\u0437 \u0435\u0433\u043e "
    "\u043b\u0438\u0447\u043d\u043e\u0433\u043e \u0447\u0430\u0442\u0430 Telegram. "
    "\u0412\u044b\u043f\u043e\u043b\u043d\u044f\u0439\u0442\u0435 \u0437\u0430\u043f\u0440\u043e\u0441 "
    "\u0441 \u043e\u0431\u044b\u0447\u043d\u044b\u043c\u0438 "
    "\u0440\u0430\u0437\u0440\u0435\u0448\u0435\u043d\u0438\u044f\u043c\u0438 Codex. "
    "\u0415\u0441\u043b\u0438 \u043d\u0443\u0436\u043d\u043e \u043e\u0431\u044b\u0447\u043d\u043e\u0435 "
    "\u0443\u0442\u043e\u0447\u043d\u0435\u043d\u0438\u0435, \u043d\u0430\u0447\u043d\u0438\u0442\u0435 "
    "\u0444\u0438\u043d\u0430\u043b\u044c\u043d\u044b\u0439 \u043e\u0442\u0432\u0435\u0442 \u0441 "
    "\u043e\u0442\u0434\u0435\u043b\u044c\u043d\u043e\u0439 \u0441\u0442\u0440\u043e\u043a\u0438 "
    "\xab{heading}\xbb \u0438 \u0437\u0430\u0434\u0430\u0439\u0442\u0435 "
    "\u043a\u043e\u0440\u043e\u0442\u043a\u0438\u0439 \u0432\u043e\u043f\u0440\u043e\u0441 \u0441 "
    "\u0432\u0430\u0440\u0438\u0430\u043d\u0442\u0430\u043c\u0438, \u0435\u0441\u043b\u0438 "
    "\u043e\u043d\u0438 \u0435\u0441\u0442\u044c. \u0415\u0441\u043b\u0438 "
    "\u043d\u0443\u0436\u043d\u043e "
    "\u043f\u043e\u0434\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u0438\u0435 "
    "\u0434\u0435\u0439\u0441\u0442\u0432\u0438\u044f \u0438\u043b\u0438 "
    "\u0441\u0435\u043a\u0440\u0435\u0442, \u043f\u043e\u043f\u0440\u043e\u0441\u0438\u0442\u0435 "
    "\u0432\u043b\u0430\u0434\u0435\u043b\u044c\u0446\u0430 \u043e\u0442\u043a\u0440\u044b\u0442\u044c "
    "Codex. \u041d\u043e\u043c\u0435\u0440 \u0434\u043e\u0441\u0442\u0430\u0432\u043a\u0438: {marker}."
    "\n\n{body}"
)

ELIGIBLE = """
    FROM inbox AS i JOIN registry AS r USING(thread_id,host_id)
    WHERE r.active=1 AND i.host_id='local' AND i.user_id=? AND i.chat_id=?
"""


def identity(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", value) is not None


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return result


def list_requests(db, scope):
    rows = db.execute("""
        SELECT i.id,i.thread_id,i.host_id,i.state AS status
    """ + ELIGIBLE + """
        AND (i.state IN ('claimed','delivered') OR (i.state='new' AND NOT EXISTS (
            SELECT 1 FROM inbox AS earlier WHERE earlier.thread_id=i.thread_id
            AND earlier.host_id=i.host_id AND (
                earlier.state IN ('claimed','delivered') OR (earlier.state='new' AND earlier.id<i.id)
            )
        ))) ORDER BY i.id
    """, (OWNER_ID, OWNER_ID))
    return [dict(row) for row in rows if row["thread_id"] in scope]


def request(queue, scope, id, thread_id, host_id):
    if type(id) is not int or id <= 0 or not identity(thread_id) or host_id != "local":
        raise ValueError("Invalid request route")
    if thread_id not in scope:
        return None
    return queue.db.execute("""
        SELECT i.*
    """ + ELIGIBLE + " AND i.id=? AND i.thread_id=? AND i.host_id=?",
                            (OWNER_ID, OWNER_ID, id, thread_id, host_id)).fetchone()


def sent_prompt(marker, body):
    return (
        "The owner sent this message from their private Telegram chat. "
        "Handle the request with the usual Codex permissions. "
        f'If you need clarification, put "{QUESTION_HEADING}" on the first line of your final reply '
        "and ask a short question with options if available. "
        "If an action requires approval or a secret, ask the owner to open Codex. "
        f"The delivery ID is {marker}.\n\n{body}"
    )


def claim(queue, scope, id, thread_id, host_id, baseline, *, transport="codex_app"):
    if not isinstance(baseline, dict) or baseline.keys() != {
        "latest_turn_id", "source_thread_id", "latest_item_ids"
    }:
        raise ValueError("Native baseline is required")
    latest = baseline["latest_turn_id"]
    items = baseline["latest_item_ids"]
    source = baseline["source_thread_id"]
    if (transport not in ("codex_app", "app_server")
            or (transport == "codex_app" and (not identity(source) or source == thread_id))
            or (transport == "app_server" and source is not None)
            or (latest is not None and not identity(latest))
            or not isinstance(items, list) or not all(map(identity, items))
            or len(items) != len(set(items)) or (latest is None and items)):
        raise ValueError("Invalid native baseline")
    with queue.db:
        queue.db.execute("BEGIN IMMEDIATE")
        row = request(queue, scope, id, thread_id, host_id)
        if not row or row["state"] != "new":
            return None
        earlier = queue.db.execute("""
            SELECT 1 FROM inbox WHERE thread_id=? AND host_id=? AND state='new' AND id<? LIMIT 1
        """, (thread_id, host_id, id)).fetchone()
        if earlier:
            return None
        marker = "TG-CODEX-" + secrets.token_hex(16)
        proof = {"version": 1, "marker": marker, "baseline": baseline, "transport": transport,
                 "prompt_variant": _PROMPT_VARIANT}
        if transport == "app_server":
            proof["sender_pid"] = os.getpid()
            if os.name == "nt":
                proof["sender_start"] = winbridge.process_start(proof["sender_pid"])
        if queue.claim(id, proof) is None:
            return None
    result = {"id": id, "thread_id": thread_id, "host_id": host_id,
              "prompt": sent_prompt(marker, row["text"])}
    if transport == "app_server":
        result["client_message_id"] = marker
    return result


def record_receipt(queue, scope, id, thread_id, host_id, receipt):
    submission_fields = {"submissionId", "clientUserMessageId"}
    if (not isinstance(receipt, dict) or not receipt.keys() <= {"threadId", "turnId"} | submission_fields
            or receipt.get("threadId") != thread_id
            or ("turnId" in receipt and not identity(receipt["turnId"]))):
        raise ValueError("Invalid native receipt")
    submission = bool(receipt.keys() & submission_fields)
    if submission and ("turnId" in receipt or not all(identity(receipt.get(key)) for key in submission_fields)):
        raise ValueError("Invalid native submission receipt")
    with queue.db:
        queue.db.execute("BEGIN IMMEDIATE")
        row = request(queue, scope, id, thread_id, host_id)
        if not row or row["state"] not in ("claimed", "delivered", "answered"):
            return False
        evidence = json.loads(row["evidence"])
        if not isinstance(evidence, dict):
            return False
        proof = evidence if row["state"] == "claimed" else evidence.get("claim", {})
        if submission and (not isinstance(proof, dict) or proof.get("transport") != "app_server"
                           or receipt["clientUserMessageId"] != proof.get("marker")):
            return False
        if row["state"] != "claimed":
            delivery = evidence.get("delivery", {})
            if (delivery.get("threadId") != thread_id or
                    ("turnId" in receipt and delivery.get("turnId") != receipt["turnId"])):
                return False
            if submission:
                if any(delivery.get(key) not in (None, receipt[key]) for key in submission_fields):
                    return False
                if any(key not in delivery for key in submission_fields):
                    delivery.update(receipt)
                    queue.db.execute("UPDATE inbox SET evidence=? WHERE id=?", (json.dumps(evidence), id))
            return True
        if evidence.get("version") != 1:
            return False
        if "turnId" in receipt and receipt["turnId"] == evidence["baseline"]["latest_turn_id"]:
            return False
        return queue.delivered(id, receipt)


def warn_uncertain(queue, scope, route):
    with queue.db:
        queue.db.execute("BEGIN IMMEDIATE")
        row = request(queue, scope, **route)
        if row is None or row["state"] not in ("claimed", "delivered"):
            return
        proof = json.loads(row["evidence"])
        if row["state"] == "claimed":
            if not isinstance(proof, dict) or proof.get("version") != 1 or proof.get("uncertain"):
                return
            proof["uncertain"] = True
            queue.db.execute("UPDATE inbox SET evidence=? WHERE id=?", (json.dumps(proof), row["id"]))
            text = (f"Delivery of request #{row['id']} could not be confirmed. Check the Codex chat. "
                    f"If the request is missing there, use /close {row['id']} to release the queue.")
        else:
            text = f"Codex accepted request #{row['id']}. The result is still unconfirmed. Check the Codex chat."
        if not queue.db.execute("SELECT 1 FROM outbox WHERE inbox_id=? AND text=?",
                                (row["id"], text)).fetchone():
            queue.output(OWNER_ID, text, row["thread_id"], row["host_id"], inbox_id=row["id"])


def orphaned_sender(proof):
    pid = proof.get("sender_pid")
    if proof.get("transport") != "app_server" or type(pid) is not int or not 0 < pid < 2**31:
        return False
    if os.name == "nt":
        if not winbridge.process_alive(pid):
            return True
        expected = proof.get("sender_start")
        actual = winbridge.process_start(pid) if isinstance(expected, str) else None
        return actual is not None and actual != expected
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def close_uncertain(queue, scope, id, history_path):
    row = queue.db.execute("""
        SELECT i.*
    """ + ELIGIBLE + " AND i.id=? AND i.state='claimed'", (OWNER_ID, OWNER_ID, id)).fetchone()
    if row is None or row["thread_id"] not in scope:
        return False
    proof = json.loads(row["evidence"])
    if not isinstance(proof, dict) or proof.get("version") != 1 or proof.get("uncertain") is not True:
        return False
    with closing(sqlite3.connect(history_path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as history:
        history.row_factory = sqlite3.Row
        history.execute("BEGIN")
        current = history.execute("""
            SELECT status FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1
        """, (row["thread_id"],)).fetchone()
        if current is None or current["status"] not in ("completed", "failed", "interrupted"):
            return False
        if delivery_match(history, row["thread_id"], proof, row["text"], None, unique=False):
            return False
    queue.db.execute("UPDATE inbox SET state='closed',evidence=? WHERE id=? AND state='claimed'",
                     (json.dumps({"prior": proof, "closure": "Owner closed ambiguous Telegram delivery"}), id))
    return True


def delivery_match(history, thread_id, evidence, body, receipt_turn, *, unique=True):
    baseline = evidence["baseline"]
    latest = baseline["latest_turn_id"]
    ordinal = -1
    if latest is not None:
        row = history.execute("""
            SELECT rollout_ordinal FROM thread_turns WHERE thread_id=? AND turn_id=?
        """, (thread_id, latest)).fetchone()
        if row is None:
            if not unique:
                raise ValueError("Native history baseline is unavailable")
            return None
        ordinal = row["rollout_ordinal"]
    if not unique:
        # Even a partial marker (e.g. after losing the receipt and clientId)
        # blocks owner closure, but never authorizes a reply.
        return history.execute("""
            SELECT 1 FROM thread_items AS i WHERE thread_id=? AND rollout_ordinal>?
            AND CASE WHEN json_valid(i.item_json) THEN EXISTS (
                SELECT 1 FROM json_tree(i.item_json) WHERE type='text' AND instr(atom,?)>0
            ) ELSE 1 END LIMIT 1
        """, (thread_id, ordinal, evidence["marker"])).fetchone()
    if "prompt_variant" not in evidence:
        prompt = _LEGACY_PROMPT.format(heading=_LEGACY_QUESTION_HEADING, marker=evidence["marker"], body=body)
    elif evidence["prompt_variant"] == _PROMPT_VARIANT:
        prompt = sent_prompt(evidence["marker"], body)
    else:
        return None
    if evidence.get("transport") == "app_server":
        kind = "userMessage"
        condition = """
            (json_extract(i.item_json,'$.clientId')=? OR (
                json_extract(i.item_json,'$.clientId') IS NULL AND t.turn_id=?
            ))
            AND json_array_length(i.item_json,'$.content')=1
            AND json_extract(i.item_json,'$.content[0].type')='text'
            AND json_extract(i.item_json,'$.content[0].text')=?
        """
        evidence_params = (evidence["marker"], receipt_turn, prompt)
    else:
        kind = "functionCallOutput"
        condition = """
            json_extract(i.item_json,'$.namespace')='codex_app'
            AND json_extract(i.item_json,'$.name')='send_message_to_thread'
            AND json_extract(i.item_json,'$.output')=?
        """
        output = (
            DELIVERY_PREFIX + f"  <source_thread_id>{baseline['source_thread_id']}</source_thread_id>\n"
            f"  <input>{prompt}</input>\n</codex_delegation>"
        )
        evidence_params = (output,)
    matches = history.execute("""
        SELECT t.turn_id,t.status,t.first_user_item_id,t.final_agent_item_id,
               t.rollout_ordinal AS turn_ordinal,
               i.item_id,i.item_type,i.rollout_ordinal AS item_ordinal
        FROM thread_items AS i JOIN thread_turns AS t USING(thread_id,turn_id)
        WHERE i.thread_id=? AND i.item_type=? AND t.rollout_ordinal>?
          AND CASE WHEN json_valid(i.item_json) THEN
              json_extract(i.item_json,'$.type')=i.item_type
              AND json_extract(i.item_json,'$.id')=i.item_id
              AND (""" + condition + """) END
        LIMIT 2
    """, (thread_id, kind, ordinal, *evidence_params)).fetchall()
    if (len(matches) != 1 or not identity(matches[0]["turn_id"])
            or not identity(matches[0]["item_id"])
            or matches[0]["item_id"] in baseline["latest_item_ids"]):
        return None
    return matches[0]


def turn_reply(history, thread_id, match, marker, *, question_heading):
    expected_user = match["item_id"] if match["item_type"] == "userMessage" else None
    if ((match["first_user_item_id"] or None) != expected_user
            or match["status"] not in ("completed", "inProgress", "failed", "interrupted")):
        return None
    contaminated = history.execute("""
        SELECT 1 FROM thread_items WHERE thread_id=? AND turn_id=? AND item_id<>?
        AND (item_type='userMessage' OR (item_type='functionCallOutput' AND
            CASE WHEN json_valid(item_json) THEN
                json_extract(item_json,'$.namespace')='codex_app'
                AND json_extract(item_json,'$.name')='send_message_to_thread'
                AND substr(json_extract(item_json,'$.output'),1,?)=?
            ELSE 1 END
        )) LIMIT 1
    """, (thread_id, match["turn_id"], match["item_id"], len(DELIVERY_PREFIX), DELIVERY_PREFIX)).fetchone()
    if contaminated:
        return None
    if match["status"] in ("failed", "interrupted"):
        return "terminal-" + match["turn_id"], "", match["status"]
    decision = match["status"] == "inProgress"
    row = history.execute("""
        SELECT item_id,rollout_ordinal,item_json FROM thread_items
        WHERE thread_id=? AND turn_id=? AND item_type='agentMessage' AND rollout_ordinal>?
        AND (? OR item_id=?)
        AND CASE WHEN json_valid(item_json) THEN json_extract(item_json,'$.phase')='final_answer' END
        ORDER BY rollout_ordinal DESC LIMIT 1
    """, (thread_id, match["turn_id"], match["item_ordinal"], decision,
          match["final_agent_item_id"])).fetchone()
    if row is None:
        return None
    try:
        item = json.loads(row["item_json"], object_pairs_hook=unique_object)
    except ValueError:
        return None
    if (not isinstance(item, dict) or not identity(row["item_id"])
            or item.get("type") != "agentMessage" or item.get("id") != row["item_id"]
            or not public_item(item)):
        return None
    questions = item.get("questions")
    text = item.get("text", "")
    if not isinstance(text, str):
        return None
    if decision:
        if (match["final_agent_item_id"] or item.get("delivery") != "async"
                or not isinstance(questions, list) or not questions):
            return None
        if history.execute("""
            SELECT 1 FROM thread_turns WHERE thread_id=? AND rollout_ordinal>? LIMIT 1
        """, (thread_id, match["turn_ordinal"])).fetchone():
            return None
        choices = decision_text(questions)
        if not choices:
            return None
        text = choices + "\n\nAnswer this question in the Codex chat."
    elif row["item_id"] != match["final_agent_item_id"] or questions not in (None, []):
        return None

    # A later independent owner input can invalidate an in-progress question.
    last_ordinal = None if decision else row["rollout_ordinal"]
    if history.execute("""
        SELECT 1 FROM thread_items WHERE thread_id=? AND item_type='userMessage'
        AND rollout_ordinal>? AND (? IS NULL OR rollout_ordinal<=?) LIMIT 1
    """, (thread_id, match["item_ordinal"], last_ordinal, last_ordinal)).fetchone():
        return None
    if not text.strip() or marker in text or re.search(r"</?(?:codex_delegation|source_thread_id|input)\b", text):
        return None
    if not decision:
        header, separator, question = text.strip().partition("\n")
        if header.strip() == question_heading and separator and question.strip():
            text, decision = question.strip(), True
    return row["item_id"], text, "pending" if match["status"] == "inProgress" else (
        "clarification" if decision else "completed"
    )


def resolve_local(queue, history, scope):
    result = {"matched": 0, "answered": 0}
    # Keep proof and reply in a single native history snapshot.
    if not history.in_transaction:
        history.execute("BEGIN")
    for route in list_requests(queue.db, scope):
        if route.pop("status") not in ("claimed", "delivered"):
            continue
        row = request(queue, scope, **route)
        if row is None or row["state"] not in ("claimed", "delivered"):
            continue
        record = json.loads(row["evidence"])
        if not isinstance(record, dict):
            continue
        evidence = record if row["state"] == "claimed" else record.get("claim")
        if not isinstance(evidence, dict) or evidence.get("version") != 1:
            continue
        receipt_turn = record.get("delivery", {}).get("turnId")
        match = delivery_match(history, row["thread_id"], evidence, row["text"], receipt_turn)
        if match is None:
            if row["state"] == "claimed" and not evidence.get("uncertain") and orphaned_sender(evidence):
                warn_uncertain(queue, scope, route)
            continue
        question_heading = QUESTION_HEADING if "prompt_variant" in evidence else _LEGACY_QUESTION_HEADING
        answer = turn_reply(history, row["thread_id"], match, evidence["marker"], question_heading=question_heading)
        with queue.db:
            queue.db.execute("BEGIN IMMEDIATE")
            active = request(queue, scope, **route)
            if active is None or active["state"] not in ("claimed", "delivered"):
                continue
            # Keep an exact native turn link even if it cannot yet be answered.
            record = json.loads(active["evidence"])
            if active["state"] == "claimed":
                record = {"claim": record, "delivery": {"threadId": active["thread_id"]}}
            delivery = record["delivery"]
            if (delivery["threadId"] != active["thread_id"]
                    or delivery.get("turnId") not in (None, match["turn_id"])
                    or delivery.get("itemId") not in (None, match["item_id"])):
                continue
            if delivery.get("itemId") is None:
                delivery.update(turnId=match["turn_id"], itemId=match["item_id"])
                queue.db.execute("UPDATE inbox SET state='delivered',evidence=? WHERE id=?",
                                 (json.dumps(record), active["id"]))
                result["matched"] += 1
            if match["status"] == "completed" and (not answer or answer[0] in record.get("replies", {})):
                answer = ("terminal/" + match["turn_id"], "", "unavailable")
            if answer and answer[0] not in record.get("replies", {}):
                item_id, text, kind = answer
                title = scope[active["thread_id"]]
                if kind == "unavailable":
                    text = f"Request #{active['id']} completed. Check the Codex chat for the result."
                elif kind in ("failed", "interrupted"):
                    outcome = "failed" if kind == "failed" else "was interrupted"
                    text = f"⚠️ {safe_title(title)} · Request #{active['id']} {outcome}."
                else:
                    text = format_reply(title, text, decision=kind in ("pending", "clarification"))
                result["answered"] += queue.reply(
                    active["id"], text,
                    {"event_id": item_id, "turn_id": match["turn_id"], "inbound_item_id": match["item_id"]},
                    final=kind != "pending",
                )
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=STATE)
    parser.add_argument("--history", type=Path, default=HISTORY)
    parser.add_argument("action", choices=("list", "claim", "delivered", "resolve-local"))
    args = parser.parse_args(argv)
    try:
        require_configuration()
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    if os.name != "nt":
        os.umask(0o077)
    try:
        from native_alerts import current_routes

        queue = Queue(args.state)
        with closing(queue.db):
            scope = current_routes(args.state, args.history.parent)
            if args.action == "list":
                result = list_requests(queue.db, scope)
            elif args.action == "resolve-local":
                uri = args.history.absolute().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True, timeout=2)) as history:
                    history.row_factory = sqlite3.Row
                    result = resolve_local(queue, history, scope)
            else:
                data = json.load(sys.stdin, object_pairs_hook=unique_object)
                operation = claim if args.action == "claim" else record_receipt
                if not isinstance(data, dict) or "transport" in data:
                    raise ValueError("Invalid request data")
                result = operation(queue, scope, **data)
        print(json.dumps(result))
        return 0
    except (KeyError, OSError, RuntimeError, sqlite3.Error, TypeError, ValueError):
        print("Native dispatch could not verify or process this request.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
