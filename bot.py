import datetime as dt
import json
import os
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

# All times are Saudi time.
PUBLISH_TIME = dt.time(1, 0)
LAST_PUBLISH_TIME = dt.time(23, 0)
CLOSE_TIME = dt.time(0, 30)

POLL_DURATION_HOURS = 24
SCHEDULE_VERSION = 2


def now_local():
    return dt.datetime.now(TZ)


def parse_time(value):
    return dt.datetime.fromisoformat(
        value.replace("Z", "+00:00")
    )


def day_time(day, clock):
    if isinstance(day, str):
        day = dt.date.fromisoformat(day)

    return dt.datetime.combine(day, clock, TZ)


def closing_time(day):
    return day_time(
        day,
        CLOSE_TIME,
    ) + dt.timedelta(days=1)


def can_publish(now):
    return (
        day_time(now.date(), PUBLISH_TIME)
        <= now
        < day_time(now.date(), LAST_PUBLISH_TIME)
    )


def record_deadline(record):
    if record.get("schedule_version") == SCHEDULE_VERSION:
        return closing_time(record["day"])

    return day_time(record["day"], dt.time(21, 0))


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
        q["id"] for q in questions
    }) == len(questions)

    assert len({
        norm(q["question"]) for q in questions
    }) == len(questions)

    for q in questions:
        assert len(q["options"]) == 4
        assert len(set(q["options"])) == 4
        assert 0 <= q["correct"] < 4
        assert q["explanation"]
        assert len(q["question"]) <= 300
        assert all(len(o) <= 55 for o in q["options"])

        assert q.get("difficulty", "متوسط") in (
            "مبتدئ",
            "متوسط",
            "متقدم",
        )

    return questions, state


