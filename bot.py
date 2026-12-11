
import os
import json
import datetime as dt
import random
import sys
import time
import unicodedata
from pathlib import Path

import requests


TZ = dt.timezone(dt.timedelta(hours=3))

ROOT = Path(__file__).parent
BANK = ROOT / "questions.json"
STATE = ROOT / "state.json"

QUESTION_HOURS = (9, 12, 15)
CLOSE_HOUR = 21
REVEAL_DELAY = 17
MIN_VOTING_MINUTES = 65


def now_local():
    return dt.datetime.now(TZ)


def parse_time(value):
    return dt.datetime.fromisoformat(
        value.replace("Z", "+00:00")
    )


def norm(text):
    return "".join(
        c for c in unicodedata.normalize("NFKC", text)
        if c.isalnum()
    )


def load():
    questions = json.loads(
        BANK.read_text(encoding="utf-8")
    )

    state = json.loads(
        STATE.read_text(encoding="utf-8")
    )

    assert isinstance(state.get("rounds"), dict)

    assert len({
        x["id"] for x in questions
    }) == len(questions)

    assert len({
        norm(x["question"]) for x in questions
    }) == len(questions)

    for question in questions:
        assert len(question["options"]) == 4
        assert len(set(question["options"])) == 4
        assert 0 <= question["correct"] < 4
        assert question["explanation"]
        assert len(question["question"]) <= 300
        assert question.get("difficulty", "متوسط") in ("مبتدئ", "متوسط", "متقدم")

        for option in question["options"]:
            assert len(option) <= 55

    return questions, state


