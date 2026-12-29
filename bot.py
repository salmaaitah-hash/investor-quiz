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

QUESTION_COUNT = 3
PUBLISH_TIME = dt.time(1, 0)
CLOSE_TIME = dt.time(0, 30)

# Discord backup expiration.
# The bot manually closes polls at 00:30.
POLL_DURATION_HOURS = 24
PUBLISH_WINDOW_MINUTES = 60
SCHEDULE_VERSION = 2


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

        assert question.get(
            "difficulty", "متوسط"
        ) in ("مبتدئ", "متوسط", "متقدم")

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
            params={
                "limit": 100,
                **({"before": before} if before else {}),
            },
        )

    def find_marker(self, marker):
        suffix = "\n-# " + marker
        me = self.user_id()

        before = None

        day = marker.removeprefix("quiz:")[:10]

        try:
            cutoff = dt.datetime.combine(
                dt.date.fromisoformat(day),
                dt.time(),
                TZ,
            )

        except ValueError:
            cutoff = now_local() - dt.timedelta(days=1)

        while True:
            page = self.messages(before)

            for message in page:
                if (
                    message["author"]["id"] == me
                    and message.get(
                        "content", ""
                    ).endswith(suffix)
                ):
                    return message

            if (
                not page
                or len(page) < 100
                or parse_time(page[-1]["timestamp"]) < cutoff
            ):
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


def day_time(day, clock):
    if isinstance(day, str):
        day = dt.date.fromisoformat(day)

    return dt.datetime.combine(day, clock, TZ)


def closing_time(day):
    return day_time(
        day, CLOSE_TIME
    ) + dt.timedelta(days=1)


def record_closing_time(record):
    if record.get("schedule_version") == SCHEDULE_VERSION:
        return closing_time(record["day"])

    # Existing polls retain their original schedule.
    return day_time(record["day"], dt.time(21, 0))


def voting_duration(now):
    scheduled = day_time(
        now.date(),
        PUBLISH_TIME,
    )

    if (
        scheduled <= now
        < scheduled + dt.timedelta(
            minutes=PUBLISH_WINDOW_MINUTES
        )
    ):
        return POLL_DURATION_HOURS

    return 0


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


def question_message(slot, item, deadline):
    return (
        "## 🧠 الديوانية | تحدي المستثمر\n"
        f"**السؤال {slot} | {item['category']}**\n"
        f"المستوى: {item.get('difficulty', 'متوسط')}\n\n"
        "اختبر معلوماتك الاستثمارية وشارك بإجابتك!\n\n"
        f"⏳ التصويت متاح حتى <t:{int(deadline.timestamp())}:F>\n"
        "🔒 تُنشر الإجابة الصحيحة بعد انتهاء التصويت.\n\n"
        "الديوانية | تعلم واستثمر بوعي 💚"
    )