def save(state):
    temp = STATE.with_suffix(".tmp")

    temp.write_text(
        json.dumps(
            state,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    temp.replace(STATE)


class Discord:

    def __init__(self):
        self.channel = os.environ["DISCORD_CHANNEL_ID"]
        self.base = "/channels/" + self.channel

        self.http = requests.Session()

        self.http.headers["Authorization"] = (
            "Bot " + os.environ["DISCORD_BOT_TOKEN"]
        )

        self._user_id = None

    def call(self, method, path, **kwargs):
        for _ in range(6):

            response = self.http.request(
                method,
                "https://discord.com/api/v10" + path,
                timeout=20,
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
        params = {"limit": 100}

        if before:
            params["before"] = before

        return self.call(
            "GET",
            self.base + "/messages",
            params=params,
        )

    def find_marker(self, marker):
        suffix = "\n-# " + marker
        me = self.user_id()
        before = None

        try:
            cutoff = day_time(
                marker.removeprefix("quiz:")[:10],
                dt.time(),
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
                or parse_time(
                    page[-1]["timestamp"]
                ) < cutoff
            ):
                return None

            before = page[-1]["id"]

    def post(self, marker, content, poll=None):

        # Prevent duplicate questions and results.
        existing = self.find_marker(marker)

        if existing:
            return existing

        body = {
            "content": content + "\n-# " + marker,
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


def recover_poll(questions, record, message, day):

    # Recover the actual question published on Discord,
    # rather than accidentally assigning a different answer.
    poll = message["poll"]

    text = poll["question"]["text"]

    options = [
        answer["poll_media"]["text"]
        for answer in poll["answers"]
    ]

    item = next(
        (
            q for q in questions
            if q["question"] == text
            and set(q["options"]) == set(options)
        ),
        None,
    )

    if (
        item is None
        and record
        and record["question"]["question"] == text
    ):

        candidate = record["question"]

        if set(candidate["options"]) == set(options):
            item = candidate

    if item is None:
        raise RuntimeError(
            "Could not match the existing poll "
            "to the question bank"
        )

    record = record or {}

    record.update({
        "day": day,
        "question": item,
        "options": options,
        "message": message["id"],
        "poll_expiry": poll["expiry"],
        "schedule_version": SCHEDULE_VERSION,
        "revealed": record.get("revealed", False),
    })

    return record


def publish(questions, state, api, now):

    day = now.date().isoformat()

    print("Current local time:", now.isoformat())

    if not can_publish(now):
        print("Outside the daily publishing window")
        return

    errors = []

    for slot in range(1, QUESTION_COUNT + 1):

        key = f"{day}-{slot}"
        marker = "quiz:" + key

        record = state["rounds"].get(key)

        if record and record.get("message"):
            print("Question already published:", key)
            continue

        try:

            # Recover an existing Discord poll even if
            # the previous workflow failed to save state.
            existing = api.find_marker(marker)

            if existing:

                state["rounds"][key] = recover_poll(
                    questions,
                    record,
                    existing,
                    day,
                )

                save(state)

                print("Recovered existing poll:", key)

                continue

            if not can_publish(now_local()):
                print("Publishing window expired:", key)
                continue

            if record is None:

                available = available_questions(
                    questions,
                    state,
                )

                if not available:
                    raise RuntimeError(
                        "Question bank exhausted"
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

                save(state)

            record["schedule_version"] = SCHEDULE_VERSION

            save(state)

            if not can_publish(now_local()):
                continue

            item = record["question"]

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
                    POLL_DURATION_HOURS,
                ),
            )

            record = recover_poll(
                questions,
                record,
                message,
                day,
            )

            record["published_at"] = now_local().isoformat()

            state["rounds"][key] = record

            save(state)

            print(
                "Published question:",
                key,
                "Message:",
                message["id"],
            )

        except Exception as error:

            print(
                "Publishing failed; will retry:",
                key,
                error,
            )

            errors.append(key)

    if errors:
        raise RuntimeError(
            "Unpublished questions: "
            + ", ".join(errors)
        )


def close_poll(record, api, now):

    message = api.message(record["message"])

    poll = message["poll"]

    if (
        not record.get("closed")
        and not poll.get("results", {}).get("is_finalized")
        and poll.get("expiry")
        and parse_time(poll["expiry"]) > now
    ):

        message = api.expire(record["message"])

        print(
            "Poll expiration requested:",
            record["message"],
        )

        poll = message["poll"]

    return poll


def result_message(key, record, poll):

    q = record["question"]

    correct = q["options"][q["correct"]]

    result = (
        "## 🧠 الديوانية | نتيجة تحدي المستثمر\n"
        f"📅 {record['day']}\n\n"
        f"**السؤال {key.rsplit('-', 1)[-1]}: {q['question']}**\n"
        f"✅ الإجابة الصحيحة: {correct}\n"
        f"💡 {q['explanation']}\n"
    )

    counts = poll.get("results", {})

    if counts.get("is_finalized"):

        ids = {
            answer["answer_id"]
            for answer in poll.get("answers", [])
            if answer.get(
                "poll_media", {}
            ).get("text") == correct
        }

        votes = counts.get("answer_counts", [])

        if ids:

            total = sum(
                answer["count"]
                for answer in votes
            )

            right = sum(
                answer["count"]
                for answer in votes
                if answer["id"] in ids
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

        # Do not flood the channel with old
        # historical results.
        if (
            record.get("closed")
            and record.get("schedule_version")
            != SCHEDULE_VERSION
        ):
            continue

        if now < record_deadline(record):
            continue

        try:

            # Closing and publishing results happen
            # in the same workflow execution.
            poll = close_poll(
                record,
                api,
                now,
            )

            record["closed"] = True

            save(state)

            # Retry publishing the answer immediately
            # if Discord returns an error.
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
            "Unsettled quizzes: "
            + ", ".join(errors)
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
        "Can publish today:",
        can_publish(now),
    )

    for slot in range(1, QUESTION_COUNT + 1):

        key = f"{now.date().isoformat()}-{slot}"

        record = state["rounds"].get(key, {})

        status = (
            "Already published"
            if record.get("message")
            else "Ready to publish"
            if can_publish(now)
            else "Outside publishing window"
        )

        print("Question", slot, status)

    print(
        "Dry run complete. "
        "No Discord messages sent."
    )


def local_tests():

    day = dt.date(2026, 12, 30)

    at = lambda h, m: day_time(
        day,
        dt.time(h, m),
    )

    deadline = closing_time(day)

    # Verify the normal voting duration.
    assert deadline - at(1, 0) == dt.timedelta(
        hours=23,
        minutes=30,
    )

    # Verify recovery throughout the day.
    assert not can_publish(at(0, 59))
    assert can_publish(at(1, 0))
    assert can_publish(at(2, 0))
    assert can_publish(at(12, 21))
    assert can_publish(at(22, 59))
    assert not can_publish(at(23, 0))

    assert norm("اختبار؟") == norm("اختبار")

    class FakeAPI:

        def __init__(self):
            self.events = []
            self.fail = True
            self.finished = False

        def message(self, message_id):

            return {
                "poll": {
                    "expiry": (
                        deadline
                        + dt.timedelta(minutes=30)
                    ).isoformat(),
                    "results": {
                        "is_finalized": self.finished,
                    },
                },
            }

        def expire(self, message_id):

            self.finished = True
            self.events.append("close")

            return self.message(message_id)

        def post(self, marker, content):

            assert self.finished
            assert "✅ الإجابة الصحيحة: A" in content

            self.events.append("post")

            if self.fail:
                raise RuntimeError(
                    "Simulated failure"
                )

            return {
                "id": "result",
            }

    global save

    original_save = save
    original_sleep = time.sleep

    try:

        save = lambda state: None
        time.sleep = lambda seconds: None

        item = {
            "id": "x",
            "question": "Q",
            "options": ["A", "B", "C", "D"],
            "correct": 0,
            "explanation": "Explanation.",
            "category": "Test",
        }

        record = {
            "day": day.isoformat(),
            "message": "1",
            "schedule_version": SCHEDULE_VERSION,
            "question": item,
        }

        state = {
            "rounds": {
                "2026-12-30-1": record,
            },
        }

        api = FakeAPI()

        # Never close voting before the deadline.
        settle(
            state,
            api,
            deadline - dt.timedelta(seconds=1),
        )

        assert not api.events

        try:

            settle(
                state,
                api,
                deadline,
            )

        except RuntimeError:
            pass

        else:
            raise AssertionError(
                "Failed publication must be retried"
            )

        assert api.events == [
            "close",
            "post",
            "post",
            "post",
        ]

        assert record["closed"]
        assert not record.get("revealed")

        api.fail = False

        settle(
            state,
            api,
            deadline + dt.timedelta(minutes=10),
        )

        assert record["revealed"]

        # Prevent duplicate result messages.
        settle(
            state,
            api,
            deadline + dt.timedelta(minutes=20),
        )

        assert api.events == [
            "close",
            "post",
            "post",
            "post",
            "post",
        ]

        # Verify recovery of an existing question.
        recovered = recover_poll(
            [item],
            None,
            {
                "id": "existing",
                "poll": {
                    "question": {
                        "text": "Q",
                    },
                    "answers": [
                        {
                            "poll_media": {
                                "text": option,
                            },
                        }
                        for option in ["D", "A", "B", "C"]
                    ],
                    "expiry": deadline.isoformat(),
                },
            },
            day.isoformat(),
        )

        assert recovered["question"]["correct"] == 0

        assert recovered["options"] == [
            "D",
            "A",
            "B",
            "C",
        ]

    finally:

        save = original_save
        time.sleep = original_sleep

    print("All local tests passed.")


def test_poll(api):

    api.post(
        "quiz-test:" + now_local().isoformat(),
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
            m for m in api.messages()
            if m["author"]["id"] == me
            and "\n-# quiz-test:" in m.get("content", "")
            and m.get("poll")
        ),
        None,
    )

    if message is None:
        raise RuntimeError(
            "No test poll found. "
            "Run test-poll first."
        )

    poll = message["poll"]

    if (
        not poll.get("results", {}).get("is_finalized")
        and poll.get("expiry")
        and parse_time(poll["expiry"]) > now_local()
    ):

        api.expire(message["id"])

    api.post(
        "quiz-test-result:" + message["id"],
        "🧪 **نتيجة الاختبار التقني**\n✅ الإجابة الصحيحة: 4",
    )

    print("Test result published.")


def main():

    questions, state = load()

    print(
        "Validated question count:",
        len(questions),
    )

    print(
        "Unused questions:",
        len(available_questions(questions, state)),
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

        dry_run(
            questions,
            state,
        )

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
            "Unknown execution mode: "
            + mode
        )

    # Finish previous due quizzes before publishing
    # the next daily questions.
    settle(
        state,
        api,
        now_local(),
    )

    publish(
        questions,
        state,
        api,
        now_local(),
    )

    print("Live execution completed successfully.")


if __name__ == "__main__":
    main()