def save(state):
    temporary = STATE.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(
            state,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    temporary.replace(STATE)


class Discord:
    def __init__(self):
        self.channel = os.environ["DISCORD_CHANNEL_ID"]

        self.http = requests.Session()

        self.http.headers["Authorization"] = (
            "Bot " + os.environ["DISCORD_BOT_TOKEN"]
        )

        self.base = "/channels/" + self.channel
        self._user_id = None

    def call(self, method, path, **kwargs):
        for _ in range(6):
            response = self.http.request(
                method,
                "https://discord.com/api/v10" + path,
                timeout=30,
                **kwargs,
            )

            if response.status_code == 429:
                time.sleep(
                    float(
                        response.json().get("retry_after", 2)
                    ) + 0.5
                )
                continue

            if not response.ok:
                print(
                    "Discord API error:",
                    response.status_code,
                    response.text,
                )

                response.raise_for_status()

            return (
                response.json()
                if response.content
                else None
            )

        raise RuntimeError("Discord rate limit exceeded")

    def user_id(self):
        if self._user_id is None:
            self._user_id = self.call(
                "GET",
                "/users/@me",
            )["id"]

        return self._user_id

    def messages(self, before=None):
        return self.call(
            "GET",
            self.base + "/messages",
            params={"limit": 100, **({"before": before} if before else {})},
        )

    def find_marker(self, marker):
        suffix = "\n-# " + marker
        me = self.user_id()

        before = None
        # Scan back to the scheduled day, rather than only the latest page.
        day = marker.removeprefix("quiz:")[:10]
        try:
            cutoff = dt.datetime.combine(dt.date.fromisoformat(day), dt.time(), TZ)
        except ValueError:
            cutoff = now_local() - dt.timedelta(days=1)
        while True:
            page = self.messages(before)
            for message in page:
                if message["author"]["id"] == me and message.get("content", "").endswith(suffix):
                    return message
            if not page or len(page) < 100 or parse_time(page[-1]["timestamp"]) < cutoff:
                break
            before = page[-1]["id"]

        return None

    def post(self, marker, text, poll=None):
        existing = self.find_marker(marker)

        if existing:
            print("Existing message recovered:", marker)
            return existing

        body = {
            "content": text + "\n-# " + marker,
            "allowed_mentions": {
                "parse": [],
            },
        }

        if poll is not None:
            body["poll"] = poll

        if len(body["content"]) > 2000:
            raise ValueError("Discord message too long")

        return self.call(
            "POST",
            self.base + "/messages",
            json=body,
        )

    def message(self, message_id):
        return self.call(
            "GET",
            self.base + "/messages/" + message_id,
        )

    def expire(self, message_id):
        return self.call(
            "POST",
            self.base + "/polls/" + message_id + "/expire",
        )


def closing_time(day):
    if isinstance(day, str):
        day = dt.date.fromisoformat(day)

    return dt.datetime.combine(
        day,
        dt.time(CLOSE_HOUR),
        TZ,
    )


def voting_duration(now):
    close = closing_time(now.date())

    remaining = (
        close - now
    ).total_seconds() / 60

    if remaining < MIN_VOTING_MINUTES:
        return 0

    # Discord polls use whole-hour durations.
    # Reserve five minutes before 9 PM.
    hours = int((remaining - 5) // 60)

    return max(0, min(12, hours))


def poll_payload(question, options, duration):
    return {
        "question": {
            "text": question,
        },
        "answers": [
            {
                "poll_media": {
                    "text": option,
                },
            }
            for option in options
        ],
        "duration": duration,
        "allow_multiselect": False,
        "layout_type": 1,
    }


def available_questions(questions, state):
    used_ids = {
        record["question"]["id"]
        for record in state["rounds"].values()
    }

    used_texts = {
        norm(record["question"]["question"])
        for record in state["rounds"].values()
    }

    return [
        question
        for question in questions
        if question["id"] not in used_ids
        and norm(question["question"]) not in used_texts
    ]


def question_message(slot, item, duration):
    return (
        "## 🧠 الديوانية | تحدي المستثمر\n"
        f"**السؤال {slot} | {item['category']}**\n"
        f"المستوى: {item.get('difficulty', 'متوسط')}\n\n"
        "اختبر معلوماتك الاستثمارية وشارك بإجابتك!\n\n"
        f"⏳ مدة التصويت: {duration} ساعة\n"
        "🔒 ينتهي التصويت قبل الساعة التاسعة مساءً.\n\n"
        "الديوانية | تعلم واستثمر بوعي 💚"
    )


def publish(questions, state, api, now):
    day = now.date().isoformat()

    print("Current local time:", now.isoformat())

    for slot, hour in enumerate(QUESTION_HOURS, 1):
        key = f"{day}-{slot}"

        scheduled = now.replace(
            hour=hour,
            minute=0,
            second=0,
            microsecond=0,
        )

        if now < scheduled:
            print("Question", slot, "not due yet")
            continue

        record = state["rounds"].get(key)

        if record and record.get("message"):
            print("Question already published:", key)
            continue

        marker = "quiz:" + key

        # Recover a previously posted poll if its
        # message ID was not saved successfully.
        if record:
            existing = api.find_marker(marker)

            if existing:
                record["message"] = existing["id"]
                save(state)

                print("Recovered existing poll:", key)
                continue

        duration = voting_duration(now_local())

        if duration < 1:
            print(
                "Too late to publish safely:",
                key,
            )
            continue

        if record is None:
            available = available_questions(
                questions,
                state,
            )

            if not available:
                raise RuntimeError(
                    "Question bank exhausted. "
                    "Add new unique questions."
                )

            level = ("مبتدئ", "متوسط", "متقدم")[slot - 1]
            preferred = [q for q in available if q.get("difficulty", "متوسط") == level]
            pool = preferred or available
            categories = {r["question"]["category"] for r in state["rounds"].values() if r["day"] == day}
            item = random.choice([q for q in pool if q["category"] not in categories] or pool)

            options = item["options"][:]
            random.shuffle(options)

            record = {
                "day": day,
                "question": item,
                "options": options,
                "message": None,
                "revealed": False,
            }

            state["rounds"][key] = record

            # Save the selected question before sending.
            save(state)

        item = record["question"]

        duration = voting_duration(now_local())

        if duration < 1:
            print("Publishing window expired:", key)
            continue

        message = api.post(
            marker,
            question_message(slot, item, duration),
            poll_payload(
                item["question"],
                record["options"],
                duration,
            ),
        )

        record["message"] = message["id"]

        record["poll_expiry"] = message["poll"]["expiry"]

        record["published_at"] = now_local().isoformat()

        save(state)

        expiry = parse_time(message["poll"]["expiry"])

        # Extra protection against unexpected API delays.
        if expiry > closing_time(day):
            api.expire(message["id"])

            print(
                "Poll closed for exceeding safe deadline:",
                key,
            )

        print(
            "Published question:",
            key,
            "Duration:",
            duration,
            "Message:",
            message["id"],
        )


def close_polls(rows, api, now):
    ready = True

    for key, record in rows:
        message = api.message(record["message"])
        poll = message["poll"]

        if poll.get("results", {}).get("is_finalized"):
            continue

        expiry = parse_time(poll["expiry"])

        if expiry > now:
            api.expire(record["message"])

            print("Poll expiration requested:", key)

        ready = False

    return ready


def answer_block(key, record):
    question = record["question"]

    slot = key.rsplit("-", 1)[-1]

    correct = question["options"][
        question["correct"]
    ]

    return (
        f"**السؤال {slot}: {question['question']}**\n"
        f"✅ الإجابة الصحيحة: {correct}\n"
        f"💡 {question['explanation']}\n"
    )


def answer_messages(day, rows):
    header = (
        "## 🧠 الديوانية | إجابات تحدي المستثمر\n"
        f"📅 {day}\n\n"
    )

    footer = (
        "\nنلتقي مع أسئلة جديدة! 💚"
    )

    messages = []
    current = header

    for key, record in rows:
        block = answer_block(key, record) + "\n"

        if len(header + block + footer) > 1850:
            raise RuntimeError(
                "Individual explanation too long: " + key
            )

        if len(current + block + footer) > 1850:
            messages.append(current.rstrip())
            current = header

        current += block

    messages.append(current.rstrip() + footer)

    return messages


def settle(state, api, now):
    for key, record in sorted(state["rounds"].items()):
        if not record.get("message") or record.get("closed") or record.get("revealed"):
            continue
        if now < closing_time(record["day"]):
            continue
        if not close_polls([(key, record)], api, now):
            print("Poll not finalized; will retry:", key)
            continue
        record["closed"] = True
        save(state)
        print("Poll closed without publishing answers:", key)


def dry_run(questions, state):
    now = now_local()

    print("Local time:", now.isoformat())
    print("Question bank:", len(questions))

    print(
        "Unused questions:",
        len(available_questions(questions, state)),
    )

    print(
        "Available voting duration:",
        voting_duration(now),
        "hours",
    )

    for slot, hour in enumerate(QUESTION_HOURS, 1):
        key = f"{now.date().isoformat()}-{slot}"

        record = state["rounds"].get(key, {})

        if record.get("message"):
            status = "Already published"
        elif now.hour < hour:
            status = "Not due yet"
        elif voting_duration(now) < 1:
            status = "Too late"
        else:
            status = "Ready to publish"

        print("Question", slot, status)

    print("Dry run complete. No Discord messages sent.")


def local_tests():
    day = dt.date(2026, 12, 9)

    def at(hour, minute):
        return dt.datetime.combine(
            day,
            dt.time(hour, minute),
            TZ,
        )

    assert voting_duration(at(9, 7)) == 11
    assert voting_duration(at(12, 7)) == 8
    assert voting_duration(at(15, 7)) == 5
    assert voting_duration(at(16, 30)) == 4
    assert voting_duration(at(19, 55)) == 1
    assert voting_duration(at(19, 56)) == 0
    assert voting_duration(at(21, 0)) == 0

    assert norm("اختبار؟") == norm("اختبار")

    assert "الإجابة الصحيحة" not in question_message(1, {"category": "test"}, 3)
    class FakeAPI:
        def message(self, message_id):
            return {"poll": {"results": {"is_finalized": True}}}
        def post(self, *args):
            raise AssertionError("Settlement must never publish answers")
    global save
    original_save = save
    try:
        save = lambda state: None
        state = {"rounds": {"2026-12-09-1": {"day": "2026-12-09", "message": "1"}}}
        settle(state, FakeAPI(), at(21, 0))
        assert state["rounds"]["2026-12-09-1"]["closed"]
        settle(state, FakeAPI(), at(21, 1))
    finally:
        save = original_save
    print("All local tests passed.")


def test_poll(api):
    now = now_local()

    api.post(
        "quiz-test:" + now.isoformat(),
        (
            "🧪 **اختبار تقني | تحدي المستثمر**\n"
            "هذا السؤال لا يدخل ضمن أسئلة اليوم."
        ),
        poll_payload(
            "كم يساوي 2 + 2؟",
            ["3", "4", "5", "6"],
            1,
        ),
    )

    print("Test poll published.")


def test_results(api):
    me = api.user_id()

    message = next(
        (
            item
            for item in api.messages()
            if item["author"]["id"] == me
            and "\n-# quiz-test:"
            in item.get("content", "")
            and item.get("poll")
        ),
        None,
    )

    if message is None:
        raise RuntimeError(
            "No test poll found. Run test-poll first."
        )

    poll = message["poll"]

    if not poll.get("results", {}).get("is_finalized"):
        if parse_time(poll["expiry"]) > now_local():
            api.expire(message["id"])

        for _ in range(12):
            current = api.message(message["id"])

            if current["poll"].get(
                "results", {}
            ).get("is_finalized"):
                break

            time.sleep(5)

        else:
            raise RuntimeError(
                "Poll not finalized. Retry test-results."
            )

    print("Test poll finalized. No answers published.")


def main():
    questions, state = load()

    print("Validated question count:", len(questions))
    remaining = len(available_questions(questions, state))
    print("Unused questions:", remaining)
    if remaining < 30:
        print("::warning::Quiz question bank below 30 unused questions")

    mode = (
        sys.argv[1]
        if len(sys.argv) > 1
        else "live"
    )

    print("Execution mode:", mode)

    if mode == "test":
        local_tests()
        return

    if mode == "dry-run":
        dry_run(questions, state)
        return

    api = Discord()

    if mode == "test-poll":
        test_poll(api)
        return

    if mode == "test-results":
        test_results(api)
        return

    if mode != "live":
        raise ValueError("Unknown execution mode: " + mode)

    errors = []

    try:
        publish(
            questions,
            state,
            api,
            now_local(),
        )

    except Exception as error:
        print("Publishing error:", error)
        errors.append(str(error))

    try:
        settle(
            state,
            api,
            now_local(),
        )

    except Exception as error:
        print("Settlement error:", error)
        errors.append(str(error))

    if errors:
        raise RuntimeError("; ".join(errors))

    print("Live execution completed successfully.")


if __name__ == "__main__":
    main()