def publish(questions, state, api, now):
    day = now.date().isoformat()

    print("Current local time:", now.isoformat())

    if not voting_duration(now):
        print("Outside the daily publishing window")
        return

    # Publish all three difficulty levels together.
    for slot in range(1, QUESTION_COUNT + 1):
        key = f"{day}-{slot}"

        record = state["rounds"].get(key)

        if record and record.get("message"):
            print("Question already published:", key)
            continue

        marker = "quiz:" + key

        # Recover existing polls if their message ID
        # was not saved successfully.
        if record:
            existing = api.find_marker(marker)

            if existing:
                record["message"] = existing["id"]
                record["poll_expiry"] = existing["poll"]["expiry"]

                save(state)

                print("Recovered existing poll:", key)
                continue

        duration = voting_duration(now_local())

        if duration < 1:
            print("Too late to publish safely:", key)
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

            level = (
                "مبتدئ",
                "متوسط",
                "متقدم",
            )[slot - 1]

            preferred = [
                q for q in available
                if q.get("difficulty", "متوسط") == level
            ]

            pool = preferred or available

            categories = {
                r["question"]["category"]
                for r in state["rounds"].values()
                if r["day"] == day
            }

            item = random.choice(
                [
                    q for q in pool
                    if q["category"] not in categories
                ] or pool
            )

            options = item["options"][:]
            random.shuffle(options)

            record = {
                "day": day,
                "question": item,
                "options": options,
                "message": None,
                "revealed": False,
                "schedule_version": SCHEDULE_VERSION,
            }

            state["rounds"][key] = record

            # Save the question before posting.
            save(state)

        item = record["question"]
        record["schedule_version"] = SCHEDULE_VERSION

        save(state)

        duration = voting_duration(now_local())

        if duration < 1:
            print("Publishing window expired:", key)
            continue

        message = api.post(
            marker,
            question_message(
                slot,
                item,
                closing_time(day),
            ),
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

        print(
            "Published question:",
            key,
            "Duration:",
            duration,
            "Message:",
            message["id"],
        )


def close_poll(record, api, now):
    # End voting before revealing the correct answer.
    message = api.message(record["message"])
    poll = message["poll"]

    if (
        not poll.get("results", {}).get("is_finalized")
        and parse_time(poll["expiry"]) > now
    ):
        message = api.expire(record["message"])

        print(
            "Poll expiration requested:",
            record["message"],
        )

    return message.get("poll", {})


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


def result_message(key, record, poll):
    result = (
        "## 🧠 الديوانية | نتيجة تحدي المستثمر\n"
        f"📅 {record['day']}\n\n"
        + answer_block(key, record)
    )

    # Include voting statistics only when finalized.
    counts = poll.get("results", {})

    if counts.get("is_finalized"):
        correct = record["question"]["options"][
            record["question"]["correct"]
        ]

        correct_ids = {
            a["answer_id"]
            for a in poll.get("answers", [])
            if a.get("poll_media", {}).get("text") == correct
        }

        votes = counts.get("answer_counts", [])

        if correct_ids:
            total = sum(
                a["count"] for a in votes
            )

            right = sum(
                a["count"]
                for a in votes
                if a["id"] in correct_ids
            )

            result += (
                f"\n📊 المشاركات: {total}"
                f" | الإجابات الصحيحة: {right}\n"
            )

    return (
        result
        + "\nالديوانية | تعلم واستثمر بوعي 💚"
    )


def settle(state, api, now):
    errors = []

    for key, record in sorted(state["rounds"].items()):

        if (
            not record.get("message")
            or record.get("revealed")
        ):
            continue

        # Avoid publishing old historical results.
        if (
            record.get("closed")
            and record.get("schedule_version")
            != SCHEDULE_VERSION
        ):
            continue

        if now < record_closing_time(record):
            continue

        try:
            # Close the poll and publish the answer
            # during the same execution.
            poll = close_poll(record, api, now)

            record["closed"] = True

            save(state)

            # Automatic retries if Discord fails
            # to publish the correct answer.
            for attempt in range(3):
                try:
                    message = api.post(
                        "quiz:" + key + "-result",
                        result_message(
                            key,
                            record,
                            poll,
                        ),
                    )

                    break

                except Exception:
                    if attempt == 2:
                        raise

                    time.sleep(5)

            record["result_message"] = message["id"]
            record["revealed"] = True

            save(state)

            print(
                "Poll closed and result published:",
                key,
            )

        except Exception as error:
            print(
                "Settlement failed; will retry:",
                key,
                error,
            )

            errors.append(key)

    if errors:
        raise RuntimeError(
            "Unsettled quizzes: " + ", ".join(errors)
        )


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

    for slot in range(1, QUESTION_COUNT + 1):
        key = f"{now.date().isoformat()}-{slot}"

        record = state["rounds"].get(key, {})

        if record.get("message"):
            status = "Already published"

        elif voting_duration(now) < 1:
            status = "Outside publishing window"

        else:
            status = "Ready to publish"

        print("Question", slot, status)

    print("Dry run complete. No Discord messages sent.")


def local_tests():
    day = dt.date(2026, 12, 9)

    def at(hour, minute):
        return day_time(
            day,
            dt.time(hour, minute),
        )

    deadline = closing_time(day)

    assert deadline - at(1, 0) == dt.timedelta(
        hours=23,
        minutes=30,
    )

    assert voting_duration(at(0, 59)) == 0
    assert voting_duration(at(1, 0)) == 24
    assert voting_duration(at(1, 59)) == 24
    assert voting_duration(at(2, 0)) == 0

    assert norm("اختبار؟") == norm("اختبار")

    assert "✅ الإجابة الصحيحة:" not in question_message(
        1,
        {"category": "test"},
        deadline,
    )

    class FakeAPI:
        def __init__(self):
            self.events = []
            self.fail_post = True
            self.finished = False

        def message(self, message_id):
            return {
                "poll": {
                    "expiry": (
                        deadline + dt.timedelta(minutes=30)
                    ).isoformat(),
                    "results": {
                        "is_finalized": self.finished
                    },
                }
            }

        def expire(self, message_id):
            self.finished = True
            self.events.append("close")

            return self.message(message_id)

        def post(self, marker, content):
            self.events.append("post")

            assert self.finished
            assert "✅ الإجابة الصحيحة: A" in content
            assert marker.endswith("-result")

            if self.fail_post:
                raise RuntimeError(
                    "Simulated network failure"
                )

            return {"id": "result"}

    global save

    original_save = save
    original_sleep = time.sleep

    try:
        time.sleep = lambda seconds: None
        save = lambda state: None

        record = {
            "day": day.isoformat(),
            "message": "1",
            "schedule_version": 2,
            "question": {
                "question": "Q",
                "options": ["A", "B", "C", "D"],
                "correct": 0,
                "explanation": "Explanation.",
            },
        }

        state = {
            "rounds": {
                "2026-12-09-1": record
            }
        }

        api = FakeAPI()

        settle(
            state,
            api,
            deadline - dt.timedelta(seconds=1),
        )

        assert not api.events

        try:
            settle(state, api, deadline)

        except RuntimeError:
            pass

        else:
            raise AssertionError(
                "Failed result should be retried"
            )

        assert api.events == [
            "close", "post", "post", "post"
        ]

        assert record.get("closed")
        assert not record.get("revealed")

        api.fail_post = False

        settle(
            state,
            api,
            deadline + dt.timedelta(minutes=10),
        )

        assert record["revealed"]
        assert record["result_message"] == "result"

        assert api.events == [
            "close", "post", "post", "post", "post"
        ]

        settle(
            state,
            api,
            deadline + dt.timedelta(minutes=20),
        )

        assert api.events == [
            "close", "post", "post", "post", "post"
        ]

    finally:
        save = original_save
        time.sleep = original_sleep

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

    api.post(
        "quiz-test-result:" + message["id"],
        "🧪 **نتيجة الاختبار التقني**\n✅ الإجابة الصحيحة: 4",
    )

    print("Test poll finalized and test answer published.")


def main():
    questions, state = load()

    print("Validated question count:", len(questions))

    remaining = len(
        available_questions(questions, state)
    )

    print("Unused questions:", remaining)

    if remaining < 30:
        print(
            "::warning::Quiz question bank "
            "below 30 unused questions"
        )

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
        raise ValueError(
            "Unknown execution mode: " + mode
        )

    errors = []

    try:
        settle(state, api, now_local())

    except Exception as error:
        print("Settlement error:", error)
        errors.append(str(error))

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

    if errors:
        raise RuntimeError("; ".join(errors))

    print("Live execution completed successfully.")


if __name__ == "__main__":
    main()
